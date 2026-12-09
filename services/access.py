import logging
from typing import Optional, Tuple
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import (
    DEFAULT_OWNER_CONTACT,
    SUPPORTED_LANGUAGES,
    format_markdown_contact,
    get_owner_contact,
    get_owner_id,
    get_user_session,
    normalize_owner_contact,
)
from services.database import (
    is_owner,
    is_blocked,
    is_approved_user,
    is_bot_admin,
    upsert_user,
    upsert_group,
    create_or_get_pending_request,
    get_setting,
    get_user_preferred_language,
    increment_user_stat,
    log_activity,
)

logger = logging.getLogger("telegram_doc_bot.access")


def escape_md(text: Optional[str]) -> str:
    """Escapes Markdown v1 metacharacters safely while ignoring mock objects."""
    if not text or not isinstance(text, str):
        return ""
    out = text
    for ch in ("\\", "*", "_", "`", "[", "]"):
        out = out.replace(ch, "")
    return out.strip()


def _get_owner_contact_display() -> Tuple[str, str]:
    """Returns `(plain_contact, markdown_v1_safe_contact)` for user-facing notices."""
    raw = (get_setting("owner_contact", "") or get_owner_contact() or DEFAULT_OWNER_CONTACT).strip()
    plain = normalize_owner_contact(raw)
    return plain, format_markdown_contact(plain)


def _to_plain_fallback(text: str, plain_contact: str, md_contact: str) -> str:
    """Strips Markdown formatting for plain-text fallback without corrupting contact handles."""
    token = "__OWNER_CONTACT_PLACEHOLDER__"
    cleaned = text.replace(md_contact, token)
    cleaned = cleaned.replace("*", "").replace("`", "").replace("_", "").replace("\\", "")
    return cleaned.replace(token, plain_contact)


def _safe_str(val) -> Optional[str]:
    return val if isinstance(val, str) else None


def _safe_int(val) -> Optional[int]:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError:
            return None
    return None


def sync_session_language_from_db(user_id: int) -> None:
    """Loads user's persisted preferred language into active in-memory session."""
    session = get_user_session(user_id)
    db_lang = get_user_preferred_language(user_id)
    if db_lang in SUPPORTED_LANGUAGES:
        session.target_language = db_lang


async def send_safe_message(bot, chat_id: int, text: str, reply_markup=None) -> None:
    """Sends a Markdown message with automatic plain-text fallback and error suppression."""
    if not bot or not chat_id:
        return
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.MARKDOWN,
        )
    except BadRequest:
        clean = text.replace("*", "").replace("`", "").replace("_", "")
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=clean,
                reply_markup=reply_markup,
                parse_mode=None,
            )
        except Exception as exc:
            logger.debug(f"Failed plain fallback send_message to {chat_id}: {exc}")
    except Exception as exc:
        logger.debug(f"Could not deliver message to {chat_id}: {exc}")


async def _reply_access_notice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    md_text: str,
    plain_text: str,
) -> None:
    """Delivers access denial or maintenance notices reliably via reply, plain fallback, or direct chat send."""
    msg = update.effective_message
    if msg:
        try:
            await msg.reply_text(md_text, parse_mode=ParseMode.MARKDOWN)
            return
        except BadRequest:
            try:
                await msg.reply_text(plain_text)
                return
            except Exception:
                pass
        except Exception:
            pass

    chat = update.effective_chat
    if chat and hasattr(chat, "send_message"):
        try:
            await chat.send_message(md_text, parse_mode=ParseMode.MARKDOWN)
            return
        except BadRequest:
            try:
                await chat.send_message(plain_text)
                return
            except Exception:
                pass
        except Exception:
            pass

    bot_inst = getattr(context, "bot", None) if context else None
    if bot_inst and chat:
        await send_safe_message(bot_inst, chat.id, md_text)


