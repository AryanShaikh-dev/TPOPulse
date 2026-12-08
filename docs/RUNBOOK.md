# TPO Placement Monitor — Operations Runbook

## 1. Initial Manual MFA Login (Same Machine as Monitor)

Because the TPO portal binds sessions to the browser's device profile, **never copy a browser profile between machines**. Complete manual Google Authenticator MFA inside the persistent Chrome profile on the **exact machine** running the monitor.

### Local Machine
```powershell
.\.venv\Scripts\python.exe -m scripts.login
```
Log in with your student credentials and Google Authenticator MFA until you land on `/home`, then press **Enter** in the terminal.

### Headless VPS (Xvfb + x11vnc / noVNC over SSH Tunnel)
1. Start the stack on the VPS (`docker-compose up -d`). `app` starts `Xvfb :99` automatically.
2. Start a temporary `x11vnc` + `websockify` (noVNC) session **bound to `127.0.0.1` only** inside the `app` container (or on the VPS host):
   ```bash
   docker-compose exec app x11vnc -display :99 -localhost -nopw -once -rfbport 5900 &
   docker-compose exec app websockify --web=/usr/share/novnc/ 127.0.0.1:6080 127.0.0.1:5900 &
   ```
3. On your laptop, open an SSH tunnel (never expose ports 5900/6080 publicly):
   ```bash
   ssh -L 6080:127.0.0.1:6080 user@your-vps
   ```
4. Open `http://127.0.0.1:6080/vnc.html` in your laptop's browser, run `docker-compose exec app python -m scripts.login`, complete Google Authenticator MFA in the remote Chrome window, and press **Enter**.
5. Close the SSH tunnel when done.

## 2. Verifying the Persistent Profile

Run the sanitized check (never prints cookies, tokens, or PII):
```powershell
.\.venv\Scripts\python.exe -m app.api.check
```

## 3. Re-Authentication When Session Expires (`AUTH_REQUIRED`)

When the monitor detects a login form, `/login/logout`, or a security alert:
1. Polling pauses automatically (`auth_state = EXPIRED` or `INVALID`).
2. You receive a rate-limited Telegram `AUTH_EXPIRED` alert.
3. Connect via the SSH-tunneled noVNC session on the VPS (Section 1) and log in again inside the same persistent Chrome profile.
4. Trigger profile reload so polling resumes:
   ```bash
   curl -X POST http://127.0.0.1:8000/admin/reload-session -H "X-Admin-Key: $ADMIN_API_KEY"
   ```
   *(If the portal ever flags a legitimate real-profile session on the same machine, stop and contact TPO / college IT for a sanctioned notification method.)*

## 4. VPS Hardening, Backups & Verification Checklist

- **Firewall:** Allow only SSH (`22/tcp`) and optional `443/tcp`. Never expose PostgreSQL (`5432`), app (`8000`), VNC (`5900`), noVNC (`6080`), or CDP (`9222`) publicly.
- **Timezone & NTP:** `sudo timedatectl set-timezone Asia/Kolkata` and ensure `systemd-timesyncd` / `chrony` is active.
- **Automated PostgreSQL Backups (`pg_dump` cron):**
  ```cron
  0 3 * * * docker-compose -f /opt/tpo-monitor/docker-compose.yml exec -T postgres pg_dump -U tpo tpo_monitor | gzip > /opt/tpo-monitor/backups/tpo_$(date +\%F).sql.gz
  ```
- **Post-Deploy Verification:**
  1. `docker-compose ps` shows `postgres` and `app` healthy.
  2. `curl -s http://127.0.0.1:8000/health` returns `db_status: "ok"` and `status: "HEALTHY"`.
  3. Restart containers (`docker-compose restart`) and reboot VPS (`sudo reboot`): confirm monitoring resumes, baseline is not repeated, and no duplicate Telegram alerts are sent.
