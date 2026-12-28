# Server Market & Economy Design

This document describes the design principles behind Dragonhoard's
per-server economy: how currency enters and leaves circulation, how the
server's market functions as an independent economic actor, and how this
groundwork supports the cross-server exchange (section 2). This is a conceptual
design reference, not an implementation spec — treat the mechanics
described here as the intended behavior to evaluate the current codebase
against.

All market menu embeds are yellow, `#FFE600` (see docs/stylization.md).

---

## 1. Faucets and Sinks — Why They Matter

Every source of new currency entering a server's economy is a **faucet**.
Every mechanic that permanently removes currency from circulation is a
**sink**. The health of a server's currency — and by extension, its
eventual value on a cross-server exchange — depends entirely on the
balance between the two.

A faucet without a corresponding sink doesn't just cause "some inflation."
It guarantees that currency accumulates faster than the economy can give it
meaning, and every unit of that currency becomes worth proportionally less
over time. This matters more here than in a typical single-currency game,
because a server's currency isn't just a number players see — it will
eventually be **quoted against other servers**. A server that mints
recklessly and sinks nothing will visibly and measurably devalue against
servers that manage their supply responsibly. Inflation stops being a
vague fairness concern and becomes a directly comparable economic outcome.

Sinks should feel **earned and intuitive**, not punitive. A fee that funds
an infrastructure upgrade (furnace/factory leveling) succeeds because the
player is trading currency for a permanent, visible improvement — it
doesn't feel like a tax, it feels like an investment. Any future sink
should follow this same principle: currency leaves circulation in exchange
for something the player actively wanted, not as an arbitrary toll.

**Mining slots, added in 1.3, are that principle taken to its end** (see
docs/mining.txt). The same fees that level a machine are also totalled
across every machine, and crossing 25 / 125 / 625 / 3,125 of that lifetime
total lets every player in the server keep one more drill in the ground.
Nothing is deducted twice — both are high-water marks read off totals that
only grow — so the effect is that a server's fee burn now buys a *second*
permanent thing, one that raises production for everybody rather than for
whoever queued the job. That deliberately makes the largest sink in the
game more attractive to feed, which is the direction this section argues a
sink should be pushed.

**Prediction bets (1.4) are deliberately neither.** `/bet` moves currency
between players and changes the supply not at all: the pot pays out exactly
what was staked into it, there is no house cut, and the stakes sitting in
escrow are added back by `circulating_currency` rather than counted as burned.
A rake would have made it a sink of the good kind this section describes, and
was ruled out because destroying currency was the one thing the feature was
specified not to do. See docs/betting.md section 1 — the point worth carrying
back here is that a heavily-betting server is redistributing, not inflating,
and none of the figures in section 4 should move because of it.

**The server government (1.4) delays the sink rather than shrinking it.** The
elected Treasurer's Fee Share diverts part of every fee from being burned
into a treasury the Mayor spends. Every project the Mayor can buy is a burn,
and a bond only lets the burn happen before the revenue that repays it arrives, so over
a whole cycle a server burns what its fees would have burned anyway - see
docs/government.md section 3. Two things do change. The bond premium, at most
5/105 of each repayment, is currency that escapes the sink for good. And the
Treasurer's fee multiplier (x0.25 to x4) sets how big the sink is in the first
place, which until 1.4 was an admin's `/setup fee`. Held revenue is counted in
circulation, like order and bet escrow, until it is spent.

**The Market Tax is a new sink, not a delayed one.** The Treasurer can take a
preset share of every player-to-player trade, out of what the seller receives.
Trades with the server never carry it, so the faucet - selling to the server -
pays exactly what it did, and nothing in section 1's job board argument moves.
What the Mayor spends of it burns currency that would otherwise have stayed
with a player. See docs/government.md section 2.

**The DragonCoin exchange (1.5.1) is both.** Buying DragonCoin burns the
price out of the server's currency; selling it mints the price back in, in
whichever server it is sold. Within one server the two cancel; between servers
it moves currency from one economy to another at par. See section 2.

**Server shares (1.5.2) are neither.** They move currency between a player, the
treasury and other players, and create or destroy none. What a share pays comes
out of revenue the government would otherwise have spent and burned, never from
GDP, which is a measurement rather than money. See docs/shares.md section 5.

Faucets, meanwhile, should always be tied to genuine economic activity —
mining, smelting, crafting, or trading — rather than passive presence.
Currency entering the economy should reflect real production or effort,
not attendance. This is the reasoning behind removing the passive chat
payout entirely: it rewarded being present in a channel rather than
participating in the mining → smelting → crafting → selling loop the rest
of the economy is built around, and it had no natural rate limit tying its
growth to the server's actual sink capacity. Removing it also removes the
single largest ungoverned faucet in the current design, leaving furnace
fees, factory fees, and the market (below) as the primary — and now much
more legible — forces shaping the money supply.

