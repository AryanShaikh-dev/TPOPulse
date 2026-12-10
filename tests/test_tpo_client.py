"""Unit tests for Settings, Logger redaction, Schemas, classify_api_response, and CLI check."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.api.check import main as check_main
from app.api.profile_browser_client import _cleanup_stale_profile_locks, classify_api_response
from app.api.schemas import CompanyListResponse
from app.api.types import FetchOutcome
from app.config.settings import Settings
from app.utils.logger import redact_mapping, redact_string

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sample_companies.json"


def test_settings_enforces_poll_interval_floor() -> None:
    with pytest.raises(ValidationError, match="min_poll_interval_seconds"):
        Settings(poll_interval_seconds=120, min_poll_interval_seconds=300)

    overridden = Settings(
        poll_interval_seconds=120,
        min_poll_interval_seconds=300,
        allow_fast_polling_override=True,
    )
    assert overridden.poll_interval_seconds == 120


def test_settings_enforces_cdp_localhost_only() -> None:
    with pytest.raises(ValidationError, match="127.0.0.1 or localhost"):
        Settings(browser_cdp_url="http://192.168.1.50:9222")

    local = Settings(browser_cdp_url="http://127.0.0.1:9222")
    assert local.browser_cdp_url == "http://127.0.0.1:9222"


def test_logger_redaction_strips_secrets() -> None:
    raw_url = "https://api.telegram.org/bot123456:ABC-DEF1234/sendMessage"
    assert "[REDACTED]" in redact_string(raw_url)
    assert "ABC-DEF1234" not in redact_string(raw_url)

    bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.secret"
    assert "eyJ" not in redact_string(bearer)

    mapping = {
        "Authorization": "Bearer secret",
        "Cookie": "sid=xyz",
        "safe_key": "ok",
        "nested": {"session_token": "abc"},
    }
    redacted = redact_mapping(mapping)
    assert redacted["Authorization"] == "[REDACTED]"
    assert redacted["Cookie"] == "[REDACTED]"
    assert redacted["safe_key"] == "ok"
    assert redacted["nested"]["session_token"] == "[REDACTED]"


def test_schema_accepts_extra_and_null_fields() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    parsed = CompanyListResponse.model_validate(payload)
    assert parsed.status == "200"
    assert len(parsed.company_list) == 2
    assert parsed.company_list[1].minPackage is None


def test_classify_api_response_ok() -> None:
    raw = FIXTURE_PATH.read_text(encoding="utf-8")
    res = classify_api_response(200, raw)
    assert res.outcome == FetchOutcome.OK
    assert len(res.companies) == 2
    assert res.companies[0].id == 6072


@pytest.mark.parametrize("status_code", [401, 403])
def test_classify_api_response_http_auth_required(status_code: int) -> None:
    res = classify_api_response(status_code, "")
    assert res.outcome == FetchOutcome.AUTH_REQUIRED
    assert res.http_status == status_code


def test_classify_api_response_security_alert_and_api_401() -> None:
    res_sec = classify_api_response(
        404,
        json.dumps(
            {
                "msg": "401",
                "error": "Unauthorized: SECURITY ALERT: Session Hijacking Attempt Blocked!",
            }
        ),
    )
    assert res_sec.outcome == FetchOutcome.AUTH_REQUIRED
    assert res_sec.security_alert is True

    res_api = classify_api_response(
        200, json.dumps({"status": "401", "company_list": []})
    )
    assert res_api.outcome == FetchOutcome.AUTH_REQUIRED
    assert res_api.security_alert is False


def test_classify_api_response_rate_limit_server_and_invalid() -> None:
    assert classify_api_response(429, "").outcome == FetchOutcome.RATE_LIMITED
    assert classify_api_response(503, "").outcome == FetchOutcome.SERVER_ERROR
    assert classify_api_response(200, "{not json").outcome == FetchOutcome.INVALID_RESPONSE
    assert (
        classify_api_response(200, json.dumps({"status": "200"})).outcome
        == FetchOutcome.INVALID_RESPONSE
    )


def test_cli_check_fixture_mode(capsys: pytest.CaptureFixture[str]) -> None:
    code = check_main(["--fixture", str(FIXTURE_PATH)])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "OK"
    assert out["total_records"] == 2
    assert out["unique_ids"] == 2


def test_cleanup_stale_profile_locks(tmp_path: Path) -> None:
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        (tmp_path / name).write_text("stale", encoding="utf-8")
    keep = tmp_path / "Preferences"
    keep.write_text("{}", encoding="utf-8")

    _cleanup_stale_profile_locks(tmp_path)

    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        assert not (tmp_path / name).exists()
    assert keep.exists()
