"""Async monitoring scheduler with jitter, backoff, advisory lock, and heartbeat."""

import asyncio
import contextlib
import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.api.browser_actor import BrowserActor, BrowserClientProtocol
from app.api.types import FetchOutcome, FetchResult
from app.auth.session_manager import AuthState, SessionManager
from app.config.settings import Settings
from app.cost_guard import run_cost_guard_tick
from app.database.connection import db_session, postgres_advisory_lock
from app.database.models import utcnow
from app.database.repository import MonitorRepository
from app.monitoring.change_detector import ChangeDetector
from app.monitoring.health import HealthState
from app.notifications.outbox import OutboxProcessor, enqueue_rate_limited_alert
from app.notifications.telegram import TelegramClient
from app.utils.logger import correlation_id_ctx, get_logger

logger = get_logger(__name__)

_OUTCOME_TO_LOG_STR = {
    FetchOutcome.OK: "success",
    FetchOutcome.AUTH_REQUIRED: "auth_error",
    FetchOutcome.RATE_LIMITED: "http_error",
    FetchOutcome.SERVER_ERROR: "http_error",
    FetchOutcome.NETWORK_ERROR: "network_error",
    FetchOutcome.INVALID_RESPONSE: "invalid_response",
}


def _parse_hhmm(value: str) -> time:
    parts = value.strip().split(":")
    return time(hour=int(parts[0]), minute=int(parts[1]))


def is_quiet_hours(settings: Settings, now: datetime | None = None) -> bool:
    """Return True if `now` falls within configured quiet hours (e.g. 23:00-07:00 IST)."""
    if not settings.quiet_hours_enabled:
        return False
    tz = ZoneInfo(settings.quiet_hours_timezone)
    local_time = (now or datetime.now(UTC)).astimezone(tz).time().replace(tzinfo=None)
    start = _parse_hhmm(settings.quiet_hours_start)
    end = _parse_hhmm(settings.quiet_hours_end)
    if start <= end:
        return start <= local_time < end
    return local_time >= start or local_time < end


@dataclass(slots=True)
class CycleReport:
    """Result of a single scheduler cycle."""

    correlation_id: str
    health_state: HealthState
    paused: bool = False
    skipped_lock: bool = False
    new_count: int = 0
    updated_count: int = 0
    outbox_sent: int = 0
    error_category: str | None = None


class TPOClientProtocol(Protocol):
    """Protocol shared by `ProfileBrowserClient` and test doubles."""

    async def fetch_companies(self) -> FetchResult: ...

    async def check_auth(self) -> FetchResult: ...


