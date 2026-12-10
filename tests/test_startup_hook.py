"""Tests for Task 3: app startup hook sets AUTH_REQUIRED and queues one boot alert."""

from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.session_manager import AuthState
from app.config.settings import Settings
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import AuthStateRecord, Base, NotificationLog
from app.main import create_app
from app.notifications.formatter import format_notification


class _DummyBrowserClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def __aenter__(self) -> "_DummyBrowserClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


def test_startup_hook_sets_auth_required_and_queues_single_message(tmp_path: Path) -> None:
    db_file = tmp_path / "startup_test.db"
    cfg = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        browser_profile_dir=tmp_path / "chrome_profile",
    )
    engine = create_db_engine(cfg.database_url)
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)

    with patch("app.main.ProfileBrowserClient", _DummyBrowserClient):
        app = create_app(cfg, enable_scheduler=False)
        with TestClient(app) as client:
            res = client.get("/health")
            assert res.status_code == 200
            data = res.json()
            assert data["auth"]["state"] == AuthState.AUTH_REQUIRED.value

    with db_session(sf) as db:
        auth_rec = db.get(AuthStateRecord, 1)
        assert auth_rec is not None
        assert auth_rec.state == AuthState.AUTH_REQUIRED.value

        rows = db.scalars(
            select(NotificationLog).where(NotificationLog.event_type == "VM_LIFECYCLE")
        ).all()
        assert len(rows) == 1
        assert rows[0].status == "pending"
        assert rows[0].payload["message"] == "VM started. Send /login to authenticate."
        assert format_notification("VM_LIFECYCLE", rows[0].payload) == (
            "VM started. Send /login to authenticate."
        )

