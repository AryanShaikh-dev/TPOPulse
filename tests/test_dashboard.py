"""Tests for the Milestone 6 Jinja2 + HTMX web dashboard."""

import asyncio
import hashlib
import secrets
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.types import FetchOutcome, FetchResult
from app.auth.login_job import AskCodeFn, StateHookFn
from app.config.settings import Settings
from app.database.connection import create_db_engine
from app.database.models import Base


def _make_pbkdf2_hash(password: str, iterations: int = 1000) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


class _FakeBrowserClient:
    """In-memory replacement for ProfileBrowserClient in dashboard tests."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.login_gate: asyncio.Event | None = None

    async def __aenter__(self) -> "_FakeBrowserClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def fetch_companies(self) -> FetchResult:
        return FetchResult(
            outcome=FetchOutcome.OK,
            companies=[],
            http_status=200,
        )

    async def check_auth(self) -> FetchResult:
        return FetchResult(
            outcome=FetchOutcome.OK,
            companies=[],
            http_status=200,
        )

    async def login(
        self,
        ask_user: AskCodeFn,
        *,
        on_state_change: StateHookFn | None = None,
    ) -> FetchResult:
        code = await ask_user()
        if self.login_gate is not None:
            await self.login_gate.wait()
        if code == "654321":
            return FetchResult(outcome=FetchOutcome.OK, http_status=200)
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            error_detail="Invalid code",
        )


def _build_test_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    password: str = "super-secret-pass",
    admin_key: str = "admin-secret-xyz-999",
) -> tuple[TestClient, _FakeBrowserClient]:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    (secrets_dir / "dashboard_password_hash").write_text(
        _make_pbkdf2_hash(password),
        encoding="utf-8",
    )
    (secrets_dir / "admin_key").write_text(admin_key, encoding="utf-8")
    (secrets_dir / "tpo_user").write_text("student_user", encoding="utf-8")
    (secrets_dir / "tpo_pass").write_text("student_pass", encoding="utf-8")

    db_path = tmp_path / "dash_test.db"
    db_url = f"sqlite+pysqlite:///{db_path.as_posix()}"
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)
    engine.dispose()

    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    settings = Settings(
        database_url=db_url,
        telegram_bot_token="test-token",
        telegram_chat_id="12345",
        secrets_dir=secrets_dir,
        browser_profile_dir=profile_dir,
        session_state_path=profile_dir,
        admin_api_key=None,
    )

    fake_holder: dict[str, _FakeBrowserClient] = {}

    def _factory(cfg: Settings) -> _FakeBrowserClient:
        inst = _FakeBrowserClient(cfg)
        fake_holder["client"] = inst
        return inst

    monkeypatch.setattr("app.main.ProfileBrowserClient", _factory)

    from app.main import create_app

    app = create_app(settings, enable_scheduler=False)
    client = TestClient(app)
    return client, fake_holder.get("client") or _FakeBrowserClient(settings)


def test_dashboard_auth_and_cookie_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _build_test_client(tmp_path, monkeypatch)
    with client:
        # Unauthenticated GET / redirects to /login
        r_unauth = client.get("/", follow_redirects=False)
        assert r_unauth.status_code == 303
        assert r_unauth.headers["location"] == "/login"

        # Wrong password returns 401
        r_bad = client.post("/login", data={"password": "wrong-password"})
        assert r_bad.status_code == 401
        assert "Invalid password" in r_bad.text

        # Valid password sets HttpOnly + SameSite=Strict cookie and redirects
        r_ok = client.post(
            "/login",
            data={"password": "super-secret-pass"},
            follow_redirects=False,
        )
        assert r_ok.status_code == 303
        assert r_ok.headers["location"] == "/"
        set_cookie = r_ok.headers.get("set-cookie", "")
        assert "tpo_dash_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "samesite=strict" in set_cookie.lower()

        # Authenticated GET / succeeds and never leaks admin_key
        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "admin-secret-xyz-999" not in r_home.text
        assert "/static/htmx.min.js" in r_home.text


def test_dashboard_csrf_origin_check_and_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _build_test_client(tmp_path, monkeypatch)
    with client:
        client.post("/login", data={"password": "super-secret-pass"})

        # Cross-origin POST is rejected with 403
        r_csrf = client.post(
            "/actions/poll",
            headers={"Origin": "https://evil.example"},
        )
        assert r_csrf.status_code == 403

        # Pages render cleanly
        for path in ("/logs", "/alerts", "/companies?page=1"):
            r_page = client.get(path)
            assert r_page.status_code == 200
            assert "admin-secret-xyz-999" not in r_page.text


def test_dashboard_manual_poll_cooldown_and_job_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _build_test_client(tmp_path, monkeypatch)
    with client:
        client.post("/login", data={"password": "super-secret-pass"})

        # First manual poll returns job_id
        r1 = client.post("/actions/poll", headers={"Accept": "application/json"})
        assert r1.status_code == 200
        job_id = r1.json()["job_id"]
        assert job_id

        # Immediate second manual poll hits 60s cooldown -> 429
        r2 = client.post("/actions/poll", headers={"Accept": "application/json"})
        assert r2.status_code == 429

        # Job status endpoint returns JSON payload
        r_job = client.get(f"/jobs/{job_id}", headers={"Accept": "application/json"})
        assert r_job.status_code == 200
        data = r_job.json()
        assert data["job_id"] == job_id
        assert data["status"] in ("running", "succeeded", "failed")


def test_dashboard_check_auth_pause_resume_and_login_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = _build_test_client(tmp_path, monkeypatch)
    with client:
        client.post("/login", data={"password": "super-secret-pass"})

        # Check auth returns job_id
        r_chk = client.post("/actions/check-auth", headers={"Accept": "application/json"})
        assert r_chk.status_code == 200
        assert r_chk.json()["job_id"]

        # Pause & Resume
        r_pause = client.post("/actions/pause", follow_redirects=False)
        assert r_pause.status_code == 303
        r_home_paused = client.get("/")
        assert "Paused" in r_home_paused.text

        r_resume = client.post("/actions/resume", follow_redirects=False)
        assert r_resume.status_code == 303

        # Start login
        r_login = client.post("/actions/login")
        assert r_login.status_code == 200

        # Concurrent start_login returns 409
        r_login_dup = client.post("/actions/login")
        assert r_login_dup.status_code == 409

        # Submitting invalid non-6-digit code fails with 400
        r_bad_code = client.post("/actions/login/code", data={"code": "abc"})
        assert r_bad_code.status_code == 400
