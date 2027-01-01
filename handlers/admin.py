"""
Admin Commands Handler (Multi-Tenant Platform)
Handles /markpaid (or /paid) <member> to settle fines in the ledger.
Strictly restricted to the dorm admin or system ADMIN_ID.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import config
import db

logger = logging.getLogger(__name__)

def _is_dorm_admin(user_id: int, dorm: Optional[dict], dorm_id: int) -> bool:
    """Only this dorm's admin can manage it (global ADMIN_ID only applies to the default dorm)."""
    if dorm and user_id == dorm.get("admin_id"):
        return True
    default_gid = getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    if dorm_id in (default_gid, getattr(config, "GROUP_ID", 0)) and user_id == getattr(config, "ADMIN_ID", 0):
        return True
    return False

async def markpaid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to clear unpaid fines for a member in a dorm."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    # Determine target dorm
    target_dorm_id: Optional[int] = None
    if chat.type in ("group", "supergroup"):
        target_dorm_id = chat.id
    else:
        # Private chat: check admin dorms
        user_dorms = await db.get_user_dorms(user.id)
        admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user.id]
        if admin_dorms:
            target_dorm_id = admin_dorms[0]["dorm_id"]
        elif user.id == getattr(config, "ADMIN_ID", 0):
            target_dorm_id = getattr(config, "GROUP_ID", 0)

    if not target_dorm_id:
        await update.effective_message.reply_text("Could not determine which dorm to manage.")
        return

    dorm = await db.get_dorm(target_dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_dorm_id):
        await update.effective_message.reply_text("Only the dorm admin can use this command.")
        return

    # Check argument
    if not context.args:
        await update.effective_message.reply_text(
            "Usage: `/pay <name_or_id>` (also `/markpaid` or `/paid`)\nExample: `/pay Bilisuma`",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    target_input = " ".join(context.args).strip().lstrip("@")

    # Resolve member by user_id or name in this dorm
    target_member_id: Optional[int] = None
    target_member_name: Optional[str] = None

    if target_input.isdigit():
        uid = int(target_input)
        m = await db.get_dorm_member(target_dorm_id, uid)
        if m:
            target_member_id = m["user_id"]
            target_member_name = m["name"]
        elif target_dorm_id == getattr(config, "DEFAULT_GROUP_ID", -1002378440774) and config.get_member(uid):
            cm = config.get_member(uid)
            target_member_id = cm.user_id
            target_member_name = cm.name

    if not target_member_id:
        m = await db.get_dorm_member_by_name(target_dorm_id, target_input)
        if m:
            target_member_id = m["user_id"]
            target_member_name = m["name"]
        elif target_dorm_id == getattr(config, "DEFAULT_GROUP_ID", -1002378440774) and config.get_member_by_name(target_input):
            cm = config.get_member_by_name(target_input)
            target_member_id = cm.user_id
            target_member_name = cm.name

    if not target_member_id:
        members = await db.get_dorm_members(target_dorm_id)
        if not members and target_dorm_id == getattr(config, "DEFAULT_GROUP_ID", -1002378440774):
            member_list = ", ".join(m.name for m in config.MEMBERS)
        else:
            member_list = ", ".join(m["name"] for m in members) if members else "None"
        await update.effective_message.reply_text(
            f"Member '{target_input}' not found in this dorm.\nMembers: {member_list}"
        )
        return

    # Check unpaid total
    unpaid_total = await db.get_user_unpaid_total(target_member_id, dorm_id=target_dorm_id)
    if unpaid_total == 0:
        await update.effective_message.reply_text(
            f"{target_member_name} has no unpaid fines."
        )
        return

    # Mark fines as paid in ledger
    await db.mark_fines_paid(target_member_id, admin_id=user.id, dorm_id=target_dorm_id)

    reply_msg = f"Cleared {unpaid_total} ETB in fines for **{target_member_name}**."
    await update.effective_message.reply_text(reply_msg, parse_mode=ParseMode.MARKDOWN)

    # Post notification in group chat (with paid meme if present)
    try:
        topic_id = dorm.get("topic_id") if dorm else getattr(config, "TOPIC_ID", None)
        group_notice = f"Admin marked {unpaid_total} ETB fine as paid for **{target_member_name}**."
        paid_meme = config.get_meme_file("paid")
        if paid_meme:
            with open(paid_meme, "rb") as photo:
                await context.bot.send_photo(
                    chat_id=target_dorm_id,
                    message_thread_id=topic_id,
                    photo=photo,
                    caption=group_notice,
                    parse_mode=ParseMode.MARKDOWN
                )
        else:
            await context.bot.send_message(
                chat_id=target_dorm_id,
                message_thread_id=topic_id,
                text=group_notice,
                parse_mode=ParseMode.MARKDOWN
            )
    except Exception as e:
        logger.error("Failed to post fine payment notice in group chat %s: %s", target_dorm_id, e)

async def setid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to update a member's user_id."""
    user = update.effective_user
    chat = update.effective_chat
    if not user:
        return

    target_dorm_id: Optional[int] = None
    if chat and chat.type in ("group", "supergroup"):
        target_dorm_id = chat.id
    else:
        user_dorms = await db.get_user_dorms(user.id)
        admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user.id]
        if admin_dorms:
            target_dorm_id = admin_dorms[0]["dorm_id"]
        elif user.id == getattr(config, "ADMIN_ID", 0):
            target_dorm_id = getattr(config, "GROUP_ID", 0)

    if not target_dorm_id:
        await update.effective_message.reply_text("Could not determine which dorm to update.")
        return

    dorm = await db.get_dorm(target_dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_dorm_id):
        await update.effective_message.reply_text("Only the admin can use this command.")
        return

    if not context.args or len(context.args) < 2:
        await update.effective_message.reply_text(
            "Usage: `/setid <name> <new_user_id>`\nExample: `/setid Bilisuma 123456789`",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    name_input = context.args[0].strip().lstrip("@")
    id_input = context.args[1].strip()

    if not id_input.isdigit():
        await update.effective_message.reply_text("The user ID must be a number.")
        return

    new_id = int(id_input)
    member = await db.get_dorm_member_by_name(target_dorm_id, name_input)
    if not member:
        if target_dorm_id == getattr(config, "DEFAULT_GROUP_ID", -1002378440774):
            cm = config.get_member_by_name(name_input)
            if cm:
                old_id = cm.user_id
                config.update_member_id(cm.name, new_id)
                await db.update_member_id_in_db(old_id=old_id, new_id=new_id, dorm_id=target_dorm_id)
                await update.effective_message.reply_text(
                    f"Updated **{cm.name}**'s ID to `{new_id}` (was `{old_id}`).",
                    parse_mode=ParseMode.MARKDOWN
                )
                return

        members = await db.get_dorm_members(target_dorm_id)
        if not members and target_dorm_id == getattr(config, "DEFAULT_GROUP_ID", -1002378440774):
            member_list = ", ".join(m.name for m in config.MEMBERS)
        else:
            member_list = ", ".join(m["name"] for m in members) if members else "None"
        await update.effective_message.reply_text(
            f"Member '{name_input}' not found in this dorm.\nMembers: {member_list}"
        )
        return

    old_id = member["user_id"]
    if target_dorm_id == getattr(config, "DEFAULT_GROUP_ID", -1002378440774):
        config.update_member_id(member["name"], new_id)
    await db.update_member_id_in_db(old_id=old_id, new_id=new_id, dorm_id=target_dorm_id)
    await update.effective_message.reply_text(
        f"Updated **{member['name']}**'s ID to `{new_id}` (was `{old_id}`).",
        parse_mode=ParseMode.MARKDOWN
    )

async def testgroup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to verify group connectivity and permissions."""
    user = update.effective_user
    chat = update.effective_chat
    if not user:
        return

    target_group_id: Optional[int] = None
    if chat.type in ("group", "supergroup"):
        target_group_id = chat.id
    else:
        user_dorms = await db.get_user_dorms(user.id)
        admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user.id]
        if admin_dorms:
            target_group_id = admin_dorms[0]["dorm_id"]
        elif user.id == getattr(config, "ADMIN_ID", 0):
            target_group_id = getattr(config, "GROUP_ID", 0)

    if not target_group_id:
        await update.effective_message.reply_text("Could not determine which dorm group to verify.")
        return

    dorm = await db.get_dorm(target_group_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_group_id):
        await update.effective_message.reply_text("Only the admin can use this command.")
        return

    try:
        tg_chat = await context.bot.get_chat(target_group_id)
        chat_title = tg_chat.title or "Dorm Group"
        topic_id = dorm.get("topic_id") if dorm else getattr(config, "TOPIC_ID", None)
        topic_info = f", Topic ID: `{topic_id}`" if topic_id is not None else ""
        await context.bot.send_message(
            chat_id=target_group_id,
            message_thread_id=topic_id,
            text=f"Group verification successful! Bot is connected to {chat_title}."
        )
        await update.effective_message.reply_text(
            f"Successfully connected to group **{chat_title}** (ID: `{target_group_id}`{topic_info}).\n"
            "A test verification message was sent to the group chat.",
            parse_mode=ParseMode.MARKDOWN
        )
    except Exception as e:
        await update.effective_message.reply_text(
            f"Failed to connect to group (ID: `{target_group_id}`):\n`{e}`",
            parse_mode=ParseMode.MARKDOWN
        )

async def set_ai_key_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command to configure a dedicated AI API key for their dorm."""
    user = update.effective_user
    chat = update.effective_chat
    message = update.effective_message
    if not user or not chat or not message:
        return

    # Determine target dorm
    target_dorm_id: Optional[int] = None
    if chat.type in ("group", "supergroup"):
        target_dorm_id = chat.id
    else:
        user_dorms = await db.get_user_dorms(user.id)
        admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user.id]
        if admin_dorms:
            target_dorm_id = admin_dorms[0]["dorm_id"]
        elif user.id == getattr(config, "ADMIN_ID", 0):
            target_dorm_id = getattr(config, "GROUP_ID", 0)

    if not target_dorm_id:
        await message.reply_text("Could not determine which dorm to configure.")
        return

    dorm = await db.get_dorm(target_dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_dorm_id):
        await message.reply_text("Only the dorm admin can configure the AI API key.")
        return
    target_dorm_id = dorm["dorm_id"]

    if not context.args or len(context.args) < 1:
        from services.ai_service import get_dorm_ai_model_info
        current_key = await db.get_dorm_ai_key(target_dorm_id)
        model_info = await get_dorm_ai_model_info(target_dorm_id)
        status_str = (
            f"Active (`...{current_key[-4:]}` — {model_info['provider_label']} / `{model_info['model']}`)"
            if current_key
            else "Not configured"
        )
        await message.reply_text(
            f"🔑 **Dorm AI Configuration**\n\n"
            f"Current Status: **{status_str}**\n\n"
            f"Usage: `/set_ai_key <your_api_key> [optional_model]`\n"
            f"To remove: `/set_ai_key remove`\n\n"
            f"💡 *Tip:* Free keys can be generated at [Google AI Studio](https://aistudio.google.com/) (Gemini) or [Groq Console](https://console.groq.com/) (Llama 3.3).",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    api_key_input = context.args[0].strip()
    preferred_model_input = context.args[1].strip() if len(context.args) > 1 and context.args[1].strip() else ""

    # If sent in group chat, attempt to delete message to protect the secret key from roommates
    if chat.type in ("group", "supergroup"):
        try:
            await message.delete()
        except Exception:
            pass

    if api_key_input.lower() in ("remove", "delete", "clear", "none"):
        await db.set_dorm_ai_key(target_dorm_id, None)
        await db.set_setting(f"ai_preferred_model_{target_dorm_id}", "")
        await db.set_setting(f"ai_active_model_{target_dorm_id}", "")
        await chat.send_message("🗑️ AI API key removed. AI responses are now disabled for this dorm.")
        return

    if len(api_key_input) < 10:
        await chat.send_message("⚠️ That doesn't look like a valid API key. Please check and try again.")
        return

    from services.ai_service import PROVIDER_LABELS, get_provider_models, resolve_provider_from_key, validate_ai_key
    provider_key = resolve_provider_from_key(api_key_input)
    provider_name = PROVIDER_LABELS.get(provider_key, "AI")

    validation = await validate_ai_key(api_key_input, preferred_model=preferred_model_input or None)
    if not validation.get("valid"):
        await chat.send_message(
            f"❌ **Could Not Activate {provider_name} API Key**\n\n"
            f"{validation.get('message') or 'The key was rejected by the AI provider.'}\n\n"
            "Please double-check your API key and run `/set_ai_key <your_api_key>` again.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    verified_model = validation.get("model") or ""
    effective_preferred = preferred_model_input if (preferred_model_input and verified_model == preferred_model_input) else ""
    await db.set_dorm_ai_key(target_dorm_id, api_key_input)
    await db.set_setting(f"ai_preferred_model_{target_dorm_id}", effective_preferred)
    await db.set_setting(
        f"ai_active_model_{target_dorm_id}",
        f"{provider_key}:{verified_model}" if verified_model else "",
    )

    models = get_provider_models(provider_key, preferred_model=effective_preferred or None)
    active_model_label = verified_model or (models[0] if models else provider_key)
    verify_note = validation.get("message") or "Verified and active."
    if preferred_model_input and not effective_preferred and verified_model:
        verify_note = f"Requested model `{preferred_model_input}` was unavailable; using `{verified_model}`."

    masked_key = f"{api_key_input[:4]}...{api_key_input[-4:]}"
    d_name = dorm.get("dorm_name") if dorm else "Your dorm"
    success_text = (
        f"✅ **{provider_name} API Key Activated for {d_name}!**\n\n"
        f"• **Key:** `{masked_key}`\n"
        f"• **Model:** `{active_model_label}`\n"
        f"• **Check:** {verify_note}\n\n"
        f"Roommates can now @mention the bot or reply to bot messages to chat with the AI! 🤖✨"
    )
    await chat.send_message(success_text, parse_mode=ParseMode.MARKDOWN)

async def announce_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Explain that weekly announcements are automatic and cannot be manually reposted."""
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    is_group = chat.type in ("group", "supergroup")
    target_dorm_id: Optional[int] = None
    if is_group:
        target_dorm_id = chat.id
    else:
        user_dorms = await db.get_user_dorms(user.id)
        admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user.id]
        if admin_dorms:
            target_dorm_id = admin_dorms[0]["dorm_id"]
        elif user.id == getattr(config, "ADMIN_ID", 0):
            target_dorm_id = getattr(config, "GROUP_ID", 0) or getattr(config, "DEFAULT_GROUP_ID", -1002378440774)

    if not target_dorm_id:
        await update.effective_message.reply_text("Only the dorm admin can use this command.")
        return

    dorm = await db.get_dorm(target_dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_dorm_id):
        await update.effective_message.reply_text("Only the dorm admin can use this command.")
        return

    await update.effective_message.reply_text(
        "Weekly duty announcements are posted automatically on Monday. "
        "This command will not repost the announcement or its images."
    )

async def set_approver_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /setapprover <name_or_id> to set this week's approver and forward any pending proof."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if not user or not chat or not msg:
        return

    target_dorm_id: Optional[int] = None
    if chat.type in ("group", "supergroup"):
        target_dorm_id = chat.id
    else:
        user_dorms = await db.get_user_dorms(user.id)
        admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user.id]
        if admin_dorms:
            target_dorm_id = admin_dorms[0]["dorm_id"]
        elif user.id == getattr(config, "ADMIN_ID", 0):
            target_dorm_id = getattr(config, "GROUP_ID", 0) or getattr(config, "DEFAULT_GROUP_ID", -1002378440774)

    if not target_dorm_id:
        await msg.reply_text("Could not determine which dorm to manage.")
        return

    dorm = await db.get_dorm(target_dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_dorm_id):
        await msg.reply_text("Only the dorm admin can set this week's approver.")
        return

    if not context.args:
        await msg.reply_text("Usage: `/setapprover <member_name_or_id>`\nExample: `/setapprover Yonatan`", parse_mode=ParseMode.MARKDOWN)
        return

    target_input = " ".join(context.args).strip().lstrip("@")
    target_member = None
    if target_input.isdigit():
        target_member = await db.get_dorm_member(target_dorm_id, int(target_input))
    if not target_member:
        target_member = await db.get_dorm_member_by_name(target_dorm_id, target_input)

    if not target_member:
        members = await db.get_dorm_members(target_dorm_id)
        member_names = ", ".join(m["name"] for m in members) if members else "None"
        await msg.reply_text(f"Member '{target_input}' not found in this dorm.\nMembers: {member_names}")
        return

    pairs = await db.get_dorm_pairs(target_dorm_id)
    members = await db.get_dorm_members(target_dorm_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}

    from scheduler import get_dorm_week_info
    week_info = get_dorm_week_info(dorm, pairs, members_by_id)
    if not week_info or week_info.week_number < 1:
        await msg.reply_text("Cleaning duty has not started yet for this dorm.")
        return

    week_record = await db.ensure_active_week(dorm, pairs, members, week_info)
    if not week_record:
        await msg.reply_text("Could not load or initialize this week's record.")
        return

    cleaner_ids = [
        cid for cid in (
            week_record.get("cleaner1_id"),
            week_record.get("cleaner2_id", 0),
            week_record.get("cleaner3_id", 0),
        ) if cid
    ]
    new_approver_id = target_member["user_id"]
    new_approver_name = target_member["name"]
    if len(members) > len(cleaner_ids) and new_approver_id in cleaner_ids:
        await msg.reply_text(
            f"❌ **{new_approver_name}** is an active cleaner this week ({week_info.cleaner_display}) and cannot be the approver.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    await db.set_week_approver(week_info.week_start, new_approver_id, dorm_id=target_dorm_id)

    forwarded_note = ""
    if week_record.get("final_status") == "pending" and week_record.get("photo_status") == "submitted" and week_record.get("photo_file_id"):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from handlers.cleaning import _send_review_media_to_approver
        submitter_id = week_record.get("photo_submitted_by")
        submitter_name = members_by_id.get(submitter_id, "Cleaner")
        cleaned_at = config.format_local_datetime(
            week_record.get("done_reported_at") or week_record.get("photo_submitted_at")
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("⭐ Approve", callback_data=f"approve_{target_dorm_id}_{week_info.week_start}", style="success"),
                InlineKeyboardButton("❌ Reject", callback_data=f"reject_{target_dorm_id}_{week_info.week_start}", style="danger"),
            ]
        ])
        caption = (
            f"Photo submitted by **{submitter_name}** for **{week_info.cleaner_display}** ({dorm['dorm_name']}).\n"
            f"Cleaned at **{cleaned_at or 'time not recorded'}**.\n"
            "One approved photo completes duty for the assigned cleaners. Please approve or reject:"
        )
        try:
            await _send_review_media_to_approver(
                context.bot,
                approver_id=new_approver_id,
                file_id=week_record["photo_file_id"],
                is_document=False,
                caption=caption,
                reply_markup=kb,
            )
            forwarded_note = f"\n📸 Forwarded this week's pending photo directly to **{new_approver_name}** in DM."
        except Exception as e:
            logger.warning("Could not forward pending photo to new approver %s: %s", new_approver_id, e)
            forwarded_note = (
                f"\n⚠️ A photo is pending review, but I couldn't DM **{new_approver_name}** "
                "(ask them to open the bot and press `/start` or use the dashboard)."
            )

    await msg.reply_text(
        f"✅ Week #{week_info.week_number} approver set to **{new_approver_name}**.{forwarded_note}",
        parse_mode=ParseMode.MARKDOWN,
    )


async def _apply_dorm_interval_change(dorm: Dict[str, Any], new_interval: int) -> Tuple[bool, str]:
    """Update dorm cleaning interval (1-4 weeks) cleanly without disrupting active/past cycles."""
    dorm_id = dorm["dorm_id"]
    interval = max(1, min(4, int(new_interval)))
    old_interval = max(1, min(4, int(dorm.get("cycle_interval_weeks") or 1)))
    label = "every week" if interval == 1 else f"every {interval} weeks"

    pairs = await db.get_dorm_pairs(dorm_id)
    members = await db.get_dorm_members(dorm_id)
    members_by_id = {m["user_id"]: m["name"] for m in members}
    if dorm.get("status") != "active" or not pairs or not await db.dorm_has_history(dorm_id):
        await db.set_dorm_interval(dorm_id, interval, clear_anchor=True)
        return True, f"✅ Cleaning interval updated to **{label}**."

    from scheduler import get_dorm_week_info
    today = config.get_current_date()
    cur_info = get_dorm_week_info(dorm, pairs, members_by_id, today)
    if not cur_info or cur_info.week_number < 1:
        await db.set_dorm_interval(dorm_id, interval, clear_anchor=True)
        return True, f"✅ Cleaning interval updated to **{label}**."

    cur_week_record = await db.get_week(cur_info.week_start, dorm_id=dorm_id)
    from datetime import timedelta
    if cur_week_record:
        anchor_monday = cur_info.monday_date + timedelta(weeks=old_interval)
        anchor_cycle = cur_info.week_number + 1
        cur_pair_idx = 0
        for idx, p in enumerate(pairs):
            if p["cleaner1_id"] == cur_info.cleaner1_id and p.get("cleaner2_id", 0) == cur_info.cleaner2_id:
                cur_pair_idx = idx
                break
        anchor_pair_idx = (cur_pair_idx + 1) % len(pairs)
        note = (
            f"Current cycle finishes **{cur_info.friday_date.strftime('%b %d')}**; "
            f"starting **{anchor_monday.strftime('%b %d')}**, cleaning runs **{label}**."
        )
    else:
        anchor_monday = cur_info.monday_date
        anchor_cycle = cur_info.week_number
        cur_pair_idx = 0
        for idx, p in enumerate(pairs):
            if p["cleaner1_id"] == cur_info.cleaner1_id and p.get("cleaner2_id", 0) == cur_info.cleaner2_id:
                cur_pair_idx = idx
                break
        anchor_pair_idx = cur_pair_idx
        note = f"Effective starting **{anchor_monday.strftime('%b %d')}**, cleaning runs **{label}**."

    await db.set_dorm_interval(
        dorm_id,
        interval,
        anchor_payload={
            "anchor_monday": anchor_monday.strftime("%Y-%m-%d"),
            "anchor_cycle": anchor_cycle,
            "anchor_pair_idx": anchor_pair_idx,
        },
    )
    return True, f"✅ Cleaning interval updated to **{label}**.\n{note}"


async def set_interval_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command (/setinterval [1-4]) to choose cleaning cadence (every 1-4 weeks)."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if not user or not chat or not msg:
        return

    target_dorm_id: Optional[int] = None
    if chat.type in ("group", "supergroup"):
        target_dorm_id = chat.id
    else:
        user_dorms = await db.get_user_dorms(user.id)
        admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user.id]
        if admin_dorms:
            target_dorm_id = admin_dorms[0]["dorm_id"]
        elif user.id == getattr(config, "ADMIN_ID", 0):
            target_dorm_id = getattr(config, "GROUP_ID", 0) or getattr(config, "DEFAULT_GROUP_ID", -1002378440774)

    if not target_dorm_id:
        await msg.reply_text("Run `/setinterval` inside your dorm group or from the dorm admin DM.", parse_mode=ParseMode.MARKDOWN)
        return

    dorm = await db.get_dorm(target_dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_dorm_id):
        await msg.reply_text("Only the dorm admin can change the cleaning interval.")
        return

    if context.args and len(context.args) >= 1:
        raw_val = context.args[0].strip().lower().rstrip("wks").rstrip("w")
        try:
            new_interval = int(raw_val)
        except ValueError:
            await msg.reply_text("Usage: `/setinterval <1|2|3|4>` (weeks between cleaning cycles).", parse_mode=ParseMode.MARKDOWN)
            return
        if new_interval not in (1, 2, 3, 4):
            await msg.reply_text("Interval must be `1`, `2`, `3`, or `4` weeks.", parse_mode=ParseMode.MARKDOWN)
            return
        _, reply = await _apply_dorm_interval_change(dorm, new_interval)
        await msg.reply_text(reply, parse_mode=ParseMode.MARKDOWN)
        return

    cur = max(1, min(4, int(dorm.get("cycle_interval_weeks") or 1)))
    cur_label = "Every 1 week" if cur == 1 else f"Every {cur} weeks"
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"{'✅ ' if cur == 1 else ''}Every 1 Wk", callback_data=f"adm_interval_{dorm['dorm_id']}_1", style="primary" if cur == 1 else None),
            InlineKeyboardButton(f"{'✅ ' if cur == 2 else ''}Every 2 Wks", callback_data=f"adm_interval_{dorm['dorm_id']}_2", style="primary" if cur == 2 else None),
        ],
        [
            InlineKeyboardButton(f"{'✅ ' if cur == 3 else ''}Every 3 Wks", callback_data=f"adm_interval_{dorm['dorm_id']}_3", style="primary" if cur == 3 else None),
            InlineKeyboardButton(f"{'✅ ' if cur == 4 else ''}Every 4 Wks", callback_data=f"adm_interval_{dorm['dorm_id']}_4", style="primary" if cur == 4 else None),
        ],
    ])
    await msg.reply_text(
        f"🗓️ **Cleaning Interval for {dorm['dorm_name']}**\n\n"
        f"Current setting: **{cur_label}**\n"
        "Tap below to choose how often cleaning rotates (without breaking existing history):",
        reply_markup=kb,
        parse_mode=ParseMode.MARKDOWN,
    )


async def admin_interval_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle interactive /setinterval inline button clicks."""
    query = update.callback_query
    if not query or not query.data:
        return
    user = query.from_user
    parts = query.data.split("_")
    # adm_interval_{dorm_id}_{1|2|3|4}
    if len(parts) < 4:
        await query.answer("Invalid interval reference.", show_alert=True)
        return
    try:
        dorm_id = int(parts[2])
        new_interval = int(parts[3])
    except ValueError:
        await query.answer("Invalid interval value.", show_alert=True)
        return

    dorm = await db.get_dorm(dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, dorm_id):
        await query.answer("Only the dorm admin can change the cleaning interval.", show_alert=True)
        return
    if new_interval not in (1, 2, 3, 4):
        await query.answer("Interval must be between 1 and 4 weeks.", show_alert=True)
        return

    try:
        await query.answer()
    except Exception:
        pass

    _, reply = await _apply_dorm_interval_change(dorm, new_interval)
    await query.edit_message_text(reply, parse_mode=ParseMode.MARKDOWN)


def _format_pairs_summary(pairs: List[Tuple[int, int, int]], members_by_id: Dict[int, str], interval_weeks: int = 1) -> str:
    word = "Week" if interval_weeks == 1 else "Cycle"
    lines = []
    for idx, team in enumerate(pairs, start=1):
        names = [members_by_id.get(uid, f"ID {uid}") for uid in team if uid]
        if not names:
            continue
        disp = names[0] if len(names) == 1 else (" & ".join(names) if len(names) == 2 else f"{', '.join(names[:-1])} & {names[-1]}")
        lines.append(f"• **{word} {idx}:** {disp}")
    return "\n".join(lines)


async def invite_member_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command (/invite or /addmember) to add a new roommate even after rotation has started."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if not user or not chat or not msg:
        return

    target_dorm_id: Optional[int] = None
    if chat.type in ("group", "supergroup"):
        target_dorm_id = chat.id
    else:
        user_dorms = await db.get_user_dorms(user.id)
        admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user.id]
        if admin_dorms:
            target_dorm_id = admin_dorms[0]["dorm_id"]
        elif user.id == getattr(config, "ADMIN_ID", 0):
            target_dorm_id = getattr(config, "GROUP_ID", 0) or getattr(config, "DEFAULT_GROUP_ID", -1002378440774)

    if not target_dorm_id:
        await msg.reply_text("Run `/invite` or `/addmember` inside your dorm group or from the dorm admin DM.", parse_mode=ParseMode.MARKDOWN)
        return

    dorm = await db.get_dorm(target_dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_dorm_id):
        await msg.reply_text("Only the dorm admin can add new roommates or open registration.")
        return

    bot_info = await context.bot.get_me()
    bot_username = bot_info.username or "DormInspectorBot"
    join_url = f"https://t.me/{bot_username}?start=join_{abs(dorm['dorm_id'])}"

    # If the admin replied directly to a new roommate's message in the group chat, add & rebalance immediately
    reply_msg = getattr(msg, "reply_to_message", None)
    reply_user = getattr(reply_msg, "from_user", None) if reply_msg else None
    if chat.type in ("group", "supergroup") and reply_user and not getattr(reply_user, "is_bot", False):
        existing = await db.get_dorm_member(dorm["dorm_id"], reply_user.id)
        if existing:
            await msg.reply_text(f"**{existing['name']}** is already a member of **{dorm['dorm_name']}**.", parse_mode=ParseMode.MARKDOWN)
            return
        member_name = reply_user.first_name or reply_user.username or f"User {reply_user.id}"
        ok, err_msg = await db.add_dorm_member(
            dorm_id=dorm["dorm_id"],
            user_id=reply_user.id,
            name=member_name,
            username=reply_user.username,
            is_admin=0,
        )
        if not ok:
            await msg.reply_text(f"⚠️ Could not add **{member_name}**: {err_msg}", parse_mode=ParseMode.MARKDOWN)
            return

        new_pairs = await db.rebalance_dorm_pairs_for_new_member(dorm["dorm_id"], reply_user.id)
        members = await db.get_dorm_members(dorm["dorm_id"])
        members_by_id = {m["user_id"]: m["name"] for m in members}
        summary = _format_pairs_summary(new_pairs, members_by_id, int(dorm.get("cycle_interval_weeks") or 1))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Connect Bot in DM", url=join_url, style="primary")]])
        await msg.reply_text(
            f"✅ Added **{member_name}** to **{dorm['dorm_name']}** and updated the cleaning rotation!\n\n"
            f"{summary}\n\n"
            f"**{member_name}**, tap below to connect your private DM for duty notifications.",
            reply_markup=kb,
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    # Otherwise open a 24-hour late-join invite link and provide Close button
    await db.open_dorm_late_join(dorm["dorm_id"], hours=24)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Tap to Join Dorm", url=join_url, style="primary")],
        [InlineKeyboardButton("🔒 Close Registration", callback_data=f"close_invite_{dorm['dorm_id']}", style="danger")],
    ])
    await msg.reply_text(
        f"👥 **Add New Roommate to {dorm['dorm_name']}**\n\n"
        "Registration is open for the next **24 hours**.\n"
        "Ask the new roommate to tap **Tap to Join Dorm** below—they will be linked cleanly and slotted into the upcoming rotation without disturbing current/past cycles.",
        reply_markup=kb,
        parse_mode=ParseMode.MARKDOWN,
    )


