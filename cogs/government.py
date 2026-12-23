"""
cogs/government.py

Implements the server government (1.4):
  - /vote mayor <member>, /vote treasurer <member>  - Thursdays only
  - /government status [page]                      - four pages: who holds office,
                                                     fees and taxes, the Mayor's
                                                     projects, bonds and shares
  - /treasurer fee <machine> <multiplier>          - Treasurer only
  - /treasurer rate <fee-share|market-tax|exchange-tax> <percent>
  - /treasurer bondrate <percent>
  - /treasurer shares <count>                      - how many shares may exist (1.5.2)
  - /mayor fund <machine> <amount>                 - Mayor only
  - /mayor enhance <machine>
  - /mayor queue <machine> <multiplier>            - its queue limit, a multiple of the default (1.5.2)
  - /mayor slots <amount>
  - /mayor bonanza
  - /mayor bonds <amount>                          - open (or, at 0, withdraw) a bond sale
  - /mayor shares <quantity> [price]               - open (or, at 0, withdraw) a share sale
  - /mayor buyback <quantity> <max_price>          - buy listed shares back and retire them
  - /bonds buy <denomination>, /bonds holdings

Every rule and every currency movement lives in utils/government.py; this
file decides who may ask, how the answer looks, and when the background work
runs. The design, and the reasoning behind every number, is docs/government.md.

ADMINS HAVE NO SAY IN ANY OF IT. That was the design: /setup fee was removed so
the fees are the Treasurer's alone, /setup max_queue so the queue limits are the
Mayor's (1.5.2), and nothing here checks Manage Server.

THE HOURLY LOOP does four things, each touching only the servers it has to:
announces Thursday's vote (on Thursdays, to servers not yet told), counts a
finished vote (servers with votes waiting), pays bondholders (servers with a
non-empty repayment pool), and checks whether any frozen creditor has come
back while the bot was not watching. A finished vote is ALSO counted lazily by
any government command, so nobody acts on last week's result in the hour
after midnight.
"""
import logging
from typing import Callable, NamedTuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database.db import InsufficientQuantity
from data.materials import (
    BLAST_FURNACE_BATCH_SIZE,
    BONANZA_HOURS,
    MINING_SLOT_ENHANCEMENT_MULTIPLIER,
    QUEUE_MULTIPLIERS,
    enhancement_price,
    enhancement_speed,
)
from utils.betting import hours_until
from utils.db_helpers import (
    MACHINES,
    ensure_server_row,
    get_currency_balance,
    machine_fee,
    mining_slot_status,
    queue_room,
)
from utils.embeds import (
    GOVERNMENT_COLOR,
    MACHINE_DISPLAY,
    TABLE_HEADING_EMOJI,
    add_multi_field,
    footer_with,
    machine_display,
    make_embed,
    table_lines,
)
from utils.formatting import (
    DEFAULT_CURRENCY_EMOJI,
    format_currency,
    format_dragoncoin,
    format_exact_currency,
    format_exact_price,
    format_price,
    format_relative_timestamp,
    plural,
)
from utils.receipts import build_action_receipt, currency_line
from utils.government import (
    BOND_DENOMINATIONS_CENTS,
    FEE_MULTIPLIERS,
    MAX_BOND_RATE_PERCENT,
    EXCHANGE_TAX,
    FEE_SHARE,
    MARKET_TAX,
    MAYOR,
    OFFICE_LABELS,
    TREASURER,
    RATE_KINDS,
    RATE_LABELS,
    RATE_PERCENTS,
    SHARE_REVENUE_PERCENT,
    BonanzaQuote,
    GovernmentError,
    GovernmentStatus,
    announce_voting,
    bonanza_quote,
    bonds_held,
    buy_bond,
    buy_enhancement,
    cast_vote,
    count_election,
    frozen_holders,
    fund_machine,
    format_percent,
    fund_mining_slots,
    game_date,
    game_midnight,
    government_status,
    guilds_with_due_votes,
    guilds_with_repayments,
    member_left,
    member_returned,
    next_voting_day,
    open_bond_sale,
    outstanding_shares,
    pay_bondholders,
    prune_revenue_history,
    set_bond_rate,
    set_fee_multiplier,
    set_queue_multiplier,
    set_rate,
    start_bonanza,
    voting_open,
)
from utils.responses import respond
from utils.exchange import dragoncoin_cents
from utils.shares import (
    MAX_SHARES,
    buy_back_shares,
    open_share_sale,
    set_share_ceiling,
)

log = logging.getLogger("dragonhoard")

