"""
Tests that a database built by an OLDER version of the schema survives being
opened by this one.

This is the release's highest-risk change: widening production_jobs' job_type
CHECK to admit a new machine's jobs can't be done in place, so init_schema
rebuilds the table that holds every in-flight queue entry. If that rebuild
loses a row, or loses a column off a row, a server's whole queue quietly
evaporates on restart and there is nothing to restore it from. It has now
happened three times - the press, then the scrapper, then 1.3's blast furnace -
and each time the gate moved to the newest job type rather than a fourth gate
being added beside the others (database/db.py).

Each test builds a pre-1.1 database by hand rather than checking in a fixture
file, so what "before" means is visible in the test rather than in a binary.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config
from database.db import Database
from data.materials import (
    BASE_MINING_SLOTS,
    MINING_POOL_BAG_SIZE,
    mining_slot_threshold,
)
from utils.db_helpers import mining_slot_status, queue_room

GUILD = 8484
USER = 4242

# server_config and production_jobs exactly as they stood in 1.0: no scrapper
# columns, no bot_channel_id, and a job_type CHECK naming only three machines.
# Only the columns the migration has to preserve are included.
_PRE_1_1_SCHEMA = """
CREATE TABLE server_config (
    guild_id            INTEGER PRIMARY KEY,
    currency_name       TEXT,
    currency_emoji      TEXT,
    furnace_level       INTEGER NOT NULL DEFAULT 1,
    factory_level       INTEGER NOT NULL DEFAULT 1,
    furnace_fee         REAL NOT NULL DEFAULT 0.01,
    factory_fee         REAL NOT NULL DEFAULT 0.25,
    furnace_fees_collected REAL NOT NULL DEFAULT 0.0,
    factory_fees_collected REAL NOT NULL DEFAULT 0.0,
    furnace_max_queue   INTEGER NOT NULL DEFAULT 25,
    factory_max_queue   INTEGER NOT NULL DEFAULT 5,
    press_level         INTEGER NOT NULL DEFAULT 1,
    press_fee           REAL NOT NULL DEFAULT 5.0,
    press_fees_collected REAL NOT NULL DEFAULT 0.0,
    press_max_queue     INTEGER NOT NULL DEFAULT 1,
    press_progress      REAL NOT NULL DEFAULT 0.0,
    public_messages     INTEGER NOT NULL DEFAULT 0,
    bot_present         INTEGER NOT NULL DEFAULT 1,
    mining_pool_remaining  INTEGER NOT NULL DEFAULT 0,
    mining_pool_last_topup TEXT NOT NULL DEFAULT '',
    currency_minted_total  REAL NOT NULL DEFAULT 0.0,
    currency_burned_total  REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE production_jobs (
    job_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id        INTEGER NOT NULL,
    user_id         INTEGER NOT NULL,
    job_type        TEXT NOT NULL CHECK (job_type IN ('furnace', 'factory', 'press')),
    target_id       TEXT NOT NULL,
    quantity        INTEGER NOT NULL,
    queued_at       TEXT NOT NULL DEFAULT (datetime('now')),
    status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'in_progress', 'complete')),
    target_drill_id INTEGER
);

CREATE TABLE drills (
    drill_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id         INTEGER,
    owner_id         INTEGER NOT NULL,
    drill_type       TEXT NOT NULL,
    level            INTEGER NOT NULL DEFAULT 1,
    container_type   TEXT,
    stored_amount    INTEGER NOT NULL DEFAULT 0,
    harvest_progress REAL NOT NULL DEFAULT 0.0,
    is_full          INTEGER NOT NULL DEFAULT 0,
    locked_job_id    INTEGER,
    CHECK (level >= 1),
    CHECK (guild_id IS NOT NULL OR (stored_amount = 0 AND is_full = 0))
);

