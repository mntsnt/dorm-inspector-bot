"""
Multi-Dorm & Backward Compatibility Verification Tests
Tests:
1. Default dorm (-1002378440774, topic 2031) is automatically seeded and active on startup.
2. Roommates from the default dorm can /start and access status/schedule immediately.
3. Placeholder slot (Bilisuma) can be claimed via /claim or /start.
4. Non-members receive polite onboarding guidance to use /setup.
5. Independent multi-tenant operation: A newly onboarded group runs separately from the default dorm.
"""

import asyncio
from datetime import date
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure root directory is on sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db
from handlers.commands import check_member_permission, start_command, claim_command, members_command
from handlers.setup import setup_command, reset_dorm_command
from scheduler import get_dorm_week_info

class TestMultiDormPlatform(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Create isolated test database
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.test_db_path = Path(self.tmp_dir.name) / "test_dorm.db"
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = self.test_db_path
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
        await db.init_db()

    async def asyncTearDown(self):
        (
            config.GROUP_ID,
            config.DEFAULT_GROUP_ID,
            config.TOPIC_ID,
            config.DEFAULT_TOPIC_ID,
            config.ADMIN_ID,
            config.DEFAULT_ADMIN_ID,
        ) = self._orig_default_ids
        db.DB_PATH = self.orig_db_path
        self.tmp_dir.cleanup()

    async def test_default_dorm_seeding(self):
        """Verify default dorm is seeded with 8 members, 4 pairs, active status, topic 2031."""
        await db.seed_default_dorm()
        
        dorm = await db.get_dorm(config.DEFAULT_GROUP_ID)
        self.assertIsNotNone(dorm)
        self.assertEqual(dorm["dorm_id"], -1002378440774)
        self.assertEqual(dorm["topic_id"], 2031)
        self.assertEqual(dorm["status"], "active")
        self.assertEqual(dorm["fine_amount"], 100)

        members = await db.get_dorm_members(config.DEFAULT_GROUP_ID)
        self.assertEqual(len(members), 8)
        names = {m["name"] for m in members}
        self.assertIn("Mintesnot", names)
        self.assertIn("Nahom", names)
        self.assertIn("Dawit", names)
        self.assertIn("Bilisuma", names)

        pairs = await db.get_dorm_pairs(config.DEFAULT_GROUP_ID)
        self.assertEqual(len(pairs), 4)

        # Verify the 4 fixed pairs match members.json exactly
        member_lookup = {m["user_id"]: m["name"] for m in members}
        pair_names = [
            (member_lookup[p["cleaner1_id"]], member_lookup[p["cleaner2_id"]])
            for p in pairs
        ]
        self.assertEqual(pair_names[0], ("Bilisuma", "Nahom"))
        self.assertEqual(pair_names[1], ("Hassan", "Mintesnot"))
        self.assertEqual(pair_names[2], ("Dawit", "Zeftret"))
        self.assertEqual(pair_names[3], ("Ahmed", "Yonatan"))

    async def test_existing_member_permission_and_start(self):
        """Pre-configured roommates (e.g. Nahom 1758752115, Bilisuma 7220854785) are recognized and can /start."""
        await db.seed_default_dorm()

        # Nahom is in members.json
        nahom_id = 1758752115
        has_perm = await check_member_permission(nahom_id)
        self.assertTrue(has_perm)

        # Bilisuma with real ID 7220854785 is recognized directly without needing /claim
        bilisuma_id = 7220854785
        has_perm_b = await check_member_permission(bilisuma_id)
        self.assertTrue(has_perm_b)

        # Mock /start message
        update = MagicMock()
        update.effective_user.id = nahom_id
        update.effective_user.first_name = "Nahom"
        update.effective_user.username = "nahom_t"
        update.effective_chat.type = "private"
        update.effective_chat.id = nahom_id
        update.effective_message.reply_text = AsyncMock()
        update.effective_message.reply_photo = AsyncMock()

        context = MagicMock()
        context.args = []

        await start_command(update, context)
        self.assertTrue(update.effective_message.reply_text.called)
        reply_call = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("Nahom", reply_call)

    async def test_non_member_rejection_and_guidance(self):
        """An unknown user is not recognized and receives /setup onboarding guidance."""
        await db.seed_default_dorm()

        unknown_id = 999999999
        has_perm = await check_member_permission(unknown_id)
        self.assertFalse(has_perm)

        update = MagicMock()
        update.effective_user.id = unknown_id
        update.effective_user.first_name = "ExternalStudent"
        update.effective_user.username = "ext_student"
        update.effective_chat.type = "private"
        update.effective_chat.id = unknown_id
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = []

        await start_command(update, context)
        self.assertTrue(update.effective_message.reply_text.called)
        reply = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("/setup", reply)

    async def test_claim_command_for_bilisuma(self):
        """A placeholder member slot can be claimed using /claim <Name>."""
        # Temporarily set placeholder ID for test
        config.update_member_id("Bilisuma", 111111111)
        await db.seed_default_dorm()
        await db.update_member_id_in_db(old_id=7220854785, new_id=111111111)

        bilisuma_real_id = 7220854785
        update = MagicMock()
        update.effective_user.id = bilisuma_real_id
        update.effective_user.first_name = "Bilisuma"
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = ["Bilisuma"]

        try:
            await claim_command(update, context)
            self.assertTrue(update.effective_message.reply_text.called)
            reply = update.effective_message.reply_text.call_args[0][0]
            self.assertIn("Welcome **Bilisuma**", reply)

            # Check DB was updated
            db_member = await db.get_dorm_member_by_name(config.DEFAULT_GROUP_ID, "Bilisuma")
            self.assertEqual(db_member["user_id"], bilisuma_real_id)
        finally:
            # Restore real ID for subsequent tests
            config.update_member_id("Bilisuma", 7220854785)

    async def test_independent_multi_dorm_scheduling(self):
        """A second dorm created via onboarding operates independently from the default dorm."""
        await db.seed_default_dorm()

        # Onboard Dorm 2
        dorm2_id = -1009999999999
        await db.create_or_update_dorm(
            dorm_id=dorm2_id,
            admin_id=555555,
            dorm_name="Hawassa University Block 4 Room 12",
            fine_amount=150,
            start_date="2026-11-23"
        )
        await db.add_dorm_member(dorm2_id, 555555, "Abebe", is_admin=1)
        await db.add_dorm_member(dorm2_id, 666666, "Kebede")
        await db.set_dorm_pairs(dorm2_id, [(555555, 666666)])

        # Verify active dorms
        active = await db.get_all_active_dorms()
        self.assertEqual(len(active), 2)

        # Schedule check for Dorm 2
        d2 = await db.get_dorm(dorm2_id)
        d2_pairs = await db.get_dorm_pairs(dorm2_id)
        d2_members = {555555: "Abebe", 666666: "Kebede"}
        week_info = get_dorm_week_info(d2, d2_pairs, d2_members, target_date=date(2026, 11, 23))
        self.assertIsNotNone(week_info)
        self.assertEqual(week_info.cleaner1_name, "Abebe")
        self.assertEqual(week_info.cleaner2_name, "Kebede")

    async def test_default_dorm_setup_protection_and_persistence(self):
        """Default dorm is protected from being overwritten into 'setup' mode or reset."""
        await db.seed_default_dorm()

        # Check initial connection status reports total 8 members
        c_count, total, _, pend_list = await db.get_connection_status(config.DEFAULT_GROUP_ID)
        self.assertEqual(total, 8)
        self.assertEqual(c_count + len(pend_list), 8)

        # Calling /setup in default group chat does not downgrade to 'setup'
        update = MagicMock()
        update.effective_chat.type = "supergroup"
        update.effective_chat.id = config.DEFAULT_GROUP_ID
        update.effective_chat.title = "Dorm Cleaning Schedule"
        update.effective_user.id = config.ADMIN_ID
        update.effective_message.message_thread_id = config.DEFAULT_TOPIC_ID
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        await setup_command(update, context)

        # Verify reply confirms already active and lists pairs
        self.assertTrue(update.effective_message.reply_text.called)
        reply = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("already set up and active", reply)
        self.assertIn("Bilisuma", reply)
        self.assertIn("Nahom", reply)

        # Dorm status remains active
        dorm = await db.get_dorm(config.DEFAULT_GROUP_ID)
        self.assertEqual(dorm["status"], "active")

        # Members count remains 8
        members = await db.get_dorm_members(config.DEFAULT_GROUP_ID)
        self.assertEqual(len(members), 8)

        # Calling /resetdorm in default group is rejected
        update.effective_message.reply_text.reset_mock()
        await reset_dorm_command(update, context)
        self.assertTrue(update.effective_message.reply_text.called)
        reset_reply = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("permanent and cannot be reset", reset_reply)

        # Status still active
        dorm_after = await db.get_dorm(config.DEFAULT_GROUP_ID)
        self.assertEqual(dorm_after["status"], "active")

    async def test_members_command_in_group_for_saved_dorm(self):
        """Roommates typing /members in default group chat see full member list without permission error."""
        await db.seed_default_dorm()

        # Mintesnot calls /members in the group chat
        update = MagicMock()
        update.effective_chat.type = "supergroup"
        update.effective_chat.id = config.DEFAULT_GROUP_ID
        update.effective_user.id = config.ADMIN_ID
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        await members_command(update, context)

        self.assertTrue(update.effective_message.reply_text.called)
        reply = update.effective_message.reply_text.call_args[0][0]
        self.assertNotIn("You are not a member of this dorm", reply)
        self.assertNotIn("Dorm not found", reply)
        self.assertIn("Dorm Cleaning Schedule Members", reply)
        self.assertIn("8/8 Connected", reply)
        self.assertIn("Mintesnot", reply)
        self.assertIn("Bilisuma", reply)
        self.assertIn("Nahom", reply)
        self.assertIn("All members are connected", reply)

        # Also test in an alternate group chat ID where roommate calls members
        update2 = MagicMock()
        update2.effective_chat.type = "supergroup"
        update2.effective_chat.id = -2378440774
        update2.effective_user.id = 1758752115  # Nahom
        update2.effective_message.reply_text = AsyncMock()

        await members_command(update2, context)
        self.assertTrue(update2.effective_message.reply_text.called)
        reply2 = update2.effective_message.reply_text.call_args[0][0]
        self.assertNotIn("Dorm not found", reply2)
        self.assertNotIn("not a member of this dorm", reply2)
        self.assertIn("8/8 Connected", reply2)

    async def test_group_ai_interaction_does_not_poison_dm_chat_id(self):
        """AI @mentions or /inspector in a group must never overwrite a user's positive private DM chat_id."""
        from handlers import ai_chat

        dorm_id = -100666555444
        uid = 666001
        await db.create_or_update_dorm(dorm_id, uid, "Keep DM Safe", "2026-12-07", status="active")
        await db.add_dorm_member(dorm_id, uid, "StudentDM", chat_id=uid, username="student_dm", is_admin=1)

        update = MagicMock()
        update.effective_chat.id = dorm_id
        update.effective_chat.type = "supergroup"
        update.effective_user.id = uid
        update.effective_user.first_name = "StudentDM"
        update.effective_user.username = "student_dm"
        update.effective_message.message_id = 42
        update.effective_message.text = "@inspector who cleans?"
        update.effective_message.reply_to_message = None
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.bot.username = "dorm_inspector_bot"
        context.bot.id = 999999
        context.bot.send_chat_action = AsyncMock()

        with patch("handlers.ai_chat.ask_ai", new=AsyncMock(return_value="You are good.")):
            await ai_chat.handle_ai_mention(update, context)

        self.assertEqual(await db.get_user_chat_id(uid), uid)
        member = await db.get_dorm_member(dorm_id, uid)
        self.assertEqual(member["chat_id"], uid)

        # Passing a negative group chat_id to upsert_user never overwrites an existing positive DM chat_id
        await db.upsert_user(uid, "StudentDM", chat_id=dorm_id, username="student_dm")
        self.assertEqual(await db.get_user_chat_id(uid), uid)

    async def test_group_migration_to_supergroup_preserves_dorm_data(self):
        """Upgrading a group to a supergroup migrates dorm, members, pairs, weeks, fines, and history."""
        from handlers.setup import chat_migrated_handler

        old_id = -555444333
        new_id = -100555444333
        u1, u2 = 551001, 551002
        await db.create_or_update_dorm(old_id, u1, "Tana Dorm", "2026-12-07", status="active", dorm_code="DORM-TANA-1234")
        await db.add_dorm_member(old_id, u1, "Abebe", chat_id=u1, is_admin=1)
        await db.add_dorm_member(old_id, u2, "Kebede", chat_id=u2)
        await db.set_dorm_pairs(old_id, [(u1, u2)])
        await db.get_or_create_week("2026-12-07", 1, u1, u2, [u1], dorm_id=old_id)
        await db.create_fines_for_week("2026-12-07", u1, "Abebe", u2, "Kebede", 50, dorm_id=old_id)
        await db.add_ai_chat_message(old_id, old_id, u1, "Abebe", "user", "hello inspector")

        update = MagicMock()
        update.effective_chat.id = new_id
        update.effective_message.migrate_from_chat_id = old_id
        update.effective_message.migrate_to_chat_id = new_id
        context = MagicMock()

        await chat_migrated_handler(update, context)

        self.assertIsNone(await db.get_dorm(old_id))
        migrated = await db.get_dorm(new_id)
        self.assertIsNotNone(migrated)
        self.assertEqual(migrated["dorm_name"], "Tana Dorm")
        self.assertEqual(len(await db.get_dorm_members(new_id)), 2)
        self.assertEqual(len(await db.get_dorm_pairs(new_id)), 1)
        self.assertIsNotNone(await db.get_week("2026-12-07", dorm_id=new_id))
        self.assertEqual(len(await db.get_unpaid_fines_summary(new_id)), 2)
        self.assertEqual(len(await db.get_recent_ai_chat_history(old_id, dorm_id=new_id)), 1)

    async def test_setup_dorm_member_receives_pending_setup_notice(self):
        """A student who joined a dorm still in setup gets a helpful setup-pending message instead of 'add me to a group'."""
        from handlers.commands import status_command

        dorm_id = -100444333222
        admin_id = 441001
        await db.create_or_update_dorm(dorm_id, admin_id, "Gondar Block 2", "2026-12-14", status="setup")
        await db.add_dorm_member(dorm_id, admin_id, "AdminStudent", chat_id=admin_id, is_admin=1)

        update = MagicMock()
        update.effective_chat.type = "private"
        update.effective_chat.id = admin_id
        update.effective_user.id = admin_id
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()

        await status_command(update, context)

        self.assertTrue(update.effective_message.reply_text.called)
        reply = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("Gondar Block 2", reply)
        self.assertIn("setup mode", reply)

    async def test_active_dorm_existing_member_start_skips_first_time_onboarding(self):
        """Existing connected members of any active dorm never get re-prompted as first-time joiners."""
        dorm_id = -100333222111
        u1, u2 = 331001, 331002
        await db.create_or_update_dorm(dorm_id, u1, "Ras Dashen", "2026-12-07", status="active")
        await db.add_dorm_member(dorm_id, u1, "Samuel", chat_id=u1, is_admin=1)
        await db.add_dorm_member(dorm_id, u2, "Dawit", chat_id=u2)
        await db.set_dorm_pairs(dorm_id, [(u1, u2)])

        update = MagicMock()
        update.effective_chat.type = "private"
        update.effective_chat.id = u2
        update.effective_user.id = u2
        update.effective_user.first_name = "Dawit"
        update.effective_user.username = "dawit"
        update.effective_message.reply_text = AsyncMock()
        update.effective_message.reply_photo = AsyncMock()

        context = MagicMock()
        context.args = []
        context.user_data = {}
        context.bot.send_message = AsyncMock()
        context.bot.send_photo = AsyncMock()

        # Simulate cloud deployment with unset DEFAULT_GROUP_ID/GROUP_ID and empty members.json
        with patch.object(config, "DEFAULT_GROUP_ID", 0), patch.object(config, "GROUP_ID", 0), patch.object(config, "MEMBERS_BY_ID", {}):
            await start_command(update, context)

        self.assertNotIn("awaiting_name", context.user_data)
        self.assertFalse(update.effective_message.reply_photo.called)
        self.assertFalse(context.bot.send_message.called)
        self.assertFalse(context.bot.send_photo.called)
        replies = [c[0][0] for c in update.effective_message.reply_text.call_args_list if c[0]]
        for text in replies:
            self.assertNotIn("What is your name?", text)
            self.assertNotIn("Currently your name is listed as", text)

    async def test_group_start_in_active_dorm_never_tells_unlinked_roommate_to_setup(self):
        """An unlinked user running /start inside an already-active dorm group is not told to run /setup."""
        dorm_id = -100333222999
        admin_id = 339001
        unlinked_uid = 339099
        await db.create_or_update_dorm(dorm_id, admin_id, "Blue Nile Dorm", "2026-12-07", status="active")
        await db.add_dorm_member(dorm_id, admin_id, "AdminOne", chat_id=admin_id, is_admin=1)

        update = MagicMock()
        update.effective_chat.type = "supergroup"
        update.effective_chat.id = dorm_id
        update.effective_user.id = unlinked_uid
        update.effective_user.first_name = "Roommate"
        update.effective_user.username = None
        update.effective_message.reply_text = AsyncMock()

        context = MagicMock()
        context.args = []
        context.user_data = {}

        await start_command(update, context)
        self.assertTrue(update.effective_message.reply_text.called)
        reply = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("Blue Nile Dorm", reply)
        self.assertIn("already set up and active", reply)
        self.assertNotIn("Send `/setup`", reply)

    async def test_mintesnot_dorm_resolves_in_dm_even_with_duplicate_or_test_dorm(self):
        """Mintesnot's dorm continues working in DM even if a duplicate/test dorm row also exists."""
        from handlers.commands import status_command

        await db.seed_default_dorm()
        primary_dorm_id = -1002378440774
        mintesnot_uid = 6163528558
        nahom_uid = 1758752115

        # Simulate a stale/extra active dorm row containing Mintesnot or legacy variant -2378440774
        dup_dorm_id = -100888777666
        await db.create_or_update_dorm(dup_dorm_id, mintesnot_uid, "Test Extra Dorm", start_date="2026-12-21", status="active")
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO dorm_members (dorm_id, user_id, name, chat_id, is_admin) VALUES (?, ?, ?, ?, ?)",
                (dup_dorm_id, mintesnot_uid, "Mintesnot", mintesnot_uid, 1),
            )
            conn.execute(
                "INSERT INTO dorm_members (dorm_id, user_id, name, chat_id, is_admin) VALUES (?, ?, ?, ?, ?)",
                (dup_dorm_id, nahom_uid, "Nahom", nahom_uid, 0),
            )
            conn.commit()
        await db.set_dorm_pairs(dup_dorm_id, [(mintesnot_uid, nahom_uid)])

        # Also verify init_db cleans up legacy -2378440774 duplicate if present
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO dorms (dorm_id, admin_id, dorm_name, start_date, status) VALUES (?, ?, ?, ?, 'active')",
                (-2378440774, mintesnot_uid, "Dorm Cleaning Schedule", "2026-11-23"),
            )
            conn.execute(
                "INSERT INTO dorm_members (dorm_id, user_id, name, chat_id, is_admin) VALUES (?, ?, ?, ?, ?)",
                (-2378440774, mintesnot_uid, "Mintesnot", mintesnot_uid, 1),
            )
            conn.commit()
        await db.init_db()
        legacy_row = await db.get_dorm(-2378440774)
        self.assertEqual(legacy_row["dorm_id"], primary_dorm_id)

        # Even with GROUP_ID=0 / DEFAULT_GROUP_ID=0 on cloud, Mintesnot's DM opens his real dorm cleanly
        update = MagicMock()
        update.effective_chat.type = "private"
        update.effective_chat.id = mintesnot_uid
        update.effective_user.id = mintesnot_uid
        update.effective_user.first_name = "Mintesnot"
        update.effective_user.username = "mintesnot"
        update.effective_message.reply_text = AsyncMock()
        update.effective_message.reply_photo = AsyncMock()
        context = MagicMock()
        context.args = []
        context.user_data = {}

        with patch.object(config, "DEFAULT_GROUP_ID", 0), patch.object(config, "GROUP_ID", 0):
            await start_command(update, context)
            replies = [c[0][0] for c in update.effective_message.reply_text.call_args_list if c[0]]
            self.assertFalse(any("registered in multiple dorms" in r for r in replies))
            self.assertTrue(any("Dorm Cleaning Schedule" in r for r in replies))

            status_update = MagicMock()
            status_update.effective_chat.type = "private"
            status_update.effective_chat.id = mintesnot_uid
            status_update.effective_user.id = mintesnot_uid
            status_update.effective_message.reply_text = AsyncMock()
            await status_command(status_update, context)
            status_reply = status_update.effective_message.reply_text.call_args[0][0]
            self.assertIn("Dorm Cleaning Schedule", status_reply)
            self.assertEqual(await db.resolve_dorm_for_user(mintesnot_uid), primary_dorm_id)

    async def test_established_dorm_preserves_start_date_and_skips_first_time_onboarding(self):
        """An already-running dorm keeps its historical schedule and never replays first-time onboarding."""
        from datetime import date
        from handlers.commands import start_command, status_command
        from handlers.setup import setup_command

        dorm_id = -1002378440774
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=6163528558,
            dorm_name="Dorm Cleaning Schedule",
            topic_id=2031,
            start_date="2026-11-23",
            status="active",
        )
        m_ids = [6163528558, 1758752115, 7220854785, 7000001, 7000002, 7000003, 7000004, 7000005]
        for idx, uid in enumerate(m_ids):
            chat_val = uid if idx < 7 else None
            await db.add_dorm_member(dorm_id, uid, f"Member{idx}", chat_id=chat_val, is_admin=1 if idx == 0 else 0)
        await db.set_dorm_pairs(dorm_id, [(m_ids[0], m_ids[1]), (m_ids[2], m_ids[3]), (m_ids[4], m_ids[5]), (m_ids[6], m_ids[7])])

        # Record prior completed cleaning week starting 2026-11-23
        await db.get_or_create_week("2026-11-23", 1, m_ids[0], m_ids[1], [m_ids[2]], dorm_id=dorm_id)
        await db.approve_week_and_award_tokens("2026-11-23", dorm_id=dorm_id, rating=5, review_text="Spotless")

        # 1. Calling create_or_update_dorm without start_date preserves 2026-11-23
        with patch.object(config, "START_DATE_STR", "2026-12-14"):
            await db.create_or_update_dorm(dorm_id=dorm_id, admin_id=6163528558, dorm_name="Dorm Cleaning Schedule")
        dorm = await db.get_dorm(dorm_id)
        self.assertEqual(dorm["start_date"], "2026-11-23")

        # 2. Even if start_date drifted to 2026-12-14 in DB, init_db reconciles back to 2026-11-23 even with env IDs unset
        with db._get_connection() as conn:
            conn.execute("UPDATE dorms SET start_date = '2026-12-14' WHERE dorm_id = ?", (dorm_id,))
            conn.commit()
        with patch.object(config, "DEFAULT_GROUP_ID", 0), patch.object(config, "GROUP_ID", 0), patch.object(config, "ADMIN_ID", 0):
            await db.init_db()

        reconciled = await db.get_dorm(dorm_id)
        self.assertEqual(reconciled["start_date"], "2026-11-23")

        # 3. /status on 2026-12-13 reports Week #3 (not "Cleaning has not started yet")
        with patch.object(config, "get_current_date", return_value=date(2026, 12, 13)):
            status_upd = MagicMock()
            status_upd.effective_chat.type = "group"
            status_upd.effective_chat.id = dorm_id
            status_upd.effective_user.id = m_ids[0]
            status_upd.effective_message.reply_text = AsyncMock()
            ctx = MagicMock()
            ctx.args = []
            ctx.user_data = {}
            await status_command(status_upd, ctx)
            status_msg = status_upd.effective_message.reply_text.call_args[0][0]
            self.assertIn("Week #3", status_msg)
            self.assertNotIn("has not started yet", status_msg)

        # 4. When the 8th member sends /start in DM, no group "All roommates connected" or welcome meme/name prompt fires
        dm_upd = MagicMock()
        dm_upd.effective_chat.type = "private"
        dm_upd.effective_chat.id = m_ids[7]
        dm_upd.effective_user.id = m_ids[7]
        dm_upd.effective_user.first_name = "Member7"
        dm_upd.effective_user.username = "member7"
        dm_upd.effective_message.reply_text = AsyncMock()
        dm_upd.effective_message.reply_photo = AsyncMock()

        dm_ctx = MagicMock()
        dm_ctx.args = []
        dm_ctx.user_data = {}
        dm_ctx.bot.send_message = AsyncMock()
        dm_ctx.bot.send_photo = AsyncMock()

        with patch.object(config, "DEFAULT_GROUP_ID", 0), patch.object(config, "GROUP_ID", 0), patch.object(config, "get_current_date", return_value=date(2026, 12, 13)):
            await start_command(dm_upd, dm_ctx)

        self.assertEqual(dm_ctx.bot.send_message.await_count, 0)
        self.assertEqual(dm_ctx.bot.send_photo.await_count, 0)
        self.assertEqual(dm_upd.effective_message.reply_photo.await_count, 0)
        self.assertNotIn("awaiting_name", dm_ctx.user_data)
        dm_texts = [c[0][0] for c in dm_upd.effective_message.reply_text.call_args_list if c[0]]
        self.assertTrue(any("Week 3 cleaners:" in t for t in dm_texts))
        self.assertFalse(any("What is your name?" in t for t in dm_texts))

        # 5. /setup in the group refuses to reset the established dorm
        setup_upd = MagicMock()
        setup_upd.effective_chat.type = "supergroup"
        setup_upd.effective_chat.id = dorm_id
        setup_upd.effective_chat.title = "Dorm Cleaning Schedule"
        setup_upd.effective_user.id = m_ids[0]
        setup_upd.effective_message.message_thread_id = 2031
        setup_upd.effective_message.reply_text = AsyncMock()
        with patch.object(config, "DEFAULT_GROUP_ID", 0), patch.object(config, "GROUP_ID", 0):
            await setup_command(setup_upd, dm_ctx)
        setup_reply = setup_upd.effective_message.reply_text.call_args[0][0]
        self.assertIn("already set up and active", setup_reply)

    async def test_group_ai_uses_canonical_dorm_key_from_dm_and_alias_group(self):
        """AI set in DM/canonical dorm works in aliased groups, and unlinked groups report linking status."""
        from handlers import admin, ai_chat
        from services import ai_service

        canonical_gid = -1002378440774
        alias_gid = -2378440774
        admin_uid = 6163528558

        await db.create_or_update_dorm(
            dorm_id=canonical_gid,
            admin_id=admin_uid,
            dorm_name="Dorm Cleaning Schedule",
            start_date="2026-11-23",
            status="active",
        )
        await db.add_dorm_member(canonical_gid, admin_uid, "Mintesnot", chat_id=admin_uid, is_admin=1)

        # Configure Groq key via /set_ai_key from legacy group alias
        key_upd = MagicMock()
        key_upd.effective_user.id = admin_uid
        key_upd.effective_chat.id = alias_gid
        key_upd.effective_chat.type = "group"
        key_upd.effective_chat.send_message = AsyncMock()
        key_upd.effective_message.delete = AsyncMock()
        key_upd.effective_message.reply_text = AsyncMock()
        key_ctx = MagicMock()
        key_ctx.args = ["gsk_testGroqKey12345"]
        with patch(
            "services.ai_service.validate_ai_key",
            new_callable=AsyncMock,
            return_value={
                "valid": True,
                "provider": "groq",
                "provider_label": "Groq Cloud",
                "model": "qwen/qwen3.8-27b",
                "status": "ok",
                "message": "Verified and active.",
            },
        ):
            await admin.set_ai_key_command(key_upd, key_ctx)

        self.assertEqual(await db.get_dorm_ai_key(canonical_gid), "gsk_testGroqKey12345")
        self.assertEqual(await db.get_dorm_ai_key(alias_gid), "gsk_testGroqKey12345")
        self.assertIn("Groq", key_upd.effective_chat.send_message.call_args[0][0])

        # @inspector and /inspector in alias group resolve canonical dorm_id and use its key
        grp_upd = MagicMock()
        grp_upd.effective_user.id = admin_uid
        grp_upd.effective_user.first_name = "Mintesnot"
        grp_upd.effective_user.username = "mintesnot"
        grp_upd.effective_chat.id = alias_gid
        grp_upd.effective_chat.type = "group"
        grp_upd.effective_message.text = "@inspector hello"
        grp_upd.effective_message.message_id = 42
        grp_upd.effective_message.reply_to_message = None
        grp_upd.effective_message.reply_text = AsyncMock()
        grp_ctx = MagicMock()
        grp_ctx.bot.username = "dorminspector_bot"
        grp_ctx.bot.id = 999
        grp_ctx.bot.send_chat_action = AsyncMock()
        grp_ctx.args = ["hello"]

        with patch("services.ai_service.query_openai", new_callable=AsyncMock) as mock_openai:
            mock_openai.return_value = "Inspector online in group!"
            await ai_chat.handle_ai_mention(grp_upd, grp_ctx)
            self.assertEqual(mock_openai.call_args[0][0], "gsk_testGroqKey12345")
            self.assertEqual(grp_upd.effective_message.reply_text.call_args[0][0], "Inspector online in group!")

            await ai_chat.inspector_command(grp_upd, grp_ctx)
            self.assertEqual(mock_openai.await_count, 2)

        # Unlinked group returns a linking explanation instead of looping on /set_ai_key
        unlinked = await ai_service.ask_ai("hello", dorm_id=-100555666777)
        self.assertIn("not linked to a registered dorm yet", unlinked)

    async def test_init_db_recovers_relocated_dorm_cleaning_schedule_to_canonical_supergroup(self):
        """If Dorm Cleaning Schedule sits on another dorm_id while -1002378440774 is missing, init_db recovers it."""
        from handlers import ai_chat

        relocated_gid = -512345678
        canonical_gid = -1002378440774
        admin_uid = 6163528558

        await db.create_or_update_dorm(
            dorm_id=relocated_gid,
            admin_id=admin_uid,
            dorm_name="Dorm Cleaning Schedule",
            start_date="2026-11-23",
            status="active",
        )
        member_ids = [admin_uid, 1758752115, 7220854785, 9100001, 9100002, 9100003, 9100004, 9100005]
        for idx, uid in enumerate(member_ids):
            name = "Mintesnot" if idx == 0 else f"Mate{idx}"
            await db.add_dorm_member(relocated_gid, uid, name, chat_id=uid, is_admin=1 if idx == 0 else 0)
        await db.set_dorm_ai_key(relocated_gid, "gsk_recoveredKey987654")
        await db.get_or_create_week("2026-11-23", 1, member_ids[0], member_ids[1], [member_ids[2]], dorm_id=relocated_gid)
        # Also simulate an empty active stub created at -1002378440774 before recovery ran
        await db.create_or_update_dorm(
            dorm_id=canonical_gid,
            admin_id=admin_uid,
            dorm_name="Our Dorm",
            start_date="2026-12-14",
            status="active",
        )

        with patch.object(config, "DEFAULT_GROUP_ID", 0), patch.object(config, "GROUP_ID", 0), patch.object(config, "ADMIN_ID", 0):
            await db.init_db()

        self.assertIsNone(await db.get_dorm(relocated_gid))
        canonical = await db.get_dorm(canonical_gid)
        self.assertIsNotNone(canonical)
        self.assertEqual(canonical["dorm_name"], "Dorm Cleaning Schedule")
        self.assertEqual(await db.get_dorm_ai_key(canonical_gid), "gsk_recoveredKey987654")
        self.assertEqual(len(await db.get_dorm_members(canonical_gid)), 8)

        grp_upd = MagicMock()
        grp_upd.effective_user.id = admin_uid
        grp_upd.effective_user.first_name = "Mintesnot"
        grp_upd.effective_user.username = "mintesnot"
        grp_upd.effective_chat.id = canonical_gid
        grp_upd.effective_chat.type = "supergroup"
        grp_upd.effective_message.text = "@inspector status"
        grp_upd.effective_message.message_id = 55
        grp_upd.effective_message.reply_to_message = None
        grp_upd.effective_message.reply_text = AsyncMock()
        grp_ctx = MagicMock()
        grp_ctx.bot.username = "dorminspector_bot"
        grp_ctx.bot.id = 999
        grp_ctx.bot.send_chat_action = AsyncMock()

        with patch("services.ai_service.query_openai", new_callable=AsyncMock) as mock_openai:
            mock_openai.return_value = "Recovered and online!"
            await ai_chat.handle_ai_mention(grp_upd, grp_ctx)
            self.assertEqual(mock_openai.call_args[0][0], "gsk_recoveredKey987654")
            self.assertEqual(grp_upd.effective_message.reply_text.call_args[0][0], "Recovered and online!")

    async def test_missing_pairs_reconstruct_preserving_history_and_trigger_current_week(self):
        """Missing dorm_pairs reconstruct in historical week order so missed current week announces Ahmed & Yonatan immediately."""
        from datetime import date, datetime
        from scheduler import monitor_and_fallback_job

        dorm_id = -1002378440774
        members_seed = [
            (1677783364, "Ahmed", 0, 0),
            (6163528558, "Mintesnot", 1, 29),
            (7220854785, "Bilisuma", 1, 25),
            (1434634789, "Dawit", 0, 0),
            (6764559285, "Zeftret", 0, 0),
            (1359460823, "Hassan", 0, 34),
            (5625992953, "Yonatan", 0, 5),
            (1758752115, "Nahom", 0, 25),
        ]

        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=6163528558,
            dorm_name="Dorm Cleaning Schedule",
            topic_id=2031,
            start_date="2026-11-23",
            status="active",
            dorm_code="DORM-4WFA-TLDX",
        )
        for uid, name, is_adm, tsidat in members_seed:
            await db.add_dorm_member(dorm_id, uid, name, chat_id=uid, is_admin=is_adm)
            if tsidat:
                await db.add_tsidat_tokens(dorm_id, uid, tsidat)

        # Weeks 1-3 history & Dawit/Zeftret 50 ETB fines, while dorm_pairs is empty
        with db._get_connection() as conn:
            conn.execute("DELETE FROM dorm_pairs WHERE dorm_id = ?", (dorm_id,))
            conn.execute(
                "INSERT INTO weeks (dorm_id, week_start, week_number, cleaner1_id, cleaner2_id, approver_id, announced, final_status, rating) VALUES (?, '2026-11-23', 1, 7220854785, 1758752115, 6163528558, 1, 'completed', 5)",
                (dorm_id,),
            )
            conn.execute(
                "INSERT INTO weeks (dorm_id, week_start, week_number, cleaner1_id, cleaner2_id, approver_id, announced, final_status, rating) VALUES (?, '2026-11-30', 2, 1359460823, 6163528558, 7220854785, 1, 'completed', 5)",
                (dorm_id,),
            )
            conn.execute(
                "INSERT INTO weeks (dorm_id, week_start, week_number, cleaner1_id, cleaner2_id, approver_id, announced, final_status, rating) VALUES (?, '2026-12-07', 3, 1434634789, 6764559285, 1758752115, 1, 'fined', 5)",
                (dorm_id,),
            )
            conn.execute(
                "INSERT INTO fines (dorm_id, week_start, user_id, user_name, amount, status) VALUES (?, '2026-12-07', 1434634789, 'Dawit', 50, 'unpaid')",
                (dorm_id,),
            )
            conn.execute(
                "INSERT INTO fines (dorm_id, week_start, user_id, user_name, amount, status) VALUES (?, '2026-12-07', 6764559285, 'Zeftret', 50, 'unpaid')",
                (dorm_id,),
            )
            conn.commit()

        # Simulate container without members.json -> init_db reconstructs exact 4-pair sequence
        with (
            patch.object(config, "MEMBERS", []),
            patch.object(config, "PAIRS", []),
            patch.object(config, "GROUP_ID", 0),
            patch.object(config, "DEFAULT_GROUP_ID", 0),
        ):
            await db.init_db()

        pairs = await db.get_dorm_pairs(dorm_id)
        self.assertEqual(len(pairs), 4)
        self.assertEqual((pairs[0]["cleaner1_id"], pairs[0]["cleaner2_id"]), (7220854785, 1758752115))  # Bilisuma & Nahom
        self.assertEqual((pairs[1]["cleaner1_id"], pairs[1]["cleaner2_id"]), (1359460823, 6163528558))  # Hassan & Mintesnot
        self.assertEqual((pairs[2]["cleaner1_id"], pairs[2]["cleaner2_id"]), (1434634789, 6764559285))  # Dawit & Zeftret
        self.assertEqual((pairs[3]["cleaner1_id"], pairs[3]["cleaner2_id"]), (1677783364, 5625992953))  # Ahmed & Yonatan

        # On Thursday Dec 17 2026, monitor_and_fallback_job immediately announces Week 4 (Ahmed & Yonatan, Friday 8:00 PM)
        thursday_now = datetime(2026, 12, 17, 11, 0, tzinfo=config.TIMEZONE)
        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock()
        ctx.bot.send_photo = AsyncMock()

        with (
            patch("config.get_current_time", return_value=thursday_now),
            patch("config.get_current_date", return_value=date(2026, 12, 17)),
            patch("scheduler.post_group_announcement_safe", new_callable=AsyncMock, return_value=(True, "ok")) as mock_group_post,
        ):
            await monitor_and_fallback_job(ctx)

        mock_group_post.assert_awaited_once()
        posted_text = mock_group_post.call_args[0][3]
        self.assertIn("Week 4", posted_text)
        self.assertIn("Ahmed & Yonatan", posted_text)
        self.assertIn("Friday 8:00 PM", posted_text)

        week4 = await db.get_week("2026-12-14", dorm_id=dorm_id)
        self.assertIsNotNone(week4)
        self.assertEqual(week4["week_number"], 4)
        self.assertEqual(week4["announced"], 1)
        self.assertEqual((week4["cleaner1_id"], week4["cleaner2_id"]), (1677783364, 5625992953))
        self.assertNotIn(week4["approver_id"], (1677783364, 5625992953))

        # Validate leaderboard, unpaid fines, roles, and history remain 100% unchanged
        fines = await db.get_unpaid_fines_summary(dorm_id)
        fines_map = {f["user_name"]: f["total_unpaid"] for f in fines}
        self.assertEqual(fines_map, {"Dawit": 50, "Zeftret": 50})

        lb = await db.get_tsidat_leaderboard(dorm_id)
        lb_map = {row["name"]: row["tsidat_balance"] for row in lb}
        self.assertEqual(
            lb_map,
            {"Hassan": 34, "Mintesnot": 29, "Bilisuma": 25, "Nahom": 25, "Yonatan": 5, "Ahmed": 0, "Dawit": 0, "Zeftret": 0},
        )

        members_after = await db.get_dorm_members(dorm_id)
        admin_ids = sorted(m["user_id"] for m in members_after if m["is_admin"] == 1)
        self.assertEqual(admin_ids, [6163528558, 7220854785])
        self.assertEqual(len(await db.get_history(limit=10, dorm_id=dorm_id)), 4)

        # Next week (Monday Dec 21 08:05) cycles directly to Week 5 (Bilisuma & Nahom) without skipping
        next_monday_now = datetime(2026, 12, 21, 8, 5, tzinfo=config.TIMEZONE)
        with (
            patch("config.get_current_time", return_value=next_monday_now),
            patch("config.get_current_date", return_value=date(2026, 12, 21)),
            patch("scheduler.post_group_announcement_safe", new_callable=AsyncMock, return_value=(True, "ok")) as mock_week5_post,
        ):
            await monitor_and_fallback_job(ctx)

        mock_week5_post.assert_awaited_once()
        week5_text = mock_week5_post.call_args[0][3]
        self.assertIn("Week 5", week5_text)
        self.assertIn("Bilisuma & Nahom", week5_text)

if __name__ == "__main__":
    unittest.main()
