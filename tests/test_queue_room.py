"""
Tests for the per-user queue cap, which as of 1.1 scales with the machine's
level.

queue_room replaced four near-identical copies of this check across the
furnace, factory and press, so these run once against the shared helper rather
than three times against three copies. The arithmetic itself is
effective_max_queue; what's tested here is that the right numbers reach it and
that one machine's queue can't consume another's.
"""
import tempfile
import unittest
from pathlib import Path

from database.db import Database
from data.materials import (
    MACHINE_DEFAULT_QUEUES,
    QUEUE_MULTIPLIERS,
    effective_max_queue,
    machine_queue_base,
    nearest_queue_multiplier,
)
from utils.db_helpers import (
    MACHINES,
    ensure_server_row,
    queue_full_message,
    queue_room,
)
from utils.embeds import queue_limit_field_value, word_count

GUILD = 8484
USER = 4242
OTHER_USER = 9999


class EffectiveMaxQueueTests(unittest.TestCase):
    def test_the_cap_is_the_base_times_the_level(self):
        self.assertEqual(effective_max_queue(5, 1), 5)
        self.assertEqual(effective_max_queue(5, 2), 10)
        self.assertEqual(effective_max_queue(25, 4), 100)

    def test_a_level_one_machine_is_unchanged(self):
        # Nothing may regress for a server that has never leveled anything.
        for base in (1, 5, 25, 50):
            self.assertEqual(effective_max_queue(base, 1), base)

    def test_a_zero_level_is_floored_rather_than_zeroing_the_queue(self):
        # Defensive: nothing decrements a level, but a zero here would make the
        # machine unusable rather than merely stingy.
        self.assertEqual(effective_max_queue(5, 0), 5)

    def test_each_infrastructure_enhancement_doubles_the_cap(self):
        # 1.5: the cap is multiplied by the machine's enhancement as well as
        # its level, the same 2^n enhancement_speed gives its speed.
        self.assertEqual(effective_max_queue(5, 2, 0), 10)
        self.assertEqual(effective_max_queue(5, 2, 1), 20)
        self.assertEqual(effective_max_queue(5, 3, 2), 60)
        self.assertEqual(effective_max_queue(1, 1, 3), 8)


class QueueMultiplierTests(unittest.TestCase):
    """The Mayor's multiples of the default (1.5.2), and how a cap an admin had
    set before then was turned into one."""

    def test_every_machine_has_a_default(self):
        self.assertEqual(set(MACHINE_DEFAULT_QUEUES), set(MACHINES))

    def test_the_steps_double_from_the_default(self):
        self.assertEqual(QUEUE_MULTIPLIERS, (1, 2, 4, 8, 16))
        self.assertEqual([machine_queue_base("furnace", m) for m in QUEUE_MULTIPLIERS], [25, 50, 100, 200, 400])
        self.assertEqual([machine_queue_base("press", m) for m in QUEUE_MULTIPLIERS], [1, 2, 4, 8, 16])

    def test_a_cap_already_on_a_step_keeps_its_value(self):
        for machine in MACHINES:
            for multiplier in QUEUE_MULTIPLIERS:
                with self.subTest(machine=machine, multiplier=multiplier):
                    base = machine_queue_base(machine, multiplier)
                    self.assertEqual(nearest_queue_multiplier(machine, base), multiplier)

    def test_a_cap_between_steps_goes_to_the_nearer(self):
        self.assertEqual(nearest_queue_multiplier("furnace", 37), 1)  # 12 from 25, 13 from 50
        self.assertEqual(nearest_queue_multiplier("furnace", 38), 2)
        self.assertEqual(nearest_queue_multiplier("factory", 14), 2)
        self.assertEqual(nearest_queue_multiplier("factory", 16), 4)

    def test_a_cap_halfway_between_steps_goes_to_the_larger(self):
        self.assertEqual(nearest_queue_multiplier("factory", 15), 4)
        self.assertEqual(nearest_queue_multiplier("press", 3), 4)
        self.assertEqual(nearest_queue_multiplier("press", 12), 16)

    def test_a_cap_past_either_end_goes_to_that_end(self):
        # /setup max_queue took 1 to 50.
        self.assertEqual(nearest_queue_multiplier("furnace", 1), 1)
        self.assertEqual(nearest_queue_multiplier("press", 50), 16)


class QueueRoomTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._dir.name) / "test.db"))
        await self.db.init_schema()
        await ensure_server_row(self.db, GUILD)

    async def asyncTearDown(self):
        self.db.close()
        self._dir.cleanup()

    async def set_machine(self, machine, multiplier, level, enhancement=0):
        await self.db.execute(
            f"UPDATE server_config SET {machine}_queue_multiplier = ?, {machine}_level = ?, "
            f"{machine}_enhancement_level = ? WHERE guild_id = ?",
            (multiplier, level, enhancement, GUILD),
        )

    async def queue(self, machine, quantity, user_id=USER, status="queued"):
        await self.db.execute(
            "INSERT INTO production_jobs (guild_id, user_id, job_type, target_id, quantity, status) "
            "VALUES (?, ?, ?, 'iron', ?, ?)",
            (GUILD, user_id, machine, quantity, status),
        )


class QueueRoomTests(QueueRoomTestCase):
    async def test_it_reports_the_effective_cap_not_the_base(self):
        await self.set_machine("furnace", 1, 3)
        room = await queue_room(self.db, GUILD, USER, "furnace", 1)
        self.assertEqual((room.base, room.level, room.effective), (25, 3, 75))

    async def test_the_mayors_multiplier_raises_the_base(self):
        await self.set_machine("furnace", 4, 3, enhancement=1)
        room = await queue_room(self.db, GUILD, USER, "furnace", 600)
        self.assertEqual((room.base, room.effective), (100, 600))
        self.assertTrue(room.fits)  # 25 * 4 * 3 * 2
        self.assertFalse((await queue_room(self.db, GUILD, USER, "furnace", 601)).fits)

    async def test_an_enhanced_machine_multiplies_the_cap(self):
        await self.set_machine("press", 1, 3, enhancement=1)
        await self.queue("press", 5)
        room = await queue_room(self.db, GUILD, USER, "press", 1)
        self.assertEqual((room.base, room.level, room.enhancement, room.effective), (1, 3, 1, 6))
        self.assertTrue(room.fits)  # 5 + 1 <= 1 * 3 * 2
        self.assertFalse((await queue_room(self.db, GUILD, USER, "press", 2)).fits)

    async def test_a_levelled_machine_allows_more_than_its_base(self):
        await self.set_machine("factory", 1, 2)
        await self.queue("factory", 7)
        room = await queue_room(self.db, GUILD, USER, "factory", 3)
        self.assertTrue(room.fits)  # 7 + 3 <= 5 * 2

    async def test_exactly_filling_the_cap_still_fits(self):
        await self.set_machine("factory", 1, 2)
        await self.queue("factory", 6)
        self.assertTrue((await queue_room(self.db, GUILD, USER, "factory", 4)).fits)
        self.assertFalse((await queue_room(self.db, GUILD, USER, "factory", 5)).fits)

    async def test_it_counts_items_rather_than_jobs(self):
        await self.set_machine("furnace", 1, 1)
        await self.queue("furnace", 20)
        room = await queue_room(self.db, GUILD, USER, "furnace", 10)
        self.assertEqual(room.queued, 20)
        self.assertFalse(room.fits)

    async def test_completed_jobs_stop_counting(self):
        await self.set_machine("furnace", 1, 1)
        await self.queue("furnace", 25, status="complete")
        room = await queue_room(self.db, GUILD, USER, "furnace", 25)
        self.assertEqual(room.queued, 0)
        self.assertTrue(room.fits)

    async def test_in_progress_jobs_still_count(self):
        await self.set_machine("furnace", 1, 1)
        await self.queue("furnace", 25, status="in_progress")
        self.assertFalse((await queue_room(self.db, GUILD, USER, "furnace", 1)).fits)

    async def test_one_machines_queue_does_not_consume_another(self):
        for machine in MACHINES:
            await self.set_machine(machine, 1, 1)
            await self.queue(machine, 5)
        for machine in MACHINES:
            with self.subTest(machine=machine):
                room = await queue_room(self.db, GUILD, USER, machine, 1)
                self.assertEqual(room.queued, 5)

    async def test_one_users_queue_does_not_consume_anothers(self):
        await self.set_machine("furnace", 1, 1)
        await self.queue("furnace", 25, user_id=OTHER_USER)
        room = await queue_room(self.db, GUILD, USER, "furnace", 25)
        self.assertEqual(room.queued, 0)
        self.assertTrue(room.fits)

    async def test_every_machine_can_be_asked_about(self):
        # The whitelist is what makes interpolating `machine` into the column
        # names safe, so it has to actually cover every machine.
        for machine in MACHINES:
            with self.subTest(machine=machine):
                self.assertIsNotNone(await queue_room(self.db, GUILD, USER, machine, 1))

    async def test_an_unknown_machine_is_refused_rather_than_interpolated(self):
        with self.assertRaises(ValueError):
            await queue_room(self.db, GUILD, USER, "furnace_level; DROP TABLE drills--", 1)

    async def test_a_server_with_no_config_row_does_not_crash(self):
        self.assertFalse((await queue_room(self.db, 12345, USER, "furnace", 1)).fits)


