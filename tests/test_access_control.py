import os
import sys
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ["TESTING"] = "1"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import config
from config import TEMP_DIR, clear_active_file, set_active_file, redact_sensitive_text
from services.database import (
    set_db_path_for_tests,
    init_db,
    is_owner,
    is_blocked,
    is_approved_user,
    is_bot_admin,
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
    toggle_group_allowed,
    upsert_group,
    get_bot_stats,
    get_setting,
    set_setting,
    list_pending_requests,
    list_recent_activity,
    list_groups,
    sync_owner_from_env,
)
from handlers.commands import start_handler, language_handler, status_handler
from handlers.callbacks import callback_query_handler
from handlers.files import document_upload_handler, text_message_handler
from handlers.admin import (
    admin_panel_handler,
    addadmin_handler,
    removeadmin_handler,
    listadmins_handler,
    approve_command_handler,
    block_command_handler,
    unblock_command_handler,
    revoke_command_handler,
)
import bot as standalone_bot


def _make_user(uid: int, username: str = "testuser", first_name: str = "Tester"):
    u = MagicMock()
    u.id = uid
    u.username = username
    u.first_name = first_name
    u.last_name = ""
    return u


def _make_private_chat(cid: int):
    c = MagicMock()
    c.id = cid
    c.type = "private"
    c.title = None
    c.send_message = AsyncMock()
    c.send_document = AsyncMock()
    return c


def _make_group_chat(cid: int, title: str = "Public Group", ctype: str = "supergroup"):
    c = MagicMock()
    c.id = cid
    c.type = ctype
    c.title = title
    c.send_message = AsyncMock()
    c.send_document = AsyncMock()
    return c


