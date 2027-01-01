"""
Dorm Inspector Bot - Main Entry Point (Universal Multi-Tenant Platform)
Manages weekly cleaning schedules, photo inspections, and fine tracking for university dorms across Ethiopia.
Supports multi-tenant operation where any dorm can onboard via /setup,
while maintaining 100% backward compatibility for single-dorm environments.
"""

import asyncio
import http.server
import logging
import os
import socketserver
import sys
import threading
import time

from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    Update,
)
from telegram.ext import Application, ApplicationBuilder, ContextTypes

import config
import db
from handlers import register_all_handlers
from scheduler import setup_scheduler

# ---------------------------------------------------------------------------
# Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - [%(name)s] - %(levelname)s - %(message)s",
    level=logging.INFO,
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
# Reduce excessive logging from httpx and telegram network calls
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.INFO)
logger = logging.getLogger("DormInspectorBot")

# ---------------------------------------------------------------------------
# Lightweight HTTP Health Check Server (for Cloud Deployment / Readiness Probes)
# ---------------------------------------------------------------------------
class HealthCheckHandler(http.server.BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status": "ok", "service": "dorm-inspector-bot"}\n')

    def log_message(self, format, *args):
        # Silence standard HTTP access logging to keep stdout clean
        pass

def start_health_server() -> None:
    """Start the live status dashboard and health check server on $PORT."""
    port_str = os.environ.get("PORT", "8000")
    try:
        port = int(port_str)
    except ValueError:
        port = 8000

    try:
        import web
        thread = threading.Thread(
            target=web.run_web_server,
            kwargs={"host": "0.0.0.0", "port": port},
            daemon=True
        )
        thread.start()
        logger.info("Live Status Dashboard & Health server listening on http://0.0.0.0:%d", port)
        return
    except Exception as e:
        logger.warning("Could not launch FastAPI web dashboard, falling back to basic server: %s", e)

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    try:
        server = ReusableTCPServer(("0.0.0.0", port), HealthCheckHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        logger.info("Health check server listening on 0.0.0.0:%d", port)
    except Exception as e:
        logger.warning("Could not start health check server on port %d: %s", port, e)

# ---------------------------------------------------------------------------
# Global Error Handler
# ---------------------------------------------------------------------------
async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log uncaught errors gracefully to prevent update processor disruptions."""
    logger.error("Global exception caught handling update: %s", context.error, exc_info=context.error)

# ---------------------------------------------------------------------------
# Startup Post-Init Hook
# ---------------------------------------------------------------------------
async def post_init(application: Application) -> None:
    """Run initial database setup and report platform status."""
    try:
        import web
        web.app.state.telegram_bot = application.bot
    except Exception as e:
        logger.warning("Could not expose Telegram bot to the dashboard review API: %s", e)

    logger.info("Initializing multi-tenant database...")
    await db.init_db()

    try:
        bot_info = await application.bot.get_me()
        if bot_info.username:
            config.BOT_USERNAME = bot_info.username
        logger.info("Bot authenticated successfully: @%s (ID: %s)", bot_info.username, bot_info.id)
    except Exception as e:
        logger.warning("Could not fetch bot information in post_init: %s", e)

    # Automatically seed the default dorm so it is always active
    try:
        await db.seed_default_dorm()
    except Exception as exc:
        logger.warning("Default dorm seeding skipped on startup due to error: %s", exc)

    # Revert the Dec 30-31 erroneous group-photo auto-approval for DORM-4WFA-TLDX and apologize once
    try:
        target_gid = -1002378440774
        target_week = "2026-12-28"
        reverted = await db.revert_erroneous_auto_approval(dorm_id=target_gid, week_start=target_week)
        apology_key = f"apology_sent_auto_approve_{target_gid}_{target_week}"
        if reverted and await db.get_setting(apology_key) != "1":
            cleaners_disp = " & ".join(reverted.get("cleaner_names") or ["Hassan", "Mintesnot"])
            approver_disp = reverted.get("approver_name") or "Dawit"
            tokens_rev = reverted.get("tokens_reverted") or 18
            week_num = reverted.get("week_number") or 6
            apology_msg = (
                f"🙏 **Correction & Apology (Week {week_num} Cleaning)**\n\n"
                f"Sorry everyone! Earlier the bot mistakenly treated an unrelated photo posted in this group chat as cleaning proof "
                f"and auto-marked **{cleaners_disp}** as completed before the Friday 8:00 PM deadline.\n\n"
                f"That false approval and the **+{tokens_rev} Tsidat tokens** each have been reverted, and the bugs are now fixed:\n"
                "• Casual photos posted in the group chat will no longer be picked up as cleaning proof.\n"
                "• Weeks will never be auto-completed before the Friday deadline + review window.\n\n"
                f"**Current Week {week_num} Status:** In progress until **Friday 8:00 PM** "
                f"(Cleaners: **{cleaners_disp}** | Approver: **{approver_disp}**). "
                "Please clean and submit your real photo privately in DM using `/done`."
            )
            from types import SimpleNamespace
            from scheduler import post_group_announcement_safe
            ok_sent, send_detail = await post_group_announcement_safe(
                SimpleNamespace(bot=application.bot),
                target_gid,
                reverted.get("topic_id"),
                apology_msg,
            )
            if ok_sent:
                await db.set_setting(apology_key, "1")
                logger.info("Sent correction & apology notice to dorm %s (%s).", target_gid, send_detail)
            else:
                logger.warning("Failed to send correction & apology notice to dorm %s: %s", target_gid, send_detail)
    except Exception as exc:
        logger.warning("Auto-approval recovery check failed: %s", exc)
    logger.info("Default Dorm Group ID: %s (Topic ID: %s)", config.GROUP_ID, config.TOPIC_ID if config.TOPIC_ID is not None else "None/General")
    logger.info("Default Admin User ID: %s", config.ADMIN_ID)

    active_dorms = await db.get_all_active_dorms()
    logger.info("Universal Multi-Tenant Platform active with %d registered dorm(s).", len(active_dorms))
    for d in active_dorms:
        logger.info("• Dorm: '%s' (ID: %s, Admin: %s, Fine: %s ETB, Status: %s)", d["dorm_name"], d["dorm_id"], d["admin_id"], d["fine_amount"], d["status"])

    logger.info("Timezone: %s", config.TIMEZONE)

    # Register official Telegram bot commands menu for groups and private chats
    try:
        group_commands = [
            BotCommand("status", "View current week duty and cleaners"),
            BotCommand("schedule", "View full rotation chore schedule"),
            BotCommand("approve", "Approve cleaning duty & award tokens (Approver/Admin)"),
            BotCommand("code", "Get your dorm access code and website link"),
            BotCommand("fines", "View unpaid fines summary"),
            BotCommand("pay", "Record a fine payment (Admin)"),
            BotCommand("members", "View list of registered roommates"),
            BotCommand("spin", "Randomly pick a roommate for a chore"),
            BotCommand("swap", "Request a one-week chore swap"),
            BotCommand("inspector", "Ask The Inspector AI any question"),
            BotCommand("setup", "Setup or reconfigure this dorm (Admin)"),
            BotCommand("settings", "Change interval, team size, fines, or invites (Admin)"),
            BotCommand("setapprover", "Assign this week's approver (Admin)"),
            BotCommand("setinterval", "Set cleaning interval (every 1-4 weeks, Admin)"),
            BotCommand("invite", "Invite/add a new roommate after launch (Admin)"),
            BotCommand("setmembers", "Set total roommate count during setup"),
            BotCommand("help", "View commands and cleaning rules"),
        ]
        await application.bot.set_my_commands(group_commands, scope=BotCommandScopeAllGroupChats())

        private_commands = [
            BotCommand("start", "Open main menu and dashboard"),
            BotCommand("name", "Set or update your display name"),
            BotCommand("status", "Check your cleaning duty status"),
            BotCommand("schedule", "View upcoming rotation schedule"),
            BotCommand("approve", "Approve cleaning duty & award tokens (Approver/Admin)"),
            BotCommand("fines", "View your unpaid fines"),
            BotCommand("done", "Submit photo proof (cleaners only)"),
            BotCommand("settings", "Change dorm interval, team size, fines, or invites (Admin)"),
            BotCommand("help", "View commands and guide"),
        ]
        await application.bot.set_my_commands(private_commands, scope=BotCommandScopeAllPrivateChats())
        logger.info("Bot commands registered with Telegram Bot API.")
    except Exception as e:
        logger.warning("Could not set bot commands: %s", e)

# ---------------------------------------------------------------------------
# Main Runner
# ---------------------------------------------------------------------------
def main() -> None:
    """Validate environment and run the bot application."""
    # 1. Start health check server immediately so container readiness probes succeed
    start_health_server()

    # 2. Check essential environment configuration
    if not config.BOT_TOKEN:
        logger.critical(
            "FATAL: Missing required environment variable BOT_TOKEN! "
            "Please configure it in your cloud platform dashboard or .env file."
        )
        logger.info("Health check server remains running to prevent container crash loops. Waiting for environment configuration...")
        while True:
            time.sleep(30)

    database = None
    if getattr(config, "DATABASE_URL", ""):
        import db
        for attempt in range(1, 4):
            try:
                if not db.is_postgres():
                    raise RuntimeError("PostgreSQL configuration was not activated.")
                database = db
                break
            except Exception as exc:
                if attempt >= 3:
                    logger.critical("FATAL: Persistent PostgreSQL database is unavailable: %s", exc)
                    raise
                logger.warning("PostgreSQL check attempt %d/3 failed (%s); retrying in 2s...", attempt, exc)
                time.sleep(2)

    if not config.GROUP_ID or not config.ADMIN_ID:
        logger.info("GROUP_ID or ADMIN_ID not set. Running in Universal Multi-Tenant mode. Dorms can onboard via /setup.")
    else:
        logger.info("Starting Dorm Inspector Bot with default group %s and %d pre-configured members...", config.GROUP_ID, len(config.MEMBERS))

    # Build the Application
    app = (
        ApplicationBuilder()
        .token(config.BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    # Register handlers
    register_all_handlers(app)

    # Register global error handler
    app.add_error_handler(global_error_handler)

    # Setup scheduled jobs
    setup_scheduler(app)

    # Start polling
    logger.info("Starting polling loop...")
    polling_lock = database.acquire_polling_lock() if database else None
    try:
        app.run_polling(drop_pending_updates=False)
    finally:
        if polling_lock is not None:
            database.release_polling_lock(polling_lock)

if __name__ == "__main__":
    main()
