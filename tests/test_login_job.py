"""Tests for Milestone 4: Guided login flow, OTP handling, and read-only allowlist."""

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from app.api import profile_browser_client
from app.api.types import FetchOutcome
from app.auth import login_job, selectors
from app.auth.login_job import run_login_flow
from app.auth.session_manager import AuthState
from app.config.settings import Settings


class _FakeLocator:
    def __init__(self, page: "_FakePage", selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self) -> "_FakeLocator":
        return self

    def nth(self, idx: int) -> "_FakeLocator":
        return _FakeLocator(self._page, f"{self._selector}[{idx}]")

    async def count(self) -> int:
        if self._selector == selectors.SEL_MFA:
            return 6 if self._page.mfa_visible else 0
        if self._selector == selectors.SEL_COMPANY_DASHBOARD:
            return 1 if self._page.dashboard_visible else 0
        return 1

    async def is_visible(self) -> bool:
        if self._selector == selectors.SEL_MFA:
            return self._page.mfa_visible
        if self._selector == selectors.SEL_COMPANY_DASHBOARD:
            return self._page.dashboard_visible
        return True

    async def wait_for(self, *, state: str = "visible", timeout: int = 20000) -> None:
        if self._selector == selectors.SEL_COMPANY_DASHBOARD and not self._page.dashboard_visible:
            raise TimeoutError("dashboard not visible")

    async def fill(self, value: str) -> None:
        self._page.filled[self._selector] = value

    async def click(self) -> None:
        self._page.clicks.append(self._selector)
        if self._selector == selectors.SEL_SUBMIT:
            self._page.mfa_visible = True
        elif self._selector == selectors.SEL_MFA_SUBMIT and self._page.accept_mfa:
            self._page.dashboard_visible = True


class _FakePage:
    def __init__(self, *, accept_mfa: bool = True) -> None:
        self.accept_mfa = accept_mfa
        self.mfa_visible = False
        self.dashboard_visible = False
        self.filled: dict[str, str] = {}
        self.clicks: list[str] = []

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.url = url

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)


def _write_secrets(tmp_path: Path) -> Path:
    s_dir = tmp_path / "secrets"
    s_dir.mkdir()
    (s_dir / "tpo_user").write_text("student_user_secret", encoding="utf-8")
    (s_dir / "tpo_pass").write_text("super_secret_pw_999", encoding="utf-8")
    return s_dir


def test_login_flow_success_6_otp_boxes_and_no_secrets_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    s_dir = _write_secrets(tmp_path)
    cfg = Settings(secrets_dir=s_dir)
    page = _FakePage(accept_mfa=True)
    states: list[AuthState] = []

    async def _ask() -> str:
        return "654321"

    res = asyncio.run(
        run_login_flow(page, _ask, settings=cfg, on_state_change=states.append)
    )
    assert res.outcome == FetchOutcome.OK
    assert states == [AuthState.LOGGING_IN, AuthState.AWAITING_CODE, AuthState.AUTHENTICATED]
    assert page.filled[selectors.SEL_USER] == "student_user_secret"
    assert page.filled[selectors.SEL_PASS] == "super_secret_pw_999"
    for i, ch in enumerate("654321"):
        assert page.filled[f"{selectors.SEL_MFA}[{i}]"] == ch

    assert "super_secret_pw_999" not in caplog.text
    assert "654321" not in caplog.text


def test_login_flow_wrong_code_timeout_and_cancel(tmp_path: Path) -> None:
    s_dir = _write_secrets(tmp_path)
    cfg = Settings(secrets_dir=s_dir)

    # Wrong MFA code -> LOGIN_FAILED, no auto-retry
    page1 = _FakePage(accept_mfa=False)
    states1: list[AuthState] = []

    async def _wrong_code() -> str:
        return "111111"

    r1 = asyncio.run(
        run_login_flow(page1, _wrong_code, settings=cfg, on_state_change=states1.append)
    )
    assert r1.outcome == FetchOutcome.AUTH_REQUIRED
    assert states1[-1] == AuthState.LOGIN_FAILED
    assert page1.clicks.count(selectors.SEL_MFA_SUBMIT) == 1

    # Timeout waiting for code -> AUTH_REQUIRED
    page2 = _FakePage(accept_mfa=True)
    states2: list[AuthState] = []

    async def _timeout_ask() -> str:
        raise TimeoutError("no reply in 120s")

    r2 = asyncio.run(
        run_login_flow(page2, _timeout_ask, settings=cfg, on_state_change=states2.append)
    )
    assert r2.outcome == FetchOutcome.AUTH_REQUIRED
    assert states2[-1] == AuthState.AUTH_REQUIRED

    # Cancelled mid-login -> AUTH_REQUIRED
    page3 = _FakePage(accept_mfa=True)
    states3: list[AuthState] = []

    async def _cancel_ask() -> str:
        raise asyncio.CancelledError

    r3 = asyncio.run(
        run_login_flow(page3, _cancel_ask, settings=cfg, on_state_change=states3.append)
    )
    assert r3.outcome == FetchOutcome.AUTH_REQUIRED
    assert states3[-1] == AuthState.AUTH_REQUIRED


def test_login_flow_missing_secrets_fails_safely(tmp_path: Path) -> None:
    cfg = Settings(secrets_dir=tmp_path / "empty_secrets")
    page = _FakePage()

    async def _ask() -> str:
        return "123456"

    res = asyncio.run(run_login_flow(page, _ask, settings=cfg))
    assert res.outcome == FetchOutcome.AUTH_REQUIRED


def test_readonly_portal_allowlist() -> None:
    """Ensure portal client and login flow never reference apply/submit endpoints."""
    client_src = Path(profile_browser_client.__file__).read_text(encoding="utf-8")
    login_src = Path(login_job.__file__).read_text(encoding="utf-8")
    combined = (client_src + "\n" + login_src).lower()
    assert "apply_company" not in combined
    assert "apply-company" not in combined

