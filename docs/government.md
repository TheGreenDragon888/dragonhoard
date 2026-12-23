# The Server Government (1.4)

Every server elects a **Mayor** and a **Treasurer** each week. The Treasurer
sets what the machines charge and how much of it the government keeps (the
Fee Share), how much of every trade between players it keeps (the Market
Tax), and what it takes on DragonCoin bought and sold (the Exchange Tax, 1.5.1);
the Mayor spends that revenue, and money borrowed against it, on
projects. The purpose is community engagement - a server has something to
argue about and organise around - and, for large servers, a way past the
machine-level cost wall.

Code: `utils/government.py` (every rule and every currency movement) and
`cogs/government.py` (commands, embeds, the hourly loop, member events).
Tests: `tests/test_government.py`. Server shares (1.5.2), which the Treasurer and
Mayor also control, have their own doc: docs/shares.md.

## 1. Offices and elections

- **Admins have no say.** `/setup fee` was removed, and `/setup max_queue` in
  1.5.2; nothing in the government checks Manage Server. Admins can still kick
  an officeholder - the bot cannot prevent that - and leaving the server vacates
  an office.
- **Voting is Thursdays only**, midnight to midnight on the job board's
  America/Phoenix clock, announced by a server notice when it opens. The count
  runs at the midnight that ends it: lazily from any government command and
  from `/shares buy` and `/shares status`, whose sale ends with its Mayor, and
  from the hourly loop.
- **Who votes:** any member of the server (1.5). From 1.4 until then a voter
  needed a drill that had been placed in the server for 7 days when voting
  opened, so that an alt account could not qualify with the free drill its
  first `/mine place` hands out. It was removed because it was not necessary,
  and because players kept being punished for pulling every drill and placing
  them again, which restarted the clock. `drills.placed_at` was what it
  measured; the column is still written but nothing reads it.
- **Who can be elected:** a member who has played in the server (held its
  currency or placed a drill there), never a bot, never yourself. A winner who
  has left is skipped at the count.
- **One vote per office per cycle; the latest counts.** Votes are deleted once
  counted, so nothing carries into the next week.
- **Persistence:** an office changes hands only if somebody votes for that
  office. Nobody voting keeps the holder in place.
- **Order:** the Mayor is decided first. The Treasurer ballot skips the new
  Mayor, since nobody holds both. If that leaves nobody, the sitting Treasurer
  stays - unless the sitting Treasurer *is* the new Mayor, in which case the
  seat is empty (`decide`).
- **Ties** go to the incumbent, then to whoever reached the tied count first
  (the latest `cast_at` among their votes), then to the lower id - never to
  chance.
- **No recall.** A Treasurer who sets x4 fees and 100% Fee Share lasts until the next
  Friday; the weekly term is the remedy.

## 2. The Treasurer's settings

| Setting | Values | Default |
| --- | --- | --- |
| Fee multiplier, per machine | x0.25, x0.5, x0.625, x0.8, x1, x1.25, x1.6, x2, x4 | x1 |
| Fee Share, Market Tax and Exchange Tax, each | 0%, 2.5%, 5%, 6.25%, 8%, 10%, 12.5%, 16%, 20%, 40%, 100% | 0% |
| Bond rate (a one-time premium) | 0-5% | 0% |

A machine's fee is its `config.py` default times its multiplier
(`machine_fee`). There is no per-server fee column: the base is the codebase
default, so retuning a default moves every server at once. The defaults are
the ungoverned server, so a server that never elects anyone plays exactly as it
did before 1.4.

The steps between x0.5 and x2 split each doubling in three: x1.25 and x1.6
multiply to x2, and x0.8 and x0.625 are their exact inverses. They were added
after 1.4 because going straight from x1 to x2 was too big a move for most
servers, and a cut that exactly undoes each raise keeps the ladder symmetric.
The extremes stay whole doublings.

