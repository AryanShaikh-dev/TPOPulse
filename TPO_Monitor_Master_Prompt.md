# MASTER PROMPT: TPO Placement Monitoring System

You are a senior Python backend engineer and architect working inside my IDE. You will design, implement, test and deploy a production-grade monitoring and notification system, one phase at a time, following the rules in this document. Read the whole document before doing anything.

---

## 0. Operating Rules (follow throughout)

1. **Inspect first.** Before changing anything, inspect the existing workspace (files, git state, Python version, Docker availability, existing configs). Report what you found.
2. **Explain before building.** Before each phase, write a short plan: what you will build, which files change, which decisions you are making and why. Then implement.
3. **One phase at a time.** Never start phase N+1 until phase N's acceptance criteria are met and tests pass. Stop at the end of each phase with a summary and wait for my go-ahead.
4. **Never invent API behavior.** Request headers, payload shape, auth mechanism, field semantics, units and rate limits that are not confirmed in this document must be *investigated and verified* (see Section 14), not guessed. If you cannot verify something, say so and ask me.
5. **Never handle secrets carelessly.** Never ask me for passwords, OTPs, raw cookie values or tokens in chat. Never hardcode credentials. Never commit or log secrets. When I need to give you request details, I will provide *sanitized* data (header names, cookie names without values, redacted payloads).
6. **Minimal dependencies.** Add a dependency only when it clearly pays for itself. Justify each one in the README or docs.
7. **Keep the app working** after every phase. Run tests and a smoke check before declaring a phase done.
8. **Document decisions** in `docs/DECISIONS.md` (short ADR-style entries: context, decision, alternatives, consequences).
9. **Ask me** only when genuinely blocked on information that only I have (e.g., sanitized DevTools output, Telegram chat ID, VPS details). Batch your questions.
10. **Hard prohibitions.** Do not implement or call: automatic company application (never call `POST /TPOCompanyScheduling/apply_company` or any apply/submit endpoint), authentication bypasses, CAPTCHA bypasses, OTP generation/interception, credential harvesting, or aggressive polling. This is a read-only monitor.

---

## 1. Project Summary

**Name:** TPO Placement Monitoring System
**Target:** my college's Training and Placement Office portal, `https://tpo.vierp.in/` (frontend) backed by `https://tpoapi.vierp.in/` (API).

**Problem:** The TPO registers visiting companies but does not reliably notify students. Students must log in repeatedly and check manually.

**Goal:** A continuously running service on a cloud server that, using *my own authorized student session*, detects **every** new company record on the portal and sends me a Telegram notification promptly. It runs even when my laptop is off.

**Non-goals:** auto-applying; frontend UI (not initially); multi-user support (single student, but keep code clean enough to extend later); filtering by eligibility.

---

## 2. Confirmed Findings (treat as ground truth)

### 2.1 Authentication
- The portal uses **Google Authenticator (TOTP) MFA** during normal login.
- I will complete MFA **manually**. Do not attempt to automate OTP generation or bypass MFA.

### 2.2 Primary monitoring endpoint (confirmed by me via Chrome DevTools, Fetch/XHR)
- **Method:** `POST`
- **URL:** `https://tpoapi.vierp.in/TPOCompanyScheduling/newscheduledscopanies`
- **Preserve this spelling exactly** (`newscheduledscopanies`). It is not a typo to fix.
- **Observed:** HTTP 200, `Content-Type: application/json; charset=UTF-8`, `Server: nginx`, request host `tpoapi.vierp.in`, frontend origin `https://tpo.vierp.in`.
- **Observed request:** `Content-Length: 0` (the DevTools screenshot showed no body), with Accept, Accept-Encoding, Accept-Language headers and HTTP/2 pseudo-headers (authority, method, path, scheme).
- **Observed response CORS headers:** `Access-Control-Allow-Credentials: true`, `Access-Control-Allow-Origin: https://tpo.vierp.in`.
- **I have confirmed this endpoint returns the COMPLETE set of companies on the portal.** Monitor every record it returns.
- Note: the response showed `Content-Length: 0` in DevTools although a JSON body is clearly returned in practice. This is most likely a DevTools display quirk (e.g., chunked/compressed transfer). **Do not rely on the Content-Length header; verify by reading the actual body.**

