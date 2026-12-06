# Architecture Decision Records (ADRs)

## ADR-001: Login-Only Playwright vs. Runtime Browser
- **Status:** Accepted (subject to Phase 1 empirical check)
- **Context:** The portal uses Google Authenticator (TOTP) MFA. Running a full headless browser on every 15-minute poll adds memory overhead and complexity.
- **Decision:** Default to a local headed Playwright login script (`scripts/login.py`) for manual MFA, exporting minimal session state to be replayed by `HTTPX` on the server. Fall back to a persistent Playwright request context only if Phase 1 proves the API requires in-browser JS/CSRF state that cannot be replayed via HTTPX.
- **Alternatives:** Always running Playwright at runtime; automating OTP (explicitly prohibited).
- **Consequences:** Lower VPS resource usage and cleaner HTTP error classification; requires a documented manual re-auth flow when the session expires.

## ADR-002: Single Container Process Model + PostgreSQL Advisory Lock
- **Status:** Accepted
- **Context:** We need FastAPI (`/health`) and a periodic polling worker that never runs overlapping cycles.
- **Decision:** Run FastAPI and the internal `asyncio` scheduler in a single `app` container, guarded by a PostgreSQL advisory lock (`pg_try_advisory_lock`) per cycle.
- **Alternatives:** Separate worker container + Celery/Redis.
- **Consequences:** Minimal dependencies and simpler deployment; advisory lock prevents accidental double-polling if two instances ever start.

## ADR-003: Transactional Outbox Pattern for Notifications
- **Status:** Accepted
- **Context:** A crash between saving a new company and sending a Telegram alert could lose notifications or mark unsent alerts as delivered.
- **Decision:** Insert new/updated company records and `notification_logs` rows (`status='pending'`, unique `dedupe_key`) in the same DB transaction. Send to Telegram after commit and mark `sent` only upon HTTP 200 `ok: true`.
- **Alternatives:** Direct inline Telegram send during DB transaction.
- **Consequences:** Crash-safe, idempotent, and exactly-once from the user's perspective.

## ADR-004: Minimal Phase 1 Dependencies
- **Status:** Accepted
- **Context:** Keep dependencies minimal and justified.
- **Decision:** Use `httpx[http2,brotli]` (async/sync HTTP/2 + gzip/br decoding), `pydantic` & `pydantic-settings` (strict config + tolerant `extra="allow"` response validation), `pytest` + `respx` (HTTPX mocking), `ruff` + `mypy` (linting/typing).
- **Consequences:** Fast installs, small container footprint, full type safety.

## ADR-005: Strict Read-Only Monitoring & No Speculative API Headers
- **Status:** Accepted
- **Context:** Exact auth headers/cookies for `tpoapi.vierp.in` are not yet captured from DevTools.
- **Decision:** `TPOClient` reproduces only the confirmed `POST /TPOCompanyScheduling/newscheduledscopanies` with empty body and standard `Accept`/`Origin`/`Referer` headers, while accepting injected session headers/cookies from `session_state` once verified in Phase 1. Never call `apply_company`.
- **Consequences:** Zero guessed API behavior; safe to test against sanitized fixtures immediately and live-verify once DevTools details are provided.

## ADR-006: Confirmed API Request Surface & Signature Header Implications
- **Status:** Accepted (informs Phase 2)
- **Context:** Sanitized DevTools capture for `POST https://tpoapi.vierp.in/TPOCompanyScheduling/newscheduledscopanies` confirmed:
  - Empty body (`content-length: 0`).
  - `Cookie` header sent (cookies on `tpo.vierp.in`: `_fbp`, `EPS_REFRESH_TOKEN`, `EPS_REFRESH_TOKEN_BACKUP`, `EPS_TOKEN`, `EPS_TOKEN_BACKUP`, `token`; none listed under `tpoapi.vierp.in`).
  - Custom headers: `eps-purpose`, `eps-tenant`, `eps-uid`, `router-path`, `x-device-signature`, `x-request-timestamp`.
  - LocalStorage keys: `EPS-tenant`, `EPS-uid`, `EPS-usertype`, `X-Device-ID`, `edudesk_token`, `organization_code`. SessionStorage: `EPS-uid`.
- **Decision:** Capture full Playwright `storage_state` (cookies + localStorage) in `scripts/login.py`, and empirically test in Phase 2 whether HTTPX replay with static/extracted headers succeeds or whether `x-device-signature` / `x-request-timestamp` requires Option B (executing the fetch inside a persistent Playwright browser context).
- **Consequences:** Avoids guessing signature algorithms; cleanly supports both HTTPX replay and Playwright-context fallback.

## ADR-007: SQLAlchemy 2.x + psycopg3 + Alembic Schema Design
- **Status:** Accepted
- **Context:** We need PostgreSQL persistence with transactional outbox, advisory locks, and Alembic migrations, without adding redundant DB drivers.
- **Decision:** Use `sqlalchemy==2.0.38` with `psycopg[binary]==3.2.5` (`postgresql+psycopg://`) and `alembic==1.14.1`. Use `JSONB().with_variant(JSON(), "sqlite")` on JSON columns so Postgres gets native `JSONB` while fast unit tests can run against in-memory SQLite.
- **Alternatives:** Separate `asyncpg` + `psycopg2` drivers.
- **Consequences:** Single driver for Alembic and application code; clean schema parity between tests and production.

