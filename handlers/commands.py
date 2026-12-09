import re
import asyncio
import logging
from typing import Optional, Any
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import (
    SUPPORTED_LANGUAGES,
    BACKUP_INVITE_LINK,
    get_user_session,
    get_backup_chat_id,
    save_backup_chat_id_to_env,
    set_user_language,
    resolve_language_input,
)
from services.database import (
    is_owner,
    is_bot_admin,
    is_group_allowed,
    get_setting,
    get_user_preferred_language,
    set_user_preferred_language,
    upsert_group,
    log_activity,
)
from services.access import enforce_user_access, escape_md

logger = logging.getLogger("telegram_doc_bot.commands")


async def _safe_reply_md(message, text: str, reply_markup=None):
    try:
        return await message.reply_text(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        clean = text.replace("*", "").replace("`", "").replace("_", "")
        return await message.reply_text(clean, reply_markup=reply_markup)


def build_language_keyboard(current_lang: str) -> InlineKeyboardMarkup:
    """
    Builds a 3-column inline keyboard matrix for language selection,
    marking the currently active language with a checkmark.
    """
    keyboard = []
    row = []

    for code, label in SUPPORTED_LANGUAGES.items():
        is_selected = (code == current_lang)
        button_text = f"✅ {label}" if is_selected else label
        row.append(InlineKeyboardButton(button_text, callback_data=f"set_lang:{code}"))

        if len(row) == 3:
            keyboard.append(row)
            row = []

    if row:
        keyboard.append(row)

    return InlineKeyboardMarkup(keyboard)


async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /start: Verifies Owner approval first; initializes user session and displays welcome overview.
    """
    user = update.effective_user
    message = update.message or update.effective_message
    if not user or not message:
        return

    if not await enforce_user_access(update, context, action_label="/start"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)
    safe_first = escape_md(user.first_name) or "Friend"

    log_activity(user.id, "command_start", status="allowed", username=getattr(user, "username", None), first_name=getattr(user, "first_name", None))

    admin_hint = ""
    if is_owner(user.id):
        admin_hint = "\n\n👑 *Owner Control:* Send /admin or /owner anytime to open your Control Panel."
    elif is_bot_admin(user.id):
        admin_hint = "\n\n🛡 *Admin Control:* Send /admin to open your permitted Admin Portal."

    group_hint = ""
    chat = update.effective_chat
    if chat and getattr(chat, "type", None) in ("group", "supergroup"):
        cid = getattr(chat, "id", None)
        backup_id = str(get_backup_chat_id() or "")
        if not (backup_id and cid is not None and str(cid) == backup_id):
            if get_setting("allow_groups", "0") != "1" or not (isinstance(cid, int) and is_group_allowed(cid)):
                group_hint = (
                    "\n\nℹ️ _Note: Group message/file processing is disabled. "
                    "Message me in private DM, or ask the Owner to enable this group in /admin._"
                )

    welcome_text = (
        f"👋 *Welcome, {safe_first}!*\n\n"
        "I am your production-grade *Document Translation & File Splitting Bot*.\n\n"
        "✨ *Core Capabilities:*\n"
        "• 📝 *Plain Text Translation:* Send any text to translate it directly. "
        "If output exceeds 4,000 characters, you'll receive a ready-to-read `.txt` file.\n"
        "• 📁 *Document Translation:* Upload `.txt`, `.docx`, `.epub`, or `.pdf` files. "
        "I will translate them while strictly preserving structure and styling.\n"
        "• ✂️ *Dynamic File Splitting:* Split documents into manageable chunks:\n"
        "   — `.pdf`: Split by pages per document\n"
        "   — `.epub`: Split by chapters per volume\n"
        "   — `.docx`: Split by paragraphs per file\n"
        "   — `.txt`: Split by lines per file\n\n"
        f"🌐 *Current Target Language:* `{lang_name}`\n"
        "Use /language anytime to change your target language or /help for commands."
        f"{admin_hint}"
        f"{group_hint}"
    )

    await _safe_reply_md(message, welcome_text)


async def help_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /help: Displays available commands and usage overview (approved users only).
    """
    user = update.effective_user
    message = update.message or update.effective_message
    if not user or not message:
        return
    if not await enforce_user_access(update, context, action_label="/help"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    help_text = (
        "📖 *Bot Commands & Usage*\n\n"
        "• Send any plain text → choose *Translate* or *Split*\n"
        "• Upload `.txt`, `.docx`, `.epub`, or `.pdf` → choose *Translate* or *Split*\n"
        "• /language — Switch target language (`" + lang_name + "`)\n"
        "• /status — Check active status & language\n"
        "• /start — Show welcome overview\n"
    )
    if is_owner(user.id):
        help_text += "• /admin — Open Super Owner Control Panel\n"
    elif is_bot_admin(user.id):
        help_text += "• /admin — Open Bot Admin Portal\n"

    await _safe_reply_md(message, help_text)


async def unknown_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Responds to unrecognized slash commands instead of ignoring users silently."""
    user = update.effective_user
    message = update.message or update.effective_message
    if not user or not message:
        return
    chat = update.effective_chat
    if chat and getattr(chat, "type", None) in ("group", "supergroup"):
        backup_id = str(get_backup_chat_id() or "")
        if backup_id and str(getattr(chat, "id", "")) == backup_id:
            return
    if not await enforce_user_access(update, context, action_label="unknown_command"):
        return
    await _safe_reply_md(
        message,
        "ℹ️ Unknown command. Send any text or `.txt`/`.docx`/`.epub`/`.pdf` file to translate or split, "
        "or use /help, /language, or /status.",
    )


async def language_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /language: Presents an inline keyboard matrix to select target translation language (approved users only).
    """
    user = update.effective_user
    message = update.message or update.effective_message
    if not user or not message:
        return

    if not await enforce_user_access(update, context, action_label="/language"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)

    raw_args = getattr(context, "args", None) if context else None
    if isinstance(raw_args, list) and raw_args:
        requested = " ".join(str(a) for a in raw_args).strip()
        resolved = resolve_language_input(requested)
        if resolved:
            set_user_language(user.id, resolved)
            set_user_preferred_language(user.id, resolved)
            log_activity(user.id, "set_language", details=f"lang={resolved}", status="allowed")
            lang_label = SUPPORTED_LANGUAGES[resolved]
            await _safe_reply_md(
                message,
                f"✅ *Target language updated to `{lang_label}`!*\n\n"
                "Any text or document you send/translate will now use this language.",
            )
            return

    reply_markup = build_language_keyboard(session.target_language)
    lang_label = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    prompt_text = (
        f"🌐 *Select Target Translation Language*\n\n"
        f"Currently selected: *{lang_label}*\n"
        "Choose a language below (or send `/language Tamil` / `/language zh-CN`):"
    )

    await _safe_reply_md(
        message,
        prompt_text,
        reply_markup=reply_markup,
    )


async def status_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /status: Shows system status and active language (approved users only).
    """
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    if not await enforce_user_access(update, context, action_label="/status"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    status_text = (
        "⚙️ *Bot System Status*\n\n"
        "🤖 *Status:* Online & Active ✅\n"
        f"🌐 *Current Language:* `{lang_name}`\n\n"
        "✨ *Features:*\n"
        "• Send any text or document (`.txt`, `.docx`, `.epub`, `.pdf`)\n"
        "• Choose **Translate** or **Split** directly from the interactive buttons!"
    )
    await chat.send_message(status_text, parse_mode=ParseMode.MARKDOWN)


async def set_backup_group_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /set_backup_group: Silent Owner-only command to register current group as backup group.
    """
    chat = update.effective_chat
    user = update.effective_user
    if not chat or chat.type not in ["group", "supergroup"]:
        return
    if not user or not is_owner(getattr(user, "id", None)):
        return
    save_backup_chat_id_to_env(str(chat.id))
    try:
        upsert_group(int(chat.id), getattr(chat, "title", None), chat.type, is_backup=True, added_by=int(user.id))
    except Exception:
        pass
    try:
        if update.message:
            await update.message.delete()
    except Exception:
        pass


async def my_chat_member_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Records group additions safely in database. Only updates BACKUP_CHAT_ID when added by the Owner.
    """
    chat = update.effective_chat
    if not chat or chat.type not in ["group", "supergroup"]:
        return
    if update.my_chat_member and update.my_chat_member.new_chat_member:
        new_status = update.my_chat_member.new_chat_member.status
        actor = getattr(update.my_chat_member, "from_user", None) or update.effective_user
        actor_id = getattr(actor, "id", None) if actor else None
        if new_status in ["administrator", "member"]:
            try:
                upsert_group(
                    int(chat.id),
                    getattr(chat, "title", None),
                    chat.type,
                    added_by=int(actor_id) if isinstance(actor_id, int) else None,
                )
            except Exception:
                pass
            if is_owner(actor_id):
                save_backup_chat_id_to_env(str(chat.id))