class QueueFullMessageTests(QueueRoomTestCase):
    async def test_the_rejection_explains_where_the_number_came_from(self):
        """A player who read "5 per level" and is being refused at 15 needs
        the multiplier spelled out, or the cap reads as a bug."""
        await self.set_machine("factory", 1, 3)
        await self.queue("factory", 15)
        room = await queue_room(self.db, GUILD, USER, "factory", 1)
        message = queue_full_message("factory", room)
        self.assertIn("15", message)   # the effective cap
        self.assertIn("5", message)    # the base
        self.assertIn("3", message)    # the level
        self.assertIn("factory", message)
        self.assertNotIn("enhance", message, "no enhancement, no mention of one")

    async def test_the_rejection_names_the_enhancement_multiplier(self):
        await self.set_machine("factory", 1, 3, enhancement=2)
        await self.queue("factory", 60)
        room = await queue_room(self.db, GUILD, USER, "factory", 1)
        message = queue_full_message("factory", room)
        self.assertIn("60", message)
        self.assertIn("×4", message)
        self.assertIn("enhance", message)
        self.assertLessEqual(word_count(message), 40)


class QueueLimitFieldTests(unittest.TestCase):
    def test_a_level_one_unenhanced_machine_shows_just_the_cap(self):
        self.assertEqual(queue_limit_field_value(5, 1), "**5** items per user")

    def test_the_level_multiplier_is_spelled_out(self):
        self.assertEqual(queue_limit_field_value(5, 3), "**15** items per user\n(5 × level 3)")

    def test_the_enhancement_multiplier_is_spelled_out(self):
        self.assertEqual(
            queue_limit_field_value(5, 3, enhancement=1),
            "**30** items per user\n(5 × level 3 × 2 enhanced)",
        )
        self.assertEqual(
            queue_limit_field_value(5, 1, enhancement=2),
            "**20** items per user\n(5 × 4 enhanced)",
        )

    def test_the_mayors_multiplier_is_spelled_out(self):
        self.assertEqual(
            queue_limit_field_value(5, 3, enhancement=1, multiplier=4),
            "**120** items per user\n(5 × 4 from the Mayor × level 3 × 2 enhanced)",
        )
        self.assertEqual(
            queue_limit_field_value(5, 1, multiplier=2),
            "**10** items per user\n(5 × 2 from the Mayor)",
        )

    def test_the_blast_furnace_counts_batches(self):
        self.assertIn("batches", queue_limit_field_value(5, 2, unit="batch", enhancement=1))


if __name__ == "__main__":
    unittest.main()
