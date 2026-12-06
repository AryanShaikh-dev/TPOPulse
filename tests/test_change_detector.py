"""Tests for Phase 4: Change detection, outbox creation, and safety guards."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.schemas import CompanyRecord
from app.config.settings import Settings
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import Base, Company, CompanyChange, NotificationLog
from app.monitoring.change_detector import ChangeDetector


def _make_sf() -> sessionmaker[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def _rec(
    cid: int,
    name: str = "Acme",
    *,
    min_pkg: float | None = 10.0,
    max_pkg: float | None = 12.0,
    end_date: str | None = "25-Dec-2026",
    is_active: bool | None = True,
    programs: list[str] | None = None,
    extra_desc: str = "v1",
) -> CompanyRecord:
    return CompanyRecord(
        id=cid,
        company=name,
        company_code=f"{name.upper()}-{cid}",
        placementtype="Full Time",
        minPackage=min_pkg,
        maxPackage=max_pkg,
        regStartdate="18-Nov-2026",
        regEnddate=end_date,
        isactive=is_active,
        tpoprogram=programs or ["CSE"],
        job_description=extra_desc,
    )


def test_first_run_baselines_without_alerts_and_skips_empty() -> None:
    sf = _make_sf()
    settings = Settings()

    with db_session(sf) as session:
        det = ChangeDetector(session, settings)
        empty_res = det.process_snapshot([])
        assert empty_res.skipped_empty_baseline is True

        res = det.process_snapshot([_rec(1), _rec(2)])
        assert res.is_baseline is True
        assert res.companies_received == 2

        notif_count = session.scalar(select(func.count()).select_from(NotificationLog))
        assert notif_count == 0


def test_new_id_and_same_name_different_id_create_new_outbox() -> None:
    sf = _make_sf()
    settings = Settings()

    with db_session(sf) as session:
        det = ChangeDetector(session, settings)
        det.process_snapshot([_rec(1, "Visteon")])

    with db_session(sf) as session:
        det = ChangeDetector(session, settings)
        res = det.process_snapshot([_rec(1, "Visteon"), _rec(2, "Visteon")])
        assert res.new_ids == [2]
        assert res.unchanged_count == 1

        notifs = session.scalars(select(NotificationLog)).all()
        assert len(notifs) == 1
        assert notifs[0].event_type == "NEW"
        assert notifs[0].dedupe_key == "NEW:2"
        assert notifs[0].status == "pending"


def test_significant_update_vs_cosmetic_change() -> None:
    sf = _make_sf()
    settings = Settings(enable_update_notifications=True)

    with db_session(sf) as session:
        det = ChangeDetector(session, settings)
        det.process_snapshot([_rec(1, programs=["CSE", "IT"], extra_desc="old desc")])

    # Cosmetic change only (whitespace, reordered array, job_description) -> no alert
    with db_session(sf) as session:
        det = ChangeDetector(session, settings)
        res = det.process_snapshot(
            [_rec(1, programs=["IT", "CSE"], extra_desc="new desc")]
        )
        assert res.updated_ids == []
        assert res.unchanged_count == 1
        assert session.scalar(select(func.count()).select_from(CompanyChange)) == 0
        assert session.scalar(select(func.count()).select_from(NotificationLog)) == 0

    # Significant change (maxPackage + regEnddate) -> CompanyChange + UPDATED outbox
    with db_session(sf) as session:
        det = ChangeDetector(session, settings)
        res2 = det.process_snapshot([_rec(1, max_pkg=18.0, end_date="30-Dec-2026")])
        assert res2.updated_ids == [1]

        changes = session.scalars(select(CompanyChange)).all()
        assert len(changes) == 1
        assert "maxPackage" in changes[0].diff_json
        assert "regEnddate" in changes[0].diff_json

        notifs = session.scalars(select(NotificationLog)).all()
        assert len(notifs) == 1
        assert notifs[0].event_type == "UPDATED"
        assert notifs[0].dedupe_key.startswith("UPDATED:1:")


def test_update_notifications_can_be_disabled() -> None:
    sf = _make_sf()
    settings = Settings(enable_update_notifications=False)

    with db_session(sf) as session:
        ChangeDetector(session, settings).process_snapshot([_rec(1)])

    with db_session(sf) as session:
        res = ChangeDetector(session, settings).process_snapshot([_rec(1, is_active=False)])
        assert res.updated_ids == [1]
        assert session.scalar(select(func.count()).select_from(CompanyChange)) == 1
        assert session.scalar(select(func.count()).select_from(NotificationLog)) == 0


def test_duplicate_ids_in_single_response_deduplicated() -> None:
    sf = _make_sf()
    settings = Settings()

    with db_session(sf) as session:
        ChangeDetector(session, settings).process_snapshot([_rec(1)])

    with db_session(sf) as session:
        res = ChangeDetector(session, settings).process_snapshot([_rec(1), _rec(2), _rec(2)])
        assert res.new_ids == [2]
        assert session.scalar(select(func.count()).select_from(NotificationLog)) == 1


def test_suspicious_empty_or_shrink_does_not_overwrite_db() -> None:
    sf = _make_sf()
    settings = Settings(suspicious_shrink_ratio=0.50)

    with db_session(sf) as session:
        ChangeDetector(session, settings).process_snapshot([_rec(1), _rec(2), _rec(3), _rec(4)])

    # Empty list rejected
    with db_session(sf) as session:
        res_empty = ChangeDetector(session, settings).process_snapshot([])
        assert res_empty.suspicious_shrink is True
        assert session.scalar(select(func.count()).select_from(Company)) == 4

    # >50% shrink (1 out of 4 = 75% drop) rejected
    with db_session(sf) as session:
        res_shrink = ChangeDetector(session, settings).process_snapshot([_rec(1)])
        assert res_shrink.suspicious_shrink is True
        assert session.scalar(select(func.count()).select_from(Company)) == 4

