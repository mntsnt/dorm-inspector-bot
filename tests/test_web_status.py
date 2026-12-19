"""
Unit & Integration Tests for Web Status Dashboard & API Endpoints
Validates that the single-page dashboard and REST API endpoints correctly expose
live bot status, dorm schedules, cleaners, leaderboards, and fines without errors.
"""

from datetime import date
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

# Ensure root directory is on sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from httpx import ASGITransport, AsyncClient

import config
import db
import web

class TestWebStatusDashboard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Isolate database for tests
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.test_db_path = Path(self.tmp_dir.name) / "test_web.db"
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = self.test_db_path
        self._orig_default_ids = (
            config.GROUP_ID,
            config.DEFAULT_GROUP_ID,
            config.TOPIC_ID,
            config.DEFAULT_TOPIC_ID,
            config.ADMIN_ID,
            config.DEFAULT_ADMIN_ID,
            config.BOT_TOKEN,
        )
        config.GROUP_ID = config.DEFAULT_GROUP_ID = -1002378440774
        config.TOPIC_ID = config.DEFAULT_TOPIC_ID = 2031
        config.ADMIN_ID = config.DEFAULT_ADMIN_ID = 6163528558
        if not config.BOT_TOKEN:
            config.BOT_TOKEN = "test-web-status-bot-token"
        await db.init_db()
        await db.seed_default_dorm()

        self.transport = ASGITransport(app=web.app)
        self.client = AsyncClient(transport=self.transport, base_url="http://test")

    def _auth_headers(self, user_id: int) -> dict:
        token = web._create_dashboard_session(user_id, int(time.time()) + 3600)
        return {"Cookie": f"{web.AUTH_COOKIE_NAME}={token}"}

    async def asyncTearDown(self):
        await self.client.aclose()
        (
            config.GROUP_ID,
            config.DEFAULT_GROUP_ID,
            config.TOPIC_ID,
            config.DEFAULT_TOPIC_ID,
            config.ADMIN_ID,
            config.DEFAULT_ADMIN_ID,
            config.BOT_TOKEN,
        ) = self._orig_default_ids
        db.DB_PATH = self.orig_db_path
        self.tmp_dir.cleanup()

    async def test_dashboard_html_page_served(self):
        """GET / and /dashboard serve the single-page HTML status dashboard."""
        for path in ("/", "/dashboard"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("text/html", response.headers.get("content-type", ""))
            self.assertIn("Dorm Inspector • Live Status Dashboard", response.text)
            self.assertIn("stat-dorms", response.text)
            self.assertIn("stat-members", response.text)
            self.assertIn("min-height: 204px;", response.text)
            self.assertIn("text-sm sm:text-xl tracking-[0.11em] sm:tracking-[0.22em]", response.text)

    async def test_health_check_endpoints(self):
        """GET /health and /api/health return 200 healthy status."""
        for path in ("/health", "/api/health"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["status"], "healthy")
            self.assertEqual(data["service"], "dorm-inspector-bot")
            self.assertIn("uptime", data)

    async def test_system_status_api(self):
        """GET /api/status requires dashboard auth and returns live platform metrics."""
        unauth_resp = await self.client.get("/api/status")
        self.assertEqual(unauth_resp.status_code, 401)

        response = await self.client.get("/api/status", headers=self._auth_headers(config.ADMIN_ID))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "online")
        self.assertIn("stats", data)
        self.assertGreaterEqual(data["stats"]["active_dorms_count"], 1)
        self.assertGreaterEqual(data["stats"]["total_members_count"], 8)
        self.assertIn("database", data)

    async def test_dorms_list_api(self):
        """GET /api/dorms requires Telegram session auth, and returns authorized dorms."""
        # 1. Unauthenticated request is blocked with 401 Unauthorized
        unauth_resp = await self.client.get("/api/dorms")
        self.assertEqual(unauth_resp.status_code, 401)

        # 2. Authenticated with Telegram session cookie returns authorized dorms
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            response = await self.client.get("/api/dorms", headers=self._auth_headers(config.ADMIN_ID))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsInstance(data, list)
        self.assertGreaterEqual(len(data), 1)

        default_dorm = next((d for d in data if d["dorm_id"] == config.DEFAULT_GROUP_ID), None)
        self.assertIsNotNone(default_dorm)
        self.assertEqual(default_dorm["member_count"], 8)
        self.assertIn(default_dorm["cleaner1"], ("Bilisuma", "Nahom"))
        self.assertIn(default_dorm["cleaner2"], ("Bilisuma", "Nahom"))

    async def test_dorm_detail_by_id_and_code(self):
        """GET /api/dorms/{id_or_code} and /api/dorms/code/{code} resolve correctly."""
        headers = self._auth_headers(config.ADMIN_ID)
        # 1. By integer ID (requires signed-in dorm member)
        res_id = await self.client.get(f"/api/dorms/{config.DEFAULT_GROUP_ID}", headers=headers)
        self.assertEqual(res_id.status_code, 200)
        data_id = res_id.json()
        self.assertEqual(data_id["dorm_id"], config.DEFAULT_GROUP_ID)
        dorm_code = data_id.get("dorm_code")
        self.assertIsNotNone(dorm_code)

        # 2. By string dorm code in /api/dorms/{dorm_identifier} (authenticated)
        res_code = await self.client.get(f"/api/dorms/{dorm_code}", headers=headers)
        self.assertEqual(res_code.status_code, 200)
        self.assertEqual(res_code.json()["dorm_id"], config.DEFAULT_GROUP_ID)

        # 3. By explicit secret-code endpoint /api/dorms/code/{code}
        res_explicit = await self.client.get(f"/api/dorms/code/{dorm_code}")
        self.assertEqual(res_explicit.status_code, 200)
        self.assertEqual(res_explicit.json()["dorm_id"], config.DEFAULT_GROUP_ID)

    async def test_unique_dorm_codes_keep_live_token_data_isolated(self):
        dorm_a_id = -1008888777555
        dorm_b_id = -1008888777666
        dorm_a = await db.create_or_update_dorm(
            dorm_id=dorm_a_id,
            admin_id=887001,
            dorm_name="Dorm A",
            start_date="2026-11-23",
            dorm_code="DORM-A1B2-C3D4"
        )
        dorm_b = await db.create_or_update_dorm(
            dorm_id=dorm_b_id,
            admin_id=888001,
            dorm_name="Separate Dorm",
            start_date="2026-11-23"
        )
        self.assertNotEqual(dorm_a["dorm_code"], dorm_b["dorm_code"])
        await db.add_dorm_member(dorm_a_id, 887001, "Dorm A Member", is_admin=1)
        await db.add_dorm_member(dorm_b_id, 888001, "Dorm B Member", is_admin=1)

        # A code without the DORM prefix is still an alias and must not be assigned twice.
        duplicate_ok, _ = await db.set_dorm_code(
            dorm_b_id,
            dorm_a["dorm_code"].replace("DORM-", "")
        )
        self.assertFalse(duplicate_ok)

        await db.add_tsidat_tokens(dorm_a_id, 887001, 11)
        await db.add_tsidat_tokens(dorm_b_id, 888001, 7)
        await db.add_tsidat_tokens(dorm_a_id, 887001, 3)

        response_a = await self.client.get(f"/api/dorms/code/{dorm_a['dorm_code']}")
        response_b = await self.client.get(f"/api/dorms/code/{dorm_b['dorm_code']}")
        self.assertEqual(response_a.status_code, 200)
        self.assertEqual(response_b.status_code, 200)

        board_a = {entry["user_id"]: entry["tsidat_balance"] for entry in response_a.json()["leaderboard"]}
        board_b = {entry["user_id"]: entry["tsidat_balance"] for entry in response_b.json()["leaderboard"]}
        self.assertEqual(board_a[887001], 14)
        self.assertNotIn(888001, board_a)
        self.assertEqual(board_b, {888001: 7})
        self.assertEqual(response_b.json()["dorm_id"], dorm_b_id)
        self.assertEqual([member["name"] for member in response_b.json()["members"]], ["Dorm B Member"])

        with self.assertRaisesRegex(ValueError, "missing from dorm"):
            await db.add_tsidat_tokens(dorm_b_id, 999999, 5)

    async def test_dorm_sub_routes(self):
        """GET /api/dorms/{id_or_code}/schedule, fines, and leaderboard."""
        headers = self._auth_headers(config.ADMIN_ID)
        code_res = await self.client.get(f"/api/dorms/{config.DEFAULT_GROUP_ID}", headers=headers)
        self.assertEqual(code_res.status_code, 200)
        dorm_code = code_res.json()["dorm_code"]

        for identifier in (str(config.DEFAULT_GROUP_ID), dorm_code):
            # Schedule
            sched_res = await self.client.get(f"/api/dorms/{identifier}/schedule", headers=headers)
            self.assertEqual(sched_res.status_code, 200)
            self.assertIsInstance(sched_res.json(), list)
            self.assertGreaterEqual(len(sched_res.json()), 1)

            # Fines
            fines_res = await self.client.get(f"/api/dorms/{identifier}/fines", headers=headers)
            self.assertEqual(fines_res.status_code, 200)
            self.assertIsInstance(fines_res.json(), list)

            # Leaderboard
            lead_res = await self.client.get(f"/api/dorms/{identifier}/leaderboard", headers=headers)
            self.assertEqual(lead_res.status_code, 200)
            self.assertIsInstance(lead_res.json(), list)

    async def test_legacy_redirect_routes(self):
        """GET /fines and /leaderboard redirect cleanly to /."""
        for path in ("/fines", "/leaderboard"):
            res = await self.client.get(path, follow_redirects=False)
            self.assertIn(res.status_code, (301, 302, 307))
            self.assertEqual(res.headers.get("location"), "/")

    async def test_dorm_detail_api(self):
        """GET /api/dorms/{dorm_id} returns detailed schedule, leaderboard, and fines."""
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            response = await self.client.get(
                f"/api/dorms/{config.DEFAULT_GROUP_ID}",
                headers=self._auth_headers(config.ADMIN_ID),
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        self.assertEqual(data["dorm_id"], config.DEFAULT_GROUP_ID)
        self.assertEqual(data["fine_amount"], 100)
        self.assertIn("current_week", data)
        self.assertIn("schedule", data)
        self.assertIn("leaderboard", data)
        self.assertIn("fines", data)
        self.assertIn("history", data)

        # 4 weeks rotation preview check
        self.assertEqual(len(data["schedule"]), 4)
        week1 = data["schedule"][0]
        self.assertEqual(week1["week_number"], 1)
        self.assertTrue(week1["is_current"])

    async def test_default_dorm_api(self):
        """GET /api/dorms/default returns the active default dorm and subroutes."""
        headers = self._auth_headers(config.ADMIN_ID)
        res = await self.client.get("/api/dorms/default", headers=headers)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["dorm_id"], config.DEFAULT_GROUP_ID)
        self.assertIn("dorm_code", data)
        self.assertIn("current_week", data)

        # Sub-routes for default dorm
        sched = await self.client.get("/api/dorms/default/schedule", headers=headers)
        self.assertEqual(sched.status_code, 200)
        self.assertIsInstance(sched.json(), list)

        fines = await self.client.get("/api/dorms/default/fines", headers=headers)
        self.assertEqual(fines.status_code, 200)
        self.assertIsInstance(fines.json(), list)

        lead = await self.client.get("/api/dorms/default/leaderboard", headers=headers)
        self.assertEqual(lead.status_code, 200)
        self.assertIsInstance(lead.json(), list)

    async def test_dashboard_html_has_fallback_logic(self):
        """Verify dashboard frontend contains loadDefaultDorm and no blocking inline modal script."""
        resp = await self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("loadDefaultDorm", resp.text)
        self.assertIn("saved_dorm_code", resp.text)
        self.assertNotIn("if (!p.get('code') && !p.get('dorm'))", resp.text)

    async def test_dashboard_reflects_cleaning_approval_status(self):
        """Verify dashboard API and HTML reflect completed cleaning status and review."""
        dorm_id = config.DEFAULT_GROUP_ID
        active_dorms = await db.get_all_active_dorms()
        d = active_dorms[0]
        pairs = await db.get_dorm_pairs(dorm_id)
        members = await db.get_dorm_members(dorm_id)
        m_map = {m["user_id"]: m["name"] for m in members}

        from scheduler import get_dorm_week_info
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            week_info = get_dorm_week_info(d, pairs, m_map)
            await db.ensure_active_week(d, pairs, members, week_info)

            # Mark week photo submitted and approved
            await db.submit_photo(week_info.week_start, "photo_xyz123", week_info.cleaner1_id, dorm_id=dorm_id)
            await db.update_photo_status(
                week_info.week_start,
                status="approved",
                final_status="completed",
                dorm_id=dorm_id,
                rating=5,
                review_text="Sparkling clean! 5-star hotel standard."
            )

            res = await self.client.get(
                "/api/dorms/default",
                headers=self._auth_headers(config.ADMIN_ID),
            )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        cur = data["current_week"]
        self.assertEqual(cur["status_code"], "completed")
        self.assertEqual(cur["final_status"], "completed")
        self.assertEqual(cur["rating"], 5)
        self.assertEqual(cur["review_text"], "Sparkling clean! 5-star hotel standard.")
        self.assertIn("Cleaned & Approved (5★ Stars)", cur["duty_state"])
        self.assertTrue(cur["cleaned_at_display"])
        self.assertIn(cur["cleaned_at_display"], cur["duty_state"])

        # Verify HTML contains review banner and dynamic cleaner status logic
        html_resp = await self.client.get("/")
        self.assertEqual(html_resp.status_code, 200)
        self.assertIn("cleaning-review-banner", html_resp.text)
        self.assertIn("cleaning-review-stars", html_resp.text)
        self.assertIn("CLEANED ✓", html_resp.text)

    async def test_dorm_detail_not_found(self):
        """GET /api/dorms/{invalid_id} returns 404."""
        response = await self.client.get("/api/dorms/-999999999999")
        self.assertEqual(response.status_code, 404)
        response2 = await self.client.get("/api/dorms/INVALID-CODE-XYZ")
        self.assertEqual(response2.status_code, 404)
        events_404 = await self.client.get("/api/dorms/code/INVALID-CODE-XYZ/events")
        self.assertEqual(events_404.status_code, 404)

    async def test_dashboard_instant_approval_broadcast_and_nocache(self):
        """Approving notifies live SSE subscribers immediately and dashboard serves no-store headers."""
        import asyncio
        dorm_id = config.DEFAULT_GROUP_ID
        dorm = await db.get_dorm(dorm_id)
        pairs = await db.get_dorm_pairs(dorm_id)
        members = await db.get_dorm_members(dorm_id)
        m_map = {m["user_id"]: m["name"] for m in members}

        from scheduler import get_dorm_week_info
        with patch("config.get_current_date", return_value=date(2026, 11, 24)):
            week_info = get_dorm_week_info(dorm, pairs, m_map)
            await db.ensure_active_week(dorm, pairs, members, week_info)
            await db.submit_photo(week_info.week_start, "proof_live_1", week_info.cleaner1_id, dorm_id=dorm_id)

            loop = asyncio.get_running_loop()
            queue: asyncio.Queue = asyncio.Queue()
            entry = (loop, queue)
            with web._sse_lock:
                web._dorm_sse_subscribers.setdefault(dorm_id, set()).add(entry)
            try:
                reward = await db.approve_week_and_award_tokens(
                    week_info.week_start,
                    dorm_id=dorm_id,
                    rating=5,
                    review_text="Spotless!"
                )
                self.assertIsNotNone(reward)
                signal = await asyncio.wait_for(queue.get(), timeout=1.0)
                self.assertEqual(signal, "updated")
            finally:
                with web._sse_lock:
                    web._dorm_sse_subscribers.get(dorm_id, set()).discard(entry)

            res = await self.client.get(f"/api/dorms/code/{dorm['dorm_code']}")
            self.assertEqual(res.status_code, 200)
            self.assertIn("no-store", res.headers.get("cache-control", ""))
            self.assertEqual(res.json()["current_week"]["status_code"], "completed")

        html_resp = await self.client.get("/")
        self.assertIn("no-store", html_resp.headers.get("cache-control", ""))
        self.assertIn("subscribeDormEvents", html_resp.text)
        self.assertIn("EventSource", html_resp.text)

    async def test_public_bot_status_page_and_api_exclude_private_data(self):
        """GET /status, /bot-status, and /api/bot-status show non-private bot/dorm/AI/member metrics."""
        baseline = (await self.client.get("/api/bot-status")).json()["counts"]
        active_dorm_id = -100999888776
        secret_dorm_id = -100999888777
        secret_key = "AIzaSecretDormKey987654321"
        await db.create_or_update_dorm(
            dorm_id=active_dorm_id,
            admin_id=990010,
            dorm_name="Private Active Dorm",
            start_date="2026-12-07",
            status="active",
            dorm_code="DORM-ACTV-1111"
        )
        await db.add_dorm_member(active_dorm_id, 990010, "ActiveStudentOne", chat_id=990010, is_admin=1)
        await db.add_dorm_member(active_dorm_id, 990011, "ActiveStudentTwo")

        await db.create_or_update_dorm(
            dorm_id=secret_dorm_id,
            admin_id=990001,
            dorm_name="Super Private Dorm Name",
            start_date="2026-12-14",
            status="setup",
            dorm_code="DORM-PRIV-9999"
        )
        await db.add_dorm_member(secret_dorm_id, 990001, "SecretStudentName", is_admin=1)
        await db.set_dorm_ai_key(secret_dorm_id, secret_key)

        for page_path in ("/status", "/bot-status"):
            page_resp = await self.client.get(page_path)
            self.assertEqual(page_resp.status_code, 200)
            self.assertIn("text/html", page_resp.headers.get("content-type", ""))
            self.assertIn("no-store", page_resp.headers.get("cache-control", ""))
            self.assertIn("Dorm Inspector Bot Status", page_resp.text)
            self.assertIn("/api/bot-status", page_resp.text)
            self.assertNotIn('href="/admin"', page_resp.text)
            self.assertNotIn("Private Active Dorm", page_resp.text)
            self.assertNotIn("Super Private Dorm Name", page_resp.text)
            self.assertNotIn("SecretStudentName", page_resp.text)
            self.assertNotIn(secret_key, page_resp.text)

        # Verify /api/bot-status when server AI is unset (dorm AI key is set)
        with patch("services.ai_service.get_available_ai_providers", return_value=[]):
            api_resp = await self.client.get("/api/bot-status")
        self.assertEqual(api_resp.status_code, 200)
        self.assertIn("no-store", api_resp.headers.get("cache-control", ""))
        body = api_resp.text
        self.assertNotIn("Private Active Dorm", body)
        self.assertNotIn("Super Private Dorm Name", body)
        self.assertNotIn("DORM-ACTV-1111", body)
        self.assertNotIn("DORM-PRIV-9999", body)
        self.assertNotIn("ActiveStudentOne", body)
        self.assertNotIn("SecretStudentName", body)
        self.assertNotIn(secret_key, body)
        self.assertNotIn("990001", body)
        self.assertNotIn("990010", body)

        payload = api_resp.json()
        self.assertEqual(payload["status"], "online")
        self.assertEqual(payload["database"]["status"], "connected")
        self.assertTrue(payload["ai"]["configured"])
        self.assertFalse(payload["ai"]["server_ai_set"])
        self.assertEqual(payload["ai"]["dorm_ai_count"], 1)
        self.assertEqual(payload["counts"]["registered_dorms"], baseline["registered_dorms"] + 2)
        self.assertEqual(payload["counts"]["active_dorms"], baseline["active_dorms"] + 1)
        self.assertEqual(payload["counts"]["setup_dorms"], baseline["setup_dorms"] + 1)
        self.assertEqual(payload["counts"]["members"], baseline["members"] + 3)
        self.assertEqual(payload["counts"]["connected_members"], baseline["connected_members"] + 1)

        # Remove dorm AI key -> AI configured becomes False when env providers also empty
        await db.set_dorm_ai_key(secret_dorm_id, None)
        with patch("services.ai_service.get_available_ai_providers", return_value=[]):
            api_resp2 = await self.client.get("/api/bot-status")
        self.assertFalse(api_resp2.json()["ai"]["configured"])
        self.assertEqual(api_resp2.json()["ai"]["dorm_ai_count"], 0)

    async def test_admin_console_auth_and_platform_overview(self):
        """GET /admin and /api/admin/* enforce platform-admin auth and return complete dorm/user telemetry."""
        new_dorm_id = -100777666555
        secret_ai_key = "AIzaAdminOverviewHiddenKey123"
        await db.create_or_update_dorm(
            dorm_id=new_dorm_id,
            admin_id=555001,
            dorm_name="Abay Block 9",
            start_date="2026-12-14",
            status="setup",
            dorm_code="DORM-ABAY-2026",
        )
        await db.add_dorm_member(new_dorm_id, 555001, "AbayAdmin", chat_id=555001, username="abay_admin", is_admin=1)
        await db.add_dorm_member(new_dorm_id, 555002, "AbayMember", username="abay_member")
        await db.upsert_user(user_id=555099, name="SoloStarter", chat_id=555099, username="solo_starter")
        await db.set_dorm_ai_key(new_dorm_id, secret_ai_key)

        # 1. HTML shell loads with no-store headers and no pre-rendered private data
        admin_page = await self.client.get("/admin")
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn("text/html", admin_page.headers.get("content-type", ""))
        self.assertIn("no-store", admin_page.headers.get("cache-control", ""))
        self.assertIn("Dorm Inspector · Admin Console", admin_page.text)
        self.assertIn('id="admin-key-form" class="auth-box "', admin_page.text)
        self.assertNotIn("__ADMIN_KEY_", admin_page.text)
        self.assertNotIn("Abay Block 9", admin_page.text)
        self.assertNotIn("SoloStarter", admin_page.text)
        self.assertNotIn(secret_ai_key, admin_page.text)

        # 2. Unauthenticated overview request -> 401; session probe -> unauthenticated
        session_unauth = await self.client.get("/api/admin/session")
        self.assertEqual(session_unauth.status_code, 200)
        self.assertFalse(session_unauth.json()["authenticated"])
        self.assertFalse(session_unauth.json()["is_admin"])

        unauth_overview = await self.client.get("/api/admin/overview")
        self.assertEqual(unauth_overview.status_code, 401)

        # 3. Authenticated non-admin Telegram user -> 403 Forbidden
        non_admin_overview = await self.client.get(
            "/api/admin/overview",
            headers=self._auth_headers(555001),
        )
        self.assertEqual(non_admin_overview.status_code, 403)

        # 4. Fails closed if ADMIN_ID is unset (0), even when signed in as default admin ID
        with patch.object(config, "ADMIN_ID", 0):
            unset_admin_resp = await self.client.get(
                "/api/admin/overview",
                headers=self._auth_headers(6163528558),
            )
            self.assertEqual(unset_admin_resp.status_code, 403)

        # 5. Platform admin signed in via Telegram ADMIN_ID -> 200 with dorms, memberships, standalone DM users
        admin_overview = await self.client.get(
            "/api/admin/overview",
            headers=self._auth_headers(config.ADMIN_ID),
        )
        self.assertEqual(admin_overview.status_code, 200)
        self.assertNotIn(secret_ai_key, admin_overview.text)
        data = admin_overview.json()
        self.assertGreaterEqual(data["summary"]["total_dorms"], 2)
        self.assertGreaterEqual(data["summary"]["new_dorms_7d"], 1)
        self.assertEqual(data["summary"]["dm_only_users"], 1)

        abay = next((d for d in data["dorms"] if d["dorm_id"] == new_dorm_id), None)
        self.assertIsNotNone(abay)
        self.assertEqual(abay["dorm_name"], "Abay Block 9")
        self.assertEqual(abay["status"], "setup")
        self.assertTrue(abay["is_new"])
        self.assertTrue(abay["has_ai_key"])
        self.assertEqual(abay["member_count"], 2)
        self.assertEqual(abay["connected_members"], 1)
        self.assertEqual(abay["admin_name"], "AbayAdmin")
        self.assertEqual(abay["admin_username"], "abay_admin")

        standalone_ids = [u["user_id"] for u in data["standalone_users"]]
        self.assertIn(555099, standalone_ids)

        # 6. Neither WEB_ADMIN_KEY nor BOT_TOKEN set -> 503; BOT_TOKEN fallback -> works when WEB_ADMIN_KEY unset
        with patch.object(config, "WEB_ADMIN_KEY", ""), patch.object(config, "BOT_TOKEN", ""):
            disabled_session = await self.client.get("/api/admin/session")
            self.assertEqual(disabled_session.status_code, 200)
            self.assertFalse(disabled_session.json()["admin_key_enabled"])
            self.assertEqual(disabled_session.json()["admin_key_source"], "none")

            disabled_login = await self.client.post(
                "/api/admin/login",
                headers={"Origin": "http://test"},
                json={"access_key": "anything"},
            )
            self.assertEqual(disabled_login.status_code, 503)

        with patch.object(config, "WEB_ADMIN_KEY", ""), patch.object(config, "BOT_TOKEN", "FallbackBotToken:ABC"):
            fallback_session = await self.client.get("/api/admin/session")
            self.assertEqual(fallback_session.status_code, 200)
            self.assertTrue(fallback_session.json()["admin_key_enabled"])
            self.assertEqual(fallback_session.json()["admin_key_source"], "bot_token")

            bad_fallback = await self.client.post(
                "/api/admin/login",
                headers={"Origin": "http://test"},
                json={"access_key": "wrong-token"},
            )
            self.assertEqual(bad_fallback.status_code, 401)
            self.assertIn("Bot Token", bad_fallback.json()["detail"])

            good_fallback = await self.client.post(
                "/api/admin/login",
                headers={"Origin": "http://test"},
                json={"access_key": ' "FallbackBotToken:ABC" '},
            )
            self.assertEqual(good_fallback.status_code, 200)
            fallback_cookie = good_fallback.cookies.get(web.ADMIN_AUTH_COOKIE_NAME)
            self.assertTrue(fallback_cookie)

            fallback_overview = await self.client.get(
                "/api/admin/overview",
                headers={"Cookie": f"{web.ADMIN_AUTH_COOKIE_NAME}={fallback_cookie}"},
            )
            self.assertEqual(fallback_overview.status_code, 200)
            self.assertEqual(fallback_overview.json()["auth"]["method"], "admin_key")

        # 7. Dedicated WEB_ADMIN_KEY -> overrides BOT_TOKEN fallback and enforces same-origin & secret check
        with patch.object(config, "WEB_ADMIN_KEY", "SecretAdminPass123"), patch.object(config, "BOT_TOKEN", "FallbackBotToken:ABC"):
            dedicated_session = await self.client.get("/api/admin/session")
            self.assertEqual(dedicated_session.status_code, 200)
            self.assertEqual(dedicated_session.json()["admin_key_source"], "web_admin_key")

            cross_origin = await self.client.post(
                "/api/admin/login",
                headers={"Origin": "https://evil.example"},
                json={"access_key": "SecretAdminPass123"},
            )
            self.assertEqual(cross_origin.status_code, 403)

            rejected_bot_token = await self.client.post(
                "/api/admin/login",
                headers={"Origin": "http://test"},
                json={"access_key": "FallbackBotToken:ABC"},
            )
            self.assertEqual(rejected_bot_token.status_code, 401)

            bad_key = await self.client.post(
                "/api/admin/login",
                headers={"Origin": "http://test"},
                json={"access_key": "wrong-key"},
            )
            self.assertEqual(bad_key.status_code, 401)

            good_login = await self.client.post(
                "/api/admin/login",
                headers={"Origin": "http://test"},
                json={"access_key": "SecretAdminPass123"},
            )
            self.assertEqual(good_login.status_code, 200)
            cookie_val = good_login.cookies.get(web.ADMIN_AUTH_COOKIE_NAME)
            self.assertTrue(cookie_val)

            key_overview = await self.client.get(
                "/api/admin/overview",
                headers={"Cookie": f"{web.ADMIN_AUTH_COOKIE_NAME}={cookie_val}"},
            )
            self.assertEqual(key_overview.status_code, 200)
            self.assertEqual(key_overview.json()["auth"]["method"], "admin_key")

            logout_res = await self.client.post(
                "/api/admin/logout",
                headers={
                    "Origin": "http://test",
                    "Cookie": f"{web.ADMIN_AUTH_COOKIE_NAME}={cookie_val}",
                },
                json={},
            )
            self.assertEqual(logout_res.status_code, 200)
            self.assertFalse(logout_res.json()["is_admin"])

    async def test_status_portal_link_targets_code_entry(self):
        """Status and Admin portal links open /?portal=1 so users land on dorm code insertion."""
        status_res = await self.client.get("/status")
        self.assertEqual(status_res.status_code, 200)
        self.assertIn('href="/?portal=1"', status_res.text)

        admin_res = await self.client.get("/admin")
        self.assertEqual(admin_res.status_code, 200)
        self.assertIn('href="/?portal=1"', admin_res.text)

        dash_res = await self.client.get("/")
        self.assertEqual(dash_res.status_code, 200)
        self.assertIn("portalEntryRequested", dash_res.text)
        self.assertIn("openPortalModal(true, true)", dash_res.text)

    async def test_admin_dorm_management_actions(self):
        """Authenticated admin can rotate dorm code, clear fines, clear AI key, and delete dorms."""
        dorm_id = -100888777666
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=777001,
            dorm_name="Manageable Dorm",
            start_date="2026-12-14",
            status="active",
            dorm_code="DORM-OLD-9999",
        )
        await db.add_dorm_member(dorm_id, 777001, "Leader", chat_id=777001, is_admin=1)
        await db.add_dorm_member(dorm_id, 777002, "Mate", chat_id=777002)
        await db.set_dorm_ai_key(dorm_id, "AIzaManageableKey")
        await db.create_fines_for_week("2026-12-07", 777001, "Leader", 777002, "Mate", 50, dorm_id=dorm_id)

        # Unauthenticated / non-admin requests blocked
        unauth = await self.client.post(
            f"/api/admin/dorms/{dorm_id}/rotate-code",
            headers={"Origin": "http://test"},
            json={},
        )
        self.assertEqual(unauth.status_code, 401)

        non_admin = await self.client.delete(
            f"/api/admin/dorms/{dorm_id}",
            headers={"Origin": "http://test", **self._auth_headers(777001)},
        )
        self.assertEqual(non_admin.status_code, 403)

        admin_headers = {"Origin": "http://test", **self._auth_headers(config.ADMIN_ID)}

        # 1. Rotate dorm code
        rot = await self.client.post(f"/api/admin/dorms/{dorm_id}/rotate-code", headers=admin_headers, json={})
        self.assertEqual(rot.status_code, 200)
        new_code = rot.json()["dorm_code"]
        self.assertNotEqual(new_code, "DORM-OLD-9999")
        dorm_after_rot = await db.get_dorm(dorm_id)
        self.assertEqual(dorm_after_rot["dorm_code"], new_code)

        # 2. Clear AI key
        clear_ai = await self.client.post(f"/api/admin/dorms/{dorm_id}/clear-ai", headers=admin_headers, json={})
        self.assertEqual(clear_ai.status_code, 200)
        self.assertIsNone(await db.get_dorm_ai_key(dorm_id))

        # 3. Clear unpaid fines
        clear_fines = await self.client.post(f"/api/admin/dorms/{dorm_id}/clear-fines", headers=admin_headers, json={})
        self.assertEqual(clear_fines.status_code, 200)
        self.assertEqual(clear_fines.json()["cleared_count"], 2)
        self.assertEqual(await db.get_unpaid_fines_summary(dorm_id), [])

        # 4. Delete dorm cleanly without disturbing default dorm
        delete_res = await self.client.delete(f"/api/admin/dorms/{dorm_id}", headers=admin_headers)
        self.assertEqual(delete_res.status_code, 200)
        self.assertEqual(delete_res.json()["dorm_name"], "Manageable Dorm")
        self.assertIsNone(await db.get_dorm(dorm_id))
        self.assertIsNotNone(await db.get_dorm(config.DEFAULT_GROUP_ID))

    async def test_admin_delete_member_and_grouped_members_ui(self):
        """Admin page groups members by dorm and supports deleting dorm members and DM-only users."""
        admin_html = await self.client.get("/admin")
        self.assertEqual(admin_html.status_code, 200)
        self.assertIn('id="panel-members" class="group-stack hidden"', admin_html.text)
        self.assertIn("runMemberAction", admin_html.text)
        self.assertIn("Delete Dorm", admin_html.text)

        dorm_id = -100999888777
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=888001,
            dorm_name="Grouped Block",
            start_date="2026-12-14",
            status="active",
            dorm_code="DORM-GRP-8888",
        )
        await db.add_dorm_member(dorm_id, 888001, "AlphaAdmin", chat_id=888001, is_admin=1)
        await db.add_dorm_member(dorm_id, 888002, "BetaMember", chat_id=888002, is_admin=0)
        await db.upsert_user(888099, "StrayDMUser", chat_id=888099, username="stray_dm")

        # Unauthenticated / non-admin blocked from deleting members or standalone users
        unauth = await self.client.delete(
            f"/api/admin/dorms/{dorm_id}/members/888002",
            headers={"Origin": "http://test"},
        )
        self.assertEqual(unauth.status_code, 401)

        non_admin = await self.client.delete(
            f"/api/admin/dorms/{dorm_id}/members/888002",
            headers={"Origin": "http://test", **self._auth_headers(888001)},
        )
        self.assertEqual(non_admin.status_code, 403)

        admin_headers = {"Origin": "http://test", **self._auth_headers(config.ADMIN_ID)}

        # Cannot delete standalone user while they belong to a dorm -> 409
        conflict = await self.client.delete("/api/admin/users/888002", headers=admin_headers)
        self.assertEqual(conflict.status_code, 409)

        # Admin removes the dorm admin -> remaining member is promoted automatically
        del_member = await self.client.delete(
            f"/api/admin/dorms/{dorm_id}/members/888001",
            headers=admin_headers,
        )
        self.assertEqual(del_member.status_code, 200)
        self.assertEqual(del_member.json()["name"], "AlphaAdmin")

        remaining = await db.get_dorm_members(dorm_id)
        self.assertEqual([m["user_id"] for m in remaining], [888002])
        self.assertEqual(remaining[0]["is_admin"], 1)
        dorm_after = await db.get_dorm(dorm_id)
        self.assertEqual(dorm_after["admin_id"], 888002)

        # Removing nonexistent member returns 404
        missing_member = await self.client.delete(
            f"/api/admin/dorms/{dorm_id}/members/888001",
            headers=admin_headers,
        )
        self.assertEqual(missing_member.status_code, 404)

        # Admin deletes DM-only standalone user
        del_dm = await self.client.delete("/api/admin/users/888099", headers=admin_headers)
        self.assertEqual(del_dm.status_code, 200)
        overview = await self.client.get("/api/admin/overview", headers=admin_headers)
        self.assertNotIn(888099, [u["user_id"] for u in overview.json()["standalone_users"]])

    async def test_admin_announce_week_triggers_current_week_immediately(self):
        """Admin announce-week starts future-scheduled active dorm immediately and blocks duplicate sends."""
        from unittest.mock import AsyncMock

        dorm_id = -100112233445
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=99001,
            dorm_name="Upcoming Dorm",
            start_date="2026-12-21",
            status="active",
            dorm_code="DORM-ANNO-1234",
        )
        await db.add_dorm_member(dorm_id, 99001, "Alice", chat_id=99001, is_admin=1)
        await db.add_dorm_member(dorm_id, 99002, "Bob", chat_id=99002)
        await db.add_dorm_member(dorm_id, 99003, "Carol", chat_id=99003)
        await db.add_dorm_member(dorm_id, 99004, "Dan", chat_id=99004)
        await db.set_dorm_pairs(dorm_id, [(99001, 99002), (99003, 99004)])

        admin_headers = {"Origin": "http://test", **self._auth_headers(config.ADMIN_ID)}

        fake_bot = AsyncMock()
        orig_bot = getattr(web.app.state, "telegram_bot", None)
        web.app.state.telegram_bot = fake_bot
        try:
            with patch("config.get_current_date", return_value=date(2026, 12, 17)), \
                 patch("scheduler.post_group_announcement_safe", new_callable=AsyncMock, return_value=(True, "ok")) as mock_post:
                resp = await self.client.post(f"/api/admin/dorms/{dorm_id}/announce-week", headers=admin_headers, json={})
                self.assertEqual(resp.status_code, 200)
                self.assertIn("Week 1", resp.json()["detail"])
                mock_post.assert_awaited_once()
                self.assertIn("Alice & Bob", mock_post.call_args[0][3])

                # Calling again in same week returns 409 without reposting
                dup_resp = await self.client.post(f"/api/admin/dorms/{dorm_id}/announce-week", headers=admin_headers, json={})
                self.assertEqual(dup_resp.status_code, 409)
                self.assertEqual(mock_post.await_count, 1)
        finally:
            web.app.state.telegram_bot = orig_bot

    async def test_admin_broadcast_test_and_full_delivery(self):
        """Admin broadcast requires auth, supports admin test DM, and handles blocked users cleanly."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from telegram.error import Forbidden

        # 1. /admin page includes Broadcast tab & controls; API requires auth
        page = await self.client.get("/admin")
        self.assertEqual(page.status_code, 200)
        self.assertIn("One-Click Announcement Broadcast", page.text)

        unauth_csrf = await self.client.post("/api/admin/broadcast", json={"message": "hi", "audience": "both"})
        self.assertEqual(unauth_csrf.status_code, 403)
        unauth = await self.client.post(
            "/api/admin/broadcast",
            headers={"Origin": "http://test"},
            json={"message": "hi", "audience": "both"},
        )
        self.assertEqual(unauth.status_code, 401)

        dorm_id = -1005566778
        await db.create_or_update_dorm(
            dorm_id=dorm_id,
            admin_id=config.ADMIN_ID,
            dorm_name="Broadcast Dorm",
            status="active",
        )
        await db.add_dorm_member(dorm_id, config.ADMIN_ID, "Admin", chat_id=config.ADMIN_ID, is_admin=1)
        await db.add_dorm_member(dorm_id, 556677, "BlockedUser", chat_id=556677)
        await db.upsert_user(556688, "ActiveDM", chat_id=556688)

        admin_headers = {"Origin": "http://test", **self._auth_headers(config.ADMIN_ID)}

        async def fake_send_message(**kwargs):
            if kwargs.get("chat_id") == 556677:
                raise Forbidden("Forbidden: bot was blocked by the user")
            return MagicMock()

        fake_bot = MagicMock()
        fake_bot.send_message = AsyncMock(side_effect=fake_send_message)
        orig_bot = getattr(web.app.state, "telegram_bot", None)
        web.app.state.telegram_bot = fake_bot
        try:
            # 2. Test-only DM goes only to admin with channel button attached
            test_resp = await self.client.post(
                "/api/admin/broadcast",
                headers=admin_headers,
                json={"message": "Channel update", "audience": "both", "include_channel_button": True, "test_only": True},
            )
            self.assertEqual(test_resp.status_code, 200)
            self.assertEqual(fake_bot.send_message.await_count, 1)
            sent_call = fake_bot.send_message.call_args.kwargs
            self.assertEqual(sent_call["chat_id"], config.ADMIN_ID)
            self.assertEqual(sent_call["reply_markup"].inline_keyboard[0][0].url, "https://t.me/tinat_et")

            # 3. Full broadcast delivers to group + DMs and counts blocked user cleanly
            fake_bot.send_message.reset_mock()
            bcast_resp = await self.client.post(
                "/api/admin/broadcast",
                headers=admin_headers,
                json={"message": "Join our channel!", "audience": "both", "include_channel_button": True, "test_only": False},
            )
            self.assertEqual(bcast_resp.status_code, 200)
            self.assertTrue(bcast_resp.json()["started"])

            # Wait briefly for background broadcast task to finish
            for _ in range(40):
                st = await self.client.get("/api/admin/broadcast/status", headers=admin_headers)
                if not st.json().get("running"):
                    break
                await asyncio.sleep(0.05)

            st_data = (await self.client.get("/api/admin/broadcast/status", headers=admin_headers)).json()
            self.assertEqual(st_data["status"], "completed")
            self.assertEqual(st_data["blocked"], 1)
            self.assertGreaterEqual(st_data["sent"], 2)

            # 4. Standalone web process fallback: telegram_bot is None, BOT_TOKEN is set -> uses _HttpTelegramBot
            web.app.state.telegram_bot = None
            http_resp = MagicMock()
            http_resp.status_code = 200
            http_resp.json.return_value = {"ok": True, "result": {"message_id": 1}}
            mock_http_client = MagicMock()
            mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
            mock_http_client.__aexit__ = AsyncMock(return_value=None)
            mock_http_client.post = AsyncMock(return_value=http_resp)

            with patch.object(config, "BOT_TOKEN", "123456:StandaloneWebToken"), \
                 patch("web.httpx.AsyncClient", return_value=mock_http_client):
                standalone_headers = {"Origin": "http://test", **self._auth_headers(config.ADMIN_ID)}
                standalone_test = await self.client.post(
                    "/api/admin/broadcast",
                    headers=standalone_headers,
                    json={"message": "Standalone test", "audience": "dms", "include_channel_button": True, "test_only": True},
                )
            self.assertEqual(standalone_test.status_code, 200)
            mock_http_client.post.assert_awaited_once()
            self.assertIn("https://api.telegram.org/bot123456:StandaloneWebToken/sendMessage", mock_http_client.post.call_args.args[0])
        finally:
            web.app.state.telegram_bot = orig_bot

if __name__ == "__main__":
    unittest.main()
