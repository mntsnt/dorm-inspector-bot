"""
Scheduler Module for Dorm Inspector Bot (Multi-Tenant Platform)
Manages automated weekly announcements, reminders, Friday verification, and approver timeout monitoring.
Fully multi-tenant: independently tracks and executes schedules for all registered dorms.
Idempotent and resilient against bot downtime and restarts.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
from pathlib import Path
import random
from typing import Any, Dict, List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

import config
import db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data Structures & Helpers for Dorm Schedules
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DormWeekInfo:
    week_start: str         # "YYYY-MM-DD" (Monday)
    week_number: int        # 1-indexed from dorm's start_date
    cleaner1_id: int
    cleaner2_id: int
    cleaner1_name: str
    cleaner2_name: str
    monday_date: date
    friday_date: date
    cleaner3_id: int = 0
    cleaner3_name: str = ""
    interval_weeks: int = 1

    @property
    def is_solo(self) -> bool:
        return len(self.cleaners) == 1

    @property
    def cleaners(self) -> List[tuple[int, str]]:
        res = [(self.cleaner1_id, self.cleaner1_name)]
        if self.cleaner2_id:
            res.append((self.cleaner2_id, self.cleaner2_name))
        if self.cleaner3_id:
            res.append((self.cleaner3_id, self.cleaner3_name))
        return res

    @property
    def cleaner_ids(self) -> List[int]:
        return [cid for cid, _ in self.cleaners if cid]

    @property
    def cleaner_names(self) -> List[str]:
        return [name for cid, name in self.cleaners if cid]

    @property
    def cleaner_display(self) -> str:
        names = self.cleaner_names
        if not names:
            return "Nobody"
        if len(names) == 1:
            return names[0]
        if len(names) == 2:
            return f"{names[0]} & {names[1]}"
        return f"{', '.join(names[:-1])} & {names[-1]}"

def _load_cycle_anchor(dorm_id: Optional[int]) -> Optional[Dict[str, Any]]:
    """Load optional mid-stream interval anchor for dorm_id without failing if unset."""
    if not dorm_id:
        return None
    try:
        raw = db._get_setting_sync(f"dorm_cycle_anchor_{int(dorm_id)}")
        if not raw:
            return None
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("anchor_monday"):
            return data
    except Exception:
        pass
    return None

def get_dorm_week_info(
    dorm: Dict[str, Any],
    pairs: List[Dict[str, Any]],
    members_by_id: Dict[int, str],
    target_date: Optional[date] = None,
) -> Optional[DormWeekInfo]:
    """Calculate the cleaning duty cycle for a dorm based on start_date, cycle_interval_weeks, and pairs."""
    if not pairs:
        return None

    if target_date is None:
        target_date = config.get_current_date()

    interval_weeks = max(1, min(4, int(dorm.get("cycle_interval_weeks") or 1)))
    start_date_str = dorm.get("start_date") or getattr(config, "START_DATE_STR", "2026-11-23")
    try:
        start_date_obj = datetime.strptime(start_date_str, "%Y-%m-%d").date()
    except Exception:
        start_date_obj = getattr(config, "START_BASE_MONDAY", date(2026, 11, 23))

    start_base_monday = config.get_monday_of_week(start_date_obj)
    target_monday = config.get_monday_of_week(target_date)

    anchor = _load_cycle_anchor(dorm.get("dorm_id"))
    used_anchor = False
    if anchor:
        try:
            anchor_monday = config.get_monday_of_week(
                datetime.strptime(str(anchor["anchor_monday"]), "%Y-%m-%d").date()
            )
            if target_monday >= anchor_monday:
                anchor_cycle = int(anchor.get("anchor_cycle") or 1)
                anchor_pair_idx = int(anchor.get("anchor_pair_idx") or 0)
                weeks_since = (target_monday - anchor_monday).days // 7
                cycle_offset = weeks_since // interval_weeks
                week_number = anchor_cycle + cycle_offset
                pair_index = (anchor_pair_idx + cycle_offset) % len(pairs)
                cycle_start_monday = anchor_monday + timedelta(weeks=cycle_offset * interval_weeks)
                friday_date = cycle_start_monday + timedelta(days=interval_weeks * 7 - 3)
                used_anchor = True
        except Exception:
            used_anchor = False

    if not used_anchor:
        days_diff = (target_monday - start_base_monday).days
        weeks_diff = days_diff // 7
        if weeks_diff < 0:
            week_number = weeks_diff + 1
            pair_index = 0
            cycle_start_monday = target_monday
            friday_date = cycle_start_monday + timedelta(days=interval_weeks * 7 - 3)
        else:
            cycle_index = weeks_diff // interval_weeks
            week_number = cycle_index + 1
            pair_index = cycle_index % len(pairs)
            cycle_start_monday = start_base_monday + timedelta(weeks=cycle_index * interval_weeks)
            friday_date = cycle_start_monday + timedelta(days=interval_weeks * 7 - 3)

    pair = pairs[pair_index]
    c1_id = pair["cleaner1_id"]
    c2_id = pair.get("cleaner2_id", 0)
    c3_id = pair.get("cleaner3_id", 0)

    c1_name = members_by_id.get(c1_id, f"ID {c1_id}")
    c2_name = members_by_id.get(c2_id, f"ID {c2_id}") if c2_id else ""
    c3_name = members_by_id.get(c3_id, f"ID {c3_id}") if c3_id else ""

    return DormWeekInfo(
        week_start=cycle_start_monday.strftime("%Y-%m-%d"),
        week_number=week_number,
        cleaner1_id=c1_id,
        cleaner2_id=c2_id,
        cleaner1_name=c1_name,
        cleaner2_name=c2_name,
        monday_date=cycle_start_monday,
        friday_date=friday_date,
        cleaner3_id=c3_id,
        cleaner3_name=c3_name,
        interval_weeks=interval_weeks,
    )

def get_effective_cleaners(
    week_info: Optional[DormWeekInfo],
    week_record: Optional[Dict[str, Any]],
    members_by_id: Dict[int, str],
) -> tuple[List[int], List[str], str, List[tuple[int, str]]]:
    """
    Resolve effective cleaners for a week from the live week_record (supporting /swap overrides)
    or fall back to the rotation pair in week_info.
    Returns (cleaner_ids, cleaner_names, cleaner_display, cleaner_pairs).
    """
    cleaner_pairs: List[tuple[int, str]] = []
    if week_record:
        for key in ("cleaner1_id", "cleaner2_id", "cleaner3_id"):
            cid = week_record.get(key) or 0
            if cid:
                cname = members_by_id.get(cid, f"ID {cid}")
                cleaner_pairs.append((cid, cname))
    if not cleaner_pairs and week_info:
        cleaner_pairs = [(cid, cname) for cid, cname in week_info.cleaners if cid]

    cleaner_ids = [cid for cid, _ in cleaner_pairs]
    cleaner_names = [cname for _, cname in cleaner_pairs]
    if not cleaner_names:
        cleaner_display = "Nobody"
    elif len(cleaner_names) == 1:
        cleaner_display = cleaner_names[0]
    elif len(cleaner_names) == 2:
        cleaner_display = f"{cleaner_names[0]} & {cleaner_names[1]}"
    else:
        cleaner_display = f"{', '.join(cleaner_names[:-1])} & {cleaner_names[-1]}"
    return cleaner_ids, cleaner_names, cleaner_display, cleaner_pairs

def _localize_dt(target_date: date, target_time: Any) -> datetime:
    """Combine date and naive/aware time into config.TIMEZONE safely (works for ZoneInfo and pytz)."""
    naive_time = target_time.replace(tzinfo=None)
    naive_dt = datetime.combine(target_date, naive_time)
    tz = config.TIMEZONE
    if hasattr(tz, "localize"):
        return tz.localize(naive_dt)
    return naive_dt.replace(tzinfo=tz)

def _week_has_cleaning_activity(week_record: Optional[Dict[str, Any]]) -> bool:
    if not week_record:
        return False
    return (
        week_record.get("final_status") != "pending"
        or bool(week_record.get("done_reported"))
        or week_record.get("photo_status") not in (None, "", "none")
    )

# ---------------------------------------------------------------------------
# DM Helper with Group Fallback
# ---------------------------------------------------------------------------
async def send_dm_with_fallback(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    member_name: str,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    photo_path: Optional[Path] = None,
    dorm_id: Optional[int] = None,
    topic_id: Optional[int] = None,
    allow_group_fallback: bool = True,
) -> bool:
    """
    Attempt to send a private DM to the member (with optional photo).
    If it fails (e.g. user hasn't clicked /start or blocked the bot),
    fall back to mentioning them in their dorm's group chat if allow_group_fallback is True.
    """
    try:
        if photo_path and photo_path.is_file():
            with open(photo_path, "rb") as photo:
                await context.bot.send_photo(
                    chat_id=user_id,
                    photo=photo,
                    caption=text,
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.MARKDOWN
                )
        else:
            await context.bot.send_message(
                chat_id=user_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.MARKDOWN
            )
        return True
    except TelegramError as te:
        logger.warning("Could not send private DM to %s (%s): %s", member_name, user_id, te)
        if not allow_group_fallback:
            return False
        target_group = dorm_id if dorm_id is not None else getattr(config, "GROUP_ID", 0)
        target_topic = topic_id if topic_id is not None else getattr(config, "TOPIC_ID", None)

        if not target_group:
            return False

        try:
            bot_info = await context.bot.get_me()
            bot_username = bot_info.username or "the bot"
            fallback_text = (
                f"For **{member_name}**:\n"
                f"{text}\n\n"
                f"_(Could not DM you. Please message @{bot_username} and send /start)_"
            )
            if photo_path and photo_path.is_file():
                with open(photo_path, "rb") as photo:
                    await context.bot.send_photo(
                        chat_id=target_group,
                        message_thread_id=target_topic,
                        photo=photo,
                        caption=fallback_text,
                        reply_markup=reply_markup,
                        parse_mode=ParseMode.MARKDOWN
                    )
            else:
                await context.bot.send_message(
                    chat_id=target_group,
                    message_thread_id=target_topic,
                    text=fallback_text,
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.MARKDOWN
                )
        except Exception as ge:
            logger.error("Failed to post group fallback for %s in dorm %s: %s", member_name, target_group, ge)
        return False

# ---------------------------------------------------------------------------
# Robust Group Delivery Helper
# ---------------------------------------------------------------------------
async def post_group_announcement_safe(
    context: ContextTypes.DEFAULT_TYPE,
    dorm_id: int,
    topic_id: Optional[int],
    group_text: str,
    meme_path: Optional[Path] = None,
) -> tuple[bool, str]:
    """
    Deliver the group announcement with progressive resilience:
    1. Progressive thread targets: topic_id -> General topic (1) -> None
    2. Photo delivery with Markdown then fallback to text delivery
    3. Text delivery with Markdown then plain text
    4. Auto-resolves chat migration and stale topic IDs
    """
    bot = context.bot
    errs = []
    clean_text = group_text.replace("**", "").replace("__", "")
    actual_dorm_id = dorm_id

    # Progressive thread candidate targets
    thread_candidates: list[Optional[int]] = []
    if topic_id is not None:
        thread_candidates.append(topic_id)
    if 1 not in thread_candidates:
        thread_candidates.append(1)
    if None not in thread_candidates:
        thread_candidates.append(None)

    # 1. Attempt photo delivery
    if meme_path and meme_path.is_file():
        for tid in thread_candidates:
            try:
                with open(meme_path, "rb") as photo:
                    await bot.send_photo(
                        chat_id=actual_dorm_id,
                        message_thread_id=tid,
                        photo=photo,
                        caption=group_text,
                        parse_mode=ParseMode.MARKDOWN
                    )
                return True, f"Delivered photo to group (thread: {tid})."
            except Exception as e1:
                errs.append(f"Photo(tid={tid}): {e1}")
                new_chat_id = getattr(e1, "migrate_to_chat_id", None)
                if new_chat_id:
                    logger.info("Chat migrated from %s to %s. Updating...", actual_dorm_id, new_chat_id)
                    prev_dorm_id = actual_dorm_id
                    actual_dorm_id = new_chat_id
                    try:
                        await db.migrate_dorm_id(prev_dorm_id, new_chat_id)
                    except Exception:
                        pass

    # 2. Attempt text message delivery with progressive formatting
    for tid in thread_candidates:
        # A. Markdown format
        try:
            await bot.send_message(
                chat_id=actual_dorm_id,
                message_thread_id=tid,
                text=group_text,
                parse_mode=ParseMode.MARKDOWN
            )
            return True, f"Delivered text to group (thread: {tid})."
        except Exception as e2:
            errs.append(f"Text-MD(tid={tid}): {e2}")
            new_chat_id = getattr(e2, "migrate_to_chat_id", None)
            if new_chat_id:
                logger.info("Chat migrated from %s to %s. Updating...", actual_dorm_id, new_chat_id)
                prev_dorm_id = actual_dorm_id
                actual_dorm_id = new_chat_id
                try:
                    await db.migrate_dorm_id(prev_dorm_id, new_chat_id)
                except Exception:
                    pass

        # B. Plain text format (recovers from broken markdown tags)
        try:
            await bot.send_message(
                chat_id=actual_dorm_id,
                message_thread_id=tid,
                text=clean_text
            )
            return True, f"Delivered plain text to group (thread: {tid})."
        except Exception as e3:
            errs.append(f"Text-Plain(tid={tid}): {e3}")

    return False, f"All delivery attempts failed: {'; '.join(errs)}"

async def send_dorm_announcement(
    context: ContextTypes.DEFAULT_TYPE,
    dorm_id: int,
    now_date: Optional[date] = None,
) -> tuple[bool, str]:
    """Announce a dorm's weekly duty once, with an atomic cross-job claim."""
    if now_date is None:
        now_date = config.get_current_date()

    dorm = await db.get_dorm(dorm_id)
    if not dorm:
        return False, f"Dorm {dorm_id} not found."

    members = await db.get_dorm_members(dorm_id)
    pairs = await db.get_dorm_pairs(dorm_id)
    if not pairs:
        return False, "No pairs configured for this dorm."

    members_by_id = {m["user_id"]: m["name"] for m in members}
    week_info = get_dorm_week_info(dorm, pairs, members_by_id, now_date)
    if not week_info or week_info.week_number < 1:
        return False, "Schedule has not started yet."

    eligible_approver_ids = [
        m["user_id"] for m in members
        if m["user_id"] not in week_info.cleaner_ids
    ]
    if not eligible_approver_ids:
        eligible_approver_ids = [week_info.cleaner1_id]

    week_record = await db.get_or_create_week(
        week_start=week_info.week_start,
        week_number=week_info.week_number,
        cleaner1_id=week_info.cleaner1_id,
        cleaner2_id=week_info.cleaner2_id,
        eligible_approver_ids=eligible_approver_ids,
        dorm_id=dorm_id,
        cleaner3_id=week_info.cleaner3_id,
    )

    if week_record.get("announced") == 1:
        return False, f"Week {week_info.week_number} has already been announced."
    if _week_has_cleaning_activity(week_record):
        return False, f"Week {week_info.week_number} already has cleaning activity; announcement skipped."
    if not await db.claim_week_announcement(week_info.week_start, dorm_id=dorm_id):
        return False, f"Week {week_info.week_number} announcement is already in progress or complete."

    approver_id = week_record["approver_id"]
    approver_name = members_by_id.get(approver_id, f"ID {approver_id}")
    cleaner_disp = week_info.cleaner_display
    is_solo = week_info.is_solo
    interval_weeks = getattr(week_info, "interval_weeks", 1) or 1
    role_heading = "Cleaner" if is_solo else "Cleaners"
    cycle_note = f" (Every {interval_weeks} weeks)" if interval_weeks > 1 else ""
    deadline_str = (
        f"Friday, {week_info.friday_date.strftime('%b %d')} at 8:00 PM"
        if interval_weeks > 1
        else "Friday 8:00 PM"
    )
    cheer_line = (
        f"💬 Roommates, let's encourage **{cleaner_disp}**! Feel free to lend a hand if you'd like. 🙌"
        if is_solo
        else f"💬 Roommates, let's encourage **{cleaner_disp}** to keep them motivated! Feel free to help them with cleaning if you like. 🙌"
    )

    # 1. Post in the dorm group chat
    group_text = (
        f"📢 **Week {week_info.week_number} Duty Announcement!**{cycle_note}\n\n"
        f"{role_heading} this {'cycle' if interval_weeks > 1 else 'week'}: **{cleaner_disp}**\n"
        f"Approver: **{approver_name}**\n"
        f"Deadline: {deadline_str}\n\n"
        f"{cheer_line}"
    )

    announcement_meme = config.get_meme_file("announcement")
    topic_id = dorm.get("topic_id") or None

    success, detail = await post_group_announcement_safe(
        context, dorm_id, topic_id, group_text, announcement_meme
    )

    await db.mark_announced(week_info.week_start, dorm_id=dorm_id)

    if not success:
        logger.warning("Group announcement delivery failed for dorm %s: %s. Continuing with direct DMs to cleaners...", dorm_id, detail)
    else:
        # Follow-up reaction meme
        me_meme = config.get_meme_file("me")
        if me_meme and me_meme.is_file():
            try:
                with open(me_meme, "rb") as photo:
                    await context.bot.send_photo(
                        chat_id=dorm_id,
                        message_thread_id=topic_id,
                        photo=photo,
                        caption=f"**{cleaner_disp} be like:**",
                        parse_mode=ParseMode.MARKDOWN
                    )
            except Exception:
                pass

    # 2. Private DMs to Cleaner(s)
    btn_label = "✅ I cleaned" if is_solo else "✅ We cleaned"
    tap_label = "I cleaned" if is_solo else "We cleaned"
    cleaner_btn = InlineKeyboardMarkup([
        [InlineKeyboardButton(btn_label, callback_data=f"cleaned_{dorm_id}_{week_info.week_start}", style="success")]
    ])
    for c_id, c_name in week_info.cleaners:
        if not c_id:
            continue
        partners = [p_name for p_id, p_name in week_info.cleaners if p_id != c_id and p_id]
        partner_str = f" with **{' & '.join(partners)}**" if partners else " (Solo duty)"
        await send_dm_with_fallback(
            context,
            user_id=c_id,
            member_name=c_name,
            text=(
                f"You have cleaning duty this {'cycle' if interval_weeks > 1 else 'week'}{partner_str}.\n"
                f"Deadline: {deadline_str}.\n\n"
                f"When done, tap '{tap_label}' below and send a photo."
            ),
            reply_markup=cleaner_btn,
            dorm_id=dorm_id,
            topic_id=topic_id,
            allow_group_fallback=not success,
        )

    # 3. Private DM to Approver
    approver_dm_text = (
        f"You are this {'cycle' if interval_weeks > 1 else 'week'}'s approver.\n"
        f"{role_heading}: **{cleaner_disp}**.\n\n"
        + ("Please check the photo when submitted." if is_solo else "Please check their photo when they send it.")
    )
    await send_dm_with_fallback(
        context,
        user_id=approver_id,
        member_name=approver_name,
        text=approver_dm_text,
        dorm_id=dorm_id,
        topic_id=topic_id,
        allow_group_fallback=not success,
    )

    logger.info("Monday announcement completed for dorm %s, week %s (%s)", dorm_id, week_info.week_start, detail)
    if success:
        return True, f"✅ Week {week_info.week_number} announcement sent to group and cleaners ({detail})"
    return True, f"⚠️ Week {week_info.week_number} announcement sent to cleaners via DM ({detail})"

# ---------------------------------------------------------------------------
# Monday Announcement Job (08:00 Africa/Addis_Ababa)
# ---------------------------------------------------------------------------
async def monday_announcement_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Announce this week's cleaning duty for all active dorms on Monday morning."""
    dorms = await db.get_all_active_dorms()
    if not dorms and getattr(config, "GROUP_ID", 0):
        await db.seed_default_dorm()
        dorms = await db.get_all_active_dorms()

    for dorm in dorms:
        dorm_id = dorm["dorm_id"]
        try:
            await send_dorm_announcement(context, dorm_id)
        except Exception as e:
            logger.error("Error running Monday announcement for dorm %s: %s", dorm_id, e)

# ---------------------------------------------------------------------------
# Six-Hour Cleaner Reminder
# ---------------------------------------------------------------------------
async def send_dorm_cleaner_reminder(
    context: ContextTypes.DEFAULT_TYPE,
    dorm_id: int,
    now_date: Optional[date] = None,
    now_time: Optional[datetime] = None,
) -> bool:
    """Send one cleaner reminder when the six-hour daytime cadence is due."""
    current_time = now_time or config.get_current_time()
    if now_date is None:
        now_date = current_time.date()
    if (
        now_date.weekday() > 4
        or current_time.hour < 8
        or current_time.hour > 20
        or (current_time.hour == 20 and current_time.minute > 0)
    ):
        return False

    dorm = await db.get_dorm(dorm_id)
    if not dorm or not dorm.get("is_active", 1):
        return False

    topic_id = dorm.get("topic_id")
    members = await db.get_dorm_members(dorm_id)
    pairs = await db.get_dorm_pairs(dorm_id)
    if not pairs:
        return False

    members_by_id = {m["user_id"]: m["name"] for m in members}
    week_info = get_dorm_week_info(dorm, pairs, members_by_id, now_date)
    if not week_info or week_info.week_number < 1:
        return False

    week_record = await db.get_week(week_info.week_start, dorm_id=dorm_id)
    if not week_record:
        return False

    if (
        week_record.get("final_status") != "pending"
        or week_record.get("photo_status") in ("submitted", "approved")
        or week_record.get("done_reported")
        or now_date > week_info.friday_date
    ):
        return False

    deadline = _localize_dt(week_info.friday_date, config.CHECK_TIME)
    if current_time >= deadline:
        return False

    days_left = (week_info.friday_date - now_date).days
    rem_interval = 24 if days_left > 3 else 6
    if not await db.claim_week_reminder(week_info.week_start, dorm_id=dorm_id, interval_hours=rem_interval):
        return False

    _, _, _, effective_cleaners = get_effective_cleaners(week_info, week_record, members_by_id)
    is_solo = len(effective_cleaners) == 1
    btn_label = "✅ I cleaned" if is_solo else "✅ We cleaned"
    _raw_iw = getattr(week_info, "interval_weeks", 1)
    if not isinstance(_raw_iw, int) or isinstance(_raw_iw, bool):
        _raw_iw = dorm.get("cycle_interval_weeks") or 1
    try:
        interval_weeks = max(1, int(_raw_iw))
    except (TypeError, ValueError):
        interval_weeks = 1
    deadline_str = (
        f"Friday, {week_info.friday_date.strftime('%b %d')} at 8:00 PM"
        if interval_weeks > 1
        else "Friday 8:00 PM"
    )
    cleaner_btn = InlineKeyboardMarkup([
        [InlineKeyboardButton(btn_label, callback_data=f"cleaned_{dorm_id}_{week_info.week_start}", style="success")]
    ])
    reminder_text = (
        f"Reminder: You have cleaning duty this {'cycle' if interval_weeks > 1 else 'week'}.\n"
        f"Deadline: {deadline_str}. Send a photo once done."
    )

    reminder_meme = config.get_meme_file("reminder")
    for c_id, c_name in effective_cleaners:
        if not c_id:
            continue
        await send_dm_with_fallback(
            context, c_id, c_name, reminder_text,
            reply_markup=cleaner_btn, photo_path=reminder_meme, dorm_id=dorm_id, topic_id=topic_id,
            allow_group_fallback=False
        )

    logger.info("Six-hour cleaner reminder sent for dorm %s, week %s", dorm_id, week_info.week_start)
    return True


async def send_dorm_friday_last_chance_reminder(
    context: ContextTypes.DEFAULT_TYPE,
    dorm_id: int,
    now_date: Optional[date] = None,
    now_time: Optional[datetime] = None,
) -> bool:
    """Send a targeted one-time DM ~3 hours before Friday deadline if no photo was submitted."""
    if now_date is None:
        now_date = config.get_current_date()
    if now_time is None:
        now_time = config.get_current_time()

    dorm = await db.get_dorm(dorm_id)
    if not dorm or not dorm.get("is_active", 1) or dorm.get("status") != "active":
        return False

    pairs = await db.get_dorm_pairs(dorm_id)
    members = await db.get_dorm_members(dorm_id)
    if not pairs or not members:
        return False

    members_by_id = {m["user_id"]: m["name"] for m in members}
    week_info = get_dorm_week_info(dorm, pairs, members_by_id, now_date)
    if not week_info or week_info.week_number < 1:
        return False
    if now_date != week_info.friday_date:
        return False

    deadline = _localize_dt(week_info.friday_date, config.CHECK_TIME)
    last_chance_at = deadline - timedelta(hours=3)
    if not (last_chance_at <= now_time < deadline):
        return False

    week_record = await db.get_week(week_info.week_start, dorm_id=dorm_id)
    if not week_record or week_record.get("final_status") != "pending":
        return False
    if week_record.get("photo_status") in ("submitted", "approved"):
        return False

    claim_key = f"friday_last_chance_{dorm_id}_{week_info.week_start}"
    if await db.get_setting(claim_key) == "1":
        return False
    await db.set_setting(claim_key, "1")

    topic_id = dorm.get("topic_id") or None
    fine_amount = dorm.get("fine_amount", config.FINE_TOTAL)
    deadline_label = deadline.strftime("%I:%M %p").lstrip("0")
    _, _, _, effective_cleaners = get_effective_cleaners(week_info, week_record, members_by_id)
    is_solo = len(effective_cleaners) == 1
    cleaner_btn = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ I cleaned" if is_solo else "✅ We cleaned", callback_data=f"cleaned_{dorm_id}_{week_info.week_start}", style="success")]
    ])
    reminder_text = (
        f"⏳ **Last-Chance Cleaning Reminder**\n\n"
        f"About 3 hours left before today's **{deadline_label}** deadline for **{dorm['dorm_name']}**!\n"
        f"No cleaning photo has been submitted yet—send your photo in DM before the deadline to avoid the **{fine_amount} ETB** fine."
    )

    sent_any = False
    for c_id, c_name in effective_cleaners:
        if not c_id:
            continue
        ok = await send_dm_with_fallback(
            context, c_id, c_name, reminder_text,
            reply_markup=cleaner_btn, dorm_id=dorm_id, topic_id=topic_id,
            allow_group_fallback=False,
        )
        if ok:
            sent_any = True

    logger.info("Friday last-chance reminder processed for dorm %s, week %s (sent_any=%s)", dorm_id, week_info.week_start, sent_any)
    return True
