"""Shared login coordinator for Telegram `/login` and Dashboard `Start login`."""

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.api.browser_actor import BrowserActor, BrowserJobResult
from app.api.types import FetchOutcome
from app.auth.session_manager import AuthState, SessionManager
from app.config.settings import Settings
from app.database.connection import db_session
from app.database.repository import MonitorRepository
from app.utils.logger import get_logger

logger = get_logger(__name__)

_OTP_RE = re.compile(r"^[0-9]{6}$")


class LoginCoordinator:
    """Manages at most one active guided login + MFA session across Telegram and Dashboard."""

    def __init__(
        self,
        *,
        settings: Settings,
        browser_actor: BrowserActor,
        session_manager: SessionManager,
        session_factory: sessionmaker[Session],
        trigger_poll_fn: Callable[[], Awaitable[Any]],
    ) -> None:
        self._settings = settings
        self._browser_actor = browser_actor
        self._session_manager = session_manager
        self._session_factory = session_factory
        self._trigger_poll_fn = trigger_poll_fn

        self._task: asyncio.Task[BrowserJobResult] | None = None
        self._code_future: asyncio.Future[str] | None = None
        self.prompt_message_id: int | None = None
        self.last_job_id: str | None = None

    @property
    def is_active(self) -> bool:
        return self._task is not None and not self._task.done()

    def _sync_state(self, state: AuthState) -> None:
        self._session_manager.metadata.state = state
        with contextlib.suppress(Exception), db_session(self._session_factory) as db:
            repo = MonitorRepository(db)
            repo.sync_auth_state(
                state=self._session_manager.metadata.to_persisted_state(),
                login_at=self._session_manager.metadata.authenticated_at,
                expires_at=self._session_manager.metadata.expires_at,
            )

    def start_login(
        self,
        *,
        on_prompt_needed: Callable[[], Awaitable[int | None]] | None = None,
        on_finished: Callable[[bool, str], Awaitable[None]] | None = None,
    ) -> bool:
        """Start a background login job if none is currently active."""
        if self.is_active:
            return False

        loop = asyncio.get_running_loop()
        self.prompt_message_id = None

        async def _ask_user() -> str:
            self._code_future = loop.create_future()
            if on_prompt_needed is not None:
                self.prompt_message_id = await on_prompt_needed()
            try:
                return await asyncio.wait_for(
                    self._code_future,
                    timeout=float(self._settings.mfa_prompt_timeout_seconds),
                )
            finally:
                self._code_future = None
                self.prompt_message_id = None

        async def _run() -> BrowserJobResult:
            job = await self._browser_actor.login(
                _ask_user,
                on_state_change=self._sync_state,
            )
            self.last_job_id = job.job_id
            res = job.fetch_result
            if res is not None and res.outcome == FetchOutcome.OK:
                self._session_manager.record_fetch_result(res)
                self._sync_state(self._session_manager.metadata.state)
                await self._trigger_poll_fn()
                if on_finished is not None:
                    await on_finished(True, "Login succeeded and immediate poll completed.")
            else:
                err = (res.error_detail if res else None) or job.error or "Login failed."
                self._sync_state(AuthState.AUTH_REQUIRED)
                if on_finished is not None:
                    await on_finished(False, err)
            return job

        self._task = asyncio.create_task(_run())
        return True

    def submit_code(self, code: str) -> bool:
        """Supply a 6-digit MFA code to the waiting login job (single-use)."""
        cleaned = code.strip()
        if not _OTP_RE.fullmatch(cleaned):
            return False
        if self._code_future is None or self._code_future.done():
            return False
        self._code_future.set_result(cleaned)
        self.prompt_message_id = None
        return True

    def cancel_login(self) -> bool:
        """Cancel an in-progress login job, if any."""
        if not self.is_active:
            return False
        if self._code_future is not None and not self._code_future.done():
            self._code_future.cancel()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self.prompt_message_id = None
        self._sync_state(AuthState.AUTH_REQUIRED)
        return True

