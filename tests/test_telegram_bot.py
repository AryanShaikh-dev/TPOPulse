"""Tests for Milestone 5: TelegramBotController, force_reply OTP, and auth checks."""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import respx
from sqlalchemy.orm import Session, sessionmaker

from app.api.browser_actor import BrowserActor
from app.api.types import FetchOutcome, FetchResult
from app.auth.login_coordinator import LoginCoordinator
from app.auth.login_job import AskCodeFn, StateHookFn
from app.auth.session_manager import SessionManager
from app.config.settings import Settings
from app.database.connection import create_db_engine, create_session_factory
from app.database.models import Base
from app.monitoring.scheduler import MonitorScheduler
from app.notifications.bot_controller import TelegramBotController
from app.notifications.formatter import format_notification
from app.notifications.telegram import TelegramClient


class _FakeClient:
    def __init__(self) -> None:
        self.received_code: str | None = None
        self.poll_count = 0

    async def fetch_companies(self) -> FetchResult:
        self.poll_count += 1
        return FetchResult(outcome=FetchOutcome.OK, http_status=200)

    async def check_auth(self) -> FetchResult:
        return FetchResult(outcome=FetchOutcome.OK, http_status=200)

    async def login(
        self,
        ask_user: AskCodeFn,
        *,
        on_state_change: StateHookFn | None = None,
    ) -> FetchResult:
        self.received_code = await ask_user()
        return FetchResult(outcome=FetchOutcome.OK, http_status=200)


def _make_sf() -> sessionmaker[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def _tg_settings(profile_dir: Path) -> Settings:
    return Settings(
        browser_profile_dir=profile_dir,
        telegram_bot_token="123:BOT_SECRET",
        telegram_chat_id="777",
        owner_telegram_id=777,
        quiet_hours_enabled=False,
        telegram_rate_limit_seconds=0.0,
    )


def _build_controller(
    tmp_path: Path, tg_client: TelegramClient
) -> tuple[TelegramBotController, _FakeClient]:
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir(exist_ok=True)
    cfg = _tg_settings(profile_dir)
    sf = _make_sf()
    mgr = SessionManager(profile_dir)
    mgr.load()
    fake_client = _FakeClient()
    actor = BrowserActor(fake_client)
    sched = MonitorScheduler(
        settings=cfg,
        session_factory=sf,
        session_manager=mgr,
        browser_actor=actor,
        telegram_client=tg_client,
    )
    coord = LoginCoordinator(
        settings=cfg,
        browser_actor=actor,
        session_manager=mgr,
        session_factory=sf,
        trigger_poll_fn=lambda: sched.run_once(trigger="manual"),
    )
    ctrl = TelegramBotController(
        settings=cfg,
        telegram_client=tg_client,
        scheduler=sched,
        session_manager=mgr,
        login_coordinator=coord,
    )
    return ctrl, fake_client


def test_bot_ignores_unauthorized_sender_and_group_chat(tmp_path: Path) -> None:
    cfg = _tg_settings(tmp_path)

    async def _run() -> None:
        with respx.mock(
            base_url="https://api.telegram.org", assert_all_called=False
        ) as mock:
            send_route = mock.post("/bot123:BOT_SECRET/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
            )
            async with TelegramClient(cfg) as tg:
                ctrl, _ = _build_controller(tmp_path, tg)
                # Different user
                await ctrl.handle_update(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 10,
                            "from": {"id": 999},
                            "chat": {"id": 999},
                            "text": "/status",
                        },
                    }
                )
                # Group chat where chat.id != from.id
                await ctrl.handle_update(
                    {
                        "update_id": 2,
                        "message": {
                            "message_id": 11,
                            "from": {"id": 777},
                            "chat": {"id": -100123},
                            "text": "/status",
                        },
                    }
                )
                assert send_route.call_count == 0

    asyncio.run(_run())


