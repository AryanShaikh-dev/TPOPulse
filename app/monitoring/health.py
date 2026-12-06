"""Health state machine and sanitized `/health` payload builder."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.auth.session_manager import SessionManager
from app.database.models import MonitorState


class HealthState(StrEnum):
    """Monitor health states (Section 10)."""

    STARTING = "STARTING"
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    PAUSED = "PAUSED"
    BASELINING = "BASELINING"


def build_health_payload(
    *,
    current_state: HealthState,
    session_factory: sessionmaker[Session],
    session_manager: SessionManager,
    last_error_category: str | None = None,
    consecutive_failures: int = 0,
) -> tuple[bool, dict[str, Any]]:
    """Build sanitized health status without exposing any secrets."""
    db_ok = False
    baseline_completed_at: datetime | None = None
    last_successful_poll_at: datetime | None = None
    db_last_error: str | None = None

    try:
        session = session_factory()
        try:
            session.execute(text("SELECT 1"))
            db_ok = True
            ms = session.get(MonitorState, 1)
            if ms is not None:
                baseline_completed_at = ms.baseline_completed_at
                last_successful_poll_at = ms.last_successful_poll_at
                db_last_error = ms.last_error_category
        finally:
            session.close()
    except SQLAlchemyError:
        db_ok = False

    effective_state = current_state if db_ok else HealthState.DEGRADED
    payload: dict[str, Any] = {
        "status": effective_state.value,
        "db_status": "ok" if db_ok else "unavailable",
        "baseline_completed_at": (
            baseline_completed_at.isoformat() if baseline_completed_at else None
        ),
        "last_successful_poll_at": (
            last_successful_poll_at.isoformat() if last_successful_poll_at else None
        ),
        "last_error_category": last_error_category or db_last_error,
        "consecutive_failures": consecutive_failures,
        "auth": session_manager.metadata.to_public_dict(),
    }
    return db_ok, payload