async def notify_owner_approval_request(
    bot,
    user,
    chat,
    action_label: str = "bot access",
) -> bool:
    """
    Sends an approval notification to the Permanent Super Owner (OWNER_ID)
    with full requester details and inline APPROVE / REJECT / BLOCK controls.
    Never exposes OWNER_ID or secrets to non-owners.
    """
    owner_id = get_owner_id()
    if not owner_id or not bot or not user:
        return False

    if get_setting("notify_owner_on_request", "1") != "1":
        return False

    uid = user.id
    safe_first = escape_md(_safe_str(getattr(user, "first_name", None))) or "Unknown"
    raw_username = _safe_str(getattr(user, "username", None))
    uname_display = f"`@{raw_username.replace('`', '')}`" if raw_username else "None"

    if chat:
        c_type = _safe_str(getattr(chat, "type", None)) or "private"
        c_title = escape_md(_safe_str(getattr(chat, "title", None)))
        c_id = _safe_int(getattr(chat, "id", None)) or uid
        if c_type == "private":
            chat_info = f"Private Chat (`{c_id}`)"
        else:
            chat_info = f"{c_title or 'Group'} ({c_type}, ID: `{c_id}`)"
    else:
        chat_info = f"Private Chat (`{uid}`)"

    msg_text = (
        "🔔 *New Access Approval Request*\n\n"
        f"👤 *Name:* {safe_first}\n"
        f"🔖 *Username:* {uname_display}\n"
        f"🆔 *User ID:* `{uid}`\n"
        f"💬 *Chat:* {chat_info}\n"
        f"📌 *Action:* `{str(action_label).replace('`', '')}`\n\n"
        "Choose an action below:"
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ APPROVE", callback_data=f"adm:apr:{uid}"),
                InlineKeyboardButton("❌ REJECT", callback_data=f"adm:rej:{uid}"),
            ],
            [
                InlineKeyboardButton("⛔ BLOCK USER", callback_data=f"adm:blk:{uid}"),
            ],
        ]
    )

    await send_safe_message(bot, owner_id, msg_text, reply_markup=keyboard)
    return True


async def enforce_user_access(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action_label: str = "use bot",
    is_callback: bool = False,
) -> bool:
    """
    Central authorization gate executed on incoming commands, messages, file uploads, and callbacks.
    Security Guarantees:
    - Always authenticates strictly using update.effective_user.id (ignores forwarded origin & group admin status).
    - Blocked users are immediately denied and cannot generate pending requests.
    - Unapproved users receive an access request notice while Owner gets a deduplicated approval prompt.
    - Owner always passes cleanly.
    """
    user = update.effective_user
    chat = update.effective_chat

    if not user:
        return False

    uid = _safe_int(getattr(user, "id", None))
    if uid is None:
        return False

    # Record user interaction metadata
    upsert_user(
        user_id=uid,
        username=_safe_str(getattr(user, "username", None)),
        first_name=_safe_str(getattr(user, "first_name", None)),
        last_name=_safe_str(getattr(user, "last_name", None)),
    )

    chat_id_val: Optional[int] = None
    chat_type_val: Optional[str] = None
    chat_title_val: Optional[str] = None
    if chat:
        chat_type_val = _safe_str(getattr(chat, "type", None))
        chat_title_val = _safe_str(getattr(chat, "title", None))
        chat_id_val = _safe_int(getattr(chat, "id", None))

        if chat_type_val in ("group", "supergroup") and chat_id_val is not None:
            upsert_group(chat_id=chat_id_val, title=chat_title_val, chat_type=chat_type_val)

    # 1. Permanent Super Owner always passes
    if is_owner(uid):
        sync_session_language_from_db(uid)
        return True

    # 2. Blocked users are strictly denied across private/group chats & callbacks
    if is_blocked(uid):
        log_activity(
            uid,
            f"denied_blocked:{action_label}",
            details="Blocked user attempted interaction",
            status="denied",
            username=getattr(user, "username", None),
            first_name=getattr(user, "first_name", None),
            chat_id=chat_id_val,
            chat_type=chat_type_val,
        )
        plain_contact, md_contact = _get_owner_contact_display()
        blocked_text = (
            "⛔ *Access Denied*\n\n"
            "You are blocked from using this bot.\n"
            f"📩 *Contact:* {md_contact}"
        )
        if is_callback and update.callback_query:
            try:
                await update.callback_query.answer(
                    f"⛔ You are blocked from using this bot. Contact {plain_contact}.",
                    show_alert=True,
                )
            except Exception:
                pass
        else:
            await _reply_access_notice(
                update,
                context,
                blocked_text,
                _to_plain_fallback(blocked_text, plain_contact, md_contact),
            )
        return False

    # 3. Maintenance mode guard (allows Owner/Admins only if approved; blocks general usage cleanly)
    if get_setting("maintenance_mode", "0") == "1" and not is_bot_admin(uid):
        plain_contact, md_contact = _get_owner_contact_display()
        maint_text = (
            "🛠 *Maintenance Mode Active*\n\n"
            "The bot is temporarily under maintenance. Please try again later.\n"
            f"📩 *Contact:* {md_contact}"
        )
        if is_callback and update.callback_query:
            try:
                await update.callback_query.answer(
                    f"🛠 Bot is under maintenance. Contact {plain_contact}.",
                    show_alert=True,
                )
            except Exception:
                pass
        else:
            await _reply_access_notice(
                update,
                context,
                maint_text,
                _to_plain_fallback(maint_text, plain_contact, md_contact),
            )
        return False

    # 4. Explicit Owner Approval Check (Group Admins and Bot Admins are NOT auto-approved for translation)
    if is_approved_user(uid):
        sync_session_language_from_db(uid)
        return True

    # User is NOT approved -> Create/update single pending request & alert Owner once
    log_activity(
        uid,
        f"denied_unapproved:{action_label}",
        details="Unapproved access attempt",
        status="denied",
        username=getattr(user, "username", None),
        first_name=getattr(user, "first_name", None),
        chat_id=chat_id_val,
        chat_type=chat_type_val,
    )

    _, should_notify = create_or_get_pending_request(
        user_id=uid,
        username=getattr(user, "username", None),
        first_name=getattr(user, "first_name", None),
        chat_id=chat_id_val,
        chat_type=chat_type_val,
        chat_title=chat_title_val,
    )

    if should_notify:
        bot_inst = getattr(context, "bot", None) if context else None
        if not bot_inst:
            bot_inst = getattr(update, "_bot", None)
        await notify_owner_approval_request(bot_inst, user, chat, action_label=action_label)

    plain_contact, md_contact = _get_owner_contact_display()
    deny_text = (
        "🔒 *Approval Required*\n\n"
        "You do not have permission to use this bot yet.\n"
        "An access request has been sent to the *Bot Owner* for approval.\n\n"
        f"📩 *Contact Owner:* {md_contact}\n"
        "_Please wait until the Owner approves your request._"
    )
    if is_callback and update.callback_query:
        try:
            await update.callback_query.answer(
                f"🔒 Approval required. Contact {plain_contact}.",
                show_alert=True,
            )
        except Exception:
            pass
    else:
        await _reply_access_notice(
            update,
            context,
            deny_text,
            _to_plain_fallback(deny_text, plain_contact, md_contact),
        )

    return False


