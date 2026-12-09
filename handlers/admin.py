import logging
from typing import Any, Dict, List, Optional
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import (
    DEFAULT_OWNER_CONTACT,
    SUPPORTED_LANGUAGES,
    format_markdown_contact,
    get_owner_contact,
    get_user_session,
    normalize_owner_contact,
    set_awaiting_admin_action,
    clear_active_file,
    get_backup_chat_id,
    mask_token,
    BOT_TOKEN,
)
from services.database import (
    VALID_ADMIN_PERMISSIONS,
    is_owner,
    is_bot_admin,
    is_approved_user,
    has_permission,
    get_admin_permissions,
    approve_user,
    reject_user,
    revoke_user,
    block_user,
    unblock_user,
    add_bot_admin,
    remove_bot_admin,
    toggle_admin_permission,
    list_admins,
    list_pending_requests,
    list_approved_users,
    list_blocked_users,
    list_recent_activity,
    list_recent_users,
    list_groups,
    toggle_group_allowed,
    get_setting,
    set_setting,
    get_bot_stats,
    upsert_user,
    log_activity,
    resolve_db_path,
)
from services.access import escape_md, send_safe_message
from services.state_sync import get_sync_status_summary, push_cloud_state

logger = logging.getLogger("telegram_doc_bot.admin")

PAGE_SIZE = 5


def _format_user_label(row: Dict[str, Any]) -> str:
    uid = row.get("user_id")
    fname = escape_md(row.get("first_name")) or "User"
    uname = f"@{escape_md(row['username'])}" if row.get("username") else "no-username"
    return f"{fname} ({uname}) [`{uid}`]"


def _denied_admin_text() -> str:
    return (
        "⛔ *Unauthorized Access*\n\n"
        "Admin Portal is restricted strictly to authorized Bot Administrators and the Bot Owner.\n"
        "_Telegram Group Admin status does not grant Bot Admin Portal access._"
    )


def build_dashboard_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """
    Builds role-aware Admin Dashboard keyboard:
    - Owner sees all 11+ controls.
    - Trusted Bot Admins see ONLY controls matching their explicit permissions.
    """
    perms = get_admin_permissions(user_id)
    owner_flag = perms.get("is_owner", False)
    rows: List[List[InlineKeyboardButton]] = []

    if owner_flag or perms.get("can_approve_users"):
        rows.append([
            InlineKeyboardButton("⏳ Pending Requests", callback_data="adm:pending:0"),
            InlineKeyboardButton("✅ Approve User", callback_data="adm:prompt:approve"),
        ])
        rows.append([
            InlineKeyboardButton("❌ Reject User", callback_data="adm:prompt:reject"),
            InlineKeyboardButton("🚫 Revoke Access", callback_data="adm:prompt:revoke"),
        ])

    row_users: List[InlineKeyboardButton] = []
    if owner_flag or perms.get("can_view_users"):
        row_users.append(InlineKeyboardButton("👥 All Approved Users", callback_data="adm:approved:0"))
        row_users.append(InlineKeyboardButton("📡 Who's Using (Live)", callback_data="adm:activity:0"))
    if row_users:
        rows.append(row_users)

    if owner_flag or perms.get("can_block_users"):
        rows.append([
            InlineKeyboardButton("⛔ Block User", callback_data="adm:prompt:block"),
            InlineKeyboardButton("🔓 Unblock User", callback_data="adm:blocked:0"),
        ])

    row_stats_groups: List[InlineKeyboardButton] = []
    if owner_flag or perms.get("can_view_stats"):
        row_stats_groups.append(InlineKeyboardButton("📊 Bot Statistics", callback_data="adm:stats"))
    if owner_flag or perms.get("can_manage_groups"):
        row_stats_groups.append(InlineKeyboardButton("🏘 Group Management", callback_data="adm:groups:0"))
    if row_stats_groups:
        rows.append(row_stats_groups)

    if owner_flag:
        rows.append([
            InlineKeyboardButton("🛡 Admin Management", callback_data="adm:admins:0"),
            InlineKeyboardButton("⚙️ Bot Settings", callback_data="adm:settings"),
        ])

    rows.append([InlineKeyboardButton("🔄 Refresh Dashboard", callback_data="adm:home")])
    return InlineKeyboardMarkup(rows)


def render_dashboard_text(user_id: int) -> str:
    stats = get_bot_stats()
    owner_flag = is_owner(user_id)
    role_title = "👑 *SUPER OWNER CONTROL PANEL*" if owner_flag else "🛡 *BOT ADMIN PORTAL*"
    maint = "ON 🛠" if get_setting("maintenance_mode", "0") == "1" else "OFF ✅"
    usage_alerts = "ON 📡" if get_setting("notify_owner_on_usage", "0") == "1" else "OFF"
    return (
        f"{role_title}\n\n"
        f"👥 *Total Users:* `{stats['total_users']}` | ✅ *Approved:* `{stats['approved_users']}`\n"
        f"⏳ *Pending:* `{stats['pending_requests']}` | ⛔ *Blocked:* `{stats['blocked_users']}`\n"
        f"🛡 *Bot Admins:* `{stats['bot_admins']}` | 🏘 *Groups:* `{stats['groups']}`\n"
        f"🌐 *Translations:* `{stats['total_translations']}` | ✂️ *Splits:* `{stats['total_splits']}`\n"
        f"⚙️ *Maintenance:* `{maint}` | *Live Usage Alerts:* `{usage_alerts}`\n\n"
        "_Select a control below:_"
    )