# ---------------------------------------------------------------------------
# Friday Deadline Helpers & Job (20:00 Africa/Addis_Ababa)
# ---------------------------------------------------------------------------
async def send_dorm_friday_check(
    context: ContextTypes.DEFAULT_TYPE,
    dorm_id: int,
    now_date: Optional[date] = None,
    now_time: Optional[datetime] = None,
) -> bool:
    """Apply the deadline fine once if the week's photo is still unapproved."""
    if now_date is None:
        now_date = config.get_current_date()
    if now_time is None:
        now_time = config.get_current_time()

    dorm = await db.get_dorm(dorm_id)
    if not dorm or not dorm.get("is_active", 1):
        return False

    topic_id = dorm.get("topic_id")
    members = await db.get_dorm_members(dorm_id)
    pairs = await db.get_dorm_pairs(dorm_id)
    if not pairs:
        return False

    members_by_id = {m["user_id"]: m["name"] for m in members}
    week_info = get_dorm_week_info(dorm, pairs, members_by_id, now_date)
    if not week_info or week_info.week_number < 1:
        return False

    week_record = await db.get_week(week_info.week_start, dorm_id=dorm_id)
    if not week_record or week_record.get("final_status") != "pending":
        return False

    deadline = _localize_dt(week_info.friday_date, config.CHECK_TIME)
    if now_time < deadline:
        return False

    if week_record.get("photo_status") == "submitted":
        timeout_at = max(now_time, deadline) + timedelta(hours=24)
        if not await db.claim_week_friday_prompt(
            week_info.week_start,
            dorm_id=dorm_id,
            timeout_deadline=timeout_at.isoformat()
        ):
            return False

        approver_id = week_record.get("approver_id") or dorm.get("admin_id")
        if not approver_id:
            logger.error("Cannot prompt for Friday review in dorm %s: no approver or admin is configured", dorm_id)
            return False
        approver_name = members_by_id.get(approver_id, f"ID {approver_id}") if approver_id else "Approver"
        review_keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("⭐ Review photo", callback_data=f"approve_{dorm_id}_{week_info.week_start}", style="primary"),
            InlineKeyboardButton("❌ Reject", callback_data=f"reject_{dorm_id}_{week_info.week_start}", style="danger"),
        ]])
        await send_dm_with_fallback(
            context,
            approver_id,
            approver_name,
            f"Friday review: proof was submitted by **{week_info.cleaner_display}**, but no decision is recorded yet. "
            "Please review it now. If it remains pending 24 hours after this Friday check, the bot will auto-approve it at 3 stars.",
            reply_markup=review_keyboard,
            dorm_id=dorm_id,
            topic_id=topic_id,
            allow_group_fallback=False,
        )
        return True

    outcome = await db.finalize_week_fined(
        week_info.week_start,
        dorm_id=dorm_id,
        fine_total=dorm.get("fine_amount", config.FINE_TOTAL)
    )
    if not outcome:
        return False

    cleaner_disp = " & ".join(outcome["cleaner_names"])
    is_solo = len(outcome["cleaner_ids"]) == 1
    fine_meme = config.get_meme_file("fined")
    next_cycle_word = "cycle's" if int(dorm.get("cycle_interval_weeks") or 1) > 1 else "week's"
    fine_summary = (
        f"Fine: {outcome['cleaner_names'][0]} — {outcome['fine_amounts'][0]} ETB."
        if is_solo
        else f"Fines: {', '.join(f'{name} — {amount} ETB' for name, amount in zip(outcome['cleaner_names'], outcome['fine_amounts']))} ({outcome['fine_total']} ETB total)."
    )
    group_msg = (
        f"⏰ **Cleaning deadline passed**\n\n"
        f"No approved photo was received for **{cleaner_disp}** by Friday 8:00 PM.\n"
        f"{fine_summary} Next {next_cycle_word} rotation continues as scheduled."
    )
    await post_group_announcement_safe(context, dorm_id, topic_id or None, group_msg, fine_meme)

    for cleaner_id, cleaner_name, fine_amount in zip(
        outcome["cleaner_ids"], outcome["cleaner_names"], outcome["fine_amounts"]
    ):
        dm_text = (
            f"The cleaning {next_cycle_word[:-2]} closed without an approved photo by Friday 8:00 PM.\n"
            f"A fine of **{fine_amount} ETB** was recorded for you. "
            f"The next {next_cycle_word} rotation continues as scheduled."
        )
        await send_dm_with_fallback(
            context,
            cleaner_id,
            cleaner_name,
            dm_text,
            photo_path=fine_meme,
            dorm_id=dorm_id,
            topic_id=topic_id
        )

    logger.info("Unapproved cleaning fined for dorm %s, week %s", dorm_id, week_info.week_start)
    return True

