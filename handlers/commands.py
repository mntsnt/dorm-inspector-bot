"""
General Commands & Interactive Navigation Handler (Multi-Tenant Platform)
Handles /start, /help, /status, /schedule, /fines, /history, /menu, /members,
plus interactive inline buttons and persistent mobile keyboard.
Seamlessly handles both group-scoped commands and private DM interactions.
"""

from datetime import date, datetime, timedelta
import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import db

logger = logging.getLogger(__name__)

def _dashboard_button(dorm_code: Optional[str]) -> Optional[InlineKeyboardButton]:
    url = config.get_dorm_dashboard_url(dorm_code)
    if not url:
        return None
    return InlineKeyboardButton("🌐 Open Dashboard", url=url, style="primary")

def _announcement_channel_button() -> Optional[InlineKeyboardButton]:
    url = (getattr(config, "ANNOUNCEMENT_CHANNEL_URL", "") or "https://t.me/tinat_et").strip()
    if not url:
        return None
    return InlineKeyboardButton("📢 Join Announcement Channel", url=url, style="primary")

async def check_member_permission(user_id: int, dorm_id: Optional[int] = None) -> bool:
    """Return True if user is a registered member of the target dorm (or any active dorm if dorm_id is None)."""
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    if dorm_id:
        member = await db.get_dorm_member(dorm_id, user_id)
        if member is not None:
            return True
        if dorm_id == default_gid and user_id == getattr(config, "ADMIN_ID", 6163528558):
            return True
        return False
    if user_id == getattr(config, "ADMIN_ID", 6163528558):
        return True
    user_dorms = await db.get_user_dorms(user_id)
    if user_dorms:
        return True
    if config.is_member(user_id):
        member = await db.get_dorm_member(default_gid, user_id)
        return member is not None
    return False

async def reject_non_member(update: Update) -> None:
    """Politely guide new students on how to set up their dorm or report pending setup."""
    msg = update.effective_message
    if not msg:
        return
    user = update.effective_user
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup"):
        group_dorm = await db.get_dorm(chat.id)
        if group_dorm:
            d_name = group_dorm.get("dorm_name") or "this dorm"
            if d_name == "__DORM_NAME_PENDING__":
                d_name = "this dorm"
            if group_dorm.get("status") == "active":
                await msg.reply_text(
                    f"👋 **{d_name}** is already set up and active!\n\n"
                    "Message me in DM with your dorm invite link or ask your dorm admin for the link so I can send your duty updates privately.",
                    parse_mode=ParseMode.MARKDOWN
                )
            else:
                await msg.reply_text(
                    f"⏳ **{d_name}** is currently in **setup mode**.\n\n"
                    "Ask the dorm admin to open `/setup` and finish launching the roster.",
                    parse_mode=ParseMode.MARKDOWN
                )
            return
    if user:
        pending_dorms = await db.get_user_dorms(user.id, include_setup=True)
        setup_dorm = next((d for d in pending_dorms if d.get("status") == "setup"), None)
        if setup_dorm:
            d_name = setup_dorm.get("dorm_name") or "Your Dorm"
            if d_name in ("__pending_dorm_name__", "__DORM_NAME_PENDING__"):
                d_name = "Your Dorm"
            await msg.reply_text(
                f"⏳ **{d_name}** is registered and currently in **setup mode**.\n\n"
                "Ask your dorm admin to tap **Launch when roster is ready** in `/setup` inside your dorm group once everyone has joined.",
                parse_mode=ParseMode.MARKDOWN
            )
            return
    channel_button = _announcement_channel_button()
    await msg.reply_text(
        "👋 **Hi! I am Dorm Inspector Bot.**\n\n"
        "I manage weekly cleaning schedules, photo inspections, and fines for university dorm rooms.\n\n"
        "To use me for your room:\n"
        "1. Add me to your dorm's Telegram group chat.\n"
        "2. Send `/setup` in that group.\n"
        "3. Your roommates can tap the join button to link up!",
        reply_markup=InlineKeyboardMarkup([[channel_button]]) if channel_button else None,
        parse_mode=ParseMode.MARKDOWN
    )

async def _resolve_user_dorm(user_id: int) -> Optional[Dict[str, Any]]:
    """Resolve a private-chat dorm only when membership, duty, or primary dorm identity is clear."""
    user_dorms = await db.get_user_dorms(user_id)
    if user_dorms:
        if len(user_dorms) > 1:
            from scheduler import get_dorm_week_info
            cleaner_dorms = []
            approver_dorms = []
            scheduled_dorms = []
            dorm_members_cache: Dict[int, List[Dict[str, Any]]] = {}
            for d in user_dorms:
                d_id = d["dorm_id"]
                pairs = await db.get_dorm_pairs(d_id)
                members = await db.get_dorm_members(d_id)
                dorm_members_cache[d_id] = members
                if pairs:
                    scheduled_dorms.append(d)
                m_map = {m["user_id"]: m["name"] for m in members}
                w_info = get_dorm_week_info(d, pairs, m_map)
                if not w_info or w_info.week_number < 1:
                    continue
                rec = await db.get_week(w_info.week_start, dorm_id=d_id)
                c_ids = (
                    [cid for cid in (rec["cleaner1_id"], rec.get("cleaner2_id", 0), rec.get("cleaner3_id", 0)) if cid]
                    if rec else w_info.cleaner_ids
                )
                is_open = (not rec) or (rec.get("final_status") == "pending")
                if is_open and user_id in c_ids:
                    cleaner_dorms.append(d)
                if rec and rec.get("final_status") == "pending" and rec.get("approver_id") == user_id:
                    approver_dorms.append(d)
            if len(cleaner_dorms) == 1:
                return cleaner_dorms[0]
            if not cleaner_dorms and len(approver_dorms) == 1:
                return approver_dorms[0]
            if len(scheduled_dorms) == 1:
                return scheduled_dorms[0]

            candidates = scheduled_dorms or user_dorms
            primary_ids = {
                gid for gid in (
                    getattr(config, "DEFAULT_GROUP_ID", 0),
                    getattr(config, "GROUP_ID", 0),
                    -1002378440774,
                )
                if gid
            }
            for d in candidates:
                if d["dorm_id"] in primary_ids:
                    return d

            mintesnot_dorms = []
            for d in candidates:
                members = dorm_members_cache.get(d["dorm_id"], [])
                has_mintesnot = any(
                    m.get("user_id") == 6163528558
                    or (m.get("name") or "").strip().lower() == "mintesnot"
                    for m in members
                )
                if has_mintesnot or d.get("dorm_name") == "Dorm Cleaning Schedule":
                    mintesnot_dorms.append((len(members), d["dorm_id"], d))
            if len(mintesnot_dorms) == 1:
                return mintesnot_dorms[0][2]
            if len(mintesnot_dorms) > 1:
                # Prefer the largest / original established Mintesnot dorm
                mintesnot_dorms.sort(key=lambda item: (-item[0], item[1]))
                return mintesnot_dorms[0][2]
            return None
        return user_dorms[0]
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    if user_id == getattr(config, "ADMIN_ID", 6163528558):
        dorm = await db.get_dorm(default_gid)
        if not dorm:
            await db.seed_default_dorm()
            dorm = await db.get_dorm(default_gid)
        return dorm
    if config.is_member(user_id):
        member = await db.get_dorm_member(default_gid, user_id)
        if member:
            return await db.get_dorm(default_gid)
    return None

