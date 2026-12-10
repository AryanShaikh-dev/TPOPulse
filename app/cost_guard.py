"""Cost guard module: VM uptime tracking, retail price lookup, and credit burn estimates."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import Settings
from app.database.connection import db_session
from app.database.models import NotificationLog, VmUptime, utcnow
from app.notifications.outbox import enqueue_rate_limited_alert
from app.utils.logger import get_logger

logger = get_logger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_PRICE_API_URL = "https://prices.azure.com/api/retail/prices"
_PRICE_CACHE_TTL_SECONDS = 86400.0
_ALERT_THRESHOLDS = (50, 75, 90)


@dataclass(slots=True)
class _PriceCacheEntry:
    price_usd: float
    source: str
    fetched_at_mono: float


_price_cache: dict[tuple[str, str], _PriceCacheEntry] = {}


@dataclass(slots=True)
class CostEstimate:
    """Estimated VM + disk/IP spend and credit burn (all figures are estimates)."""

    uptime_hours: float
    hourly_price_usd: float
    price_source: str
    compute_usd: float
    extras_usd: float
    estimated_spend_usd: float
    credit_total_usd: float
    remaining_credit_usd: float
    pct_used: float
    daily_burn_usd: float
    projected_end_date: str | None
    start_date: str


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def clear_price_cache() -> None:
    """Clear the in-memory Azure retail price cache (useful for tests)."""
    _price_cache.clear()


async def fetch_hourly_price_usd(
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[float, str]:
    """Fetch hourly Linux VM retail price from Azure Retail Prices API (24h cache)."""
    key = (settings.azure_vm_sku, settings.azure_region)
    cached = _price_cache.get(key)
    now_mono = time.monotonic()
    if cached is not None and (now_mono - cached.fetched_at_mono) < _PRICE_CACHE_TTL_SECONDS:
        return cached.price_usd, cached.source

    odata_filter = (
        f"serviceName eq 'Virtual Machines' "
        f"and armSkuName eq '{settings.azure_vm_sku}' "
        f"and armRegionName eq '{settings.azure_region}' "
        f"and priceType eq 'Consumption'"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport) as client:
            resp = await client.get(_PRICE_API_URL, params={"$filter": odata_filter})
            resp.raise_for_status()
            items: list[dict[str, Any]] = resp.json().get("Items", [])
            for item in items:
                meter = str(item.get("meterName") or "")
                product = str(item.get("productName") or "")
                if "Spot" in meter or "Low Priority" in meter or "Windows" in product:
                    continue
                if item.get("unitOfMeasure") != "1 Hour":
                    continue
                price = float(item["retailPrice"])
                if price > 0:
                    _price_cache[key] = _PriceCacheEntry(
                        price_usd=price,
                        source="azure_retail_api",
                        fetched_at_mono=now_mono,
                    )
                    return price, "azure_retail_api"
    except Exception as exc:
        logger.warning("Azure retail price lookup failed; using fallback: %s", exc)

    _price_cache[key] = _PriceCacheEntry(
        price_usd=settings.hourly_price_usd,
        source="env_fallback",
        fetched_at_mono=now_mono,
    )
    return settings.hourly_price_usd, "env_fallback"


def record_vm_boot(session_factory: sessionmaker[Session], *, now: datetime | None = None) -> None:
    """Close any stale open uptime row and record a new boot row."""
    ts = _ensure_utc(now or utcnow())
    with contextlib.suppress(Exception), db_session(session_factory) as db:
        open_rows = db.scalars(select(VmUptime).where(VmUptime.shutdown_at.is_(None))).all()
        for row in open_rows:
            row.shutdown_at = row.last_heartbeat_at or row.boot_at
        db.add(VmUptime(boot_at=ts, last_heartbeat_at=ts))


def touch_vm_uptime(session_factory: sessionmaker[Session], *, now: datetime | None = None) -> None:
    """Update last_heartbeat_at on the active uptime row."""
    ts = _ensure_utc(now or utcnow())
    with contextlib.suppress(Exception), db_session(session_factory) as db:
        latest = db.scalar(
            select(VmUptime)
            .where(VmUptime.shutdown_at.is_(None))
            .order_by(VmUptime.id.desc())
            .limit(1)
        )
        if latest is not None:
            latest.last_heartbeat_at = ts


def record_vm_shutdown(
    session_factory: sessionmaker[Session], *, now: datetime | None = None
) -> None:
    """Mark the active uptime row as shut down."""
    ts = _ensure_utc(now or utcnow())
    with contextlib.suppress(Exception), db_session(session_factory) as db:
        open_rows = db.scalars(select(VmUptime).where(VmUptime.shutdown_at.is_(None))).all()
        for row in open_rows:
            row.shutdown_at = ts
            row.last_heartbeat_at = ts


def _parse_start_date(settings: Settings, rows: list[VmUptime], now_utc: datetime) -> datetime:
    if settings.credit_start_date:
        parsed = date.fromisoformat(settings.credit_start_date.strip())
        return datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC)
    if rows:
        return min(_ensure_utc(r.boot_at) for r in rows)
    return datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=UTC)


def compute_cost_estimate(
    db: Session,
    settings: Settings,
    *,
    hourly_price_usd: float,
    price_source: str = "azure_retail_api",
    now: datetime | None = None,
) -> CostEstimate:
    """Compute estimated VM + disk/IP spend and remaining credit from vm_uptime rows."""
    now_utc = _ensure_utc(now or utcnow())
    rows = list(db.scalars(select(VmUptime).order_by(VmUptime.boot_at.asc())).all())
    start_dt = _parse_start_date(settings, rows, now_utc)

    total_seconds = 0.0
    for row in rows:
        boot = _ensure_utc(row.boot_at)
        end = _ensure_utc(row.shutdown_at) if row.shutdown_at is not None else now_utc
        if end <= start_dt:
            continue
        effective_start = max(boot, start_dt)
        if end > effective_start:
            total_seconds += (end - effective_start).total_seconds()

    uptime_hours = total_seconds / 3600.0
    compute_usd = uptime_hours * hourly_price_usd

    days_elapsed = max(1.0, (now_utc - start_dt).total_seconds() / 86400.0)
    extras_usd = (days_elapsed / 30.0) * settings.disk_ip_usd_per_month
    estimated_spend_usd = compute_usd + extras_usd
    remaining_credit_usd = max(0.0, settings.credit_total_usd - estimated_spend_usd)
    pct_used = min(999.9, (estimated_spend_usd / settings.credit_total_usd) * 100.0)
    daily_burn_usd = estimated_spend_usd / days_elapsed

    projected_end_date: str | None = None
    if remaining_credit_usd <= 0.0:
        projected_end_date = now_utc.astimezone(_IST).date().isoformat()
    elif daily_burn_usd > 0.0:
        days_left = remaining_credit_usd / daily_burn_usd
        end_dt = (now_utc + timedelta(days=days_left)).astimezone(_IST)
        projected_end_date = end_dt.date().isoformat()

    return CostEstimate(
        uptime_hours=round(uptime_hours, 2),
        hourly_price_usd=round(hourly_price_usd, 5),
        price_source=price_source,
        compute_usd=round(compute_usd, 2),
        extras_usd=round(extras_usd, 2),
        estimated_spend_usd=round(estimated_spend_usd, 2),
        credit_total_usd=round(settings.credit_total_usd, 2),
        remaining_credit_usd=round(remaining_credit_usd, 2),
        pct_used=round(pct_used, 1),
        daily_burn_usd=round(daily_burn_usd, 2),
        projected_end_date=projected_end_date,
        start_date=start_dt.astimezone(_IST).date().isoformat(),
    )


def _enqueue_once(
    db: Session,
    *,
    event_type: str,
    dedupe_key: str,
    payload: dict[str, Any],
    now: datetime,
) -> bool:
    existing = db.scalar(
        select(NotificationLog).where(NotificationLog.dedupe_key == dedupe_key).limit(1)
    )
    if existing is not None:
        return False
    db.add(
        NotificationLog(
            company_id=None,
            event_type=event_type,
            dedupe_key=dedupe_key,
            payload=payload,
            status="pending",
            created_at=now,
        )
    )
    return True


async def get_current_cost_estimate(
    settings: Settings,
    session_factory: sessionmaker[Session],
    *,
    now: datetime | None = None,
) -> CostEstimate:
    """Fetch/cached retail price and compute current cost estimate."""
    price, source = await fetch_hourly_price_usd(settings)
    with db_session(session_factory) as db:
        return compute_cost_estimate(
            db,
            settings,
            hourly_price_usd=price,
            price_source=source,
            now=now,
        )


def check_disk_usage(
    settings: Settings,
    session_factory: sessionmaker[Session],
    *,
    path: str = "/",
    threshold_pct: float = 80.0,
) -> float:
    """Return disk used % and queue a rate-limited DISK_ALERT when above threshold."""
    usage = shutil.disk_usage(path)
    used_pct = (usage.used / usage.total) * 100.0 if usage.total > 0 else 0.0
    if used_pct > threshold_pct:
        free_gb = usage.free / (1024**3)
        total_gb = usage.total / (1024**3)
        with contextlib.suppress(Exception), db_session(session_factory) as db:
            enqueue_rate_limited_alert(
                db,
                event_type="DISK_ALERT",
                alert_key="DISK_FULL",
                payload={
                    "used_pct": round(used_pct, 1),
                    "free_gb": round(free_gb, 2),
                    "total_gb": round(total_gb, 2),
                    "path": path,
                    "detected_at": utcnow().isoformat(),
                },
                cooldown_seconds=settings.alert_cooldown_seconds,
            )
    return used_pct


async def run_cost_guard_tick(
    settings: Settings,
    session_factory: sessionmaker[Session],
    *,
    now: datetime | None = None,
) -> CostEstimate | None:
    """Update uptime heartbeat, queue 08:00 IST report & 50/75/90% alerts, and enforce auto-stop."""
    now_utc = _ensure_utc(now or utcnow())
    touch_vm_uptime(session_factory, now=now_utc)
    check_disk_usage(settings, session_factory)
    est = await get_current_cost_estimate(settings, session_factory, now=now_utc)

    now_ist = now_utc.astimezone(_IST)
    ist_date = now_ist.date().isoformat()
    payload_base = {
        "uptime_hours": est.uptime_hours,
        "hourly_price_usd": est.hourly_price_usd,
        "price_source": est.price_source,
        "estimated_spend_usd": est.estimated_spend_usd,
        "credit_total_usd": est.credit_total_usd,
        "remaining_credit_usd": est.remaining_credit_usd,
        "pct_used": est.pct_used,
        "projected_end_date": est.projected_end_date,
        "detected_at": now_utc.isoformat(),
    }

    with db_session(session_factory) as db:
        if now_ist.hour >= settings.cost_report_hour_ist:
            _enqueue_once(
                db,
                event_type="COST_REPORT",
                dedupe_key=f"COST_REPORT:{ist_date}",
                payload=payload_base,
                now=now_utc,
            )

        for threshold in _ALERT_THRESHOLDS:
            if est.pct_used >= float(threshold):
                _enqueue_once(
                    db,
                    event_type="COST_ALERT",
                    dedupe_key=f"COST_ALERT:{est.start_date}:{threshold}",
                    payload={**payload_base, "threshold_pct": threshold},
                    now=now_utc,
                )

        if (
            settings.auto_deallocate_at_pct is not None
            and est.pct_used >= settings.auto_deallocate_at_pct
        ):
            queued = _enqueue_once(
                db,
                event_type="VM_LIFECYCLE",
                dedupe_key=f"AUTO_DEALLOCATE:{est.start_date}:{settings.auto_deallocate_at_pct}",
                payload={
                    "message": (
                        f"Estimated credit burn reached {est.pct_used:.1f}% "
                        f"(limit {settings.auto_deallocate_at_pct:.1f}%). "
                        "Triggering VM shutdown (will not auto-start)."
                    ),
                    "detected_at": now_utc.isoformat(),
                },
                now=now_utc,
            )
            if queued and settings.nightly_shutdown_script.exists():
                logger.warning(
                    "Auto-deallocate threshold %.1f%% reached; invoking %s",
                    settings.auto_deallocate_at_pct,
                    settings.nightly_shutdown_script,
                )
                asyncio.create_task(
                    asyncio.to_thread(
                        subprocess.run,
                        ["/bin/bash", str(settings.nightly_shutdown_script)],
                        check=False,
                    )
                )

    return est
