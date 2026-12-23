"""
utils/shares.py

Server shares (1.5.2): a server's government sells shares of the server for
the server's own currency, and each share is owed SHARE_REVENUE_PERCENT of the
server's government revenue forever. cogs/shares.py owns /shares; the
Treasurer's and Mayor's commands are in cogs/government.py. Every rule and every
currency movement is here, so it can be tested against a temporary database
without a gateway connection. The design, and the reasoning behind every number,
is docs/shares.md.

WHERE THE RETURN COMES FROM is the question the design turns on. Not GDP:
GDP is a measurement of what was produced, nobody holds it, and paying a share
"x% of GDP" would print currency out of nothing - which, since /exchange turns
any server's currency into DragonCoin and back at par, would inflate every
server and not just that one. The return is government REVENUE (the Fee Share,
Market Tax and Exchange Tax): real currency that rises when the server is
busier.

WHY THE SERVER'S CURRENCY: shares were built priced and paid in DragonCoin, and
changed before 1.5.2 shipped, at the owner's decision (2026-12-23). A member had
to buy DragonCoin, Exchange Tax included, to invest in the server they already
play in. Now they pay with what they earn there, and it is an investor from
another server who sells DragonCoin first and pays that tax (docs/shares.md
section 5).

THE MONEY RULES. Shares only ever move currency from one holder to another:
nothing here mints or burns (tests/test_shares.py: SupplyTests).

  A GOVERNMENT SALE: the buyer's currency goes to the treasury, as a bond's
  does - the server's capital. Not revenue: no slice of it goes to shareholders
  and it does not count toward the debt cap.

  DIVIDENDS: utils/government.py: collect_revenue sets the shareholders' slice
  aside in server_config.dividend_pool before the government sees the rest.
  pay_dividends shares the pool out hourly in proportion to shares held, into
  each holder's balance here. Every trade and buyback pays the pool out before
  a share moves, so it goes to whoever held the shares when it came in, not to
  whoever holds them on the hour. Split exactly, as REALs, rather than in whole
  cents by apportion(): a pool of a cent or two an hour split by largest
  remainder would give the odd cent to the biggest holder every time and a
  small holder nothing, ever. The pool is currency still owed to somebody, so
  circulating_currency counts it.

  A BUYBACK: the Mayor pays a listing's price out of the treasury to the
  seller (take_from_treasury) - the one treasury payment that reaches a player
  rather than being burned. The shares are retired, freeing room under the
  ceiling. Shares pay forever, so this is the only way a server ever gets its
  revenue back. No Market Tax, which would only go back to the same government.

  A TRADE BETWEEN PLAYERS moves shares one way and currency the other, less the
  Market Tax, through utils/government.py: pay_market_seller like every other
  player-to-player payment. That tax is revenue, so shareholders get their
  slice of it.

THE GUARD: a Mayor could sell the server's revenue to their own alt for next to
nothing. So a sale may not ask less than price_floor_cents - three months of
the dividend a share would have earned at the last week's revenue - and stops
selling while the floor is above its price (government_sale). A buyback may not
pay more than that floor, nor more than a share really earned in the last three
months (buyback_limit_cents). Both officers have a hand in any
sale (the Treasurer sets the ceiling, the Mayor sells under it), and
MAX_SHARES caps what can ever be promised.

MEMBERSHIP: every command that trades runs in the server whose shares it
trades - there is no server parameter - and Discord lets only members run
commands in a server, so that is the membership check. A holder who leaves
keeps their shares and keeps earning; they cannot trade until they are back.

Prices are whole cents of the server's currency, as bonds and bets are.
"""
from datetime import datetime, timedelta
from typing import NamedTuple

from data.materials import PLAYER_PRICE_SCALE
from database.db import InsufficientQuantity, _Executor
from utils.betting import from_cents
from utils.db_helpers import (
    adjust_currency_balance,
    deduct_currency_balance,
    ensure_server_row,
    get_currency_balance,
)
from utils.government import (
    MAYOR,
    SHARE_REVENUE_PERCENT,
    TREASURER,
    GovernmentError,
    _money,
    _refuse_second_change,
    game_date,
    game_now,
    has_active_debt,
    market_tax_rate,
    outstanding_shares,
    pay_market_seller,
    require_office,
    take_from_treasury,
)
from utils.market_book import ENTRY_LIFETIME_MODIFIER, LIVE_ENTRY_SQL

# The most shares a server may ever have: at SHARE_REVENUE_PERCENT each, this
# is the most of its revenue a server can promise away. The Treasurer's
# ceiling runs from 0 to this.
MAX_SHARES = 40

# The price floor is this many weeks of the dividend a share would have earned
# at the revenue of the last SHARE_FLOOR_WINDOW_DAYS complete game days, so a
# share bought at the floor pays for itself in that long. 13 weeks is a quarter
# of a year - about three months, what player text calls it. It was 52 until
# the owner judged that nobody plays long enough to wait a year for a share to
# pay back (docs/shares.md section 4).
SHARE_FLOOR_WEEKS = 13
SHARE_FLOOR_WINDOW_DAYS = 7

