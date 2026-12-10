"""Tests for Phase 3: Database models, constraints, repository, and baseline script."""

import json
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.api.schemas import CompanyListResponse, CompanyRecord
from app.database.connection import (
    create_db_engine,
    create_session_factory,
    db_session,
    postgres_advisory_lock,
)
from app.database.models import Base, Company, NotificationLog, utcnow
from app.database.repository import MonitorRepository, compute_content_hash
from scripts.initialize_baseline import main as baseline_main

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sample_companies.json"


def _make_sqlite_session_factory() -> sessionmaker[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def test_baseline_import_is_atomic_and_idempotent() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    parsed = CompanyListResponse.model_validate(payload)
    sf = _make_sqlite_session_factory()

    with db_session(sf) as session:
        repo = MonitorRepository(session)
        res1 = repo.import_baseline(parsed.company_list, payload["company_list"])
        assert res1.already_completed is False
        assert res1.imported_count == 2
        assert res1.baseline_completed_at is not None

        # Zero per-company notifications created during baseline
        notif_count = session.scalar(select(func.count()).select_from(NotificationLog))
        assert notif_count == 0

        # Null-heavy record (id=6073) stored cleanly
        c2 = session.get(Company, 6073)
        assert c2 is not None
        assert c2.min_package is None
        assert c2.reg_start_date is None
        assert c2.is_baseline is True

    # Re-running baseline is a safe no-op
    with db_session(sf) as session:
        repo = MonitorRepository(session)
        res2 = repo.import_baseline(parsed.company_list, payload["company_list"])
        assert res2.already_completed is True
        assert res2.imported_count == 0


def test_empty_response_does_not_complete_baseline() -> None:
    sf = _make_sqlite_session_factory()
    with db_session(sf) as session:
        repo = MonitorRepository(session)
        res = repo.import_baseline([], [])
        assert res.skipped_empty is True
        assert repo.is_baseline_completed() is False


def test_unique_company_id_and_dedupe_key_constraints() -> None:
    sf = _make_sqlite_session_factory()
    with db_session(sf) as session:
        session.add(
            Company(
                id=100,
                company="Visteon",
                raw_json={"id": 100},
                content_hash="abc",
            )
        )
        # Same company name, different ID -> allowed
        session.add(
            Company(
                id=101,
                company="Visteon",
                raw_json={"id": 101},
                content_hash="abc",
            )
        )
        session.flush()

        # Duplicate notification dedupe_key -> IntegrityError
        session.add(
            NotificationLog(
                company_id=100,
                event_type="NEW",
                dedupe_key="NEW:100",
                payload={"id": 100},
            )
        )
        session.flush()
        session.add(
            NotificationLog(
                company_id=100,
                event_type="NEW",
                dedupe_key="NEW:100",
                payload={"id": 100},
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()


def test_content_hash_normalization() -> None:
    r1 = CompanyRecord(
        id=1,
        placementtype="Full Time ",
        minPackage=10.0,
        tpoprogram=["BTech", "MTech"],
    )
    r2 = CompanyRecord(
        id=1,
        placementtype="Full Time",
        minPackage=10.0000,
        tpoprogram=["MTech", "BTech"],
    )
    r3 = CompanyRecord(
        id=1,
        placementtype="Full Time",
        minPackage=12.0,
        tpoprogram=["BTech", "MTech"],
    )
    assert compute_content_hash(r1) == compute_content_hash(r2)
    assert compute_content_hash(r1) != compute_content_hash(r3)


def test_advisory_lock_helper_and_monitoring_log() -> None:
    sf = _make_sqlite_session_factory()
    with db_session(sf) as session, postgres_advisory_lock(session) as acquired:
        assert acquired is True
        repo = MonitorRepository(session)
        now = utcnow()
        log = repo.record_monitoring_log(
            correlation_id="corr-1",
            trigger="manual",
            started_at=now,
            finished_at=now,
            outcome="success",
            http_status=200,
            companies_received=2,
        )
        assert log.id is not None
        assert log.trigger == "manual"

        auth_row = repo.sync_auth_state(
            state="AUTHENTICATED",
            login_at=now,
            expires_at=now,
        )
        assert auth_row.state == "AUTHENTICATED"
        assert auth_row.id == 1


def test_initialize_baseline_script_with_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "test_baseline.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    from app.config.settings import get_settings

    get_settings.cache_clear()
    try:
        code1 = baseline_main(["--fixture", str(FIXTURE_PATH), "--create-tables"])
        assert code1 == 0
        code2 = baseline_main(["--fixture", str(FIXTURE_PATH)])
        assert code2 == 0
    finally:
        get_settings.cache_clear()
