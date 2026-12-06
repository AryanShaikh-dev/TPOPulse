"""Initialize the baseline company dataset atomically and idempotently.

Usage:
    python -m scripts.initialize_baseline [--fixture tests/fixtures/sample_companies.json]
    python -m scripts.initialize_baseline [--session-file ./secrets/session_state.json]
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

from app.api.schemas import CompanyListResponse
from app.api.tpo_client import FetchOutcome, TPOClient
from app.auth.session_manager import SessionManager
from app.config.settings import get_settings
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import Base
from app.database.repository import MonitorRepository


async def _fetch_live(
    session_file: Path | None,
) -> tuple[FetchOutcome, list[dict[str, object]], str | None]:
    settings = get_settings()
    target = session_file or settings.session_state_path
    mgr = SessionManager(target)
    if target.exists():
        mgr.load()

    async with TPOClient(settings) as client:
        if mgr.has_credentials:
            mgr.apply_to_client(client)
        result = await client.fetch_companies()
        return result.outcome, result.raw_records, result.error_detail


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Initialize TPO baseline in database.")
    parser.add_argument("--fixture", type=Path, default=None, help="Load companies from JSON file.")
    parser.add_argument("--session-file", type=Path, default=None, help="Session state JSON path.")
    parser.add_argument(
        "--create-tables",
        action="store_true",
        help="Create tables directly if Alembic migrations have not been run (useful for SQLite).",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    if args.create_tables:
        Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)

    if args.fixture is not None:
        raw_payload = json.loads(args.fixture.read_text(encoding="utf-8"))
        validated = CompanyListResponse.model_validate(raw_payload)
        raw_records = [
            item for item in raw_payload.get("company_list", []) if isinstance(item, dict)
        ]
        records = validated.company_list
    else:
        outcome, raw_records_obj, err = asyncio.run(_fetch_live(args.session_file))
        if outcome != FetchOutcome.OK:
            print(json.dumps({"outcome": outcome.value, "error": err}, indent=2))
            return 1
        validated = CompanyListResponse.model_validate(
            {"status": "200", "company_list": raw_records_obj}
        )
        raw_records = [dict(r) for r in raw_records_obj]
        records = validated.company_list

    with db_session(session_factory) as session:
        repo = MonitorRepository(session)
        res = repo.import_baseline(records, raw_records)

    print(
        json.dumps(
            {
                "already_completed": res.already_completed,
                "imported_count": res.imported_count,
                "skipped_empty": res.skipped_empty,
                "baseline_completed_at": (
                    res.baseline_completed_at.isoformat() if res.baseline_completed_at else None
                ),
            },
            indent=2,
        )
    )
    return 1 if res.skipped_empty else 0


if __name__ == "__main__":
    sys.exit(main())
