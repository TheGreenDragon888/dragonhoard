"""
cogs/factory.py

Implements /factory craft <item> <quantity>, covering component materials
(wiring, drill chassis, drill bits), fully assembled drills, storage
containers and drill upgrade packs; plus /factory upgrade <drill>, which
queues a level-up for one of the user's drills. Structurally identical to
cogs/furnace.py - see that file's comments for the FIFO queue explanation.

A drill level-up rides the ordinary factory queue rather than being its own
job type: production_jobs.job_type has a CHECK constraint that only SQLite
table rebuild could widen, and every existing query already filters on
job_type = 'factory', so a new type would silently miss the queue cap, the
status listing and the drain loop alike. An upgrade is instead a 'factory' job
whose target_id is the DRILL_UPGRADE_JOB_TARGET sentinel and whose
target_drill_id names the drill.
"""
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.embeds import (
    add_multi_field,
    job_owner_label,
    make_infrastructure_embed,
    queue_field_name,
    queue_limit_field_value,
    FACTORY_COLOR,
)
from utils.responses import respond
from utils.formatting import format_currency, format_exact_currency, format_rate
from utils.receipts import build_receipt_embed
from utils.production_ledger import record_output
from database.db import InsufficientQuantity
from utils.government import charge_machine_fee
from utils.db_helpers import (
    advance_job,
    complete_job,
    ensure_server_row,
    guilds_with_queued_work,
    machine_speed_level,
    ProductionClock,
    get_user_quantity,
    adjust_user_quantity,
    deduct_user_quantity,
    get_currency_balance,
    machine_fee,
    run_level,
    queue_room,
    queue_full_message,
)
from utils.drills import (
    DrillScope,
    container_name,
    drill_choices,
    drill_label,
    drill_unavailable_message,
    drill_short_label,
    describe_cost,
    fetch_drill,
    is_local_drill,
    material_breakdown_lines,
    release_stale_drill_locks,
    retract_drill,
    strip_container,
)

from data.materials import (
    MACHINE_DEFAULT_QUEUES,
    COMPONENT_MATERIALS,
    DRILLS,
    STORAGE_CONTAINERS,
    UPGRADE_MATERIALS,
    DRILL_UPGRADE_JOB_TARGET,
    factory_rate,
    upgrade_threshold,
    effective_rate,
    get_material_info,
    upgrade_cost as drill_upgrade_cost,
)

PROCESS_TICK_MINUTES = 5

# How many queued jobs a status embed names individually before collapsing the
# rest into an "and N more" line.
JOB_DISPLAY_LIMIT = 10

# Everything the factory can build, merged so app_commands.choices has one
# flat list to offer. That list currently sits at 18 entries against Discord's
# hard limit of 25 static choices - the next few additions will need an
# autocomplete callback here instead.
CRAFTABLE = {**COMPONENT_MATERIALS, **DRILLS, **UPGRADE_MATERIALS, **STORAGE_CONTAINERS}

# Crafting one of these produces a tracked drill instance rather than an
# inventory stack, so the drain step has to insert rows instead of counting up.
DRILL_IDS = frozenset(DRILLS)


class _UpgradeRefused(Exception):
    """A /factory upgrade refusal, raised inside the command's transaction.

    Raised rather than returned because Database.transaction commits on any
    exit that isn't an exception, an early `return` included. By the time most
    refusals are reached the drill may already have been pulled out of the
    ground and stripped of its container; until 1.5 every refusal returned, so
    a player told they couldn't afford an upgrade found their drill stopped and
    its haul banked anyway. Raising rolls all of that back, and the message is
    sent after the transaction has closed rather than while it holds the write
    lock (CLAUDE.md: no Discord calls inside a transaction)."""


class FactoryCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = bot.db
        self._production = ProductionClock(PROCESS_TICK_MINUTES)
        self.process_loop.start()

    def cog_unload(self):
        self.process_loop.cancel()

    factory_group = app_commands.Group(name="factory", description="Craft components and drills")

    @factory_group.command(name="craft", description="Queue a component or drill to be crafted")
    @app_commands.describe(item="What to craft", quantity="How many to produce — leave blank for 1")
    @app_commands.choices(item=[
        app_commands.Choice(name=info["name"], value=key) for key, info in CRAFTABLE.items()
    ])
    async def factory_craft(self, interaction: discord.Interaction, item: app_commands.Choice[str], quantity: app_commands.Range[int, 1, 1000] | None = None):
        quantity = quantity or 1
        recipe = CRAFTABLE[item.value]

        needs = {input_id: per_unit * quantity for input_id, per_unit in recipe["inputs"].items()}

        # Validating and deducting share one transaction: the inputs, the fee
        # and the job row all land together or not at all, and a second
        # invocation can't spend the same materials in the gap between the
        # check and the deduction.
        have: dict[str, int] = {}
        try:
            async with self.db.transaction() as tx:
                # Kept for the receipt: subtracting what's deducted from these
                # pre-deduction reads gives the remaining amounts for free.
                for input_id, needed in needs.items():
                    have[input_id] = await get_user_quantity(tx, interaction.user.id, input_id)
                    if have[input_id] < needed:
                        info = get_material_info(input_id)
                        label = f"{info['emoji']} {info['name']}" if info else f"`{input_id}`"
                        await interaction.response.send_message(
                            f"You need {needed}x {label} but only have {have[input_id]}.", ephemeral=True
                        )
                        return

                await ensure_server_row(tx, interaction.guild_id)
                cfg = await tx.fetchone(
                    "SELECT factory_fee_multiplier, currency_emoji FROM server_config WHERE guild_id = ?",
                    (interaction.guild_id,),
                )
                fee_rate = machine_fee("factory", cfg["factory_fee_multiplier"])
                currency_emoji = cfg["currency_emoji"]

                room = await queue_room(tx, interaction.guild_id, interaction.user.id, "factory", quantity)
                if not room.fits:
                    await interaction.response.send_message(
                        queue_full_message("factory", room), ephemeral=True
                    )
                    return

                # The fee is charged up front at queue time, so affordability
                # must be checked before any inventory is deducted.
                fee_total = fee_rate * quantity
                balance_after = 0.0
                if fee_total > 0:
                    balance = await get_currency_balance(tx, interaction.guild_id, interaction.user.id)
                    if balance < fee_total:
                        await interaction.response.send_message(
                            f"This would cost {format_currency(fee_total, currency_emoji, round_up=True)} up front, but you only have {format_currency(balance, currency_emoji)}.",
                            ephemeral=True,
                        )
                        return
                    balance_after = balance - fee_total

                for input_id, needed in needs.items():
                    await deduct_user_quantity(tx, interaction.user.id, input_id, needed)

                if fee_total > 0:
                    await charge_machine_fee(tx, interaction.guild_id, interaction.user.id, "factory", fee_total)

                items_ahead = await self._items_ahead(tx, interaction.guild_id)

                await tx.execute(
                    "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) VALUES (?, ?, 'factory', ?, ?)",
                    (interaction.guild_id, interaction.user.id, item.value, quantity),
                )
                speed_level = await machine_speed_level(tx, interaction.guild_id, "factory")
        except InsufficientQuantity:
            await interaction.response.send_message(
                "Your materials or balance changed while that was going through - "
                "nothing was queued or spent. Try again.",
                ephemeral=True,
            )
            return

        embed = build_receipt_embed(
            title="🏭 Crafting Receipt",
            color=FACTORY_COLOR,
            action="crafting",
            product_id=item.value,
            quantity=quantity,
            consumed=[
                (input_id, needed, have[input_id] - needed)
                for input_id, needed in needs.items()
            ],
            fee_total=fee_total,
            balance_after=balance_after,
            currency_emoji=currency_emoji,
            eta_hours=(items_ahead + quantity) / factory_rate(speed_level),
        )
        await respond(interaction, self.db, embed=embed)

    @staticmethod
    async def _items_ahead(db, guild_id: int) -> int:
        """Items already queued that the factory will get to before whatever is
        about to be inserted - the queue is plain FIFO, so this is the whole
        outstanding quantity."""
        row = await db.fetchone(
            "SELECT COALESCE(SUM(quantity), 0) AS items FROM production_jobs "
            "WHERE guild_id = ? AND job_type = 'factory' AND status != 'complete'",
            (guild_id,),
        )
        return row["items"]

    async def _upgradable_drill_autocomplete(self, interaction: discord.Interaction, current: str):
        """Drills you can upgrade from here: the ones in your inventory, plus
        the ones you have placed in THIS server. A drill placed elsewhere is
        excluded because pulling it out of the ground (below) is only something
        this command can do to a server it's actually looking at."""
        return await drill_choices(
            self.db, interaction.user.id, current,
            scope=DrillScope.LOCAL, guild_id=interaction.guild_id,
            bot=self.bot,
        )

    @factory_group.command(name="upgrade", description="Queue a level-up for one of your drills")
    @app_commands.describe(drill="Which drill to upgrade - in your inventory, or placed in this server")
    @app_commands.autocomplete(drill=_upgradable_drill_autocomplete)
    async def factory_upgrade(self, interaction: discord.Interaction, drill: int):
        have: dict[str, int] = {}
        retracted: dict[str, int] | None = None
        stripped: str | None = None
        try:
            async with self.db.transaction() as tx:
                # The drill is re-read inside the transaction, so its level -
                # which sets the price - can't change between being quoted and
                # being charged, and two upgrades can't both claim it.
                row = await fetch_drill(tx, drill, interaction.user.id)
                if row is None:
                    raise _UpgradeRefused("That isn't one of your drills.")
                # The autocomplete's value is never trusted to have come from
                # the list offered (see utils/drills.py's module docstring).
                if not is_local_drill(row, interaction.guild_id):
                    raise _UpgradeRefused(
                        f"**{drill_label(row)}** is placed in another server - run this there instead."
                    )
                unavailable = drill_unavailable_message(row, "queue it for an upgrade")
                if unavailable is not None:
                    raise _UpgradeRefused(unavailable)

                # A placed drill is pulled out of the ground here rather than
                # being refused, so a player doesn't have to run /mine remove,
                # /factory upgrade and /mine place to do one thing. Only the
                # rule the player sees changes: everything downstream - the
                # lock, the drain loop, the level-up - still only ever deals
                # with an unplaced drill, which is the invariant that made the
                # old refusal cheap to reason about.
                #
                # It happens after the ownership and lock checks and inside the
                # same transaction as the job INSERT below, and every refusal
                # after it raises (_UpgradeRefused), so an upgrade that turns
                # out to be unaffordable rolls the retraction back with it.
                if row["guild_id"] is not None:
                    retracted = await retract_drill(tx, row)
                    if retracted is None:
                        raise _UpgradeRefused("That drill changed while this was going through. Try again.")

                # 1.5: the container comes off and goes back to the inventory,
                # as /mine remove's does by default, so it isn't locked away on
                # a drill that can't be used until the factory finishes. The
                # owner asked for it. Rolled back with everything else if the
                # upgrade is refused below.
                if row["container_type"] is not None:
                    if not await strip_container(tx, row):
                        raise _UpgradeRefused("That drill changed while this was going through. Try again.")
                    stripped = row["container_type"]

                level = row["level"]
                needs = drill_upgrade_cost(row["drill_type"], level)

                for input_id, needed in needs.items():
                    have[input_id] = await get_user_quantity(tx, interaction.user.id, input_id)
                    if have[input_id] < needed:
                        info = get_material_info(input_id)
                        label = f"{info['emoji']} {info['name']}" if info else f"`{input_id}`"
                        raise _UpgradeRefused(
                            f"Upgrading **{drill_label(row)}** to level {level + 1} costs {describe_cost(needs)}. "
                            f"You need {needed:,}x {label} but only have {have[input_id]:,}."
                        )

                await ensure_server_row(tx, interaction.guild_id)
                cfg = await tx.fetchone(
                    "SELECT factory_fee_multiplier, currency_emoji FROM server_config WHERE guild_id = ?",
                    (interaction.guild_id,),
                )
                fee_rate = machine_fee("factory", cfg["factory_fee_multiplier"])
                currency_emoji = cfg["currency_emoji"]

                # An upgrade is one item of factory work, so it counts against
                # the same per-user queue cap as any craft.
                room = await queue_room(tx, interaction.guild_id, interaction.user.id, "factory", 1)
                if not room.fits:
                    raise _UpgradeRefused(queue_full_message("factory", room))

                fee_total = fee_rate
                balance_after = 0.0
                if fee_total > 0:
                    balance = await get_currency_balance(tx, interaction.guild_id, interaction.user.id)
                    if balance < fee_total:
                        raise _UpgradeRefused(
                            f"This would cost {format_currency(fee_total, currency_emoji, round_up=True)} up front, "
                            f"but you only have {format_currency(balance, currency_emoji)}."
                        )
                    balance_after = balance - fee_total

                for input_id, needed in needs.items():
                    await deduct_user_quantity(tx, interaction.user.id, input_id, needed)

                if fee_total > 0:
                    await charge_machine_fee(tx, interaction.guild_id, interaction.user.id, "factory", fee_total)

                items_ahead = await self._items_ahead(tx, interaction.guild_id)

                # Queue first, then lock, so locked_job_id always names a job
                # that exists - a lock pointing at nothing would strand the
                # drill. Both land in the same commit either way.
                job_id = await tx.execute(
                    "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity, target_drill_id) "
                    "VALUES (?, ?, 'factory', ?, 1, ?)",
                    (interaction.guild_id, interaction.user.id, DRILL_UPGRADE_JOB_TARGET, row["drill_id"]),
                )
                await tx.execute(
                    "UPDATE drills SET locked_job_id = ? WHERE drill_id = ? AND locked_job_id IS NULL",
                    (job_id, row["drill_id"]),
                )
                speed_level = await machine_speed_level(tx, interaction.guild_id, "factory")
        except _UpgradeRefused as refusal:
            await interaction.response.send_message(str(refusal), ephemeral=True)
            return
        except InsufficientQuantity:
            await interaction.response.send_message(
                "Your materials or balance changed while that was going through - "
                "nothing was queued or spent. Try again.",
                ephemeral=True,
            )
            return

        embed = build_receipt_embed(
            title="🔧 Drill Upgrade Receipt",
            color=FACTORY_COLOR,
            action="upgrading",
            product_id=DRILL_UPGRADE_JOB_TARGET,
            quantity=1,
            product_label=("🔧", f"{drill_short_label(row)} → Level {level + 1}"),
            consumed=[
                (input_id, needed, have[input_id] - needed)
                for input_id, needed in needs.items()
            ],
            fee_total=fee_total,
            balance_after=balance_after,
            currency_emoji=currency_emoji,
            # An upgrade is one item of factory work, so it takes exactly as
            # long as crafting one thing from the same position in the queue.
            eta_hours=(items_ahead + 1) / factory_rate(speed_level),
        )
        embed.add_field(
            name="Mining Rate",
            value=(
                f"{effective_rate(row['drill_type'], level):g} → "
                f"**{effective_rate(row['drill_type'], level + 1):g}** items/hour once complete"
            ),
            inline=False,
        )
        if retracted is not None:
            # Named after the fact rather than warned about beforehand: this
            # only happens on a drill the player chose from a list that said
            # where it was, and the one thing they'd want to know is what came
            # out of the ground with it. interaction.guild.name is a cache read,
            # so it happens here rather than inside the transaction.
            collected = material_breakdown_lines(retracted)
            embed.add_field(
                name="Pulled Out Of The Ground",
                value=(
                    f"This drill was mining in **{interaction.guild.name}** and came out for the upgrade.\n"
                    + ("\n".join(collected) if collected else "It was empty.")
                ),
                inline=False,
            )
        if stripped is not None:
            embed.add_field(
                name="Container Returned",
                value=(
                    f"{STORAGE_CONTAINERS[stripped]['emoji']} **{container_name(stripped)}** "
                    f"is back in your inventory."
                ),
                inline=False,
            )
        embed.add_field(
            name="Locked",
            value="This drill can't be placed or modified until the upgrade finishes.",
            inline=False,
        )
        await respond(interaction, self.db, embed=embed)

    async def _factory_status_impl(self, interaction: discord.Interaction):
        await ensure_server_row(self.db, interaction.guild_id)
        cfg = await self.db.fetchone(
            "SELECT factory_level, factory_fee_multiplier, factory_fees_collected, factory_queue_multiplier, "
            "factory_enhancement_level, currency_emoji FROM server_config WHERE guild_id = ?",
            (interaction.guild_id,),
        )
        level = cfg["factory_level"]
        fee_rate = machine_fee("factory", cfg["factory_fee_multiplier"])
        fees_collected = cfg["factory_fees_collected"]
        currency_emoji = cfg["currency_emoji"]

        rate = factory_rate(await machine_speed_level(self.db, interaction.guild_id, "factory"))
        upgrade_cost = upgrade_threshold(level + 1)

        # LEFT JOIN so an upgrade job can name the drill it's working on: its
        # own target_id is a sentinel rather than a material, so there is
        # nothing to look up without the join. The joined level is the drill's
        # CURRENT one, which is exactly what the "Lv.1 → 2" arrow wants.
        jobs = await self.db.fetchall(
            """
            SELECT pj.job_id, pj.user_id, pj.target_id, pj.quantity, pj.target_drill_id,
                   d.drill_type, d.level AS drill_level
            FROM production_jobs pj
            LEFT JOIN drills d ON d.drill_id = pj.target_drill_id
            WHERE pj.guild_id = ? AND pj.job_type = 'factory' AND pj.status != 'complete'
            ORDER BY pj.queued_at ASC
            """,
            (interaction.guild_id,),
        )
        pending_items = sum(job["quantity"] for job in jobs)

        embed = make_infrastructure_embed(
            machine="factory",
            color=FACTORY_COLOR,
            level=level,
            speed_text=f"{format_rate(rate, 'item')}/hour",
            fees_collected=fees_collected,
            upgrade_cost=upgrade_cost,
            currency_emoji=currency_emoji,
        )
        embed.add_field(name="Fee", value=f"{format_exact_currency(fee_rate, currency_emoji)} per item", inline=True)
        embed.add_field(
            name="Queue Limit",
            value=queue_limit_field_value(
                MACHINE_DEFAULT_QUEUES["factory"], level, enhancement=cfg["factory_enhancement_level"],
                multiplier=cfg["factory_queue_multiplier"],
            ),
            inline=True,
        )

        lines = []
        for job in jobs[:JOB_DISPLAY_LIMIT]:
            if job["target_drill_id"] is not None and job["drill_type"] is not None:
                info = DRILLS[job["drill_type"]]
                label = f"🔧 {info['emoji']} {info['name']} Lv.{job['drill_level']} → {job['drill_level'] + 1}"
            else:
                info = get_material_info(job["target_id"])
                emoji = info["emoji"] if info else "❓"
                label = f"{emoji} {info['name'] if info else job['target_id']}"
            lines.append(f"{job['quantity']}x {label} • {job_owner_label(job['user_id'])}")
        if len(jobs) > JOB_DISPLAY_LIMIT:
            lines.append(f"... and {len(jobs) - JOB_DISPLAY_LIMIT} more")

        add_multi_field(
            embed,
            # An estimate at the current speed: it moves out if anyone queues
            # more behind this, and in if the factory levels up on their fees.
            queue_field_name(pending_items, len(jobs), pending_items / rate),
            lines,
            empty_text="Nothing queued.",
        )

        await respond(interaction, self.db, embed=embed)

    @factory_group.command(name="status", description="Show factory level, queue, and upgrade progress")
    async def factory_status(self, interaction: discord.Interaction):
        await self._factory_status_impl(interaction)

    @factory_group.command(name="queue", description="Alias for /factory status")
    async def factory_queue_alias(self, interaction: discord.Interaction):
        await self._factory_status_impl(interaction)

    @tasks.loop(minutes=PROCESS_TICK_MINUTES)
    async def process_loop(self):
        """Each tick, every guild's factory that has work queued works through
        as many items as the time since it last worked pays for, carrying the
        fraction that doesn't make a whole item - so level 1 can produce 1
        item/hour without over-producing every 5 minutes. See
        utils/db_helpers.py: ProductionClock."""
        now = self._production.now()
        # Only servers with a live factory job; an idle factory costs nothing.
        for cfg in await guilds_with_queued_work(self.db, "factory"):
            rate = factory_rate(run_level(cfg, now))
            produced_units = self._production.earn(cfg["guild_id"], rate, cfg["work_started"], now)

            remaining_capacity = produced_units
            while remaining_capacity > 0:
                # One transaction per job: claiming the job, delivering its
                # output and updating its row commit together, so a failure
                # can't hand out goods for a job that stays queued (or retire
                # a job whose output never arrived).
                async with self.db.transaction() as tx:
                    job = await tx.fetchone(
                        """
                        SELECT * FROM production_jobs
                        WHERE guild_id = ? AND job_type = 'factory' AND status != 'complete'
                        ORDER BY queued_at ASC LIMIT 1
                        """,
                        (cfg["guild_id"],),
                    )
                    if job is None:
                        break

                    produced = min(remaining_capacity, job["quantity"])
                    new_quantity = job["quantity"] - produced
                    remaining_capacity -= produced

                    is_upgrade = job["target_drill_id"] is not None
                    if is_upgrade:
                        pass  # applied on completion below, never partially
                    elif job["target_id"] in DRILL_IDS:
                        await self._deliver_drills(tx, job["user_id"], job["target_id"], produced)
                    else:
                        await adjust_user_quantity(tx, job["user_id"], job["target_id"], produced)

                    if not is_upgrade:
                        # A factory craft records real input and NO output, and
                        # that asymmetry is the honest answer rather than a gap:
                        # components, drills and containers are deliberately
                        # kept out of the market (docs/market.md section 3), so
                        # there is no price for what came out and inventing one
                        # would put a made-up number into a headline figure.
                        # This is exactly why 'factory' isn't in GDP_SOURCES.
                        # The row is written anyway so that widening GDP later
                        # needs no backfill (utils/production_ledger.py). It is
                        # not on the import/export line either: what a craft
                        # eats is bars, already counted there as the ore they
                        # were smelted from (ORE_SMELTING_SOURCES).
                        info = get_material_info(job["target_id"])
                        await record_output(
                            tx, job["guild_id"], "factory", job["target_id"], produced,
                            {
                                input_id: per_unit * produced
                                for input_id, per_unit in (info or {}).get("inputs", {}).items()
                            },
                        )

                    if new_quantity <= 0:
                        await complete_job(tx, job["job_id"])
                        if is_upgrade:
                            # The drill is read before the bump so the recorded
                            # cost is the one the player was actually charged -
                            # drill_upgrade_cost is a function of the level
                            # being LEFT, so reading it afterwards would price
                            # the next upgrade instead of this one. An upgrade
                            # produces no item at all, so it is pure
                            # consumption; quantity 1 is the job, not a good.
                            upgraded = await tx.fetchone(
                                "SELECT drill_type, level FROM drills "
                                "WHERE drill_id = ? AND locked_job_id = ?",
                                (job["target_drill_id"], job["job_id"]),
                            )
                            # Matching on locked_job_id makes this idempotent: a
                            # job that somehow drains twice can't bump a drill that
                            # has since been locked by a different upgrade.
                            await tx.execute(
                                "UPDATE drills SET level = level + 1, locked_job_id = NULL "
                                "WHERE drill_id = ? AND locked_job_id = ?",
                                (job["target_drill_id"], job["job_id"]),
                            )
                            if upgraded is not None:
                                await record_output(
                                    tx, job["guild_id"], "factory",
                                    DRILL_UPGRADE_JOB_TARGET, 1,
                                    drill_upgrade_cost(
                                        upgraded["drill_type"], upgraded["level"]
                                    ),
                                )
                    else:
                        await advance_job(tx, job["job_id"], new_quantity)

    async def _deliver_drills(self, db, user_id: int, drill_type: str, count: int):
        """A crafted drill becomes a tracked instance rather than an inventory
        stack, so it carries its own level and container from the moment it
        exists. `count` can be more than one when a leveled-up factory drains
        several units of the same job in a tick, hence the loop."""
        for _ in range(count):
            await db.execute(
                "INSERT INTO drills (guild_id, owner_id, drill_type) VALUES (NULL, ?, ?)",
                (user_id, drill_type),
            )

    async def cog_load(self):
        # Job-type-agnostic, so this one call covers scrapper locks as well as
        # the factory's own upgrade locks - see utils/drills.py.
        await release_stale_drill_locks(self.db)

    @process_loop.before_loop
    async def before_process_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    # bot.add_cog() auto-registers the factory_group app_commands.Group -
    # do not also call bot.tree.add_command() or it'll double-register.
    await bot.add_cog(FactoryCog(bot))
