# Server Shares (1.5.2)

A server's government sells **shares of the server for the server's own
currency**, and every share is owed `SHARE_REVENUE_PERCENT` (1%) of the server's
government revenue, forever, paid hourly into its holder's balance. Members
invest in the server they play in, the server raises capital, and investors earn
more the busier the server gets. An investor from another server sells DragonCoin
for the currency first, and pays the Exchange Tax to do it.

Code: `utils/shares.py` (every rule and every currency movement),
`cogs/shares.py` (`/shares`, the hourly loop), and the Treasurer's and Mayor's
commands in `cogs/government.py`. Tests: `tests/test_shares.py`.

## 1. Where the return comes from

This is the question the feature turns on, and the first design answered it
wrongly: the owner's idea was that an investment would "grow alongside the
server's GDP".

**GDP is a measurement, not money.** It records what was produced, at market
prices (`utils/production_ledger.py`). Nobody holds it, so nothing can be paid
out of it. Paying a share "x% of GDP" would mean creating that money from
nothing, and `/exchange` carries any server's currency into every other at par
(docs/market.md section 2) - so it would inflate every server, not just the one
that paid it.

**The return is government revenue**: the Fee Share, the Market Tax and the
Exchange Tax (docs/government.md section 2). That is real currency, collected
from real activity, and it rises when the server is busier - so it tracks GDP
without printing anything. The cycle the design intends:

1. Members buy shares. What they pay goes into the treasury.
2. The Mayor spends it on a project - an enhancement, a Bonanza, mining slots -
   that makes the server produce more, which raises fees and so revenue.
3. Shareholders are paid their slice of that revenue.

**Who pays the return** is the server's future projects: revenue the Mayor
would have spent goes to shareholders instead. In exchange the server gets
money now. That is the trade a bond makes (docs/government.md section 4), with
more risk and more upside: a bond repays a fixed amount, a share a fixed slice.

## 2. What a share is

- **Every share of a server is identical** and is owed the same fixed slice.
  That makes them one thing to trade - `/shares buy 3`, not a choice between
  issues - and means a new sale never dilutes an old holder: it adds slices, it
  does not shrink them. The slice per share is fixed, so "terms fixed at sale"
  (the rule bonds keep) holds without any per-issue record. That covers revenue
  already set aside too: every trade and buyback pays the pool out before a
  share moves (section 5).
- **Shares pay forever** - the owner's choice. The only way a server gets its
  revenue back is a **buyback** (section 4).
- **The count that exists is never stored**: it is summed from
  `share_holdings` on read (`outstanding_shares`), as `slot_progress` is.

## 3. The Treasurer and the Mayor

- **The Treasurer sets the ceiling** (`/treasurer shares`): how many shares may
  exist, 0 to `MAX_SHARES` (40), so at most 40% of revenue can ever be promised.
  It changes once per game day like every other setting. Lowering it below what
  exists **cancels nothing** - a share is owed forever - and only stops sales.
  With identical shares the ceiling *is* the dividend rate the Treasurer
  controls.
- **The Mayor sells** (`/mayor shares <quantity> <price>`): new shares, within
  the room under the ceiling, at a price per share. 0 withdraws the
  sale. The room and the price floor (section 4) are checked when the sale opens
  and enforced at every purchase (`government_sale`), since the Treasurer may
  lower the ceiling in between and the floor rises with revenue. A sale priced
  under the floor is **paused**: it sells nothing until the Mayor reopens it at a
  higher price or the floor falls back, and `/shares status` says so.
  **A sale is the Mayor's**: it ends when the Mayor changes, with the bond sale,
  through `end_mayor_sales` - the one place both are withdrawn.
- **The Mayor buys back** (`/mayor buyback <quantity> <max_price>`): listed
  shares, cheapest first, paid for by the treasury, retired on the spot.

## 4. The price floor

A Mayor could sell 40% of the server's revenue to their own alt for 0.01 a
share. So **a sale may not ask less than `price_floor_cents`**: 13 weeks
(`SHARE_FLOOR_WEEKS`), about three months, of the dividend a share would have
earned at the revenue of the last `SHARE_FLOOR_WINDOW_DAYS` (7) complete game
days, rounded up to the next cent. A share bought at the floor therefore pays
for itself in about three months at last week's pace, on every server whatever
its size, since the floor is measured in time.

