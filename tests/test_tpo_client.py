"""Unit tests for Phase 1: Settings, Logger redaction, Schemas, TPOClient, and CLI check."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import ValidationError

from app.api.check import main as check_main
from app.api.schemas import CompanyListResponse
from app.api.tpo_client import FetchOutcome, TPOClient
from app.config.settings import Settings
from app.utils.logger import redact_mapping, redact_string

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sample_companies.json"


def _fast_settings() -> Settings:
    return Settings(
        poll_interval_seconds=900,
        http_max_retries=2,
        http_backoff_base_seconds=0.001,
    )


def test_settings_enforces_poll_interval_floor() -> None:
    with pytest.raises(ValidationError, match="min_poll_interval_seconds"):
        Settings(poll_interval_seconds=120, min_poll_interval_seconds=300)

    overridden = Settings(
        poll_interval_seconds=120,
        min_poll_interval_seconds=300,
        allow_fast_polling_override=True,
    )
    assert overridden.poll_interval_seconds == 120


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


def test_tpo_client_ok_and_empty_body() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    async def _run() -> None:
        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            route = mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                return_value=httpx.Response(200, json=payload)
            )
            async with TPOClient(_fast_settings()) as client:
                result = await client.fetch_companies()

            assert route.called
            assert route.calls[0].request.content == b""
            assert result.outcome == FetchOutcome.OK
            assert len(result.companies) == 2
            assert result.companies[0].id == 6072

    asyncio.run(_run())


@pytest.mark.parametrize("status_code", [401, 403, 302])
def test_tpo_client_auth_required_does_not_retry(status_code: int) -> None:
    async def _run() -> None:
        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            route = mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                return_value=httpx.Response(status_code)
            )
            async with TPOClient(_fast_settings()) as client:
                result = await client.fetch_companies()

            assert route.call_count == 1
            assert result.outcome == FetchOutcome.AUTH_REQUIRED
            assert result.http_status == status_code

    asyncio.run(_run())


def test_tpo_client_html_200_is_auth_required() -> None:
    async def _run() -> None:
        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                return_value=httpx.Response(
                    200,
                    text="<!DOCTYPE html><html><body>Login</body></html>",
                    headers={"content-type": "text/html; charset=utf-8"},
                )
            )
            async with TPOClient(_fast_settings()) as client:
                result = await client.fetch_companies()

            assert result.outcome == FetchOutcome.AUTH_REQUIRED

    asyncio.run(_run())


def test_tpo_client_non_200_api_status_is_auth_required() -> None:
    async def _run() -> None:
        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                return_value=httpx.Response(200, json={"status": "401", "company_list": []})
            )
            async with TPOClient(_fast_settings()) as client:
                result = await client.fetch_companies()

            assert result.outcome == FetchOutcome.AUTH_REQUIRED

    asyncio.run(_run())


def test_tpo_client_invalid_json_and_missing_fields() -> None:
    async def _run() -> None:
        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                return_value=httpx.Response(
                    200,
                    text="{not valid json",
                    headers={"content-type": "application/json"},
                )
            )
            async with TPOClient(_fast_settings()) as client:
                result = await client.fetch_companies()
            assert result.outcome == FetchOutcome.INVALID_RESPONSE

        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                return_value=httpx.Response(200, json={"status": "200"})
            )
            async with TPOClient(_fast_settings()) as client:
                result = await client.fetch_companies()
            assert result.outcome == FetchOutcome.INVALID_RESPONSE

    asyncio.run(_run())


def test_tpo_client_retries_5xx_and_rate_limit() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    async def _run() -> None:
        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            route = mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                side_effect=[
                    httpx.Response(503, headers={"Retry-After": "0.001"}),
                    httpx.Response(429, headers={"Retry-After": "0.001"}),
                    httpx.Response(200, json=payload),
                ]
            )
            async with TPOClient(_fast_settings()) as client:
                result = await client.fetch_companies()

            assert route.call_count == 3
            assert result.outcome == FetchOutcome.OK

    asyncio.run(_run())


def test_tpo_client_network_error_exhausts_retries() -> None:
    async def _run() -> None:
        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            route = mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                side_effect=httpx.ConnectTimeout("timed out")
            )
            async with TPOClient(_fast_settings()) as client:
                result = await client.fetch_companies()

            assert route.call_count == 3  # 1 initial + 2 retries
            assert result.outcome == FetchOutcome.NETWORK_ERROR

    asyncio.run(_run())


def test_cli_check_fixture_mode(capsys: pytest.CaptureFixture[str]) -> None:
    code = check_main(["--fixture", str(FIXTURE_PATH)])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "OK"
    assert out["total_records"] == 2
    assert out["unique_ids"] == 2