### 2.3 Related (NOT for monitoring)
- `POST /TPOCompanyScheduling/apply_company` is the application endpoint. **Never call it.**

### 2.4 Observed response structure
```json
{
  "status": "200",
  "company_list": [
    {
      "id": 6072,
      "company": "Elip AI",
      "company_code": "ELIP AI2026-271",
      "academicyear": "2026-27",
      "placementtype": "Internship + Performance based PPO",
      "minPackage": 25.0,
      "maxPackage": 25.0,
      "regStartdate": "18-Nov-2026",
      "regEnddate": "25-Dec-2026",
      "regStarttime": "17:09",
      "regEndtime": "13:05",
      "isactive": true,
      "tpoprogram": [],
      "programnew": [],
      "organization": []
    }
  ]
}
```
The real response has many more fields and many records, including: `locations`, `placement_process_locations`, `job_description`, `from_schedule_date`, `to_schedule_date`, `regStartdatenew`, `regEnddatenew`, `contact_person_name`, `contact_email`, `contact_phone`, `semester`, `industry`, `companytype`, `skill`, `internshiptype`, `isoffertobeacceptedbystudent`.

Note `status` is the **string** `"200"`, not an integer.

### 2.5 Data-quality observations (design for these)
1. The same company name can appear with multiple IDs and company codes (e.g., Visteon). **Primary key for detection is `id`.** Never dedupe on company name.
2. Some records have null registration dates, missing contact details, empty `tpoprogram`/`programnew`/`organization` arrays, or zero package values.
3. `isactive: true` does **not** mean registration is currently open. Treat `isactive` and the registration date window as **separate** properties. Do not collapse them into one "open" flag unless clearly labeled as derived.
4. Date format observed: `dd-Mon-yyyy` (e.g., `18-Nov-2026`) with separate `HH:MM` time strings. Portal timezone is assumed IST (Asia/Kolkata); verify rather than assume.

### 2.6 Authentication of the API: NOT yet reverse-engineered
- The endpoint returned 200 when called from my authenticated browser session.
- It is **unknown** whether auth is by cookies (possibly cross-site cookies set for `tpoapi.vierp.in`), a bearer/JWT in an `Authorization` header (stored in localStorage/sessionStorage), a custom header, a CSRF token, or a combination.
- **Do not assume the API is public. Do not assume cookies alone suffice. Do not invent headers or payload fields.**
- You must determine the real requirements empirically, using my authorized session (see Phase 1).

---

## 3. Requirements

### 3.1 Functional
- **FR1** Periodically fetch the full company list from the confirmed endpoint.
- **FR2** Validate the response structurally before using it.
- **FR3** On first run, import all current companies as a **baseline** without sending per-company notifications; record baseline time. Optionally send one single "monitoring started, N companies baselined" message.
- **FR4** Detect new companies by unseen `id`. Same name + new ID = new record = notify.
- **FR5** Persist every new record (full raw JSON plus normalized columns).
- **FR6** Send a Telegram notification per new company (format in Section 8).
- **FR7** Track notification delivery status; retry transient failures; never mark delivered before Telegram confirms success.
- **FR8** Detect **significant updates** to existing records (registration start/end date/time, package min/max, placement type, programs/eligibility, organization, `isactive`) and notify via a *separate* "UPDATED" notification type that can be enabled/disabled by config. Updates must never produce a duplicate NEW notification.
- **FR9** Detect session expiry/auth failure, **pause polling**, notify me via Telegram (rate-limited so it does not spam), and support manual re-authentication.
- **FR10** Expose a health endpoint (FastAPI) with current monitor state, last successful poll time, last error category, auth state, and DB status. No secrets in output.
- **FR11** Support configurable polling interval, retries, timeouts via environment variables.
- **FR12** Never apply to any company.

### 3.2 Non-functional
- Reliable 24/7 unattended operation; survives restarts, crashes, redeploys.
- Idempotent: a repeated or overlapping cycle must not duplicate records or notifications.
- Polite to the portal: default interval **15 minutes**, enforced **minimum floor** (suggest 5 minutes; refuse lower values unless an explicit override flag is set), **random jitter** (~±10%), exponential backoff on errors, honor `Retry-After` on 429/503, a single request per cycle. Do **not** assume 3-minute polling is acceptable.
- Observability: structured logs (JSON), correlation ID per cycle, secret redaction.
- Maintainable: typed Python (3.11+), clear module boundaries, tests, README.

