"""
Tests for server shares (utils/shares.py, cogs/shares.py, docs/shares.md)
against a real database.

SupplyTests is the class that matters: it pins that no sale, trade, dividend or
buyback mints or burns anything, and that the only DragonCoin near a share is
what an outside investor exchanges - the promises that keep shares from printing
money.
"""
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cogs.government import GovernmentCog
from cogs.shares import SharesCog
from database.db import Database
from utils.db_helpers import (
    adjust_currency_balance,
    circulating_currency_for,
    ensure_server_row,
    ensure_user_row,
    get_currency_balance,
)
from utils.exchange import buy_dragoncoin, get_dragoncoin_cents, sell_dragoncoin
from utils.government import (
    SHARE_REVENUE_PERCENT,
    GovernmentError,
    collect_revenue,
    due_voting_day,
    game_now,
    member_left,
    outstanding_shares,
    prune_revenue_history,
)
from utils.shares import (
    MAX_OPEN_SHARE_LISTINGS,
    MAX_SHARES,
    MIN_PRICE_FLOOR_CENTS,
    SHARE_FLOOR_WEEKS,
    ShareError,
    available_shares,
    buy_back_shares,
    buy_shares,
    buyback_limit_cents,
    cancel_share_entry,
    expire_share_entries,
    held_shares,
    holdings_of,
    list_shares,
    open_share_sale,
    order_shares,
    pay_dividends,
    price_floor_cents,
    sell_shares,
    set_share_ceiling,
    share_price_floor,
    share_status,
    trailing_revenue,
    withdraw_share_books,
)

GUILD = 6060
OTHER_GUILD = 6161
MAYOR_ID = 101
TREASURER_ID = 102
ALICE = 111
BOB = 222
CARA = 333

STARTING = 100_000.0       # currency each, in every server


class PriceFloorTests(unittest.TestCase):
    def test_it_is_three_months_of_one_shares_dividends_rounded_up(self):
        # 1,000 a week: one share earns 10 a week, 130 over 13 weeks.
        self.assertEqual(price_floor_cents(1000.0), 13_000)
        self.assertEqual(price_floor_cents(1000.01), 13_001)

    def test_a_server_with_little_revenue_still_has_one(self):
        self.assertEqual(MIN_PRICE_FLOOR_CENTS, 1_000)
        self.assertEqual(price_floor_cents(0.0), 1_000)
        self.assertEqual(price_floor_cents(76.0), 1_000)      # 9.88 by the weeks
        self.assertEqual(price_floor_cents(77.0), 1_001)


class _SharesTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._dir.name) / "test.db"))
        await self.db.init_schema()
        for guild in (GUILD, OTHER_GUILD):
            await ensure_server_row(self.db, guild)
            await self.db.execute(
                "UPDATE server_config SET mayor_id = ?, treasurer_id = ?, share_ceiling = 20 "
                "WHERE guild_id = ?",
                (MAYOR_ID, TREASURER_ID, guild),
            )
        for user in (MAYOR_ID, TREASURER_ID, ALICE, BOB, CARA):
            await ensure_user_row(self.db, user)
            for guild in (GUILD, OTHER_GUILD):
                await adjust_currency_balance(self.db, guild, user, STARTING)

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def cfg(self, guild=GUILD):
        return await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (guild,))

    async def set(self, guild=GUILD, **columns):
        assignments = ", ".join(f"{column} = ?" for column in columns)
        await self.db.execute(
            f"UPDATE server_config SET {assignments} WHERE guild_id = ?", (*columns.values(), guild)
        )

    async def money(self, user, guild=GUILD):
        return await get_currency_balance(self.db, guild, user)

    async def assertMoney(self, user, expected, msg=None):
        self.assertAlmostEqual(await self.money(user), expected, places=6, msg=msg)

    async def grant(self, user, shares, guild=GUILD):
        """Shares handed straight to a player, for tests about what happens
        after they are owned."""
        await self.db.execute(
            "INSERT INTO share_holdings (guild_id, holder_id, shares) VALUES (?, ?, ?) "
            "ON CONFLICT (guild_id, holder_id) DO UPDATE SET shares = shares + excluded.shares",
            (guild, user, shares),
        )

    async def tx(self, func, *args, **kwargs):
        async with self.db.transaction() as tx:
            return await func(tx, *args, **kwargs)

    async def revenue_days_ago(self, days, amount, guild=GUILD):
        day = (game_now().date() - timedelta(days=days)).isoformat()
        await self.db.execute(
            "INSERT INTO government_tax_daily (guild_id, day, amount) VALUES (?, ?, ?) "
            "ON CONFLICT (guild_id, day) DO UPDATE SET amount = amount + excluded.amount",
            (guild, day, amount),
        )

    async def week_of_revenue(self, amount, guild=GUILD):
        """`amount` of revenue recorded yesterday, inside the floor's window."""
        await self.revenue_days_ago(1, amount, guild)

    async def steady_revenue(self, amount, guild=GUILD):
        """`amount` in each of the weeks a buyback's limit averages."""
        for week in range(SHARE_FLOOR_WEEKS):
            await self.revenue_days_ago(1 + 7 * week, amount, guild)


class CeilingTests(_SharesTestCase):
    async def test_only_the_treasurer_sets_it_and_only_once_a_day(self):
        with self.assertRaises(GovernmentError):
            await self.tx(set_share_ceiling, GUILD, ALICE, 10)
        await self.tx(set_share_ceiling, GUILD, TREASURER_ID, 10)
        self.assertEqual((await self.cfg())["share_ceiling"], 10)
        with self.assertRaises(GovernmentError):
            await self.tx(set_share_ceiling, GUILD, TREASURER_ID, 12)

    async def test_it_is_capped(self):
        with self.assertRaises(GovernmentError):
            await self.tx(set_share_ceiling, GUILD, TREASURER_ID, MAX_SHARES + 1)

    async def test_lowering_it_cancels_no_shares(self):
        await self.grant(ALICE, 15)
        await self.tx(set_share_ceiling, GUILD, TREASURER_ID, 5)
        self.assertEqual(await outstanding_shares(self.db, GUILD), 15)
        with self.assertRaises(GovernmentError):
            await self.tx(open_share_sale, GUILD, MAYOR_ID, 1, 10_000)


