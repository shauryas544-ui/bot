# Telegram Document Translation & File Splitting Bot

A production-grade, asynchronous Telegram Bot engineered for document translation and dynamic file splitting supporting `.txt`, `.docx`, `.epub`, and `.pdf` formats.

Designed to work out-of-the-box on **Localhost (Windows/Mac/Linux)** and **Cloud Platforms (Railway, Render Free Web Service, VPS)** with zero configuration crashes.

---

## 🏗️ Architecture Overview

The project provides two seamless execution modes:

1. **`bot.py`**: A fully functional, self-contained single-file script containing the entire bot logic, handlers, cloud health-check dummy server, and processing engines.
2. **Modular Architecture** (`main.py`, `config.py`, `services/`, `handlers/`): Production-grade separation of concerns with full unit and integration test coverage.

```text
telegram_doc_translator_bot/
├── bot.py                    # Standalone, self-contained single-file production bot
├── main.py                   # Modular application entrypoint
├── config.py                 # Configuration, ThreadPoolExecutor, session management & TTL
├── requirements.txt          # Dependency specifications (including pypdf)
├── Procfile                  # Cloud process declaration (worker: python bot.py)
├── .env.example              # Environment variables template
├── services/
│   ├── database.py           # Persistent SQLite RBAC, users, approvals, blocks, admins & logs
│   ├── access.py             # Mandatory approval gate, Owner alert & usage telemetry
│   ├── translator.py         # Multi-format translation engine (.txt, .docx, .epub, .pdf)
│   ├── splitter.py           # Multi-format splitting engine (count & KB/MB size modes)
│   └── backup.py             # Silent encrypted/hidden group archive helper
├── handlers/
│   ├── admin.py              # Owner Control Panel, Admin Portal & RBAC commands
│   ├── commands.py           # /start, /language, /status & group membership handlers
│   ├── files.py              # File downloads, uploads, splitting & media filters
│   └── callbacks.py          # Inline button callback dispatcher
└── tests/                    # Automated unit, flow, backup & RBAC security tests
```

---

## 🚀 Key Features

### 1. Bulletproof Token Loading & Localhost Zero-Crash Fallback
- Resolves `.env` using absolute path: `load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))`.
- Checks both `TELEGRAM_BOT_TOKEN` and `BOT_TOKEN`.
- **Localhost Fallback:** If the token is not found in `.env` or environment variables, prompts the user interactively in the terminal via `input(...)` and saves it, preventing infinite crash loops.

### 2. Render & Railway Cloud Web Service Compatibility
- Includes a lightweight background dummy HTTP health server (`threading` + `http.server`) bound to `os.getenv("PORT", 8080)`.
- Responds with `200 OK` on `/` and `/healthz` so Render's Free Web Service passes initial deployment health checks while Telegram `run_polling()` runs concurrently.

### 3. Supported Formats & Interaction
* **Direct Text Messages:**
  - Translates text directly to the user's active language.
  - Automatically streams responses exceeding 4,000 characters as in-memory `.txt` files using `io.BytesIO`.
* **Document Ingestion (`.txt`, `.docx`, `.epub`, `.pdf`):**
  - Downloads files asynchronously to isolated staging paths (`temp_{user_id}_{timestamp}_{filename}`).
  - Displays an interactive inline keyboard:
    - `🌐 Translate File`
    - `✂️ Split File`
* **Dynamic Splitting Subsystem:**
  - **PDF Splitting:** Uses `pypdf` (`PdfReader` and `PdfWriter`) to slice every N pages into separate PDF files (`part_1.pdf`, `part_2.pdf`).
  - **EPUB Splitting:** Slices `ITEM_DOCUMENT` items into separate valid EPUB containers with navigation, spine, CSS styles, and metadata rebuilt.
  - **DOCX Splitting:** Groups non-empty paragraphs into new `.docx` documents preserving run-level styles and font attributes.
  - **TXT Splitting:** Slices lines into clean `.txt` documents.
* **Translation Subsystem:**
  - Slices text into safe blocks (<= 3,500 chars) using `deep-translator` (`GoogleTranslator`) with thread-safe rate throttling and exponential backoff.
  - **PDF Translation:** Extracts text page-by-page using `pypdf` and compiles translated content into a clean, formatted Word (`.docx`) document.
  - **EPUB Translation:** Parses XHTML chapters using `BeautifulSoup`, replaces text in leaf tags (`<p>`, `<h1>`-`<h5>`, `<span>`) while keeping styles and DOM intact.
  - **DOCX Translation:** Iterates through paragraphs and tables, translating while preserving formatting.
  - **TXT Translation:** Translates iteratively and outputs `translated_<filename>.txt`.