PRAGMA user_version = 3;
"""


class Pre11UpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        conn = sqlite3.connect(self.path)
        conn.executescript(_PRE_1_1_SCHEMA)
        # A pool with something in it, so 1.2's composition backfill has
        # material to explode into per-material rows.
        #
        # The two fee totals are what 1.3's mining slots have to reckon with:
        # this server banked them years before slots existed, and they sum to
        # exactly mining_slot_threshold(3). Neither machine paid enough on its
        # own, so this also pins that the sum - not the larger of the two - is
        # what the slot ladder reads.
        conn.execute(
            "INSERT INTO server_config (guild_id, mining_pool_remaining, "
            "furnace_fees_collected, factory_fees_collected) VALUES (?, 2884, 75.0, 50.0)",
            (GUILD,),
        )
        # An in-flight queue entry of each pre-1.1 job type, including a drill
        # upgrade - the rows the rebuild has to carry across untouched.
        conn.execute(
            "INSERT INTO drills (drill_id, guild_id, owner_id, drill_type, level) "
            "VALUES (7, NULL, ?, 'iron_drill', 3)",
            (USER,),
        )
        # A placed drill holding a bare count, which is what every drill looked
        # like before 1.2 gave them a per-material composition.
        conn.execute(
            "INSERT INTO drills (drill_id, guild_id, owner_id, drill_type, level, stored_amount, is_full) "
            "VALUES (8, ?, ?, 'iron_drill', 1, 100, 1)",
            (GUILD, USER),
        )
        conn.executemany(
            "INSERT INTO production_jobs (job_id, guild_id, user_id, job_type, target_id, "
            "quantity, queued_at, status, target_drill_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (11, GUILD, USER, "furnace", "iron", 40, "2026-08-01 10:00:00", "in_progress", None),
                (12, GUILD, USER, "factory", "wiring", 3, "2026-08-01 11:00:00", "queued", None),
                (13, GUILD, USER, "press", "ruby", 1, "2026-08-01 12:00:00", "queued", None),
                (14, GUILD, USER, "factory", "drill_upgrade", 1, "2026-08-01 13:00:00", "queued", 7),
            ],
        )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_scrapper_jobs_are_accepted_afterwards(self):
        # The point of the rebuild. Before it, this INSERT raises IntegrityError.
        await self.db.execute(
            "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) "
            "VALUES (?, ?, 'scrapper', 'wiring', 2)",
            (GUILD, USER),
        )
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM production_jobs WHERE job_type = 'scrapper'"
        )
        self.assertEqual(row["n"], 1)

    async def test_blast_furnace_jobs_are_accepted_afterwards(self):
        # 1.3's half of the same rebuild. A database this old predates BOTH the
        # scrapper and the blast furnace, and one rebuild has to admit each -
        # which is exactly what would break if the gate were ever left naming an
        # older job type than the DDL does.
        await self.db.execute(
            "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) "
            "VALUES (?, ?, 'blast_furnace', 'steel', 3)",
            (GUILD, USER),
        )
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM production_jobs WHERE job_type = 'blast_furnace'"
        )
        self.assertEqual(row["n"], 1)

    async def test_mining_slots_announced_was_added_at_the_base_level(self):
        # Structural, so it is gated on introspecting server_config like every
        # other added column. The DEFAULT is the base level rather than 0: an
        # existing server has been "told" about the slots it already had.
        row = await self.db.fetchone(
            "SELECT mining_slots_announced FROM server_config WHERE guild_id = ?",
            (GUILD,),
        )
        self.assertEqual(row["mining_slots_announced"], 1)

    async def test_the_per_server_fee_columns_are_gone(self):
        # 1.4 replaced them with a multiplier on the config.py default, and the
        # decision was that every custom fee is discarded (docs/government.md,
        # Q11). A column nothing reads would only invite reading it.
        columns = {
            row[1] for row in await self.db.fetchall("PRAGMA table_info(server_config)")
        }
        for machine in ("furnace", "blast_furnace", "factory", "press", "scrapper"):
            with self.subTest(machine=machine):
                self.assertNotIn(f"{machine}_fee", columns)
                self.assertIn(f"{machine}_fee_multiplier", columns)
                self.assertIn(f"{machine}_enhancement_level", columns)

    async def test_an_existing_server_starts_ungoverned(self):
        # Every government default is the server as it was before 1.4: fees at
        # x1, no tax, nobody in office, nothing held.
        row = await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (GUILD,))
        self.assertEqual(row["furnace_fee_multiplier"], 1.0)
        self.assertEqual(row["tax_percent"], 0)
        self.assertEqual(row["bond_rate_percent"], 0)
        self.assertIsNone(row["mayor_id"])
        self.assertIsNone(row["treasurer_id"])
        self.assertEqual(row["treasury"], 0.0)
        self.assertEqual(row["repayment_pool"], 0.0)
        self.assertEqual(row["mining_slot_credit"], 0.0)

    async def test_drills_already_placed_are_left_unstamped(self):
        # The 1.4 migration adds placed_at without backfilling it. Nothing has
        # read the column since 1.5 removed the voting rule that did, but the
        # migration still runs on any database older than 1.4.
        rows = await self.db.fetchall("SELECT drill_id, placed_at FROM drills ORDER BY drill_id")
        self.assertEqual({row["drill_id"]: row["placed_at"] for row in rows}, {7: None, 8: None})

    async def test_opening_it_again_changes_nothing(self):
        # Every 1.4 step is gated, so a second boot must neither fail on a
        # dropped column nor stamp a placement time.
        await self.db.init_schema()
        row = await self.db.fetchone("SELECT placed_at FROM drills WHERE drill_id = 8")
        self.assertIsNone(row["placed_at"])

    async def test_fees_banked_before_1_3_already_paid_for_their_slots(self):
        # The whole point of deriving the cap instead of storing it. This
        # database's 125.00 was collected by a version that had never heard of
        # mining slots, and the slots are simply there when new code opens it -
        # there is no backfill step that could have been missed.
        slots = await mining_slot_status(self.db, GUILD)
        self.assertEqual(slots.progress, mining_slot_threshold(3))
        self.assertEqual(slots.level, 3)
        self.assertEqual(slots.slots, BASE_MINING_SLOTS + 2)

    async def test_the_blast_furnace_columns_were_added_with_their_defaults(self):
        row = await self.db.fetchone(
            "SELECT blast_furnace_level, blast_furnace_fee_multiplier, blast_furnace_fees_collected, "
            "blast_furnace_queue_multiplier FROM server_config WHERE guild_id = ?",
            (GUILD,),
        )
        self.assertEqual(row["blast_furnace_level"], 1)
        self.assertEqual(row["blast_furnace_fee_multiplier"], 1.0)
        self.assertEqual(row["blast_furnace_fees_collected"], 0.0)
        self.assertEqual(row["blast_furnace_queue_multiplier"], 1)

    async def test_the_old_job_types_still_work(self):
        for job_type in ("furnace", "factory", "press"):
            with self.subTest(job_type=job_type):
                await self.db.execute(
                    "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) "
                    "VALUES (?, ?, ?, 'iron', 1)",
                    (GUILD, USER, job_type),
                )

    async def test_a_nonsense_job_type_is_still_refused(self):
        # The CHECK has to be widened, not dropped.
        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.execute(
                "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) "
                "VALUES (?, ?, 'teleporter', 'iron', 1)",
                (GUILD, USER),
            )

    async def test_every_in_flight_job_survived_intact(self):
        rows = await self.db.fetchall("SELECT * FROM production_jobs ORDER BY job_id")
        self.assertEqual([row["job_id"] for row in rows], [11, 12, 13, 14])
        by_id = {row["job_id"]: row for row in rows}
        self.assertEqual(by_id[11]["quantity"], 40)
        self.assertEqual(by_id[11]["status"], "in_progress")
        self.assertEqual(by_id[11]["queued_at"], "2026-08-01 10:00:00")
        self.assertEqual(by_id[13]["target_id"], "ruby")
        # A queued drill upgrade must keep pointing at its drill, or that drill
        # is locked out of every command forever.
        self.assertEqual(by_id[14]["target_drill_id"], 7)

    async def test_new_job_ids_do_not_reuse_a_retired_one(self):
        # The rebuild copies job_id explicitly so sqlite_sequence is reseeded
        # to the old high-water mark rather than restarting from 1.
        job_id = await self.db.execute(
            "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) "
            "VALUES (?, ?, 'furnace', 'iron', 1)",
            (GUILD, USER),
        )
        self.assertGreater(job_id, 14)

    async def test_the_scrapper_columns_were_added_with_their_defaults(self):
        row = await self.db.fetchone(
            "SELECT scrapper_level, scrapper_fee_multiplier, scrapper_fees_collected, scrapper_queue_multiplier "
            "FROM server_config WHERE guild_id = ?",
            (GUILD,),
        )
        self.assertEqual(row["scrapper_level"], 1)
        self.assertEqual(row["scrapper_fee_multiplier"], 1.0)
        self.assertEqual(row["scrapper_fees_collected"], 0.0)
        self.assertEqual(row["scrapper_queue_multiplier"], 1)

    async def test_an_existing_server_is_not_suddenly_channel_restricted(self):
        # bot_channel_id is nullable with no default precisely so every server
        # that predates the setting keeps answering everywhere.
        row = await self.db.fetchone(
            "SELECT bot_channel_id FROM server_config WHERE guild_id = ?", (GUILD,)
        )
        self.assertIsNone(row["bot_channel_id"])

    async def test_tables_added_since_are_created(self):
        # Every one of these arrived after this database was built, and all of
        # them are plain CREATE TABLE IF NOT EXISTS - no migration, so what
        # this really checks is that init_schema runs the schema file before
        # anything that reads them.
        for table in (
            "daily_jobs", "daily_job_progress", "user_notifications", "production_ledger",
            "market_listings", "market_orders", "prediction_bets", "prediction_wagers",
        ):
            with self.subTest(table=table):
                row = await self.db.fetchone(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
                )
                self.assertIsNotNone(row)

    async def test_the_drill_gained_a_listing_column_and_is_not_listed(self):
        """1.4 escrows a listed drill in drills.listed_id. The column is
        nullable, so it is added in place rather than by a table rebuild, and
        it is gated on introspecting the table rather than on user_version -
        adding a column IS visible in the schema.

        Every existing drill gets NULL, which is the only correct value:
        nothing could have listed one before the column existed, so there is
        nothing to backfill."""
        row = await self.db.fetchone("SELECT listed_id FROM drills WHERE drill_id = 7")
        self.assertIsNone(row["listed_id"])

    async def test_the_drill_gained_a_mined_until_column_left_null(self):
        """drills.mined_until is added in place like listed_id. NULL is the
        right value for a drill that predates it: the next harvest tick reads
        it as one whole tick - what every tick credited before - and then
        writes a real time."""
        row = await self.db.fetchone("SELECT mined_until FROM drills WHERE drill_id = 7")
        self.assertIsNone(row["mined_until"])

    async def test_the_player_books_start_empty(self):
        """market_listings and market_orders are plain new tables with no
        migration behind them - the assertion that the no-migration claim in
        database/db.py holds, the same thing the ledger test below checks."""
        for table in ("market_listings", "market_orders"):
            with self.subTest(table=table):
                row = await self.db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
                self.assertEqual(row["n"], 0)

    async def test_the_production_ledger_starts_empty_and_stays_empty(self):
        """1.4's ledger has nothing to backfill and no way to acquire one.
        Goods produced were never recorded - not in server_config, not in
        production_jobs, which zeroes a job's quantity as it completes - so an
        old database opens with an empty table and GDP is only meaningful from
        here on (docs/market.md section 5). This is the assertion that the
        no-migration claim in database/db.py is actually true rather than a
        migration somebody forgot to write."""
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM production_ledger")
        self.assertEqual(row["n"], 0)

    async def test_an_existing_player_is_not_retroactively_notified(self):
        """user_notifications starts empty, and that is the intended state for
        a database that predates it. The rows are the record of who has been
        told; there is no way to work out who WOULD have been told, so somebody
        already holding a ruby hears about /focus on their next one or not at
        all - the harmless direction."""
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM user_notifications")
        self.assertEqual(row["n"], 0)

    async def test_it_lands_on_the_current_user_version(self):
        """1.1 added no pure-data migration - everything it changed was gated on
        introspecting the schema - so a database opened on 1.1 sat at 3. 1.2
        adds two, both pure data (the tables they fill are created empty either
        way, so the schema can't say whether they've run): 4 gave pools and
        drills a per-material composition, and 5 replaced the daily allowance
        with a full bag. 1.4.1 adds 6, which hands back player-book entries for
        the materials that became server-only, and 7 moves every Fee Share onto
        the rate steps. 8 takes gemstones out of the ledger's stored input
        values. 1.5 adds 9, which gives entries already on the books the
        longer lifetime, and 10, which restarts drills the larger containers
        have room in again."""
        row = await self.db.fetchone("PRAGMA user_version")
        self.assertEqual(row[0], 10)

    async def test_the_daily_top_ups_bookkeeping_is_gone(self):
        # There is no daily event left for it to record, and a column nothing
        # reads is one somebody later has to work out the meaning of.
        columns = {
            row[1] for row in await self.db.fetchall("PRAGMA table_info(server_config)")
        }
        self.assertNotIn("mining_pool_last_topup", columns)

    async def test_the_pools_gemstone_accrual_carry_is_gone(self):
        """The other half of the same removal, missed at the time. carry banked
        the fraction of a gemstone a pool had accrued from the daily top-up;
        the bag made it meaningless - the gems are simply in it - and nothing
        has read or written it since. Dropped structurally rather than on
        user_version, because a missing column IS visible in the schema."""
        columns = {
            row[1]
            for row in await self.db.fetchall("PRAGMA table_info(server_mining_pool)")
        }
        self.assertNotIn("carry", columns)
        # The counts the column sat beside are what the bag is made of, so the
        # drop must not have taken them with it.
        self.assertEqual(columns, {"guild_id", "material_id", "quantity"})

    async def test_every_server_ends_up_with_a_full_bag(self):
        # The migration adds a bag rather than replacing what was there, so a
        # server keeps whatever its old allowance had accrued on top.
        rows = await self.db.fetchall(
            "SELECT guild_id, mining_pool_remaining FROM server_config"
        )
        self.assertTrue(rows)
        for row in rows:
            with self.subTest(guild=row["guild_id"]):
                self.assertGreaterEqual(row["mining_pool_remaining"], MINING_POOL_BAG_SIZE)

    async def test_the_drill_keeps_its_items_and_gains_a_composition(self):
        """The 1.2 backfill. A drill that was holding a bare count now has to
        say WHAT it holds, and the two have to agree - stored_amount stays
        authoritative, and drill_contents has to sum to it or the player loses
        material at the next /collect."""
        drills = await self.db.fetchall(
            "SELECT drill_id, stored_amount FROM drills WHERE stored_amount > 0"
        )
        self.assertTrue(drills, "fixture should have a drill holding something")
        for drill in drills:
            with self.subTest(drill=drill["drill_id"]):
                rows = await self.db.fetchall(
                    "SELECT quantity FROM drill_contents WHERE drill_id = ?",
                    (drill["drill_id"],),
                )
                self.assertEqual(
                    sum(row["quantity"] for row in rows), drill["stored_amount"]
                )

    async def test_the_pool_keeps_its_size_and_gains_a_composition(self):
        pools = await self.db.fetchall(
            "SELECT guild_id, mining_pool_remaining FROM server_config "
            "WHERE mining_pool_remaining > 0"
        )
        for pool in pools:
            with self.subTest(guild=pool["guild_id"]):
                rows = await self.db.fetchall(
                    "SELECT quantity FROM server_mining_pool WHERE guild_id = ?",
                    (pool["guild_id"],),
                )
                self.assertEqual(
                    sum(row["quantity"] for row in rows), pool["mining_pool_remaining"]
                )

    async def test_opening_it_again_changes_nothing(self):
        # init_schema runs on every boot, so it has to be idempotent.
        before = await self.db.fetchall("SELECT * FROM production_jobs ORDER BY job_id")
        await self.db.init_schema()
        after = await self.db.fetchall("SELECT * FROM production_jobs ORDER BY job_id")
        self.assertEqual([tuple(row) for row in before], [tuple(row) for row in after])


# daily_job_progress exactly as it stood from 1.1 to 1.2: a claimed_at
# timestamp and nothing else, because the bonus was paid once per player per
# day and "have they had it?" was the only question the row had to answer.
_PRE_1_3_JOB_PROGRESS_SCHEMA = """
CREATE TABLE daily_job_progress (
    guild_id        INTEGER NOT NULL,
    job_date        TEXT NOT NULL,
    user_id         INTEGER NOT NULL,
    sold            INTEGER NOT NULL DEFAULT 0,
    claimed_at      TEXT,
    PRIMARY KEY (guild_id, job_date, user_id)
);
"""


class JobBoardClaimsMigrationTests(unittest.IsolatedAsyncioTestCase):
    """1.3 pays the job board bonus per completion, so claimed_at's boolean
    answer became a count. The backfill is what stops a player who had already
    claimed today being paid a second time for the same progress the first time
    they sell after the upgrade."""

    CLAIMED = 8888
    UNCLAIMED = 7777

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        conn = sqlite3.connect(self.path)
        conn.executescript(_PRE_1_3_JOB_PROGRESS_SCHEMA)
        conn.executemany(
            "INSERT INTO daily_job_progress (guild_id, job_date, user_id, sold, claimed_at) "
            "VALUES (?, '2026-08-26', ?, ?, ?)",
            [
                # Sold five times the task and was paid once, which is exactly
                # what the old rule did.
                (GUILD, self.CLAIMED, 500, "2026-08-26 09:00:00"),
                # Partway through, never claimed.
                (GUILD, self.UNCLAIMED, 40, None),
            ],
        )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def claims_paid(self, user_id):
        row = await self.db.fetchone(
            "SELECT claims_paid, sold FROM daily_job_progress WHERE user_id = ?", (user_id,)
        )
        return row

    async def test_a_claimed_row_counts_as_one_completion_already_paid(self):
        # NOT sold/quantity - the old rule paid once however much was sold, so
        # backfilling from the quantity would hand out four completions this
        # player was never paid for.
        row = await self.claims_paid(self.CLAIMED)
        self.assertEqual(row["claims_paid"], 1)
        self.assertEqual(row["sold"], 500)

    async def test_an_unclaimed_row_starts_at_zero(self):
        row = await self.claims_paid(self.UNCLAIMED)
        self.assertEqual(row["claims_paid"], 0)
        self.assertEqual(row["sold"], 40)

    async def test_opening_it_again_changes_nothing(self):
        # The gate is the column's absence, so a second open must not re-run
        # the backfill and overwrite a count that has since moved.
        await self.db.execute(
            "UPDATE daily_job_progress SET claims_paid = 6 WHERE user_id = ?", (self.CLAIMED,)
        )
        reopened = Database(self.path)
        await reopened.init_schema()
        reopened.close()
        row = await self.claims_paid(self.CLAIMED)
        self.assertEqual(row["claims_paid"], 6)


class FreshDatabaseTests(unittest.IsolatedAsyncioTestCase):
    """A brand new database has to end up in exactly the state a migrated one
    does - the CHECK clause in schema.sql and the one in the rebuild DDL are
    two separate strings, and only one of them runs for any given database."""

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._dir.name) / "new.db"))
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_it_accepts_every_machines_jobs(self):
        await self.db.execute("INSERT INTO server_config (guild_id) VALUES (?)", (GUILD,))
        for job_type in ("furnace", "blast_furnace", "factory", "press", "scrapper"):
            with self.subTest(job_type=job_type):
                await self.db.execute(
                    "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) "
                    "VALUES (?, ?, ?, 'iron', 1)",
                    (GUILD, USER, job_type),
                )

    async def test_it_refuses_an_unknown_job_type(self):
        await self.db.execute("INSERT INTO server_config (guild_id) VALUES (?)", (GUILD,))
        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.execute(
                "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity) "
                "VALUES (?, ?, 'teleporter', 'iron', 1)",
                (GUILD, USER),
            )


# notifications exactly as it stood from 1.0 to 1.3.1: a notice was text and
# nothing else, because there was nothing a reader could do about one.
_PRE_1_4_NOTIFICATIONS_SCHEMA = """
CREATE TABLE notifications (
    notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope           TEXT NOT NULL CHECK (scope IN ('global', 'server')),
    guild_id        INTEGER,
    title           TEXT NOT NULL,
    body            TEXT NOT NULL,
    notice_key      TEXT UNIQUE,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK ((scope = 'global') = (guild_id IS NULL))
);
"""


class NoticeActionMigrationTests(unittest.IsolatedAsyncioTestCase):
    """1.4 lets a notice carry buttons (notifications.action_key), which is how
    a new prediction bet reaches a server without the bot posting in a channel.

    The column is nullable and added in place, gated on introspecting the table
    rather than on user_version - the same treatment drills.listed_id got in
    1.4, and for the same reason: adding a column IS visible in the schema, so
    a fresh database already has it from schema.sql and must not be altered
    again.
    """

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        conn = sqlite3.connect(self.path)
        conn.executescript(_PRE_1_4_NOTIFICATIONS_SCHEMA)
        # One announcement of each scope, already posted and already read by
        # somebody - the state every deployed database is actually in.
        conn.execute(
            "INSERT INTO notifications (notification_id, scope, guild_id, title, body, notice_key) "
            "VALUES (1, 'global', NULL, 'Welcome', 'Some text', 'welcome')"
        )
        conn.execute(
            "INSERT INTO notifications (notification_id, scope, guild_id, title, body) "
            "VALUES (2, 'server', ?, 'Slots', 'More drills')",
            (GUILD,),
        )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_the_column_was_added(self):
        rows = await self.db.fetchall("PRAGMA table_info(notifications)")
        self.assertIn("action_key", {row[1] for row in rows})

    async def test_every_existing_notice_carries_no_action(self):
        """NULL is the only correct backfill: nothing could attach an action to
        a notice before the column existed, so there is nothing to recover."""
        rows = await self.db.fetchall(
            "SELECT notification_id, action_key FROM notifications ORDER BY notification_id"
        )
        self.assertEqual([row["action_key"] for row in rows], [None, None])

    async def test_the_notices_themselves_are_untouched(self):
        rows = await self.db.fetchall(
            "SELECT title, body, notice_key FROM notifications ORDER BY notification_id"
        )
        self.assertEqual(
            [tuple(row) for row in rows],
            [("Welcome", "Some text", "welcome"), ("Slots", "More drills", None)],
        )

    async def test_opening_it_again_changes_nothing(self):
        """The introspection gate has to hold on the second run, or every
        restart would try to add a column that is already there."""
        before = await self.db.fetchall("SELECT * FROM notifications ORDER BY notification_id")
        await self.db.init_schema()
        after = await self.db.fetchall("SELECT * FROM notifications ORDER BY notification_id")
        self.assertEqual([tuple(row) for row in before], [tuple(row) for row in after])

    async def test_a_notice_can_now_carry_one(self):
        await self.db.execute(
            "INSERT INTO notifications (scope, guild_id, title, body, action_key) "
            "VALUES ('server', ?, 'New bet', 'Back it or not', 'bet:12')",
            (GUILD,),
        )
        row = await self.db.fetchone(
            "SELECT action_key FROM notifications WHERE title = 'New bet'"
        )
        self.assertEqual(row["action_key"], "bet:12")


class ServerOnlyEntriesMigrationTests(unittest.IsolatedAsyncioTestCase):
    """1.4.1 took the job board's six materials off the player books
    (data/materials.py: SERVER_ONLY_MATERIALS). A database from 1.4 can hold
    listings and orders for them, and user_version 6 hands every one back:
    goods to the seller, escrowed currency to the buyer, one notice each.

    Built by opening a fresh database (which lands on the current version),
    winding user_version back to 5 and adding 1.4-era rows - the shape of the
    books did not change, only what is allowed on them.
    """

    SELLER = 501
    BUYER = 502

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        conn.execute(
            "INSERT INTO server_config (guild_id, currency_emoji) VALUES (?, '<:Scale:1>')",
            (GUILD,),
        )
        for user in (self.SELLER, self.BUYER):
            conn.execute("INSERT INTO users (user_id) VALUES (?)", (user,))
        conn.execute(
            "INSERT INTO user_materials (user_id, material_id, quantity) VALUES (?, 'steel', 5)",
            (self.SELLER,),
        )
        conn.execute(
            "INSERT INTO server_currency_balances (guild_id, user_id, balance) VALUES (?, ?, 10.0)",
            (GUILD, self.BUYER),
        )
        # Two listings for server-only materials, one for a material players
        # may still trade, and the same mix of orders.
        for material_id, quantity in (("steel", 30), ("iron_ore", 500), ("wiring", 2)):
            conn.execute(
                "INSERT INTO market_listings "
                "(guild_id, seller_id, material_id, quantity, price_units, expires_at) "
                "VALUES (?, ?, ?, ?, 7200, datetime('now', '+1 day'))",
                (GUILD, self.SELLER, material_id, quantity),
            )
        # 2,000 coal at 0.0120 holds 24.00; 1 wiring at 5.00 holds 5.00.
        conn.execute(
            "INSERT INTO market_orders "
            "(guild_id, buyer_id, material_id, quantity, price_units, expires_at) "
            "VALUES (?, ?, 'coal', 2000, 120, datetime('now', '+1 day'))",
            (GUILD, self.BUYER),
        )
        conn.execute(
            "INSERT INTO market_orders "
            "(guild_id, buyer_id, material_id, quantity, price_units, expires_at) "
            "VALUES (?, ?, 'wiring', 1, 50000, datetime('now', '+1 day'))",
            (GUILD, self.BUYER),
        )
        conn.execute("PRAGMA user_version = 5")
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_only_the_server_only_entries_are_gone(self):
        listings = await self.db.fetchall("SELECT material_id FROM market_listings")
        orders = await self.db.fetchall("SELECT material_id FROM market_orders")
        self.assertEqual([row["material_id"] for row in listings], ["wiring"])
        self.assertEqual([row["material_id"] for row in orders], ["wiring"])

    async def test_the_goods_are_back_in_the_sellers_inventory(self):
        rows = await self.db.fetchall(
            "SELECT material_id, quantity FROM user_materials WHERE user_id = ? ORDER BY material_id",
            (self.SELLER,),
        )
        self.assertEqual(
            {row["material_id"]: row["quantity"] for row in rows},
            {"iron_ore": 500, "steel": 35},
        )

    async def test_the_currency_is_back_in_the_buyers_balance(self):
        row = await self.db.fetchone(
            "SELECT balance FROM server_currency_balances WHERE guild_id = ? AND user_id = ?",
            (GUILD, self.BUYER),
        )
        self.assertAlmostEqual(row["balance"], 10.0 + 24.0)

    async def test_each_player_gets_one_notice_naming_what_came_back(self):
        rows = await self.db.fetchall(
            "SELECT user_id, notice_key, body FROM user_notifications ORDER BY user_id"
        )
        self.assertEqual([row["user_id"] for row in rows], [self.SELLER, self.BUYER])
        seller, buyer = rows
        self.assertEqual(seller["notice_key"], Database.SERVER_ONLY_RETURN_NOTICE)
        self.assertIn("30 Steel", seller["body"])
        self.assertIn("500 Iron Ore", seller["body"])
        self.assertNotIn("Wiring", seller["body"])
        self.assertIn("2,000 Coal", buyer["body"])
        self.assertIn("24.00", buyer["body"])

    async def test_it_lands_on_the_current_version_and_does_not_run_twice(self):
        row = await self.db.fetchone("PRAGMA user_version")
        self.assertEqual(row[0], 10)
        await self.db.init_schema()
        balance = await self.db.fetchone(
            "SELECT balance FROM server_currency_balances WHERE user_id = ?", (self.BUYER,)
        )
        self.assertAlmostEqual(balance["balance"], 34.0, msg="a second open refunds nothing")


class EntryExpiryMigrationTests(unittest.IsolatedAsyncioTestCase):
    """1.4.1 gave listings and orders an expires_at. A database from before it
    has entries of every age and no such column; opening it adds the column and
    gives every existing entry MARKET_ENTRY_LIFETIME_DAYS from the upgrade -
    none of them may vanish on the day the update ships, however old it
    already was.

    The old shape is made by opening a fresh database and dropping the column
    (and its index) back out, which is exactly the table 1.4 created.
    """

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        for table, index in (("market_listings", "idx_listings_expiry"),
                             ("market_orders", "idx_orders_expiry")):
            conn.execute(f"DROP INDEX {index}")
            conn.execute(f"ALTER TABLE {table} DROP COLUMN expires_at")
        conn.execute("INSERT INTO server_config (guild_id) VALUES (?)", (GUILD,))
        # A month old, a week old and brand new.
        for age in ("-30 days", "-7 days", "-1 minute"):
            conn.execute(
                "INSERT INTO market_listings "
                "(guild_id, seller_id, material_id, quantity, price_units, created_at) "
                "VALUES (?, ?, 'wiring', 1, 50000, datetime('now', ?))",
                (GUILD, USER, age),
            )
            conn.execute(
                "INSERT INTO market_orders "
                "(guild_id, buyer_id, material_id, quantity, price_units, created_at) "
                "VALUES (?, ?, 'ruby', 1, 500000, datetime('now', ?))",
                (GUILD, USER, age),
            )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_every_entry_expires_a_full_lifetime_after_the_upgrade(self):
        from utils.market_book import MARKET_ENTRY_LIFETIME_DAYS

        for table in ("market_listings", "market_orders"):
            rows = await self.db.fetchall(
                f"SELECT (julianday(expires_at) - julianday('now')) AS days FROM {table}"
            )
            with self.subTest(table):
                self.assertEqual(len(rows), 3, "nothing was dropped")
                for row in rows:
                    self.assertAlmostEqual(row["days"], MARKET_ENTRY_LIFETIME_DAYS, delta=0.01)

    async def test_the_expiry_indexes_exist(self):
        rows = await self.db.fetchall(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%_expiry'"
        )
        # A subset: the share books (1.5.2) have expiry indexes of their own.
        self.assertLessEqual({"idx_listings_expiry", "idx_orders_expiry"}, {row["name"] for row in rows})

    async def test_opening_it_again_changes_nothing(self):
        before = await self.db.fetchall("SELECT listing_id, expires_at FROM market_listings")
        await self.db.init_schema()
        after = await self.db.fetchall("SELECT listing_id, expires_at FROM market_listings")
        self.assertEqual([tuple(r) for r in before], [tuple(r) for r in after])


class MarketTaxMigrationTests(unittest.IsolatedAsyncioTestCase):
    """The Market Tax added two server_config columns and one to
    government_bonds. A 1.4 database has none of them; opening it adds all
    three, every server starts with no Market Tax, and every bond already sold
    was lent against none - so none of them puts a floor under it.

    The old shape is made the way EntryExpiryMigrationTests makes its own:
    open a fresh database and drop the columns back out.
    """

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        conn.execute("ALTER TABLE server_config DROP COLUMN market_tax_percent")
        conn.execute("ALTER TABLE server_config DROP COLUMN market_tax_changed")
        conn.execute("ALTER TABLE government_bonds DROP COLUMN market_tax_percent_at_sale")
        conn.execute("INSERT INTO server_config (guild_id, tax_percent) VALUES (?, 20)", (GUILD,))
        conn.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (?, ?, 500, 0, 500, 500, 20)",
            (GUILD, USER),
        )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_every_server_starts_with_no_market_tax(self):
        row = await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (GUILD,))
        self.assertEqual(row["market_tax_percent"], 0.0)
        self.assertIsNone(row["market_tax_changed"])
        self.assertEqual(row["tax_percent"], 20, "the Fee Share is untouched")

    async def test_existing_bonds_record_no_market_tax(self):
        row = await self.db.fetchone(
            "SELECT tax_percent_at_sale, market_tax_percent_at_sale FROM government_bonds"
        )
        self.assertEqual(row["market_tax_percent_at_sale"], 0.0)
        self.assertEqual(row["tax_percent_at_sale"], 20, "the Fee Share it recorded is untouched")

    async def test_opening_it_again_changes_nothing(self):
        await self.db.init_schema()
        row = await self.db.fetchone("SELECT market_tax_percent_at_sale FROM government_bonds")
        self.assertEqual(row["market_tax_percent_at_sale"], 0.0)


class FeeShareStepMigrationTests(unittest.IsolatedAsyncioTestCase):
    """Fee Share moved from any whole percent onto RATE_PERCENTS. Every rate off
    the steps - a server's and each bond's record of it - is rounded down to
    the step below, and rates already on a step are left alone.

    The old state is a current database with user_version wound back to 6 and
    whole-percent rates written in, which is all 1.4.1 ever stored.
    """

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        for guild, rate in ((1, 0), (2, 15), (3, 33), (4, 20), (5, 100), (6, 99), (7, 1)):
            conn.execute(
                "INSERT INTO server_config (guild_id, tax_percent) VALUES (?, ?)", (guild, rate)
            )
        conn.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (3, ?, 500, 0, 500, 500, 33)",
            (USER,),
        )
        conn.execute("PRAGMA user_version = 6")
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_off_step_rates_round_down_and_steps_stay(self):
        rows = await self.db.fetchall("SELECT guild_id, tax_percent FROM server_config ORDER BY guild_id")
        self.assertEqual(
            {row["guild_id"]: row["tax_percent"] for row in rows},
            {1: 0, 2: 12.5, 3: 20, 4: 20, 5: 100, 6: 40, 7: 0},
        )

    async def test_a_bonds_floor_rounds_down_with_it(self):
        row = await self.db.fetchone("SELECT tax_percent_at_sale FROM government_bonds")
        self.assertEqual(row["tax_percent_at_sale"], 20)

    async def test_it_runs_once(self):
        row = await self.db.fetchone("PRAGMA user_version")
        self.assertEqual(row[0], 10)
        await self.db.execute("UPDATE server_config SET tax_percent = 15 WHERE guild_id = 2")
        await self.db.init_schema()
        row = await self.db.fetchone("SELECT tax_percent FROM server_config WHERE guild_id = 2")
        self.assertEqual(row["tax_percent"], 15, "a later open must not touch it again")


class MarketVatColumnRenameTests(unittest.IsolatedAsyncioTestCase):
    """The Market Tax was the Market VAT for its first days on beta, in
    market_vat_* columns. Opening such a database renames them in place: the
    rates survive, and no second, empty set appears beside them."""

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        for table, new, old in (
            ("server_config", "market_tax_percent", "market_vat_percent"),
            ("server_config", "market_tax_changed", "market_vat_changed"),
            ("government_bonds", "market_tax_percent_at_sale", "market_vat_percent_at_sale"),
        ):
            conn.execute(f"ALTER TABLE {table} RENAME COLUMN {new} TO {old}")
        conn.execute(
            "INSERT INTO server_config (guild_id, market_vat_percent, market_vat_changed) "
            "VALUES (?, 12.5, '2026-10-01')",
            (GUILD,),
        )
        conn.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale, market_vat_percent_at_sale) "
            "VALUES (?, ?, 500, 0, 500, 500, 0, 8.0)",
            (GUILD, USER),
        )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_the_rates_survive_under_the_new_names(self):
        row = await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (GUILD,))
        self.assertEqual(row["market_tax_percent"], 12.5)
        self.assertEqual(row["market_tax_changed"], "2026-10-01")
        bond = await self.db.fetchone("SELECT market_tax_percent_at_sale FROM government_bonds")
        self.assertEqual(bond["market_tax_percent_at_sale"], 8.0)

    async def test_no_old_column_is_left_behind(self):
        for table in ("server_config", "government_bonds"):
            columns = {r[1] for r in await self.db.fetchall(f"PRAGMA table_info({table})")}
            with self.subTest(table=table):
                self.assertFalse({c for c in columns if "market_vat" in c})



class RepaidBondNoticeMigrationTests(unittest.IsolatedAsyncioTestCase):
    """Repaid bonds share one notice per holder per server, which added
    government_bonds.repaid_notice_key and user_notifications.guild_id. Both
    are nullable adds, and NULL is right for every existing row: a bond repaid
    before this was announced on its own, and an existing notice is shown in
    any server, as every notice was.

    The old shape is made the way MarketTaxMigrationTests makes its own.
    """

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        conn.execute("ALTER TABLE government_bonds DROP COLUMN repaid_notice_key")
        conn.execute("ALTER TABLE user_notifications DROP COLUMN guild_id")
        conn.execute(
            "INSERT INTO government_bonds (guild_id, holder_id, principal_cents, rate_percent, "
            "owed_cents, remaining_cents, tax_percent_at_sale) VALUES (?, ?, 500, 0, 500, 0, 0)",
            (GUILD, USER),
        )
        conn.execute(
            "INSERT INTO user_notifications (user_id, notice_key, title, body) "
            "VALUES (?, 'bond_repaid:1', 'Bond Repaid', 'Old body')",
            (USER,),
        )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_both_columns_were_added_empty(self):
        bond = await self.db.fetchone("SELECT repaid_notice_key FROM government_bonds")
        self.assertIsNone(bond["repaid_notice_key"])
        notice = await self.db.fetchone("SELECT guild_id FROM user_notifications")
        self.assertIsNone(notice["guild_id"])

    async def test_an_unread_old_notice_is_still_shown_anywhere(self):
        from utils.notifications import fetch_unseen_personal

        for guild_id in (GUILD, None):
            with self.subTest(guild_id=guild_id):
                rows = await fetch_unseen_personal(self.db, USER, guild_id)
                self.assertEqual([row["body"] for row in rows], ["Old body"])

    async def test_opening_it_again_changes_nothing(self):
        await self.db.init_schema()
        for table in ("government_bonds", "user_notifications"):
            before = await self.db.fetchall(f"SELECT * FROM {table}")
            await self.db.init_schema()
            after = await self.db.fetchall(f"SELECT * FROM {table}")
            with self.subTest(table=table):
                self.assertEqual([tuple(r) for r in before], [tuple(r) for r in after])


class LedgerGemInputMigrationTests(unittest.IsolatedAsyncioTestCase):
    """The ledger stopped valuing gemstones a machine consumes, and the rows
    written before that are repaired to read as though written since. Rows
    with no gem in them are left exactly as they were.

    The old state is a current database with user_version wound back to 7 and
    rows written with the values the old inputs_value gave them.
    """

    # (source, material_id, quantity, input_value as the old code stored it,
    #  input_value it should read afterwards)
    ROWS = (
        # 5 x (3 obsidian at 52,500 + 10 Steel at 0.48)
        ("factory", "obsidian_drill_bit", 5, 787524.0, 24.0),
        # 16 x (1 ruby at 5,500 + 20 Copper at 0.30)
        ("factory", "ruby_container", 16, 88096.0, 96.0),
        ("press", "ultra_dense_matter", 1, 5000000.0, 0.0),
        # Gem-tier upgrades: one obsidian at level 1, four rubies at level 3.
        ("factory", "drill_upgrade", 1, 52500.0, 0.0),
        ("factory", "drill_upgrade", 1, 22000.0, 0.0),
        # Ore-tier upgrades: 10 Steel at level 1, 20,480 Steel at level 12 -
        # the second is worth more than a ruby and must still be left alone.
        ("factory", "drill_upgrade", 1, 4.8, 4.8),
        ("factory", "drill_upgrade", 1, 9830.4, 9830.4),
        # No gems anywhere in these.
        ("factory", "wiring", 1, 3.6, 3.6),
        ("press", "ruby", 1, 90.0, 90.0),
        ("blast_furnace", "copper", 100, 23.0, 23.0),
    )

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        for source, material_id, quantity, old_value, _ in self.ROWS:
            conn.execute(
                "INSERT INTO production_ledger "
                "(guild_id, source, material_id, quantity, output_value, input_value, is_gemstone) "
                "VALUES (?, ?, ?, ?, 0, ?, ?)",
                (GUILD, source, material_id, quantity, old_value,
                 1 if material_id == "ruby" else 0),
            )
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_gem_inputs_come_out_and_everything_else_stays(self):
        rows = await self.db.fetchall(
            "SELECT source, material_id, input_value FROM production_ledger ORDER BY entry_id"
        )
        for row, (source, material_id, _, _, expected) in zip(rows, self.ROWS):
            with self.subTest(source=source, material=material_id, expected=expected):
                self.assertAlmostEqual(row["input_value"], expected, places=6)

    async def test_an_ore_tier_upgrade_is_never_read_as_a_gem_one(self):
        """The migration tells a gem-tier upgrade row from an ore-tier one by
        its value alone, which only works while no ore-tier cost is a gem's
        price times a power of two. Pinned at every level up to 40."""
        from data.materials import get_material_info

        for material_id in ("iron", "steel"):
            per_level_1 = 10 * get_material_info(material_id)["market_price"]
            for level in range(1, 41):
                with self.subTest(material=material_id, level=level):
                    self.assertFalse(
                        Database._is_gem_upgrade_value(per_level_1 * 2 ** (level - 1))
                    )

    async def test_it_runs_once(self):
        row = await self.db.fetchone("PRAGMA user_version")
        self.assertEqual(row[0], 10)
        await self.db.execute(
            "UPDATE production_ledger SET input_value = 52500 WHERE material_id = 'drill_upgrade'"
        )
        await self.db.init_schema()
        row = await self.db.fetchone(
            "SELECT MIN(input_value) AS low FROM production_ledger WHERE material_id = 'drill_upgrade'"
        )
        self.assertEqual(row["low"], 52500, "a later open must not touch it again")


class EntryLifetimeExtensionMigrationTests(unittest.IsolatedAsyncioTestCase):
    """1.5 raised MARKET_ENTRY_LIFETIME_DAYS from 7 to 30. expires_at is stored
    per row, so entries already on the books keep the expiry they were placed
    with unless user_version 9 extends them: each one runs to its placement
    time plus the new lifetime, and none is ever shortened.

    The old state is a current database with user_version wound back to 8 and
    entries written the way 1.4.1 wrote them, seven days after placement.
    """

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        conn.execute("INSERT INTO server_config (guild_id) VALUES (?)", (GUILD,))
        # Placed two days ago under the seven-day rule.
        conn.execute(
            "INSERT INTO market_listings "
            "(guild_id, seller_id, material_id, quantity, price_units, created_at, expires_at) "
            "VALUES (?, ?, 'wiring', 1, 50000, datetime('now', '-2 days'), datetime('now', '+5 days'))",
            (GUILD, USER),
        )
        conn.execute(
            "INSERT INTO market_orders "
            "(guild_id, buyer_id, material_id, quantity, price_units, created_at, expires_at) "
            "VALUES (?, ?, 'ruby', 1, 500000, datetime('now', '-2 days'), datetime('now', '+5 days'))",
            (GUILD, USER),
        )
        # Already set to expire later than the new rule would give it.
        conn.execute(
            "INSERT INTO market_listings "
            "(guild_id, seller_id, material_id, quantity, price_units, created_at, expires_at) "
            "VALUES (?, ?, 'wiring', 1, 50000, datetime('now'), datetime('now', '+40 days'))",
            (GUILD, USER),
        )
        conn.execute("PRAGMA user_version = 8")
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def days_left(self, table, entry_column, entry_id):
        row = await self.db.fetchone(
            f"SELECT (julianday(expires_at) - julianday('now')) AS days FROM {table} "
            f"WHERE {entry_column} = ?",
            (entry_id,),
        )
        return row["days"]

    async def test_entries_run_thirty_days_from_when_they_were_placed(self):
        self.assertAlmostEqual(await self.days_left("market_listings", "listing_id", 1), 28, delta=0.01)
        self.assertAlmostEqual(await self.days_left("market_orders", "order_id", 1), 28, delta=0.01)

    async def test_no_entry_is_shortened(self):
        self.assertAlmostEqual(await self.days_left("market_listings", "listing_id", 2), 40, delta=0.01)

    async def test_it_runs_once(self):
        row = await self.db.fetchone("PRAGMA user_version")
        self.assertEqual(row[0], 10)
        await self.db.execute(
            "UPDATE market_listings SET expires_at = datetime('now', '+1 day') WHERE listing_id = 1"
        )
        await self.db.init_schema()
        self.assertAlmostEqual(
            await self.days_left("market_listings", "listing_id", 1), 1, delta=0.01,
            msg="a later open must not touch it again",
        )


class ContainerCapacityMigrationTests(unittest.IsolatedAsyncioTestCase):
    """1.5 quadrupled every container. A placed drill that was full at the old
    capacity has room again, but the harvest loop only selects drills with
    is_full = 0, so user_version 10 re-derives the flag - and restarts the
    clock of every drill it frees, or its first tick would pay for the time it
    sat full (utils/drills.py: set_container keeps the same rule).

    The old state is a current database with user_version wound back to 9 and
    drills as the old capacities left them.
    """

    LONG_AGO = "2026-01-01 00:00:00"

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        conn.execute("INSERT INTO server_config (guild_id) VALUES (?)", (GUILD,))
        # (drill_id, container_type, stored_amount, is_full)
        for drill_id, container, stored, full in (
            (1, "steel_container", 500, 1),      # full at the old 500
            (2, None, 100, 1),                   # bare: still full at 100
            (3, "iron_container", 120, 0),       # was never full
            (4, "diamond_container", 32000, 1),  # full at the old 32,000
        ):
            conn.execute(
                "INSERT INTO drills (drill_id, guild_id, owner_id, drill_type, container_type, "
                "stored_amount, is_full, mined_until) VALUES (?, ?, ?, 'iron_drill', ?, ?, ?, ?)",
                (drill_id, GUILD, USER, container, stored, full, self.LONG_AGO),
            )
        conn.execute("PRAGMA user_version = 9")
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def drill(self, drill_id):
        return await self.db.fetchone(
            "SELECT is_full, stored_amount, mined_until, "
            "(julianday('now') - julianday(mined_until)) * 86400 AS seconds_ago "
            "FROM drills WHERE drill_id = ?",
            (drill_id,),
        )

    async def test_a_drill_with_room_again_restarts_now(self):
        for drill_id in (1, 4):
            with self.subTest(drill_id=drill_id):
                row = await self.drill(drill_id)
                self.assertEqual(row["is_full"], 0)
                self.assertLess(row["seconds_ago"], 60, "its clock restarts at the upgrade")

    async def test_its_contents_are_left_alone(self):
        self.assertEqual((await self.drill(1))["stored_amount"], 500)

    async def test_a_bare_drill_stays_full(self):
        row = await self.drill(2)
        self.assertEqual(row["is_full"], 1)
        self.assertEqual(row["mined_until"], self.LONG_AGO)

    async def test_a_drill_that_was_not_full_is_untouched(self):
        row = await self.drill(3)
        self.assertEqual(row["is_full"], 0)
        self.assertEqual(row["mined_until"], self.LONG_AGO)

    async def test_it_runs_once(self):
        row = await self.db.fetchone("PRAGMA user_version")
        self.assertEqual(row[0], 10)
        await self.db.execute("UPDATE drills SET is_full = 1 WHERE drill_id = 1")
        await self.db.init_schema()
        self.assertEqual((await self.drill(1))["is_full"], 1, "a later open must not touch it again")



class DragonCoinMigrationTests(unittest.IsolatedAsyncioTestCase):
    """1.5.1 moved DragonCoin from users.dragoncoin (REAL, never written) to
    users.dragoncoin_cents (INTEGER) and added the Exchange Tax's two
    server_config columns. A 1.5 database has the old column and neither tax
    column; opening it carries any DragonCoin across to the cent, drops the old
    column, and starts every server with no Exchange Tax.

    The old shape is made the way MarketTaxMigrationTests makes its own: open
    a fresh database and put the columns back the way they were.
    """

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        conn.execute("ALTER TABLE users DROP COLUMN dragoncoin_cents")
        conn.execute("ALTER TABLE users ADD COLUMN dragoncoin REAL NOT NULL DEFAULT 0.0")
        conn.execute("ALTER TABLE server_config DROP COLUMN exchange_tax_percent")
        conn.execute("ALTER TABLE server_config DROP COLUMN exchange_tax_changed")
        conn.execute("INSERT INTO users (user_id, dragoncoin) VALUES (?, 1.23)", (USER,))
        conn.execute("INSERT INTO users (user_id) VALUES (?)", (USER + 1,))
        conn.execute("INSERT INTO server_config (guild_id, market_tax_percent) VALUES (?, 10.0)", (GUILD,))
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_dragoncoin_is_carried_across_to_the_cent(self):
        rows = await self.db.fetchall("SELECT user_id, dragoncoin_cents FROM users ORDER BY user_id")
        self.assertEqual([(r["user_id"], r["dragoncoin_cents"]) for r in rows], [(USER, 123), (USER + 1, 0)])

    async def test_the_old_column_is_gone(self):
        columns = {row[1] for row in await self.db.fetchall("PRAGMA table_info(users)")}
        self.assertNotIn("dragoncoin", columns)
        self.assertIn("dragoncoin_cents", columns)

    async def test_every_server_starts_with_no_exchange_tax(self):
        row = await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (GUILD,))
        self.assertEqual(row["exchange_tax_percent"], 0.0)
        self.assertIsNone(row["exchange_tax_changed"])
        self.assertEqual(row["market_tax_percent"], 10.0, "the Market Tax is untouched")

    async def test_opening_it_again_changes_nothing(self):
        await self.db.init_schema()
        row = await self.db.fetchone("SELECT dragoncoin_cents FROM users WHERE user_id = ?", (USER,))
        self.assertEqual(row["dragoncoin_cents"], 123)


class UsersWithoutDragonCoinMigrationTests(unittest.IsolatedAsyncioTestCase):
    """A users table with no DragonCoin column at all still opens, and gains
    the new one at 0 - the shape some of the hand-built databases above use."""

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        conn.execute("ALTER TABLE users DROP COLUMN dragoncoin_cents")
        conn.execute("INSERT INTO users (user_id) VALUES (?)", (USER,))
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_it_gains_the_column_at_zero(self):
        row = await self.db.fetchone("SELECT dragoncoin_cents FROM users WHERE user_id = ?", (USER,))
        self.assertEqual(row["dragoncoin_cents"], 0)



class SharesToCurrencyMigrationTests(unittest.IsolatedAsyncioTestCase):
    """Shares were priced and paid in DragonCoin on beta before 1.5.2 shipped in
    each server's own currency. A database from then is told by
    share_holdings.accrued and converted once, at the exchange's 1,000 to 1."""

    ALICE, BOB, CARA = 901, 902, 903

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        conn.execute("DROP TABLE share_holdings")
        conn.execute(
            "CREATE TABLE share_holdings (guild_id INTEGER NOT NULL, holder_id INTEGER NOT NULL, "
            "shares INTEGER NOT NULL DEFAULT 0 CHECK (shares >= 0), accrued REAL NOT NULL DEFAULT 0.0, "
            "dividends_paid_cents INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (guild_id, holder_id))"
        )
        conn.execute(
            "INSERT INTO server_config (guild_id, share_ceiling, share_sale_quantity, share_sale_price_cents, "
            "dividend_pool, treasury) VALUES (?, 20, 5, 13, 4.5, 100.0)", (GUILD,)
        )
        conn.executemany(
            "INSERT INTO users (user_id, dragoncoin_cents) VALUES (?, ?)",
            [(self.ALICE, 1_000), (self.BOB, 50), (self.CARA, 0)],
        )
        conn.execute("INSERT INTO server_currency_balances VALUES (?, ?, 7.0)", (GUILD, self.ALICE))
        # Alice holds shares with 3.75 waiting, Bob holds some with none, and
        # Cara sold hers with 2.50 still waiting.
        conn.executemany(
            "INSERT INTO share_holdings VALUES (?, ?, ?, ?, ?)",
            [(GUILD, self.ALICE, 6, 3.75, 12), (GUILD, self.BOB, 2, 0.0, 0), (GUILD, self.CARA, 0, 2.5, 3)],
        )
        conn.execute(
            "INSERT INTO share_listings (guild_id, seller_id, quantity, price_cents, expires_at) "
            "VALUES (?, ?, 2, 20, datetime('now', '+1 day'))", (GUILD, self.ALICE)
        )
        conn.executemany(
            "INSERT INTO share_orders (guild_id, buyer_id, quantity, price_cents, expires_at) "
            "VALUES (?, ?, ?, ?, datetime('now', '+1 day'))",
            [(GUILD, self.BOB, 3, 10), (GUILD, self.BOB, 1, 8), (GUILD, self.CARA, 2, 9)],
        )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def rows(self, sql):
        return [tuple(row) for row in await self.db.fetchall(sql)]

    async def assertConverted(self):
        self.assertEqual(
            await self.rows("SELECT share_ceiling, share_sale_quantity, share_sale_price_cents, "
                            "dividend_pool, treasury FROM server_config"),
            [(20, 5, 13_000, 4.5, 100.0)],                    # 0.13 DragonCoin is 130.00
        )
        self.assertEqual(await self.rows("SELECT quantity, price_cents FROM share_listings"), [(2, 20_000)])
        self.assertEqual(await self.rows("SELECT * FROM share_orders"), [])
        self.assertEqual(
            await self.rows("SELECT user_id, dragoncoin_cents FROM users ORDER BY user_id"),
            [(self.ALICE, 1_000), (self.BOB, 50 + 38), (self.CARA, 18)],
        )
        self.assertEqual(
            await self.rows("SELECT user_id, balance FROM server_currency_balances ORDER BY user_id"),
            [(self.ALICE, 10.75), (self.CARA, 2.5)],
        )
        self.assertEqual(
            await self.rows("SELECT holder_id, shares, dividends_paid FROM share_holdings ORDER BY holder_id"),
            [(self.ALICE, 6, 123.75), (self.BOB, 2, 0.0)],     # 0.12 DragonCoin was 120.00
        )

    async def test_prices_dividends_and_bids_are_carried_over(self):
        await self.assertConverted()

    async def test_the_table_ends_up_as_a_new_one_has_it(self):
        fresh = sqlite3.connect(":memory:")
        fresh.executescript((Path(__file__).parent.parent / "database" / "schema.sql").read_text(encoding="utf-8"))
        query = "SELECT name, type FROM pragma_table_info('share_holdings')"
        self.assertEqual(await self.rows(query), fresh.execute(query).fetchall())
        fresh.close()

    async def test_opening_it_again_changes_nothing(self):
        await self.db.init_schema()
        await self.assertConverted()