Each setting (each machine's multiplier separately) may change **once per game
day**. Without that, a Treasurer could set x0.25, queue their own jobs - fees
are charged at queue time - and set x4 again.

**Bonds owed hold no rate in place.** A bond fixes what it repays when it is
bought - its price plus the premium in force then - so the Treasurer may set
any of the three rates, and the bond rate, while the server owes. The Fee
Share, Market Tax and Exchange Tax decide how fast bondholders are repaid, never
how much; the bond rate applies only to bonds sold after it changes. Cutting all
three to 0% stops
repayment until revenue resumes; the debt is still owed, and as the revenue
behind the debt cap ages out of its `DEBT_CAP_DAYS` the server cannot sell new
bonds either.

From 1.4 through 1.4.2 neither rate could drop below the rate in force when the
most recent bond still owed was sold (`rate_floor`), on the argument that
bondholders had lent against that revenue. It was removed as a mistake,
reported against 1.4.2: bonds lock in their terms when they are bought, and a
Treasurer's rates should not be frozen because bonds are owed. Each bond still
records both rates at its sale (`tax_percent_at_sale`,
`market_tax_percent_at_sale`); no rule reads them.

**One command, one ladder.** All three rates are set with `/treasurer rate
<fee-share|market-tax|exchange-tax> <percent>` from the same steps (`RATE_PERCENTS`), picked the way the fee
multipliers are and built from them: the fee ladder times ten. 10% sits where
x1 does, 5% to 20% splits each doubling in three with an exact inverse for
every raise, 2.5% and 40% are whole doublings beyond that, and 0% (off) and
100% bound the range. Each rate still changes once a day on its own. The
Exchange Tax joined the same ladder when it shipped in 1.5.1.

Until then Fee Share was any whole percent, set with its own command. When it
moved onto the steps, every rate between two of them was rounded **down** to
the step below - a server's rate and each bond's record of it alike, so no
bond's floor (the rule of the time, since removed) was left above every rate a
Treasurer could set
(`_migrate_fee_share_to_steps`, user_version 7). Some steps are not whole; the
INTEGER columns that hold Fee Share store those as REAL, which SQLite allows.

**The names.** 1.4 called the Fee Share "the tax", which read as a charge on
top of the fee. It never was one: the player pays the same fee at any rate, and
the rate only decides how much of it the government keeps instead of burning -
the government's share of the fee, hence the name. On beta both rates were
briefly called VATs (Fee VAT, Market VAT), on the reasoning that a VAT is taken
out of a price rather than added to it. That reasoning was wrong: whether a
price shows a tax included or added on top is only how it is displayed, and a
value-added tax is something else - charged at every stage of a supply chain,
with each business crediting the tax it paid on its inputs, so only the value
each stage adds is taxed. Neither rate works that way. The Fee Share is a share
of a fee, and the Market Tax is a transaction tax on the seller, the same kind
of cut MMO auction houses take. The column is still `server_config.tax_percent`
because released databases have it; renaming it would cost a migration and
change nothing a player sees.

### The Market Tax

A transaction tax on every **player-to-player** trade - a `/market buy` from a
listing, a `/market sell` into a bid, a listed drill - held by the government
exactly as the Fee Share is (`pay_market_seller`, the one place it is charged).
It comes out of what the seller receives; the buyer pays the price on the
listing or the bid whatever the rate.

- **Only between players.** Those are the trades the server facilitates rather
  than takes part in. A sale to the server or a purchase from it is untouched,
  so nothing here changes what mining and selling earn, or the job board's
  arithmetic (docs/market.md section 1).
- **No lock-in.** A trade is charged the rate in force when it happens, not the
  rate when the listing or bid was posted - the same as a fee is charged at the
  rate in force when the job is queued. The once-a-day limit applies to it like
  every other setting.
- **Rounding.** The tax is computed per leg in whole `PLAYER_PRICE_SCALE`
  units, rounded down (`market_tax_units`), so the seller's share and the tax
  add back up to exactly what the buyer paid.
- **It repays bonds and counts toward the debt cap** like the Fee Share,
  through the same `collect_revenue`.

### The Exchange Tax (1.5.1)

A tax on DragonCoin bought from or sold to the server (`/exchange`,
`utils/exchange.py`, docs/market.md section 2), held exactly as the Market Tax
is.

- **The one rate added on top.** Buying DragonCoin costs its price plus the
  tax; selling it pays its price less the tax. Neither of the other two rates
  ever changes what a player pays.
- **Counted in the server's currency** on both sides, rounded down to the cent
  through the same `rate_cut` the Market Tax uses, so the tax cannot be dodged by
  exchanging in small pieces.
- **Why a server has it.** DragonCoin moves currency between servers at a fixed
  rate (docs/market.md section 2), so this is the one say a server has over
  wealth arriving from or leaving for other servers.
- **No lock-in**, like the Market Tax: an exchange is charged the rate in force
  when it happens, read inside its transaction.
- **It repays bonds and counts toward the debt cap**, through `collect_revenue`.

Removing `/setup fee` discarded every server's custom fee. In the production
backup of 2026-08-30 (`/opt/dragonhoard/data/backup-2026-08-30-022248.db`, a
live figure not reproducible from this repo) that changed 7 of 24 servers,
including one that had switched the press off with a fee of 999.

## 3. Money flow - the invariant

**Currency leaves the government only as a burn or as a bond repayment** - or,
since 1.5.2, as a share's dividend or buyback, paid to its holder (docs/shares.md
section 5). Shareholders' slice of revenue is taken before the government sees
it, so it never enters the treasury at all.

