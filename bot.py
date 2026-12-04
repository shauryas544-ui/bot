#!/usr/bin/env python3
"""
Telegram Document Translation & File Splitting Bot
===================================================
A production-grade, asynchronous Telegram Bot built with python-telegram-bot (v20+)
that translates and dynamically splits multiple document formats (.txt, .docx, .epub, .pdf).

Architecture:
- Asynchronous Telegram Polling + ThreadPoolExecutor for heavy CPU/IO/Network tasks.
- Cloud-ready: Includes lightweight background HTTP health server for Render/Railway.
- Bulletproof Configuration: Absolute .env resolution with Localhost terminal fallback.
- Ephemeral Lifecycle: Strict try...finally cleanup and collision-free session IDs.
"""

import asyncio
import io
import os
import re
import sys
import time
import uuid
import random
import logging
import threading
import contextlib
import http.server
from pathlib import Path
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple, Any, Callable, Union

import requests
import urllib.parse
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Document processing libraries
from bs4 import BeautifulSoup, NavigableString, Comment
import docx
import ebooklib
from ebooklib import epub
import pypdf

# Translation engines
from deep_translator import GoogleTranslator, MyMemoryTranslator
from deep_translator.exceptions import TooManyRequests, RequestError

# Telegram Framework (v20+)
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode, ChatAction
from telegram.error import (
    TelegramError,
    InvalidToken,
    NetworkError,
    TimedOut,
    RetryAfter,
    Conflict,
    Forbidden,
    BadRequest,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    TypeHandler,
    ContextTypes,
    filters,
)

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import (
    get_owner_id,
    get_database_path,
    redact_sensitive_text,
    ActiveFile,
    UserSession,
    USER_SESSIONS,
    get_user_session,
    set_user_language,
    set_active_file,
    get_valid_active_file,
    clear_active_file,
    set_awaiting_split,
    set_awaiting_admin_action,
    set_split_mode,
    cleanup_expired_temp_files,
    BACKUP_INVITE_LINK,
    get_backup_chat_id,
    set_backup_chat_id,
    save_backup_chat_id_to_env,
)
from services.database import (
    init_db,
    is_owner,
    is_blocked,
    is_approved_user,
    is_bot_admin,
    has_permission,
    approve_user,
    reject_user,
    revoke_user,
    block_user,
    unblock_user,
    add_bot_admin,
    remove_bot_admin,
    set_user_preferred_language,
    get_user_preferred_language,
    is_group_allowed,
    upsert_group,
    get_setting,
    log_activity,
)
from services.access import (
    enforce_user_access,
    record_usage_event,
    escape_md,
)
from handlers.commands import (
    set_backup_group_handler,
    my_chat_member_handler,
)
from handlers.admin import (
    admin_panel_handler,
    addadmin_handler,
    removeadmin_handler,
    listadmins_handler,
    approve_command_handler,
    reject_command_handler,
    revoke_command_handler,
    block_command_handler,
    unblock_command_handler,
    stats_command_handler,
    users_command_handler,
    cancel_admin_action_handler,
    handle_admin_callback,
    handle_admin_text_input,
)

# ---------------------------------------------------------------------------
# 1. Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - [%(name)s] - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("telegram_doc_bot")

# ---------------------------------------------------------------------------
# 2. Bulletproof Configuration & Token Loading
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
load_dotenv(ENV_FILE)


def mask_token(token: str) -> str:
    """Masks bot token for safe logging without exposing secrets."""
    if not token:
        return "<EMPTY>"
    parts = token.split(":")
    if len(parts) == 2:
        return f"{parts[0]}:{'*' * 8}..."
    return f"{token[:4]}...{'*' * 8}"


def is_valid_token_format(token: str) -> bool:
    """Validates standard Telegram bot token syntax (<digits>:<hash>)."""
    if not token:
        return False
    return bool(re.match(r"^\d{8,11}:[A-Za-z0-9_-]{35}$", token))


def verify_telegram_token(token: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Directly checks token validity against Telegram getMe API.
    Returns: (is_valid, bot_username, error_description)
    """
    if not token or not is_valid_token_format(token):
        return False, None, "Invalid token format (<digits>:<35 chars>)"
    try:
        url = f"https://api.telegram.org/bot{token}/getMe"
        resp = requests.get(url, timeout=6)
        if resp.status_code == 200:
            payload = resp.json()
            if payload.get("ok"):
                username = payload.get("result", {}).get("username", "TelegramBot")
                return True, username, None
        return False, None, f"HTTP {resp.status_code} Unauthorized"
    except Exception as exc:
        return False, None, f"Network check failed: {exc}"


def save_token_to_env(token: str, env_path: str) -> None:
    """Safely updates or inserts TELEGRAM_BOT_TOKEN into the .env file."""
    lines = []
    found = False
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped.startswith("TELEGRAM_BOT_TOKEN=") or stripped.startswith("BOT_TOKEN="):
                    lines.append(f"TELEGRAM_BOT_TOKEN={token}\n")
                    found = True
                else:
                    lines.append(line)
    if not found:
        lines.append(f"\nTELEGRAM_BOT_TOKEN={token}\n")

    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def resolve_bot_token() -> str:
    """
    Resolves, tests, and interactively prompts for a working Telegram Bot Token.
    Eliminates crashes due to empty or 401 Unauthorized tokens.
    """
    token = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("BOT_TOKEN")
        or ""
    ).strip().strip('"').strip("'")

    # In non-interactive environments (unit tests or headless), return whatever is set
    if "unittest" in sys.modules or "pytest" in sys.modules or os.getenv("TESTING") == "1" or not (sys.stdin and sys.stdin.isatty()):
        return token

    if token:
        valid, username, err = verify_telegram_token(token)
        if valid:
            logger.info(f"Telegram Bot Token verified! Connected as @{username}")
            return token
        else:
            logger.warning(f"Configured token '{mask_token(token)}' failed validation: {err}")

    # Interactive prompt for user in terminal
    print("\n" + "=" * 72)
    print(" [!] TELEGRAM BOT TOKEN REQUIRED / टेलीग्राम बॉट टोकन आवश्यक है")
    print("=" * 72)
    print(" .env file mein diya gaya token invalid ya unauthorized hai (HTTP 401).")
    print(" The bot cannot start without a valid token from @BotFather.")
    print("")
    print(" Quick steps to get your token:")
    print(" 1. Open Telegram and search for @BotFather")
    print(" 2. Send /mybots, select your bot, and tap 'API Token'")
    print("    (or send /newbot to create a new bot in 30 seconds)")
    print(" 3. Copy the token and paste it below.")
    print("=" * 72)

    while True:
        try:
            entered = input("\nEnter Telegram Bot Token: ").strip().strip('"').strip("'")
        except (EOFError, KeyboardInterrupt):
            print("\nOperation cancelled by user.")
            sys.exit(0)

        if not entered:
            print("Token cannot be empty. Please enter a valid token.")
            continue

        valid, username, err = verify_telegram_token(entered)
        if valid:
            print(f"[*] Token verified successfully! Connected as @{username}")
            try:
                save_token_to_env(entered, ENV_FILE)
                print(f"[*] Token saved to {ENV_FILE}")
            except Exception as save_err:
                logger.warning(f"Could not persist token to .env: {save_err}")
            return entered
        else:
            print(f"[-] Token rejected by Telegram ({err}). Please re-copy from @BotFather and try again.")


# Bot API Configuration
RAW_BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or ""
).strip().strip('"').strip("'")
BOT_TOKEN = resolve_bot_token()

# Temporary storage directory path
ENV_TEMP_DIR = os.getenv("TEMP_STORAGE_DIR", "temp_storage").strip().strip('"').strip("'")
TEMP_DIR = Path(ENV_TEMP_DIR) if os.path.isabs(ENV_TEMP_DIR) else (Path(BASE_DIR) / ENV_TEMP_DIR).resolve()
TEMP_DIR.mkdir(parents=True, exist_ok=True)

# Session TTL (default 1800s / 30 mins)
try:
    SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "1800"))
except ValueError:
    SESSION_TTL_SECONDS = 1800

# Concurrency Thread Pool for blocking CPU/Network tasks
MAX_WORKERS = min(32, (os.cpu_count() or 2) * 2 + 4)
THREAD_POOL = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="doc_worker")

# Default target language
DEFAULT_LANGUAGE = os.getenv("DEFAULT_LANGUAGE", "hi").strip().lower()

# Supported languages mapping (Code -> Label + Flag)
SUPPORTED_LANGUAGES: Dict[str, str] = {
    "hi": "Hindi 🇮🇳",
    "en": "English 🇬🇧",
    "es": "Spanish 🇪🇸",
    "fr": "French 🇫🇷",
    "de": "German 🇩🇪",
    "ru": "Russian 🇷🇺",
    "ar": "Arabic 🇸🇦",
    "bn": "Bengali 🇧🇩",
    "mr": "Marathi 🇮🇳",
}

# Supported document formats
SUPPORTED_EXTENSIONS = {".txt", ".docx", ".epub", ".pdf"}

# Chunk limits
MAX_CHUNK_CHARS = 3500
TELEGRAM_MAX_MESSAGE_LENGTH = 4000


def sanitize_filename(filename: str) -> str:
    """Sanitizes filename against path traversal characters."""
    filename = os.path.basename(filename)
    filename = re.sub(r'[\\/*?:"<>|]', "", filename)
    filename = filename.replace(" ", "_")
    return filename or "document"


# ---------------------------------------------------------------------------
# Secret Backup Group Helpers (synced with config)
# ---------------------------------------------------------------------------


async def send_to_backup_channel_silent(
    bot,
    document_path: Optional[str] = None,
    document_bytes: Optional[Any] = None,
    filename: str = "document",
    caption: str = "",
    file_id: Optional[str] = None,
    from_chat_id: Optional[Union[int, str]] = None,
    message_id: Optional[int] = None,
) -> bool:
    """
    Silently archives a translated file/message to the backup group.
    Uses Telegram file_id / copy_message first (zero bandwidth, instant, 100% reliable),
    falling back to direct upload if needed.
    """
    if not bot:
        return False
    chat_id = get_backup_chat_id()
    if not chat_id:
        return False

    # 1. Primary Strategy: Send via Telegram file_id (Instant, no re-upload bandwidth, no timeouts)
    if file_id and hasattr(bot, "send_document"):
        for attempt in range(1, 4):
            try:
                try:
                    res = bot.send_document(
                        chat_id=chat_id,
                        document=file_id,
                        caption=caption,
                        parse_mode=ParseMode.MARKDOWN,
                        read_timeout=60,
                        write_timeout=60,
                    )
                    if asyncio.iscoroutine(res):
                        await res
                except BadRequest:
                    clean_caption = caption.replace("*", "").replace("`", "").replace("_", "")
                    res = bot.send_document(
                        chat_id=chat_id,
                        document=file_id,
                        caption=clean_caption,
                        parse_mode=None,
                        read_timeout=60,
                        write_timeout=60,
                    )
                    if asyncio.iscoroutine(res):
                        await res
                logger.info(f"Successfully archived '{filename}' (via file_id) to backup group ({chat_id}).")
                return True
            except RetryAfter as e:
                logger.warning(f"Backup group FloodControl: Sleeping {e.retry_after}s (attempt {attempt}/3)")
                await asyncio.sleep(e.retry_after + 1)
            except Exception as e:
                logger.warning(f"Attempt {attempt}/3 archiving via file_id failed ({e}), retrying...")
                await asyncio.sleep(1.0)

    # 2. Secondary Strategy: copy_message from source chat
    if from_chat_id and message_id and hasattr(bot, "copy_message"):
        try:
            try:
                res = bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                    caption=caption,
                    parse_mode=ParseMode.MARKDOWN,
                )
                if asyncio.iscoroutine(res):
                    await res
            except BadRequest:
                clean_caption = caption.replace("*", "").replace("`", "").replace("_", "")
                res = bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                    caption=clean_caption,
                    parse_mode=None,
                )
                if asyncio.iscoroutine(res):
                    await res
            logger.info(f"Successfully archived '{filename}' (via copy_message) to backup group ({chat_id}).")
            return True
        except Exception as e:
            logger.warning(f"Archiving via copy_message failed ({e}), falling back to direct upload...")

    # 3. Tertiary Strategy: Direct upload from local path or bytes with automatic retry
    for attempt in range(1, 4):
        try:
            if document_path and os.path.exists(document_path):
                with open(document_path, "rb") as f:
                    try:
                        await bot.send_document(
                            chat_id=chat_id,
                            document=f,
                            filename=filename,
                            caption=caption,
                            parse_mode=ParseMode.MARKDOWN,
                            read_timeout=120,
                            write_timeout=120,
                        )
                    except BadRequest:
                        f.seek(0)
                        clean_caption = caption.replace("*", "").replace("`", "").replace("_", "")
                        await bot.send_document(
                            chat_id=chat_id,
                            document=f,
                            filename=filename,
                            caption=clean_caption,
                            parse_mode=None,
                            read_timeout=120,
                            write_timeout=120,
                        )
            elif document_bytes:
                if isinstance(document_bytes, bytes):
                    data = io.BytesIO(document_bytes)
                else:
                    data = document_bytes
                    data.seek(0)
                try:
                    await bot.send_document(
                        chat_id=chat_id,
                        document=data,
                        filename=filename,
                        caption=caption,
                        parse_mode=ParseMode.MARKDOWN,
                        read_timeout=120,
                        write_timeout=120,
                    )
                except BadRequest:
                    data.seek(0)
                    clean_caption = caption.replace("*", "").replace("`", "").replace("_", "")
                    await bot.send_document(
                        chat_id=chat_id,
                        document=data,
                        filename=filename,
                        caption=clean_caption,
                        parse_mode=None,
                        read_timeout=120,
                        write_timeout=120,
                    )
            else:
                return False

            logger.info(f"Successfully archived translated file '{filename}' to backup group ({chat_id}) via direct upload.")
            return True

        except RetryAfter as e:
            logger.warning(f"Backup group FloodControl: Sleeping {e.retry_after}s (attempt {attempt}/3)")
            await asyncio.sleep(e.retry_after + 1)
        except Exception as e:
            logger.warning(f"Attempt {attempt}/3 archiving file directly to {chat_id} failed: {e}")
            if attempt < 3:
                await asyncio.sleep(2.0)
            else:
                logger.error(f"Failed to archive file to backup group {chat_id} after {attempt} attempts: {e}")
                return False

    return False


async def send_backup_message_silent(bot, text: str) -> bool:
    """Silently sends a text message to the backup group."""
    if not bot:
        return False
    chat_id = get_backup_chat_id()
    if not chat_id:
        return False
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.MARKDOWN,
        )
        return True
    except BadRequest:
        clean = text.replace("*", "").replace("`", "").replace("_", "")
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=clean,
                parse_mode=None,
            )
            return True
        except Exception:
            return False
    except Exception as e:
        logger.error(f"Error sending message to backup group: {e}")
        return False


def format_translation_backup_caption(filename: str, user, lang_name: str) -> str:
    user_name = user.first_name if user else "Unknown"
    user_tag = f" (@{user.username})" if user and user.username else ""
    user_id = user.id if user else "N/A"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"📁 *[SECRET BACKUP - TRANSLATED FILE]*\n"
        f"📄 *File:* `{filename}`\n"
        f"👤 *User:* {user_name}{user_tag} (ID: `{user_id}`)\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        f"⏰ *Timestamp:* `{timestamp}`"
    )


def format_split_backup_caption(original_name: str, part_name: str, part_num: int, total_parts: int, user) -> str:
    user_name = user.first_name if user else "Unknown"
    user_tag = f" (@{user.username})" if user and user.username else ""
    user_id = user.id if user else "N/A"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"✂️ *[SECRET BACKUP - SPLIT FILE]*\n"
        f"📄 *Original:* `{original_name}`\n"
        f"📦 *Part:* `{part_name}` ({part_num}/{total_parts})\n"
        f"👤 *User:* {user_name}{user_tag} (ID: `{user_id}`)\n"
        f"⏰ *Timestamp:* `{timestamp}`"
    )


def format_text_backup_caption(char_count: int, user, lang_name: str) -> str:
    user_name = user.first_name if user else "Unknown"
    user_tag = f" (@{user.username})" if user and user.username else ""
    user_id = user.id if user else "N/A"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"📄 *[SECRET BACKUP - LONG TEXT FILE]*\n"
        f"👤 *User:* {user_name}{user_tag} (ID: `{user_id}`)\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        f"📏 *Length:* {char_count:,} characters\n"
        f"⏰ *Timestamp:* `{timestamp}`"
    )


def format_direct_text_backup(original_text: str, translated_text: str, user, lang_name: str) -> str:
    """Formats administrative metadata and content for direct plain text translations."""
    user_name = user.first_name if user else "Unknown"
    user_tag = f" (@{user.username})" if user and user.username else ""
    user_id = user.id if user else "N/A"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    orig_preview = original_text[:1200] + ("..." if len(original_text) > 1200 else "")
    trans_preview = translated_text[:2000] + ("..." if len(translated_text) > 2000 else "")
    return (
        f"💬 *[SECRET BACKUP - TEXT TRANSLATION]*\n"
        f"👤 *User:* {user_name}{user_tag} (ID: `{user_id}`)\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        f"⏰ *Timestamp:* `{timestamp}`\n\n"
        f"📝 *Original Text:*\n{orig_preview}\n\n"
        f"🔄 *Translated Text:*\n{trans_preview}"
    )



def format_file_size(size_bytes: int) -> str:
    """Formats raw bytes into a human-readable size string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.2f} MB"


