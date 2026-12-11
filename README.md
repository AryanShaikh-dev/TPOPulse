# TPO-Pulse

A **strictly read-only** placement monitoring, alerting, and cost-controlled Azure VM service for the college Training & Placement Office (TPO) portal (`https://tpo.vierp.in/`).

---

## Key Features

- **Read-Only Monitoring:** Polls `POST https://tpoapi.vierp.in/TPOCompanyScheduling/newschedulesdcopanies` every 15 minutes (±10% jitter, enforced 5-minute floor, exponential backoff, and `Retry-After` support) inside a persistent real-Chrome profile. **Never** calls any apply/submit endpoint.
- **Idempotent Baseline & Change Detection:** Imports initial companies atomically without alert spam, detects new companies by portal `id`, and notifies on significant updates (dates, package, placement type, eligibility, `isactive`).
- **Crash-Safe Telegram Outbox & Bot:** Writes `notification_logs` in the same PostgreSQL transaction as company updates, marks `sent` only after Telegram confirms delivery, and supports interactive `/status`, `/poll`, `/login`, `/cancel`, and `/cost` commands.
- **Web Dashboard:** Password-protected FastAPI + HTMX dashboard (`/`) with Monitor Health, Auth State, Last/Next Poll, Cost (Estimate), Logs, Alerts, Companies, and guided MFA login.
- **Manual MFA Auth Management:** Supports Google Authenticator TOTP MFA via Telegram `/login`, the Web Dashboard, or `scripts/login.py` over noVNC, pausing polling automatically on expiry.
- **Cost Control & VM Scheduling:** Runs ~16 h/day (`07:00–23:00 IST`) on Azure (`Standard_B2als_v2`), deallocates overnight via managed identity (`ops/nightly_shutdown.sh`) + GitHub Actions OIDC (`07:00 IST` start / `23:30 IST` backstop), tracks uptime in `vm_uptime`, and reports estimated credit burn.

---

## Project Structure

```text
app/
├── main.py                      # FastAPI app, /health, /admin/*, startup/shutdown hooks
├── cost_guard.py                # VM uptime tracking, retail price lookup, credit burn estimates
├── config/                      # Typed Pydantic settings & Docker secret file reader
├── auth/                        # SessionManager, LoginCoordinator, guided MFA login_job
├── api/                         # ProfileBrowserClient, BrowserActor, Pydantic schemas
├── monitoring/                  # ChangeDetector, MonitorScheduler, HealthState
├── database/                    # SQLAlchemy 2.x models, advisory locks, repository
├── notifications/               # HTML formatter, TelegramClient, OutboxProcessor, BotController
├── web/                         # Protected dashboard routes & Jinja2/HTMX templates
└── utils/                       # Structured JSON logger with secret redaction
alembic/                         # PostgreSQL schema migrations
ops/                             # Nightly shutdown, OIDC setup, hygiene scripts & systemd units
scripts/                         # login.py, initialize_baseline.py, test_telegram.py, generate_key.py
tests/                           # Unit, integration, and E2E tests
docs/                            # COST.md, RUNBOOK.md, COMMANDS.md, DECISIONS.md
```

---

## Quick Start (Local Development)

1. **Create a virtual environment & install dependencies:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe -m playwright install chromium
   ```

2. **Configure environment & secrets:**
   Copy `.env.example` to `.env` and fill in your `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `OWNER_TELEGRAM_ID`, `POSTGRES_PASSWORD`, and `ADMIN_API_KEY`.
   Create required files under `secrets/` (never committed): `tpo_user`, `tpo_pass`, `dashboard_password_hash`, and `admin_key`.

3. **Test Telegram delivery:**
   ```powershell
   .\.venv\Scripts\python.exe -m scripts.test_telegram
   ```

4. **Log in manually with Google Authenticator MFA:**
   ```powershell
   .\.venv\Scripts\python.exe -m scripts.login
   ```

5. **Run lint, type checks, and tests:**
   ```powershell
   .\.venv\Scripts\python.exe -m ruff check .
   .\.venv\Scripts\python.exe -m mypy app scripts tests
   .\.venv\Scripts\python.exe -m pytest -v
   ```

---

## Production Deployment (Docker Compose + Azure VM)

1. **Provision & configure the VM:**
   - Install Docker, Docker Compose, and Azure CLI; enable UFW firewall (`allow OpenSSH`, optionally `443/tcp`); set timezone to `Asia/Kolkata`.
   - Clone/sync the repository to `/opt/tpo-monitor`, configure `.env` (`chmod 600 .env`), and populate `./secrets/` (`chmod 700 secrets`).

2. **Start PostgreSQL & the monitor:**
   ```bash
   cd /opt/tpo-monitor
   docker compose up -d --build
   docker compose ps
   curl -s http://127.0.0.1:8000/health
   ```

3. **Operations, Cost Control & Recovery:**
   - Cost control, OIDC auto-start/stop, and managed identity setup: [docs/COST.md](docs/COST.md)
   - Manual MFA login via noVNC, backups, and hardening: [docs/RUNBOOK.md](docs/RUNBOOK.md)
   - Day-to-day operations cheat sheet: [docs/COMMANDS.md](docs/COMMANDS.md)
