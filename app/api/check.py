"""CLI check tool for inspecting TPO API responses safely (`python -m app.api.check`)."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.api.profile_browser_client import ProfileBrowserClient
from app.api.schemas import CompanyListResponse, CompanyRecord
from app.api.types import FetchOutcome
from app.auth.session_manager import SessionManager
from app.config.settings import get_settings


def summarize_records(records: list[CompanyRecord]) -> dict[str, Any]:
    """Build a sanitized summary of fetched company records (no secrets or PII)."""
    ids = [r.id for r in records]
    unique_ids = len(set(ids))
    duplicate_count = len(ids) - unique_ids

    null_stats = {
        "company": sum(1 for r in records if not r.company),
        "company_code": sum(1 for r in records if not r.company_code),
        "regStartdate": sum(1 for r in records if not r.regStartdate),
        "regEnddate": sum(1 for r in records if not r.regEnddate),
        "minPackage": sum(1 for r in records if r.minPackage is None),
        "maxPackage": sum(1 for r in records if r.maxPackage is None),
        "isactive": sum(1 for r in records if r.isactive is None),
    }

    samples = [
        {
            "id": r.id,
            "company": r.company,
            "company_code": r.company_code,
            "placementtype": r.placementtype,
            "isactive": r.isactive,
            "regStartdate": r.regStartdate,
            "regEnddate": r.regEnddate,
        }
        for r in records[:3]
    ]

    return {
        "total_records": len(records),
        "unique_ids": unique_ids,
        "duplicate_ids": duplicate_count,
        "null_stats": null_stats,
        "sample_records": samples,
    }


def _load_fixture(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    validated = CompanyListResponse.model_validate(raw)
    return {
        "source": str(path),
        "outcome": FetchOutcome.OK.value,
        "api_status": validated.status,
        **summarize_records(validated.company_list),
    }


async def _run_live(cdp_url: str | None) -> tuple[int, dict[str, Any]]:
    settings = get_settings()
    if cdp_url:
        settings = settings.model_copy(update={"browser_cdp_url": cdp_url})

    session_mgr = SessionManager(settings.browser_profile_dir, settings.browser_cdp_url)
    session_mgr.load()

    async with ProfileBrowserClient(settings) as client:
        result = await client.fetch_companies()
        session_mgr.record_fetch_result(result)

    if result.outcome != FetchOutcome.OK:
        return 1, {
            "outcome": result.outcome.value,
            "http_status": result.http_status,
            "error_detail": result.error_detail,
            "security_alert": result.security_alert,
            "auth_state": session_mgr.metadata.state.value,
        }

    return 0, {
        "outcome": result.outcome.value,
        "http_status": result.http_status,
        "auth_state": session_mgr.metadata.state.value,
        **summarize_records(result.companies),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a sanitized TPO API check and print a summary."
    )
    parser.add_argument(
        "--fixture",
        type=Path,
        default=None,
        help="Optional local JSON fixture to validate instead of hitting the live portal.",
    )
    parser.add_argument(
        "--cdp",
        type=str,
        default=None,
        help="Optional local Chrome CDP URL (127.0.0.1 / localhost only).",
    )
    args = parser.parse_args(argv)

    if args.fixture is not None:
        try:
            summary = _load_fixture(args.fixture)
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            print(json.dumps({"outcome": "INVALID_RESPONSE", "error": str(exc)}, indent=2))
            return 1
        print(json.dumps(summary, indent=2))
        return 0

    exit_code, summary = asyncio.run(_run_live(args.cdp))
    print(json.dumps(summary, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
