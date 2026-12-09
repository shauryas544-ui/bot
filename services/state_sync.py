import atexit
import hashlib
import hmac
import io
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from config import BOT_TOKEN, get_backup_chat_id, get_owner_id

logger = logging.getLogger("telegram_doc_bot.state_sync")

STATE_TAG = "#RBAC_CLOUD_STATE"
SNAPSHOT_FILENAME = "bot_state_backup.json"
VERSION_SETTING_KEY = "_cloud_state_version"

_SYNC_LOCK = threading.RLock()
_PINNED_MSG_MAP: Dict[str, int] = {}
_KNOWN_CLOUD_VERSION: int = 0
_RESTORED_PATHS: set = set()

_WORKER_LOCK = threading.Lock()
_PENDING_DB_PATH: Optional[str] = None
_SYNC_EVENT = threading.Event()
_FLUSH_DONE_EVENT = threading.Event()
_WORKER_STARTED = False
_LAST_SYNC_RESULT: Dict[str, Any] = {
    "status": "idle",
    "target": "none",
    "version": 0,
    "updated_at": "",
    "error": "",
}

_http = requests.Session()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def is_cloud_sync_enabled(force_enable: bool = False) -> bool:
    """
    Determines whether Telegram cloud state persistence should run.
    Disabled automatically during unit/pytest execution unless explicitly overridden.
    """
    if not force_enable:
        if (
            "unittest" in sys.modules
            or "pytest" in sys.modules
            or os.getenv("TESTING") == "1"
            or os.getenv("DISABLE_CLOUD_STATE_SYNC") == "1"
        ):
            return False
    if not BOT_TOKEN:
        return False
    return bool(get_backup_chat_id() or get_owner_id() is not None)


def _get_candidate_chats() -> List[Tuple[str, str]]:
    """
    Returns ordered list of `(chat_id_str, label)` targets for state backup & discovery.
    Prefers the hidden Backup Group when configured; falls back to Owner private chat.
    """
    targets: List[Tuple[str, str]] = []
    seen = set()
    backup_cid = str(get_backup_chat_id() or "").strip()
    if backup_cid and backup_cid not in seen:
        targets.append((backup_cid, "backup_group"))
        seen.add(backup_cid)
    owner_id = get_owner_id()
    if owner_id is not None:
        oid_str = str(owner_id)
        if oid_str not in seen:
            targets.append((oid_str, "owner_dm"))
            seen.add(oid_str)
    return targets


def get_primary_sync_target_label() -> str:
    """Human-readable label describing the active persistence backend."""
    if os.getenv("BOT_DB_PATH", "").strip().startswith("/data"):
        disk_note = " + Persistent Disk"
    else:
        disk_note = ""
    targets = _get_candidate_chats()
    if not targets or not BOT_TOKEN:
        return f"Local SQLite Only{disk_note}"
    _, kind = targets[0]
    if kind == "backup_group":
        return f"Telegram Cloud (Secret Backup Group){disk_note}"
    return f"Telegram Cloud (Owner Pinned Snapshot){disk_note}"


def _derive_hmac_key(bot_token: str, owner_id: int) -> bytes:
    seed = f"tg_doc_bot_rbac_state_v1:{bot_token}:{owner_id}".encode("utf-8")
    return hashlib.sha256(seed).digest()