- What is left of a fee after the Fee Share is handled exactly as a whole fee
  was before 1.4: burned, banked to the machine's level and counted toward
  mining slots.
- The Fee Share is **held**, not burned: in the repayment pool while the
  server owes active creditors, in the treasury otherwise. It levels no
  machine and counts toward nothing until the Mayor spends it. The same goes
  for the Market Tax, which mints and burns nothing when it is taken: the buyer's
  currency is split between the seller and the government. And for the Exchange
  Tax, which is paid on top of the price a purchase burns, or split off the
  price a sale mints.
- `take_from_treasury` is the only way money leaves the treasury, and it has two
  callers. `spend_treasury` is every project's: it burns what it takes, which
  counts toward mining slots. A share buyback pays its sellers instead, and
  counts toward none, since it buys the server nothing it keeps.
  `pay_bondholders` is the only way money leaves the repayment pool.
- `circulating_currency` adds the treasury and the pools back, for the reason it
  adds order and bet escrow back: the money has left players' balances, not the
  economy.

Why that keeps the supply where it was: a bond moves X from a player to the
treasury, the Mayor's project burns X, and later X of Fee Share that would
have been burned repays the player instead. The total burned is unchanged; it only
happens sooner. `tests/test_government.py: SupplyTests` runs that cycle and
checks it.

The Market Tax is not part of that argument, because none of it would have been
burned: without it, the seller would have kept it. So it is a new sink rather
than an earlier one - what the Mayor spends of it is currency that leaves the
economy where before it stayed in a player's balance, and what repays a bond
goes from one player to another.

**A bond's premium is a leak.** At the 5% cap a bond's premium is 5/105 -
4.76% - of what repays it, and that currency, which would have been burned,
goes to a player. That ceiling is what `MAX_BOND_RATE_PERCENT` exists to hold.

**Shares are a larger one** (1.5.2). Their slice of the Fee Share, at most 40%,
would have been burned and goes to players instead. Against it, the price they
paid for the shares went to the treasury for the Mayor to burn. For a share sold
at the price floor, while revenue holds steady, those two come level after 13
weeks (docs/shares.md section 4); from then on the server burns less than it
would have without it. `MAX_SHARES` is the
ceiling on it.

At 100% Fee Share, machines stop levelling from use entirely and level only as fast
as the Mayor funds them. That is a political choice the design leaves to the
server.

