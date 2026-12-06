"""Interactive manual-MFA login script using headed Playwright.

Usage:
    python -m scripts.login [--output ./secrets/session_state.json] [--no-verify]

Never automates credentials or TOTP OTPs. Saves Playwright storage_state plus
allowlisted request headers captured during your manual navigation, with
restricted file permissions (0600 on POSIX).
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from playwright.sync_api import Request, sync_playwright

from app.api.tpo_client import FetchOutcome, TPOClient
from app.auth.session_manager import SessionManager, restrict_file_permissions
from app.config.settings import get_settings

_CAPTURE_HEADERS = frozenset(
    {
        "eps-purpose",
        "eps-tenant",
        "eps-uid",
        "router-path",
        "x-device-signature",
        "x-request-timestamp",
        "authorization",
    }
)


async def _verify_session_without_browser(
    session_path: Path,
) -> tuple[FetchOutcome, int, str | None]:
    settings = get_settings()
    mgr = SessionManager(session_path)
    if not mgr.load():
        return FetchOutcome.INVALID_RESPONSE, 0, mgr.metadata.last_error

    async with TPOClient(settings) as client:
        mgr.apply_to_client(client)
        result = await client.fetch_companies()
        mgr.record_fetch_result(result)

    return result.outcome, len(result.companies), result.error_detail


def run_manual_login(output_path: Path, verify: bool = True) -> int:
    settings = get_settings()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    captured_headers: dict[str, str] = {}

    print(f"Opening headed browser for {settings.tpo_frontend_url} ...")
    print("1. Log in with your student credentials and Google Authenticator (TOTP) MFA.")
    print("2. Navigate to the Companies / Placement Scheduling page so the API call fires.")
    print("3. Return here and press ENTER to save your session state.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        def _on_request(req: Request) -> None:
            if settings.tpo_companies_endpoint in req.url:
                for k, v in req.headers.items():
                    if k.lower() in _CAPTURE_HEADERS:
                        captured_headers[k.lower()] = v

        page.on("request", _on_request)
        page.goto(settings.tpo_frontend_url, wait_until="domcontentloaded")

        input("\nPress ENTER after you have logged in and opened the Companies page... ")

        storage_state: dict[str, Any] = dict(context.storage_state())
        if captured_headers:
            storage_state["captured_headers"] = captured_headers

        output_path.write_text(json.dumps(storage_state, indent=2), encoding="utf-8")
        restrict_file_permissions(output_path)
        browser.close()

    print(
        f"Saved session state to {output_path} "
        f"(cookies={len(storage_state.get('cookies', []))}, "
        f"captured_header_names={sorted(captured_headers.keys())})."
    )

    if not verify:
        return 0

    print("Verifying session replay with TPOClient (no browser)...")
    outcome, count, err = asyncio.run(_verify_session_without_browser(output_path))
    if outcome == FetchOutcome.OK:
        print(f"SUCCESS: TPOClient verified session without a browser ({count} companies).")
        return 0

    print(f"WARNING: Verification returned {outcome.value}: {err}")
    print(
        "If this is AUTH_REQUIRED despite logging in, the endpoint may require "
        "per-request dynamic JS signing (x-device-signature / x-request-timestamp)."
    )
    return 1


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Manual MFA login for TPO Monitor.")
    parser.add_argument(
        "--output",
        type=Path,
        default=settings.session_state_path,
        help="Path to write session_state.json",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip immediate HTTPX verification after saving session state.",
    )
    args = parser.parse_args(argv)
    return run_manual_login(args.output, verify=not args.no_verify)


if __name__ == "__main__":
    sys.exit(main())