MACHINE_CHOICES = [
    app_commands.Choice(name=MACHINE_DISPLAY[machine][1], value=machine) for machine in MACHINES
]
# Strings rather than floats on the wire, so the value that reaches
# set_fee_multiplier is exactly one of FEE_MULTIPLIERS and not a float Discord
# round-tripped.
MULTIPLIER_CHOICES = [
    app_commands.Choice(name=f"x{multiplier:g}", value=str(multiplier)) for multiplier in FEE_MULTIPLIERS
]
# How many times its default the Mayor may make a machine's queue limit. Whole
# numbers, so these go over the wire as they are.
QUEUE_MULTIPLIER_CHOICES = [
    app_commands.Choice(name=f"x{multiplier}", value=multiplier) for multiplier in QUEUE_MULTIPLIERS
]
# Strings for the same reason the fee multipliers are, since 6.25 is one of them.
RATE_CHOICES = [
    app_commands.Choice(name=format_percent(percent), value=str(percent)) for percent in RATE_PERCENTS
]
# Named by the value itself, so the dropdown reads fee-share, market-tax and
# exchange-tax.
RATE_KIND_CHOICES = [app_commands.Choice(name=kind, value=kind) for kind in RATE_KINDS]
# What each rate is charged on, for the receipt when the Treasurer sets it.
RATE_APPLIES_TO = {
    FEE_SHARE: "every machine fee",
    MARKET_TAX: "every trade between players",
    EXCHANGE_TAX: "every DragonCoin exchange",
}
DENOMINATION_CHOICES = [
    app_commands.Choice(name=format_currency(cents / 100), value=cents)
    for cents in BOND_DENOMINATIONS_CENTS
]

# The most bonds /bonds holdings lists before summing up the rest as "and N
# more". A player can hold any number, and an embed over Discord's 6,000-
# character ceiling fails the whole message (docs/stylization.md);
# tests/test_government.py pins the worst case under it.
BOND_LINES_SHOWN = 20

# What one unit of each machine's fee buys, for the status page - the press
# charges per press-day and the blast furnace per batch.
FEE_UNITS = {"press": "press-day", "blast_furnace": f"batch of {BLAST_FURNACE_BATCH_SIZE}"}

# What each machine's queue limit counts in. Not FEE_UNITS: the press charges
# by the press-day but queues by the gem.
QUEUE_UNITS = {"blast_furnace": "batch"}


def _cents(cents: int, emoji: str | None) -> str:
    return format_currency(cents / 100, emoji)


def _units(cents: int) -> str:
    """A sum of cents as a bare figure, for a line whose heading already
    names the currency."""
    return format_price(cents / 100)


# ---------------------------------------------------------------------------
# /government status: four pages behind one dropdown (1.5.2)
# ---------------------------------------------------------------------------
#
# It was one page until the owner called it congested. Each page answers one
# question, and what is zero or at its default is left off (docs/stylization.md,
# "Pages on one status").


def _holder(user_id: int | None) -> str:
    return f"<@{user_id}>" if user_id else "*vacant*"


def _overview_page(embed: discord.Embed, status: GovernmentStatus, quote: BonanzaQuote, emoji: str):
    """Who is in charge, and whether anything is going on."""
    if voting_open():
        closes = int(game_midnight(next_voting_day()).timestamp()) + 24 * 3600
        election = f"🗳️ **Voting is open** until <t:{closes}:t> · `/vote mayor`, `/vote treasurer`"
    else:
        opens = int(game_midnight(next_voting_day()).timestamp())
        election = f"Next vote opens <t:{opens}:R>"
    embed.description = (
        f"**Mayor** {_holder(status.mayor)}\n"
        f"**Treasurer** {_holder(status.treasurer)}\n"
        f"{election}"
    )
    embed.add_field(name=f"Treasury · {emoji}", value=f"**{format_price(status.treasury)}**", inline=False)

    happening = []
    if quote.running_until:
        happening.append(
            f"🎉 **Server Bonanza** · double speed, ends {format_relative_timestamp(hours_until(quote.running_until))}"
        )
    if status.sale_cents:
        happening.append(
            f"💵 **Bonds for sale** · {_cents(status.sale_cents, emoji)} at {status.bond_rate_percent}% · `/bonds buy`"
        )
    if happening:
        embed.add_field(name="Happening now", value="\n".join(happening), inline=False)


def _fees_page(embed: discord.Embed, status: GovernmentStatus, quote: BonanzaQuote, emoji: str):
    """What things cost: everything the Treasurer sets but the bond rate."""
    embed.description = f"Set by the **Treasurer**, {_holder(status.treasurer)}"
    for kind, percent in (
        (FEE_SHARE, status.fee_share_percent),
        (MARKET_TAX, status.market_tax_percent),
        (EXCHANGE_TAX, status.exchange_tax_percent),
    ):
        embed.add_field(name=RATE_LABELS[kind], value=f"**{format_percent(percent)}**", inline=True)

    rows = table_lines([
        (MACHINE_DISPLAY[m][0], (MACHINE_DISPLAY[m][1], format_exact_price(machine_fee(m, status.multipliers[m]))))
        for m in MACHINES
    ])
    lines = []
    for m, row in zip(MACHINES, rows):
        line = f"{row}/{FEE_UNITS.get(m, 'item')}"
        if status.multipliers[m] != 1:
            line += f" · x{status.multipliers[m]:g}"
        lines.append(line)
    embed.add_field(name=f"Machine fees · {emoji}", value="\n".join(lines), inline=False)