def _parse_local_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        logger.warning("Cannot parse approval timeout timestamp %r", value)
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=config.TIMEZONE)
    return parsed.astimezone(config.TIMEZONE)

async def auto_approve_stale_submission(
    context: ContextTypes.DEFAULT_TYPE,
    dorm_id: int,
    week_record: Dict[str, Any],
    now: Optional[datetime] = None
) -> bool:
    """Auto-approve submitted proof ONLY after Friday deadline + 24-hour post-deadline review window expires."""
    if (
        week_record.get("final_status") != "pending"
        or week_record.get("photo_status") != "submitted"
    ):
        return False

    timeout_at = _parse_local_datetime(week_record.get("timeout_deadline"))
    if not timeout_at:
        # Never auto-approve before Friday's check sets timeout_deadline.
        return False

    try:
        dorm = await db.get_dorm(dorm_id)
        interval_weeks = max(1, min(4, int((dorm or {}).get("cycle_interval_weeks") or 1)))
        week_start_date = datetime.strptime(str(week_record["week_start"]), "%Y-%m-%d").date()
        friday_deadline = _localize_dt(week_start_date + timedelta(days=interval_weeks * 7 - 3), config.CHECK_TIME)
        effective_timeout = max(timeout_at, friday_deadline + timedelta(hours=24))
    except (KeyError, ValueError, TypeError):
        effective_timeout = timeout_at

    if (now or config.get_current_time()) < effective_timeout:
        return False

    review_text = "Auto-approved at 3 stars after 24 hours without an approver decision."
    reward = await db.approve_week_and_award_tokens(
        week_record["week_start"],
        dorm_id=dorm_id,
        rating=3,
        review_text=review_text,
        award_approver_bonus=False
    )
    if reward is None:
        return False

    from handlers.approval import publish_approved_cleaning
    await publish_approved_cleaning(
        context,
        dorm_id,
        week_record,
        reward,
        rating=3,
        review_text=review_text,
        approver_name="Inspector",
        automated=True
    )
    logger.info(
        "Auto-approved stale proof for dorm %s, week %s after 24 hours",
        dorm_id,
        week_record["week_start"]
    )
    return True