### The daily job board (1.1)

The job board is the second faucet the bot has, and the only one that isn't
the market itself. Once per day a server posts a task — sell it N units of a
material it is short of — and pays a bonus on top of what the sale already
paid.

The day rolls over at **midnight Arizona time** (`JOB_BOARD_TIMEZONE` in
`utils/job_board.py`), chosen so the reset lands at a time that means
something to the people playing. As of 1.2 this is the only date the game
keeps — the mining pool used to run its own on UTC midnight, and the bag
replaced it.

#### How the task is sized

The task is sized to **pay just over one unit of the server's currency**
(`JOB_BOARD_TARGET_PAYOUT`): N is the fewest units whose sale clears it. Since
prices are static (section 3), N is now a constant of the material —
`job_quantity` takes nothing else. At the current price table that is 100 iron
ore, 50 copper ore, 34 coal, 7 iron, 4 copper or 3 steel.

Two earlier versions of this are worth knowing about, because each fixed a real
problem and the current rule inherits both fixes:

- 1.1 asked for 10% of target stock, which scaled with member count. The task is
  completed *per player*, so sizing it from a server-wide total grew one
  person's quota every time somebody joined while nobody's mining rate grew to
  match.
- 1.2 pinned the payout instead, which made the task member-independent but left
  it growing with the server's stock, because the price it was worked back from
  decayed as the shelves filled. `JOB_BOARD_MAX_QUANTITY` (600) existed to bound
  that, since the units needed to clear a fixed payout grow without limit as a
  price decays toward zero. A flat price removes the growth, so 1.3 removed the
  cap with it.

#### The bonus is paid per completion (1.3)

The bonus is a flat `JOB_BOARD_TARGET_PAYOUT`, and it is paid **every time the
task is completed** rather than once per player per day. Sell three times the
task quantity and it pays three times — in a single command, if that is how it
was sold. `daily_job_progress.claims_paid` counts what has already been paid;
the payout is `sold / quantity - claims_paid`, banked in the same statement that
computes it.

This deliberately removes the faucet's only hard cap, and what replaces it is
arithmetic rather than a limit:

- **A completion never pays more than the goods are worth.** N is the fewest
  units clearing the target payout, so N × price ≥ payout by construction and
  the bonus is at most a second copy of the sale. There is no configuration
  under which it pays for something that wasn't produced.
- **Buying the goods back always costs at least what the pair paid out.** The
  market's resale markup is exactly 2× (section 3), so a round trip of N units
  collects N × price + payout and spends 2 × N × price — break-even at its very
  best, on iron ore and copper ore where N × price is exactly 1.00, and a loss
  on everything else. This is the number that has to be re-checked before
  touching either constant: the payout and `MARKET_BUY_MARKUP` only work as a
  pair. The 1.2 version of this bound leaked on thinly-stocked servers; the flat
  price closes it at every stock level and every server size.
- **It requires real production.** The only way to claim it is to put materials
  into the market. With static prices this no longer damps its own tap — selling
  into the server doesn't lower what it pays next time — so the market is a
  flat-rate buyer of the day's material at roughly double price, all day.
- **Gemstones are excluded from it entirely.** Their prices run from 5,500 to
  500,000 against ore at 0.01, so a single gemstone task would mint more in one
  day than every other faucet combined — and now it would do so per completion.
  Note the payout target does *not* protect against this on its own: N floors at
  one unit, so anything worth more than the target per unit simply pays what
  that unit is worth. As of 1.2 this is no longer the board's own rule:
  gemstones left the market entirely (section 3), and `JOB_BOARD_MATERIALS` is
  now an alias of `TRADEABLE_ORDER`. A job can only be finished by selling, so
  the board's vocabulary and the market's have to be the same list.

- **Only the server's half of a sale counts toward it (1.4).** The three bounds
  above all assume the goods left the player sector, because until 1.4 the only
  buyer was the server. A player-to-player sale moves goods *within* that
  sector, so none of them apply: if such a sale credited the board, two players
  could pass one stack back and forth and mint the bonus on every leg at no
  cost to either. This is the one bound enforced in code rather than falling
  out of the arithmetic — see section 3 and `utils/market_book.py`.

Every payout goes through `record_minted`, so section 4's accounting sees it. A
player-to-player trade goes through neither `record_minted` nor `record_burned`,
because it creates and destroys nothing.

---

## 2. DragonCoin and the Exchange (1.5.1)

DragonCoin was planned from the start as a **unit of measurement**: a common
denominator to quote different servers' currencies against, the "USD of forex"
that would let an exchange say "1 unit of Server A's currency is worth X
DragonCoin, and 1 unit of Server B's is worth Y". Until 1.5.1 it had a column
(`users.dragoncoin`) and nothing else - nothing earned it, spent it or showed it.

