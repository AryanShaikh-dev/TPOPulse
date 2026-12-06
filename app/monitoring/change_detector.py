"""Change detection engine for TPO company snapshots."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.api.schemas import CompanyRecord
from app.config.settings import Settings
from app.database.models import Company, CompanyChange, NotificationLog, utcnow
from app.database.repository import (
    MonitorRepository,
    compute_content_hash,
    deduplicate_records,
    normalize_watched_fields,
)
from app.utils.logger import get_logger

logger = get_logger(__name__)


def _norm_opt_str(val: str | None) -> str | None:
    if val is None:
        return None
    stripped = val.strip()
    return stripped if stripped else None


def _compute_field_diff(
    old_fields: dict[str, Any], new_fields: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Compute field-level diff between two normalized watched-field dicts."""
    diff: dict[str, dict[str, Any]] = {}
    for key in sorted(set(old_fields.keys()) | set(new_fields.keys())):
        old_val = old_fields.get(key)
        new_val = new_fields.get(key)
        if old_val != new_val:
            diff[key] = {"old": old_val, "new": new_val}
    return diff


def _build_new_payload(rec: CompanyRecord, detected_at: datetime) -> dict[str, Any]:
    return {
        "id": rec.id,
        "company": _norm_opt_str(rec.company),
        "company_code": _norm_opt_str(rec.company_code),
        "academicyear": _norm_opt_str(rec.academicyear),
        "placementtype": _norm_opt_str(rec.placementtype),
        "minPackage": rec.minPackage,
        "maxPackage": rec.maxPackage,
        "regStartdate": _norm_opt_str(rec.regStartdate),
        "regEnddate": _norm_opt_str(rec.regEnddate),
        "regStarttime": _norm_opt_str(rec.regStarttime),
        "regEndtime": _norm_opt_str(rec.regEndtime),
        "isactive": rec.isactive,
        "detected_at": detected_at.isoformat(),
    }


def _build_updated_payload(
    rec: CompanyRecord,
    diff: dict[str, dict[str, Any]],
    detected_at: datetime,
) -> dict[str, Any]:
    return {
        "id": rec.id,
        "company": _norm_opt_str(rec.company),
        "company_code": _norm_opt_str(rec.company_code),
        "diff": diff,
        "detected_at": detected_at.isoformat(),
    }


@dataclass(slots=True)
class ChangeDetectionResult:
    """Summary of processing one validated company snapshot."""

    is_baseline: bool = False
    skipped_empty_baseline: bool = False
    suspicious_shrink: bool = False
    companies_received: int = 0
    new_ids: list[int] = field(default_factory=list)
    updated_ids: list[int] = field(default_factory=list)
    unchanged_count: int = 0
    reason: str | None = None