async def friday_check_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Close each active dorm's unapproved week at the Friday deadline."""
    dorms = await db.get_all_active_dorms()
    if not dorms and getattr(config, "GROUP_ID", 0):
        await db.seed_default_dorm()
        dorms = await db.get_all_active_dorms()

    now_date = config.get_current_date()
    now_time = config.get_current_time()

    for dorm in dorms:
        dorm_id = dorm["dorm_id"]
        try:
            await send_dorm_friday_check(context, dorm_id, now_date, now_time)
        except Exception as e:
            logger.error("Error in Friday check for dorm %s: %s", dorm_id, e)

# ---------------------------------------------------------------------------
# Background Monitor & Fallback Job (Runs every 60 seconds)
# ---------------------------------------------------------------------------
async def monitor_and_fallback_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Heartbeat monitor across all active dorms:
    1. Triggers a missed Monday announcement.
    2. Sends daytime reminders every six hours until photo submission.
    3. Closes unapproved cleaning at Friday 8:00 PM.
    """
    dorms = await db.get_all_active_dorms()
    if not dorms and getattr(config, "GROUP_ID", 0):
        await db.seed_default_dorm()
        dorms = await db.get_all_active_dorms()

    now = config.get_current_time()
    today = now.date()

    for dorm in dorms:
        dorm_id = dorm["dorm_id"]
        try:
            members = await db.get_dorm_members(dorm_id)
            pairs = await db.get_dorm_pairs(dorm_id)
            if not pairs:
                continue

            members_by_id = {m["user_id"]: m["name"] for m in members}
            week_info = get_dorm_week_info(dorm, pairs, members_by_id, today)
            if not week_info or week_info.week_number < 1:
                continue

            week_record = await db.get_week(week_info.week_start, dorm_id=dorm_id)
            if week_record and (week_record.get("final_status") == "completed" or week_record.get("photo_status") == "approved"):
                continue

            # 1. Catch missed Monday announcement
            announce_target = _localize_dt(week_info.monday_date, config.ANNOUNCE_TIME)

            if now >= announce_target:
                is_done = _week_has_cleaning_activity(week_record)
                if not is_done and (not week_record or week_record.get("announced") != 1):
                    logger.info("Missed Monday announcement detected for dorm %s, week %s. Sending now...", dorm_id, week_info.week_start)
                    await send_dorm_announcement(context, dorm_id)
                    week_record = await db.get_week(week_info.week_start, dorm_id=dorm_id)

            if not week_record or week_record.get("final_status") == "completed" or week_record.get("photo_status") == "approved":
                continue

            # 2. Send reminders every six hours during daytime until a photo is submitted,
            # plus a targeted one-time last-chance reminder ~3 hours before Friday deadline.
            if week_record and week_record.get("final_status") == "pending":
                await send_dorm_friday_last_chance_reminder(context, dorm_id, today, now)
                await send_dorm_cleaner_reminder(context, dorm_id, today, now)
                week_record = await db.get_week(week_info.week_start, dorm_id=dorm_id)

            if not week_record or week_record.get("final_status") == "completed" or week_record.get("photo_status") == "approved":
                continue

            # 3. Auto-approve proof after its 24-hour review window.
            if week_record.get("final_status") == "pending" and week_record.get("photo_status") == "submitted":
                await auto_approve_stale_submission(context, dorm_id, week_record, now)
                week_record = await db.get_week(week_info.week_start, dorm_id=dorm_id)

            if not week_record or week_record.get("final_status") == "completed" or week_record.get("photo_status") == "approved":
                continue

            # 4. Close missed cleaning at Friday 8 PM; submitted proof gets a review prompt.
            check_target = _localize_dt(week_info.friday_date, config.CHECK_TIME)

            if now >= check_target and week_record.get("final_status") == "pending":
                logger.info("Friday deadline reached for dorm %s, week %s. Closing unapproved duty...", dorm_id, week_info.week_start)
                await send_dorm_friday_check(context, dorm_id, today, now)
        except Exception as e:
            logger.error("Error in monitor_and_fallback_job for dorm %s: %s", dorm_id, e)

# ---------------------------------------------------------------------------
# Scheduler Setup
# ---------------------------------------------------------------------------
def setup_scheduler(application: Application) -> None:
    """Register all scheduled jobs into python-telegram-bot's JobQueue."""
    job_queue = application.job_queue
    if not job_queue:
        logger.error("JobQueue is not available in Application. Make sure python-telegram-bot[job-queue] is installed.")
        return

    # 1. Monday morning announcement
    announce_day_ptb = config.DAY_MAP_PTB.get(config.ANNOUNCE_DAY, 1)
    job_queue.run_daily(
        callback=monday_announcement_job,
        time=config.ANNOUNCE_TIME,
        days=(announce_day_ptb,),
        name="monday_announcement"
    )

    # 2. Friday deadline
    check_day_ptb = config.DAY_MAP_PTB.get(config.CHECK_DAY, 5)
    job_queue.run_daily(
        callback=friday_check_job,
        time=config.CHECK_TIME,
        days=(check_day_ptb,),
        name="friday_deadline"
    )

    # 3. Background monitor, six-hour reminders, and missed deadline fallback.
    job_queue.run_repeating(
        callback=monitor_and_fallback_job,
        interval=60,
        first=5,
        name="monitor_and_fallback"
    )

    # 4. Occasional, non-spammy DM reminder to dorm admins who have not set AI yet.
    job_queue.run_repeating(
        callback=ai_setup_nudge_job,
        interval=3600,
        first=180,
        name="ai_setup_nudge"
    )

    logger.info("Multi-tenant scheduler initialized successfully.")


