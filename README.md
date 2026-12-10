# TPO Placement Monitor

A production-grade, **strictly read-only** monitoring and Telegram notification service for the college Training & Placement Office (TPO) portal (`https://tpo.vierp.in/`).

## Features
- **Read-only monitoring:** Polls `POST https://tpoapi.vierp.in/TPOCompanyScheduling/newschedulesdcopanies` every 15 minutes (with ±10% jitter, 5-minute enforced floor, exponential backoff, and `Retry-After` support) inside a persistent real-Chrome profile. **Never** calls any apply/submit endpoint.
- **Idempotent baseline & change detection:** Imports initial companies atomically without spamming alerts; detects new companies by portal `id` (never dedupes by company name) and optionally notifies on significant updates (dates, package, placement type, eligibility, `isactive`).
- **Crash-safe Telegram outbox:** Writes `notification_logs` in the same PostgreSQL transaction as company updates and marks `sent` only after Telegram confirms delivery.
- **Manual MFA auth management:** Respects Google Authenticator TOTP MFA via a local headed Playwright login script (`scripts/login.py`), tracks session lifetime, pauses polling on expiry, and alerts you via Telegram.
- **Observability & health:** Structured JSON logs with secret redaction, PostgreSQL advisory locks, `GET /health`, and API-key-protected `POST /admin/reload-session`.

## Project Structure
```
app/
├── main.py                      # FastAPI app, /health, /admin/reload-session, lifespan
├── config/settings.py           # Typed Pydantic settings & interval floor
├── auth/session_manager.py      # Auth state machine & session metadata
├── api/                         # ProfileBrowserClient, Pydantic schemas, check CLI
├── monitoring/                  # ChangeDetector, MonitorScheduler, HealthState
├── database/                    # SQLAlchemy 2.x models, connection, repository
├── notifications/               # HTML formatter, TelegramClient, OutboxProcessor
└── utils/logger.py              # JSON logger with secret redaction
alembic/                         # Database migrations
scripts/                         # login.py, initialize_baseline.py, test_telegram.py
tests/                           # Unit, integration, error-matrix, and E2E tests
docs/                            # DECISIONS.md (ADRs), RUNBOOK.md
```

## Justified Dependencies
- `httpx`: Async HTTP client for the Telegram Bot API.
- `pydantic` & `pydantic-settings`: Typed env config and tolerant (`extra="allow"`) API validation.
- `playwright`: Drives one persistent real-Chrome profile (`ProfileBrowserClient`) for UI-driven polling and manual MFA login.
- `sqlalchemy`, `psycopg[binary]`, `alembic`: PostgreSQL ORM, advisory locks, and schema migrations.
- `fastapi` & `uvicorn[standard]`: Lightweight `/health` endpoint and async scheduler host.
- `pytest`, `respx`, `ruff`, `mypy`: Automated testing, HTTPX mocking, linting, and strict typing.

## Quick Start (Local Development)

1. **Create virtual environment & install dependencies:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe -m playwright install chromium
   ```
2. **Configure environment:**
   Copy `.env.example` to `.env` and fill in `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `POSTGRES_PASSWORD`, and `ADMIN_API_KEY`.
   - *Tip:* To get your `TELEGRAM_CHAT_ID`, message `@userinfobot` on Telegram or send a message to your bot and check `https://api.telegram.org/bot<TOKEN>/getUpdates`.
3. **Test Telegram delivery:**
   ```powershell
   .\.venv\Scripts\python.exe -m scripts.test_telegram
   ```
4. **Log in manually with Google Authenticator MFA:**
   ```powershell
   .\.venv\Scripts\python.exe -m scripts.login
   ```
5. **Run tests, lint, and type checks:**
   ```powershell
   .\.venv\Scripts\python.exe -m ruff check .
   .\.venv\Scripts\python.exe -m mypy app scripts tests
   .\.venv\Scripts\python.exe -m pytest -v
   ```

## Docker & 24/7 VPS Deployment (e.g., Oracle Cloud Always Free)

1. **On your VPS (Ubuntu/Debian):**
   - Install Docker & Docker Compose, enable UFW firewall (`allow OpenSSH`, optionally `443/tcp`), enable `unattended-upgrades`, and set NTP/timezone (`timedatectl set-timezone Asia/Kolkata`).
2. **Clone repo & configure `.env`:**
   ```bash
   cp .env.example .env
   chmod 600 .env
   mkdir -p secrets && chmod 700 secrets
   ```
3. **Log in manually on the VPS via SSH-tunneled noVNC** (see [docs/RUNBOOK.md](docs/RUNBOOK.md) — never move a Chrome profile across machines).
4. **Start PostgreSQL & the monitor:**
   ```bash
   docker-compose up -d --build
   docker-compose ps
   curl -s http://127.0.0.1:8000/health | jq .
   ```
5. **Database backups & verification:** See [docs/RUNBOOK.md](docs/RUNBOOK.md) for `pg_dump` cron setup, session rotation, and reboot verification.


### Command to run VM SSH in windows

ssh -i "D:\Programming\TPO-Pulse\tpo-monitor-vm_key.pem" aryanshaikh@172.198.139.236