async def record_usage_event(
    bot,
    user,
    chat,
    stat_type: str,
    action: str,
    details: str = "",
) -> None:
    """Updates persistent translation/split counts, logs activity, and optionally alerts Owner."""
    if not user:
        return
    try:
        uid = int(user.id)
    except (TypeError, ValueError):
        return

    chat_id_val = None
    chat_type_val = None
    if chat:
        chat_type_val = getattr(chat, "type", None)
        try:
            chat_id_val = int(chat.id)
        except (TypeError, ValueError):
            chat_id_val = None

    if stat_type in ("translation", "split"):
        increment_user_stat(uid, stat_type)

    log_activity(
        uid,
        action=action,
        details=details,
        status="allowed",
        username=getattr(user, "username", None),
        first_name=getattr(user, "first_name", None),
        chat_id=chat_id_val,
        chat_type=chat_type_val,
    )

    owner_id = get_owner_id()
    if owner_id and not is_owner(uid) and get_setting("notify_owner_on_usage", "0") == "1" and bot:
        safe_name = escape_md(getattr(user, "first_name", None)) or "User"
        uname = f" (@{escape_md(user.username)})" if getattr(user, "username", None) else ""
        alert_text = (
            f"📡 *Bot Usage Alert*\n"
            f"👤 *User:* {safe_name}{uname} (`{uid}`)\n"
            f"⚡ *Action:* `{escape_md(action)}`\n"
            f"📄 *Details:* `{escape_md(details)}`"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("⛔ Block User", callback_data=f"adm:blk:{uid}"),
                    InlineKeyboardButton("🚫 Revoke", callback_data=f"adm:rev:{uid}"),
                ]
            ]
        )
        await send_safe_message(bot, owner_id, alert_text, reply_markup=kb)