async def close_invite_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Close late-join registration for an active dorm."""
    query = update.callback_query
    if not query or not query.data:
        return
    try:
        dorm_id = int(query.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await query.answer("Invalid dorm reference.", show_alert=True)
        return

    dorm = await db.get_dorm(dorm_id)
    if not dorm or not _is_dorm_admin(query.from_user.id, dorm, dorm_id):
        await query.answer("Only the dorm admin can close registration.", show_alert=True)
        return

    await db.close_dorm_late_join(dorm_id)
    try:
        await query.answer("Registration closed.")
    except Exception:
        pass
    await query.edit_message_text(
        f"🔒 Registration for **{dorm['dorm_name']}** is now closed. Use `/invite` anytime to open it again.",
        parse_mode=ParseMode.MARKDOWN,
    )


async def _resolve_admin_target_dorm(user_id: int, chat) -> Optional[int]:
    """Resolve the dorm ID managed by this admin in the current group or DM."""
    if chat.type in ("group", "supergroup"):
        return chat.id
    user_dorms = await db.get_user_dorms(user_id)
    admin_dorms = [d for d in user_dorms if d.get("user_is_admin") == 1 or d.get("admin_id") == user_id]
    if admin_dorms:
        return admin_dorms[0]["dorm_id"]
    if user_id == getattr(config, "ADMIN_ID", 0):
        return getattr(config, "GROUP_ID", 0) or getattr(config, "DEFAULT_GROUP_ID", -1002378440774)
    return None


async def build_dorm_settings_panel(
    dorm_id: int,
    bot_username: str = "DormInspectorBot",
) -> Tuple[str, InlineKeyboardMarkup]:
    """Build the unified Settings text and interactive inline keyboard for a dorm."""
    dorm = await db.get_dorm(dorm_id)
    members = await db.get_dorm_members(dorm_id)
    connected_count, total_count, _, _ = await db.get_connection_status(dorm_id)
    late_open = await db.is_dorm_late_join_open(dorm_id)

    team_size = max(1, min(3, int((dorm or {}).get("cleaners_per_week") or 2)))
    interval = max(1, min(4, int((dorm or {}).get("cycle_interval_weeks") or 1)))
    fine = int((dorm or {}).get("fine_amount") if (dorm or {}).get("fine_amount") is not None else 100)
    interval_label = "Every week" if interval == 1 else f"Every {interval} weeks"
    fine_share = f"{fine} ETB" if team_size == 1 else f"{fine} ETB total ({fine // team_size} ETB each)"

    ai_status = "Not configured (`/set_ai_key <key>`)"
    try:
        from services.ai_service import get_dorm_ai_model_info
        ai_info = await get_dorm_ai_model_info(dorm_id)
        if ai_info.get("configured"):
            ai_status = f"{ai_info.get('provider_label', 'Active')} (`{ai_info.get('model', '')}`)"
    except Exception:
        pass

    invite_status = "Open (24h window)" if late_open else "Closed"
    status_label = (dorm or {}).get("status", "active").title()
    text = (
        f"⚙️ **Settings — {(dorm or {}).get('dorm_name', 'Dorm')}** ({status_label})\n\n"
        f"• **Interval:** {interval_label}\n"
        f"• **Cleaners per Cycle:** {team_size} member{'s' if team_size > 1 else ''}\n"
        f"• **Fine Amount:** {fine_share}\n"
        f"• **Roommates:** {total_count} registered ({connected_count} connected in DM)\n"
        f"• **New Roommate Invites:** {invite_status}\n"
        f"• **AI Assistant:** {ai_status}\n\n"
        "Tap any option below to update live (existing history, tokens, and fines are preserved):"
    )

    rows = [
        [
            InlineKeyboardButton(f"{'✅ ' if interval == 1 else ''}1 Wk", callback_data=f"adm_cfg_int_{dorm_id}_1", style="primary" if interval == 1 else None),
            InlineKeyboardButton(f"{'✅ ' if interval == 2 else ''}2 Wks", callback_data=f"adm_cfg_int_{dorm_id}_2", style="primary" if interval == 2 else None),
            InlineKeyboardButton(f"{'✅ ' if interval == 3 else ''}3 Wks", callback_data=f"adm_cfg_int_{dorm_id}_3", style="primary" if interval == 3 else None),
            InlineKeyboardButton(f"{'✅ ' if interval == 4 else ''}4 Wks", callback_data=f"adm_cfg_int_{dorm_id}_4", style="primary" if interval == 4 else None),
        ],
        [
            InlineKeyboardButton(f"{'✅ ' if team_size == 1 else ''}👤 1 Cleaner", callback_data=f"adm_cfg_team_{dorm_id}_1", style="primary" if team_size == 1 else None),
            InlineKeyboardButton(f"{'✅ ' if team_size == 2 else ''}👥 2 Cleaners", callback_data=f"adm_cfg_team_{dorm_id}_2", style="primary" if team_size == 2 else None),
            InlineKeyboardButton(f"{'✅ ' if team_size == 3 else ''}👥+ 3 Cleaners", callback_data=f"adm_cfg_team_{dorm_id}_3", style="primary" if team_size == 3 else None),
        ],
        [
            InlineKeyboardButton(f"{'✅ ' if fine == 0 else ''}0 ETB", callback_data=f"adm_cfg_fine_{dorm_id}_0", style="primary" if fine == 0 else None),
            InlineKeyboardButton(f"{'✅ ' if fine == 50 else ''}50 ETB", callback_data=f"adm_cfg_fine_{dorm_id}_50", style="primary" if fine == 50 else None),
            InlineKeyboardButton(f"{'✅ ' if fine == 100 else ''}100 ETB", callback_data=f"adm_cfg_fine_{dorm_id}_100", style="primary" if fine == 100 else None),
            InlineKeyboardButton(f"{'✅ ' if fine == 200 else ''}200 ETB", callback_data=f"adm_cfg_fine_{dorm_id}_200", style="primary" if fine == 200 else None),
        ],
        [
            InlineKeyboardButton(
                "🔒 Close Invite" if late_open else "➕ Open Invite (24h)",
                callback_data=f"adm_cfg_inv_{dorm_id}_{'close' if late_open else 'open'}",
                style="danger" if late_open else "success",
            ),
            InlineKeyboardButton("👥 Roster & Rotation", callback_data=f"adm_cfg_roster_{dorm_id}"),
        ],
    ]
    if late_open or (dorm and dorm.get("status") == "setup"):
        join_url = f"https://t.me/{bot_username}?start=join_{abs(dorm_id)}"
        rows.append([InlineKeyboardButton("➕ Tap to Join Dorm", url=join_url, style="primary")])

    return text, InlineKeyboardMarkup(rows)


async def _edit_panel_safe(query, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    """Update a settings message safely, falling back to plain buttons if styling fails."""
    try:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
        return
    except BadRequest as br:
        err_l = str(br).lower()
        if "message is not modified" in err_l:
            return
        if any(tok in err_l for tok in ("style", "button", "markup", "parse entities")):
            plain_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(b.text, url=b.url, callback_data=b.callback_data) for b in row]
                for row in reply_markup.inline_keyboard
            ])
            try:
                await query.edit_message_text(text, reply_markup=plain_kb)
            except BadRequest:
                pass


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Unified dorm admin /settings panel to configure interval, team size, fines, and invites."""
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message
    if not user or not chat or not msg:
        return

    target_dorm_id = await _resolve_admin_target_dorm(user.id, chat)
    if not target_dorm_id:
        await msg.reply_text("Run `/settings` inside your dorm group or from the dorm admin DM.", parse_mode=ParseMode.MARKDOWN)
        return

    dorm = await db.get_dorm(target_dorm_id)
    if not dorm or not _is_dorm_admin(user.id, dorm, target_dorm_id):
        await msg.reply_text("Only the dorm admin can manage dorm settings.")
        return

    try:
        bot_info = await context.bot.get_me()
        bot_username = bot_info.username or "DormInspectorBot"
    except Exception:
        bot_username = getattr(config, "BOT_USERNAME", None) or "DormInspectorBot"

    text, kb = await build_dorm_settings_panel(target_dorm_id, bot_username=bot_username)
    await msg.reply_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)