def _projects_page(embed: discord.Embed, status: GovernmentStatus, quote: BonanzaQuote, emoji: str):
    """What the Mayor is building, and what the next step costs."""
    embed.description = f"Run by the **Mayor**, {_holder(status.mayor)}"
    embed.add_field(name=f"Treasury · {emoji}", value=f"**{format_price(status.treasury)}**", inline=True)
    if quote.running_until:
        ends = format_relative_timestamp(hours_until(quote.running_until))
        embed.add_field(name="Bonanza", value=f"🎉 **Running** · ends {ends}", inline=True)
    elif quote.available_from is not None:
        embed.add_field(name="Bonanza", value="Available once this server has a week of production", inline=True)
    else:
        embed.add_field(
            name=f"Bonanza · {emoji}",
            value=f"**{format_price(quote.price)}** for {BONANZA_HOURS} hours of double speed",
            inline=True,
        )

    # Speed is what the machine's enhancements multiply it by, and Enhance what
    # the next one costs - always a whole number (data/materials.py:
    # enhancement_price), so its ".00" is left off.
    rows = [(TABLE_HEADING_EMOJI, ("Machine", "Queue", "Speed", "Enhance"))]
    for m in MACHINES:
        level = status.enhancements[m]
        rows.append((MACHINE_DISPLAY[m][0], (
            MACHINE_DISPLAY[m][1],
            f"x{status.queue_multipliers[m]}",
            f"x{enhancement_speed(level):g}",
            f"{enhancement_price(level):,.0f}",
        )))
    embed.add_field(name=f"Machines · {emoji}", value="\n".join(table_lines(rows)), inline=False)


def _bonds_page(embed: discord.Embed, status: GovernmentStatus, quote: BonanzaQuote, emoji: str):
    """What the government owes, and what it is selling."""
    embed.add_field(
        name=f"Owed · {emoji}",
        value=f"`{_units(status.debt_cents)}` of `{_units(status.cap_cents)}` cap",
        inline=True,
    )
    embed.add_field(name="Bond rate", value=f"**{status.bond_rate_percent}%**", inline=True)
    if status.sale_cents:
        embed.add_field(
            name=f"For sale · {emoji}", value=f"**{_units(status.sale_cents)}** · `/bonds buy`", inline=True,
        )
    if status.repayment_pool > 0:
        embed.add_field(
            name=f"Repaying this hour · {emoji}", value=f"`{format_price(status.repayment_pool)}`", inline=True,
        )
    if status.frozen_debt_cents:
        embed.add_field(
            name=f"Frozen · {emoji}",
            value=f"`{_units(status.frozen_debt_cents)}` owed to members who left",
            inline=True,
        )
    if status.share_ceiling or status.shares_outstanding:
        embed.add_field(
            name="Shares",
            value=f"`{status.shares_outstanding:,}` of `{status.share_ceiling:,}` · "
                  f"{SHARE_REVENUE_PERCENT:g}% of revenue each · `/shares status`",
            inline=False,
        )


class StatusPage(NamedTuple):
    label: str
    emoji: str
    summary: str  # one line, shown under the dropdown option (<= 100 chars)
    build: Callable[[discord.Embed, GovernmentStatus, BonanzaQuote, str], None]


STATUS_PAGES: dict[str, StatusPage] = {
    "overview": StatusPage("Overview", "🏛️", "Who's in office, the next vote and the treasury", _overview_page),
    "fees": StatusPage("Fees & Taxes", "🏷️", "What machines, trades and exchanges cost", _fees_page),
    "projects": StatusPage("Projects", "🏗️", "Queue limits, machine enhancements and the Bonanza", _projects_page),
    "bonds": StatusPage("Bonds & Shares", "📈", "What the government owes and sells", _bonds_page),
}
DEFAULT_STATUS_PAGE = "overview"
STATUS_PAGE_CHOICES = [app_commands.Choice(name=page.label, value=key) for key, page in STATUS_PAGES.items()]

# How long the page dropdown stays clickable - the same as /help's
# (cogs/manual.py).
VIEW_TIMEOUT_SECONDS = 180


async def build_status_page(db, guild: discord.Guild | None, guild_id: int, key: str) -> discord.Embed:
    """One page of /government status, from figures read now."""
    status = await government_status(db, guild_id)
    quote = await bonanza_quote(db, guild_id)
    page = STATUS_PAGES[key]
    embed = make_embed(page.label, GOVERNMENT_COLOR)
    if guild is not None:
        embed.set_author(name=f"🏛️ Government • {guild.name}")
    page.build(embed, status, quote, status.currency_emoji or DEFAULT_CURRENCY_EMOJI)
    return embed


def _page_options(current: str) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(
            label=page.label, value=key, description=page.summary, emoji=page.emoji, default=key == current,
        )
        for key, page in STATUS_PAGES.items()
    ]