async def _resolve_target_dorm(dorm_id: Optional[int] = None, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Reliably resolve the active dorm for a group chat or user command without cross-dorm leaks."""
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)

    if dorm_id is not None:
        dorm = await db.get_dorm(dorm_id)
        if dorm:
            return dorm
        if dorm_id in (default_gid, -2378440774, 2378440774):
            return await db.seed_default_dorm_for_group(dorm_id)
        return None

    if user_id is not None:
        return await _resolve_user_dorm(user_id)

    return None

# ---------------------------------------------------------------------------
# Keyboards & Navigation Builders
# ---------------------------------------------------------------------------
async def get_user_week_role(
    user_id: Optional[int], dorm_id: Optional[int] = None
) -> Tuple[bool, str, str]:
    """
    Determine whether user_id is an active cleaner for the current week.
    Returns: (is_cleaner, role_name, cleaners_display_str)
    """
    if not user_id:
        return False, "UNKNOWN", ""

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user_id)
    if not dorm:
        return False, "UNKNOWN", ""

    resolved_id = dorm["dorm_id"]
    pairs = await db.get_dorm_pairs(resolved_id)
    members = await db.get_dorm_members(resolved_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}

    if user_id not in members_by_id:
        cfg_m = getattr(config, "MEMBERS_BY_ID", {}).get(user_id)
        if cfg_m:
            members_by_id[user_id] = cfg_m.name

    from scheduler import get_dorm_week_info, get_effective_cleaners
    week_info = get_dorm_week_info(dorm, pairs, members_by_id)
    if not week_info or week_info.week_number < 1:
        return False, "NOT_STARTED", ""

    week_record = await db.get_week(week_info.week_start, dorm_id=resolved_id)
    cleaner_ids, _, cleaners_str, _ = get_effective_cleaners(week_info, week_record, members_by_id)

    if user_id in cleaner_ids:
        if week_record and (week_record.get("final_status") == "completed" or week_record.get("photo_status") == "approved"):
            return False, "CLEANER_DONE", cleaners_str
        return True, "CLEANER", cleaners_str

    if week_record and week_record.get("approver_id") == user_id:
        return False, "APPROVER", cleaners_str

    return False, "OFF_DUTY", cleaners_str

def get_main_menu_inline_keyboard(
    is_cleaner: bool = False,
    dorm_code: Optional[str] = None
) -> InlineKeyboardMarkup:
    """Main menu balanced grid with styled action and full-width website CTA."""
    dashboard_button = _dashboard_button(dorm_code)

    rows = [
        [
            InlineKeyboardButton("📋 Status", callback_data="menu_status"),
            InlineKeyboardButton("📅 Schedule", callback_data="menu_schedule"),
            InlineKeyboardButton("💸 Fines", callback_data="menu_fines"),
        ],
        [
            InlineKeyboardButton("📜 History", callback_data="menu_history"),
            InlineKeyboardButton("🪙 Tsidat", callback_data="menu_tsidat"),
            InlineKeyboardButton("🎲 Spin", callback_data="menu_spin"),
        ],
    ]
    if is_cleaner:
        rows.append([
            InlineKeyboardButton("🧼 Submit Cleaning", callback_data="menu_done", style="success"),
            InlineKeyboardButton("ℹ️ Help", callback_data="menu_help"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("ℹ️ Help", callback_data="menu_help"),
        ])
    channel_button = _announcement_channel_button()
    if channel_button:
        rows.append([channel_button])
    if dashboard_button:
        rows.append([dashboard_button])
    return InlineKeyboardMarkup(rows)

def get_reply_keyboard(is_cleaner: bool = False) -> ReplyKeyboardMarkup:
    """Persistent mobile bottom keyboard arranged cleanly in balanced rows."""
    if is_cleaner:
        rows = [
            [KeyboardButton("/status"), KeyboardButton("/schedule"), KeyboardButton("/fines")],
            [KeyboardButton("/submit", style="success"), KeyboardButton("/tokens"), KeyboardButton("/roulette")],
            [KeyboardButton("/history"), KeyboardButton("/code"), KeyboardButton("/menu", style="primary")],
        ]
    else:
        rows = [
            [KeyboardButton("/status"), KeyboardButton("/schedule"), KeyboardButton("/fines")],
            [KeyboardButton("/tokens"), KeyboardButton("/roulette"), KeyboardButton("/history")],
            [KeyboardButton("/code"), KeyboardButton("/help"), KeyboardButton("/menu", style="primary")],
        ]
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        is_persistent=True,
    )

async def get_dorm_main_menu_text(
    member_name: str,
    connected_info: Optional[str] = None,
    dorm: Optional[Dict[str, Any]] = None,
    is_cleaner: bool = False
) -> str:
    """Welcome and overview text for the main menu, dynamically scoped to the target dorm."""
    dorm_name = dorm.get("dorm_name") if dorm else None
    status_suffix = f"\n\nMembers connected: **{connected_info}**" if connected_info else ""
    dorm_prefix = f"**{dorm_name}**\n\n" if dorm_name else ""

    if not dorm:
        return (
            f"Hi **{member_name}**!\n\n"
            "Use the buttons below to check duty, fines, or rules."
        )

    dorm_id = dorm["dorm_id"]
    from scheduler import get_dorm_week_info, get_effective_cleaners
    pairs = await db.get_dorm_pairs(dorm_id)
    members = await db.get_dorm_members(dorm_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}
    interval_weeks = max(1, min(4, int(dorm.get("cycle_interval_weeks") or 1)))
    unit_title = "Cycle" if interval_weeks > 1 else "Week"
    unit_lower = "cycle" if interval_weeks > 1 else "week"

    current_date = config.get_current_date()
    week_info = get_dorm_week_info(dorm, pairs, members_by_id, target_date=current_date)

    if not week_info or not pairs:
        return (
            f"{dorm_prefix}Hi **{member_name}**!\n\n"
            f"Cleaning schedule is being configured.{status_suffix}\n\n"
            "Use the buttons below to check duty, fines, or rules."
        )

    if week_info.week_number < 1:
        first_cleaner_ids = [
            cid for cid in (
                pairs[0].get("cleaner1_id"),
                pairs[0].get("cleaner2_id"),
                pairs[0].get("cleaner3_id"),
            )
            if cid
        ]
        first_cleaners = " & ".join(
            members_by_id.get(cleaner_id, f"ID {cleaner_id}")
            for cleaner_id in first_cleaner_ids
        ) or "No cleaner assigned"
        first_label = "First cleaner" if len(first_cleaner_ids) == 1 else "First cleaners"
        start_date_str = dorm.get("start_date") or getattr(config, "START_DATE_STR", "2026-11-23")
        return (
            f"{dorm_prefix}Hi **{member_name}**!\n\n"
            f"{unit_title} 1 starts: Monday, {start_date_str}\n"
            f"{first_label}: **{first_cleaners}**{status_suffix}\n\n"
            "Use the buttons below to check duty, fines, or rules."
        )
    else:
        week_record = await db.get_week(week_info.week_start, dorm_id=dorm_id)
        eff_ids, _, cleaner_display, _ = get_effective_cleaners(week_info, week_record, members_by_id)
        is_solo = (len(eff_ids) == 1) or int(dorm.get("cleaners_per_week") or 2) == 1
        role_word = "cleaner" if is_solo else "cleaners"
        is_completed_duty = bool(week_record and (week_record.get("final_status") == "completed" or week_record.get("photo_status") == "approved"))
        if is_completed_duty:
            action_text = "check duty, fines, or schedule"
            status_note = f" (✅ Cleaned & Approved - done for the {unit_lower}!)"
        else:
            action_text = "submit cleaning" if is_cleaner else "check duty, fines, or schedule"
            status_note = ""
        return (
            f"{dorm_prefix}Hi **{member_name}**!\n\n"
            f"{unit_title} {week_info.week_number} {role_word}: **{cleaner_display}**{status_note}{status_suffix}\n\n"
            f"Use the buttons below to {action_text}."
        )

def get_main_menu_text(member_name: str, connected_info: Optional[str] = None, dorm_name: Optional[str] = None) -> str:
    """Overview text for main menu."""
    status_suffix = f"\n\nMembers connected: **{connected_info}**" if connected_info else ""
    dorm_prefix = f"**{dorm_name}**\n\n" if dorm_name else ""

    if not dorm_name or dorm_name == "Dorm Cleaning Schedule":
        current_date = config.get_current_date()
        week_info = config.get_week_info(current_date)
        if week_info.week_number < 1:
            first_cleaners = f"{config.PAIRS[0][0].name} & {config.PAIRS[0][1].name}"
            return (
                f"{dorm_prefix}Hi **{member_name}**!\n\n"
                f"Week 1 starts: Monday, {config.START_BASE_MONDAY.strftime('%b %d')}\n"
                f"First cleaners: **{first_cleaners}**{status_suffix}\n\n"
                "Use the buttons below to check duty, fines, or rules."
            )
        else:
            return (
                f"{dorm_prefix}Hi **{member_name}**!\n\n"
                f"Week {week_info.week_number} cleaners: **{week_info.cleaner1.name} & {week_info.cleaner2.name}**{status_suffix}\n\n"
                "Use the buttons below to check duty, fines, or submit cleaning."
            )
    return (
        f"{dorm_prefix}Hi **{member_name}**!{status_suffix}\n\n"
        "Use the buttons below to check duty, fines, or submit cleaning."
    )

# ---------------------------------------------------------------------------
# View Content Generators (Text + Navigation Buttons)
# ---------------------------------------------------------------------------
async def get_status_content(user_id: Optional[int] = None, dorm_id: Optional[int] = None) -> Tuple[str, InlineKeyboardMarkup]:
    """Generate status report text and navigation buttons."""
    fallback_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Schedule", callback_data="menu_schedule"),
            InlineKeyboardButton("Fines", callback_data="menu_fines"),
        ],
        [
            InlineKeyboardButton("Main Menu", callback_data="menu_home"),
        ]
    ])

    if user_id is not None and dorm_id is not None:
        member = await db.get_dorm_member(dorm_id, user_id)
        if not member:
            return "You are not a member of this dorm.", fallback_kb

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user_id)
    if not dorm:
        return "No active cleaning schedule found. Send /setup to configure your dorm.", fallback_kb

    resolved_id = dorm["dorm_id"]
    dorm_code = (dorm.get("dorm_code") or "").strip()
    dashboard_button = _dashboard_button(dorm_code)

    pairs = await db.get_dorm_pairs(resolved_id)
    members = await db.get_dorm_members(resolved_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}

    from scheduler import get_dorm_week_info, get_effective_cleaners
    week_info = get_dorm_week_info(dorm, pairs, members_by_id)

    week_record = await db.ensure_active_week(dorm, pairs, members, week_info) if (week_info and week_info.week_number >= 1) else None
    is_completed_duty = bool(week_record and (week_record.get("final_status") == "completed" or week_record.get("photo_status") == "approved"))
    eff_cleaner_ids, _, cleaner_display, _ = get_effective_cleaners(week_info, week_record, members_by_id)

    is_cleaner = False
    if user_id and week_info and week_info.week_number >= 1 and not is_completed_duty:
        is_cleaner = user_id in eff_cleaner_ids

    nav_row = [
        InlineKeyboardButton("📅 Schedule", callback_data="menu_schedule"),
        InlineKeyboardButton("🧼 Submit Cleaning", callback_data="menu_done", style="success")
        if is_cleaner else InlineKeyboardButton("💸 Fines", callback_data="menu_fines"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
    ]
    rows = [nav_row]
    channel_button = _announcement_channel_button()
    if channel_button:
        rows.append([channel_button])
    if dashboard_button:
        rows.append([dashboard_button])
    keyboard = InlineKeyboardMarkup(rows)

    if not week_info or week_info.week_number < 1:
        start_date = dorm.get("start_date", "Soon")
        first_cleaners = "Schedule not configured"
        interval_weeks = max(1, min(4, int(dorm.get("cycle_interval_weeks") or 1)))
        unit_title = "Cycle" if interval_weeks > 1 else "Week"
        first_ids = []
        if pairs:
            first_ids = [
                cid for cid in (
                    pairs[0].get("cleaner1_id"),
                    pairs[0].get("cleaner2_id"),
                    pairs[0].get("cleaner3_id"),
                )
                if cid
            ]
            first_cleaners = " & ".join(
                f"**{members_by_id.get(cid, f'ID {cid}')}**" for cid in first_ids
            ) or "Not yet assigned"
        first_label = "First cleaner" if len(first_ids) == 1 else "First cleaners"
        msg = (
            f"Cleaning has not started yet for **{dorm['dorm_name']}**.\n"
            f"🔑 **Dorm Code:** `{dorm_code or 'Unavailable'}`\n\n"
            f"Starts: {start_date} ({unit_title} every {interval_weeks} week{'s' if interval_weeks > 1 else ''})\n"
            f"{first_label}: {first_cleaners}"
        )
        return msg, keyboard

    if not week_record:
        week_record = await db.get_week(week_info.week_start, dorm_id=resolved_id)
    eff_ids, _, cleaner_display, _ = get_effective_cleaners(week_info, week_record, members_by_id)
    interval_weeks = max(1, min(4, int(dorm.get("cycle_interval_weeks") or getattr(week_info, "interval_weeks", 1) or 1)))
    is_solo = (len(eff_ids) == 1) or int(dorm.get("cleaners_per_week") or 2) == 1
    unit_title = "Cycle" if interval_weeks > 1 else "Week"
    unit_lower = "cycle" if interval_weeks > 1 else "week"
    cleaner_label = "Cleaner" if is_solo else "Cleaners"
    deadline_str = (
        f"Friday {week_info.friday_date.strftime('%b %d')} 8:00 PM"
        if interval_weeks > 1
        else "Friday 8:00 PM"
    )

    if week_record and week_record.get("approver_id"):
        approver_name = members_by_id.get(week_record["approver_id"], f"ID {week_record['approver_id']}")
    else:
        approver_name = "Not yet assigned"

    if not week_record:
        duty_state = f"In progress (deadline {deadline_str})."
    else:
        final_status = week_record.get("final_status", "pending")
        photo_status = week_record.get("photo_status", "none")
        check_sent = week_record.get("check_sent", 0)
        fine_amount = dorm.get("fine_amount", 100)

        rating = week_record.get("rating")
        review_text = week_record.get("review_text")
        rating_suffix = f" (⭐⭐⭐⭐⭐ 5/5 Stars)" if rating == 5 else (f" ({rating}★ Stars)" if rating else "")
        bonus = week_record.get("early_bonus", 0)
        cleaned_at = config.format_local_datetime(
            week_record.get("done_reported_at") or week_record.get("photo_submitted_at")
        )

        if final_status == "completed":
            when = f" at {cleaned_at}" if cleaned_at else ""
            bonus_text = f" +{bonus} early-cleaning bonus tokens." if bonus else ""
            duty_state = f"Cleaned{when} and approved{rating_suffix}.{bonus_text} Done for the {unit_lower}! No fines."
        elif final_status == "fined":
            fine_suffix = "ETB." if is_solo else "ETB total."
            duty_state = f"Not cleaned. Fined {fine_amount} {fine_suffix}"
        elif photo_status == "approved":
            when = f" at {cleaned_at}" if cleaned_at else ""
            duty_state = f"Cleaned{when}; photo approved."
        elif photo_status == "submitted":
            when = f" at {cleaned_at}" if cleaned_at else ""
            duty_state = f"Cleaned{when}; photo sent. Waiting for {approver_name} to approve."
        elif photo_status == "rejected":
            when = f" at {cleaned_at}" if cleaned_at else ""
            duty_state = f"Photo rejected. Clean again{when} and send a new photo."
        elif week_record.get("done_reported"):
            when = f" at {cleaned_at}" if cleaned_at else ""
            subject = "Cleaner" if is_solo else "Cleaners"
            duty_state = f"{subject} reported the room cleaned{when}. Waiting for photo."
        elif check_sent:
            check_label = f"End-of-{unit_lower}" if interval_weeks > 1 else "Friday"
            duty_state = f"{check_label} check in progress. Waiting for {approver_name}."
        else:
            duty_state = f"In progress (deadline {deadline_str})."

    msg = (
        f"**{dorm['dorm_name']}** — {unit_title} #{week_info.week_number} "
        f"({week_info.monday_date.strftime('%b %d')} – {week_info.friday_date.strftime('%b %d')})\n"
        f"🔑 **Dorm Code:** `{dorm_code or 'Unavailable'}`\n\n"
        f"{cleaner_label}: **{cleaner_display}**\n"
        f"Approver: **{approver_name}**\n"
        f"Status: {duty_state}"
    )
    return msg, keyboard

async def get_schedule_content(dorm_id: Optional[int] = None, user_id: Optional[int] = None) -> Tuple[str, InlineKeyboardMarkup]:
    """Generate 4-week schedule text and navigation buttons."""
    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user_id)

    if user_id is not None and dorm_id is not None:
        member = await db.get_dorm_member(dorm_id, user_id)
        if not member:
            return "You are not a member of this dorm.", _schedule_navigation_keyboard()

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user_id)
    if not dorm:
        return "No active cleaning schedule found. Send /setup to configure your dorm.", _schedule_navigation_keyboard()

    dashboard_button = _dashboard_button(dorm.get("dorm_code"))
    rows = [[
        InlineKeyboardButton("📋 Status", callback_data="menu_status"),
        InlineKeyboardButton("💸 Fines", callback_data="menu_fines"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
    ]]
    if dashboard_button:
        rows.append([dashboard_button])
    keyboard = InlineKeyboardMarkup(rows)

    resolved_id = dorm["dorm_id"]
    pairs = await db.get_dorm_pairs(resolved_id)
    members = await db.get_dorm_members(resolved_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}

    if not dorm or not pairs:
        return f"No schedule configured for {dorm['dorm_name'] if dorm else 'this dorm'}.", keyboard

    from scheduler import get_dorm_week_info, get_effective_cleaners
    today = config.get_current_date()
    current_monday = config.get_monday_of_week(today)

    start_date_str = dorm.get("start_date") or getattr(config, "START_DATE_STR", "2026-11-23")
    try:
        start_date_obj = datetime.strptime(start_date_str, "%Y-%m-%d").date()
    except Exception:
        start_date_obj = getattr(config, "START_BASE_MONDAY", date(2026, 11, 23))
    start_base_monday = config.get_monday_of_week(start_date_obj)
    interval_weeks = max(1, min(4, int(dorm.get("cycle_interval_weeks") or 1)))
    cur_info = get_dorm_week_info(dorm, pairs, members_by_id, target_date=today)
    anchor_monday = cur_info.monday_date if (cur_info and cur_info.week_number >= 1) else current_monday
    base_monday = max(anchor_monday, start_base_monday)

    title_suffix = f"Next 4 Cycles (every {interval_weeks} weeks)" if interval_weeks > 1 else "Next 4 Weeks"
    unit_title = "Cycle" if interval_weeks > 1 else "Week"
    lines = [f"**{dorm['dorm_name']}** — {title_suffix}:\n"]
    for i in range(4):
        target_monday = base_monday + timedelta(weeks=i * interval_weeks)
        w = get_dorm_week_info(dorm, pairs, members_by_id, target_date=target_monday)
        if w:
            is_current_cycle = bool(cur_info and cur_info.week_number >= 1 and w.week_start == cur_info.week_start)
            week_rec = await db.get_week(w.week_start, dorm_id=resolved_id) if is_current_cycle else None
            _, _, disp, _ = get_effective_cleaners(w, week_rec, members_by_id)
            if is_current_cycle:
                tag = " (This Cycle)" if interval_weeks > 1 else " (This Week)"
            elif i == 1 or (i == 0 and target_monday > current_monday and (target_monday - today).days <= interval_weeks * 7):
                tag = " (Upcoming)"
            else:
                tag = ""
            date_str = f"{w.monday_date.strftime('%b %d')} – {w.friday_date.strftime('%b %d')}"
            lines.append(f"• {unit_title} {w.week_number} ({date_str}){tag}: {disp}")

    return "\n".join(lines), keyboard

def _schedule_navigation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📋 Status", callback_data="menu_status"),
        InlineKeyboardButton("💸 Fines", callback_data="menu_fines"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
    ]])

async def get_fines_content(dorm_id: Optional[int] = None, user_id: Optional[int] = None) -> Tuple[str, InlineKeyboardMarkup]:
    """Generate unpaid fines ledger text and navigation buttons."""
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📅 Schedule", callback_data="menu_schedule"),
        InlineKeyboardButton("📜 History", callback_data="menu_history"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
    ]])

    if user_id is not None and dorm_id is not None:
        member = await db.get_dorm_member(dorm_id, user_id)
        if not member:
            return "You are not a member of this dorm.", keyboard

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user_id)
    if not dorm:
        return "No active cleaning schedule found. Send /setup to configure your dorm.", keyboard

    resolved_id = dorm["dorm_id"]
    unpaid_summary = await db.get_unpaid_fines_summary(dorm_id=resolved_id)

    prefix = f"**{dorm['dorm_name']}** — " if dorm else ""

    if not unpaid_summary:
        msg = f"{prefix}No unpaid fines! Everyone is clean. 🎉"
        return msg, keyboard

    lines = [f"{prefix}Unpaid Fines:\n"]
    total_ledger = 0
    for entry in unpaid_summary:
        amount = entry["total_unpaid"]
        name = entry["user_name"]
        total_ledger += amount
        lines.append(f"• **{name}**: {amount} ETB")

    lines.append(f"\nTotal: {total_ledger} ETB")
    return "\n".join(lines), keyboard

async def get_history_content(dorm_id: Optional[int] = None, user_id: Optional[int] = None) -> Tuple[str, InlineKeyboardMarkup]:
    """Generate past 8 weeks history text and navigation buttons."""
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("💸 Fines", callback_data="menu_fines"),
        InlineKeyboardButton("ℹ️ Help", callback_data="menu_help"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
    ]])

    if user_id is not None and dorm_id is not None:
        member = await db.get_dorm_member(dorm_id, user_id)
        if not member:
            return "You are not a member of this dorm.", keyboard

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user_id)
    if not dorm:
        return "No active cleaning schedule found. Send /setup to configure your dorm.", keyboard

    resolved_id = dorm["dorm_id"]
    members = await db.get_dorm_members(resolved_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}

    records = await db.get_history(limit=8, dorm_id=resolved_id)
    prefix = f"**{dorm['dorm_name']}** — " if dorm else ""

    if not records:
        msg = f"{prefix}No history yet."
        return msg, keyboard

    lines = [f"{prefix}Past Weeks:\n"]
    for r in records:
        w_start = r["week_start"]
        c1_name = members_by_id.get(r["cleaner1_id"], f"ID {r['cleaner1_id']}")
        cleaner_names = [c1_name]
        if r.get("cleaner2_id"):
            cleaner_names.append(members_by_id.get(r["cleaner2_id"], f"ID {r['cleaner2_id']}"))
        if r.get("cleaner3_id"):
            cleaner_names.append(members_by_id.get(r["cleaner3_id"], f"ID {r['cleaner3_id']}"))
        f_status = r.get("final_status", "pending")
        rating = r.get("rating")
        stars_badge = f" ({rating}★)" if rating else ""
        if f_status == "completed":
            badge = f"Cleaned{stars_badge}"
        elif f_status == "fined":
            badge = "Fined"
        else:
            badge = "Pending"

        lines.append(f"• Week {r['week_number']} ({w_start}): {' & '.join(cleaner_names)} — {badge}")

    return "\n".join(lines), keyboard

def get_help_content() -> Tuple[str, InlineKeyboardMarkup]:
    """Generate user guide text and navigation buttons."""
    rows = [[
        InlineKeyboardButton("📜 History", callback_data="menu_history"),
        InlineKeyboardButton("📋 Status", callback_data="menu_status"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
    ]]
    channel_button = _announcement_channel_button()
    if channel_button:
        rows.append([channel_button])
    keyboard = InlineKeyboardMarkup(rows)

    help_text = (
        "**Dorm Inspector Guide**\n\n"
        "• **Mon 8 AM**: Duty announced. Cleaners clean & send photo in DM.\n"
        "• **Review**: Approver rates 1-5 stars; cleaners earn Tsidat tokens.\n"
        "• **Fri 8 PM**: Check time. Cleaners confirm; uncleaned rooms get fined.\n\n"
        "**Commands:**\n"
        "/status • /schedule • /fines • /tsidat • /approve • /spin <reason> • /swap <name> • /settings • /inspector • `/ai_status`"
    )
    return help_text, keyboard

async def get_done_content(user_id: int, dorm_id: Optional[int] = None, is_solo: bool = False) -> Tuple[str, InlineKeyboardMarkup]:
    """Generate cleaning submission instruction text."""
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📋 Status", callback_data="menu_status"),
        InlineKeyboardButton("📅 Schedule", callback_data="menu_schedule"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
    ]])

    if is_solo:
        step1 = "1. Clean the dorm room."
        step2 = "2. Send /done or click 'I cleaned' in the cycle announcement."
    else:
        step1 = "1. Clean the dorm room with your partner."
        step2 = "2. Send /done or click 'We cleaned' in the cycle announcement."

    msg = (
        "To submit cleaning duty:\n\n"
        f"{step1}\n"
        f"{step2}\n"
        "3. Send a photo of the cleaned room directly in this chat.\n"
        "4. The approver will review and confirm!"
    )
    return msg, keyboard

async def get_tsidat_content(dorm_id: Optional[int] = None, user_id: Optional[int] = None) -> Tuple[str, InlineKeyboardMarkup]:
    """Generate Tsidat token leaderboard text and navigation buttons."""
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📋 Status", callback_data="menu_status"),
            InlineKeyboardButton("📅 Schedule", callback_data="menu_schedule"),
            InlineKeyboardButton("🎲 Roulette", callback_data="menu_spin"),
        ],
        [
            InlineKeyboardButton("🏠 Main Menu", callback_data="menu_home"),
        ]
    ])

    if user_id is not None and dorm_id is not None:
        member = await db.get_dorm_member(dorm_id, user_id)
        if not member:
            return "You are not a member of this dorm.", keyboard

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user_id)
    if not dorm:
        return "No active cleaning schedule found. Send /setup to configure your dorm.", keyboard

    resolved_id = dorm["dorm_id"]
    leaderboard = await db.get_tsidat_leaderboard(resolved_id)
    d_name = dorm.get("dorm_name") or "Dorm Cleaning Schedule"
    medals = ["🥇", "🥈", "🥉"]

    lines = [f"🪙 **{d_name} — Tsidat Leaderboard**\n"]
    if not leaderboard:
        lines.append("No Tsidat tokens awarded yet.")
    else:
        for idx, entry in enumerate(leaderboard):
            rank_icon = medals[idx] if idx < len(medals) else "•"
            bal = entry.get("tsidat_balance", 0)
            lines.append(f"{rank_icon} **{entry['name']}**: {bal} Tsidat")

    lines.append(
        "\nEarn Tsidat tokens by cleaning on schedule and completing inspections."
    )
    return "\n".join(lines), keyboard

# ---------------------------------------------------------------------------
# Command Handlers
# ---------------------------------------------------------------------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start command (including join deep-links and main menu presentation)."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    # Check for deep-link parameter: /start join_<param> or /start submit
    if context.args and len(context.args) > 0:
        arg = context.args[0]
        if arg == "submit" and chat.type == "private":
            target_dorm = await _resolve_user_dorm(user.id)
            if not target_dorm:
                await reject_non_member(update)
                return
            is_cleaner, role_code, cleaners_str = await get_user_week_role(user.id, dorm_id=target_dorm["dorm_id"])
            if not is_cleaner:
                if role_code == "CLEANER_DONE":
                    await update.effective_message.reply_text("✅ This cycle's cleaning has already been approved!")
                elif role_code == "NOT_STARTED":
                    await update.effective_message.reply_text("⏳ Your dorm cleaning schedule hasn't started yet.")
                else:
                    is_solo = int(target_dorm.get("cleaners_per_week") or 2) == 1 or (cleaners_str and "&" not in cleaners_str and "," not in cleaners_str)
                    label = "cleaner is" if is_solo else "cleaners are"
                    note = f" Current {label} **{cleaners_str}**." if cleaners_str else ""
                    await update.effective_message.reply_text(
                        f"ℹ️ You are not on cleaning duty right now.{note}",
                        parse_mode=ParseMode.MARKDOWN
                    )
                return
            from handlers.cleaning import handle_cleaner_done
            await handle_cleaner_done(update, context, user.id, dorm_id=target_dorm["dorm_id"])
            return

        if arg.startswith("join_"):
            param = arg.replace("join_", "")
            # Telegram supergroups have negative IDs, encoded as abs(group_id)
            try:
                target_dorm_id = -int(param) if not param.startswith("-") else int(param)
            except ValueError:
                target_dorm_id = 0

            dorm = await db.get_dorm(target_dorm_id)
            if not dorm:
                try:
                    target_dorm_id = int(param)
                    dorm = await db.get_dorm(target_dorm_id)
                except ValueError:
                    dorm = None

            if dorm:
                existing_member = await db.get_dorm_member(dorm["dorm_id"], user.id)
                late_join_open = (
                    await db.is_dorm_late_join_open(dorm["dorm_id"])
                    if (dorm.get("status") == "active" and not existing_member)
                    else False
                )
                if (
                    dorm.get("status") not in ("setup", "active")
                    or (
                        dorm.get("status") == "active"
                        and dorm.get("expected_members")
                        and not existing_member
                        and not late_join_open
                    )
                ):
                    await update.effective_message.reply_text(
                        f"Registration for {dorm['dorm_name']} is closed. "
                        "Contact the dorm admin if you need them to open /invite."
                    )
                    return

                member_name = (
                    existing_member.get("name")
                    if existing_member
                    else user.first_name or user.username or f"User {user.id}"
                )
                success, msg = await db.add_dorm_member(
                    dorm_id=dorm["dorm_id"],
                    user_id=user.id,
                    name=member_name,
                    chat_id=chat.id,
                    username=user.username,
                    is_admin=1 if user.id == dorm["admin_id"] else 0
                )
                if not success:
                    await update.effective_message.reply_text(
                        f"⚠️ **Cannot join {dorm['dorm_name']}**\n\n"
                        f"{msg}\n\n"
                        "A student can only belong to one dorm at a time. "
                        "To join this dorm, you must first leave your current dorm using `/leave`.",
                        parse_mode=ParseMode.MARKDOWN
                    )
                    return

                await db.sync_telegram_profile(
                    user_id=user.id,
                    fallback_name=member_name,
                    chat_id=chat.id,
                    username=user.username
                )
                logger.info("User %s (%s) joined dorm %s via deep-link", member_name, user.id, dorm["dorm_id"])

                if not existing_member and dorm.get("status") == "active":
                    try:
                        await db.rebalance_dorm_pairs_for_new_member(dorm["dorm_id"], user.id)
                        await context.bot.send_message(
                            chat_id=dorm["dorm_id"],
                            message_thread_id=dorm.get("topic_id") or None,
                            text=(
                                f"👋 **{member_name}** joined **{dorm['dorm_name']}**!\n"
                                "Upcoming rotation slots have been updated automatically without altering past or active cycles, tokens, or fines."
                            ),
                            parse_mode=ParseMode.MARKDOWN,
                        )
                    except Exception as e:
                        logger.warning("Could not rebalance or announce late join for dorm %s: %s", dorm["dorm_id"], e)

                has_history = await db.dorm_has_history(dorm["dorm_id"])
                if not existing_member and not has_history and dorm.get("status") != "active":
                    connected_count, member_count, _, _ = await db.get_connection_status(dorm["dorm_id"])
                    expected_members = dorm.get("expected_members")
                    if expected_members and dorm.get("status") == "setup":
                        if connected_count == expected_members and member_count == expected_members:
                            join_notice = None
                        else:
                            join_notice = (
                                f"👤 **{member_name}** joined "
                                f"({connected_count}/{expected_members} connected)."
                            )
                    elif member_count >= 2 and connected_count >= member_count:
                        join_notice = None
                    else:
                        join_notice = f"👤 **{member_name}** just joined the dorm!"
                    if join_notice:
                        try:
                            await context.bot.send_message(
                                chat_id=dorm["dorm_id"],
                                message_thread_id=dorm.get("topic_id"),
                                text=join_notice,
                                parse_mode=ParseMode.MARKDOWN
                            )
                        except Exception as e:
                            logger.warning("Could not ping dorm group %s on member join: %s", dorm["dorm_id"], e)

                default_gid = getattr(config, "DEFAULT_GROUP_ID", 0) or getattr(config, "GROUP_ID", 0) or -1002378440774
                is_our_dorm = (
                    dorm["dorm_id"] in (default_gid, getattr(config, "GROUP_ID", 0))
                    or config.is_member(user.id)
                )
                name_confirmed = await db.get_setting(f"name_confirmed_{user.id}")
                is_active_existing = bool(
                    existing_member
                    and (dorm.get("status") == "active" or has_history)
                    and context.user_data.get("awaiting_name") != dorm["dorm_id"]
                )

                if is_our_dorm or name_confirmed or is_active_existing:
                    context.user_data.pop("awaiting_name", None)
                    welcome_dm = (
                        f"🎉 **{'Welcome back to' if existing_member else 'Welcome to'} {dorm['dorm_name']}!**\n\n"
                        "You are registered in the dorm cleaning schedule.\n"
                        "You will receive duty announcements, reminders, and verification prompts here in DM.\n\n"
                        "Tap below to see your dorm's status."
                    )
                else:
                    context.user_data["awaiting_name"] = dorm["dorm_id"]
                    welcome_dm = (
                        f"🎉 **You successfully joined {dorm['dorm_name']}!**\n\n"
                        "👤 **What is your name?**\n"
                        "Please reply with your real name (e.g. *Nahom* or *Bilisuma*) or send `/name <your_name>` "
                        "so your roommates and the inspector recognize you on the chore schedule and leaderboard.\n\n"
                        "You will receive duty announcements, reminders, and verification prompts here in DM."
                    )
                is_cleaner, _, _ = await get_user_week_role(user.id, dorm_id=dorm["dorm_id"])
                code = dorm.get("dorm_code")
                await update.effective_message.reply_text(
                    welcome_dm,
                    reply_markup=get_reply_keyboard(is_cleaner=is_cleaner),
                    parse_mode=ParseMode.MARKDOWN
                )
                await update.effective_message.reply_text(
                    "Main Menu:",
                    reply_markup=get_main_menu_inline_keyboard(is_cleaner=is_cleaner, dorm_code=code),
                    parse_mode=ParseMode.MARKDOWN
                )
                return

    # Auto-claim placeholder member if first name, username, or arg matches (e.g. Bilisuma with placeholder ID 111111111)
    if not await check_member_permission(user.id):
        user_dorms = await db.get_user_dorms(user.id)
        default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
        if not (user_dorms and any(d["dorm_id"] != default_gid for d in user_dorms)):
            fname = (user.first_name or "").strip().lower()
            uname = (user.username or "").strip().lower()
            for m in getattr(config, "MEMBERS", []):
                if m.user_id == 111111111:
                    m_name = m.name.strip().lower()
                    is_claim_arg = (
                        context.args
                        and len(context.args) > 0
                        and context.args[0].lower() in (f"claim_{m_name}", m_name)
                    )
                    if m_name in (fname, uname) or is_claim_arg:
                        logger.info("Auto-linking placeholder member %s to user ID %s", m.name, user.id)
                        config.update_member_id(m.name, user.id)
                        await db.update_member_id_in_db(old_id=m.user_id, new_id=user.id)
                        break

    # Normal /start verification
    if not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    member_name = user.first_name
    conn_str = None
    target_dorm = None

    if chat.type == "private":
        target_dorm = await _resolve_user_dorm(user.id)
        if not target_dorm:
            user_dorms = await db.get_user_dorms(user.id)
            if len(user_dorms) > 1:
                await update.effective_message.reply_text(
                    "You are registered in multiple dorms, and I can't determine which one to open. "
                    "Send /start in the dorm group you want to open."
                )
            else:
                await reject_non_member(update)
            return
        dorm_id = target_dorm["dorm_id"]

        # Look up member name and prior DM connection state from DB
        db_member = await db.get_dorm_member(dorm_id, user.id)
        if db_member:
            member_name = db_member["name"]
        prior_chat_id = (db_member or {}).get("chat_id") or await db.get_user_chat_id(user.id)
        was_already_connected = bool(prior_chat_id and prior_chat_id > 0)

        await db.upsert_user(
            user_id=user.id,
            name=member_name,
            chat_id=chat.id,
            username=user.username
        )

        connected_count, total_count, connected_members, pending_members = await db.get_connection_status(dorm_id)
        conn_str = f"{connected_count}/{total_count}"
        has_history = await db.dorm_has_history(dorm_id)

        # Celebrate "all roommates connected" only during initial onboarding, never for already-running dorms
        should_announce_all = (not was_already_connected) or (target_dorm.get("status") == "setup")
        expected_members = target_dorm.get("expected_members") if target_dorm else None
        if target_dorm and target_dorm.get("status") == "setup":
            all_expected_connected = (
                expected_members is not None
                and total_count == expected_members
                and connected_count == expected_members
            )
        else:
            all_expected_connected = should_announce_all and total_count >= 2 and connected_count >= total_count

        if all_expected_connected:
            announced_key = f"all_connected_{dorm_id}_{expected_members or total_count}"
            already_announced = (
                has_history
                or bool(await db.get_setting(f"all_connected_{dorm_id}"))
                or bool(await db.get_setting(announced_key))
            )
            if has_history and not await db.get_setting(announced_key):
                await db.set_setting(announced_key, "1")
                await db.set_setting(f"all_connected_{dorm_id}", "1")
            elif not already_announced:
                await db.set_setting(announced_key, "1")
                await db.set_setting(f"all_connected_{dorm_id}", "1")
                d_name = target_dorm["dorm_name"] if target_dorm else "Dorm"
                topic_id = target_dorm.get("topic_id") if target_dorm else getattr(config, "TOPIC_ID", None)
                group_text = (
                    f"🎉 **All {total_count} roommates in {d_name} are now connected!**\n\n"
                    "Everyone has linked to the bot. Dorm Inspector is fully operational.\n\n"
                    "Let's keep the dorm clean!"
                )
                welcome_meme = config.get_meme_file("welcome")
                try:
                    if welcome_meme:
                        with open(welcome_meme, "rb") as photo:
                            await context.bot.send_photo(
                                chat_id=dorm_id,
                                message_thread_id=topic_id,
                                photo=photo,
                                caption=group_text,
                                parse_mode=ParseMode.MARKDOWN
                            )
                    else:
                        await context.bot.send_message(
                            chat_id=dorm_id,
                            message_thread_id=topic_id,
                            text=group_text,
                            parse_mode=ParseMode.MARKDOWN
                        )
                except Exception as e:
                    logger.error("Failed to post all-connected celebration to group: %s", e)

        target_dorm_id = target_dorm["dorm_id"] if target_dorm else None
        is_cleaner, _, _ = await get_user_week_role(user.id, dorm_id=target_dorm_id)
        dorm_code = target_dorm.get("dorm_code") if target_dorm else None

        welcome_text = await get_dorm_main_menu_text(member_name, connected_info=conn_str, dorm=target_dorm, is_cleaner=is_cleaner)
        inline_markup = get_main_menu_inline_keyboard(is_cleaner=is_cleaner, dorm_code=dorm_code)
        persistent_reply_kb = get_reply_keyboard(is_cleaner=is_cleaner)

        is_active_member = bool(target_dorm and (target_dorm.get("status") == "active" or has_history) and db_member)
        show_first_welcome_meme = not (was_already_connected or has_history or is_active_member)
        welcome_meme = config.get_meme_file("welcome") if show_first_welcome_meme else None
        if welcome_meme:
            try:
                with open(welcome_meme, "rb") as photo:
                    await update.effective_message.reply_photo(
                        photo=photo,
                        caption=f"Welcome, {member_name}!",
                        reply_markup=persistent_reply_kb,
                        parse_mode=ParseMode.MARKDOWN
                    )
            except Exception as e:
                logger.warning("Could not send welcome meme: %s", e)
        else:
            try:
                await update.effective_message.reply_text(
                    "🎛️ Navigation keyboard ready below.",
                    reply_markup=persistent_reply_kb
                )
            except Exception as e:
                logger.warning("Could not send reply keyboard: %s", e)

        await update.effective_message.reply_text(welcome_text, reply_markup=inline_markup, parse_mode=ParseMode.MARKDOWN)

        default_gid = getattr(config, "DEFAULT_GROUP_ID", 0) or getattr(config, "GROUP_ID", 0) or -1002378440774
        is_our_dorm = (
            target_dorm_id in (default_gid, getattr(config, "GROUP_ID", 0))
            or config.is_member(user.id)
        )

        name_confirmed = await db.get_setting(f"name_confirmed_{user.id}")
        is_setname_arg = context.args and len(context.args) > 0 and context.args[0].lower() in ("setname", "name")

        # Active dorm members and already-connected members should never be re-prompted as first-time joiners.
        if is_setname_arg or (not is_our_dorm and not name_confirmed and not is_active_member and not was_already_connected):
            context.user_data["awaiting_name"] = dorm_id
            name_prompt = (
                f"👤 **What is your name?**\n\n"
                f"Currently your name is listed as **{member_name}**.\n"
                f"Please reply with your real name (e.g. *Nahom* or *Bilisuma*) or type `/name <your_name>` "
                f"so your roommates can easily recognize you on the chore schedule."
            )
            await update.effective_message.reply_text(name_prompt, parse_mode=ParseMode.MARKDOWN)
        else:
            context.user_data.pop("awaiting_name", None)

        # If this user is the assigned approver for an active cycle with a pending submitted photo,
        # deliver the review card in DM so they can tap Approve/Reject immediately.
        try:
            if target_dorm and target_dorm.get("status") == "active":
                pairs = await db.get_dorm_pairs(dorm_id)
                members = await db.get_dorm_members(dorm_id)
                members_by_id = {m["user_id"]: m["name"] for m in members}
                from scheduler import get_dorm_week_info, get_effective_cleaners
                wk_info = get_dorm_week_info(target_dorm, pairs, members_by_id)
                if wk_info and wk_info.week_number >= 1:
                    wk_rec = await db.get_week(wk_info.week_start, dorm_id=dorm_id)
                    if (
                        wk_rec
                        and wk_rec.get("approver_id") == user.id
                        and wk_rec.get("final_status") == "pending"
                        and wk_rec.get("photo_status") == "submitted"
                        and wk_rec.get("photo_file_id")
                    ):
                        _, _, cleaners_disp, _ = get_effective_cleaners(wk_info, wk_rec, members_by_id)
                        from handlers.cleaning import _send_review_media_to_approver
                        review_kb = InlineKeyboardMarkup([[
                            InlineKeyboardButton("⭐ Approve & Rate", callback_data=f"approve_{dorm_id}_{wk_info.week_start}", style="success"),
                            InlineKeyboardButton("❌ Reject", callback_data=f"reject_{dorm_id}_{wk_info.week_start}", style="danger"),
                        ]])
                        unit_title = "Cycle" if int(target_dorm.get("cycle_interval_weeks") or 1) > 1 else "Week"
                        review_caption = (
                            f"📸 **Pending Inspection Review — {target_dorm['dorm_name']}**\n\n"
                            f"{unit_title} {wk_info.week_number}: **{cleaners_disp}** submitted cleaning proof.\n"
                            "Please approve & rate (1–5★) or reject."
                        )
                        await _send_review_media_to_approver(
                            context.bot,
                            user.id,
                            wk_rec["photo_file_id"],
                            False,
                            review_caption,
                            review_kb,
                        )
        except Exception as e:
            logger.debug("Could not re-deliver pending review on /start: %s", e)
    else:
        # In a group chat
        await db.sync_telegram_profile(
            user_id=user.id,
            fallback_name=user.first_name or "",
            username=user.username
        )
        await update.effective_message.reply_text(
            f"Hi **{member_name}**! To check your duty or fines privately, message me in DM.",
            parse_mode=ParseMode.MARKDOWN
        )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send help instructions with navigation buttons."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    if chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    text, keyboard = get_help_content()
    await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show current week's cleaners, approver, and duty status."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    if chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    dorm_id = chat.id if chat.type in ("group", "supergroup") else None
    text, keyboard = await get_status_content(user.id, dorm_id=dorm_id)
    await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def schedule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the next 4 weeks of cleaning pairs."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    if chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    dorm_id = chat.id if chat.type in ("group", "supergroup") else None
    text, keyboard = await get_schedule_content(dorm_id=dorm_id, user_id=user.id)
    await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def fines_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show unpaid fine totals."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    if chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    dorm_id = chat.id if chat.type in ("group", "supergroup") else None
    text, keyboard = await get_fines_content(dorm_id=dorm_id, user_id=user.id)
    await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show last 8 weeks of cleaning results."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    if chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    dorm_id = chat.id if chat.type in ("group", "supergroup") else None
    text, keyboard = await get_history_content(dorm_id=dorm_id, user_id=user.id)
    await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def members_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show connection status of dorm members."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    is_group = chat.type in ("group", "supergroup")
    dorm_id = chat.id if is_group else None
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user.id)
    if not dorm:
        if is_group:
            await update.effective_message.reply_text(
                "🧼 This group doesn't have an active cleaning schedule yet.\n"
                "Send `/setup` to initialize Dorm Inspector for this room!",
                parse_mode=ParseMode.MARKDOWN
            )
        else:
            await reject_non_member(update)
        return

    target_dorm_id = dorm["dorm_id"]
    if is_group and not await check_member_permission(user.id, dorm_id=target_dorm_id):
        await update.effective_message.reply_text("You are not a member of this dorm.")
        return

    d_name = dorm.get("dorm_name") or "Dorm Cleaning Schedule"

    connected_count, total_count, connected_members, pending_members = await db.get_connection_status(target_dorm_id)

    lines = [f"**{d_name} Members** ({connected_count}/{total_count} Connected):\n"]

    def _uid(item):
        return getattr(item, "user_id", None) if not isinstance(item, dict) else item.get("user_id")

    def _uname(item):
        return getattr(item, "name", None) if not isinstance(item, dict) else item.get("name")

    connected_ids = {_uid(m) for m in connected_members if _uid(m) is not None}
    members = await db.get_dorm_members(target_dorm_id)
    if not members and target_dorm_id == default_gid:
        members = config.MEMBERS
    elif not members:
        await update.effective_message.reply_text(f"No members registered yet in {d_name}.")
        return

    for m in members:
        mid = _uid(m)
        mname = _uname(m) or f"ID {mid}"
        if mid in connected_ids:
            lines.append(f"• **{mname}**: Connected")
        else:
            lines.append(f"• **{mname}**: Waiting to send /start")

    if total_count >= 2 and connected_count >= total_count:
        lines.append("\nAll members are connected! The bot is fully functional.")
    elif pending_members:
        pending_names = ", ".join(_uname(m) or "Unknown" for m in pending_members)
        lines.append(f"\nWaiting for: {pending_names}")

    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)

async def spin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Spin Dorm Roulette to pick a random roommate for a specified reason/chore."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    is_group = chat.type in ("group", "supergroup")
    dorm_id = chat.id if is_group else None

    if chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user.id)
    if not dorm:
        if is_group:
            await update.effective_message.reply_text(
                "🧼 No active schedule found. Send `/setup` to initialize.",
                parse_mode=ParseMode.MARKDOWN
            )
        else:
            await reject_non_member(update)
        return

    target_dorm_id = dorm["dorm_id"]
    if is_group and not await check_member_permission(user.id, dorm_id=target_dorm_id):
        await update.effective_message.reply_text("You are not a member of this dorm.")
        return

    members = await db.get_dorm_members(target_dorm_id)
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    if not members and target_dorm_id == default_gid:
        members = config.MEMBERS
    elif not members:
        await update.effective_message.reply_text(f"No members found in {dorm.get('dorm_name', 'this dorm')} to spin.")
        return

    if not context.args or len(context.args) == 0:
        await update.effective_message.reply_text(
            "Please provide a reason or task for the spin.\n"
            "Usage: `/spin <reason>`\n"
            "Example: `/spin buy bread` or `/spin take out trash`",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    task_title = " ".join(context.args).strip()
    chosen = random.choice(members)
    chosen_name = chosen["name"] if isinstance(chosen, dict) else chosen.name
    caller_name = user.first_name or "A roommate"

    roulette_msg = (
        f"🎯 **Dorm Roulette**\n\n"
        f"Reason: **{task_title}**\n"
        f"Chosen: **{chosen_name}** (spun by {caller_name})\n"
        f"Go get it done!"
    )
    await update.effective_message.reply_text(roulette_msg, parse_mode=ParseMode.MARKDOWN)

async def tsidat_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show Tsidat token leaderboard and balances."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    if chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    dorm_id = chat.id if chat.type in ("group", "supergroup") else None
    text, keyboard = await get_tsidat_content(dorm_id=dorm_id, user_id=user.id)
    await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def roast_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deliver a witty, hilarious dorm roast & awards ceremony based on this week's cleaning."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    is_group = chat.type in ("group", "supergroup")
    dorm_id = chat.id if is_group else None

    if chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user.id)
    if not dorm:
        await update.effective_message.reply_text("🧼 No active dorm schedule found.")
        return
    if is_group and not await check_member_permission(user.id, dorm_id=dorm["dorm_id"]):
        await update.effective_message.reply_text("You are not a member of this dorm.")
        return

    try:
        from telegram.constants import ChatAction
        await context.bot.send_chat_action(chat.id, ChatAction.TYPING)
    except Exception:
        pass

    from services.ai_service import generate_dorm_roast
    roast_text = await generate_dorm_roast(dorm["dorm_id"])
    await update.effective_message.reply_text(roast_text, parse_mode=ParseMode.MARKDOWN)

# ---------------------------------------------------------------------------
# Interactive Inline Menu Callback Handler
# ---------------------------------------------------------------------------
async def menu_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button clicks for smooth menu navigation."""
    query = update.callback_query
    if not query:
        return

    user = query.from_user
    if not user:
        return

    if not await check_member_permission(user.id):
        await query.answer("Sorry, this bot is only for dorm members.", show_alert=True)
        return

    action = query.data
    if action == "menu_help":
        text, keyboard = get_help_content()
        try:
            await query.answer()
        except Exception:
            pass
        try:
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
        except BadRequest as be:
            if "Message is not modified" not in str(be):
                logger.warning("BadRequest editing help menu message: %s", be)
        except Exception as e:
            logger.warning("Could not edit message for action menu_help: %s", e)
        return

    dorm = await _resolve_user_dorm(user.id)
    if not dorm:
        await query.answer(
            "I can't determine which dorm to open. Use /start in your dorm group or ask its admin.",
            show_alert=True
        )
        return
    dorm_id = dorm["dorm_id"]

    member = await db.get_dorm_member(dorm_id, user.id)
    member_name = member["name"] if member else user.first_name
    is_cleaner, _, cleaners_str = await get_user_week_role(user.id, dorm_id=dorm_id)

    text = ""
    keyboard: Optional[InlineKeyboardMarkup] = None

    if action == "menu_home":
        code = dorm.get("dorm_code")
        text = await get_dorm_main_menu_text(member_name, dorm=dorm, is_cleaner=is_cleaner)
        keyboard = get_main_menu_inline_keyboard(is_cleaner=is_cleaner, dorm_code=code)
    elif action == "menu_status":
        text, keyboard = await get_status_content(user.id, dorm_id=dorm_id)
    elif action == "menu_schedule":
        text, keyboard = await get_schedule_content(dorm_id=dorm_id, user_id=user.id)
    elif action == "menu_done":
        if not is_cleaner:
            is_solo = int(dorm.get("cleaners_per_week") or 2) == 1 or (cleaners_str and "&" not in cleaners_str and "," not in cleaners_str)
            role_label = "Cleaner" if is_solo else "Cleaners"
            unit_lower = "cycle" if int(dorm.get("cycle_interval_weeks") or 1) > 1 else "week"
            alert_text = (
                f"You are not on cleaning duty this {unit_lower}! {role_label}: {cleaners_str}"
                if cleaners_str
                else f"You are not on cleaning duty this {unit_lower}."
            )
            try:
                await query.answer(alert_text, show_alert=True)
            except Exception:
                pass
            return
        try:
            await query.answer()
        except Exception:
            pass
        from handlers.cleaning import handle_cleaner_done
        await handle_cleaner_done(update, context, user.id, dorm_id=dorm_id)
        return
    elif action == "menu_fines":
        text, keyboard = await get_fines_content(dorm_id=dorm_id, user_id=user.id)
    elif action == "menu_history":
        text, keyboard = await get_history_content(dorm_id=dorm_id, user_id=user.id)
    elif action == "menu_tsidat":
        text, keyboard = await get_tsidat_content(dorm_id=dorm_id, user_id=user.id)
    elif action == "menu_spin":
        text = (
            "🎯 **Dorm Roulette**\n\n"
            "To spin the wheel, send `/spin <reason>` in chat.\n"
            "Example: `/spin buy bread` or `/spin take out trash`"
        )
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("« Main Menu", callback_data="menu_home"),
            ]
        ])
    else:
        return

    try:
        await query.answer()
    except Exception:
        pass

    try:
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    except BadRequest as be:
        if "Message is not modified" not in str(be):
            logger.warning("BadRequest editing menu message: %s", be)
    except Exception as e:
        logger.warning("Could not edit message for action %s: %s", action, e)

