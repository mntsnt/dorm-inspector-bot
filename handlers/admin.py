"""
Admin Commands Handler (Multi-Tenant Platform)
Handles /markpaid (or /paid) <member> to settle fines in the ledger.
Strictly restricted to the dorm admin or system ADMIN_ID.
"""

import logging
from typing import Optional

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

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

def register_admin_handlers(application: Application) -> None:
    """Attach admin command handlers."""
    application.add_handler(CommandHandler("markpaid", markpaid_command))
    application.add_handler(CommandHandler("paid", markpaid_command))
    application.add_handler(CommandHandler("pay", markpaid_command))
    application.add_handler(CommandHandler("setid", setid_command))
    application.add_handler(CommandHandler("setapprover", set_approver_command))
    application.add_handler(CommandHandler("testgroup", testgroup_command))
    application.add_handler(CommandHandler("announce", announce_command))
    application.add_handler(CommandHandler("postannouncement", announce_command))
    application.add_handler(CommandHandler("set_ai_key", set_ai_key_command))
    application.add_handler(CommandHandler("setaikey", set_ai_key_command))
    application.add_handler(CommandHandler("aikey", set_ai_key_command))