class GovernmentStatusView(discord.ui.View):
    """The page dropdown, which works the way /help's does (cogs/manual.py:
    ManualView). Turning a page reads the figures again, so a page is never
    older than the click that opened it."""

    def __init__(self, db, page_key: str, user_id: int):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.db = db
        self.user_id = user_id
        # Set by the command once the reply exists; on_timeout needs it to
        # reach back and strip the dropdown off the message.
        self.origin: discord.Interaction | None = None

        self.page_select = discord.ui.Select(options=_page_options(page_key))
        self.page_select.callback = self._on_select
        self.add_item(self.page_select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """On a server with public replies everyone can see the page, so make
        sure only the person who opened it can turn it."""
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "That menu isn't yours - run `/government status` to open your own.",
                ephemeral=True,
            )
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction):
        key = self.page_select.values[0]
        embed = await build_status_page(self.db, interaction.guild, interaction.guild_id, key)
        self.page_select.options = _page_options(key)
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_timeout(self):
        if self.origin is None:
            return
        try:
            await self.origin.edit_original_response(view=None)
        except discord.HTTPException:
            # The message was dismissed or the interaction token expired -
            # either way there's no dropdown left to tidy up.
            pass


class GovernmentCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = bot.db
        self.government_loop.start()

    def cog_unload(self):
        self.government_loop.cancel()

    vote_group = app_commands.Group(name="vote", description="Vote in this server's Thursday election")
    government_group = app_commands.Group(name="government", description="This server's Mayor, Treasurer and treasury")
    treasurer_group = app_commands.Group(name="treasurer", description="The Treasurer's settings (Treasurer only)")
    mayor_group = app_commands.Group(name="mayor", description="The Mayor's projects (Mayor only)")
    bonds_group = app_commands.Group(name="bonds", description="Lend this server currency and be repaid out of its revenue")

    # -----------------------------------------------------------------------
    # Membership, and the lazy count
    # -----------------------------------------------------------------------

    def _membership_check(self, guild: discord.Guild | None):
        """An is_member callable for count_election, or None when the guild
        isn't reachable. The member cache is off (bot.py), so this asks the
        gateway. An error other than "not a member" counts as present: a
        Discord hiccup must not cost somebody an office they won."""
        if guild is None:
            return None

        async def is_member(user_id: int) -> bool:
            try:
                await guild.fetch_member(user_id)
                return True
            except discord.NotFound:
                return False
            except discord.HTTPException:
                return True

        return is_member

    async def _count_if_due(self, guild: discord.Guild | None, guild_id: int):
        try:
            await count_election(self.db, guild_id, is_member=self._membership_check(guild))
        except Exception:
            # A failed count is retried by the next command or the next loop
            # tick; it is not worth failing the command that happened to
            # trigger it.
            log.exception("Counting the election in guild %s failed.", guild_id)

    async def _refuse(self, interaction: discord.Interaction, message: str):
        await interaction.response.send_message(message, ephemeral=True)

    async def _currency_emoji(self, guild_id: int) -> str | None:
        row = await self.db.fetchone(
            "SELECT currency_emoji FROM server_config WHERE guild_id = ?", (guild_id,)
        )
        return row["currency_emoji"] if row else None

    # -----------------------------------------------------------------------
    # /vote
    # -----------------------------------------------------------------------

    async def _vote(self, interaction: discord.Interaction, office: str, member: discord.Member):
        await ensure_server_row(self.db, interaction.guild_id)
        await self._count_if_due(interaction.guild, interaction.guild_id)
        try:
            async with self.db.transaction() as tx:
                await cast_vote(
                    tx, interaction.guild_id, office, interaction.user.id, member.id,
                    candidate_is_bot=member.bot,
                )
        except GovernmentError as exc:
            await self._refuse(interaction, str(exc))
            return
        closes = int(game_midnight(next_voting_day()).timestamp()) + 24 * 3600
        embed = build_action_receipt(
            "🗳️ Vote Cast", GOVERNMENT_COLOR,
            f"You voted for {member.mention} as **{OFFICE_LABELS[office]}**. "
            f"Voting closes <t:{closes}:R>.",
            [],
            footer_note="only your latest vote counts",
        )
        await respond(interaction, self.db, embed=embed)

    @vote_group.command(name="mayor", description="Vote for this server's Mayor (Thursdays only)")
    @app_commands.describe(member="Who should be Mayor - anyone but you")
    async def vote_mayor(self, interaction: discord.Interaction, member: discord.Member):
        await self._vote(interaction, MAYOR, member)

    @vote_group.command(name="treasurer", description="Vote for this server's Treasurer (Thursdays only)")
    @app_commands.describe(member="Who should be Treasurer - anyone but you")
    async def vote_treasurer(self, interaction: discord.Interaction, member: discord.Member):
        await self._vote(interaction, TREASURER, member)

    # -----------------------------------------------------------------------
    # /government status
    # -----------------------------------------------------------------------

    @government_group.command(name="status", description="Who holds office, fees and taxes, projects, bonds and shares")
    @app_commands.describe(page="Go straight to one page - leave blank for the overview")
    @app_commands.choices(page=STATUS_PAGE_CHOICES)
    async def government_status_command(
        self, interaction: discord.Interaction, page: app_commands.Choice[str] | None = None,
    ):
        await ensure_server_row(self.db, interaction.guild_id)
        await self._count_if_due(interaction.guild, interaction.guild_id)
        key = page.value if page else DEFAULT_STATUS_PAGE
        view = GovernmentStatusView(self.db, key, interaction.user.id)
        embed = await build_status_page(self.db, interaction.guild, interaction.guild_id, key)
        await respond(interaction, self.db, embed=embed, view=view)
        view.origin = interaction

    # -----------------------------------------------------------------------
    # /treasurer
    # -----------------------------------------------------------------------

    async def _treasurer_action(self, interaction: discord.Interaction, action, title: str, summary: str):
        await ensure_server_row(self.db, interaction.guild_id)
        await self._count_if_due(interaction.guild, interaction.guild_id)
        try:
            async with self.db.transaction() as tx:
                await action(tx)
        except GovernmentError as exc:
            await self._refuse(interaction, str(exc))
            return
        embed = build_action_receipt(title, GOVERNMENT_COLOR, summary, [])
        await respond(interaction, self.db, embed=embed)

    @treasurer_group.command(name="fee", description="Set a machine's fee as a multiple of its default (once a day)")
    @app_commands.describe(machine="Which machine", multiplier="Its fee as a multiple of the default")
    @app_commands.choices(machine=MACHINE_CHOICES, multiplier=MULTIPLIER_CHOICES)
    async def treasurer_fee(
        self, interaction: discord.Interaction,
        machine: app_commands.Choice[str], multiplier: app_commands.Choice[str],
    ):
        value = float(multiplier.value)
        emoji = await self._currency_emoji(interaction.guild_id)
        await self._treasurer_action(
            interaction,
            lambda tx: set_fee_multiplier(tx, interaction.guild_id, interaction.user.id, machine.value, value),
            "🏛️ Fee Set",
            f"{machine_display(machine.value)} now charges "
            f"**{format_exact_currency(machine_fee(machine.value, value), emoji)}** per "
            f"{FEE_UNITS.get(machine.value, 'item')} (x{value:g}).",
        )

    @treasurer_group.command(
        name="rate", description="Set the Fee Share, Market Tax or Exchange Tax (each once a day)"
    )
    @app_commands.describe(
        kind="fee-share: machine fees. market-tax: player trades. exchange-tax: DragonCoin exchanges",
        percent="Exchange Tax is added when buying DragonCoin; the rest come out of what is paid",
    )
    @app_commands.choices(kind=RATE_KIND_CHOICES, percent=RATE_CHOICES)
    async def treasurer_rate(
        self, interaction: discord.Interaction,
        kind: app_commands.Choice[str], percent: app_commands.Choice[str],
    ):
        value = float(percent.value)
        what = RATE_APPLIES_TO[kind.value]
        await self._treasurer_action(
            interaction,
            lambda tx: set_rate(tx, interaction.guild_id, interaction.user.id, kind.value, value),
            f"🏛️ {RATE_LABELS[kind.value]} Set",
            f"The {RATE_LABELS[kind.value]} is now **{format_percent(value)}** of {what}.",
        )

    @treasurer_group.command(name="bondrate", description="Set the premium new bonds repay (once a day)")
    @app_commands.describe(percent=f"0-{MAX_BOND_RATE_PERCENT}%, paid once on top of what a bond cost")
    async def treasurer_bondrate(
        self, interaction: discord.Interaction,
        percent: app_commands.Range[int, 0, MAX_BOND_RATE_PERCENT],
    ):
        await self._treasurer_action(
            interaction,
            lambda tx: set_bond_rate(tx, interaction.guild_id, interaction.user.id, percent),
            "🏛️ Bond Rate Set",
            f"New bonds repay **{percent}%** on top of what they cost.",
        )

    @treasurer_group.command(name="shares", description="Set how many of this server's shares may exist (once a day)")
    @app_commands.describe(count=f"0-{MAX_SHARES}. Lowering it stops new sales and cancels no shares")
    async def treasurer_shares(
        self, interaction: discord.Interaction, count: app_commands.Range[int, 0, MAX_SHARES],
    ):
        await self._treasurer_action(
            interaction,
            lambda tx: set_share_ceiling(tx, interaction.guild_id, interaction.user.id, count),
            "🏛️ Share Limit Set",
            f"Up to **{count:,}** {plural('share', count)} of this server may exist, each owed "
            f"{SHARE_REVENUE_PERCENT:g}% of its revenue.",
        )

    # -----------------------------------------------------------------------
    # /mayor
    # -----------------------------------------------------------------------

    async def _mayor_action(self, interaction: discord.Interaction, action):
        """Runs `action(tx)` as the Mayor. It returns (title, summary, spent,
        fields): what the receipt says, what it took from the treasury (None
        for a project that spends nothing), and any further fields. The spend
        is shown with what the treasury holds afterwards, read in the same
        transaction."""
        await ensure_server_row(self.db, interaction.guild_id)
        await self._count_if_due(interaction.guild, interaction.guild_id)
        emoji = await self._currency_emoji(interaction.guild_id)
        try:
            async with self.db.transaction() as tx:
                title, summary, spent, fields = await action(tx)
                row = await tx.fetchone(
                    "SELECT treasury FROM server_config WHERE guild_id = ?", (interaction.guild_id,)
                )
        except GovernmentError as exc:
            await self._refuse(interaction, str(exc))
            return
        if spent is not None:
            fields = [(
                "Spent",
                currency_line(spent, row["treasury"], emoji, gained=False, after_label="left in the treasury"),
            )] + fields
        embed = build_action_receipt(title, GOVERNMENT_COLOR, summary, fields)
        await respond(interaction, self.db, embed=embed)

    @mayor_group.command(name="fund", description="Pay treasury money into a machine's upgrade fund")
    @app_commands.describe(machine="Which machine", amount="How much of the treasury to spend")
    @app_commands.choices(machine=MACHINE_CHOICES)
    async def mayor_fund(
        self, interaction: discord.Interaction,
        machine: app_commands.Choice[str], amount: app_commands.Range[float, 0.01],
    ):
        async def action(tx):
            level = await fund_machine(tx, interaction.guild_id, interaction.user.id, machine.value, amount)
            return (
                "🏛️ Machine Funded",
                f"Funded the {machine_display(machine.value)}, now at level **{level:,}**.",
                amount, [],
            )

        await self._mayor_action(interaction, action)

    @mayor_group.command(name="enhance", description="Buy a machine an Infrastructure Enhancement - double its speed and queue cap")
    @app_commands.describe(machine="Which machine")
    @app_commands.choices(machine=MACHINE_CHOICES)
    async def mayor_enhance(self, interaction: discord.Interaction, machine: app_commands.Choice[str]):
        emoji = await self._currency_emoji(interaction.guild_id)

        async def action(tx):
            level, price = await buy_enhancement(tx, interaction.guild_id, interaction.user.id, machine.value)
            return (
                "🏛️ Enhancement Bought",
                f"{machine_display(machine.value)} is at enhancement **{level:,}**: "
                f"**x{enhancement_speed(level):g}** the speed and queue cap its own level gives it.",
                price,
                [("Next enhancement", format_currency(enhancement_price(level), emoji))],
            )

        await self._mayor_action(interaction, action)

    @mayor_group.command(name="queue", description="Set a machine's queue limit as a multiple of its default (once a day)")
    @app_commands.describe(machine="Which machine", multiplier="Its queue limit as a multiple of the default")
    @app_commands.choices(machine=MACHINE_CHOICES, multiplier=QUEUE_MULTIPLIER_CHOICES)
    async def mayor_queue(
        self, interaction: discord.Interaction,
        machine: app_commands.Choice[str], multiplier: app_commands.Choice[int],
    ):
        async def action(tx):
            await set_queue_multiplier(
                tx, interaction.guild_id, interaction.user.id, machine.value, multiplier.value
            )
            # Read back through queue_room, so the receipt quotes the limit
            # players will actually be held to.
            room = await queue_room(tx, interaction.guild_id, interaction.user.id, machine.value, 0)
            unit = QUEUE_UNITS.get(machine.value, "item")
            return (
                "🏛️ Queue Limit Set",
                f"Each player can now queue **{room.effective:,}** {plural(unit, room.effective)} on the "
                f"{machine_display(machine.value)} (x{multiplier.value}: {room.base:,} per machine level).",
                None, [],
            )

        await self._mayor_action(interaction, action)

    @mayor_group.command(name="slots", description=f"Mining Slot Enhancement - every 1 spent counts {MINING_SLOT_ENHANCEMENT_MULTIPLIER} toward mining slots")
    @app_commands.describe(amount="How much of the treasury to spend")
    async def mayor_slots(self, interaction: discord.Interaction, amount: app_commands.Range[float, 0.01]):
        emoji = await self._currency_emoji(interaction.guild_id)

        async def action(tx):
            credit = await fund_mining_slots(tx, interaction.guild_id, interaction.user.id, amount)
            slots = await mining_slot_status(tx, interaction.guild_id)
            return (
                "🏛️ Mining Slots Funded",
                f"Bought **{format_currency(credit, emoji)}** of mining slot progress.",
                amount,
                [(
                    "Mining slots",
                    f"{format_currency(slots.progress, emoji)} / "
                    f"{format_currency(slots.next_threshold, emoji)} to the next · "
                    f"**{slots.slots:,}** per player",
                )],
            )

        await self._mayor_action(interaction, action)

    @mayor_group.command(name="bonanza", description="Start a Server Bonanza - 48 hours of double-speed drills and machines")
    async def mayor_bonanza(self, interaction: discord.Interaction):
        async def action(tx):
            quote = await start_bonanza(tx, interaction.guild_id, interaction.user.id)
            return (
                "🎉 Bonanza Started",
                "Every drill and machine here runs at double speed until "
                f"{format_relative_timestamp(BONANZA_HOURS)}.",
                quote.price, [],
            )

        await self._mayor_action(interaction, action)

    @mayor_group.command(name="bonds", description="Put bonds up for sale, replacing any sale open (0 withdraws it)")
    @app_commands.describe(amount="The total to raise, in whole currency units")
    async def mayor_bonds(self, interaction: discord.Interaction, amount: app_commands.Range[int, 0]):
        emoji = await self._currency_emoji(interaction.guild_id)

        async def action(tx):
            await open_bond_sale(tx, interaction.guild_id, interaction.user.id, amount * 100)
            if not amount:
                return "🏛️ Bond Sale Withdrawn", "No bonds are for sale now.", None, []
            status = await government_status(tx, interaction.guild_id)
            return (
                "🏛️ Bonds Offered",
                f"**{format_currency(amount, emoji)}** of bonds are for sale at a "
                f"**{status.bond_rate_percent}%** premium. Players buy them with `/bonds buy`.",
                None, [],
            )

        await self._mayor_action(interaction, action)

    @mayor_group.command(name="shares", description="Put new shares up for sale for DragonCoin, replacing any sale (0 withdraws it)")
    @app_commands.describe(
        quantity="How many new shares, within the Treasurer's limit",
        price="DragonCoin per share, to the nearest 0.01. Needed unless withdrawing",
    )
    async def mayor_shares(
        self, interaction: discord.Interaction,
        quantity: app_commands.Range[int, 0], price: float | None = None,
    ):
        price_cents = dragoncoin_cents(price) if price is not None else 0
        if quantity and price_cents < 1:
            await self._refuse(interaction, "Give a price of at least 0.01 DragonCoin a share.")
            return

        async def action(tx):
            await open_share_sale(tx, interaction.guild_id, interaction.user.id, quantity, price_cents)
            if not quantity:
                return "🏛️ Share Sale Withdrawn", "No shares are for sale now.", None, []
            return (
                "🏛️ Shares Offered",
                f"**{quantity:,}** new {plural('share', quantity)} for sale at {format_dragoncoin(price_cents)} each. "
                "Members buy them with `/shares buy`; the DragonCoin goes to the treasury.",
                None, [],
            )

        await self._mayor_action(interaction, action)

    @mayor_group.command(name="buyback", description="Buy listed shares back with treasury money and retire them")
    @app_commands.describe(
        quantity="The most shares to buy back",
        max_price="The most DragonCoin to pay per share, to the nearest 0.01",
    )
    async def mayor_buyback(
        self, interaction: discord.Interaction,
        quantity: app_commands.Range[int, 1], max_price: float,
    ):
        max_cents = dragoncoin_cents(max_price)
        if max_cents < 1:
            await self._refuse(interaction, "Give a price of at least 0.01 DragonCoin a share.")
            return

        async def action(tx):
            bought = await buy_back_shares(tx, interaction.guild_id, interaction.user.id, quantity, max_cents)
            retired = sum(fill.quantity for fill in bought.fills)
            return (
                "🏛️ Shares Bought Back",
                f"Bought back and retired **{retired:,}** {plural('share', retired)}. "
                f"{await outstanding_shares(tx, interaction.guild_id):,} remain.",
                bought.cost, [],
            )

        await self._mayor_action(interaction, action)

    # -----------------------------------------------------------------------
    # /bonds
    # -----------------------------------------------------------------------

    @bonds_group.command(name="buy", description="Buy a bond from the Mayor's sale")
    @app_commands.describe(denomination="How much to lend")
    @app_commands.choices(denomination=DENOMINATION_CHOICES)
    async def bonds_buy(self, interaction: discord.Interaction, denomination: app_commands.Choice[int]):
        await ensure_server_row(self.db, interaction.guild_id)
        await self._count_if_due(interaction.guild, interaction.guild_id)
        emoji = await self._currency_emoji(interaction.guild_id)
        try:
            async with self.db.transaction() as tx:
                bond = await buy_bond(tx, interaction.guild_id, interaction.user.id, denomination.value)
                balance = await get_currency_balance(tx, interaction.guild_id, interaction.user.id)
        except (GovernmentError, InsufficientQuantity) as exc:
            await self._refuse(interaction, str(exc))
            return
        embed = build_action_receipt(
            "🏛️ Bond Bought", GOVERNMENT_COLOR,
            f"You lent the server **{_cents(bond.principal_cents, emoji)}**.",
            [
                ("Lent", currency_line(bond.principal_cents / 100, balance, emoji, gained=False)),
                ("Repays", f"{_cents(bond.owed_cents, emoji)} · {bond.rate_percent}% on top, hourly from revenue"),
            ],
            footer_note="/bonds holdings shows what is still owed",
        )
        await respond(interaction, self.db, embed=embed)

    @bonds_group.command(name="holdings", description="The bonds this server still owes you")
    async def bonds_holdings(self, interaction: discord.Interaction):
        await ensure_server_row(self.db, interaction.guild_id)
        cfg = await self.db.fetchone(
            "SELECT currency_emoji, bond_sale_cents, bond_rate_percent FROM server_config WHERE guild_id = ?",
            (interaction.guild_id,),
        )
        emoji = cfg["currency_emoji"] or DEFAULT_CURRENCY_EMOJI
        # Only bonds still owed, oldest first - the order they are repaid in.
        bonds = await bonds_held(self.db, interaction.guild_id, interaction.user.id)

        # Laid out the way a machine status page is (docs/stylization.md): the
        # author line says whose bonds, the title is what the server owes this
        # player, the description is the bond being repaid now, and the fields
        # are figures. The title carries no currency emoji because a custom one
        # renders as raw markup there; the field headings name it instead.
        owed = sum(bond["remaining_cents"] for bond in bonds)
        embed = make_embed(
            f"{_units(owed)} owed to you" if bonds else "Nothing owed to you", GOVERNMENT_COLOR,
        )
        if interaction.guild is not None:
            embed.set_author(name=f"🏛️ Bonds • {interaction.guild.name}")

        repaying = next((bond for bond in bonds if not bond["frozen"]), None)
        if repaying is not None:
            embed.description = (
                f"Repaying `#{repaying['bond_id']}` · "
                f"**{_cents(repaying['remaining_cents'], emoji)}** to go"
            )
        if bonds:
            # The id leads in code format, as /market entries' rows do.
            lines = [
                f"`#{bond['bond_id']}` lent `{_units(bond['principal_cents'])}` · "
                f"`{_units(bond['remaining_cents'])}` of `{_units(bond['owed_cents'])}`"
                + (" ◀ repaying" if bond is repaying else "")
                + (" · frozen" if bond["frozen"] else "")
                for bond in bonds[:BOND_LINES_SHOWN]
            ]
            if len(bonds) > BOND_LINES_SHOWN:
                lines.append(f"and {len(bonds) - BOND_LINES_SHOWN} more")
            add_multi_field(embed, f"Your bonds · {emoji}", lines)

        if cfg["bond_sale_cents"]:
            embed.add_field(
                name=f"For sale · {emoji}", value=f"**{_units(cfg['bond_sale_cents'])}**", inline=True,
            )
            embed.add_field(name="Bond rate", value=f"{cfg['bond_rate_percent']}%", inline=True)
        embed.set_footer(text=footer_with(
            "/bonds buy lends more" if cfg["bond_sale_cents"] else "/help Government explains bonds"
        ))
        await respond(interaction, self.db, embed=embed)

    # -----------------------------------------------------------------------
    # Members leaving and returning
    # -----------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        # Raw rather than on_member_remove: the member cache is off (bot.py),
        # and the raw event fires whether or not the member was cached.
        async with self.db.transaction() as tx:
            await member_left(tx, payload.guild_id, payload.user.id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        async with self.db.transaction() as tx:
            await member_returned(tx, member.guild.id, member.id)

    # -----------------------------------------------------------------------
    # The hourly loop
    # -----------------------------------------------------------------------

    @tasks.loop(hours=1)
    async def government_loop(self):
        """One pass of the hourly work. Every step is per server and guarded on
        its own: an unhandled exception would stop a tasks.loop for good, and
        one server's bad row must not stop every other server's bondholders
        being paid."""
        if voting_open():
            rows = await self.db.fetchall(
                "SELECT guild_id FROM server_config WHERE bot_present = 1 "
                "AND (election_announced IS NULL OR election_announced != ?)",
                (game_date(),),
            )
            for row in rows:
                await self._guarded("announcing the vote", row["guild_id"], self._announce, row["guild_id"])

        for guild_id in await guilds_with_due_votes(self.db):
            await self._count_if_due(self.bot.get_guild(guild_id), guild_id)

        for guild_id in await guilds_with_repayments(self.db):
            await self._guarded("paying bondholders", guild_id, self._pay, guild_id)

        # A creditor who rejoined while the bot was offline never produced an
        # on_member_join; ask Discord. Frozen bonds are rare, so this is a
        # handful of requests at most.
        for guild_id, holder_id in await frozen_holders(self.db):
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                await guild.fetch_member(holder_id)
            except discord.HTTPException:
                continue
            await self._guarded("unfreezing bonds", guild_id, self._unfreeze, guild_id, holder_id)

        await prune_revenue_history(self.db)

    async def _guarded(self, what: str, guild_id: int, step, *args):
        try:
            await step(*args)
        except Exception:
            log.exception("Government loop: %s in guild %s failed.", what, guild_id)

    async def _announce(self, guild_id: int):
        async with self.db.transaction() as tx:
            await announce_voting(tx, guild_id)

    async def _pay(self, guild_id: int):
        async with self.db.transaction() as tx:
            await pay_bondholders(tx, guild_id)

    async def _unfreeze(self, guild_id: int, holder_id: int):
        async with self.db.transaction() as tx:
            await member_returned(tx, guild_id, holder_id)

    @government_loop.before_loop
    async def before_government_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(GovernmentCog(bot))
