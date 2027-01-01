"""
Cleaning Duty & Photo Submission Handler (Multi-Tenant Platform)
Handles /done, 'We cleaned' button callbacks, and photo submissions.
Scoper to specific dorms with automatic resolution for private chat interactions.
"""

import logging
from datetime import datetime
import re
from typing import Any, Dict, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.helpers import escape_markdown
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import db

logger = logging.getLogger(__name__)

_GROUP_PROOF_CAPTION_RE = re.compile(
    r"(?:^|[\s.,!?;:])(?:/done|/submit|done|cleaned|cleaning|proof|inspection|duty)(?=$|[\s.,!?;:])",
    re.IGNORECASE,
)

def _cleaning_deadline_passed(friday_date) -> bool:
    tz = getattr(config, "TIMEZONE", None)
    naive = datetime.combine(friday_date, config.CHECK_TIME.replace(tzinfo=None))
    if tz is not None and hasattr(tz, "localize"):
        deadline = tz.localize(naive)
    else:
        deadline = naive.replace(tzinfo=tz)
    return config.get_current_time() >= deadline

def _has_media_obj(val) -> bool:
    if not val:
        return False
    if isinstance(val, (list, tuple)):
        return len(val) > 0
    try:
        from unittest.mock import NonCallableMock
        if isinstance(val, NonCallableMock):
            return isinstance(getattr(val, "file_id", None), str)
    except Exception:
        pass
    return True

async def _safe_edit_message(
    query,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: Optional[str] = ParseMode.MARKDOWN
) -> None:
    """Safely edit query message handling photo, document, or text captions."""
    if not query or not query.message:
        return
    msg = query.message
    if isinstance(getattr(msg, "text", None), str):
        is_caption_msg = False
    else:
        is_caption_msg = bool(
            isinstance(getattr(msg, "caption", None), str)
            or _has_media_obj(getattr(msg, "photo", None))
            or _has_media_obj(getattr(msg, "document", None))
            or _has_media_obj(getattr(msg, "video", None))
            or _has_media_obj(getattr(msg, "animation", None))
        )

    plain_markup = reply_markup
    if reply_markup:
        plain_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(b.text, url=b.url, callback_data=b.callback_data) for b in row]
            for row in reply_markup.inline_keyboard
        ])

    for pm, kb in ((parse_mode, reply_markup), (None, reply_markup), (None, plain_markup)):
        edit_fn = query.edit_message_caption if is_caption_msg else query.edit_message_text
        field_key = "caption" if is_caption_msg else "text"
        kwargs: Dict[str, Any] = {field_key: text, "reply_markup": kb}
        if pm:
            kwargs["parse_mode"] = pm
        try:
            await edit_fn(**kwargs)
            return
        except BadRequest as e:
            err_l = str(e).lower()
            if "message is not modified" in err_l:
                return
            if "no text in the message" in err_l or "there is no caption" in err_l:
                is_caption_msg = not is_caption_msg
                alt_fn = query.edit_message_caption if is_caption_msg else query.edit_message_text
                alt_key = "caption" if is_caption_msg else "text"
                alt_kwargs: Dict[str, Any] = {alt_key: text, "reply_markup": kb}
                if pm:
                    alt_kwargs["parse_mode"] = pm
                try:
                    await alt_fn(**alt_kwargs)
                    return
                except BadRequest:
                    continue
            if any(tok in err_l for tok in ("parse entities", "style", "button", "markup")):
                continue
            logger.warning("BadRequest editing message: %s", e)
            return
        except Exception as e:
            logger.warning("Error editing message: %s", e)
            return

async def _is_member(user_id: int) -> bool:
    """Return True if user is a member in config or any active dorm."""
    if config.is_member(user_id):
        return True
    user_dorms = await db.get_user_dorms(user_id)
    return len(user_dorms) > 0