### 4. Concurrency & Ephemeral Lifecycle
- Offloads all CPU-heavy work (HTML DOM parsing, PDF manipulation, DOCX XML formatting) and network translation requests to worker threads via `await loop.run_in_executor(THREAD_POOL, ...)`.
- Temporary files use unique session UUIDs to eliminate race conditions between concurrent users.
- Wrapped in strict `try...finally` blocks with automatic rollback if any error occurs midway.
- Automatic session TTL pruning (default 30 mins) deletes abandoned files on startup and periodically.

---

## 🛠️ Localhost Setup (PowerShell / Windows / Mac)

### 1. Install Dependencies
```powershell
pip install -r requirements.txt
```

### 2. Configure Environment Variables
Copy `.env.example` to `.env`:
```powershell
cp .env.example .env
```
Edit `.env` and set your token and Owner Telegram User ID:
```env
TELEGRAM_BOT_TOKEN=your_token_from_botfather
OWNER_ID=your_numeric_telegram_user_id
DEFAULT_LANGUAGE=hi
TEMP_STORAGE_DIR=./temp_storage
SESSION_TTL_SECONDS=1800
BOT_DB_PATH=./bot_data.sqlite3
```
*(You can get your numeric `OWNER_ID` on Telegram by messaging `@userinfobot`. Without `OWNER_ID`, no user can claim Super Owner access).*

---

## 👑 Owner Control Panel & Access Security

- **Permanent Super Owner (`OWNER_ID`):** Only the `OWNER_ID` environment variable holds irrevocable Owner rights. No user or Telegram Group Admin can block, demote, revoke, or impersonate the Owner.
- **Mandatory Approval System:** All new users (in private or group chats) must be approved by the Owner before translating, uploading, splitting, or switching language. Unapproved requests send an instant `APPROVE / REJECT / BLOCK` notification to the Owner.
- **Owner & Admin Commands:**
  - `/admin`, `/owner`, `/panel` — Open interactive Owner Control Panel (or permission-scoped Admin Portal)
  - `/addadmin USER_ID`, `/removeadmin USER_ID`, `/listadmins` — Owner-only dynamic admin management
  - `/approve USER_ID`, `/reject USER_ID`, `/revoke USER_ID` — Manage user access
  - `/block USER_ID [reason]`, `/unblock USER_ID` — Block/unblock users
  - `/users`, `/stats`, `/cancel` — View live user activity & bot statistics
- **Database Persistence, Zero-Loss Telegram Cloud Sync & Render Migration:**
  - Uses SQLite (`BOT_DB_PATH`, default `./bot_data.sqlite3`) with automatic table initialization (`owner`, `users`, `pending_requests`, `approved_users`, `blocked_users`, `bot_admins`, `admin_permissions`, `groups`, `activity_logs`, `bot_settings`).
  - **Automatic Telegram Cloud State Sync (`services/state_sync.py`):** Automatically saves an HMAC-SHA256 signed snapshot of `approved_users`, `blocked_users`, `bot_admins`, `admin_permissions`, `groups`, `bot_settings`, and user preferences to a pinned message in your secret `BACKUP_CHAT_ID` (or Owner private chat fallback) whenever permissions change, and restores them automatically on every Render container restart/redeploy so approvals never reset.
  - Optional env overrides (`APPROVED_USERS`, `BOT_ADMINS`, `BLOCKED_USERS` as comma-separated Telegram User IDs) or a Render Persistent Disk (`BOT_DB_PATH=/data/bot_data.sqlite3`) are also supported.

### 3. Run the Bot
You can run the self-contained script:
```powershell
python bot.py
```
Or run the modular architecture:
```powershell
python main.py
```

---

## ☁️ Cloud Deployment

### Deploying to Railway
1. Push this repository to GitHub or deploy via Railway CLI.
2. In Railway, click **New Project** -> **Deploy from GitHub repo**.
3. Under **Variables**, add:
   - `TELEGRAM_BOT_TOKEN` = `your_token_from_botfather`
   - `DEFAULT_LANGUAGE` = `hi`
4. Railway automatically detects the `Procfile` (`worker: python bot.py`).

### Deploying to Render (Free Web Service)
1. In Render, select **New Web Service** and connect your repository.
2. Configure settings:
   - **Environment:** `Python 3`
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python bot.py`
3. Under **Environment Variables**, add:
   - `TELEGRAM_BOT_TOKEN` = `your_token_from_botfather`
   - `OWNER_ID` = `your_numeric_telegram_user_id`
   - `PORT` = `8080`
   - `BOT_DB_PATH` = `/data/bot_data.sqlite3` *(if a Render Persistent Disk is mounted at `/data`)*
4. The built-in dummy HTTP server automatically responds `200 OK` on `$PORT`, satisfying Render's health checks while the bot polls Telegram.

---

## 🧪 Running Automated Tests

Run the full test suite (26 unit and async integration tests):
```powershell
python -m unittest discover tests
```
All tests run deterministically in ~2 seconds without external network dependencies.