def _canonical_json_bytes(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_state_payload(payload: Dict[str, Any], bot_token: Optional[str] = None, owner_id: Optional[int] = None) -> bytes:
    """Serializes and HMAC-SHA256 signs a state payload dictionary into JSON bytes."""
    tok = bot_token if bot_token is not None else BOT_TOKEN
    oid = owner_id if owner_id is not None else (get_owner_id() or 0)
    canonical = _canonical_json_bytes(payload)
    sig = hmac.new(_derive_hmac_key(tok, int(oid)), canonical, hashlib.sha256).hexdigest()
    wrapper = {"v": 1, "sig": sig, "payload": payload}
    return json.dumps(wrapper, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def verify_and_decode_state_bytes(
    raw_bytes: bytes,
    bot_token: Optional[str] = None,
    owner_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Verifies HMAC-SHA256 signature and decodes a cloud state backup file."""
    if not raw_bytes:
        return None
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("v") != 1:
            return None
        sig = doc.get("sig")
        payload = doc.get("payload")
        if not isinstance(sig, str) or not isinstance(payload, dict):
            return None

        tok = bot_token if bot_token is not None else BOT_TOKEN
        # Support owner_id match against current env or stored payload owner_id when current env matches
        oid_env = owner_id if owner_id is not None else get_owner_id()
        candidate_oids = []
        if oid_env is not None:
            candidate_oids.append(int(oid_env))
        if isinstance(payload.get("owner_id"), int) and payload["owner_id"] not in candidate_oids and oid_env is None:
            candidate_oids.append(int(payload["owner_id"]))
        if not candidate_oids:
            candidate_oids.append(0)

        canonical = _canonical_json_bytes(payload)
        for oid in candidate_oids:
            expected_sig = hmac.new(_derive_hmac_key(tok, oid), canonical, hashlib.sha256).hexdigest()
            if hmac.compare_digest(sig, expected_sig):
                return payload
        logger.warning("Rejected cloud state backup due to HMAC signature mismatch.")
        return None
    except Exception as exc:
        logger.warning(f"Failed to parse cloud state snapshot: {exc}")
        return None


def _open_db(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _read_local_version_and_counts(conn: sqlite3.Connection) -> Tuple[int, int]:
    row = conn.execute(
        "SELECT value FROM bot_settings WHERE key = ?", (VERSION_SETTING_KEY,)
    ).fetchone()
    try:
        ver = int(row["value"]) if row else 0
    except (ValueError, TypeError):
        ver = 0
    approved_cnt = conn.execute("SELECT COUNT(*) FROM approved_users").fetchone()[0]
    blocked_cnt = conn.execute("SELECT COUNT(*) FROM blocked_users").fetchone()[0]
    admin_cnt = conn.execute("SELECT COUNT(*) FROM bot_admins").fetchone()[0]
    return ver, int(approved_cnt) + int(blocked_cnt) + int(admin_cnt)


def export_db_snapshot(db_path: str, bump_version: bool = False) -> Dict[str, Any]:
    """Exports persistent RBAC, user, group, and settings tables from SQLite."""
    global _KNOWN_CLOUD_VERSION
    conn = _open_db(db_path)
    try:
        with conn:
            local_ver, _ = _read_local_version_and_counts(conn)
            target_ver = max(local_ver, _KNOWN_CLOUD_VERSION)
            if bump_version:
                target_ver += 1
                now_v = _utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO bot_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (VERSION_SETTING_KEY, str(target_ver), now_v),
                )
                _KNOWN_CLOUD_VERSION = target_ver

        def _fetch(query: str) -> List[Dict[str, Any]]:
            return [dict(r) for r in conn.execute(query).fetchall()]

        return {
            "schema": 1,
            "state_version": target_ver,
            "updated_at": _utc_now_iso(),
            "owner_id": get_owner_id(),
            "approved_users": _fetch(
                "SELECT user_id, username, first_name, approved_by, approved_at, notes FROM approved_users ORDER BY user_id"
            ),
            "blocked_users": _fetch(
                "SELECT user_id, username, first_name, blocked_by, reason, blocked_at FROM blocked_users ORDER BY user_id"
            ),
            "bot_admins": _fetch(
                "SELECT user_id, username, first_name, added_by, added_at FROM bot_admins ORDER BY user_id"
            ),
            "admin_permissions": _fetch(
                "SELECT user_id, can_view_users, can_approve_users, can_block_users, can_view_stats, can_manage_groups, updated_at FROM admin_permissions ORDER BY user_id"
            ),
            "groups": _fetch(
                "SELECT chat_id, title, chat_type, is_allowed, is_backup, added_by, added_at, last_active_at FROM groups ORDER BY chat_id"
            ),
            "bot_settings": _fetch(
                "SELECT key, value, updated_at FROM bot_settings ORDER BY key"
            ),
            "users": _fetch(
                "SELECT user_id, username, first_name, last_name, preferred_language, role, total_translations, total_splits, first_seen_at, last_seen_at FROM users ORDER BY user_id"
            ),
            "pending_requests": _fetch(
                "SELECT user_id, username, first_name, chat_id, chat_type, chat_title, status, requested_at, updated_at, reviewed_by, reviewed_at FROM pending_requests ORDER BY updated_at DESC LIMIT 500"
            ),
        }
    finally:
        conn.close()


def restore_snapshot_into_db(db_path: str, payload: Dict[str, Any]) -> bool:
    """
    Atomically restores a verified snapshot into SQLite when the snapshot is newer
    or the local database was freshly wiped. Returns True if applied.
    """
    global _KNOWN_CLOUD_VERSION
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        return False

    cloud_ver = int(payload.get("state_version") or 0)
    conn = _open_db(db_path)
    try:
        local_ver, local_rbac_count = _read_local_version_and_counts(conn)
        has_cloud_data = any(
            bool(payload.get(k))
            for k in ("approved_users", "blocked_users", "bot_admins", "groups", "users")
        )
        should_restore = (local_rbac_count == 0 and local_ver == 0 and has_cloud_data) or (cloud_ver > local_ver)
        if not should_restore:
            _KNOWN_CLOUD_VERSION = max(_KNOWN_CLOUD_VERSION, local_ver, cloud_ver)
            return False

        with conn:
            # 1. Restore bot_settings
            for s in payload.get("bot_settings", []):
                conn.execute(
                    """
                    INSERT INTO bot_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (s["key"], str(s["value"]), s.get("updated_at") or _utc_now_iso()),
                )

            # 2. Restore users (preserving higher local counters if any)
            for u in payload.get("users", []):
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, last_name, preferred_language, role, total_translations, total_splits, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        first_name = COALESCE(excluded.first_name, users.first_name),
                        last_name = COALESCE(excluded.last_name, users.last_name),
                        preferred_language = excluded.preferred_language,
                        role = excluded.role,
                        total_translations = MAX(users.total_translations, excluded.total_translations),
                        total_splits = MAX(users.total_splits, excluded.total_splits),
                        last_seen_at = excluded.last_seen_at
                    """,
                    (
                        int(u["user_id"]),
                        u.get("username"),
                        u.get("first_name"),
                        u.get("last_name"),
                        u.get("preferred_language") or "hi",
                        u.get("role") or "unapproved",
                        int(u.get("total_translations") or 0),
                        int(u.get("total_splits") or 0),
                        u.get("first_seen_at") or _utc_now_iso(),
                        u.get("last_seen_at") or _utc_now_iso(),
                    ),
                )

            # 3. Authoritative replace for RBAC state so revocations/blocks also sync accurately
            conn.execute("DELETE FROM approved_users")
            for a in payload.get("approved_users", []):
                conn.execute(
                    """
                    INSERT INTO approved_users (user_id, username, first_name, approved_by, approved_at, notes)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(a["user_id"]),
                        a.get("username"),
                        a.get("first_name"),
                        int(a.get("approved_by") or 0),
                        a.get("approved_at") or _utc_now_iso(),
                        a.get("notes") or "",
                    ),
                )

            conn.execute("DELETE FROM blocked_users")
            for b in payload.get("blocked_users", []):
                conn.execute(
                    """
                    INSERT INTO blocked_users (user_id, username, first_name, blocked_by, reason, blocked_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(b["user_id"]),
                        b.get("username"),
                        b.get("first_name"),
                        int(b.get("blocked_by") or 0),
                        b.get("reason") or "",
                        b.get("blocked_at") or _utc_now_iso(),
                    ),
                )

            conn.execute("DELETE FROM admin_permissions")
            conn.execute("DELETE FROM bot_admins")
            for adm in payload.get("bot_admins", []):
                conn.execute(
                    """
                    INSERT INTO bot_admins (user_id, username, first_name, added_by, added_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        int(adm["user_id"]),
                        adm.get("username"),
                        adm.get("first_name"),
                        int(adm.get("added_by") or 0),
                        adm.get("added_at") or _utc_now_iso(),
                    ),
                )
            for perm in payload.get("admin_permissions", []):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO admin_permissions
                        (user_id, can_view_users, can_approve_users, can_block_users, can_view_stats, can_manage_groups, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(perm["user_id"]),
                        int(perm.get("can_view_users", 1)),
                        int(perm.get("can_approve_users", 0)),
                        int(perm.get("can_block_users", 0)),
                        int(perm.get("can_view_stats", 1)),
                        int(perm.get("can_manage_groups", 0)),
                        perm.get("updated_at") or _utc_now_iso(),
                    ),
                )

            # 4. Restore groups & pending requests
            for g in payload.get("groups", []):
                conn.execute(
                    """
                    INSERT INTO groups (chat_id, title, chat_type, is_allowed, is_backup, added_by, added_at, last_active_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        title = COALESCE(excluded.title, groups.title),
                        chat_type = COALESCE(excluded.chat_type, groups.chat_type),
                        is_allowed = excluded.is_allowed,
                        is_backup = excluded.is_backup,
                        last_active_at = excluded.last_active_at
                    """,
                    (
                        int(g["chat_id"]),
                        g.get("title"),
                        g.get("chat_type"),
                        int(g.get("is_allowed", 0)),
                        int(g.get("is_backup", 0)),
                        g.get("added_by"),
                        g.get("added_at") or _utc_now_iso(),
                        g.get("last_active_at") or _utc_now_iso(),
                    ),
                )

            conn.execute("DELETE FROM pending_requests")
            for pr in payload.get("pending_requests", []):
                conn.execute(
                    """
                    INSERT INTO pending_requests
                        (user_id, username, first_name, chat_id, chat_type, chat_title, status, requested_at, updated_at, reviewed_by, reviewed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(pr["user_id"]),
                        pr.get("username"),
                        pr.get("first_name"),
                        pr.get("chat_id"),
                        pr.get("chat_type"),
                        pr.get("chat_title"),
                        pr.get("status") or "pending",
                        pr.get("requested_at") or _utc_now_iso(),
                        pr.get("updated_at") or _utc_now_iso(),
                        pr.get("reviewed_by"),
                        pr.get("reviewed_at"),
                    ),
                )

            # Record restored version cleanly
            conn.execute(
                """
                INSERT INTO bot_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (VERSION_SETTING_KEY, str(cloud_ver), _utc_now_iso()),
            )
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception:
            pass

        _KNOWN_CLOUD_VERSION = max(_KNOWN_CLOUD_VERSION, cloud_ver)
        logger.info(
            f"Restored persistent bot state from Telegram Cloud (v{cloud_ver}: "
            f"{len(payload.get('approved_users', []))} approved, "
            f"{len(payload.get('blocked_users', []))} blocked, "
            f"{len(payload.get('bot_admins', []))} admins)."
        )
        return True
    finally:
        conn.close()


