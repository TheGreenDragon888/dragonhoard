"""
Tests for the server government (utils/government.py, docs/government.md)
against a real database.

SupplyTests is the class that matters. Everything else pins a rule a player
would notice; that one pins the promise the design rests on - that the
government changes WHEN fees are burned, not how much, apart from the bond
premium - and it is the failure that would be silent.
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from discord import app_commands

from cogs.furnace import FurnaceCog
from cogs.government import STATUS_PAGES, GovernmentCog
from database.db import Database
from data.materials import (
    BONANZA_HOURS,
    BONANZA_MINIMUM_PRICE,
    ENHANCEMENT_PRICE_BASE,
    ENHANCEMENT_PRICE_STEP,
    furnace_rate,
    mining_slot_threshold,
)
from utils.db_helpers import (
    MACHINES,
    adjust_currency_balance,
    adjust_user_quantity,
    ensure_user_row,
    circulating_currency_for,
    ensure_server_row,
    get_currency_balance,
    get_user_quantity,
    machine_fee,
    machine_fee_rate,
    machine_speed_level,
    mining_slot_status,
    queue_room,
    sqlite_timestamp,
)
from utils.government import (
    BOND_DENOMINATIONS_CENTS,
    FEE_MULTIPLIERS,
    EXCHANGE_TAX,
    FEE_SHARE,
    MARKET_TAX,
    MAYOR,
    TREASURER,
    RATE_PERCENTS,
    SHARE_REVENUE_PERCENT,
    GovernmentError,
    announce_voting,
    bonanza_quote,
    bond_owed_cents,
    buy_bond,
    buy_enhancement,
    cast_vote,
    charge_machine_fee,
    count_election,
    debt_cap_cents,
    decide,
    due_voting_day,
    fund_machine,
    fund_mining_slots,
    government_status,
    member_left,
    member_returned,
    open_bond_sale,
    outstanding_debt_cents,
    pay_bondholders,
    repaid_bonds_notice,
    set_bond_rate,
    set_fee_multiplier,
    set_queue_multiplier,
    market_tax_units,
    pay_market_seller,
    set_rate,
    start_bonanza,
    revenue_collected,
    voting_open,
)
from utils.embeds import MACHINE_DISPLAY
from utils.formatting import format_currency
from utils.notifications import fetch_unseen_personal, mark_personal_seen

GUILD = 7070
MAYOR_ID = 101
TREASURER_ID = 102
ALICE = 111
BOB = 222
CARA = 333
DAVE = 444

# Thursday 2026-09-24, noon and one in the afternoon on the game clock
# (America/Phoenix, UTC-7 all year), and the Friday after it.
THURSDAY = datetime(2026, 9, 24, 19, 0, tzinfo=timezone.utc)
FRIDAY = datetime(2026, 9, 25, 16, 0, tzinfo=timezone.utc)
WEDNESDAY = datetime(2026, 9, 23, 19, 0, tzinfo=timezone.utc)

STARTING_BALANCE = 1_000.0


class _GovernmentTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._dir.name) / "test.db"))
        await self.db.init_schema()
        await ensure_server_row(self.db, GUILD)
        for user in (MAYOR_ID, TREASURER_ID, ALICE, BOB, CARA, DAVE):
            await adjust_currency_balance(self.db, GUILD, user, STARTING_BALANCE)
        await self.db.execute(
            "UPDATE server_config SET mayor_id = ?, treasurer_id = ? WHERE guild_id = ?",
            (MAYOR_ID, TREASURER_ID, GUILD),
        )

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def cfg(self):
        return await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (GUILD,))

    async def set(self, **columns):
        assignments = ", ".join(f"{column} = ?" for column in columns)
        await self.db.execute(
            f"UPDATE server_config SET {assignments} WHERE guild_id = ?",
            (*columns.values(), GUILD),
        )

    async def fee(self, amount, user=ALICE, machine="furnace", now=None):
        async with self.db.transaction() as tx:
            await charge_machine_fee(tx, GUILD, user, machine, amount, now)

    async def record_revenue_days_ago(self, amount, days, now=THURSDAY):
        """Revenue collected `days` game days before `now`, without the fee."""
        day = (now.astimezone(timezone(timedelta(hours=-7))).date() - timedelta(days=days)).isoformat()
        await self.db.execute(
            "INSERT INTO government_tax_daily (guild_id, day, amount) VALUES (?, ?, ?) "
            "ON CONFLICT (guild_id, day) DO UPDATE SET amount = amount + excluded.amount",
            (GUILD, day, amount),
        )

    async def open_sale(self, cents, cap=10_000.0, now=THURSDAY):
        """Room for the sale under the debt cap, then the sale."""
        await self.record_revenue_days_ago(cap, 1, now)
        async with self.db.transaction() as tx:
            await open_bond_sale(tx, GUILD, MAYOR_ID, cents, now)

    async def buy(self, user, cents, now=THURSDAY):
        async with self.db.transaction() as tx:
            return await buy_bond(tx, GUILD, user, cents, now)

    async def place_drill(self, owner, placed_at):
        await self.db.execute(
            "INSERT INTO drills (guild_id, owner_id, drill_type, placed_at) VALUES (?, ?, 'iron_drill', ?)",
            (GUILD, owner, sqlite_timestamp(placed_at)),
        )

    async def ledger(self, days_ago, value, now):
        await self.db.execute(
            "INSERT INTO production_ledger (guild_id, occurred_at, source, material_id, quantity, "
            "output_value, input_value) VALUES (?, ?, 'mining', 'iron_ore', 1, ?, 0)",
            (GUILD, sqlite_timestamp(now - timedelta(days=days_ago)), value),
        )


class FeeShareTests(_GovernmentTestCase):
    async def test_an_untaxed_fee_is_burned_and_banked_whole(self):
        await self.fee(2.0)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["currency_burned_total"], 2.0)
        self.assertAlmostEqual(cfg["furnace_fees_collected"], 2.0)
        self.assertEqual(cfg["treasury"], 0.0)

    async def test_the_fee_share_is_held_not_burned_and_levels_nothing(self):
        await self.set(tax_percent=25)
        await self.fee(4.0, now=THURSDAY)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["currency_burned_total"], 3.0)
        self.assertAlmostEqual(cfg["furnace_fees_collected"], 3.0)
        self.assertAlmostEqual(cfg["treasury"], 1.0)
        self.assertAlmostEqual(await revenue_collected(self.db, GUILD, 1, THURSDAY + timedelta(days=1)), 1.0)

    async def test_a_full_fee_share_burns_and_banks_exactly_nothing(self):
        await self.set(tax_percent=100)
        await self.fee(0.01)
        cfg = await self.cfg()
        self.assertEqual(cfg["currency_burned_total"], 0.0)
        self.assertEqual(cfg["furnace_fees_collected"], 0.0)
        self.assertAlmostEqual(cfg["treasury"], 0.01)

    async def test_held_fee_share_still_counts_as_circulating(self):
        before = await circulating_currency_for(self.db, GUILD)
        await self.set(tax_percent=50)
        await self.fee(10.0)
        after = await circulating_currency_for(self.db, GUILD)
        # Only the burned half has left the economy.
        self.assertAlmostEqual(before - after, 5.0)

    async def test_an_unaffordable_fee_takes_nothing(self):
        await self.set(tax_percent=50)
        with self.assertRaises(Exception):
            await self.fee(STARTING_BALANCE + 1)
        cfg = await self.cfg()
        self.assertEqual(cfg["treasury"], 0.0)
        self.assertEqual(await get_currency_balance(self.db, GUILD, ALICE), STARTING_BALANCE)

    async def test_the_fee_is_the_default_times_the_multiplier(self):
        default = await machine_fee_rate(self.db, GUILD, "press")
        await self.set(press_fee_multiplier=4.0)
        self.assertAlmostEqual(await machine_fee_rate(self.db, GUILD, "press"), default * 4)

    async def test_a_sub_cent_fee_is_collected_split_and_banked_in_full(self):
        # x0.625 on the furnace is 0.625 of a cent an item; nothing may round
        # it to a whole cent on the way through.
        await self.set(furnace_fee_multiplier=0.625, tax_percent=20)
        rate = await machine_fee_rate(self.db, GUILD, "furnace")
        self.assertAlmostEqual(rate, 0.00625)
        for _ in range(3):
            await self.fee(rate * 7, now=THURSDAY)
        total = rate * 21
        cfg = await self.cfg()
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, ALICE), STARTING_BALANCE - total)
        self.assertAlmostEqual(cfg["treasury"], total * 0.2)
        self.assertAlmostEqual(cfg["currency_burned_total"], total * 0.8)
        self.assertAlmostEqual(cfg["furnace_fees_collected"], total * 0.8)


class FeeLadderTests(unittest.TestCase):
    def test_every_raise_has_an_exact_inverse_cut(self):
        for multiplier in FEE_MULTIPLIERS:
            with self.subTest(multiplier=multiplier):
                self.assertIn(1 / multiplier, FEE_MULTIPLIERS)

    def test_the_small_steps_compose_into_a_doubling(self):
        self.assertEqual(1.25 * 1.6, 2.0)
        self.assertEqual(0.8 * 0.625, 0.5)

    def test_the_ladder_is_ascending_and_centred_on_the_default(self):
        self.assertEqual(list(FEE_MULTIPLIERS), sorted(FEE_MULTIPLIERS))
        self.assertEqual(FEE_MULTIPLIERS[len(FEE_MULTIPLIERS) // 2], 1.0)


class RateLadderTests(unittest.TestCase):
    def test_it_is_the_fee_ladder_times_ten_between_off_and_all(self):
        # The ladder the design chose: x1 sits at 10%, and 0% and 100% bound it.
        self.assertEqual(
            RATE_PERCENTS, (0.0,) + tuple(m * 10 for m in FEE_MULTIPLIERS) + (100.0,)
        )
        self.assertEqual(list(RATE_PERCENTS), sorted(RATE_PERCENTS))

    def test_the_middle_steps_have_exact_inverses_around_ten(self):
        for percent in RATE_PERCENTS:
            if 5 <= percent <= 20:
                with self.subTest(percent=percent):
                    self.assertIn(100 / percent, RATE_PERCENTS)

    def test_the_seller_and_the_tax_add_back_to_the_price(self):
        for percent in RATE_PERCENTS:
            for gross in (0, 1, 3, 7, 9_999, 10_000, 123_457, 10**12):
                with self.subTest(percent=percent, gross=gross):
                    tax = market_tax_units(gross, percent)
                    self.assertGreaterEqual(tax, 0)
                    # Never more than the rate, and never a whole unit less.
                    self.assertLessEqual(tax * 100, gross * percent)
                    self.assertGreater((tax + 1) * 100, gross * percent)

    def test_all_of_it_is_all_of_it(self):
        self.assertEqual(market_tax_units(12_345, 100.0), 12_345)


class MarketTaxRateTests(_GovernmentTestCase):
    async def set_rate(self, percent, actor=TREASURER_ID, now=THURSDAY):
        async with self.db.transaction() as tx:
            await set_rate(tx, GUILD, actor, MARKET_TAX, percent, now)

    async def test_only_the_treasurer_may_set_it(self):
        with self.assertRaises(GovernmentError):
            await self.set_rate(10.0, actor=ALICE)
        await self.set_rate(10.0)
        self.assertEqual((await self.cfg())["market_tax_percent"], 10.0)

    async def test_it_must_be_one_of_the_steps(self):
        with self.assertRaises(GovernmentError):
            await self.set_rate(7.0)

    async def test_it_changes_once_per_game_day(self):
        await self.set_rate(10.0)
        with self.assertRaises(GovernmentError):
            await self.set_rate(12.5, now=THURSDAY + timedelta(hours=1))
        await self.set_rate(12.5, now=FRIDAY)
        self.assertEqual((await self.cfg())["market_tax_percent"], 12.5)

    async def test_it_can_be_cut_below_the_rate_a_bond_was_sold_at(self):
        """The 1.4.2 bug: a bond sold under a 40% Market Tax stopped the
        Treasurer setting anything lower until it was repaid."""
        await self.set(market_tax_percent=40.0)
        await self.open_sale(500)
        bond = await self.buy(BOB, 500)
        await self.set_rate(10.0)
        self.assertEqual((await self.cfg())["market_tax_percent"], 10.0)
        row = await self.db.fetchone(
            "SELECT market_tax_percent_at_sale FROM government_bonds WHERE bond_id = ?", (bond.bond_id,)
        )
        self.assertEqual(row["market_tax_percent_at_sale"], 40.0, "still recorded at sale")

    async def test_it_repays_bondholders_and_counts_toward_the_cap(self):
        await self.open_sale(500)
        await self.buy(BOB, 500)
        pool_before = (await self.cfg())["repayment_pool"]
        async with self.db.transaction() as tx:
            tax = await pay_market_seller(tx, GUILD, ALICE, 50_000, 10.0, THURSDAY)
        self.assertAlmostEqual(tax, 0.5)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, ALICE), STARTING_BALANCE + 4.5)
        self.assertAlmostEqual((await self.cfg())["repayment_pool"] - pool_before, 0.5)
        self.assertAlmostEqual(
            await revenue_collected(self.db, GUILD, 1, THURSDAY + timedelta(days=1)), 0.5
        )



class ExchangeTaxRateTests(_GovernmentTestCase):
    """The Exchange Tax (1.5.1) is set the way the other two rates are; what
    it does to an exchange is tests/test_exchange.py's business."""

    async def set_rate(self, percent, actor=TREASURER_ID, now=THURSDAY):
        async with self.db.transaction() as tx:
            await set_rate(tx, GUILD, actor, EXCHANGE_TAX, percent, now)

    async def test_only_the_treasurer_may_set_it(self):
        with self.assertRaises(GovernmentError):
            await self.set_rate(10.0, actor=ALICE)
        await self.set_rate(10.0)
        self.assertEqual((await self.cfg())["exchange_tax_percent"], 10.0)

    async def test_it_starts_at_zero_and_takes_every_step(self):
        self.assertEqual((await self.cfg())["exchange_tax_percent"], 0.0)
        with self.assertRaises(GovernmentError):
            await self.set_rate(7.0)
        for step, day in zip(RATE_PERCENTS, range(len(RATE_PERCENTS))):
            with self.subTest(step=step):
                await self.set_rate(step, now=THURSDAY + timedelta(days=day))
                self.assertEqual((await self.cfg())["exchange_tax_percent"], step)

    async def test_it_changes_once_per_game_day_on_its_own(self):
        await self.set_rate(10.0)
        with self.assertRaises(GovernmentError):
            await self.set_rate(12.5, now=THURSDAY + timedelta(hours=1))
        # The other rates keep their own once-a-day limit.
        async with self.db.transaction() as tx:
            await set_rate(tx, GUILD, TREASURER_ID, MARKET_TAX, 5.0, THURSDAY)
        await self.set_rate(12.5, now=FRIDAY)
        self.assertEqual((await self.cfg())["exchange_tax_percent"], 12.5)