def test_bot_login_force_reply_validates_deletes_and_polls(tmp_path: Path) -> None:
    cfg = _tg_settings(tmp_path)

    async def _run() -> None:
        with respx.mock(
            base_url="https://api.telegram.org", assert_all_called=False
        ) as mock:
            send_route = mock.post("/bot123:BOT_SECRET/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 50}})
            )
            del_route = mock.post("/bot123:BOT_SECRET/deleteMessage").mock(
                return_value=httpx.Response(200, json={"ok": True, "result": True})
            )
            async with TelegramClient(cfg) as tg:
                ctrl, fake = _build_controller(tmp_path, tg)

                await ctrl.handle_update(
                    {
                        "update_id": 10,
                        "message": {
                            "message_id": 20,
                            "from": {"id": 777},
                            "chat": {"id": 777},
                            "text": "/login",
                        },
                    }
                )
                await asyncio.sleep(0.05)

                # Reply to WRONG message_id -> ignored
                await ctrl.handle_update(
                    {
                        "update_id": 11,
                        "message": {
                            "message_id": 21,
                            "from": {"id": 777},
                            "chat": {"id": 777},
                            "reply_to_message": {"message_id": 999},
                            "text": "123456",
                        },
                    }
                )
                assert fake.received_code is None

                # Non-6-digit reply to right message_id -> ignored
                await ctrl.handle_update(
                    {
                        "update_id": 12,
                        "message": {
                            "message_id": 22,
                            "from": {"id": 777},
                            "chat": {"id": 777},
                            "reply_to_message": {"message_id": 50},
                            "text": "abc",
                        },
                    }
                )
                assert fake.received_code is None

                # Valid 6-digit reply to prompt message_id -> accepted, deleted, polled
                await ctrl.handle_update(
                    {
                        "update_id": 13,
                        "message": {
                            "message_id": 23,
                            "from": {"id": 777},
                            "chat": {"id": 777},
                            "reply_to_message": {"message_id": 50},
                            "text": "654321",
                        },
                    }
                )
                await asyncio.sleep(0.05)

                assert fake.received_code == "654321"
                assert fake.poll_count == 1
                assert del_route.call_count == 1
                del_body = json.loads(del_route.calls[0].request.content.decode())
                assert del_body == {"chat_id": 777, "message_id": 23}
                assert send_route.call_count >= 3

    asyncio.run(_run())


def test_bot_drops_stale_updates_and_formats_expiring_soon(tmp_path: Path) -> None:
    cfg = _tg_settings(tmp_path)
    msg = format_notification("EXPIRING_SOON", {"minutes_remaining": 9})
    assert "Session expires soon" in msg
    assert "/login" in msg

    async def _run() -> None:
        with respx.mock(
            base_url="https://api.telegram.org", assert_all_called=False
        ) as mock:
            mock.post("/bot123:BOT_SECRET/getUpdates").mock(
                return_value=httpx.Response(
                    200,
                    json={"ok": True, "result": [{"update_id": 400, "message": {}}]},
                )
            )
            async with TelegramClient(cfg) as tg:
                ctrl, _ = _build_controller(tmp_path, tg)
                await ctrl.drop_stale_updates()
                assert ctrl._offset == 401

    asyncio.run(_run())


def test_bot_status_and_poll_commands(tmp_path: Path) -> None:
    cfg = _tg_settings(tmp_path)

    async def _run() -> None:
        with respx.mock(
            base_url="https://api.telegram.org", assert_all_called=False
        ) as mock:
            sent_texts: list[str] = []

            def _capture(request: httpx.Request) -> httpx.Response:
                body: dict[str, Any] = json.loads(request.content.decode())
                sent_texts.append(str(body.get("text", "")))
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

            mock.post("/bot123:BOT_SECRET/sendMessage").mock(side_effect=_capture)
            async with TelegramClient(cfg) as tg:
                ctrl, fake = _build_controller(tmp_path, tg)
                await ctrl.handle_update(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 1,
                            "from": {"id": 777},
                            "chat": {"id": 777},
                            "text": "/status",
                        },
                    }
                )
                await ctrl.handle_update(
                    {
                        "update_id": 2,
                        "message": {
                            "message_id": 2,
                            "from": {"id": 777},
                            "chat": {"id": 777},
                            "text": "/poll",
                        },
                    }
                )
                assert fake.poll_count == 1
                assert any("TPO-Pulse Status" in t for t in sent_texts)
                assert any("Manual Poll Finished" in t for t in sent_texts)

    asyncio.run(_run())
