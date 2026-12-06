# TPO Placement Monitor — Operations Runbook

## 1. Initial Manual MFA Login (Local Machine)

The TPO portal (`https://tpo.vierp.in/`) uses Google Authenticator (TOTP) MFA. Login is always performed manually by you—never automated.

1. Install Playwright Chromium once (inside your virtual environment):
   ```powershell
   .\.venv\Scripts\python.exe -m playwright install chromium
   ```
2. Run the manual login script:
   ```powershell
   .\.venv\Scripts\python.exe -m scripts.login
   ```
3. In the Chromium window that opens:
   - Enter your student credentials and Google Authenticator TOTP code.
   - Navigate to the **Companies / Placement Scheduling** page so the portal initializes all session tokens and headers.
   - Return to the terminal and press **Enter**.
4. The script writes `./secrets/session_state.json` (gitignored) and immediately verifies that `TPOClient` can fetch companies without a browser.

## 2. Verifying a Saved Session

Run the sanitized API check (never prints cookies, tokens, or header values):
```powershell
.\.venv\Scripts\python.exe -m app.api.check --session-file ./secrets/session_state.json
```

## 3. Re-Authentication When Session Expires (`AUTH_REQUIRED`)

When the monitor detects an expired session (`401`, `403`, login redirect, or HTML login page):
1. Polling pauses automatically (`auth_state = EXPIRED`).
2. You receive a rate-limited Telegram `AUTH_EXPIRED` alert.
3. Re-run `python -m scripts.login` on your local machine.
4. Transfer the updated file securely to your VPS:
   ```bash
   scp ./secrets/session_state.json user@your-vps:/opt/tpo-monitor/secrets/session_state.json
   ssh user@your-vps "chmod 600 /opt/tpo-monitor/secrets/session_state.json"
   ```
5. Trigger a session reload (or restart the `app` container) so polling resumes:
   ```bash
   curl -X POST http://127.0.0.1:8000/admin/reload-session -H "X-Admin-Key: $ADMIN_API_KEY"
   ```

## 4. VPS Hardening, Backups & Verification Checklist

### Firewall, Timezone & TLS
- **Firewall:** Allow only SSH (`22/tcp`) and optional `443/tcp` (if exposing `/health` via Caddy/Nginx reverse proxy with TLS). Never expose PostgreSQL (`5432`) or `app` (`8000`) publicly.
- **Timezone & NTP:** `sudo timedatectl set-timezone Asia/Kolkata` and verify `systemd-timesyncd` / `chrony` is active.
- **Automatic security updates:** `sudo apt install -y unattended-upgrades` on Ubuntu/Debian.

### Automated PostgreSQL Backups (`pg_dump` cron)
Add a daily cron job (`crontab -e`) on the VPS:
```cron
0 3 * * * docker-compose -f /opt/tpo-monitor/docker-compose.yml exec -T postgres pg_dump -U tpo tpo_monitor | gzip > /opt/tpo-monitor/backups/tpo_$(date +\%F).sql.gz
```

### Post-Deploy Verification Checklist
1. `docker-compose ps` shows both `postgres` and `app` healthy.
2. `curl -s http://127.0.0.1:8000/health` returns `db_status: "ok"` and `status: "HEALTHY"`.
3. Restart containers (`docker-compose restart`) and reboot VPS (`sudo reboot`): confirm monitoring resumes automatically, baseline is **not** repeated, and **no** duplicate Telegram notifications are sent.

## 5. Security Reminders
- Never commit `secrets/session_state.json` or `.env`.
- Never paste raw cookies, `EPS_TOKEN`, `EPS_REFRESH_TOKEN`, or `x-device-signature` values into chat, issues, or logs.