class SharesMigrationTests(unittest.IsolatedAsyncioTestCase):
    """Server shares (1.5.2) added five server_config columns, a column on
    government_tax_daily and three tables. A 1.5.1 database has none of them;
    opening it adds them all, empty - no server has shares, a sale, a ceiling or
    anything set aside, and no day recorded dividends."""

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "old.db")

        db = Database(self.path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(self.path)
        for column in ("share_ceiling", "share_ceiling_changed", "share_sale_quantity",
                       "share_sale_price_cents", "dividend_pool"):
            conn.execute(f"ALTER TABLE server_config DROP COLUMN {column}")
        conn.execute("ALTER TABLE government_tax_daily DROP COLUMN dividends")
        for table in ("share_holdings", "share_listings", "share_orders"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("INSERT INTO server_config (guild_id, treasury) VALUES (?, 12.5)", (GUILD,))
        conn.execute(
            "INSERT INTO government_tax_daily (guild_id, day, amount) VALUES (?, '2026-11-20', 3.0)", (GUILD,)
        )
        conn.commit()
        conn.close()

        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def test_every_server_starts_with_no_shares(self):
        row = await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (GUILD,))
        self.assertEqual(
            (row["share_ceiling"], row["share_sale_quantity"], row["share_sale_price_cents"], row["dividend_pool"]),
            (0, 0, 0, 0.0),
        )
        self.assertIsNone(row["share_ceiling_changed"])
        self.assertEqual(row["treasury"], 12.5, "the treasury is untouched")

    async def test_past_revenue_recorded_no_dividends(self):
        row = await self.db.fetchone("SELECT amount, dividends FROM government_tax_daily")
        self.assertEqual((row["amount"], row["dividends"]), (3.0, 0.0))

    async def test_the_share_tables_exist_and_are_empty(self):
        for table in ("share_holdings", "share_listings", "share_orders"):
            with self.subTest(table=table):
                row = await self.db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
                self.assertEqual(row["n"], 0)

    async def test_opening_it_again_changes_nothing(self):
        await self.db.init_schema()
        row = await self.db.fetchone("SELECT share_ceiling FROM server_config WHERE guild_id = ?", (GUILD,))
        self.assertEqual(row["share_ceiling"], 0)


class QueueMultiplierMigrationTests(unittest.IsolatedAsyncioTestCase):
    """1.5.2 replaced <machine>_max_queue, a cap an admin set with /setup
    max_queue, with the Mayor's multiplier on the machine's default. Opening a
    1.5.1 database turns each cap into the nearest multiplier, once, and leaves
    the old columns for 1.5.1 to read if 1.5.2 is rolled back; the old shape is
    made the way DragonCoinMigrationTests makes its own.
    """

    OLD_DEFAULTS = {"furnace": 25, "blast_furnace": 5, "factory": 5, "press": 1, "scrapper": 5}

    OLD_CAPS = {"furnace": 50, "blast_furnace": 18, "factory": 15, "press": 50, "scrapper": 2}

    async def build_old(self, name):
        """A 1.5.1 database, not yet opened by this version."""
        path = str(Path(self._dir.name) / name)
        db = Database(path)
        await db.init_schema()
        db.close()

        conn = sqlite3.connect(path)
        for machine, default in self.OLD_DEFAULTS.items():
            conn.execute(f"ALTER TABLE server_config DROP COLUMN {machine}_queue_multiplier")
            conn.execute(f"ALTER TABLE server_config DROP COLUMN {machine}_queue_changed")
            conn.execute(
                f"ALTER TABLE server_config ADD COLUMN {machine}_max_queue INTEGER NOT NULL DEFAULT {default}"
            )
        # One server nobody configured, and one whose admin changed every cap:
        # to a step, between two, halfway between two, past the top, and below
        # the default.
        conn.execute("INSERT INTO server_config (guild_id, furnace_level) VALUES (?, 3)", (GUILD,))
        conn.execute(
            "INSERT INTO server_config (guild_id, furnace_max_queue, blast_furnace_max_queue, "
            "factory_max_queue, press_max_queue, scrapper_max_queue) VALUES (?, ?, ?, ?, ?, ?)",
            (GUILD + 1, *self.OLD_CAPS.values()),
        )
        conn.commit()
        conn.close()
        return path

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = await self.build_old("old.db")
        self.db = Database(self.path)
        await self.db.init_schema()

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def multipliers(self, guild_id):
        row = await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (guild_id,))
        return {machine: row[f"{machine}_queue_multiplier"] for machine in self.OLD_DEFAULTS}

    async def test_a_server_on_the_defaults_is_at_x1(self):
        self.assertEqual(await self.multipliers(GUILD), dict.fromkeys(self.OLD_DEFAULTS, 1))
        room = await queue_room(self.db, GUILD, USER, "furnace", 75)
        self.assertEqual((room.effective, room.fits), (75, True), "its cap is what it was")

    async def test_a_custom_cap_goes_to_the_nearest_multiplier(self):
        self.assertEqual(
            await self.multipliers(GUILD + 1),
            {"furnace": 2, "blast_furnace": 4, "factory": 4, "press": 16, "scrapper": 1},
        )

    async def test_the_old_caps_are_left_for_a_rollback(self):
        for guild_id, caps in ((GUILD, self.OLD_DEFAULTS), (GUILD + 1, self.OLD_CAPS)):
            row = await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (guild_id,))
            self.assertEqual({machine: row[f"{machine}_max_queue"] for machine in caps}, caps)

    async def test_a_restart_does_not_undo_what_the_mayor_set(self):
        await self.db.execute(
            "UPDATE server_config SET furnace_queue_multiplier = 8 WHERE guild_id = ?", (GUILD + 1,)
        )
        self.db.close()
        self.db = Database(self.path)
        await self.db.init_schema()
        self.assertEqual((await self.multipliers(GUILD + 1))["furnace"], 8)

    async def test_an_interrupted_conversion_is_done_again(self):
        path = await self.build_old("interrupted.db")
        db = Database(path)
        with mock.patch("data.materials.nearest_queue_multiplier", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                await db.init_schema()
        db.close()
        self.db.close()
        self.db = Database(path)
        await self.db.init_schema()
        self.assertEqual((await self.multipliers(GUILD + 1))["furnace"], 2)

    async def test_the_mayor_can_change_every_limit_at_once(self):
        row = await self.db.fetchone("SELECT * FROM server_config WHERE guild_id = ?", (GUILD + 1,))
        for machine in self.OLD_DEFAULTS:
            self.assertIsNone(row[f"{machine}_queue_changed"])

    async def test_opening_it_again_changes_nothing(self):
        before = await self.multipliers(GUILD + 1)
        await self.db.init_schema()
        self.assertEqual(await self.multipliers(GUILD + 1), before)


if __name__ == "__main__":
    unittest.main()