# ---------------------------------------------------------------------------
# Quick Reply Keyboard Handler
# ---------------------------------------------------------------------------
async def reply_keyboard_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Respond to clicks on the persistent bottom reply keyboard."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not msg.text:
        return

    chat = update.effective_chat
    if chat and chat.type == "private" and not await check_member_permission(user.id):
        await reject_non_member(update)
        return

    text_lower = msg.text.strip().lower()

    if "status" in text_lower:
        await status_command(update, context)
    elif "schedule" in text_lower:
        await schedule_command(update, context)
    elif "clean" in text_lower or "submit" in text_lower:
        dorm = await _resolve_user_dorm(user.id)
        if not dorm:
            await msg.reply_text("You are not registered in any active dorm.")
            return
        dorm_id = dorm["dorm_id"]
        is_cleaner, _, cleaners_str = await get_user_week_role(user.id, dorm_id=dorm_id)
        if not is_cleaner:
            is_solo = int(dorm.get("cleaners_per_week") or 2) == 1 or (cleaners_str and "&" not in cleaners_str and "," not in cleaners_str)
            unit_lower = "cycle" if int(dorm.get("cycle_interval_weeks") or 1) > 1 else "week"
            role_phrase = "cleaner is" if is_solo else "cleaners are"
            cleaners_info = f"This {unit_lower}'s {role_phrase} **{cleaners_str}**." if cleaners_str else "Duty has not started yet."
            await msg.reply_text(
                f"ℹ️ **You are not on cleaning duty this {unit_lower}!**\n\n{cleaners_info}\n"
                "You don't need to submit anything. Use the buttons below to check your schedule or fines.",
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=get_reply_keyboard(is_cleaner=False)
            )
            return
        from handlers.cleaning import handle_cleaner_done
        await handle_cleaner_done(update, context, user.id, dorm_id=dorm_id)
    elif "fine" in text_lower:
        await fines_command(update, context)
    elif "history" in text_lower:
        await history_command(update, context)
    elif "member" in text_lower:
        await members_command(update, context)
    elif "tsidat" in text_lower or "token" in text_lower or "leaderboard" in text_lower:
        await tsidat_command(update, context)
    elif "spin" in text_lower or "roulette" in text_lower:
        await spin_command(update, context)
    elif "code" in text_lower:
        await dorm_code_command(update, context)
    elif "help" in text_lower or "guide" in text_lower:
        await help_command(update, context)
    elif "main menu" in text_lower or "menu" in text_lower or "home" in text_lower:
        await start_command(update, context)

