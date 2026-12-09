import os
import sqlite3
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    get_database_path,
    get_owner_id,
    get_owner_contact,
    get_backup_chat_id,
    get_env_approved_users,
    get_env_bot_admins,
    get_env_blocked_users,
)
from services.state_sync import restore_cloud_state, schedule_state_sync

logger = logging.getLogger("telegram_doc_bot.database")

_DB_LOCK = threading.RLock()
_ACTIVE_DB_PATH: Optional[str] = None
_INITIALIZED_PATHS: set = set()
_RESTORE_RETRY_PATHS: set = set()

VALID_ADMIN_PERMISSIONS = (
    "can_view_users",
    "can_approve_users",
    "can_block_users",
    "can_view_stats",
    "can_manage_groups",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _clean_opt_str(val: Any) -> Optional[str]:
    """Converts only real strings/primitives cleanly; ignores mock objects."""
    if val is None or isinstance(val, str):
        return val
    cls_name = type(val).__name__
    if "Mock" in cls_name:
        return None
    return str(val)


def _clean_opt_int(val: Any) -> Optional[int]:
    """Extracts integer ID safely without coercing Mock objects."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError:
            return None
    return None


def resolve_db_path() -> str:
    """Returns active SQLite database file path."""
    if _ACTIVE_DB_PATH:
        return _ACTIVE_DB_PATH
    return str(get_database_path())


def set_db_path_for_tests(db_path: Optional[str]) -> None:
    """Allows isolated database testing without affecting the production database file."""
    global _ACTIVE_DB_PATH
    with _DB_LOCK:
        _ACTIVE_DB_PATH = db_path
        _INITIALIZED_PATHS.clear()
        _RESTORE_RETRY_PATHS.clear()
        if db_path:
            init_db(db_path)


def _get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Opens a configured SQLite connection with foreign keys and safe timeout."""
    path = db_path or resolve_db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    """Initializes all required tables, indexes, default settings, and Owner record."""
    target_path = db_path or resolve_db_path()
    with _DB_LOCK:
        conn = _get_connection(target_path)
        try:
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS owner (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        user_id INTEGER UNIQUE NOT NULL,
                        username TEXT,
                        first_name TEXT,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        last_name TEXT,
                        preferred_language TEXT NOT NULL DEFAULT 'hi',
                        role TEXT NOT NULL DEFAULT 'unapproved',
                        total_translations INTEGER NOT NULL DEFAULT 0,
                        total_splits INTEGER NOT NULL DEFAULT 0,
                        first_seen_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS pending_requests (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        chat_id INTEGER,
                        chat_type TEXT,
                        chat_title TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        requested_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        reviewed_by INTEGER,
                        reviewed_at TEXT
                    );

                    CREATE TABLE IF NOT EXISTS approved_users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        approved_by INTEGER NOT NULL,
                        approved_at TEXT NOT NULL,
                        notes TEXT
                    );

                    CREATE TABLE IF NOT EXISTS blocked_users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        blocked_by INTEGER NOT NULL,
                        reason TEXT,
                        blocked_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS bot_admins (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        added_by INTEGER NOT NULL,
                        added_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS admin_permissions (
                        user_id INTEGER PRIMARY KEY,
                        can_view_users INTEGER NOT NULL DEFAULT 1,
                        can_approve_users INTEGER NOT NULL DEFAULT 0,
                        can_block_users INTEGER NOT NULL DEFAULT 0,
                        can_view_stats INTEGER NOT NULL DEFAULT 1,
                        can_manage_groups INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (user_id) REFERENCES bot_admins(user_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS groups (
                        chat_id INTEGER PRIMARY KEY,
                        title TEXT,
                        chat_type TEXT,
                        is_allowed INTEGER NOT NULL DEFAULT 0,
                        is_backup INTEGER NOT NULL DEFAULT 0,
                        added_by INTEGER,
                        added_at TEXT NOT NULL,
                        last_active_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS activity_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        username TEXT,
                        first_name TEXT,
                        chat_id INTEGER,
                        chat_type TEXT,
                        action TEXT NOT NULL,
                        details TEXT,
                        status TEXT NOT NULL DEFAULT 'allowed',
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS bot_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_activity_user_id ON activity_logs(user_id);
                    CREATE INDEX IF NOT EXISTS idx_activity_created_at ON activity_logs(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_requests(status);
                    CREATE INDEX IF NOT EXISTS idx_users_last_seen ON users(last_seen_at DESC);
                    """
                )

                now = _utc_now_iso()
                defaults = {
                    "default_language": DEFAULT_LANGUAGE if DEFAULT_LANGUAGE in SUPPORTED_LANGUAGES else "hi",
                    "maintenance_mode": "0",
                    "notify_owner_on_request": "1",
                    "notify_owner_on_usage": "0",
                    "allow_groups": "0",
                    "owner_contact": get_owner_contact(),
                }
                for k, v in defaults.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO bot_settings (key, value, updated_at) VALUES (?, ?, ?)",
                        (k, v, now),
                    )

            _INITIALIZED_PATHS.add(target_path)
        except Exception as exc:
            logger.error(f"Database initialization failed: {exc}", exc_info=True)
            raise
        finally:
            conn.close()

        # Close DDL connection before running cloud restore & env sync to avoid open-conn WAL contention
        if _ACTIVE_DB_PATH is None:
            try:
                from services.state_sync import _RESTORED_PATHS
                restore_cloud_state(target_path)
                if target_path in _RESTORED_PATHS:
                    _RESTORE_RETRY_PATHS.discard(target_path)
                else:
                    _RESTORE_RETRY_PATHS.add(target_path)
            except Exception as sync_err:
                _RESTORE_RETRY_PATHS.add(target_path)
                logger.warning(f"Non-critical cloud state restore skipped: {sync_err}")
        sync_owner_from_env(target_path)


def _checkpoint_wal(conn: sqlite3.Connection) -> None:
    """Flushes committed WAL pages cleanly into the main SQLite file."""
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    except Exception:
        pass


def _ensure_init() -> str:
    path = resolve_db_path()
    if path not in _INITIALIZED_PATHS:
        init_db(path)
    elif _ACTIVE_DB_PATH is None and path in _RESTORE_RETRY_PATHS:
        with _DB_LOCK:
            if path in _RESTORE_RETRY_PATHS:
                try:
                    from services.state_sync import _RESTORED_PATHS
                    restore_cloud_state(path)
                    if path in _RESTORED_PATHS:
                        _RESTORE_RETRY_PATHS.discard(path)
                        sync_owner_from_env(path)
                except Exception as sync_err:
                    logger.debug(f"Deferred cloud state restore retry skipped: {sync_err}")
    return path


def sync_owner_from_env(db_path: Optional[str] = None) -> Optional[int]:
    """
    Synchronizes the immutable Super Owner row from OWNER_ID env variable,
    plus any permanent allowlist/admin/blocklist entries configured in environment variables
    (APPROVED_USERS, BOT_ADMINS, BLOCKED_USERS).
    Ensures Owner can never be blocked, revoked, or demoted.
    """
    owner_id = get_owner_id()
    env_blocked = get_env_blocked_users()
    env_admins = get_env_bot_admins()
    env_approved = get_env_approved_users()

    if owner_id is None and not (env_blocked or env_admins or env_approved):
        return None
    target_path = db_path or _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(target_path)
        try:
            with conn:
                if owner_id is not None:
                    conn.execute(
                        """
                        INSERT INTO owner (id, user_id, updated_at)
                        VALUES (1, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            user_id = excluded.user_id,
                            updated_at = excluded.updated_at
                        """,
                        (owner_id, now),
                    )
                    # Ensure Owner cannot remain blocked
                    conn.execute("DELETE FROM blocked_users WHERE user_id = ?", (owner_id,))
                    # Ensure Owner exists in users table with 'owner' role
                    conn.execute(
                        """
                        INSERT INTO users (user_id, role, first_seen_at, last_seen_at)
                        VALUES (?, 'owner', ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            role = 'owner',
                            last_seen_at = excluded.last_seen_at
                        """,
                        (owner_id, now, now),
                    )

                actor_seed = owner_id if owner_id is not None else 0
                blocked_set = set()
                for b_uid in env_blocked:
                    if owner_id is not None and b_uid == owner_id:
                        continue
                    blocked_set.add(b_uid)
                    conn.execute("DELETE FROM approved_users WHERE user_id = ?", (b_uid,))
                    conn.execute("DELETE FROM bot_admins WHERE user_id = ?", (b_uid,))
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO blocked_users (user_id, blocked_by, reason, blocked_at)
                        VALUES (?, ?, 'Configured via BLOCKED_USERS env', ?)
                        """,
                        (b_uid, actor_seed, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO users (user_id, role, first_seen_at, last_seen_at)
                        VALUES (?, 'blocked', ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET role = 'blocked', last_seen_at = excluded.last_seen_at
                        """,
                        (b_uid, now, now),
                    )

                for a_uid in env_admins:
                    if (owner_id is not None and a_uid == owner_id) or a_uid in blocked_set:
                        continue
                    if conn.execute("SELECT 1 FROM blocked_users WHERE user_id = ?", (a_uid,)).fetchone():
                        continue
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO bot_admins (user_id, added_by, added_at)
                        VALUES (?, ?, ?)
                        """,
                        (a_uid, actor_seed, now),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO admin_permissions
                            (user_id, can_view_users, can_approve_users, can_block_users, can_view_stats, can_manage_groups, updated_at)
                        VALUES (?, 1, 0, 0, 1, 0, ?)
                        """,
                        (a_uid, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO users (user_id, role, first_seen_at, last_seen_at)
                        VALUES (?, 'admin', ?, ?)
                        ON CONFLICT(user_id) DO NOTHING
                        """,
                        (a_uid, now, now),
                    )

                for ap_uid in env_approved:
                    if (owner_id is not None and ap_uid == owner_id) or ap_uid in blocked_set:
                        continue
                    if conn.execute("SELECT 1 FROM blocked_users WHERE user_id = ?", (ap_uid,)).fetchone():
                        continue
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO approved_users (user_id, approved_by, approved_at, notes)
                        VALUES (?, ?, ?, 'Configured via APPROVED_USERS env')
                        """,
                        (ap_uid, actor_seed, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO users (user_id, role, first_seen_at, last_seen_at)
                        VALUES (?, 'approved', ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            role = CASE WHEN users.role IN ('owner', 'admin') THEN users.role ELSE 'approved' END
                        """,
                        (ap_uid, now, now),
                    )
            _checkpoint_wal(conn)
            return owner_id
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Role & Authorization Predicates
# ---------------------------------------------------------------------------

def is_owner(user_id: Optional[int]) -> bool:
    """Strictly verifies whether user_id matches the OWNER_ID environment variable."""
    if user_id is None:
        return False
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    owner_id = get_owner_id()
    return owner_id is not None and uid == owner_id


def is_blocked(user_id: Optional[int]) -> bool:
    """Returns True if user is blocked (Owner can NEVER be blocked)."""
    if user_id is None or is_owner(user_id):
        return False
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            row = conn.execute(
                "SELECT 1 FROM blocked_users WHERE user_id = ?", (int(user_id),)
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def is_approved_user(user_id: Optional[int]) -> bool:
    """
    Returns True if user has translation/splitting access:
    - Owner always has access.
    - Blocked users never have access.
    - Explicitly approved users in `approved_users` have access.
    - Bot admins and Telegram group admins DO NOT automatically gain translation access unless approved.
    """
    if user_id is None:
        return False
    if is_owner(user_id):
        return True
    if is_blocked(user_id):
        return False
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            row = conn.execute(
                "SELECT 1 FROM approved_users WHERE user_id = ?", (int(user_id),)
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def is_bot_admin(user_id: Optional[int]) -> bool:
    """
    Returns True if user is the Owner or explicitly added to `bot_admins` by the Owner
    (and not blocked). NEVER trusts Telegram group admin status.
    """
    if user_id is None:
        return False
    if is_owner(user_id):
        return True
    if is_blocked(user_id):
        return False
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            row = conn.execute(
                "SELECT 1 FROM bot_admins WHERE user_id = ?", (int(user_id),)
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def get_admin_permissions(user_id: Optional[int]) -> Dict[str, bool]:
    """Returns effective admin portal permissions dictionary."""
    empty_perms = {p: False for p in VALID_ADMIN_PERMISSIONS}
    empty_perms["is_owner"] = False
    empty_perms["is_admin"] = False

    if user_id is None:
        return empty_perms

    if is_owner(user_id):
        full = {p: True for p in VALID_ADMIN_PERMISSIONS}
        full["is_owner"] = True
        full["is_admin"] = True
        return full

    if is_blocked(user_id):
        return empty_perms

    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            adm = conn.execute(
                "SELECT 1 FROM bot_admins WHERE user_id = ?", (int(user_id),)
            ).fetchone()
            if not adm:
                return empty_perms
            row = conn.execute(
                """
                SELECT can_view_users, can_approve_users, can_block_users, can_view_stats, can_manage_groups
                FROM admin_permissions WHERE user_id = ?
                """,
                (int(user_id),),
            ).fetchone()
            perms = {
                "is_owner": False,
                "is_admin": True,
                "can_view_users": bool(row["can_view_users"]) if row else True,
                "can_approve_users": bool(row["can_approve_users"]) if row else False,
                "can_block_users": bool(row["can_block_users"]) if row else False,
                "can_view_stats": bool(row["can_view_stats"]) if row else True,
                "can_manage_groups": bool(row["can_manage_groups"]) if row else False,
            }
            return perms
        finally:
            conn.close()


def has_permission(user_id: Optional[int], permission_name: str) -> bool:
    """Checks if user is Owner or has a specific admin permission."""
    if is_owner(user_id):
        return True
    if permission_name not in VALID_ADMIN_PERMISSIONS:
        return False
    perms = get_admin_permissions(user_id)
    return bool(perms.get("is_admin") and perms.get(permission_name))


# ---------------------------------------------------------------------------
# User Profiles, Activity & Preferences
# ---------------------------------------------------------------------------

def upsert_user(
    user_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    last_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Creates or updates user profile cleanly while preserving authority roles."""
    path = _ensure_init()
    uid = int(user_id)
    username = _clean_opt_str(username)
    first_name = _clean_opt_str(first_name)
    last_name = _clean_opt_str(last_name)
    now = _utc_now_iso()
    default_lang = get_setting("default_language", DEFAULT_LANGUAGE)
    owner_flag = is_owner(uid)

    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                if owner_flag:
                    conn.execute(
                        """
                        INSERT INTO owner (id, user_id, username, first_name, updated_at)
                        VALUES (1, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            user_id = excluded.user_id,
                            username = COALESCE(excluded.username, owner.username),
                            first_name = COALESCE(excluded.first_name, owner.first_name),
                            updated_at = excluded.updated_at
                        """,
                        (uid, username, first_name, now),
                    )
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, last_name, preferred_language, role, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        first_name = COALESCE(excluded.first_name, users.first_name),
                        last_name = COALESCE(excluded.last_name, users.last_name),
                        role = CASE WHEN ? THEN 'owner' ELSE users.role END,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (
                        uid,
                        username,
                        first_name,
                        last_name,
                        default_lang,
                        "owner" if owner_flag else "unapproved",
                        now,
                        now,
                        1 if owner_flag else 0,
                    ),
                )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
            return dict(row) if row else {"user_id": uid, "preferred_language": default_lang}
        finally:
            conn.close()


def get_user_record(user_id: int) -> Optional[Dict[str, Any]]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def get_user_preferred_language(user_id: int) -> str:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            row = conn.execute(
                "SELECT preferred_language FROM users WHERE user_id = ?", (int(user_id),)
            ).fetchone()
            if row and row["preferred_language"] in SUPPORTED_LANGUAGES:
                return row["preferred_language"]
            return get_setting("default_language", DEFAULT_LANGUAGE)
        finally:
            conn.close()


def set_user_preferred_language(user_id: int, lang_code: str) -> None:
    if lang_code not in SUPPORTED_LANGUAGES:
        return
    path = _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO users (user_id, preferred_language, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        preferred_language = excluded.preferred_language,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (int(user_id), lang_code, now, now),
                )
            _checkpoint_wal(conn)
            schedule_state_sync(path)
        finally:
            conn.close()


def increment_user_stat(user_id: int, stat_type: str) -> None:
    """Increments total_translations or total_splits persistently."""
    if stat_type not in ("translation", "split"):
        return
    path = _ensure_init()
    now = _utc_now_iso()
    col = "total_translations" if stat_type == "translation" else "total_splits"
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                conn.execute(
                    f"""
                    INSERT INTO users (user_id, {col}, first_seen_at, last_seen_at)
                    VALUES (?, 1, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        {col} = users.{col} + 1,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (int(user_id), now, now),
                )
        finally:
            conn.close()


def log_activity(
    user_id: int,
    action: str,
    details: str = "",
    status: str = "allowed",
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    chat_id: Optional[int] = None,
    chat_type: Optional[str] = None,
) -> None:
    """Records a user or admin action cleanly into `activity_logs`."""
    path = _ensure_init()
    now = _utc_now_iso()
    clean_uname = _clean_opt_str(username)
    clean_fname = _clean_opt_str(first_name)
    clean_cid = _clean_opt_int(chat_id)
    clean_ctype = _clean_opt_str(chat_type)
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO activity_logs
                        (user_id, username, first_name, chat_id, chat_type, action, details, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(user_id),
                        clean_uname,
                        clean_fname,
                        clean_cid,
                        clean_ctype,
                        str(action)[:64],
                        str(details)[:400],
                        str(status)[:32],
                        now,
                    ),
                )
        except Exception as exc:
            logger.warning(f"Failed to write activity log: {exc}")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Approval, Rejection, Revoke & Block Workflows
# ---------------------------------------------------------------------------

def create_or_get_pending_request(
    user_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    chat_id: Optional[int] = None,
    chat_type: Optional[str] = None,
    chat_title: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """
    Atomically creates or updates a pending approval request for an unapproved user.
    Returns (request_dict, should_notify_owner) while preventing duplicate pending records
    and blocking repeated Owner spam notifications.
    """
    uid = int(user_id)
    if is_owner(uid) or is_blocked(uid):
        return None, False

    username = _clean_opt_str(username)
    first_name = _clean_opt_str(first_name)
    chat_id = _clean_opt_int(chat_id)
    chat_type = _clean_opt_str(chat_type)
    chat_title = _clean_opt_str(chat_title)
    path = _ensure_init()
    now = _utc_now_iso()

    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                existing = conn.execute(
                    "SELECT * FROM pending_requests WHERE user_id = ?", (uid,)
                ).fetchone()

                should_notify = False
                if existing is None:
                    should_notify = True
                    conn.execute(
                        """
                        INSERT INTO pending_requests
                            (user_id, username, first_name, chat_id, chat_type, chat_title, status, requested_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (uid, username, first_name, chat_id, chat_type, chat_title, now, now),
                    )
                else:
                    prev_status = existing["status"]
                    if prev_status != "pending":
                        # User re-requested after being revoked/rejected; reset to pending & notify once
                        should_notify = True
                        conn.execute(
                            """
                            UPDATE pending_requests
                            SET username = COALESCE(?, username),
                                first_name = COALESCE(?, first_name),
                                chat_id = ?, chat_type = ?, chat_title = ?,
                                status = 'pending', requested_at = ?, updated_at = ?,
                                reviewed_by = NULL, reviewed_at = NULL
                            WHERE user_id = ?
                            """,
                            (username, first_name, chat_id, chat_type, chat_title, now, now, uid),
                        )
                    else:
                        # Already pending -> update metadata silently, do not spam duplicate alerts
                        should_notify = False
                        conn.execute(
                            """
                            UPDATE pending_requests
                            SET username = COALESCE(?, username),
                                first_name = COALESCE(?, first_name),
                                chat_id = ?, chat_type = ?, chat_title = ?, updated_at = ?
                            WHERE user_id = ?
                            """,
                            (username, first_name, chat_id, chat_type, chat_title, now, uid),
                        )

                conn.execute(
                    """
                    UPDATE users
                    SET role = CASE WHEN role IN ('owner', 'admin', 'approved') THEN role ELSE 'pending' END,
                        last_seen_at = ?
                    WHERE user_id = ?
                    """,
                    (now, uid),
                )

            row = conn.execute("SELECT * FROM pending_requests WHERE user_id = ?", (uid,)).fetchone()
            if should_notify:
                _checkpoint_wal(conn)
                schedule_state_sync(path)
            return (dict(row) if row else None), should_notify
        finally:
            conn.close()


def approve_user(
    target_user_id: int,
    actor_user_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    notes: str = "",
) -> Tuple[bool, str]:
    """Approves a user for translation & splitting access."""
    if not (is_owner(actor_user_id) or has_permission(actor_user_id, "can_approve_users")):
        raise PermissionError("Permission denied: You are not authorized to approve users.")

    uid = int(target_user_id)
    if is_owner(uid):
        return True, "Super Owner already has permanent full access."

    if is_blocked(uid):
        if not is_owner(actor_user_id):
            return False, f"User `{uid}` is blocked. Only an authorized unblock can restore access first."

    path = _ensure_init()
    now = _utc_now_iso()

    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                u_row = conn.execute("SELECT username, first_name, role FROM users WHERE user_id = ?", (uid,)).fetchone()
                p_row = conn.execute("SELECT username, first_name FROM pending_requests WHERE user_id = ?", (uid,)).fetchone()
                eff_username = username or (u_row["username"] if u_row else None) or (p_row["username"] if p_row else None)
                eff_first_name = first_name or (u_row["first_name"] if u_row else None) or (p_row["first_name"] if p_row else None)

                # If Owner explicitly approves a blocked user, lift the block cleanly
                conn.execute("DELETE FROM blocked_users WHERE user_id = ?", (uid,))

                conn.execute(
                    """
                    INSERT INTO approved_users (user_id, username, first_name, approved_by, approved_at, notes)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, approved_users.username),
                        first_name = COALESCE(excluded.first_name, approved_users.first_name),
                        approved_by = excluded.approved_by,
                        approved_at = excluded.approved_at,
                        notes = excluded.notes
                    """,
                    (uid, eff_username, eff_first_name, int(actor_user_id), now, notes),
                )
                conn.execute(
                    """
                    UPDATE pending_requests
                    SET status = 'approved', reviewed_by = ?, reviewed_at = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (int(actor_user_id), now, now, uid),
                )
                new_role = u_row["role"] if (u_row and u_row["role"] == "admin") else "approved"
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, role, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        first_name = COALESCE(excluded.first_name, users.first_name),
                        role = ?,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (uid, eff_username, eff_first_name, new_role, now, now, new_role),
                )
            log_activity(
                actor_user_id,
                "admin_approve_user",
                details=f"Approved user {uid}",
                status="allowed",
            )
            _checkpoint_wal(conn)
            schedule_state_sync(path)
            return True, f"User `{uid}` has been approved."
        finally:
            conn.close()


def reject_user(target_user_id: int, actor_user_id: int) -> Tuple[bool, str]:
    """Rejects a pending request and ensures user is not in approved_users."""
    if not (is_owner(actor_user_id) or has_permission(actor_user_id, "can_approve_users")):
        raise PermissionError("Permission denied: You are not authorized to reject users.")

    uid = int(target_user_id)
    if is_owner(uid):
        raise PermissionError("Cannot reject or modify the Permanent Super Owner.")

    if is_bot_admin(uid) and not is_owner(actor_user_id):
        raise PermissionError("Only the Owner can modify another administrator.")

    path = _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                conn.execute("DELETE FROM approved_users WHERE user_id = ?", (uid,))
                conn.execute(
                    """
                    UPDATE pending_requests
                    SET status = 'rejected', reviewed_by = ?, reviewed_at = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (int(actor_user_id), now, now, uid),
                )
                conn.execute(
                    """
                    INSERT INTO users (user_id, role, first_seen_at, last_seen_at)
                    VALUES (?, 'rejected', ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        role = CASE WHEN role = 'admin' THEN 'admin' ELSE 'rejected' END,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (uid, now, now),
                )
            log_activity(actor_user_id, "admin_reject_user", details=f"Rejected user {uid}", status="allowed")
            _checkpoint_wal(conn)
            schedule_state_sync(path)
            return True, f"User `{uid}` request has been rejected."
        finally:
            conn.close()


def revoke_user(target_user_id: int, actor_user_id: int) -> Tuple[bool, str]:
    """Immediately revokes translation access for an approved user."""
    if not (is_owner(actor_user_id) or has_permission(actor_user_id, "can_approve_users")):
        raise PermissionError("Permission denied: You are not authorized to revoke user access.")

    uid = int(target_user_id)
    if is_owner(uid):
        raise PermissionError("Cannot revoke access from the Permanent Super Owner.")

    if is_bot_admin(uid) and not is_owner(actor_user_id):
        raise PermissionError("Only the Owner can modify a bot administrator.")

    path = _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                deleted = conn.execute("DELETE FROM approved_users WHERE user_id = ?", (uid,)).rowcount
                conn.execute(
                    """
                    UPDATE pending_requests
                    SET status = 'rejected', reviewed_by = ?, reviewed_at = ?, updated_at = ?
                    WHERE user_id = ? AND status = 'approved'
                    """,
                    (int(actor_user_id), now, now, uid),
                )
                conn.execute(
                    """
                    UPDATE users
                    SET role = CASE WHEN role = 'admin' THEN 'admin' ELSE 'revoked' END,
                        last_seen_at = ?
                    WHERE user_id = ?
                    """,
                    (now, uid),
                )
            log_activity(actor_user_id, "admin_revoke_user", details=f"Revoked user {uid}", status="allowed")
            _checkpoint_wal(conn)
            schedule_state_sync(path)
            if deleted:
                return True, f"Access revoked for user `{uid}`."
            return True, f"User `{uid}` access cleared (was not actively approved)."
        finally:
            conn.close()


def block_user(
    target_user_id: int,
    actor_user_id: int,
    reason: str = "",
    username: Optional[str] = None,
    first_name: Optional[str] = None,
) -> Tuple[bool, str]:
    """Permanently blocks a user from any bot interaction and revokes all access/admin rights."""
    if not (is_owner(actor_user_id) or has_permission(actor_user_id, "can_block_users")):
        raise PermissionError("Permission denied: You are not authorized to block users.")

    uid = int(target_user_id)
    if is_owner(uid):
        raise PermissionError("Cannot block the Permanent Super Owner.")

    if is_bot_admin(uid) and not is_owner(actor_user_id):
        raise PermissionError("Only the Owner can block another bot administrator.")

    path = _ensure_init()
    now = _utc_now_iso()
    clean_reason = (reason or "").strip()[:200]

    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                u_row = conn.execute("SELECT username, first_name FROM users WHERE user_id = ?", (uid,)).fetchone()
                eff_username = username or (u_row["username"] if u_row else None)
                eff_first_name = first_name or (u_row["first_name"] if u_row else None)

                conn.execute("DELETE FROM approved_users WHERE user_id = ?", (uid,))
                conn.execute("DELETE FROM bot_admins WHERE user_id = ?", (uid,))
                conn.execute(
                    """
                    UPDATE pending_requests
                    SET status = 'rejected', reviewed_by = ?, reviewed_at = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (int(actor_user_id), now, now, uid),
                )
                conn.execute(
                    """
                    INSERT INTO blocked_users (user_id, username, first_name, blocked_by, reason, blocked_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, blocked_users.username),
                        first_name = COALESCE(excluded.first_name, blocked_users.first_name),
                        blocked_by = excluded.blocked_by,
                        reason = excluded.reason,
                        blocked_at = excluded.blocked_at
                    """,
                    (uid, eff_username, eff_first_name, int(actor_user_id), clean_reason, now),
                )
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, role, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, 'blocked', ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        first_name = COALESCE(excluded.first_name, users.first_name),
                        role = 'blocked',
                        last_seen_at = excluded.last_seen_at
                    """,
                    (uid, eff_username, eff_first_name, now, now),
                )
            log_activity(actor_user_id, "admin_block_user", details=f"Blocked {uid}: {clean_reason}", status="allowed")
            _checkpoint_wal(conn)
            schedule_state_sync(path)
            return True, f"User `{uid}` has been blocked."
        finally:
            conn.close()


def unblock_user(target_user_id: int, actor_user_id: int) -> Tuple[bool, str]:
    """Unblocks a user (returns them to unapproved status unless re-approved)."""
    if not (is_owner(actor_user_id) or has_permission(actor_user_id, "can_block_users")):
        raise PermissionError("Permission denied: You are not authorized to unblock users.")

    uid = int(target_user_id)
    if is_owner(uid):
        return True, "Super Owner is never blocked."

    path = _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                removed = conn.execute("DELETE FROM blocked_users WHERE user_id = ?", (uid,)).rowcount
                conn.execute(
                    """
                    UPDATE users
                    SET role = CASE WHEN role = 'blocked' THEN 'unapproved' ELSE role END,
                        last_seen_at = ?
                    WHERE user_id = ?
                    """,
                    (now, uid),
                )
            log_activity(actor_user_id, "admin_unblock_user", details=f"Unblocked {uid}", status="allowed")
            if removed:
                _checkpoint_wal(conn)
                schedule_state_sync(path)
                return True, f"User `{uid}` has been unblocked (status: unapproved)."
            return False, f"User `{uid}` was not in the block list."
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Dynamic Admin Management (Strictly Owner-Only)
# ---------------------------------------------------------------------------

def add_bot_admin(
    target_user_id: int,
    actor_user_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
) -> Tuple[bool, str]:
    """Promotes a user to Bot Administrator with safe default read permissions (Owner-only)."""
    if not is_owner(actor_user_id):
        raise PermissionError("Permission denied: Only the Permanent Super Owner can add administrators.")

    uid = int(target_user_id)
    if is_owner(uid):
        return False, "Owner already holds permanent Super Owner privileges."

    if is_blocked(uid):
        return False, f"User `{uid}` is currently blocked. Unblock them before making them admin."

    path = _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                u_row = conn.execute("SELECT username, first_name FROM users WHERE user_id = ?", (uid,)).fetchone()
                eff_username = username or (u_row["username"] if u_row else None)
                eff_first_name = first_name or (u_row["first_name"] if u_row else None)

                conn.execute(
                    """
                    INSERT INTO bot_admins (user_id, username, first_name, added_by, added_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = COALESCE(excluded.username, bot_admins.username),
                        first_name = COALESCE(excluded.first_name, bot_admins.first_name),
                        added_by = excluded.added_by,
                        added_at = excluded.added_at
                    """,
                    (uid, eff_username, eff_first_name, int(actor_user_id), now),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO admin_permissions
                        (user_id, can_view_users, can_approve_users, can_block_users, can_view_stats, can_manage_groups, updated_at)
                    VALUES (?, 1, 0, 0, 1, 0, ?)
                    """,
                    (uid, now),
                )
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, role, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, 'admin', ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        role = 'admin',
                        last_seen_at = excluded.last_seen_at
                    """,
                    (uid, eff_username, eff_first_name, now, now),
                )
            log_activity(actor_user_id, "owner_add_admin", details=f"Added admin {uid}", status="allowed")
            _checkpoint_wal(conn)
            schedule_state_sync(path)
            return True, f"User `{uid}` added as Bot Administrator."
        finally:
            conn.close()


def remove_bot_admin(target_user_id: int, actor_user_id: int) -> Tuple[bool, str]:
    """Removes a Bot Administrator (Owner-only; never removes Owner)."""
    if not is_owner(actor_user_id):
        raise PermissionError("Permission denied: Only the Permanent Super Owner can remove administrators.")

    uid = int(target_user_id)
    if is_owner(uid):
        raise PermissionError("Cannot remove or demote the Permanent Super Owner.")

    path = _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                removed = conn.execute("DELETE FROM bot_admins WHERE user_id = ?", (uid,)).rowcount
                conn.execute("DELETE FROM admin_permissions WHERE user_id = ?", (uid,))
                is_still_approved = conn.execute(
                    "SELECT 1 FROM approved_users WHERE user_id = ?", (uid,)
                ).fetchone() is not None
                conn.execute(
                    "UPDATE users SET role = ?, last_seen_at = ? WHERE user_id = ?",
                    ("approved" if is_still_approved else "unapproved", now, uid),
                )
            log_activity(actor_user_id, "owner_remove_admin", details=f"Removed admin {uid}", status="allowed")
            if removed:
                _checkpoint_wal(conn)
                schedule_state_sync(path)
                return True, f"Administrator `{uid}` removed."
            return False, f"User `{uid}` was not in the administrators list."
        finally:
            conn.close()


def toggle_admin_permission(target_user_id: int, perm_name: str, actor_user_id: int) -> Tuple[bool, bool]:
    """Toggles a specific permission flag for a Bot Administrator (Owner-only). Returns (ok, new_val)."""
    if not is_owner(actor_user_id):
        raise PermissionError("Permission denied: Only the Owner can modify admin permissions.")
    if perm_name not in VALID_ADMIN_PERMISSIONS:
        raise ValueError(f"Unknown permission key: {perm_name}")

    uid = int(target_user_id)
    path = _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                row = conn.execute(
                    f"SELECT {perm_name} FROM admin_permissions WHERE user_id = ?", (uid,)
                ).fetchone()
                if not row:
                    return False, False
                new_val = 0 if int(row[perm_name]) else 1
                conn.execute(
                    f"UPDATE admin_permissions SET {perm_name} = ?, updated_at = ? WHERE user_id = ?",
                    (new_val, now, uid),
                )
            log_activity(
                actor_user_id,
                "owner_toggle_perm",
                details=f"Admin {uid} {perm_name}={new_val}",
                status="allowed",
            )
            _checkpoint_wal(conn)
            schedule_state_sync(path)
            return True, bool(new_val)
        finally:
            conn.close()


def list_admins() -> List[Dict[str, Any]]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            rows = conn.execute(
                """
                SELECT a.user_id, a.username, a.first_name, a.added_by, a.added_at,
                       COALESCE(p.can_view_users, 1) AS can_view_users,
                       COALESCE(p.can_approve_users, 0) AS can_approve_users,
                       COALESCE(p.can_block_users, 0) AS can_block_users,
                       COALESCE(p.can_view_stats, 1) AS can_view_stats,
                       COALESCE(p.can_manage_groups, 0) AS can_manage_groups,
                       EXISTS(SELECT 1 FROM approved_users ap WHERE ap.user_id = a.user_id) AS also_approved
                FROM bot_admins a
                LEFT JOIN admin_permissions p ON p.user_id = a.user_id
                ORDER BY a.added_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Queries for Owner/Admin Dashboard
# ---------------------------------------------------------------------------

def list_pending_requests(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM pending_requests
                WHERE status = 'pending'
                ORDER BY requested_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def list_approved_users(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            rows = conn.execute(
                """
                SELECT a.user_id,
                       COALESCE(u.username, a.username) AS username,
                       COALESCE(u.first_name, a.first_name) AS first_name,
                       a.approved_by, a.approved_at,
                       COALESCE(u.total_translations, 0) AS total_translations,
                       COALESCE(u.total_splits, 0) AS total_splits,
                       u.last_seen_at
                FROM approved_users a
                LEFT JOIN users u ON u.user_id = a.user_id
                ORDER BY COALESCE(u.last_seen_at, a.approved_at) DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def list_blocked_users(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            rows = conn.execute(
                """
                SELECT b.user_id,
                       COALESCE(u.username, b.username) AS username,
                       COALESCE(u.first_name, b.first_name) AS first_name,
                       b.blocked_by, b.reason, b.blocked_at
                FROM blocked_users b
                LEFT JOIN users u ON u.user_id = b.user_id
                ORDER BY b.blocked_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def list_recent_activity(limit: int = 15, offset: int = 0) -> List[Dict[str, Any]]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM activity_logs
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def list_recent_users(limit: int = 20, offset: int = 0) -> List[Dict[str, Any]]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            rows = conn.execute(
                """
                SELECT u.*,
                       EXISTS(SELECT 1 FROM blocked_users b WHERE b.user_id = u.user_id) AS is_blocked,
                       EXISTS(SELECT 1 FROM approved_users a WHERE a.user_id = u.user_id) AS is_approved,
                       EXISTS(SELECT 1 FROM bot_admins ba WHERE ba.user_id = u.user_id) AS is_admin
                FROM users u
                ORDER BY u.last_seen_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Group Records & Settings
# ---------------------------------------------------------------------------

def upsert_group(
    chat_id: int,
    title: Optional[str] = None,
    chat_type: Optional[str] = None,
    is_backup: Optional[bool] = None,
    added_by: Optional[int] = None,
) -> Dict[str, Any]:
    path = _ensure_init()
    cid = int(chat_id)
    title = _clean_opt_str(title)
    chat_type = _clean_opt_str(chat_type)
    added_by = _clean_opt_int(added_by)
    now = _utc_now_iso()
    backup_id_str = get_backup_chat_id()
    auto_backup = 1 if (is_backup is True or (backup_id_str and str(cid) == str(backup_id_str))) else 0

    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO groups (chat_id, title, chat_type, is_allowed, is_backup, added_by, added_at, last_active_at)
                    VALUES (?, ?, ?, 0, ?, ?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        title = COALESCE(excluded.title, groups.title),
                        chat_type = COALESCE(excluded.chat_type, groups.chat_type),
                        is_backup = CASE WHEN ? = 1 THEN 1 ELSE groups.is_backup END,
                        last_active_at = excluded.last_active_at
                    """,
                    (cid, title, chat_type, auto_backup, added_by, now, now, auto_backup),
                )
            row = conn.execute("SELECT * FROM groups WHERE chat_id = ?", (cid,)).fetchone()
            return dict(row) if row else {"chat_id": cid}
        finally:
            conn.close()


def is_group_allowed(chat_id: int) -> bool:
    """Checks if a group is explicitly allowed by the Owner (and never allowed if it is the secret backup group)."""
    backup_id_str = get_backup_chat_id()
    if backup_id_str and str(chat_id) == str(backup_id_str):
        return False
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            row = conn.execute(
                "SELECT is_allowed, is_backup FROM groups WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
            if not row or row["is_backup"]:
                return False
            return bool(row["is_allowed"])
        finally:
            conn.close()


def toggle_group_allowed(chat_id: int, actor_user_id: int) -> Tuple[bool, bool]:
    if not (is_owner(actor_user_id) or has_permission(actor_user_id, "can_manage_groups")):
        raise PermissionError("Permission denied: You are not authorized to manage groups.")
    cid = int(chat_id)
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                row = conn.execute("SELECT is_allowed, is_backup FROM groups WHERE chat_id = ?", (cid,)).fetchone()
                if not row:
                    return False, False
                if row["is_backup"]:
                    # Secret backup group cannot be turned into a public translation group
                    return False, False
                new_val = 0 if int(row["is_allowed"]) else 1
                conn.execute("UPDATE groups SET is_allowed = ? WHERE chat_id = ?", (new_val, cid))
            log_activity(actor_user_id, "admin_toggle_group", details=f"Group {cid} allowed={new_val}", status="allowed")
            _checkpoint_wal(conn)
            schedule_state_sync(path)
            return True, bool(new_val)
        finally:
            conn.close()


def list_groups(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM groups
                ORDER BY last_active_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def get_setting(key: str, default: str = "") -> str:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default
        finally:
            conn.close()


def set_setting(key: str, value: str, actor_user_id: int) -> None:
    if not is_owner(actor_user_id):
        raise PermissionError("Permission denied: Only the Owner can modify bot settings.")
    path = _ensure_init()
    now = _utc_now_iso()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO bot_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (str(key), str(value), now),
                )
            log_activity(actor_user_id, "owner_update_setting", details=f"{key}={value}", status="allowed")
            _checkpoint_wal(conn)
            schedule_state_sync(path)
        finally:
            conn.close()


def get_bot_stats() -> Dict[str, Any]:
    path = _ensure_init()
    with _DB_LOCK:
        conn = _get_connection(path)
        try:
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            approved_count = conn.execute("SELECT COUNT(*) FROM approved_users").fetchone()[0]
            pending_count = conn.execute("SELECT COUNT(*) FROM pending_requests WHERE status = 'pending'").fetchone()[0]
            blocked_count = conn.execute("SELECT COUNT(*) FROM blocked_users").fetchone()[0]
            admin_count = conn.execute("SELECT COUNT(*) FROM bot_admins").fetchone()[0]
            group_count = conn.execute("SELECT COUNT(*) FROM groups WHERE is_backup = 0").fetchone()[0]
            totals = conn.execute(
                "SELECT COALESCE(SUM(total_translations), 0), COALESCE(SUM(total_splits), 0) FROM users"
            ).fetchone()
            activity_count = conn.execute("SELECT COUNT(*) FROM activity_logs").fetchone()[0]
            return {
                "total_users": total_users,
                "approved_users": approved_count,
                "pending_requests": pending_count,
                "blocked_users": blocked_count,
                "bot_admins": admin_count,
                "groups": group_count,
                "total_translations": totals[0],
                "total_splits": totals[1],
                "total_events": activity_count,
            }
        finally:
            conn.close()
