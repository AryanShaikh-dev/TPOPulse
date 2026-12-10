"""Database repository and deterministic normalization/hashing helpers."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import CompanyRecord
from app.database.models import (
    AuthStateRecord,
    Company,
    MonitoringLog,
    MonitorState,
    utcnow,
)
from app.utils.logger import get_logger

logger = get_logger(__name__)


def _norm_str(val: str | None) -> str | None:
    if val is None:
        return None
    stripped = val.strip()
    return stripped if stripped else None


def _norm_float(val: float | None) -> float | None:
    if val is None:
        return None
    return round(float(val), 4)


def _norm_list(val: list[Any] | None) -> list[str]:
    if not val:
        return []
    return sorted(json.dumps(item, sort_keys=True, default=str) for item in val)


def normalize_watched_fields(record: CompanyRecord) -> dict[str, Any]:
    """Extract and normalize significant watched fields (Section 7)."""
    return {
        "placementtype": _norm_str(record.placementtype),
        "minPackage": _norm_float(record.minPackage),
        "maxPackage": _norm_float(record.maxPackage),
        "regStartdate": _norm_str(record.regStartdate),
        "regEnddate": _norm_str(record.regEnddate),
        "regStarttime": _norm_str(record.regStarttime),
        "regEndtime": _norm_str(record.regEndtime),
        "isactive": record.isactive,
        "tpoprogram": _norm_list(record.tpoprogram),
        "programnew": _norm_list(record.programnew),
        "organization": _norm_list(record.organization),
    }


def compute_content_hash(record: CompanyRecord) -> str:
    """Compute deterministic SHA-256 hash over normalized watched fields."""
    normalized = normalize_watched_fields(record)
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def deduplicate_records(
    records: list[CompanyRecord],
    raw_records: list[dict[str, Any]] | None = None,
) -> list[tuple[CompanyRecord, dict[str, Any]]]:
    """Deduplicate records within one response deterministically by portal `id`."""
    raw_by_idx = raw_records or []
    seen: dict[int, tuple[CompanyRecord, dict[str, Any]]] = {}
    duplicates = 0

    for idx, rec in enumerate(records):
        raw = raw_by_idx[idx] if idx < len(raw_by_idx) else rec.model_dump()
        if rec.id in seen:
            duplicates += 1
        seen[rec.id] = (rec, raw)

    if duplicates > 0:
        logger.warning("Deduplicated %d duplicate company ID(s) in response", duplicates)

    return list(seen.values())


@dataclass(slots=True)
class BaselineResult:
    """Result of an atomic baseline import."""

    already_completed: bool
    imported_count: int
    skipped_empty: bool = False
    baseline_completed_at: datetime | None = None


class MonitorRepository:
    """Repository for companies, monitor state, and logs."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_or_create_monitor_state(self) -> MonitorState:
        state = self._session.get(MonitorState, 1)
        if state is None:
            state = MonitorState(id=1, updated_at=utcnow())
            self._session.add(state)
            self._session.flush()
        return state

    def is_baseline_completed(self) -> bool:
        state = self.get_or_create_monitor_state()
        return state.baseline_completed_at is not None

    def get_known_companies_map(self) -> dict[int, Company]:
        rows = self._session.scalars(select(Company)).all()
        return {row.id: row for row in rows}

    def import_baseline(
        self,
        records: list[CompanyRecord],
        raw_records: list[dict[str, Any]] | None = None,
    ) -> BaselineResult:
        """Atomically import baseline companies without creating per-company notifications."""
        state = self.get_or_create_monitor_state()
        if state.baseline_completed_at is not None:
            logger.info("Baseline already completed at %s; skipping.", state.baseline_completed_at)
            return BaselineResult(
                already_completed=True,
                imported_count=0,
                baseline_completed_at=state.baseline_completed_at,
            )

        if not records:
            logger.warning("Refusing to complete baseline on an empty company_list.")
            return BaselineResult(
                already_completed=False,
                imported_count=0,
                skipped_empty=True,
            )

        now = utcnow()
        deduped = deduplicate_records(records, raw_records)
        existing_ids = set(self._session.scalars(select(Company.id)).all())

        imported = 0
        for rec, raw in deduped:
            if rec.id in existing_ids:
                continue
            company = Company(
                id=rec.id,
                company=_norm_str(rec.company),
                company_code=_norm_str(rec.company_code),
                academic_year=_norm_str(rec.academicyear),
                placement_type=_norm_str(rec.placementtype),
                min_package=rec.minPackage,
                max_package=rec.maxPackage,
                reg_start_date=_norm_str(rec.regStartdate),
                reg_end_date=_norm_str(rec.regEnddate),
                reg_start_time=_norm_str(rec.regStarttime),
                reg_end_time=_norm_str(rec.regEndtime),
                is_active=rec.isactive,
                raw_json=raw,
                content_hash=compute_content_hash(rec),
                first_seen_at=now,
                last_seen_at=now,
                last_changed_at=now,
                is_baseline=True,
            )
            self._session.add(company)
            imported += 1

        state.baseline_completed_at = now
        state.last_successful_poll_at = now
        state.current_state = "HEALTHY"
        state.updated_at = now
        self._session.flush()

        logger.info("Baseline completed: imported=%d companies", imported)
        return BaselineResult(
            already_completed=False,
            imported_count=imported,
            baseline_completed_at=now,
        )

    def get_or_create_auth_state(self) -> AuthStateRecord:
        record = self._session.get(AuthStateRecord, 1)
        if record is None:
            record = AuthStateRecord(id=1, state="AUTH_REQUIRED", updated_at=utcnow())
            self._session.add(record)
            self._session.flush()
        return record

    def sync_auth_state(
        self,
        *,
        state: str,
        login_at: datetime | None,
        expires_at: datetime | None,
    ) -> AuthStateRecord:
        record = self.get_or_create_auth_state()
        record.state = state
        record.login_at = login_at
        record.expires_at = expires_at
        record.updated_at = utcnow()
        self._session.flush()
        return record

    def record_monitoring_log(
        self,
        *,
        correlation_id: str | None,
        trigger: str = "scheduled",
        started_at: datetime,
        finished_at: datetime,
        outcome: str,
        http_status: int | None = None,
        companies_received: int = 0,
        new_count: int = 0,
        updated_count: int = 0,
        error_summary: str | None = None,
    ) -> MonitoringLog:
        duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
        entry = MonitoringLog(
            correlation_id=correlation_id,
            trigger=trigger,
            started_at=started_at,
            finished_at=finished_at,
            outcome=outcome,
            http_status=http_status,
            companies_received=companies_received,
            new_count=new_count,
            updated_count=updated_count,
            error_summary=error_summary,
            duration_ms=duration_ms,
        )
        self._session.add(entry)
        self._session.flush()
        return entry

