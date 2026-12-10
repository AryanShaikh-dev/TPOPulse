"""HTML-safe Telegram message formatters (Section 8)."""

import html
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")
_TELEGRAM_MAX_LEN = 4096
_PORTAL_URL = "https://tpo.vierp.in/"


def _esc(val: Any) -> str:
    """Escape dynamic text for Telegram HTML parse_mode, never printing None/null."""
    if val is None:
        return "Not specified"
    text = str(val).strip()
    if not text or text.lower() in ("none", "null"):
        return "Not specified"
    return html.escape(text, quote=False)


def _format_ist(iso_ts: str | None) -> str:
    if not iso_ts:
        return datetime.now(_IST).strftime("%d-%b-%Y %H:%M:%S IST")
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.astimezone(_IST).strftime("%d-%b-%Y %H:%M:%S IST")
    except ValueError:
        return _esc(iso_ts)


def _format_package(min_pkg: Any, max_pkg: Any) -> str:
    """Format package neutrally (units unconfirmed: LPA vs monthly stipend)."""
    try:
        min_val = float(min_pkg) if min_pkg is not None else None
        max_val = float(max_pkg) if max_pkg is not None else None
    except (TypeError, ValueError):
        return "Not specified"

    if (min_val is None or min_val == 0.0) and (max_val is None or max_val == 0.0):
        return "Not specified"
    if min_val is not None and max_val is not None and min_val != max_val:
        return f"{min_val:g} – {max_val:g}"
    val = max_val if max_val not in (None, 0.0) else min_val
    return f"{val:g}" if val is not None else "Not specified"


def _truncate(text: str, limit: int = _TELEGRAM_MAX_LEN) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n\n... (truncated)"
    return text[: limit - len(suffix)] + suffix


def format_new_company(payload: dict[str, Any]) -> str:
    """Format a NEW company notification."""
    reg_start = _esc(payload.get("regStartdate"))
    if payload.get("regStarttime") and reg_start != "Not specified":
        reg_start = f"{reg_start} {_esc(payload.get('regStarttime'))}"

    reg_end = _esc(payload.get("regEnddate"))
    if payload.get("regEndtime") and reg_end != "Not specified":
        reg_end = f"{reg_end} {_esc(payload.get('regEndtime'))}"

    pkg_str = _format_package(payload.get("minPackage"), payload.get("maxPackage"))
    lines = [
        "🚨 <b>NEW TPO COMPANY DETECTED</b>",
        "",
        f"<b>Company:</b> {_esc(payload.get('company'))}",
        f"<b>Company ID:</b> {_esc(payload.get('id'))}",
        f"<b>Company Code:</b> {_esc(payload.get('company_code'))}",
        "",
        f"<b>Placement Type:</b> {_esc(payload.get('placementtype'))}",
        f"<b>Package (portal value):</b> {pkg_str}",
        "",
        f"<b>Registration Start:</b> {reg_start}",
        f"<b>Registration Deadline:</b> {reg_end}",
        "",
        f"<b>Detected At:</b> {_format_ist(payload.get('detected_at'))}",
        "",
        "<b>Action:</b> Log in to the TPO portal and check the opportunity.",
        f"<b>Portal:</b> {_PORTAL_URL}",
    ]
    return _truncate("\n".join(lines))


def format_updated_company(payload: dict[str, Any]) -> str:
    """Format an UPDATED company notification with old -> new field diffs."""
    diff: dict[str, dict[str, Any]] = payload.get("diff") or {}
    diff_lines: list[str] = []
    for field_name, change in diff.items():
        old_val = _esc(change.get("old"))
        new_val = _esc(change.get("new"))
        diff_lines.append(f"• <b>{_esc(field_name)}:</b> {old_val} → {new_val}")

    if not diff_lines:
        diff_lines.append("• Details updated on portal.")

    lines = [
        "🔄 <b>TPO COMPANY UPDATED</b>",
        "",
        f"<b>Company:</b> {_esc(payload.get('company'))}",
        f"<b>Company ID:</b> {_esc(payload.get('id'))}",
        f"<b>Company Code:</b> {_esc(payload.get('company_code'))}",
        "",
        "<b>Changes:</b>",
        *diff_lines,
        "",
        f"<b>Detected At:</b> {_format_ist(payload.get('detected_at'))}",
        f"<b>Portal:</b> {_PORTAL_URL}",
    ]
    return _truncate("\n".join(lines))


def format_auth_expired(payload: dict[str, Any]) -> str:
    """Format an AUTH_EXPIRED notification with manual re-login instructions."""
    lines = [
        "🔐 <b>TPO SESSION EXPIRED — POLLING PAUSED</b>",
        "",
        f"<b>Reason:</b> {_esc(payload.get('reason'))}",
        f"<b>Detected At:</b> {_format_ist(payload.get('detected_at'))}",
        "",
        "<b>Action Required:</b>",
        "1. Open SSH-tunneled noVNC on your server (see <code>docs/RUNBOOK.md</code>).",
        "2. Run <code>scripts.login</code> and complete Google Auth MFA inside the VM profile.",
        "3. Reload session (<code>POST /admin/reload-session</code>) or restart <code>app</code>.",
    ]
    return _truncate("\n".join(lines))