## 4. Bonds

- **Denominations:** 1, 2, 5, 10, 20, 50, 100, 200, 500, 1,000, 2,000, 5,000,
  10,000, 20,000, 50,000, 100,000, 200,000, 500,000 and 1,000,000 units of
  the server's currency (`BOND_DENOMINATIONS_CENTS`). The debt cap below is
  what decides which of them a server can sell: a 1,000,000 bond needs at
  least 1,000,000 of revenue over the last week, so the large ones only open
  up as a server grows. 1.4 shipped with 1, 5, 10 and 50, when in the
  2026-08-30 production backup no server's players held more than 77.46
  between them. 1.5.2 added 2,000 through 1,000,000.
- **The premium** is fixed at sale; a later rate change affects only later
  bonds. A running rate could grow a debt faster than low revenue repays it.
- **The cap:** a sale is refused if the debt still owed to active creditors
  plus the new bond (premium included) would exceed the revenue collected over the
  previous `DEBT_CAP_DAYS` (7) complete game days - "a server can repay
  everything within a week". Today is excluded: it is not over. A server with
  no revenue history cannot sell bonds at all, so a new government's first week is
  bond-free. Checked when the Mayor opens a sale, enforced at every purchase.
- **Sales** belong to a Mayor: `/mayor bonds <amount>` opens one (replacing any
  open sale), and it is cancelled when the Mayor changes. The debt belongs to
  the server and carries over.
- **Repayment:** while anything is owed to active creditors, *all* revenue goes to
  the repayment pool, and once an hour the pool is split pro-rata on each
  creditor's **remaining** balance - so every active creditor is repaid by the
  same final payout - in whole cents by `apportion()`, the same function that
  splits a bet's pot. The fraction of a cent it cannot split waits for the next
  payout. Once everybody active is repaid, the rest of the pool moves to the
  treasury and new revenue follows it.
- **Oldest bond first.** A creditor's share pays off their earliest bond before
  their next one gets anything, so somebody holding several sees them finish
  one at a time. Until it did, every bond was split pro-rata on its own, and a
  creditor's bonds all crept along together and finished only at the final
  payout. The split *between* creditors is unchanged.
- **Officeholders may buy bonds.** Repayment is pro-rata between creditors, so
  nobody is paid first; the premium leak is capped either way.
- **Leaving freezes, never voids.** A departed creditor's bonds are skipped by
  payouts and ignored by the cap until they return (`on_member_join`, or the
  hourly check for anybody who rejoined while the bot was down). Voiding would
  let an admin wipe the server's debt by kicking its creditors. A banned
  creditor stays frozen for good - admins keep that power, and it is accepted.

Why hourly: machine rates are hourly, so repayment moves at the pace players
already watch, and the loop visits only servers with something in the pool. A
lazy running-total design would avoid the loop, but freezing makes its
bookkeeping much harder.

## 5. The Mayor's projects

The four projects are all burns, and all four count toward mining slots. The
queue limits at the end of this section are a setting, and spend nothing.

### Machine funding

`/mayor fund` is `/donate infrastructure` paid from the treasury. It goes
through `bank_infrastructure_fee`, so it levels the machine and counts 1x
toward slots through the machine's own fee column.

### Infrastructure Enhancement

Each level doubles one machine's speed on top of what its own level gives it:
the rate a loop runs at is `effective_level x 2^enhancement` (`run_level`). The
first costs `ENHANCEMENT_PRICE_BASE` (1,000) and each after it five times the
last.

Machines really are shared - the furnace runs one server-wide queue in
`queued_at` order - so a big server's machines are its bottleneck, and this is
aimed at those servers. Against the level ladder it is cheap: doubling a
machine by levelling it means climbing from level L to 2L, which on
`upgrade_threshold` costs 150 more fees from level 2, 3,875 from level 3,
97,500 from level 4 and 2,440,625 from level 5. Against income it is not: in
the production backups of 2026-08-18 and 2026-08-30 (11.14 days apart; live
figures) the busiest server banked 85.3 of fees a week, so 1,000 is 11.7 weeks
of its entire fee flow at 100% Fee Share. That was judged right for a feature meant
to be a large, congested server's multi-week goal.