1.5.1 made it real, with a **fixed rate rather than a floating one**: every
server buys and sells DragonCoin at `DRAGONCOIN_RATE` (1,000) of its own
currency, the same on every server. That was the owner's specification. It
means 1.5.1 does not quote servers against each other at all - every server's
currency trades at par - so the work this section used to describe as the
precondition for an exchange (each server's currency having a value that can be
calculated honestly, sections 3 to 5) is still what a floating rate would be
built from, if one ever replaces the fixed one.

The rules, all in `utils/exchange.py` (`/exchange` is `cogs/exchange.py`):

- **DragonCoin is global**, one balance per player (`users.dragoncoin_cents`),
  so it is the only thing that carries between servers. It is held in integer
  hundredths, for the reason bet stakes are held in cents: as a float,
  0.70 + 0.10 is 0.7999999999999999, and a guarded deduction of 0.80 would refuse
  a player who held exactly that (`tests/test_exchange.py` pins it).
- **Amounts are DragonCoin, rounded to the nearest hundredth** (half up, on the
  number as typed), and the cost is worked out from the rounded amount.
- **Buying burns** the price (`record_burned`): this server's currency leaves
  its economy and the DragonCoin is what it became. It is not a fee, so it
  levels no machine and counts toward no mining slot.
- **Selling mints** the price (`record_minted`) into the server where it is
  sold.
- **The Exchange Tax**, set by the elected Treasurer, is added to the price
  when buying and taken out of it when selling, and is held as government
  revenue exactly as the Market Tax is (docs/government.md section 2). It is
  counted in the server's currency on both sides, rounded down to the cent; a
  cut counted in DragonCoin hundredths would round away on small sales (10% of
  0.09 is 0.009), and selling in small pieces would dodge it.

So a round trip in one server creates no currency: at 0% the price burned on
the way in is the price minted on the way out, and at any other rate the player
pays the tax twice and the government holds it. Across servers, **currency moves
at par**: what one server burns, another mints.

That is the cost of a fixed rate, and it is accepted rather than solved. A
player can move wealth from a rich server to a poor one, and currency farmed
in a private server can be carried into a public one at full value - the
"devaluation" a floating rate would have applied to a server that mints
recklessly does not happen. **A server's one lever is its Exchange Tax**,
which makes importing currency (and exporting it) cost whatever its Treasurer
decides.

---

## 3. The Server Market — An Independent Economic Actor

The server itself should be treated as a participant in its own economy,
not merely a rules engine. It maintains its own **independent storage** of
raw and smelted materials, acquired directly from users, and its own
currency obligations tied to that storage. This is a deliberate design
choice: rather than materials only ever moving between players, the server
now has a balance sheet — it can be materially rich or poor, well-stocked
or scarce, in exactly the same way a player's inventory can be.

**Prices are static (1.3).** Each material has one price, the same on every
server, on every day, at every stock level. It is a whole number of cents,
and that is enforced rather than merely intended (`MARKET_PRICE_CENTS` in
`data/materials.py` fails at import otherwise). The current table is 0.01
iron ore, 0.02 copper ore, 0.03 coal, 0.15 iron, 0.30 copper, 0.48 steel —
each smelted price being 150% of its recipe's raw inputs, the same balance
rule as before, now derived rather than hand-maintained.

This replaced a decaying curve: the server paid full price at zero stock,
half at its target stock, and progressively less beyond it. The curve's
purpose was to stop the server being an infinite flat-rate buyer that users
could farm without limit — which it is now — and that trade was made
deliberately. What it cost was that a price could only be discovered by
running the command; a large sale paid a rate the player could not work out
in advance; and every figure quoted anywhere in the game had to say which
stock level it was quoted at. Rounding the prices to whole cents is the same
decision taken to its conclusion: a static price is one a player can multiply
in their head, which a price of 0.010588 is not.

The consequence to keep in view is that **the market no longer damps its own
faucet**. Selling into a server used to lower what it would pay for the next
unit; now it doesn't, so the ceiling on what a server can mint in a day is
whatever its players can mine and carry. The sinks (section 1) are what has to
carry that weight, and section 4's mint/burn accounting is how it gets noticed
if they don't.

Rounding to the cent could not preserve the old ratios, because at these
magnitudes the grid is as coarse as the prices: one cent was 94.4% of iron
ore's entire price, so copper ore's 0.0177 had to land on 0.01 or 0.02 with
nothing available in between. It went to 0.02 (+13.1%), which leaves its ratio
to iron ore at a flat 2 rather than 1.67. Two knock-on effects are documented
where they are read: mining focus conversions (`data/materials.py`,
`MINING_FOCUSES`) and the mining efficiency injection figures
(`docs/mining-efficiency.md`).