class SaleTests(_SharesTestCase):
    async def test_only_the_mayor_opens_one(self):
        with self.assertRaises(GovernmentError):
            await self.tx(open_share_sale, GUILD, ALICE, 5, 10_000)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        cfg = await self.cfg()
        self.assertEqual((cfg["share_sale_quantity"], cfg["share_sale_price_cents"]), (5, 10_000))

    async def test_it_must_fit_under_the_ceiling(self):
        await self.grant(ALICE, 18)
        with self.assertRaises(GovernmentError):
            await self.tx(open_share_sale, GUILD, MAYOR_ID, 3, 10_000)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 2, 10_000)

    async def test_it_may_not_ask_less_than_the_floor(self):
        await self.week_of_revenue(1000.0)
        self.assertEqual(await share_price_floor(self.db, GUILD), 13_000)
        with self.assertRaisesRegex(GovernmentError, "130.00: three months of its dividends"):
            await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 12_999)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 13_000)

    async def test_a_server_with_no_revenue_cannot_give_its_shares_away(self):
        with self.assertRaisesRegex(GovernmentError, r"less than .*10\.00\.$"):
            await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 999)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 1_000)

    async def test_it_sells_nothing_while_its_price_is_under_the_floor(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        await self.week_of_revenue(1000.0)                     # the floor is now 130.00
        with self.assertRaisesRegex(ShareError, "No shares are for sale here"):
            await self.tx(buy_shares, GUILD, ALICE, 1)
        status = await share_status(self.db, GUILD)
        self.assertEqual((status.sale_quantity, status.sale_paused, status.best_ask_cents), (0, True, None))
        # Reopened at the floor, it sells again.
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 13_000)
        await self.tx(buy_shares, GUILD, ALICE, 1)
        self.assertFalse((await share_status(self.db, GUILD)).sale_paused)

    async def test_a_paused_sale_resumes_when_the_floor_falls_back(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        await self.week_of_revenue(1000.0)
        self.assertTrue((await share_status(self.db, GUILD)).sale_paused)
        await self.db.execute("DELETE FROM government_tax_daily")
        await self.tx(buy_shares, GUILD, ALICE, 5)

    async def test_the_floor_counts_the_shareholders_slice_too(self):
        yesterday = (game_now().date() - timedelta(days=1)).isoformat()
        await self.db.execute(
            "INSERT INTO government_tax_daily (guild_id, day, amount, dividends) VALUES (?, ?, 800, 200)",
            (GUILD, yesterday),
        )
        self.assertEqual(await share_price_floor(self.db, GUILD), 13_000)

    async def test_zero_withdraws_it(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 0, 0)
        self.assertEqual((await self.cfg())["share_sale_quantity"], 0)

    async def test_buying_from_it_pays_the_treasury_and_no_tax(self):
        await self.set(market_tax_percent=10.0)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        trade = await self.tx(buy_shares, GUILD, ALICE, 3)
        self.assertEqual(trade.total_cents, 30_000)
        await self.assertMoney(ALICE, STARTING - 300)
        self.assertAlmostEqual(trade.balance_after, STARTING - 300)
        self.assertEqual(await held_shares(self.db, GUILD, ALICE), 3)
        cfg = await self.cfg()
        self.assertEqual(cfg["share_sale_quantity"], 2)
        self.assertAlmostEqual(cfg["treasury"], 300)
        self.assertEqual(await self.db.fetchall("SELECT * FROM government_tax_daily"), [], "capital, not revenue")

    async def test_a_lowered_ceiling_limits_what_the_sale_can_still_sell(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 10, 10_000)
        await self.set(share_ceiling=4)
        with self.assertRaises(ShareError):
            await self.tx(buy_shares, GUILD, ALICE, 5)
        await self.tx(buy_shares, GUILD, ALICE, 4)
        self.assertEqual(await outstanding_shares(self.db, GUILD), 4)

    async def test_it_ends_when_the_mayor_leaves(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        await self.tx(member_left, GUILD, MAYOR_ID)
        self.assertEqual((await self.cfg())["share_sale_quantity"], 0)

    async def test_a_buyer_who_cannot_pay_gets_nothing(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 5_000_000)
        with self.assertRaisesRegex(ShareError, "costs .*150,000.00, but you have .*100,000.00"):
            await self.tx(buy_shares, GUILD, ALICE, 3)
        await self.assertMoney(ALICE, STARTING)
        self.assertEqual(await held_shares(self.db, GUILD, ALICE), 0)
        self.assertEqual((await self.cfg())["share_sale_quantity"], 5)

    async def test_it_takes_only_that_servers_currency(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        await self.db.execute(
            "UPDATE server_currency_balances SET balance = 0 WHERE guild_id = ? AND user_id = ?", (GUILD, ALICE)
        )
        await self.db.execute("UPDATE users SET dragoncoin_cents = 100000 WHERE user_id = ?", (ALICE,))
        with self.assertRaises(ShareError):
            await self.tx(buy_shares, GUILD, ALICE, 1)
        self.assertEqual(await get_dragoncoin_cents(self.db, ALICE), 100_000)
        await self.assertMoney(ALICE, 0)


class BookTests(_SharesTestCase):
    async def test_buying_takes_the_cheapest_first_and_players_first_at_one_price(self):
        await self.grant(BOB, 5)
        await self.grant(CARA, 5)
        await self.tx(list_shares, GUILD, BOB, 2, 12_000)
        await self.tx(list_shares, GUILD, CARA, 2, 10_000)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        trade = await self.tx(buy_shares, GUILD, ALICE, 5)
        legs = [(fill.source, fill.counterparty, fill.quantity, fill.price_cents) for fill in trade.fills]
        self.assertEqual(legs, [
            ("player", CARA, 2, 10_000), ("government", None, 3, 10_000),
        ])

    async def test_your_own_listings_are_skipped(self):
        await self.grant(ALICE, 5)
        await self.tx(list_shares, GUILD, ALICE, 2, 10_000)
        with self.assertRaises(ShareError):
            await self.tx(buy_shares, GUILD, ALICE, 1)

    async def test_a_purchase_is_all_or_nothing(self):
        await self.grant(BOB, 5)
        await self.tx(list_shares, GUILD, BOB, 2, 10_000)
        with self.assertRaises(ShareError):
            await self.tx(buy_shares, GUILD, ALICE, 3)
        self.assertEqual(await held_shares(self.db, GUILD, BOB), 5)

    async def test_a_purchase_at_several_prices_is_quoted_before_it_is_made(self):
        await self.grant(BOB, 5)
        await self.tx(list_shares, GUILD, BOB, 1, 1_000)
        await self.tx(list_shares, GUILD, BOB, 4, 2_000_000)
        with self.assertRaises(ShareError) as refused:
            await self.tx(buy_shares, GUILD, ALICE, 5)
        self.assertIn("80,010.00", str(refused.exception))
        self.assertIn("`max_price:20000.00`", str(refused.exception))
        self.assertEqual((await self.money(ALICE), await held_shares(self.db, GUILD, ALICE)), (STARTING, 0))
        # The limit it names accepts exactly what it quoted.
        trade = await self.tx(buy_shares, GUILD, ALICE, 5, 2_000_000)
        self.assertEqual(trade.total_cents, 8_001_000)

    async def test_a_purchase_at_one_price_needs_no_limit(self):
        await self.grant(BOB, 5)
        await self.tx(list_shares, GUILD, BOB, 2, 10_000)
        await self.tx(list_shares, GUILD, BOB, 3, 10_000)
        self.assertEqual((await self.tx(buy_shares, GUILD, ALICE, 5)).total_cents, 50_000)

    async def test_a_purchase_never_goes_over_its_limit(self):
        await self.grant(BOB, 5)
        await self.tx(list_shares, GUILD, BOB, 1, 10_000)
        await self.tx(list_shares, GUILD, BOB, 4, 11_000)
        with self.assertRaisesRegex(ShareError, "Only 1 shares are for sale here at .* or less"):
            await self.tx(buy_shares, GUILD, ALICE, 2, 10_000)
        with self.assertRaisesRegex(ShareError, "No shares are for sale here at .* or less"):
            await self.tx(buy_shares, GUILD, ALICE, 1, 9_000)
        self.assertEqual((await self.tx(buy_shares, GUILD, ALICE, 1, 10_000)).total_cents, 10_000)

    async def test_the_limit_holds_the_governments_sale_too(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        with self.assertRaisesRegex(ShareError, "No shares are for sale here at"):
            await self.tx(buy_shares, GUILD, ALICE, 1, 9_000)

    async def test_a_sale_at_several_prices_is_quoted_before_it_is_made(self):
        await self.grant(BOB, 5)
        await self.tx(order_shares, GUILD, ALICE, 1, 500_000)
        await self.tx(order_shares, GUILD, CARA, 4, 1_000)
        with self.assertRaises(ShareError) as refused:
            await self.tx(sell_shares, GUILD, BOB, 5)
        self.assertIn("5,040.00", str(refused.exception))
        self.assertIn("`min_price:10.00`", str(refused.exception))
        self.assertEqual((await self.money(BOB), await held_shares(self.db, GUILD, BOB)), (STARTING, 5))
        with self.assertRaisesRegex(ShareError, "Only 1 shares are bid for here at .* or more"):
            await self.tx(sell_shares, GUILD, BOB, 2, 2_000)
        self.assertEqual((await self.tx(sell_shares, GUILD, BOB, 5, 1_000)).total_cents, 504_000)

    async def test_the_status_counts_the_shares_at_the_best_prices(self):
        await self.grant(BOB, 9)
        await self.tx(list_shares, GUILD, BOB, 1, 10_000)
        await self.tx(list_shares, GUILD, BOB, 2, 10_000)
        await self.tx(list_shares, GUILD, BOB, 4, 90_000)
        await self.tx(order_shares, GUILD, ALICE, 3, 8_000)
        await self.tx(order_shares, GUILD, CARA, 6, 7_000)
        status = await share_status(self.db, GUILD)
        self.assertEqual((status.best_ask_cents, status.best_ask_quantity), (10_000, 3))
        self.assertEqual((status.best_bid_cents, status.best_bid_quantity), (8_000, 3))
        # The government's sale counts at the same price, and replaces a dearer best.
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        self.assertEqual((await share_status(self.db, GUILD)).best_ask_quantity, 8)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 9_000)
        status = await share_status(self.db, GUILD)
        self.assertEqual((status.best_ask_cents, status.best_ask_quantity), (9_000, 5))

    async def test_a_listing_reserves_its_shares_and_they_keep_earning(self):
        await self.grant(BOB, 5)
        await self.tx(list_shares, GUILD, BOB, 4, 10_000)
        self.assertEqual(await available_shares(self.db, GUILD, BOB), 1)
        with self.assertRaises(ShareError):
            await self.tx(list_shares, GUILD, BOB, 2, 10_000)
        await self.tx(collect_revenue, GUILD, 1_000.0)
        await self.tx(pay_dividends, GUILD)
        await self.assertMoney(BOB, STARTING + 50)             # 5% of 1,000

    async def test_selling_fills_the_dearest_bid_from_its_escrow(self):
        await self.grant(BOB, 5)
        await self.tx(order_shares, GUILD, ALICE, 3, 20_000)
        await self.tx(order_shares, GUILD, CARA, 3, 25_000)
        await self.assertMoney(ALICE, STARTING - 600)
        trade = await self.tx(sell_shares, GUILD, BOB, 4, 20_000)
        self.assertEqual(trade.total_cents, 3 * 25_000 + 1 * 20_000)
        await self.assertMoney(BOB, STARTING + 950)
        self.assertEqual(await held_shares(self.db, GUILD, CARA), 3)
        self.assertEqual(await held_shares(self.db, GUILD, ALICE), 1)
        self.assertEqual(await held_shares(self.db, GUILD, BOB), 1)

    async def test_listed_shares_cannot_be_sold_into_a_bid(self):
        await self.grant(BOB, 2)
        await self.tx(list_shares, GUILD, BOB, 2, 10_000)
        await self.tx(order_shares, GUILD, ALICE, 1, 50_000)
        with self.assertRaises(ShareError):
            await self.tx(sell_shares, GUILD, BOB, 1)

    async def test_cancelling_an_order_returns_its_currency(self):
        order_id = await self.tx(order_shares, GUILD, ALICE, 3, 20_000)
        _, refund = await self.tx(cancel_share_entry, GUILD, ALICE, "order", order_id)
        self.assertEqual(refund, 60_000)
        await self.assertMoney(ALICE, STARTING)

    async def test_cancelling_a_listing_frees_its_shares(self):
        await self.grant(BOB, 3)
        listing_id = await self.tx(list_shares, GUILD, BOB, 3, 10_000)
        await self.tx(cancel_share_entry, GUILD, BOB, "listing", listing_id)
        self.assertEqual(await available_shares(self.db, GUILD, BOB), 3)

    async def test_nobody_cancels_anyone_elses_entry(self):
        order_id = await self.tx(order_shares, GUILD, ALICE, 3, 20_000)
        with self.assertRaises(ShareError):
            await self.tx(cancel_share_entry, GUILD, BOB, "order", order_id)

    async def test_entries_are_limited(self):
        await self.grant(BOB, 10)
        for _ in range(MAX_OPEN_SHARE_LISTINGS):
            await self.tx(list_shares, GUILD, BOB, 1, 10_000)
        with self.assertRaises(ShareError):
            await self.tx(list_shares, GUILD, BOB, 1, 10_000)

    async def test_expired_entries_are_never_filled_and_the_sweep_refunds_bids(self):
        await self.grant(BOB, 3)
        await self.tx(list_shares, GUILD, BOB, 3, 10_000)
        await self.tx(order_shares, GUILD, ALICE, 2, 20_000)
        await self.db.execute("UPDATE share_listings SET expires_at = datetime('now', '-1 minute')")
        await self.db.execute("UPDATE share_orders SET expires_at = datetime('now', '-1 minute')")
        with self.assertRaises(ShareError):
            await self.tx(buy_shares, GUILD, CARA, 1)
        with self.assertRaises(ShareError):
            await self.tx(sell_shares, GUILD, BOB, 1)
        self.assertEqual(await available_shares(self.db, GUILD, BOB), 3, "an expired listing reserves nothing")
        listings, orders = await self.tx(expire_share_entries, GUILD)
        self.assertEqual((len(listings), [refund for _, refund in orders]), (1, [40_000]))
        await self.assertMoney(ALICE, STARTING)

    async def test_removing_the_bot_withdraws_the_books_and_keeps_the_shares(self):
        await self.grant(BOB, 3)
        await self.tx(list_shares, GUILD, BOB, 3, 10_000)
        await self.tx(order_shares, GUILD, ALICE, 2, 20_000)
        self.assertEqual(await self.tx(withdraw_share_books, GUILD), 2)
        await self.assertMoney(ALICE, STARTING)
        self.assertEqual(await held_shares(self.db, GUILD, BOB), 3)


class MarketTaxTests(_SharesTestCase):
    """A trade between players pays the Market Tax out of what the seller gets,
    as every other player trade does."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.set(market_tax_percent=10.0)
        await self.grant(BOB, 10)

    async def test_the_seller_of_a_listing_pays_it_and_the_buyer_does_not(self):
        await self.tx(list_shares, GUILD, BOB, 5, 10_000)
        await self.tx(buy_shares, GUILD, ALICE, 5)
        await self.assertMoney(ALICE, STARTING - 500)
        await self.assertMoney(BOB, STARTING + 450)

    async def test_selling_into_a_bid_pays_it(self):
        await self.tx(order_shares, GUILD, ALICE, 5, 10_000)
        trade = await self.tx(sell_shares, GUILD, BOB, 5)
        self.assertEqual((trade.total_cents, trade.tax_percent), (50_000, 10.0))
        self.assertAlmostEqual(trade.tax, 50)
        self.assertAlmostEqual(trade.balance_after, STARTING + 450)
        await self.assertMoney(ALICE, STARTING - 500, "the bid was all they pay")

    async def test_it_is_revenue_and_shareholders_get_their_slice(self):
        await self.tx(list_shares, GUILD, BOB, 5, 10_000)
        await self.tx(buy_shares, GUILD, ALICE, 5)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["dividend_pool"], 5)         # ten shares: 10% of 50
        self.assertAlmostEqual(cfg["treasury"], 45)

    async def test_the_slice_counts_every_share_once_whichever_way_they_moved(self):
        """The tax is collected after the shares have moved. Collected between
        the two halves of a sale, it would count ten shares as five or fifteen."""
        await self.tx(order_shares, GUILD, ALICE, 5, 10_000)
        await self.tx(sell_shares, GUILD, BOB, 5)
        self.assertAlmostEqual((await self.cfg())["dividend_pool"], 5)

    async def test_its_slice_goes_to_the_new_holders(self):
        await self.tx(list_shares, GUILD, BOB, 10, 10_000)
        await self.tx(buy_shares, GUILD, ALICE, 10)
        self.assertEqual(list(await self.tx(pay_dividends, GUILD)), [ALICE])

    async def test_a_buyback_pays_none(self):
        await self.set(treasury=1_000.0)
        await self.tx(list_shares, GUILD, BOB, 2, 1_000)
        await self.tx(buy_back_shares, GUILD, MAYOR_ID, 2, 1_000)
        await self.assertMoney(BOB, STARTING + 20)
        self.assertEqual(await self.db.fetchall("SELECT * FROM government_tax_daily"), [])


class BuybackTests(_SharesTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.steady_revenue(1000.0)                      # a floor of 130.00
        await self.set(treasury=1_000.0)
        await self.grant(BOB, 6)

    async def test_it_retires_shares_and_the_treasury_pays_the_seller(self):
        await self.tx(list_shares, GUILD, BOB, 4, 10_000)
        bought = await self.tx(buy_back_shares, GUILD, MAYOR_ID, 3, 13_000)
        self.assertEqual(sum(fill.quantity for fill in bought.fills), 3)
        self.assertAlmostEqual(bought.cost, 300)
        self.assertEqual(await outstanding_shares(self.db, GUILD), 3)
        await self.assertMoney(BOB, STARTING + 300)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["treasury"], 700)
        self.assertEqual(cfg["currency_burned_total"], 0, "the seller was paid it")
        self.assertEqual(cfg["mining_slot_credit"], 0, "a buyback buys the server nothing it keeps")

    async def test_it_never_pays_more_than_the_floor(self):
        await self.tx(list_shares, GUILD, BOB, 4, 14_000)
        with self.assertRaises(GovernmentError):
            await self.tx(buy_back_shares, GUILD, MAYOR_ID, 1, 500_000)
        self.assertEqual(await outstanding_shares(self.db, GUILD), 6)

    async def test_at_steady_revenue_its_limit_is_the_floor(self):
        self.assertEqual(await share_price_floor(self.db, GUILD), 13_000)
        self.assertEqual(await buyback_limit_cents(self.db, GUILD), 13_000)

    async def test_a_good_week_does_not_raise_its_limit_to_the_floor(self):
        await self.week_of_revenue(4000.0)
        self.assertEqual(await share_price_floor(self.db, GUILD), 65_000)
        # 17,000 over 13 weeks: one share earned 170.
        self.assertEqual(await buyback_limit_cents(self.db, GUILD), 17_000)
        await self.tx(list_shares, GUILD, BOB, 1, 18_000)
        with self.assertRaises(GovernmentError):
            await self.tx(buy_back_shares, GUILD, MAYOR_ID, 1, 500_000)

    async def test_after_a_bad_week_its_limit_is_the_floor(self):
        await self.db.execute(
            "DELETE FROM government_tax_daily WHERE day = ?",
            ((game_now().date() - timedelta(days=1)).isoformat(),),
        )
        self.assertEqual(await share_price_floor(self.db, GUILD), MIN_PRICE_FLOOR_CENTS)
        self.assertEqual(await buyback_limit_cents(self.db, GUILD), MIN_PRICE_FLOOR_CENTS)

    async def test_holders_cannot_profit_from_tax_they_pay_themselves(self):
        """Every share there can be, held by one group that pays the server a
        tax - trading shares among themselves is one way to - and is bought out
        at the limit it raised."""
        tax = 5_000.0
        before = await buyback_limit_cents(self.db, GUILD)
        await self.week_of_revenue(tax)
        raised = await buyback_limit_cents(self.db, GUILD) - before
        dividends = tax * MAX_SHARES * SHARE_REVENUE_PERCENT / 100
        returned = dividends + raised * MAX_SHARES / 100
        self.assertEqual((dividends, returned), (2_000.0, 4_000.0))
        self.assertLess(returned, tax)

    async def test_the_history_it_reads_is_never_pruned(self):
        oldest = SHARE_FLOOR_WEEKS * 7
        before = await trailing_revenue(self.db, GUILD, days=oldest)
        await self.revenue_days_ago(oldest, 700.0)
        await prune_revenue_history(self.db)
        self.assertAlmostEqual(await trailing_revenue(self.db, GUILD, days=oldest), before + 700.0)

    async def test_only_the_mayor_and_only_what_the_treasury_holds(self):
        await self.tx(list_shares, GUILD, BOB, 4, 13_000)
        with self.assertRaises(GovernmentError):
            await self.tx(buy_back_shares, GUILD, ALICE, 1, 13_000)
        await self.set(treasury=100.0)
        with self.assertRaises(GovernmentError):
            await self.tx(buy_back_shares, GUILD, MAYOR_ID, 1, 13_000)

    async def test_it_frees_room_under_the_ceiling(self):
        await self.set(share_ceiling=6)
        with self.assertRaises(GovernmentError):
            await self.tx(open_share_sale, GUILD, MAYOR_ID, 1, 13_000)
        await self.tx(list_shares, GUILD, BOB, 2, 13_000)
        await self.tx(buy_back_shares, GUILD, MAYOR_ID, 2, 13_000)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 2, 13_000)


class EarnedDividendTests(_SharesTestCase):
    """Revenue already set aside belongs to whoever held the shares when it
    came in, whatever is traded before the hourly payout."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.grant(ALICE, 10)

    async def earn(self):
        """100 for Alice's ten shares."""
        await self.tx(collect_revenue, GUILD, 1_000.0)

    async def test_new_shares_take_nothing_from_old_holders(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 10, 1_000)
        await self.earn()
        await self.tx(buy_shares, GUILD, BOB, 10)
        await self.tx(pay_dividends, GUILD)
        await self.assertMoney(ALICE, STARTING + 100)
        await self.assertMoney(BOB, STARTING - 100, "the price of ten shares, and no dividend")

    async def test_a_listing_that_sells_keeps_what_it_earned(self):
        await self.tx(list_shares, GUILD, ALICE, 10, 5_000)
        await self.earn()
        await self.tx(buy_shares, GUILD, BOB, 10)
        await self.tx(pay_dividends, GUILD)
        await self.assertMoney(ALICE, STARTING + 500 + 100)
        await self.assertMoney(BOB, STARTING - 500)

    async def test_selling_into_a_bid_keeps_what_was_earned(self):
        await self.tx(order_shares, GUILD, BOB, 10, 5_000)
        await self.earn()
        await self.tx(sell_shares, GUILD, ALICE, 10)
        await self.tx(pay_dividends, GUILD)
        await self.assertMoney(ALICE, STARTING + 500 + 100)
        await self.assertMoney(BOB, STARTING - 500)

    async def test_a_buyback_of_every_share_pays_what_they_earned(self):
        await self.set(treasury=1_000.0)
        await self.tx(list_shares, GUILD, ALICE, 10, 1_000)
        await self.earn()
        await self.tx(buy_back_shares, GUILD, MAYOR_ID, 10, 1_000)
        await self.assertMoney(ALICE, STARTING + 100 + 100)
        cfg = await self.cfg()
        self.assertEqual(cfg["dividend_pool"], 0)
        self.assertAlmostEqual(cfg["treasury"], 1_000 + 900 - 100, msg="the shareholders' 100 is not the government's")

    async def test_a_refused_trade_pays_nothing_out(self):
        await self.earn()
        with self.assertRaises(ShareError):
            await self.tx(buy_shares, GUILD, BOB, 1)
        await self.assertMoney(ALICE, STARTING)
        self.assertAlmostEqual((await self.cfg())["dividend_pool"], 100)


class DividendTests(_SharesTestCase):
    async def test_shareholders_are_paid_off_the_top(self):
        await self.grant(ALICE, 10)
        await self.tx(collect_revenue, GUILD, 100.0)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["dividend_pool"], 10)
        self.assertAlmostEqual(cfg["treasury"], 90)
        day = await self.db.fetchone("SELECT amount, dividends FROM government_tax_daily WHERE guild_id = ?", (GUILD,))
        self.assertAlmostEqual(day["amount"], 90, msg="the debt cap reads only what the government kept")
        self.assertAlmostEqual(day["dividends"], 10)

    async def test_bonds_still_get_what_the_government_keeps(self):
        await self.grant(ALICE, 10)
        await self.db.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (?, ?, 500, 0, 500, 500, 0)",
            (GUILD, BOB),
        )
        await self.tx(collect_revenue, GUILD, 100.0)
        cfg = await self.cfg()
        self.assertAlmostEqual(cfg["dividend_pool"], 10)
        self.assertAlmostEqual(cfg["repayment_pool"], 90)

    async def test_no_shares_means_no_slice(self):
        await self.tx(collect_revenue, GUILD, 100.0)
        self.assertEqual((await self.cfg())["dividend_pool"], 0)

    async def test_the_pool_is_split_by_shares_and_paid_in_full(self):
        await self.grant(ALICE, 3)
        await self.grant(BOB, 1)
        await self.set(dividend_pool=45.0)
        paid = await self.tx(pay_dividends, GUILD)
        self.assertEqual(paid, {ALICE: 33.75, BOB: 11.25})
        await self.assertMoney(ALICE, STARTING + 33.75)
        await self.assertMoney(BOB, STARTING + 11.25)
        self.assertEqual((await self.cfg())["dividend_pool"], 0)

    async def test_a_holding_records_all_it_has_been_paid(self):
        await self.grant(ALICE, 3)
        for _ in range(2):
            await self.set(dividend_pool=45.0)
            await self.tx(pay_dividends, GUILD)
        self.assertAlmostEqual((await holdings_of(self.db, ALICE))[0]["dividends_paid"], 90)

    async def test_a_small_holder_gets_their_exact_share_of_many_tiny_pools(self):
        await self.grant(ALICE, 39)
        await self.grant(BOB, 1)
        for _ in range(1_000):
            await self.set(dividend_pool=0.01)
            await self.tx(pay_dividends, GUILD)
        await self.assertMoney(BOB, STARTING + 0.25)

    async def test_a_holder_who_has_left_keeps_earning_there(self):
        await self.grant(ALICE, 2)
        await self.tx(member_left, GUILD, ALICE)
        await self.set(dividend_pool=20.0)
        await self.tx(pay_dividends, GUILD)
        await self.assertMoney(ALICE, STARTING + 20)

    async def test_with_nobody_holding_a_share_the_pool_goes_back_to_the_government(self):
        await self.set(dividend_pool=5.0)
        await self.tx(pay_dividends, GUILD)
        cfg = await self.cfg()
        self.assertEqual(cfg["dividend_pool"], 0)
        self.assertAlmostEqual(cfg["treasury"], 5)


class SupplyTests(_SharesTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.set(market_tax_percent=10.0, exchange_tax_percent=10.0)

    async def assertNothingMade(self, func):
        """Runs `func` and checks it left the server's money supply, what it has
        ever minted and burned, and all the DragonCoin there is as they were."""
        async def totals():
            cfg = await self.cfg()
            coins = await self.db.fetchone("SELECT SUM(dragoncoin_cents) AS n FROM users")
            return cfg["currency_minted_total"], cfg["currency_burned_total"], coins["n"]
        supply, before = await circulating_currency_for(self.db, GUILD), await totals()
        await func()
        self.assertAlmostEqual(await circulating_currency_for(self.db, GUILD), supply, places=6)
        self.assertEqual(await totals(), before)

    async def test_a_government_sale_makes_nothing(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 7_000)
        await self.assertNothingMade(lambda: self.tx(buy_shares, GUILD, ALICE, 5))

    async def test_a_dividend_makes_nothing(self):
        await self.grant(ALICE, 3)
        await self.grant(BOB, 4)
        await self.set(dividend_pool=25.0)
        await self.assertNothingMade(lambda: self.tx(pay_dividends, GUILD))

    async def test_a_buyback_makes_nothing(self):
        await self.grant(BOB, 5)
        await self.set(treasury=1_000.0, dividend_pool=25.0)
        await self.tx(list_shares, GUILD, BOB, 5, 1_000)
        await self.assertNothingMade(lambda: self.tx(buy_back_shares, GUILD, MAYOR_ID, 5, 1_000))

    async def test_trades_between_players_make_nothing(self):
        await self.grant(BOB, 5)

        async def trade():
            await self.tx(list_shares, GUILD, BOB, 2, 30_000)
            await self.tx(buy_shares, GUILD, ALICE, 2)
            await self.tx(order_shares, GUILD, CARA, 3, 25_000)
            await self.tx(sell_shares, GUILD, BOB, 3)

        await self.assertNothingMade(trade)
        self.assertEqual(await outstanding_shares(self.db, GUILD), 5)

    async def test_a_bid_still_counts_as_money_while_it_waits(self):
        async def bid_and_cancel():
            order_id = await self.tx(order_shares, GUILD, ALICE, 3, 25_000)
            await self.assertMoney(ALICE, STARTING - 750)
            self.assertAlmostEqual(await circulating_currency_for(self.db, GUILD), 5 * STARTING)
            await self.tx(cancel_share_entry, GUILD, ALICE, "order", order_id)

        await self.assertNothingMade(bid_and_cancel)

    async def test_an_outside_investor_pays_the_exchange_tax_both_ways(self):
        """From DragonCoin to a share and back: the server taxes the way in and
        the way out, and existing shareholders earn from it."""
        await self.db.execute(
            "UPDATE server_currency_balances SET balance = 0 WHERE guild_id = ? AND user_id = ?", (GUILD, ALICE)
        )
        await self.db.execute("UPDATE users SET dragoncoin_cents = 100 WHERE user_id = ?", (ALICE,))
        await self.grant(BOB, 10)
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)

        await self.tx(sell_dragoncoin, GUILD, ALICE, 100)       # 1.00 DC is 1,000, less 10%
        await self.assertMoney(ALICE, 900)
        await self.tx(pay_dividends, GUILD)
        await self.assertMoney(BOB, STARTING + 10)              # ten shares: 10% of the 100 tax

        await self.tx(buy_shares, GUILD, ALICE, 5)
        await self.assertMoney(ALICE, 400)
        await self.set(dividend_pool=150.0)                     # fifteen shares: 10 each
        await self.tx(pay_dividends, GUILD)
        await self.assertMoney(ALICE, 450)

        await self.tx(buy_dragoncoin, GUILD, ALICE, 40)         # 0.40 DC is 400, plus 10%
        await self.assertMoney(ALICE, 10)
        self.assertEqual(await get_dragoncoin_cents(self.db, ALICE), 40)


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

    def text(self):
        embed = self.embed
        return (embed.title or "") + (embed.description or "") + "".join(
            field.name + field.value for field in embed.fields
        )


class CogTests(_SharesTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cog = SharesCog.__new__(SharesCog)
        self.cog.db = self.db
        self.cog.bot = SimpleNamespace(get_guild=lambda guild_id: None)
        self.government = GovernmentCog.__new__(GovernmentCog)
        self.government.db = self.db
        self.government.bot = SimpleNamespace(get_guild=lambda guild_id: None)

    async def test_buying_trades_only_the_shares_of_the_server_it_is_run_in(self):
        await self.tx(open_share_sale, OTHER_GUILD, MAYOR_ID, 5, 10_000)
        i = FakeInteraction(ALICE, GUILD)
        await SharesCog.shares_buy.callback(self.cog, i, 1)
        self.assertIn("No shares are for sale here", i.refusal)
        i = FakeInteraction(ALICE, OTHER_GUILD)
        await SharesCog.shares_buy.callback(self.cog, i, 1)
        self.assertIsNone(i.refusal)
        self.assertEqual(await held_shares(self.db, OTHER_GUILD, ALICE), 1)
        self.assertEqual(await held_shares(self.db, GUILD, ALICE), 0)

    async def test_every_trading_command_refuses_outside_a_server(self):
        for command, args in (
            (SharesCog.shares_status, ()),
            (SharesCog.shares_buy, (1,)),
            (SharesCog.shares_sell, (1,)),
            (SharesCog.shares_list, (1, 100.0)),
            (SharesCog.shares_order, (1, 100.0)),
            (SharesCog.shares_cancel, ("order:1",)),
        ):
            with self.subTest(command=command.name):
                i = FakeInteraction(ALICE, None)
                await command.callback(self.cog, i, *args)
                self.assertIn("server", i.refusal)

    async def test_the_status_page_and_holdings_render(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        await self.grant(ALICE, 3)
        i = FakeInteraction(ALICE)
        await SharesCog.shares_status.callback(self.cog, i)
        self.assertIn("3 of 20 shares", i.text())
        self.assertIn("Government sale", i.text())
        i = FakeInteraction(ALICE)
        await SharesCog.shares_holdings.callback(self.cog, i)
        self.assertEqual(i.embed.title, "3 shares in 1 server")
        self.assertIn("0.00 in dividends", i.text())

    async def test_the_status_page_shows_a_paused_sale_and_how_many_are_on_offer(self):
        await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
        await self.week_of_revenue(1000.0)
        await self.grant(BOB, 1)
        await self.tx(list_shares, GUILD, BOB, 1, 20_000)
        i = FakeInteraction(ALICE)
        await SharesCog.shares_status.callback(self.cog, i)
        self.assertIn("Government sale paused", i.embed.description)
        self.assertIn("under the price floor", i.embed.description)
        best = next(field.value for field in i.embed.fields if field.name == "Best price")
        ask, bid = best.splitlines()
        self.assertTrue(ask.endswith("200.00 · 1 share"), ask)
        self.assertEqual(bid, "Bid —")

    async def test_the_price_limits_travel_through_the_commands(self):
        await self.grant(BOB, 5)
        await self.tx(list_shares, GUILD, BOB, 1, 1_000)
        await self.tx(list_shares, GUILD, BOB, 4, 2_000_000)
        i = FakeInteraction(ALICE)
        await SharesCog.shares_buy.callback(self.cog, i, 5)
        self.assertIn("80,010.00", i.refusal)
        i = FakeInteraction(ALICE)
        await SharesCog.shares_buy.callback(self.cog, i, 5, 20_000.0)
        self.assertIsNone(i.refusal)
        self.assertIn("80,010.00", i.text())

        await self.tx(order_shares, GUILD, BOB, 1, 300_000)
        await self.tx(order_shares, GUILD, CARA, 1, 100_000)
        i = FakeInteraction(ALICE)
        await SharesCog.shares_sell.callback(self.cog, i, 2)
        self.assertIn("`min_price:1000.00`", i.refusal)
        i = FakeInteraction(ALICE)
        await SharesCog.shares_sell.callback(self.cog, i, 2, 1_000.0)
        self.assertIsNone(i.refusal)
        self.assertEqual(await held_shares(self.db, GUILD, ALICE), 3)

    async def test_a_mayor_who_has_lost_sells_nothing_more(self):
        """A finished vote is counted before the sale is shown or bought from,
        rather than up to an hour later."""
        for command, args in ((SharesCog.shares_buy, (1,)), (SharesCog.shares_status, ())):
            with self.subTest(command=command.name):
                await self.set(mayor_id=MAYOR_ID)
                await self.tx(open_share_sale, GUILD, MAYOR_ID, 5, 10_000)
                await self.db.execute(
                    "INSERT INTO government_votes (guild_id, voting_day, office, voter_id, candidate_id) "
                    "VALUES (?, ?, 'mayor', ?, ?)",
                    (GUILD, due_voting_day(), BOB, CARA),
                )
                i = FakeInteraction(ALICE)
                await command.callback(self.cog, i, *args)
                self.assertIn("No shares are for sale here" if args else "No government sale", i.refusal or i.text())
                cfg = await self.cfg()
                self.assertEqual((cfg["mayor_id"], cfg["share_sale_quantity"]), (CARA, 0))

    async def test_the_treasurer_and_mayor_commands(self):
        i = FakeInteraction(TREASURER_ID)
        await GovernmentCog.treasurer_shares.callback(self.government, i, 8)
        self.assertIsNone(i.refusal)
        self.assertEqual((await self.cfg())["share_ceiling"], 8)

        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_shares.callback(self.government, i, 3, None)
        self.assertIn("price", i.refusal)
        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_shares.callback(self.government, i, 3, 250.5)
        self.assertIsNone(i.refusal)
        self.assertIn("250.50 each", i.text())
        self.assertEqual((await self.cfg())["share_sale_price_cents"], 25_050)

    async def test_the_buyback_command_shows_the_treasury_spend(self):
        await self.set(treasury=100.0)
        await self.grant(BOB, 2)
        await self.tx(list_shares, GUILD, BOB, 1, 1_000)
        i = FakeInteraction(MAYOR_ID)
        await GovernmentCog.mayor_buyback.callback(self.government, i, 1, 10.0)
        self.assertIsNone(i.refusal)
        self.assertIn("retired **1**", i.embed.description)
        self.assertAlmostEqual((await self.cfg())["treasury"], 90)

    async def test_the_receipts_are_in_the_servers_currency(self):
        await self.set(currency_emoji="🦴", market_tax_percent=10.0)
        await self.grant(BOB, 5)
        i = FakeInteraction(BOB)
        await SharesCog.shares_list.callback(self.cog, i, 2, 100.0)
        self.assertIn("🦴 100.00 each", i.text())
        self.assertIn("You receive · 10% Market Tax today🦴 180.00", i.text())
        i = FakeInteraction(ALICE)
        await SharesCog.shares_buy.callback(self.cog, i, 2)
        self.assertIn("🦴 **200.00** (99,800.00 remaining)", i.text())
        i = FakeInteraction(ALICE)
        await SharesCog.shares_order.callback(self.cog, i, 3, 50.0)
        self.assertIn("🦴 **150.00** (99,650.00 remaining)", i.text())
        i = FakeInteraction(BOB)
        await SharesCog.shares_sell.callback(self.cog, i, 2)
        self.assertIn("for 🦴 100.00.", i.text())
        self.assertIn("🦴 10.00 of that was 10% Market Tax", i.text())
        self.assertIn("🦴 **90.00**", i.text())
        order = (await self.db.fetchone("SELECT order_id FROM share_orders"))["order_id"]
        i = FakeInteraction(ALICE)
        await SharesCog.shares_cancel.callback(self.cog, i, f"order:{order}")
        self.assertIn("🦴 **50.00**", i.text())
        for page in (SharesCog.shares_status, SharesCog.shares_holdings):
            i = FakeInteraction(ALICE)
            await page.callback(self.cog, i)
            self.assertNotIn("DragonCoin", i.text())

    async def test_an_expired_bid_says_what_came_back(self):
        await self.set(currency_emoji="🦴")
        await self.tx(order_shares, GUILD, ALICE, 2, 5_000)
        await self.db.execute("UPDATE share_orders SET expires_at = datetime('now', '-1 minute')")
        await self.cog._expire(GUILD)
        notice = await self.db.fetchone("SELECT * FROM user_notifications WHERE user_id = ?", (ALICE,))
        self.assertIn("🦴 100.00 back", notice["body"])


if __name__ == "__main__":
    unittest.main()