**It is never under `MIN_PRICE_FLOOR_CENTS`, 10.00.** A server with no revenue
yet has nothing to measure, and at a floor of a cent its government could sell
all 40 shares for 0.40. 10.00 is what the lowest DragonCoin price, 0.01, was
worth when shares were priced in it (section 5), so the change of currency left
the guard where it was. The 13 weeks take over at 76.93 of revenue a week.

The floor was written as 52 weeks and cut to 13 before 1.5.2 shipped: on
2026-11-25 the owner judged that players don't play long enough to wait a year
for a share to pay back, so even the cheapest sale a government could make
would have been one nobody wanted. The cost of the shorter floor is a weaker
guard - an insider who buys at the floor breaks even in three months rather
than twelve, then earns forever - and cheaper buybacks (below).

**A buyback may not pay more than the floor either.** Without a limit the Mayor
could list their own shares at a fantastic price and buy them with the treasury.
And if a buyback could pay more than a sale's minimum, an insider could buy
shares from the government at the floor and sell them straight back above it,
taking the difference out of the treasury. That is also why a sale left open
from a quieter week pauses rather than selling at its old price: the buyback
would be paid at the new floor.

**Nor more than a share earned in the last 13 weeks** (`buyback_limit_cents`):
the limit is the floor, or the same figure at the average week of the last
`SHARE_FLOOR_WEEKS` if that is lower. The floor alone multiplies one week by 13,
so a tax holders paid themselves raised what each share fetched by 13% of it, and
eight shares bought back returned 104% of the tax. Averaged over the same 13
weeks it raises each share by 1% of the tax, which is one more dividend on it:
with the dividend itself, all 40 shares there can be return 80%, before rounding
up to the cent. Trading shares back and forth at a silly price is one way to pay
such a tax, since share trades carry the Market Tax, and it returns no more than
any other. The average over the 30 days of revenue that used to be kept
was considered and is too weak: it returns 1% x (91/30 + 1) of the tax a share,
which passes 100% at 25 shares. The owner chose 13 weeks on 2026-12-23.

`REVENUE_HISTORY_DAYS` (utils/government.py) is long enough to cover those weeks.
It was 30 until 1.5.2, so a server's buybacks start low, as if the days before
its records had earned nothing, and reach their full limit once 13 weeks are
recorded.

The floor reads *all* revenue, shareholders' slice included
(`government_tax_daily.amount + dividends`). The other defences: both officers
have a hand in every sale, `MAX_SHARES` caps the total, and the weekly
election is the remedy for a government that sells cheaply.

## 5. Money flow

**Shares are bought, traded and paid in the server's own currency.** They were
built in DragonCoin, and changed before 1.5.2 shipped at the owner's decision on
2026-12-23: DragonCoin "just provides friction and disincentivizes people who
actually participate in the server's economy". A member had to buy DragonCoin,
paying the Exchange Tax, to invest in the server they already played in,
and pay it again to spend what they earned there. An investor from elsewhere,
who had DragonCoin already, paid nothing. Now it is the other way round: the
outside investor pays the Exchange Tax to bring money in and again to take
profits home, that tax is revenue the existing shareholders get a slice of, and
a member pays neither.

So **shares mint and burn nothing** (`tests/test_shares.py: SupplyTests`). Every
payment below moves currency from one holder to another:

- **A government sale** puts the buyer's currency in the treasury, as a bond's
  does. It is capital, not revenue: no slice of it goes to shareholders and it
  does not count toward the debt cap.
- **Dividends** come off the top: `collect_revenue` sends
  `outstanding × SHARE_REVENUE_PERCENT` of every unit of revenue to
  `server_config.dividend_pool`, and only the rest reaches the repayment pool or
  the treasury. `government_tax_daily` records the two parts apart: the debt cap
  reads only what the government kept, since the shareholders' slice is not
  the government's to repay bonds with. Bonds are repaid more slowly while
  shares exist, but they are still repaid.