def _tg_fetch_pinned_snapshot_with_status(
    chat_id: str, max_attempts: int = 3
) -> Tuple[bool, Optional[Tuple[int, Dict[str, Any]]]]:
    """
    Reads pinned state backup document from a Telegram chat with transient retries.
    Returns `(network_ok, (msg_id, payload) | None)` so callers can distinguish
    cleanly-empty chats from transient Telegram API/network failures.
    """
    if not BOT_TOKEN or not chat_id:
        return True, None
    for attempt in range(max_attempts):
        try:
            r = _http.get(
                f"https://api.telegram.org/bot{BOT_TOKEN}/getChat",
                params={"chat_id": chat_id},
                timeout=12,
            )
            if r.status_code == 200:
                data = r.json()
                if not data.get("ok"):
                    return True, None
                pinned = data.get("result", {}).get("pinned_message")
                if not isinstance(pinned, dict):
                    return True, None
                doc = pinned.get("document")
                caption = pinned.get("caption") or ""
                if not isinstance(doc, dict):
                    return True, None
                if doc.get("file_name") != SNAPSHOT_FILENAME and STATE_TAG not in caption:
                    return True, None
                msg_id = int(pinned["message_id"])
                file_id = doc.get("file_id")
                if not file_id:
                    return True, None

                rf = _http.get(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/getFile",
                    params={"file_id": file_id},
                    timeout=12,
                )
                if rf.status_code != 200 or not rf.json().get("ok"):
                    if attempt < max_attempts - 1 and rf.status_code >= 500:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    return False, None
                file_path = rf.json().get("result", {}).get("file_path")
                if not file_path:
                    return True, None

                dl = _http.get(
                    f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}",
                    timeout=20,
                )
                if dl.status_code != 200:
                    if attempt < max_attempts - 1 and dl.status_code >= 500:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    return False, None

                decoded = verify_and_decode_state_bytes(dl.content)
                if decoded is None:
                    return True, None
                return True, (msg_id, decoded)

            if r.status_code in (400, 401, 403, 404):
                return True, None
        except Exception as exc:
            logger.debug(f"Could not inspect pinned snapshot for target {chat_id} (attempt {attempt + 1}): {exc}")
        if attempt < max_attempts - 1:
            time.sleep(0.5 * (attempt + 1))
    return False, None