async def admin_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle interactive /settings panel buttons (adm_cfg_<action>_<dorm_id>[_<val>])."""
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split("_")
    # adm_cfg_<action>_<dorm_id>[_<val>]
    if len(parts) < 4:
        await query.answer("Invalid settings action.", show_alert=True)
        return

    action = parts[2]
    try:
        dorm_id = int(parts[3])
    except ValueError:
        await query.answer("Invalid dorm ID.", show_alert=True)
        return

    dorm = await db.get_dorm(dorm_id)
    if not dorm or not _is_dorm_admin(query.from_user.id, dorm, dorm_id):
        await query.answer("Only the dorm admin can change these settings.", show_alert=True)
        return

    try:
        bot_info = await context.bot.get_me()
        bot_username = bot_info.username or "DormInspectorBot"
    except Exception:
        bot_username = getattr(config, "BOT_USERNAME", None) or "DormInspectorBot"

    val = parts[4] if len(parts) > 4 else ""
    toast = ""

    if action == "open":
        try:
            await query.answer()
        except Exception:
            pass
        text, kb = await build_dorm_settings_panel(dorm_id, bot_username=bot_username)
        await _edit_panel_safe(query, text, kb)
        return

    if action == "int":
        try:
            new_interval = int(val)
        except ValueError:
            await query.answer("Invalid interval.", show_alert=True)
            return
        if new_interval not in (1, 2, 3, 4):
            await query.answer("Interval must be 1 to 4 weeks.", show_alert=True)
            return
        _, note = await _apply_dorm_interval_change(dorm, new_interval)
        toast = note.replace("**", "").splitlines()[0]

    elif action == "team":
        try:
            new_team = int(val)
        except ValueError:
            await query.answer("Invalid cleaner count.", show_alert=True)
            return
        if new_team not in (1, 2, 3):
            await query.answer("Cleaners per cycle must be 1, 2, or 3.", show_alert=True)
            return
        await db.update_dorm_settings(dorm_id, cleaners_per_week=new_team)
        await db.auto_generate_dorm_pairs(dorm_id)
        toast = f"Updated to {new_team} cleaner{'s' if new_team > 1 else ''} per cycle; rotation refreshed."

    elif action == "fine":
        try:
            new_fine = int(val)
        except ValueError:
            await query.answer("Invalid fine amount.", show_alert=True)
            return
        await db.update_dorm_settings(dorm_id, fine_amount=new_fine)
        toast = f"Fine updated to {new_fine} ETB total."

    elif action == "inv":
        if val == "open":
            await db.open_dorm_late_join(dorm_id, hours=24)
            toast = "Invite link opened for 24 hours!"
        else:
            await db.close_dorm_late_join(dorm_id)
            toast = "Invite registration closed."

    elif action == "roster":
        members = await db.get_dorm_members(dorm_id)
        members_by_id = {m["user_id"]: m["name"] for m in members}
        pairs = await db.get_dorm_pairs(dorm_id)
        interval = max(1, min(4, int(dorm.get("cycle_interval_weeks") or 1)))
        tuple_pairs = [(p["cleaner1_id"], p.get("cleaner2_id", 0), p.get("cleaner3_id", 0)) for p in pairs]
        pair_lines = _format_pairs_summary(tuple_pairs, members_by_id, interval_weeks=interval) or "• Not paired yet"
        roster_lines = [
            f"• **{m['name']}**{' (Admin)' if m.get('is_admin') else ''}"
            for m in members
        ]
        roster_text = (
            f"👥 **Roster & Rotation — {dorm['dorm_name']}**\n\n"
            f"**Members ({len(members)}):**\n" + ("\n".join(roster_lines) or "• None") + "\n\n"
            f"**Rotation Queue:**\n{pair_lines}\n\n"
            "💡 To add someone instantly in the group, reply to their message with `/addmember`, or use Open Invite in Settings."
        )
        back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("« Back to Settings", callback_data=f"adm_cfg_open_{dorm_id}")]])
        try:
            await query.answer()
        except Exception:
            pass
        await _edit_panel_safe(query, roster_text, back_kb)
        return

    else:
        await query.answer("Unknown settings action.", show_alert=True)
        return

    try:
        await query.answer(toast, show_alert=False)
    except Exception:
        pass
    text, kb = await build_dorm_settings_panel(dorm_id, bot_username=bot_username)
    await _edit_panel_safe(query, text, kb)


def register_admin_handlers(application: Application) -> None:
    """Attach admin command handlers."""
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CallbackQueryHandler(admin_settings_callback, pattern=r"^adm_cfg_"))
    application.add_handler(CommandHandler("markpaid", markpaid_command))
    application.add_handler(CommandHandler("paid", markpaid_command))
    application.add_handler(CommandHandler("pay", markpaid_command))
    application.add_handler(CommandHandler("setid", setid_command))
    application.add_handler(CommandHandler("setapprover", set_approver_command))
    application.add_handler(CommandHandler("setinterval", set_interval_command))
    application.add_handler(CommandHandler("set_interval", set_interval_command))
    application.add_handler(CommandHandler("interval", set_interval_command))
    application.add_handler(CommandHandler("invite", invite_member_command))
    application.add_handler(CommandHandler("addmember", invite_member_command))
    application.add_handler(CommandHandler("add_member", invite_member_command))
    application.add_handler(CallbackQueryHandler(admin_interval_callback, pattern=r"^adm_interval_"))
    application.add_handler(CallbackQueryHandler(close_invite_callback, pattern=r"^close_invite_"))
    application.add_handler(CommandHandler("testgroup", testgroup_command))
    application.add_handler(CommandHandler("announce", announce_command))
    application.add_handler(CommandHandler("postannouncement", announce_command))
    application.add_handler(CommandHandler("set_ai_key", set_ai_key_command))
    application.add_handler(CommandHandler("setaikey", set_ai_key_command))
    application.add_handler(CommandHandler("aikey", set_ai_key_command))