class MonitorScheduler:
    """Coordinates periodic TPO polling, change detection, and outbox delivery."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session],
        session_manager: SessionManager,
        tpo_client: BrowserClientProtocol | None = None,
        browser_actor: BrowserActor | None = None,
        telegram_client: TelegramClient,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._session_manager = session_manager
        if browser_actor is not None:
            self._browser_actor = browser_actor
        elif tpo_client is not None:
            self._browser_actor = BrowserActor(tpo_client)
        else:
            raise ValueError("Either browser_actor or tpo_client must be provided.")
        self._telegram_client = telegram_client
        self._outbox = OutboxProcessor(settings)

        self.health_state: HealthState = HealthState.STARTING
        self.last_error_category: str | None = None
        self.consecutive_failures: int = 0
        self._last_retry_after: float | None = None
        self.manual_paused: bool = False
        self.next_poll_at: datetime | None = None

    def pause(self) -> None:
        self.manual_paused = True
        self.health_state = HealthState.PAUSED

    def resume(self) -> None:
        self.manual_paused = False
        if self.health_state == HealthState.PAUSED:
            self.health_state = HealthState.HEALTHY

    def compute_next_delay_seconds(self) -> float:
        """Compute next sleep duration with ±jitter, backoff, and Retry-After honor."""
        base = float(self._settings.poll_interval_seconds)
        if self.consecutive_failures > 0:
            backoff = base * (2 ** min(self.consecutive_failures, 4))
            base = min(backoff, 4 * 3600.0)
        if self._last_retry_after is not None:
            base = max(base, self._last_retry_after)
            self._last_retry_after = None

        ratio = self._settings.poll_jitter_ratio
        jitter = random.uniform(-base * ratio, base * ratio)
        return max(1.0, base + jitter)

    def _check_heartbeat(self, session: Session) -> None:
        repo = MonitorRepository(session)
        ms = repo.get_or_create_monitor_state()
        if ms.last_successful_poll_at is None:
            return
        last_poll = (
            ms.last_successful_poll_at.replace(tzinfo=UTC)
            if ms.last_successful_poll_at.tzinfo is None
            else ms.last_successful_poll_at
        )
        age = utcnow() - last_poll
        if age > timedelta(hours=self._settings.heartbeat_alert_hours):
            enqueue_rate_limited_alert(
                session,
                event_type="HEALTH",
                alert_key="HEARTBEAT_STALE",
                payload={
                    "title": "TPO MONITOR HEARTBEAT WARNING",
                    "state": self.health_state.value,
                    "detail": (
                        f"No successful poll for {age.total_seconds() / 3600:.1f} hours."
                    ),
                    "detected_at": utcnow().isoformat(),
                },
                cooldown_seconds=self._settings.alert_cooldown_seconds,
            )

    async def run_once(
        self, *, trigger: str = "scheduled", now_override: datetime | None = None
    ) -> CycleReport:
        """Execute one complete monitor cycle safely."""
        corr_id = uuid.uuid4().hex[:12]
        token = correlation_id_ctx.set(corr_id)
        started_at = now_override or utcnow()
        self._last_retry_after = None

        try:
            if trigger == "scheduled" and (
                self.manual_paused or is_quiet_hours(self._settings, started_at)
            ):
                self.health_state = HealthState.PAUSED
                logger.info("Monitoring paused or within quiet hours; skipping scheduled poll.")
                outbox_sent = 0
                with contextlib.suppress(SQLAlchemyError):
                    outbox_stats = await self._outbox.process_pending(
                        self._session_factory, self._telegram_client
                    )
                    outbox_sent = outbox_stats.sent
                return CycleReport(
                    correlation_id=corr_id,
                    health_state=self.health_state,
                    paused=True,
                    outbox_sent=outbox_sent,
                )

            self._session_manager.refresh_expiry_state(now=started_at)
            if not self._session_manager.is_polling_allowed:
                self.health_state = HealthState.AUTH_REQUIRED
                self.last_error_category = "auth_required"
                try:
                    with db_session(self._session_factory) as db:
                        self._check_heartbeat(db)
                    outbox_stats = await self._outbox.process_pending(
                        self._session_factory, self._telegram_client
                    )
                except SQLAlchemyError as exc:
                    self.health_state = HealthState.DEGRADED
                    self.last_error_category = "db_error"
                    logger.error("DB error while paused: %s", exc)
                    return CycleReport(
                        correlation_id=corr_id,
                        health_state=self.health_state,
                        paused=True,
                        error_category="db_error",
                    )
                return CycleReport(
                    correlation_id=corr_id,
                    health_state=self.health_state,
                    paused=True,
                    outbox_sent=outbox_stats.sent,
                    error_category="auth_required",
                )

            is_manual = trigger == "manual"
            job = await self._browser_actor.poll(manual=is_manual)
            fetch_res = job.fetch_result or FetchResult(
                outcome=FetchOutcome.NETWORK_ERROR,
                error_detail=job.error or "Browser job returned no result",
            )
            auth_state = self._session_manager.record_fetch_result(fetch_res)

            if fetch_res.retry_after_seconds is not None:
                self._last_retry_after = fetch_res.retry_after_seconds

            new_count = 0
            updated_count = 0
            skipped_lock = False

            try:
                with (
                    db_session(self._session_factory) as db,
                    postgres_advisory_lock(db) as acquired,
                ):
                    if not acquired:
                        logger.warning("Advisory lock busy; skipping overlapping cycle.")
                        return CycleReport(
                            correlation_id=corr_id,
                            health_state=self.health_state,
                            skipped_lock=True,
                        )

                    repo = MonitorRepository(db)
                    ms = repo.get_or_create_monitor_state()
                    ms.auth_state = auth_state.value
                    repo.sync_auth_state(
                        state=self._session_manager.metadata.to_persisted_state(),
                        login_at=self._session_manager.metadata.authenticated_at,
                        expires_at=self._session_manager.metadata.expires_at,
                    )

                    if fetch_res.outcome == FetchOutcome.AUTH_REQUIRED:
                        self.health_state = HealthState.AUTH_REQUIRED
                        self.last_error_category = "auth_error"
                        self.consecutive_failures += 1
                        ms.current_state = self.health_state.value
                        ms.last_error_category = "auth_error"
                        ms.updated_at = utcnow()
                        enqueue_rate_limited_alert(
                            db,
                            event_type="AUTH_EXPIRED",
                            alert_key="AUTH_EXPIRED",
                            payload={
                                "reason": fetch_res.error_detail or "Authentication required",
                                "detected_at": utcnow().isoformat(),
                            },
                            cooldown_seconds=self._settings.alert_cooldown_seconds,
                        )
                        repo.record_monitoring_log(
                            correlation_id=corr_id,
                            trigger=trigger,
                            started_at=started_at,
                            finished_at=utcnow(),
                            outcome="auth_error",
                            http_status=fetch_res.http_status,
                            error_summary=fetch_res.error_detail,
                        )
                    elif fetch_res.outcome != FetchOutcome.OK:
                        self.consecutive_failures += 1
                        self.health_state = HealthState.DEGRADED
                        err_cat = _OUTCOME_TO_LOG_STR[fetch_res.outcome]
                        self.last_error_category = err_cat
                        ms.current_state = self.health_state.value
                        ms.last_error_category = err_cat
                        ms.updated_at = utcnow()
                        if self.consecutive_failures >= self._settings.degraded_alert_threshold:
                            enqueue_rate_limited_alert(
                                db,
                                event_type="HEALTH",
                                alert_key="DEGRADED_FETCH",
                                payload={
                                    "title": "TPO MONITOR DEGRADED",
                                    "state": self.health_state.value,
                                    "detail": (
                                        f"{self.consecutive_failures} consecutive failures: "
                                        f"{fetch_res.error_detail}"
                                    ),
                                    "detected_at": utcnow().isoformat(),
                                },
                                cooldown_seconds=self._settings.alert_cooldown_seconds,
                            )
                        repo.record_monitoring_log(
                            correlation_id=corr_id,
                            trigger=trigger,
                            started_at=started_at,
                            finished_at=utcnow(),
                            outcome=err_cat,
                            http_status=fetch_res.http_status,
                            error_summary=fetch_res.error_detail,
                        )
                    else:
                        detector = ChangeDetector(db, self._settings)
                        det_res = detector.process_snapshot(
                            fetch_res.companies, fetch_res.raw_records
                        )
                        if det_res.suspicious_shrink:
                            self.consecutive_failures += 1
                            self.health_state = HealthState.DEGRADED
                            self.last_error_category = "suspicious_shrink"
                            ms.current_state = self.health_state.value
                            ms.last_error_category = "suspicious_shrink"
                            ms.updated_at = utcnow()
                            enqueue_rate_limited_alert(
                                db,
                                event_type="HEALTH",
                                alert_key="SUSPICIOUS_SHRINK",
                                payload={
                                    "title": "TPO SUSPICIOUS RESPONSE BLOCKED",
                                    "state": self.health_state.value,
                                    "detail": det_res.reason,
                                    "detected_at": utcnow().isoformat(),
                                },
                                cooldown_seconds=self._settings.alert_cooldown_seconds,
                            )
                            repo.record_monitoring_log(
                                correlation_id=corr_id,
                                trigger=trigger,
                                started_at=started_at,
                                finished_at=utcnow(),
                                outcome="suspicious_shrink",
                                http_status=fetch_res.http_status,
                                companies_received=det_res.companies_received,
                                error_summary=det_res.reason,
                            )
                        else:
                            self.consecutive_failures = 0
                            self.health_state = HealthState.HEALTHY
                            self.last_error_category = None
                            ms.current_state = self.health_state.value
                            ms.last_error_category = None
                            ms.updated_at = utcnow()
                            new_count = len(det_res.new_ids)
                            updated_count = len(det_res.updated_ids)
                            repo.record_monitoring_log(
                                correlation_id=corr_id,
                                trigger=trigger,
                                started_at=started_at,
                                finished_at=utcnow(),
                                outcome="success",
                                http_status=fetch_res.http_status,
                                companies_received=det_res.companies_received,
                                new_count=new_count,
                                updated_count=updated_count,
                            )
                            if auth_state == AuthState.EXPIRING_SOON and not is_quiet_hours(
                                self._settings, started_at
                            ):
                                rem_sec = self._session_manager.metadata.seconds_remaining
                                mins = max(1, rem_sec // 60) if rem_sec is not None else None
                                enqueue_rate_limited_alert(
                                    db,
                                    event_type="EXPIRING_SOON",
                                    alert_key="EXPIRING_SOON",
                                    payload={"minutes_remaining": mins},
                                    cooldown_seconds=self._settings.alert_cooldown_seconds,
                                )

                    self._check_heartbeat(db)
            except SQLAlchemyError as exc:
                self.health_state = HealthState.DEGRADED
                self.last_error_category = "db_error"
                self.consecutive_failures += 1
                logger.error("Database failure during cycle: %s", exc)
                return CycleReport(
                    correlation_id=corr_id,
                    health_state=self.health_state,
                    error_category="db_error",
                )

            outbox_stats = await self._outbox.process_pending(
                self._session_factory, self._telegram_client
            )
            return CycleReport(
                correlation_id=corr_id,
                health_state=self.health_state,
                skipped_lock=skipped_lock,
                new_count=new_count,
                updated_count=updated_count,
                outbox_sent=outbox_stats.sent,
                error_category=self.last_error_category,
            )
        finally:
            correlation_id_ctx.reset(token)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Run periodic poll cycles until stop_event is set."""
        logger.info("Monitor scheduler loop started.")
        while not stop_event.is_set():
            try:
                await run_cost_guard_tick(self._settings, self._session_factory)
                await self.run_once()
            except Exception:
                logger.exception("Unhandled error in monitor cycle")
                self.health_state = HealthState.DEGRADED
                self.last_error_category = "unexpected_error"
            delay = self.compute_next_delay_seconds()
            self.next_poll_at = utcnow() + timedelta(seconds=delay)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue
        logger.info("Monitor scheduler loop stopped.")