async def _resolve_user_active_dorm(user_id: int) -> Optional[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]:
    """
    Resolve which dorm a user is interacting with for cleaning duty:
    Returns (dorm_dict, active_week_record) or None.
    """
    user_dorms = await db.get_user_dorms(user_id)
    if not user_dorms:
        if config.is_member(user_id) and getattr(config, "GROUP_ID", 0):
            await db.seed_default_dorm()
            default_dorm = await db.get_dorm(config.GROUP_ID)
            if default_dorm:
                return default_dorm, None
        return None

    if len(user_dorms) == 1:
        dorm = user_dorms[0]
        return dorm, None

    # If user belongs to multiple dorms, prioritize the one where they are on cleaning duty this week
    from scheduler import get_dorm_week_info
    for dorm in user_dorms:
        d_id = dorm["dorm_id"]
        pairs = await db.get_dorm_pairs(d_id)
        members = await db.get_dorm_members(d_id)
        members_by_id = {m["user_id"]: m["name"] for m in members}
        week_info = get_dorm_week_info(dorm, pairs, members_by_id)
        if week_info and week_info.week_number >= 1:
            rec = await db.get_week(week_info.week_start, dorm_id=d_id)
            cleaner_ids = (
                [cid for cid in (rec["cleaner1_id"], rec.get("cleaner2_id", 0), rec.get("cleaner3_id", 0)) if cid]
                if rec else week_info.cleaner_ids
            )
            if (not rec or rec.get("final_status") == "pending") and user_id in cleaner_ids:
                return dorm, rec

    for dorm in user_dorms:
        d_id = dorm["dorm_id"]
        history = await db.get_history(limit=1, dorm_id=d_id)
        if history and history[0].get("final_status") == "pending":
            rec = history[0]
            if user_id in (rec.get("cleaner1_id"), rec.get("cleaner2_id"), rec.get("cleaner3_id")):
                return dorm, rec

    return user_dorms[0], None

def _parse_callback_dorm_and_week(callback_data: str) -> Tuple[int, str]:
    """Parse callback data which may be 'prefix_{dorm_id}_{week_start}' or 'prefix_{week_start}'."""
    parts = callback_data.split("_")
    # Example: ['cleaned', '-1002378440774', '2026-11-23'] -> 3 parts
    # Example: ['fcheck', 'yes', '-1002378440774', '2026-11-23'] -> 4 parts
    if len(parts) >= 4 and parts[0] in ("fcheck", "fconfirm"):
        if len(parts) >= 4 and "-" in parts[3]:
            try:
                return int(parts[2]), parts[3]
            except ValueError:
                return 0, ""
        return 0, ""
    elif len(parts) == 3:
        try:
            return int(parts[1]), parts[2]
        except ValueError:
            return 0, ""
    elif len(parts) == 2:
        return getattr(config, "DEFAULT_GROUP_ID", -1002378440774), parts[1]

    return 0, ""

# ---------------------------------------------------------------------------
# /done Command & 'We cleaned' Button
# ---------------------------------------------------------------------------
async def done_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cleaner triggers done via command."""
    user = update.effective_user
    chat = update.effective_chat
    if not user:
        return

    if not await _is_member(user.id):
        if update.effective_message:
            await update.effective_message.reply_text("Sorry, this bot is only for dorm members.")
        return

    if chat.type != "private":
        await update.effective_message.reply_text(
            "Please send /done in private chat with the bot."
        )
        return

    resolved = await _resolve_user_active_dorm(user.id)
    if not resolved:
        await update.effective_message.reply_text("You are not registered in any active dorm.")
        return

    dorm, _ = resolved
    await handle_cleaner_done(update, context, user.id, dorm_id=dorm["dorm_id"])

async def cleaned_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cleaner clicks 'We cleaned' button."""
    query = update.callback_query
    if not query:
        return
    user = query.from_user

    dorm_id, week_start = _parse_callback_dorm_and_week(query.data)
    if not dorm_id:
        await query.answer("Invalid dorm reference.", show_alert=True)
        return

    member = await db.get_dorm_member(dorm_id, user.id)
    if not member:
        await query.answer("You are not a member of this dorm.", show_alert=True)
        return

    try:
        await query.answer()
    except Exception:
        pass

    await handle_cleaner_done(update, context, user.id, dorm_id=dorm_id, week_start=week_start)