**Acquisition (buying from users):** The server purchases raw materials
and smelted materials directly from users at that flat price. This is the
server's way of building up its own inventory — every purchase is currency
leaving the server's supply (a faucet from the user's perspective) in exchange
for a real, finite good entering the server's storage.

**Disposal (selling back to users):** Once the server holds a material, it
can sell that same material back to users at **exactly twice** what it paid
(`MARKET_BUY_MARKUP`). That figure is the old rule's fixed point rather than a
new one: resale used to be the acquisition rate plus one full ceiling price,
which was double at zero stock and tapered toward the ceiling as the shelves
filled — with the acquisition rate now flat *at* that ceiling, "plus one
ceiling" is doubling everywhere. Because the spread is always a full price,
selling to the server and immediately buying back is never profitable, and the
same 2× is what keeps the repeatable job board from printing currency
(section 1). This spread is intentional: it is the server's own sink
mechanism. Currency a user pays to buy back a material is removed from
circulation entirely (it does not return to another player), while the
server's stock of that material decreases. This closes the loop — materials
and currency both flow in two directions through the market, rather than
currency only ever being minted and materials only ever being hoarded.

**A critical constraint:** the server can only sell what it actually
possesses. It cannot conjure inventory from nothing — everything in its
storage traces back to materials legitimately acquired from users. It may,
however, **process** what it already holds: when the shared furnace is
completely idle, the server auto-smelts its own surplus ore (only the
portion above that ore's target stock, steering toward a 4:1 iron:steel
ratio) into smelted materials for its stock, paying the same recipe and
coal costs a player would but no fee, and always yielding the furnace to
players' jobs. It queues this one item at a time rather than a whole
batch in one go — waiting for each item to finish before deciding the
next one — so it can't overshoot the 4:1 target by dumping a large
surplus into a single recipe before re-checking the ratio.

This stays on the furnace and is deliberately not extended to the blast
furnace (1.3). One item at a time is the whole point of it, and the blast
furnace's smallest possible action is a hundred: a twenty-member server's
entire target stock is 83 steel or 200 iron (`data/materials.py:
target_stock`), so a single batch would overshoot the thing this is
steering toward rather than approach it. The market tops its own shelves
up; it does not smelt in bulk.

This keeps the market honest: the server is a genuine
market-maker sitting between users, not an unlimited vendor. If no one has
sold a given material (or the ore it smelts from) to the server yet, that
material simply isn't available for purchase, and the server's storage —
not an abstract formula — is the real constraint on what it can offer.