class ChangeDetector:
    """Detects new companies and significant updates transactionally."""

    def __init__(self, session: Session, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._repo = MonitorRepository(session)

    def process_snapshot(
        self,
        records: list[CompanyRecord],
        raw_records: list[dict[str, Any]] | None = None,
    ) -> ChangeDetectionResult:
        """Process a validated snapshot inside the caller's DB transaction."""
        deduped = deduplicate_records(records, raw_records)
        received_count = len(deduped)

        if not self._repo.is_baseline_completed():
            base_res = self._repo.import_baseline(
                [r for r, _ in deduped],
                [raw for _, raw in deduped],
            )
            if base_res.skipped_empty:
                return ChangeDetectionResult(
                    skipped_empty_baseline=True,
                    companies_received=0,
                    reason="Empty company_list on initial baseline",
                )
            return ChangeDetectionResult(
                is_baseline=True,
                companies_received=base_res.imported_count,
            )

        known_map = self._repo.get_known_companies_map()
        known_count = len(known_map)

        # Safety guard against empty or suspiciously truncated responses
        if known_count > 0:
            if received_count == 0:
                reason = f"Suspicious empty company_list when DB holds {known_count} companies"
                logger.error(reason)
                return ChangeDetectionResult(
                    suspicious_shrink=True,
                    companies_received=0,
                    reason=reason,
                )
            drop_ratio = (known_count - received_count) / known_count
            if drop_ratio > self._settings.suspicious_shrink_ratio:
                reason = (
                    f"Suspicious shrink: received {received_count} vs {known_count} known "
                    f"(drop {drop_ratio:.1%} > {self._settings.suspicious_shrink_ratio:.1%})"
                )
                logger.error(reason)
                return ChangeDetectionResult(
                    suspicious_shrink=True,
                    companies_received=received_count,
                    reason=reason,
                )

        now = utcnow()
        new_ids: list[int] = []
        updated_ids: list[int] = []
        unchanged_count = 0

        for rec, raw in deduped:
            new_hash = compute_content_hash(rec)
            existing = known_map.get(rec.id)

            if existing is None:
                company = Company(
                    id=rec.id,
                    company=_norm_opt_str(rec.company),
                    company_code=_norm_opt_str(rec.company_code),
                    academic_year=_norm_opt_str(rec.academicyear),
                    placement_type=_norm_opt_str(rec.placementtype),
                    min_package=rec.minPackage,
                    max_package=rec.maxPackage,
                    reg_start_date=_norm_opt_str(rec.regStartdate),
                    reg_end_date=_norm_opt_str(rec.regEnddate),
                    reg_start_time=_norm_opt_str(rec.regStarttime),
                    reg_end_time=_norm_opt_str(rec.regEndtime),
                    is_active=rec.isactive,
                    raw_json=raw,
                    content_hash=new_hash,
                    first_seen_at=now,
                    last_seen_at=now,
                    last_changed_at=now,
                    is_baseline=False,
                )
                self._session.add(company)
                self._session.add(
                    NotificationLog(
                        company_id=rec.id,
                        event_type="NEW",
                        dedupe_key=f"NEW:{rec.id}",
                        payload=_build_new_payload(rec, now),
                        status="pending",
                        created_at=now,
                    )
                )
                new_ids.append(rec.id)
                continue

            existing.last_seen_at = now
            existing.missing_since = None

            if new_hash == existing.content_hash:
                existing.raw_json = raw
                unchanged_count += 1
                continue

            old_rec = CompanyRecord.model_validate(existing.raw_json)
            diff = _compute_field_diff(
                normalize_watched_fields(old_rec),
                normalize_watched_fields(rec),
            )
            change_hash = hashlib.sha256(
                json.dumps(
                    {"id": rec.id, "hash": new_hash, "diff": diff},
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()[:16]

            existing.company = _norm_opt_str(rec.company)
            existing.company_code = _norm_opt_str(rec.company_code)
            existing.academic_year = _norm_opt_str(rec.academicyear)
            existing.placement_type = _norm_opt_str(rec.placementtype)
            existing.min_package = rec.minPackage
            existing.max_package = rec.maxPackage
            existing.reg_start_date = _norm_opt_str(rec.regStartdate)
            existing.reg_end_date = _norm_opt_str(rec.regEnddate)
            existing.reg_start_time = _norm_opt_str(rec.regStarttime)
            existing.reg_end_time = _norm_opt_str(rec.regEndtime)
            existing.is_active = rec.isactive
            existing.raw_json = raw
            existing.content_hash = new_hash
            existing.last_changed_at = now

            self._session.add(
                CompanyChange(
                    company_id=rec.id,
                    change_hash=change_hash,
                    diff_json=diff,
                    detected_at=now,
                )
            )
            if self._settings.enable_update_notifications:
                self._session.add(
                    NotificationLog(
                        company_id=rec.id,
                        event_type="UPDATED",
                        dedupe_key=f"UPDATED:{rec.id}:{change_hash}",
                        payload=_build_updated_payload(rec, diff, now),
                        status="pending",
                        created_at=now,
                    )
                )
            updated_ids.append(rec.id)

        state = self._repo.get_or_create_monitor_state()
        state.last_successful_poll_at = now
        state.updated_at = now
        self._session.flush()

        return ChangeDetectionResult(
            is_baseline=False,
            companies_received=received_count,
            new_ids=new_ids,
            updated_ids=updated_ids,
            unchanged_count=unchanged_count,
        )