# The floor on a server with little or no revenue to measure: 10.00 a share, in
# cents. It is what the smallest DragonCoin price, 0.01, was worth when shares
# were priced in it, kept so that a new server can't sell every share it will
# ever have for next to nothing.
MIN_PRICE_FLOOR_CENTS = 1_000

# The dearest a share may be listed, bid for or sold at, in currency: what
# cogs/economy.py: MAX_MARKET_PRICE allows on the player market. MAX_SHARES of
# them at that price is 4e15 cents, inside the 2**53 (about 9e15) where a total
# stays exact as a float.
MAX_SHARE_PRICE = 1_000_000_000_000.0

# How many open listings and orders one player may have on one server's share
# books at once - the player market's limits (utils/market_book.py).
MAX_OPEN_SHARE_LISTINGS = 5
MAX_OPEN_SHARE_ORDERS = 5

GOVERNMENT = "government"
PLAYER = "player"

LISTING = "listing"
ORDER = "order"

_EPSILON = 1e-9


class ShareError(GovernmentError):
    """A share trade that cannot happen, with a message written for the
    player. A GovernmentError, so the Mayor's and Treasurer's handlers in
    cogs/government.py catch it too. Raised inside the caller's transaction,
    which aborts it."""


# ---------------------------------------------------------------------------
# Reading the state
# ---------------------------------------------------------------------------

async def trailing_revenue(
    db: _Executor, guild_id: int, now: datetime | None = None, days: int = SHARE_FLOOR_WINDOW_DAYS,
) -> float:
    """All of the revenue this server collected over the last `days` complete
    game days, shareholders' slice included. Today is left out, as
    utils/government.py: revenue_collected leaves it out. Days older than
    REVENUE_HISTORY_DAYS (utils/government.py) are no longer there to count."""
    today = game_now(now).date()
    first = (today - timedelta(days=days)).isoformat()
    row = await db.fetchone(
        "SELECT COALESCE(SUM(amount + dividends), 0) AS total FROM government_tax_daily "
        "WHERE guild_id = ? AND day >= ? AND day < ?",
        (guild_id, first, today.isoformat()),
    )
    return row["total"]