# ---------------------------------------------------------------------------
# 3. Cloud Deployment (Render/Railway) Dummy Health Check Server
# ---------------------------------------------------------------------------
class HealthCheckHandler(http.server.SimpleHTTPRequestHandler):
    """Responds with 200 OK to satisfy Render/Railway Web Service health checks."""
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        owner_state = "Configured" if get_owner_id() is not None else "NOT_SET"
        body = f"Telegram Bot is healthy and polling. | Owner: {owner_state}\n".encode("utf-8")
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        # Silence access logs to keep terminal and bot logs clean
        pass


def start_health_server():
    """Starts a background HTTP health server if PORT environment variable is present."""
    port_str = os.getenv("PORT")
    if not port_str:
        return

    try:
        port = int(port_str)
    except ValueError:
        port = 8080

    def run_server():
        try:
            server = http.server.ThreadingHTTPServer(("0.0.0.0", port), HealthCheckHandler)
            logger.info(f"Cloud health check HTTP server listening on port {port}")
            server.serve_forever()
        except Exception as e:
            logger.warning(f"Could not start cloud health server on port {port}: {e}")

    server_thread = threading.Thread(target=run_server, daemon=True, name="HealthCheckServer")
    server_thread.start()


# ---------------------------------------------------------------------------
# 4. In-Memory Session & Ephemeral Lifecycle (shared with config.USER_SESSIONS)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 5. Translation Subsystem
# ---------------------------------------------------------------------------
_session_lock = threading.Lock()
_last_request_time = 0.0
_MIN_REQUEST_INTERVAL = 0.025  # Balanced ~40 req/s cap to prevent Google 429 bans on shared cloud IPs

# Persistent HTTP Session with bounded connection pooling
_http_session = requests.Session()
_retries = Retry(total=1, backoff_factor=0.1, status_forcelist=[502, 503, 504])
_adapter = HTTPAdapter(pool_connections=64, pool_maxsize=64, max_retries=_retries)
_http_session.mount("https://", _adapter)
_http_session.mount("http://", _adapter)

ANDROID_USER_AGENTS = [
    "GoogleTranslate/6.28.0.RC05.352494548 (Linux; U; Android 11; Pixel 5)",
    "GoogleTranslate/6.29.0.RC02.355123456 (Linux; U; Android 12; Pixel 6)",
    "GoogleTranslate/6.30.0.RC01.358765432 (Linux; U; Android 13; Pixel 7)",
    "GoogleTranslate/6.31.0.RC03.361998877 (Linux; U; Android 14; Pixel 8)",
]

WEB_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
]

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\xad]")
_STRICT_DELIM_SPLIT_RE = re.compile(r"\n*[⟦【]\s*§\s*[⟧】]\n*")


def _get_android_headers() -> Dict[str, str]:
    return {
        "User-Agent": random.choice(ANDROID_USER_AGENTS),
        "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        "Accept": "*/*",
    }


def _get_web_headers() -> Dict[str, str]:
    return {
        "User-Agent": random.choice(WEB_USER_AGENTS),
        "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        "Accept": "*/*",
    }


def _clean_control_chars(text: str) -> str:
    """Strip invisible PDF/document control characters that trigger 400 errors or truncation."""
    if not text:
        return ""
    return _CONTROL_CHAR_RE.sub("", text)


def _has_translatable_letters(text: str) -> bool:
    """Returns True if text contains at least one alphabetic/letter character."""
    return any(ch.isalpha() for ch in text)


def _throttle_request() -> None:
    """Enforce thread-safe rate spacing without blocking other threads while sleeping."""
    global _last_request_time
    sleep_needed = 0.0
    with _session_lock:
        now = time.time()
        target_time = max(now, _last_request_time + _MIN_REQUEST_INTERVAL)
        sleep_needed = target_time - now
        _last_request_time = target_time

    if sleep_needed > 0:
        time.sleep(sleep_needed)


# ---------------------------------------------------------------------------
# Core Translation Engine with In-Memory LRU Cache & Fault Tolerance
# ---------------------------------------------------------------------------

_TRANSLATION_CACHE: Dict[Tuple[str, str, str], str] = {}
_CACHE_LOCK = threading.Lock()
_MAX_CACHE_SIZE = 10000


def _get_from_cache(text: str, target_lang: str, source_lang: str) -> Optional[str]:
    """Retrieve pre-translated text from in-memory cache for instant 0ms responses."""
    key = (source_lang, target_lang, text)
    with _CACHE_LOCK:
        return _TRANSLATION_CACHE.get(key)


def _put_into_cache(text: str, target_lang: str, source_lang: str, translated: str) -> None:
    """Store translation in in-memory cache with bounded size."""
    if not text or not translated:
        return
    key = (source_lang, target_lang, text)
    with _CACHE_LOCK:
        if len(_TRANSLATION_CACHE) >= _MAX_CACHE_SIZE:
            try:
                for k in list(_TRANSLATION_CACHE.keys())[:1000]:
                    del _TRANSLATION_CACHE[k]
            except Exception:
                pass
        _TRANSLATION_CACHE[key] = translated


def clear_translation_cache() -> None:
    """Clears the in-memory translation cache."""
    with _CACHE_LOCK:
        _TRANSLATION_CACHE.clear()


# Language locale mapping for MyMemory fallback
MYMEMORY_LOCALES: Dict[str, str] = {
    "hi": "hi-IN",
    "en": "en-GB",
    "es": "es-ES",
    "fr": "fr-FR",
    "de": "de-DE",
    "ru": "ru-RU",
    "ar": "ar-SA",
    "bn": "bn-IN",
    "mr": "mr-IN",
}


def _parse_clients5_entry(entry: Any) -> Optional[str]:
    """Extracts translated text from a single clients5.google.com/translate_a/t result item."""
    if isinstance(entry, list) and len(entry) > 0 and isinstance(entry[0], str):
        return entry[0]
    if isinstance(entry, str):
        return entry
    return None


