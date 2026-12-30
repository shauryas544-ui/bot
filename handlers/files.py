import io
import os
import time
import asyncio
import logging
from typing import Optional
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode, ChatAction
from telegram.error import RetryAfter, TimedOut, BadRequest
from telegram.ext import ContextTypes

from config import (
    SUPPORTED_EXTENSIONS,
    SUPPORTED_LANGUAGES,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    TEMP_DIR,
    THREAD_POOL,
    get_user_session,
    get_valid_active_file,
    set_active_file,
    clear_active_file,
    set_awaiting_split,
    sanitize_filename,
    cleanup_expired_temp_files,
)
from services.translator import translate_text
from services.splitter import split_file
from services.backup import (
    send_to_backup_channel_silent,
    send_backup_message_silent,
    format_split_backup_caption,
    format_text_backup_caption,
    format_direct_text_backup,
)
from config import save_backup_chat_id_to_env, get_backup_chat_id
from services.database import is_group_allowed, get_setting, get_user_preferred_language, upsert_group
from services.access import enforce_user_access, record_usage_event
from handlers.admin import handle_admin_text_input

logger = logging.getLogger("telegram_doc_bot.files")


def _strip_md_for_fallback(text: str) -> str:
    return text.replace("*", "").replace("`", "").replace("_", "")


