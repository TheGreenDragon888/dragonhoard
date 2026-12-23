"""
database/db.py

A small wrapper around Python's built-in `sqlite3` module.

Why this exists: discord.py runs on asyncio (everything is `async def`), but
Python's standard sqlite3 library is synchronous/blocking. Calling a blocking
function directly inside an async function would freeze the ENTIRE bot
(all servers, all users) while that one query runs. To avoid that, every
query here is pushed to a background thread via `asyncio.to_thread`, so the
bot keeps responding to other events while a query is in flight.

You won't need to touch this file often - cogs import `Database` and call
`fetchone`, `fetchall`, or `execute`.

Those three each run as a standalone statement that commits on its own, which
is fine for a single statement but NOT for an operation made of several.
Anything that reads a value, decides something from it, and then writes -
selling materials, paying a fee, swapping a container - has to run inside
`async with db.transaction()` instead. See Database.transaction for what goes
wrong otherwise.

CONNECTIONS ARE REUSED, NOT OPENED PER STATEMENT. Standalone statements borrow
one from a small pool (POOL_SIZE) and transactions share one long-lived
connection of their own. Until 1.4 every statement - and every transaction -
opened a fresh connection, ran two PRAGMAs on it and closed it again, each step
a separate thread hop. A single slash command paid for at least five of those
before running its own queries (the channel guard, ensure_server_row and the
three reads in utils/responses.py), and the harvest loop paid for one per
drill per tick. Opening a connection is the expensive part of a statement this
small, so on modest hardware that overhead WAS the database cost.

Two connections' worth of separation is kept on purpose: readers on the pool
carry on while a transaction holds the write lock, which is what WAL mode buys
and the reason it is enabled.

WRITES WAIT IN ONE QUEUE. A standalone `execute` waits for its turn on the same
asyncio lock a transaction holds, rather than in a thread on SQLite's busy
timeout - see Database._standalone_write for the incident that changed it. So a
standalone write from inside a `transaction()` block can never run; it raises
instead. Use the Transaction the block yielded.
"""
import asyncio
import math
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import config

# How long a statement waits for another writer to finish before giving up.
# Generous because the alternative - an OperationalError surfacing mid-command
# - is far worse than a slow command, and because a transaction now holds the
# write lock for the length of a whole operation rather than one statement.
BUSY_TIMEOUT_SECONDS = 30.0

# How many idle standalone connections the pool keeps open. asyncio.to_thread
# runs statements on the default executor, so this is the number that can be
# in flight at once without opening a new connection; a burst beyond it still
# works, the extra connection is simply closed on release rather than kept.
POOL_SIZE = 4


class InsufficientQuantity(Exception):
    """Raised when a deduction would take an inventory below zero. Raised
    rather than clamped so it aborts (and rolls back) the operation that asked
    for it, instead of quietly destroying the difference."""


class _Executor:
    """The query surface shared by Database and Transaction, so the helpers in
    utils/db_helpers.py work identically whether they're handed a Database (each
    statement standing alone) or a Transaction (all of them committing
    together)."""

    async def execute(self, query: str, params: tuple = ()) -> int:
        raise NotImplementedError

    async def execute_changes(self, query: str, params: tuple = ()) -> int:
        raise NotImplementedError

    async def fetchone(self, query: str, params: tuple = ()):
        raise NotImplementedError

    async def fetchall(self, query: str, params: tuple = ()):
        raise NotImplementedError


class Transaction(_Executor):
    """One operation's worth of queries against a single connection inside a
    single transaction. Created by Database.transaction(); not instantiated
    directly."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def _execute_sync(self, query: str, params: tuple):
        return self._conn.execute(query, params)

    async def execute(self, query: str, params: tuple = ()) -> int:
        cur = await asyncio.to_thread(self._execute_sync, query, params)
        return cur.lastrowid

    async def execute_changes(self, query: str, params: tuple = ()) -> int:
        """Runs a statement and reports how many rows it actually changed -
        the difference between "the guarded UPDATE applied" and "its WHERE
        clause matched nothing"."""
        cur = await asyncio.to_thread(self._execute_sync, query, params)
        return cur.rowcount

    async def fetchone(self, query: str, params: tuple = ()):
        cur = await asyncio.to_thread(self._execute_sync, query, params)
        return cur.fetchone()

    async def fetchall(self, query: str, params: tuple = ()):
        cur = await asyncio.to_thread(self._execute_sync, query, params)
        return cur.fetchall()