class TestOwnerAccessControlSystem(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner_id = 1000001
        self.user_a = 2000001
        self.user_b = 2000002
        self.group_admin_uid = 3000001
        self.trusted_admin_uid = 4000001
        self._orig_owner_env = os.environ.get("OWNER_ID")
        self._orig_contact_env = os.environ.get("OWNER_CONTACT")
        os.environ["OWNER_ID"] = str(self.owner_id)
        os.environ.pop("OWNER_CONTACT", None)

        self.db_path = os.path.join(TEMP_DIR, f"test_rbac_{int(time.time() * 1000)}_{id(self)}.sqlite3")
        set_db_path_for_tests(self.db_path)

        self.bot_mock = MagicMock()
        self.bot_mock.send_message = AsyncMock()
        self.bot_mock.send_document = AsyncMock()
        self.bot_mock.edit_message_text = AsyncMock()

    def tearDown(self):
        for uid in (self.owner_id, self.user_a, self.user_b, self.group_admin_uid, self.trusted_admin_uid):
            clear_active_file(uid, remove_file=True)
        set_db_path_for_tests(None)
        if self._orig_owner_env is None:
            os.environ.pop("OWNER_ID", None)
        else:
            os.environ["OWNER_ID"] = self._orig_owner_env
        if self._orig_contact_env is None:
            os.environ.pop("OWNER_CONTACT", None)
        else:
            os.environ["OWNER_CONTACT"] = self._orig_contact_env
        for ext in ("", "-wal", "-shm"):
            p = self.db_path + ext
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    # 1. New user cannot translate, split, upload, or switch language without approval (plus duplicate dedup & notification)
    async def test_01_new_user_cannot_use_bot_without_approval(self):
        update = MagicMock()
        update.effective_user = _make_user(self.user_a, username="new_guy", first_name="Rohan")
        update.effective_chat = _make_private_chat(self.user_a)
        update.message.text = "Translate this text please"
        update.message.reply_text = AsyncMock()
        update.effective_message = update.message
        context = MagicMock()
        context.bot = self.bot_mock

        with patch("services.translator.translate_text") as mock_trans:
            await text_message_handler(update, context)
            mock_trans.assert_not_called()

        # User sees approval required notice with @Dragonsupreme contact (no raw User IDs exposed)
        update.message.reply_text.assert_awaited()
        denied_msg = update.message.reply_text.call_args[0][0]
        self.assertIn("Approval Required", denied_msg)
        self.assertIn("@Dragonsupreme", denied_msg)
        self.assertNotIn(str(self.owner_id), denied_msg)  # Never expose Owner ID!
        self.assertNotIn(str(self.user_a), denied_msg)
        self.assertNotIn("Your Telegram User ID", denied_msg)

        # Owner received 1 notification with user details and APPROVE / REJECT inline buttons
        self.bot_mock.send_message.assert_awaited_once()
        notify_kwargs = self.bot_mock.send_message.call_args.kwargs
        self.assertEqual(notify_kwargs["chat_id"], self.owner_id)
        self.assertIn(str(self.user_a), notify_kwargs["text"])
        self.assertIn("@new_guy", notify_kwargs["text"])
        self.assertIn("Rohan", notify_kwargs["text"])
        markup_str = str(notify_kwargs["reply_markup"].inline_keyboard)
        self.assertIn(f"adm:apr:{self.user_a}", markup_str)
        self.assertIn(f"adm:rej:{self.user_a}", markup_str)

        # Duplicate request from same pending user should NOT create duplicate DB row or spam Owner again
        update.message.reply_text.reset_mock()
        update.message.document = MagicMock()
        await document_upload_handler(update, context)
        self.assertEqual(len(list_pending_requests()), 1)
        self.assertEqual(self.bot_mock.send_message.await_count, 1)

        # Cannot switch language via /language either
        await language_handler(update, context)
        self.assertFalse(is_approved_user(self.user_a))

    # 2 & 3. Owner can approve user, and approved user can translate text & documents
    async def test_02_03_owner_approves_and_approved_user_translates(self):
        # First trigger a pending request from user_a
        upd = MagicMock()
        upd.effective_user = _make_user(self.user_a, username="ravi", first_name="Ravi")
        upd.effective_chat = _make_private_chat(self.user_a)
        upd.message.text = "Hello"
        upd.message.reply_text = AsyncMock()
        upd.effective_message = upd.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock
        await start_handler(upd, ctx)
        self.assertFalse(is_approved_user(self.user_a))

        # Owner clicks inline APPROVE button (adm:apr:<user_a>)
        cb = MagicMock()
        cb.effective_user = _make_user(self.owner_id, username="owner", first_name="Owner")
        cb.effective_chat = _make_private_chat(self.owner_id)
        cb.callback_query.data = f"adm:apr:{self.user_a}"
        cb.callback_query.answer = AsyncMock()
        cb.callback_query.edit_message_text = AsyncMock()
        await callback_query_handler(cb, ctx)

        self.assertTrue(is_approved_user(self.user_a))

        # Approved user now sends text & clicks Translate
        upd2 = MagicMock()
        upd2.effective_user = _make_user(self.user_a, username="ravi", first_name="Ravi")
        upd2.effective_chat = _make_private_chat(self.user_a)
        upd2.message.text = "Good morning friend"
        upd2.message.reply_text = AsyncMock()
        upd2.effective_message = upd2.message
        await text_message_handler(upd2, ctx)
        self.assertEqual(config.get_user_session(self.user_a).active_text, "Good morning friend")

        cb_tr = MagicMock()
        cb_tr.effective_user = upd2.effective_user
        cb_tr.effective_chat = _make_private_chat(self.user_a)
        cb_tr.callback_query.data = "action_translate"
        cb_tr.callback_query.answer = AsyncMock()
        status_mock = MagicMock()
        status_mock.delete = AsyncMock()
        cb_tr.effective_chat.send_message = AsyncMock(return_value=status_mock)
        with patch("handlers.callbacks.translate_text", return_value="सुप्रभात मित्र") as mock_tr:
            await callback_query_handler(cb_tr, ctx)
            mock_tr.assert_called_once()
        cb_tr.effective_chat.send_message.assert_any_call("सुप्रभात मित्र")

        # Also check document flow (bot.py compatibility & modular flow)
        test_doc = os.path.join(TEMP_DIR, "approved_doc.txt")
        with open(test_doc, "w", encoding="utf-8") as f:
            f.write("Hello document")
        set_active_file(self.user_a, test_doc, "approved_doc.txt", ".txt")
        cb_doc = MagicMock()
        cb_doc.effective_user = upd2.effective_user
        cb_doc.effective_chat = _make_private_chat(self.user_a)
        cb_doc.callback_query.data = "action_translate"
        cb_doc.callback_query.answer = AsyncMock()
        cb_doc.effective_chat.send_message = AsyncMock(return_value=status_mock)
        out_doc = os.path.join(TEMP_DIR, "translated_approved_doc.txt")
        with open(out_doc, "w", encoding="utf-8") as f:
            f.write("नमस्ते दस्तावेज़")
        with patch("bot.translate_file", return_value=out_doc):
            await standalone_bot.callback_query_handler(cb_doc, ctx)
            cb_doc.effective_chat.send_document.assert_awaited_once()

    # 4. Unapproved group member cannot translate (even if group is enabled!)
    async def test_04_unapproved_group_member_cannot_translate(self):
        group_id = -100444555666
        upsert_group(group_id, "Study Group", "supergroup", added_by=self.owner_id)
        set_setting("allow_groups", "1", self.owner_id)
        toggle_group_allowed(group_id, self.owner_id)

        upd = MagicMock()
        upd.effective_user = _make_user(self.user_b, username="group_stranger", first_name="Stranger")
        upd.effective_chat = _make_group_chat(group_id, "Study Group")
        upd.message.text = "Translate me in group"
        upd.message.reply_text = AsyncMock()
        upd.effective_message = upd.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock

        with patch("handlers.callbacks.translate_text") as mock_tr:
            await text_message_handler(upd, ctx)
            mock_tr.assert_not_called()
        self.assertIsNone(config.get_user_session(self.user_b).active_text)
        self.assertIn("Approval Required", upd.message.reply_text.call_args[0][0])

        # Also denied via standalone bot.py
        upd.message.reply_text.reset_mock()
        await standalone_bot.text_message_handler(upd, ctx)
        self.assertIn("Approval Required", upd.message.reply_text.call_args[0][0])

    # 5. Telegram Group Admin cannot access Admin Portal and cannot approve others
    async def test_05_telegram_group_admin_cannot_access_admin_portal(self):
        group_id = -100777888999
        chat_mock = _make_group_chat(group_id, "Some Public Group")
        # Even if Telegram says this user is an 'administrator' or 'creator' of the group:
        member_mock = MagicMock()
        member_mock.status = "administrator"
        chat_mock.get_member = AsyncMock(return_value=member_mock)

        upd = MagicMock()
        upd.effective_user = _make_user(self.group_admin_uid, username="tg_grp_admin", first_name="GrpAdmin")
        upd.effective_chat = chat_mock
        upd.message.reply_text = AsyncMock()
        upd.effective_message = upd.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock

        # Cannot open /admin or /owner
        await admin_panel_handler(upd, ctx)
        self.assertIn("Unauthorized Access", upd.message.reply_text.call_args[0][0])
        self.assertFalse(is_bot_admin(self.group_admin_uid))

        # Cannot execute admin callbacks either
        cb = MagicMock()
        cb.effective_user = upd.effective_user
        cb.effective_chat = chat_mock
        cb.callback_query.data = f"adm:apr:{self.user_a}"
        cb.callback_query.answer = AsyncMock()
        await callback_query_handler(cb, ctx)
        cb.callback_query.answer.assert_awaited_once()
        self.assertIn("Unauthorized", cb.callback_query.answer.call_args[0][0])
        self.assertFalse(is_approved_user(self.user_a))

    # 6. Approved translation user cannot access Owner Dashboard
    async def test_06_approved_user_cannot_access_owner_dashboard(self):
        approve_user(self.user_a, self.owner_id)
        upd = MagicMock()
        upd.effective_user = _make_user(self.user_a)
        upd.effective_chat = _make_private_chat(self.user_a)
        upd.message.reply_text = AsyncMock()
        upd.effective_message = upd.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock

        await admin_panel_handler(upd, ctx)
        self.assertIn("Unauthorized Access", upd.message.reply_text.call_args[0][0])

        # Also denied in standalone bot.py
        cb = MagicMock()
        cb.effective_user = upd.effective_user
        cb.effective_chat = upd.effective_chat
        cb.callback_query.data = "adm:home"
        cb.callback_query.answer = AsyncMock()
        await standalone_bot.callback_query_handler(cb, ctx)
        self.assertIn("Unauthorized", cb.callback_query.answer.call_args[0][0])

    # 7 & 8. Only Owner can add/remove admins; admins are separate from approved users & cannot modify Owner
    async def test_07_08_admin_management_and_owner_protection(self):
        approve_user(self.user_a, self.owner_id)

        # Non-owner cannot run /addadmin
        upd_non_owner = MagicMock()
        upd_non_owner.effective_user = _make_user(self.user_a)
        upd_non_owner.message.reply_text = AsyncMock()
        upd_non_owner.effective_message = upd_non_owner.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock
        ctx.args = [str(self.trusted_admin_uid)]
        await addadmin_handler(upd_non_owner, ctx)
        self.assertFalse(is_bot_admin(self.trusted_admin_uid))
        self.assertIn("Only the Permanent Super Owner", upd_non_owner.message.reply_text.call_args[0][0])

        # Owner runs /addadmin USER_ID
        upd_owner = MagicMock()
        upd_owner.effective_user = _make_user(self.owner_id, first_name="Boss")
        upd_owner.message.reply_text = AsyncMock()
        upd_owner.effective_message = upd_owner.message
        await addadmin_handler(upd_owner, ctx)
        self.assertTrue(is_bot_admin(self.trusted_admin_uid))
        self.assertFalse(is_owner(self.trusted_admin_uid))
        # Separate roles: newly added admin does NOT automatically get translation access
        self.assertFalse(is_approved_user(self.trusted_admin_uid))
        # Default permission: can_approve_users is False until explicitly granted
        self.assertFalse(has_permission(self.trusted_admin_uid, "can_approve_users"))

        # Trusted admin cannot approve users before Owner grants permission
        with self.assertRaises(PermissionError):
            approve_user(self.user_b, self.trusted_admin_uid)

        # Owner-only controls blocked for sub-admin
        cb_adm = MagicMock()
        cb_adm.effective_user = _make_user(self.trusted_admin_uid)
        cb_adm.callback_query.data = "adm:settings"
        cb_adm.callback_query.answer = AsyncMock()
        await callback_query_handler(cb_adm, ctx)
        self.assertIn("Owner-Only", cb_adm.callback_query.answer.call_args[0][0])

        # Sub-admin cannot add/remove admins or remove/block/revoke/reject Owner
        upd_sub = MagicMock()
        upd_sub.effective_user = _make_user(self.trusted_admin_uid)
        upd_sub.message.reply_text = AsyncMock()
        upd_sub.effective_message = upd_sub.message
        ctx.args = [str(self.owner_id)]
        await removeadmin_handler(upd_sub, ctx)
        self.assertIn("Only the Permanent Super Owner", upd_sub.message.reply_text.call_args[0][0])
        self.assertTrue(is_owner(self.owner_id))

        # Even with all permissions toggled on by Owner, sub-admin STILL cannot block, revoke, reject, or demote Owner!
        for perm in ("can_approve_users", "can_block_users", "can_manage_groups"):
            toggle_admin_permission(self.trusted_admin_uid, perm, self.owner_id)
        with self.assertRaises(PermissionError):
            block_user(self.owner_id, self.trusted_admin_uid)
        with self.assertRaises(PermissionError):
            revoke_user(self.owner_id, self.trusted_admin_uid)
        with self.assertRaises(PermissionError):
            reject_user(self.owner_id, self.trusted_admin_uid)
        with self.assertRaises(PermissionError):
            remove_bot_admin(self.owner_id, self.trusted_admin_uid)

        # Now trusted admin WITH granted can_approve_users CAN approve user_b
        approve_user(self.user_b, self.trusted_admin_uid)
        self.assertTrue(is_approved_user(self.user_b))

        # Owner itself cannot remove itself as Owner
        with self.assertRaises(PermissionError):
            remove_bot_admin(self.owner_id, self.owner_id)
        with self.assertRaises(PermissionError):
            block_user(self.owner_id, self.owner_id)

        # Owner lists & removes trusted admin
        await listadmins_handler(upd_owner, ctx)
        self.assertIn(str(self.trusted_admin_uid), upd_owner.message.reply_text.call_args[0][0])
        ctx.args = [str(self.trusted_admin_uid)]
        await removeadmin_handler(upd_owner, ctx)
        self.assertFalse(is_bot_admin(self.trusted_admin_uid))

    # 9. Revoked users immediately lose translation & callback access
    async def test_09_revoked_user_loses_access_immediately(self):
        approve_user(self.user_a, self.owner_id)
        self.assertTrue(is_approved_user(self.user_a))

        # Simulate buffered text before revocation
        config.get_user_session(self.user_a).active_text = "Pending text"

        upd_owner = MagicMock()
        upd_owner.effective_user = _make_user(self.owner_id)
        upd_owner.message.reply_text = AsyncMock()
        upd_owner.effective_message = upd_owner.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock
        ctx.args = [str(self.user_a)]

        await revoke_command_handler(upd_owner, ctx)
        self.assertFalse(is_approved_user(self.user_a))

        # Stale inline callback must immediately fail authorization!
        cb = MagicMock()
        cb.effective_user = _make_user(self.user_a)
        cb.effective_chat = _make_private_chat(self.user_a)
        cb.callback_query.data = "action_translate"
        cb.callback_query.answer = AsyncMock()
        with patch("handlers.callbacks.translate_text") as mock_tr:
            await callback_query_handler(cb, ctx)
            mock_tr.assert_not_called()
        self.assertIn("Approval required", cb.callback_query.answer.call_args[0][0])

    # 10. Blocked users cannot use the bot (commands, text, docs, callbacks)
    async def test_10_blocked_user_denied_everywhere(self):
        approve_user(self.user_a, self.owner_id)

        upd_owner = MagicMock()
        upd_owner.effective_user = _make_user(self.owner_id)
        upd_owner.message.reply_text = AsyncMock()
        upd_owner.effective_message = upd_owner.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock
        ctx.args = [str(self.user_a), "Abuse"]
        await block_command_handler(upd_owner, ctx)

        self.assertTrue(is_blocked(self.user_a))
        self.assertFalse(is_approved_user(self.user_a))

        upd_u = MagicMock()
        upd_u.effective_user = _make_user(self.user_a)
        upd_u.effective_chat = _make_private_chat(self.user_a)
        upd_u.message.text = "Hello?"
        upd_u.message.reply_text = AsyncMock()
        upd_u.effective_message = upd_u.message

        await start_handler(upd_u, ctx)
        blocked_msg = upd_u.message.reply_text.call_args[0][0]
        self.assertIn("blocked", blocked_msg.lower())
        self.assertIn("@Dragonsupreme", blocked_msg)
        self.assertNotIn(str(self.user_a), blocked_msg)
        # Blocked user must NOT generate a pending request
        self.assertEqual(len(list_pending_requests()), 0)

        # Unblock restores unapproved status (must still be approved to translate)
        ctx.args = [str(self.user_a)]
        await unblock_command_handler(upd_owner, ctx)
        self.assertFalse(is_blocked(self.user_a))
        self.assertFalse(is_approved_user(self.user_a))

    # 11. Permissions survive bot restart / database re-initialization
    async def test_11_permissions_persist_across_restart(self):
        approve_user(self.user_a, self.owner_id)
        block_user(self.user_b, self.owner_id, reason="Test block")
        add_bot_admin(self.trusted_admin_uid, self.owner_id)
        toggle_admin_permission(self.trusted_admin_uid, "can_approve_users", self.owner_id)

        # Simulate complete bot process restart by resetting cached DB state & reloading from same sqlite file
        config.USER_SESSIONS.clear()
        set_db_path_for_tests(self.db_path)

        self.assertTrue(is_owner(self.owner_id))
        self.assertTrue(is_approved_user(self.user_a))
        self.assertTrue(is_blocked(self.user_b))
        self.assertTrue(is_bot_admin(self.trusted_admin_uid))
        self.assertTrue(has_permission(self.trusted_admin_uid, "can_approve_users"))
        self.assertFalse(has_permission(self.trusted_admin_uid, "can_block_users"))

    # 12. Security checks: Forwarded impersonation blocked, Secret redaction works, Backup group hidden
    async def test_12_security_forwarding_and_secret_protection(self):
        # Unapproved user forwards a message from the Owner: effective_user is STILL user_a!
        upd = MagicMock()
        upd.effective_user = _make_user(self.user_a)
        upd.effective_chat = _make_private_chat(self.user_a)
        upd.message.text = "Forwarded text from Owner"
        upd.message.forward_origin = MagicMock()
        upd.message.reply_text = AsyncMock()
        upd.effective_message = upd.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock

        await text_message_handler(upd, ctx)
        self.assertFalse(is_approved_user(self.user_a))
        self.assertIn("Approval Required", upd.message.reply_text.call_args[0][0])

        # Verify redact_sensitive_text scrubs OWNER_ID, token, backup ID
        dirty = f"Error for owner {self.owner_id} on chat {config.get_backup_chat_id()}"
        redacted = redact_sensitive_text(dirty)
        self.assertNotIn(str(self.owner_id), redacted)

        # Verify backup group stays flagged hidden/excluded in groups
        upsert_group(-100999888777, "Hidden Backup", "supergroup", is_backup=True, added_by=self.owner_id)
        ok, _ = toggle_group_allowed(-1009988777, self.owner_id)
        self.assertFalse(ok)
        self.assertGreaterEqual(get_bot_stats()["total_users"], 1)

    # 13. Full Owner Dashboard navigation, live activity feed ("who is using"), interactive block prompt, and settings
    async def test_13_owner_dashboard_navigation_and_prompts(self):
        ctx = MagicMock()
        ctx.bot = self.bot_mock

        # Open Owner Dashboard via /owner
        upd_owner = MagicMock()
        upd_owner.effective_user = _make_user(self.owner_id, username="boss", first_name="Boss")
        upd_owner.effective_chat = _make_private_chat(self.owner_id)
        upd_owner.message.reply_text = AsyncMock()
        upd_owner.effective_message = upd_owner.message
        await admin_panel_handler(upd_owner, ctx)

        dash_text, dash_kwargs = upd_owner.message.reply_text.call_args[0][0], upd_owner.message.reply_text.call_args.kwargs
        self.assertIn("SUPER OWNER CONTROL PANEL", dash_text)
        kb_text = str(dash_kwargs["reply_markup"].inline_keyboard)
        for required_cb in (
            "adm:pending:0",
            "adm:prompt:approve",
            "adm:prompt:reject",
            "adm:prompt:revoke",
            "adm:approved:0",
            "adm:activity:0",
            "adm:prompt:block",
            "adm:blocked:0",
            "adm:stats",
            "adm:groups:0",
            "adm:admins:0",
            "adm:settings",
        ):
            self.assertIn(required_cb, kb_text)

        # Navigate to Bot Statistics, Live Activity, and Settings
        cb = MagicMock()
        cb.effective_user = upd_owner.effective_user
        cb.effective_chat = upd_owner.effective_chat
        cb.callback_query.answer = AsyncMock()
        cb.callback_query.edit_message_text = AsyncMock()
        cb.callback_query.message = MagicMock()
        cb.callback_query.message.reply_text = AsyncMock()

        for section in ("adm:stats", "adm:activity:0", "adm:settings", "adm:set_tgl:notify_owner_on_usage"):
            cb.callback_query.data = section
            await callback_query_handler(cb, ctx)
        self.assertEqual(get_setting("notify_owner_on_usage"), "1")

        # Interactive prompt: Owner clicks "Block User" -> enters "2000001 Spam"
        cb.callback_query.data = "adm:prompt:block"
        await callback_query_handler(cb, ctx)
        self.assertEqual(config.get_user_session(self.owner_id).awaiting_admin_action, "block")

        upd_prompt = MagicMock()
        upd_prompt.effective_user = upd_owner.effective_user
        upd_prompt.effective_chat = upd_owner.effective_chat
        upd_prompt.message.text = f"{self.user_a} Spamming"
        upd_prompt.message.reply_text = AsyncMock()
        upd_prompt.effective_message = upd_prompt.message
        await text_message_handler(upd_prompt, ctx)
        self.assertTrue(is_blocked(self.user_a))
        self.assertIsNone(config.get_user_session(self.owner_id).awaiting_admin_action)

    # 14. Owner can inspect & customize Owner Contact username; non-owners cannot
    async def test_14_owner_contact_setting_and_permissions(self):
        add_bot_admin(self.trusted_admin_uid, self.owner_id)
        ctx = MagicMock()
        ctx.bot = self.bot_mock

        # Sub-admin must be denied changing owner contact
        cb_sub = MagicMock()
        cb_sub.effective_user = _make_user(self.trusted_admin_uid)
        cb_sub.effective_chat = _make_private_chat(self.trusted_admin_uid)
        cb_sub.callback_query.data = "adm:prompt:set_contact"
        cb_sub.callback_query.answer = AsyncMock()
        await callback_query_handler(cb_sub, ctx)
        self.assertIn("Permission denied", cb_sub.callback_query.answer.call_args[0][0])

        # Owner updates contact username via settings prompt (including underscore safety)
        cb_own = MagicMock()
        cb_own.effective_user = _make_user(self.owner_id)
        cb_own.effective_chat = _make_private_chat(self.owner_id)
        cb_own.callback_query.data = "adm:prompt:set_contact"
        cb_own.callback_query.answer = AsyncMock()
        cb_own.callback_query.message = MagicMock()
        cb_own.callback_query.message.reply_text = AsyncMock()
        await callback_query_handler(cb_own, ctx)
        self.assertEqual(config.get_user_session(self.owner_id).awaiting_admin_action, "set_contact")

        upd_set = MagicMock()
        upd_set.effective_user = cb_own.effective_user
        upd_set.effective_chat = cb_own.effective_chat
        upd_set.message.text = "Dragon_support"
        upd_set.message.reply_text = AsyncMock()
        upd_set.effective_message = upd_set.message
        await text_message_handler(upd_set, ctx)
        self.assertEqual(get_setting("owner_contact"), "@Dragon_support")

        # Unapproved user now sees @Dragon\_support in Markdown reply
        upd_u = MagicMock()
        upd_u.effective_user = _make_user(self.user_b, username="visitor", first_name="Kiran")
        upd_u.effective_chat = _make_private_chat(self.user_b)
        upd_u.message.text = "Hi"
        upd_u.message.reply_text = AsyncMock()
        upd_u.effective_message = upd_u.message
        await start_handler(upd_u, ctx)
        denied_txt = upd_u.message.reply_text.call_args[0][0]
        self.assertIn("@Dragon\\_support", denied_txt)
        self.assertNotIn(str(self.user_b), denied_txt)

    # 15. Signed Telegram Cloud Snapshot survives complete DB container wipes
    async def test_15_cloud_state_sync_sign_wipe_and_restore(self):
        from services.database import (
            set_user_preferred_language,
            get_user_preferred_language,
        )
        from services.state_sync import (
            export_db_snapshot,
            sign_state_payload,
            verify_and_decode_state_bytes,
            restore_snapshot_into_db,
        )

        approve_user(self.user_a, self.owner_id, username="alpha", first_name="Alpha")
        set_user_preferred_language(self.user_a, "fr")
        block_user(self.user_b, self.owner_id, reason="Spammer")
        add_bot_admin(self.trusted_admin_uid, self.owner_id)
        toggle_admin_permission(self.trusted_admin_uid, "can_approve_users", self.owner_id)
        set_setting("owner_contact", "@CustomSupport", self.owner_id)

        snap = export_db_snapshot(self.db_path, bump_version=True)
        signed_bytes = sign_state_payload(snap, bot_token="unit_tok_123", owner_id=self.owner_id)

        # Verify tampering fails HMAC verification strictly
        tampered = signed_bytes.replace(b"@CustomSupport", b"@EvilFakeUserX")
        self.assertIsNone(verify_and_decode_state_bytes(tampered, bot_token="unit_tok_123", owner_id=self.owner_id))

        decoded = verify_and_decode_state_bytes(signed_bytes, bot_token="unit_tok_123", owner_id=self.owner_id)
        self.assertIsNotNone(decoded)

        # Simulate complete Render container disk wipe onto a fresh empty SQLite file
        wiped_db = os.path.join(TEMP_DIR, f"test_wiped_{int(time.time() * 1000)}.sqlite3")
        try:
            set_db_path_for_tests(wiped_db)
            self.assertFalse(is_approved_user(self.user_a))
            applied = restore_snapshot_into_db(wiped_db, decoded)
            self.assertTrue(applied)

            # All permissions, blocks, admins, settings, and language prefs survived wipe!
            self.assertTrue(is_approved_user(self.user_a))
            self.assertEqual(get_user_preferred_language(self.user_a), "fr")
            self.assertTrue(is_blocked(self.user_b))
            self.assertTrue(is_bot_admin(self.trusted_admin_uid))
            self.assertTrue(has_permission(self.trusted_admin_uid, "can_approve_users"))
            self.assertEqual(get_setting("owner_contact"), "@CustomSupport")

            # Now Owner explicitly revokes user_a -> pushed snapshot must remove user_a on next restore
            revoke_user(self.user_a, self.owner_id)
            snap2 = export_db_snapshot(wiped_db, bump_version=True)
            signed2 = sign_state_payload(snap2, bot_token="unit_tok_123", owner_id=self.owner_id)
            decoded2 = verify_and_decode_state_bytes(signed2, bot_token="unit_tok_123", owner_id=self.owner_id)

            wiped_db2 = os.path.join(TEMP_DIR, f"test_wiped2_{int(time.time() * 1000)}.sqlite3")
            try:
                set_db_path_for_tests(wiped_db2)
                self.assertTrue(restore_snapshot_into_db(wiped_db2, decoded2))
                self.assertFalse(is_approved_user(self.user_a))
                self.assertTrue(is_blocked(self.user_b))
            finally:
                for ext in ("", "-wal", "-shm"):
                    if os.path.exists(wiped_db2 + ext):
                        os.remove(wiped_db2 + ext)
        finally:
            set_db_path_for_tests(self.db_path)
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(wiped_db + ext):
                    os.remove(wiped_db + ext)

    # 16. Env allowlist (APPROVED_USERS / BOT_ADMINS / BLOCKED_USERS) + Telegram HTTP Sync round-trip
    async def test_16_env_allowlist_and_mocked_telegram_cloud_sync(self):
        from services import state_sync

        orig_app = os.environ.get("APPROVED_USERS")
        orig_adm = os.environ.get("BOT_ADMINS")
        orig_blk = os.environ.get("BLOCKED_USERS")
        saved_pinned = dict(state_sync._PINNED_MSG_MAP)
        saved_ver = state_sync._KNOWN_CLOUD_VERSION
        saved_restored = set(state_sync._RESTORED_PATHS)

        wiped_cloud_db = os.path.join(TEMP_DIR, f"test_cloud_{int(time.time() * 1000)}.sqlite3")
        try:
            os.environ["APPROVED_USERS"] = f"{self.user_a}, {self.user_b}"
            os.environ["BOT_ADMINS"] = str(self.trusted_admin_uid)
            os.environ["BLOCKED_USERS"] = f"{self.owner_id}, {self.user_b}"  # Owner immune; user_b blocked beats approved

            sync_owner_from_env(self.db_path)
            self.assertTrue(is_owner(self.owner_id))
            self.assertFalse(is_blocked(self.owner_id))
            self.assertTrue(is_approved_user(self.user_a))
            self.assertTrue(is_blocked(self.user_b))
            self.assertFalse(is_approved_user(self.user_b))
            self.assertTrue(is_bot_admin(self.trusted_admin_uid))

            # Mock Telegram HTTP endpoints for sendDocument -> pinChatMessage -> editMessageMedia -> getChat -> getFile
            stored_files = {}
            pinned_state = {"msg_id": None, "file_bytes": None}

            class _Resp:
                def __init__(self, status_code=200, json_data=None, content=b"", content_type="application/json"):
                    self.status_code = status_code
                    self._json = json_data
                    self.content = content
                    self.headers = {"content-type": content_type}
                    self.text = ""

                def json(self):
                    return self._json

            def _fake_post(url, data=None, files=None, timeout=15):
                if url.endswith("/sendDocument"):
                    f_bytes = files["document"][1].read()
                    pinned_state["msg_id"] = 777
                    pinned_state["file_bytes"] = f_bytes
                    stored_files["snap_path"] = f_bytes
                    return _Resp(200, {"ok": True, "result": {"message_id": 777}})
                if url.endswith("/pinChatMessage"):
                    return _Resp(200, {"ok": True, "result": True})
                if url.endswith("/editMessageMedia"):
                    f_bytes = files["doc"][1].read()
                    pinned_state["file_bytes"] = f_bytes
                    stored_files["snap_path"] = f_bytes
                    return _Resp(200, {"ok": True, "result": {"message_id": pinned_state["msg_id"]}})
                return _Resp(404, {"ok": False})

            def _fake_get(url, params=None, timeout=15):
                if url.endswith("/getChat"):
                    if pinned_state["msg_id"]:
                        return _Resp(
                            200,
                            {
                                "ok": True,
                                "result": {
                                    "pinned_message": {
                                        "message_id": pinned_state["msg_id"],
                                        "caption": state_sync.STATE_TAG,
                                        "document": {"file_id": "FILE_SNAP_1", "file_name": state_sync.SNAPSHOT_FILENAME},
                                    }
                                },
                            },
                        )
                    return _Resp(200, {"ok": True, "result": {}})
                if url.endswith("/getFile"):
                    return _Resp(200, {"ok": True, "result": {"file_path": "documents/snap.json"}})
                if "/file/bot" in url:
                    return _Resp(200, None, content=stored_files["snap_path"], content_type="application/octet-stream")
                return _Resp(404, {"ok": False})

            state_sync._PINNED_MSG_MAP.clear()
            state_sync._KNOWN_CLOUD_VERSION = 0
            state_sync._RESTORED_PATHS.add(self.db_path)

            with patch.object(state_sync, "BOT_TOKEN", "test_tok_999"), \
                 patch.object(state_sync._http, "post", side_effect=_fake_post), \
                 patch.object(state_sync._http, "get", side_effect=_fake_get):
                ok1, _ = state_sync.push_cloud_state(self.db_path, force_enable=True)
                self.assertTrue(ok1)
                self.assertEqual(pinned_state["msg_id"], 777)

                # Approve another user and push again -> updates pinned msg in place via editMessageMedia
                approve_user(5551234, self.owner_id, username="new_perm")
                ok2, _ = state_sync.push_cloud_state(self.db_path, force_enable=True)
                self.assertTrue(ok2)

                # Clear env lists and simulate a fresh wiped container restoring purely from Telegram Cloud!
                os.environ.pop("APPROVED_USERS", None)
                os.environ.pop("BOT_ADMINS", None)
                os.environ.pop("BLOCKED_USERS", None)
                state_sync._PINNED_MSG_MAP.clear()
                state_sync._KNOWN_CLOUD_VERSION = 0
                set_db_path_for_tests(wiped_cloud_db)
                self.assertFalse(is_approved_user(5551234))

                restored = state_sync.restore_cloud_state(wiped_cloud_db, force_enable=True)
                self.assertTrue(restored)
                self.assertTrue(is_approved_user(5551234))
                self.assertTrue(is_approved_user(self.user_a))
                self.assertTrue(is_blocked(self.user_b))
                self.assertTrue(is_bot_admin(self.trusted_admin_uid))
        finally:
            set_db_path_for_tests(self.db_path)
            for k, orig in (("APPROVED_USERS", orig_app), ("BOT_ADMINS", orig_adm), ("BLOCKED_USERS", orig_blk)):
                if orig is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = orig
            state_sync._PINNED_MSG_MAP.clear()
            state_sync._PINNED_MSG_MAP.update(saved_pinned)
            state_sync._KNOWN_CLOUD_VERSION = saved_ver
            state_sync._RESTORED_PATHS.clear()
            state_sync._RESTORED_PATHS.update(saved_restored)
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(wiped_cloud_db + ext):
                    os.remove(wiped_cloud_db + ext)

    # 17. Single-approval guarantee + Markdown BadRequest fallback + help/unknown commands + failed restore guard
    async def test_17_non_owner_single_approval_markdown_resilience_and_unknown_command(self):
        from telegram.error import BadRequest
        from services import state_sync
        from handlers.commands import help_handler, unknown_command_handler

        # First /start creates single pending request
        upd = MagicMock()
        upd.effective_user = _make_user(self.user_a, username="ravi", first_name="Ravi")
        upd.effective_chat = _make_private_chat(self.user_a)
        upd.message.text = "/start"
        upd.message.reply_text = AsyncMock()
        upd.effective_message = upd.message
        ctx = MagicMock()
        ctx.bot = self.bot_mock
        ctx.bot.id = 8914441764
        ctx.bot.username = "doc_trans_splitter_bot"

        await standalone_bot.start_handler(upd, ctx)
        self.assertEqual(self.bot_mock.send_message.await_count, 1)

        # Owner approves user ONCE -> repeated interactions must NEVER trigger another approval request
        approve_user(self.user_a, self.owner_id, username="ravi", first_name="Ravi")
        self.bot_mock.send_message.reset_mock()

        for _ in range(3):
            upd.message.reply_text.reset_mock()
            await standalone_bot.start_handler(upd, ctx)
            self.assertIn("Welcome, Ravi", upd.message.reply_text.call_args[0][0])
        self.assertEqual(self.bot_mock.send_message.await_count, 0)

        # /help & unrecognized commands reply to approved users instead of staying silent
        upd.message.reply_text.reset_mock()
        await help_handler(upd, ctx)
        self.assertIn("Bot Commands", upd.message.reply_text.call_args[0][0])

        upd.message.text = "/unknown_cmd"
        upd.message.reply_text.reset_mock()
        await unknown_command_handler(upd, ctx)
        self.assertIn("Unknown command", upd.message.reply_text.call_args[0][0])
        upd.message.reply_text.reset_mock()
        await standalone_bot.unknown_command_handler(upd, ctx)
        self.assertIn("Unknown command", upd.message.reply_text.call_args[0][0])

        # Edge-case text ("___" / "hello\\") + Telegram BadRequest fallback must never silently swallow reply
        upd.message.text = "___"
        upd.message.reply_text = AsyncMock(side_effect=[BadRequest("Can't parse entities"), MagicMock()])
        upd.effective_message = upd.message
        await standalone_bot.text_message_handler(upd, ctx)
        self.assertEqual(upd.message.reply_text.await_count, 2)
        self.assertEqual(config.get_user_session(self.user_a).active_text, "___")

        # Verify transient restore failure does NOT falsely mark DB path as restored
        saved_restored = set(state_sync._RESTORED_PATHS)
        probe_db = os.path.join(TEMP_DIR, f"test_restore_fail_{int(time.time() * 1000)}.sqlite3")
        try:
            state_sync._RESTORED_PATHS.discard(probe_db)
            with patch.object(state_sync, "_tg_fetch_pinned_snapshot_with_status", return_value=(False, None)):
                ok = state_sync.restore_cloud_state(probe_db, force_enable=True)
            self.assertFalse(ok)
            self.assertNotIn(probe_db, state_sync._RESTORED_PATHS)
        finally:
            state_sync._RESTORED_PATHS.clear()
            state_sync._RESTORED_PATHS.update(saved_restored)

    # 18. Direct group interactions respond cleanly while casual group chatter & backup group stay silent
    async def test_18_direct_group_interaction_responses_vs_silent_chatter(self):
        group_id = -100333222111
        set_setting("allow_groups", "0", self.owner_id)

        ctx = MagicMock()
        ctx.bot = self.bot_mock
        ctx.bot.id = 8914441764
        ctx.bot.username = "doc_trans_splitter_bot"

        # 1) Unrelated casual text in disabled group stays silent
        upd_chatter = MagicMock()
        upd_chatter.effective_user = _make_user(self.user_b, first_name="Chatter")
        upd_chatter.effective_chat = _make_group_chat(group_id, "Public Hangout")
        upd_chatter.message.text = "hey guys how is everyone"
        upd_chatter.message.caption = None
        upd_chatter.message.document = None
        upd_chatter.message.reply_to_message = None
        upd_chatter.message.reply_text = AsyncMock()
        upd_chatter.effective_message = upd_chatter.message
        await standalone_bot.text_message_handler(upd_chatter, ctx)
        upd_chatter.message.reply_text.assert_not_awaited()

        # 2) Direct @bot mention by UNAPPROVED user in disabled group shows Approval Required & alerts Owner
        upd_mention = MagicMock()
        upd_mention.effective_user = _make_user(self.user_b, username="visitor_b", first_name="VisitorB")
        upd_mention.effective_chat = _make_group_chat(group_id, "Public Hangout")
        upd_mention.message.text = "@doc_trans_splitter_bot translate this"
        upd_mention.message.caption = None
        upd_mention.message.document = None
        upd_mention.message.reply_to_message = None
        upd_mention.message.reply_text = AsyncMock()
        upd_mention.effective_message = upd_mention.message
        await standalone_bot.text_message_handler(upd_mention, ctx)
        upd_mention.message.reply_text.assert_awaited_once()
        self.assertIn("Approval Required", upd_mention.message.reply_text.call_args[0][0])

        # 3) Direct document upload by APPROVED user in disabled group gives helpful guidance instead of silence
        approve_user(self.user_a, self.owner_id, username="ravi", first_name="Ravi")
        upd_doc = MagicMock()
        upd_doc.effective_user = _make_user(self.user_a, username="ravi", first_name="Ravi")
        upd_doc.effective_chat = _make_group_chat(group_id, "Public Hangout")
        upd_doc.message.text = None
        upd_doc.message.caption = None
        upd_doc.message.document = MagicMock(file_id="real_file_id_123", file_name="notes.txt")
        upd_doc.message.reply_to_message = None
        upd_doc.message.reply_text = AsyncMock()
        upd_doc.effective_message = upd_doc.message
        await standalone_bot.document_upload_handler(upd_doc, ctx)
        upd_doc.message.reply_text.assert_awaited_once()
        self.assertIn("Group Processing Disabled", upd_doc.message.reply_text.call_args[0][0])

    # 19. Render cloud webhook ingress & health check verification
    async def test_19_webhook_handler_auth_and_update_queue(self):
        import asyncio
        import http.server
        import json
        import threading
        import urllib.request
        import urllib.error
        from telegram import Bot

        wh_path = config.get_webhook_path("unit_tok_wh_123")
        wh_secret = config.get_webhook_secret_token("unit_tok_wh_123")

        loop = asyncio.get_running_loop()
        fake_app = MagicMock()
        fake_app.update_queue = asyncio.Queue()
        fake_app.bot = Bot(token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789")

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), config.HealthCheckHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            config._configure_webhook_runtime(app=fake_app, loop=loop, path=wh_path, secret=wh_secret, mode="webhook")

            # GET / health check reports active webhook mode
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                health_body = resp.read().decode("utf-8")
                self.assertIn("webhook", health_body.lower())

            # Wrong path -> 404
            req_404 = urllib.request.Request(
                f"http://127.0.0.1:{port}/wrong_hook",
                data=b'{"update_id":1}',
                method="POST",
                headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": wh_secret},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_404:
                urllib.request.urlopen(req_404, timeout=5)
            self.assertEqual(ctx_404.exception.code, 404)

            # Wrong secret -> 403
            req_403 = urllib.request.Request(
                f"http://127.0.0.1:{port}/{wh_path}",
                data=b'{"update_id":1}',
                method="POST",
                headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "wrong_secret"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                urllib.request.urlopen(req_403, timeout=5)
            self.assertEqual(ctx_403.exception.code, 403)

            # Valid secret & Telegram update -> 200 + enqueued onto update_queue
            upd_payload = json.dumps({
                "update_id": 98765,
                "message": {
                    "message_id": 10,
                    "date": 1700000000,
                    "chat": {"id": self.user_a, "type": "private", "first_name": "Ravi"},
                    "from": {"id": self.user_a, "is_bot": False, "first_name": "Ravi"},
                    "text": "/start",
                },
            }).encode("utf-8")
            req_ok = urllib.request.Request(
                f"http://127.0.0.1:{port}/{wh_path}",
                data=upd_payload,
                method="POST",
                headers={"Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": wh_secret},
            )
            with urllib.request.urlopen(req_ok, timeout=5) as resp_ok:
                self.assertEqual(resp_ok.status, 200)

            await asyncio.sleep(0.05)
            queued = fake_app.update_queue.get_nowait()
            self.assertEqual(queued.update_id, 98765)
            self.assertEqual(queued.effective_user.id, self.user_a)
            self.assertEqual(queued.effective_message.text, "/start")
        finally:
            config._configure_webhook_runtime(mode="polling")
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
