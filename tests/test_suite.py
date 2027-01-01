"""
Unit and Integration Test Suite for Dorm Inspector Bot
Verifies pairing validation, rotation math, database persistence, and fine rules.
"""

import asyncio
import hashlib
import hmac
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db

class TestDormInspectorBot(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        # Set up a temporary database file for test isolation
        try:
            self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        except TypeError:
            self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_dorm.db"
        self._orig_db_path = db.DB_PATH
        db.DB_PATH = self.db_path
        self._orig_default_ids = (
            config.GROUP_ID,
            config.DEFAULT_GROUP_ID,
            config.TOPIC_ID,
            config.DEFAULT_TOPIC_ID,
            config.ADMIN_ID,
            config.DEFAULT_ADMIN_ID,
        )
        config.GROUP_ID = config.DEFAULT_GROUP_ID = -1002378440774
        config.TOPIC_ID = config.DEFAULT_TOPIC_ID = 2031
        config.ADMIN_ID = config.DEFAULT_ADMIN_ID = 6163528558

    def tearDown(self):
        (
            config.GROUP_ID,
            config.DEFAULT_GROUP_ID,
            config.TOPIC_ID,
            config.DEFAULT_TOPIC_ID,
            config.ADMIN_ID,
            config.DEFAULT_ADMIN_ID,
        ) = self._orig_default_ids
        db.DB_PATH = self._orig_db_path
        self.temp_dir.cleanup()

    def test_members_validation_success(self):
        """Verify that default 8 members and 4 pairs load cleanly."""
        self.assertEqual(len(config.MEMBERS), 8)
        self.assertEqual(len(config.PAIRS), 4)
        for p in config.PAIRS:
            self.assertEqual(len(p), 2)

    def test_members_validation_missing_in_pair(self):
        """Verify startup failure when a member is missing from pairs."""
        invalid_data = {
            "members": [
                {"user_id": 1, "name": "Alice"},
                {"user_id": 2, "name": "Bob"},
                {"user_id": 3, "name": "Charlie"},
                {"user_id": 4, "name": "David"}
            ],
            "pairs": [
                ["Alice", "Bob"]
                # Charlie and David missing
            ]
        }
        temp_file = Path(self.temp_dir.name) / "invalid_members.json"
        with open(temp_file, "w") as f:
            json.dump(invalid_data, f)

        with self.assertRaises(SystemExit) as ctx:
            config.load_and_validate_members(temp_file)
        self.assertIn("CRITICAL ERROR", str(ctx.exception))

    def test_members_validation_duplicate_in_pair(self):
        """Verify startup failure when a member appears in more than one pair."""
        invalid_data = {
            "members": [
                {"user_id": 1, "name": "Alice"},
                {"user_id": 2, "name": "Bob"},
                {"user_id": 3, "name": "Charlie"},
                {"user_id": 4, "name": "David"}
            ],
            "pairs": [
                ["Alice", "Bob"],
                ["Alice", "Charlie"],  # Alice in 2 pairs
                ["David", "Bob"]
            ]
        }
        temp_file = Path(self.temp_dir.name) / "dup_members.json"
        with open(temp_file, "w") as f:
            json.dump(invalid_data, f)

        with self.assertRaises(SystemExit):
            config.load_and_validate_members(temp_file)

    def test_rotation_schedule_and_cycling(self):
        """Verify the rotation uses Monday weeks and cycles independently of a fixed date."""
        start = config.START_BASE_MONDAY
        self.assertEqual(start.weekday(), 0)

        w_before = config.get_week_info(start - timedelta(days=4))
        self.assertLessEqual(w_before.week_number, 0)
        self.assertEqual(w_before.cleaner1.name, "Bilisuma")
        self.assertEqual(w_before.cleaner2.name, "Nahom")

        w1 = config.get_week_info(start)
        self.assertEqual(w1.week_number, 1)
        self.assertEqual(w1.cleaner1.name, "Bilisuma")
        self.assertEqual(w1.cleaner2.name, "Nahom")
        self.assertEqual(w1.week_start, start.isoformat())
        self.assertEqual(w1.friday_date, start + timedelta(days=4))

        w1_wed = config.get_week_info(start + timedelta(days=2))
        self.assertEqual(w1_wed.week_number, 1)
        self.assertEqual(w1_wed.cleaner1.name, "Bilisuma")

        w1_fri = config.get_week_info(start + timedelta(days=4))
        self.assertEqual(w1_fri.week_number, 1)
        self.assertEqual(w1_fri.friday_date, start + timedelta(days=4))

        w2 = config.get_week_info(start + timedelta(weeks=1))
        self.assertEqual(w2.week_number, 2)
        self.assertEqual(w2.cleaner1.name, "Hassan")
        self.assertEqual(w2.cleaner2.name, "Mintesnot")
        self.assertEqual(w2.week_start, (start + timedelta(weeks=1)).isoformat())
        self.assertEqual(w2.friday_date, start + timedelta(weeks=1, days=4))

        w3 = config.get_week_info(start + timedelta(weeks=2))
        self.assertEqual(w3.week_number, 3)
        self.assertEqual(w3.cleaner1.name, "Dawit")
        self.assertEqual(w3.cleaner2.name, "Zeftret")

        w4 = config.get_week_info(start + timedelta(weeks=3))
        self.assertEqual(w4.week_number, 4)
        self.assertEqual(w4.cleaner1.name, "Ahmed")
        self.assertEqual(w4.cleaner2.name, "Yonatan")

        w5 = config.get_week_info(start + timedelta(weeks=4))
        self.assertEqual(w5.week_number, 5)
        self.assertEqual(w5.cleaner1.name, "Bilisuma")
        self.assertEqual(w5.cleaner2.name, "Nahom")

    def test_next_or_current_monday_calculation(self):
        self.assertEqual(
            config.get_next_or_current_monday(date(2026, 12, 7)),
            date(2026, 12, 7)
        )
        self.assertEqual(
            config.get_next_or_current_monday(date(2026, 12, 9)),
            date(2026, 12, 14)
        )
        self.assertEqual(
            config.get_next_or_current_monday(date(2026, 12, 13)),
            date(2026, 12, 14)
        )

    async def test_db_week_creation_and_approver_selection(self):
        """Test week initialization in DB and approver selection."""
        await db.init_db()

        w_info = config.get_week_info(config.START_BASE_MONDAY)
        eligible = [
            m.user_id for m in config.MEMBERS
            if m.user_id not in (w_info.cleaner1.user_id, w_info.cleaner2.user_id)
        ]
        self.assertEqual(len(eligible), 6, "Must have exactly 6 non-cleaning members as eligible approvers")

        record = await db.get_or_create_week(
            w_info.week_start,
            w_info.week_number,
            w_info.cleaner1.user_id,
            w_info.cleaner2.user_id,
            eligible
        )
        self.assertEqual(record["week_start"], w_info.week_start)
        self.assertIn(record["approver_id"], eligible)
        self.assertNotIn(record["approver_id"], (w_info.cleaner1.user_id, w_info.cleaner2.user_id))

        # Test idempotence: calling again returns the exact same approver
        record2 = await db.get_or_create_week(
            w_info.week_start,
            w_info.week_number,
            w_info.cleaner1.user_id,
            w_info.cleaner2.user_id,
            eligible
        )
        self.assertEqual(record["approver_id"], record2["approver_id"])

    async def test_fines_ledger_and_markpaid(self):
        """Test fine generation (50 ETB each) and marking paid."""
        await db.init_db()

        w_info = config.get_week_info(config.START_BASE_MONDAY)
        c1 = w_info.cleaner1
        c2 = w_info.cleaner2

        # Create fines for week
        await db.create_fines_for_week(
            week_start=w_info.week_start,
            cleaner1_id=c1.user_id,
            cleaner1_name=c1.name,
            cleaner2_id=c2.user_id,
            cleaner2_name=c2.name,
            fine_each=50
        )

        # Verify fines created
        unpaid_c1 = await db.get_user_unpaid_total(c1.user_id)
        unpaid_c2 = await db.get_user_unpaid_total(c2.user_id)
        self.assertEqual(unpaid_c1, 50)
        self.assertEqual(unpaid_c2, 50)

        # Verify idempotency: calling again does not duplicate fines
        await db.create_fines_for_week(
            week_start=w_info.week_start,
            cleaner1_id=c1.user_id,
            cleaner1_name=c1.name,
            cleaner2_id=c2.user_id,
            cleaner2_name=c2.name,
            fine_each=50
        )
        self.assertEqual(await db.get_user_unpaid_total(c1.user_id), 50)

        # Mark paid for cleaner 1
        count = await db.mark_fines_paid(c1.user_id, admin_id=config.ADMIN_ID)
        self.assertEqual(count, 1)
        self.assertEqual(await db.get_user_unpaid_total(c1.user_id), 0)
        self.assertEqual(await db.get_user_unpaid_total(c2.user_id), 50)

    async def test_photo_and_approval_workflow(self):
        """Test photo submission, approval, and rejection state transitions."""
        await db.init_db()

        w_info = config.get_week_info(config.START_BASE_MONDAY)
        c1 = w_info.cleaner1
        c2 = w_info.cleaner2

        week = await db.get_or_create_week(
            w_info.week_start, w_info.week_number, c1.user_id, c2.user_id, [config.MEMBERS[2].user_id]
        )

        # Initial photo status should be 'none'
        self.assertEqual(week["photo_status"], "none")

        # Cleaner submits photo
        self.assertTrue(await db.submit_photo(
            w_info.week_start, file_id="photo_12345", user_id=c1.user_id
        ))
        self.assertFalse(await db.submit_photo(
            w_info.week_start, file_id="photo_from_partner", user_id=c2.user_id
        ))
        week_after_photo = await db.get_week(w_info.week_start)
        self.assertEqual(week_after_photo["photo_status"], "submitted")
        self.assertEqual(week_after_photo["photo_file_id"], "photo_12345")
        self.assertEqual(week_after_photo["photo_submitted_by"], c1.user_id)

        # Approver approves photo
        await db.update_photo_status(w_info.week_start, status="approved", final_status="completed")
        week_approved = await db.get_week(w_info.week_start)
        self.assertEqual(week_approved["photo_status"], "approved")
        self.assertEqual(week_approved["final_status"], "completed")

    async def test_partner_does_not_need_to_submit_a_second_photo(self):
        """Once one cleaner submits proof, the partner is told to wait for review."""
        from handlers.cleaning import handle_cleaner_done, photo_message_handler

        await db.init_db()
        dorm_id = -1005555001
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=105,
            dorm_name="Shared Proof Dorm",
            start_date="2026-11-23"
        )
        for user_id, name in (
            (102, "Cleaner A"),
            (103, "Cleaner B"),
            (104, "Approver"),
            (105, "Admin"),
        ):
            await db.add_dorm_member(dorm_id, user_id, name)
        await db.set_dorm_pairs(dorm_id, [(102, 103), (104, 105)])
        await db.get_or_create_week(
            "2026-11-23", 1, 102, 103, [104, 105], dorm_id=dorm_id
        )
        self.assertTrue(await db.submit_photo(
            "2026-11-23", "shared-proof", 102, dorm_id=dorm_id
        ))

        done_update = MagicMock()
        done_update.effective_user.id = 103
        done_update.effective_message.chat.type = "private"
        done_update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.bot.send_photo = AsyncMock()
        context.bot.send_message = AsyncMock()
        context.bot.get_me = AsyncMock(return_value=MagicMock(username="DormTestBot"))
        photo_update = MagicMock()
        photo_update.effective_user.id = 103
        photo_update.effective_user.first_name = "Cleaner B"
        photo_update.effective_chat.type = "private"
        photo_update.message.photo = [MagicMock(file_id="updated-proof")]
        photo_update.message.caption = None
        photo_update.message.reply_text = AsyncMock()

        with (
            patch("config.get_current_date", return_value=date(2026, 11, 24)),
            patch(
                "config.get_current_time",
                return_value=datetime(2026, 11, 24, 15, 0, tzinfo=config.TIMEZONE)
            ),
        ):
            await handle_cleaner_done(
                done_update, context, 103, dorm_id=dorm_id, week_start="2026-11-23"
            )
            await photo_message_handler(photo_update, context)

        self.assertIn(
            "no second photo is needed",
            done_update.effective_message.reply_text.call_args.args[0].lower()
        )
        # If the partner explicitly sends a new photo before approval, it replaces the pending proof and reaches the approver
        self.assertIn(
            "sent privately",
            photo_update.message.reply_text.call_args.args[0].lower()
        )
        context.bot.send_photo.assert_awaited_once()
        self.assertEqual(context.bot.send_photo.call_args.kwargs.get("photo"), "updated-proof")
        week_updated = await db.get_week("2026-11-23", dorm_id=dorm_id)
        self.assertEqual(week_updated["photo_file_id"], "updated-proof")
        self.assertEqual(week_updated["photo_submitted_by"], 103)

    async def test_approval_awards_tiered_early_bonus_once(self):
        """Approved cleaners receive their rating plus the weekday bonus exactly once."""
        await db.init_db()
        dorm_id = -1005555111
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=104, dorm_name="Bonus Test Dorm")
        for user_id, name in ((102, "Cleaner A"), (103, "Cleaner B"), (104, "Approver")):
            await db.add_dorm_member(dorm_id, user_id, name)

        week_start = "2026-11-23"
        await db.get_or_create_week(
            week_start, 1, 102, 103, [104], dorm_id=dorm_id
        )
        first_cleaned_at = datetime(2026, 11, 24, 14, 0, tzinfo=config.TIMEZONE)
        with patch("config.get_current_time", return_value=first_cleaned_at):
            self.assertTrue(await db.mark_done_reported(week_start, dorm_id, user_id=102))
        with patch("config.get_current_time", return_value=datetime(2026, 11, 24, 15, 0, tzinfo=config.TIMEZONE)):
            self.assertTrue(await db.mark_done_reported(week_start, dorm_id, user_id=103))
        with patch("config.get_current_time", return_value=datetime(2026, 11, 24, 16, 0, tzinfo=config.TIMEZONE)):
            self.assertTrue(await db.submit_photo(week_start, "bonus-photo", 102, dorm_id))
        first_submission = await db.get_week(week_start, dorm_id=dorm_id)
        self.assertEqual(first_submission["done_reported_at"], first_cleaned_at.isoformat())
        self.assertTrue(await db.reject_week_photo(week_start, dorm_id))
        resubmission_cleaned_at = datetime(2026, 11, 24, 17, 0, tzinfo=config.TIMEZONE)
        with patch("config.get_current_time", return_value=resubmission_cleaned_at):
            self.assertTrue(await db.mark_done_reported(week_start, dorm_id, user_id=102))
        with patch("config.get_current_time", return_value=datetime(2026, 11, 24, 18, 0, tzinfo=config.TIMEZONE)):
            self.assertTrue(await db.submit_photo(week_start, "bonus-photo-resubmitted", 102, dorm_id))
        week_after_submission = await db.get_week(week_start, dorm_id=dorm_id)
        self.assertEqual(week_after_submission["done_reported_at"], resubmission_cleaned_at.isoformat())
        self.assertEqual(
            db.config.format_local_datetime(week_after_submission["done_reported_at"]),
            "Tue, Nov 24 at 05:00 PM"
        )

        reward = await db.approve_week_and_award_tokens(
            week_start, dorm_id=dorm_id, rating=4, review_text="Great job"
        )
        self.assertEqual(reward, {"tokens_each": 24, "early_bonus": 4, "approver_bonus": 5})
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 102), 24)
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 103), 24)
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 104), 5)
        self.assertIsNone(await db.approve_week_and_award_tokens(
            week_start, dorm_id=dorm_id, rating=4, review_text="Duplicate"
        ))
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 102), 24)

        for offset, expected_bonus in enumerate((5, 4, 3, 2, 1, 0, 0)):
            day = date(2026, 11, 23) + timedelta(days=offset)
            timestamp = datetime.combine(day, datetime.min.time()).replace(
                tzinfo=config.TIMEZONE
            ).isoformat()
            self.assertEqual(db._early_cleaning_bonus(week_start, timestamp), expected_bonus)

    async def test_reminder_claim_enforces_six_hour_interval_and_stops_after_report(self):
        """Reminder claims are atomic, spaced six hours apart, and stop after a cleaning report."""
        await db.init_db()
        dorm_id = -1005555222
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=104, dorm_name="Reminder Test Dorm")
        for user_id, name in ((102, "Cleaner A"), (103, "Cleaner B"), (104, "Approver")):
            await db.add_dorm_member(dorm_id, user_id, name)

        week_start = "2026-11-23"
        await db.get_or_create_week(week_start, 1, 102, 103, [104], dorm_id=dorm_id)
        with patch("config.get_current_time", return_value=datetime(2026, 11, 23, 8, tzinfo=config.TIMEZONE)):
            await db.mark_announced(week_start, dorm_id=dorm_id)

        with patch("config.get_current_time", return_value=datetime(2026, 11, 23, 14, tzinfo=config.TIMEZONE)):
            self.assertTrue(await db.claim_week_reminder(week_start, dorm_id=dorm_id))
        with patch("config.get_current_time", return_value=datetime(2026, 11, 23, 19, 59, tzinfo=config.TIMEZONE)):
            self.assertFalse(await db.claim_week_reminder(week_start, dorm_id=dorm_id))
        with patch("config.get_current_time", return_value=datetime(2026, 11, 23, 20, tzinfo=config.TIMEZONE)):
            self.assertTrue(await db.claim_week_reminder(week_start, dorm_id=dorm_id))
            self.assertTrue(await db.mark_done_reported(week_start, dorm_id, user_id=102))
            self.assertFalse(await db.claim_week_reminder(week_start, dorm_id=dorm_id))
            self.assertTrue(await db.submit_photo(week_start, "reminder-photo", 102, dorm_id))
            self.assertFalse(await db.claim_week_reminder(week_start, dorm_id=dorm_id))

    async def test_cleaner_reminder_allows_eight_pm_but_not_after(self):
        """The daytime reminder window includes 8 PM, but excludes later sends."""
        from scheduler import send_dorm_cleaner_reminder

        dorm_id = -1005555223
        week_info = MagicMock(
            week_number=1,
            week_start="2026-11-23",
            friday_date=date(2026, 11, 27),
            cleaners=[(102, "Cleaner A"), (103, "Cleaner B")],
        )
        context = MagicMock()
        with (
            patch("scheduler.db.get_dorm", new_callable=AsyncMock, return_value={"is_active": 1}),
            patch("scheduler.db.get_dorm_members", new_callable=AsyncMock, return_value=[
                {"user_id": 102, "name": "Cleaner A"},
                {"user_id": 103, "name": "Cleaner B"},
            ]),
            patch("scheduler.db.get_dorm_pairs", new_callable=AsyncMock, return_value=[{}]),
            patch("scheduler.get_dorm_week_info", return_value=week_info),
            patch("scheduler.db.get_week", new_callable=AsyncMock, return_value={
                "final_status": "pending",
                "photo_status": "none",
                "cleaner1_id": 102,
                "cleaner2_id": 103,
            }),
            patch("scheduler.db.claim_week_reminder", new_callable=AsyncMock, return_value=True) as claim,
            patch("scheduler.send_dm_with_fallback", new_callable=AsyncMock),
            patch("scheduler.config.get_meme_file", return_value=None),
        ):
            sent_at_eight = datetime(2026, 11, 23, 20, 0, tzinfo=config.TIMEZONE)
            self.assertTrue(await send_dorm_cleaner_reminder(
                context, dorm_id, now_date=sent_at_eight.date(), now_time=sent_at_eight
            ))
            claim.assert_awaited_once()

            claim.reset_mock()
            sent_after_eight = datetime(2026, 11, 23, 20, 1, tzinfo=config.TIMEZONE)
            self.assertFalse(await send_dorm_cleaner_reminder(
                context, dorm_id, now_date=sent_after_eight.date(), now_time=sent_after_eight
            ))
            claim.assert_not_awaited()

    async def test_friday_deadline_fines_unapproved_week_once(self):
        """Friday closure records fines once and makes the week final."""
        await db.init_db()
        dorm_id = -1005555333
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=104, dorm_name="Deadline Test Dorm")
        for user_id, name in ((102, "Cleaner A"), (103, "Cleaner B"), (104, "Approver")):
            await db.add_dorm_member(dorm_id, user_id, name)

        week_start = "2026-11-23"
        await db.get_or_create_week(week_start, 1, 102, 103, [104], dorm_id=dorm_id)
        outcome = await db.finalize_week_fined(week_start, dorm_id=dorm_id, fine_total=100)
        self.assertEqual(outcome["fine_each"], 50)
        self.assertEqual((await db.get_week(week_start, dorm_id=dorm_id))["final_status"], "fined")
        self.assertIsNone(await db.finalize_week_fined(week_start, dorm_id=dorm_id, fine_total=100))
        self.assertEqual(await db.get_user_unpaid_total(102, dorm_id=dorm_id), 50)
        self.assertEqual(await db.get_user_unpaid_total(103, dorm_id=dorm_id), 50)

    async def test_friday_fine_shares_cover_three_cleaners_without_losing_total(self):
        """A three-cleaner fine is split fairly and the ledger still sums to the configured total."""
        await db.init_db()
        dorm_id = -1005555334
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=104, dorm_name="Three Cleaner Fine Dorm")
        for user_id, name in ((102, "Cleaner A"), (103, "Cleaner B"), (104, "Cleaner C"), (105, "Approver")):
            await db.add_dorm_member(dorm_id, user_id, name)
        await db.get_or_create_week(
            "2026-11-23", 1, 102, 103, [105], dorm_id=dorm_id, cleaner3_id=104
        )

        outcome = await db.finalize_week_fined("2026-11-23", dorm_id=dorm_id, fine_total=100)

        self.assertEqual(outcome["fine_amounts"], [34, 33, 33])
        self.assertEqual(sum(outcome["fine_amounts"]), 100)
        self.assertEqual(
            [await db.get_user_unpaid_total(user_id, dorm_id=dorm_id) for user_id in (102, 103, 104)],
            [34, 33, 33]
        )

    async def test_submitted_photo_is_not_fined_before_review_timeout(self):
        """A valid submitted photo remains eligible for approver review after the Friday deadline."""
        await db.init_db()
        dorm_id = -1005555338
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=104, dorm_name="Pending Review Dorm")
        for user_id, name in ((102, "Cleaner A"), (103, "Cleaner B"), (104, "Approver")):
            await db.add_dorm_member(dorm_id, user_id, name)
        await db.get_or_create_week("2026-11-23", 1, 102, 103, [104], dorm_id=dorm_id)
        await db.submit_photo("2026-11-23", "pending-review-photo", 102, dorm_id=dorm_id)

        outcome = await db.finalize_week_fined("2026-11-23", dorm_id=dorm_id, fine_total=100)

        self.assertIsNone(outcome)
        week = await db.get_week("2026-11-23", dorm_id=dorm_id)
        self.assertEqual(week["photo_status"], "submitted")
        self.assertEqual(week["final_status"], "pending")

    async def test_auto_approval_after_timeout_uses_three_stars_without_approver_reward(self):
        """Stale submitted proof NEVER auto-approves before Friday deadline + 24h, then approves once at 3 stars."""
        from scheduler import auto_approve_stale_submission, send_dorm_friday_check

        await db.init_db()
        dorm_id = -1005555339
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=104, dorm_name="Auto Review Dorm", start_date="2026-11-23")
        for user_id, name in ((102, "Cleaner A"), (103, "Cleaner B"), (104, "Approver")):
            await db.add_dorm_member(dorm_id, user_id, name)
        await db.set_dorm_pairs(dorm_id, [(102, 103), (104, 104)])
        await db.get_or_create_week("2026-11-23", 1, 102, 103, [104], dorm_id=dorm_id)
        submitted_at = datetime(2026, 11, 25, 10, 0, tzinfo=config.TIMEZONE)  # Wednesday
        with patch("config.get_current_time", return_value=submitted_at):
            await db.submit_photo("2026-11-23", "auto-review-photo", 102, dorm_id=dorm_id)
        week = await db.get_week("2026-11-23", dorm_id=dorm_id)
        context = MagicMock()
        context.bot.send_message = AsyncMock()

        with patch("handlers.approval.publish_approved_cleaning", new_callable=AsyncMock) as publish:
            # 24h after Wednesday submission (Thursday morning, BEFORE Friday deadline) MUST NOT auto-approve!
            early_approved = await auto_approve_stale_submission(
                context,
                dorm_id,
                week,
                now=submitted_at + timedelta(hours=24)
            )
            self.assertFalse(early_approved)
            publish.assert_not_awaited()

            # Friday 8:00 PM check sets timeout_deadline = Saturday 8:00 PM (24h after Friday check)
            friday_deadline = datetime(2026, 11, 27, 20, 0, tzinfo=config.TIMEZONE)
            await send_dorm_friday_check(context, dorm_id, date(2026, 11, 27), friday_deadline)
            week_after_fri = await db.get_week("2026-11-23", dorm_id=dorm_id)
            self.assertEqual(week_after_fri["final_status"], "pending")

            # Before Saturday 8:00 PM -> still not auto-approved
            before_sat = datetime(2026, 11, 28, 19, 0, tzinfo=config.TIMEZONE)
            self.assertFalse(await auto_approve_stale_submission(context, dorm_id, week_after_fri, now=before_sat))

            # At Saturday 8:00 PM (24h after Friday check) -> auto-approves once without approver bonus
            sat_cutoff = datetime(2026, 11, 28, 20, 0, tzinfo=config.TIMEZONE)
            approved = await auto_approve_stale_submission(
                context,
                dorm_id,
                week_after_fri,
                now=sat_cutoff
            )

        self.assertTrue(approved)
        publish.assert_awaited_once()
        self.assertEqual((await db.get_week("2026-11-23", dorm_id=dorm_id))["rating"], 3)
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 102), 18)  # 15 rating + 3 Wed bonus
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 103), 18)
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 104), 0)

    async def test_three_cleaner_swap_and_response_are_supported(self):
        """Third-cleaner records support one-week swaps and Friday responses."""
        await db.init_db()
        dorm_id = -1005555335
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=105, dorm_name="Three Cleaner Swap Dorm")
        for user_id, name in (
            (102, "Cleaner A"),
            (103, "Cleaner B"),
            (104, "Cleaner C"),
            (105, "Roommate D"),
            (106, "Approver")
        ):
            await db.add_dorm_member(dorm_id, user_id, name)
        await db.get_or_create_week(
            "2026-11-23", 1, 102, 103, [106], dorm_id=dorm_id, cleaner3_id=104
        )

        await db.record_cleaner_response("2026-11-23", 104, "yes", dorm_id=dorm_id)
        self.assertEqual((await db.get_week("2026-11-23", dorm_id=dorm_id))["cleaner3_response"], "yes")

        swap_id = await db.create_swap_request(dorm_id, "2026-11-23", 104, 105)
        success, _ = await db.execute_swap(swap_id)
        self.assertTrue(success)
        week = await db.get_week("2026-11-23", dorm_id=dorm_id)
        self.assertEqual(week["cleaner3_id"], 105)

    async def test_history_and_leaderboard_are_tenant_isolated(self):
        """A dorm history and token leaderboard never include another dorm's records."""
        await db.init_db()
        dorm_a_id = -1005555336
        dorm_b_id = -1005555337
        for dorm_id, admin_id, name in (
            (dorm_a_id, 201, "History Dorm A"),
            (dorm_b_id, 301, "History Dorm B")
        ):
            await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=admin_id, dorm_name=name)
            await db.add_dorm_member(dorm_id, admin_id, f"Member {admin_id}")
            await db.get_or_create_week(
                "2026-11-23", 1, admin_id, admin_id + 1, [admin_id + 2], dorm_id=dorm_id
            )
        await db.add_dorm_member(dorm_a_id, 202, "Only Dorm A")
        await db.add_tsidat_tokens(dorm_a_id, 202, 50)
        await db.add_dorm_member(dorm_b_id, 302, "Only Dorm B")
        await db.add_tsidat_tokens(dorm_b_id, 302, 10)

        history_b = await db.get_history(dorm_id=dorm_b_id)
        leaderboard_b = await db.get_tsidat_leaderboard(dorm_b_id)

        self.assertEqual([row["dorm_id"] for row in history_b], [dorm_b_id])
        self.assertEqual({row["user_id"] for row in leaderboard_b}, {301, 302})

    async def test_cleaner_friday_check_responses(self):
        """Test recording Friday check responses from cleaners."""
        await db.init_db()
        w_info = config.get_week_info(config.START_BASE_MONDAY)
        c1 = w_info.cleaner1
        c2 = w_info.cleaner2

        await db.get_or_create_week(
            w_info.week_start, w_info.week_number, c1.user_id, c2.user_id, [config.MEMBERS[2].user_id]
        )

        # Cleaner 1 answers yes, Cleaner 2 answers no
        await db.record_cleaner_response(w_info.week_start, c1.user_id, "yes")
        await db.record_cleaner_response(w_info.week_start, c2.user_id, "no")

        week = await db.get_week(w_info.week_start)
        self.assertEqual(week["cleaner1_response"], "yes")
        self.assertEqual(week["cleaner2_response"], "no")

    def test_member_lookup_helpers(self):
        """Verify is_member, get_member, and get_member_by_name."""
        self.assertTrue(config.is_member(7220854785))
        self.assertTrue(config.is_member(1359460823), "Hasan's real Telegram ID")
        self.assertFalse(config.is_member(999999999))

        m = config.get_member(7220854785)
        self.assertIsNotNone(m)
        self.assertEqual(m.name, "Bilisuma")

        # Hasan by ID
        m_hasan = config.get_member(1359460823)
        self.assertIsNotNone(m_hasan)
        self.assertEqual(m_hasan.name, "Hassan")

        # Case-insensitive name lookup
        m_name = config.get_member_by_name("bilisuma")
        self.assertIsNotNone(m_name)
        self.assertEqual(m_name.user_id, 7220854785)

        # Lookup with single 's' "Hasan" alias
        m_hasan_alias = config.get_member_by_name("hasan")
        self.assertIsNotNone(m_hasan_alias)
        self.assertEqual(m_hasan_alias.user_id, 1359460823)

        m_name_upper = config.get_member_by_name("NAHOM")
        self.assertIsNotNone(m_name_upper)
        self.assertEqual(m_name_upper.name, "Nahom")

        self.assertIsNone(config.get_member_by_name("GhostResident"))

    async def test_update_member_id_and_db_propagation(self):
        """Test dynamic updating of member user_id in config and db."""
        await db.init_db()

        # Temporarily update Bilisuma's ID
        orig_id = 7220854785
        temp_id = 999111999

        # Record a test fine with orig_id
        await db.create_fines_for_week(
            week_start="2026-11-23",
            cleaner1_id=orig_id,
            cleaner1_name="Bilisuma",
            cleaner2_id=1758752115,
            cleaner2_name="Nahom",
            fine_each=50
        )
        self.assertEqual(await db.get_user_unpaid_total(orig_id), 50)

        # Update ID dynamically
        success = config.update_member_id("Bilisuma", temp_id)
        self.assertTrue(success)
        self.assertEqual(config.get_member(temp_id).name, "Bilisuma")

        # Propagate to database
        await db.update_member_id_in_db(old_id=orig_id, new_id=temp_id)
        self.assertEqual(await db.get_user_unpaid_total(orig_id), 0)
        self.assertEqual(await db.get_user_unpaid_total(temp_id), 50)

        # Revert back to original ID
        config.update_member_id("Bilisuma", orig_id)
        self.assertEqual(config.get_member(orig_id).name, "Bilisuma")

    async def test_connection_status_and_settings(self):
        """Verify tracking of connected members and idempotent settings."""
        await db.init_db()

        # Default dorm has all 8 confirmed roommates pre-connected from start
        count, total, conn_list, pend_list = await db.get_connection_status()
        self.assertEqual(count, 8)
        self.assertEqual(total, 8)
        self.assertEqual(len(conn_list), 8)
        self.assertEqual(len(pend_list), 0)

        # For a new onboarding dorm, connection status tracks dynamically
        test_dorm_id = -100888999777
        await db.create_or_update_dorm(test_dorm_id, admin_id=9001, dorm_name="New Dorm")
        await db.add_dorm_member(test_dorm_id, user_id=9001, name="Student1", chat_id=None)
        await db.add_dorm_member(test_dorm_id, user_id=9002, name="Student2", chat_id=None)

        d_count, d_total, d_conn, d_pend = await db.get_connection_status(test_dorm_id)
        self.assertEqual(d_count, 0)
        self.assertEqual(d_total, 2)
        self.assertEqual(len(d_pend), 2)

        # Student1 connects
        await db.upsert_user(9001, "Student1", chat_id=9001)
        d_count, d_total, d_conn, d_pend = await db.get_connection_status(test_dorm_id)
        self.assertEqual(d_count, 1)
        self.assertEqual(d_total, 2)
        self.assertEqual(d_conn[0].user_id, 9001)

        # Settings key-value test
        self.assertIsNone(await db.get_setting("test_setting_key"))
        await db.set_setting("test_setting_key", "1")
        self.assertEqual(await db.get_setting("test_setting_key"), "1")

    async def test_multi_tenant_dorm_isolation(self):
        """Verify that multiple dorms operate completely independently without leaking data."""
        await db.init_db()

        # Create Dorm A (4 students, 2 pairs)
        dorm_a_id = -1001111111111
        await db.create_or_update_dorm(
            dorm_id=dorm_a_id,
            admin_id=101,
            dorm_name="Block 1 Room 101",
            fine_amount=50,
            start_date="2026-11-23"
        )
        await db.add_dorm_member(dorm_a_id, user_id=101, name="Abebe", is_admin=1)
        await db.add_dorm_member(dorm_a_id, user_id=102, name="Kebede")
        await db.add_dorm_member(dorm_a_id, user_id=103, name="Almaz")
        await db.add_dorm_member(dorm_a_id, user_id=104, name="Tigist")

        pairs_a = await db.auto_generate_dorm_pairs(dorm_a_id)
        self.assertEqual(len(pairs_a), 2)

        # Create Dorm B (6 students, 3 pairs)
        dorm_b_id = -1002222222222
        await db.create_or_update_dorm(
            dorm_id=dorm_b_id,
            admin_id=201,
            dorm_name="Block 2 Room 202",
            fine_amount=100,
            start_date="2026-11-23"
        )
        for i in range(1, 7):
            await db.add_dorm_member(dorm_b_id, user_id=200 + i, name=f"Student_{i}")

        pairs_b = await db.auto_generate_dorm_pairs(dorm_b_id)
        self.assertEqual(len(pairs_b), 3)

        # Verify members list isolation
        members_a = await db.get_dorm_members(dorm_a_id)
        members_b = await db.get_dorm_members(dorm_b_id)
        self.assertEqual(len(members_a), 4)
        self.assertEqual(len(members_b), 6)

        # Verify fines isolation
        await db.create_fines_for_week(
            week_start="2026-11-23",
            cleaner1_id=101,
            cleaner1_name="Abebe",
            cleaner2_id=102,
            cleaner2_name="Kebede",
            fine_each=25,
            dorm_id=dorm_a_id
        )
        fines_a = await db.get_unpaid_fines_summary(dorm_id=dorm_a_id)
        fines_b = await db.get_unpaid_fines_summary(dorm_id=dorm_b_id)
        self.assertEqual(len(fines_a), 2)
        self.assertEqual(len(fines_b), 0, "Dorm B must not see Dorm A fines")

    def test_weekday_math_for_all_days(self):
        """Verify get_monday_of_week correctly identifies Monday for any day of the week."""
        # 2026-11-16 is Monday
        mon = date(2026, 11, 16)
        tue = date(2026, 11, 17)
        fri = date(2026, 11, 20)
        sat = date(2026, 11, 21)
        sun = date(2026, 11, 22)

        for d in (mon, tue, fri, sat, sun):
            calculated_mon = config.get_monday_of_week(d)
            self.assertEqual(calculated_mon, mon, f"Failed for {d.strftime('%A')}")

    async def test_interactive_menu_keyboards_and_navigation(self):
        """Verify interactive start buttons, back/forward navigation, and content generators."""
        try:
            import telegram
        except ImportError:
            self.skipTest("python-telegram-bot is not installed in the local environment")

        await db.init_db()
        from handlers import commands

        # 1. Main menu welcome text mentions the Nov 23 announcement and cleaners
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            menu_text = commands.get_main_menu_text("Nahom")
        self.assertIn("Nahom", menu_text)
        self.assertIn("Bilisuma & Nahom", menu_text)

        # 2. Main menu inline keyboard: cleaner has submit cleaning, non-cleaner does not
        cleaner_kb = commands.get_main_menu_inline_keyboard(is_cleaner=True)
        button_callbacks = [btn.callback_data for row in cleaner_kb.inline_keyboard for btn in row]
        self.assertIn("menu_status", button_callbacks)
        self.assertIn("menu_schedule", button_callbacks)
        self.assertIn("menu_done", button_callbacks)
        self.assertIn("menu_fines", button_callbacks)
        self.assertIn("menu_history", button_callbacks)
        self.assertIn("menu_help", button_callbacks)

        non_cleaner_kb = commands.get_main_menu_inline_keyboard(is_cleaner=False)
        non_cleaner_callbacks = [btn.callback_data for row in non_cleaner_kb.inline_keyboard for btn in row]
        self.assertNotIn("menu_done", non_cleaner_callbacks)

        styled_kb = commands.get_main_menu_inline_keyboard(is_cleaner=True, dorm_code="DORM-TEST-1234")
        self.assertEqual(len(styled_kb.inline_keyboard[0]), 3)
        self.assertEqual(styled_kb.inline_keyboard[-1][0].text, "🌐 Open Dashboard")
        self.assertEqual(styled_kb.inline_keyboard[-1][0].style, "primary")
        self.assertTrue(styled_kb.to_dict())

        # 3. Mobile reply keyboard has quick jump options and is persistent
        cleaner_reply_kb = commands.get_reply_keyboard(is_cleaner=True)
        self.assertTrue(cleaner_reply_kb.is_persistent)
        cleaner_reply_texts = [btn.text if hasattr(btn, "text") else btn for row in cleaner_reply_kb.keyboard for btn in row]
        self.assertIn("/submit", cleaner_reply_texts)

        reply_kb = commands.get_reply_keyboard(is_cleaner=False)
        self.assertTrue(reply_kb.is_persistent)
        reply_texts = [btn.text if hasattr(btn, "text") else btn for row in reply_kb.keyboard for btn in row]
        self.assertIn("/status", reply_texts)
        self.assertIn("/schedule", reply_texts)
        self.assertIn("/fines", reply_texts)
        self.assertIn("/menu", reply_texts)
        self.assertNotIn("/submit", reply_texts)

        # 4. Status view has Forward (Schedule) and Back (Menu)
        status_text, status_kb = await commands.get_status_content(7220854785)
        status_callbacks = [btn.callback_data for row in status_kb.inline_keyboard for btn in row]
        self.assertIn("menu_schedule", status_callbacks, "Forward to schedule")
        self.assertIn("menu_home", status_callbacks, "Back to main menu")

        # 5. Schedule view has Prev (Status), Next (Fines), and Back (Menu)
        sched_text, sched_kb = await commands.get_schedule_content()
        sched_callbacks = [btn.callback_data for row in sched_kb.inline_keyboard for btn in row]
        self.assertIn("menu_status", sched_callbacks, "Prev back to status")
        self.assertIn("menu_fines", sched_callbacks, "Next forward to fines")
        self.assertIn("menu_home", sched_callbacks, "Back to main menu")

        # 6. Fines view has Prev (Schedule), Next (History), and Back (Menu)
        fines_text, fines_kb = await commands.get_fines_content()
        fines_callbacks = [btn.callback_data for row in fines_kb.inline_keyboard for btn in row]
        self.assertIn("menu_schedule", fines_callbacks)
        self.assertIn("menu_history", fines_callbacks)
        self.assertIn("menu_home", fines_callbacks)

        # 7. History view has Prev (Fines), Next (Help), and Back (Menu)
        hist_text, hist_kb = await commands.get_history_content()
        hist_callbacks = [btn.callback_data for row in hist_kb.inline_keyboard for btn in row]
        self.assertIn("menu_fines", hist_callbacks)
        self.assertIn("menu_help", hist_callbacks)
        self.assertIn("menu_home", hist_callbacks)

        # 8. Help view has Prev (History), Next (Status), and Back (Menu)
        help_text, help_kb = commands.get_help_content()
        help_callbacks = [btn.callback_data for row in help_kb.inline_keyboard for btn in row]
        self.assertIn("menu_history", help_callbacks)
        self.assertIn("menu_status", help_callbacks)
        self.assertIn("menu_home", help_callbacks)

    async def test_multi_dorm_scheduler_flow(self):
        """Verify scheduler calculations and isolation across distinct dorms."""
        try:
            import telegram
        except ImportError:
            self.skipTest("python-telegram-bot is not installed in the local environment")

        await db.init_db()
        from scheduler import get_dorm_week_info

        # Create two distinct dorms
        dorm_eng = await db.create_or_update_dorm(
            dorm_id=-1001111111,
            admin_id=901,
            dorm_name="Engineering Dorm",
            fine_amount=60,
            start_date="2026-11-23"
        )
        dorm_med = await db.create_or_update_dorm(
            dorm_id=-1002222222,
            admin_id=905,
            dorm_name="Medical Dorm",
            fine_amount=100,
            start_date="2026-11-30"  # Starts a week later
        )

        # Set up members and pairs for Engineering Dorm (4 members, 2 pairs)
        await db.add_dorm_member(-1001111111, 901, "Eng_Abebe")
        await db.add_dorm_member(-1001111111, 902, "Eng_Kebede")
        await db.add_dorm_member(-1001111111, 903, "Eng_Almaz")
        await db.add_dorm_member(-1001111111, 904, "Eng_Tigist")
        await db.set_dorm_pairs(-1001111111, [(901, 902), (903, 904)])

        # Set up members and pairs for Medical Dorm (4 members, 2 pairs)
        await db.add_dorm_member(-1002222222, 905, "Med_Sara")
        await db.add_dorm_member(-1002222222, 906, "Med_Hanna")
        await db.add_dorm_member(-1002222222, 907, "Med_Blen")
        await db.add_dorm_member(-1002222222, 908, "Med_Eden")
        await db.set_dorm_pairs(-1002222222, [(905, 906), (907, 908)])

        # Test week info calculation on 2026-11-23
        eng_pairs = await db.get_dorm_pairs(-1001111111)
        eng_members = {m["user_id"]: m["name"] for m in await db.get_dorm_members(-1001111111)}
        w_eng = get_dorm_week_info(dorm_eng, eng_pairs, eng_members, target_date=date(2026, 11, 23))

        self.assertIsNotNone(w_eng)
        self.assertEqual(w_eng.week_number, 1)
        self.assertEqual(w_eng.cleaner1_name, "Eng_Abebe")
        self.assertEqual(w_eng.cleaner2_name, "Eng_Kebede")

        # Medical Dorm starts 2026-11-30, so on 2026-11-23 week_number is 0 (not started)
        med_pairs = await db.get_dorm_pairs(-1002222222)
        med_members = {m["user_id"]: m["name"] for m in await db.get_dorm_members(-1002222222)}
        w_med = get_dorm_week_info(dorm_med, med_pairs, med_members, target_date=date(2026, 11, 23))
        self.assertLessEqual(w_med.week_number, 0)

        # On 2026-11-30, Medical Dorm starts Week 1 (Med_Sara & Med_Hanna)
        w_med_start = get_dorm_week_info(dorm_med, med_pairs, med_members, target_date=date(2026, 11, 30))
        self.assertEqual(w_med_start.week_number, 1)
        self.assertEqual(w_med_start.cleaner1_name, "Med_Sara")
        self.assertEqual(w_med_start.cleaner2_name, "Med_Hanna")

        # And Engineering Dorm on 2026-11-30 is on Week 2 (Eng_Almaz & Eng_Tigist)
        w_eng_w2 = get_dorm_week_info(dorm_eng, eng_pairs, eng_members, target_date=date(2026, 11, 30))
        self.assertEqual(w_eng_w2.week_number, 2)
        self.assertEqual(w_eng_w2.cleaner1_name, "Eng_Almaz")
        self.assertEqual(w_eng_w2.cleaner2_name, "Eng_Tigist")

    async def test_tsidat_token_system(self):
        """Verify adding Tsidat tokens, querying balances, and leaderboard ordering."""
        await db.init_db()
        test_dorm_id = -1005555555
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=101, dorm_name="Tsidat Test Dorm")
        await db.add_dorm_member(test_dorm_id, 101, "Member_A")
        await db.add_dorm_member(test_dorm_id, 102, "Member_B")
        await db.add_dorm_member(test_dorm_id, 103, "Member_C")

        # Initial balances should be 0
        bal_a = await db.get_tsidat_balance(test_dorm_id, 101)
        self.assertEqual(bal_a, 0)

        # Award tokens
        new_bal_a = await db.add_tsidat_tokens(test_dorm_id, 101, 25)
        self.assertEqual(new_bal_a, 25)

        new_bal_b = await db.add_tsidat_tokens(test_dorm_id, 102, 15)
        self.assertEqual(new_bal_b, 15)

        # Add more tokens to A
        updated_bal_a = await db.add_tsidat_tokens(test_dorm_id, 101, 5)
        self.assertEqual(updated_bal_a, 30)

        # Verify leaderboard ranking
        leaderboard = await db.get_tsidat_leaderboard(test_dorm_id)
        self.assertEqual(len(leaderboard), 3)
        self.assertEqual(leaderboard[0]["user_id"], 101)
        self.assertEqual(leaderboard[0]["tsidat_balance"], 30)
        self.assertEqual(leaderboard[1]["user_id"], 102)
        self.assertEqual(leaderboard[1]["tsidat_balance"], 15)
        self.assertEqual(leaderboard[2]["user_id"], 103)
        self.assertEqual(leaderboard[2]["tsidat_balance"], 0)

    async def test_five_star_inspection_review_persistence(self):
        """Verify rating (1-5 stars) and review text storage in weeks table and history."""
        await db.init_db()
        test_dorm_id = -1007777777
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=201, dorm_name="Review Test Dorm")
        await db.add_dorm_member(test_dorm_id, 201, "Reviewer")
        await db.add_dorm_member(test_dorm_id, 202, "Cleaner_1")
        await db.add_dorm_member(test_dorm_id, 203, "Cleaner_2")

        week_record = await db.get_or_create_week(
            week_start="2026-11-23",
            week_number=1,
            cleaner1_id=202,
            cleaner2_id=203,
            eligible_approver_ids=[201],
            dorm_id=test_dorm_id
        )
        self.assertIsNotNone(week_record)

        # Update with 5-star rating and review comment
        await db.update_photo_status(
            week_start="2026-11-23",
            status="approved",
            final_status="completed",
            dorm_id=test_dorm_id,
            rating=5,
            review_text="Sparkling clean! 5-star hotel standard. 🌟✨"
        )

        updated = await db.get_week("2026-11-23", dorm_id=test_dorm_id)
        self.assertEqual(updated["final_status"], "completed")
        self.assertEqual(updated["photo_status"], "approved")
        self.assertEqual(updated["rating"], 5)
        self.assertEqual(updated["review_text"], "Sparkling clean! 5-star hotel standard. 🌟✨")

        # History should include the rating
        history = await db.get_history(dorm_id=test_dorm_id)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["rating"], 5)

    async def test_tsidat_content_generator(self):
        """Verify get_tsidat_content produces formatted markdown with leaderboard."""
        from handlers import commands
        await db.init_db()
        test_dorm_id = -1008888888
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=301, dorm_name="Leaderboard Dorm")
        await db.add_dorm_member(test_dorm_id, 301, "Top_Cleaner")
        await db.add_tsidat_tokens(test_dorm_id, 301, 50)

        content, kb = await commands.get_tsidat_content(dorm_id=test_dorm_id, user_id=301)
        self.assertIn("Tsidat Leaderboard", content)
        self.assertIn("Top_Cleaner", content)
        self.assertIn("50 Tsidat", content)
        self.assertIn("Earn Tsidat tokens", content)

    async def test_spin_command_execution(self):
        """Verify spin_command randomly picks a registered roommate and supports custom chores."""
        from handlers import commands
        from unittest.mock import AsyncMock, MagicMock

        await db.init_db()
        test_dorm_id = -1009999999
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=401, dorm_name="Roulette Dorm")
        await db.add_dorm_member(test_dorm_id, 401, "Spin_User_A")
        await db.add_dorm_member(test_dorm_id, 402, "Spin_User_B")

        # Mock update and context
        update = MagicMock()
        update.effective_user.id = 401
        update.effective_user.first_name = "Spin_User_A"
        update.effective_chat.id = test_dorm_id
        update.effective_chat.type = "supergroup"
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = ["wash", "dishes"]

        await commands.spin_command(update, context)

        update.effective_message.reply_text.assert_called_once()
        sent_text = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("Dorm Roulette", sent_text)
        self.assertIn("wash dishes", sent_text)
        self.assertTrue("Spin_User_A" in sent_text or "Spin_User_B" in sent_text)

        # Verify spin without arguments prompts the spinner to insert a reason
        update.effective_message.reply_text.reset_mock()
        context.args = []
        await commands.spin_command(update, context)
        update.effective_message.reply_text.assert_called_once()
        empty_text = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("Please provide a reason or task for the spin", empty_text)

    async def test_ai_service_context_and_detection(self):
        """Verify AI provider detection and dorm context building."""
        from services import ai_service
        import os

        # Provider detection
        orig_gemini = os.environ.get("GEMINI_API_KEY")
        orig_openai = os.environ.get("OPENAI_API_KEY")
        try:
            os.environ["GEMINI_API_KEY"] = "AIzaSyFakeKey123"
            os.environ.pop("OPENAI_API_KEY", None)
            self.assertEqual(ai_service.get_active_provider(), "gemini")

            os.environ.pop("GEMINI_API_KEY", None)
            os.environ["OPENAI_API_KEY"] = "sk-fakeKey123"
            self.assertEqual(ai_service.get_active_provider(), "openai")

            os.environ.pop("OPENAI_API_KEY", None)
            self.assertIsNone(ai_service.get_active_provider())
        finally:
            if orig_gemini:
                os.environ["GEMINI_API_KEY"] = orig_gemini
            elif "GEMINI_API_KEY" in os.environ:
                os.environ.pop("GEMINI_API_KEY")
            if orig_openai:
                os.environ["OPENAI_API_KEY"] = orig_openai
            elif "OPENAI_API_KEY" in os.environ:
                os.environ.pop("OPENAI_API_KEY")

        # Context builder
        await db.init_db()
        test_dorm_id = -1004443332
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=501, dorm_name="AI Test Dorm", fine_amount=80)
        await db.add_dorm_member(test_dorm_id, 501, "AI_User_A")
        await db.add_dorm_member(test_dorm_id, 502, "AI_User_B")
        await db.set_dorm_pairs(test_dorm_id, [(501, 502)])

        context_str = await ai_service.build_dorm_context(test_dorm_id)
        self.assertIn("AI Test Dorm", context_str)
        self.assertIn("80 ETB", context_str)
        self.assertIn("Tsidat Tokens", context_str)

    async def test_ai_mention_handler_trigger(self):
        """Verify AI mention handler triggers when bot is tagged and ignores non-mentions."""
        from handlers import ai_chat
        from unittest.mock import AsyncMock, MagicMock, patch

        await db.init_db()
        update = MagicMock()
        update.effective_user.id = 601
        update.effective_user.first_name = "Teshome"
        update.effective_chat.id = -1004443332
        update.effective_chat.type = "supergroup"
        update.effective_message.message_id = 99
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.bot.username = "DormInspectorBot"
        context.bot.send_chat_action = AsyncMock()

        # Case 1: Random message without tag or reply -> Ignored
        update.effective_message.text = "Hey roommates what's up"
        update.effective_message.reply_to_message = None
        await ai_chat.handle_ai_mention(update, context)
        update.effective_message.reply_text.assert_not_called()

        # Case 2: Mentioning @DormInspectorBot -> Triggers AI
        update.effective_message.text = "@DormInspectorBot who is cleaning this week?"
        with patch("handlers.ai_chat.ask_ai", new_callable=AsyncMock) as mock_ask:
            mock_ask.return_value = "Pair 1 is cleaning this week!"
            await ai_chat.handle_ai_mention(update, context)
            mock_ask.assert_called_once()
            update.effective_message.reply_text.assert_called_once()
            self.assertIn("Pair 1 is cleaning", update.effective_message.reply_text.call_args[0][0])

        # Case 3: Mentioning @inspector -> Triggers AI as well
        update.effective_message.reply_text.reset_mock()
        update.effective_message.text = "@inspector who is the approver?"
        with patch("handlers.ai_chat.ask_ai", new_callable=AsyncMock) as mock_ask:
            mock_ask.return_value = "Approver is assigned!"
            await ai_chat.handle_ai_mention(update, context)
            mock_ask.assert_called_once()
            # Verify @inspector was cleaned from prompt
            self.assertEqual(mock_ask.call_args[0][0], "who is the approver?")
            update.effective_message.reply_text.assert_called_once()
            self.assertIn("Approver is assigned", update.effective_message.reply_text.call_args[0][0])

    async def test_per_dorm_ai_key_isolation(self):
        """Verify strict per-dorm AI key isolation (secondary dorms cannot use primary dorm key)."""
        from services import ai_service
        from handlers import admin
        from unittest.mock import AsyncMock, MagicMock, patch
        import os

        await db.init_db()

        # Set a global key simulating user's primary dorm key
        orig_gemini = os.environ.get("GEMINI_API_KEY")
        os.environ["GEMINI_API_KEY"] = "AIzaSyPrimaryAdminKey"

        try:
            primary_dorm_id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
            secondary_dorm_id = -100999888777

            await db.create_or_update_dorm(dorm_id=secondary_dorm_id, admin_id=777, dorm_name="Secondary Dorm")

            # 1. Secondary dorm has NO key configured -> Must be refused and instruct them to set a key
            with patch("services.ai_service.query_gemini", new_callable=AsyncMock) as mock_query:
                resp = await ai_service.ask_ai("Hello", dorm_id=secondary_dorm_id)
                self.assertIn("AI is not enabled for this dorm yet", resp)
                mock_query.assert_not_called()

            # 2. Secondary dorm admin configures their own key
            await db.set_dorm_ai_key(secondary_dorm_id, "AIzaSySecondaryKey999")
            saved_key = await db.get_dorm_ai_key(secondary_dorm_id)
            self.assertEqual(saved_key, "AIzaSySecondaryKey999")

            with patch("services.ai_service.query_gemini", new_callable=AsyncMock) as mock_query:
                mock_query.return_value = "Hello from secondary dorm AI!"
                resp = await ai_service.ask_ai("Hello", dorm_id=secondary_dorm_id)
                mock_query.assert_called_once()
                # Verify that it called with the secondary dorm's own key, NOT the primary key!
                self.assertEqual(mock_query.call_args[0][0], "AIzaSySecondaryKey999")
                self.assertEqual(resp, "Hello from secondary dorm AI!")

            # 3. Test non-admin rejection on set_ai_key_command
            update = MagicMock()
            update.effective_user.id = 888  # Non-admin
            update.effective_chat.id = secondary_dorm_id
            update.effective_chat.type = "supergroup"
            update.effective_message.reply_text = AsyncMock()

            context = MagicMock()
            context.args = ["AIzaSyHackerKey"]

            await admin.set_ai_key_command(update, context)
            update.effective_message.reply_text.assert_called_once_with("Only the dorm admin can configure the AI API key.")

        finally:
            if orig_gemini:
                os.environ["GEMINI_API_KEY"] = orig_gemini
            elif "GEMINI_API_KEY" in os.environ:
                os.environ.pop("GEMINI_API_KEY")

    async def test_one_week_duty_swap_isolation(self):
        """Verify peer duty swap is temporary (affects only target week; dorm_pairs rotation untouched)."""
        await db.init_db()
        test_dorm_id = -1003332221
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=1001, dorm_name="Swap Test Dorm")
        await db.add_dorm_member(test_dorm_id, 1001, "Swap_Cleaner_A")
        await db.add_dorm_member(test_dorm_id, 1002, "Swap_Cleaner_B")
        await db.add_dorm_member(test_dorm_id, 1003, "Swap_Roommate_C")
        await db.add_dorm_member(test_dorm_id, 1004, "Swap_Roommate_D")

        # Set persistent rotation pairs
        original_pairs = [(1001, 1002), (1003, 1004)]
        await db.set_dorm_pairs(test_dorm_id, original_pairs)

        # Create Week 1 duty record
        week_1 = await db.get_or_create_week(
            week_start="2026-11-23",
            week_number=1,
            cleaner1_id=1001,
            cleaner2_id=1002,
            eligible_approver_ids=[1004],
            dorm_id=test_dorm_id
        )
        self.assertEqual(week_1["cleaner1_id"], 1001)
        self.assertEqual(week_1["cleaner2_id"], 1002)

        # Cleaner A (1001) requests swap with Roommate C (1003) for an exam
        swap_id = await db.create_swap_request(test_dorm_id, "2026-11-23", requester_id=1001, target_id=1003)
        self.assertIsNotNone(swap_id)

        # Execute the swap
        success, msg = await db.execute_swap(swap_id)
        self.assertTrue(success)

        # 1. Verify Week 1 cleaners in weeks table are now 1003 & 1002
        updated_w1 = await db.get_week("2026-11-23", dorm_id=test_dorm_id)
        self.assertEqual(updated_w1["cleaner1_id"], 1003)
        self.assertEqual(updated_w1["cleaner2_id"], 1002)

        # 2. CRUCIAL: Verify dorm_pairs is 100% UNTOUCHED (normal rotation pairs continue next cycle!)
        persisted_pairs = await db.get_dorm_pairs(test_dorm_id)
        pair_tuples = [(p["cleaner1_id"], p["cleaner2_id"]) for p in persisted_pairs]
        self.assertEqual(pair_tuples, original_pairs)

        # 3. Verify scheduler for future cycle (Week 5) still pairs Cleaner A (1001) with Cleaner B (1002)
        from scheduler import get_dorm_week_info
        members_map = {1001: "Swap_Cleaner_A", 1002: "Swap_Cleaner_B", 1003: "Swap_Roommate_C", 1004: "Swap_Roommate_D"}
        dorm_data = await db.get_dorm(test_dorm_id)
        w5_info = get_dorm_week_info(dorm_data, persisted_pairs, members_map, target_date=date(2026, 12, 21))
        self.assertEqual(w5_info.cleaner1_name, "Swap_Cleaner_A")
        self.assertEqual(w5_info.cleaner2_name, "Swap_Cleaner_B")

    async def test_dorm_roast_generation(self):
        """Verify generate_dorm_roast produces engaging, witty awards and roast text."""
        from services import ai_service
        await db.init_db()
        test_dorm_id = -1006667778
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=3001, dorm_name="Roast Dorm")
        await db.add_dorm_member(test_dorm_id, 3001, "Roast_User_1")
        await db.add_dorm_member(test_dorm_id, 3002, "Roast_User_2")

        roast_text = await ai_service.generate_dorm_roast(test_dorm_id)
        self.assertIn("Dorm Inspector Weekly Awards", roast_text)
        self.assertIn("Cleaners of the Week", roast_text)
        self.assertIn("Tsidat", roast_text)

    async def test_safe_edit_message_swallows_message_not_modified(self):
        """Verify _safe_edit_message gracefully swallows 'Message is not modified' error."""
        from handlers.approval import _safe_edit_message
        from telegram.error import BadRequest

        mock_query = MagicMock()
        mock_msg = MagicMock()
        mock_msg.photo = []
        mock_query.message = mock_msg
        mock_query.edit_message_text = AsyncMock(side_effect=BadRequest("Message is not modified: specified new message content and reply markup are exactly the same"))

        # Should execute without raising BadRequest
        await _safe_edit_message(mock_query, "Same text")
        mock_query.edit_message_text.assert_awaited_once()

    def test_parse_callback_dorm_and_week_formats(self):
        """Verify callback parser accurately decodes negative supergroup IDs across diverse prefixes."""
        from handlers.approval import _parse_callback_dorm_and_week as app_parse
        from handlers.cleaning import _parse_callback_dorm_and_week as clean_parse

        supergroup_id = -1002378440774
        week = "2026-11-23"

        # 4-part fconfirm
        d_id, w_str = app_parse(f"fconfirm_clean_{supergroup_id}_{week}")
        self.assertEqual(d_id, supergroup_id)
        self.assertEqual(w_str, week)

        d_id2, w_str2 = app_parse(f"fconfirm_notclean_{supergroup_id}_{week}")
        self.assertEqual(d_id2, supergroup_id)
        self.assertEqual(w_str2, week)

        # 3-part approve/reject/rate
        d_id3, w_str3 = app_parse(f"approve_{supergroup_id}_{week}")
        self.assertEqual(d_id3, supergroup_id)
        self.assertEqual(w_str3, week)

        # 4-part fcheck
        d_id4, w_str4 = clean_parse(f"fcheck_yes_{supergroup_id}_{week}")
        self.assertEqual(d_id4, supergroup_id)
        self.assertEqual(w_str4, week)

        # 3-part cleaned
        d_id5, w_str5 = clean_parse(f"cleaned_{supergroup_id}_{week}")
        self.assertEqual(d_id5, supergroup_id)
        self.assertEqual(w_str5, week)

    async def test_handle_cleaner_done_group_chat_redirect(self):
        """Verify cleaner done in group chat directs cleaner to DM with URL button."""
        from handlers.cleaning import handle_cleaner_done

        mock_update = MagicMock()
        mock_msg = MagicMock()
        mock_chat = MagicMock()
        mock_chat.type = "supergroup"
        mock_chat.id = -1002378440774
        mock_msg.chat = mock_chat
        mock_msg.reply_text = AsyncMock()
        mock_update.effective_message = mock_msg

        mock_context = MagicMock()
        mock_bot = MagicMock()
        mock_bot.get_me = AsyncMock(return_value=MagicMock(username="TestInspectorBot"))
        mock_context.bot = mock_bot

        await handle_cleaner_done(mock_update, mock_context, user_id=101)
        mock_msg.reply_text.assert_awaited_once()
        call_args = mock_msg.reply_text.call_args
        self.assertIn("Photo submissions are handled in private chat", call_args[0][0])
        self.assertIsNotNone(call_args[1].get("reply_markup"))

    async def test_schedule_content_date_fallback(self):
        """Verify get_schedule_content renders schedule correctly with fallback date handling."""
        from handlers.commands import get_schedule_content
        await db.init_db()

        test_dorm_id = -100999111
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=5001, dorm_name="Fallback Dorm", start_date="invalid-date")
        await db.add_dorm_member(test_dorm_id, 5001, "Member_A")
        await db.add_dorm_member(test_dorm_id, 5002, "Member_B")
        await db.set_dorm_pairs(test_dorm_id, [(5001, 5002)])

        text, keyboard = await get_schedule_content(dorm_id=test_dorm_id, user_id=5001)
        self.assertIn("Fallback Dorm", text)
        self.assertIsNotNone(keyboard)

    async def test_gemini_model_fallback_on_deprecation(self):
        """Verify query_gemini falls back when encountering model deprecation errors."""
        from services import ai_service
        import httpx

        mock_responses = [
            # First attempt (e.g. gemini-3.8-flash) returns 400 deprecation
            MagicMock(status_code=400, text='{"error": {"message": "This model models/gemini-2.5-flash is no longer available to new users. Please update your code to use models/gemini-3.8-flash"}}'),
            # Second attempt succeeds
            MagicMock(status_code=200, json=lambda: {
                "candidates": [{"content": {"parts": [{"text": "Floors look clean."}]}}]
            })
        ]

        with patch("httpx.AsyncClient.post", side_effect=mock_responses):
            result = await ai_service.query_gemini("fake-api-key", "How is the room?", "context", "Student")
            self.assertEqual(result, "Floors look clean.")

    def test_sanitize_ai_response_removes_emojis_and_symbol_spam(self):
        """Verify sanitize_ai_response strips all emojis, bold clutter, and repeated symbols."""
        from services.ai_service import sanitize_ai_response

        raw = "🤖 **Hello!** Clean the floor right now!! 🧹✨ Who is next???... Let me check."
        sanitized = sanitize_ai_response(raw)

        # No emojis
        self.assertNotIn("🤖", sanitized)
        self.assertNotIn("🧹", sanitized)
        self.assertNotIn("✨", sanitized)

        # No bold markdown markers
        self.assertNotIn("**", sanitized)

        # No multiple punctuation marks
        self.assertNotIn("!!", sanitized)
        self.assertNotIn("???", sanitized)
        self.assertNotIn("...", sanitized)

        # Clean natural phrasing
        self.assertEqual(sanitized, "Hello! Clean the floor right now! Who is next?. Let me check.")

    async def test_gemini_interactions_api_success(self):
        """Verify query_gemini successfully parses modern Interactions API response."""
        from services import ai_service
        mock_resp = MagicMock(status_code=200, json=lambda: {
            "object": "interaction",
            "model": "gemini-3.8-flash",
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "text": "Cleaners are Bilisuma and Nahom. Floor must be swept."
                }
            ]
        })
        with patch("httpx.AsyncClient.post", return_value=mock_resp):
            result = await ai_service.query_gemini("test-key", "Who cleans?", "context", "Bilisuma")
            self.assertEqual(result, "Cleaners are Bilisuma and Nahom. Floor must be swept.")

    async def test_gemini_interactions_api_content_structure(self):
        """Verify query_gemini parses Interactions API response with content array."""
        from services import ai_service
        mock_resp = MagicMock(status_code=200, json=lambda: {
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {"type": "text", "text": "Approver this week is Hassan."}
                    ]
                }
            ]
        })
        with patch("httpx.AsyncClient.post", return_value=mock_resp):
            result = await ai_service.query_gemini("test-key", "Who is approver?", "context", "Nahom")
            self.assertEqual(result, "Approver this week is Hassan.")

    def test_fallback_inspector_reply_accurate_facts(self):
        """Verify fallback_inspector_reply extracts accurate facts from context without emojis."""
        from services.ai_service import fallback_inspector_reply

        context = (
            "Dorm: Test Dorm\n"
            "Today's Date: Monday, Nov 23, 2026\n"
            "All Roommates: Bilisuma, Nahom, Hassan\n"
            "Current Week: Week 1 (Nov 23 – Nov 27)\n"
            "Current Duty: Cleaners: Bilisuma & Nahom | Approver: Hassan | Status: In progress (deadline Friday 8:00 PM)\n"
            "Unpaid Fines: No unpaid fines! Everyone is clean.\n"
            "Tsidat Tokens Leaderboard: 1. Nahom: 25 Tsidat\n"
        )

        reply1 = fallback_inspector_reply("who is cleaning this week?", context)
        self.assertIn("Bilisuma & Nahom", reply1)
        self.assertIn("Friday 8:00 PM", reply1)

        reply2 = fallback_inspector_reply("who is the approver?", context)
        self.assertIn("Hassan", reply2)

        reply3 = fallback_inspector_reply("any fines?", context)
        self.assertIn("No unpaid fines", reply3)

    def test_fallback_reply_varies_for_repeated_prompt(self):
        """Repeated casual prompts should not return the same canned reply."""
        from services.ai_service import fallback_inspector_reply

        prompt = "hey what's up?"
        first_reply = fallback_inspector_reply(prompt, "Dorm: Test Dorm", user_name="Nahom")
        next_reply = fallback_inspector_reply(
            prompt,
            "Dorm: Test Dorm",
            user_name="Nahom",
            history=[{"role": "assistant", "content": first_reply}]
        )

        self.assertNotEqual(first_reply, next_reply)

    def test_fallback_fine_policy_uses_dorm_amount(self):
        """Offline fine explanations should respect a dorm's configured fine."""
        from services.ai_service import fallback_inspector_reply

        reply = fallback_inspector_reply(
            "explain the fine rules",
            "Dorm: Test Dorm\nFine Amount: 300 ETB per missed week (split between cleaners)"
        )

        self.assertIn("300 ETB total fine", reply)
        self.assertIn("150 ETB each", reply)

    async def test_week_announcement_claim_is_atomic(self):
        """Only one overlapping scheduler invocation may claim a week's announcement."""
        await db.init_db()
        week = config.get_week_info(config.START_BASE_MONDAY)
        eligible = [
            member.user_id for member in config.MEMBERS
            if member.user_id not in (week.cleaner1.user_id, week.cleaner2.user_id)
        ]
        await db.get_or_create_week(
            week.week_start,
            week.week_number,
            week.cleaner1.user_id,
            week.cleaner2.user_id,
            eligible,
            dorm_id=config.DEFAULT_GROUP_ID
        )
        secondary_dorm_id = -1009999999888
        await db.get_or_create_week(
            week.week_start,
            week.week_number,
            week.cleaner1.user_id,
            week.cleaner2.user_id,
            eligible,
            dorm_id=secondary_dorm_id
        )
        self.assertTrue(await db.claim_week_announcement(week.week_start, dorm_id=secondary_dorm_id))
        await db.mark_announced(week.week_start, dorm_id=secondary_dorm_id)

        claims = await asyncio.gather(
            db.claim_week_announcement(week.week_start, dorm_id=config.DEFAULT_GROUP_ID),
            db.claim_week_announcement(week.week_start, dorm_id=config.DEFAULT_GROUP_ID)
        )

        self.assertEqual(claims.count(True), 1)
        self.assertEqual(claims.count(False), 1)
        await db.mark_announced(week.week_start, dorm_id=config.DEFAULT_GROUP_ID)
        self.assertFalse(await db.claim_week_announcement(week.week_start, dorm_id=config.DEFAULT_GROUP_ID))

    async def test_announcement_is_persisted_before_cleaner_dm_failure(self):
        """A cleaner DM failure must not make the catch-up job repost group announcements."""
        await db.init_db()
        await db.seed_default_dorm()
        from scheduler import DormWeekInfo, send_dorm_announcement

        dorm_id = config.DEFAULT_GROUP_ID
        week_info = config.get_week_info(config.START_BASE_MONDAY)
        dorm = await db.get_dorm(dorm_id)
        members = await db.get_dorm_members(dorm_id)
        pairs = await db.get_dorm_pairs(dorm_id)
        members_by_id = {member["user_id"]: member["name"] for member in members}
        approver_id = next(
            member["user_id"] for member in members
            if member["user_id"] not in (week_info.cleaner1.user_id, week_info.cleaner2.user_id)
        )
        await db.get_or_create_week(
            week_info.week_start,
            week_info.week_number,
            week_info.cleaner1.user_id,
            week_info.cleaner2.user_id,
            [approver_id],
            dorm_id=dorm_id
        )

        event_order = []
        original_mark_announced = db.mark_announced

        async def record_mark_announced(*args, **kwargs):
            await original_mark_announced(*args, **kwargs)
            event_order.append("marked")

        async def post_group(*args, **kwargs):
            event_order.append("group")
            return True, "posted"

        async def fail_dm(*args, **kwargs):
            event_order.append("dm")
            raise RuntimeError("Simulated cleaner DM failure")

        context = MagicMock()
        with (
            patch("scheduler.db.get_dorm", new_callable=AsyncMock, return_value=dorm),
            patch("scheduler.db.get_dorm_members", new_callable=AsyncMock, return_value=members),
            patch("scheduler.db.get_dorm_pairs", new_callable=AsyncMock, return_value=pairs),
            patch("scheduler.get_dorm_week_info", return_value=DormWeekInfo(
                week_start=week_info.week_start,
                week_number=week_info.week_number,
                cleaner1_id=week_info.cleaner1.user_id,
                cleaner2_id=week_info.cleaner2.user_id,
                cleaner1_name=week_info.cleaner1.name,
                cleaner2_name=week_info.cleaner2.name,
                monday_date=week_info.monday_date,
                friday_date=week_info.friday_date,
            )),
            patch("scheduler.config.get_meme_file", return_value=None),
            patch("scheduler.post_group_announcement_safe", side_effect=post_group),
            patch("scheduler.db.mark_announced", side_effect=record_mark_announced),
            patch("scheduler.send_dm_with_fallback", side_effect=fail_dm),
        ):
            with self.assertRaisesRegex(RuntimeError, "Simulated cleaner DM failure"):
                await send_dorm_announcement(context, dorm_id, now_date=config.START_BASE_MONDAY)

            self.assertEqual(event_order, ["group", "marked", "dm"])
            saved_week = await db.get_week(week_info.week_start, dorm_id=dorm_id)
            self.assertEqual(saved_week["announced"], 1)

            group_post = patch("scheduler.post_group_announcement_safe", side_effect=post_group)
            with group_post as mock_post:
                result = await send_dorm_announcement(
                    context, dorm_id, now_date=config.START_BASE_MONDAY
                )
                self.assertFalse(result[0])
                mock_post.assert_not_awaited()

    async def test_monday_announcement_job_uses_guarded_announcement_route(self):
        """The scheduled announcement uses the once-per-week route without a removed force flag."""
        from scheduler import monday_announcement_job

        calls = []

        async def send_announcement(context, dorm_id, now_date=None):
            calls.append(dorm_id)
            return True, "sent"

        context = MagicMock()
        with (
            patch("scheduler.db.get_all_active_dorms", new_callable=AsyncMock, return_value=[
                {"dorm_id": -1005555444}
            ]),
            patch("scheduler.send_dorm_announcement", side_effect=send_announcement),
        ):
            await monday_announcement_job(context)
        self.assertEqual(calls, [-1005555444])

    async def test_manual_announce_command_does_not_repost_group_content(self):
        """Manual announcement aliases cannot resend the weekly text or images."""
        from handlers.admin import announce_command

        dorm_id = -1005555445
        update = MagicMock()
        update.effective_user.id = 104
        update.effective_chat.type = "supergroup"
        update.effective_chat.id = dorm_id
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()

        with (
            patch("handlers.admin.db.get_dorm", new_callable=AsyncMock, return_value={
                "admin_id": 104,
            }),
            patch("scheduler.send_dorm_announcement", new_callable=AsyncMock) as send_announcement,
        ):
            await announce_command(update, context)

        send_announcement.assert_not_awaited()
        update.effective_message.reply_text.assert_awaited_once()
        self.assertIn("automatically on Monday", update.effective_message.reply_text.call_args.args[0])

    async def test_announcement_is_skipped_after_cleaning_is_reported(self):
        """A completed cleaning report suppresses the group announcement and its DMs."""
        from scheduler import send_dorm_announcement

        await db.init_db()
        dorm_id = -1005555446
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=105,
            dorm_name="Reported Cleaning Dorm",
            start_date="2026-11-23"
        )
        for user_id, name in (
            (102, "Bilisuma"),
            (103, "Nahom"),
            (104, "Approver"),
            (105, "Admin"),
        ):
            await db.add_dorm_member(dorm_id, user_id, name)
        await db.set_dorm_pairs(dorm_id, [(102, 103), (104, 105)])
        await db.get_or_create_week(
            "2026-11-23", 1, 102, 103, [104, 105], dorm_id=dorm_id
        )
        self.assertTrue(await db.mark_done_reported("2026-11-23", dorm_id, user_id=102))
        self.assertFalse(await db.claim_week_announcement("2026-11-23", dorm_id=dorm_id))

        context = MagicMock()
        with (
            patch("scheduler.post_group_announcement_safe", new_callable=AsyncMock) as post_group,
            patch("scheduler.send_dm_with_fallback", new_callable=AsyncMock) as send_dm,
        ):
            result = await send_dorm_announcement(
                context, dorm_id, now_date=date(2026, 11, 24)
            )

        self.assertFalse(result[0])
        post_group.assert_not_awaited()
        send_dm.assert_not_awaited()

    async def test_ai_mention_natural_name(self):
        """Verify that typing '@inspector who is cleaning' triggers AI, while bare mention does not."""
        await db.init_db()
        from handlers import ai_chat
        update = MagicMock()
        update.effective_chat.id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        update.effective_chat.type = "supergroup"
        update.effective_user.id = 7220854785  # Bilisuma
        update.effective_user.first_name = "Bilisuma"
        update.effective_message.text = "inspector who is cleaning this week?"
        update.effective_message.message_id = 999
        update.effective_message.reply_to_message = None
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.bot.username = "DormInspectorBot"

        # 1. Bare word "inspector" without @ should NOT trigger in group (user requirement)
        with patch("handlers.ai_chat.ask_ai", new_callable=AsyncMock) as mock_ask:
            await ai_chat.handle_ai_mention(update, context)
            mock_ask.assert_not_called()
            update.effective_message.reply_text.assert_not_called()

        # A direct bot mention without a question must not trigger an unsolicited group reply.
        update.effective_message.text = "@DormInspectorBot"
        with patch("handlers.ai_chat.ask_ai", new_callable=AsyncMock) as mock_ask:
            await ai_chat.handle_ai_mention(update, context)
            mock_ask.assert_not_called()
            update.effective_message.reply_text.assert_not_called()

        # 2. Explicit @inspector mention MUST trigger AI
        update.effective_message.text = "@inspector who is cleaning this week?"
        with patch("handlers.ai_chat.ask_ai", new_callable=AsyncMock) as mock_ask:
            mock_ask.return_value = "Bilisuma and Nahom are on duty."
            await ai_chat.handle_ai_mention(update, context)
            mock_ask.assert_called_once()
            update.effective_message.reply_text.assert_called_once_with(
                "Bilisuma and Nahom are on duty.",
                reply_to_message_id=999
            )

    async def test_inspector_command_trigger(self):
        """Verify /inspector command triggers ask_ai."""
        await db.init_db()
        from handlers import ai_chat
        update = MagicMock()
        update.effective_chat.id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        update.effective_chat.type = "supergroup"
        update.effective_user.id = 7220854785
        update.effective_user.first_name = "Bilisuma"
        update.effective_message.message_id = 1000
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = ["who", "is", "approver?"]
        context.bot.username = "DormInspectorBot"

        with patch("handlers.ai_chat.ask_ai", new_callable=AsyncMock) as mock_ask:
            mock_ask.return_value = "Approver this week is Hassan."
            await ai_chat.inspector_command(update, context)
            mock_ask.assert_called_once_with(
                "who is approver?",
                dorm_id=update.effective_chat.id,
                user_name="Bilisuma",
                user_id=7220854785,
                chat_id=update.effective_chat.id
            )
            update.effective_message.reply_text.assert_called_once_with(
                "Approver this week is Hassan.",
                reply_to_message_id=1000
            )

    async def test_ai_dm_attaches_persistent_reply_keyboard(self):
        """Verify that chatting with AI in DM attaches the persistent reply keyboard."""
        await db.init_db()
        await db.seed_default_dorm()
        from handlers import ai_chat
        update = MagicMock()
        update.effective_chat.id = 7220854785
        update.effective_chat.type = "private"
        update.effective_user.id = 7220854785  # Bilisuma
        update.effective_user.first_name = "Bilisuma"
        update.effective_message.text = "who is cleaning?"
        update.effective_message.message_id = 1005
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.bot.username = "DormInspectorBot"

        with patch("handlers.ai_chat.ask_ai", new_callable=AsyncMock) as mock_ask:
            mock_ask.return_value = "You are on cleaning duty with Nahom."
            await ai_chat.handle_ai_mention(update, context)
            mock_ask.assert_called_once()
            update.effective_message.reply_text.assert_called_once()
            call_kwargs = update.effective_message.reply_text.call_args[1]
            self.assertIn("reply_markup", call_kwargs)
            self.assertTrue(call_kwargs["reply_markup"].is_persistent)

    async def test_ai_role_context_resolution(self):
        """Verify build_dorm_context correctly injects role for cleaner, approver, and off-duty roommate."""
        await db.init_db()
        from services import ai_service
        test_dorm_id = -100444555666

        # Setup test dorm with 4 members: 2 cleaners, 1 approver, 1 off-duty
        cleaner1_id = 9101
        cleaner2_id = 9102
        approver_id = 9103
        offduty_id = 9104
        admin_id = 9105

        await db.create_or_update_dorm(
            dorm_id=test_dorm_id,
            admin_id=admin_id,
            dorm_name="Role Test Dorm",
            start_date="2026-11-23"
        )
        await db.add_dorm_member(test_dorm_id, cleaner1_id, "CleanerA")
        await db.add_dorm_member(test_dorm_id, cleaner2_id, "CleanerB")
        await db.add_dorm_member(test_dorm_id, approver_id, "ApproverC")
        await db.add_dorm_member(test_dorm_id, offduty_id, "OffDutyD")
        await db.set_dorm_pairs(test_dorm_id, [(cleaner1_id, cleaner2_id), (approver_id, offduty_id)])

        # Create week record with assigned approver
        await db.get_or_create_week(
            week_start="2026-11-23",
            week_number=1,
            cleaner1_id=cleaner1_id,
            cleaner2_id=cleaner2_id,
            eligible_approver_ids=[approver_id],
            dorm_id=test_dorm_id
        )

        # 1. Cleaner context
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            ctx_cleaner = await ai_service.build_dorm_context(test_dorm_id, user_id=cleaner1_id)
        self.assertIn("Role: CLEANER ON DUTY", ctx_cleaner)
        self.assertIn("Partner: CleanerB", ctx_cleaner)
        self.assertIn("YOU ARE ON CLEANING DUTY THIS WEEK", ctx_cleaner)

        await db.mark_done_reported("2026-11-23", test_dorm_id, user_id=cleaner1_id)
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            ctx_cleaner_reported = await ai_service.build_dorm_context(
                test_dorm_id, user_id=cleaner1_id
            )
        self.assertIn("Role: CLEANER (CLEANING REPORTED)", ctx_cleaner_reported)
        self.assertIn("User already completed the cleaning", ctx_cleaner_reported)
        self.assertNotIn("YOU ARE ON CLEANING DUTY THIS WEEK", ctx_cleaner_reported)
        reported_reply = ai_service.fallback_inspector_reply(
            "Am I on duty?", ctx_cleaner_reported, user_name="CleanerA"
        )
        self.assertIn("already cleaned", reported_reply)
        self.assertNotIn("on cleaning duty", reported_reply)

        # 2. Approver context
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            ctx_approver = await ai_service.build_dorm_context(test_dorm_id, user_id=approver_id)
        self.assertIn("Role: APPROVER (INSPECTOR)", ctx_approver)
        self.assertIn("YOU DO NOT CLEAN THE ROOM!", ctx_approver)

        # 3. Off-duty context
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            ctx_offduty = await ai_service.build_dorm_context(test_dorm_id, user_id=offduty_id)
        self.assertIn("Role: OFF-DUTY ROOMMATE", ctx_offduty)
        self.assertIn("OFF DUTY. You do NOT have cleaning duty this week!", ctx_offduty)

    def test_fallback_inspector_reply_role_awareness(self):
        """Verify fallback_inspector_reply tailors responses by role and never tells off-duty/approver to clean."""
        from services.ai_service import fallback_inspector_reply

        cleaner_ctx = (
            "Dorm: Test Dorm\n"
            "Current Duty: Cleaners: Alice & Bob | Approver: Charlie | Status: In progress\n"
            "Role: CLEANER ON DUTY\n"
            "Partner: Bob\n"
        )
        approver_ctx = (
            "Dorm: Test Dorm\n"
            "Current Duty: Cleaners: Alice & Bob | Approver: Charlie | Status: In progress\n"
            "Role: APPROVER (INSPECTOR)\n"
        )
        offduty_ctx = (
            "Dorm: Test Dorm\n"
            "Current Duty: Cleaners: Alice & Bob | Approver: Charlie | Status: In progress\n"
            "Role: OFF-DUTY ROOMMATE\n"
        )

        # Asking 'am I cleaning?'
        self.assertIn("Yes, you are on cleaning duty with Bob", fallback_inspector_reply("am i cleaning?", cleaner_ctx))
        self.assertIn("No, you are the approver this week, not a cleaner", fallback_inspector_reply("am i cleaning?", approver_ctx))
        self.assertIn("No, you are off duty this week", fallback_inspector_reply("am i cleaning?", offduty_ctx))

        # Casual greeting
        self.assertIn("You are on duty with Bob this week", fallback_inspector_reply("hello inspector", cleaner_ctx))
        self.assertIn("You are the approver this week", fallback_inspector_reply("hello inspector", approver_ctx))
        self.assertIn("You are off duty this week", fallback_inspector_reply("hello inspector", offduty_ctx))

        # Duty inquiry
        self.assertIn("You are cleaning with Bob this week", fallback_inspector_reply("what is the duty?", cleaner_ctx))
        self.assertIn("Alice and Bob are cleaning this week. You are the approver", fallback_inspector_reply("what is the duty?", approver_ctx))
        self.assertIn("Alice and Bob are cleaning this week. You are off duty", fallback_inspector_reply("what is the duty?", offduty_ctx))

    async def test_dorm_code_db_operations(self):
        """Verify dorm code assignment, lookup, and custom updating."""
        await db.init_db()
        await db.seed_default_dorm()

        # 1. Default dorm should have a secure unguessable code
        active_dorms = await db.get_all_active_dorms()
        self.assertGreaterEqual(len(active_dorms), 1)
        expected_code = active_dorms[0]["dorm_code"]
        self.assertTrue(expected_code.startswith("DORM-"))
        self.assertGreaterEqual(len(expected_code), 10)

        default_dorm = await db.get_dorm_by_code(expected_code)
        self.assertIsNotNone(default_dorm)
        self.assertEqual(default_dorm["dorm_code"], expected_code)

        # 2. Case-insensitive and prefix-insensitive lookup
        lookup_lower = await db.get_dorm_by_code(expected_code.lower())
        self.assertIsNotNone(lookup_lower)
        self.assertEqual(lookup_lower["dorm_id"], default_dorm["dorm_id"])

        bare_code = expected_code.replace("DORM-", "")
        lookup_bare = await db.get_dorm_by_code(bare_code)
        self.assertIsNotNone(lookup_bare)
        self.assertEqual(lookup_bare["dorm_id"], default_dorm["dorm_id"])

        # 3. Create a secondary dorm and verify it receives a code
        sec_id = -100555666777
        sec_dorm = await db.create_or_update_dorm(sec_id, 9999, "Block B Room 12")
        self.assertTrue(sec_dorm["dorm_code"].startswith("DORM-"))

        # 4. Update custom dorm code
        ok, code = await db.set_dorm_code(sec_id, "BLOCK-B12")
        self.assertTrue(ok)
        self.assertEqual(code, "BLOCK-B12")

        found_sec = await db.get_dorm_by_code("block-b12")
        self.assertIsNotNone(found_sec)
        self.assertEqual(found_sec["dorm_id"], sec_id)

    async def test_web_api_dorm_code_endpoint(self):
        """Verify FastAPI /api/dorms/code/{code} endpoint."""
        await db.init_db()
        await db.seed_default_dorm()
        from web import app
        from httpx import AsyncClient, ASGITransport

        active_dorms = await db.get_all_active_dorms()
        code = active_dorms[0]["dorm_code"]
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Valid code
            res = await client.get(f"/api/dorms/code/{code}")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["dorm_code"], code)
            self.assertIn("current_week", data)

            # Invalid code
            res404 = await client.get("/api/dorms/code/NONEXISTENT999")
            self.assertEqual(res404.status_code, 404)

    async def test_telegram_authenticated_dashboard_approval(self):
        """Only a signed-in approver can approve a pending dashboard photo."""
        from httpx import ASGITransport, AsyncClient
        from web import app

        await db.init_db()
        dorm_id = -1005555444
        admin_id = 105
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=admin_id,
            dorm_name="Dashboard Review Dorm",
            start_date="2026-11-23"
        )
        for user_id, name in ((102, "Cleaner A"), (103, "Cleaner B"), (104, "Reviewer"), (admin_id, "Admin")):
            await db.add_dorm_member(dorm_id, user_id, name, is_admin=1 if user_id == admin_id else 0)
        await db.set_dorm_pairs(dorm_id, [(102, 103), (104, admin_id)])
        week = await db.get_or_create_week(
            "2026-11-23", 1, 102, 103, [104, admin_id], dorm_id=dorm_id
        )
        approver_id = week["approver_id"]
        with patch(
            "config.get_current_time",
            return_value=datetime(2026, 11, 24, 10, 0, tzinfo=config.TIMEZONE)
        ):
            await db.submit_photo("2026-11-23", "dashboard-review-photo", 102, dorm_id=dorm_id)
        dorm = await db.get_dorm(dorm_id)
        prior_bot = getattr(app.state, "telegram_bot", None)
        app.state.telegram_bot = object()

        bot_token = "test-dashboard-auth-token"
        login_payload = {
            "id": approver_id,
            "first_name": "Reviewer",
            "auth_date": int(time.time())
        }
        check_string = "\n".join(
            f"{key}={login_payload[key]}" for key in sorted(login_payload)
        )
        login_payload["hash"] = hmac.new(
            hashlib.sha256(bot_token.encode("utf-8")).digest(),
            check_string.encode("utf-8"),
            hashlib.sha256
        ).hexdigest()
        transport = ASGITransport(app=app)
        try:
            with (
                patch("config.BOT_TOKEN", bot_token),
                patch("config.get_current_date", return_value=date(2026, 11, 24)),
                patch("handlers.approval.publish_approved_cleaning", new_callable=AsyncMock) as publish
            ):
                async with AsyncClient(transport=transport, base_url="http://test") as proxy_client:
                    proxy_login = await proxy_client.post(
                        "/api/auth/telegram",
                        json=login_payload,
                        headers={
                            "Origin": "http://test",
                            "X-Forwarded-Proto": "https"
                        }
                    )
                    self.assertEqual(proxy_login.status_code, 200)
                    self.assertIn("; secure", proxy_login.headers["set-cookie"].lower())

                async with AsyncClient(transport=transport, base_url="https://test") as client:
                    login_response = await client.post(
                        "/api/auth/telegram",
                        json=login_payload,
                        headers={"Origin": "https://test"}
                    )
                    self.assertEqual(login_response.status_code, 200)
                    self.assertTrue(login_response.json()["authenticated"])

                    review_response = await client.get(
                        f"/api/dorms/code/{dorm['dorm_code']}/review"
                    )
                    self.assertEqual(review_response.status_code, 200)
                    self.assertTrue(review_response.json()["can_approve"])

                    unauthorized_payload = {
                        "id": 102,
                        "first_name": "Cleaner",
                        "auth_date": int(time.time())
                    }
                    unauthorized_check = "\n".join(
                        f"{key}={unauthorized_payload[key]}"
                        for key in sorted(unauthorized_payload)
                    )
                    unauthorized_payload["hash"] = hmac.new(
                        hashlib.sha256(bot_token.encode("utf-8")).digest(),
                        unauthorized_check.encode("utf-8"),
                        hashlib.sha256
                    ).hexdigest()
                    await client.post(
                        "/api/auth/telegram",
                        json=unauthorized_payload,
                        headers={"Origin": "https://test"}
                    )
                    denied_approval = await client.post(
                        f"/api/dorms/code/{dorm['dorm_code']}/approve",
                        json={"week_start": "2026-11-23", "rating": 4},
                        headers={"Origin": "https://test"}
                    )
                    self.assertEqual(denied_approval.status_code, 403)

                    await client.post(
                        "/api/auth/telegram",
                        json=login_payload,
                        headers={"Origin": "https://test"}
                    )
                    approval_response = await client.post(
                        f"/api/dorms/code/{dorm['dorm_code']}/approve",
                        json={"week_start": "2026-11-23", "rating": 4, "review_text": "Floors are clean."},
                        headers={"Origin": "https://test"}
                    )
                    self.assertEqual(approval_response.status_code, 200)
                    self.assertEqual(approval_response.json()["tokens_each"], 24)
                    self.assertEqual((await db.get_week("2026-11-23", dorm_id=dorm_id))["final_status"], "completed")
                    self.assertEqual(await db.get_tsidat_balance(dorm_id, 102), 24)
                    self.assertEqual(await db.get_tsidat_balance(dorm_id, 103), 24)
                    self.assertEqual(await db.get_tsidat_balance(dorm_id, approver_id), 5)
                    publish.assert_awaited_once()

                    duplicate = await client.post(
                        f"/api/dorms/code/{dorm['dorm_code']}/approve",
                        json={"week_start": "2026-11-23", "rating": 4},
                        headers={"Origin": "https://test"}
                    )
                    self.assertEqual(duplicate.status_code, 409)
                    self.assertEqual(await db.get_tsidat_balance(dorm_id, approver_id), 5)
        finally:
            app.state.telegram_bot = prior_bot

    async def test_dorm_code_command(self):
        """Verify /code command replies with dorm code and dashboard link."""
        await db.init_db()
        await db.seed_default_dorm()
        from handlers import commands

        active_dorms = await db.get_all_active_dorms()
        code = active_dorms[0]["dorm_code"]

        update = MagicMock()
        update.effective_chat.id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        update.effective_chat.type = "supergroup"
        update.effective_user.id = 6163528558
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        await commands.dorm_code_command(update, context)

        update.effective_message.reply_text.assert_called_once()
        text_arg = update.effective_message.reply_text.call_args[0][0]
        self.assertIn(code, text_arg)
        self.assertIn(f"?code={code}", text_arg)

    async def test_role_context_aware_buttons_cleaner_vs_non_cleaner(self):
        """Verify Submit Cleaning button only appears for current week's cleaners."""
        await db.init_db()
        await db.seed_default_dorm()
        from handlers import commands

        # Get week 1 cleaners and an off-duty member
        d_id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        dorm = await db.get_dorm(d_id)
        pairs = await db.get_dorm_pairs(d_id)
        members = await db.get_dorm_members(d_id)
        members_by_id = {m["user_id"]: m["name"] for m in members}

        from scheduler import get_dorm_week_info
        week_info = get_dorm_week_info(dorm, pairs, members_by_id)
        self.assertIsNotNone(week_info)
        cleaner_id = week_info.cleaner1_id

        # Find off-duty member
        off_duty_id = None
        for m in members:
            if m["user_id"] not in (week_info.cleaner1_id, week_info.cleaner2_id):
                off_duty_id = m["user_id"]
                break
        self.assertIsNotNone(off_duty_id)

        # 1. Cleaner status view must have Submit Cleaning
        _, cleaner_status_kb = await commands.get_status_content(cleaner_id, dorm_id=d_id)
        cleaner_callbacks = [btn.callback_data for row in cleaner_status_kb.inline_keyboard for btn in row]
        self.assertIn("menu_done", cleaner_callbacks)

        # 2. Off-duty status view must NOT have Submit Cleaning
        _, off_duty_status_kb = await commands.get_status_content(off_duty_id, dorm_id=d_id)
        off_duty_callbacks = [btn.callback_data for row in off_duty_status_kb.inline_keyboard for btn in row]
        self.assertNotIn("menu_done", off_duty_callbacks)
        self.assertIn("menu_fines", off_duty_callbacks)

        # 3. get_user_week_role
        is_cleaner_yes, role_cleaner, _ = await commands.get_user_week_role(cleaner_id, dorm_id=d_id)
        self.assertTrue(is_cleaner_yes)
        self.assertEqual(role_cleaner, "CLEANER")

        is_cleaner_no, role_off_duty, _ = await commands.get_user_week_role(off_duty_id, dorm_id=d_id)
        self.assertFalse(is_cleaner_no)
        self.assertNotEqual(role_off_duty, "CLEANER")

    async def test_non_cleaner_menu_done_callback_guard(self):
        """Verify non-cleaner tapping menu_done gets alerted and rejected."""
        await db.init_db()
        await db.seed_default_dorm()
        from handlers import commands

        d_id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        members = await db.get_dorm_members(d_id)
        dorm = await db.get_dorm(d_id)
        pairs = await db.get_dorm_pairs(d_id)
        members_by_id = {m["user_id"]: m["name"] for m in members}

        from scheduler import get_dorm_week_info
        week_info = get_dorm_week_info(dorm, pairs, members_by_id)
        off_duty_member = next(m for m in members if m["user_id"] not in (week_info.cleaner1_id, week_info.cleaner2_id))

        update = MagicMock()
        update.callback_query.data = "menu_done"
        update.callback_query.from_user.id = off_duty_member["user_id"]
        update.callback_query.from_user.first_name = off_duty_member["name"]
        update.callback_query.answer = AsyncMock()
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        await commands.menu_callback_handler(update, context)

        update.callback_query.answer.assert_called_once()
        alert_msg = update.callback_query.answer.call_args[0][0]
        self.assertIn("not on cleaning duty", alert_msg.lower())
        self.assertTrue(update.callback_query.answer.call_args[1].get("show_alert"))

    async def test_reply_keyboard_text_handler_submit_guard(self):
        """Verify non-cleaner texting 'Submit Cleaning' is politely rejected and bottom keyboard stays."""
        await db.init_db()
        await db.seed_default_dorm()
        from handlers import commands

        d_id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        members = await db.get_dorm_members(d_id)
        dorm = await db.get_dorm(d_id)
        pairs = await db.get_dorm_pairs(d_id)
        members_by_id = {m["user_id"]: m["name"] for m in members}

        from scheduler import get_dorm_week_info
        week_info = get_dorm_week_info(dorm, pairs, members_by_id)
        off_duty_member = next(m for m in members if m["user_id"] not in (week_info.cleaner1_id, week_info.cleaner2_id))

        update = MagicMock()
        update.effective_chat.type = "private"
        update.effective_user.id = off_duty_member["user_id"]
        update.effective_user.first_name = off_duty_member["name"]
        update.effective_message.text = "🧼 Submit Cleaning"
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        await commands.reply_keyboard_text_handler(update, context)

        update.effective_message.reply_text.assert_called_once()
        reply_call = update.effective_message.reply_text.call_args
        self.assertIn("not on cleaning duty", reply_call[0][0].lower())
        reply_markup = reply_call[1].get("reply_markup")
        self.assertIsNotNone(reply_markup)
        self.assertTrue(reply_markup.is_persistent)

    async def test_configurable_cleaners_per_week_1_2_3(self):
        """Verify pair auto-generation and week info with 1, 2, and 3 cleaners per week."""
        await db.init_db()
        test_dorm_id = -999888777
        await db.create_or_update_dorm(
            dorm_id=test_dorm_id,
            dorm_name="Multi-Size Test Dorm",
            admin_id=6163528558,
            dorm_code="DORM-TEST-999",
            cleaners_per_week=1
        )
        # Register 6 members
        members_list = [
            (101, "Member 1"),
            (102, "Member 2"),
            (103, "Member 3"),
            (104, "Member 4"),
            (105, "Member 5"),
            (106, "Member 6"),
        ]
        for uid, name in members_list:
            await db.add_dorm_member(test_dorm_id, uid, name)

        # 1 Cleaner per week
        pairs_1 = await db.auto_generate_dorm_pairs(test_dorm_id)
        self.assertEqual(len(pairs_1), 6)
        for p in pairs_1:
            self.assertGreater(p[0], 0)
            self.assertEqual(p[1], 0)
            self.assertEqual(p[2], 0)
        saved_1 = await db.get_dorm_pairs(test_dorm_id)
        self.assertEqual(len(saved_1), 6)
        self.assertGreater(saved_1[0]["cleaner1_id"], 0)
        self.assertEqual(saved_1[0]["cleaner2_id"], 0)
        self.assertEqual(saved_1[0]["cleaner3_id"], 0)

        # 2 Cleaners per week
        await db.update_dorm_settings(test_dorm_id, cleaners_per_week=2)
        pairs_2 = await db.auto_generate_dorm_pairs(test_dorm_id)
        self.assertEqual(len(pairs_2), 3)
        for p in pairs_2:
            self.assertGreater(p[0], 0)
            self.assertGreater(p[1], 0)
            self.assertEqual(p[2], 0)
        saved_2 = await db.get_dorm_pairs(test_dorm_id)
        self.assertEqual(len(saved_2), 3)
        self.assertGreater(saved_2[0]["cleaner1_id"], 0)
        self.assertGreater(saved_2[0]["cleaner2_id"], 0)
        self.assertEqual(saved_2[0]["cleaner3_id"], 0)

        # 3 Cleaners per week
        await db.update_dorm_settings(test_dorm_id, cleaners_per_week=3)
        pairs_3 = await db.auto_generate_dorm_pairs(test_dorm_id)
        self.assertEqual(len(pairs_3), 2)
        for p in pairs_3:
            self.assertGreater(p[0], 0)
            self.assertGreater(p[1], 0)
            self.assertGreater(p[2], 0)
        saved_3 = await db.get_dorm_pairs(test_dorm_id)
        self.assertEqual(len(saved_3), 2)
        self.assertGreater(saved_3[0]["cleaner1_id"], 0)
        self.assertGreater(saved_3[0]["cleaner2_id"], 0)
        self.assertGreater(saved_3[0]["cleaner3_id"], 0)

        # Check DormWeekInfo with 3 cleaners
        dorm_data = await db.get_dorm(test_dorm_id)
        members_map = {uid: name for uid, name in members_list}
        from scheduler import get_dorm_week_info
        week_info = get_dorm_week_info(dorm_data, saved_3, members_map)
        self.assertEqual(len(week_info.cleaner_ids), 3)
        self.assertEqual(len(week_info.cleaners), 3)
        self.assertIn(" & ", week_info.cleaner_display)

    async def test_dorm_code_lookup_robustness(self):
        """Verify dorm lookup by code handles messy input, quotes, backticks, and fallbacks."""
        await db.init_db()
        await db.seed_default_dorm()
        default_dorm = await db.get_dorm(getattr(config, "DEFAULT_GROUP_ID", -1002378440774))
        self.assertIsNotNone(default_dorm)

        # Direct code
        found1 = await db.get_dorm_by_code(default_dorm["dorm_code"])
        self.assertIsNotNone(found1)
        self.assertEqual(found1["dorm_id"], default_dorm["dorm_id"])

        # With quotes and backticks
        found2 = await db.get_dorm_by_code(f"`'{default_dorm['dorm_code']}'`")
        self.assertIsNotNone(found2)
        self.assertEqual(found2["dorm_id"], default_dorm["dorm_id"])

        # Without DORM- prefix (e.g. 'XXXX-YYYY')
        found3 = await db.get_dorm_by_code(default_dorm["dorm_code"].replace("DORM-", ""))
        self.assertIsNotNone(found3)
        self.assertEqual(found3["dorm_id"], default_dorm["dorm_id"])
        # Guessable fallback aliases are disabled for privacy
        self.assertIsNone(await db.get_dorm_by_code("DORM-101"))

        # With # prefix and lowercase
        found4 = await db.get_dorm_by_code(f"#{default_dorm['dorm_code'].lower()}")
        self.assertIsNotNone(found4)
        self.assertEqual(found4["dorm_id"], default_dorm["dorm_id"])

    async def test_ai_chat_history_db_operations(self):
        """Verify adding, retrieving, and clearing AI conversational memory in db."""
        await db.init_db()
        test_chat_id = -888777666
        test_dorm_id = -888777666

        # Initially empty
        await db.clear_ai_chat_history(test_chat_id)
        history0 = await db.get_recent_ai_chat_history(test_chat_id)
        self.assertEqual(len(history0), 0)

        # Add user message and assistant reply
        await db.add_ai_chat_message(test_dorm_id, test_chat_id, 1001, "Nahom", "user", "What can I cook for dinner?")
        await db.add_ai_chat_message(test_dorm_id, test_chat_id, 0, "The Inspector", "assistant", "Stir-fry noodles or pasta with garlic!")

        history1 = await db.get_recent_ai_chat_history(test_chat_id, limit=5)
        self.assertEqual(len(history1), 2)
        self.assertEqual(history1[0]["role"], "user")
        self.assertEqual(history1[0]["content"], "What can I cook for dinner?")
        self.assertEqual(history1[1]["role"], "assistant")

        # Test user recent topics
        user_topics = await db.get_user_recent_chat_history(1001, limit=5)
        self.assertGreaterEqual(len(user_topics), 1)
        self.assertEqual(user_topics[0]["content"], "What can I cook for dinner?")

        # Clear
        deleted = await db.clear_ai_chat_history(test_chat_id)
        self.assertEqual(deleted, 2)
        history2 = await db.get_recent_ai_chat_history(test_chat_id)
        self.assertEqual(len(history2), 0)

    async def test_ai_wide_perspective_general_questions(self):
        """Verify that asking general questions gives friendly, helpful answers without forcing 'you are off duty'."""
        from services import ai_service
        context = (
            "Dorm: Test Dorm\n"
            "Role: OFF-DUTY ROOMMATE\n"
            "Current Duty: Cleaners: Alice & Bob | Approver: Charlie\n"
        )

        # 1. Joke
        joke_reply = ai_service.fallback_inspector_reply("tell me a joke", context, user_name="Nahom")
        self.assertNotIn("off duty", joke_reply.lower())
        self.assertNotIn("cleaning duty", joke_reply.lower())
        self.assertTrue(any(w in joke_reply.lower() for w in ("rule", "plate", "broom", "cup", "laugh", "frisbee", "roommate")))

        # 2. Food / Cooking
        food_reply = ai_service.fallback_inspector_reply("what should I cook for dinner?", context, user_name="Nahom")
        self.assertNotIn("off duty", food_reply.lower())
        self.assertTrue(any(w in food_reply.lower() for w in ("meal", "pasta", "noodles", "eggs", "cook", "ingredients")))

        # 3. Studying
        study_reply = ai_service.fallback_inspector_reply("how should I study for exams?", context, user_name="Nahom")
        self.assertNotIn("off duty", study_reply.lower())
        self.assertTrue(any(w in study_reply.lower() for w in ("study", "pomodoro", "focus", "exam")))

        # 4. Casual friendly greeting
        greeting_reply = ai_service.fallback_inspector_reply("hey what's up?", context, user_name="Nahom")
        self.assertNotIn("off duty", greeting_reply.lower())
        self.assertIn("Nahom", greeting_reply)

    async def test_ai_chat_history_conversational_memory(self):
        """Verify ask_ai records conversation turns and can access past history."""
        await db.init_db()
        from services import ai_service
        chat_id = -999111222
        dorm_id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        await db.clear_ai_chat_history(chat_id)

        # Ensure default dorm exists
        await db.seed_default_dorm()

        # First interaction
        reply1 = await ai_service.ask_ai("tell me a joke", dorm_id=dorm_id, user_name="Bilisuma", user_id=101, chat_id=chat_id)
        self.assertTrue(len(reply1) > 0)

        # History should now have 2 messages (user + assistant)
        history = await db.get_recent_ai_chat_history(chat_id)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["content"], "tell me a joke")
        self.assertEqual(history[0]["role"], "user")
        self.assertEqual(history[1]["role"], "assistant")

        # Second interaction (follow-up)
        reply2 = await ai_service.ask_ai("what did you say earlier?", dorm_id=dorm_id, user_name="Bilisuma", user_id=101, chat_id=chat_id)
        self.assertTrue(len(reply2) > 0)

        # History now has 4 messages
        history2 = await db.get_recent_ai_chat_history(chat_id)
        self.assertEqual(len(history2), 4)

    async def test_reset_ai_command(self):
        """Verify /reset_ai command clears conversational memory and sends confirmation."""
        await db.init_db()
        from handlers import ai_chat
        chat_id = -777666555
        await db.add_ai_chat_message(chat_id, chat_id, 101, "Nahom", "user", "Remember this message")

        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        await ai_chat.reset_ai_command(update, context)

        update.effective_message.reply_text.assert_called_once()
        sent_text = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("memory cleared", sent_text.lower())

        # Verify DB is cleared
        history = await db.get_recent_ai_chat_history(chat_id)
        self.assertEqual(len(history), 0)

    async def test_inspector_bossy_chatting_personality_and_complete_explanations(self):
        """Verify the Inspector combines bossy authority with friendly chatting and complete explanations."""
        from services import ai_service
        from handlers import ai_chat

        # 1. System Prompt contains dual personality & complete explanation rules
        sys_prompt = ai_service.SYSTEM_PROMPT
        self.assertIn("BOSSY INSPECTOR", sys_prompt)
        self.assertIn("CHATTING", sys_prompt)
        self.assertIn("COMPLETE EXPLANATIONS", sys_prompt)
        self.assertIn("NEVER CUT OFF", sys_prompt)

        # 2. Explanation requests in fallback provide complete, bossy, punctuated responses
        context = "Dorm: Test Dorm\nCurrent Duty: Cleaners: Alice & Bob | Approver: Charlie\n"
        reply = ai_service.fallback_inspector_reply("can you explain how Tsidat works?", context, user_name="Bilisuma")
        self.assertIn("Bilisuma", reply)
        self.assertTrue(any(w in reply for w in ("Inspector", "disciplined", "knowledgeable", "dorm")))
        self.assertTrue(reply.endswith(".") or reply.endswith("!"))
        self.assertNotIn("off duty", reply.lower())

        # 3. send_safe_reply splits long messages without cutting mid-word
        mock_msg = MagicMock()
        mock_msg.reply_text = AsyncMock()
        long_text = "Paragraph 1: " + ("A" * 2500) + "\n\nParagraph 2: " + ("B" * 2500)
        await ai_chat.send_safe_reply(mock_msg, long_text)
        self.assertEqual(mock_msg.reply_text.call_count, 2)

    async def test_ai_status_command_offline_and_online(self):
        """Verify /ai_status accurately diagnoses online vs offline state and directs user to set key."""
        await db.init_db()
        from handlers import ai_chat
        test_dorm_id = -100444555666
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=999, dorm_name="Status Dorm")

        mock_update = MagicMock()
        mock_update.effective_user.id = 999
        mock_update.effective_chat.id = test_dorm_id
        mock_update.effective_chat.type = "supergroup"
        mock_update.effective_message.reply_text = AsyncMock()
        mock_context = MagicMock()

        # 1. No key configured -> Offline fallback diagnostic
        await ai_chat.ai_status_command(mock_update, mock_context)
        call_text = mock_update.effective_message.reply_text.call_args[0][0]
        self.assertIn("OFFLINE FALLBACK MODE", call_text)
        self.assertIn("/set_ai_key", call_text)

        # 2. Key configured -> Online Gemini status
        await db.set_dorm_ai_key(test_dorm_id, "AIzaSyTestKey1234")
        await ai_chat.ai_status_command(mock_update, mock_context)
        call_text_online = mock_update.effective_message.reply_text.call_args[0][0]
        self.assertIn("ONLINE", call_text_online)
        self.assertIn("Google Gemini", call_text_online)
        self.assertIn("...1234", call_text_online)

        # 3. Groq key configured -> Online Groq status
        await db.set_dorm_ai_key(test_dorm_id, "gsk_TestGroqKey9999")
        await ai_chat.ai_status_command(mock_update, mock_context)
        call_text_groq = mock_update.effective_message.reply_text.call_args[0][0]
        self.assertIn("ONLINE", call_text_groq)
        self.assertIn("Groq Cloud", call_text_groq)
        self.assertIn("...9999", call_text_groq)

    async def test_ai_working_diagnostic_fallback_response(self):
        """Verify asking if the AI is working returns clear diagnostic instructions instead of repeating greetings."""
        from services import ai_service
        context = "Dorm: Test Dorm\nCurrent Duty: Cleaners: Alice & Bob | Approver: Charlie\n"
        queries = [
            "the bot says the same thing again and again, is the ai not working",
            "is the ai working?",
            "why do you repeat the same thing everytime",
        ]
        for q in queries:
            reply = ai_service.fallback_inspector_reply(q, context, user_name="Mintesnot")
            self.assertIn("live ai is unavailable", reply.lower())
            self.assertIn("/set_ai_key", reply)

    async def test_dashboard_url_clean_slash_formatting(self):
        """Verify dashboard URLs are generated cleanly as inspector.app.aletcloud.com/?code=..."""
        from handlers import commands
        # With dorm code
        kb_with_code = commands.get_main_menu_inline_keyboard(is_cleaner=False, dorm_code="DORM-PCJK-LPR7")
        btn_with_code = kb_with_code.inline_keyboard[-1][-1]
        self.assertEqual(btn_with_code.text, "🌐 Open Dashboard")
        self.assertEqual(btn_with_code.url, "https://inspector.app.aletcloud.com/?code=DORM-PCJK-LPR7")

        # Without dorm code, never open the dashboard root (which may restore another dorm).
        kb_no_code = commands.get_main_menu_inline_keyboard(is_cleaner=False, dorm_code=None)
        self.assertFalse(any(
            button.text == "🌐 Open Dashboard"
            for row in kb_no_code.inline_keyboard
            for button in row
        ))

        kb_other_dorm = commands.get_main_menu_inline_keyboard(
            is_cleaner=False,
            dorm_code="DORM-OTHER-123",
        )
        other_dorm_button = next(
            button
            for row in kb_other_dorm.inline_keyboard
            for button in row
            if button.text == "🌐 Open Dashboard"
        )
        self.assertEqual(
            other_dorm_button.url,
            "https://inspector.app.aletcloud.com/?code=DORM-OTHER-123",
        )

    async def test_dashboard_missing_schedule_does_not_show_tbd_as_cleaner(self):
        """A dorm with no pairs reports that its schedule is missing, not a fake cleaner name."""
        import web

        await db.init_db()
        dorm_id = -1005555999
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=777008,
            dorm_name="Unscheduled Dorm",
            start_date="2026-12-07",
        )
        dorm = await db.get_dorm(dorm_id)

        dashboard = await web.get_dorm_detail(dorm["dorm_code"])

        self.assertEqual(dashboard["current_week"]["cleaners_display"], "Schedule not configured")
        self.assertEqual(dashboard["current_week"]["cleaner1"], "No cleaner assigned")
        self.assertNotIn("TBD", str(dashboard["current_week"]))

    async def test_default_seeding_preserves_saved_pair_assignments(self):
        """Default-dorm seeding fills empty rotations without replacing saved pairings."""
        await db.init_db()
        default_group = -1005555990
        secondary_group = -1005555991
        admin_id = config.MEMBERS[0].user_id
        configured_pairs = [(first.user_id, second.user_id) for first, second in config.PAIRS]
        saved_pairs = list(reversed(configured_pairs))

        with patch.object(config, "GROUP_ID", default_group), patch.object(config, "ADMIN_ID", admin_id):
            await db.seed_default_dorm()
            await db.set_dorm_pairs(default_group, saved_pairs)
            await db.seed_default_dorm()

            default_pairs = await db.get_dorm_pairs(default_group)
            self.assertEqual(
                [(pair["cleaner1_id"], pair["cleaner2_id"]) for pair in default_pairs],
                saved_pairs,
            )

            await db.seed_default_dorm_for_group(secondary_group)
            await db.set_dorm_pairs(secondary_group, saved_pairs)
            await db.seed_default_dorm_for_group(secondary_group)

            secondary_pairs = await db.get_dorm_pairs(secondary_group)
            self.assertEqual(
                [(pair["cleaner1_id"], pair["cleaner2_id"]) for pair in secondary_pairs],
                saved_pairs,
            )

    async def test_ai_flexible_response_length_and_username_mentions(self):
        """Verify the Inspector supports flexible length (short vs detailed) and usernames."""
        from services import ai_service
        # 1. System Prompt contains flexible length & telegram username guidelines
        sys_prompt = ai_service.SYSTEM_PROMPT
        self.assertIn("FLEXIBLE RESPONSE LENGTH", sys_prompt)
        self.assertIn("SHORT & PUNCHY", sys_prompt)
        self.assertIn("RESERVE @username ONLY FOR URGENT CHAT SUMMONS", sys_prompt)
        self.assertIn("@username", sys_prompt)

        # 2. Database user username sync
        await db.init_db()
        test_user_id = 99887766
        test_dorm_id = -100555666777
        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=test_user_id, dorm_name="Mention Dorm")
        await db.add_dorm_member(dorm_id=test_dorm_id, user_id=test_user_id, name="Dawit")
        await db.upsert_user(test_user_id, "Dawit", username="dawit_t")

        members = await db.get_dorm_members(test_dorm_id)
        d_member = next(m for m in members if m["user_id"] == test_user_id)
        self.assertEqual(d_member["username"], "dawit_t")

        # 3. Context builder lists clean real names in roster and separate username directory for urgent summons
        context = await ai_service.build_dorm_context(test_dorm_id, user_id=test_user_id)
        self.assertIn("All Roommates: Dawit", context)
        self.assertIn("Dawit: @dawit_t", context)
        self.assertIn("Telegram Username Directory", context)

        # 4. Short greeting fallback produces punchy response without spamming usernames
        short_reply = ai_service.fallback_inspector_reply("sup inspector", context, user_name="Dawit")
        self.assertTrue(len(short_reply.split()) <= 30)
        self.assertNotIn("@dawit_t", short_reply)

        # 5. Urgent summon ping uses @username to notify roommate to look at chat
        summon_reply = ai_service.fallback_inspector_reply("tell dawit to look at the chat", context, user_name="Nahom")
        self.assertIn("@dawit_t", summon_reply)

    async def test_long_text_explanation_formatting_and_zero_emojis(self):
        """Verify long explanations render structured markdown formatting with zero emojis."""
        from services import ai_service
        from handlers import ai_chat
        from telegram.constants import ParseMode

        raw_explanation = (
            "🚀 **Dorm Cleaning Protocol** 🧹✨\n"
            "Here is how duty works:\n"
            "**1. Announcement**\n"
            "* Every Monday at 8:00 AM.\n"
            "* Both cleaners must participate.\n\n"
            "**2. Approver Inspection**\n"
            "- Photo proof is due before Friday 8:00 PM.\n"
            "- A 5-star rating earns **+25 tokens**!\n"
        )
        formatted = ai_service.sanitize_ai_response(raw_explanation)

        # 1. Zero emojis
        self.assertNotIn("🚀", formatted)
        self.assertNotIn("🧹", formatted)
        self.assertNotIn("✨", formatted)

        # 2. Markdown headers, bolding, and bullet points preserved & formatted for Telegram
        self.assertIn("*Dorm Cleaning Protocol*", formatted)
        self.assertIn("*1. Announcement*", formatted)
        self.assertIn("• Every Monday at 8:00 AM.", formatted)
        self.assertIn("*+25 tokens*", formatted)

        # 3. send_safe_reply sends with ParseMode.MARKDOWN when formatted
        mock_msg = MagicMock()
        mock_msg.reply_text = AsyncMock()
        await ai_chat.send_safe_reply(mock_msg, formatted)
        mock_msg.reply_text.assert_called_once()
        call_kwargs = mock_msg.reply_text.call_args[1]
        self.assertEqual(call_kwargs.get("parse_mode"), ParseMode.MARKDOWN)

    async def test_dashboard_privacy_no_available_dorms_leak(self):
        """Verify web dashboard does NOT leak other dorm codes or list available active dorms."""
        from httpx import ASGITransport, AsyncClient
        from web import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/")
            self.assertEqual(resp.status_code, 200)
            html = resp.text

            # Privacy verification: NO public dorm listing or quick select buttons
            self.assertNotIn("AVAILABLE ACTIVE DORMS", html)
            self.assertNotIn("populateQuickDorms", html)
            self.assertNotIn("portal-quick-container", html)
            self.assertNotIn("portal-quick-dorms", html)
            # Private code guidance prompt is present instead
            self.assertIn("Need your dorm code? Ask in your dorm Telegram group", html)

    async def test_ai_multi_provider_failover(self):
        """Verify automatic failover from primary provider (Gemini) to secondary (Groq) on 429/503 errors."""
        from services import ai_service
        import os
        from unittest.mock import patch, AsyncMock
        import httpx

        # 1. Test get_available_ai_providers logic
        orig_gemini = os.environ.get("GEMINI_API_KEY")
        orig_groq = os.environ.get("GROQ_API_KEY")
        try:
            os.environ["GEMINI_API_KEY"] = "AIzaSyFakeGeminiKey"
            os.environ["GROQ_API_KEY"] = "gsk_FakeGroqKey"

            # Primary dorm: includes Gemini first, then Groq failover
            providers = ai_service.get_available_ai_providers(dorm_key=None, allow_env_fallback=True)
            self.assertEqual(len(providers), 2)
            self.assertEqual(providers[0], ("gemini", "AIzaSyFakeGeminiKey"))
            self.assertEqual(providers[1], ("groq", "gsk_FakeGroqKey"))

            # Secondary dorm with no key: empty list (no env fallback)
            sec_providers = ai_service.get_available_ai_providers(dorm_key=None, allow_env_fallback=False)
            self.assertEqual(len(sec_providers), 0)

            # Secondary dorm with custom Groq key: returns custom Groq
            sec_custom = ai_service.get_available_ai_providers(dorm_key="gsk_SecKey", allow_env_fallback=False)
            self.assertEqual(sec_custom, [("groq", "gsk_SecKey")])
        finally:
            if orig_gemini:
                os.environ["GEMINI_API_KEY"] = orig_gemini
            elif "GEMINI_API_KEY" in os.environ:
                os.environ.pop("GEMINI_API_KEY")
            if orig_groq:
                os.environ["GROQ_API_KEY"] = orig_groq
            elif "GROQ_API_KEY" in os.environ:
                os.environ.pop("GROQ_API_KEY")

        # 2. Test failover execution in ask_ai
        await db.init_db()
        test_dorm_id = -1002378440774  # Default/primary dorm
        fake_response = httpx.Response(status_code=429, request=httpx.Request("POST", "https://api.google.com"))

        with patch("services.ai_service.get_available_ai_providers") as mock_providers:
            mock_providers.return_value = [("gemini", "AIzaKey"), ("groq", "gsk_Key")]

            with patch("services.ai_service.query_gemini", side_effect=httpx.HTTPStatusError("Rate limit", request=fake_response.request, response=fake_response)), \
                 patch("services.ai_service.query_openai", new_callable=AsyncMock) as mock_openai:
                mock_openai.return_value = "Inspector here! Floors are clean."

                reply = await ai_service.ask_ai("Hello inspector", test_dorm_id, user_name="Mintesnot")
                self.assertIn("Floors are clean", reply)
                mock_openai.assert_called_once()

    async def test_setup_rerun_preserves_roster_settings(self):
        """Repeating /setup during onboarding must not reset the admin's configuration."""
        from handlers.setup import set_expected_members_command, setup_command

        await db.init_db()
        dorm_id = -1005544332211
        admin_id = 9001
        await db.create_or_update_dorm(
            dorm_id=dorm_id, admin_id=admin_id, dorm_name="Stable Setup Dorm", status="setup"
        )
        await db.add_dorm_member(dorm_id, admin_id, "Dorm Admin", is_admin=1)
        await db.update_dorm_settings(
            dorm_id, fine_amount=200, cleaners_per_week=3
        )
        await db.set_dorm_expected_members(dorm_id, 5)

        update = MagicMock()
        update.effective_user.id = admin_id
        update.effective_user.first_name = "Dorm Admin"
        update.effective_user.username = "dorm_admin"
        update.effective_chat.id = dorm_id
        update.effective_chat.type = "supergroup"
        update.effective_chat.title = "Renamed Group"
        update.effective_message.message_thread_id = None
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.bot.get_me = AsyncMock(return_value=MagicMock(username="TestDormBot"))
        context.bot.send_message = AsyncMock()

        await setup_command(update, context)

        dorm = await db.get_dorm(dorm_id)
        self.assertEqual(dorm["dorm_name"], "Stable Setup Dorm")
        self.assertEqual(dorm["fine_amount"], 200)
        self.assertEqual(dorm["cleaners_per_week"], 3)
        self.assertEqual(dorm["expected_members"], 5)
        context.bot.send_message.assert_not_awaited()

        context.args = ["6"]
        await set_expected_members_command(update, context)
        self.assertEqual((await db.get_dorm(dorm_id))["expected_members"], 6)

    async def test_setup_launch_waits_for_connected_roster_and_is_idempotent(self):
        """Launch requires the exact connected roster and repeated taps do not relaunch."""
        from handlers.setup import setup_launch_callback

        await db.init_db()
        dorm_id = -1005544332212
        admin_id = 9101
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=admin_id,
            dorm_name="Launch Test Dorm",
            start_date="2026-11-30",
            status="setup"
        )
        await db.update_dorm_settings(dorm_id, cleaners_per_week=2)
        await db.set_dorm_expected_members(dorm_id, 3)
        for user_id, name in ((admin_id, "Admin"), (9102, "Roommate B"), (9103, "Roommate C")):
            await db.add_dorm_member(
                dorm_id, user_id, name, is_admin=1 if user_id == admin_id else 0
            )
        await db.upsert_user(admin_id, "Admin", chat_id=admin_id)
        await db.upsert_user(9102, "Roommate B", chat_id=9102)

        update = MagicMock()
        query = update.callback_query
        query.data = f"setup_launch_{dorm_id}"
        query.from_user.id = admin_id
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        context = MagicMock()
        context.bot.send_message = AsyncMock()

        with (
            patch("handlers.setup.config.get_meme_file", return_value=None),
            patch("handlers.setup._get_next_or_current_monday", return_value=date(2026, 11, 30)),
        ):
            await setup_launch_callback(update, context)
            self.assertEqual((await db.get_dorm(dorm_id))["status"], "setup")
            context.bot.send_message.assert_not_awaited()
            self.assertIn("2/3", query.answer.call_args.args[0])

            await db.upsert_user(9103, "Roommate C", chat_id=9103)
            query.answer.reset_mock()
            await setup_launch_callback(update, context)
            self.assertEqual((await db.get_dorm(dorm_id))["status"], "active")
            context.bot.send_message.assert_awaited_once()

            query.answer.reset_mock()
            await setup_launch_callback(update, context)
            self.assertIn("already launched", query.answer.call_args.args[0])
            context.bot.send_message.assert_awaited_once()

        pairs = await db.get_dorm_pairs(dorm_id)
        assigned_ids = [
            uid
            for pair in pairs
            for uid in (pair["cleaner1_id"], pair["cleaner2_id"], pair["cleaner3_id"])
            if uid
        ]
        self.assertEqual(set(assigned_ids), {admin_id, 9102, 9103})
        self.assertEqual(len(assigned_ids), 3)

    async def test_member_name_prompt_upon_joining_and_name_command(self):
        """Verify that when a member or admin joins, the bot asks for their name and /name updates it."""
        from handlers import commands
        from unittest.mock import AsyncMock, MagicMock
        from telegram.ext import ApplicationHandlerStop

        await db.init_db()
        test_dorm_id = -1009988776655
        test_admin_id = 11223344
        test_member_id = 55667788

        await db.create_or_update_dorm(dorm_id=test_dorm_id, admin_id=test_admin_id, dorm_name="Privacy Dorm")

        # 1. Member joins via deep link
        update = MagicMock()
        update.effective_user.id = test_member_id
        update.effective_user.first_name = "UserFirst"
        update.effective_user.username = "user_uname"
        update.effective_chat.id = test_member_id
        update.effective_chat.type = "private"
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = [f"join_{abs(test_dorm_id)}"]
        context.user_data = {}
        context.bot.send_message = AsyncMock()

        await commands.start_command(update, context)
        group_join_notice_count = context.bot.send_message.await_count
        await commands.start_command(update, context)
        self.assertEqual(context.bot.send_message.await_count, group_join_notice_count)
        self.assertEqual(
            (await db.get_dorm_member(test_dorm_id, test_member_id))["name"],
            "UserFirst"
        )
        self.assertEqual(
            (await db.get_dorm_member(test_dorm_id, test_member_id))["username"],
            "user_uname"
        )

        # Verify bot asked for their name upon joining
        self.assertEqual(context.user_data.get("awaiting_name"), test_dorm_id)
        reply_calls = update.effective_message.reply_text.call_args_list
        welcome_call_text = reply_calls[0][0][0]
        self.assertIn("What is your name?", welcome_call_text)
        self.assertIn("Please reply with your real name", welcome_call_text)

        # 2. Member replies with their real name in private chat
        reply_update = MagicMock()
        reply_update.effective_user.id = test_member_id
        reply_update.effective_user.first_name = "UserFirst"
        reply_update.effective_user.username = "user_uname"
        reply_update.effective_chat.id = test_member_id
        reply_update.effective_chat.type = "private"
        reply_update.effective_message.text = "Nahom Tadesse"
        reply_update.effective_message.reply_text = AsyncMock()

        with self.assertRaises(ApplicationHandlerStop):
            await commands.handle_name_reply(reply_update, context)

        # Name should be updated in DB and name_confirmed set
        db_member = await db.get_dorm_member(test_dorm_id, test_member_id)
        self.assertEqual(db_member["name"], "Nahom Tadesse")
        self.assertEqual(await db.get_setting(f"name_confirmed_{test_member_id}"), "1")
        self.assertNotIn("awaiting_name", context.user_data)

        # 3. /name command allows updating name at any time
        name_cmd_update = MagicMock()
        name_cmd_update.effective_user.id = test_member_id
        name_cmd_update.effective_chat.id = test_member_id
        name_cmd_update.effective_message.reply_text = AsyncMock()

        name_cmd_context = MagicMock()
        name_cmd_context.args = ["Nahom", "The", "Great"]
        name_cmd_context.user_data = {}

        await commands.set_name_command(name_cmd_update, name_cmd_context)
        db_member_updated = await db.get_dorm_member(test_dorm_id, test_member_id)
        self.assertEqual(db_member_updated["name"], "Nahom The Great")

    async def test_odd_and_even_dorm_members_pairing_logic(self):
        """Verify fair pairing logic for both odd (3, 5, 7) and even (4, 6, 8) dorms."""
        await db.init_db()

        # Case 1: Even Dorm (4 members, 2 per week) -> 2 pairs, 0 third cleaners
        dorm_even_id = -100444555666
        await db.create_or_update_dorm(dorm_even_id, admin_id=1, dorm_name="Even Dorm", cleaners_per_week=2)
        for i in range(1, 5):
            await db.add_dorm_member(dorm_even_id, user_id=100 + i, name=f"Even_{i}")
        pairs_even = await db.auto_generate_dorm_pairs(dorm_even_id)
        self.assertEqual(len(pairs_even), 2)
        self.assertEqual(pairs_even[0], (101, 102, 0))
        self.assertEqual(pairs_even[1], (103, 104, 0))

        # Case 2: Odd Dorm (5 members, 2 per week) -> Week 1 pair (101, 102), Week 2 trio (103, 104, 105)
        # Every roommate cleans exactly once per 2-week cycle!
        dorm_odd5_id = -100555666777
        await db.create_or_update_dorm(dorm_odd5_id, admin_id=1, dorm_name="Odd 5 Dorm", cleaners_per_week=2)
        for i in range(1, 6):
            await db.add_dorm_member(dorm_odd5_id, user_id=200 + i, name=f"Odd5_{i}")
        pairs_odd5 = await db.auto_generate_dorm_pairs(dorm_odd5_id)
        self.assertEqual(len(pairs_odd5), 2)
        self.assertEqual(pairs_odd5[0], (201, 202, 0))
        self.assertEqual(pairs_odd5[1], (203, 204, 205))

        # Case 3: Odd Dorm (7 members, 2 per week) -> Week 1 (301, 302), Week 2 (303, 304), Week 3 trio (305, 306, 307)
        # Every roommate cleans exactly once per 3-week cycle!
        dorm_odd7_id = -100777888999
        await db.create_or_update_dorm(dorm_odd7_id, admin_id=1, dorm_name="Odd 7 Dorm", cleaners_per_week=2)
        for i in range(1, 8):
            await db.add_dorm_member(dorm_odd7_id, user_id=300 + i, name=f"Odd7_{i}")
        pairs_odd7 = await db.auto_generate_dorm_pairs(dorm_odd7_id)
        self.assertEqual(len(pairs_odd7), 3)
        self.assertEqual(pairs_odd7[0], (301, 302, 0))
        self.assertEqual(pairs_odd7[1], (303, 304, 0))
        self.assertEqual(pairs_odd7[2], (305, 306, 307))

        # Case 4: 3 members with 2 cleaners/week -> 1 trio of all 3
        dorm_odd3_id = -100333444555
        await db.create_or_update_dorm(dorm_odd3_id, admin_id=1, dorm_name="Odd 3 Dorm", cleaners_per_week=2)
        for i in range(1, 4):
            await db.add_dorm_member(dorm_odd3_id, user_id=400 + i, name=f"Odd3_{i}")
        pairs_odd3 = await db.auto_generate_dorm_pairs(dorm_odd3_id)
        self.assertEqual(len(pairs_odd3), 1)
        self.assertEqual(pairs_odd3[0], (401, 402, 403))

        # Case 5: 4 members with 3 cleaners/week keeps the final singleton unique.
        dorm_team3_id = -100333444556
        await db.create_or_update_dorm(
            dorm_team3_id, admin_id=1, dorm_name="Three Cleaner Dorm", cleaners_per_week=3
        )
        for i in range(1, 5):
            await db.add_dorm_member(dorm_team3_id, user_id=500 + i, name=f"Team3_{i}")
        pairs_team3 = await db.auto_generate_dorm_pairs(dorm_team3_id)
        assigned_team3 = [uid for team in pairs_team3 for uid in team if uid]
        self.assertEqual(set(assigned_team3), {501, 502, 503, 504})
        self.assertEqual(len(assigned_team3), 4)

    async def test_our_dorm_escapes_name_prompts_and_setup(self):
        """Verify that our pre-configured dorm and its members escape onboarding name prompts and setup resets."""
        from handlers import commands, setup
        from unittest.mock import AsyncMock, MagicMock

        await db.init_db()
        await db.seed_default_dorm()

        # 1. Existing member of our dorm (e.g. Mintesnot or Nahom) runs /start in DM
        test_uid = 6163528558  # Mintesnot
        update = MagicMock()
        update.effective_user.id = test_uid
        update.effective_user.first_name = "Mintesnot"
        update.effective_user.username = "mintesnot"
        update.effective_chat.id = test_uid
        update.effective_chat.type = "private"
        update.effective_message.reply_text = AsyncMock()
        update.effective_message.reply_photo = AsyncMock()

        context = MagicMock()
        context.args = []
        context.user_data = {}

        await commands.start_command(update, context)

        # Must NOT prompt for name or set awaiting_name
        self.assertNotIn("awaiting_name", context.user_data)
        all_replies = [call[0][0] for call in update.effective_message.reply_text.call_args_list if call[0]]
        for reply in all_replies:
            self.assertNotIn("What is your name?", reply)
            self.assertNotIn("Currently your name is listed as", reply)

        # 2. Existing member of our dorm sends a regular question in DM
        chat_update = MagicMock()
        chat_update.effective_user.id = test_uid
        chat_update.effective_chat.id = test_uid
        chat_update.effective_chat.type = "private"
        chat_update.effective_message.text = "What is the cleaning schedule?"
        chat_update.effective_message.reply_text = AsyncMock()

        # handle_name_reply should ignore it and not treat it as a name
        context.user_data["awaiting_name"] = -1002378440774
        await commands.handle_name_reply(chat_update, context)
        # Should clear awaiting_name and not rename the user
        self.assertNotIn("awaiting_name", context.user_data)
        m = await db.get_dorm_member(-1002378440774, test_uid)
        self.assertEqual(m["name"], "Mintesnot")

        # 3. Running /setup in our dorm warns that it is already setup and does not reset or prompt admin
        setup_update = MagicMock()
        setup_update.effective_user.id = test_uid
        setup_update.effective_user.first_name = "Mintesnot"
        setup_update.effective_chat.id = -1002378440774
        setup_update.effective_chat.type = "supergroup"
        setup_update.effective_message.reply_text = AsyncMock()
        setup_update.effective_message.message_thread_id = 2031

        setup_context = MagicMock()
        setup_context.bot.send_message = AsyncMock()

        await setup.setup_command(setup_update, setup_context)
        setup_text = setup_update.effective_message.reply_text.call_args[0][0]
        self.assertIn("already set up and active", setup_text)
        setup_context.bot.send_message.assert_not_called()

    async def test_approval_sends_photo_and_well_done_to_group_and_stops_cleaner_prompts(self):
        """Verify that photo approval sends the cleaning photo & well done to group and stops cleaner prompts."""
        from handlers import approval, commands
        from services import ai_service
        from unittest.mock import AsyncMock, MagicMock

        await db.init_db()
        await db.seed_default_dorm()

        dorm_id = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        pairs = await db.get_dorm_pairs(dorm_id)
        members = await db.get_dorm_members(dorm_id)
        m_map = {m["user_id"]: m["name"] for m in members}

        from scheduler import get_dorm_week_info
        d = await db.get_dorm(dorm_id)
        week_info = get_dorm_week_info(d, pairs, m_map)

        # 1. Create week and submit photo
        week_rec = await db.get_or_create_week(
            week_start=week_info.week_start,
            week_number=week_info.week_number,
            cleaner1_id=week_info.cleaner1_id,
            cleaner2_id=week_info.cleaner2_id,
            eligible_approver_ids=[m["user_id"] for m in members if m["user_id"] not in week_info.cleaner_ids],
            dorm_id=dorm_id
        )
        test_file_id = "test_photo_clean_room_98765"
        await db.submit_photo(week_info.week_start, test_file_id, week_info.cleaner1_id, dorm_id=dorm_id)

        # 2. Approver submits 5-star rating via rate_photo_callback
        update = MagicMock()
        update.callback_query.data = f"rate_5_{dorm_id}_{week_info.week_start}"
        update.callback_query.from_user.id = week_rec["approver_id"]
        update.callback_query.message.photo = None
        update.callback_query.message.text = "Rating prompt"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()

        context = MagicMock()
        context.bot.send_photo = AsyncMock()
        context.bot.send_message = AsyncMock()

        await approval.rate_photo_callback(update, context)

        # 3. Verify photo was sent to the group chat with well-done text
        send_photo_calls = context.bot.send_photo.call_args_list
        # At least one send_photo call must be to group with the cleaners' photo_file_id
        group_photo_call = next((c for c in send_photo_calls if c.kwargs.get("chat_id") == dorm_id), None)
        self.assertIsNotNone(group_photo_call, "Cleaning photo was not sent to dorm group")
        self.assertEqual(group_photo_call.kwargs.get("photo"), test_file_id)
        caption = group_photo_call.kwargs.get("caption", "")
        self.assertIn("Well Done! Cleaning Approved", caption)
        self.assertIn("duty completed for the week", caption)

        # 4. Verify cleaner week role: no longer cleaner (now CLEANER_DONE, is_cleaner=False)
        is_cleaner, role_name, _ = await commands.get_user_week_role(week_info.cleaner1_id, dorm_id=dorm_id)
        self.assertFalse(is_cleaner, "Cleaner should not have active cleaner flag once approved")
        self.assertEqual(role_name, "CLEANER_DONE")

        for cleaner_id in week_info.cleaner_ids:
            is_cleaner, role_name, _ = await commands.get_user_week_role(
                cleaner_id, dorm_id=dorm_id
            )
            self.assertFalse(is_cleaner, f"Cleaner {cleaner_id} should be off duty after approval")
            self.assertEqual(role_name, "CLEANER_DONE")
        cleaner_balances = [
            await db.get_tsidat_balance(dorm_id, cleaner_id)
            for cleaner_id in week_info.cleaner_ids
        ]
        self.assertTrue(all(balance > 0 for balance in cleaner_balances))
        self.assertEqual(len(set(cleaner_balances)), 1)

        # 5. Verify /status content says done for the week and does not show 'Submit Cleaning' button
        status_text, status_kb = await commands.get_status_content(user_id=week_info.cleaner1_id, dorm_id=dorm_id)
        self.assertIn("Done for the week!", status_text)
        all_btn_texts = [btn.text for row in status_kb.inline_keyboard for btn in row]
        self.assertNotIn("Submit Cleaning", all_btn_texts)

        # 6. Verify AI service does not prompt cleaner to clean
        ai_reply = ai_service.fallback_inspector_reply(
            "Am I on duty?",
            dorm_context=f"Current Duty: Cleaners: Bilisuma & Nahom | Approver: Mintesnot | Status: Completed & Approved (5★ Stars)\nRole: CLEANER (DUTY COMPLETED & APPROVED)",
            user_name="Bilisuma"
        )
        self.assertIn("already completed your cleaning duty", ai_reply)
        self.assertIn("done for the week", ai_reply)
        self.assertNotIn("Submit photo proof before Friday", ai_reply)

    async def test_photo_submission_only_sent_to_approver_never_group_buttons(self):
        """Pre-approval photo and Approve/Reject buttons go ONLY to the assigned approver DM, never to the group."""
        from telegram.error import TelegramError
        from handlers.cleaning import photo_message_handler

        await db.init_db()
        dorm_id = -1005555991
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=105,
            dorm_name="Private Review Dorm",
            start_date="2026-11-23"
        )
        for uid, name in ((102, "Cleaner A"), (103, "Cleaner B"), (104, "Approver"), (105, "Admin")):
            await db.add_dorm_member(dorm_id, uid, name, is_admin=1 if uid == 105 else 0)
        await db.set_dorm_pairs(dorm_id, [(102, 103), (104, 105)])
        week = await db.get_or_create_week("2026-11-23", 1, 102, 103, [104], dorm_id=dorm_id)
        approver_id = week["approver_id"]

        # Case A: Cleaner submits photo in DM; approver DM succeeds
        update = MagicMock()
        update.effective_user.id = 102
        update.effective_user.first_name = "Cleaner A"
        update.effective_chat.type = "private"
        update.effective_chat.id = 102
        update.message.photo = [MagicMock(file_id="proof_dm_only_01")]
        update.message.caption = None
        update.message.reply_text = AsyncMock()

        context = MagicMock()
        context.bot.send_photo = AsyncMock()
        context.bot.send_message = AsyncMock()
        context.bot.get_me = AsyncMock(return_value=MagicMock(username="DormTestBot"))

        with (
            patch("config.get_current_date", return_value=date(2026, 11, 24)),
            patch("config.get_current_time", return_value=datetime(2026, 11, 24, 12, 0, tzinfo=config.TIMEZONE)),
        ):
            await photo_message_handler(update, context)

        # Photo + Approve/Reject buttons sent ONLY to approver_id, NEVER to dorm_id
        photo_chats = [c.kwargs.get("chat_id") for c in context.bot.send_photo.call_args_list]
        self.assertEqual(photo_chats, [approver_id])
        approver_markup = context.bot.send_photo.call_args.kwargs.get("reply_markup")
        self.assertIsNotNone(approver_markup)
        # Group receives text notice with NO reply_markup buttons
        group_msg_calls = [c for c in context.bot.send_message.call_args_list if c.kwargs.get("chat_id") == dorm_id]
        self.assertEqual(len(group_msg_calls), 1)
        self.assertIsNone(group_msg_calls[0].kwargs.get("reply_markup"))

        # Case B: Approver DM fails (blocked/not started) -> STILL no Approve/Reject buttons or photo sent to group
        dorm_id_2 = -1005555992
        await db.create_or_update_dorm(dorm_id=dorm_id_2, admin_id=205, dorm_name="NoFallback Buttons Dorm", start_date="2026-11-23")
        for uid, name in ((202, "Cleaner 1"), (203, "Cleaner 2"), (204, "Approver 2"), (205, "Admin 2")):
            await db.add_dorm_member(dorm_id_2, uid, name)
        await db.set_dorm_pairs(dorm_id_2, [(202, 203), (204, 205)])
        await db.get_or_create_week("2026-11-23", 1, 202, 203, [204], dorm_id=dorm_id_2)

        update2 = MagicMock()
        update2.effective_user.id = 202
        update2.effective_user.first_name = "Cleaner 1"
        update2.effective_chat.type = "group"
        update2.effective_chat.id = dorm_id_2
        update2.message.photo = [MagicMock(file_id="proof_group_02")]
        update2.message.caption = "cleaned"
        update2.message.reply_text = AsyncMock()

        context2 = MagicMock()
        context2.bot.send_photo = AsyncMock(side_effect=TelegramError("Forbidden: bot can't initiate conversation"))
        context2.bot.send_message = AsyncMock()
        context2.bot.get_me = AsyncMock(return_value=MagicMock(username="DormTestBot"))

        with (
            patch("config.get_current_date", return_value=date(2026, 11, 24)),
            patch("config.get_current_time", return_value=datetime(2026, 11, 24, 12, 0, tzinfo=config.TIMEZONE)),
        ):
            await photo_message_handler(update2, context2)

        # Group reply must NOT attach any Approve/Reject keyboard
        self.assertTrue(update2.message.reply_text.called)
        self.assertIsNone(update2.message.reply_text.call_args.kwargs.get("reply_markup"))
        self.assertEqual([c.kwargs.get("chat_id") for c in context2.bot.send_photo.call_args_list], [204])

    async def test_only_assigned_approver_can_approve_or_reject(self):
        """Cleaners, other roommates, and non-approver Admins are all blocked from approving or rejecting."""
        from handlers import approval

        await db.init_db()
        dorm_id = -1005555993
        admin_id = 305
        approver_id = 304
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=admin_id, dorm_name="Strict Approver Dorm", start_date="2026-11-23")
        for uid, name in ((302, "Cleaner X"), (303, "Cleaner Y"), (approver_id, "Approver Z"), (admin_id, "Dorm Admin")):
            await db.add_dorm_member(dorm_id, uid, name, is_admin=1 if uid == admin_id else 0)
        await db.set_dorm_pairs(dorm_id, [(302, 303), (approver_id, admin_id)])
        await db.get_or_create_week("2026-11-23", 1, 302, 303, [approver_id], dorm_id=dorm_id)
        await db.submit_photo("2026-11-23", "strict_proof_1", 302, dorm_id=dorm_id)

        for unauthorized_id in (302, 303, admin_id):
            q_up = MagicMock()
            q_up.callback_query.data = f"approve_{dorm_id}_2026-11-23"
            q_up.callback_query.from_user.id = unauthorized_id
            q_up.callback_query.answer = AsyncMock()
            await approval.approve_photo_callback(q_up, MagicMock())
            self.assertIn("Only the assigned approver", q_up.callback_query.answer.call_args[0][0])

            cmd_up = MagicMock()
            cmd_up.effective_user.id = unauthorized_id
            cmd_up.effective_user.first_name = "Member"
            cmd_up.effective_chat.type = "group"
            cmd_up.effective_chat.id = dorm_id
            cmd_up.effective_message.reply_text = AsyncMock()
            ctx = MagicMock()
            ctx.args = []
            with patch("config.get_current_date", return_value=date(2026, 11, 24)):
                await approval.approve_command(cmd_up, ctx)
            self.assertIn("Only the assigned approver", cmd_up.effective_message.reply_text.call_args[0][0])

        # Week must still be pending and unapproved
        week_after = await db.get_week("2026-11-23", dorm_id=dorm_id)
        self.assertEqual(week_after["final_status"], "pending")
        self.assertEqual(week_after["photo_status"], "submitted")

        # Assigned approver succeeds
        ok_up = MagicMock()
        ok_up.callback_query.data = f"approve_{dorm_id}_2026-11-23"
        ok_up.callback_query.from_user.id = approver_id
        ok_up.callback_query.message.photo = None
        ok_up.callback_query.message.text = "Review"
        ok_up.callback_query.answer = AsyncMock()
        ok_up.callback_query.edit_message_text = AsyncMock()
        await approval.approve_photo_callback(ok_up, MagicMock())
        self.assertTrue(ok_up.callback_query.edit_message_text.called)

    def test_pg_query_translation_compatibility(self):
        """Verify SQLite SQL translates cleanly to PostgreSQL syntax without breaking string literals."""
        q = "SELECT * FROM dorm_members WHERE dorm_id = ? AND name != 'why?' AND tag LIKE '%ok%'"
        translated = db._sqlite_to_pg_query(q, escape_percent=True)
        self.assertEqual(
            translated,
            "SELECT * FROM dorm_members WHERE dorm_id = %s AND name != 'why?' AND tag LIKE '%%ok%%'"
        )
        ddl = "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, dorm_id BIGINT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
        pg_ddl = db._sqlite_to_pg_query(ddl)
        self.assertIn("SERIAL PRIMARY KEY", pg_ddl)
        self.assertIn("TIMESTAMPTZ", pg_ddl)

    async def test_active_week_auto_assigns_approver_and_document_or_resend_reaches_approver(self):
        """Active /status initializes approver, and document images or submitter resends reach the approver DM."""
        from handlers import admin, commands
        from handlers.cleaning import photo_message_handler

        await db.init_db()
        dorm_id = -1005555994
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=401,
            dorm_name="Auto Approver Dorm",
            start_date="2026-11-23"
        )
        for uid, name in ((401, "AdminOne"), (402, "CleanerOne"), (403, "CleanerTwo"), (404, "Yonatan"), (405, "OtherRoomie")):
            await db.add_dorm_member(dorm_id, uid, name, is_admin=1 if uid == 401 else 0)
        await db.set_dorm_pairs(dorm_id, [(402, 403), (404, 405)])

        # 1. Status auto-initializes active week approver (never shows "Not yet assigned")
        with (
            patch("config.get_current_date", return_value=date(2026, 11, 24)),
            patch("config.get_current_time", return_value=datetime(2026, 11, 24, 12, 0, tzinfo=config.TIMEZONE)),
        ):
            status_text, _ = await commands.get_status_content(user_id=402, dorm_id=dorm_id)
            self.assertNotIn("Not yet assigned", status_text)

            # 2. Admin reassigns approver to Yonatan via /setapprover
            sa_update = MagicMock()
            sa_update.effective_user.id = 401
            sa_update.effective_chat.id = dorm_id
            sa_update.effective_chat.type = "group"
            sa_update.effective_message.reply_text = AsyncMock()
            sa_ctx = MagicMock()
            sa_ctx.args = ["Yonatan"]
            await admin.set_approver_command(sa_update, sa_ctx)
            self.assertIn("Yonatan", sa_update.effective_message.reply_text.call_args[0][0])

            # 3. Cleaner sends image as Document (uncompressed file) -> delivered to Yonatan via send_document
            doc_update = MagicMock()
            doc_update.effective_user.id = 402
            doc_update.effective_user.first_name = "CleanerOne"
            doc_update.effective_chat.type = "private"
            doc_update.effective_chat.id = 402
            doc_update.message.photo = []
            doc_update.message.document = MagicMock(file_id="doc_proof_01", mime_type="image/jpeg")
            doc_update.message.caption = None
            doc_update.message.reply_text = AsyncMock()

            bot_ctx = MagicMock()
            bot_ctx.bot.send_photo = AsyncMock()
            bot_ctx.bot.send_document = AsyncMock()
            bot_ctx.bot.send_message = AsyncMock()
            bot_ctx.bot.get_me = AsyncMock(return_value=MagicMock(username="DormTestBot"))
            await photo_message_handler(doc_update, bot_ctx)

            bot_ctx.bot.send_document.assert_awaited_once()
            self.assertEqual(bot_ctx.bot.send_document.call_args.kwargs.get("chat_id"), 404)

            # 4. Same cleaner resends updated compressed photo while pending -> reaches Yonatan via send_photo
            resend_update = MagicMock()
            resend_update.effective_user.id = 402
            resend_update.effective_user.first_name = "CleanerOne"
            resend_update.effective_chat.type = "private"
            resend_update.effective_chat.id = 402
            resend_update.message.photo = [MagicMock(file_id="photo_proof_02")]
            resend_update.message.document = None
            resend_update.message.caption = None
            resend_update.message.reply_text = AsyncMock()
            await photo_message_handler(resend_update, bot_ctx)

            bot_ctx.bot.send_photo.assert_awaited_once()
            self.assertEqual(bot_ctx.bot.send_photo.call_args.kwargs.get("chat_id"), 404)
            updated_week = await db.get_week("2026-11-23", dorm_id=dorm_id)
            self.assertEqual(updated_week["photo_file_id"], "photo_proof_02")

            # 5. Reassigning approver while photo is pending immediately forwards proof to new approver
            bot_ctx.args = ["OtherRoomie"]
            await admin.set_approver_command(sa_update, bot_ctx)
            self.assertEqual(bot_ctx.bot.send_photo.call_args.kwargs.get("chat_id"), 405)

    async def test_multi_dorm_user_dm_prioritizes_active_cleaner_dorm(self):
        """A user belonging to two dorms resolves to the dorm where they are currently on cleaning duty."""
        from handlers import commands, cleaning

        await db.init_db()
        dorm_idle = -1005555995
        dorm_duty = -1005555996
        uid = 777001

        await db.create_or_update_dorm(dorm_id=dorm_idle, admin_id=777002, dorm_name="Idle Dorm", start_date="2026-12-07")
        for m_id, m_name in ((uid, "UserX"), (777002, "IdleOther")):
            await db.add_dorm_member(dorm_idle, m_id, m_name)
        await db.set_dorm_pairs(dorm_idle, [(uid, 777002)])

        await db.create_or_update_dorm(dorm_id=dorm_duty, admin_id=777003, dorm_name="Active Duty Dorm", start_date="2026-11-23")
        for m_id, m_name in ((777003, "DutyPartner"), (777004, "DutyApprover")):
            await db.add_dorm_member(dorm_duty, m_id, m_name)
        with db._get_connection() as conn:
            conn.execute("INSERT INTO dorm_members (dorm_id, user_id, name, chat_id) VALUES (?, ?, ?, ?);", (dorm_duty, uid, "UserX", uid))
            conn.commit()
        await db.set_dorm_pairs(dorm_duty, [(uid, 777003), (777004, 777004)])

        with (
            patch("config.get_current_date", return_value=date(2026, 11, 24)),
            patch("config.get_current_time", return_value=datetime(2026, 11, 24, 12, 0, tzinfo=config.TIMEZONE)),
        ):
            resolved_cmd = await commands._resolve_user_dorm(uid)
            self.assertIsNotNone(resolved_cmd)
            self.assertEqual(resolved_cmd["dorm_id"], dorm_duty)

            resolved_clean = await cleaning._resolve_user_active_dorm(uid)
            self.assertIsNotNone(resolved_clean)
            self.assertEqual(resolved_clean[0]["dorm_id"], dorm_duty)

    async def test_multi_dorm_user_dm_fails_closed_when_dorm_is_ambiguous(self):
        """A multi-dorm user without a unique active assignment is not sent to an arbitrary dorm."""
        from handlers import commands

        await db.init_db()
        dorm_a = -1005555997
        dorm_b = -1005555998
        uid = 777005

        for dorm_id, admin_id, name in (
            (dorm_a, 777006, "Future Dorm A"),
            (dorm_b, 777007, "Future Dorm B"),
        ):
            await db.create_or_update_dorm(
                dorm_id=dorm_id,
                admin_id=admin_id,
                dorm_name=name,
                start_date="2026-12-07",
            )
            await db.add_dorm_member(dorm_id, admin_id, f"Admin{admin_id}")
            await db.set_dorm_pairs(dorm_id, [(uid, admin_id)])

        await db.add_dorm_member(dorm_a, uid, "UserY")
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO dorm_members (dorm_id, user_id, name, chat_id) VALUES (?, ?, ?, ?)",
                (dorm_b, uid, "UserY", uid),
            )
            conn.commit()

        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            resolved = await commands._resolve_user_dorm(uid)

        self.assertIsNone(resolved)

    async def test_swap_and_name_sync_across_bot_scheduler_ai_and_web(self):
        """Swaps and /name updates persist in DB, survive restarts, and sync across commands, AI, scheduler, and web."""
        import web
        import scheduler
        from handlers import commands
        from services import ai_service

        await db.init_db()
        await db.seed_default_dorm()
        dorm_id = config.DEFAULT_GROUP_ID
        dorm = await db.get_dorm(dorm_id)

        # 1. Updating name for a default member does not raise FrozenInstanceError and persists across seed_default_dorm()
        member_uid = config.MEMBERS[0].user_id
        orig_name = config.MEMBERS[0].name
        name_update = MagicMock()
        name_update.effective_user.id = member_uid
        name_update.effective_chat.id = member_uid
        name_update.effective_chat.type = "private"
        name_update.effective_message.reply_text = AsyncMock()
        name_ctx = MagicMock()
        name_ctx.args = ["Bilisuma", "Custom"]
        name_ctx.user_data = {}
        await commands.set_name_command(name_update, name_ctx)
        await db.seed_default_dorm()
        refreshed = await db.get_dorm_member(dorm_id, member_uid)
        self.assertEqual(refreshed["name"], "Bilisuma Custom")

        # Restore original display name cleanly via DB
        await db.update_member_name(member_uid, orig_name, dorm_id=dorm_id)

        # 2. Swap duty on an active week and verify Status, Schedule, Roles, AI, Web, and Reminders all use swapped cleaner
        pairs = await db.get_dorm_pairs(dorm_id)
        members = await db.get_dorm_members(dorm_id)
        m_map = {m["user_id"]: m["name"] for m in members}
        swap_target_id = pairs[2]["cleaner1_id"]
        swap_target_name = m_map[swap_target_id]
        eligible_approver = pairs[3]["cleaner1_id"]

        with (
            patch("config.get_current_date", return_value=date(2026, 11, 24)),
            patch("config.get_current_time", return_value=datetime(2026, 11, 24, 15, 0, tzinfo=config.TIMEZONE)),
        ):
            w_info = scheduler.get_dorm_week_info(dorm, pairs, m_map)
            await db.get_or_create_week(
                w_info.week_start, w_info.week_number, w_info.cleaner1_id, w_info.cleaner2_id,
                [eligible_approver], dorm_id=dorm_id
            )
            swap_id = await db.create_swap_request(dorm_id, w_info.week_start, w_info.cleaner1_id, swap_target_id)
            ok, _ = await db.execute_swap(swap_id)
            self.assertTrue(ok)

            is_cl_new, role_new, _ = await commands.get_user_week_role(swap_target_id, dorm_id=dorm_id)
            is_cl_old, role_old, _ = await commands.get_user_week_role(w_info.cleaner1_id, dorm_id=dorm_id)
            self.assertTrue(is_cl_new)
            self.assertEqual(role_new, "CLEANER")
            self.assertFalse(is_cl_old)
            self.assertEqual(role_old, "OFF_DUTY")

            status_txt, _ = await commands.get_status_content(user_id=swap_target_id, dorm_id=dorm_id)
            self.assertIn(swap_target_name, status_txt)
            sched_txt, _ = await commands.get_schedule_content(dorm_id=dorm_id, user_id=swap_target_id)
            self.assertIn(swap_target_name, sched_txt)

            ai_ctx = await ai_service.build_dorm_context(dorm_id, user_id=swap_target_id)
            self.assertIn(swap_target_name, ai_ctx)
            self.assertIn("Role: CLEANER ON DUTY", ai_ctx)

            detail = await web.get_dorm_detail(dorm["dorm_code"])
            self.assertIn(swap_target_name, detail["current_week"]["cleaners"])
            self.assertIn(swap_target_name, detail["schedule"][0]["cleaners"])

            # Verify reminder sends DM to swapped-in cleaner rather than swapped-out cleaner
            await db.mark_announced(w_info.week_start, dorm_id=dorm_id)
            rem_ctx = MagicMock()
            rem_ctx.bot.send_photo = AsyncMock()
            rem_ctx.bot.send_message = AsyncMock()
            rem_ctx.bot.get_me = AsyncMock(return_value=MagicMock(username="DormTestBot"))
            with (
                patch("config.get_current_date", return_value=date(2026, 11, 25)),
                patch("config.get_current_time", return_value=datetime(2026, 11, 25, 10, 0, tzinfo=config.TIMEZONE)),
            ):
                sent = await scheduler.send_dorm_cleaner_reminder(
                    rem_ctx,
                    dorm_id,
                    now_date=date(2026, 11, 25),
                    now_time=datetime(2026, 11, 25, 10, 0, tzinfo=config.TIMEZONE),
                )
            self.assertTrue(sent)
            dm_chats = [c.kwargs.get("chat_id") for c in rem_ctx.bot.send_photo.call_args_list]
            self.assertIn(swap_target_id, dm_chats)
            self.assertNotIn(w_info.cleaner1_id, dm_chats)

    async def test_help_markdown_and_announcement_channel_button(self):
        """Verify /help avoids broken Markdown entities and channel button is visible."""
        await db.init_db()
        await db.seed_default_dorm()
        from handlers import commands

        # 1. Help text uses safe backticks for underscored command and shows channel button
        help_text, help_kb = commands.get_help_content()
        self.assertIn("`/ai_status`", help_text)
        # Ensure no bare /ai_status outside backticks (which breaks ParseMode.MARKDOWN)
        self.assertNotIn("• /ai_status", help_text)
        help_buttons = [btn for row in help_kb.inline_keyboard for btn in row]
        self.assertTrue(any(
            btn.text == "📢 Join Announcement Channel" and btn.url == "https://t.me/tinat_et"
            for btn in help_buttons
        ))

        # 2. Main menu & status keyboards surface the Join Announcement Channel button
        menu_kb = commands.get_main_menu_inline_keyboard(is_cleaner=False, dorm_code="DORM-TEST-1234")
        menu_buttons = [btn for row in menu_kb.inline_keyboard for btn in row]
        self.assertTrue(any(
            btn.text == "📢 Join Announcement Channel" and btn.url == "https://t.me/tinat_et"
            for btn in menu_buttons
        ))
        self.assertEqual(menu_kb.inline_keyboard[-1][0].text, "🌐 Open Dashboard")

        _, status_kb = await commands.get_status_content(7220854785)
        status_buttons = [btn for row in status_kb.inline_keyboard for btn in row]
        self.assertTrue(any(
            btn.text == "📢 Join Announcement Channel" and btn.url == "https://t.me/tinat_et"
            for btn in status_buttons
        ))

        # 3. /help works in group chats and menu_help callback edits cleanly
        group_update = MagicMock()
        group_update.effective_user.id = 999999123
        group_update.effective_chat.type = "supergroup"
        group_update.effective_message.reply_text = AsyncMock()
        await commands.help_command(group_update, MagicMock())
        group_update.effective_message.reply_text.assert_awaited_once()
        self.assertIn("`/ai_status`", group_update.effective_message.reply_text.call_args.args[0])

        cb_update = MagicMock()
        cb_update.callback_query.data = "menu_help"
        cb_update.callback_query.from_user.id = 7220854785
        cb_update.callback_query.answer = AsyncMock()
        cb_update.callback_query.edit_message_text = AsyncMock()
        await commands.menu_callback_handler(cb_update, MagicMock())
        cb_update.callback_query.answer.assert_awaited_once()
        cb_update.callback_query.edit_message_text.assert_awaited_once()

    async def test_occasional_ai_setup_nudge_to_admin(self):
        """Dorms without AI nudge their admin in DM occasionally (14-24d cooldown, daytime, capped)."""
        await db.init_db()
        import scheduler

        no_ai_dorm = -1007771111
        with_ai_dorm = -1007772222
        admin_no_ai = 900111222
        admin_with_ai = 900333444

        await db.create_or_update_dorm(dorm_id=no_ai_dorm, admin_id=admin_no_ai, dorm_name="Dorm No AI", status="active")
        await db.add_dorm_member(no_ai_dorm, admin_no_ai, "Abebe", chat_id=admin_no_ai, is_admin=1)
        await db.create_or_update_dorm(dorm_id=with_ai_dorm, admin_id=admin_with_ai, dorm_name="Dorm With AI", status="active")
        await db.add_dorm_member(with_ai_dorm, admin_with_ai, "Kebede", chat_id=admin_with_ai, is_admin=1)
        await db.set_dorm_ai_key(with_ai_dorm, "gsk_test_key_1234567890")

        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock()
        ctx.bot.send_photo = AsyncMock()

        day1 = datetime(2026, 12, 18, 12, 0, tzinfo=config.TIMEZONE)
        # 1. First pass only schedules an initial 2-5 day delay (no immediate spam)
        sent = await scheduler.maybe_send_dorm_ai_setup_nudges(ctx, now=day1)
        self.assertEqual(sent, 0)
        ctx.bot.send_message.assert_not_called()

        next_iso = await db.get_setting(f"ai_setup_nudge_next_{no_ai_dorm}")
        self.assertIsNotNone(next_iso)
        self.assertIsNone(await db.get_setting(f"ai_setup_nudge_next_{with_ai_dorm}"))

        # 2. Nighttime check after next_dt does not send
        due_dt = datetime.fromisoformat(next_iso)
        night_after_due = (due_dt + timedelta(days=1)).replace(hour=2, minute=0)
        sent = await scheduler.maybe_send_dorm_ai_setup_nudges(ctx, now=night_after_due)
        self.assertEqual(sent, 0)
        ctx.bot.send_message.assert_not_called()

        # 3. Daytime after next_dt sends 1 private DM to no-AI dorm admin only
        daytime_due = (due_dt + timedelta(days=1)).replace(hour=14, minute=30)
        sent = await scheduler.maybe_send_dorm_ai_setup_nudges(ctx, now=daytime_due)
        self.assertEqual(sent, 1)
        ctx.bot.send_message.assert_awaited_once()
        sent_kwargs = ctx.bot.send_message.call_args.kwargs
        self.assertEqual(sent_kwargs["chat_id"], admin_no_ai)
        self.assertIn("/set_ai_key", sent_kwargs["text"])

        # 4. Next day is skipped because cooldown is 14-24 days
        next_day = daytime_due + timedelta(days=1)
        sent = await scheduler.maybe_send_dorm_ai_setup_nudges(ctx, now=next_day)
        self.assertEqual(sent, 0)
        self.assertEqual(ctx.bot.send_message.await_count, 1)

        # 5. Once cap (AI_NUDGE_MAX_SENDS) is reached, no further nudges are sent
        await db.set_setting(f"ai_setup_nudge_count_{no_ai_dorm}", str(scheduler.AI_NUDGE_MAX_SENDS))
        far_future = daytime_due + timedelta(days=40)
        sent = await scheduler.maybe_send_dorm_ai_setup_nudges(ctx, now=far_future)
        self.assertEqual(sent, 0)
        self.assertEqual(ctx.bot.send_message.await_count, 1)

        # 6. Once the dorm sets an AI key (even before cap is hit), nudges stop immediately
        await db.set_setting(f"ai_setup_nudge_count_{no_ai_dorm}", "1")
        await db.set_setting(f"ai_setup_nudge_next_{no_ai_dorm}", (daytime_due + timedelta(days=1)).isoformat())
        await db.set_dorm_ai_key(no_ai_dorm, "gsk_now_configured_123456")
        sent = await scheduler.maybe_send_dorm_ai_setup_nudges(ctx, now=daytime_due + timedelta(days=2))
        self.assertEqual(sent, 0)
        self.assertEqual(ctx.bot.send_message.await_count, 1)

    async def test_bot_understands_configured_ai_provider_and_model(self):
        """Verify provider/model detection, optional model override, context injection, and /ai_status."""
        await db.init_db()
        from handlers import admin, ai_chat
        from services import ai_service

        # 1. Key prefix resolution across providers
        self.assertEqual(ai_service.resolve_provider_from_key("AIzaSyTest12345"), "gemini")
        self.assertEqual(ai_service.resolve_provider_from_key("gsk_test12345"), "groq")
        self.assertEqual(ai_service.resolve_provider_from_key("sk-or-v1-test12345"), "openrouter")
        self.assertEqual(ai_service.resolve_provider_from_key("sk-ant-api03-test12345"), "anthropic")
        self.assertEqual(ai_service.resolve_provider_from_key("sk-proj-test12345"), "openai")

        dorm_id = -1007788990
        admin_id = 778899001
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=admin_id, dorm_name="AI Model Dorm", status="active")
        await db.add_dorm_member(dorm_id, admin_id, "AdminUser", chat_id=admin_id, is_admin=1)

        # 2. /set_ai_key with explicit optional model sets provider + preferred model
        upd = MagicMock()
        upd.effective_user.id = admin_id
        upd.effective_chat.id = dorm_id
        upd.effective_chat.type = "supergroup"
        upd.effective_chat.send_message = AsyncMock()
        upd.effective_message.delete = AsyncMock()
        ctx = MagicMock()
        ctx.args = ["gsk_test_model_123456", "llama-3.3-70b-versatile"]

        with patch(
            "services.ai_service.validate_ai_key",
            new_callable=AsyncMock,
            return_value={
                "valid": True,
                "provider": "groq",
                "provider_label": "Groq Cloud",
                "model": "llama-3.3-70b-versatile",
                "status": "ok",
                "message": "Verified and active.",
            },
        ):
            await admin.set_ai_key_command(upd, ctx)
        sent_msg = upd.effective_chat.send_message.call_args.args[0]
        self.assertIn("Groq Cloud", sent_msg)
        self.assertIn("llama-3.3-70b-versatile", sent_msg)

        # 3. Context + /ai_status + fallback reply reflect configured provider & model
        dorm_ctx = await ai_service.build_dorm_context(dorm_id, user_id=admin_id)
        self.assertIn("AI Engine Configured: Groq Cloud | Model: llama-3.3-70b-versatile", dorm_ctx)

        fb = ai_service.fallback_inspector_reply("which AI model are you using?", dorm_ctx)
        self.assertIn("Groq Cloud", fb)
        self.assertIn("llama-3.3-70b-versatile", fb)

        status_upd = MagicMock()
        status_upd.effective_user.id = admin_id
        status_upd.effective_chat.id = dorm_id
        status_upd.effective_chat.type = "supergroup"
        status_upd.effective_message.reply_text = AsyncMock()
        await ai_chat.ai_status_command(status_upd, MagicMock())
        status_msg = status_upd.effective_message.reply_text.call_args.args[0]
        self.assertIn("Active Model:", status_msg)
        self.assertIn("llama-3.3-70b-versatile", status_msg)

    async def test_instant_ai_key_validation_rejects_invalid_and_accepts_valid(self):
        """Invalid API key (HTTP 401) is rejected immediately without overwriting dorm AI key."""
        await db.init_db()
        from handlers import admin
        from services import ai_service

        dorm_id = -1008899001
        admin_id = 889900112
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=admin_id, dorm_name="Validation Dorm", status="active")
        await db.add_dorm_member(dorm_id, admin_id, "AdminVal", chat_id=admin_id, is_admin=1)
        await db.set_dorm_ai_key(dorm_id, "AIzaSyExistingGoodKey99")

        bad_resp = MagicMock()
        bad_resp.status_code = 401
        bad_resp.text = '{"error":{"message":"Invalid API Key"}}'
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.post = AsyncMock(return_value=bad_resp)

        upd = MagicMock()
        upd.effective_user.id = admin_id
        upd.effective_chat.id = dorm_id
        upd.effective_chat.type = "supergroup"
        upd.effective_chat.send_message = AsyncMock()
        upd.effective_message.delete = AsyncMock()
        ctx = MagicMock()
        ctx.args = ["gsk_invalid_bad_key_12345"]

        with patch("services.ai_service.httpx.AsyncClient", return_value=mock_client):
            await admin.set_ai_key_command(upd, ctx)

        # Existing valid key must remain untouched when new key fails verification
        self.assertEqual(await db.get_dorm_ai_key(dorm_id), "AIzaSyExistingGoodKey99")
        err_msg = upd.effective_chat.send_message.call_args.args[0]
        self.assertIn("Could Not Activate Groq Cloud API Key", err_msg)

        # Live validation succeeds -> saves key and verified model
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.text = '{"choices":[{"message":{"content":"OK"}}]}'
        mock_client.post = AsyncMock(return_value=ok_resp)
        ctx.args = ["gsk_valid_new_key_67890", "llama-3.3-70b-versatile"]

        with patch("services.ai_service.httpx.AsyncClient", return_value=mock_client):
            await admin.set_ai_key_command(upd, ctx)

        self.assertEqual(await db.get_dorm_ai_key(dorm_id), "gsk_valid_new_key_67890")
        ok_msg = upd.effective_chat.send_message.call_args.args[0]
        self.assertIn("Activated", ok_msg)
        self.assertIn("llama-3.3-70b-versatile", ok_msg)

    async def test_friday_last_chance_reminder(self):
        """Send one-time Friday last-chance DM ~3h before deadline only when photo not submitted."""
        await db.init_db()
        import scheduler

        dorm_id = -1009911223
        c1, c2, a1, a2 = 9101, 9102, 9103, 9104
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=c1,
            dorm_name="Friday Dorm",
            start_date="2026-12-14",
            status="active",
        )
        for uid, name in [(c1, "CleanOne"), (c2, "CleanTwo"), (a1, "AppOne"), (a2, "OtherOne")]:
            await db.add_dorm_member(dorm_id, uid, name, chat_id=uid, is_admin=1 if uid == c1 else 0)
        await db.set_dorm_pairs(dorm_id, [(c1, c2), (a1, a2)])

        dorm = await db.get_dorm(dorm_id)
        pairs = await db.get_dorm_pairs(dorm_id)
        members = await db.get_dorm_members(dorm_id)
        members_by_id = {m["user_id"]: m["name"] for m in members}
        w_info = scheduler.get_dorm_week_info(dorm, pairs, members_by_id, date(2026, 12, 18))
        await db.ensure_active_week(dorm, pairs, members, w_info)

        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock()
        ctx.bot.send_photo = AsyncMock()

        friday = date(2026, 12, 18)
        # 1. Too early (15:00 < 17:00) -> does not fire
        early = datetime(2026, 12, 18, 15, 0, tzinfo=config.TIMEZONE)
        self.assertFalse(await scheduler.send_dorm_friday_last_chance_reminder(ctx, dorm_id, friday, early))
        ctx.bot.send_message.assert_not_called()

        # 2. At 17:15 (< 20:00 deadline, >= 17:00 window) -> sends DM once to both cleaners
        at_515 = datetime(2026, 12, 18, 17, 15, tzinfo=config.TIMEZONE)
        self.assertTrue(await scheduler.send_dorm_friday_last_chance_reminder(ctx, dorm_id, friday, at_515))
        dm_targets = sorted(c.kwargs["chat_id"] for c in ctx.bot.send_message.call_args_list)
        self.assertEqual(dm_targets, [c1, c2])
        self.assertIn("Last-Chance", ctx.bot.send_message.call_args_list[0].kwargs["text"])

        # 3. Subsequent ticks on same Friday do not resend
        at_1830 = datetime(2026, 12, 18, 18, 30, tzinfo=config.TIMEZONE)
        self.assertFalse(await scheduler.send_dorm_friday_last_chance_reminder(ctx, dorm_id, friday, at_1830))
        self.assertEqual(ctx.bot.send_message.await_count, 2)

    async def test_group_random_photo_ignored_even_from_cleaner(self):
        """Random screenshots/memes sent in a dorm group chat must never trigger submission or completion."""
        from handlers.cleaning import photo_message_handler

        await db.init_db()
        dorm_id = -1007778889
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=701, dorm_name="Group Filter Dorm", start_date="2026-12-28")
        for uid, name in ((701, "Hassan"), (702, "Mintesnot"), (703, "Dawit"), (704, "Nahom")):
            await db.add_dorm_member(dorm_id, uid, name, is_admin=1 if uid == 702 else 0)
        await db.set_dorm_pairs(dorm_id, [(701, 702), (703, 704)])
        await db.get_or_create_week("2026-12-28", 1, 701, 702, [703], dorm_id=dorm_id)

        context = MagicMock()
        context.bot.send_photo = AsyncMock()
        context.bot.send_message = AsyncMock()

        for caption in (None, "", "addis.agentinterface.dev car game", "nice room pic"):
            upd = MagicMock()
            upd.effective_user.id = 702  # Cleaner on duty this week!
            upd.effective_user.first_name = "Mintesnot"
            upd.effective_chat.type = "supergroup"
            upd.effective_chat.id = dorm_id
            upd.message.photo = [MagicMock(file_id="random_game_screenshot")]
            upd.message.document = None
            upd.message.caption = caption
            upd.message.reply_text = AsyncMock()

            with (
                patch("config.get_current_date", return_value=date(2026, 12, 30)),
                patch("config.get_current_time", return_value=datetime(2026, 12, 30, 9, 36, tzinfo=config.TIMEZONE)),
            ):
                await photo_message_handler(upd, context)

            upd.message.reply_text.assert_not_called()

        context.bot.send_photo.assert_not_called()
        wk = await db.get_week("2026-12-28", dorm_id=dorm_id)
        self.assertEqual(wk["photo_status"], "none")
        self.assertEqual(wk["final_status"], "pending")
        self.assertEqual(wk["done_reported"], 0)
        self.assertIsNone(wk["photo_file_id"])

    async def test_revert_erroneous_auto_approval_and_idempotency(self):
        """Reverting DORM-4WFA-TLDX Week 6 false auto-approval restores pending state & exact Tsidat balances once."""
        await db.init_db()
        dorm_id = -1002378440774
        await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=6163528558, dorm_name="Dorm Cleaning Schedule", start_date="2026-11-23")
        await db.add_dorm_member(dorm_id, 1359460823, "Hassan")
        await db.add_dorm_member(dorm_id, 6163528558, "Mintesnot", is_admin=1)
        await db.add_dorm_member(dorm_id, 1434634789, "Dawit")
        await db.add_tsidat_tokens(dorm_id, 1359460823, 34)
        await db.add_tsidat_tokens(dorm_id, 6163528558, 29)
        await db.get_or_create_week("2026-12-28", 6, 1359460823, 6163528558, [1434634789], dorm_id=dorm_id)

        with patch("config.get_current_time", return_value=datetime(2026, 12, 30, 9, 36, tzinfo=config.TIMEZONE)):
            await db.submit_photo("2026-12-28", "bad_car_pic", 6163528558, dorm_id=dorm_id)
        await db.approve_week_and_award_tokens(
            "2026-12-28",
            dorm_id=dorm_id,
            rating=3,
            review_text="Auto-approved at 3 stars after 24 hours without an approver decision.",
            award_approver_bonus=False,
        )
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 1359460823), 52)
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 6163528558), 47)

        reverted = await db.revert_erroneous_auto_approval(dorm_id, "2026-12-28")
        self.assertIsNotNone(reverted)
        self.assertEqual(reverted["tokens_reverted"], 18)
        self.assertEqual(reverted["approver_name"], "Dawit")
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 1359460823), 34)
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 6163528558), 29)

        wk = await db.get_week("2026-12-28", dorm_id=dorm_id)
        self.assertEqual(wk["final_status"], "pending")
        self.assertEqual(wk["photo_status"], "none")
        self.assertEqual(wk["done_reported"], 0)
        self.assertIsNone(wk["photo_file_id"])

        # Running a second time is strictly a no-op
        self.assertIsNone(await db.revert_erroneous_auto_approval(dorm_id, "2026-12-28"))
        self.assertEqual(await db.get_tsidat_balance(dorm_id, 1359460823), 34)

    async def test_resend_pending_photo_to_approver_and_media_fallbacks(self):
        """Pending proof shows Resend button, supports image-doc extensions, and handles BadRequest/Forbidden safely."""
        from telegram.error import BadRequest, Forbidden
        from handlers.cleaning import (
            _extract_image_submission,
            _send_review_media_to_approver,
            handle_cleaner_done,
            resend_approver_callback,
        )

        await db.init_db()
        dorm_id = -1007779990
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=801,
            dorm_name="Resend Test Dorm",
            start_date="2026-12-28",
            dorm_code="DORM-RSND-1234",
        )
        for uid, name in ((801, "Hassan"), (802, "Mintesnot"), (803, "Dawit"), (804, "Nahom")):
            await db.add_dorm_member(dorm_id, uid, name, chat_id=uid, is_admin=1 if uid == 801 else 0)
        await db.set_dorm_pairs(dorm_id, [(801, 802), (803, 804)])
        await db.get_or_create_week("2026-12-28", 1, 801, 802, [803], dorm_id=dorm_id)
        await db.submit_photo("2026-12-28", "pending_pic_001", 802, dorm_id=dorm_id)

        # 1. Extension-based image document extraction ignores PDFs and accepts HEIC/JPG
        heic_msg = MagicMock(photo=[], document=MagicMock(file_id="doc_heic_1", mime_type="application/octet-stream", file_name="room.HEIC"))
        pdf_msg = MagicMock(photo=[], document=MagicMock(file_id="doc_pdf_1", mime_type="application/pdf", file_name="notes.pdf"))
        self.assertEqual(_extract_image_submission(heic_msg), ("doc_heic_1", True))
        self.assertEqual(_extract_image_submission(pdf_msg), (None, False))

        # 2. Clicking /done while photo is pending shows Resend Photo to Dawit button
        done_upd = MagicMock()
        done_upd.effective_user.id = 802
        done_upd.effective_message.chat.type = "private"
        done_upd.effective_message.reply_text = AsyncMock()
        with (
            patch("config.get_current_date", return_value=date(2026, 12, 31)),
            patch("config.get_current_time", return_value=datetime(2026, 12, 31, 22, 30, tzinfo=config.TIMEZONE)),
        ):
            await handle_cleaner_done(done_upd, MagicMock(), 802, dorm_id=dorm_id, week_start="2026-12-28")
        kb = done_upd.effective_message.reply_text.call_args.kwargs.get("reply_markup")
        self.assertIsNotNone(kb)
        callbacks = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn(f"resend_approver_{dorm_id}_2026-12-28", callbacks)

        # 3. Tapping Resend delivers photo privately to Dawit (803), even if styled markup raises BadRequest
        fake_bot = MagicMock()
        fake_bot.send_photo = AsyncMock(side_effect=[BadRequest("Button_style_invalid"), MagicMock()])
        fake_bot.send_document = AsyncMock()

        q_upd = MagicMock()
        q_upd.callback_query.data = f"resend_approver_{dorm_id}_2026-12-28"
        q_upd.callback_query.from_user.id = 802
        q_upd.callback_query.message.photo = None
        q_upd.callback_query.answer = AsyncMock()
        q_upd.callback_query.edit_message_text = AsyncMock()
        ctx = MagicMock()
        ctx.bot = fake_bot
        await resend_approver_callback(q_upd, ctx)
        self.assertEqual(fake_bot.send_photo.await_count, 2)
        self.assertEqual(fake_bot.send_photo.call_args.kwargs["chat_id"], 803)
        self.assertIn("resent privately to **Dawit**", q_upd.callback_query.edit_message_text.call_args.kwargs["text"])

        # 4. If Dawit blocked the bot, Resend tells the cleaner clearly & attaches Dashboard link
        fake_bot.send_photo = AsyncMock(side_effect=Forbidden("Forbidden: bot was blocked by the user"))
        q_upd.callback_query.edit_message_text.reset_mock()
        await resend_approver_callback(q_upd, ctx)
        err_reply = q_upd.callback_query.edit_message_text.call_args.kwargs["text"]
        self.assertIn("Could not DM **Dawit**", err_reply)
        self.assertIn("blocked", err_reply.lower())

    async def test_document_photo_approval_and_start_deep_links(self):
        """Approving an image-document caption message uses edit_message_caption and DM /start delivers pending proof."""
        from handlers import approval, commands

        await db.init_db()
        dorm_id = -1007788001
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=1101,
            dorm_name="Doc Approval Dorm",
            start_date="2026-12-28",
            status="active",
        )
        for uid, name in ((1101, "Alice"), (1102, "Bob"), (1103, "Charlie"), (1104, "Dana")):
            await db.add_dorm_member(dorm_id, uid, name, chat_id=uid, is_admin=1 if uid == 1101 else 0)
        await db.set_dorm_pairs(dorm_id, [(1101, 1102), (1103, 1104)])
        await db.get_or_create_week("2026-12-28", 1, 1101, 1102, [1103], dorm_id=dorm_id)
        with patch("config.get_current_time", return_value=datetime(2026, 12, 29, 10, 0, tzinfo=config.TIMEZONE)):
            await db.submit_photo("2026-12-28", "doc_file_id_123", 1101, dorm_id=dorm_id)

        # 1. /start?start=submit triggers submission flow for on-duty cleaner Alice
        submit_upd = MagicMock()
        submit_upd.effective_user.id = 1101
        submit_upd.effective_user.first_name = "Alice"
        submit_upd.effective_user.username = "alice"
        submit_upd.effective_chat.id = 1101
        submit_upd.effective_chat.type = "private"
        submit_upd.effective_message.reply_text = AsyncMock()
        submit_ctx = MagicMock()
        submit_ctx.args = ["submit"]
        with patch("config.get_current_date", return_value=date(2026, 12, 29)):
            await commands.start_command(submit_upd, submit_ctx)
        submit_upd.effective_message.reply_text.assert_awaited()

        # 2. Normal DM /start as approver (Charlie 1103) re-delivers the pending photo review card
        approver_start_upd = MagicMock()
        approver_start_upd.effective_user.id = 1103
        approver_start_upd.effective_user.first_name = "Charlie"
        approver_start_upd.effective_user.username = "charlie"
        approver_start_upd.effective_chat.id = 1103
        approver_start_upd.effective_chat.type = "private"
        approver_start_upd.effective_message.reply_text = AsyncMock()
        approver_ctx = MagicMock()
        approver_ctx.args = []
        approver_ctx.user_data = {}
        approver_ctx.bot.send_photo = AsyncMock()
        with patch("config.get_current_date", return_value=date(2026, 12, 29)):
            await commands.start_command(approver_start_upd, approver_ctx)
        approver_ctx.bot.send_photo.assert_awaited_once()
        self.assertEqual(approver_ctx.bot.send_photo.call_args.kwargs["chat_id"], 1103)
        self.assertEqual(approver_ctx.bot.send_photo.call_args.kwargs["photo"], "doc_file_id_123")

        # 3. Approver taps Approve on an uncompressed document message -> edit_message_caption succeeds
        doc_query = MagicMock()
        doc_query.data = f"approve_{dorm_id}_2026-12-28"
        doc_query.from_user.id = 1103
        doc_query.message.photo = None
        doc_query.message.text = None
        doc_query.message.caption = "Photo proof"
        doc_query.message.document = MagicMock(file_id="doc_file_id_123")
        doc_query.answer = AsyncMock()
        doc_query.edit_message_caption = AsyncMock()
        doc_query.edit_message_text = AsyncMock(side_effect=AssertionError("Should edit caption, not text"))

        doc_upd = MagicMock()
        doc_upd.callback_query = doc_query
        await approval.approve_photo_callback(doc_upd, MagicMock())
        doc_query.edit_message_caption.assert_awaited_once()

        # 4. Approver rates 5 stars on that document message -> approves and awards tokens
        rate_query = MagicMock()
        rate_query.data = f"rate_5_{dorm_id}_2026-12-28"
        rate_query.from_user.id = 1103
        rate_query.message.photo = None
        rate_query.message.text = None
        rate_query.message.caption = "Rate 1-5"
        rate_query.message.document = MagicMock(file_id="doc_file_id_123")
        rate_query.answer = AsyncMock()
        rate_query.edit_message_caption = AsyncMock()
        rate_ctx = MagicMock()
        rate_ctx.bot.send_photo = AsyncMock()
        rate_ctx.bot.send_message = AsyncMock()

        rate_upd = MagicMock()
        rate_upd.callback_query = rate_query
        await approval.rate_photo_callback(rate_upd, rate_ctx)
        rate_query.edit_message_caption.assert_awaited_once()
        wk = await db.get_week("2026-12-28", dorm_id=dorm_id)
        self.assertEqual(wk["final_status"], "completed")
        self.assertEqual(wk["rating"], 5)

    async def test_multi_week_cleaning_interval_and_midstream_anchor(self):
        """2-week cadence spans two calendar weeks with final Friday deadline and mid-stream change preserves history."""
        from scheduler import get_dorm_week_info
        from handlers import admin, commands

        await db.init_db()
        dorm_id = -1007788002
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=1201,
            dorm_name="Biweekly Dorm",
            start_date="2026-11-23",
            status="active",
        )
        await db.update_dorm_settings(dorm_id, cycle_interval_weeks=2)
        for uid, name in ((1201, "Liam"), (1202, "Noah"), (1203, "Emma"), (1204, "Olivia")):
            await db.add_dorm_member(dorm_id, uid, name, chat_id=uid, is_admin=1 if uid == 1201 else 0)
        await db.set_dorm_pairs(dorm_id, [(1201, 1202), (1203, 1204)])
        dorm = await db.get_dorm(dorm_id)
        pairs = await db.get_dorm_pairs(dorm_id)
        members = await db.get_dorm_members(dorm_id)
        members_by_id = {m["user_id"]: m["name"] for m in members}

        # Cycle 1 covers Nov 23 (wk1) and Nov 30 (wk2) with Friday Dec 4 deadline
        w_a = get_dorm_week_info(dorm, pairs, members_by_id, target_date=date(2026, 11, 24))
        w_b = get_dorm_week_info(dorm, pairs, members_by_id, target_date=date(2026, 12, 2))
        w_next = get_dorm_week_info(dorm, pairs, members_by_id, target_date=date(2026, 12, 8))
        self.assertEqual(w_a.week_number, 1)
        self.assertEqual(w_b.week_number, 1)
        self.assertEqual(w_a.week_start, "2026-11-23")
        self.assertEqual(w_b.week_start, "2026-11-23")
        self.assertEqual(w_a.friday_date, date(2026, 12, 4))
        self.assertEqual(w_next.week_number, 2)
        self.assertEqual(w_next.week_start, "2026-12-07")
        self.assertEqual(w_next.friday_date, date(2026, 12, 18))

        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            sched_text, _ = await commands.get_schedule_content(dorm_id=dorm_id, user_id=1201)
        self.assertIn("every 2 weeks", sched_text)
        self.assertIn("Cycle 1 (Nov 23 – Dec 04)", sched_text)
        self.assertIn("Cycle 2 (Dec 07 – Dec 18)", sched_text)

        # Mid-stream switch to every 3 weeks while Cycle 1 exists in DB
        await db.get_or_create_week("2026-11-23", 1, 1201, 1202, [1203], dorm_id=dorm_id)
        with patch("config.get_current_date", return_value=date(2026, 11, 25)):
            ok, msg = await admin._apply_dorm_interval_change(dorm, 3)
        self.assertTrue(ok)
        self.assertIn("every 3 weeks", msg)

        updated_dorm = await db.get_dorm(dorm_id)
        # During Dec 2 (inside original Cycle 1), Cycle 1 remains untouched; Dec 7 starts Cycle 2 on 3-week cadence
        cur_still = get_dorm_week_info(updated_dorm, pairs, members_by_id, target_date=date(2026, 12, 2))
        c2 = get_dorm_week_info(updated_dorm, pairs, members_by_id, target_date=date(2026, 12, 8))
        c3 = get_dorm_week_info(updated_dorm, pairs, members_by_id, target_date=date(2026, 12, 29))
        self.assertEqual(cur_still.week_number, 1)
        self.assertEqual(c2.week_number, 2)
        self.assertEqual(c2.friday_date, date(2026, 12, 25))
        self.assertEqual(c3.week_number, 3)
        self.assertEqual(c3.week_start, "2026-12-28")

    async def test_solo_cleaner_singular_wording_and_safety(self):
        """1-cleaner dorms use singular wording ('I cleaned', 'Cleaner') and never treat cleaner2_id=0 as a user."""
        from scheduler import send_dorm_announcement
        from handlers import approval, commands

        await db.init_db()
        dorm_id = -1007788003
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=1301,
            dorm_name="Solo Dorm",
            start_date="2026-12-28",
            cleaners_per_week=1,
            status="active",
        )
        await db.add_dorm_member(dorm_id, 1301, "Andualem", chat_id=1301, is_admin=1)
        await db.add_dorm_member(dorm_id, 1302, "Robel", chat_id=1302)
        await db.set_dorm_pairs(dorm_id, [(1301, 0), (1302, 0)])

        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock()
        ctx.bot.send_photo = AsyncMock()
        with (
            patch("config.get_current_date", return_value=date(2026, 12, 28)),
            patch("config.get_current_time", return_value=datetime(2026, 12, 28, 8, 5, tzinfo=config.TIMEZONE)),
        ):
            ok, _ = await send_dorm_announcement(ctx, dorm_id)
        self.assertTrue(ok)

        grp_photo = next((c for c in ctx.bot.send_photo.call_args_list if c.kwargs.get("chat_id") == dorm_id), None)
        grp_msg = next((c for c in ctx.bot.send_message.call_args_list if c.kwargs.get("chat_id") == dorm_id), None)
        grp_call = grp_photo or grp_msg
        self.assertIsNotNone(grp_call, "Group announcement was not sent")
        grp_text = grp_call.kwargs.get("caption") if grp_photo else grp_call.kwargs.get("text", "")
        self.assertIn("Cleaner this week:", grp_text)
        self.assertNotIn("Cleaners", grp_text)
        dm_call = next((c for c in ctx.bot.send_message.call_args_list if c.kwargs.get("chat_id") == 1301), None)
        self.assertIsNotNone(dm_call, "Solo cleaner DM was not sent")
        kb_texts = [b.text for row in dm_call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("✅ I cleaned", kb_texts)
        self.assertNotIn("✅ We cleaned", kb_texts)

        with patch("config.get_current_date", return_value=date(2026, 12, 29)):
            status_text, _ = await commands.get_status_content(1301, dorm_id=dorm_id)
        self.assertIn("Cleaner: **Andualem**", status_text)
        self.assertNotIn("Cleaners:", status_text)
        self.assertNotIn("ID 0", status_text)

        # Confirming not cleaned must skip cleaner2_id == 0 cleanly
        not_clean_q = MagicMock()
        not_clean_q.data = f"fconfirm_notclean_{dorm_id}_2026-12-28"
        not_clean_q.from_user.id = 1302
        not_clean_q.message.photo = None
        not_clean_q.message.text = "Check"
        not_clean_q.answer = AsyncMock()
        not_clean_q.edit_message_text = AsyncMock()
        nq_upd = MagicMock()
        nq_upd.callback_query = not_clean_q
        nq_ctx = MagicMock()
        nq_ctx.bot.send_message = AsyncMock()
        nq_ctx.bot.send_photo = AsyncMock()
        await approval.confirm_not_cleaned_callback(nq_upd, nq_ctx)
        notified_ids = {c.kwargs.get("chat_id") for c in nq_ctx.bot.send_message.call_args_list}
        notified_ids |= {c.kwargs.get("chat_id") for c in nq_ctx.bot.send_photo.call_args_list}
        self.assertNotIn(0, notified_ids)
        self.assertIn(1301, notified_ids)

    async def test_post_launch_late_join_invite_and_rebalance(self):
        """Admin /invite or /addmember adds a roommate mid-rotation without altering existing weeks or fines."""
        from handlers import admin, commands

        await db.init_db()
        dorm_id = -1007788004
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=1401,
            dorm_name="Growing Dorm",
            start_date="2026-12-28",
            cleaners_per_week=2,
            status="setup",
        )
        await db.set_dorm_expected_members(dorm_id, 4)
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=1401,
            dorm_name="Growing Dorm",
            start_date="2026-12-28",
            cleaners_per_week=2,
            status="active",
        )
        for uid, name in ((1401, "Yonas"), (1402, "Miki"), (1403, "Bini"), (1404, "Sami")):
            await db.add_dorm_member(dorm_id, uid, name, chat_id=uid, is_admin=1 if uid == 1401 else 0)
        await db.set_dorm_pairs(dorm_id, [(1401, 1402), (1403, 1404)])
        await db.get_or_create_week("2026-12-28", 1, 1401, 1402, [1403], dorm_id=dorm_id)
        await db.create_fines_for_week("2026-12-28", 1401, "Yonas", 1402, "Miki", 50, dorm_id=dorm_id)

        # 1. Uninvited stranger cannot join while invite window is closed
        blocked_upd = MagicMock()
        blocked_upd.effective_user.id = 1405
        blocked_upd.effective_user.first_name = "Newbie"
        blocked_upd.effective_user.username = "newbie"
        blocked_upd.effective_chat.id = 1405
        blocked_upd.effective_chat.type = "private"
        blocked_upd.effective_message.reply_text = AsyncMock()
        ctx = MagicMock()
        ctx.args = [f"join_{abs(dorm_id)}"]
        ctx.user_data = {}
        await commands.start_command(blocked_upd, ctx)
        self.assertIn("closed", blocked_upd.effective_message.reply_text.call_args[0][0].lower())
        self.assertIsNone(await db.get_dorm_member(dorm_id, 1405))

        # 2. Admin opens /invite -> late join succeeds & balances/weeks stay intact while slot is created
        inv_upd = MagicMock()
        inv_upd.effective_user.id = 1401
        inv_upd.effective_chat.id = dorm_id
        inv_upd.effective_chat.type = "supergroup"
        inv_upd.effective_message.reply_to_message = None
        inv_upd.effective_message.reply_text = AsyncMock()
        inv_ctx = MagicMock()
        inv_ctx.bot.get_me = AsyncMock(return_value=MagicMock(username="DormTestBot"))
        await admin.invite_member_command(inv_upd, inv_ctx)
        self.assertTrue(await db.is_dorm_late_join_open(dorm_id))

        ctx.bot.send_message = AsyncMock()
        ctx.bot.send_photo = AsyncMock()
        blocked_upd.effective_message.reply_text.reset_mock()
        await commands.start_command(blocked_upd, ctx)
        self.assertIsNotNone(await db.get_dorm_member(dorm_id, 1405))
        pairs_5 = await db.get_dorm_pairs(dorm_id)
        flat_5 = [uid for p in pairs_5 for uid in (p["cleaner1_id"], p["cleaner2_id"], p["cleaner3_id"]) if uid]
        self.assertIn(1405, flat_5)

        # 3. Admin replies /addmember to 6th user -> pairs cleanly into 3 pairs while Week 1 & fines remain untouched
        add_upd = MagicMock()
        add_upd.effective_user.id = 1401
        add_upd.effective_chat.id = dorm_id
        add_upd.effective_chat.type = "supergroup"
        reply_target = MagicMock()
        reply_target.from_user.id = 1406
        reply_target.from_user.first_name = "Tola"
        reply_target.from_user.username = "tola"
        reply_target.from_user.is_bot = False
        add_upd.effective_message.reply_to_message = reply_target
        add_upd.effective_message.reply_text = AsyncMock()
        await admin.invite_member_command(add_upd, inv_ctx)

        pairs_6 = await db.get_dorm_pairs(dorm_id)
        self.assertEqual(len(pairs_6), 3)
        flat_6 = {uid for p in pairs_6 for uid in (p["cleaner1_id"], p["cleaner2_id"], p["cleaner3_id"]) if uid}
        self.assertEqual(flat_6, {1401, 1402, 1403, 1404, 1405, 1406})
        wk1 = await db.get_week("2026-12-28", dorm_id=dorm_id)
        self.assertEqual((wk1["cleaner1_id"], wk1["cleaner2_id"]), (1401, 1402))
        fines = await db.get_unpaid_fines_summary(dorm_id)
        self.assertEqual(sum(f["total_unpaid"] for f in fines), 100)

    async def test_unified_admin_settings_command_and_callbacks(self):
        """Admin /settings renders a unified menu and updates interval, team size, fines, and invites live."""
        from handlers import admin, setup

        await db.init_db()
        dorm_id = -1007788005
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=1501,
            dorm_name="Unified Settings Dorm",
            start_date="2026-12-28",
            fine_amount=100,
            cleaners_per_week=2,
            status="active",
        )
        for uid, name in ((1501, "Kaleb"), (1502, "Selam"), (1503, "Hana")):
            await db.add_dorm_member(dorm_id, uid, name, chat_id=uid, is_admin=1 if uid == 1501 else 0)
        await db.set_dorm_pairs(dorm_id, [(1501, 1502, 1503)])
        await db.get_or_create_week("2026-12-28", 1, 1501, 1502, [1503], dorm_id=dorm_id)

        # 1. Non-admin blocked from /settings
        non_adm_upd = MagicMock()
        non_adm_upd.effective_user.id = 1502
        non_adm_upd.effective_chat.id = dorm_id
        non_adm_upd.effective_chat.type = "supergroup"
        non_adm_upd.effective_message.reply_text = AsyncMock()
        ctx = MagicMock()
        ctx.bot.get_me = AsyncMock(return_value=MagicMock(username="DormTestBot"))
        await admin.settings_command(non_adm_upd, ctx)
        self.assertIn("Only the dorm admin", non_adm_upd.effective_message.reply_text.call_args[0][0])

        # 2. Admin /settings shows panel with interval, team size, fine, and invite buttons
        adm_upd = MagicMock()
        adm_upd.effective_user.id = 1501
        adm_upd.effective_chat.id = dorm_id
        adm_upd.effective_chat.type = "supergroup"
        adm_upd.effective_message.reply_text = AsyncMock()
        await admin.settings_command(adm_upd, ctx)
        kb = adm_upd.effective_message.reply_text.call_args.kwargs["reply_markup"]
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn(f"adm_cfg_int_{dorm_id}_2", cbs)
        self.assertIn(f"adm_cfg_team_{dorm_id}_1", cbs)
        self.assertIn(f"adm_cfg_fine_{dorm_id}_50", cbs)
        self.assertIn(f"adm_cfg_inv_{dorm_id}_open", cbs)

        # 3. Tap interval -> 2 wks, team -> 1 cleaner, fine -> 50 ETB, invite -> open
        for data in (
            f"adm_cfg_int_{dorm_id}_2",
            f"adm_cfg_team_{dorm_id}_1",
            f"adm_cfg_fine_{dorm_id}_50",
            f"adm_cfg_inv_{dorm_id}_open",
        ):
            q_upd = MagicMock()
            q_upd.callback_query.data = data
            q_upd.callback_query.from_user.id = 1501
            q_upd.callback_query.answer = AsyncMock()
            q_upd.callback_query.edit_message_text = AsyncMock()
            await admin.admin_settings_callback(q_upd, ctx)

        updated = await db.get_dorm(dorm_id)
        self.assertEqual(updated["cycle_interval_weeks"], 2)
        self.assertEqual(updated["cleaners_per_week"], 1)
        self.assertEqual(updated["fine_amount"], 50)
        self.assertTrue(await db.is_dorm_late_join_open(dorm_id))
        pairs = await db.get_dorm_pairs(dorm_id)
        self.assertEqual(len(pairs), 3)
        # Historical week record untouched
        wk1 = await db.get_week("2026-12-28", dorm_id=dorm_id)
        self.assertEqual((wk1["cleaner1_id"], wk1["cleaner2_id"]), (1501, 1502))

        # 4. /setup on active dorm gives admin direct Settings button
        setup_upd = MagicMock()
        setup_upd.effective_user.id = 1501
        setup_upd.effective_user.first_name = "Kaleb"
        setup_upd.effective_chat.id = dorm_id
        setup_upd.effective_chat.type = "supergroup"
        setup_upd.effective_message.message_thread_id = None
        setup_upd.effective_message.reply_text = AsyncMock()
        await setup.setup_command(setup_upd, ctx)
        setup_kb = setup_upd.effective_message.reply_text.call_args.kwargs["reply_markup"]
        self.assertEqual(setup_kb.inline_keyboard[0][0].callback_data, f"adm_cfg_open_{dorm_id}")

if __name__ == "__main__":
    unittest.main()