# ---------------------------------------------------------------------------
# Roommate Slot Claim Command
# ---------------------------------------------------------------------------
async def claim_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Allow a roommate with a placeholder ID (e.g. Bilisuma) to link their Telegram account."""
    user = update.effective_user
    if not user:
        return

    user_dorms = await db.get_user_dorms(user.id)
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    if user_dorms and any(d["dorm_id"] != default_gid for d in user_dorms):
        await update.effective_message.reply_text(
            f"⚠️ You are already a member of **{user_dorms[0]['dorm_name']}**.\n\n"
            "A student can only belong to one dorm at a time. Leave your current dorm first with `/leave`.",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if not context.args or len(context.args) < 1:
        await update.effective_message.reply_text(
            "Usage: `/claim <YourName>`\nExample: `/claim Bilisuma`",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    name_input = context.args[0].strip().lower()
    target_member = None
    for m in getattr(config, "MEMBERS", []):
        if m.user_id == 111111111 and m.name.strip().lower() == name_input:
            target_member = m
            break

    if not target_member:
        await update.effective_message.reply_text(
            f"No unlinked member found matching '{context.args[0]}'. "
            "If your name is already claimed or registered, send /start to see your menu.",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    old_id = target_member.user_id
    config.update_member_id(target_member.name, user.id)
    await db.update_member_id_in_db(old_id=old_id, new_id=user.id)
    logger.info("User %s (%s) claimed member slot %s", user.first_name, user.id, target_member.name)

    target_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    target_dorm = await _resolve_target_dorm(dorm_id=target_gid, user_id=user.id)
    target_code = target_dorm.get("dorm_code") if target_dorm else None
    is_cleaner, _, _ = await get_user_week_role(user.id, dorm_id=target_gid)
    reply_kb = get_reply_keyboard(is_cleaner=is_cleaner)
    inline_kb = get_main_menu_inline_keyboard(is_cleaner=is_cleaner, dorm_code=target_code)

    try:
        await update.effective_message.reply_text(
            "🎛️ Navigation keyboard ready below.",
            reply_markup=reply_kb
        )
    except Exception as e:
        logger.warning("Could not send reply keyboard in claim: %s", e)

    await update.effective_message.reply_text(
        f"🎉 Welcome **{target_member.name}**!\n\n"
        f"Your Telegram account (ID: `{user.id}`) is now linked to your dorm cleaning schedule.\n"
        "Tap below to view your schedule and status.",
        reply_markup=inline_kb,
        parse_mode=ParseMode.MARKDOWN
    )

# ---------------------------------------------------------------------------
# Leave Dorm Command
# ---------------------------------------------------------------------------
async def leave_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Allow a student moving rooms or leaving the dorm to cleanly leave."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    is_group = chat.type in ("group", "supergroup")
    dorm_id = chat.id if is_group else None

    # Resolve dorm
    if is_group:
        member = await db.get_dorm_member(dorm_id, user.id)
        if not member:
            await update.effective_message.reply_text("You are not a member of this dorm.")
            return
        target_dorm = await db.get_dorm(dorm_id)
    else:
        user_dorms = await db.get_user_dorms(user.id)
        if not user_dorms:
            await update.effective_message.reply_text("You are not currently a member of any active dorm.")
            return
        target_dorm = user_dorms[0]
        dorm_id = target_dorm["dorm_id"]

    success, msg = await db.leave_dorm(dorm_id, user.id)
    if not success:
        await update.effective_message.reply_text(f"⚠️ {msg}")
        return

    d_name = target_dorm["dorm_name"] if target_dorm else "the dorm"
    await update.effective_message.reply_text(
        f"👋 You have successfully left **{d_name}**.\n\n"
        "You can now join another dorm via its join link or set up a new room with `/setup`.",
        parse_mode=ParseMode.MARKDOWN
    )

    # If in private chat, notify the group
    if not is_group and dorm_id:
        try:
            member_name = user.first_name or f"User {user.id}"
            await context.bot.send_message(
                chat_id=dorm_id,
                message_thread_id=target_dorm.get("topic_id"),
                text=f"ℹ️ **{member_name}** has left the dorm.",
                parse_mode=ParseMode.MARKDOWN
            )
        except Exception:
            pass

async def dorm_code_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show this dorm's unique dorm code and web dashboard link."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if not user or not chat or not msg:
        return

    is_group = chat.type in ("group", "supergroup")
    dorm_id = chat.id if is_group else None
    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user.id)
    if not dorm:
        await msg.reply_text("You are not part of an active dorm. Use /setup to configure one.")
        return
    if is_group and not await check_member_permission(user.id, dorm_id=dorm["dorm_id"]):
        await msg.reply_text("You are not a member of this dorm.")
        return

    code = (dorm.get("dorm_code") or "").strip()
    web_url = config.get_dorm_dashboard_url(code)
    if not web_url:
        await msg.reply_text(
            "This dorm has no unique dashboard code, so its dashboard link is unavailable. "
            "Ask the dorm admin to check the dorm code."
        )
        return

    reply_text = (
        f"🔑 **Dorm Code for {dorm['dorm_name']}**\n\n"
        f"Code: `{code}`\n\n"
        f"🌐 **Website:** [Open Live Dashboard]({web_url})\n\n"
        f"Anyone can enter `{code}` on the website to view this dorm's live cleaning schedule, photo approvals, fines, and Tsidat leaderboard!"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🌐 Open Live Dashboard", url=web_url, style="primary")]
    ])
    await msg.reply_text(reply_text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)

async def set_dorm_code_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to customize their dorm code."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if not user or not chat or not msg:
        return

    is_group = chat.type in ("group", "supergroup")
    dorm_id = chat.id if is_group else None
    dorm = await _resolve_target_dorm(dorm_id=dorm_id, user_id=user.id)
    if not dorm:
        await msg.reply_text("Could not determine which dorm to update.")
        return

    target_dorm_id = dorm["dorm_id"]
    dorm_admin_id = dorm.get("admin_id")
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    is_default_global_admin = (
        target_dorm_id in (default_gid, getattr(config, "GROUP_ID", 0))
        and user.id == getattr(config, "ADMIN_ID", 0)
    )
    if user.id != dorm_admin_id and not is_default_global_admin:
        await msg.reply_text("Only the dorm admin can change the dorm code.")
        return

    if not context.args:
        current_code = dorm.get("dorm_code") or "Not assigned"
        await msg.reply_text(
            f"Usage: `/set_code <new_code>`\n\n"
            f"Current Code: `{current_code}`\n"
            f"Example: `/set_code BLOCK3-102`",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    new_code = context.args[0].strip().upper()
    success, result = await db.set_dorm_code(target_dorm_id, new_code)
    if not success:
        await msg.reply_text(f"⚠️ {result}")
        return

    web_url = config.get_dorm_dashboard_url(result)
    if not web_url:
        await msg.reply_text("The dorm code was saved, but its dashboard link could not be generated.")
        return
    await msg.reply_text(
        f"✅ **Dorm Code Updated!**\n\n"
        f"New Code: `{result}`\n"
        f"Dashboard Link: [Open Dashboard]({web_url})\n\n"
        f"Roommates can now use `{result}` on the website to view your dorm.",
        parse_mode=ParseMode.MARKDOWN
    )

async def set_name_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /name or /setname command to set or update member display name."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    target_dorm = await _resolve_user_dorm(user.id)
    dorm_id = target_dorm["dorm_id"] if target_dorm else None

    if not context.args:
        context.user_data["awaiting_name"] = dorm_id
        await update.effective_message.reply_text(
            "👤 **What is your name?**\n\n"
            "Usage: `/name <your_name>`\n"
            "Example: `/name Nahom`\n\n"
            "Or reply directly to this message with your name.",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    new_name = " ".join(context.args).strip()
    new_name = re.sub(r"[*_`~[\]()#]", "", new_name).strip()
    if len(new_name) < 2 or len(new_name) > 40:
        await update.effective_message.reply_text("Please provide a name between 2 and 40 characters.")
        return

    await db.update_member_name(user.id, new_name, dorm_id=dorm_id)
    await db.set_setting(f"name_confirmed_{user.id}", "1")
    context.user_data.pop("awaiting_name", None)

    await update.effective_message.reply_text(
        f"✅ Your name has been set to **{new_name}**!",
        parse_mode=ParseMode.MARKDOWN
    )

async def handle_name_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Capture user's name when they reply in private chat after bot asked for it."""
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    if not chat or not user or not message or not message.text:
        return

    if chat.type != "private":
        return

    text = message.text.strip()
    if text.startswith("/"):
        return

    menu_buttons = {
        "status", "schedule", "submit cleaning", "fines", "history", "help",
        "main menu", "members", "tsidat", "tokens", "spin", "roulette",
        "dorm code", "code", "🔑 dorm code", "👥 members", "📋 status",
        "📅 schedule", "🧼 submit cleaning", "💸 fines", "📜 history",
        "ℹ️ help", "🏠 main menu", "🪙 tsidat tokens", "🎲 dorm roulette"
    }
    if text.lower() in menu_buttons:
        return

    if not context.user_data.get("awaiting_name"):
        return

    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    dorm_id = context.user_data.get("awaiting_name")

    # If the user belongs to our dorm or primary group, escape so their chat messages are never intercepted
    if config.is_member(user.id) or (dorm_id and dorm_id in (default_gid, getattr(config, "GROUP_ID", 0), 0)):
        context.user_data.pop("awaiting_name", None)
        return

    # Do not treat conversational queries, greetings, or sentences as names
    chat_prefixes = (
        "what", "who", "why", "how", "when", "where", "can", "is", "are",
        "do", "does", "hello", "hi", "hey", "sup", "tell", "explain", "please"
    )
    if "?" in text or text.lower().startswith(chat_prefixes) or len(text.split()) > 4:
        return

    dorm_id = context.user_data.pop("awaiting_name")
    new_name = re.sub(r"[*_`~[\]()#]", "", text).strip()
    if len(new_name) < 2 or len(new_name) > 40:
        await message.reply_text(
            "Please provide a real name between 2 and 40 characters (or type `/name <your_name>`)."
        )
        raise ApplicationHandlerStop

    await db.update_member_name(user.id, new_name, dorm_id=dorm_id)
    await db.set_setting(f"name_confirmed_{user.id}", "1")

    dorm = await db.get_dorm(dorm_id) if dorm_id else None
    d_name = dorm["dorm_name"] if dorm else "your dorm"
    code = dorm.get("dorm_code") if dorm else None
    is_cleaner, _, _ = await get_user_week_role(user.id, dorm_id=dorm_id)

    await message.reply_text(
        f"✅ Nice to meet you, **{new_name}**!\n\n"
        f"Your name is now registered for **{d_name}**.",
        reply_markup=get_reply_keyboard(is_cleaner=is_cleaner),
        parse_mode=ParseMode.MARKDOWN
    )
    await message.reply_text(
        "Main Menu:",
        reply_markup=get_main_menu_inline_keyboard(is_cleaner=is_cleaner, dorm_code=code),
        parse_mode=ParseMode.MARKDOWN
    )
    raise ApplicationHandlerStop