class SupplyTests(_GovernmentTestCase):
    """The government moves WHEN fees are burned, not how much - except the
    bond premium, which is exactly what it leaks."""

    async def run_cycle(self, rate_percent):
        await self.set(tax_percent=100, bond_rate_percent=rate_percent)
        start = await circulating_currency_for(self.db, GUILD)
        await self.open_sale(10_000)
        await self.buy(BOB, 5_000)                     # lends 100.00
        await self.buy(BOB, 5_000)
        async with self.db.transaction() as tx:        # ...which the Mayor burns
            await fund_machine(tx, GUILD, MAYOR_ID, "factory", 100.0)
        for _ in range(4):                             # 200.00 of fees, all taxed
            await self.fee(50.0)
        async with self.db.transaction() as tx:
            await pay_bondholders(tx, GUILD)
        cfg = await self.cfg()
        async with self.db.transaction() as tx:        # the rest of the tax, burned
            await fund_machine(tx, GUILD, MAYOR_ID, "furnace", cfg["treasury"])
        return start, await circulating_currency_for(self.db, GUILD), await self.cfg()

    async def test_with_no_premium_the_cycle_burns_exactly_the_fees(self):
        start, end, cfg = await self.run_cycle(0)
        self.assertAlmostEqual(start - end, 200.0, places=6)
        self.assertAlmostEqual(cfg["currency_burned_total"], 200.0, places=6)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, BOB), STARTING_BALANCE, places=6)
        self.assertEqual(await outstanding_debt_cents(self.db, GUILD), 0)
        self.assertAlmostEqual(cfg["treasury"], 0.0, places=6)
        self.assertAlmostEqual(cfg["repayment_pool"], 0.0, places=6)

    async def test_the_premium_is_the_whole_leak(self):
        start, end, cfg = await self.run_cycle(5)
        self.assertAlmostEqual(start - end, 195.0, places=6)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, BOB), STARTING_BALANCE + 5.0, places=6)


class TreasurerTests(_GovernmentTestCase):
    async def test_only_the_treasurer_may_change_settings(self):
        for actor in (MAYOR_ID, ALICE):
            with self.subTest(actor=actor):
                with self.assertRaises(GovernmentError):
                    async with self.db.transaction() as tx:
                        await set_rate(tx, GUILD, actor, FEE_SHARE, 10.0, THURSDAY)

    async def test_the_multiplier_must_be_one_of_the_steps(self):
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await set_fee_multiplier(tx, GUILD, TREASURER_ID, "furnace", 3.0, THURSDAY)

    async def test_each_setting_changes_once_per_game_day(self):
        async with self.db.transaction() as tx:
            await set_fee_multiplier(tx, GUILD, TREASURER_ID, "furnace", 2.0, THURSDAY)
        # A different machine is a different setting.
        async with self.db.transaction() as tx:
            await set_fee_multiplier(tx, GUILD, TREASURER_ID, "factory", 0.5, THURSDAY)
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await set_fee_multiplier(tx, GUILD, TREASURER_ID, "furnace", 4.0, THURSDAY + timedelta(hours=1))
        async with self.db.transaction() as tx:
            await set_fee_multiplier(tx, GUILD, TREASURER_ID, "furnace", 4.0, FRIDAY)
        self.assertEqual((await self.cfg())["furnace_fee_multiplier"], 4.0)

    async def test_the_game_day_turns_at_phoenix_midnight_not_utc(self):
        # 06:59 UTC Friday is still Thursday in Phoenix.
        async with self.db.transaction() as tx:
            await set_rate(tx, GUILD, TREASURER_ID, FEE_SHARE, 10.0, THURSDAY)
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await set_rate(tx, GUILD, TREASURER_ID, FEE_SHARE, 20.0, datetime(2026, 9, 25, 6, 59, tzinfo=timezone.utc))
        async with self.db.transaction() as tx:
            await set_rate(tx, GUILD, TREASURER_ID, FEE_SHARE, 20.0, datetime(2026, 9, 25, 7, 0, tzinfo=timezone.utc))

    async def test_every_rate_can_change_while_bonds_are_owed(self):
        """A bond fixes what it repays when it is bought, so neither rate nor
        the bond rate is held where it was while the server owes on it - and
        changing them leaves what the bond is owed alone."""
        await self.set(tax_percent=40, market_tax_percent=40.0, bond_rate_percent=5)
        await self.open_sale(500)
        bond = await self.buy(BOB, 500)
        async with self.db.transaction() as tx:
            await set_rate(tx, GUILD, TREASURER_ID, FEE_SHARE, 0.0, THURSDAY)
            await set_rate(tx, GUILD, TREASURER_ID, MARKET_TAX, 0.0, THURSDAY)
            await set_bond_rate(tx, GUILD, TREASURER_ID, 0, THURSDAY)
        cfg = await self.cfg()
        self.assertEqual(cfg["tax_percent"], 0.0)
        self.assertEqual(cfg["market_tax_percent"], 0.0)
        self.assertEqual(cfg["bond_rate_percent"], 0)
        row = await self.db.fetchone(
            "SELECT rate_percent, owed_cents, remaining_cents FROM government_bonds WHERE bond_id = ?",
            (bond.bond_id,),
        )
        self.assertEqual(row["rate_percent"], 5)
        self.assertEqual(row["owed_cents"], 525)
        self.assertEqual(row["remaining_cents"], 525)

    async def test_the_bond_rate_is_capped(self):
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await set_bond_rate(tx, GUILD, TREASURER_ID, 6, THURSDAY)