- **The hourly payout** (`pay_dividends`, from `cogs/shares.py`'s loop) shares
  the pool out in proportion to shares held, into each holder's balance. The
  split is by who holds shares at that moment, so `buy_shares`, `sell_shares` and
  `buy_back_shares` run it first: otherwise whoever bought just before the hour
  took what the last holder had earned. Split
  **exactly**, as REALs, rather than in whole cents by `apportion()`: a
  pool of a cent or two an hour split by largest remainder gives the odd cent to
  the largest holder every time, so a small holder would never be paid at all.
  `tests/test_shares.py` runs a thousand one-cent pools to pin it.
- **A buyback** is paid by the treasury to the seller. `take_from_treasury` is
  the one way money leaves the treasury, and this is its only caller that burns
  nothing. It earns no mining slot credit, since it buys the server nothing it
  keeps, and carries no Market Tax, which would only go back to the same
  government.
- **A trade between players** moves shares one way and currency the other, less
  the **Market Tax**, through `pay_market_seller` like every other trade between
  players. It was untaxed while shares were priced in DragonCoin, which belongs to
  no server; that reason went with the change of currency, and the owner chose to
  tax it. The tax is collected once every share in the trade has moved, because
  `collect_revenue` sizes the shareholders' slice by the shares that exist at
  that moment: halfway through a sale, some would be counted twice or not at all.
- `circulating_currency` counts the dividend pool and what share bids hold, which
  are currency still owed to somebody - the argument that counts order escrow.

So the government's rule (docs/government.md section 3) gains two exits: currency
leaves the government only as a burn, a bond repayment, a dividend or a buyback.
Both take money that projects would have burned and give it to players, which is
the cost of the feature to a server's money supply; docs/government.md section 3
weighs it.

**A beta database from before the change** is converted when it is first opened
(`database/db.py: _migrate_shares_to_currency`): prices at 1,000 to 1, dividends
that were waiting into balances, and open bids withdrawn with their DragonCoin
handed back.

## 6. Trading and membership

- **You may only trade a server's shares in that server** - the owner's rule.
  Every trading command acts on the server it is run in, with no server
  parameter, and Discord lets only members run commands in a server, so that
  is the whole membership check (no `guild.get_member`, which CLAUDE.md
  forbids).
- **Leaving keeps your shares and your dividends.** A holder who leaves cannot
  trade until they return, but is still paid their slice, into their balance
  there, which they cannot spend or exchange until they are back. There is no
  freeze, unlike bonds, because nothing here needs protecting from a kick:
  kicking a shareholder takes nothing from them and gives the server nothing.
- **The books** are `share_listings` and `share_orders`, per server, priced in
  cents of its currency, built the way the player market is
  (`utils/market_book.py`): entries last `MARKET_ENTRY_LIFETIME_DAYS`, every read
  spells `LIVE_ENTRY_SQL`, five of each per player per server, and an hourly
  sweep clears expired ones. **A listing reserves shares in place** rather than
  escrowing them, so they keep earning until sold and an expired listing has
  nothing to hand back; `available_shares` is the one place the reservation is
  subtracted. **An order escrows its currency**, as a market order does. Buying routes across players' listings and the government's sale,
  cheapest first, players first at one price. Removing the bot from a server
  withdraws its books (bids' currency back) and leaves the shares alone, at the
  next start if it was offline at the time.
- **A trade never runs on into a price the player hasn't agreed to.** `/shares
  status` shows the best ask and bid with how many shares are at each. A
  `/shares buy` or `/shares sell` that would fill at more than one price is
  refused with its total and the `max_price` or `min_price` that accepts it - the
  owner's choice over an optional limit alone, which protects only somebody who
  already knows they need it. A trade at one price goes straight through.

## 7. Scale

The incentive is only as big as revenue. Two live figures, neither
reproducible from this repo:

- In the 2026-08 production backups the busiest server banked 85.3 of fees a
  week (docs/government.md section 5). At 100% Fee Share one share would earn
  85.3 × 52 × 1% = 44.36 a year. That was the scale the
  constants were first proposed at, and it made shares a slow investment.
- On 2026-11-25 the owner reported the busiest server making 2,000-4,000 a
  week, taken here as fees. In months, which is how the owner judges a
  return, and with the 13-week floor:

  | Fees a week | Fee Share | One share earns a month | Floor (13 weeks) |
  | --- | --- | --- | --- |
  | 2,000 | 10% | 8.67 | 26 |
  | 4,000 | 10% | 17.33 | 52 |
  | 2,000 | 100% | 86.67 | 260 |
  | 4,000 | 100% | 173.33 | 520 |

  A month here is a twelfth of 52 weeks; the floor is weekly revenue × 1% × 13.

At that scale `SHARE_REVENUE_PERCENT` (1%) and `MAX_SHARES` (40) were kept as
they are: promising at most 40% of revenue still leaves the government most of
it.

## 8. Ruled out

- **Paying a share out of GDP** - section 1.
- **Shares priced and paid in DragonCoin** - section 5.
- **Shares that retire at a multiple of their price** - proposed, and declined
  in favour of shares that pay forever, with buybacks as the way back.
- **Holding shares of a server you are not in** for trading purposes - the
  owner ruled that trading requires membership.
