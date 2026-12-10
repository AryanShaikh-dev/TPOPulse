"""Tests for Task 4: Cost Guard maths, price caching/fallback, and threshold alerts."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.config.settings import Settings
from app.cost_guard import (
    clear_price_cache,
    compute_cost_estimate,
    fetch_hourly_price_usd,
    record_vm_boot,
    record_vm_shutdown,
    run_cost_guard_tick,
)
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import Base, NotificationLog, VmUptime
from app.notifications.formatter import format_notification


def test_cost_estimator_math_with_fixed_price_and_uptime(tmp_path: Path) -> None:
    db_file = tmp_path / "cost_math.db"
    cfg = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        hourly_price_usd=0.02,
        disk_ip_usd_per_month=6.0,
        credit_total_usd=100.0,
        credit_start_date="2026-12-01",
    )
    engine = create_db_engine(cfg.database_url)
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)

    # 30 days elapsed (2026-12-01 00:00Z -> 2026-12-31 00:00Z), 100 hours uptime
    now = datetime(2026, 12, 31, 0, 0, tzinfo=UTC)
    with db_session(sf) as db:
        db.add(
            VmUptime(
                boot_at=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
                shutdown_at=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),  # 60h
                last_heartbeat_at=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
            )
        )
        db.add(
            VmUptime(
                boot_at=datetime(2026, 12, 29, 8, 0, tzinfo=UTC),
                shutdown_at=None,  # 40h until `now`
                last_heartbeat_at=now,
            )
        )

    with db_session(sf) as db:
        est = compute_cost_estimate(
            db,
            cfg,
            hourly_price_usd=0.02,
            price_source="fixed_test",
            now=now,
        )

    assert est.uptime_hours == 100.0
    assert est.compute_usd == 2.0  # 100h * $0.02
    assert est.extras_usd == 6.0  # (30 / 30) * $6.00
    assert est.estimated_spend_usd == 8.0
    assert est.remaining_credit_usd == 92.0
    assert est.pct_used == 8.0
    assert est.projected_end_date is not None


@pytest.mark.anyio
async def test_fetch_hourly_price_caches_and_falls_back() -> None:
    clear_price_cache()
    cfg = Settings(hourly_price_usd=0.0199)

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "Items": [
                    {
                        "meterName": "B2als v2",
                        "productName": "Virtual Machines Bs Series",
                        "unitOfMeasure": "1 Hour",
                        "retailPrice": 0.0156,
                    }
                ]
            },
        )

    price, source = await fetch_hourly_price_usd(
        cfg, transport=httpx.MockTransport(_ok_handler)
    )
    assert price == pytest.approx(0.0156)
    assert source == "azure_retail_api"

    clear_price_cache()

    def _fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    price_fb, source_fb = await fetch_hourly_price_usd(
        cfg, transport=httpx.MockTransport(_fail_handler)
    )
    assert price_fb == pytest.approx(0.0199)
    assert source_fb == "env_fallback"


@pytest.mark.anyio
async def test_cost_guard_tick_queues_daily_report_and_threshold_alerts(tmp_path: Path) -> None:
    clear_price_cache()
    db_file = tmp_path / "cost_tick.db"
    cfg = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        hourly_price_usd=1.0,
        disk_ip_usd_per_month=0.0,
        credit_total_usd=100.0,
        credit_start_date="2026-12-01",
    )
    engine = create_db_engine(cfg.database_url)
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)

    # 80 hours * $1/h = $80 => 80% used (crosses 50% and 75%, not 90%)
    boot = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    record_vm_boot(sf, now=boot)
    now_ist_0830 = boot + timedelta(hours=80)  # 2026-12-13 08:00 UTC = 13:30 IST (> 08:00 IST)

    # Pre-seed cache so no live HTTP request is made
    from app import cost_guard

    cost_guard._price_cache[(cfg.azure_vm_sku, cfg.azure_region)] = cost_guard._PriceCacheEntry(
        price_usd=1.0, source="test_cache", fetched_at_mono=1e18
    )

    est = await run_cost_guard_tick(settings=cfg, session_factory=sf, now=now_ist_0830)
    assert est is not None
    assert est.pct_used == 80.0

    # Run a second time same day -> should not duplicate report or alerts
    await run_cost_guard_tick(settings=cfg, session_factory=sf, now=now_ist_0830)
    record_vm_shutdown(sf, now=now_ist_0830)

    with db_session(sf) as db:
        reports = db.scalars(
            select(NotificationLog).where(NotificationLog.event_type == "COST_REPORT")
        ).all()
        alerts = db.scalars(
            select(NotificationLog).where(NotificationLog.event_type == "COST_ALERT")
        ).all()
        assert len(reports) == 1
        assert len(alerts) == 2
        assert "ESTIMATE" in format_notification("COST_REPORT", reports[0].payload)
        assert "ESTIMATE" in format_notification("COST_ALERT", alerts[0].payload)
