"""Unit and integration tests for Phase 2: SessionManager & Auth State Machine."""

import asyncio
import json
from pathlib import Path

import httpx
import respx

from app.api.tpo_client import TPOClient
from app.auth.session_manager import AuthState, SessionManager
from app.config.settings import Settings

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sample_companies.json"


def _write_storage_state(path: Path, token_val: str = "dummy_cookie_val") -> None:
    payload = {
        "cookies": [
            {
                "name": "EPS_TOKEN",
                "value": token_val,
                "domain": ".vierp.in",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "None",
            },
            {
                "name": "unrelated",
                "value": "ignore_me",
                "domain": ".example.com",
                "path": "/",
            },
        ],
        "origins": [
            {
                "origin": "https://tpo.vierp.in",
                "localStorage": [
                    {"name": "EPS-tenant", "value": "tenant_abc"},
                    {"name": "EPS-uid", "value": "uid_123"},
                ],
            }
        ],
        "captured_headers": {
            "eps-purpose": "monitor",
            "x-device-signature": "sig_xyz",
            "x-request-timestamp": "1700000000",
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_missing_and_corrupt_session_files(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    mgr = SessionManager(missing)
    assert mgr.load() is False
    assert mgr.metadata.state == AuthState.UNAUTHENTICATED
    assert mgr.is_polling_allowed is False

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{bad json", encoding="utf-8")
    mgr2 = SessionManager(corrupt)
    assert mgr2.load() is False
    assert mgr2.metadata.state == AuthState.INVALID
    assert mgr2.is_polling_allowed is False


def test_session_extracts_cookies_localstorage_and_redacts_metadata(tmp_path: Path) -> None:
    session_file = tmp_path / "session_state.json"
    _write_storage_state(session_file, token_val="super_secret_token_999")

    mgr = SessionManager(session_file)
    assert mgr.load() is True
    assert mgr.metadata.state == AuthState.UNAUTHENTICATED
    assert mgr.is_polling_allowed is True
    assert mgr.metadata.cookie_names == ["EPS_TOKEN"]
    assert mgr.metadata.local_storage_keys == ["EPS-tenant", "EPS-uid"]

    public_json = json.dumps(mgr.metadata.to_public_dict())
    assert "super_secret_token_999" not in public_json
    assert "sig_xyz" not in public_json


def test_auth_state_machine_lifecycle_and_reauth(tmp_path: Path) -> None:
    session_file = tmp_path / "session_state.json"
    _write_storage_state(session_file, token_val="token_v1")
    company_payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    settings = Settings(http_max_retries=0)

    async def _run() -> None:
        mgr = SessionManager(session_file)
        assert mgr.load() is True

        with respx.mock(base_url="https://tpoapi.vierp.in") as mock:
            route = mock.post("/TPOCompanyScheduling/newscheduledscopanies").mock(
                side_effect=[
                    httpx.Response(200, json=company_payload),
                    httpx.Response(401),
                    httpx.Response(200, json=company_payload),
                ]
            )
            async with TPOClient(settings) as client:
                mgr.apply_to_client(client)

                # 1. Initial call verifies session -> AUTHENTICATED
                r1 = await client.fetch_companies()
                state1 = mgr.record_fetch_result(r1)
                assert state1 == AuthState.AUTHENTICATED
                assert mgr.metadata.authenticated_at is not None
                assert mgr.is_polling_allowed is True
                assert route.calls[0].request.headers["eps-tenant"] == "tenant_abc"
                assert route.calls[0].request.headers["eps-uid"] == "uid_123"
                assert route.calls[0].request.headers["x-device-signature"] == "sig_xyz"

                # 2. Session expires -> EXPIRED, polling paused, lifetime measured
                r2 = await client.fetch_companies()
                state2 = mgr.record_fetch_result(r2)
                assert state2 == AuthState.EXPIRED
                assert mgr.is_polling_allowed is False
                assert mgr.metadata.measured_lifetime_seconds is not None
                assert mgr.metadata.measured_lifetime_seconds >= 0.0

                # 3. Manual reauth writes new file -> reload() -> valid call -> AUTHENTICATED
                _write_storage_state(session_file, token_val="token_v2")
                assert mgr.reload() is True
                assert mgr.metadata.state == AuthState.UNAUTHENTICATED
                mgr.apply_to_client(client)

                r3 = await client.fetch_companies()
                state3 = mgr.record_fetch_result(r3)
                assert state3 == AuthState.AUTHENTICATED
                assert mgr.is_polling_allowed is True

    asyncio.run(_run())