async def _reply_or_edit(query, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest as exc:
        err = str(exc).lower()
        if "not modified" in err:
            return
        clean = text.replace("*", "").replace("`", "").replace("_", "")
        try:
            await query.edit_message_text(clean, reply_markup=reply_markup, parse_mode=None)
        except Exception:
            if query.message:
                await query.message.reply_text(clean, reply_markup=reply_markup)


# ---------------------------------------------------------------------------
# Entry Commands: /admin, /owner, /panel
# ---------------------------------------------------------------------------

async def admin_panel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Opens the Owner Control Panel or restricted Bot Admin Portal.
    Strictly rejects approved users, unapproved users, blocked users, and Telegram Group Admins.
    """
    user = update.effective_user
    if not user or not update.effective_message:
        return

    try:
        uid = int(user.id)
    except (TypeError, ValueError):
        return

    if not is_bot_admin(uid):
        log_activity(uid, "unauthorized_admin_panel", details="Attempted /admin or /owner", status="denied")
        await update.effective_message.reply_text(_denied_admin_text(), parse_mode=ParseMode.MARKDOWN)
        return

    upsert_user(uid, getattr(user, "username", None), getattr(user, "first_name", None))
    set_awaiting_admin_action(uid, None)
    text = render_dashboard_text(uid)
    kb = build_dashboard_keyboard(uid)
    try:
        await update.effective_message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        await update.effective_message.reply_text(
            text.replace("*", "").replace("`", "").replace("_", ""),
            reply_markup=kb,
        )


async def cancel_admin_action_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not update.effective_message:
        return
    try:
        uid = int(user.id)
    except (TypeError, ValueError):
        return
    if not is_bot_admin(uid):
        return
    set_awaiting_admin_action(uid, None)
    await update.effective_message.reply_text("✅ Cancelled active admin prompt. Use /admin to return to dashboard.")


# ---------------------------------------------------------------------------
# Dynamic Admin & Access Management Commands
# ---------------------------------------------------------------------------

def _parse_target_id_arg(args: Optional[List[str]]) -> Optional[int]:
    if not args:
        return None
    raw = args[0].strip().lstrip("@")
    try:
        return int(raw)
    except ValueError:
        return None


async def addadmin_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/addadmin USER_ID (Strictly Owner-Only)."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not is_owner(uid):
        log_activity(uid, "denied_addadmin", status="denied")
        await msg.reply_text("⛔ Only the Permanent Super Owner can execute `/addadmin`.", parse_mode=ParseMode.MARKDOWN)
        return

    target_id = _parse_target_id_arg(getattr(context, "args", None))
    if target_id is None:
        await msg.reply_text("Usage: `/addadmin USER_ID`\nExample: `/addadmin 123456789`", parse_mode=ParseMode.MARKDOWN)
        return

    try:
        ok, info = add_bot_admin(target_id, uid)
        await msg.reply_text(("✅ " if ok else "⚠️ ") + info, parse_mode=ParseMode.MARKDOWN)
        if ok and getattr(context, "bot", None):
            await send_safe_message(
                context.bot,
                target_id,
                "🛡 *Admin Role Granted*\n\nThe Bot Owner has granted you Bot Administrator Portal access.\nUse /admin to view your permitted dashboard.",
            )
    except PermissionError as exc:
        await msg.reply_text(f"⛔ {exc}")


async def removeadmin_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/removeadmin USER_ID (Strictly Owner-Only; protects Owner)."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not is_owner(uid):
        log_activity(uid, "denied_removeadmin", status="denied")
        await msg.reply_text("⛔ Only the Permanent Super Owner can execute `/removeadmin`.", parse_mode=ParseMode.MARKDOWN)
        return

    target_id = _parse_target_id_arg(getattr(context, "args", None))
    if target_id is None:
        await msg.reply_text("Usage: `/removeadmin USER_ID`\nExample: `/removeadmin 123456789`", parse_mode=ParseMode.MARKDOWN)
        return

    try:
        ok, info = remove_bot_admin(target_id, uid)
        await msg.reply_text(("✅ " if ok else "⚠️ ") + info, parse_mode=ParseMode.MARKDOWN)
    except PermissionError as exc:
        await msg.reply_text(f"⛔ {exc}")


async def listadmins_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/listadmins (Strictly Owner-Only)."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not is_owner(uid):
        log_activity(uid, "denied_listadmins", status="denied")
        await msg.reply_text("⛔ Only the Permanent Super Owner can view `/listadmins`.", parse_mode=ParseMode.MARKDOWN)
        return

    admins = list_admins()
    if not admins:
        await msg.reply_text("🛡 *Bot Administrators*\n\nNo additional administrators configured.\nUse `/addadmin USER_ID` to add one.", parse_mode=ParseMode.MARKDOWN)
        return

    lines = ["🛡 *Bot Administrators*\n"]
    for a in admins:
        perms_on = [p.replace("can_", "") for p in VALID_ADMIN_PERMISSIONS if a.get(p)]
        perm_str = ", ".join(perms_on) if perms_on else "none"
        trans_tag = "Approved ✅" if a.get("also_approved") else "Admin-only (no translate)"
        lines.append(f"• {_format_user_label(a)}\n  Perms: `{perm_str}` | Trans: `{trans_tag}`")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def approve_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not (is_owner(uid) or has_permission(uid, "can_approve_users")):
        await msg.reply_text("⛔ Permission denied.")
        return
    target_id = _parse_target_id_arg(getattr(context, "args", None))
    if target_id is None:
        await msg.reply_text("Usage: `/approve USER_ID`", parse_mode=ParseMode.MARKDOWN)
        return
    ok, info = approve_user(target_id, uid)
    await msg.reply_text(("✅ " if ok else "⚠️ ") + info, parse_mode=ParseMode.MARKDOWN)
    if ok and getattr(context, "bot", None):
        await send_safe_message(
            context.bot,
            target_id,
            "✅ *Access Approved!*\n\nThe Bot Owner has approved your access. Send /start or upload a document to begin!",
        )


async def reject_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not (is_owner(uid) or has_permission(uid, "can_approve_users")):
        await msg.reply_text("⛔ Permission denied.")
        return
    target_id = _parse_target_id_arg(getattr(context, "args", None))
    if target_id is None:
        await msg.reply_text("Usage: `/reject USER_ID`", parse_mode=ParseMode.MARKDOWN)
        return
    try:
        ok, info = reject_user(target_id, uid)
        clear_active_file(target_id, remove_file=True)
        await msg.reply_text(("❌ " if ok else "⚠️ ") + info, parse_mode=ParseMode.MARKDOWN)
        if ok and getattr(context, "bot", None):
            await send_safe_message(context.bot, target_id, "❌ Your access request was declined by the Bot Owner.")
    except PermissionError as exc:
        await msg.reply_text(f"⛔ {exc}")


async def revoke_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not (is_owner(uid) or has_permission(uid, "can_approve_users")):
        await msg.reply_text("⛔ Permission denied.")
        return
    target_id = _parse_target_id_arg(getattr(context, "args", None))
    if target_id is None:
        await msg.reply_text("Usage: `/revoke USER_ID`", parse_mode=ParseMode.MARKDOWN)
        return
    try:
        ok, info = revoke_user(target_id, uid)
        clear_active_file(target_id, remove_file=True)
        await msg.reply_text(("🚫 " if ok else "⚠️ ") + info, parse_mode=ParseMode.MARKDOWN)
    except PermissionError as exc:
        await msg.reply_text(f"⛔ {exc}")


async def block_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not (is_owner(uid) or has_permission(uid, "can_block_users")):
        await msg.reply_text("⛔ Permission denied.")
        return
    args = getattr(context, "args", None) or []
    target_id = _parse_target_id_arg(args)
    if target_id is None:
        await msg.reply_text("Usage: `/block USER_ID [reason]`", parse_mode=ParseMode.MARKDOWN)
        return
    reason = " ".join(args[1:]) if len(args) > 1 else "Blocked by Owner/Admin"
    try:
        ok, info = block_user(target_id, uid, reason=reason)
        clear_active_file(target_id, remove_file=True)
        await msg.reply_text(("⛔ " if ok else "⚠️ ") + info, parse_mode=ParseMode.MARKDOWN)
    except PermissionError as exc:
        await msg.reply_text(f"⛔ {exc}")


async def unblock_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not (is_owner(uid) or has_permission(uid, "can_block_users")):
        await msg.reply_text("⛔ Permission denied.")
        return
    target_id = _parse_target_id_arg(getattr(context, "args", None))
    if target_id is None:
        await msg.reply_text("Usage: `/unblock USER_ID`", parse_mode=ParseMode.MARKDOWN)
        return
    ok, info = unblock_user(target_id, uid)
    await msg.reply_text(("🔓 " if ok else "⚠️ ") + info, parse_mode=ParseMode.MARKDOWN)


async def stats_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not (is_owner(uid) or has_permission(uid, "can_view_stats")):
        await msg.reply_text("⛔ Permission denied.")
        return
    text, kb = _render_stats_view(uid)
    await msg.reply_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)


async def users_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    uid = int(user.id)
    if not (is_owner(uid) or has_permission(uid, "can_view_users")):
        await msg.reply_text("⛔ Permission denied.")
        return
    text, kb = _render_activity_view(uid, page=0)
    await msg.reply_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)


# ---------------------------------------------------------------------------
# Sub-View Renderers for Inline Dashboard
# ---------------------------------------------------------------------------

def _render_pending_view(actor_id: int, page: int = 0) -> tuple:
    offset = max(0, page) * PAGE_SIZE
    items = list_pending_requests(limit=PAGE_SIZE, offset=offset)
    kb_rows: List[List[InlineKeyboardButton]] = []
    if not items and page == 0:
        text = "⏳ *Pending Access Requests*\n\nNo pending requests at the moment."
    else:
        lines = [f"⏳ *Pending Access Requests (Page {page + 1})*\n"]
        for it in items:
            uid = it["user_id"]
            chat_info = escape_md(it.get("chat_title")) or it.get("chat_type") or "private"
            lines.append(
                f"• {_format_user_label(it)}\n"
                f"  Chat: `{chat_info}` | Req: `{it.get('requested_at', '')[:16]}`"
            )
            kb_rows.append([
                InlineKeyboardButton(f"✅ Approve {uid}", callback_data=f"adm:apr_list:{uid}:{page}"),
                InlineKeyboardButton(f"❌ Reject {uid}", callback_data=f"adm:rej_list:{uid}:{page}"),
                InlineKeyboardButton("⛔ Block", callback_data=f"adm:blk_list:{uid}:{page}"),
            ])
        text = "\n".join(lines)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:pending:{page - 1}"))
    if len(items) == PAGE_SIZE:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"adm:pending:{page + 1}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton("⬅️ Back to Dashboard", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(kb_rows)


def _render_approved_view(actor_id: int, page: int = 0) -> tuple:
    offset = max(0, page) * PAGE_SIZE
    items = list_approved_users(limit=PAGE_SIZE, offset=offset)
    can_revoke = is_owner(actor_id) or has_permission(actor_id, "can_approve_users")
    can_block = is_owner(actor_id) or has_permission(actor_id, "can_block_users")

    kb_rows: List[List[InlineKeyboardButton]] = []
    if not items and page == 0:
        text = "👥 *All Approved Users*\n\nNo approved users yet."
    else:
        lines = [f"👥 *All Approved Users (Page {page + 1})*\n"]
        for it in items:
            uid = it["user_id"]
            lines.append(
                f"• {_format_user_label(it)}\n"
                f"  🌐 `{it.get('total_translations', 0)}` trans | ✂️ `{it.get('total_splits', 0)}` splits"
            )
            btn_row = []
            if can_revoke:
                btn_row.append(InlineKeyboardButton(f"🚫 Revoke {uid}", callback_data=f"adm:rev_list:{uid}:{page}"))
            if can_block:
                btn_row.append(InlineKeyboardButton(f"⛔ Block {uid}", callback_data=f"adm:blk_app:{uid}:{page}"))
            if btn_row:
                kb_rows.append(btn_row)
        text = "\n".join(lines)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:approved:{page - 1}"))
    if len(items) == PAGE_SIZE:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"adm:approved:{page + 1}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton("⬅️ Back to Dashboard", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(kb_rows)


def _render_blocked_view(actor_id: int, page: int = 0) -> tuple:
    offset = max(0, page) * PAGE_SIZE
    items = list_blocked_users(limit=PAGE_SIZE, offset=offset)
    can_block = is_owner(actor_id) or has_permission(actor_id, "can_block_users")

    kb_rows: List[List[InlineKeyboardButton]] = []
    if not items and page == 0:
        text = "🔓 *Blocked Users*\n\nNo users are currently blocked."
    else:
        lines = [f"⛔ *Blocked Users (Page {page + 1})*\n"]
        for it in items:
            uid = it["user_id"]
            reason = escape_md(it.get("reason")) or "No reason"
            lines.append(f"• {_format_user_label(it)}\n  Reason: _{reason}_ | `{it.get('blocked_at', '')[:16]}`")
            if can_block:
                kb_rows.append([InlineKeyboardButton(f"🔓 Unblock {uid}", callback_data=f"adm:unblk:{uid}:{page}")])
        text = "\n".join(lines)

    if can_block:
        kb_rows.append([InlineKeyboardButton("➕ Enter User ID to Unblock", callback_data="adm:prompt:unblock")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:blocked:{page - 1}"))
    if len(items) == PAGE_SIZE:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"adm:blocked:{page + 1}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton("⬅️ Back to Dashboard", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(kb_rows)


def _render_activity_view(actor_id: int, page: int = 0) -> tuple:
    """Shows who is currently using the bot + recent activity with quick Block buttons."""
    offset = max(0, page) * PAGE_SIZE
    recent_users = list_recent_users(limit=PAGE_SIZE, offset=offset)
    recent_logs = list_recent_activity(limit=8, offset=0)
    can_block = is_owner(actor_id) or has_permission(actor_id, "can_block_users")

    lines = [f"📡 *Active Users & Live Activity (Page {page + 1})*\n"]
    kb_rows: List[List[InlineKeyboardButton]] = []

    if recent_users:
        lines.append("*Recent Users:*")
        for u in recent_users:
            uid = u["user_id"]
            badge = "👑" if is_owner(uid) else ("⛔" if u.get("is_blocked") else ("✅" if u.get("is_approved") else "🔒"))
            lines.append(
                f"{badge} {_format_user_label(u)}\n"
                f"   Role: `{u.get('role')}` | Trans: `{u.get('total_translations', 0)}` | Split: `{u.get('total_splits', 0)}` | Seen: `{u.get('last_seen_at', '')[:16]}`"
            )
            if can_block and not is_owner(uid):
                if u.get("is_blocked"):
                    kb_rows.append([InlineKeyboardButton(f"🔓 Unblock {uid}", callback_data=f"adm:unblk_act:{uid}:{page}")])
                else:
                    kb_rows.append([InlineKeyboardButton(f"⛔ Block {uid}", callback_data=f"adm:blk_act:{uid}:{page}")])

    if page == 0 and recent_logs:
        lines.append("\n*Latest Events:*")
        for ev in recent_logs[:6]:
            ev_name = escape_md(ev.get("first_name")) or str(ev.get("user_id"))
            ev_act = escape_md(ev.get("action"))
            ev_det = escape_md(ev.get("details"))[:40]
            lines.append(f"• `{ev.get('created_at', '')[11:16]}` {ev_name} (`{ev['user_id']}`): `{ev_act}` {ev_det}")

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:activity:{page - 1}"))
    if len(recent_users) == PAGE_SIZE:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"adm:activity:{page + 1}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton("⬅️ Back to Dashboard", callback_data="adm:home")])
    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


def _render_stats_view(actor_id: int) -> tuple:
    stats = get_bot_stats()
    text = (
        "📊 *Bot Statistics Overview*\n\n"
        f"• 👥 *Total Known Users:* `{stats['total_users']}`\n"
        f"• ✅ *Approved Users:* `{stats['approved_users']}`\n"
        f"• ⏳ *Pending Requests:* `{stats['pending_requests']}`\n"
        f"• ⛔ *Blocked Users:* `{stats['blocked_users']}`\n"
        f"• 🛡 *Bot Administrators:* `{stats['bot_admins']}`\n"
        f"• 🏘 *Tracked Groups:* `{stats['groups']}`\n\n"
        f"• 🌐 *Total Translations Completed:* `{stats['total_translations']}`\n"
        f"• ✂️ *Total Files Split:* `{stats['total_splits']}`\n"
        f"• 📝 *Total Logged Events:* `{stats['total_events']}`"
    )
    rows = []
    if is_owner(actor_id) or has_permission(actor_id, "can_view_users"):
        rows.append([InlineKeyboardButton("📡 View Recent Users & Live Activity", callback_data="adm:activity:0")])
    rows.append([InlineKeyboardButton("⬅️ Back to Dashboard", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(rows)


def _render_admins_view(page: int = 0) -> tuple:
    admins = list_admins()
    kb_rows: List[List[InlineKeyboardButton]] = []
    if not admins:
        text = (
            "🛡 *Admin Management (Owner-Only)*\n\n"
            "No trusted sub-administrators added yet.\n"
            "_Note: Telegram Group Admins never get Bot Admin rights automatically._"
        )
    else:
        lines = ["🛡 *Admin Management (Owner-Only)*\nTap an admin to edit permissions or remove:\n"]
        for a in admins:
            uid = a["user_id"]
            perms_on = [p.replace("can_", "") for p in VALID_ADMIN_PERMISSIONS if a.get(p)]
            lines.append(f"• {_format_user_label(a)}\n  Perms: `{', '.join(perms_on) or 'none'}`")
            kb_rows.append([InlineKeyboardButton(f"⚙️ Configure {uid}", callback_data=f"adm:admcfg:{uid}")])
        text = "\n".join(lines)

    kb_rows.append([
        InlineKeyboardButton("➕ Add Admin", callback_data="adm:prompt:addadmin"),
        InlineKeyboardButton("➖ Remove Admin", callback_data="adm:prompt:removeadmin"),
    ])
    kb_rows.append([InlineKeyboardButton("⬅️ Back to Dashboard", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(kb_rows)


def _render_admin_detail_view(target_uid: int) -> tuple:
    perms = get_admin_permissions(target_uid)
    if not perms.get("is_admin") or perms.get("is_owner"):
        return "⚠️ Administrator not found.", InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="adm:admins:0")]])

    lines = [
        f"⚙️ *Configure Admin `{target_uid}`*\n",
        "Toggle explicit permissions (never grants Owner controls):",
    ]
    labels = {
        "can_view_users": "View Users & Activity",
        "can_approve_users": "Approve/Reject/Revoke Users",
        "can_block_users": "Block/Unblock Users",
        "can_view_stats": "View Bot Statistics",
        "can_manage_groups": "Manage Groups",
    }
    kb_rows: List[List[InlineKeyboardButton]] = []
    for key, label in labels.items():
        icon = "✅" if perms.get(key) else "❌"
        kb_rows.append([InlineKeyboardButton(f"{icon} {label}", callback_data=f"adm:perm:{target_uid}:{key}")])
    kb_rows.append([InlineKeyboardButton("🗑 Remove Administrator", callback_data=f"adm:rmadmin:{target_uid}")])
    kb_rows.append([InlineKeyboardButton("⬅️ Back to Admin List", callback_data="adm:admins:0")])
    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


def _render_groups_view(page: int = 0) -> tuple:
    offset = max(0, page) * PAGE_SIZE
    groups = list_groups(limit=PAGE_SIZE, offset=offset)
    backup_id = str(get_backup_chat_id() or "")
    visible_groups = [g for g in groups if not g.get("is_backup") and str(g.get("chat_id")) != backup_id]

    kb_rows: List[List[InlineKeyboardButton]] = []
    if not visible_groups:
        text = (
            "🏘 *Group Management*\n\n"
            "No non-backup groups recorded yet.\n"
            "_Note: Even inside allowed groups, each user must STILL be Owner-approved to translate._"
        )
    else:
        lines = [f"🏘 *Group Management (Page {page + 1})*\n"]
        for g in visible_groups:
            cid = g["chat_id"]
            title = escape_md(g.get("title")) or "Unnamed Group"
            allowed_tag = "✅ Allowed" if g.get("is_allowed") else "🔒 Blocked/Silent"
            lines.append(f"• *{title}* (`{cid}` | `{g.get('chat_type')}`)\n  Status: `{allowed_tag}`")
            btn_lbl = f"🔒 Disable {cid}" if g.get("is_allowed") else f"✅ Allow {cid}"
            kb_rows.append([InlineKeyboardButton(btn_lbl, callback_data=f"adm:grp_tgl:{cid}:{page}")])
        text = "\n".join(lines)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"adm:groups:{page - 1}"))
    if len(groups) == PAGE_SIZE:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"adm:groups:{page + 1}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton("⬅️ Back to Dashboard", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(kb_rows)


def _render_settings_view() -> tuple:
    def_lang = get_setting("default_language", "hi")
    lang_label = SUPPORTED_LANGUAGES.get(def_lang, def_lang)
    maint = get_setting("maintenance_mode", "0") == "1"
    req_alert = get_setting("notify_owner_on_request", "1") == "1"
    use_alert = get_setting("notify_owner_on_usage", "0") == "1"
    allow_grps = get_setting("allow_groups", "0") == "1"
    owner_contact = normalize_owner_contact(
        get_setting("owner_contact", "") or get_owner_contact() or DEFAULT_OWNER_CONTACT
    )
    contact_md = format_markdown_contact(owner_contact)
    sync_info = get_sync_status_summary()

    text = (
        "⚙️ *Bot Settings (Owner-Only)*\n\n"
        f"• 🌐 *Default Language:* `{lang_label}`\n"
        f"• 📩 *Owner Contact:* {contact_md}\n"
        f"• ☁️ *Persistence:* `{sync_info['mode_label']}`\n"
        f"• 🛠 *Maintenance Mode:* `{'ON' if maint else 'OFF'}`\n"
        f"• 🔔 *New Request Alerts:* `{'ON' if req_alert else 'OFF'}`\n"
        f"• 📡 *Live Usage Alerts:* `{'ON' if use_alert else 'OFF'}`\n"
        f"• 🏘 *Group Processing:* `{'ON' if allow_grps else 'OFF'}`\n"
        f"• 🔑 *Bot Token:* `{mask_token(BOT_TOKEN)}`\n"
    )
    kb_rows = [
        [InlineKeyboardButton(f"🛠 Maintenance: {'ON' if maint else 'OFF'}", callback_data="adm:set_tgl:maintenance_mode")],
        [InlineKeyboardButton(f"🔔 Request Alerts: {'ON' if req_alert else 'OFF'}", callback_data="adm:set_tgl:notify_owner_on_request")],
        [InlineKeyboardButton(f"📡 Usage Alerts: {'ON' if use_alert else 'OFF'}", callback_data="adm:set_tgl:notify_owner_on_usage")],
        [InlineKeyboardButton(f"🏘 Allow Enabled Groups: {'ON' if allow_grps else 'OFF'}", callback_data="adm:set_tgl:allow_groups")],
        [InlineKeyboardButton("☁️ Sync Cloud Backup Now", callback_data="adm:cloud_sync")],
        [InlineKeyboardButton(f"📩 Owner Contact ({owner_contact})", callback_data="adm:prompt:set_contact")],
        [InlineKeyboardButton(f"🌐 Default Language ({def_lang})", callback_data="adm:deflang_menu")],
        [InlineKeyboardButton("⬅️ Back to Dashboard", callback_data="adm:home")],
    ]
    return text, InlineKeyboardMarkup(kb_rows)


# ---------------------------------------------------------------------------
# Inline Callback Dispatcher for `adm:*`
# ---------------------------------------------------------------------------

async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles all `adm:*` callback queries with strict per-action permission checks."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return

    try:
        actor_id = int(user.id)
    except (TypeError, ValueError):
        await query.answer("⛔ Invalid user identity.", show_alert=True)
        return

    if not is_bot_admin(actor_id):
        log_activity(actor_id, "unauthorized_admin_callback", details=str(query.data), status="denied")
        await query.answer("⛔ Unauthorized: Owner/Admin Portal access only.", show_alert=True)
        return

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else "home"

    # Clear prompt state on menu navigation
    set_awaiting_admin_action(actor_id, None)

    if action == "home":
        await query.answer()
        await _reply_or_edit(query, render_dashboard_text(actor_id), build_dashboard_keyboard(actor_id))
        return

    # Notification/List Approve & Reject
    if action in ("apr", "apr_list", "rej", "rej_list"):
        if not (is_owner(actor_id) or has_permission(actor_id, "can_approve_users")):
            await query.answer("⛔ You do not have permission to approve/reject users.", show_alert=True)
            return
        try:
            target_uid = int(parts[2])
        except (IndexError, ValueError):
            await query.answer("⚠️ Invalid user ID.", show_alert=True)
            return

        if action.startswith("apr"):
            ok, info = approve_user(target_uid, actor_id)
            await query.answer(info if ok else "Cannot approve.", show_alert=not ok)
            if ok and getattr(context, "bot", None):
                await send_safe_message(
                    context.bot,
                    target_uid,
                    "✅ *Access Approved!*\n\nYou now have permission to use the translation & file splitting bot. Send /start or any document!",
                )
            if action == "apr":
                await _reply_or_edit(
                    query,
                    f"✅ *Request Approved*\nUser ID `{target_uid}` approved successfully.",
                    InlineKeyboardMarkup([[InlineKeyboardButton("🎛 Open Owner Panel", callback_data="adm:home")]]),
                )
            else:
                page = int(parts[3]) if len(parts) > 3 else 0
                txt, kb = _render_pending_view(actor_id, page=page)
                await _reply_or_edit(query, txt, kb)
        else:
            try:
                ok, info = reject_user(target_uid, actor_id)
                clear_active_file(target_uid, remove_file=True)
                await query.answer("Rejected.")
                if ok and getattr(context, "bot", None):
                    await send_safe_message(context.bot, target_uid, "❌ Your access request was declined by the Bot Owner.")
                if action == "rej":
                    await _reply_or_edit(
                        query,
                        f"❌ *Request Rejected*\nUser ID `{target_uid}` has been rejected.",
                        InlineKeyboardMarkup([[InlineKeyboardButton("🎛 Open Owner Panel", callback_data="adm:home")]]),
                    )
                else:
                    page = int(parts[3]) if len(parts) > 3 else 0
                    txt, kb = _render_pending_view(actor_id, page=page)
                    await _reply_or_edit(query, txt, kb)
            except PermissionError as exc:
                await query.answer(str(exc), show_alert=True)
        return

    # Revoke
    if action in ("rev", "rev_list"):
        if not (is_owner(actor_id) or has_permission(actor_id, "can_approve_users")):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return
        try:
            target_uid = int(parts[2])
            ok, info = revoke_user(target_uid, actor_id)
            clear_active_file(target_uid, remove_file=True)
            await query.answer("Access revoked.")
            if action == "rev":
                await _reply_or_edit(
                    query,
                    f"🚫 *Access Revoked* for user `{target_uid}`.",
                    InlineKeyboardMarkup([[InlineKeyboardButton("🎛 Open Owner Panel", callback_data="adm:home")]]),
                )
            else:
                page = int(parts[3]) if len(parts) > 3 else 0
                txt, kb = _render_approved_view(actor_id, page=page)
                await _reply_or_edit(query, txt, kb)
        except Exception as exc:
            await query.answer(str(exc), show_alert=True)
        return

    # Block / Unblock
    if action in ("blk", "blk_list", "blk_app", "blk_act"):
        if not (is_owner(actor_id) or has_permission(actor_id, "can_block_users")):
            await query.answer("⛔ You do not have permission to block users.", show_alert=True)
            return
        try:
            target_uid = int(parts[2])
            ok, info = block_user(target_uid, actor_id, reason="Blocked via Admin Panel")
            clear_active_file(target_uid, remove_file=True)
            await query.answer("User blocked.")
            page = int(parts[3]) if len(parts) > 3 else 0
            if action == "blk":
                await _reply_or_edit(
                    query,
                    f"⛔ *User Blocked*\nUser ID `{target_uid}` has been blocked.",
                    InlineKeyboardMarkup([[InlineKeyboardButton("🎛 Open Owner Panel", callback_data="adm:home")]]),
                )
            elif action == "blk_list":
                txt, kb = _render_pending_view(actor_id, page=page)
                await _reply_or_edit(query, txt, kb)
            elif action == "blk_app":
                txt, kb = _render_approved_view(actor_id, page=page)
                await _reply_or_edit(query, txt, kb)
            else:
                txt, kb = _render_activity_view(actor_id, page=page)
                await _reply_or_edit(query, txt, kb)
        except Exception as exc:
            await query.answer(str(exc), show_alert=True)
        return

    if action in ("unblk", "unblk_act"):
        if not (is_owner(actor_id) or has_permission(actor_id, "can_block_users")):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return
        try:
            target_uid = int(parts[2])
            page = int(parts[3]) if len(parts) > 3 else 0
            unblock_user(target_uid, actor_id)
            await query.answer("User unblocked.")
            if action == "unblk_act":
                txt, kb = _render_activity_view(actor_id, page=page)
            else:
                txt, kb = _render_blocked_view(actor_id, page=page)
            await _reply_or_edit(query, txt, kb)
        except Exception as exc:
            await query.answer(str(exc), show_alert=True)
        return

    # List Views
    if action == "pending":
        if not (is_owner(actor_id) or has_permission(actor_id, "can_approve_users")):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return
        await query.answer()
        page = int(parts[2]) if len(parts) > 2 else 0
        txt, kb = _render_pending_view(actor_id, page=page)
        await _reply_or_edit(query, txt, kb)
        return

    if action == "approved":
        if not (is_owner(actor_id) or has_permission(actor_id, "can_view_users")):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return
        await query.answer()
        page = int(parts[2]) if len(parts) > 2 else 0
        txt, kb = _render_approved_view(actor_id, page=page)
        await _reply_or_edit(query, txt, kb)
        return

    if action == "blocked":
        if not (is_owner(actor_id) or has_permission(actor_id, "can_block_users")):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return
        await query.answer()
        page = int(parts[2]) if len(parts) > 2 else 0
        txt, kb = _render_blocked_view(actor_id, page=page)
        await _reply_or_edit(query, txt, kb)
        return

    if action == "activity":
        if not (is_owner(actor_id) or has_permission(actor_id, "can_view_users")):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return
        await query.answer()
        page = int(parts[2]) if len(parts) > 2 else 0
        txt, kb = _render_activity_view(actor_id, page=page)
        await _reply_or_edit(query, txt, kb)
        return

    if action == "stats":
        if not (is_owner(actor_id) or has_permission(actor_id, "can_view_stats")):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return
        await query.answer()
        txt, kb = _render_stats_view(actor_id)
        await _reply_or_edit(query, txt, kb)
        return

    # Group Management
    if action in ("groups", "grp_tgl"):
        if not (is_owner(actor_id) or has_permission(actor_id, "can_manage_groups")):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return
        if action == "grp_tgl":
            try:
                cid = int(parts[2])
                page = int(parts[3]) if len(parts) > 3 else 0
                ok, new_val = toggle_group_allowed(cid, actor_id)
                await query.answer("Allowed ✅" if new_val else "Disabled 🔒" if ok else "Cannot modify backup group.")
            except Exception as exc:
                await query.answer(str(exc), show_alert=True)
                return
        else:
            await query.answer()
            page = int(parts[2]) if len(parts) > 2 else 0
        txt, kb = _render_groups_view(page=page)
        await _reply_or_edit(query, txt, kb)
        return

    # Owner-Only Controls (Admin Management & Bot Settings)
    if action in ("admins", "admcfg", "perm", "rmadmin", "settings", "set_tgl", "deflang_menu", "set_deflang", "cloud_sync"):
        if not is_owner(actor_id):
            await query.answer("⛔ Owner-Only: Only the Super Owner can access this control.", show_alert=True)
            return

        if action == "admins":
            await query.answer()
            txt, kb = _render_admins_view()
            await _reply_or_edit(query, txt, kb)
        elif action == "admcfg":
            await query.answer()
            txt, kb = _render_admin_detail_view(int(parts[2]))
            await _reply_or_edit(query, txt, kb)
        elif action == "perm":
            target_uid = int(parts[2])
            perm_key = parts[3]
            ok, new_val = toggle_admin_permission(target_uid, perm_key, actor_id)
            await query.answer(f"Updated: {'Enabled' if new_val else 'Disabled'}" if ok else "Failed.")
            txt, kb = _render_admin_detail_view(target_uid)
            await _reply_or_edit(query, txt, kb)
        elif action == "rmadmin":
            target_uid = int(parts[2])
            ok, info = remove_bot_admin(target_uid, actor_id)
            await query.answer(info)
            txt, kb = _render_admins_view()
            await _reply_or_edit(query, txt, kb)
        elif action == "settings":
            await query.answer()
            txt, kb = _render_settings_view()
            await _reply_or_edit(query, txt, kb)
        elif action == "cloud_sync":
            ok, msg_info = push_cloud_state(resolve_db_path())
            await query.answer(msg_info[:180], show_alert=True)
            txt, kb = _render_settings_view()
            await _reply_or_edit(query, txt, kb)
        elif action == "set_tgl":
            key = parts[2]
            if key in ("maintenance_mode", "notify_owner_on_request", "notify_owner_on_usage", "allow_groups"):
                curr = get_setting(key, "0")
                set_setting(key, "0" if curr == "1" else "1", actor_id)
            await query.answer("Setting updated.")
            txt, kb = _render_settings_view()
            await _reply_or_edit(query, txt, kb)
        elif action == "deflang_menu":
            await query.answer()
            curr = get_setting("default_language", "hi")
            rows, row = [], []
            for code, lbl in SUPPORTED_LANGUAGES.items():
                mark = "✅ " if code == curr else ""
                row.append(InlineKeyboardButton(f"{mark}{lbl}", callback_data=f"adm:set_deflang:{code}"))
                if len(row) == 3:
                    rows.append(row)
                    row = []
            if row:
                rows.append(row)
            rows.append([InlineKeyboardButton("⬅️ Back to Settings", callback_data="adm:settings")])
            await _reply_or_edit(query, "🌐 *Select Default Target Language for New Users:*", InlineKeyboardMarkup(rows))
        elif action == "set_deflang":
            code = parts[2]
            if code in SUPPORTED_LANGUAGES:
                set_setting("default_language", code, actor_id)
            await query.answer(f"Default language set to {code}")
            txt, kb = _render_settings_view()
            await _reply_or_edit(query, txt, kb)
        return

    # Interactive User ID Prompts
    if action == "prompt":
        prompt_kind = parts[2] if len(parts) > 2 else ""
        perm_map = {
            "approve": is_owner(actor_id) or has_permission(actor_id, "can_approve_users"),
            "reject": is_owner(actor_id) or has_permission(actor_id, "can_approve_users"),
            "revoke": is_owner(actor_id) or has_permission(actor_id, "can_approve_users"),
            "block": is_owner(actor_id) or has_permission(actor_id, "can_block_users"),
            "unblock": is_owner(actor_id) or has_permission(actor_id, "can_block_users"),
            "addadmin": is_owner(actor_id),
            "removeadmin": is_owner(actor_id),
            "set_contact": is_owner(actor_id),
        }
        if not perm_map.get(prompt_kind, False):
            await query.answer("⛔ Permission denied.", show_alert=True)
            return

        set_awaiting_admin_action(actor_id, prompt_kind)
        await query.answer()
        hints = {
            "approve": "✅ *Approve User*\nSend the Telegram *User ID* to approve (or /cancel):",
            "reject": "❌ *Reject User*\nSend the Telegram *User ID* to reject (or /cancel):",
            "revoke": "🚫 *Revoke User Access*\nSend the Telegram *User ID* to revoke (or /cancel):",
            "block": "⛔ *Block User*\nSend `USER_ID` or `USER_ID reason` (e.g. `123456 spam`), or /cancel:",
            "unblock": "🔓 *Unblock User*\nSend the Telegram *User ID* to unblock (or /cancel):",
            "addadmin": "🛡 *Add Bot Administrator*\nSend the Telegram *User ID* to promote to Admin (or /cancel):",
            "removeadmin": "🗑 *Remove Bot Administrator*\nSend the Admin's Telegram *User ID* to demote (or /cancel):",
            "set_contact": "📩 *Set Owner Contact Username*\nSend the public Telegram contact username (e.g. `@Dragonsupreme`) or /cancel:",
        }
        cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel Prompt", callback_data="adm:home")]])
        if query.message:
            await query.message.reply_text(hints[prompt_kind], reply_markup=cancel_kb, parse_mode=ParseMode.MARKDOWN)
        return

    await query.answer("Unknown admin action.")


async def handle_admin_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Processes pending interactive Owner/Admin User-ID input before regular text translation runs.
    Returns True if the text message was consumed by an admin prompt; False otherwise.
    """
    user = update.effective_user
    msg = update.message
    if not user or not msg or not msg.text:
        return False

    try:
        uid = int(user.id)
    except (TypeError, ValueError):
        return False

    session = get_user_session(uid)
    action = getattr(session, "awaiting_admin_action", None)
    if not action:
        return False

    if not is_bot_admin(uid):
        set_awaiting_admin_action(uid, None)
        return False

    raw = msg.text.strip()
    if action == "set_contact":
        if not is_owner(uid):
            set_awaiting_admin_action(uid, None)
            await msg.reply_text("⛔ Owner-Only: Only the Super Owner can change contact username.")
            return True
        contact_val = raw.strip()
        if not contact_val or len(contact_val) > 64 or any(ch.isspace() for ch in contact_val):
            await msg.reply_text(
                "⚠️ Invalid contact username. Send e.g. `@Dragonsupreme` or /cancel.",
                parse_mode=ParseMode.MARKDOWN,
            )
            return True
        normalized = normalize_owner_contact(contact_val)
        set_awaiting_admin_action(uid, None)
        set_setting("owner_contact", normalized, uid)
        await msg.reply_text(
            f"✅ Owner contact updated to {format_markdown_contact(normalized)}.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Back to Settings", callback_data="adm:settings")]]),
            parse_mode=ParseMode.MARKDOWN,
        )
        return True

    tokens = raw.split(None, 1)
    try:
        target_uid = int(tokens[0].lstrip("@"))
    except (ValueError, IndexError):
        await msg.reply_text("⚠️ Invalid Telegram User ID. Send a numeric ID (e.g. `123456789`) or /cancel.", parse_mode=ParseMode.MARKDOWN)
        return True

    reason = tokens[1] if len(tokens) > 1 else "Blocked by Admin/Owner"
    set_awaiting_admin_action(uid, None)

    try:
        if action == "approve":
            ok, info = approve_user(target_uid, uid)
            if ok and getattr(context, "bot", None):
                await send_safe_message(context.bot, target_uid, "✅ *Access Approved!* Send /start to begin.")
        elif action == "reject":
            ok, info = reject_user(target_uid, uid)
            clear_active_file(target_uid, remove_file=True)
        elif action == "revoke":
            ok, info = revoke_user(target_uid, uid)
            clear_active_file(target_uid, remove_file=True)
        elif action == "block":
            ok, info = block_user(target_uid, uid, reason=reason)
            clear_active_file(target_uid, remove_file=True)
        elif action == "unblock":
            ok, info = unblock_user(target_uid, uid)
        elif action == "addadmin":
            ok, info = add_bot_admin(target_uid, uid)
            if ok and getattr(context, "bot", None):
                await send_safe_message(context.bot, target_uid, "🛡 You have been added as a Bot Administrator. Use /admin to open your portal.")
        elif action == "removeadmin":
            ok, info = remove_bot_admin(target_uid, uid)
        else:
            return False

        await msg.reply_text(
            ("✅ " if ok else "⚠️ ") + info,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎛 Back to Dashboard", callback_data="adm:home")]]),
            parse_mode=ParseMode.MARKDOWN,
        )
    except PermissionError as exc:
        await msg.reply_text(f"⛔ {exc}")

    return True
