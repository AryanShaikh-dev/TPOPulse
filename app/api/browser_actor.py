"""Single-lane asyncio.Lock-guarded actor owning all Chrome browser operations."""

import asyncio
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from app.api.types import FetchOutcome, FetchResult
from app.auth.login_job import AskCodeFn, StateHookFn
from app.utils.logger import get_logger

logger = get_logger(__name__)

_MAX_JOB_HISTORY = 50


class BrowserClientProtocol(Protocol):
    """Protocol for browser operations owned by `BrowserActor`."""

    async def fetch_companies(self) -> FetchResult: ...

    async def check_auth(self) -> FetchResult: ...

    async def login(
        self,
        ask_user: AskCodeFn,
        *,
        on_state_change: StateHookFn | None = None,
    ) -> FetchResult: ...


class BrowserJobType(StrEnum):
    """Types of serialized browser jobs."""

    SCHEDULED_POLL = "scheduled_poll"
    MANUAL_POLL = "manual_poll"
    CHECK_AUTH = "check_auth"
    LOGIN = "login"


class BrowserJobStatus(StrEnum):
    """Lifecycle status of a BrowserActor job."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


@dataclass(slots=True)
class BrowserJobResult:
    """Result record for a single serialized browser job."""

    job_id: str
    job_type: BrowserJobType
    status: BrowserJobStatus
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    fetch_result: FetchResult | None = None
    error: str | None = None


class BrowserActor:
    """Serializes all Chrome browser work behind one `asyncio.Lock`."""

    def __init__(
        self,
        client: BrowserClientProtocol,
        *,
        default_timeout_seconds: float = 180.0,
    ) -> None:
        self._client = client
        self._default_timeout = default_timeout_seconds
        self._lock = asyncio.Lock()
        self._jobs: OrderedDict[str, BrowserJobResult] = OrderedDict()

    @property
    def is_busy(self) -> bool:
        """Whether a browser job is currently holding the lock."""
        return self._lock.locked()

    def get_job(self, job_id: str) -> BrowserJobResult | None:
        """Return a tracked job by ID, if present."""
        return self._jobs.get(job_id)

    def _record_job(self, job: BrowserJobResult) -> None:
        self._jobs[job.job_id] = job
        while len(self._jobs) > _MAX_JOB_HISTORY:
            self._jobs.popitem(last=False)

    async def run_job(
        self,
        job_type: BrowserJobType,
        action: Callable[[BrowserClientProtocol], Awaitable[FetchResult]],
        *,
        timeout_seconds: float | None = None,
    ) -> BrowserJobResult:
        """Execute a browser action exclusively under the actor lock with timeout."""
        job_id = uuid.uuid4().hex[:12]
        job = BrowserJobResult(
            job_id=job_id,
            job_type=job_type,
            status=BrowserJobStatus.PENDING,
            created_at=datetime.now(UTC),
        )
        self._record_job(job)
        timeout = timeout_seconds if timeout_seconds is not None else self._default_timeout

        async with self._lock:
            job.status = BrowserJobStatus.RUNNING
            job.started_at = datetime.now(UTC)
            try:
                res = await asyncio.wait_for(action(self._client), timeout=timeout)
                job.fetch_result = res
                job.status = BrowserJobStatus.SUCCEEDED
            except TimeoutError:
                job.status = BrowserJobStatus.TIMED_OUT
                job.error = f"Browser job {job_type.value} timed out after {timeout:.1f}s"
                job.fetch_result = FetchResult(
                    outcome=FetchOutcome.NETWORK_ERROR,
                    error_detail=job.error,
                )
                logger.error(job.error)
            except Exception as exc:
                job.status = BrowserJobStatus.FAILED
                job.error = f"{type(exc).__name__}: {exc}"
                job.fetch_result = FetchResult(
                    outcome=FetchOutcome.NETWORK_ERROR,
                    error_detail=job.error,
                )
                logger.exception("Browser job %s failed", job_type.value)
            finally:
                job.finished_at = datetime.now(UTC)
                if job.started_at is not None:
                    job.duration_ms = max(
                        0, int((job.finished_at - job.started_at).total_seconds() * 1000)
                    )
        return job

    async def poll(
        self,
        *,
        manual: bool = False,
        timeout_seconds: float | None = None,
    ) -> BrowserJobResult:
        """Run a scheduled or manual company poll through the actor lock."""
        job_type = BrowserJobType.MANUAL_POLL if manual else BrowserJobType.SCHEDULED_POLL
        return await self.run_job(
            job_type,
            lambda c: c.fetch_companies(),
            timeout_seconds=timeout_seconds,
        )

    async def check_auth(self, *, timeout_seconds: float | None = None) -> BrowserJobResult:
        """Check whether the persistent Chrome profile is authenticated."""
        return await self.run_job(
            BrowserJobType.CHECK_AUTH,
            lambda c: c.check_auth(),
            timeout_seconds=timeout_seconds,
        )

    async def login(
        self,
        ask_user: AskCodeFn,
        *,
        on_state_change: StateHookFn | None = None,
        timeout_seconds: float | None = 360.0,
    ) -> BrowserJobResult:
        """Run one guided login + MFA attempt under the actor lock."""
        return await self.run_job(
            BrowserJobType.LOGIN,
            lambda c: c.login(ask_user, on_state_change=on_state_change),
            timeout_seconds=timeout_seconds,
        )