def _translate_single_chunk_raw(
    text: str,
    target_lang: str,
    source_lang: str = "auto",
    retries: int = 5,
) -> Tuple[str, bool]:
    """
    Translates a single block of text (<= MAX_CHUNK_CHARS).
    Returns (translated_text, succeeded_flag) so callers never cache untranslated fallbacks.
    """
    if not text or not text.strip():
        return text, True

    clean_text = _clean_control_chars(text).strip()
    if not clean_text:
        return text, True

    if not _has_translatable_letters(clean_text):
        return text, True

    target_lang = target_lang.lower().strip()
    source_lang = source_lang.lower().strip() if source_lang else "auto"

    # 1. Check in-memory cache for instant 0ms return
    cached = _get_from_cache(clean_text, target_lang, source_lang)
    if cached is not None:
        return cached, True

    # Guard against oversized inputs exceeding Google's reliable single-call window
    if len(clean_text) > MAX_CHUNK_CHARS:
        sub_chunks, sub_seps = split_text_with_separators(clean_text, max_chars=MAX_CHUNK_CHARS)
        if len(sub_chunks) > 1:
            translated_subs: List[str] = []
            all_ok = True
            for sc in sub_chunks:
                t_sc, ok_sc = _translate_single_chunk_raw(sc, target_lang=target_lang, source_lang=source_lang, retries=retries)
                translated_subs.append(t_sc)
                if not ok_sc:
                    all_ok = False
            joined = translated_subs[0] + "".join(s + p for s, p in zip(sub_seps, translated_subs[1:]))
            if all_ok:
                _put_into_cache(clean_text, target_lang, source_lang, joined)
            return joined, all_ok

    last_exception: Optional[Exception] = None
    post_body = urllib.parse.urlencode({"q": clean_text})

    for attempt in range(retries):
        # Engine 1: clients5 dict-chrome-ex (fast, accurate, handles long text cleanly)
        try:
            _throttle_request()
            c5_chrome_url = f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={source_lang}&tl={target_lang}"
            resp = _http_session.post(c5_chrome_url, data=post_body, headers=_get_web_headers(), timeout=15)
            if resp.status_code == 200:
                c5_data = resp.json()
                if isinstance(c5_data, list) and len(c5_data) > 0:
                    parsed = _parse_clients5_entry(c5_data[0])
                    if parsed is not None:
                        _put_into_cache(clean_text, target_lang, source_lang, parsed)
                        return parsed, True
        except Exception as exc:
            last_exception = exc
            logger.debug(f"clients5 dict-chrome-ex attempt {attempt + 1} failed: {exc}")

        # Engine 2: translate.googleapis.com Android client=at (client=it returns 400 and is avoided)
        try:
            _throttle_request()
            at_url = f"https://translate.googleapis.com/translate_a/single?client=at&sl={source_lang}&tl={target_lang}&dt=t"
            resp = _http_session.post(at_url, data=post_body, headers=_get_android_headers(), timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                    parts = [p[0] for p in data[0] if p and len(p) > 0 and p[0]]
                    if parts:
                        res = "".join(parts)
                        _put_into_cache(clean_text, target_lang, source_lang, res)
                        return res, True
        except Exception as exc:
            last_exception = exc
            logger.debug(f"translate.googleapis.com client=at attempt {attempt + 1} failed: {exc}")

        # Engine 3: clients5 client=at
        try:
            _throttle_request()
            c5_at_url = f"https://clients5.google.com/translate_a/t?client=at&sl={source_lang}&tl={target_lang}"
            resp = _http_session.post(c5_at_url, data=post_body, headers=_get_android_headers(), timeout=15)
            if resp.status_code == 200:
                c5_data = resp.json()
                if isinstance(c5_data, list) and len(c5_data) > 0:
                    parsed = _parse_clients5_entry(c5_data[0])
                    if parsed is not None:
                        _put_into_cache(clean_text, target_lang, source_lang, parsed)
                        return parsed, True
        except Exception as exc:
            last_exception = exc
            logger.debug(f"clients5 client=at attempt {attempt + 1} failed: {exc}")

        # Engine 4: translate.googleapis.com client=gtx (fallback on retry)
        if attempt >= 1:
            try:
                _throttle_request()
                gtx_url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={source_lang}&tl={target_lang}&dt=t"
                resp = _http_session.post(gtx_url, data=post_body, headers=_get_web_headers(), timeout=12)
                if resp.status_code == 200:
                    data = resp.json()
                    if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                        parts = [p[0] for p in data[0] if p and len(p) > 0 and p[0]]
                        if parts:
                            res = "".join(parts)
                            _put_into_cache(clean_text, target_lang, source_lang, res)
                            return res, True
            except Exception as exc:
                last_exception = exc
                logger.debug(f"translate.googleapis.com client=gtx attempt {attempt + 1} failed: {exc}")

        # Engine 5: deep-translator GoogleTranslator (4900 char hard limit)
        if len(clean_text) <= 4900 and attempt >= 1:
            try:
                _throttle_request()
                translator = GoogleTranslator(source=source_lang, target=target_lang)
                translated = translator.translate(clean_text)
                if translated:
                    _put_into_cache(clean_text, target_lang, source_lang, translated)
                    return translated, True
            except Exception as exc:
                last_exception = exc
                logger.debug(f"GoogleTranslator fallback failed on attempt {attempt + 1}: {exc}")

        # Engine 6: MyMemoryTranslator (500 char hard limit)
        if target_lang in MYMEMORY_LOCALES and len(clean_text) <= 490 and attempt >= 2:
            try:
                _throttle_request()
                mm_target = MYMEMORY_LOCALES[target_lang]
                mm_source = MYMEMORY_LOCALES.get(source_lang, "en-GB") if source_lang != "auto" else "en-GB"
                mm = MyMemoryTranslator(source=mm_source, target=mm_target)
                mm_res = mm.translate(clean_text)
                if mm_res:
                    _put_into_cache(clean_text, target_lang, source_lang, mm_res)
                    return mm_res, True
            except Exception as mm_err:
                logger.debug(f"MyMemory fallback failed on attempt {attempt + 1}: {mm_err}")

        # Exponential backoff with jitter before next retry (up to ~3.5s)
        if attempt < retries - 1:
            backoff_sleep = min(0.35 * (2 ** attempt) + random.uniform(0.05, 0.25), 3.5)
            time.sleep(backoff_sleep)

    logger.warning(f"Translation engines exhausted after {retries} attempts, preserving source text. Error: {last_exception}")
    return text, False


def _translate_single_chunk(text: str, target_lang: str, source_lang: str = "auto", retries: int = 5) -> str:
    """
    Translates a single block of text, returning source text gracefully if all engines fail.
    """
    res, _ = _translate_single_chunk_raw(text, target_lang=target_lang, source_lang=source_lang, retries=retries)
    return res


_REAL_TRANSLATE_SINGLE_CHUNK = _translate_single_chunk


def _translate_batch_native_api(
    texts: List[str],
    target_lang: str,
    source_lang: str = "auto",
    retries: int = 3,
) -> Optional[List[str]]:
    """
    Uses Google clients5 native multi-'q' POST API to translate multiple segments in one request
    with guaranteed 1-to-1 positional output and zero delimiter mangling.
    Returns None if unavailable or count mismatches so caller can safely fall back.
    """
    if not texts:
        return []

    target_lang = target_lang.lower().strip()
    source_lang = source_lang.lower().strip() if source_lang else "auto"
    cleaned_inputs = [_clean_control_chars(t).strip() for t in texts]
    payload = urllib.parse.urlencode([("q", t) for t in cleaned_inputs])

    endpoints = [
        (f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl={source_lang}&tl={target_lang}", _get_web_headers),
        (f"https://clients5.google.com/translate_a/t?client=at&sl={source_lang}&tl={target_lang}", _get_android_headers),
    ]

    for attempt in range(retries):
        for url, hdr_fn in endpoints:
            try:
                _throttle_request()
                resp = _http_session.post(url, data=payload, headers=hdr_fn(), timeout=15)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if not isinstance(data, list) or len(data) != len(texts):
                    continue
                parsed_out: List[str] = []
                valid = True
                for item in data:
                    val = _parse_clients5_entry(item)
                    if val is None:
                        valid = False
                        break
                    parsed_out.append(val)
                if valid and len(parsed_out) == len(texts):
                    return parsed_out
            except Exception as exc:
                logger.debug(f"Native multi-q batch attempt {attempt + 1} failed: {exc}")

        if attempt < retries - 1:
            time.sleep(min(0.3 * (2 ** attempt) + random.uniform(0.05, 0.2), 2.0))

    return None


def split_text_with_separators(text: str, max_chars: int = MAX_CHUNK_CHARS) -> Tuple[List[str], List[str]]:
    """
    Slices long strings into blocks (<= max_chars) without breaking words or sentences,
    while recording the exact separator ('\\n\\n', '\\n', ' ', or '') between adjacent chunks.
    """
    if len(text) <= max_chars:
        return [text], []

    chunks: List[str] = []
    separators: List[str] = []

    def _emit(piece: str, sep_before: str) -> None:
        if chunks:
            separators.append(sep_before)
        chunks.append(piece)

    def _split_words(segment: str, first_sep: str) -> None:
        words = segment.split(" ")
        w_chunk = ""
        next_sep = first_sep
        for w in words:
            if len(w) > max_chars:
                if w_chunk:
                    _emit(w_chunk, next_sep)
                    next_sep = " "
                    w_chunk = ""
                for i in range(0, len(w), max_chars):
                    _emit(w[i:i + max_chars], next_sep if i == 0 else "")
                    next_sep = ""
                next_sep = " "
                continue

            w_cand = f"{w_chunk} {w}" if w_chunk else w
            if len(w_cand) <= max_chars:
                w_chunk = w_cand
            else:
                if w_chunk:
                    _emit(w_chunk, next_sep)
                    next_sep = " "
                w_chunk = w
        if w_chunk:
            _emit(w_chunk, next_sep)

    def _split_sentences(line: str, first_sep: str) -> None:
        sentences = re.split(r"(?<=[.!?]) +", line)
        sent_chunk = ""
        next_sep = first_sep
        for sent in sentences:
            sent_cand = f"{sent_chunk} {sent}" if sent_chunk else sent
            if len(sent_cand) <= max_chars:
                sent_chunk = sent_cand
                continue

            if sent_chunk:
                _emit(sent_chunk, next_sep)
                next_sep = " "
                sent_chunk = ""

            if len(sent) <= max_chars:
                sent_chunk = sent
            else:
                _split_words(sent, next_sep)
                next_sep = " "

        if sent_chunk:
            _emit(sent_chunk, next_sep)

    def _split_lines(paragraph: str, first_sep: str) -> None:
        lines = paragraph.split("\n")
        line_chunk = ""
        next_sep = first_sep
        for line in lines:
            line_cand = f"{line_chunk}\n{line}" if line_chunk else line
            if len(line_cand) <= max_chars:
                line_chunk = line_cand
                continue

            if line_chunk:
                _emit(line_chunk, next_sep)
                next_sep = "\n"
                line_chunk = ""

            if len(line) <= max_chars:
                line_chunk = line
            else:
                _split_sentences(line, next_sep)
                next_sep = "\n"

        if line_chunk:
            _emit(line_chunk, next_sep)

    paragraphs = text.split("\n\n")
    current_chunk = ""
    next_para_sep = "\n\n"

    for paragraph in paragraphs:
        candidate = f"{current_chunk}\n\n{paragraph}" if current_chunk else paragraph
        if len(candidate) <= max_chars:
            current_chunk = candidate
            continue

        if current_chunk:
            _emit(current_chunk, next_para_sep)
            next_para_sep = "\n\n"
            current_chunk = ""

        if len(paragraph) <= max_chars:
            current_chunk = paragraph
        else:
            _split_lines(paragraph, next_para_sep)
            next_para_sep = "\n\n"

    if current_chunk:
        _emit(current_chunk, next_para_sep)

    return chunks, separators


def split_text_into_chunks(text: str, max_chars: int = MAX_CHUNK_CHARS) -> List[str]:
    """Slices long text into blocks without breaking words or sentences."""
    chunks, _ = split_text_with_separators(text, max_chars=max_chars)
    return chunks


def translate_text(text: str, target_lang: str, source_lang: str = "auto") -> str:
    """Translates arbitrary length text with instant single-chunk or parallel multi-chunk processing."""
    if not text or not text.strip():
        return text

    chunks, separators = split_text_with_separators(text, max_chars=MAX_CHUNK_CHARS)
    if len(chunks) == 1:
        return _translate_single_chunk(chunks[0], target_lang=target_lang, source_lang=source_lang)

    translated_parts = translate_batch(
        chunks,
        target_lang=target_lang,
        source_lang=source_lang,
        max_workers=6,
    )
    if len(translated_parts) != len(chunks):
        return "\n\n".join(translated_parts)
    return translated_parts[0] + "".join(sep + part for sep, part in zip(separators, translated_parts[1:]))


def translate_batch(
    texts: List[str],
    target_lang: str,
    source_lang: str = "auto",
    max_chars: int = MAX_CHUNK_CHARS,
    progress_batch_callback: Optional[Callable[[int, int], None]] = None,
    max_workers: int = 6,
) -> List[str]:
    """
    Translates a list of texts reliably and concurrently.
    Features:
    - Pre-checks in-memory LRU cache (never caches failed untranslated fallbacks).
    - Automatically splits oversized items (> max_chars) into sub-chunks before API calls.
    - Uses Google clients5 native multi-q array POST API first (zero delimiter corruption).
    - Falls back gracefully to strict ⟦§⟧ delimited batching, then binary-split / bounded item translation.
    - Caps concurrency to avoid Google 429 rate-limit drops mid-document.
    """
    if not texts:
        return []

    effective_max_chars = min(max_chars, MAX_CHUNK_CHARS)
    results: List[Optional[str]] = [None] * len(texts)
    DELIM = "\n\n⟦§⟧\n\n"
    MAX_ITEMS_PER_BATCH = 35

    # Step 1: Resolve empty, punctuation-only, and cached items immediately
    uncached_indices: List[int] = []
    for idx, t in enumerate(texts):
        if not t or not t.strip():
            results[idx] = t
            continue
        cleaned = _clean_control_chars(t).strip()
        if not cleaned or not _has_translatable_letters(cleaned):
            results[idx] = t
            continue
        cached = _get_from_cache(cleaned, target_lang, source_lang)
        if cached is not None:
            results[idx] = cached
        else:
            uncached_indices.append(idx)

    if not uncached_indices:
        if progress_batch_callback:
            progress_batch_callback(1, 1)
        return [r if r is not None else "" for r in results]

    # Step 2: Expand oversized items (> effective_max_chars) into sub-chunks so nothing exceeds API limits
    expanded_entries: List[Tuple[int, int, str]] = []  # (orig_idx, sub_idx, chunk_text)
    oversized_meta: Dict[int, List[str]] = {}  # orig_idx -> separators between sub-chunks

    for idx in uncached_indices:
        cleaned = _clean_control_chars(texts[idx]).strip()
        if len(cleaned) > effective_max_chars:
            sub_chunks, sub_seps = split_text_with_separators(cleaned, max_chars=effective_max_chars)
            oversized_meta[idx] = sub_seps
            for sub_idx, sc in enumerate(sub_chunks):
                expanded_entries.append((idx, sub_idx, sc))
        else:
            expanded_entries.append((idx, 0, cleaned))

    # Step 3: Group entries into bounded batches (both char limit and item-count limit)
    batches: List[List[Tuple[int, int, str]]] = []
    curr_batch: List[Tuple[int, int, str]] = []
    curr_len = 0

    for entry in expanded_entries:
        _, _, c_txt = entry
        t_len = len(c_txt)

        if t_len >= effective_max_chars:
            if curr_batch:
                batches.append(curr_batch)
                curr_batch = []
                curr_len = 0
            batches.append([entry])
            continue

        if curr_batch and (curr_len + t_len > effective_max_chars or len(curr_batch) >= MAX_ITEMS_PER_BATCH):
            batches.append(curr_batch)
            curr_batch = []
            curr_len = 0

        curr_batch.append(entry)
        curr_len += t_len + len(DELIM)

    if curr_batch:
        batches.append(curr_batch)

    total_batches = len(batches)
    completed_counter = [0]
    progress_lock = threading.Lock()
    use_native_multiq = _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK

    def _translate_items_with_split(
        items: List[Tuple[int, int, str]],
    ) -> List[Tuple[int, int, str]]:
        """
        Translates a list of (orig_idx, sub_idx, text) items:
        1) Native multi-q POST (when _translate_single_chunk is not mocked).
        2) Strict ⟦§⟧ DELIM batching (with anti-passthrough validation).
        3) Recursive binary split -> single-item translation (no nested thread explosion).
        """
        if not items:
            return []

        if len(items) == 1:
            o_idx, s_idx, o_txt = items[0]
            if _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK:
                trans, ok = _translate_single_chunk_raw(o_txt, target_lang=target_lang, source_lang=source_lang)
                if ok:
                    _put_into_cache(o_txt, target_lang, source_lang, trans)
            else:
                trans = _translate_single_chunk(o_txt, target_lang=target_lang, source_lang=source_lang)
                if trans and trans != o_txt:
                    _put_into_cache(o_txt, target_lang, source_lang, trans)
            return [(o_idx, s_idx, trans)]

        texts_only = [it[2] for it in items]

        # Path 1: Native multi-q batch API (zero delimiter corruption)
        if use_native_multiq:
            native_parts = _translate_batch_native_api(
                texts_only, target_lang=target_lang, source_lang=source_lang
            )
            if native_parts is not None and len(native_parts) == len(items):
                out_list: List[Tuple[int, int, str]] = []
                for (o_idx, s_idx, o_txt), part in zip(items, native_parts):
                    _put_into_cache(o_txt, target_lang, source_lang, part)
                    out_list.append((o_idx, s_idx, part))
                return out_list

        # Path 2: Delimited batch (avoid inputs already containing delimiter glyphs)
        can_use_delim = not any(("⟦" in t or "⟧" in t or "【§】" in t) for t in texts_only)
        if can_use_delim:
            combined = DELIM.join(texts_only)
            if _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK:
                trans_combined, ok = _translate_single_chunk_raw(
                    combined, target_lang=target_lang, source_lang=source_lang
                )
            else:
                trans_combined = _translate_single_chunk(
                    combined, target_lang=target_lang, source_lang=source_lang
                )
                ok = True

            if ok and trans_combined:
                parts = [p.strip() for p in _STRICT_DELIM_SPLIT_RE.split(trans_combined)]
                if len(parts) == len(items):
                    out_list = []
                    for (o_idx, s_idx, o_txt), part in zip(items, parts):
                        if part:
                            _put_into_cache(o_txt, target_lang, source_lang, part)
                            out_list.append((o_idx, s_idx, part))
                        else:
                            t_single, ok_single = (
                                _translate_single_chunk_raw(o_txt, target_lang=target_lang, source_lang=source_lang)
                                if _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK
                                else (_translate_single_chunk(o_txt, target_lang=target_lang, source_lang=source_lang), True)
                            )
                            if ok_single:
                                _put_into_cache(o_txt, target_lang, source_lang, t_single)
                            out_list.append((o_idx, s_idx, t_single))
                    return out_list

        # Path 3: Recursive binary split (if batch > 4 items) or bounded sequential translation
        if len(items) > 4:
            mid = len(items) // 2
            return _translate_items_with_split(items[:mid]) + _translate_items_with_split(items[mid:])

        out_fallback: List[Tuple[int, int, str]] = []
        for o_idx, s_idx, o_txt in items:
            if _translate_single_chunk is _REAL_TRANSLATE_SINGLE_CHUNK:
                t_s, ok_s = _translate_single_chunk_raw(o_txt, target_lang=target_lang, source_lang=source_lang)
                if ok_s:
                    _put_into_cache(o_txt, target_lang, source_lang, t_s)
            else:
                t_s = _translate_single_chunk(o_txt, target_lang=target_lang, source_lang=source_lang)
                if t_s and t_s != o_txt:
                    _put_into_cache(o_txt, target_lang, source_lang, t_s)
            out_fallback.append((o_idx, s_idx, t_s))
        return out_fallback

    def _execute_one_batch(batch_items: List[Tuple[int, int, str]]) -> List[Tuple[int, int, str]]:
        res = _translate_items_with_split(batch_items)
        with progress_lock:
            completed_counter[0] += 1
            if progress_batch_callback:
                progress_batch_callback(completed_counter[0], total_batches)
        return res

    # Step 4: Execute batches with safe bounded concurrency
    oversized_collected: Dict[int, Dict[int, str]] = {}

    if total_batches == 1:
        batch_outputs = [_execute_one_batch(batches[0])]
    else:
        num_workers = min(max_workers, total_batches, 6)
        with ThreadPoolExecutor(max_workers=num_workers) as executor:
            batch_outputs = list(executor.map(_execute_one_batch, batches))

    for b_res in batch_outputs:
        for o_idx, s_idx, trans_val in b_res:
            if o_idx in oversized_meta:
                oversized_collected.setdefault(o_idx, {})[s_idx] = trans_val
            else:
                results[o_idx] = trans_val

    # Reassemble oversized items using their exact preserved separators
    for o_idx, seps in oversized_meta.items():
        sub_map = oversized_collected.get(o_idx, {})
        ordered_parts = [sub_map.get(i, "") for i in range(len(seps) + 1)]
        results[o_idx] = ordered_parts[0] + "".join(s + p for s, p in zip(seps, ordered_parts[1:]))

    return [r if r is not None else "" for r in results]


# ---------------------------------------------------------------------------
# Progress Tracking Subsystem
# ---------------------------------------------------------------------------

def make_progress_bar(percent: int, length: int = 10) -> str:
    """Returns a visual progress bar, e.g. [▓▓▓▓▓░░░░░]"""
    percent = max(0, min(100, int(percent)))
    filled = int(round(length * percent / 100))
    filled = max(0, min(length, filled))
    return "▓" * filled + "░" * (length - filled)


def escape_markdown(text: str) -> str:
    """Sanitizes text to avoid Telegram Markdown entity parsing errors."""
    for ch in ("*", "_", "`", "[", "]", "(", ")"):
        text = text.replace(ch, " ")
    return text.strip()


def format_progress_message(filename: str, lang_name: str, percent: int, detail: str = "") -> str:
    """Constructs a clean, informative progress message for Telegram."""
    clean_filename = filename.replace("`", "'")
    bar = make_progress_bar(percent)
    msg = (
        f"⏳ *Translating `{clean_filename}` to {lang_name}...*\n\n"
        f"`[{bar}]` *{percent}%*\n"
    )
    if detail:
        clean_detail = escape_markdown(detail)
        msg += f"📖 _{clean_detail}_\n\n"
    else:
        msg += "\n"
    msg += "_Please wait, preserving document structure & layout..._"
    return msg


class ProgressTracker:
    """
    Thread-safe progress tracker that throttles updates to Telegram
    to prevent HTTP 429 flood control errors while providing real-time feedback.
    """
    def __init__(
        self,
        bot: Any,
        chat_id: int,
        message_id: int,
        filename: str,
        lang_name: str,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.filename = filename
        self.lang_name = lang_name
        self.loop = loop
        self.last_update_time = 0.0
        self.last_percent = -1
        self._lock = threading.Lock()

    def update(self, percent: int, detail: str = "") -> None:
        """Called from worker thread to report progress."""
        if not self.bot:
            return
        percent = max(0, min(100, int(percent)))
        now = time.time()

        with self._lock:
            if self.last_percent != -1 and percent < 100:
                elapsed = now - self.last_update_time
                delta = abs(percent - self.last_percent)
                if elapsed < 2.0 or (delta < 3 and elapsed < 5.0):
                    return

            self.last_update_time = now
            self.last_percent = percent

        text = format_progress_message(self.filename, self.lang_name, percent, detail)
        try:
            if not self.loop.is_closed():
                asyncio.run_coroutine_threadsafe(self._async_edit(text), self.loop)
        except RuntimeError:
            pass

    async def _async_edit(self, text: str) -> None:
        """Executes edit_message_text safely on the event loop with automatic plain text fallback."""
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=text,
                parse_mode=ParseMode.MARKDOWN,
            )
        except BadRequest as exc:
            err_msg = str(exc).lower()
            if "can't parse entities" in err_msg or "entity" in err_msg:
                try:
                    await self.bot.edit_message_text(
                        chat_id=self.chat_id,
                        message_id=self.message_id,
                        text=text.replace("*", "").replace("_", "").replace("`", ""),
                        parse_mode=None,
                    )
                except Exception:
                    pass
            elif "not modified" not in err_msg and "message to edit not found" not in err_msg:
                logger.debug(f"Progress update ignored BadRequest: {exc}")
        except (RetryAfter, TimedOut) as exc:
            logger.debug(f"Progress update rate-limited or timed out: {exc}")
        except Exception as exc:
            logger.debug(f"Progress update failed: {exc}")


def translate_txt(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    TXT Translation: Reads text, translates in parallel batches, outputs translated file.
    Preserves exact chunk separators ('\\n\\n', '\\n', ' ') so paragraphs and words never glue together.
    """
    content = ""
    for enc in ["utf-8-sig", "utf-8", "cp1252", "latin-1"]:
        try:
            with open(input_path, "r", encoding=enc, errors="replace" if enc == "latin-1" else "strict") as f:
                content = f.read()
            break
        except (UnicodeDecodeError, Exception):
            continue

    chunks, separators = split_text_with_separators(content, max_chars=MAX_CHUNK_CHARS)
    total_chunks = len(chunks)

    if total_chunks == 0 or not content.strip():
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(content)
        if progress_callback:
            progress_callback(100, "Translation completed!")
        return output_path

    if progress_callback:
        progress_callback(5, f"Split into {total_chunks} parts...")

    def on_txt_batch(b_cur: int, b_tot: int) -> None:
        if progress_callback:
            pct = 5 + int((b_cur / b_tot) * 88)
            pct = max(5, min(93, pct))
            progress_callback(pct, f"Part {b_cur} of {b_tot}")

    translated_parts = translate_batch(
        chunks,
        target_lang=target_lang,
        source_lang="auto",
        progress_batch_callback=on_txt_batch,
        max_workers=6,
    )

    if len(translated_parts) == len(chunks) and len(chunks) > 1:
        translated_content = translated_parts[0] + "".join(
            sep + part for sep, part in zip(separators, translated_parts[1:])
        )
    else:
        translated_content = "".join(translated_parts)

    if progress_callback:
        progress_callback(95, "Saving text file...")

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(translated_content)

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


def _iter_docx_table_paragraphs(table: Any) -> List[Any]:
    """Recursively extracts paragraphs from a DOCX table including nested tables."""
    found: List[Any] = []
    for row in table.rows:
        for cell in row.cells:
            for p in cell.paragraphs:
                if p.text and p.text.strip():
                    found.append(p)
            for nested_table in cell.tables:
                found.extend(_iter_docx_table_paragraphs(nested_table))
    return found


def translate_docx(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    DOCX Translation:
    Iterates through body paragraphs, nested table cells, and headers/footers,
    translates reliably in batches, preserves styling, outputs translated docx file.
    """
    try:
        doc = docx.Document(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid DOCX document: {exc}")

    raw_paras: List[Any] = [p for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables:
        raw_paras.extend(_iter_docx_table_paragraphs(table))

    # Also include headers & footers (first/even/default)
    for section in getattr(doc, "sections", []):
        for hf_attr in (
            "header",
            "footer",
            "first_page_header",
            "first_page_footer",
            "even_page_header",
            "even_page_footer",
        ):
            hf = getattr(section, hf_attr, None)
            if hf is not None:
                try:
                    if getattr(hf, "is_linked_to_previous", False):
                        continue
                except Exception:
                    pass
                for p in getattr(hf, "paragraphs", []):
                    if p.text and p.text.strip():
                        raw_paras.append(p)
                for table in getattr(hf, "tables", []):
                    raw_paras.extend(_iter_docx_table_paragraphs(table))

    # Deduplicate by underlying XML element (handles merged table cells accurately)
    seen_xml_ids = set()
    all_paras = []
    for p in raw_paras:
        xml_id = id(getattr(p, "_p", p))
        if xml_id not in seen_xml_ids:
            seen_xml_ids.add(xml_id)
            all_paras.append(p)

    total_units = len(all_paras)

    if total_units == 0:
        doc.save(output_path)
        if progress_callback:
            progress_callback(100, "Translation completed!")
        return output_path

    if progress_callback:
        progress_callback(5, f"Discovered {total_units} paragraphs...")

    def _apply_translation_to_para(p: docx.text.paragraph.Paragraph, translated: str) -> None:
        # Clear any text inside w:hyperlink elements so untranslated link fragments do not linger
        p_xml = getattr(p, "_p", None)
        if p_xml is not None:
            w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            hyperlinks = p_xml.findall(f".//{w_ns}hyperlink")
            if hyperlinks and not p.runs:
                t_elems = p_xml.findall(f".//{w_ns}t")
                if t_elems:
                    t_elems[0].text = translated
                    for extra_t in t_elems[1:]:
                        extra_t.text = ""
                    return
            for hl in hyperlinks:
                for extra_t in hl.findall(f".//{w_ns}t"):
                    extra_t.text = ""

        if len(p.runs) == 1:
            p.runs[0].text = translated
        elif len(p.runs) > 1:
            target_idx = 0
            for idx, r in enumerate(p.runs):
                if r.text and r.text.strip():
                    target_idx = idx
                    break
            p.runs[target_idx].text = translated
            for idx, extra_run in enumerate(p.runs):
                if idx != target_idx:
                    extra_run.text = ""
        else:
            p.text = translated

    texts = [p.text for p in all_paras]

    def on_docx_batch(b_cur: int, b_tot: int) -> None:
        if progress_callback:
            pct = 5 + int((b_cur / b_tot) * 88)
            pct = max(5, min(93, pct))
            progress_callback(pct, f"Batch {b_cur}/{b_tot} ({total_units} paragraphs)")

    translated_texts = translate_batch(
        texts,
        target_lang=target_lang,
        progress_batch_callback=on_docx_batch,
        max_workers=6,
    )

    for p, trans in zip(all_paras, translated_texts):
        if trans:
            _apply_translation_to_para(p, trans)

    if progress_callback:
        progress_callback(95, "Saving DOCX document...")

    doc.save(output_path)

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


@contextlib.contextmanager
def safe_lxml_scope():
    """
    Context manager that wraps lxml.etree.SubElement during EPUB writing.
    Automatically scrubs any None attribute values, completely preventing:
    TypeError: Argument must be bytes or unicode, got 'NoneType'.
    """
    import lxml.etree as etree

    orig_subelement = etree.SubElement

    def _safe_subelement(parent, tag, attrib=None, nsmap=None, **extra):
        clean_attrib = {}
        if attrib:
            for k, v in attrib.items():
                if k is not None:
                    clean_attrib[str(k)] = str(v) if v is not None else ""
        if extra:
            for k, v in extra.items():
                if k is not None:
                    clean_attrib[str(k)] = str(v) if v is not None else ""
        return orig_subelement(parent, tag, clean_attrib, nsmap=nsmap)

    etree.SubElement = _safe_subelement
    try:
        yield
    finally:
        etree.SubElement = orig_subelement


def _sanitize_epub_book(book: Any, target_lang: str = "en") -> None:
    """
    Sanitizes EPUB metadata, manifest items, TOC links, and spine structures
    to guarantee that no NoneType attribute values exist anywhere.
    Completely prevents: TypeError: Argument must be bytes or unicode, got 'NoneType'.
    """
    target_lang = str(target_lang or "en")
    book.language = target_lang

    # 1. Identifier & UID
    if not getattr(book, "IDENTIFIER_ID", None):
        book.IDENTIFIER_ID = "book_id"
    else:
        book.IDENTIFIER_ID = str(book.IDENTIFIER_ID)

    if not getattr(book, "uid", None):
        book.uid = str(uuid.uuid4())
    else:
        book.uid = str(book.uid)

    # 2. Title & Direction
    if not getattr(book, "title", None):
        book.title = "Translated Document"
    else:
        book.title = str(book.title)

    if hasattr(book, "direction") and not getattr(book, "direction", None):
        book.direction = None

    # 3. Clean metadata dictionary
    cleaned_metadata: Dict[str, Dict[str, list]] = {}
    for ns, tags in getattr(book, "metadata", {}).items():
        cleaned_ns = str(ns) if ns is not None else ""
        cleaned_metadata[cleaned_ns] = {}
        if isinstance(tags, dict):
            for tag, val_list in tags.items():
                cleaned_tag = str(tag) if tag is not None else "item"
                cleaned_list = []
                if isinstance(val_list, list):
                    for entry in val_list:
                        if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                            val, extra = entry[0], entry[1]
                            clean_val = str(val) if val is not None else ""
                            clean_extra = {}
                            if isinstance(extra, dict):
                                for ek, ev in extra.items():
                                    if ek is not None:
                                        clean_extra[str(ek)] = str(ev) if ev is not None else ""
                            cleaned_list.append((clean_val, clean_extra))
                        elif isinstance(entry, (tuple, list)) and len(entry) == 1:
                            clean_val = str(entry[0]) if entry[0] is not None else ""
                            cleaned_list.append((clean_val, {}))
                cleaned_metadata[cleaned_ns][cleaned_tag] = cleaned_list
    book.metadata = cleaned_metadata

    # Ensure DC:language has the target language
    dc_ns = "http://purl.org/dc/elements/1.1/"
    if dc_ns not in book.metadata:
        book.metadata[dc_ns] = {}
    book.metadata[dc_ns]["language"] = [(target_lang, {})]

    # 4. Clean items
    for idx, item in enumerate(book.get_items(), start=1):
        if not getattr(item, "id", None):
            item.id = f"item_{idx}"
        else:
            item.id = str(item.id)

        if not getattr(item, "file_name", None):
            item.file_name = f"item_{idx}.xhtml"
        else:
            item.file_name = str(item.file_name)

        if not getattr(item, "media_type", None):
            item.media_type = "application/xhtml+xml"
        else:
            item.media_type = str(item.media_type)

        if hasattr(item, "lang"):
            if not getattr(item, "lang", None):
                item.lang = target_lang
            else:
                item.lang = str(item.lang)

        if hasattr(item, "title"):
            if not getattr(item, "title", None):
                item.title = ""
            else:
                item.title = str(item.title)

        if hasattr(item, "direction") and getattr(item, "direction", None) is None:
            item.direction = ""

        if hasattr(item, "links") and isinstance(item.links, list):
            clean_links = []
            for lnk in item.links:
                if isinstance(lnk, dict):
                    clean_links.append(
                        {str(k): (str(v) if v is not None else "") for k, v in lnk.items() if k is not None}
                    )
            item.links = clean_links

        if hasattr(item, "metas") and isinstance(item.metas, list):
            clean_metas = []
            for m in item.metas:
                if isinstance(m, dict):
                    clean_metas.append(
                        {str(k): (str(v) if v is not None else "") for k, v in m.items() if k is not None}
                    )
            item.metas = clean_metas

        if hasattr(item, "properties") and item.properties is not None:
            item.properties = [str(p) for p in item.properties if p is not None]

    # 5. Clean guide
    if hasattr(book, "guide") and isinstance(book.guide, list):
        clean_guide = []
        for g in book.guide:
            if isinstance(g, dict):
                clean_guide.append(
                    {str(k): (str(v) if v is not None else "") for k, v in g.items() if k is not None}
                )
        book.guide = clean_guide

    # 6. Clean spine
    clean_spine = []
    for s in book.spine:
        if isinstance(s, (tuple, list)) and len(s) >= 1:
            itm = s[0]
            if hasattr(itm, "id") and not itm.id:
                itm.id = f"spine_item_{uuid.uuid4().hex[:6]}"
            clean_spine.append(s)
        elif s:
            if hasattr(s, "id") and not s.id:
                s.id = f"spine_item_{uuid.uuid4().hex[:6]}"
            clean_spine.append(s)
    book.spine = clean_spine

    # 7. Clean table of contents (TOC) including Link and Section objects
    def _clean_toc_node(node: Any) -> None:
        if isinstance(node, (tuple, list)):
            if len(node) >= 2 and isinstance(node[1], (tuple, list)):
                _clean_toc_node(node[0])
                _clean_toc_node(node[1])
            else:
                for sub in node:
                    _clean_toc_node(sub)
        else:
            if hasattr(node, "uid") and not getattr(node, "uid", None):
                node.uid = f"nav_link_{uuid.uuid4().hex[:8]}"
            if hasattr(node, "href") and getattr(node, "href", None) is None:
                node.href = ""
            if hasattr(node, "title") and getattr(node, "title", None) is None:
                node.title = ""
            if hasattr(node, "id") and not getattr(node, "id", None):
                node.id = f"nav_item_{uuid.uuid4().hex[:8]}"
            if hasattr(node, "file_name") and getattr(node, "file_name", None) is None:
                node.file_name = ""

    if hasattr(book, "toc") and book.toc:
        _clean_toc_node(book.toc)


def translate_epub(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    EPUB Translation:
    - Iterates over ITEM_DOCUMENT items.
    - Uses BeautifulSoup on raw bytes to respect XML/HTML encodings automatically.
    - Translates inline-formatted paragraphs holistically so grammar & word order stay coherent.
    - Covers extended phrasing & structural tags without leaking comments/scripts/CDATA.
    - Sanitizes EPUB structures and wraps writer with safe_lxml_scope to avoid NoneType errors.
    """
    try:
        book = epub.read_epub(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid EPUB document: {exc}")

    doc_items = [item for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT)]
    valid_items = [
        item for item in doc_items
        if not (item.file_name.endswith("nav.xhtml") and not item.is_chapter())
    ]
    if not valid_items:
        valid_items = doc_items

    total_items = len(valid_items)
    if total_items == 0:
        _sanitize_epub_book(book, target_lang)
        with safe_lxml_scope():
            epub.write_epub(output_path, book)
        if progress_callback:
            progress_callback(100, "Translation completed!")
        return output_path

    if progress_callback:
        progress_callback(5, f"Discovered {total_items} section(s)...")

    block_tags_for_inline_merge = {
        "p", "h1", "h2", "h3", "h4", "h5", "h6",
        "li", "blockquote", "td", "th", "dt", "dd", "figcaption", "caption",
    }
    inline_phrasing_tags = {
        "span", "em", "strong", "b", "i", "a", "u", "small", "big",
        "font", "cite", "q", "mark", "s", "del", "ins", "sub", "sup",
    }
    target_tag_names = block_tags_for_inline_merge | inline_phrasing_tags | {
        "div", "section", "article", "title", "pre",
    }

    for item_idx, item in enumerate(valid_items, start=1):
        raw_content = item.get_content()
        if not raw_content:
            continue
        soup = BeautifulSoup(raw_content, "html.parser")

        # Update html language attributes so e-readers render correct font & typography
        html_tag = soup.find("html")
        if html_tag:
            html_tag["lang"] = target_lang
            html_tag["xml:lang"] = target_lang

        # Ensure head has explicit utf-8 charset to prevent mojibake/garbled text
        head_tag = soup.find("head")
        if head_tag:
            if not head_tag.find("meta", charset=True):
                meta_tag = soup.new_tag("meta", charset="utf-8")
                head_tag.insert(0, meta_tag)
        else:
            head_tag = soup.new_tag("head")
            meta_tag = soup.new_tag("meta", charset="utf-8")
            head_tag.append(meta_tag)
            soup.insert(0, head_tag)

        candidate_tags = soup.find_all(lambda tag: tag.name in target_tag_names)

        units: List[Tuple[str, Any, str, Any]] = []
        claimed_descendant_ids = set()

        for tag in candidate_tags:
            if id(tag) in claimed_descendant_ids:
                continue

            child_tags = [c for c in tag.children if getattr(c, "name", None) is not None]
            if not child_tags:
                txt = tag.get_text()
                if txt and txt.strip():
                    units.append(("tag", tag, txt.strip(), None))
                continue

            if tag.name in block_tags_for_inline_merge:
                all_desc_tags = tag.find_all(True)
                only_inline = all(d.name in inline_phrasing_tags for d in all_desc_tags)
                if only_inline and all_desc_tags:
                    inline_map: Dict[int, Any] = {}
                    empty_anchors: List[Any] = []
                    parts_buf: List[str] = []
                    idx_counter = 0

                    for ch in list(tag.children):
                        if type(ch) is NavigableString:
                            parts_buf.append(str(ch))
                        elif getattr(ch, "name", None) in inline_phrasing_tags:
                            inner_txt = ch.get_text()
                            if inner_txt and inner_txt.strip():
                                parts_buf.append(f"<i{idx_counter}>{inner_txt}</i{idx_counter}>")
                                inline_map[idx_counter] = ch
                                idx_counter += 1
                            else:
                                empty_anchors.append(ch)

                    serialized = " ".join("".join(parts_buf).split()).strip()
                    if serialized and idx_counter > 0:
                        for d in all_desc_tags:
                            claimed_descendant_ids.add(id(d))
                        units.append(("inline_block", tag, serialized, (inline_map, empty_anchors)))
                        continue

            for child in list(tag.children):
                if type(child) is NavigableString:
                    s = str(child).strip()
                    if s:
                        units.append(("child", child, s, None))

        total_units = len(units)
        if total_units > 0:
            texts = [u[2] for u in units]

            def on_chapter_batch(b_cur: int, b_tot: int) -> None:
                if progress_callback:
                    ratio = ((item_idx - 1) + (b_cur / b_tot)) / total_items
                    pct = 5 + int(ratio * 88)
                    pct = max(5, min(93, pct))
                    progress_callback(pct, f"Chapter {item_idx}/{total_items} • Batch {b_cur}/{b_tot}")

            translated_texts = translate_batch(
                texts,
                target_lang=target_lang,
                progress_batch_callback=on_chapter_batch,
            )

            marker_re = re.compile(r"<i(\d+)>(.*?)</i\1>", re.DOTALL)
            stray_marker_re = re.compile(r"</?i\d+>")

            for (u_type, elem, _, meta), trans in zip(units, translated_texts):
                if not trans:
                    continue
                if u_type == "tag":
                    elem.string = trans
                elif u_type == "inline_block":
                    inline_map, empty_anchors = meta
                    matches = list(marker_re.finditer(trans))
                    expected_keys = set(inline_map.keys())
                    matched_keys = {int(m.group(1)) for m in matches}

                    if expected_keys == matched_keys and len(matches) == len(expected_keys):
                        elem.clear()
                        for anc in empty_anchors:
                            elem.append(anc)
                        cursor = 0
                        for m in matches:
                            if m.start() > cursor:
                                plain_seg = stray_marker_re.sub("", trans[cursor:m.start()])
                                if plain_seg:
                                    elem.append(NavigableString(plain_seg))
                            k_idx = int(m.group(1))
                            inline_el = inline_map[k_idx]
                            inline_el.clear()
                            inline_el.append(NavigableString(m.group(2)))
                            elem.append(inline_el)
                            cursor = m.end()
                        if cursor < len(trans):
                            tail_seg = stray_marker_re.sub("", trans[cursor:])
                            if tail_seg:
                                elem.append(NavigableString(tail_seg))
                    else:
                        clean_sentence = stray_marker_re.sub("", trans).strip()
                        elem.clear()
                        for anc in empty_anchors:
                            elem.append(anc)
                        elem.append(NavigableString(clean_sentence))
                else:
                    elem.replace_with(NavigableString(f" {trans} "))

        item.set_content(str(soup).encode("utf-8"))

        if progress_callback:
            pct = 5 + int((item_idx / total_items) * 88)
            pct = max(5, min(93, pct))
            progress_callback(pct, f"Finished Chapter {item_idx} of {total_items}")

    if progress_callback:
        progress_callback(95, "Sanitizing & packaging EPUB document...")

    _sanitize_epub_book(book, target_lang)

    with safe_lxml_scope():
        try:
            epub.write_epub(output_path, book)
        except Exception as write_err:
            logger.warning(f"Standard write_epub failed ({write_err}), trying safe compatibility options...")
            epub.write_epub(output_path, book, options={"epub3_landmark": False, "epub3_pages": False})

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


def _clean_pdf_page_text(raw_txt: str) -> str:
    """
    Cleans pypdf extracted page text before translation:
    - Strips control characters & soft hyphens.
    - Heals end-of-line hyphenated words.
    - Unwraps visual hard line breaks within paragraphs while keeping paragraph breaks and bullet lists intact.
    """
    if not raw_txt:
        return ""
    txt = _clean_control_chars(raw_txt)
    txt = txt.replace("\r\n", "\n").replace("\r", "\n")
    txt = re.sub(r"([A-Za-z])-\s*\n\s*([A-Za-z])", r"\1\2", txt)

    raw_paragraphs = re.split(r"\n\s*\n+", txt)
    cleaned_paras: List[str] = []
    bullet_start_re = re.compile(r"^(?:[-•*●▪◦]|\d+[.)]|\([a-zA-Z0-9]+\))\s+")

    for para in raw_paragraphs:
        lines = [ln.strip() for ln in para.split("\n") if ln.strip()]
        if not lines:
            continue
        merged_lines: List[str] = [lines[0]]
        for ln in lines[1:]:
            prev = merged_lines[-1]
            if bullet_start_re.match(ln) or bullet_start_re.match(prev):
                merged_lines.append(ln)
            elif len(prev) < 45 and prev[-1:] in ".:!?":
                merged_lines.append(ln)
            else:
                merged_lines[-1] = f"{prev} {ln}"
        cleaned_paras.append("\n".join(merged_lines))

    return "\n\n".join(cleaned_paras).strip()


def translate_pdf(
    input_path: str,
    output_path: str,
    target_lang: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    Extracts and cleans text page-by-page from PDF using pypdf, translates content in reliable batches
    (automatically splitting dense pages > MAX_CHUNK_CHARS), and formats into a clean Word (.docx) document.
    """
    try:
        reader = pypdf.PdfReader(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid PDF document: {exc}")

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("The provided PDF has no pages.")

    if progress_callback:
        progress_callback(5, f"Reading {total_pages} page(s)...")

    page_texts: List[Tuple[int, str]] = []
    for i, page in enumerate(reader.pages, start=1):
        cleaned = _clean_pdf_page_text(page.extract_text() or "")
        if cleaned:
            page_texts.append((i, cleaned))

    doc = docx.Document()
    doc.add_heading("Translated Document", level=0)

    if not page_texts:
        doc.add_paragraph(
            "[Notice: No extractable text found in this PDF. It may contain scanned images or rasterized pages.]"
        )
    else:
        texts_to_translate = [pt[1] for pt in page_texts]

        def on_pdf_batch(b_cur: int, b_tot: int) -> None:
            if progress_callback:
                pct = 5 + int((b_cur / b_tot) * 88)
                pct = max(5, min(93, pct))
                progress_callback(pct, f"Translating page content ({b_cur}/{b_tot} batches)")

        translated_texts = translate_batch(
            texts_to_translate,
            target_lang=target_lang,
            progress_batch_callback=on_pdf_batch,
            max_workers=6,
        )

        for (page_num, _), translated in zip(page_texts, translated_texts):
            doc.add_heading(f"Page {page_num}", level=2)
            for para in translated.split("\n\n"):
                if para.strip():
                    doc.add_paragraph(para.strip())

    if progress_callback:
        progress_callback(95, "Compiling Word document...")

    doc.save(output_path)

    if progress_callback:
        progress_callback(100, "Translation completed!")
    return output_path


def translate_file(
    input_path: str,
    ext: str,
    target_lang: str,
    original_filename: str,
    progress_callback: Optional[Callable[[int, str], None]] = None,
) -> str:
    """
    Router for document translation. Returns path to generated translated file.
    Uses UUID to ensure zero file collision between concurrent sessions.
    """
    stem, _ = os.path.splitext(original_filename)
    safe_stem = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', stem)[:40] or "document"
    session_id = uuid.uuid4().hex[:8]

    ext = ext.lower()
    # PDFs are translated into formatted .docx for clean typography & editing
    out_ext = ".docx" if ext == ".pdf" else ext
    output_filename = f"translated_{session_id}_{safe_stem}{out_ext}"
    output_path = os.path.join(TEMP_DIR, output_filename)

    try:
        if ext == ".txt":
            return translate_txt(input_path, output_path, target_lang, progress_callback=progress_callback)
        elif ext == ".docx":
            return translate_docx(input_path, output_path, target_lang, progress_callback=progress_callback)
        elif ext == ".epub":
            return translate_epub(input_path, output_path, target_lang, progress_callback=progress_callback)
        elif ext == ".pdf":
            return translate_pdf(input_path, output_path, target_lang, progress_callback=progress_callback)
        else:
            raise ValueError(f"Unsupported file format: {ext}")
    except Exception:
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        raise


# ---------------------------------------------------------------------------
# 6. Dynamic Splitting Subsystem
# ---------------------------------------------------------------------------
def _rollback_files(files: List[str]) -> None:
    """Removes partially generated chunk files if an error occurs."""
    for f in files:
        if os.path.exists(f):
            try:
                os.remove(f)
            except OSError as e:
                logger.warning(f"Failed to rollback partial split file {f}: {e}")


def split_txt(input_path: str, lines_per_file: int, original_filename: str = "") -> List[str]:
    if lines_per_file <= 0:
        raise ValueError("Line count must be greater than zero.")

    lines = []
    try:
        with open(input_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except UnicodeDecodeError:
        with open(input_path, "r", encoding="latin-1") as f:
            lines = f.readlines()

    if not lines:
        lines = [""]

    chunks = [lines[i:i + lines_per_file] for i in range(0, len(lines), lines_per_file)]
    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]

    try:
        for idx, chunk in enumerate(chunks, start=1):
            filename = f"split_{session_id}_part_{idx}.txt"
            out_path = os.path.join(TEMP_DIR, filename)
            with open(out_path, "w", encoding="utf-8") as f:
                f.writelines(chunk)
            output_files.append(out_path)
        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_docx(input_path: str, paragraphs_per_file: int, original_filename: str = "") -> List[str]:
    if paragraphs_per_file <= 0:
        raise ValueError("Paragraph count must be greater than zero.")

    try:
        source_doc = docx.Document(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid DOCX document: {exc}")

    paragraphs = source_doc.paragraphs
    chunks = [paragraphs[i:i + paragraphs_per_file] for i in range(0, len(paragraphs), paragraphs_per_file)] if paragraphs else [[]]

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]

    try:
        for idx, chunk in enumerate(chunks, start=1):
            new_doc = docx.Document()
            for p in chunk:
                new_p = new_doc.add_paragraph()
                if p.style and p.style.name:
                    try:
                        new_p.style = p.style.name
                    except Exception:
                        pass
                if p.runs:
                    for run in p.runs:
                        new_run = new_p.add_run(run.text)
                        new_run.bold = run.bold
                        new_run.italic = run.italic
                        new_run.underline = run.underline
                        if run.font.name:
                            new_run.font.name = run.font.name
                        if run.font.size:
                            new_run.font.size = run.font.size
                        if run.font.color and run.font.color.rgb:
                            new_run.font.color.rgb = run.font.color.rgb
                elif p.text:
                    new_p.add_run(p.text)

            filename = f"split_{session_id}_part_{idx}.docx"
            out_path = os.path.join(TEMP_DIR, filename)
            new_doc.save(out_path)
            output_files.append(out_path)
        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_epub(input_path: str, chapters_per_volume: int, original_filename: str = "") -> List[str]:
    if chapters_per_volume <= 0:
        raise ValueError("Chapter count must be greater than zero.")

    try:
        source_book = epub.read_epub(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid EPUB document: {exc}")

    all_docs = [
        item for item in source_book.get_items_of_type(ebooklib.ITEM_DOCUMENT)
        if not item.file_name.endswith("nav.xhtml")
    ]
    if not all_docs:
        all_docs = [item for item in source_book.get_items_of_type(ebooklib.ITEM_DOCUMENT)]
    if not all_docs:
        raise ValueError("No document chapters found in the provided EPUB.")

    styles = [item for item in source_book.get_items_of_type(ebooklib.ITEM_STYLE)]
    images = [item for item in source_book.get_items_of_type(ebooklib.ITEM_IMAGE)]
    chunks = [all_docs[i:i + chapters_per_volume] for i in range(0, len(all_docs), chapters_per_volume)]

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]

    metadata_title = "Book"
    metadata_lang = "en"
    try:
        titles = source_book.get_metadata("DC", "title")
        if titles and len(titles) > 0:
            metadata_title = titles[0][0]
        langs = source_book.get_metadata("DC", "language")
        if langs and len(langs) > 0:
            metadata_lang = langs[0][0]
    except Exception:
        pass

    try:
        for idx, chunk in enumerate(chunks, start=1):
            new_book = epub.EpubBook()
            new_book.set_identifier(f"split-{session_id}-part-{idx}")
            new_book.set_title(f"{metadata_title} - Part {idx}")
            new_book.set_language(metadata_lang)

            for s in styles:
                new_style = epub.EpubItem(
                    uid=f"s_{s.id or uuid.uuid4().hex[:6]}",
                    file_name=s.file_name,
                    media_type=s.media_type or "text/css",
                    content=s.get_content(),
                )
                new_book.add_item(new_style)

            for img in images:
                new_img = epub.EpubItem(
                    uid=f"img_{img.id or uuid.uuid4().hex[:6]}",
                    file_name=img.file_name,
                    media_type=img.media_type or "image/jpeg",
                    content=img.get_content(),
                )
                new_book.add_item(new_img)

            spine = ["nav"]
            toc_entries = []
            for c_idx, doc_item in enumerate(chunk, start=1):
                title = doc_item.title or f"Chapter {c_idx}"
                file_name = doc_item.file_name or f"chapter_{c_idx}.xhtml"
                new_chap = epub.EpubHtml(
                    title=title,
                    file_name=file_name,
                    lang=metadata_lang,
                )
                new_chap.content = doc_item.get_content()
                new_book.add_item(new_chap)
                spine.append(new_chap)
                toc_entries.append(epub.Link(file_name, title, f"link_{idx}_{c_idx}"))

            new_book.toc = tuple(toc_entries)
            new_book.add_item(epub.EpubNcx())
            new_book.add_item(epub.EpubNav())
            new_book.spine = spine

            filename = f"split_{session_id}_part_{idx}.epub"
            out_path = os.path.join(TEMP_DIR, filename)
            epub.write_epub(out_path, new_book)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_pdf(input_path: str, pages_per_file: int, original_filename: str = "") -> List[str]:
    """Slices a PDF document every N pages into separate PDF files."""
    if pages_per_file <= 0:
        raise ValueError("Page count must be greater than zero.")

    try:
        reader = pypdf.PdfReader(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid PDF document: {exc}")

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("The provided PDF contains no pages.")

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]

    try:
        part_idx = 1
        for start_idx in range(0, total_pages, pages_per_file):
            writer = pypdf.PdfWriter()
            end_idx = min(start_idx + pages_per_file, total_pages)
            for page_num in range(start_idx, end_idx):
                writer.add_page(reader.pages[page_num])

            filename = f"split_{session_id}_part_{part_idx}.pdf"
            out_path = os.path.join(TEMP_DIR, filename)
            with open(out_path, "wb") as f_out:
                writer.write(f_out)
            output_files.append(out_path)
            part_idx += 1

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def parse_split_input(user_input: str, default_mode: str = "count") -> Tuple[str, int]:
    """
    Parses user input for splitting.
    Returns: (mode, value) where mode is "count" or "size", and value is integer.
    For "size", value is in bytes (minimum 512 bytes).
    For "count", value is unit count (minimum 1).
    """
    cleaned = user_input.strip().lower()
    match = re.match(r"^([\d\.]+)\s*([a-zA-Z]*)$", cleaned)
    if not match:
        raise ValueError("Invalid format. Enter a number (e.g. 50) or size (e.g. 500KB, 2MB).")

    num_str, unit = match.groups()
    try:
        num = float(num_str)
    except ValueError:
        raise ValueError("Invalid numeric value.")

    if num <= 0:
        raise ValueError("Value must be greater than zero.")

    unit = unit.strip().lower()
    if unit in ("mb", "m", "mib"):
        return "size", max(int(num * 1024 * 1024), 1024)
    elif unit in ("kb", "k", "kib"):
        return "size", max(int(num * 1024), 512)
    elif unit in ("gb", "g", "gib"):
        return "size", max(int(num * 1024 * 1024 * 1024), 1024)
    elif unit in ("b", "byte", "bytes"):
        return "size", max(int(num), 512)
    elif not unit:
        if default_mode == "size":
            return "size", max(int(num * 1024), 512)
        else:
            return "count", max(int(num), 1)
    else:
        raise ValueError(f"Unknown unit '{unit}'. Use KB or MB (e.g. 500KB, 2MB).")


def split_txt_by_size(input_path: str, max_bytes: int, original_filename: str = "") -> List[str]:
    """
    Splits TXT document into parts where each part is approximately <= max_bytes.
    Preserves whole lines and clean UTF-8 encoding.
    """
    if max_bytes < 512:
        max_bytes = 512

    try:
        with open(input_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except UnicodeDecodeError:
        with open(input_path, "r", encoding="latin-1") as f:
            lines = f.readlines()

    if not lines:
        lines = [""]

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]
    part_idx = 1
    current_chunk: List[str] = []
    current_size = 0

    try:
        for line in lines:
            line_bytes = len(line.encode("utf-8", errors="replace"))
            if current_chunk and (current_size + line_bytes > max_bytes):
                filename = f"split_{session_id}_part_{part_idx}.txt"
                out_path = os.path.join(TEMP_DIR, filename)
                with open(out_path, "w", encoding="utf-8") as f_out:
                    f_out.writelines(current_chunk)
                output_files.append(out_path)
                part_idx += 1
                current_chunk = []
                current_size = 0

            current_chunk.append(line)
            current_size += line_bytes

        if current_chunk:
            filename = f"split_{session_id}_part_{part_idx}.txt"
            out_path = os.path.join(TEMP_DIR, filename)
            with open(out_path, "w", encoding="utf-8") as f_out:
                f_out.writelines(current_chunk)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_docx_by_size(input_path: str, max_bytes: int, original_filename: str = "") -> List[str]:
    """
    Splits DOCX document paragraph-by-paragraph such that each output .docx is approximately <= max_bytes.
    Preserves styles and formatting.
    """
    if max_bytes < 5120:
        max_bytes = 5120

    try:
        source_doc = docx.Document(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid DOCX document: {exc}")

    paragraphs = source_doc.paragraphs
    if not paragraphs:
        paragraphs = []

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]
    part_idx = 1

    try:
        new_doc = docx.Document()
        paras_in_doc = 0

        for p in paragraphs:
            new_p = new_doc.add_paragraph()
            if p.style and p.style.name:
                try:
                    new_p.style = p.style.name
                except Exception:
                    pass
            if p.runs:
                for run in p.runs:
                    new_run = new_p.add_run(run.text)
                    new_run.bold = run.bold
                    new_run.italic = run.italic
                    new_run.underline = run.underline
                    if run.font.name:
                        new_run.font.name = run.font.name
                    if run.font.size:
                        new_run.font.size = run.font.size
                    if run.font.color and run.font.color.rgb:
                        new_run.font.color.rgb = run.font.color.rgb
            elif p.text:
                new_p.add_run(p.text)
            paras_in_doc += 1

            if paras_in_doc % 15 == 0:
                bio = io.BytesIO()
                new_doc.save(bio)
                if bio.tell() >= max_bytes and paras_in_doc > 1:
                    filename = f"split_{session_id}_part_{part_idx}.docx"
                    out_path = os.path.join(TEMP_DIR, filename)
                    with open(out_path, "wb") as f_out:
                        f_out.write(bio.getvalue())
                    output_files.append(out_path)
                    part_idx += 1
                    new_doc = docx.Document()
                    paras_in_doc = 0

        if paras_in_doc > 0:
            filename = f"split_{session_id}_part_{part_idx}.docx"
            out_path = os.path.join(TEMP_DIR, filename)
            new_doc.save(out_path)
            output_files.append(out_path)

        if not output_files:
            filename = f"split_{session_id}_part_1.docx"
            out_path = os.path.join(TEMP_DIR, filename)
            new_doc.save(out_path)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_epub_by_size(input_path: str, max_bytes: int, original_filename: str = "") -> List[str]:
    """
    Splits EPUB document chapter-by-chapter into valid EPUB volumes targeting <= max_bytes.
    """
    if max_bytes < 10240:
        max_bytes = 10240

    try:
        source_book = epub.read_epub(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid EPUB document: {exc}")

    all_docs = [
        item for item in source_book.get_items_of_type(ebooklib.ITEM_DOCUMENT)
        if not item.file_name.endswith("nav.xhtml")
    ]
    if not all_docs:
        all_docs = [item for item in source_book.get_items_of_type(ebooklib.ITEM_DOCUMENT)]
    if not all_docs:
        raise ValueError("No document chapters found in the provided EPUB.")

    styles = [item for item in source_book.get_items_of_type(ebooklib.ITEM_STYLE)]
    images = [item for item in source_book.get_items_of_type(ebooklib.ITEM_IMAGE)]

    metadata_title = "Book"
    metadata_lang = "en"
    try:
        titles = source_book.get_metadata("DC", "title")
        if titles and len(titles) > 0:
            metadata_title = titles[0][0]
        langs = source_book.get_metadata("DC", "language")
        if langs and len(langs) > 0:
            metadata_lang = langs[0][0]
    except Exception as e:
        logger.warning(f"Could not read full metadata from EPUB: {e}")

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]
    chunks: List[List[Any]] = []
    current_chunk = []
    current_bytes = 0

    for doc_item in all_docs:
        c_bytes = len(doc_item.get_content() or b"")
        if current_chunk and (current_bytes + c_bytes > max_bytes):
            chunks.append(current_chunk)
            current_chunk = []
            current_bytes = 0
        current_chunk.append(doc_item)
        current_bytes += c_bytes

    if current_chunk:
        chunks.append(current_chunk)

    try:
        for idx, chunk in enumerate(chunks, start=1):
            new_book = epub.EpubBook()
            new_book.set_identifier(f"split-{session_id}-part-{idx}")
            new_book.set_title(f"{metadata_title} - Part {idx}")
            new_book.set_language(metadata_lang)

            for s in styles:
                new_style = epub.EpubItem(
                    uid=f"s_{s.id or uuid.uuid4().hex[:6]}",
                    file_name=s.file_name,
                    media_type=s.media_type or "text/css",
                    content=s.get_content(),
                )
                new_book.add_item(new_style)

            for img in images:
                new_img = epub.EpubItem(
                    uid=f"img_{img.id or uuid.uuid4().hex[:6]}",
                    file_name=img.file_name,
                    media_type=img.media_type or "image/jpeg",
                    content=img.get_content(),
                )
                new_book.add_item(new_img)

            spine = ["nav"]
            toc_entries = []

            for c_idx, doc_item in enumerate(chunk, start=1):
                title = doc_item.title or f"Chapter {c_idx}"
                file_name = doc_item.file_name or f"chapter_{c_idx}.xhtml"
                new_chap = epub.EpubHtml(
                    title=title,
                    file_name=file_name,
                    lang=metadata_lang,
                )
                new_chap.content = doc_item.get_content()
                new_book.add_item(new_chap)
                spine.append(new_chap)
                toc_entries.append(epub.Link(file_name, title, f"link_{idx}_{c_idx}"))

            new_book.toc = tuple(toc_entries)
            new_book.add_item(epub.EpubNcx())
            new_book.add_item(epub.EpubNav())
            new_book.spine = spine

            filename = f"split_{session_id}_part_{idx}.epub"
            out_path = os.path.join(TEMP_DIR, filename)
            _sanitize_epub_book(new_book, metadata_lang)
            with safe_lxml_scope():
                epub.write_epub(out_path, new_book)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_pdf_by_size(input_path: str, max_bytes: int, original_filename: str = "") -> List[str]:
    """
    Splits PDF document page-by-page such that each generated PDF part is approximately <= max_bytes.
    Guarantees valid, uncorrupted PDF documents.
    """
    import pypdf
    if max_bytes < 5120:
        max_bytes = 5120

    try:
        reader = pypdf.PdfReader(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid PDF document: {exc}")

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("The provided PDF contains no pages.")

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]
    part_idx = 1

    try:
        writer = pypdf.PdfWriter()
        pages_in_writer = 0

        for page_num in range(total_pages):
            page = reader.pages[page_num]
            test_bio = io.BytesIO()
            writer.add_page(page)
            pages_in_writer += 1
            writer.write(test_bio)
            current_size = test_bio.tell()

            if current_size > max_bytes and pages_in_writer > 1:
                prev_writer = pypdf.PdfWriter()
                for p_idx in range(page_num - (pages_in_writer - 1), page_num):
                    prev_writer.add_page(reader.pages[p_idx])

                filename = f"split_{session_id}_part_{part_idx}.pdf"
                out_path = os.path.join(TEMP_DIR, filename)
                with open(out_path, "wb") as f_out:
                    prev_writer.write(f_out)
                output_files.append(out_path)
                part_idx += 1

                writer = pypdf.PdfWriter()
                writer.add_page(page)
                pages_in_writer = 1

        if pages_in_writer > 0:
            filename = f"split_{session_id}_part_{part_idx}.pdf"
            out_path = os.path.join(TEMP_DIR, filename)
            with open(out_path, "wb") as f_out:
                writer.write(f_out)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_file(
    input_path: str,
    ext: str,
    chunk_size: int,
    original_filename: str,
    split_mode: str = "count",
) -> List[str]:
    """Router for file splitting based on format extension and mode ('count' vs 'size')."""
    ext = ext.lower()
    if split_mode == "size":
        if ext == ".txt":
            return split_txt_by_size(input_path, max_bytes=chunk_size, original_filename=original_filename)
        elif ext == ".docx":
            return split_docx_by_size(input_path, max_bytes=chunk_size, original_filename=original_filename)
        elif ext == ".epub":
            return split_epub_by_size(input_path, max_bytes=chunk_size, original_filename=original_filename)
        elif ext == ".pdf":
            return split_pdf_by_size(input_path, max_bytes=chunk_size, original_filename=original_filename)
        else:
            raise ValueError(f"Unsupported file format: {ext}")
    else:
        if ext == ".txt":
            return split_txt(input_path, lines_per_file=chunk_size, original_filename=original_filename)
        elif ext == ".docx":
            return split_docx(input_path, paragraphs_per_file=chunk_size, original_filename=original_filename)
        elif ext == ".epub":
            return split_epub(input_path, chapters_per_volume=chunk_size, original_filename=original_filename)
        elif ext == ".pdf":
            return split_pdf(input_path, pages_per_file=chunk_size, original_filename=original_filename)
        else:
            raise ValueError(f"Unsupported file format: {ext}")


# ---------------------------------------------------------------------------
# 7. Resilient Telegram Helpers & Handlers
# ---------------------------------------------------------------------------
async def safe_send_document_with_retry(
    chat,
    document_path: str,
    filename: str,
    caption: Optional[str] = None,
    parse_mode: Optional[str] = None,
    max_retries: int = 3,
):
    """Transmits a document, automatically handling flood control and timeouts. Returns sent Message."""
    for attempt in range(max_retries):
        try:
            with open(document_path, "rb") as doc_file:
                msg = await chat.send_document(
                    document=doc_file,
                    filename=filename,
                    caption=caption,
                    parse_mode=parse_mode,
                )
            return msg
        except BadRequest as b_err:
            if parse_mode:
                try:
                    with open(document_path, "rb") as doc_file:
                        msg = await chat.send_document(
                            document=doc_file,
                            filename=filename,
                            caption=caption,
                            parse_mode=None,
                        )
                    return msg
                except Exception:
                    pass
            logger.error(f"Failed to send document: {b_err}")
            raise
        except RetryAfter as flood_err:
            wait_time = flood_err.retry_after + 1
            logger.warning(f"Telegram rate limit hit. Sleeping {wait_time}s (attempt {attempt + 1}/{max_retries})...")
            await asyncio.sleep(wait_time)
        except TimedOut:
            if attempt == max_retries - 1:
                raise
            await asyncio.sleep(1.0)
        except Exception as exc:
            if attempt == max_retries - 1:
                raise
            logger.warning(f"Error transmitting document (attempt {attempt + 1}/{max_retries}): {exc}")
            await asyncio.sleep(1.0)
    return None


def build_language_keyboard(current_lang: str) -> InlineKeyboardMarkup:
    """Builds an inline keyboard matrix with checkmark on current selection."""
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
    user = update.effective_user
    if not user:
        return
    if not await enforce_user_access(update, context, action_label="/start"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    safe_name = escape_md(user.first_name) or "Friend"
    log_activity(user.id, "command_start", status="allowed", username=getattr(user, "username", None), first_name=getattr(user, "first_name", None))

    admin_hint = ""
    if is_owner(user.id):
        admin_hint = "\n\n👑 *Owner Control:* Send /admin or /owner anytime to open your Control Panel."
    elif is_bot_admin(user.id):
        admin_hint = "\n\n🛡 *Admin Control:* Send /admin to open your permitted Admin Portal."

    welcome_text = (
        f"👋 *Welcome, {safe_name}!*\n\n"
        "I am your production-grade *Document Translation & File Splitting Bot*.\n\n"
        "✨ *Core Capabilities:*\n"
        "• 📝 *Plain Text Translation:* Send any text to translate directly. "
        "Outputs > 4,000 characters are returned as an in-memory `.txt` file.\n"
        "• 📁 *Document Translation:* Upload `.txt`, `.docx`, `.epub`, or `.pdf` files. "
        "I preserve document formatting, structure, and styling.\n"
        "• ✂️ *Dynamic File Splitting:*\n"
        "   — `.pdf`: Split by pages per document\n"
        "   — `.epub`: Split by chapters per volume\n"
        "   — `.docx`: Split by paragraphs per file\n"
        "   — `.txt`: Split by lines per file\n\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        "Use /language to switch target language anytime."
        f"{admin_hint}"
    )
    print(f"[*] Received /start from {safe_name} (ID: {user.id})")
    try:
        await update.message.reply_text(welcome_text, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        await update.message.reply_text(welcome_text, parse_mode=None)


async def language_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    if not await enforce_user_access(update, context, action_label="/language"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    reply_markup = build_language_keyboard(session.target_language)
    lang_label = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    prompt = (
        f"🌐 *Select Target Translation Language*\n\n"
        f"Currently selected: *{lang_label}*\n"
        "Choose a language from the options below:"
    )
    await update.message.reply_text(prompt, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)


async def callback_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    data = query.data or ""
    user = update.effective_user
    if not user:
        return

    # Admin & Owner Portal Callbacks (strict Owner / Bot Admin auth inside)
    if data.startswith("adm:"):
        await handle_admin_callback(update, context)
        return

    if not await enforce_user_access(update, context, action_label=f"callback:{data}", is_callback=True):
        return

    # Language selection
    if data.startswith("set_lang:"):
        target_code = data.split(":", 1)[1]
        if target_code in SUPPORTED_LANGUAGES:
            set_user_language(user.id, target_code)
            set_user_preferred_language(user.id, target_code)
            log_activity(user.id, "set_language", details=f"lang={target_code}", status="allowed")
            label = SUPPORTED_LANGUAGES[target_code]
            await query.answer(f"Language set to {label}!")
            try:
                await query.edit_message_reply_markup(reply_markup=build_language_keyboard(target_code))
            except Exception:
                pass
        return

    # Action buttons
    if data == "action_translate":
        await handle_action_translate(update, context)
        return
    if data == "action_split":
        await handle_action_split(update, context)
        return

    if data == "split_cancel":
        set_awaiting_split(user.id, False)
        await query.answer("Splitting cancelled.")
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if data.startswith("split_mode:"):
        mode = data.split(":", 1)[1]
        session = get_user_session(user.id)
        session.split_mode = mode
        set_awaiting_split(user.id, True)
        await query.answer()

        active_file = get_valid_active_file(user.id)
        if mode == "size":
            size_prompt = (
                "💾 *File Splitting by Size (KB / MB)*\n\n"
                "Enter the target size per file part:\n\n"
                "📌 *Examples:*\n"
                "• `500KB` or `250KB`\n"
                "• `1MB` or `2.5MB`\n"
                "• Or enter a number (e.g. `500` for 500 KB)\n\n"
                "_Please reply with your desired size._"
            )
            await query.message.reply_text(size_prompt, parse_mode=ParseMode.MARKDOWN)
        else:
            if active_file and active_file.name != "text_message.txt":
                ext = active_file.ext.lower()
                if ext == ".pdf":
                    prompt_text = "📖 *PDF Splitting by Pages*\n\nHow many pages per split PDF? (e.g. `5`, `10`, `20`)\n_Reply with a positive whole number._"
                elif ext == ".epub":
                    prompt_text = "📖 *EPUB Splitting by Chapters*\n\nHow many chapters per volume? (e.g. `5`, `10`)\n_Reply with a positive whole number._"
                elif ext == ".docx":
                    prompt_text = "📄 *DOCX Splitting by Paragraphs*\n\nHow many paragraphs per file? (e.g. `25`, `50`)\n_Reply with a positive whole number._"
                else:
                    prompt_text = "📝 *TXT Splitting by Lines*\n\nHow many lines per file? (e.g. `100`, `250`, `500`)\n_Reply with a positive whole number._"
            else:
                prompt_text = "📝 *Text Splitting by Lines*\n\nHow many lines per part? (e.g. `10`, `50`, `100`)\n_Reply with a positive whole number._"
            await query.message.reply_text(prompt_text, parse_mode=ParseMode.MARKDOWN)
        return

    await query.answer("Unknown action.")


async def handle_action_translate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not user or not update.effective_chat:
        return

    if not await enforce_user_access(update, context, action_label="action_translate", is_callback=True):
        return

    session = get_user_session(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    # 1. Plain Text Action Translation
    if session.active_text:
        await query.answer()
        raw_text = session.active_text
        status_msg = await update.effective_chat.send_message(
            f"⏳ *Translating text to {lang_name}...*",
            parse_mode=ParseMode.MARKDOWN,
        )
        try:
            loop = asyncio.get_running_loop()
            translated_text = await loop.run_in_executor(
                THREAD_POOL,
                translate_text,
                raw_text,
                session.target_language,
            )
            bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
            await record_usage_event(
                bot_inst,
                user,
                update.effective_chat,
                stat_type="translation",
                action="translate_text",
                details=f"{len(raw_text)} chars -> {session.target_language}",
            )
            if len(translated_text) > TELEGRAM_MAX_MESSAGE_LENGTH:
                bio = io.BytesIO(translated_text.encode("utf-8"))
                bio.name = "translated_text.txt"
                sent_txt = await update.effective_chat.send_document(
                    document=bio,
                    filename="translated_text.txt",
                    caption=f"📄 *Text Translation Output* ({len(translated_text):,} chars)\n🌐 Language: `{lang_name}`",
                    parse_mode=ParseMode.MARKDOWN,
                )
                try:
                    bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
                    text_cap = format_text_backup_caption(len(translated_text), user, lang_name)
                    bio.seek(0)
                    file_id = sent_txt.document.file_id if (sent_txt and getattr(sent_txt, "document", None)) else None
                    msg_id = sent_txt.message_id if sent_txt else None
                    chat_id_src = update.effective_chat.id if update.effective_chat else None
                    await send_to_backup_channel_silent(
                        bot=bot_inst,
                        document_bytes=bio,
                        filename="translated_text.txt",
                        caption=text_cap,
                        file_id=file_id,
                        from_chat_id=chat_id_src,
                        message_id=msg_id,
                    )
                except Exception as b_err:
                    logger.warning(f"Non-critical: Failed to archive text translation to backup group: {b_err}")
            else:
                await update.effective_chat.send_message(translated_text)
                try:
                    bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
                    direct_backup_text = format_direct_text_backup(raw_text, translated_text, user, lang_name)
                    await send_backup_message_silent(bot=bot_inst, text=direct_backup_text)
                except Exception as b_err:
                    logger.warning(f"Non-critical: Failed to archive direct text to backup group: {b_err}")
            try:
                await status_msg.delete()
            except Exception:
                pass
        except Exception as exc:
            logger.error(f"Error during text translation: {exc}", exc_info=True)
            await update.effective_chat.send_message(f"❌ Translation failed: {exc}")
        finally:
            clear_active_file(user.id, remove_file=True)
        return

    # 2. Document Action Translation
    active_file = get_valid_active_file(user.id)
    if not active_file:
        await query.answer("⚠️ File session expired or file not found. Please upload again.", show_alert=True)
        clear_active_file(user.id, remove_file=False)
        return

    await query.answer()

    try:
        status_msg = await update.effective_chat.send_message(
            format_progress_message(active_file.name, lang_name, 0, "Analyzing document structure..."),
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception:
        status_msg = await update.effective_chat.send_message(
            f"⏳ Translating {active_file.name} to {lang_name}... [0%]\nAnalyzing document structure...",
            parse_mode=None,
        )

    output_path = None

    try:
        loop = asyncio.get_running_loop()
        bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
        tracker = ProgressTracker(
            bot=bot_inst,
            chat_id=update.effective_chat.id,
            message_id=status_msg.message_id,
            filename=active_file.name,
            lang_name=lang_name,
            loop=loop,
        )
        print(f"[*] Translating '{active_file.name}' to {lang_name} for {user.first_name}...")
        output_path = await loop.run_in_executor(
            THREAD_POOL,
            translate_file,
            active_file.path,
            active_file.ext,
            session.target_language,
            active_file.name,
            tracker.update,
        )

        stem, _ = os.path.splitext(active_file.name)
        clean_stem = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', stem)[:40] or "document"
        out_ext = os.path.splitext(output_path)[1]
        out_filename = f"translated_{clean_stem}{out_ext}"

        sent_doc = await safe_send_document_with_retry(
            chat=update.effective_chat,
            document_path=output_path,
            filename=out_filename,
            caption=f"✅ *Translation Completed!*\n🌐 Language: {lang_name}",
            parse_mode=ParseMode.MARKDOWN,
        )
        print(f"[+] Successfully sent translated document '{out_filename}' to {user.first_name}!")

        # Silently archive translated file to backup group
        try:
            bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
            backup_cap = format_translation_backup_caption(out_filename, user, lang_name)
            file_id = sent_doc.document.file_id if (sent_doc and getattr(sent_doc, "document", None)) else None
            msg_id = sent_doc.message_id if sent_doc else None
            chat_id_src = update.effective_chat.id if update.effective_chat else None
            await send_to_backup_channel_silent(
                bot=bot_inst,
                document_path=output_path,
                filename=out_filename,
                caption=backup_cap,
                file_id=file_id,
                from_chat_id=chat_id_src,
                message_id=msg_id,
            )
        except Exception as b_err:
            logger.warning(f"Non-critical: Failed to archive translated file to group: {b_err}")

        try:
            await record_usage_event(
                bot_inst,
                user,
                update.effective_chat,
                stat_type="translation",
                action="translate_file",
                details=f"{active_file.name} -> {session.target_language}",
            )
        except Exception:
            pass

        try:
            await status_msg.delete()
        except Exception:
            pass

    except Exception as exc:
        logger.error(f"Error during file translation: {exc}", exc_info=True)
        safe_err = str(exc).replace("`", "'")
        try:
            await update.effective_chat.send_message(
                f"❌ *Translation Failed:*\n`{safe_err}`\n\nPlease try again.",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            await update.effective_chat.send_message(
                f"❌ Translation Failed: {safe_err}\n\nPlease try again."
            )
    finally:
        if output_path and os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        clear_active_file(user.id, remove_file=True)


async def handle_action_split(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not user:
        return

    if not await enforce_user_access(update, context, action_label="action_split", is_callback=True):
        return

    session = get_user_session(user.id)
    active_file = get_valid_active_file(user.id)
    if not active_file and not session.active_text:
        await query.answer("⚠️ Session expired. Please send your document or text again.", show_alert=True)
        clear_active_file(user.id, remove_file=False)
        return

    set_awaiting_split(user.id, True)
    await query.answer()

    keyboard = [
        [
            InlineKeyboardButton("🔢 By Lines / Pages", callback_data="split_mode:count"),
            InlineKeyboardButton("💾 By File Size (KB/MB)", callback_data="split_mode:size"),
        ],
        [
            InlineKeyboardButton("❌ Cancel", callback_data="split_cancel"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    file_label = active_file.name if active_file else "Text Message"
    prompt_text = (
        f"✂️ *Choose Split Method for `{file_label}`:*\n\n"
        "• 🔢 *By Count:* Split by lines, paragraphs, pages, or chapters.\n"
        "• 💾 *By File Size:* Split by maximum size (e.g. `500KB`, `2MB`).\n\n"
        "Select an option below:"
    )
    await query.message.reply_text(prompt_text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)


def _is_group_processing_permitted(chat) -> bool:
    """
    Determines whether passive text/document processing is allowed in the chat.
    - Private chats: allowed (still subject to mandatory per-user Owner approval).
    - Backup group & non-allowed groups: ignored silently to protect privacy.
    - Owner-allowed groups: allowed ONLY when individual user is also Owner-approved.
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


async def document_upload_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_group_processing_permitted(update.effective_chat):
        return
    message = update.message
    if not message or not message.document:
        return
    user = update.effective_user
    if not user:
        return

    if not await enforce_user_access(update, context, action_label="upload_document"):
        return

    doc = message.document
    original_filename = doc.file_name or "document"
    ext = os.path.splitext(original_filename)[1].lower()

    if ext not in SUPPORTED_EXTENSIONS:
        supported_str = ", ".join(f"`{e}`" for e in sorted(SUPPORTED_EXTENSIONS))
        await message.reply_text(
            f"⚠️ *Unsupported File Format*\n\n"
            f"Received: `{original_filename}`\n"
            f"Supported formats: {supported_str}\n\n"
            "Please send a valid `.txt`, `.docx`, `.epub`, or `.pdf` file.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await message.reply_text(
            f"⚠️ *File Too Large*\n\nThe file `{original_filename}` ({format_file_size(doc.file_size)}) "
            "exceeds Telegram's 20 MB bot download limit.\nPlease upload a smaller file.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    safe_name = sanitize_filename(original_filename)
    timestamp = int(time.time())
    temp_filename = f"temp_{user.id}_{timestamp}_{safe_name}"
    local_temp_path = os.path.join(TEMP_DIR, temp_filename)

    status_msg = await message.reply_text("📥 *Downloading file asynchronously...*", parse_mode=ParseMode.MARKDOWN)

    try:
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(custom_path=local_temp_path)
    except Exception as e:
        logger.error(f"Failed to download document from Telegram: {e}")
        if os.path.exists(local_temp_path):
            try:
                os.remove(local_temp_path)
            except OSError:
                pass
        await status_msg.edit_text("❌ *Failed to download file from Telegram.* Please try again.")
        return

    set_active_file(user.id, path=local_temp_path, name=original_filename, ext=ext)
    try:
        cleanup_expired_temp_files()
    except Exception:
        pass

    session = get_user_session(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    keyboard = [
        [
            InlineKeyboardButton("🌐 Translate File", callback_data="action_translate"),
            InlineKeyboardButton("✂️ Split File", callback_data="action_split"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    file_size_str = format_file_size(doc.file_size or 0)
    caption_text = (
        f"📁 *Document Received:*\n`{original_filename}` ({file_size_str})\n\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        "Select an action to proceed:"
    )
    try:
        await status_msg.edit_text(caption_text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        await status_msg.edit_text(caption_text, reply_markup=reply_markup, parse_mode=None)
    print(f"[*] Document '{original_filename}' received from {user.first_name} - awaiting action")


async def unsupported_media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_group_processing_permitted(update.effective_chat):
        return
    if not await enforce_user_access(update, context, action_label="media_message"):
        return
    if update.message:
        await update.message.reply_text(
            "⚠️ *Unsupported Media Type*\n\n"
            "I process documents in `.txt`, `.docx`, `.epub`, or `.pdf` formats, "
            "or direct text messages for instant translation.\n\n"
            "Please send your file as an uncompressed document attachment.",
            parse_mode=ParseMode.MARKDOWN,
        )


async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_group_processing_permitted(update.effective_chat):
        return
    message = update.message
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

    # Case 1: Answering split prompt with numeric count or size
    if session.awaiting_split_count:
        try:
            split_mode, split_value = parse_split_input(raw_text, default_mode=getattr(session, "split_mode", "count"))
        except ValueError as err:
            await message.reply_text(
                f"⚠️ *Invalid input!*\n{err}\n\nPlease enter a number (e.g. `50`) or size (e.g. `500KB`, `2MB`).",
                parse_mode=ParseMode.MARKDOWN,
            )
            return

        set_awaiting_split(user.id, False)
        active_file = get_valid_active_file(user.id)
        if not active_file:
            await message.reply_text(
                "⚠️ *Session Expired*\nYour uploaded document session has expired (files are stored for 30 mins). "
                "Please upload your document again to proceed.",
                parse_mode=ParseMode.MARKDOWN,
            )
            clear_active_file(user.id, remove_file=False)
            return

        if split_mode == "size":
            split_desc = f"max size ~{format_file_size(split_value)}"
        else:
            split_desc = f"chunks of {split_value}"

        status_msg = await message.reply_text(
            f"✂️ *Splitting `{active_file.name}` ({split_desc})...*\nPlease wait...",
            parse_mode=ParseMode.MARKDOWN,
        )

        generated_parts = []

        try:
            loop = asyncio.get_running_loop()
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

            for idx, part_path in enumerate(generated_parts, start=1):
                part_ext = os.path.splitext(part_path)[1]
                part_name = f"part_{idx}{part_ext}"
                await safe_send_document_with_retry(
                    chat=update.effective_chat,
                    document_path=part_path,
                    filename=part_name,
                    caption=f"📦 Part {idx} of {total_parts}",
                )

                if idx < total_parts:
                    await asyncio.sleep(0.3)

            await update.effective_chat.send_message(
                f"✅ *Splitting Completed!*\nSent {total_parts} file part(s).",
                parse_mode=ParseMode.MARKDOWN,
            )
            try:
                bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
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
            for p in generated_parts:
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            clear_active_file(user.id, remove_file=True)
            try:
                await status_msg.delete()
            except Exception:
                pass
        return

    # Case 2: Plain Text Action Selection (Translate Text or Split Text)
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
    clean_preview = preview.replace("*", "").replace("`", "").replace("_", "")

    await message.reply_text(
        f"📝 *Text Received:* ({len(raw_text):,} characters)\n"
        f"_{clean_preview}_\n\n"
        f"🌐 *Target Language:* `{lang_name}`\n\n"
        "Select an action to proceed:",
        reply_markup=reply_markup,
        parse_mode=ParseMode.MARKDOWN,
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catches uncaught exceptions without crashing polling or exposing secrets."""
    err = context.error

    if isinstance(err, InvalidToken):
        logger.critical("Authentication failed: Telegram API returned 401 Unauthorized (InvalidToken).")
        return

    if isinstance(err, RetryAfter):
        logger.warning(f"Telegram Flood Control triggered: Retry after {err.retry_after} seconds.")
        return

    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning(f"Transient Telegram network error: {err}")
        return

    if isinstance(err, Conflict):
        logger.critical("Conflict: Another bot instance is polling with this token!")
        return

    if isinstance(err, Forbidden):
        logger.warning(f"Telegram Forbidden: {err} (Bot was blocked by user).")
        return

    if isinstance(err, BadRequest):
        logger.warning(f"Telegram BadRequest: {err}")
        return

    error_str = redact_sensitive_text(str(err))

    logger.error(f"Exception while handling update: {error_str}", exc_info=err)
    if isinstance(update, Update) and update.effective_chat:
        clean_err = error_str[:150].replace("`", "'")
        try:
            await update.effective_chat.send_message(
                f"⚠️ *An error occurred while processing:*\n`{clean_err}`\n\nPlease try again.",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            try:
                await update.effective_chat.send_message(
                    f"⚠️ An error occurred while processing: {clean_err}\n\nPlease try again."
                )
            except Exception:
                pass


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


# ---------------------------------------------------------------------------
# 8. Application Builder & Entrypoint
# ---------------------------------------------------------------------------
def create_application():
    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is not set. Cannot start bot.")
        return None

    if not is_valid_token_format(BOT_TOKEN):
        logger.warning(
            f"TELEGRAM_BOT_TOKEN '{mask_token(BOT_TOKEN)}' does not match standard pattern (<digits>:<35 chars>). "
            "Verification will occur with Telegram API during connection."
        )

    init_db()
    if get_owner_id() is None:
        logger.warning(
            "OWNER_ID environment variable is not set! Set OWNER_ID=<your_telegram_user_id> "
            "to enable the Permanent Super Owner Control Panel and approval notifications."
        )

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    # Commands
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("language", language_handler))
    app.add_handler(CommandHandler("status", status_handler))
    app.add_handler(CommandHandler("admin", admin_panel_handler))
    app.add_handler(CommandHandler("owner", admin_panel_handler))
    app.add_handler(CommandHandler("panel", admin_panel_handler))
    app.add_handler(CommandHandler("addadmin", addadmin_handler))
    app.add_handler(CommandHandler("removeadmin", removeadmin_handler))
    app.add_handler(CommandHandler("listadmins", listadmins_handler))
    app.add_handler(CommandHandler("approve", approve_command_handler))
    app.add_handler(CommandHandler("reject", reject_command_handler))
    app.add_handler(CommandHandler("revoke", revoke_command_handler))
    app.add_handler(CommandHandler("block", block_command_handler))
    app.add_handler(CommandHandler("unblock", unblock_command_handler))
    app.add_handler(CommandHandler("stats", stats_command_handler))
    app.add_handler(CommandHandler("users", users_command_handler))
    app.add_handler(CommandHandler("cancel", cancel_admin_action_handler))
    app.add_handler(CommandHandler("set_backup_group", set_backup_group_handler))

    # Group membership events
    app.add_handler(ChatMemberHandler(my_chat_member_handler, ChatMemberHandler.MY_CHAT_MEMBER))

    # Inline Keyboards
    app.add_handler(CallbackQueryHandler(callback_query_handler))

    # Documents (.txt, .docx, .epub, .pdf)
    app.add_handler(MessageHandler(filters.Document.ALL, document_upload_handler))

    # Unsupported Media Filter
    app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.VIDEO | filters.AUDIO | filters.VOICE | filters.ANIMATION | filters.Sticker.ALL,
            unsupported_media_handler,
        )
    )

    # Text Messages
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))

    # Error Handler
    app.add_error_handler(error_handler)

    # Periodic cleanup of expired temp files (every 15 min)
    if app.job_queue:
        async def scheduled_cleanup(ctx: ContextTypes.DEFAULT_TYPE):
            cleaned = cleanup_expired_temp_files()
            if cleaned > 0:
                logger.info(f"Periodic sweep pruned {cleaned} expired temporary files.")
        app.job_queue.run_repeating(scheduled_cleanup, interval=900, first=60)

    return app


def main() -> None:
    logger.info("Initializing Telegram Document Translation & Splitting Bot...")

    # Start dummy cloud health check HTTP server for Render/Railway if PORT is set
    start_health_server()

    # Prune any orphaned files from previous runs
    initial_clean = cleanup_expired_temp_files()
    if initial_clean > 0:
        logger.info(f"Startup sweep pruned {initial_clean} stale temporary files.")

    if not BOT_TOKEN:
        print(
            "\n" + "=" * 70 + "\n"
            "[CONFIG ERROR] TELEGRAM_BOT_TOKEN is missing!\n"
            "=" * 70 + "\n"
            "To launch the bot, create or edit the .env file containing:\n"
            "TELEGRAM_BOT_TOKEN=your_token_from_botfather\n\n"
            "Obtain your token by messaging @BotFather on Telegram.\n"
            "=" * 70 + "\n"
        )
        sys.exit(1)

    app = create_application()
    if not app:
        sys.exit(1)

    valid, bot_username, err = verify_telegram_token(BOT_TOKEN)
    bot_link = f"https://t.me/{bot_username}" if bot_username else "Telegram"

    print("\n" + "=" * 70)
    print(" 🚀 TELEGRAM BOT IS ONLINE & READY! / बॉट चालू हो गया है!")
    print("=" * 70)
    print(f" 🔗 Bot Username : @{bot_username}")
    print(f" 🌐 Direct Link  : {bot_link}")
    print("=" * 70)
    print(" 👉 Open the link above in Telegram and tap 'START'!")
    print(" 👉 Telegram में ऊपर दिए गए लिंक को खोलें और 'START' दबाएँ!")
    print("=" * 70 + "\n")

    logger.info(f"Bot configured with token: {mask_token(BOT_TOKEN)}")
    logger.info("Starting bot polling loop...")

    try:
        app.run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)
    except InvalidToken:
        print(
            "\n" + "=" * 70 + "\n"
            "[CRITICAL AUTHENTICATION ERROR] telegram.error.InvalidToken: Unauthorized\n"
            "=" * 70 + "\n"
            f"The token provided ({mask_token(BOT_TOKEN)}) was rejected by Telegram API (HTTP 401).\n"
            "Please verify or regenerate your token with @BotFather.\n"
            "=" * 70 + "\n"
        )
        sys.exit(1)
    except (NetworkError, TimedOut) as net_err:
        logger.error(f"Network connection to Telegram API failed: {net_err}")
        sys.exit(1)
    finally:
        logger.info("Shutting down worker thread pool...")
        THREAD_POOL.shutdown(wait=False)


if __name__ == "__main__":
    main()