**Scope of tradeable items:** Only **ores and smelted materials** are eligible
to be bought or sold through the server market. Component materials, drills,
and other crafted/finished goods are excluded entirely. This preserves the
distinction covered earlier — the server trades in the inputs to its own
economy (and the users'), not in the finished outputs of it. Allowing finished
goods through the market would undercut the value of crafting and, eventually,
undercut any player-driven trade the future order-book marketplace is meant to
enable.

**Gemstones are excluded too, as of 1.2.** This one was learned the hard way
rather than designed in. A ruby's price is 5,500 against iron ore at 0.01, and
target stock for a gemstone stays at 1 on any server of realistic size — so the
decaying curve in force at the time barely damped successive sales, and the
first four rubies sold into a server paid 5,500 + 2,750 + 1,833 + 1,375 =
**11,458**. For scale, one job board completion pays a little over 1.00. One
player selling one gem did not distort a server's economy so much as end it:
every price, every fee and every infrastructure threshold in that server became
meaningless in a single command.

1.3's static prices make this exclusion *more* load-bearing, not less. There is
no curve left to damp anything, so four ruby sales would now pay 5,500 apiece.
The list in `TRADEABLE_ORDER` is the only thing standing between a gemstone and
a server's economy.

The exclusion covers buying as well as selling. Once no server can acquire a
gemstone, leaving them in the buy list would only offer players something no
server will ever have in stock.

**This is the server's exclusion, not a ban on the item (1.4).** Everything
above is an argument about what one sale does to a *server's* economy at a
price the server set. None of it argues that two players shouldn't trade a ruby
at a price they agreed between themselves, which mints and burns nothing. Since
1.4 they can, through `/market list` and `/market order`, and the gem's value is
whatever another player will pay — which is a good deal closer to "what a gem is
worth is what you build with it" than an unsellable item was.

Note that this makes gemstones *purely* crafting inputs — drill bits,
containers, drill upgrades, ultra dense matter, and the Mining Focus unlock.
That is the intended shape. A gem's value should be what it builds, not what
it fetches, and there was never a number for the latter that both respected a
one-in-a-million drop rate and left the rest of the economy standing.

The historical damage is repaired by `scripts/revert_gem_sales.py`, a one-time
sweep documented in its own module docstring.

**Target stock:** Each material's "target stock" — how much of it a server of
a given size is expected to hold — scales with the size of the server itself,
calculated from the server's human member count (bots are never counted)
multiplied by that material's own per-member constant. Rarer materials get a
smaller constant, so the server's expected holding of, say, rubies stays tiny
even on a large server, while a common material like iron ore scales up
properly — materials no longer share one flat constant. This means the figure
grows naturally as a server grows, rather than being a single fixed number
that becomes meaningless as membership changes.

Until 1.3 this was the midpoint of the pricing curve — the stock level at which
the server paid half a material's ceiling price. With prices static it is
purely an inventory figure, and exactly two things still read it: the furnace's
auto-smelt, which only processes ore above it (below), and the job board's
choice of material, which weights each candidate by target / (stock + target)
so "what is this server short of" is answered on the same scale for a
five-member server and a five-hundred-member one. It is not a maximum: the
server always accepts a sale and always pays the same rate for every unit
sold, however much it is already holding.

**User-driven orders (1.4).** Players place their own asks (`/market list`)
and bids (`/market order`) against each other, and the server is now one
participant among several rather than the counterparty on every transaction.
`/market buy` and `/market sell` route across both books automatically, taking
the cheapest ask or the dearest bid first and falling back to the server.

The foundation described above survived the change intact — the acquisition/
disposal loop, the fixed spread and the storage constraint all still hold, and
a static price turned out to be exactly the right thing to build on: it is a
standing bid and ask the server will always honour, which is the role a market
maker plays among other participants.

Three rules shape the player books:

**The job board's materials are not on them.** Iron ore, copper ore, coal,
iron, copper and steel trade only with the server (1.4.1;
`SERVER_ONLY_MATERIALS` in `data/materials.py`). `/market sell` fills the
dearest player bid before it sells to the server, and only the server's share
of a sale counts toward the job board (below), so a standing bid for the day's
material took a player's job sale and paid them no job progress for it. The
board exists to refill the server's stock of exactly these six, and a book
competing for them worked against it. Entries for them that were already on
the books when 1.4.1 shipped were handed back to their owners.

This replaced 1.4's rule that a player's offer on one of the six had to beat
the server's own quote. That band is why player prices are finer-grained than
the server's: iron ore's was a single cent wide (the server pays 0.01 and asks
0.02), so player prices were made whole numbers of *ten-thousandths* of a
currency unit (`PLAYER_PRICE_SCALE`). The band went with the six, and the scale
stays because every stored listing and order price is in it.

**Everything else is tradeable between players, including what the server
won't touch.** Gemstones are the point of this: the server has been barred from
them since 1.2 because one sale could end a server's economy, but that was
never an argument against a ruby changing hands between two players at a price
they agreed. Components, containers and drills are the same. A drill is listed
individually rather than as a stack, because its level and attached container
are most of what it is worth; for the same reason there are no drill *orders* —
an order names a kind of thing, and a drill is never just its kind.

**Exotic Matter is excluded entirely**, from both books and from the server.
It accrues and is never disposed of, being reserved for a feature that has not
been designed yet, so there is no price anyone is in a position to put on it.
See `PERMANENT_MATERIALS` in `data/materials.py`, which is the single place that
rule is stated.

**What a player trade does to the money supply: nothing.** Goods move one way
and currency the other, and the player sector holds the same total of both
afterwards — the same status a `/donate player` transfer has. Only the server's
leg of a trade mints or burns.

That has one consequence which is easy to get wrong and would be expensive:
**only the server's share of a sale may credit the job board.** The board pays
a flat bonus per completion with no daily cap, and what bounds it is that goods
can only re-enter the player sector by being bought back from the server at
twice what selling them paid (section 1). A player-to-player sale never removes
goods from that sector, so if it credited the board, two players could pass one
stack back and forth and mint the bonus on every leg out of nothing. This is
enforced in `cogs/economy.py`, which credits the board with the server-filled
quantity and never with the full amount sold.

**The books are shown aggregated per material**, not row by row: one line
carrying the best price, the total depth behind it and how many people are
offering. Only the best price is actionable — `/market buy` fills cheapest-ask
first and `/market sell` fills dearest-bid first — so on a book where six
people have undercut each other, the five rows behind the leader tell a reader
nothing they can act on while crowding out every other material. It also bounds
the field by the number of materials rather than the number of rows, which is
what stops a heavily-traded material hiding the rest behind an "... and N
more". Listed drills are aggregated the same way, per kind: same type, level and
container, since the last two are most of a drill's value. They had a line each
until a 1.5.2 hotfix, when the owner asked for identical ones to share one.

A player's OWN entries are a separate page, `/market entries`, rather than a
field on the same embed. The two answer different questions — what the market
is doing, against what I am committed to — and only the second needs a
per-viewer database read, which `/market status` should not be paying for on a
command everybody runs to check prices. It is also where the id `/market
cancel` takes is looked up once the receipt has scrolled away.

**Five of each per player.** A player may have at most five listings and five
orders open on each server at once (1.4.1; `MAX_OPEN_LISTINGS` and
`MAX_OPEN_ORDERS` in `utils/market_book.py`). The limit is per server, like the
books themselves. An entry stops counting when it fills completely or is
cancelled; a partly filled one still counts. Players who already had more when
the limit arrived kept them, and simply cannot add another until they are under
it. `/market entries` shows each count against its limit.

A quantity of drills is one listing, as a stack of materials is (1.5.2 hotfix, the
owner's call). Each drill still has a row of its own in `market_listings`, which
is what `drills.listed_id` points at; the seller's identical drills at one price
are counted, shown and cancelled together (`LISTING_ENTRY_SQL`). So adding more
of the same drill at the same price needs no slot, even at the limit. Drills
added later keep their own 30 days, and `/market entries` shows the earliest.

`/market buy` takes a quantity of drills as it does of materials: cheapest first
across every seller, all or nothing.

**Escrow.** A listing holds its goods and an order holds its currency from the
moment it is placed: the goods leave the seller's inventory, the currency
leaves the buyer's balance. Without that, a player could list a stack and then
sell the same stack to the server, or bid with money they then spent. Escrowed
currency has left a balance but **not** the economy, so it still counts as
circulating — see section 4. `/market cancel` returns either in full.

**Entries expire after 30 days** (1.4.1, at a week; 30 since 1.5, because a
week was way too short; `MARKET_ENTRY_LIFETIME_DAYS` in
`utils/market_book.py`). Whatever is left of a listing or an order 30 days
after it was placed goes back to its owner exactly as `/market cancel` would
return it, with a personal notice saying what came back, so expiry mints and
burns nothing either. An hourly sweep in `cogs/economy.py` does the returning;
until it runs, every read of the books already treats the entry as gone
(`LIVE_ENTRY_SQL`), so nothing can be bought from or sold into an expired entry.
Entries already on the books when 1.4.1 shipped got their week from the
upgrade, not from when they were placed. Entries already on the books when 1.5
shipped were extended to 30 days from when they were placed, never shortened
(user_version 9).

---

## 4. Notable Server Economy Statistics to Track

To evaluate the health of a server's economy — both for internal balance
tuning and as the eventual basis for exchange valuation — the following
figures are worth tracking on an ongoing basis:

- **Total currency in circulation** — all user currency balances within the
  server, **plus the currency escrowed in open `/market order` and
  `/shares order` bids** (and in running bets, and what the government holds). That
  escrow has left a balance but not the economy: nothing was burned when it was
  placed, and cancelling returns every unit. A plain `SUM(balance)` would show a
  server's money supply shrinking every time somebody placed a bid and
  recovering when they withdrew it. `circulating_currency` in
  `utils/db_helpers.py` is the one definition, shared by `/economy status` and
  the Ops dashboard for the same reason `slot_progress` is.
- **Total currency minted (all-time and recent)** — cumulative currency
  created through all faucets (market purchases from users, daily job board
  rewards, DragonCoin sold to the server since 1.5.1, and any future faucets),
  both as a running lifetime total and as
  a recent-window figure to spot acceleration.
- **Total currency burned (all-time and recent)** — cumulative currency
  removed through all sinks (furnace, blast furnace, factory, press and
  scrapper fees, market resale to users, and DragonCoin bought from the server
  since 1.5.1), tracked the same way.
- **Net mint/burn delta** — minted minus burned, ideally tracked over a
  rolling recent window rather than only all-time, since an all-time
  number can mask a recently-worsening trend.
- **Server material storage, by material** — current quantity of each raw
  and smelted material the server holds. It no longer drives the price (1.3),
  but it is still what the server can sell back and what its valuation is
  built from.
- **Total server treasury value** — the current market value of everything
  the server holds, calculated at the same prices used for transactions (not
  historical acquisition cost), since this is the number an exchange rate
  would eventually be built from. Static prices make this a straight sum
  rather than an integral under a curve.
- **Currency-to-treasury ratio** — circulating currency relative to
  treasury value; a rising ratio signals a currency that is being diluted
  relative to what the server actually holds.
- **Market transaction volume** — number and total value of buy/sell
  transactions through the server market over a given window, indicating
  how actively the market mechanic is actually being used relative to
  other parts of the economy.
- **Infrastructure fee volume** — currency drained through furnace, blast
  furnace, factory, press and scrapper fees over a given window, useful both
  as a sink metric and as a possible future input for calculating other
  dynamic values.
- **Job board completion rate** — how many completions a server's players
  claim in a day. Since 1.3 this is a count rather than a headcount, and it is
  worth watching for that reason: the per-completion payout has no cap, so
  this is the one faucet whose size is now bounded only by how much its
  players can mine.
- **Active economic participants** — count of users who took an
  economically meaningful action (mined, smelted, crafted, or traded
  through the market) within a recent window, as a healthier engagement
  signal than raw chat activity ever was.

---

## 5. Server GDP — Measuring Output Rather Than Money

Everything in section 4 measures the *currency* side of a server: what was
minted, what was burned, what is circulating. None of it measures what the
server actually **produced**, and the two can move in opposite directions —
a server whose players mine and smelt furiously but never sell has a
flourishing economy and a completely static set of currency totals.

`/economy` reports a GDP figure to close that gap. This section is what it
means and why it is built the way it is.

### The model is value-added

A server's GDP over a window is the sum of the value each stage of
production **added**, counted once:

- **Mining** adds the market value of the raw materials a drill drew out of
  that server's pool. Ten Iron Ore at 0.01 adds 0.10.
- **Smelting** adds the difference between what came out and what went in.

Counting finished goods at full value instead would double-count: the bar's
0.15 *plus* the ore's 0.10 reports 0.25 for 0.15 of real output.

The inputs include the flat coal the furnace burns per item
(`FURNACE_COAL_COST_PER_UNIT`), not just the recipe, because that coal is
genuinely consumed. It is not a rounding detail. At the current price table
the three recipes add 0.02, 0.07 and 0.13 per unit of Iron, Copper and Steel
respectively; ignoring the fuel would report 0.05, 0.10 and 0.16 — on Iron,
more than doubling a figure by leaving out a cost larger than the margin
itself. `tests/test_production_ledger.py` pins all three.

### Only what the market prices is valued

Value added needs a price for the output as well as for the inputs, and
**only ores and smelted materials have one**. Components, drills, containers
and ultra dense matter are kept out of the market deliberately (section 3),
so there is no price to read and no honest way to invent one.

So GDP counts mining, the furnace and the blast furnace, and nothing else.
The factory, press and scrapper are still *recorded* — the ledger has a
`source` column and every one of their events lands in it — they are simply
not summed. Three consequences worth stating plainly, because each looks
like an omission until you see the reason:

- **The factory records real input and no output.** Twelve Copper worth 3.60
  goes in and a Wiring worth nothing-the-market-will-quote comes out.
- **The scrapper records the reverse**: no input (the component it destroyed
  has no price) and real output (the ores and bars it hands back). Summed as
  value added that would read as though recycling created goods from nothing,
  which is the opposite of what scrapping does — it returns half.
- **The press is excluded for the gemstone reason** below: its output is a
  gem, or is made of them.

What this buys is the property that makes the number worth quoting at all:
every figure inside it is a price the market will actually honour. Widening
the definition later is a change to one tuple (`GDP_SOURCES` in
`utils/production_ledger.py`) and needs no backfill, because the rows are
already there.

### Attribution is by location, not ownership

Credit goes to **the guild where the work physically happened**. Mined value
goes to the server whose pool the drill drew from; a machine's value added
goes to the server that ran the machine.

The consequence is that a player can mine on server A and smelt on server B,
and the two halves land in two different GDP figures — A gets the ore, B gets
the margin. That is correct and intentional: it is imports and exports.
Nothing is lost and nothing is counted twice.

**This is the single easiest thing to get wrong in the whole feature.**
`/collect` empties a player's drills in *every server at once*
(`cogs/mining.py`), and `user_materials` is keyed on `user_id` alone with no
guild anywhere in it. The guild to credit is `drills.guild_id` — the pool the
ore came out of — and **not** `interaction.guild_id`, which is merely wherever
the player happened to type the command. Using the latter would silently hand
one server every other server's ore, and it would pass every test anyone
wrote against a single server. One `/collect` may write ledger rows for
several guilds in one transaction, and that is the normal case, not an edge
one. `/mine remove` and the sweep that retracts drills from a server the bot
was removed from bank hauls the same way, so `retract_drill` records them too
— a haul that reaches an inventory unrecorded is production a server never
got credit for.

### Why per-unit provenance is impossible, and what replaces it

The obvious next question — "was this bar smelted from ore mined *here*?" —
cannot be answered and should not be attempted. Materials are fungible the
moment they land: `user_materials` has one row per `(user_id, material_id)`
and no guild column, so a pile of Iron Ore carries no record of which
server's pool produced it. There is nowhere to put that record short of
tracking every unit individually, which would mean rewriting inventory
storage to answer a question no player asks.

What `/economy` shows instead is the aggregate comparison: the ore this
server's furnaces smelted over the window, against the ore mined here over
the same window. A server that smelted more ore than it dug up is a net
importer; one that dug up more than it smelted is a net exporter. That is
the same question answered at the scale where it is both answerable and
interesting, and it needs no provenance tracking at all. **Do not build
per-unit provenance on top of this.** It is not a missing feature, it is a
thing the data model rules out.

Both sides are ore, and only the furnace and the blast furnace are counted,
because they are the only machines that eat ore: every other recipe takes
bars, components or gems (`ORE_SMELTING_SOURCES` in
`utils/production_ledger.py`, and a test that fails if a recipe outside
smelting ever takes raw ore). Counting what the factory and press consume
as well, as the line first did, counted the same ore twice — once as ore at
the furnace and again as the bar it became — so a server that mined, smelted
and crafted everything itself read as a net importer. This is the same
double count the value-added model above exists to avoid.

**Balanced is a band, not a tie.** The two sides read as balanced when
they are within `BALANCED_ORE_GAP` (15%) of the larger, and only that
verdict shows its gap - outside the band the direction is plain from the
figures. The band exists because the mined mix never fits the recipes: at the
pool's drop rates a server that smelts everything the Coal allows still falls
12.3% short making only Iron and Copper (the Coal left over) and 8.5% short
making only Steel (the Coal runs out), with an exact fit at one split in
between. 15% covers that range with a little to spare;
`tests/test_production_ledger.py` computes the 12.3% and fails if a retune
pushes it outside the band. The cost is that a real import or export smaller
than 15% reads as balanced.

What it does not answer, and is accepted rather than fixed:

- **"Exporter" means "dug up more than it smelted"**, not "sent goods to
  another server". Ore mined and then held, or sold to the server and not
  yet auto-smelted, counts toward exporter.
- **The window rolls**, so ore mined last week and smelted this week counts
  toward importer this week.
- **Bars smelted elsewhere and crafted here are not imports on this line.**
  Catching them would mean counting bars again, which is the double count
  above, or knowing where each bar came from, which is the provenance this
  section rules out.

### Gemstones are excluded

Rubies, obsidian and diamonds are valued at 5,500 / 52,500 / 500,000 and are
never sold (section 3). A single diamond drop would be worth more than a
month of everybody else's mining put together, and a GDP figure that swings
by half a million on one lucky drill is not measuring anything.

They are recorded, counted, and displayed — in their own field on the embed,
with their own count per gem. They are simply never summed, and that includes
a gem a machine *consumes* (a drill bit's three, a container's one, a
gem-tier upgrade's, ultra dense matter's ten): the ledger values a row's
inputs without them. When the import/export line still added up every
machine's input, five Obsidian Drill Bits recorded 787,524 of it (fifteen
obsidian at 52,500 plus fifty Steel) on a live server whose week of mining
came to about 6,000 (production database, October 2026). This is the same
judgement section 3 made about letting them into the market, applied to a
statistic instead of to a price.

### The figure is cross-server comparable, and currency totals are not

Every material's `market_price` is a global constant, identical on every
server, denominated in whatever that server's currency happens to be. So GDP
comes out in the server's own currency and is nonetheless **directly
comparable between two servers** — which "minted", "burned" and "circulating"
are not, since those depend entirely on how much each server has chosen to
trade.

That makes GDP the first figure the bot keeps that means the same thing in
two places, which is precisely the kind of foundation section 2 argues an
eventual exchange rate has to be built from: output a server actually
produced, measured the same way everywhere.

### There is no history, and none can be recovered

**The ledger starts empty on the day this ships.** Goods produced were never
recorded anywhere — not in `server_config`, not in `production_jobs`, which
zeroes a job's quantity as it completes — so there is nothing to backfill
from and no query clever enough to recover it. The events were not written
down.

Everything that follows from that had to be decided rather than discovered:

- The embed shows a **"tracked since" date** rather than implying a lifetime
  total.
- The first week's figures are not comparable to anything, because there is
  no earlier week.
- A server that has been running for months looks identical to one installed
  yesterday, and will keep doing so until it has been producing for as long
  as the window is wide.

The date on the embed is the whole mitigation. Without it, the first person
to notice that their year-old server reports a day of GDP files a bug, and
the answer — "that is the only day there is" — lives nowhere they can find
it. It lives here.

Rows are pruned at `LEDGER_HISTORY_DAYS` (90), comfortably past the widest
window shown and enough for a future graph. This is the one table in the
schema that grows with *play* rather than with players: each machine's loop
can append a row per job it touches per `PROCESS_TICK_MINUTES` tick, on top
of a row group per `/collect`.

### Windows are rolling, not aligned to the board's day

24 hours and 7 days, both measured back from now, in UTC — matching
`occurred_at`'s `datetime('now')` rather than the job board's Arizona clock.
The board's day is deliberately in a timezone that means something to the
people playing (section 1); a rolling window has no such reason, and an
aligned "today" would read as almost nothing for the first hours after every
reset. That is exactly the "this number looks wrong" reaction the
tracked-since line exists to head off, and there was no reason to introduce a
second cause of it.