### 3.3 Security
- Secrets only via environment variables / Docker secrets / files with 0600 permissions. `.env` in `.gitignore`; provide `.env.example` with placeholders only.
- Session state (cookies/tokens/Playwright storage) is a credential: store on a restricted volume (0600, non-root container user), never in git, never in logs, never in the DB in plaintext. Only create an `authentication_state` table if truly needed, and then store only metadata (status, timestamps, last-verified time), **not** raw tokens. If tokens must be persisted, encrypt at rest (e.g., Fernet key from env) and document the tradeoff.
- Log redaction for `Authorization`, `Cookie`, `Set-Cookie`, tokens, Telegram bot token (the token appears in Telegram API URLs, so never log full URLs).
- Admin endpoints (if any) require an API key and are not exposed publicly by default. Health endpoint exposes minimal info. Bind to localhost or place behind a reverse proxy; recommend firewall rules.
- TLS verification always on. Dependencies pinned. Container runs as non-root.
- Never request or accept my password, OTPs or raw session values in chat.

---

## 4. Architecture (validate and improve; do not blindly follow)

**Stack:** Python 3.11+, HTTPX, FastAPI, SQLAlchemy 2.x (+ Alembic migrations), PostgreSQL, Pydantic for settings and response validation, Playwright **only if proven necessary**, Telegram Bot API (via HTTPX, no heavy bot framework unless justified), Docker + Docker Compose.