def price_floor_cents(week_revenue: float) -> int:
    """The least the government may sell a share for: what one share would earn
    in SHARE_FLOOR_WEEKS at `week_revenue` a week, rounded up to the next cent
    and never under MIN_PRICE_FLOOR_CENTS. Integer throughout: revenue in cents
    times the weeks times the share's basis points, over the basis points in a
    whole."""
    revenue_cents = int(week_revenue * 100 + _EPSILON)
    numerator = revenue_cents * SHARE_FLOOR_WEEKS * round(SHARE_REVENUE_PERCENT * 100)
    return max(MIN_PRICE_FLOOR_CENTS, -(-numerator // 10_000))


async def share_price_floor(db: _Executor, guild_id: int, now: datetime | None = None) -> int:
    return price_floor_cents(await trailing_revenue(db, guild_id, now))


async def buyback_limit_cents(db: _Executor, guild_id: int, now: datetime | None = None) -> int:
    """The most a buyback may pay for one share: the price floor, or the same
    figure at the average week of the last SHARE_FLOOR_WEEKS if that is lower.

    Never above the floor, so nobody can buy from the government and sell
    straight back at a profit. The average is there because the floor alone
    multiplies one week by SHARE_FLOOR_WEEKS, so holders could pay the server
    tax and be bought out for more than they paid. Averaged over the same weeks
    it is multiplied by, a tax they pay raises what each share fetches by one
    dividend on it: less than the tax, even with MAX_SHARES of them
    (docs/shares.md section 4)."""
    earned = await trailing_revenue(db, guild_id, now, days=SHARE_FLOOR_WEEKS * 7)
    return min(await share_price_floor(db, guild_id, now), price_floor_cents(earned / SHARE_FLOOR_WEEKS))


async def available_shares(db: _Executor, guild_id: int, holder_id: int) -> int:
    """The shares a player holds here that are not reserved by one of their
    live listings - what they may sell or list. The one place the reservation
    is subtracted (schema.sql, share_holdings)."""
    held = await db.fetchone(
        "SELECT shares FROM share_holdings WHERE guild_id = ? AND holder_id = ?",
        (guild_id, holder_id),
    )
    listed = await db.fetchone(
        f"SELECT COALESCE(SUM(quantity), 0) AS n FROM share_listings "
        f"WHERE guild_id = ? AND seller_id = ? AND {LIVE_ENTRY_SQL}",
        (guild_id, holder_id),
    )
    return (held["shares"] if held else 0) - listed["n"]


async def held_shares(db: _Executor, guild_id: int, holder_id: int) -> int:
    row = await db.fetchone(
        "SELECT shares FROM share_holdings WHERE guild_id = ? AND holder_id = ?",
        (guild_id, holder_id),
    )
    return row["shares"] if row else 0


class GovernmentSale(NamedTuple):
    quantity: int      # what can be bought right now
    price_cents: int
    paused: bool       # open, but priced under the floor


async def government_sale(db: _Executor, guild_id: int, now: datetime | None = None) -> GovernmentSale:
    """The Mayor's sale as it can actually fill right now: never more than the
    room left under the ceiling, which the Treasurer may have lowered since the
    sale opened, and nothing while its price is under the floor, which rises
    with revenue. A sale left open at an old floor could otherwise be bought
    out and sold back to the government at the new one."""
    cfg = await db.fetchone(
        "SELECT share_ceiling, share_sale_quantity, share_sale_price_cents FROM server_config "
        "WHERE guild_id = ?",
        (guild_id,),
    )
    if cfg is None or cfg["share_sale_quantity"] <= 0:
        return GovernmentSale(0, 0, False)
    price = cfg["share_sale_price_cents"]
    room = cfg["share_ceiling"] - await outstanding_shares(db, guild_id)
    quantity = max(0, min(cfg["share_sale_quantity"], room))
    if quantity and price < await share_price_floor(db, guild_id, now):
        return GovernmentSale(0, price, True)
    return GovernmentSale(quantity, price, False)


class ShareStatus(NamedTuple):
    ceiling: int
    outstanding: int
    sale_quantity: int
    sale_price_cents: int
    sale_paused: bool
    floor_cents: int
    week_revenue: float
    # Each with how many shares are on offer or bid for at that price: a trade
    # for more than that fills at worse ones.
    best_ask_cents: int | None
    best_ask_quantity: int
    best_bid_cents: int | None
    best_bid_quantity: int
    currency_name: str | None
    currency_emoji: str | None


async def share_status(db: _Executor, guild_id: int, now: datetime | None = None) -> ShareStatus:
    cfg = await db.fetchone(
        "SELECT share_ceiling, currency_name, currency_emoji FROM server_config WHERE guild_id = ?",
        (guild_id,),
    )
    sale = await government_sale(db, guild_id, now)
    ask = await db.fetchone(
        f"SELECT price_cents AS p, SUM(quantity) AS n FROM share_listings "
        f"WHERE guild_id = ? AND {LIVE_ENTRY_SQL} GROUP BY price_cents ORDER BY price_cents ASC LIMIT 1",
        (guild_id,),
    )
    bid = await db.fetchone(
        f"SELECT price_cents AS p, SUM(quantity) AS n FROM share_orders "
        f"WHERE guild_id = ? AND {LIVE_ENTRY_SQL} GROUP BY price_cents ORDER BY price_cents DESC LIMIT 1",
        (guild_id,),
    )
    asks = [(ask["p"], ask["n"])] if ask else []
    if sale.quantity:
        asks.append((sale.price_cents, sale.quantity))
    best_ask = min((price for price, _ in asks), default=None)
    week = await trailing_revenue(db, guild_id, now)
    return ShareStatus(
        ceiling=cfg["share_ceiling"] if cfg else 0,
        outstanding=await outstanding_shares(db, guild_id),
        sale_quantity=sale.quantity,
        sale_price_cents=sale.price_cents,
        sale_paused=sale.paused,
        floor_cents=price_floor_cents(week),
        week_revenue=week,
        best_ask_cents=best_ask,
        best_ask_quantity=sum(n for price, n in asks if price == best_ask),
        best_bid_cents=bid["p"] if bid else None,
        best_bid_quantity=bid["n"] if bid else 0,
        currency_name=cfg["currency_name"] if cfg else None,
        currency_emoji=cfg["currency_emoji"] if cfg else None,
    )


async def holdings_of(db: _Executor, holder_id: int):
    """Every server a player holds shares in, with what /shares holdings shows
    for each - largest holding first."""
    return await db.fetchall(
        "SELECT h.guild_id, h.shares, h.dividends_paid, sc.currency_name, sc.currency_emoji "
        "FROM share_holdings h LEFT JOIN server_config sc ON sc.guild_id = h.guild_id "
        "WHERE h.holder_id = ? AND h.shares > 0 "
        "ORDER BY h.shares DESC, h.guild_id",
        (holder_id,),
    )


async def own_share_entries(db: _Executor, guild_id: int, user_id: int):
    """A player's live listings and orders on this server's share books, as
    (listings, orders), oldest first."""
    listings = await db.fetchall(
        f"SELECT * FROM share_listings WHERE guild_id = ? AND seller_id = ? AND {LIVE_ENTRY_SQL} "
        "ORDER BY listing_id",
        (guild_id, user_id),
    )
    orders = await db.fetchall(
        f"SELECT * FROM share_orders WHERE guild_id = ? AND buyer_id = ? AND {LIVE_ENTRY_SQL} "
        "ORDER BY order_id",
        (guild_id, user_id),
    )
    return listings, orders


# ---------------------------------------------------------------------------
# Moving shares and currency
# ---------------------------------------------------------------------------

async def _add_shares(tx: _Executor, guild_id: int, holder_id: int, quantity: int) -> None:
    await tx.execute(
        "INSERT INTO share_holdings (guild_id, holder_id, shares) VALUES (?, ?, ?) "
        "ON CONFLICT (guild_id, holder_id) DO UPDATE SET shares = shares + excluded.shares",
        (guild_id, holder_id, quantity),
    )


async def _remove_shares(tx: _Executor, guild_id: int, holder_id: int, quantity: int) -> None:
    """Takes shares off a holding, refusing to take more than it has. A holding
    left with no shares is deleted."""
    changed = await tx.execute_changes(
        "UPDATE share_holdings SET shares = shares - ? "
        "WHERE guild_id = ? AND holder_id = ? AND shares >= ?",
        (quantity, guild_id, holder_id, quantity),
    )
    if not changed:
        raise InsufficientQuantity(f"holder {holder_id} does not have {quantity} shares in {guild_id}")
    await tx.execute(
        "DELETE FROM share_holdings WHERE guild_id = ? AND holder_id = ? AND shares = 0",
        (guild_id, holder_id),
    )


async def _charge(tx: _Executor, guild_id: int, user_id: int, cents: int) -> None:
    """Takes `cents` of this server's currency from a player, refusing to
    overdraw them."""
    try:
        await deduct_currency_balance(tx, guild_id, user_id, from_cents(cents))
    except InsufficientQuantity:
        have = await get_currency_balance(tx, guild_id, user_id)
        raise ShareError(
            f"That costs {await _money(tx, guild_id, from_cents(cents))}, "
            f"but you have {await _money(tx, guild_id, have)}."
        )


async def _pay_seller(tx: _Executor, guild_id: int, seller_id: int, cents: int, percent: float) -> float:
    """Pays a player who sold shares to another player, less the Market Tax at
    `percent`. Returns the tax taken, in currency.

    Called once every share of the trade has moved: the tax is revenue, and
    collect_revenue sizes the shareholders' slice of it by the shares that exist
    at that moment."""
    return await pay_market_seller(tx, guild_id, seller_id, cents * PLAYER_PRICE_SCALE // 100, percent)


async def _consume(tx: _Executor, table: str, key: str, row_id: int, quantity: int) -> None:
    """Takes `quantity` off a listing or order, deleting it once it is empty -
    the two guarded branches utils/market_book.py: consume_listing explains."""
    deleted = await tx.execute_changes(
        f"DELETE FROM {table} WHERE {key} = ? AND quantity = ?", (row_id, quantity)
    )
    if deleted:
        return
    changed = await tx.execute_changes(
        f"UPDATE {table} SET quantity = quantity - ? WHERE {key} = ? AND quantity > ?",
        (quantity, row_id, quantity),
    )
    if not changed:
        raise InsufficientQuantity(f"{table} {row_id} no longer has {quantity}")


class ShareFill(NamedTuple):
    """One leg of a share trade: `quantity` shares at `price_cents` each,
    against a player's listing or order (`row_id`, `counterparty`) or the
    government's sale (both None)."""

    source: str
    row_id: int | None
    counterparty: int | None
    quantity: int
    price_cents: int

    @property
    def total_cents(self) -> int:
        return self.quantity * self.price_cents


def fills_total_cents(fills: list[ShareFill]) -> int:
    return sum(fill.total_cents for fill in fills)


async def plan_share_buy(
    db: _Executor, guild_id: int, buyer_id: int, quantity: int,
    max_price_cents: int | None = None, now: datetime | None = None,
):
    """How to buy `quantity` shares, cheapest first across players' listings
    and the government's sale, as (fills, short). At one price players' listings
    go first, oldest first. The buyer's own listings are skipped, and so is
    anything dearer than `max_price_cents`."""
    rows = await db.fetchall(
        f"SELECT listing_id, seller_id, quantity, price_cents FROM share_listings "
        f"WHERE guild_id = ? AND seller_id != ? AND {LIVE_ENTRY_SQL} "
        "ORDER BY price_cents ASC, created_at ASC, listing_id ASC",
        (guild_id, buyer_id),
    )
    sources = [
        (row["price_cents"], 0, ShareFill(PLAYER, row["listing_id"], row["seller_id"], row["quantity"], row["price_cents"]))
        for row in rows
    ]
    sale = await government_sale(db, guild_id, now)
    if sale.quantity:
        sources.append((sale.price_cents, 1, ShareFill(GOVERNMENT, None, None, sale.quantity, sale.price_cents)))
    if max_price_cents is not None:
        sources = [source for source in sources if source[0] <= max_price_cents]
    # A stable sort, so listings at one price keep their oldest-first order.
    sources.sort(key=lambda source: (source[0], source[1]))

    fills, remaining = [], quantity
    for _, _, source in sources:
        if remaining <= 0:
            break
        take = min(remaining, source.quantity)
        fills.append(source._replace(quantity=take))
        remaining -= take
    return fills, remaining


async def plan_share_sell(
    db: _Executor, guild_id: int, seller_id: int, quantity: int, min_price_cents: int | None = None,
):
    """How to sell `quantity` shares, dearest bid first, as (fills, short),
    skipping bids under `min_price_cents`. The government does not bid; its
    buybacks take listings."""
    rows = await db.fetchall(
        f"SELECT order_id, buyer_id, quantity, price_cents FROM share_orders "
        f"WHERE guild_id = ? AND buyer_id != ? AND {LIVE_ENTRY_SQL} "
        "ORDER BY price_cents DESC, created_at ASC, order_id ASC",
        (guild_id, seller_id),
    )
    fills, remaining = [], quantity
    for row in rows:
        if remaining <= 0 or (min_price_cents is not None and row["price_cents"] < min_price_cents):
            break
        take = min(remaining, row["quantity"])
        fills.append(ShareFill(PLAYER, row["order_id"], row["buyer_id"], take, row["price_cents"]))
        remaining -= take
    return fills, remaining


class ShareTrade(NamedTuple):
    fills: list[ShareFill]
    total_cents: int
    balance_after: float     # this server's currency
    shares_after: int
    # What a sale paid out of its total in Market Tax. A buyer pays none.
    tax: float = 0.0
    tax_percent: float = 0.0


async def buy_shares(
    tx: _Executor, guild_id: int, buyer_id: int, quantity: int,
    max_price_cents: int | None = None, now: datetime | None = None,
) -> ShareTrade:
    """Buys `quantity` of this server's shares, all of them or none, paying at
    most `max_price_cents` each. Without a limit it buys only at one price: a
    purchase that would run on into dearer listings is refused with what it
    would cost, since /shares status shows only the best price. Dividends set
    aside so far are paid out first, to those who held the shares until now."""
    if quantity <= 0:
        raise ValueError("buy at least one share")
    await ensure_server_row(tx, guild_id)
    await pay_dividends(tx, guild_id)
    fills, short = await plan_share_buy(tx, guild_id, buyer_id, quantity, max_price_cents, now)
    if short:
        on_sale = quantity - short
        within = "" if max_price_cents is None else f" at {await _money(tx, guild_id, from_cents(max_price_cents))} or less"
        raise ShareError(
            f"Only {on_sale:,} shares are for sale here{within}." if on_sale
            else f"No shares are for sale here{within}."
        )
    total = fills_total_cents(fills)
    dearest = fills[-1].price_cents
    if max_price_cents is None and fills[0].price_cents != dearest:
        raise ShareError(
            f"{quantity:,} shares would cost {await _money(tx, guild_id, from_cents(total))}, at up to "
            f"{await _money(tx, guild_id, from_cents(dearest))} each. "
            f"To buy them, add `max_price:{dearest / 100:.2f}`."
        )
    await _charge(tx, guild_id, buyer_id, total)

    for fill in fills:
        if fill.source == GOVERNMENT:
            changed = await tx.execute_changes(
                "UPDATE server_config SET share_sale_quantity = share_sale_quantity - ? "
                "WHERE guild_id = ? AND share_sale_quantity >= ?",
                (fill.quantity, guild_id, fill.quantity),
            )
            if not changed:
                raise InsufficientQuantity(f"the government's sale in {guild_id} ran out")
            await tx.execute(
                "UPDATE server_config SET treasury = treasury + ? WHERE guild_id = ?",
                (from_cents(fill.total_cents), guild_id),
            )
        else:
            await _consume(tx, "share_listings", "listing_id", fill.row_id, fill.quantity)
            await _remove_shares(tx, guild_id, fill.counterparty, fill.quantity)
    await _add_shares(tx, guild_id, buyer_id, quantity)
    percent = await market_tax_rate(tx, guild_id)
    for fill in fills:
        if fill.source == PLAYER:
            await _pay_seller(tx, guild_id, fill.counterparty, fill.total_cents, percent)
    return ShareTrade(
        fills, total, await get_currency_balance(tx, guild_id, buyer_id), await held_shares(tx, guild_id, buyer_id)
    )


async def sell_shares(
    tx: _Executor, guild_id: int, seller_id: int, quantity: int, min_price_cents: int | None = None,
) -> ShareTrade:
    """Sells `quantity` of the player's shares here into players' bids, all of
    them or none, for at least `min_price_cents` each before the Market Tax. The
    bids' escrow is the payment. A sale across several prices needs that limit,
    and dividends are paid out first, as for buy_shares."""
    if quantity <= 0:
        raise ValueError("sell at least one share")
    available = await available_shares(tx, guild_id, seller_id)
    if available < quantity:
        raise ShareError(_not_enough_shares(available))
    await pay_dividends(tx, guild_id)
    fills, short = await plan_share_sell(tx, guild_id, seller_id, quantity, min_price_cents)
    if short:
        bid_for = quantity - short
        within = "" if min_price_cents is None else f" at {await _money(tx, guild_id, from_cents(min_price_cents))} or more"
        raise ShareError(
            f"Only {bid_for:,} shares are bid for here{within}." if bid_for
            else f"Nobody is bidding for shares here{within}. `/shares list` offers yours."
        )
    total = fills_total_cents(fills)
    lowest = fills[-1].price_cents
    if min_price_cents is None and fills[0].price_cents != lowest:
        raise ShareError(
            f"{quantity:,} shares would sell for {await _money(tx, guild_id, from_cents(total))}, at as little as "
            f"{await _money(tx, guild_id, from_cents(lowest))} each. "
            f"To sell them, add `min_price:{lowest / 100:.2f}`."
        )
    for fill in fills:
        await _consume(tx, "share_orders", "order_id", fill.row_id, fill.quantity)
        await _add_shares(tx, guild_id, fill.counterparty, fill.quantity)
    await _remove_shares(tx, guild_id, seller_id, quantity)
    percent = await market_tax_rate(tx, guild_id)
    tax = await _pay_seller(tx, guild_id, seller_id, total, percent)
    return ShareTrade(
        fills, total, await get_currency_balance(tx, guild_id, seller_id),
        await held_shares(tx, guild_id, seller_id), tax, percent,
    )


def _not_enough_shares(available: int) -> str:
    if available <= 0:
        return "You have no shares here to sell. Listed shares can't be sold twice."
    return f"You have {available:,} shares here to sell. Listed shares can't be sold twice."


async def _check_entry_limit(tx: _Executor, guild_id: int, user_id: int, kind: str) -> None:
    table, owner, limit = (
        ("share_listings", "seller_id", MAX_OPEN_SHARE_LISTINGS) if kind == LISTING
        else ("share_orders", "buyer_id", MAX_OPEN_SHARE_ORDERS)
    )
    row = await tx.fetchone(
        f"SELECT COUNT(*) AS n FROM {table} WHERE guild_id = ? AND {owner} = ? AND {LIVE_ENTRY_SQL}",
        (guild_id, user_id),
    )
    if row["n"] >= limit:
        raise ShareError(
            f"You already have {limit} share {kind}s here, the limit. `/shares cancel` takes one back."
        )


async def list_shares(tx: _Executor, guild_id: int, seller_id: int, quantity: int, price_cents: int) -> int:
    """Offers `quantity` of the player's shares at `price_cents` each. They stay
    in the holding, reserved, so they keep earning until sold. Returns the
    listing's id."""
    if quantity <= 0 or price_cents <= 0:
        raise ValueError("a listing needs a quantity and a price")
    await _check_entry_limit(tx, guild_id, seller_id, LISTING)
    available = await available_shares(tx, guild_id, seller_id)
    if available < quantity:
        raise ShareError(_not_enough_shares(available).replace("to sell", "to list"))
    return await tx.execute(
        "INSERT INTO share_listings (guild_id, seller_id, quantity, price_cents, expires_at) "
        "VALUES (?, ?, ?, ?, datetime('now', ?))",
        (guild_id, seller_id, quantity, price_cents, ENTRY_LIFETIME_MODIFIER),
    )


async def order_shares(tx: _Executor, guild_id: int, buyer_id: int, quantity: int, price_cents: int) -> int:
    """Bids for `quantity` shares at `price_cents` each, escrowing the
    currency. Returns the order's id."""
    if quantity <= 0 or price_cents <= 0:
        raise ValueError("an order needs a quantity and a price")
    await _check_entry_limit(tx, guild_id, buyer_id, ORDER)
    await _charge(tx, guild_id, buyer_id, quantity * price_cents)
    return await tx.execute(
        "INSERT INTO share_orders (guild_id, buyer_id, quantity, price_cents, expires_at) "
        "VALUES (?, ?, ?, ?, datetime('now', ?))",
        (guild_id, buyer_id, quantity, price_cents, ENTRY_LIFETIME_MODIFIER),
    )


async def refund_share_order(tx: _Executor, order) -> int:
    """Hands what is left of an order's escrow back and deletes it; returns the
    refund in cents. The one place an order's currency goes back: cancel, expiry
    and guild removal all come here."""
    await tx.execute("DELETE FROM share_orders WHERE order_id = ?", (order["order_id"],))
    refund = order["quantity"] * order["price_cents"]
    await adjust_currency_balance(tx, order["guild_id"], order["buyer_id"], from_cents(refund))
    return refund


async def cancel_share_entry(tx: _Executor, guild_id: int, user_id: int, kind: str, entry_id: int):
    """Withdraws one of the player's entries here. Returns (row, refund_cents):
    a listing reserved its shares in place, so it has nothing to hand back."""
    if kind == LISTING:
        row = await tx.fetchone(
            "SELECT * FROM share_listings WHERE listing_id = ? AND guild_id = ? AND seller_id = ?",
            (entry_id, guild_id, user_id),
        )
        if row is None:
            raise ShareError("That isn't one of your share listings here. `/shares status` shows yours.")
        await tx.execute("DELETE FROM share_listings WHERE listing_id = ?", (entry_id,))
        return row, 0
    row = await tx.fetchone(
        "SELECT * FROM share_orders WHERE order_id = ? AND guild_id = ? AND buyer_id = ?",
        (entry_id, guild_id, user_id),
    )
    if row is None:
        raise ShareError("That isn't one of your share orders here. `/shares status` shows yours.")
    return row, await refund_share_order(tx, row)


async def guilds_with_expired_share_entries(db: _Executor) -> list[int]:
    rows = await db.fetchall(
        "SELECT guild_id FROM share_listings WHERE expires_at <= datetime('now') "
        "UNION "
        "SELECT guild_id FROM share_orders WHERE expires_at <= datetime('now')"
    )
    return [row["guild_id"] for row in rows]


async def expire_share_entries(tx: _Executor, guild_id: int):
    """Clears every expired entry on one server's share books, as (listings,
    [(order, refund)]). Expired rows are already off the book - every read
    spells LIVE_ENTRY_SQL - so this only tidies them away and hands bids'
    currency back."""
    listings = await tx.fetchall(
        "SELECT * FROM share_listings WHERE guild_id = ? AND expires_at <= datetime('now') "
        "ORDER BY listing_id",
        (guild_id,),
    )
    await tx.execute(
        "DELETE FROM share_listings WHERE guild_id = ? AND expires_at <= datetime('now')", (guild_id,)
    )
    orders = await tx.fetchall(
        "SELECT * FROM share_orders WHERE guild_id = ? AND expires_at <= datetime('now') "
        "ORDER BY order_id",
        (guild_id,),
    )
    return listings, [(order, await refund_share_order(tx, order)) for order in orders]


async def withdraw_share_books(tx: _Executor, guild_id: int) -> int:
    """Takes every entry off a server's share books when the bot is removed,
    handing bids' currency back - the reason cogs/mining.py:
    _withdraw_guild_market gives for the player market. The shares themselves
    stay with their holders. Returns how many rows were withdrawn."""
    withdrawn = await tx.execute_changes("DELETE FROM share_listings WHERE guild_id = ?", (guild_id,))
    orders = await tx.fetchall("SELECT * FROM share_orders WHERE guild_id = ?", (guild_id,))
    for order in orders:
        await refund_share_order(tx, order)
    return withdrawn + len(orders)


# ---------------------------------------------------------------------------
# The government's side
# ---------------------------------------------------------------------------

async def set_share_ceiling(
    tx: _Executor, guild_id: int, actor_id: int, ceiling: int, now: datetime | None = None,
) -> None:
    """The Treasurer's setting: how many of the server's shares may exist.
    Lowering it below what exists cancels nothing - a share is owed forever -
    it only stops new sales."""
    if not 0 <= ceiling <= MAX_SHARES:
        raise GovernmentError(f"The share ceiling must be between 0 and {MAX_SHARES}.")
    await ensure_server_row(tx, guild_id)
    await require_office(tx, guild_id, actor_id, TREASURER)
    row = await tx.fetchone("SELECT share_ceiling_changed FROM server_config WHERE guild_id = ?", (guild_id,))
    _refuse_second_change(row["share_ceiling_changed"], "share ceiling", now)
    await tx.execute(
        "UPDATE server_config SET share_ceiling = ?, share_ceiling_changed = ? WHERE guild_id = ?",
        (ceiling, game_date(now), guild_id),
    )


async def open_share_sale(
    tx: _Executor, guild_id: int, actor_id: int, quantity: int, price_cents: int,
    now: datetime | None = None,
) -> None:
    """The Mayor's sale: `quantity` new shares at `price_cents` each, replacing
    any sale open. 0 withdraws it. The ceiling and the price floor are checked
    here so the Mayor hears straight away, and again at every purchase
    (government_sale)."""
    await ensure_server_row(tx, guild_id)
    await require_office(tx, guild_id, actor_id, MAYOR)
    if quantity < 0:
        raise GovernmentError("A share sale can't be negative.")
    if quantity:
        cfg = await tx.fetchone("SELECT share_ceiling FROM server_config WHERE guild_id = ?", (guild_id,))
        outstanding = await outstanding_shares(tx, guild_id)
        room = cfg["share_ceiling"] - outstanding
        if room <= 0:
            raise GovernmentError(
                f"{outstanding:,} of {cfg['share_ceiling']:,} shares allowed already exist. "
                "The Treasurer sets the limit with `/treasurer shares`."
            )
        if quantity > room:
            raise GovernmentError(f"Only {room:,} more shares are allowed. `/treasurer shares` sets the limit.")
        floor = await share_price_floor(tx, guild_id, now)
        if price_cents < floor:
            raise GovernmentError(
                f"A share can't sell for less than {await _money(tx, guild_id, from_cents(floor))}"
                + ("." if floor == MIN_PRICE_FLOOR_CENTS
                   else ": three months of its dividends at last week's revenue.")
            )
    await tx.execute(
        "UPDATE server_config SET share_sale_quantity = ?, share_sale_price_cents = ? WHERE guild_id = ?",
        (quantity, price_cents if quantity else 0, guild_id),
    )


class Buyback(NamedTuple):
    fills: list[ShareFill]
    cost: float            # this server's currency, out of the treasury
    max_price_cents: int   # the price limit actually applied


async def buy_back_shares(
    tx: _Executor, guild_id: int, actor_id: int, quantity: int, max_price_cents: int,
    now: datetime | None = None,
) -> Buyback:
    """The Mayor buys up to `quantity` listed shares, cheapest first, at no more
    than `max_price_cents` each and never more than buyback_limit_cents, and
    retires them. The treasury pays the sellers (take_from_treasury), with no
    Market Tax. Dividends are paid out first, as for buy_shares."""
    await ensure_server_row(tx, guild_id)
    await require_office(tx, guild_id, actor_id, MAYOR)
    if quantity <= 0:
        raise GovernmentError("Buy back at least one share.")
    limit = min(max_price_cents, await buyback_limit_cents(tx, guild_id, now))
    rows = await tx.fetchall(
        f"SELECT listing_id, seller_id, quantity, price_cents FROM share_listings "
        f"WHERE guild_id = ? AND price_cents <= ? AND {LIVE_ENTRY_SQL} "
        "ORDER BY price_cents ASC, created_at ASC, listing_id ASC",
        (guild_id, limit),
    )
    fills, remaining = [], quantity
    for row in rows:
        if remaining <= 0:
            break
        take = min(remaining, row["quantity"])
        fills.append(ShareFill(PLAYER, row["listing_id"], row["seller_id"], take, row["price_cents"]))
        remaining -= take
    if not fills:
        capped = " (the most the government may pay)" if limit < max_price_cents else ""
        raise GovernmentError(
            f"No shares are listed at {await _money(tx, guild_id, from_cents(limit))}{capped} or less."
        )

    await pay_dividends(tx, guild_id)
    cost = from_cents(fills_total_cents(fills))
    await take_from_treasury(tx, guild_id, cost)
    for fill in fills:
        await _consume(tx, "share_listings", "listing_id", fill.row_id, fill.quantity)
        await _remove_shares(tx, guild_id, fill.counterparty, fill.quantity)
        await adjust_currency_balance(tx, guild_id, fill.counterparty, from_cents(fill.total_cents))
    return Buyback(fills, cost, limit)


# ---------------------------------------------------------------------------
# Dividends
# ---------------------------------------------------------------------------

async def guilds_with_dividends(db: _Executor) -> list[int]:
    """The servers with revenue set aside for shareholders - the work list for
    the hourly payout. A server with no shares never has any."""
    rows = await db.fetchall("SELECT guild_id FROM server_config WHERE dividend_pool > 0")
    return [row["guild_id"] for row in rows]


async def pay_dividends(tx: _Executor, guild_id: int) -> dict[int, float]:
    """Pays the dividend pool out to this server's holders in proportion to
    their shares. Returns holder_id -> currency paid.

    Run hourly, and by every trade and buyback before it moves a share: the
    split is by who holds shares now, so anything that changes that has to pay
    out what is already owed first.

    Split exactly rather than in whole cents (see the module docstring). A
    holder who has left the server is paid all the same; the balance is here
    for them if they return. If nobody holds a share any more - all bought
    back - what was set aside goes back to the government, where it would have
    gone without them.
    """
    cfg = await tx.fetchone("SELECT dividend_pool FROM server_config WHERE guild_id = ?", (guild_id,))
    pool = cfg["dividend_pool"] if cfg else 0.0
    if pool <= 0:
        return {}
    holders = await tx.fetchall(
        "SELECT holder_id, shares FROM share_holdings WHERE guild_id = ? AND shares > 0 ORDER BY holder_id",
        (guild_id,),
    )
    total = sum(row["shares"] for row in holders)
    if not total:
        column = "repayment_pool" if await has_active_debt(tx, guild_id) else "treasury"
        await tx.execute(
            f"UPDATE server_config SET {column} = {column} + dividend_pool, dividend_pool = 0 "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        return {}
    await tx.execute("UPDATE server_config SET dividend_pool = 0 WHERE guild_id = ?", (guild_id,))
    paid = {}
    for row in holders:
        amount = pool * row["shares"] / total
        await adjust_currency_balance(tx, guild_id, row["holder_id"], amount)
        await tx.execute(
            "UPDATE share_holdings SET dividends_paid = dividends_paid + ? WHERE guild_id = ? AND holder_id = ?",
            (amount, guild_id, row["holder_id"]),
        )
        paid[row["holder_id"]] = amount
    return paid