async def _safe_reply_md(message, text: str, reply_markup=None):
    try:
        return await message.reply_text(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        return await message.reply_text(_strip_md_for_fallback(text), reply_markup=reply_markup)


async def _safe_send_md(chat, text: str, reply_markup=None):
    try:
        return await chat.send_message(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        return await chat.send_message(_strip_md_for_fallback(text), reply_markup=reply_markup)


async def _safe_edit_md(msg, text: str, reply_markup=None):
    try:
        return await msg.edit_text(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return msg
        return await msg.edit_text(_strip_md_for_fallback(text), reply_markup=reply_markup)


def _is_group_processing_permitted(chat) -> bool:
    """
    Checks whether passive text/document processing is allowed in the current chat.
    - Private chats: allowed (still subject to per-user Owner approval!).
    - Secret backup group & unapproved/disabled groups: returns False silently to protect privacy.
    - Owner-enabled groups: returns True, while still requiring individual per-user Owner approval.
    """
    if not chat:
        return True
    c_type = getattr(chat, "type", "private")
    if c_type not in ("group", "supergroup"):
        return True
    raw_cid = getattr(chat, "id", None)
    if not isinstance(raw_cid, int) or isinstance(raw_cid, bool):
        return False
    cid = raw_cid

    backup_id = str(get_backup_chat_id() or "")
    if backup_id and str(cid) == backup_id:
        return False

    upsert_group(cid, getattr(chat, "title", None), c_type)
    if get_setting("allow_groups", "0") != "1":
        return False
    return is_group_allowed(cid)


def _is_direct_bot_interaction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    msg = update.message or update.effective_message
    if not msg:
        return False
    doc = getattr(msg, "document", None)
    if doc is not None and isinstance(getattr(doc, "file_id", None), str):
        return True
    bot_obj = getattr(context, "bot", None) if context else None
    bot_id = getattr(bot_obj, "id", None)
    reply_msg = getattr(msg, "reply_to_message", None)
    if isinstance(bot_id, int) and not isinstance(bot_id, bool) and reply_msg is not None:
        reply_from = getattr(reply_msg, "from_user", None)
        if getattr(reply_from, "id", None) == bot_id:
            return True
    bot_uname = getattr(bot_obj, "username", None)
    if isinstance(bot_uname, str) and bot_uname:
        tag = f"@{bot_uname.lower()}"
        for field_name in ("text", "caption"):
            val = getattr(msg, field_name, None)
            if isinstance(val, str) and tag in val.lower():
                return True
    return False


async def _ensure_group_or_direct_notice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action_label: str,
) -> bool:
    chat = update.effective_chat
    if _is_group_processing_permitted(chat):
        return True
    c_type = getattr(chat, "type", "private") if chat else "private"
    if c_type not in ("group", "supergroup"):
        return True
    raw_cid = getattr(chat, "id", None)
    backup_id = str(get_backup_chat_id() or "")
    if backup_id and raw_cid is not None and str(raw_cid) == backup_id:
        return False
    if not _is_direct_bot_interaction(update, context):
        return False
    if not await enforce_user_access(update, context, action_label=action_label):
        return False
    msg = update.message or update.effective_message
    if msg:
        await _safe_reply_md(
            msg,
            "🔒 *Group Processing Disabled*\n\n"
            "Please message me directly in private DM, or ask the Bot Owner to enable this group in `/admin` → *Group Management*.",
        )
    return False


def format_file_size(size_bytes: int) -> str:
    """Format bytes to human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.2f} MB"


async def safe_send_document_with_retry(
    chat,
    document_path: str,
    filename: str,
    caption: Optional[str] = None,
    parse_mode: Optional[str] = None,
    max_retries: int = 3,
) -> None:
    """
    Safely transmits a document to Telegram, catching rate limits (RetryAfter)
    and timeouts with exponential backoff.
    """
    for attempt in range(max_retries):
        try:
            with open(document_path, "rb") as doc_file:
                await chat.send_document(
                    document=doc_file,
                    filename=filename,
                    caption=caption,
                    parse_mode=parse_mode,
                    read_timeout=120,
                    write_timeout=120,
                )
            return
        except BadRequest as b_err:
            if parse_mode:
                try:
                    with open(document_path, "rb") as doc_file:
                        await chat.send_document(
                            document=doc_file,
                            filename=filename,
                            caption=caption,
                            parse_mode=None,
                            read_timeout=120,
                            write_timeout=120,
                        )
                    return
                except Exception:
                    pass
            logger.error(f"Failed to send document: {b_err}")
            raise
        except RetryAfter as flood_err:
            wait_time = flood_err.retry_after + 1
            logger.warning(
                f"Telegram rate limit hit during upload. Sleeping for {wait_time}s (attempt {attempt + 1}/{max_retries})..."
            )
            await asyncio.sleep(wait_time)
        except TimedOut:
            if attempt == max_retries - 1:
                raise
            logger.warning(f"Telegram upload timed out. Retrying in 1s (attempt {attempt + 1}/{max_retries})...")
            await asyncio.sleep(1.0)


async def document_upload_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles incoming documents (.txt, .docx, .epub, .pdf).
    Requires Owner approval before downloading or processing any file.
    """
    if not await _ensure_group_or_direct_notice(update, context, action_label="upload_document"):
        return

    message = update.message or update.effective_message
    if not message or not message.document:
        return

    user = update.effective_user
    if not user:
        return

    if not await enforce_user_access(update, context, action_label="upload_document"):
        return

    doc = message.document
    original_filename = doc.file_name or "document"
    safe_label_name = original_filename.replace("`", "'")
    ext = os.path.splitext(original_filename)[1].lower()

    # Validate file format
    if ext not in SUPPORTED_EXTENSIONS:
        supported_list = ", ".join(f"`{e}`" for e in sorted(SUPPORTED_EXTENSIONS))
        await _safe_reply_md(
            message,
            f"⚠️ *Unsupported File Format*\n\n"
            f"Received: `{safe_label_name}`\n"
            f"Supported document formats are: {supported_list}\n\n"
            "Please send a valid `.txt`, `.docx`, `.epub`, or `.pdf` file.",
        )
        return

    # Telegram bot download size limit (20 MB for standard bot tokens)
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await _safe_reply_md(
            message,
            "⚠️ *File Too Large*\n\n"
            f"The file `{safe_label_name}` ({format_file_size(doc.file_size)}) "
            "exceeds Telegram's 20 MB bot download limit.\n"
            "Please upload a smaller file.",
        )
        return

    # Ephemeral download setup
    safe_name = sanitize_filename(original_filename)
    timestamp = int(time.time())
    temp_filename = f"temp_{user.id}_{timestamp}_{safe_name}"
    local_temp_path = os.path.join(TEMP_DIR, temp_filename)

    status_msg = await _safe_reply_md(message, "📥 *Downloading file asynchronously...*")

    try:
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(custom_path=local_temp_path)
    except Exception as e:
        logger.error(f"Failed to download document from Telegram: {e}")
        # Clean partial download if it exists
        if os.path.exists(local_temp_path):
            try:
                os.remove(local_temp_path)
            except OSError:
                pass
        await _safe_edit_md(status_msg, "❌ *Failed to download file from Telegram.* Please try again.")
        return

    # Save to user session buffer
    set_active_file(user.id, path=local_temp_path, name=original_filename, ext=ext)

    # Proactively clean up any stale files from abandoned sessions
    try:
        cleanup_expired_temp_files()
    except Exception:
        pass

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    # Present action keyboard
    keyboard = [
        [
            InlineKeyboardButton("🌐 Translate File", callback_data="action_translate"),
            InlineKeyboardButton("✂️ Split File", callback_data="action_split"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    file_size_str = format_file_size(doc.file_size or 0)
    caption_text = (
        f"📁 *Document Received:*\n`{safe_label_name}` ({file_size_str})\n\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        "Select an action to proceed:"
    )

    await _safe_edit_md(status_msg, caption_text, reply_markup=reply_markup)


async def unsupported_media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Informs users sending photos, videos, voice notes, stickers, or audio
    that only text and documents (.txt, .docx, .epub, .pdf) are supported.
    """
    if not await _ensure_group_or_direct_notice(update, context, action_label="media_message"):
        return
    if not await enforce_user_access(update, context, action_label="media_message"):
        return
    message = update.message or update.effective_message
    if message:
        await _safe_reply_md(
            message,
            "⚠️ *Unsupported Media Type*\n\n"
            "I can only process documents in `.txt`, `.docx`, `.epub`, or `.pdf` format, "
            "or plain text messages for direct translation.\n\n"
            "Please send a document file (.txt, .docx, .epub, .pdf) as an uncompressed attachment.",
        )


async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handles plain text messages:
    - Consumes active Owner/Admin ID prompts first.
    - Enforces Owner approval strictly before translation or splitting.
    """
    if not await _ensure_group_or_direct_notice(update, context, action_label="text_message"):
        return

    message = update.message or update.effective_message
    if not message or not message.text:
        return

    user = update.effective_user
    if not user:
        return

    if await handle_admin_text_input(update, context):
        return

    if not await enforce_user_access(update, context, action_label="text_message"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    raw_text = message.text.strip()

    # -----------------------------------------------------------------------
    # Case 1: User is responding to "Split File" prompt with count or size
    # -----------------------------------------------------------------------
    if session.awaiting_split_count:
        try:
            from services.splitter import parse_split_input
            split_mode, split_value = parse_split_input(raw_text, default_mode=getattr(session, "split_mode", "count"))
        except ValueError as err:
            await message.reply_text(
                f"⚠️ *Invalid input!*\n{err}\n\nPlease enter a number (e.g. `50`) or size (e.g. `500KB`, `2MB`).",
                parse_mode=ParseMode.MARKDOWN,
            )
            return

        # Valid input received: Reset awaiting flag
        set_awaiting_split(user.id, False)

        active_file = get_valid_active_file(user.id)
        if not active_file:
            await message.reply_text(
                "⚠️ *Session Expired*\n"
                "Your uploaded document session has expired (files are kept for 30 minutes). "
                "Please upload your document again to proceed.",
                parse_mode=ParseMode.MARKDOWN,
            )
            clear_active_file(user.id, remove_file=False)
            return

        from config import format_file_size
        if split_mode == "size":
            split_desc = f"max size ~{format_file_size(split_value)}"
        else:
            split_desc = f"chunks of {split_value}"

        status_msg = await message.reply_text(
            f"✂️ *Splitting `{active_file.name}` ({split_desc})...*\n"
            "Please wait...",
            parse_mode=ParseMode.MARKDOWN,
        )

        generated_parts = []

        try:
            loop = asyncio.get_running_loop()
            # Offload heavy splitting to dedicated ThreadPoolExecutor
            generated_parts = await loop.run_in_executor(
                THREAD_POOL,
                split_file,
                active_file.path,
                active_file.ext,
                split_value,
                active_file.name,
                split_mode,
            )

            total_parts = len(generated_parts)
            await status_msg.edit_text(
                f"📤 *Generated {total_parts} part(s). Transmitting files...*",
                parse_mode=ParseMode.MARKDOWN,
            )

            # Send all resulting parts sequentially with rate-limit protection
            bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
            for idx, part_path in enumerate(generated_parts, start=1):
                part_ext = os.path.splitext(part_path)[1]
                part_display_name = f"part_{idx}{part_ext}"
                await safe_send_document_with_retry(
                    chat=update.effective_chat,
                    document_path=part_path,
                    filename=part_display_name,
                    caption=f"📦 Part {idx} of {total_parts}",
                )

                # Politeness delay to avoid Telegram flood limits on rapid multi-file uploads
                if idx < total_parts:
                    await asyncio.sleep(0.3)

            await update.effective_chat.send_message(
                f"✅ *Splitting Completed!*\nSent {total_parts} file part(s).",
                parse_mode=ParseMode.MARKDOWN,
            )

            try:
                await record_usage_event(
                    bot_inst,
                    user,
                    update.effective_chat,
                    stat_type="split",
                    action="split_file",
                    details=f"{active_file.name} -> {total_parts} parts ({split_desc})",
                )
            except Exception:
                pass

        except Exception as exc:
            logger.error(f"Error executing file split: {exc}", exc_info=True)
            safe_err = str(exc).replace("`", "'")
            try:
                await update.effective_chat.send_message(
                    f"❌ *Splitting Failed:*\n`{safe_err}`\n\nPlease try again.",
                    parse_mode=ParseMode.MARKDOWN,
                )
            except Exception:
                await update.effective_chat.send_message(
                    f"❌ Splitting Failed: {safe_err}\n\nPlease try again."
                )
        finally:
            # Ephemeral File Lifecycle: Delete all generated parts immediately after transmission
            for p in generated_parts:
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError as e:
                        logger.warning(f"Failed to remove split part {p}: {e}")

            # Delete original temporary file and clear active session
            clear_active_file(user.id, remove_file=True)

            try:
                await status_msg.delete()
            except Exception:
                pass

        return

    # -----------------------------------------------------------------------
    # Case 2: Plain Text Action Selection (Translate Text or Split Text)
    # -----------------------------------------------------------------------
    safe_name = f"text_{user.id}_{int(time.time())}.txt"
    temp_path = os.path.join(TEMP_DIR, safe_name)
    with open(temp_path, "w", encoding="utf-8") as f:
        f.write(raw_text)

    set_active_file(user.id, path=temp_path, name="text_message.txt", ext=".txt")
    session.active_text = raw_text

    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)
    keyboard = [
        [
            InlineKeyboardButton("🌐 Translate Text", callback_data="action_translate"),
            InlineKeyboardButton("✂️ Split Text", callback_data="action_split"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    preview = (raw_text[:120] + "...") if len(raw_text) > 120 else raw_text
    clean_preview = preview.replace("*", "").replace("`", "").replace("_", "").replace("\\", "").strip()
    preview_line = f"_{clean_preview}_" if clean_preview else "`(text buffered)`"

    await _safe_reply_md(
        message,
        f"📝 *Text Received:* ({len(raw_text):,} characters)\n"
        f"{preview_line}\n\n"
        f"🌐 *Target Language:* `{lang_name}`\n\n"
        "Select an action to proceed:",
        reply_markup=reply_markup,
    )

