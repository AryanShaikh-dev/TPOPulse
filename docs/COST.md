# TPO-Pulse — Cost Control & Auto-Schedule Runbook

This runbook configures TPO-Pulse to run ~16 hours/day (`07:00–23:00 IST`) on an Azure `Standard_B2als_v2` VM (Ubuntu 24.04), deallocate overnight so compute billing stops, and track **estimated** credit burn.

> **Note:** All cost figures shown by `app/cost_guard.py`, `/cost`, Telegram reports, and the dashboard card are **estimates** (`uptime hours × Azure public retail price + pro-rated disk/IP`). Always rely on Azure Cost Management for official billing.

---

## 1. Resize the Azure VM

1. Open **Azure Portal → Virtual machines → `tpo-monitor-vm` → Availability + scale → Size**.
2. Select **`Standard_B2als_v2`** (2 vCPU, 4 GiB RAM) and click **Resize**.
3. Wait 1–2 minutes for the VM to reboot and verify `free -h` shows ~`3.8Gi–4.0Gi` RAM.

---

## 2. Enable System-Assigned Managed Identity (VM Self-Deallocate)

1. In Azure Portal → **`tpo-monitor-vm` → Security → Identity → System assigned**.
2. Set **Status** to **On** and click **Save**.
3. Click **Azure role assignments → + Add role assignment**:
   - **Scope:** `Resource` (this VM only — least privilege)
   - **Role:** Custom role with `Microsoft.Compute/virtualMachines/read` and `Microsoft.Compute/virtualMachines/deallocate/action` (or `Virtual Machine Contributor` scoped strictly to this single VM).
4. Install Azure CLI on the VM if not already installed (`curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash`).

---

## 3. Configure GitHub OIDC for 07:00 IST Auto-Start

GitHub Actions uses `.github/workflows/vm-start.yml` (copied in `ops/vm-start.yml`) to run `az vm start` at `01:30 UTC` (`07:00 IST`) with **no stored secrets**.

### Custom Role (`ops/vm-start-role.json`)
```json
{
  "Name": "TPO-Pulse VM Starter",
  "IsCustom": true,
  "Description": "Least-privilege role to read, start, and deallocate a single Azure VM.",
  "Actions": [
    "Microsoft.Compute/virtualMachines/read",
    "Microsoft.Compute/virtualMachines/start/action",
    "Microsoft.Compute/virtualMachines/deallocate/action"
  ],
  "NotActions": [],
  "DataActions": [],
  "NotDataActions": [],
  "AssignableScopes": [
    "/subscriptions/<SUBSCRIPTION_ID>/resourceGroups/<RESOURCE_GROUP>/providers/Microsoft.Compute/virtualMachines/<VM_NAME>"
  ]
}
```

### Setup Commands (run locally with `az` logged in)
```bash
export SUBSCRIPTION_ID="<your-subscription-id>"
export RESOURCE_GROUP="<your-resource-group>"
export VM_NAME="tpo-monitor-vm"
export GITHUB_OWNER="<your-github-username>"
export GITHUB_REPO="TPOPulse"

# Preview first:
bash ops/setup_oidc.sh --dry-run

# Apply:
bash ops/setup_oidc.sh
```
Then add the printed values in GitHub → **Settings → Secrets and variables → Actions → Variables**:
- `AZURE_CLIENT_ID`
- `AZURE_TENANT_ID`
- `AZURE_SUBSCRIPTION_ID`
- `AZURE_RESOURCE_GROUP`
- `AZURE_VM_NAME`

---

## 4. Install Nightly Shutdown & Hygiene Timers on the VM

On the VM in `/opt/tpo-monitor`:
```bash
chmod +x ops/nightly_shutdown.sh ops/setup_hygiene.sh

# Dry-run first:
./ops/nightly_shutdown.sh --dry-run
./ops/setup_hygiene.sh --dry-run

# Install systemd timers & journald cap (200M):
./ops/setup_hygiene.sh
systemctl list-timers --all | grep tpo-
```

---

## 5. Shutdown Backstop (23:30 IST) & Budget Alert

1. **GitHub Actions backstop (`.github/workflows/vm-stop-backstop.yml`):**
   - Azure's built-in Auto-shutdown (`Microsoft.DevTestLab/schedules`) is not available in `indiasouthcentral`.
   - Instead, `.github/workflows/vm-stop-backstop.yml` runs at `18:00 UTC` (`23:30 IST`) via the same OIDC identity and deallocates the VM if it is not already `VM deallocated`.
   - *(In regions that do support Auto-shutdown, you can optionally enable it under **VM → Operations → Auto-shutdown** at `23:30 IST` as well.)*

2. **Azure Budget Alert:**
   - Azure Portal → **Cost Management + Billing → Budgets → + Add**.
   - Set budget amount to your credit (e.g. `$100`), alert conditions at `50%`, `75%`, and `90%` actual/forecasted, and add your email.

---

## 6. Cost Guard Environment Variables (`.env`)

```dotenv
AZURE_VM_SKU=Standard_B2als_v2
AZURE_REGION=indiasouthcentral
HOURLY_PRICE_USD=0.0156
DISK_IP_USD_PER_MONTH=6.0
CREDIT_TOTAL_USD=100.0
CREDIT_START_DATE=2026-12-10
COST_REPORT_HOUR_IST=8
# Optional: set to e.g. 95 to auto-deallocate when estimated credit burn hits 95%
# AUTO_DEALLOCATE_AT_PCT=95
```

---

## 7. Overriding the Schedule (Manual Start)

- **Azure Portal:** Go to **`tpo-monitor-vm` → Overview → Start**.
- **GitHub Actions:** Go to **Actions → Start TPO-Pulse VM (07:00 IST) → Run workflow** (`workflow_dispatch`).
- Once the VM boots, TPO-Pulse sets `AUTH_REQUIRED` and sends `"VM started. Send /login to authenticate."` on Telegram.

---

## 8. Deallocation Verification Checklist

Compute billing **only** stops when the VM is **Stopped (deallocated)** (an OS-level `shutdown` leaves it in `Stopped` and still bills compute!). Verify after 22:55 IST:

- [ ] Telegram received `"VM going offline until 07:00. Send /login after it starts."`
- [ ] Azure Portal → **`tpo-monitor-vm` → Overview → Status** reads **`Stopped (deallocated)`** (not `Stopped`).
- [ ] Or via CLI: `az vm get-instance-view -g <RG> -n tpo-monitor-vm --query "instanceView.statuses[?starts_with(code,'PowerState/')].displayStatus" -o tsv` outputs **`VM deallocated`**.
- [ ] After 07:00 IST start, Telegram receives `"VM started. Send /login to authenticate."` and `/cost` shows updated uptime hours.