def format_health_alert(payload: dict[str, Any]) -> str:
    """Format a HEALTH / HEARTBEAT / SUSPICIOUS_SHRINK / RECOVERED alert."""
    title = _esc(payload.get("title") or "TPO MONITOR HEALTH ALERT")
    lines = [
        f"⚠️ <b>{title}</b>",
        "",
        f"<b>State:</b> {_esc(payload.get('state'))}",
        f"<b>Detail:</b> {_esc(payload.get('detail'))}",
        f"<b>At:</b> {_format_ist(payload.get('detected_at'))}",
    ]
    return _truncate("\n".join(lines))


def format_expiring_soon(payload: dict[str, Any]) -> str:
    """Format an EXPIRING_SOON warning (T-10min)."""
    mins = payload.get("minutes_remaining")
    suffix = f" (~{mins} min left)" if mins is not None else ""
    return (
        f"⏳ <b>TPO SESSION EXPIRES SOON</b>{suffix}\n\n"
        "Session expires soon. Send <code>/login</code> when convenient."
    )


def format_vm_lifecycle(payload: dict[str, Any]) -> str:
    """Format a VM_LIFECYCLE startup/shutdown notification."""
    msg = str(payload.get("message") or "").strip()
    if msg:
        return _truncate(_esc(msg))
    return "VM lifecycle event."


def format_cost_report(payload: dict[str, Any]) -> str:
    """Format a daily COST_REPORT notification (all figures are estimates)."""
    spend = payload.get("estimated_spend_usd", 0.0)
    remaining = payload.get("remaining_credit_usd", 0.0)
    total = payload.get("credit_total_usd", 100.0)
    pct = payload.get("pct_used", 0.0)
    hours = payload.get("uptime_hours", 0.0)
    proj = payload.get("projected_end_date") or "N/A"
    lines = [
        "💰 <b>Daily Cost Report (ESTIMATE)</b>",
        "",
        f"• <b>Est. Spend:</b> ${spend:.2f} / ${total:.2f} ({pct:.1f}%)",
        f"• <b>Est. Remaining Credit:</b> ${remaining:.2f}",
        f"• <b>Tracked Uptime:</b> {hours:.1f} h",
        f"• <b>Projected End Date:</b> {_esc(proj)}",
    ]
    return _truncate("\n".join(lines))


def format_cost_alert(payload: dict[str, Any]) -> str:
    """Format a COST_ALERT threshold notification (all figures are estimates)."""
    thresh = payload.get("threshold_pct", 0)
    spend = payload.get("estimated_spend_usd", 0.0)
    remaining = payload.get("remaining_credit_usd", 0.0)
    total = payload.get("credit_total_usd", 100.0)
    proj = payload.get("projected_end_date") or "N/A"
    lines = [
        f"🚨 <b>Credit Burn Alert: {thresh}% (ESTIMATE)</b>",
        "",
        f"• <b>Est. Spend:</b> ${spend:.2f} / ${total:.2f}",
        f"• <b>Est. Remaining:</b> ${remaining:.2f}",
        f"• <b>Projected End Date:</b> {_esc(proj)}",
    ]
    return _truncate("\n".join(lines))


def format_disk_alert(payload: dict[str, Any]) -> str:
    """Format a DISK_ALERT (>80% disk usage) notification."""
    used_pct = payload.get("used_pct", 0.0)
    free_gb = payload.get("free_gb", 0.0)
    total_gb = payload.get("total_gb", 0.0)
    path = _esc(payload.get("path") or "/")
    lines = [
        "⚠️ <b>VM Disk Usage Alert</b>",
        "",
        f"• <b>Mount:</b> <code>{path}</code>",
        f"• <b>Used:</b> {used_pct:.1f}%",
        f"• <b>Free:</b> {free_gb:.2f} GB / {total_gb:.2f} GB",
    ]
    return _truncate("\n".join(lines))


def format_notification(event_type: str, payload: dict[str, Any]) -> str:
    """Dispatch formatting by event_type."""
    if event_type == "NEW":
        return format_new_company(payload)
    if event_type == "UPDATED":
        return format_updated_company(payload)
    if event_type == "AUTH_EXPIRED":
        return format_auth_expired(payload)
    if event_type == "EXPIRING_SOON":
        return format_expiring_soon(payload)
    if event_type == "VM_LIFECYCLE":
        return format_vm_lifecycle(payload)
    if event_type == "COST_REPORT":
        return format_cost_report(payload)
    if event_type == "COST_ALERT":
        return format_cost_alert(payload)
    if event_type == "DISK_ALERT":
        return format_disk_alert(payload)
    return format_health_alert(payload)