class QueueLimitTests(_GovernmentTestCase):
    """/mayor queue (1.5.2): the per-user queue cap, as a multiple of the
    machine's default."""

    async def set_queue(self, machine, multiplier, actor=MAYOR_ID, now=THURSDAY):
        async with self.db.transaction() as tx:
            await set_queue_multiplier(tx, GUILD, actor, machine, multiplier, now)

    async def test_only_the_mayor_may_change_it(self):
        for actor in (TREASURER_ID, ALICE):
            with self.subTest(actor=actor):
                with self.assertRaisesRegex(GovernmentError, "Only the Mayor"):
                    await self.set_queue("furnace", 2, actor=actor)
        self.assertEqual((await self.cfg())["furnace_queue_multiplier"], 1)

    async def test_the_multiplier_must_be_one_of_the_steps(self):
        for multiplier in (0, 3, 32):
            with self.subTest(multiplier=multiplier):
                with self.assertRaisesRegex(GovernmentError, "x1, x2, x4, x8, x16"):
                    await self.set_queue("furnace", multiplier)

    async def test_an_unknown_machine_is_refused_rather_than_interpolated(self):
        with self.assertRaises(ValueError):
            await self.set_queue("furnace_level; --", 2)

    async def test_each_machine_changes_once_per_game_day(self):
        await self.set_queue("furnace", 2)
        await self.set_queue("factory", 8)  # a different machine is a different setting
        with self.assertRaisesRegex(GovernmentError, "furnace queue limit has already been changed today"):
            await self.set_queue("furnace", 4, now=THURSDAY + timedelta(hours=1))
        await self.set_queue("furnace", 4, now=FRIDAY)
        cfg = await self.cfg()
        self.assertEqual((cfg["furnace_queue_multiplier"], cfg["factory_queue_multiplier"]), (4, 8))

    async def test_its_day_is_separate_from_the_fees(self):
        async with self.db.transaction() as tx:
            await set_fee_multiplier(tx, GUILD, TREASURER_ID, "furnace", 2.0, THURSDAY)
        await self.set_queue("furnace", 2)

    async def test_players_are_held_to_it(self):
        self.assertFalse((await queue_room(self.db, GUILD, ALICE, "furnace", 26)).fits)
        await self.set_queue("furnace", 4)
        self.assertTrue((await queue_room(self.db, GUILD, ALICE, "furnace", 100)).fits)
        self.assertFalse((await queue_room(self.db, GUILD, ALICE, "furnace", 101)).fits)

    async def test_lowering_it_leaves_queued_jobs_alone(self):
        await self.set_queue("furnace", 4)
        await self.db.execute(
            "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) "
            "VALUES (?, ?, 'furnace', 'iron', 90)",
            (GUILD, ALICE),
        )
        await self.set_queue("furnace", 1, now=FRIDAY)
        room = await queue_room(self.db, GUILD, ALICE, "furnace", 1)
        self.assertEqual((room.queued, room.effective, room.fits), (90, 25, False))

    async def test_it_spends_nothing(self):
        await self.set(treasury=50.0)
        await self.set_queue("press", 16)
        self.assertEqual((await self.cfg())["treasury"], 50.0)


class BondTests(_GovernmentTestCase):
    async def test_nothing_can_be_bought_without_a_sale(self):
        await self.record_revenue_days_ago(100.0, 1)
        with self.assertRaises(GovernmentError):
            await self.buy(BOB, 100)

    async def test_the_cap_is_the_previous_seven_days_of_tax(self):
        await self.record_revenue_days_ago(3.0, 1)
        await self.record_revenue_days_ago(4.0, 7)
        await self.record_revenue_days_ago(99.0, 8)   # too old
        await self.record_revenue_days_ago(99.0, 0)   # today, not over yet
        self.assertEqual(await debt_cap_cents(self.db, GUILD, THURSDAY), 700)

    async def test_a_sale_or_a_purchase_past_the_cap_is_refused(self):
        await self.set(bond_rate_percent=5)
        await self.record_revenue_days_ago(10.0, 1)
        with self.assertRaises(GovernmentError):   # 10.00 owes 10.50
            async with self.db.transaction() as tx:
                await open_bond_sale(tx, GUILD, MAYOR_ID, 1_000, THURSDAY)
        async with self.db.transaction() as tx:
            await open_bond_sale(tx, GUILD, MAYOR_ID, 500, THURSDAY)
        await self.buy(BOB, 500)                    # owes 5.25
        # The cap at purchase is what's enforced: the sale is fine, but a
        # second 5.00 would take the debt to 10.50.
        async with self.db.transaction() as tx:
            await open_bond_sale(tx, GUILD, MAYOR_ID, 0, THURSDAY)
        await self.set(bond_sale_cents=500)
        with self.assertRaises(GovernmentError):
            await self.buy(CARA, 500)

    async def test_a_bond_is_priced_and_recorded_at_sale(self):
        await self.set(bond_rate_percent=5, tax_percent=20)
        await self.open_sale(1_000)
        bond = await self.buy(BOB, 1_000)
        self.assertEqual(bond.owed_cents, 1_050)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, BOB), STARTING_BALANCE - 10.0)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["treasury"], 10.0)
        self.assertEqual(cfg["bond_sale_cents"], 0)
        # A later rate change is for later bonds.
        async with self.db.transaction() as tx:
            await set_bond_rate(tx, GUILD, TREASURER_ID, 0, THURSDAY)
        row = await self.db.fetchone("SELECT * FROM government_bonds WHERE bond_id = ?", (bond.bond_id,))
        self.assertEqual(row["remaining_cents"], 1_050)
        self.assertEqual(row["tax_percent_at_sale"], 20)

    async def test_two_and_twenty_bonds_are_sold(self):
        await self.set(bond_rate_percent=5)
        await self.open_sale(2_200)
        self.assertEqual((await self.buy(BOB, 200)).owed_cents, 210)
        self.assertEqual((await self.buy(CARA, 2_000)).owed_cents, 2_100)

    async def test_a_thousand_bond_needs_a_thousand_of_revenue(self):
        await self.set(bond_sale_cents=100_000)
        await self.record_revenue_days_ago(999.0, 1)
        with self.assertRaises(GovernmentError):
            await self.buy(BOB, 100_000)
        await self.record_revenue_days_ago(1.0, 2)
        bond = await self.buy(BOB, 100_000)
        self.assertEqual(bond.owed_cents, 100_000)

    async def test_repayment_is_pro_rata_on_what_is_still_owed(self):
        # The design doc's worked split: 105.00 and 52.50 owed, a 10.00 pool.
        for holder, owed in ((BOB, 10_500), (CARA, 5_250)):
            await self.db.execute(
                "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
                "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (?, ?, ?, 5, ?, ?, 0)",
                (GUILD, holder, owed * 100 // 105, owed, owed),
            )
        await self.set(repayment_pool=10.0)
        async with self.db.transaction() as tx:
            shares = await pay_bondholders(tx, GUILD)
        self.assertEqual(sorted(shares.values()), [333, 667])
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, BOB), STARTING_BALANCE + 6.67)
        self.assertAlmostEqual((await self.cfg())["repayment_pool"], 0.0)

    async def owed_bond(self, holder, owed):
        return await self.db.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (?, ?, ?, 0, ?, ?, 0)",
            (GUILD, holder, owed, owed, owed),
        )

    async def remaining(self, bond_id):
        row = await self.db.fetchone(
            "SELECT remaining_cents FROM government_bonds WHERE bond_id = ?", (bond_id,)
        )
        return row["remaining_cents"]

    async def payout(self, pool):
        await self.set(repayment_pool=pool)
        async with self.db.transaction() as tx:
            return await pay_bondholders(tx, GUILD)

    async def test_a_creditors_oldest_bond_is_repaid_first(self):
        first = await self.owed_bond(BOB, 525)
        second = await self.owed_bond(BOB, 210)
        third = await self.owed_bond(BOB, 2_100)
        self.assertEqual(await self.payout(3.0), {first: 300})
        self.assertEqual(await self.remaining(second), 210)
        # The next payout finishes the first and spills into the second.
        self.assertEqual(await self.payout(3.0), {first: 225, second: 75})
        self.assertEqual(
            [await self.remaining(b) for b in (first, second, third)], [0, 135, 2_100]
        )
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, BOB), STARTING_BALANCE + 6.0)
        notices = await self.db.fetchall(
            "SELECT notice_key FROM user_notifications WHERE user_id = ? AND notice_key LIKE 'bonds_repaid:%'",
            (BOB,),
        )
        self.assertEqual([n["notice_key"] for n in notices], [f"bonds_repaid:{GUILD}:{first}"])

    async def test_creditors_split_in_proportion_and_finish_together(self):
        bob_first = await self.owed_bond(BOB, 500)
        bob_second = await self.owed_bond(BOB, 500)
        cara = await self.owed_bond(CARA, 500)
        # Bob is owed 10.00 and Cara 5.00, so Bob takes two thirds - all of it
        # on his first bond.
        self.assertEqual(await self.payout(6.0), {bob_first: 400, cara: 200})
        shares = await self.payout(9.0)
        self.assertEqual(shares, {bob_first: 100, bob_second: 500, cara: 300})
        self.assertEqual(await outstanding_debt_cents(self.db, GUILD), 0)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, BOB), STARTING_BALANCE + 10.0)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, CARA), STARTING_BALANCE + 5.0)
        self.assertAlmostEqual((await self.cfg())["repayment_pool"], 0.0)

    async def test_while_owed_all_tax_repays_and_after_it_the_treasury_gets_it(self):
        await self.set(tax_percent=100)
        await self.open_sale(100)
        await self.buy(BOB, 100)
        await self.fee(0.6)
        self.assertAlmostEqual((await self.cfg())["repayment_pool"], 0.6)
        await self.fee(0.6)
        async with self.db.transaction() as tx:
            await pay_bondholders(tx, GUILD)
        cfg = await self.cfg()
        # 1.00 owed and repaid; the 0.20 over it is the treasury's.
        self.assertEqual(await outstanding_debt_cents(self.db, GUILD), 0)
        self.assertAlmostEqual(cfg["repayment_pool"], 0.0)
        self.assertAlmostEqual(cfg["treasury"], 1.0 + 0.2)   # the bond's 1.00, then the excess
        await self.fee(0.5)
        self.assertAlmostEqual((await self.cfg())["treasury"], 1.7)
        repaid = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM user_notifications WHERE user_id = ? AND notice_key LIKE 'bonds_repaid:%'",
            (BOB,),
        )
        self.assertEqual(repaid["n"], 1)

    async def test_a_fraction_of_a_cent_waits_for_the_next_payout(self):
        await self.open_sale(100)
        await self.buy(BOB, 100)
        await self.set(repayment_pool=0.005)
        async with self.db.transaction() as tx:
            self.assertEqual(await pay_bondholders(tx, GUILD), {})
        self.assertAlmostEqual((await self.cfg())["repayment_pool"], 0.005)

    async def test_a_departed_creditor_is_frozen_skipped_and_restored(self):
        await self.set(tax_percent=100)
        await self.open_sale(200)
        await self.buy(BOB, 100)
        await self.buy(CARA, 100)
        async with self.db.transaction() as tx:
            await member_left(tx, GUILD, CARA)
        # The cap and the payout both ignore her; the debt is not voided.
        self.assertEqual(await outstanding_debt_cents(self.db, GUILD), 100)
        await self.fee(2.0)
        async with self.db.transaction() as tx:
            await pay_bondholders(tx, GUILD)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, CARA), STARTING_BALANCE - 1.0)
        # Bob is repaid, and with nobody active left owed, tax goes to the treasury.
        await self.fee(1.0)
        self.assertAlmostEqual((await self.cfg())["repayment_pool"], 0.0)
        async with self.db.transaction() as tx:
            await member_returned(tx, GUILD, CARA)
        await self.fee(1.0)
        async with self.db.transaction() as tx:
            await pay_bondholders(tx, GUILD)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, CARA), STARTING_BALANCE)

    async def test_owed_is_the_principal_plus_a_whole_cent_premium(self):
        self.assertEqual(bond_owed_cents(5_000, 5), 5_250)
        self.assertEqual(bond_owed_cents(100, 0), 100)