Until 1.5 enhancements raised speed only. Since 1.5 they multiply each
player's queue cap on that machine by the same `2^enhancement`, at the owner's
request (`effective_max_queue`). A Server Bonanza still doubles speed alone.

### Mining Slot Enhancement

Treasury money spent here counts `MINING_SLOT_ENHANCEMENT_MULTIPLIER` (5) times
over toward the mining slot ladder and levels no machine. The slot ladder's
base is five times the machine ladder's and they share their step, so at 5x a
slot rung costs exactly what the same machine rung does. docs/mining.txt
prices slots above machine levels on purpose; the multiplier was judged a fair
trade rather than a way around that, because this money buys the slot alone,
where the same money paid as fees would have levelled a machine as well.

### Server Bonanza

For `BONANZA_HOURS` (48), every drill in the server mines and every machine
runs at double speed. It cannot be bought while one is running, and it
multiplies with enhancements.

**Price: 2.5% of the server's 7-day GDP, never less than 2.50** (`bonanza_price`).
1.4 charged half the 7-day GDP and at least 50; 1.5 cut both to a twentieth
because no server could afford to invest in one at that price.

- *It is no longer a net sink.* Doubling everything for 48 of a week's 168
  hours adds at most 2/7 of a week's output (about 0.29 of the week's GDP). At
  1.4's share of 0.5 that extra output returned at most 57% of the price; at
  0.025 it can be worth up to about 11.4 times the price if sold.
- *Gaming it does not pay.* Idling to depress GDP costs a server that output
  one-for-one and saves only 2.5% as much on the price - true of any share
  below 1.
- *It scales with the server* above the minimum, which sets the price for every
  server whose 7-day GDP is under 100.
- *Gaps:* GDP counts mining, the furnace and the blast furnace only
  (`GDP_SOURCES`), so extra factory, press and scrapper output is unpriced, and
  gemstones are excluded.
- *History:* the production ledger ships in the same release, and a ledger
  younger than a week under-reads the 7-day window, so a Bonanza is not offered
  until the server has `BONANZA_HISTORY_DAYS` (7) of ledger history.

### Queue limits (1.5.2)

`/mayor queue` sets how many times its default a machine's per-player queue cap
is: x1, x2, x4, x8 or x16 (`QUEUE_MULTIPLIERS`). Until 1.5.2 it was
`/setup max_queue`, any number from 1 to 50 that an admin chose; the owner moved
it to the Mayor, as multiples of the default.

| Machine | Default (x1), per machine level | x16 |
| --- | --- | --- |
| Furnace | 25 | 400 |
| Blast furnace, in batches | 5 | 80 |
| Factory | 5 | 80 |
| Press | 1 | 16 |
| Scrapper | 5 | 80 |

What a player is held to is that times the machine's level times its
enhancements' `2^enhancement` (`effective_max_queue`). Like a fee, only the
multiplier is stored: the default is `MACHINE_DEFAULT_QUEUES`
(data/materials.py), so retuning one moves every server at once.

Each machine's multiplier may change **once per game day**, the rule the
Treasurer's settings have, and it costs nothing. It outlasts the Mayor who set
it. Lowering it touches no job already queued; it only refuses new ones.

Caps admins had set were moved to the nearest step, a cap exactly between two
going to the larger (`nearest_queue_multiplier`). There is no step below the
default, so a cap below it went up to x1.

## 6. Ruled out

- **A lottery seeded from the treasury.** It would be the one project that is
  not a burn - government revenue handed to one player - and was removed from this
  feature set. A `/lottery` command may come separately.
- **Voiding debts when a creditor leaves** - see Bonds.
