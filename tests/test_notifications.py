"""Tests for Phase 5: Telegram formatter, client, and transactional outbox."""

import asyncio

import httpx
import respx
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import Settings
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import Base, NotificationLog
from app.notifications.formatter import (
    format_auth_expired,
    format_new_company,
    format_updated_company,
)
from app.notifications.outbox import OutboxProcessor, enqueue_rate_limited_alert
from app.notifications.telegram import TelegramClient, TelegramSendOutcome


def _make_sf() -> sessionmaker[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def _tg_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "telegram_bot_token": "123456:SECRET_BOT_TOKEN",
        "telegram_chat_id": "999999",
        "telegram_max_attempts": 2,
        "telegram_rate_limit_seconds": 0.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_formatter_escapes_html_handles_nulls_and_4096_limit() -> None:
    msg = format_new_company(
        {
            "id": 6072,
            "company": "A & B <Corp>",
            "company_code": None,
            "placementtype": "Full Time",
            "minPackage": 0,
            "maxPackage": None,
            "regStartdate": "18-Nov-2026",
            "regEnddate": None,
            "detected_at": "2026-12-06T14:00:00+00:00",
        }
    )
    assert "A &amp; B &lt;Corp&gt;" in msg
    assert "None" not in msg
    assert "null" not in msg.lower()
    assert "Not specified" in msg
    assert "LPA" not in msg  # Neutral label until units confirmed

    huge_diff = {f"field_{i}": {"old": "x" * 200, "new": "y" * 200} for i in range(30)}
    upd = format_updated_company({"id": 1, "company": "Test", "diff": huge_diff})
    assert len(upd) <= 4096
    assert upd.endswith("... (truncated)")

    auth_msg = format_auth_expired({"reason": "HTTP 401"})
    assert "scripts.login" in auth_msg


def test_telegram_client_outcomes_and_token_redaction() -> None:
    settings = _tg_settings()

    async def _run() -> None:
        with respx.mock(base_url="https://api.telegram.org") as mock:
            mock.post("/bot123456:SECRET_BOT_TOKEN/sendMessage").mock(
                side_effect=[
                    httpx.Response(200, json={"ok": True, "result": {"message_id": 42}}),
                    httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 0.001}}),
                    httpx.Response(400, text="Bad Request: chat not found"),
                    httpx.ConnectTimeout("https://api.telegram.org/bot123456:SECRET_BOT_TOKEN"),
                ]
            )
            async with TelegramClient(settings) as client:
                r1 = await client.send_message("hi")
                assert r1.outcome == TelegramSendOutcome.SENT
                assert r1.message_id == "42"

                r2 = await client.send_message("hi")
                assert r2.outcome == TelegramSendOutcome.RETRYABLE_ERROR
                assert r2.retry_after_seconds == 0.001

                r3 = await client.send_message("hi")
                assert r3.outcome == TelegramSendOutcome.PERMANENT_ERROR

                r4 = await client.send_message("hi")
                assert r4.outcome == TelegramSendOutcome.RETRYABLE_ERROR
                assert r4.error_detail is not None
                assert "SECRET_BOT_TOKEN" not in r4.error_detail

    asyncio.run(_run())


def test_outbox_retries_exactly_once_and_dead_letters() -> None:
    sf = _make_sf()
    settings = _tg_settings(telegram_max_attempts=2)
    processor = OutboxProcessor(settings)

    with db_session(sf) as session:
        session.add(
            NotificationLog(
                id=1,
                company_id=None,
                event_type="NEW",
                dedupe_key="NEW:1",
                payload={"id": 1, "company": "Alpha"},
                status="pending",
            )
        )
        session.add(
            NotificationLog(
                id=2,
                company_id=None,
                event_type="NEW",
                dedupe_key="NEW:2",
                payload={"id": 2, "company": "Beta"},
                status="pending",
            )
        )

    async def _run() -> None:
        with respx.mock(base_url="https://api.telegram.org") as mock:
            route = mock.post("/bot123456:SECRET_BOT_TOKEN/sendMessage").mock(
                side_effect=[
                    # Cycle 1: id=1 fails 500, id=2 succeeds
                    httpx.Response(500),
                    httpx.Response(200, json={"ok": True, "result": {"message_id": 100}}),
                    # Cycle 2: id=1 fails 500 again -> dead (max_attempts=2)
                    httpx.Response(500),
                ]
            )
            async with TelegramClient(settings) as client:
                s1 = await processor.process_pending(sf, client)
                assert s1.sent == 1
                assert s1.failed == 1

                s2 = await processor.process_pending(sf, client)
                assert s2.dead == 1

                # Cycle 3: nothing pending/failed left -> 0 calls
                s3 = await processor.process_pending(sf, client)
                assert s3.processed == 0
                assert route.call_count == 3

    asyncio.run(_run())

    with db_session(sf) as session:
        n1 = session.get(NotificationLog, 1)
        n2 = session.get(NotificationLog, 2)
        assert n1 is not None and n1.status == "dead" and n1.attempts == 2
        assert n2 is not None and n2.status == "sent" and n2.telegram_message_id == "100"


def test_rate_limited_alert_cooldown() -> None:
    sf = _make_sf()
    with db_session(sf) as session:
        first = enqueue_rate_limited_alert(
            session,
            event_type="AUTH_EXPIRED",
            alert_key="AUTH_EXPIRED",
            payload={"reason": "401"},
            cooldown_seconds=3600,
        )
        second = enqueue_rate_limited_alert(
            session,
            event_type="AUTH_EXPIRED",
            alert_key="AUTH_EXPIRED",
            payload={"reason": "401"},
            cooldown_seconds=3600,
        )
        assert first is True
        assert second is False