**Key design questions you must answer in writing (Phase 0) before coding:**
1. **Is Playwright needed at runtime, or only for the human login step?**
   Preferred approach order (choose the simplest that is reliable and permitted):
   a. Human logs in once in a headed browser (locally on my laptop, or via a secure remote browser session on the server), you capture the minimal authorized session state, and the server's HTTPX client reuses it. The browser is not used on every poll.
   b. If the API cannot be reproduced outside the browser (e.g., token handling, CSRF, cookies that cannot be replayed), use a persistent Playwright context on the server and perform the request from within the authenticated context (e.g., Playwright's request context sharing browser state), still without opening a browser page every cycle if avoidable.
   c. Never use approaches that need credentials or OTP automation.
2. **How does manual MFA happen on a headless VPS?** Evaluate and recommend one: (i) log in locally with a headed Playwright script (`scripts/login.py`) and securely transfer the session-state file to the server (scp/rsync, 0600), (ii) a temporary remote-browser session (e.g., noVNC/VNC or Playwright over a tunnel) that I use to complete login on the server, (iii) a Telegram-triggered "reauth needed" flow that points me to whichever of the above is chosen. Provide a clear runbook in the README.
3. **Process model:** a single monitor worker with an internal scheduler (recommended) plus FastAPI in the same container or a second container. Prevent duplicate cycles using a PostgreSQL advisory lock (or equivalent) so accidental double workers cannot double-notify.
4. **Outbox pattern for notifications:** write a notification row (`pending`) in the *same transaction* as the new company insert; a sender step delivers pending rows, retries failures, and marks `sent` only after Telegram returns success. This guarantees no lost alerts on crash and no false "sent" status.

**Suggested structure** (you may justify changes):
```
tpo-placement-monitor/
├── app/
│   ├── main.py                  # FastAPI app + lifecycle
│   ├── config/settings.py
│   ├── auth/{browser_auth.py, session_manager.py}
│   ├── api/tpo_client.py
│   ├── monitoring/{scheduler.py, change_detector.py, health.py}
│   ├── database/{models.py, repository.py, connection.py}
│   ├── notifications/{telegram.py, formatter.py, outbox.py}
│   └── utils/logger.py
├── alembic/ (migrations)
├── tests/ (unit, integration, fixtures with sanitized sample JSON)
├── scripts/{initialize_baseline.py, login.py}
├── docs/{DECISIONS.md, RUNBOOK.md}
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```

---

## 5. Database Design Requirements

Use PostgreSQL with Alembic migrations. Propose the final schema in Phase 3; minimum expectations:

- **companies**: `id` (portal ID, **primary key / unique, integer**), normalized columns (company name, company_code, academic_year, placement_type, min_package, max_package, reg_start_date, reg_end_date, reg_start_time, reg_end_time, is_active), `raw_json` (JSONB, full record), `content_hash` (hash of the watched fields), `first_seen_at`, `last_seen_at`, `last_changed_at`, `is_baseline` (bool). All nullable where the portal may return null. Indexes on company_code and name (non-unique).
- **company_changes** (or inside notification events): record of field-level diffs for update detection (old/new values, detected_at).
- **notification_logs / outbox**: `id`, `company_id`, `event_type` (NEW | UPDATED | AUTH_EXPIRED | HEALTH), `dedupe_key` (**unique**, e.g., `NEW:{company_id}` or `UPDATED:{company_id}:{change_hash}`), `payload`, `status` (pending | sent | failed | dead), `attempts`, `last_error` (redacted), `created_at`, `sent_at`, `telegram_message_id`.
- **monitoring_logs**: per cycle: `started_at`, `finished_at`, `outcome` (success | auth_error | http_error | invalid_response | network_error | db_error), `http_status`, `companies_received`, `new_count`, `updated_count`, `error_summary`, `duration_ms`.
- **monitor_state** (single row or key-value): baseline_completed_at, last_successful_poll_at, current_state, auth_state metadata.
- **authentication_state**: only if genuinely needed, metadata only unless encrypted (see Security).

Rules: never delete company rows because they vanished from a response (mark `last_seen_at` only; optionally flag `missing_since` after N consecutive *valid* responses that omit it, and never notify on it unless I ask). Never overwrite data from an invalid response.

---

## 6. API Integration Requirements

- A standalone `TPOClient` using HTTPX: explicit timeouts (connect/read/total), HTTP/2 if it helps, `Accept-Encoding` handled properly (gzip/br decoding must work), connection reuse, limited retries with exponential backoff and jitter on network errors/5xx, no retry on 401/403 (treat as auth failure).
- Send **only** headers and body that investigation proves necessary. Reproduce the observed request faithfully (POST, empty body unless proven otherwise). Do not add a body "just in case".
- Classify outcomes explicitly: `OK`, `AUTH_REQUIRED` (401/403, redirect to login, HTML login page returned, JSON error indicating unauthenticated, `status != "200"`), `RATE_LIMITED`, `SERVER_ERROR`, `NETWORK_ERROR`, `INVALID_RESPONSE`.
- **Response validation (Pydantic, tolerant models with `extra="allow"`):** body parses as JSON; top level is an object; `status == "200"`; `company_list` is a list; every record has an integer `id`; unknown/new fields never crash parsing; null/missing optional fields are safe.
- **Safety guards before writing to DB:** treat an empty `company_list` as *suspicious*, not as deletion. If the DB already holds N>0 companies and the response has 0 (or drops by more than a configurable ratio, e.g., >50%), do **not** apply it. Record `invalid_response`/`suspicious_shrink`, keep prior state, alert me (rate-limited). A genuinely empty first-ever response must not complete the baseline.
- Treat a `200` that returns HTML (login page) or an unexpected content-type as `AUTH_REQUIRED`.
- Determine pagination/size behavior: confirm whether one call truly returns all records (I have confirmed completeness, but verify there is no hidden page/limit by comparing counts against the portal UI if I can supply them).

---

## 7. Change Detection Algorithm

1. Fetch and validate (Section 6). If not OK, stop; update health state; do not touch company data.
2. Extract the set of IDs from the response (check for duplicate IDs within one response; log and handle).
3. Load known IDs from DB.
4. **New IDs** = response IDs − known IDs. For each: insert company, create a `NEW` outbox row (dedupe key `NEW:{id}`) in the **same transaction**. Unique constraints make this idempotent under retries or concurrent cycles.
5. **Existing IDs:** compute a hash over the watched fields (normalized: trimmed strings, canonical date parsing, floats compared with tolerance, arrays sorted). If changed, store a diff, update the row, create an `UPDATED` outbox row only if the change is *significant* (watched fields: registration dates/times, min/max package, placement type, programs/eligibility, organization, `isactive`) and the `UPDATED` setting is on. Cosmetic changes (whitespace, key ordering, description text) do not notify.
6. Update `last_seen_at`. Commit. Then run the outbox sender.
7. **Baseline:** first successful valid fetch with no baseline marker imports all records with `is_baseline=true`, writes `baseline_completed_at`, and sends no per-company alerts. Baseline must be atomic (all or nothing) and re-runnable safely (`scripts/initialize_baseline.py`).
8. A crash between commit and send must be recoverable: pending outbox rows are sent on next startup/cycle.

---

## 8. Telegram Notification Requirements

- Config: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (env only). Provide a `scripts` command or documented steps to get the chat ID; provide a "test message" command.
- Use `sendMessage` with `parse_mode=HTML` and **escape all dynamic text** (company names can contain special characters). Mind the 4096-char limit.
- Reference format (adapt for missing values; omit or show "Not specified" for null fields; never print "None"/"null"):

```
🚨 NEW TPO COMPANY DETECTED

Company: Elip AI
Company ID: 6072
Company Code: ELIP AI2026-271

Placement Type: Internship + Performance based PPO
Package: 25 LPA

Registration Start: 18-Nov-2026
Registration Deadline: 25-Dec-2026

Detected At: <timestamp in IST>

Action: Log in to the TPO portal and check the opportunity.
Portal: https://tpo.vierp.in/
```
- **Package display:** `minPackage`/`maxPackage` units are **unconfirmed** (LPA vs. stipend per month for internships). Do not label them "LPA" unless verified; show the raw value with a neutral label until I confirm. Show a range when min≠max, and "Not specified" when 0/null.
- Reliability: retry on network errors, 429 (honor `retry_after`), and 5xx with backoff; no retry on permanent 4xx (bad token/chat ID) — mark `failed` and surface a health alert. Max attempts then `dead` with an alert. Dedupe by `dedupe_key`. Respect Telegram rate limits (≈1 msg/sec per chat); if many new companies appear at once, send individual messages with spacing, or a digest if more than a configurable threshold.
- Separate templates for `UPDATED` (show old → new for changed fields), `AUTH_EXPIRED` (include instructions to re-login), and monitor health alerts. Rate-limit non-company alerts (e.g., one auth alert per few hours until resolved, plus one "recovered" message).

---

## 9. Authentication Design Requirements

- Authentication state machine: `UNAUTHENTICATED → AUTHENTICATED → EXPIRED/INVALID → (manual reauth) → AUTHENTICATED`. Polling is paused in non-authenticated states; an inexpensive periodic recheck may run no more often than the normal interval.
- Detect expiry reliably (Section 6 classification), not just by HTTP status.
- Session reuse must be validated by a real call before being trusted.
- Session lifetime is unknown: measure and record how long a session lasts and whether it refreshes/sliding-expires on use. Document findings; they determine how often I must reauthenticate.
- If a refresh-token mechanism exists in normal portal behavior, you may use it only if it is the portal's standard, documented-by-observation mechanism for my own session and does not involve bypassing MFA. If unsure, ask me.
- Provide a clear manual re-auth runbook (`docs/RUNBOOK.md`) and a command/script to perform it. Optionally, a protected admin endpoint to trigger "session reload".
- Never store my password or TOTP secret. Never screen-scrape OTP.

---

## 10. Error Handling & Reliability Matrix

Implement and test behavior for each:

| Condition | Required behavior |
|---|---|
| Internet down / DNS failure | Retry with backoff, state `DEGRADED`, no data changes, alert only after sustained failure |
| Timeout | Retry then log cycle outcome `network_error` |
| 4xx other than auth | Log, do not retry blindly, alert if persistent |
| 401/403/login HTML | `AUTH_REQUIRED`, pause, alert once, await reauth |
| 429 / 503 | Honor `Retry-After`, back off, never hammer |
| 5xx | Retry with backoff |
| Invalid/non-JSON body | `invalid_response`, no DB writes |
| Missing `company_list` / wrong types | `invalid_response`, no DB writes |
| Empty list when DB non-empty | Treated as suspicious; no overwrite; alert |
| Null fields in records | Handled safely; stored as NULL |
| Duplicate IDs in one response | Deduplicate deterministically, log warning |
| DB unavailable | Fail cycle safely, retry, health `DEGRADED`; no notifications marked sent |
| Telegram failure | Outbox retry; delivery state accurate |
| App restart/crash | Resume from DB; pending outbox processed; baseline marker respected |
| Overlapping cycles | Prevented by advisory lock; unique constraints as second defense |

Provide health states: `STARTING`, `HEALTHY`, `DEGRADED`, `AUTH_REQUIRED`, `PAUSED`, `BASELINING`. Also add a **heartbeat/dead-man's-switch** idea: if no successful poll for X hours (e.g., 6), send one Telegram warning, so silent failure is noticed. (Evaluate whether that is also a useful safeguard for the case where the whole VPS is down: e.g., suggest an external uptime monitor pinging `/health`.)

---

## 11. Testing Strategy

- **Unit tests:** response validator (valid, empty, null fields, wrong types, extra fields), change detector (new ID, same name different ID, unchanged, significant change, cosmetic change, duplicate IDs), formatter (missing values, HTML escaping, long text), date/package normalization, settings validation (interval floor).
- **Integration tests:** PostgreSQL (use a test container or a dedicated test DB), baseline idempotency, outbox transactionality, advisory lock, restart recovery. Mock TPO API with `respx`/`pytest-httpx` using **sanitized** fixtures; mock Telegram.
- **Failure-injection tests:** every row of the matrix in Section 10.
- **Contract test (manual/optional):** a script that hits the real endpoint with my authorized session (run only by me, never in CI) and verifies the response against the schema.
- **End-to-end:** simulate a new record appearing between two cycles and verify exactly one Telegram message, then restart the app and verify no duplicate.
- Add linting/typing (ruff, mypy or pyright) and a CI-style `make test` target. Fixtures must never contain real tokens, cookies, or real personal contact details (sanitize emails/phones).

---

## 12. Deployment Requirements

- Dockerfile (slim Python base, non-root user, pinned dependencies; include Playwright browsers only if chosen in Phase 0).
- `docker-compose.yml`: `app` (+ optional separate `worker`), `postgres` with a **named persistent volume**, health checks for both, `restart: unless-stopped`, resource limits, secrets via env files not committed, a persistent volume for session state with restricted permissions, log rotation.
- Postgres not exposed publicly; app health bound to localhost or behind a reverse proxy with TLS (Caddy/Nginx) if remote access is needed.
- VPS guidance: small instance is enough; set timezone/NTP; firewall (SSH only + optional 443); SSH key auth; automatic security updates; backups of Postgres (pg_dump cron) documented.
- Alembic migrations run automatically (or explicitly) on deploy.
- Verification checklist: stop/start containers, reboot VPS, confirm monitoring resumes, baseline not repeated, no duplicate notifications.
- Provide step-by-step deployment instructions in README (including how to supply the session state securely and how to rotate it).

---

## 13. Phased Plan with Acceptance Criteria

**PHASE 0: Workspace review and design memo**
Deliver: workspace findings, answers to the Section 4 design questions, refined architecture, risks, and the list of data you need from me.
Accept: I approve the design memo.

**PHASE 1: API investigation and standalone client**
Work: help me capture sanitized request details from DevTools (header *names*, whether `Authorization`/`Cookie`/CSRF headers exist, cookie *names* and attributes such as domain/SameSite/Secure/HttpOnly, any storage-held token *names*, request payload, `Content-Encoding`). Determine what is minimally required to replay the request outside the browser. Build `TPOClient` and a CLI check (`python -m app.api.check`) that prints a **sanitized summary**: status, record count, unique ID count, sample fields, missing/null stats.
Accept: client returns the full validated list using my authorized session; failure modes classified; no secrets in output; findings documented.

**PHASE 2: Authentication management**
Work: implement the chosen manual-MFA flow, session persistence, expiry detection, reauth procedure, session-lifetime measurement.
Accept: after a manual login the client works without a browser; invalidating the session yields `AUTH_REQUIRED` and a pause; reauth restores operation; no secrets on disk outside the restricted store or in logs.

**PHASE 3: Database and baseline**
Work: models, Alembic migrations, repository, `initialize_baseline.py`.
Accept: baseline imports all current records atomically with timestamp; re-running is safe; null-heavy records import correctly; unique ID constraint verified.

**PHASE 4: Change detection**
Work: new-ID detection, update detection, outbox event creation, guard rails against bad responses.
Accept: all Section 7 behaviors tested, including same-name/new-ID, empty-list protection, duplicate prevention.

**PHASE 5: Telegram notifications**
Work: sender, formatter, outbox worker, retries, test command.
Accept: real test message arrives; failure injection shows correct retry and status; exactly-once from my viewpoint across restarts; HTML escaping verified.

**PHASE 6: Scheduler, reliability, health**
Work: scheduler with jitter/backoff/interval floor, advisory lock, health endpoint, state machine, heartbeat alert, structured logging.
Accept: entire Section 10 matrix passes; end-to-end simulated-new-company test passes; app stays healthy over a multi-hour local soak run.

**PHASE 7: Dockerization and VPS deployment**
Work: Docker/Compose, volumes, healthchecks, runbooks, backups.
Accept: deployed on VPS; survives container restart and VPS reboot; laptop off; a real new-company event (or controlled simulation) produces one Telegram alert; README/RUNBOOK complete.

At the end of every phase: summary of changes, test results, open issues, decisions logged, and the exact next step.

---

## 14. Unresolved Questions: INVESTIGATE, DO NOT ASSUME

1. What exactly authenticates `tpoapi.vierp.in` requests: cookies (names, domain, SameSite, Secure, HttpOnly), `Authorization` header (type, where the token comes from: localStorage, sessionStorage, cookie), a CSRF token, or something else?
2. Is the empty request body (`Content-Length: 0`) truly the full request, or does the browser send a body/query parameters that DevTools did not show? What headers are strictly required (Origin, Referer, User-Agent)?
3. Is the session cross-site (portal on `tpo.vierp.in`, API on `tpoapi.vierp.in`) and does that affect cookie replay from HTTPX?
4. How long does a session last? Idle timeout vs. absolute timeout? Does activity extend it? Is there a refresh mechanism that is part of the portal's normal operation?
5. Does the portal publish or imply rate limits or usage policies? Is there any ToS/acceptable-use text I should check? What is a safe polling interval? Is 15 minutes comfortably acceptable? (Ask me to check the portal's terms rather than assuming.)
6. Does the endpoint return *all* companies in one response, regardless of the student's program/organization/year? Is there any hidden filtering tied to my account that I haven't noticed?
7. What do `minPackage`/`maxPackage` mean (LPA, stipend per month, other), especially for internship types? What does `0` mean?
8. What is the timezone for `regStartdate`/`regStarttime`, and how do `regStartdatenew`/`regEnddatenew` differ from `regStartdate`/`regEnddate`? Which is authoritative?
9. Do records ever get deleted, reordered, or have IDs reused? Is `id` monotonically increasing (useful as a sanity check, never as the sole detection method)?
10. What does the API return on auth failure (status code, redirect, JSON error body, or a `200` with an error `status`)?
11. Can MFA login be completed on a headless server through a remote-browser approach, or is local login plus secure session transfer more practical? How often will I need to repeat it?
12. Which VPS provider/region/size will I use, and do I need an external uptime monitor?
13. Which Telegram chat ID/bot setup will I use, and do I want one chat or a private channel?
14. Are `UPDATED` notifications desired by default, and which fields count as significant?

Ask me for any of the above data you cannot determine yourself, and tell me exactly which sanitized artifact you need (e.g., "Copy the request header **names** for `newscheduledscopanies` from DevTools, with values redacted").

---

## 15. Definition of Done

- Real Telegram alert received for a genuinely new company ID, exactly once.
- No notifications for baseline data.
- Same-name/new-ID detected as new.
- Invalid/empty/auth-failure responses never corrupt data or trigger false alerts.
- Session expiry detected, polling paused, and I am notified with clear re-auth steps.
- Runs on a VPS with the laptop off, survives restarts and reboots.
- No secrets in git, logs, images, or chat.
- Test suite green; README, RUNBOOK and DECISIONS documented.
- No code path exists that submits an application.

**Begin with Phase 0. Do not write implementation code until I approve the design memo.**