class Database(_Executor):
    def __init__(self, path: str):
        self.path = path
        # Make sure the parent folder (e.g. "data/") exists before sqlite3
        # tries to create the .db file inside it.
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        # Serialises every write in the bot - each transaction, and each
        # standalone execute/execute_changes. SQLite allows only one writer at
        # a time anyway, so queueing them here means waiting on an asyncio lock
        # instead of on SQLITE_BUSY, and it's what makes a transaction's reads
        # and writes safe to interleave with the rest of the bot: another
        # command can't slip a write in partway through.
        #
        # Standalone writes queue here too since the 2026-11-22 incident (see
        # _standalone_write). Waiting on SQLITE_BUSY happens inside an
        # executor thread, and enough writers doing it at once left the
        # transaction they were waiting for no thread to finish on.
        self._write_lock = asyncio.Lock()
        # The task currently inside transaction(), so a standalone write from
        # that same task - which would wait forever on the lock it holds - can
        # fail at once instead.
        self._write_owner: asyncio.Task | None = None
        # Idle standalone connections, and the lock that guards the list: the
        # sync functions below run on executor threads, so this cannot be an
        # asyncio primitive.
        self._pool: list[sqlite3.Connection] = []
        self._pool_lock = threading.Lock()
        # The one connection every transaction runs on, opened on first use.
        # _write_lock serialises transactions, so it is never shared.
        self._tx_conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        # check_same_thread=False because every connection here outlives a
        # single asyncio.to_thread call, and the thread pool hands successive
        # statements to different workers. Safe here: a pooled connection is
        # held by one thread from _acquire to _release, and _write_lock stops
        # two transactions from sharing the transaction connection.
        conn = sqlite3.connect(
            self.path, timeout=BUSY_TIMEOUT_SECONDS, check_same_thread=False
        )
        # row_factory makes query results behave like dicts (row["column"])
        # instead of plain tuples (row[0], row[1]...) - much easier to read.
        conn.row_factory = sqlite3.Row
        # Enforces foreign key constraints (off by default in SQLite). Per
        # connection, so it has to be here rather than applied once.
        conn.execute("PRAGMA foreign_keys = ON")
        # WAL lets readers carry on while a write is in flight. Under the
        # default journal mode a writer blocks every reader, and with four
        # background loops plus user commands all querying constantly, that
        # contention is the likeliest way a statement fails partway through an
        # operation. The setting is a property of the database file, so it
        # persists once set; re-applying it is harmless, and since connections
        # are now pooled this runs a handful of times per process rather than
        # once per statement.
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _acquire(self) -> sqlite3.Connection:
        """A connection for one standalone statement: an idle one from the
        pool, or a fresh one if the pool is empty. Runs on an executor thread."""
        with self._pool_lock:
            if self._pool:
                return self._pool.pop()
        return self._connect()

    def _release(self, conn: sqlite3.Connection) -> None:
        """Hands a connection back once its statement is done. Kept if the pool
        has room, closed otherwise."""
        with self._pool_lock:
            if len(self._pool) < POOL_SIZE:
                self._pool.append(conn)
                return
        conn.close()

    def close(self) -> None:
        """Closes every connection this Database holds. Nothing in the bot
        needs to call it - the process exits with the connections - but a test
        that wants a clean handle count can."""
        with self._pool_lock:
            pooled, self._pool = self._pool, []
        for conn in pooled:
            conn.close()
        if self._tx_conn is not None:
            self._tx_conn.close()
            self._tx_conn = None

    @asynccontextmanager
    async def transaction(self):
        """Runs everything in the block against one connection, committing at
        the end and rolling back if anything raises.

        Use this whenever an operation reads something and then writes based on
        what it read. Two problems come from not doing so, and only this fixes
        both:

        Torn writes - `execute` commits each statement separately, so an
        exception partway through leaves the earlier ones applied. Selling
        materials would take the items and never pay for them.

        Read-then-write races - discord.py runs each command as its own task,
        so two invocations can interleave at any `await`. Both read "you have
        10", both pass validation, and both deduct: the player is paid twice
        for one stack. Wrapping only the writes would not help, because the
        read that authorised them happened outside. The reads have to be in
        here too.

        Do NOT do network work inside the block - awaiting Discord (say,
        human_member_count chunking a guild) while holding the write lock
        stalls every other command. Gather that first, then open the
        transaction.
        """
        async with self._write_lock:
            self._write_owner = asyncio.current_task()
            try:
                if self._tx_conn is None:
                    self._tx_conn = await asyncio.to_thread(self._connect)
                conn = self._tx_conn
                try:
                    # IMMEDIATE takes the write lock up front rather than on
                    # the first write, so a transaction that reads and later
                    # writes can't have another writer commit underneath it in
                    # between.
                    await asyncio.to_thread(conn.execute, "BEGIN IMMEDIATE")
                    yield Transaction(conn)
                    await asyncio.to_thread(conn.commit)
                except BaseException:
                    # The connection is kept after a rollback - it is clean
                    # again. Only a rollback that itself fails means the
                    # connection can't be trusted, and then the next
                    # transaction opens a new one.
                    try:
                        await asyncio.to_thread(conn.rollback)
                    except sqlite3.Error:
                        conn.close()
                        self._tx_conn = None
                    raise
            finally:
                self._write_owner = None

    # The drills table as schema.sql declares it, for the rebuild below.
    # SQLite can add a nullable column in place but cannot relax a NOT NULL,
    # so turning guild_id nullable means building a new table and swapping it.
    # Keep this in sync with schema.sql - it's the same DDL minus IF NOT EXISTS.
    # utils/db_helpers.py: MACHINES, which can't be imported from here - that
    # module imports this one. Used only to spell out the per-machine columns
    # the migrations below add and drop.
    _MACHINES = ("furnace", "blast_furnace", "factory", "press", "scrapper")

    _DRILLS_REBUILD_DDL = """
        CREATE TABLE drills_new (
            drill_id         INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id         INTEGER,
            owner_id         INTEGER NOT NULL,
            drill_type       TEXT NOT NULL,
            level            INTEGER NOT NULL DEFAULT 1,
            container_type   TEXT,
            stored_amount    INTEGER NOT NULL DEFAULT 0,
            harvest_progress REAL NOT NULL DEFAULT 0.0,
            is_full          INTEGER NOT NULL DEFAULT 0,
            mined_until      TEXT,
            locked_job_id    INTEGER,
            listed_id        INTEGER,
            placed_at        TEXT,
            CHECK (level >= 1),
            CHECK (guild_id IS NOT NULL OR (stored_amount = 0 AND is_full = 0))
        )
    """

    # production_jobs as schema.sql declares it, for the rebuild below. SQLite
    # cannot widen a CHECK constraint in place, so admitting another job type
    # means building a new table and swapping it. Keep in sync with schema.sql -
    # a fresh database gets that CHECK and a migrated one gets this, so the two
    # have to name exactly the same job types.
    _PRODUCTION_JOBS_REBUILD_DDL = """
        CREATE TABLE production_jobs_new (
            job_id          INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id        INTEGER NOT NULL,
            user_id         INTEGER NOT NULL,
            job_type        TEXT NOT NULL CHECK (job_type IN ('furnace', 'blast_furnace', 'factory', 'press', 'scrapper')),
            target_id       TEXT NOT NULL,
            quantity        INTEGER NOT NULL,
            queued_at       TEXT NOT NULL DEFAULT (datetime('now')),
            status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'in_progress', 'complete')),
            target_drill_id INTEGER
        )
    """

    def _init_schema_sync(self):
        schema_path = Path(__file__).parent / "schema.sql"
        conn = self._connect()
        try:
            self._apply_schema_and_migrations(conn, schema_path)
        finally:
            conn.close()

    def _apply_schema_and_migrations(self, conn: sqlite3.Connection, schema_path: Path):
        """The body of init_schema, split out so _init_schema_sync can close
        the connection in a finally - a `with conn:` block commits or rolls
        back but does not close, and this used to be one leaked connection
        per boot."""
        with conn:
            conn.executescript(schema_path.read_text())

            # Migrations for databases created before a schema change go here,
            # guarded so they only run once. Keep each until every deployed
            # database has been started on the new code at least once.
            #
            # Structural changes are gated on introspecting the live table;
            # pure data changes are gated on user_version. The distinction
            # matters because a brand-new database has user_version 0 AND the
            # current table shape, so a version-only gate would try to rebuild
            # a table that is already correct.
            #
            # sqlite3's legacy isolation mode opens a transaction before DML
            # but NOT before DDL, so a table rebuild left to the defaults would
            # commit its CREATE and then strand a half-built drills_new if a
            # later statement threw. Switching to autocommit makes the explicit
            # BEGIN/COMMIT below mean exactly what they say.
            conn.isolation_level = None
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            drill_columns = {row[1] for row in conn.execute("PRAGMA table_info(drills)")}
            job_columns = {row[1] for row in conn.execute("PRAGMA table_info(production_jobs)")}
            notification_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(notifications)")
            }
            # Read before anything below touches server_config, for the two
            # fee-default migrations: 1.4 dropped the per-server fee columns
            # they update, so on a database created since then there is
            # nothing for them to do but record that they have run.
            initial_config_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(server_config)")
            }

            if "last_harvest_at" in drill_columns:
                # Was never read or written anywhere - harvesting is driven
                # entirely by the tick loop, not per-drill timestamps.
                conn.execute("ALTER TABLE drills DROP COLUMN last_harvest_at")

            # 1.4's player market escrows a listed drill in drills.listed_id.
            # Nullable, so SQLite adds it in place and no rebuild is needed -
            # unlike the guild_id relaxation below, which is why that one gets
            # _DRILLS_REBUILD_DDL and this gets one line.
            #
            # Introspection-gated, not user_version: adding a column IS visible
            # in the schema, and a brand-new database already has it from
            # schema.sql. Every existing drill gets NULL, which is exactly
            # right - none of them is listed, because nothing could list one
            # before this shipped. Nothing to backfill.
            #
            # market_listings and market_orders need no migration at all: they
            # are new tables, and schema.sql's CREATE TABLE IF NOT EXISTS runs
            # on every start. user_version is not bumped for them.
            if "listed_id" not in drill_columns:
                conn.execute("ALTER TABLE drills ADD COLUMN listed_id INTEGER")

            # drills.mined_until (schema.sql says what it is). Nullable, added
            # in place, introspection-gated for the reasons listed_id above is.
            # Every existing drill gets NULL, which its next harvest tick reads
            # as a whole tick - exactly what every tick credited before this
            # column existed - and then overwrites. Nothing to backfill.
            # Deliberately not named last_harvest_at: that name is DROPPED at
            # the top of this block, from a column that was never used.
            if "mined_until" not in drill_columns:
                conn.execute("ALTER TABLE drills ADD COLUMN mined_until TEXT")

            # 1.4.1: listings and orders expire (utils/market_book.py:
            # MARKET_ENTRY_LIFETIME_DAYS). Introspection-gated, since a new
            # column IS visible in the schema. SQLite can only add a NOT NULL
            # column with a constant default, so older databases get '' - but
            # every insert sets the column, and the backfill below gives every
            # existing entry a real value. Entries already on the books get
            # their seven days from now, the moment the update runs, rather
            # than from when they were placed, so none of them disappears on
            # the day the update ships.
            for table in ("market_listings", "market_orders"):
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if "expires_at" not in columns:
                    from utils.market_book import ENTRY_LIFETIME_MODIFIER

                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN expires_at TEXT NOT NULL DEFAULT ''"
                    )
                    conn.execute(
                        f"UPDATE {table} SET expires_at = datetime('now', ?)",
                        (ENTRY_LIFETIME_MODIFIER,),
                    )
            # Here rather than in schema.sql, which runs before the column
            # above exists on an older database.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_expiry ON market_listings (expires_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_orders_expiry ON market_orders (expires_at)"
            )

            # 1.4 lets a notice carry an action its reader can take, which is
            # how a new prediction bet gets its two buttons onto the next reply
            # each player sees (utils/responses.py). Nullable and
            # introspection-gated for exactly the reasons listed_id above is,
            # and with the same empty backfill: every notice that already
            # exists is text and nothing else, because nothing could attach an
            # action to one before this shipped.
            #
            # prediction_bets and prediction_wagers need no migration at all -
            # new tables, created by schema.sql's CREATE TABLE IF NOT EXISTS on
            # every start, exactly as the two market tables are.
            if "action_key" not in notification_columns:
                conn.execute("ALTER TABLE notifications ADD COLUMN action_key TEXT")

            # Fee defaults changed from 0.0 to the config.DEFAULT_*_FEE values.
            # Bump servers still sitting on the old default; guarded by
            # user_version so a fee a manager later sets back to 0 stays 0.
            if version < 1:
                conn.execute("BEGIN")
                try:
                    if "furnace_fee" in initial_config_columns:
                        conn.execute(
                            "UPDATE server_config SET furnace_fee = ? WHERE furnace_fee = 0.0",
                            (config.DEFAULT_FURNACE_FEE,),
                        )
                        conn.execute(
                            "UPDATE server_config SET factory_fee = ? WHERE factory_fee = 0.0",
                            (config.DEFAULT_FACTORY_FEE,),
                        )
                    conn.execute("PRAGMA user_version = 1")
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

            # Drills became individually tracked instances that keep their
            # level and container while unplaced, so guild_id has to allow
            # NULL ("in inventory") and four new columns have to exist.
            if "level" not in drill_columns:
                conn.execute("BEGIN")
                try:
                    # Left behind only by a previous attempt that was interrupted.
                    conn.execute("DROP TABLE IF EXISTS drills_new")
                    conn.execute(self._DRILLS_REBUILD_DDL)
                    # Carrying drill_id across explicitly keeps every placed
                    # drill's identity and reseeds sqlite_sequence to the old
                    # high-water mark, so new drills still get fresh ids rather
                    # than reusing a retired one.
                    conn.execute(
                        """
                        INSERT INTO drills_new
                            (drill_id, guild_id, owner_id, drill_type, stored_amount, is_full)
                        SELECT drill_id, guild_id, owner_id, drill_type, stored_amount, is_full
                        FROM drills
                        """
                    )
                    conn.execute("DROP TABLE drills")
                    conn.execute("ALTER TABLE drills_new RENAME TO drills")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_drills_owner ON drills(owner_id)")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_drills_guild ON drills(guild_id)")
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

            # Drill level-up jobs point at the drill they're upgrading. Adding
            # a nullable column is legal in place - deliberately NOT a rebuild,
            # since this table holds every in-flight queue entry.
            if "target_drill_id" not in job_columns:
                conn.execute("ALTER TABLE production_jobs ADD COLUMN target_drill_id INTEGER")

            if version < 2:
                self._migrate_drill_stacks_to_instances(conn)

            # drills.placed_at (1.4), what voting eligibility was measured
            # against until 1.5 removed that rule (see schema.sql on the
            # column; nothing reads it now). Read after the rebuild above rather
            # than off the drill_columns taken at the top, because that rebuild
            # writes a new table that already has it.
            #
            # Deliberately NOT backfilled. A drill already placed when this ran
            # kept NULL, which the old rule read as "placed before the update"
            # and so as placed long enough - backfilling the migration time
            # would have left every existing player a week short of the first
            # election.
            if "placed_at" not in {row[1] for row in conn.execute("PRAGMA table_info(drills)")}:
                conn.execute("ALTER TABLE drills ADD COLUMN placed_at TEXT")

            # Per-server settings added to server_config after it first
            # shipped - the hydraulic press, then the scrapper and the
            # designated bot channel. All plain columns with defaults (or
            # nullable), which SQLite can add in place, so each is gated on
            # simply not being there yet.
            config_columns = {row[1] for row in conn.execute("PRAGMA table_info(server_config)")}
            added_config_columns = (
                ("press_level", "INTEGER NOT NULL DEFAULT 1"),
                # The blast furnace, added in 1.3. Its fee is quoted per BATCH
                # of data.materials.BLAST_FURNACE_BATCH_SIZE items, which is
                # why its default dwarfs the furnace's - see config.py.
                ("blast_furnace_level", "INTEGER NOT NULL DEFAULT 1"),
                ("blast_furnace_fees_collected", "REAL NOT NULL DEFAULT 0.0"),
                ("press_fees_collected", "REAL NOT NULL DEFAULT 0.0"),
                ("press_progress", "REAL NOT NULL DEFAULT 0.0"),
                ("scrapper_level", "INTEGER NOT NULL DEFAULT 1"),
                ("scrapper_fees_collected", "REAL NOT NULL DEFAULT 0.0"),
                # Mining slots, added in 1.3. Deliberately NOT a level column:
                # the cap is summed on read from the columns already here
                # (utils/db_helpers.py: slot_progress), which is what makes an
                # existing server's slots reflect fees it paid long before this
                # shipped. All this
                # stores is how much of that has been announced (see
                # utils/db_helpers.py: announce_mining_slot_unlocks), so 1 - the
                # level every server starts at - is the right value for a row
                # that predates the feature: whatever it has already unlocked is
                # announced the next time it pays a fee.
                ("mining_slots_announced", "INTEGER NOT NULL DEFAULT 1"),
                # Nullable with no default: NULL means "answer in every
                # channel", which is what every existing server was doing
                # before this column existed and should keep doing.
                ("bot_channel_id", "INTEGER"),
                # Defaults to 0, so a server that predates the prompt gets it
                # the next time the bot joins - not retroactively on startup,
                # which would post into servers that have been running happily
                # for months.
                ("setup_prompt_sent", "INTEGER NOT NULL DEFAULT 0"),
            )
            for column, definition in added_config_columns:
                if column not in config_columns:
                    conn.execute(f"ALTER TABLE server_config ADD COLUMN {column} {definition}")

            # The server government (1.4, docs/government.md). Every column is
            # a plain add with a default or nullable, so each is gated on
            # simply not being there yet, like the list above - and every
            # default is the ungoverned server: fees at x1, no tax, no bond
            # premium, nobody in office, nothing in the treasury.
            government_columns = []
            for machine in self._MACHINES:
                government_columns += [
                    (f"{machine}_fee_multiplier", "REAL NOT NULL DEFAULT 1.0"),
                    (f"{machine}_fee_changed", "TEXT"),
                    (f"{machine}_enhancement_level", "INTEGER NOT NULL DEFAULT 0"),
                    (f"{machine}_queue_multiplier", "INTEGER NOT NULL DEFAULT 1"),
                    (f"{machine}_queue_changed", "TEXT"),
                ]
            government_columns += [
                ("tax_percent", "INTEGER NOT NULL DEFAULT 0"),
                ("tax_changed", "TEXT"),
                ("bond_rate_percent", "INTEGER NOT NULL DEFAULT 0"),
                ("bond_rate_changed", "TEXT"),
                ("market_tax_percent", "REAL NOT NULL DEFAULT 0.0"),
                ("market_tax_changed", "TEXT"),
                # The Exchange Tax (1.5.1, utils/exchange.py). 0% is the
                # ungoverned server, as for both rates above.
                ("exchange_tax_percent", "REAL NOT NULL DEFAULT 0.0"),
                ("exchange_tax_changed", "TEXT"),
                # Server shares (1.5.2, utils/shares.py). No ceiling, no sale and
                # nothing set aside: a server with no shares, as every server
                # is until its Treasurer allows some.
                ("share_ceiling", "INTEGER NOT NULL DEFAULT 0"),
                ("share_ceiling_changed", "TEXT"),
                ("share_sale_quantity", "INTEGER NOT NULL DEFAULT 0"),
                ("share_sale_price_cents", "INTEGER NOT NULL DEFAULT 0"),
                ("dividend_pool", "REAL NOT NULL DEFAULT 0.0"),
                ("treasury", "REAL NOT NULL DEFAULT 0.0"),
                ("repayment_pool", "REAL NOT NULL DEFAULT 0.0"),
                ("mayor_id", "INTEGER"),
                ("treasurer_id", "INTEGER"),
                ("bond_sale_cents", "INTEGER NOT NULL DEFAULT 0"),
                ("mining_slot_credit", "REAL NOT NULL DEFAULT 0.0"),
                ("bonanza_until", "TEXT"),
                ("election_counted", "TEXT"),
                ("election_announced", "TEXT"),
            ]
            # The Market Tax was the Market VAT for its first days on beta, under
            # market_vat_* columns. Renamed in place, so a beta database keeps
            # its rates rather than gaining a second, empty set beside them.
            # No released database ever had these columns.
            bond_columns = {row[1] for row in conn.execute("PRAGMA table_info(government_bonds)")}
            for table, columns, old, new in (
                ("server_config", config_columns, "market_vat_percent", "market_tax_percent"),
                ("server_config", config_columns, "market_vat_changed", "market_tax_changed"),
                ("government_bonds", bond_columns, "market_vat_percent_at_sale", "market_tax_percent_at_sale"),
            ):
                if old in columns:
                    conn.execute(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}")
                    columns.discard(old)
                    columns.add(new)

            # Adds the queue multipliers of a database that has caps to turn into
            # them, so it runs before the plain adds below.
            self._migrate_max_queues_to_multipliers(conn, config_columns)
            for column, definition in government_columns:
                if column not in config_columns:
                    conn.execute(f"ALTER TABLE server_config ADD COLUMN {column} {definition}")

            # The rate each bond was sold under, read by the Market Tax's floor
            # until that floor was removed after 1.4.2. A plain add with a
            # default, introspection-gated like the columns above. Every bond
            # already sold gets 0, which is right: there was no Market Tax when
            # it was sold, so it was lent against none.
            if "market_tax_percent_at_sale" not in bond_columns:
                conn.execute(
                    "ALTER TABLE government_bonds "
                    "ADD COLUMN market_tax_percent_at_sale REAL NOT NULL DEFAULT 0.0"
                )

            # Repaid bonds share one notice per holder per server until they
            # next look (utils/government.py: announce_repaid_bonds), which
            # needs to know which bonds a notice is about and which server it
            # belongs to. Both nullable, added in place, introspection-gated for
            # the reasons listed_id is. NULL is right for every existing row:
            # a bond repaid before this shipped was announced on its own, under
            # its own bond_repaid:<id> key, and a notice raised before it is
            # shown in any server, as every notice was until now.
            if "repaid_notice_key" not in bond_columns:
                conn.execute("ALTER TABLE government_bonds ADD COLUMN repaid_notice_key TEXT")

            # The shareholders' slice of each day's revenue (1.5.2). A plain add
            # with a default, introspection-gated. 0 is right for every day
            # already recorded: no server had shares before this shipped.
            revenue_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(government_tax_daily)")
            }
            if "dividends" not in revenue_columns:
                conn.execute(
                    "ALTER TABLE government_tax_daily ADD COLUMN dividends REAL NOT NULL DEFAULT 0.0"
                )
            self._migrate_shares_to_currency(conn)
            personal_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(user_notifications)")
            }
            if "guild_id" not in personal_columns:
                conn.execute("ALTER TABLE user_notifications ADD COLUMN guild_id INTEGER")

            # The per-server fee columns, which 1.4 replaced with a multiplier
            # on the config.py default. Dropped rather than left unread: the
            # decision was that every server's custom fee is discarded and
            # starts again at the default x1 (docs/government.md, Q11), and a
            # column nothing reads would only invite somebody to read it.
            # Gated on introspection because dropping a column IS visible in
            # the schema.
            for machine in self._MACHINES:
                if f"{machine}_fee" in config_columns:
                    conn.execute(f"ALTER TABLE server_config DROP COLUMN {machine}_fee")

            # Tracks whether the bot is still in a server, so a removal can hide
            # that server's currency without deleting anyone's balance. Also an
            # in-place add: the DEFAULT backfills every existing row as present,
            # which is right - the reconciliation pass in cogs/mining.py corrects
            # any that aren't the first time the bot is ready.
            if "bot_present" not in config_columns:
                conn.execute(
                    "ALTER TABLE server_config ADD COLUMN bot_present INTEGER NOT NULL DEFAULT 1"
                )

            # DragonCoin moved from users.dragoncoin (REAL, never written by
            # anything before 1.5.1) to users.dragoncoin_cents (INTEGER) when
            # the exchange made it spendable - see the column's comment in
            # schema.sql for why it is cents. Whatever the old column held is
            # carried across rounded to the cent, then the old column is
            # dropped, for the reason the per-server fee columns above were: a
            # column nothing reads would only invite somebody to read it.
            # Gated on introspection, since both steps are visible in the
            # schema. The copy is not additive, so a run interrupted between it
            # and the drop is safe to repeat; one transaction makes that moot.
            user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
            if "dragoncoin_cents" not in user_columns:
                conn.execute(
                    "ALTER TABLE users ADD COLUMN dragoncoin_cents INTEGER NOT NULL DEFAULT 0"
                )
            if "dragoncoin" in user_columns:
                conn.execute("BEGIN")
                try:
                    conn.execute(
                        "UPDATE users SET dragoncoin_cents = CAST(ROUND(dragoncoin * 100) AS INTEGER)"
                    )
                    conn.execute("ALTER TABLE users DROP COLUMN dragoncoin")
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

            # Every machine shares production_jobs, but its job_type CHECK
            # constraint names them explicitly and SQLite can only widen a CHECK
            # by rebuilding the table. This is the table holding every in-flight
            # queue entry, so the rebuild copies each job_id across explicitly
            # and runs inside one transaction.
            #
            # Gating on the NEWEST job type SUBSUMES every older gate rather
            # than stacking beside it: a database predating the press also
            # predates the scrapper and the blast furnace, so it fails this
            # check too, and the one rebuild writes the DDL naming all five
            # types. That is why this gate has moved from 'press' to 'scrapper'
            # to 'blast_furnace' instead of accumulating - two gates against the
            # same rebuild would just make the second one dead code.
            if not self._job_type_allows(conn, "blast_furnace"):
                conn.execute("BEGIN")
                try:
                    conn.execute("DROP TABLE IF EXISTS production_jobs_new")
                    conn.execute(self._PRODUCTION_JOBS_REBUILD_DDL)
                    conn.execute(
                        """
                        INSERT INTO production_jobs_new
                            (job_id, guild_id, user_id, job_type, target_id, quantity,
                             queued_at, status, target_drill_id)
                        SELECT job_id, guild_id, user_id, job_type, target_id, quantity,
                               queued_at, status, target_drill_id
                        FROM production_jobs
                        """
                    )
                    conn.execute("DROP TABLE production_jobs")
                    conn.execute("ALTER TABLE production_jobs_new RENAME TO production_jobs")
                    # Dropped with the old table, so it has to come back here
                    # rather than wait for the next boot's executescript.
                    # Same DDL as schema.sql, which explains the index.
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_production_jobs_live "
                        "ON production_jobs (job_type, guild_id) WHERE status != 'complete'"
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

            # The press fee default went from 1.00 to 5.00 shortly after the
            # press shipped. Bump servers still sitting on the old default;
            # guarded by user_version so a fee a manager later sets back to
            # 1.00 deliberately stays there.
            if version < 3:
                conn.execute("BEGIN")
                try:
                    if "press_fee" in initial_config_columns:
                        conn.execute(
                            "UPDATE server_config SET press_fee = ? WHERE press_fee = 1.0",
                            (config.DEFAULT_PRESS_FEE,),
                        )
                    conn.execute("PRAGMA user_version = 3")
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

            # 1.2 gave drills and pools a composition: what used to be a bare
            # count of "raw materials" is now a per-material breakdown, decided
            # when an item is mined rather than when it is collected. Both
            # backfills have to CHANGE existing rows and can't tell from the
            # schema alone whether they already ran - the tables they fill are
            # created empty by CREATE TABLE IF NOT EXISTS either way - so this
            # is gated on user_version rather than on introspection.
            if version < 4:
                self._migrate_pools_and_drills_to_materials(conn)

            # The daily top-up and its cap were removed outright: the pool is
            # now a bag of MINING_POOL_BAG_SIZE items that refills when it runs
            # out, so every server needs a real bag rather than the few thousand
            # items its allowance had accrued. Pure data, and the schema can't
            # tell whether it has run, so it is gated on user_version.
            if version < 5:
                self._migrate_pool_to_bag(conn)

            # 1.4.1 took the job board's materials off the player books
            # (data/materials.py: SERVER_ONLY_MATERIALS). Entries already on the
            # books for them have to be handed back, and the schema can't tell
            # whether that has happened, so it is gated on user_version.
            if version < 6:
                self._migrate_return_server_only_entries(conn)

            # Fee Share moved from any whole percent onto the steps the Market
            # Tax uses (utils/government.py: RATE_PERCENTS). A rate between two
            # steps is a value, not a shape, so the schema can't tell whether
            # this has run: gated on user_version.
            if version < 7:
                self._migrate_fee_share_to_steps(conn)

            # The ledger stopped valuing gemstones a machine consumes
            # (utils/production_ledger.py: inputs_value), and the rows already
            # written still carry them. A value, not a shape, so the schema
            # can't tell whether this has run: gated on user_version.
            if version < 8:
                self._migrate_ledger_gem_inputs(conn)

            # 1.5 lengthened MARKET_ENTRY_LIFETIME_DAYS, and expires_at is
            # stored per row, so entries already on the books still carry the
            # old lifetime. A value, not a shape: gated on user_version.
            if version < 9:
                self._migrate_extend_market_entries(conn)

            # 1.5 quadrupled every container, so a placed drill that stopped
            # full at the old capacity has room again - but is_full is stored,
            # and the harvest loop never selects a full drill. A value, not a
            # shape: gated on user_version.
            if version < 10:
                self._migrate_restart_drills_with_room(conn)

            # server_mining_pool.carry banked the fraction of a gemstone a pool
            # had accrued from the daily top-up. The bag replaced that outright
            # - the gems are simply in it - so nothing has read or written this
            # since 1.2, and a column no code touches is one somebody later has
            # to work out the meaning of. Gated on introspection rather than
            # user_version because dropping a column IS visible in the schema.
            pool_columns = {row[1] for row in conn.execute("PRAGMA table_info(server_mining_pool)")}
            if "carry" in pool_columns:
                conn.execute("ALTER TABLE server_mining_pool DROP COLUMN carry")

            # The job board's bonus is paid per completion rather than once
            # per player per day (1.3), so the boolean claimed_at answered the
            # wrong question and a count replaced it. Adding a NOT NULL column
            # with a DEFAULT is legal in place - deliberately not a rebuild,
            # since this table holds today's in-progress tasks.
            #
            # The backfill in the same branch is what makes an old row mean
            # what it says: everyone who had claimed under the old rule had
            # been paid exactly once, and leaving them at the column DEFAULT of
            # 0 would hand every one of them a second payout for progress they
            # had already been paid for. Safe to run unguarded because the
            # column not existing is itself the proof this hasn't run.
            progress_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(daily_job_progress)")
            }
            if "claims_paid" not in progress_columns:
                conn.execute(
                    "ALTER TABLE daily_job_progress "
                    "ADD COLUMN claims_paid INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    "UPDATE daily_job_progress SET claims_paid = 1 "
                    "WHERE claimed_at IS NOT NULL"
                )

            # user_version is untouched by 1.3 for the same reason it was by
            # 1.1: everything the blast furnace adds is structural and gated on
            # introspection above - four server_config columns and a widened
            # job_type CHECK, both of which the schema itself reveals. The job
            # board's claims_paid is the same story: the column's absence is
            # what says the migration hasn't run.
            #
            # Personal notifications add nothing here either. user_notifications
            # is a NEW table, which CREATE TABLE IF NOT EXISTS handles on its
            # own, and it starts empty on purpose: the rows in it are the record
            # of who has been told what, so an existing player who already owns
            # a ruby has simply not been told yet and gets the notice on their
            # next one. There is nothing to backfill and no way to work out
            # retroactively who would have wanted it.
            #
            # The production ledger (1.4) adds nothing here either, for the
            # strongest version of the same reason: production_ledger is a NEW
            # table that CREATE TABLE IF NOT EXISTS handles on its own, and
            # there is nothing to migrate because there is nothing to migrate
            # FROM. Goods produced were never recorded anywhere - not in
            # server_config, not in production_jobs, which zeroes a job's
            # quantity as it completes - so no amount of querying an old
            # database recovers a single historical row. It starts empty on
            # every deployment, which is why the Ops dashboard quotes a
            # "tracked since" date instead of implying a lifetime total
            # (docs/market.md section 4).
            #
            # Mining slots add nothing here either, and notably no data
            # migration: a server's slot cap is summed on read from fee columns
            # that already hold every figure it needs, so there is no stored
            # level to backfill and an old database is correct the moment new
            # code opens it. mining_slots_announced is the one column, and its
            # DEFAULT is already the right answer for every existing row.
            #
            # user_version deliberately stays at 3 through 1.1. Everything that
            # release added is structural and gated on introspection above: the
            # scrapper's columns, bot_channel_id, the widened job_type CHECK,
            # and two new tables that CREATE TABLE IF NOT EXISTS handles on its
            # own. The max-queue change is a read-time reinterpretation of a
            # column that already existed (see effective_max_queue), not a
            # rewrite of stored data. Bump this only for a migration that has to
            # CHANGE existing rows and can't tell from the schema alone whether
            # it already ran.

    @staticmethod
    def _job_type_allows(conn: sqlite3.Connection, job_type: str) -> bool:
        """Whether production_jobs' job_type CHECK already permits `job_type`.
        Read off the stored CREATE statement rather than attempted by trial
        insert, so this never leaves a stray row behind."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'production_jobs'"
        ).fetchone()
        return bool(row) and f"'{job_type}'" in row[0]

    @staticmethod
    def _migrate_drill_stacks_to_instances(conn: sqlite3.Connection):
        """Turns the drill counts that used to live in user_materials into one
        drills row each, since a drill now carries a level and a container and
        can no longer be a fungible stack."""
        # Imported here rather than at module scope to keep this file's
        # dependency on game data confined to the migration that needs it.
        from data.materials import DRILLS, BASE_STORAGE_CAPACITY

        placeholders = ",".join("?" * len(DRILLS))
        drill_ids = tuple(DRILLS)

        conn.execute("BEGIN")
        try:
            stacks = conn.execute(
                f"SELECT user_id, material_id, quantity FROM user_materials "
                f"WHERE material_id IN ({placeholders}) AND quantity > 0",
                drill_ids,
            ).fetchall()
            for row in stacks:
                for _ in range(row["quantity"]):
                    conn.execute(
                        "INSERT INTO drills (guild_id, owner_id, drill_type) VALUES (NULL, ?, ?)",
                        (row["user_id"], row["material_id"]),
                    )
            conn.execute(
                f"DELETE FROM user_materials WHERE material_id IN ({placeholders})",
                drill_ids,
            )

            # Base capacity is now a flat BASE_STORAGE_CAPACITY for every drill
            # type, so drills built under the old per-tier capacities can be
            # sitting above it. Flag those full here: the harvest loop bails
            # out before the UPDATE that would otherwise set the flag, so
            # without this they'd linger in its result set doing nothing while
            # /mine status reported them as still mining. Their contents are
            # deliberately left alone - /collect credits every last item and
            # resets the drill, so the over-capacity state clears itself.
            conn.execute(
                "UPDATE drills SET is_full = 1 "
                "WHERE guild_id IS NOT NULL AND is_full = 0 AND stored_amount >= ?",
                (BASE_STORAGE_CAPACITY,),
            )
            conn.execute("PRAGMA user_version = 2")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_pools_and_drills_to_materials(conn: sqlite3.Connection):
        """Gives every existing drill and mining pool the per-material
        composition 1.2 needs, derived from the bare counts they held before it.

        Both are filled by rolling each item against the drop table - which is
        exactly what /collect would have done to those same items a moment
        later, since a drill decided what it had mined only at handover. So no
        player gains or loses anything by this running: it fixes in advance an
        answer that was previously computed on demand.

        Rolling independently here rather than drawing from a pool is
        deliberate, and is the one place that stays right. There is no pool
        composition yet to draw from - creating it is what this is for - and the
        material already in flight was mined under the old independent-roll
        rules. Applying the new guarantee retroactively would conjure gemstones
        into pools that never produced them.
        """
        from data.materials import roll_raw_material

        conn.execute("BEGIN")
        try:
            # Pools first: a server's remaining count becomes a bag of that many
            # rolled items. Nothing is created or destroyed - the same total
            # comes out the far side, itemised.
            pools = conn.execute(
                "SELECT guild_id, mining_pool_remaining FROM server_config "
                "WHERE mining_pool_remaining > 0"
            ).fetchall()
            for row in pools:
                counts: dict[str, int] = {}
                for _ in range(row["mining_pool_remaining"]):
                    material_id = roll_raw_material()
                    counts[material_id] = counts.get(material_id, 0) + 1
                for material_id, quantity in counts.items():
                    conn.execute(
                        "INSERT INTO server_mining_pool (guild_id, material_id, quantity) "
                        "VALUES (?, ?, ?) ON CONFLICT(guild_id, material_id) DO UPDATE "
                        "SET quantity = excluded.quantity",
                        (row["guild_id"], material_id, quantity),
                    )

            # Then whatever the drills are already holding. stored_amount is
            # left exactly as it is: it stays the authoritative total, and these
            # rows have to sum to it.
            drills = conn.execute(
                "SELECT drill_id, stored_amount FROM drills WHERE stored_amount > 0"
            ).fetchall()
            for row in drills:
                counts = {}
                for _ in range(row["stored_amount"]):
                    material_id = roll_raw_material()
                    counts[material_id] = counts.get(material_id, 0) + 1
                for material_id, quantity in counts.items():
                    conn.execute(
                        "INSERT INTO drill_contents (drill_id, material_id, quantity) "
                        "VALUES (?, ?, ?) ON CONFLICT(drill_id, material_id) DO UPDATE "
                        "SET quantity = excluded.quantity",
                        (row["drill_id"], material_id, quantity),
                    )

            conn.execute("PRAGMA user_version = 4")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_pool_to_bag(conn: sqlite3.Connection):
        """Tops every server's pool up to a full bag, and retires the daily
        top-up's bookkeeping.

        Every server gains material rather than losing any: the bag is added to
        whatever the old allowance had accrued, so nothing anyone had mined
        toward disappears. The old cap (three days of production) was at most a
        few thousand items against a million, so in practice this is simply
        "here is your bag".

        mining_pool_last_topup goes with it. Nothing reads it any more - there
        is no daily event left for it to record - and a column that no code
        touches is one somebody later has to work out the meaning of.
        """
        from data.materials import pool_bag_contents

        bag = pool_bag_contents()
        conn.execute("BEGIN")
        try:
            for row in conn.execute("SELECT guild_id FROM server_config").fetchall():
                for material_id, quantity in bag.items():
                    conn.execute(
                        "INSERT INTO server_mining_pool (guild_id, material_id, quantity) "
                        "VALUES (?, ?, ?) ON CONFLICT(guild_id, material_id) DO UPDATE "
                        "SET quantity = quantity + excluded.quantity",
                        (row["guild_id"], material_id, quantity),
                    )
                conn.execute(
                    "UPDATE server_config SET mining_pool_remaining = mining_pool_remaining + ? "
                    "WHERE guild_id = ?",
                    (sum(bag.values()), row["guild_id"]),
                )

            columns = {r[1] for r in conn.execute("PRAGMA table_info(server_config)")}
            if "mining_pool_last_topup" in columns:
                conn.execute("ALTER TABLE server_config DROP COLUMN mining_pool_last_topup")

            conn.execute("PRAGMA user_version = 5")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # The key of the one notice each affected player gets from the migration
    # below. One per player rather than one per entry: user_notifications is
    # keyed on (user_id, notice_key), and a player with five entries wants one
    # message listing them, not five.
    SERVER_ONLY_RETURN_NOTICE = "market_server_only_returned"
    SERVER_ONLY_RETURN_LINES = 20

    @staticmethod
    def _migrate_shares_to_currency(conn: sqlite3.Connection):
        """Shares were first built priced and paid in DragonCoin, and moved to
        each server's own currency before 1.5.2 was released (docs/shares.md
        section 5). So only a beta database can hold the old kind; it is known
        by share_holdings.accrued, which this drops, so it runs once.

        A price in hundredths of a DragonCoin becomes one in cents of currency
        at the exchange's rate, as it stood then: 1,000 currency per DragonCoin,
        so 0.01 of one is 10.00, or 1,000 cents. Dividends that were waiting to
        reach 0.01 DragonCoin go into the holder's balance. Open bids are
        withdrawn and their DragonCoin handed back rather than converted:
        turning it into currency is what /exchange does, for a tax.

        One transaction, since none of it is safe to repeat.
        """
        columns = {row[1] for row in conn.execute("PRAGMA table_info(share_holdings)")}
        if "accrued" not in columns:
            return
        conn.execute("BEGIN")
        try:
            conn.execute("UPDATE server_config SET share_sale_price_cents = share_sale_price_cents * 1000")
            conn.execute("UPDATE share_listings SET price_cents = price_cents * 1000")
            conn.execute(
                "UPDATE users SET dragoncoin_cents = dragoncoin_cents + COALESCE("
                "(SELECT SUM(quantity * price_cents) FROM share_orders WHERE buyer_id = users.user_id), 0)"
            )
            conn.execute("DELETE FROM share_orders")
            conn.execute(
                "INSERT INTO server_currency_balances (guild_id, user_id, balance) "
                "SELECT guild_id, holder_id, accrued FROM share_holdings WHERE accrued > 0 "
                "ON CONFLICT (guild_id, user_id) DO UPDATE SET balance = balance + excluded.balance"
            )
            conn.execute("ALTER TABLE share_holdings ADD COLUMN dividends_paid REAL NOT NULL DEFAULT 0.0")
            conn.execute("UPDATE share_holdings SET dividends_paid = dividends_paid_cents * 10.0 + accrued")
            conn.execute("DELETE FROM share_holdings WHERE shares = 0")
            conn.execute("ALTER TABLE share_holdings DROP COLUMN accrued")
            conn.execute("ALTER TABLE share_holdings DROP COLUMN dividends_paid_cents")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_fee_share_to_steps(conn: sqlite3.Connection):
        """Rounds every Fee Share that is not one of the steps down to the step
        below it - the server's rate, and the rate each bond recorded at its
        sale, so a bond's floor never sits above every rate a Treasurer could
        set (that floor was removed after 1.4.2; the rounding stands as
        history). Down rather than to the nearest, as decided when one command came
        to set both rates (docs/government.md section 2)."""
        from utils.government import RATE_PERCENTS, rate_step_at_or_below

        conn.execute("BEGIN")
        try:
            for table, column in (("server_config", "tax_percent"),
                                  ("government_bonds", "tax_percent_at_sale")):
                rates = [row[0] for row in conn.execute(f"SELECT DISTINCT {column} FROM {table}")]
                for rate in rates:
                    if rate not in RATE_PERCENTS:
                        conn.execute(
                            f"UPDATE {table} SET {column} = ? WHERE {column} = ?",
                            (rate_step_at_or_below(rate), rate),
                        )
            conn.execute("PRAGMA user_version = 7")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _is_gem_upgrade_value(value: float) -> bool:
        """Whether a drill upgrade row's input_value is a gem's price times a
        power of two - the whole priced cost of a gem-tier upgrade at some
        level, since every part of upgrade_cost doubles per level."""
        from data.materials import GEMSTONES, get_material_info

        for gem_id in GEMSTONES:
            ratio = value / get_material_info(gem_id)["market_price"]
            if ratio < 1 - 1e-9:
                continue
            exponent = round(math.log2(ratio))
            if math.isclose(ratio, 2 ** exponent, rel_tol=1e-9):
                return True
        return False

    @staticmethod
    def _migrate_ledger_gem_inputs(conn: sqlite3.Connection):
        """Takes the gemstones back out of every stored ledger row's
        input_value, so rows written before inputs_value excluded them read
        exactly as rows written since.

        The one time production_ledger rows are updated rather than appended.
        A row stores its input's value, not the inputs themselves, so the gem
        share has to be worked back out from what the row does store:

          * A factory craft or press job is valued again from its recipe, which
            is what the write path does. Only recipes that contain a gem are
            touched. Their gem counts last changed in 1.2.2, before the ledger
            existed in 1.4, so this is the value every such row would have been
            written with.
          * A drill upgrade row stores no recipe at all - drill type and level
            are gone - but a gem-tier upgrade's only priced input IS its gem
            (data/materials.py: upgrade_cost; the upgrade pack has no price),
            so a row worth exactly a gem's price times a power of two is that
            upgrade and goes to 0. An ore-tier upgrade's value is 1.5 or 4.8
            times a power of two, and neither price divides a gem's by a power
            of two (tests/test_migrations.py pins that), so one can't be
            mistaken for the other.
        """
        from data.materials import (
            DRILL_UPGRADE_JOB_TARGET,
            GEMSTONES,
            PRESS_RECIPES,
            get_material_info,
        )
        from utils.production_ledger import inputs_value

        conn.execute("BEGIN")
        try:
            pairs = conn.execute(
                "SELECT DISTINCT source, material_id FROM production_ledger "
                "WHERE source IN ('factory', 'press') AND material_id != ?",
                (DRILL_UPGRADE_JOB_TARGET,),
            ).fetchall()
            for source, material_id in pairs:
                if source == "press":
                    recipe = PRESS_RECIPES.get(material_id, {}).get("inputs", {})
                else:
                    recipe = (get_material_info(material_id) or {}).get("inputs", {})
                if not any(input_id in GEMSTONES for input_id in recipe):
                    continue
                conn.execute(
                    "UPDATE production_ledger SET input_value = ? * quantity "
                    "WHERE source = ? AND material_id = ?",
                    (inputs_value(recipe), source, material_id),
                )

            upgrades = conn.execute(
                "SELECT entry_id, input_value FROM production_ledger "
                "WHERE source = 'factory' AND material_id = ? AND input_value > 0",
                (DRILL_UPGRADE_JOB_TARGET,),
            ).fetchall()
            for entry_id, value in upgrades:
                if Database._is_gem_upgrade_value(value):
                    conn.execute(
                        "UPDATE production_ledger SET input_value = 0 WHERE entry_id = ?",
                        (entry_id,),
                    )

            conn.execute("PRAGMA user_version = 8")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_return_server_only_entries(conn: sqlite3.Connection):
        """Hands back every listing and order for a material that became
        server-only in 1.4.1, and tells each player what came back.

        Exactly what /market cancel does, written as SQL because a migration
        runs before the async helpers can: a listing's goods go back to the
        seller's inventory, an order's escrowed currency goes back to the
        buyer's balance on that server, and the rows are deleted. Nothing is
        minted or burned - escrowed currency already counted as circulating
        (utils/db_helpers.py: circulating_currency) and now counts as balance.
        """
        from data.materials import (
            SERVER_ONLY_MATERIALS,
            get_material_info,
            material_name,
            player_price_total,
        )
        from utils.formatting import format_currency

        placeholders = ", ".join("?" for _ in SERVER_ONLY_MATERIALS)
        ids = tuple(sorted(SERVER_ONLY_MATERIALS))
        lines: dict[int, list[str]] = {}

        conn.execute("BEGIN")
        try:
            listings = conn.execute(
                "SELECT listing_id, seller_id, material_id, quantity FROM market_listings "
                f"WHERE material_id IN ({placeholders}) ORDER BY listing_id",
                ids,
            ).fetchall()
            for row in listings:
                conn.execute(
                    "INSERT INTO user_materials (user_id, material_id, quantity) VALUES (?, ?, ?) "
                    "ON CONFLICT (user_id, material_id) DO UPDATE SET quantity = quantity + excluded.quantity",
                    (row["seller_id"], row["material_id"], row["quantity"]),
                )
                conn.execute("DELETE FROM market_listings WHERE listing_id = ?", (row["listing_id"],))
                info = get_material_info(row["material_id"])
                lines.setdefault(row["seller_id"], []).append(
                    f"Listing: {info['emoji']} **{row['quantity']:,} "
                    f"{material_name(info, row['quantity'])}** back in your inventory"
                )

            orders = conn.execute(
                "SELECT o.order_id, o.guild_id, o.buyer_id, o.material_id, o.quantity, "
                "o.price_units, c.currency_emoji FROM market_orders o "
                "LEFT JOIN server_config c ON c.guild_id = o.guild_id "
                f"WHERE o.material_id IN ({placeholders}) ORDER BY o.order_id",
                ids,
            ).fetchall()
            for row in orders:
                refund = player_price_total(row["price_units"], row["quantity"])
                conn.execute(
                    "INSERT INTO server_currency_balances (guild_id, user_id, balance) VALUES (?, ?, ?) "
                    "ON CONFLICT (guild_id, user_id) DO UPDATE SET balance = balance + excluded.balance",
                    (row["guild_id"], row["buyer_id"], refund),
                )
                conn.execute("DELETE FROM market_orders WHERE order_id = ?", (row["order_id"],))
                info = get_material_info(row["material_id"])
                lines.setdefault(row["buyer_id"], []).append(
                    f"Order: {info['emoji']} **{row['quantity']:,} "
                    f"{material_name(info, row['quantity'])}**, "
                    f"{format_currency(refund, row['currency_emoji'])} back in your balance"
                )

            for user_id, returned in lines.items():
                # Entries were uncapped before 1.4.1, so a busy trader could
                # have enough to overflow an embed's description.
                if len(returned) > Database.SERVER_ONLY_RETURN_LINES:
                    hidden = len(returned) - Database.SERVER_ONLY_RETURN_LINES
                    returned = returned[:Database.SERVER_ONLY_RETURN_LINES]
                    returned.append(f"... and {hidden:,} more")
                conn.execute(
                    "INSERT OR IGNORE INTO user_notifications (user_id, notice_key, title, body) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        user_id,
                        Database.SERVER_ONLY_RETURN_NOTICE,
                        "↩️ Market entries returned",
                        "Ores and smelted metals now trade only with the server, so every "
                        "sale can count toward the job board. These entries of yours were "
                        "taken off the player market:\n" + "\n".join(returned),
                    ),
                )

            conn.execute("PRAGMA user_version = 6")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_extend_market_entries(conn: sqlite3.Connection):
        """Gives every listing and order still on the books the current
        lifetime, counted from when it was placed (1.5: 7 days -> 30).

        MAX rather than a plain assignment, so no entry is ever shortened. A row
        that expired within the last hour but has not been swept yet is
        extended too if it is younger than the new lifetime: the sweep has not
        handed anything back for it, and under the new lifetime it would not
        have expired. Both columns are datetime('now') text, so MAX compares
        them correctly as strings."""
        from utils.market_book import ENTRY_LIFETIME_MODIFIER

        conn.execute("BEGIN")
        try:
            for table in ("market_listings", "market_orders"):
                conn.execute(
                    f"UPDATE {table} SET expires_at = "
                    f"MAX(expires_at, datetime(created_at, ?))",
                    (ENTRY_LIFETIME_MODIFIER,),
                )
            conn.execute("PRAGMA user_version = 9")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate_restart_drills_with_room(conn: sqlite3.Connection):
        """Clears is_full on every placed drill whose container now holds more
        than it is carrying, and restarts its clock (1.5's 4x containers).

        utils/drills.py: set_container's rule, written as SQL because a
        migration runs before the async helpers can: a full drill that a new
        capacity frees starts mining NOW, so mined_until moves with it -
        otherwise its next tick would pay for the time it spent full. Its
        contents are left alone. A bare drill's capacity did not change, so
        only drills with a container can be freed."""
        from data.materials import STORAGE_CONTAINERS, effective_capacity

        conn.execute("BEGIN")
        try:
            for container_type in STORAGE_CONTAINERS:
                conn.execute(
                    "UPDATE drills SET is_full = 0, mined_until = datetime('now') "
                    "WHERE guild_id IS NOT NULL AND is_full = 1 "
                    "AND container_type = ? AND stored_amount < ?",
                    (container_type, effective_capacity(container_type)),
                )
            conn.execute("PRAGMA user_version = 10")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @classmethod
    def _migrate_max_queues_to_multipliers(cls, conn: sqlite3.Connection, config_columns: set[str]):
        """Turns each queue cap an admin set with /setup max_queue into the
        nearest of the Mayor's multipliers (data/materials.py:
        nearest_queue_multiplier). The old column stays, unread, so that 1.5.1
        can still open this database if 1.5.2 has to be rolled back
        (docs/testing.md); a later release can drop it.

        `config_columns` is server_config's columns as they were read, and is
        added to here. A cap is converted only while its machine has no
        multiplier column, or every start would undo what the Mayor has set
        since. Adding the column and filling it are one transaction, so an
        interrupted run leaves neither and is done again. A machine the database
        predates has nothing to convert and gets its x1 with the plain adds."""
        from data.materials import nearest_queue_multiplier

        machines = [
            m for m in cls._MACHINES
            if f"{m}_max_queue" in config_columns and f"{m}_queue_multiplier" not in config_columns
        ]
        if not machines:
            return
        conn.execute("BEGIN")
        try:
            for machine in machines:
                conn.execute(
                    f"ALTER TABLE server_config ADD COLUMN {machine}_queue_multiplier INTEGER NOT NULL DEFAULT 1"
                )
                limits = conn.execute(
                    f"SELECT DISTINCT {machine}_max_queue FROM server_config"
                ).fetchall()
                for (limit,) in limits:
                    conn.execute(
                        f"UPDATE server_config SET {machine}_queue_multiplier = ? "
                        f"WHERE {machine}_max_queue = ?",
                        (nearest_queue_multiplier(machine, limit), limit),
                    )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        config_columns.update(f"{machine}_queue_multiplier" for machine in machines)

    async def init_schema(self):
        """Creates all tables from schema.sql if they don't already exist.
        Call this once, right after the bot logs in."""
        await asyncio.to_thread(self._init_schema_sync)

    def _execute_sync(self, query: str, params: tuple):
        conn = self._acquire()
        try:
            cur = conn.execute(query, params)
            conn.commit()
            result = cur.lastrowid, cur.rowcount
        except BaseException:
            # A statement that raised may have left an implicit transaction
            # open on this connection, and the next borrower would inherit
            # it. Discarding the connection is simpler than proving it clean.
            conn.close()
            raise
        self._release(conn)
        return result

    async def _standalone_write(self, query: str, params: tuple):
        """Runs one standalone write once no transaction holds the write lock.

        Waiting happens HERE, on the asyncio lock, and not in SQLite's busy
        handler. The busy handler waits inside an executor thread, and until
        2026-11-22 every standalone write did: a command's ensure_server_row
        before its reply, or respond() marking a notice seen after it. Each
        one parked a thread while the harvest loop held the lock, and once
        they filled the default executor the harvest's next statement had no
        thread to run on, so it could never commit and release them. Nothing
        moved until the busy timeout failed the parked writes with "database
        is locked", and commands that only read stalled too - their reads
        queued for the same threads. tests/test_database_pool.py
        (StandaloneWriteQueueTests) pins both halves of this."""
        if self._write_owner is not None and self._write_owner is asyncio.current_task():
            raise RuntimeError(
                "Database.execute inside this task's own transaction would wait forever "
                "on the lock it holds - use the Transaction the block yielded"
            )
        async with self._write_lock:
            return await asyncio.to_thread(self._execute_sync, query, params)

    async def execute(self, query: str, params: tuple = ()) -> int:
        """Run a single standalone INSERT/UPDATE/DELETE, committing it on its
        own. Returns the last inserted row id.

        If this statement is one of several that have to succeed or fail
        together, use `async with db.transaction()` instead."""
        lastrowid, _ = await self._standalone_write(query, params)
        return lastrowid

    async def execute_changes(self, query: str, params: tuple = ()) -> int:
        """As `execute`, but returns how many rows the statement changed."""
        _, rowcount = await self._standalone_write(query, params)
        return rowcount

    def _fetchone_sync(self, query: str, params: tuple):
        conn = self._acquire()
        try:
            cur = conn.execute(query, params)
            row = cur.fetchone()
            # Closed explicitly so the statement is reset before the connection
            # goes back in the pool - a half-stepped SELECT would otherwise
            # hold a read snapshot open on a connection somebody else borrows.
            cur.close()
        except BaseException:
            conn.close()
            raise
        self._release(conn)
        return row

    async def fetchone(self, query: str, params: tuple = ()):
        """Run a SELECT and return the first matching row (or None)."""
        return await asyncio.to_thread(self._fetchone_sync, query, params)

    def _fetchall_sync(self, query: str, params: tuple):
        conn = self._acquire()
        try:
            rows = conn.execute(query, params).fetchall()
        except BaseException:
            conn.close()
            raise
        self._release(conn)
        return rows

    async def fetchall(self, query: str, params: tuple = ()):
        """Run a SELECT and return all matching rows as a list."""
        return await asyncio.to_thread(self._fetchall_sync, query, params)
