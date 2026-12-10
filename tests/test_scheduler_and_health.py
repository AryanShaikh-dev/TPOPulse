"""Tests for Phase 6: Scheduler, Section 10 error matrix, health endpoint, and E2E recovery."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import respx
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.schemas import CompanyRecord
from app.api.types import FetchOutcome, FetchResult
from app.auth.login_job import AskCodeFn, StateHookFn
from app.auth.session_manager import SessionManager
from app.config.settings import Settings
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import Base, Company, MonitoringLog, MonitorState, NotificationLog, utcnow
from app.main import create_app
from app.monitoring.health import HealthState
from app.monitoring.scheduler import MonitorScheduler, is_quiet_hours
from app.notifications.telegram import TelegramClient


class FakeTPOClient:
    """Deterministic stub implementing `TPOClientProtocol`."""

    def __init__(self, results: list[FetchResult]) -> None:
        self._results = list(results)
        self.calls = 0

    async def fetch_companies(self) -> FetchResult:
        res = self._results[self.calls]
        self.calls += 1
        return res

    async def check_auth(self) -> FetchResult:
        return FetchResult(outcome=FetchOutcome.OK, http_status=200)

    async def login(
        self,
        ask_user: AskCodeFn,
        *,
        on_state_change: StateHookFn | None = None,
    ) -> FetchResult:
        return FetchResult(outcome=FetchOutcome.OK, http_status=200)


def _ok_result(records: list[dict[str, object]]) -> FetchResult:
    parsed = [CompanyRecord.model_validate(r) for r in records]
    return FetchResult(
        outcome=FetchOutcome.OK,
        http_status=200,
        companies=parsed,
        raw_records=[dict(r) for r in records],
    )


def _make_sf(db_url: str = "sqlite:///:memory:") -> sessionmaker[Session]:
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def _settings(profile_dir: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "browser_profile_dir": profile_dir,
        "poll_interval_seconds": 900,
        "poll_jitter_ratio": 0.0,
        "telegram_bot_token": "123:BOT_SECRET",
        "telegram_chat_id": "555",
        "telegram_rate_limit_seconds": 0.0,
        "degraded_alert_threshold": 1,
        "admin_api_key": "super-admin-key",
        "quiet_hours_enabled": False,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_e2e_new_company_and_restart_no_duplicate(tmp_path: Path) -> None:
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()
    sf = _make_sf()
    cfg = _settings(profile_dir)

    c1: dict[str, object] = {"id": 10, "company": "Alpha", "isactive": True}
    c2: dict[str, object] = {"id": 11, "company": "Beta", "isactive": True}
    fake_tpo = FakeTPOClient(
        [
            _ok_result([c1]),
            _ok_result([c1, c2]),
            _ok_result([c1, c2]),
        ]
    )

    async def _run() -> None:
        mgr = SessionManager(profile_dir)
        mgr.load()

        with respx.mock(base_url="https://api.telegram.org") as tg_mock:
            tg_route = tg_mock.post("/bot123:BOT_SECRET/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
            )

            async with TelegramClient(cfg) as tg:
                sched = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=fake_tpo,
                    telegram_client=tg,
                )
                r1 = await sched.run_once()
                assert r1.health_state == HealthState.HEALTHY
                assert r1.outbox_sent == 0

                r2 = await sched.run_once()
                assert r2.new_count == 1
                assert r2.outbox_sent == 1

                # Simulated restart with new scheduler instance
                sched_restarted = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=fake_tpo,
                    telegram_client=tg,
                )
                r3 = await sched_restarted.run_once()
                assert r3.new_count == 0
                assert r3.outbox_sent == 0
                assert tg_route.call_count == 1

    asyncio.run(_run())


def test_error_matrix_auth_pause_retry_after_and_shrink(tmp_path: Path) -> None:
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()
    sf = _make_sf()
    cfg = _settings(profile_dir)

    c1: dict[str, object] = {"id": 10, "company": "Alpha", "isactive": True}
    fake_tpo = FakeTPOClient(
        [
            _ok_result([c1]),
            FetchResult(outcome=FetchOutcome.NETWORK_ERROR, error_detail="timeout"),
            FetchResult(
                outcome=FetchOutcome.RATE_LIMITED,
                http_status=429,
                retry_after_seconds=1200.0,
                error_detail="Rate limited",
            ),
            _ok_result([]),
            FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                http_status=401,
                error_detail="Login form detected",
            ),
        ]
    )

    async def _run() -> None:
        mgr = SessionManager(profile_dir)
        mgr.load()

        with respx.mock(base_url="https://api.telegram.org") as tg_mock:
            tg_mock.post("/bot123:BOT_SECRET/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})
            )

            async with TelegramClient(cfg) as tg:
                sched = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=fake_tpo,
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

                # Next cycle while expired must pause and NOT call fetch_companies
                r_paused = await sched.run_once()
                assert r_paused.paused is True
                assert fake_tpo.calls == 5

    asyncio.run(_run())

    with db_session(sf) as db:
        assert db.scalar(select(func.count()).select_from(Company)) == 1
        assert db.scalar(select(func.count()).select_from(MonitoringLog)) == 5


def test_heartbeat_stale_alert(tmp_path: Path) -> None:
    profile_dir = tmp_path / "chrome_profile"
    # Profile dir intentionally not created -> polling paused, heartbeat still fires
    sf = _make_sf()
    cfg = _settings(profile_dir, heartbeat_alert_hours=1.0)

    with db_session(sf) as db:
        db.add(
            MonitorState(
                id=1,
                last_successful_poll_at=utcnow() - timedelta(hours=3),
                updated_at=utcnow(),
            )
        )

    async def _run() -> None:
        mgr = SessionManager(profile_dir)
        with respx.mock(base_url="https://api.telegram.org") as tg_mock:
            tg_route = tg_mock.post("/bot123:BOT_SECRET/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
            )
            async with TelegramClient(cfg) as tg:
                sched = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=FakeTPOClient([]),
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
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()
    db_file = tmp_path / "app.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)

    cfg = _settings(profile_dir, database_url=db_url)
    app = create_app(cfg, enable_scheduler=False)

    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["db_status"] == "ok"
        assert "BOT_SECRET" not in json.dumps(data)

        bad_reload = client.post("/admin/reload-session", headers={"X-Admin-Key": "wrong"})
        assert bad_reload.status_code == 401

        ok_reload = client.post(
            "/admin/reload-session", headers={"X-Admin-Key": "super-admin-key"}
        )
        assert ok_reload.status_code == 200
        assert ok_reload.json()["reloaded"] is True


def test_quiet_hours_skips_scheduled_but_allows_manual(tmp_path: Path) -> None:
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()
    sf = _make_sf()
    cfg = _settings(
        profile_dir,
        quiet_hours_enabled=True,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
        quiet_hours_timezone="Asia/Kolkata",
    )
    ist = ZoneInfo("Asia/Kolkata")
    assert is_quiet_hours(cfg, datetime(2026, 12, 9, 23, 30, tzinfo=ist)) is True
    assert is_quiet_hours(cfg, datetime(2026, 12, 10, 2, 0, tzinfo=ist)) is True
    assert is_quiet_hours(cfg, datetime(2026, 12, 10, 6, 59, tzinfo=ist)) is True
    assert is_quiet_hours(cfg, datetime(2026, 12, 10, 7, 0, tzinfo=ist)) is False
    assert is_quiet_hours(cfg, datetime(2026, 12, 9, 22, 59, tzinfo=ist)) is False

    fake_tpo = FakeTPOClient([_ok_result([{"id": 10, "company": "Alpha", "isactive": True}])])
    mgr = SessionManager(profile_dir)
    mgr.load()

    async def _run() -> None:
        with respx.mock(base_url="https://api.telegram.org"):
            async with TelegramClient(cfg) as tg:
                sched = MonitorScheduler(
                    settings=cfg,
                    session_factory=sf,
                    session_manager=mgr,
                    tpo_client=fake_tpo,
                    telegram_client=tg,
                )
                quiet_dt = datetime(2026, 12, 10, 1, 30, tzinfo=ist)
                r_sched = await sched.run_once(trigger="scheduled", now_override=quiet_dt)
                assert r_sched.paused is True
                assert r_sched.health_state == HealthState.PAUSED
                assert fake_tpo.calls == 0

                # Manual poll still runs during quiet hours
                r_manual = await sched.run_once(trigger="manual", now_override=quiet_dt)
                assert r_manual.paused is False
                assert r_manual.health_state == HealthState.HEALTHY
                assert fake_tpo.calls == 1

    asyncio.run(_run())