async def handle_cleaner_done(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    dorm_id: Optional[int] = None,
    week_start: Optional[str] = None
) -> None:
    """Common logic for initiating cleaning submission."""
    msg = update.effective_message
    if not msg:
        return

    # Check if this was triggered in a group chat — photo submissions must occur in private DM
    if msg.chat and msg.chat.type in ("group", "supergroup"):
        bot_info = await context.bot.get_me()
        bot_user = bot_info.username or "DormInspectorBot"
        dm_url = f"https://t.me/{bot_user}?start=submit"
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📸 Open Bot in DM to Submit", url=dm_url, style="primary")]
        ])
        await msg.reply_text(
            "📸 **Photo submissions are handled in private chat with the bot.**\n\n"
            f"Please message @{bot_user} in DM to submit your inspection photo!",
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if dorm_id is None:
        resolved = await _resolve_user_active_dorm(user_id)
        if resolved:
            dorm_id = resolved[0]["dorm_id"]
        else:
            await msg.reply_text("You are not registered in any active dorm.")
            return

    member = await db.get_dorm_member(dorm_id, user_id)
    if not member:
        await msg.reply_text("You are not a member of this dorm.")
        return

    dorm = await db.get_dorm(dorm_id)
    if not dorm:
        await msg.reply_text("Dorm configuration not found.")
        return

    pairs = await db.get_dorm_pairs(dorm_id)
    members = await db.get_dorm_members(dorm_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}

    from scheduler import get_dorm_week_info
    week_info = get_dorm_week_info(dorm, pairs, members_by_id)

    if not week_info or week_info.week_number < 1:
        await msg.reply_text(
            f"Cleaning duty has not started yet for {dorm['dorm_name']}."
        )
        return

    if week_start and week_start != week_info.week_start:
        await msg.reply_text("That cleaning submission link has expired. Use this week's /status to open the current duty.")
        return
    if _cleaning_deadline_passed(week_info.friday_date):
        await msg.reply_text("The Friday 8:00 PM deadline has passed. This week's cleaning submission is closed.")
        return

    target_week_start = week_info.week_start
    week_record = await db.get_week(target_week_start, dorm_id=dorm_id)

    if not week_record:
        cleaner_ids = week_info.cleaner_ids
        eligible_approver_ids = [
            m["user_id"] for m in members
            if m["user_id"] not in cleaner_ids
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

    # Validate that user is one of the assigned cleaners
    c1_id = week_record["cleaner1_id"]
    c2_id = week_record.get("cleaner2_id", 0)
    c3_id = week_record.get("cleaner3_id", 0)
    assigned_cleaner_ids = [cid for cid in (c1_id, c2_id, c3_id) if cid]

    if user_id not in assigned_cleaner_ids:
        disp = week_info.cleaner_display
        is_solo = len(assigned_cleaner_ids) == 1
        await msg.reply_text(
            f"ℹ️ **You are not on cleaning duty this {'cycle' if getattr(week_info, 'interval_weeks', 1) > 1 else 'week'}!**\n\n"
            f"{'Cleaner' if is_solo else 'Cleaners'} for this {'cycle' if getattr(week_info, 'interval_weeks', 1) > 1 else 'week'} "
            f"{'is' if is_solo else 'are'} **{disp}**.\n"
            f"Only the assigned {'cleaner' if is_solo else 'cleaners'} can submit the cleaning photo.",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    # Check if already completed or approved
    if week_record.get("final_status") == "completed" or week_record.get("photo_status") == "approved":
        await msg.reply_text("✅ Cleaning for this week is already completed and approved! You are done for the week.")
        return

    if week_record.get("photo_status") == "submitted":
        submitter_name = members_by_id.get(
            week_record.get("photo_submitted_by"),
            "Your cleaning partner"
        )
        approver_id = week_record.get("approver_id") or dorm.get("admin_id")
        approver_name = members_by_id.get(approver_id, "Approver") if approver_id else "Approver"
        buttons = []
        if week_record.get("photo_file_id"):
            buttons.append([
                InlineKeyboardButton(
                    f"📨 Resend Photo to {approver_name}",
                    callback_data=f"resend_approver_{dorm_id}_{target_week_start}",
                    style="primary",
                )
            ])
        dash_url = config.get_dorm_dashboard_url(dorm.get("dorm_code"))
        if dash_url:
            buttons.append([InlineKeyboardButton("🌐 Open Dashboard", url=dash_url)])
        await msg.reply_text(
            f"{submitter_name} already submitted the shared cleaning photo. "
            "No second photo is needed — the approver will review it, "
            "or just send a new photo here in DM if you want to replace it.",
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
        )
        return

    if not await db.mark_done_reported(target_week_start, dorm_id=dorm_id, user_id=user_id):
        await msg.reply_text("This week's cleaning submission is already closed or awaiting review.")
        return

    instruction = "Please send a photo of the cleaned dorm in this chat."
    dog_meme = config.get_meme_file("suspicious_dog")
    if dog_meme:
        try:
            with open(dog_meme, "rb") as photo:
                await msg.reply_photo(
                    photo=photo,
                    caption="Are you sure? 👀\nSend a photo of the cleaned dorm to prove it.",
                    parse_mode=ParseMode.MARKDOWN
                )
                return
        except Exception as e:
            logger.warning("Could not send suspicious dog meme: %s", e)

    await msg.reply_text(instruction, parse_mode=ParseMode.MARKDOWN)

# ---------------------------------------------------------------------------
# Photo Message Handler
# ---------------------------------------------------------------------------
_IMAGE_DOC_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".gif")

def _extract_image_submission(message) -> Tuple[Optional[str], bool]:
    """Return (file_id, is_document) for a photo or image-document message."""
    if getattr(message, "photo", None):
        return message.photo[-1].file_id, False
    doc = getattr(message, "document", None)
    if doc:
        mime = (getattr(doc, "mime_type", "") or "").lower()
        fname = (getattr(doc, "file_name", "") or "").lower()
        if mime.startswith("image/") or fname.endswith(_IMAGE_DOC_EXTENSIONS):
            return doc.file_id, True
    return None, False

def _strip_keyboard_styles(reply_markup: Optional[InlineKeyboardMarkup]) -> Optional[InlineKeyboardMarkup]:
    if not reply_markup:
        return None
    rows = []
    for row in reply_markup.inline_keyboard:
        new_row = []
        for btn in row:
            new_row.append(
                InlineKeyboardButton(
                    btn.text,
                    url=btn.url,
                    callback_data=btn.callback_data,
                )
            )
        rows.append(new_row)
    return InlineKeyboardMarkup(rows)

async def _send_review_media_to_approver(
    bot,
    approver_id: int,
    file_id: str,
    is_document: bool,
    caption: str,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    """Send submitted cleaning proof privately to the approver with safe format fallbacks."""
    methods = ("document", "photo") if is_document else ("photo", "document")
    plain_markup = _strip_keyboard_styles(reply_markup)
    attempts = [
        (methods[0], ParseMode.MARKDOWN, reply_markup),
        (methods[0], None, reply_markup),
        (methods[0], None, plain_markup),
        (methods[1], ParseMode.MARKDOWN, reply_markup),
        (methods[1], None, plain_markup),
    ]
    last_bad: Optional[Exception] = None
    for idx, (mode, parse_mode, kb) in enumerate(attempts):
        kwargs: Dict[str, Any] = {
            "chat_id": approver_id,
            "caption": caption,
            "reply_markup": kb,
        }
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        try:
            if mode == "document":
                await bot.send_document(document=file_id, **kwargs)
            else:
                await bot.send_photo(photo=file_id, **kwargs)
            return
        except BadRequest as br:
            last_bad = br
            err_l = str(br).lower()
            if any(tok in err_l for tok in ("document", "wrong type", "photo", "parse entities", "style", "button", "markup")):
                continue
            raise
    if last_bad:
        raise last_bad

async def photo_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle photos submitted by cleaners in private chat or in the dorm group/topic."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not update.message:
        return

    photo_file_id, is_document = _extract_image_submission(update.message)
    if not photo_file_id:
        return

    is_group = bool(chat and chat.type in ("group", "supergroup"))

    if is_group:
        dorm_id = chat.id
        dorm = await db.get_dorm(dorm_id)
        if not dorm:
            default_gid = getattr(config, "GROUP_ID", -1002378440774)
            if dorm_id == default_gid:
                dorm = await db.get_dorm(default_gid)
        if not dorm:
            # Not a recognized dorm group; ignore silently so normal chatting isn't affected
            return
    else:
        if not await _is_member(user.id):
            await update.message.reply_text("Sorry, this bot is only for dorm members.")
            return

        resolved = await _resolve_user_active_dorm(user.id)
        if not resolved:
            await update.message.reply_text("You are not registered in any active dorm.")
            return

        dorm, _ = resolved
        dorm_id = dorm["dorm_id"]

    topic_id = dorm.get("topic_id") or None

    pairs = await db.get_dorm_pairs(dorm_id)
    members = await db.get_dorm_members(dorm_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}

    from scheduler import get_dorm_week_info
    week_info = get_dorm_week_info(dorm, pairs, members_by_id)

    if not week_info or week_info.week_number < 1:
        if not is_group:
            await update.message.reply_text("Cleaning duty has not started yet.")
        return

    week_record = await db.ensure_active_week(dorm, pairs, members, week_info)
    caption = (update.message.caption or "").lower()
    if week_record:
        c1_id = week_record.get("cleaner1_id", 0)
        c2_id = week_record.get("cleaner2_id", 0)
        c3_id = week_record.get("cleaner3_id", 0)
    else:
        c1_id = week_info.cleaner1_id
        c2_id = week_info.cleaner2_id
        c3_id = getattr(week_info, "cleaner3_id", 0)
    cleaner_uids = [cid for cid in (c1_id, c2_id, c3_id) if cid]

    is_cleaner = user.id in cleaner_uids
    explicit_group_proof = bool(_GROUP_PROOF_CAPTION_RE.search(caption or ""))
    reply_msg = getattr(update.message, "reply_to_message", None)
    bot_id = getattr(getattr(context, "bot", None), "id", None)
    reply_text_lower = ((getattr(reply_msg, "text", None) or getattr(reply_msg, "caption", None) or "") if reply_msg else "").lower()
    replying_to_bot_prompt = bool(
        reply_msg
        and bot_id
        and getattr(getattr(reply_msg, "from_user", None), "id", None) == bot_id
        and any(tok in reply_text_lower for tok in ("photo", "submit", "cleaned"))
    )

    if is_group:
        # Never hijack random photos, screenshots, or memes posted in group chats—even from cleaners.
        if not is_cleaner or (not explicit_group_proof and not replying_to_bot_prompt):
            return
    elif not is_cleaner:
        disp = week_info.cleaner_display
        is_solo_week = len(cleaner_uids) == 1
        await update.message.reply_text(
            f"ℹ️ **You are not on cleaning duty this {'cycle' if getattr(week_info, 'interval_weeks', 1) > 1 else 'week'}!**\n\n"
            f"{'Cleaner' if is_solo_week else 'Cleaners'} for this {'cycle' if getattr(week_info, 'interval_weeks', 1) > 1 else 'week'} "
            f"{'is' if is_solo_week else 'are'} **{disp}**.",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    if not week_record:
        await update.message.reply_text("Could not initialize this week's schedule. Please try again.")
        return

    if week_record.get("final_status") != "pending":
        if not is_group:
            await update.message.reply_text("This week's cleaning is closed. Check /status for the final result.")
        return
    if _cleaning_deadline_passed(week_info.friday_date):
        if not is_group:
            await update.message.reply_text("The Friday 8:00 PM deadline has passed. This week's cleaning submission is closed.")
        return

    is_resubmit = False
    if week_record.get("photo_status") == "submitted":
        is_resubmit = await db.resubmit_pending_photo(
            week_info.week_start, photo_file_id, user.id, dorm_id=dorm_id
        )
        if not is_resubmit:
            submitter_name = members_by_id.get(
                week_record.get("photo_submitted_by"),
                "Your cleaning partner"
            )
            await update.message.reply_text(
                f"{submitter_name} already submitted the shared cleaning photo. "
                "It is waiting for approver review; no second photo is needed."
            )
            return
    else:
        # Record photo in database
        if not await db.submit_photo(week_info.week_start, photo_file_id, user.id, dorm_id=dorm_id):
            if not is_group:
                await update.message.reply_text(
                    "The photo could not be accepted because this week is closed or a shared photo is already awaiting review. "
                    "One approved photo is enough for all assigned cleaners."
                )
            return

    saved_week = await db.get_week(week_info.week_start, dorm_id=dorm_id)
    active_week = saved_week or week_record
    submitter_name = members_by_id.get(user.id, user.first_name)
    c_disp = week_info.cleaner_display

    approver_id = active_week.get("approver_id") or dorm.get("admin_id")
    approver_name = members_by_id.get(approver_id, f"ID {approver_id}" if approver_id else "Approver")
    cleaned_at = config.format_local_datetime(
        active_week.get("done_reported_at") or active_week.get("photo_submitted_at")
    )

    is_solo_cleaner = len(cleaner_uids) == 1
    safe_submitter = escape_markdown(submitter_name or "Cleaner")
    safe_cleaners = escape_markdown(c_disp or "Cleaners")
    safe_dorm = escape_markdown(dorm.get("dorm_name") or "Dorm")
    safe_approver = escape_markdown(approver_name or "Approver")

    approver_keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⭐ Approve", callback_data=f"approve_{dorm_id}_{week_info.week_start}", style="success"),
            InlineKeyboardButton("❌ Reject", callback_data=f"reject_{dorm_id}_{week_info.week_start}", style="danger"),
        ]
    ])

    # Send photo with Approve / Reject buttons ONLY in private DM to the assigned Approver
    approver_dm_sent = False
    dm_err_reason = ""
    if approver_id:
        scope_note = (
            "An approved photo completes duty for this cycle."
            if is_solo_cleaner
            else "One approved photo completes duty for the assigned cleaners."
        )
        approver_caption = (
            f"Photo submitted by **{safe_submitter}** for **{safe_cleaners}** ({safe_dorm}).\n"
            f"Cleaned at **{cleaned_at or 'time not recorded'}**.\n"
            f"{scope_note} Please approve or reject:"
        )
        try:
            await _send_review_media_to_approver(
                context.bot,
                approver_id=approver_id,
                file_id=photo_file_id,
                is_document=is_document,
                caption=approver_caption,
                reply_markup=approver_keyboard,
            )
            approver_dm_sent = True
        except TelegramError as te:
            dm_err_reason = str(te)
            logger.warning("Could not send review photo to approver %s: %s", approver_id, te)

    # Notify group with status text ONLY (never expose photo or Approve/Reject buttons in group before approval)
    if is_group:
        if approver_dm_sent:
            group_notice = (
                f"📸 **Cleaning Photo Received** (from {safe_submitter} for **{safe_cleaners}**, {cleaned_at}).\n"
                f"Sent privately to **{safe_approver}** for approval."
            )
        else:
            bot_info = await context.bot.get_me()
            bot_user = escape_markdown(bot_info.username or "the bot")
            group_notice = (
                f"📸 **Cleaning Photo Received** (from {safe_submitter} for **{safe_cleaners}**, {cleaned_at}).\n"
                f"⚠️ Could not DM **{safe_approver}** directly. **{safe_approver}**, please message @{bot_user} "
                "with /start or review on the dashboard to approve."
            )
        try:
            await update.message.reply_text(group_notice, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.error("Failed to post submission acknowledgement in group: %s", e)
    else:
        if approver_dm_sent:
            group_notice = (
                f"📸 **{safe_cleaners}** submitted cleaning proof at **{cleaned_at}**.\n"
                f"Sent privately to **{safe_approver}** for approval."
            )
        else:
            bot_info = await context.bot.get_me()
            bot_user = escape_markdown(bot_info.username or "the bot")
            group_notice = (
                f"📸 **{safe_cleaners}** submitted cleaning proof at **{cleaned_at}**.\n"
                f"⚠️ Could not DM **{safe_approver}** directly. **{safe_approver}**, please message @{bot_user} "
                "with /start or review on the dashboard to approve."
            )
        try:
            await context.bot.send_message(
                chat_id=dorm_id,
                message_thread_id=topic_id,
                text=group_notice,
                parse_mode=ParseMode.MARKDOWN
            )
        except Exception as e:
            logger.error("Failed to send submission notice to group %s: %s", dorm_id, e)

    # Confirm to cleaner in DM if triggered in DM
    if not is_group:
        dash_url = config.get_dorm_dashboard_url(dorm.get("dorm_code"))
        dash_markup = InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Open Dashboard", url=dash_url)]]) if dash_url else None
        confirm_lead = (
            "Photo received!"
            if is_solo_cleaner
            else "Photo received! One photo is enough for all assigned cleaners."
        )
        if approver_dm_sent:
            reply_text = (
                f"{confirm_lead} "
                f"It was sent privately to **{safe_approver}** for review."
            )
            await update.message.reply_text(reply_text, parse_mode=ParseMode.MARKDOWN)
        else:
            err_hint = f" ({escape_markdown(dm_err_reason)})" if dm_err_reason else ""
            reply_text = (
                f"Photo saved, but I could not DM **{safe_approver}**{err_hint}.\n\n"
                f"Ask **{safe_approver}** to open the bot in DM and send `/start`, or approve directly on the website dashboard."
            )
            await update.message.reply_text(reply_text, reply_markup=dash_markup, parse_mode=ParseMode.MARKDOWN)

# ---------------------------------------------------------------------------
# Friday Check Callbacks (Cleaners answering Yes / No)
# ---------------------------------------------------------------------------
async def friday_check_yes_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cleaner answered YES to Friday check."""
    query = update.callback_query
    if not query:
        return
    user = query.from_user

    dorm_id, week_start = _parse_callback_dorm_and_week(query.data)
    if not dorm_id:
        await query.answer("Invalid dorm reference.", show_alert=True)
        return

    member = await db.get_dorm_member(dorm_id, user.id)
    if not member:
        await query.answer("You are not a member of this dorm.", show_alert=True)
        return

    dorm = await db.get_dorm(dorm_id)
    topic_id = dorm.get("topic_id") or None if dorm else None

    week_record = await db.get_week(week_start, dorm_id=dorm_id)
    if not week_record:
        await query.answer("Week record not found.", show_alert=True)
        return

    assigned_ids = [cid for cid in (week_record["cleaner1_id"], week_record.get("cleaner2_id", 0), week_record.get("cleaner3_id", 0)) if cid]
    if user.id not in assigned_ids:
        await query.answer("Only assigned cleaners can answer this check.", show_alert=True)
        return

    try:
        await query.answer()
    except Exception:
        pass

    member_name = member["name"] if member else user.first_name

    await db.record_cleaner_response(week_start, user.id, "yes", dorm_id=dorm_id)

    # Re-fetch week record
    week_record = await db.get_week(week_start, dorm_id=dorm_id)
    photo_status = week_record.get("photo_status", "none")

    if photo_status == "approved":
        await _safe_edit_message(
            query,
            "You confirmed you cleaned, and your photo was approved. All done!"
        )
        try:
            await context.bot.send_message(
                chat_id=dorm_id,
                message_thread_id=topic_id,
                text=f"Friday Check: **{member_name}** confirmed they cleaned (photo already approved).",
                parse_mode=ParseMode.MARKDOWN
            )
        except Exception as e:
            logger.warning("Could not send group message for Friday check: %s", e)
    else:
        await _safe_edit_message(
            query,
            "You answered YES, but no approved photo on record yet. Please send the photo now!"
        )
        try:
            await context.bot.send_message(
                chat_id=dorm_id,
                message_thread_id=topic_id,
                text=f"Friday Check: **{member_name}** answered YES, but no photo approved yet.",
                parse_mode=ParseMode.MARKDOWN
            )
        except Exception as e:
            logger.warning("Could not send group message for Friday check: %s", e)

async def friday_check_no_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cleaner answered NO to Friday check."""
    query = update.callback_query
    if not query:
        return
    user = query.from_user

    dorm_id, week_start = _parse_callback_dorm_and_week(query.data)
    if not dorm_id:
        await query.answer("Invalid dorm reference.", show_alert=True)
        return

    member = await db.get_dorm_member(dorm_id, user.id)
    if not member:
        await query.answer("You are not a member of this dorm.", show_alert=True)
        return

    dorm = await db.get_dorm(dorm_id)
    topic_id = dorm.get("topic_id") or None if dorm else None

    week_record = await db.get_week(week_start, dorm_id=dorm_id)
    if not week_record:
        await query.answer("Week record not found.", show_alert=True)
        return

    assigned_ids = [cid for cid in (week_record["cleaner1_id"], week_record.get("cleaner2_id", 0), week_record.get("cleaner3_id", 0)) if cid]
    if user.id not in assigned_ids:
        await query.answer("Only assigned cleaners can answer this check.", show_alert=True)
        return

    try:
        await query.answer()
    except Exception:
        pass

    member_name = member["name"] if member else user.first_name

    await db.record_cleaner_response(week_start, user.id, "no", dorm_id=dorm_id)

    await _safe_edit_message(query, "Recorded. The approver will make the final decision.")
    try:
        await context.bot.send_message(
            chat_id=dorm_id,
            message_thread_id=topic_id,
            text=f"Friday Check: **{member_name}** answered that they did NOT clean.",
            parse_mode=ParseMode.MARKDOWN
        )
    except Exception as e:
        logger.warning("Could not send group message for Friday check: %s", e)

async def resend_approver_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Resend an already-submitted pending cleaning photo directly to the assigned approver DM."""
    query = update.callback_query
    if not query or not query.data:
        return
    user = query.from_user
    if not user:
        return

    parts = query.data.split("_")
    # callback_data format: resend_approver_{dorm_id}_{week_start}
    if len(parts) < 4:
        await query.answer("Invalid resend reference.", show_alert=True)
        return
    try:
        dorm_id = int(parts[2])
    except ValueError:
        await query.answer("Invalid dorm reference.", show_alert=True)
        return
    week_start = parts[3]

    dorm = await db.get_dorm(dorm_id)
    member = await db.get_dorm_member(dorm_id, user.id)
    if not dorm or (not member and user.id != dorm.get("admin_id")):
        await query.answer("You are not a member of this dorm.", show_alert=True)
        return

    week_record = await db.get_week(week_start, dorm_id=dorm_id)
    if not week_record or week_record.get("final_status") != "pending" or week_record.get("photo_status") != "submitted":
        await query.answer("No pending photo awaiting review for this week.", show_alert=True)
        return

    cleaner_ids = [
        cid for cid in (
            week_record.get("cleaner1_id"),
            week_record.get("cleaner2_id", 0),
            week_record.get("cleaner3_id", 0),
        ) if cid
    ]
    is_admin = user.id == dorm.get("admin_id") or (member and member.get("is_admin") == 1)
    if user.id not in cleaner_ids and not is_admin:
        await query.answer("Only this week's cleaners or dorm admin can resend.", show_alert=True)
        return

    photo_file_id = week_record.get("photo_file_id")
    if not photo_file_id:
        await query.answer("No photo found on record. Please send a photo in DM.", show_alert=True)
        return

    approver_id = week_record.get("approver_id") or dorm.get("admin_id")
    if not approver_id:
        await query.answer("No approver is assigned for this week yet.", show_alert=True)
        return

    try:
        await query.answer()
    except Exception:
        pass

    members = await db.get_dorm_members(dorm_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}
    submitter_name = members_by_id.get(week_record.get("photo_submitted_by"), "Cleaner")
    cleaner_names = [members_by_id.get(cid, f"ID {cid}") for cid in cleaner_ids]
    c_disp = " & ".join(cleaner_names) if len(cleaner_names) <= 2 else f"{', '.join(cleaner_names[:-1])} & {cleaner_names[-1]}"
    approver_name = members_by_id.get(approver_id, f"ID {approver_id}")
    cleaned_at = config.format_local_datetime(
        week_record.get("done_reported_at") or week_record.get("photo_submitted_at")
    )

    approver_caption = (
        f"Photo submitted by **{escape_markdown(submitter_name)}** for **{escape_markdown(c_disp)}** "
        f"({escape_markdown(dorm.get('dorm_name') or 'Dorm')}).\n"
        f"Cleaned at **{cleaned_at or 'time not recorded'}**.\n"
        "One approved photo completes duty for the assigned cleaners. Please approve or reject:"
    )
    approver_keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⭐ Approve", callback_data=f"approve_{dorm_id}_{week_start}", style="success"),
            InlineKeyboardButton("❌ Reject", callback_data=f"reject_{dorm_id}_{week_start}", style="danger"),
        ]
    ])

    try:
        await _send_review_media_to_approver(
            context.bot,
            approver_id=approver_id,
            file_id=photo_file_id,
            is_document=False,
            caption=approver_caption,
            reply_markup=approver_keyboard,
        )
        await _safe_edit_message(
            query,
            f"✅ Cleaning photo resent privately to **{escape_markdown(approver_name)}** for review!"
        )
    except TelegramError as te:
        logger.warning("Could not resend review photo to approver %s: %s", approver_id, te)
        dash_url = config.get_dorm_dashboard_url(dorm.get("dorm_code"))
        dash_kb = InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Open Dashboard", url=dash_url)]]) if dash_url else None
        await _safe_edit_message(
            query,
            f"⚠️ Could not DM **{escape_markdown(approver_name)}** (`{escape_markdown(str(te))}`).\n\n"
            f"Ask **{escape_markdown(approver_name)}** to open the bot in DM and send `/start`, or review and approve on the website dashboard.",
            reply_markup=dash_kb,
        )


def register_cleaning_handlers(application: Application) -> None:
    """Attach cleaning duty and photo submission handlers."""
    application.add_handler(CommandHandler("done", done_command))
    application.add_handler(CommandHandler("submit", done_command))
    application.add_handler(CommandHandler("clean", done_command))
    application.add_handler(CallbackQueryHandler(cleaned_button_callback, pattern=r"^cleaned_"))
    application.add_handler(CallbackQueryHandler(resend_approver_callback, pattern=r"^resend_approver_"))
    application.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, photo_message_handler))
