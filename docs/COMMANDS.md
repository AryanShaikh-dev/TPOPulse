# TPO-Pulse — Operations & Commands Cheat Sheet

Quick copy-paste commands for managing your Azure VM deployment.

---

## 1. Connect to the Azure VM

Run in **Windows PowerShell** on your laptop:
```powershell
ssh -i "D:\Programming\TPO-Pulse\tpo-monitor-vm_key.pem" aryanshaikh@100.123.212.121
```
*(If your VM was stopped/started in Azure Portal and its IP changed, replace `172.198.139.236` with the new Public IP from Azure Portal → Overview.)*

Once inside the VM, always go to the project folder:
```bash
cd /opt/tpo-monitor
```

---

## 2. Check Health & Container Logs (on the VM)

```bash
# Check monitor health, auth state, and last poll time
curl -s http://127.0.0.1:8000/health

# Check running containers
docker compose ps

# View last 30 lines of app logs (or add -f to stream live)
docker compose logs --tail=30 app
docker compose logs -f app
```

---

## 3. What to Do When `AUTH_EXPIRED` or `HEARTBEAT WARNING` Arrives

Because the TPO portal enforces a ~2-hour session limit and requires Google Authenticator MFA, re-login inside the VM's persistent Chrome profile via noVNC:

1. **In your VM SSH window**, stop `app` (to release the Chrome profile lock) and start the fast `1024x768x16` noVNC login container:
   ```bash
   cd /opt/tpo-monitor
   docker compose stop app
   docker compose run --rm -p 127.0.0.1:6080:6080 app sh -c "Xvfb :99 -screen 0 1024x768x16 -nolisten tcp & sleep 1 && x11vnc -display :99 -localhost -nopw -forever -rfbport 5900 & websockify --web=/usr/share/novnc/ 0.0.0.0:6080 127.0.0.1:5900 & sleep 2 && python -m scripts.login --no-verify"
   ```
2. **In a new Windows PowerShell window**, open the SSH tunnel:
   ```powershell
   ssh -i "D:\Programming\TPO-Pulse\tpo-monitor-vm_key.pem" -L 6080:127.0.0.1:6080 aryanshaikh@172.198.139.236
   ```
3. **In your laptop browser**, open `http://127.0.0.1:6080/vnc.html` → click **Connect**.
   - Log in with your student credentials + Google Authenticator MFA until `/home` loads.
4. **In your VM SSH window**, press **Enter**, then start the monitor back up:
   ```bash
   docker compose up -d
   ```
5. Close the `6080` PowerShell tunnel window (`Ctrl+C` or `exit`).

---

## 4. Inspect PostgreSQL (Logs, Notifications, Companies)

### View recent poll cycles (`monitoring_logs`)
```bash
docker compose exec postgres psql -U tpo -d tpo_monitor -c "SELECT id, started_at AT TIME ZONE 'Asia/Kolkata' AS started_ist, outcome, companies_received, new_count, updated_count, duration_ms, LEFT(error_summary, 120) AS err FROM monitoring_logs ORDER BY id DESC LIMIT 15;"
```

### View Telegram alert history (`notification_logs`)
```bash
docker compose exec postgres psql -U tpo -d tpo_monitor -c "SELECT id, event_type, dedupe_key, status, attempts, created_at AT TIME ZONE 'Asia/Kolkata' AS created_ist, sent_at AT TIME ZONE 'Asia/Kolkata' AS sent_ist, last_error FROM notification_logs ORDER BY id DESC LIMIT 15;"
```

### View stored companies (`companies`)
```bash
docker compose exec postgres psql -U tpo -d tpo_monitor -c "SELECT id, company, company_code, placement_type, is_active, reg_end_date, first_seen_at AT TIME ZONE 'Asia/Kolkata' AS first_seen_ist FROM companies ORDER BY first_seen_at DESC;"
```

### View detected company changes (`company_changes`)
```bash
docker compose exec postgres psql -U tpo -d tpo_monitor -c "SELECT id, company_id, detected_at AT TIME ZONE 'Asia/Kolkata' AS detected_ist, diff_json FROM company_changes ORDER BY id DESC LIMIT 10;"
```

### View monitor state (`monitor_state`)
```bash
docker compose exec postgres psql -U tpo -d tpo_monitor -c "SELECT current_state, auth_state, baseline_completed_at AT TIME ZONE 'Asia/Kolkata' AS baseline_ist, last_successful_poll_at AT TIME ZONE 'Asia/Kolkata' AS last_poll_ist, last_error_category FROM monitor_state;"
```

---

## 5. Test Telegram & Update `.env` Settings

### Send a test Telegram message
```bash
docker compose exec app python -m scripts.test_telegram
```

### Edit `.env` (polling interval, heartbeat hours, cooldown, chat ID)
```bash
cd /opt/tpo-monitor
nano .env
```
Save (`Ctrl+O`, `Enter`, `Ctrl+X`), then apply changes:
```bash
docker compose up -d --force-recreate app
```

---

## 6. Start, Stop, Rebuild & Backup

### Restart or stop containers (safe — keeps database & Chrome profile)
```bash
cd /opt/tpo-monitor
docker compose restart app      # Restart app only
docker compose down             # Stop all containers cleanly (NEVER add -v)
docker compose up -d            # Start all containers
```

### Push updated code from laptop & rebuild
In **Windows PowerShell**:
```powershell
scp -i "D:\Programming\TPO-Pulse\tpo-monitor-vm_key.pem" D:\Programming\TPO-Pulse\TPOPulse\app\... aryanshaikh@172.198.139.236:/opt/tpo-monitor/app/...
```
On the **VM**:
```bash
cd /opt/tpo-monitor
docker compose up -d --build app
```

### Manual PostgreSQL backup
```bash
docker compose exec -T postgres pg_dump -U tpo tpo_monitor | gzip > /opt/tpo-monitor/backups/tpo_manual_$(date +%F).sql.gz
```

