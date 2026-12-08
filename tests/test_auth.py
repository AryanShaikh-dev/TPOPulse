"""Unit tests for SessionManager (profile health & auth state machine)."""

import json
from pathlib import Path

from app.api.types import FetchOutcome, FetchResult
from app.auth.session_manager import AuthState, SessionManager


def test_missing_profile_dir_disables_polling(tmp_path: Path) -> None:
    missing = tmp_path / "missing_profile"
    mgr = SessionManager(missing)
    assert mgr.load() is False
    assert mgr.metadata.state == AuthState.UNAUTHENTICATED
    assert mgr.is_polling_allowed is False


def test_profile_health_and_metadata_redacted(tmp_path: Path) -> None:
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()

    mgr = SessionManager(profile_dir)
    assert mgr.load() is True
    assert mgr.metadata.state == AuthState.UNAUTHENTICATED
    assert mgr.is_polling_allowed is True

    public_json = json.dumps(mgr.metadata.to_public_dict())
    assert "cookie" not in public_json.lower()
    assert "token" not in public_json.lower()


def test_auth_state_machine_lifecycle_and_reauth(tmp_path: Path) -> None:
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()
    mgr = SessionManager(profile_dir)
    assert mgr.load() is True

    # 1. Initial OK fetch verifies profile -> AUTHENTICATED
    state1 = mgr.record_fetch_result(FetchResult(outcome=FetchOutcome.OK, http_status=200))
    assert state1 == AuthState.AUTHENTICATED
    assert mgr.metadata.authenticated_at is not None
    assert mgr.is_polling_allowed is True

    # 2. Session expires / security alert -> EXPIRED, polling paused, lifetime measured
    state2 = mgr.record_fetch_result(
        FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            http_status=404,
            error_detail="Login form detected",
            security_alert=True,
        )
    )
    assert state2 == AuthState.EXPIRED
    assert mgr.is_polling_allowed is False
    assert mgr.metadata.security_alert_flagged is True
    assert mgr.metadata.measured_lifetime_seconds is not None
    assert mgr.metadata.measured_lifetime_seconds >= 0.0

    # 3. Manual reauth inside profile -> reload() -> valid call -> AUTHENTICATED
    assert mgr.reload() is True
    assert mgr.metadata.state == AuthState.UNAUTHENTICATED
    assert mgr.metadata.security_alert_flagged is False

    state3 = mgr.record_fetch_result(FetchResult(outcome=FetchOutcome.OK, http_status=200))
    assert state3 == AuthState.AUTHENTICATED
    assert mgr.is_polling_allowed is True