# ---------------------------------------------------------------------------
# Handler Registration
# ---------------------------------------------------------------------------
def register_command_handlers(application: Application) -> None:
    """Attach general command, inline callback, and reply keyboard handlers."""
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("menu", start_command))
    application.add_handler(CommandHandler("name", set_name_command))
    application.add_handler(CommandHandler("setname", set_name_command))
    application.add_handler(CommandHandler("claim", claim_command))
    application.add_handler(CommandHandler("leave", leave_command))
    application.add_handler(CommandHandler("leavedorm", leave_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("schedule", schedule_command))
    application.add_handler(CommandHandler("code", dorm_code_command))
    application.add_handler(CommandHandler("dormcode", dorm_code_command))
    application.add_handler(CommandHandler("set_code", set_dorm_code_command))
    application.add_handler(CommandHandler("setcode", set_dorm_code_command))
    application.add_handler(CommandHandler("fines", fines_command))
    application.add_handler(CommandHandler("history", history_command))
    application.add_handler(CommandHandler("members", members_command))
    application.add_handler(CommandHandler("spin", spin_command))
    application.add_handler(CommandHandler("roulette", spin_command))
    application.add_handler(CommandHandler("tsidat", tsidat_command))
    application.add_handler(CommandHandler("tokens", tsidat_command))
    application.add_handler(CommandHandler("leaderboard", tsidat_command))
    application.add_handler(CommandHandler("roast", roast_command))
    application.add_handler(CommandHandler("awards", roast_command))

    application.add_handler(CallbackQueryHandler(menu_callback_handler, pattern=r"^menu_"))

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.Regex(r"(?i)^(Status|Schedule|Submit Cleaning|Fines|History|Help|Main Menu|Members|Tsidat|Tokens|Spin|Roulette|Dorm Code|Code|🔑 Dorm Code|👥 Members|📋 Status|📅 Schedule|🧼 Submit Cleaning|💸 Fines|📜 History|ℹ️ Help|🏠 Main Menu|🪙 Tsidat Tokens|🎲 Dorm Roulette)$"),
            reply_keyboard_text_handler
        )
    )

    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            handle_name_reply
        )
    )
