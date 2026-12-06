"""Tests for Phase 6: Scheduler, Section 10 error matrix, health endpoint, and E2E recovery."""

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import httpx
import respx
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.tpo_client import TPOClient
from app.auth.session_manager import SessionManager
from app.config.settings import Settings
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import Base, Company, MonitoringLog, MonitorState, NotificationLog, utcnow
from app.main import create_app
from app.monitoring.health import HealthState
from app.monitoring.scheduler import MonitorScheduler
from app.notifications.telegram import TelegramClient


def _write_session(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "cookies": [{"name": "EPS_TOKEN", "value": "secret_tok", "domain": ".vierp.in"}],
                "origins": [],
            }
        ),
        encoding="utf-8",
    )


def _make_sf(db_url: str = "sqlite:///:memory:") -> sessionmaker[Session]:
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def _settings(session_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "session_state_path": session_path,
        "http_max_retries": 0,
        "poll_interval_seconds": 900,
        "poll_jitter_ratio": 0.0,
        "telegram_bot_token": "123:BOT_SECRET",
        "telegram_chat_id": "555",
        "telegram_rate_limit_seconds": 0.0,
        "degraded_alert_threshold": 1,
        "admin_api_key": "super-admin-key",
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_e2e_new_company_and_restart_no_duplicate(tmp_path: Path) -> None:
    session_file = tmp_path / "session.json"
    _write_session(session_file)
    sf = _make_sf()
    cfg = _settings(session_file)

    c1 = {"id": 10, "company": "Alpha", "isactive": True}
    c2 = {"id": 11, "company": "Beta", "isactive": True}

    async def _run() -> None:
        mgr = SessionManager(session_file)
        mgr.load()

        with (
            respx.mock(base_url="https://tpoapi.vierp.in") as tpo_mock,
            respx.mock(base_url="https://api.telegram.org") as tg_mock,
        ):
            tpo_mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                side_effect=[
                    httpx.Response(200, json={"status": "200", "company_list": [c1]}),
                    httpx.Response(200, json={"status": "200", "company_list": [c1, c2]}),
                    httpx.Response(200, json={"status": "200", "company_list": [c1, c2]}),
                ]
            )
            tg_route = tg_mock.post("/bot123:BOT_SECRET/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
            )

            async with TPOClient(cfg) as tpo, TelegramClient(cfg) as tg:
                sched = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=tpo,
                    telegram_client=tg,
                )
                # Cycle 1: baseline -> 0 telegram alerts
                r1 = await sched.run_once()
                assert r1.health_state == HealthState.HEALTHY
                assert r1.outbox_sent == 0

                # Cycle 2: new company c2 -> 1 telegram alert
                r2 = await sched.run_once()
                assert r2.new_count == 1
                assert r2.outbox_sent == 1

                # Simulated restart with new scheduler instance
                sched_restarted = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=tpo,
                    telegram_client=tg,
                )
                r3 = await sched_restarted.run_once()
                assert r3.new_count == 0
                assert r3.outbox_sent == 0
                assert tg_route.call_count == 1

    asyncio.run(_run())


def test_error_matrix_auth_pause_retry_after_and_shrink(tmp_path: Path) -> None:
    session_file = tmp_path / "session.json"
    _write_session(session_file)
    sf = _make_sf()
    cfg = _settings(session_file)

    c1 = {"id": 10, "company": "Alpha", "isactive": True}

    async def _run() -> None:
        mgr = SessionManager(session_file)
        mgr.load()

        with (
            respx.mock(base_url="https://tpoapi.vierp.in") as tpo_mock,
            respx.mock(base_url="https://api.telegram.org") as tg_mock,
        ):
            tpo_route = tpo_mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                side_effect=[
                    httpx.Response(200, json={"status": "200", "company_list": [c1]}),
                    httpx.ConnectTimeout("timeout"),
                    httpx.Response(429, headers={"Retry-After": "1200"}),
                    httpx.Response(200, json={"status": "200", "company_list": []}),
                    httpx.Response(401),
                ]
            )
            tg_mock.post("/bot123:BOT_SECRET/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})
            )

            async with TPOClient(cfg) as tpo, TelegramClient(cfg) as tg:
                sched = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=tpo,
                    telegram_client=tg,
                )
                await sched.run_once()  # baseline

                r_net = await sched.run_once()
                assert r_net.health_state == HealthState.DEGRADED
                assert r_net.error_category == "network_error"

                r_429 = await sched.run_once()
                assert r_429.health_state == HealthState.DEGRADED
                assert sched.compute_next_delay_seconds() >= 1200.0

                r_empty = await sched.run_once()
                assert r_empty.health_state == HealthState.DEGRADED
                assert r_empty.error_category == "suspicious_shrink"

                r_auth = await sched.run_once()
                assert r_auth.health_state == HealthState.AUTH_REQUIRED

                # Next cycle while expired must pause and NOT hit TPO API
                r_paused = await sched.run_once()
                assert r_paused.paused is True
                assert tpo_route.call_count == 5

    asyncio.run(_run())

    with db_session(sf) as db:
        assert db.scalar(select(func.count()).select_from(Company)) == 1
        assert db.scalar(select(func.count()).select_from(MonitoringLog)) == 5


def test_heartbeat_stale_alert(tmp_path: Path) -> None:
    session_file = tmp_path / "session.json"
    _write_session(session_file)
    sf = _make_sf()
    cfg = _settings(session_file, heartbeat_alert_hours=1.0)

    with db_session(sf) as db:
        db.add(
            MonitorState(
                id=1,
                last_successful_poll_at=utcnow() - timedelta(hours=3),
                updated_at=utcnow(),
            )
        )

    async def _run() -> None:
        mgr = SessionManager(session_file)
        with (
            respx.mock(base_url="https://tpoapi.vierp.in"),
            respx.mock(base_url="https://api.telegram.org") as tg_mock,
        ):
            tg_route = tg_mock.post("/bot123:BOT_SECRET/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
            )
            async with TPOClient(cfg) as tpo, TelegramClient(cfg) as tg:
                sched = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=tpo,
                    telegram_client=tg,
                )
                r = await sched.run_once()
                assert r.paused is True
                assert tg_route.call_count == 1

    asyncio.run(_run())
    with db_session(sf) as db:
        notifs = db.scalars(select(NotificationLog)).all()
        assert len(notifs) == 1
        assert notifs[0].event_type == "HEALTH"
        assert notifs[0].status == "sent"


def test_fastapi_health_and_admin_reload(tmp_path: Path) -> None:
    session_file = tmp_path / "session.json"
    _write_session(session_file)
    db_file = tmp_path / "app.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)

    cfg = _settings(session_file, database_url=db_url)
    app = create_app(cfg, enable_scheduler=False)

    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["db_status"] == "ok"
        assert "secret_tok" not in json.dumps(data)
        assert "BOT_SECRET" not in json.dumps(data)

        bad_reload = client.post("/admin/reload-session", headers={"X-Admin-Key": "wrong"})
        assert bad_reload.status_code == 401

        ok_reload = client.post(
            "/admin/reload-session", headers={"X-Admin-Key": "super-admin-key"}
        )
        assert ok_reload.status_code == 200
        assert ok_reload.json()["reloaded"] is True