def _tg_fetch_pinned_snapshot(chat_id: str) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Reads pinned state backup document from a Telegram chat if present and HMAC-valid."""
    _, result = _tg_fetch_pinned_snapshot_with_status(chat_id, max_attempts=2)
    return result


def restore_cloud_state(db_path: str, force_enable: bool = False) -> bool:
    """
    Checks Telegram Cloud (Backup Group first, then Owner DM fallback) for the latest
    signed RBAC backup snapshot and restores it into local SQLite.
    Safe against overwriting newer local state or marking failed fetches as restored.
    """
    with _SYNC_LOCK:
        if not is_cloud_sync_enabled(force_enable=force_enable):
            return False

        best_payload: Optional[Dict[str, Any]] = None
        best_ver = -1
        best_label = "none"
        any_network_ok = False

        for cid, label in _get_candidate_chats():
            net_ok, found = _tg_fetch_pinned_snapshot_with_status(cid, max_attempts=3)
            if net_ok:
                any_network_ok = True
            if not found:
                continue
            msg_id, payload = found
            _PINNED_MSG_MAP[cid] = msg_id
            ver = int(payload.get("state_version") or 0)
            if ver > best_ver:
                best_ver = ver
                best_payload = payload
                best_label = label

        if any_network_ok:
            _RESTORED_PATHS.add(db_path)

        if best_payload is None:
            return False

        applied = restore_snapshot_into_db(db_path, best_payload)
        _LAST_SYNC_RESULT.update(
            {
                "status": "restored" if applied else "up_to_date",
                "target": best_label,
                "version": best_ver,
                "updated_at": _utc_now_iso(),
                "error": "",
            }
        )
        return applied


def push_cloud_state(db_path: str, force_enable: bool = False) -> Tuple[bool, str]:
    """
    Uploads the signed state snapshot to Telegram Cloud (updating the existing pinned
    document in-place via editMessageMedia whenever possible).
    """
    with _SYNC_LOCK:
        if not is_cloud_sync_enabled(force_enable=force_enable):
            return False, "Cloud state sync is disabled."

        # Never allow a fresh un-restored container to overwrite an existing cloud snapshot!
        if db_path not in _RESTORED_PATHS:
            restore_cloud_state(db_path, force_enable=force_enable)

        targets = _get_candidate_chats()
        if not targets:
            return False, "No cloud sync target (BACKUP_CHAT_ID or OWNER_ID) configured."

        target_cid, target_label = targets[0]
        snapshot = export_db_snapshot(db_path, bump_version=True)
        signed_bytes = sign_state_payload(snapshot)
        ver = snapshot["state_version"]
        app_cnt = len(snapshot["approved_users"])
        blk_cnt = len(snapshot["blocked_users"])
        adm_cnt = len(snapshot["bot_admins"])
        caption = (
            f"🔐 {STATE_TAG} v{ver}\n"
            f"Approved: {app_cnt} | Blocked: {blk_cnt} | Admins: {adm_cnt}\n"
            f"Updated: {snapshot['updated_at']}"
        )

        # Look up pinned msg id if we don't have one cached in memory yet
        if target_cid not in _PINNED_MSG_MAP:
            existing = _tg_fetch_pinned_snapshot(target_cid)
            if existing:
                _PINNED_MSG_MAP[target_cid] = existing[0]

        pinned_id = _PINNED_MSG_MAP.get(target_cid)
        if pinned_id:
            for attempt in range(2):
                try:
                    media_obj = json.dumps(
                        {
                            "type": "document",
                            "media": "attach://doc",
                            "caption": caption,
                        }
                    )
                    r = _http.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageMedia",
                        data={
                            "chat_id": target_cid,
                            "message_id": str(pinned_id),
                            "media": media_obj,
                        },
                        files={"doc": (SNAPSHOT_FILENAME, io.BytesIO(signed_bytes), "application/json")},
                        timeout=20,
                    )
                    resp_json = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                    if r.status_code == 200 and resp_json.get("ok"):
                        _LAST_SYNC_RESULT.update(
                            {"status": "synced", "target": target_label, "version": ver, "updated_at": _utc_now_iso(), "error": ""}
                        )
                        return True, f"Cloud state v{ver} updated ({app_cnt} approved)."
                    if r.status_code == 429:
                        retry_after = min(10, int(resp_json.get("parameters", {}).get("retry_after", 2)))
                        time.sleep(retry_after)
                        continue
                    desc = str(resp_json.get("description", r.text))
                    if "message is not modified" in desc.lower():
                        return True, f"Cloud state v{ver} already up to date."
                    # Pinned message missing or not editable -> fall through to send+pin fresh snapshot
                    logger.debug(f"editMessageMedia fallback for {target_label}: {desc}")
                    _PINNED_MSG_MAP.pop(target_cid, None)
                    break
                except Exception as exc:
                    logger.debug(f"editMessageMedia failed (attempt {attempt + 1}): {exc}")
                    if attempt == 0:
                        time.sleep(0.5)
                        continue
                    _PINNED_MSG_MAP.pop(target_cid, None)

        for attempt in range(2):
            try:
                r = _http.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
                    data={
                        "chat_id": target_cid,
                        "caption": caption,
                        "disable_notification": "true",
                    },
                    files={"document": (SNAPSHOT_FILENAME, io.BytesIO(signed_bytes), "application/json")},
                    timeout=20,
                )
                resp_json = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                if r.status_code == 429 and attempt == 0:
                    retry_after = min(10, int(resp_json.get("parameters", {}).get("retry_after", 2)))
                    time.sleep(retry_after)
                    continue
                if r.status_code != 200 or not resp_json.get("ok"):
                    err_desc = str(resp_json.get("description", r.text))
                    if r.status_code >= 500 and attempt == 0:
                        time.sleep(1.0)
                        continue
                    _LAST_SYNC_RESULT.update({"status": "error", "target": target_label, "error": err_desc[:120]})
                    return False, f"Cloud sync upload failed: {err_desc}"

                new_msg_id = int(resp_json["result"]["message_id"])
                _PINNED_MSG_MAP[target_cid] = new_msg_id

                # Pin silently so next startup can fetch it via getChat().pinned_message
                rp = _http.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/pinChatMessage",
                    data={
                        "chat_id": target_cid,
                        "message_id": str(new_msg_id),
                        "disable_notification": "true",
                    },
                    timeout=12,
                )
                if rp.status_code != 200 or not rp.json().get("ok"):
                    logger.warning(f"Uploaded cloud snapshot to {target_label}, but pin failed: {rp.text[:160]}")

                _LAST_SYNC_RESULT.update(
                    {"status": "synced", "target": target_label, "version": ver, "updated_at": _utc_now_iso(), "error": ""}
                )
                return True, f"Cloud state v{ver} pinned ({app_cnt} approved)."
            except Exception as exc:
                err_str = str(exc)
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                _LAST_SYNC_RESULT.update({"status": "error", "target": target_label, "error": err_str[:120]})
                logger.warning(f"Cloud state sync error: {exc}")
                return False, f"Cloud sync failed: {err_str}"
        return False, "Cloud sync failed."


def _sync_worker_loop() -> None:
    while True:
        _SYNC_EVENT.wait()
        # Brief coalesce so rapid successive RBAC edits batch cleanly without delaying persistence
        time.sleep(0.05)
        _SYNC_EVENT.clear()
        with _WORKER_LOCK:
            db_path = _PENDING_DB_PATH
        if db_path:
            for retry in range(3):
                try:
                    ok, msg = push_cloud_state(db_path)
                    if ok:
                        break
                    logger.warning(f"Background cloud sync attempt {retry + 1}/3 failed: {msg}")
                except Exception as exc:
                    logger.warning(f"Background cloud state sync error (attempt {retry + 1}/3): {exc}")
                if retry < 2:
                    time.sleep(1.5 * (retry + 1))
        _FLUSH_DONE_EVENT.set()


def schedule_state_sync(db_path: str) -> None:
    """Queues an asynchronous non-blocking cloud backup push (no-op in test mode)."""
    global _PENDING_DB_PATH, _WORKER_STARTED
    if not is_cloud_sync_enabled():
        return
    with _WORKER_LOCK:
        _PENDING_DB_PATH = db_path
        _FLUSH_DONE_EVENT.clear()
        if not _WORKER_STARTED:
            t = threading.Thread(target=_sync_worker_loop, daemon=True, name="CloudStateSyncWorker")
            t.start()
            _WORKER_STARTED = True
        _SYNC_EVENT.set()


def flush_state_sync(timeout: float = 4.0) -> None:
    """Waits briefly for any queued background cloud backup push to finish."""
    if not is_cloud_sync_enabled():
        return
    if _WORKER_STARTED and not _FLUSH_DONE_EVENT.is_set():
        _FLUSH_DONE_EVENT.wait(timeout=timeout)


atexit.register(flush_state_sync)


def get_sync_status_summary() -> Dict[str, Any]:
    """Returns status summary for Owner Settings view."""
    return {
        "enabled": is_cloud_sync_enabled(),
        "mode_label": get_primary_sync_target_label(),
        "last": dict(_LAST_SYNC_RESULT),
    }