# ---------------------------------------------------------------------------
# Occasional AI Setup Reminder (Non-Spammy, Admin-DM Only)
# ---------------------------------------------------------------------------
AI_NUDGE_MAX_SENDS = 4
AI_NUDGE_MAX_ATTEMPTS = 6
AI_NUDGE_FIRST_DELAY_DAYS = (2, 5)
AI_NUDGE_INTERVAL_DAYS = (14, 24)
AI_NUDGE_HOUR_RANGE = (9, 19)  # 09:00 - 18:59 local time


def _pick_daytime_nudge_dt(base_dt: datetime, days_ahead: int) -> datetime:
    """Return a randomized daytime timestamp days_ahead from base_dt."""
    target = base_dt + timedelta(days=days_ahead)
    return target.replace(
        hour=random.randint(10, 17),
        minute=random.randint(0, 59),
        second=0,
        microsecond=0,
    )


async def maybe_send_dorm_ai_setup_nudges(
    context: ContextTypes.DEFAULT_TYPE,
    now: Optional[datetime] = None,
) -> int:
    """
    Occasionally DM dorm admins whose active dorm still has no AI key configured.
    Enforces a multi-day initial grace period, 14-24 day randomized cooldowns,
    daytime-only hours, DM-only delivery, and a strict lifetime cap.
    """
    from services.ai_service import get_available_ai_providers

    current_now = now or config.get_current_time()
    dorms = await db.get_all_active_dorms()
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    sent_count = 0

    for dorm in dorms:
        dorm_id = dorm["dorm_id"]
        admin_id = dorm.get("admin_id")
        if not isinstance(admin_id, int) or admin_id <= 0 or admin_id == 111111111:
            continue

        try:
            dorm_key = await db.get_dorm_ai_key(dorm_id)
            is_primary_dorm = dorm_id in (default_gid, getattr(config, "GROUP_ID", 0), 0)
            if get_available_ai_providers(dorm_key=dorm_key, allow_env_fallback=is_primary_dorm):
                continue

            delivered_raw = await db.get_setting(f"ai_setup_nudge_count_{dorm_id}")
            attempts_raw = await db.get_setting(f"ai_setup_nudge_attempts_{dorm_id}")
            delivered = int(delivered_raw) if delivered_raw else 0
            attempts = int(attempts_raw) if attempts_raw else 0
            if delivered >= AI_NUDGE_MAX_SENDS or attempts >= AI_NUDGE_MAX_ATTEMPTS:
                continue

            next_key = f"ai_setup_nudge_next_{dorm_id}"
            next_raw = await db.get_setting(next_key)
            if not next_raw:
                first_dt = _pick_daytime_nudge_dt(
                    current_now, random.randint(*AI_NUDGE_FIRST_DELAY_DAYS)
                )
                await db.set_setting(next_key, first_dt.isoformat())
                continue

            try:
                next_dt = datetime.fromisoformat(next_raw)
            except ValueError:
                next_dt = _pick_daytime_nudge_dt(
                    current_now, random.randint(*AI_NUDGE_FIRST_DELAY_DAYS)
                )
                await db.set_setting(next_key, next_dt.isoformat())
                continue

            if next_dt.tzinfo is None and current_now.tzinfo is not None:
                next_dt = next_dt.replace(tzinfo=current_now.tzinfo)

            if current_now < next_dt:
                continue
            if not (AI_NUDGE_HOUR_RANGE[0] <= current_now.hour < AI_NUDGE_HOUR_RANGE[1]):
                continue

            admin_member = await db.get_dorm_member(dorm_id, admin_id)
            admin_name = ((admin_member or {}).get("name") or "Admin").replace("*", "").replace("_", " ").replace("`", "")
            dorm_name = (dorm.get("dorm_name") or "your dorm").replace("*", "").replace("_", " ").replace("`", "")

            nudge_text = (
                f"🤖 **Optional Tip for {dorm_name}**\n\n"
                f"Hi {admin_name}! Your dorm does not have an AI key configured yet.\n"
                "Adding one lets roommates ask **The Inspector AI** about schedules, fines, and Tsidat tokens in chat.\n\n"
                "To enable it (takes ~1 minute, free tier available):\n"
                "1. Create an API key at [Google AI Studio](https://aistudio.google.com/) or [Groq](https://console.groq.com/).\n"
                "2. Send `/set_ai_key <your_api_key>` here in DM or in your dorm group."
            )

            delivered_now = await send_dm_with_fallback(
                context=context,
                user_id=admin_id,
                member_name=admin_name,
                text=nudge_text,
                dorm_id=dorm_id,
                allow_group_fallback=False,
            )

            following_dt = _pick_daytime_nudge_dt(
                current_now, random.randint(*AI_NUDGE_INTERVAL_DAYS)
            )
            await db.set_setting(next_key, following_dt.isoformat())
            await db.set_setting(f"ai_setup_nudge_attempts_{dorm_id}", str(attempts + 1))
            if delivered_now:
                await db.set_setting(f"ai_setup_nudge_count_{dorm_id}", str(delivered + 1))
                sent_count += 1
        except Exception as e:
            logger.error("Error checking AI setup nudge for dorm %s: %s", dorm_id, e)

    return sent_count


async def ai_setup_nudge_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic wrapper that runs occasional AI setup reminders."""
    await maybe_send_dorm_ai_setup_nudges(context)
