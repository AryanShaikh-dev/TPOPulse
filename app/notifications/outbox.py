"""Transactional outbox processor for reliable Telegram delivery."""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config.settings import Settings
from app.database.connection import db_session
from app.database.models import NotificationLog, utcnow
from app.notifications.formatter import format_notification
from app.notifications.telegram import TelegramClient, TelegramSendOutcome
from app.utils.logger import get_logger, redact_string

logger = get_logger(__name__)


@dataclass(slots=True)
class OutboxDispatchStats:
    """Summary of one outbox flush run."""

    processed: int = 0
    sent: int = 0
    failed: int = 0
    dead: int = 0


def enqueue_rate_limited_alert(
    session: Session,
    *,
    event_type: str,
    alert_key: str,
    payload: dict[str, Any],
    cooldown_seconds: int,
) -> bool:
    """Insert an AUTH_EXPIRED or HEALTH outbox row if not recently sent/queued."""
    now = utcnow()
    cutoff = now - timedelta(seconds=cooldown_seconds)
    recent = session.scalar(
        select(NotificationLog)
        .where(
            NotificationLog.event_type == event_type,
            NotificationLog.dedupe_key.like(f"{alert_key}:%"),
            NotificationLog.created_at >= cutoff,
        )
        .limit(1)
    )
    if recent is not None:
        return False

    bucket = int(now.timestamp())
    session.add(
        NotificationLog(
            company_id=None,
            event_type=event_type,
            dedupe_key=f"{alert_key}:{bucket}",
            payload=payload,
            status="pending",
            created_at=now,
        )
    )
    session.flush()
    return True


class OutboxProcessor:
    """Dispatches pending and retryable failed notifications from `notification_logs`."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def process_pending(
        self,
        session_factory: sessionmaker[Session],
        client: TelegramClient,
    ) -> OutboxDispatchStats:
        stats = OutboxDispatchStats()
        if not client.is_configured:
            logger.debug("Telegram not configured; skipping outbox dispatch.")
            return stats

        with db_session(session_factory) as session:
            rows = session.scalars(
                select(NotificationLog)
                .where(NotificationLog.status.in_(("pending", "failed")))
                .order_by(NotificationLog.created_at.asc(), NotificationLog.id.asc())
            ).all()
            pending_items = [
                (row.id, row.event_type, dict(row.payload), row.attempts) for row in rows
            ]

        if not pending_items:
            return stats

        for idx, (row_id, event_type, payload, _prev_attempts) in enumerate(pending_items):
            if idx > 0 and self._settings.telegram_rate_limit_seconds > 0:
                await asyncio.sleep(self._settings.telegram_rate_limit_seconds)

            text = format_notification(event_type, payload)
            result = await client.send_message(text)
            stats.processed += 1

            with db_session(session_factory) as session:
                row = session.get(NotificationLog, row_id)
                if row is None or row.status == "sent":
                    continue

                row.attempts += 1
                if result.outcome == TelegramSendOutcome.SENT:
                    row.status = "sent"
                    row.sent_at = utcnow()
                    row.telegram_message_id = result.message_id
                    row.last_error = None
                    stats.sent += 1
                elif result.outcome == TelegramSendOutcome.PERMANENT_ERROR:
                    row.status = "dead"
                    row.last_error = redact_string(result.error_detail or "Permanent error")
                    stats.dead += 1
                    logger.error(
                        "Notification id=%d marked dead (permanent): %s",
                        row_id,
                        row.last_error,
                    )
                else:
                    row.last_error = redact_string(result.error_detail or "Transient error")
                    if row.attempts >= self._settings.telegram_max_attempts:
                        row.status = "dead"
                        stats.dead += 1
                        logger.error(
                            "Notification id=%d marked dead after %d attempts: %s",
                            row_id,
                            row.attempts,
                            row.last_error,
                        )
                    else:
                        row.status = "failed"
                        stats.failed += 1

            if result.retry_after_seconds and result.retry_after_seconds > 0:
                await asyncio.sleep(result.retry_after_seconds)

        return stats