class RepaidBondNoticeTests(_GovernmentTestCase):
    """One notice per holder per server for every bond repaid since they last
    looked, rewritten as more are repaid, rather than one notice per bond
    (utils/government.py: announce_repaid_bonds)."""

    async def owed_bond(self, holder, owed, principal=None, guild=GUILD):
        return await self.db.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (?, ?, ?, 5, ?, ?, 0)",
            (guild, holder, principal or owed, owed, owed),
        )

    async def payout(self, pool, guild=GUILD):
        await self.db.execute(
            "UPDATE server_config SET repayment_pool = ? WHERE guild_id = ?", (pool, guild)
        )
        async with self.db.transaction() as tx:
            return await pay_bondholders(tx, guild)

    async def notices(self, holder=BOB, guild=GUILD):
        return await fetch_unseen_personal(self.db, holder, guild)

    async def see(self, holder=BOB, guild=GUILD):
        await mark_personal_seen(self.db, holder, await self.notices(holder, guild))

    def expected(self, count, returned, emoji=None):
        return repaid_bonds_notice(count, returned, emoji)

    async def test_bonds_finished_by_one_payout_share_one_notice(self):
        for owed in (100, 200, 300):
            await self.owed_bond(BOB, owed)
        await self.payout(6.0)
        notices = await self.notices()
        self.assertEqual(len(notices), 1)
        self.assertEqual((notices[0]["title"], notices[0]["body"]), self.expected(3, 600))

    async def test_the_wording_says_how_many(self):
        one_title, one_body = repaid_bonds_notice(1, 525, None)
        self.assertEqual(one_title, "🏛️ Bond Repaid")
        self.assertIn("one of your bonds", one_body)
        many_title, many_body = repaid_bonds_notice(3, 1_575, None)
        self.assertEqual(many_title, "🏛️ Bonds Repaid")
        self.assertIn("**3** of your bonds", many_body)
        self.assertIn(format_currency(15.75), many_body)

    async def test_the_total_is_what_was_returned_with_interest(self):
        await self.owed_bond(BOB, 525, principal=500)
        await self.owed_bond(BOB, 1_050, principal=1_000)
        await self.payout(15.75)
        [notice] = await self.notices()
        self.assertIn(format_currency(15.75), notice["body"])

    async def test_it_grows_with_each_payout_until_the_holder_looks(self):
        first = await self.owed_bond(BOB, 100)
        await self.owed_bond(BOB, 200)
        await self.owed_bond(BOB, 300)
        await self.payout(1.0)
        await self.payout(2.0)
        notices = await self.notices()
        self.assertEqual([n["notice_key"] for n in notices], [f"bonds_repaid:{GUILD}:{first}"])
        self.assertEqual(notices[0]["body"], self.expected(2, 300)[1])
        await self.payout(3.0)
        [notice] = await self.notices()
        self.assertEqual(notice["body"], self.expected(3, 600)[1])

    async def test_a_bond_only_partly_repaid_is_not_counted(self):
        await self.owed_bond(BOB, 100)
        await self.owed_bond(BOB, 500)
        await self.payout(3.0)
        [notice] = await self.notices()
        self.assertEqual(notice["body"], self.expected(1, 100)[1])

    async def test_once_seen_the_next_repayment_starts_a_new_notice(self):
        await self.owed_bond(BOB, 100)
        await self.owed_bond(BOB, 200)
        second = await self.owed_bond(BOB, 300)
        await self.payout(3.0)
        await self.see()
        await self.payout(3.0)
        notices = await self.notices()
        self.assertEqual([n["notice_key"] for n in notices], [f"bonds_repaid:{GUILD}:{second}"])
        self.assertEqual(notices[0]["body"], self.expected(1, 300)[1])
        seen = await self.db.fetchone(
            "SELECT body FROM user_notifications WHERE user_id = ? AND seen_at IS NOT NULL", (BOB,)
        )
        self.assertEqual(seen["body"], self.expected(2, 300)[1], "what was read is left as read")

    async def test_a_repayment_while_the_reply_is_in_flight_is_not_lost(self):
        await self.owed_bond(BOB, 100)
        await self.owed_bond(BOB, 200)
        await self.payout(1.0)
        shown = await self.notices()
        await self.payout(2.0)
        await mark_personal_seen(self.db, BOB, shown)
        [notice] = await self.notices()
        self.assertEqual(notice["body"], self.expected(2, 300)[1])

    async def test_each_holder_gets_their_own(self):
        await self.owed_bond(BOB, 200)
        await self.owed_bond(CARA, 100)
        await self.payout(3.0)
        [bob] = await self.notices(BOB)
        [cara] = await self.notices(CARA)
        self.assertEqual(bob["body"], self.expected(1, 200)[1])
        self.assertEqual(cara["body"], self.expected(1, 100)[1])

    async def test_each_server_has_its_own_shown_only_there_in_its_currency(self):
        other = GUILD + 1
        await ensure_server_row(self.db, other)
        await self.db.execute(
            "UPDATE server_config SET currency_emoji = ? WHERE guild_id = ?", ("🪙", other)
        )
        await self.owed_bond(BOB, 100)
        await self.owed_bond(BOB, 200, guild=other)
        await self.payout(1.0)
        await self.payout(2.0, guild=other)
        [here] = await self.notices(guild=GUILD)
        [there] = await self.notices(guild=other)
        self.assertEqual(here["body"], self.expected(1, 100)[1])
        self.assertEqual(there["body"], self.expected(1, 200, "🪙")[1])
        self.assertEqual(await fetch_unseen_personal(self.db, BOB, None), [], "nor in a DM")

    async def test_a_notice_raised_the_old_way_is_left_alone(self):
        """A bond_repaid:<id> notice still unread when this shipped shows once
        as it is; the next repayment starts a notice of its own beside it."""
        await self.db.execute(
            "INSERT INTO user_notifications (user_id, notice_key, title, body) "
            "VALUES (?, 'bond_repaid:1', 'Old', 'Old body')",
            (BOB,),
        )
        await self.owed_bond(BOB, 100)
        await self.payout(1.0)
        bodies = [n["body"] for n in await self.notices()]
        self.assertEqual(bodies, ["Old body", self.expected(1, 100)[1]])


