"""Tests for Milestone 1: BrowserActor serialization, timeouts, and job tracking."""

import asyncio

from app.api.browser_actor import BrowserActor, BrowserJobStatus, BrowserJobType
from app.api.types import FetchOutcome, FetchResult
from app.auth.login_job import AskCodeFn, StateHookFn


class _ConcurrencyTrackingClient:
    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self.call_order: list[str] = []

    async def fetch_companies(self) -> FetchResult:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.call_order.append("fetch_start")
        try:
            await asyncio.sleep(self.delay)
            self.call_order.append("fetch_end")
            return FetchResult(outcome=FetchOutcome.OK, http_status=200)
        finally:
            self.active -= 1

    async def check_auth(self) -> FetchResult:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.call_order.append("auth_start")
        try:
            await asyncio.sleep(self.delay)
            self.call_order.append("auth_end")
            return FetchResult(outcome=FetchOutcome.OK, http_status=200)
        finally:
            self.active -= 1

    async def login(
        self,
        ask_user: AskCodeFn,
        *,
        on_state_change: StateHookFn | None = None,
    ) -> FetchResult:
        return FetchResult(outcome=FetchOutcome.OK, http_status=200)


def test_browser_actor_serializes_concurrent_jobs() -> None:
    client = _ConcurrencyTrackingClient(delay=0.05)
    actor = BrowserActor(client)

    async def _run() -> None:
        scheduled_task = asyncio.create_task(actor.poll(manual=False))
        await asyncio.sleep(0.01)
        assert actor.is_busy is True
        manual_task = asyncio.create_task(actor.poll(manual=True))
        auth_task = asyncio.create_task(actor.check_auth())

        r1, r2, r3 = await asyncio.gather(scheduled_task, manual_task, auth_task)
        assert r1.status == BrowserJobStatus.SUCCEEDED
        assert r2.status == BrowserJobStatus.SUCCEEDED
        assert r3.status == BrowserJobStatus.SUCCEEDED
        assert r1.job_type == BrowserJobType.SCHEDULED_POLL
        assert r2.job_type == BrowserJobType.MANUAL_POLL
        assert r3.job_type == BrowserJobType.CHECK_AUTH
        assert client.max_active == 1
        assert actor.is_busy is False
        assert actor.get_job(r2.job_id) is r2

    asyncio.run(_run())


def test_browser_actor_timeout_releases_lock() -> None:
    client = _ConcurrencyTrackingClient(delay=0.2)
    actor = BrowserActor(client, default_timeout_seconds=0.02)

    async def _run() -> None:
        timed_out = await actor.poll(manual=True)
        assert timed_out.status == BrowserJobStatus.TIMED_OUT
        assert timed_out.fetch_result is not None
        assert timed_out.fetch_result.outcome == FetchOutcome.NETWORK_ERROR
        assert actor.is_busy is False

        # Lock is released; subsequent job with longer timeout succeeds
        client.delay = 0.01
        ok_job = await actor.check_auth(timeout_seconds=1.0)
        assert ok_job.status == BrowserJobStatus.SUCCEEDED

    asyncio.run(_run())