class ElectionTests(_GovernmentTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Everyone has a drill that has been down for over a week.
        for user in (MAYOR_ID, TREASURER_ID, ALICE, BOB, CARA, DAVE):
            await self.place_drill(user, THURSDAY - timedelta(days=10))

    async def vote(self, office, voter, candidate, now=THURSDAY, **kwargs):
        async with self.db.transaction() as tx:
            await cast_vote(tx, GUILD, office, voter, candidate, now=now, **kwargs)

    async def count(self, now=FRIDAY, is_member=None):
        return await count_election(self.db, GUILD, now, is_member)

    async def refused(self, *args, **kwargs):
        with self.assertRaises(GovernmentError):
            await self.vote(*args, **kwargs)

    async def test_voting_is_thursdays_only(self):
        await self.refused(MAYOR, ALICE, BOB, now=WEDNESDAY)
        await self.refused(MAYOR, ALICE, BOB, now=FRIDAY)

    async def test_you_cannot_vote_for_yourself_or_a_bot(self):
        await self.refused(MAYOR, ALICE, ALICE)
        await self.refused(MAYOR, ALICE, BOB, candidate_is_bot=True)

    async def test_a_member_with_no_drill_can_vote(self):
        # 1.5 removed the voter's drill requirement: players kept losing their
        # vote by pulling every drill and placing them again.
        voter = 555
        await self.vote(MAYOR, voter, BOB)
        result = await self.count()
        self.assertEqual(result.mayor, BOB)

    async def test_a_drill_placed_moments_ago_does_not_stop_a_vote(self):
        voter = 558
        await self.place_drill(voter, THURSDAY - timedelta(minutes=5))
        await self.vote(MAYOR, voter, BOB)

    async def test_a_candidate_must_have_played_here(self):
        await self.refused(MAYOR, ALICE, 9999)

    async def test_the_latest_vote_counts(self):
        await self.vote(MAYOR, ALICE, BOB)
        await self.vote(MAYOR, ALICE, CARA)
        result = await self.count()
        self.assertEqual(result.mayor, CARA)

    async def test_most_votes_win_and_the_votes_are_spent(self):
        await self.vote(MAYOR, ALICE, BOB)
        await self.vote(MAYOR, CARA, BOB)
        await self.vote(MAYOR, DAVE, CARA)
        self.assertEqual((await self.count()).mayor, BOB)
        self.assertIsNone(await self.count())
        left = await self.db.fetchone("SELECT COUNT(*) AS n FROM government_votes")
        self.assertEqual(left["n"], 0)

    async def test_nothing_is_counted_until_voting_day_is_over(self):
        await self.vote(MAYOR, ALICE, BOB)
        self.assertIsNone(await self.count(now=THURSDAY + timedelta(hours=1)))

    async def test_a_tie_goes_to_the_incumbent(self):
        await self.vote(MAYOR, ALICE, BOB, now=THURSDAY)
        await self.vote(MAYOR, CARA, MAYOR_ID, now=THURSDAY + timedelta(hours=1))
        self.assertEqual((await self.count()).mayor, MAYOR_ID)

    async def test_between_challengers_a_tie_goes_to_whoever_got_there_first(self):
        await self.vote(MAYOR, ALICE, CARA, now=THURSDAY + timedelta(hours=1))
        await self.vote(MAYOR, DAVE, BOB, now=THURSDAY)
        self.assertEqual((await self.count()).mayor, BOB)

    async def test_an_office_nobody_votes_on_keeps_its_holder(self):
        await self.vote(TREASURER, ALICE, BOB)
        result = await self.count()
        self.assertEqual(result.mayor, MAYOR_ID)
        self.assertEqual(result.treasurer, BOB)

    async def test_the_treasurer_ballot_skips_the_new_mayor(self):
        # Q18: the sitting Treasurer wins Mayor; the next candidate takes the seat.
        await self.vote(MAYOR, ALICE, TREASURER_ID)
        await self.vote(TREASURER, ALICE, TREASURER_ID)
        await self.vote(TREASURER, BOB, TREASURER_ID)
        await self.vote(TREASURER, CARA, DAVE)
        result = await self.count()
        self.assertEqual((result.mayor, result.treasurer), (TREASURER_ID, DAVE))

    def test_the_seating_rules(self):
        # Q17: only the new Mayor on the Treasurer ballot - the sitting
        # Treasurer stays, unless the sitting Treasurer IS the new Mayor.
        self.assertEqual(decide([ALICE], [ALICE], MAYOR_ID, TREASURER_ID), (ALICE, TREASURER_ID))
        self.assertEqual(decide([TREASURER_ID], [TREASURER_ID], MAYOR_ID, TREASURER_ID), (TREASURER_ID, None))
        self.assertEqual(decide([TREASURER_ID], [], MAYOR_ID, TREASURER_ID), (TREASURER_ID, None))
        self.assertEqual(decide([], [], MAYOR_ID, TREASURER_ID), (MAYOR_ID, TREASURER_ID))
        # The sitting Mayor, unchallenged, can't also be elected Treasurer.
        self.assertEqual(decide([], [MAYOR_ID, BOB], MAYOR_ID, TREASURER_ID), (MAYOR_ID, BOB))

    async def test_a_winner_who_has_left_is_skipped(self):
        await self.vote(MAYOR, ALICE, BOB)
        await self.vote(MAYOR, CARA, BOB)
        await self.vote(MAYOR, DAVE, CARA)

        async def is_member(user_id):
            return user_id != BOB

        self.assertEqual((await self.count(is_member=is_member)).mayor, CARA)

    async def test_a_new_mayor_ends_the_old_mayors_bond_sale(self):
        await self.set(bond_sale_cents=500)
        await self.vote(MAYOR, ALICE, BOB)
        await self.count()
        self.assertEqual((await self.cfg())["bond_sale_cents"], 0)

    async def test_leaving_vacates_an_office_and_withdraws_votes(self):
        await self.vote(MAYOR, ALICE, BOB)
        await self.vote(MAYOR, BOB, CARA)
        async with self.db.transaction() as tx:
            vacated = await member_left(tx, GUILD, MAYOR_ID)
        self.assertEqual(vacated, [MAYOR])
        self.assertIsNone((await self.cfg())["mayor_id"])
        async with self.db.transaction() as tx:
            await member_left(tx, GUILD, BOB)
        # BOB's own vote and every vote for him are gone; CARA is left unopposed.
        self.assertIsNone(await self.count())

    async def test_voting_is_announced_once_per_thursday(self):
        async with self.db.transaction() as tx:
            self.assertFalse(await announce_voting(tx, GUILD, WEDNESDAY))
            self.assertTrue(await announce_voting(tx, GUILD, THURSDAY))
            self.assertFalse(await announce_voting(tx, GUILD, THURSDAY + timedelta(hours=3)))

    def test_the_due_voting_day_is_the_last_one_that_has_closed(self):
        self.assertEqual(due_voting_day(THURSDAY), "2026-09-17")
        self.assertEqual(due_voting_day(FRIDAY), "2026-09-24")


class ProjectTests(_GovernmentTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.set(treasury=100_000.0)

    async def test_only_the_mayor_may_spend(self):
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await fund_machine(tx, GUILD, TREASURER_ID, "furnace", 1.0)

    async def test_the_treasury_cannot_be_overspent(self):
        await self.set(treasury=1.0)
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await fund_machine(tx, GUILD, MAYOR_ID, "furnace", 1.01)

    async def test_funding_a_machine_burns_and_levels_it(self):
        async with self.db.transaction() as tx:
            await fund_machine(tx, GUILD, MAYOR_ID, "furnace", 30.0)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["treasury"], 100_000.0 - 30.0)
        self.assertAlmostEqual(cfg["currency_burned_total"], 30.0)
        self.assertEqual(cfg["furnace_level"], 3)
        self.assertAlmostEqual((await mining_slot_status(self.db, GUILD)).progress, 30.0)

    async def test_enhancements_double_speed_on_a_five_times_ladder(self):
        base = await machine_speed_level(self.db, GUILD, "furnace")
        async with self.db.transaction() as tx:
            level, price = await buy_enhancement(tx, GUILD, MAYOR_ID, "furnace")
        self.assertEqual((level, price), (1, ENHANCEMENT_PRICE_BASE))
        async with self.db.transaction() as tx:
            level, price = await buy_enhancement(tx, GUILD, MAYOR_ID, "furnace")
        self.assertEqual((level, price), (2, ENHANCEMENT_PRICE_BASE * ENHANCEMENT_PRICE_STEP))
        self.assertAlmostEqual(await machine_speed_level(self.db, GUILD, "furnace"), base * 4)
        # Every government burn counts toward mining slots, once.
        self.assertAlmostEqual(
            (await mining_slot_status(self.db, GUILD)).progress,
            ENHANCEMENT_PRICE_BASE * (1 + ENHANCEMENT_PRICE_STEP),
        )

    async def test_mining_slot_enhancement_counts_five_times(self):
        async with self.db.transaction() as tx:
            credit = await fund_mining_slots(tx, GUILD, MAYOR_ID, 5.0)
        self.assertEqual(credit, 25.0)
        slots = await mining_slot_status(self.db, GUILD)
        self.assertEqual(slots.progress, mining_slot_threshold(2))
        self.assertEqual(slots.level, 2)
        # It levels no machine.
        self.assertEqual((await self.cfg())["furnace_fees_collected"], 0.0)

    async def test_a_bonanza_needs_a_week_of_history(self):
        now = THURSDAY
        await self.ledger(3, 500.0, now)
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await start_bonanza(tx, GUILD, MAYOR_ID, now)

    async def test_a_bonanza_costs_a_fortieth_of_the_weeks_gdp_and_never_under_the_minimum(self):
        now = THURSDAY
        self.assertEqual(BONANZA_MINIMUM_PRICE, 2.50)
        await self.ledger(8, 1.0, now)        # history, outside the window
        await self.ledger(1, 60.0, now)
        self.assertEqual((await bonanza_quote(self.db, GUILD, now)).price, BONANZA_MINIMUM_PRICE)
        await self.ledger(2, 140.0, now)      # 200.00 this week
        self.assertEqual((await bonanza_quote(self.db, GUILD, now)).price, 5.0)

    async def test_a_bonanza_doubles_machines_for_its_duration_and_cannot_stack(self):
        now = datetime.now(timezone.utc)
        await self.ledger(8, 1.0, now)
        base = await machine_speed_level(self.db, GUILD, "press")
        async with self.db.transaction() as tx:
            await start_bonanza(tx, GUILD, MAYOR_ID, now)
        self.assertAlmostEqual(await machine_speed_level(self.db, GUILD, "press"), base * 2)
        self.assertAlmostEqual(furnace_rate(await machine_speed_level(self.db, GUILD, "furnace")), furnace_rate(base) * 2)
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await start_bonanza(tx, GUILD, MAYOR_ID, now)
        await self.set(bonanza_until=sqlite_timestamp(now - timedelta(seconds=1)))
        self.assertAlmostEqual(await machine_speed_level(self.db, GUILD, "press"), base)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# The cog: its commands and its loop, driven without a gateway
# ---------------------------------------------------------------------------

class FakeInteraction:
    def __init__(self, user_id, guild_id=GUILD):
        self.guild_id = guild_id
        self.guild = None
        self.user = SimpleNamespace(id=user_id, display_name=f"User{user_id}")
        self.response = AsyncMock()

    @property
    def refusal(self):
        call = self.response.send_message.call_args
        return call.args[0] if call and call.args else None

    @property
    def embed(self):
        call = self.response.send_message.call_args
        embeds = call.kwargs.get("embeds")
        return embeds[0] if embeds else call.kwargs.get("embed")


def _table(embed, field_name):
    """The rows of a page's table as lists of cells. Columns are padded with
    no-break spaces; a machine's name has an ordinary one in it."""
    value = next(f for f in embed.fields if f.name.startswith(field_name)).value
    return [[cell for cell in line.split("`")[1].split("\u00a0") if cell] for line in value.splitlines()]


class SubCentFurnaceTests(_GovernmentTestCase):
    """A sub-cent fee through the real /furnace command: charged in full,
    quoted exactly on the status page, and rounded up where it is a charge."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cog = FurnaceCog.__new__(FurnaceCog)
        self.cog.db = self.db
        await self.set(furnace_fee_multiplier=0.625)
        await ensure_user_row(self.db, ALICE)
        await adjust_user_quantity(self.db, ALICE, "iron_ore", 70)
        await adjust_user_quantity(self.db, ALICE, "coal", 7)

    async def smelt(self, quantity):
        i = FakeInteraction(ALICE)
        await FurnaceCog.furnace_smelt.callback(
            self.cog, i, app_commands.Choice(name="Iron", value="iron"), quantity,
        )
        return i

    async def test_the_fee_is_charged_and_banked_to_the_fraction_of_a_cent(self):
        i = await self.smelt(7)
        self.assertIsNone(i.refusal)
        fee = machine_fee("furnace", 0.625) * 7
        self.assertAlmostEqual(fee, 0.04375)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, ALICE), STARTING_BALANCE - fee)
        self.assertAlmostEqual((await self.cfg())["furnace_fees_collected"], fee)
        self.assertEqual(await get_user_quantity(self.db, ALICE, "iron_ore"), 0)
        # Under ten cents the receipt shows four decimals, still rounded up.
        fee_paid = next(f.value for f in i.embed.fields if f.name == "Fee Paid")
        self.assertIn("**0.0438**", fee_paid)

    async def test_the_status_page_quotes_the_exact_rate(self):
        i = FakeInteraction(ALICE)
        await self.cog._furnace_status_impl(i)
        fee = next(f.value for f in i.embed.fields if f.name == "Fee")
        self.assertEqual(fee, "\U0001F4B0 0.00625 per item")

    async def test_a_player_just_short_is_quoted_the_rounded_up_cost(self):
        await self.db.execute(
            "UPDATE server_currency_balances SET balance = 0.04 WHERE guild_id = ? AND user_id = ?",
            (GUILD, ALICE),
        )
        i = await self.smelt(7)
        self.assertEqual(i.refusal, "This would cost \U0001F4B0 0.05 up front, but you only have \U0001F4B0 0.04.")
        self.assertEqual(await get_user_quantity(self.db, ALICE, "iron_ore"), 70)


class CogTests(_GovernmentTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cog = GovernmentCog.__new__(GovernmentCog)
        self.cog.db = self.db
        self.cog.bot = SimpleNamespace(get_guild=lambda guild_id: None)

    async def test_the_status_page_renders(self):
        await self.set(tax_percent=10, treasury=12.5, bond_sale_cents=500)
        i = FakeInteraction(ALICE)
        await GovernmentCog.government_status_command.callback(self.cog, i)
        self.assertIsNone(i.refusal)
        text = i.embed.description + "".join(field.value for field in i.embed.fields)
        self.assertIn(f"<@{MAYOR_ID}>", text)
        self.assertIn("12.50", text)

    async def status_page(self, key):
        """One page of /government status, opened with the command's own option."""
        i = FakeInteraction(ALICE)
        await GovernmentCog.government_status_command.callback(
            self.cog, i, app_commands.Choice(name=STATUS_PAGES[key].label, value=key),
        )
        self.assertIsNone(i.refusal)
        self.assertEqual(i.embed.title, STATUS_PAGES[key].label)
        return i.embed

    async def test_the_status_page_shows_the_exchange_tax(self):
        await self.set(exchange_tax_percent=6.25)
        fields = {f.name: f.value for f in (await self.status_page("fees")).fields}
        self.assertEqual(fields["Exchange Tax"], "**6.25%**")

    async def test_the_treasurer_sets_the_exchange_tax(self):
        i = FakeInteraction(TREASURER_ID)
        await GovernmentCog.treasurer_rate.callback(
            self.cog, i,
            app_commands.Choice(name=EXCHANGE_TAX, value=EXCHANGE_TAX),
            app_commands.Choice(name="10%", value="10.0"),
        )
        self.assertIsNone(i.refusal)
        self.assertEqual((await self.cfg())["exchange_tax_percent"], 10.0)
        self.assertIn("every DragonCoin exchange", i.embed.description)

    async def test_a_player_who_is_not_treasurer_is_refused_privately(self):
        i = FakeInteraction(ALICE)
        await GovernmentCog.treasurer_rate.callback(
            self.cog, i,
            app_commands.Choice(name=FEE_SHARE, value=FEE_SHARE),
            app_commands.Choice(name="10%", value="10.0"),
        )
        self.assertIn("Only the Treasurer", i.refusal)
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])

    async def test_the_treasurer_sets_a_fee(self):
        i = FakeInteraction(TREASURER_ID)
        await GovernmentCog.treasurer_fee.callback(
            self.cog, i,
            app_commands.Choice(name="furnace", value="furnace"),
            app_commands.Choice(name="x2", value="2.0"),
        )
        self.assertIsNone(i.refusal)
        self.assertEqual((await self.cfg())["furnace_fee_multiplier"], 2.0)

    async def test_the_mayor_sets_a_queue_limit(self):
        await self.set(furnace_level=3, furnace_enhancement_level=1)
        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_queue.callback(
            self.cog, i,
            app_commands.Choice(name="Furnace", value="furnace"),
            app_commands.Choice(name="x4", value=4),
        )
        self.assertIsNone(i.refusal)
        self.assertEqual((await self.cfg())["furnace_queue_multiplier"], 4)
        # 25 * 4 a level, at level 3 and doubled once by its enhancement.
        self.assertIn("**600** items", i.embed.description)
        self.assertIn("(x4: 100 per machine level)", i.embed.description)
        self.assertNotIn("Spent", [field.name for field in i.embed.fields])

    async def test_the_blast_furnaces_queue_limit_is_quoted_in_batches(self):
        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_queue.callback(
            self.cog, i,
            app_commands.Choice(name="Blast Furnace", value="blast_furnace"),
            app_commands.Choice(name="x2", value=2),
        )
        self.assertIn("**10** batches", i.embed.description)

    async def test_the_treasurer_cannot_set_a_queue_limit(self):
        i = FakeInteraction(TREASURER_ID)
        await GovernmentCog.mayor_queue.callback(
            self.cog, i,
            app_commands.Choice(name="Furnace", value="furnace"),
            app_commands.Choice(name="x2", value=2),
        )
        self.assertIn("Only the Mayor", i.refusal)
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])

    async def test_the_status_page_shows_each_queue_multiplier(self):
        await self.set(press_queue_multiplier=8)
        heading, *machines = _table(await self.status_page("projects"), "Machines")
        self.assertEqual(heading, ["Machine", "Queue", "Speed", "Enhance"])
        self.assertEqual({name: queue for name, queue, _, _ in machines}, {
            "Furnace": "x1", "Blast Furnace": "x1", "Factory": "x1", "Hydraulic Press": "x8", "Scrapper": "x1",
        })

    async def test_every_step_can_be_chosen_through_the_command(self):
        # The choice travels as str(multiplier) and comes back through float();
        # every step has to survive that and pass the membership check.
        for multiplier in FEE_MULTIPLIERS:
            with self.subTest(multiplier=multiplier):
                await self.set(furnace_fee_changed=None)
                i = FakeInteraction(TREASURER_ID)
                await GovernmentCog.treasurer_fee.callback(
                    self.cog, i,
                    app_commands.Choice(name="furnace", value="furnace"),
                    app_commands.Choice(name=f"x{multiplier:g}", value=str(multiplier)),
                )
                self.assertIsNone(i.refusal)
                self.assertEqual((await self.cfg())["furnace_fee_multiplier"], multiplier)

    async def test_every_step_can_be_chosen_for_either_rate(self):
        # The choice travels as str(percent) and comes back through float(),
        # and Fee Share's column is declared INTEGER: every step, whole or not,
        # has to come back out as itself for both.
        for kind, column in ((FEE_SHARE, "tax_percent"), (MARKET_TAX, "market_tax_percent")):
            for percent in RATE_PERCENTS:
                with self.subTest(kind=kind, percent=percent):
                    await self.set(tax_changed=None, market_tax_changed=None)
                    i = FakeInteraction(TREASURER_ID)
                    await GovernmentCog.treasurer_rate.callback(
                        self.cog, i,
                        app_commands.Choice(name=kind, value=kind),
                        app_commands.Choice(name=f"{percent:g}%", value=str(percent)),
                    )
                    self.assertIsNone(i.refusal)
                    self.assertEqual((await self.cfg())[column], percent)

    async def test_a_fractional_fee_share_splits_the_fee_exactly(self):
        await self.set(tax_percent=6.25)
        await self.fee(16.0)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["treasury"], 1.0)
        self.assertAlmostEqual(cfg["currency_burned_total"], 15.0)

    async def test_fee_share_off_the_steps_is_refused(self):
        with self.assertRaises(GovernmentError):
            async with self.db.transaction() as tx:
                await set_rate(tx, GUILD, TREASURER_ID, FEE_SHARE, 15.0, THURSDAY)

    async def test_a_sub_cent_fee_is_quoted_exactly(self):
        i = FakeInteraction(TREASURER_ID)
        await GovernmentCog.treasurer_fee.callback(
            self.cog, i,
            app_commands.Choice(name="furnace", value="furnace"),
            app_commands.Choice(name="x1.25", value="1.25"),
        )
        self.assertIn("0.0125** per item (x1.25)", i.embed.description)
        fees = next(f for f in (await self.status_page("fees")).fields if f.name.startswith("Machine fees"))
        furnace, *others = fees.value.splitlines()
        self.assertTrue(furnace.endswith("0.0125`/item · x1.25"), furnace)
        # A fee at its default says nothing about its multiple.
        for line in others:
            self.assertNotIn(" · x", line)

    async def test_refusals_quote_the_servers_own_currency(self):
        """They used to name every sum in the default 💰 whatever the server's
        currency was (utils/government.py: _money)."""
        await self.set(currency_emoji="<:Scale:1>", treasury=1.0)
        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_enhance.callback(
            self.cog, i, app_commands.Choice(name="Furnace", value="furnace"),
        )
        self.assertIn("<:Scale:1>", i.refusal)
        self.assertNotIn("💰", i.refusal)

    async def test_a_mayors_receipt_shows_what_the_treasury_has_left(self):
        await self.set(treasury=100.0)
        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_fund.callback(
            self.cog, i, app_commands.Choice(name="Furnace", value="furnace"), 40.0,
        )
        spent = next(f for f in i.embed.fields if f.name == "Spent")
        self.assertIn("**40.00**", spent.value)
        self.assertIn("(60.00 left in the treasury)", spent.value)

    async def test_a_status_table_names_each_machine_once(self):
        names = [MACHINE_DISPLAY[m][1] for m in MACHINES]
        for key, field, heading in (("fees", "Machine fees", []), ("projects", "Machines", ["Machine"])):
            with self.subTest(page=key):
                table = _table(await self.status_page(key), field)
                self.assertEqual([row[0] for row in table], heading + names)

    async def test_the_status_pages_between_them_show_every_figure(self):
        """What the single page showed before 1.5.2, less the enhancement count
        its multiplier already says."""
        now = datetime.now(timezone.utc)
        await self.set(
            tax_percent=25, market_tax_percent=6.25, exchange_tax_percent=5, bond_rate_percent=3,
            treasury=4512.5, repayment_pool=3.2, bond_sale_cents=50_000, share_ceiling=40,
            furnace_enhancement_level=2, factory_fee_multiplier=2.0, press_queue_multiplier=8,
        )
        await self.ledger(8, 1.0, now)
        await self.record_revenue_days_ago(50.0, 1, now)
        await self.insert_bond(ALICE, 2_000, 2_100, 2_100)
        await self.insert_bond(BOB, 1_000, 1_050, 1_050, frozen=1)
        status = await government_status(self.db, GUILD)
        pages = {key: await self.status_page(key) for key in STATUS_PAGES}
        text = {
            key: " ".join([page.description or "", *(f"{f.name} {f.value}" for f in page.fields)]).replace("\u00a0", " ")
            for key, page in pages.items()
        }
        for key, figures in {
            "overview": (f"<@{MAYOR_ID}>", f"<@{TREASURER_ID}>", "Next vote opens" if not voting_open() else "Voting is open",
                         "4,512.50", "500.00", "at 3%", "`/bonds buy`"),
            "fees": (f"<@{TREASURER_ID}>", "25%", "6.25%", "5%", "0.01`/item", "1.00`/batch of 100",
                     "0.50`/item · x2", "5.00`/press-day", "0.10`/item"),
            "projects": (f"<@{MAYOR_ID}>", "4,512.50", f"{BONANZA_MINIMUM_PRICE:.2f}** for {BONANZA_HOURS} hours",
                         "x8", "x4", "25,000", "1,000"),
            "bonds": (f"`21.00` of `{status.cap_cents / 100:,.2f}` cap", "**3%**", "**500.00** · `/bonds buy`",
                      "`3.20`", "`10.50` owed to members who left", "`0` of `40`", f"{SHARE_REVENUE_PERCENT:g}% of revenue each"),
        }.items():
            for figure in figures:
                with self.subTest(page=key, figure=figure):
                    self.assertIn(figure, text[key])

    async def test_a_quiet_government_leaves_empty_figures_off(self):
        self.assertEqual([f.name for f in (await self.status_page("overview")).fields], ["Treasury · 💰"])
        self.assertEqual([f.name for f in (await self.status_page("bonds")).fields], ["Owed · 💰", "Bond rate"])

    async def test_a_running_bonanza_is_on_the_overview_and_the_projects_page(self):
        until = datetime.now(timezone.utc) + timedelta(hours=5)
        await self.set(bonanza_until=sqlite_timestamp(until))
        happening = next(f for f in (await self.status_page("overview")).fields if f.name == "Happening now")
        self.assertIn("Server Bonanza", happening.value)
        bonanza = next(f for f in (await self.status_page("projects")).fields if f.name == "Bonanza")
        self.assertIn("Running", bonanza.value)

    async def test_status_pages_fit_and_stay_aligned_at_the_extremes(self):
        emoji = f"<a:{'E' * 32}:1234567890123456789>"
        extremes = {"mayor_id": 2 ** 63 - 1, "treasurer_id": 2 ** 63 - 1, "currency_emoji": emoji}
        extremes |= {"treasury": 1e12, "repayment_pool": 1e12, "bond_sale_cents": 10 ** 14, "share_ceiling": 40}
        for m, level in zip(MACHINES, (0, 3, 5, 9, 12)):
            extremes |= {
                f"{m}_enhancement_level": level, f"{m}_queue_multiplier": 16, f"{m}_fee_multiplier": 0.625,
            }
        await self.set(**extremes)
        await self.insert_bond(BOB, 10 ** 14, 10 ** 14, 10 ** 14, frozen=1)
        for key in STATUS_PAGES:
            with self.subTest(page=key):
                page = await self.status_page(key)
                self.assertLessEqual(len(page), 6000)
                for field in page.fields:
                    self.assertLessEqual(len(field.name), 256)
                    self.assertLessEqual(len(field.value), 1024)
                    spans = {len(line.split("`")[1]) for line in field.value.splitlines()} if "achine" in field.name else {0}
                    self.assertEqual(len(spans), 1, field.value)

    async def open_menu(self, key=None):
        i = FakeInteraction(ALICE)
        page = app_commands.Choice(name=STATUS_PAGES[key].label, value=key) if key else None
        await GovernmentCog.government_status_command.callback(self.cog, i, page)
        return i, i.response.send_message.call_args.kwargs["view"]

    async def test_the_status_opens_on_the_overview_with_every_page_in_its_menu(self):
        i, view = await self.open_menu()
        self.assertEqual(i.embed.title, "Overview")
        self.assertIs(view.origin, i)
        self.assertEqual([o.value for o in view.page_select.options], list(STATUS_PAGES))
        self.assertEqual([o.value for o in view.page_select.options if o.default], ["overview"])
        for option in view.page_select.options:
            self.assertLessEqual(len(option.description), 100)

    async def test_the_menu_turns_the_page_with_fresh_figures(self):
        _, view = await self.open_menu()
        await self.set(treasury=77.25)
        click = FakeInteraction(ALICE)
        view.page_select._values = ["projects"]
        await view.page_select.callback(click)
        sent = click.response.edit_message.call_args.kwargs
        self.assertEqual(sent["embed"].title, "Projects")
        self.assertEqual(sent["embed"].fields[0].value, "**77.25**")
        self.assertIs(sent["view"], view)
        self.assertEqual([o.value for o in view.page_select.options if o.default], ["projects"])

    async def test_only_the_player_who_opened_the_status_can_turn_its_page(self):
        _, view = await self.open_menu()
        self.assertTrue(await view.interaction_check(FakeInteraction(ALICE)))
        other = FakeInteraction(BOB)
        self.assertFalse(await view.interaction_check(other))
        self.assertIn("/government status", other.refusal)
        self.assertTrue(other.response.send_message.call_args.kwargs["ephemeral"])

    async def test_the_mayor_funds_slots_and_a_bond_is_bought(self):
        await self.set(treasury=10.0)
        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_slots.callback(self.cog, i, 5.0)
        self.assertIsNone(i.refusal)
        await self.record_revenue_days_ago(50.0, 1, datetime.now(timezone.utc))
        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_bonds.callback(self.cog, i, 10)
        self.assertIsNone(i.refusal)
        i = FakeInteraction(BOB)
        await GovernmentCog.bonds_buy.callback(self.cog, i, app_commands.Choice(name="10", value=1_000))
        self.assertIsNone(i.refusal)
        i = FakeInteraction(BOB)
        await GovernmentCog.bonds_holdings.callback(self.cog, i)
        self.assertIn("`10.00`", i.embed.fields[0].value)

    async def insert_bond(self, holder, principal, owed, remaining, frozen=0, bond_id=None):
        return await self.db.execute(
            "INSERT INTO government_bonds (bond_id, guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale, frozen) VALUES (?, ?, ?, ?, 5, ?, ?, 0, ?)",
            (bond_id, GUILD, holder, principal, owed, remaining, frozen),
        )

    async def holdings(self, user, guild_name="Hoard"):
        i = FakeInteraction(user)
        i.guild = SimpleNamespace(name=guild_name)
        await GovernmentCog.bonds_holdings.callback(self.cog, i)
        self.assertIsNone(i.refusal)
        return i.embed

    async def test_holdings_shows_bonds_still_owed_and_the_one_being_repaid(self):
        repaid = await self.insert_bond(BOB, 500, 525, 0)
        current = await self.insert_bond(BOB, 500, 525, 310)
        later = await self.insert_bond(BOB, 2_000, 2_100, 2_100)
        await self.insert_bond(CARA, 100, 105, 105)
        await self.set(bond_sale_cents=4_000, bond_rate_percent=5)
        embed = await self.holdings(BOB)
        self.assertEqual(embed.author.name, "🏛️ Bonds • Hoard")
        self.assertEqual(embed.title, "24.10 owed to you")
        self.assertIn(f"`#{current}`", embed.description)
        bonds = next(f for f in embed.fields if f.name.startswith("Your bonds"))
        lines = bonds.value.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(f"`#{current}`"))
        self.assertTrue(lines[0].endswith("◀ repaying"))
        self.assertTrue(lines[1].startswith(f"`#{later}`"))
        self.assertNotIn(f"#{repaid}`", bonds.value)
        self.assertNotIn("oldest", bonds.name.lower())
        fields = {f.name.split(" · ")[0]: f.value for f in embed.fields}
        self.assertEqual(fields["For sale"], "**40.00**")
        self.assertEqual(fields["Bond rate"], "5%")

    async def test_holdings_with_nothing_owed(self):
        await self.insert_bond(BOB, 500, 525, 0)
        embed = await self.holdings(BOB)
        self.assertEqual(embed.title, "Nothing owed to you")
        self.assertIsNone(embed.description)
        self.assertEqual(embed.fields, [])

    async def test_holdings_stays_under_discords_embed_ceiling(self):
        # The longest of everything: an animated custom currency emoji, a
        # 100-character server name, a sale open, and a hundred frozen bonds
        # of the largest denomination with seven-digit ids.
        largest = max(BOND_DENOMINATIONS_CENTS)
        owed = bond_owed_cents(largest, 5)
        await self.set(
            currency_emoji="<a:" + "E" * 32 + ":1234567890123456789>",
            bond_sale_cents=largest, bond_rate_percent=5,
        )
        for n in range(100):
            await self.insert_bond(BOB, largest, owed, owed, frozen=1, bond_id=9_000_000 + n)
        embed = await self.holdings(BOB, guild_name="N" * 100)
        self.assertLessEqual(len(embed), 6_000)
        self.assertTrue(embed.fields[-3].value.endswith("and 80 more"))

    async def test_the_loop_pays_bondholders(self):
        await self.db.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (?, ?, 100, 0, 100, 100, 0)",
            (GUILD, BOB),
        )
        await self.set(repayment_pool=0.40)
        await GovernmentCog.government_loop.coro(self.cog)
        self.assertAlmostEqual(await get_currency_balance(self.db, GUILD, BOB), STARTING_BALANCE + 0.40)

    async def test_leaving_and_rejoining_freeze_and_unfreeze(self):
        await self.db.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (?, ?, 100, 0, 100, 100, 0)",
            (GUILD, BOB),
        )
        await self.cog.on_raw_member_remove(SimpleNamespace(guild_id=GUILD, user=SimpleNamespace(id=BOB)))
        self.assertEqual(await outstanding_debt_cents(self.db, GUILD), 0)
        await self.cog.on_member_join(SimpleNamespace(guild=SimpleNamespace(id=GUILD), id=BOB))
        self.assertEqual(await outstanding_debt_cents(self.db, GUILD), 100)

    async def vote_through_the_command(self, voter, candidate_id, bot=False, now=THURSDAY):
        await self.place_drill(voter, now - timedelta(days=10))
        await self.place_drill(candidate_id, now - timedelta(days=10))
        i = FakeInteraction(voter)
        member = SimpleNamespace(id=candidate_id, bot=bot, mention=f"<@{candidate_id}>")
        with patch("utils.government.clock_now", return_value=now):
            await GovernmentCog.vote_mayor.callback(self.cog, i, member)
        return i

    async def test_voting_for_yourself_through_the_command_is_refused(self):
        # A fully eligible voter, on a Thursday, naming themselves.
        i = await self.vote_through_the_command(ALICE, ALICE)
        self.assertEqual(i.refusal, "You can't vote for yourself.")
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])
        votes = await self.db.fetchone("SELECT COUNT(*) AS n FROM government_votes")
        self.assertEqual(votes["n"], 0)
        # And the same voter naming somebody else goes through.
        i = await self.vote_through_the_command(ALICE, BOB)
        self.assertIsNone(i.refusal)

    async def test_voting_for_yourself_is_refused_for_treasurer_too(self):
        await self.place_drill(ALICE, THURSDAY - timedelta(days=10))
        i = FakeInteraction(ALICE)
        member = SimpleNamespace(id=ALICE, bot=False, mention=f"<@{ALICE}>")
        with patch("utils.government.clock_now", return_value=THURSDAY):
            await GovernmentCog.vote_treasurer.callback(self.cog, i, member)
        self.assertEqual(i.refusal, "You can't vote for yourself.")

    async def test_a_member_who_pulled_every_drill_can_still_vote_through_the_command(self):
        # The case 1.5 removed the drill requirement for: a player who took all
        # their drills out and put them back had to wait a week to vote again.
        voter = 556
        await self.db.execute(
            "INSERT INTO drills (guild_id, owner_id, drill_type) VALUES (NULL, ?, 'iron_drill')",
            (voter,),
        )
        await self.place_drill(BOB, THURSDAY - timedelta(days=1))
        i = FakeInteraction(voter)
        member = SimpleNamespace(id=BOB, bot=False, mention=f"<@{BOB}>")
        with patch("utils.government.clock_now", return_value=THURSDAY):
            await GovernmentCog.vote_mayor.callback(self.cog, i, member)
        self.assertIsNone(i.refusal)

    async def test_the_election_day_notice_sets_no_drill_requirement(self):
        async with self.db.transaction() as tx:
            self.assertTrue(await announce_voting(tx, GUILD, THURSDAY))
        row = await self.db.fetchone(
            "SELECT body FROM notifications WHERE scope = 'server' AND guild_id = ? "
            "ORDER BY notification_id DESC LIMIT 1",
            (GUILD,),
        )
        self.assertIn("can't vote for yourself", row["body"])
        self.assertNotIn("drill", row["body"])
