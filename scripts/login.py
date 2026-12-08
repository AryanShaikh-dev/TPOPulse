"""Interactive manual-MFA login script for the persistent real-Chrome profile.

Usage:
    python -m scripts.login [--profile-dir ./secrets/chrome_profile] [--no-verify]
    python -m scripts.login --cdp http://127.0.0.1:9222

Never automates credentials or TOTP OTPs, never exports or replays cookies/tokens,
and never moves the browser profile across machines.
"""

import argparse
import asyncio
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

from app.api.profile_browser_client import ProfileBrowserClient
from app.api.types import FetchOutcome
from app.auth.session_manager import SessionManager, restrict_directory_permissions
from app.config.settings import get_settings


async def _verify_profile(
    profile_dir: Path, cdp_url: str | None
) -> tuple[FetchOutcome, int, str | None]:
    settings = get_settings()
    settings = settings.model_copy(
        update={
            "browser_profile_dir": profile_dir,
            "browser_cdp_url": cdp_url,
        }
    )
    mgr = SessionManager(profile_dir, cdp_url)
    mgr.load()

    async with ProfileBrowserClient(settings) as client:
        result = await client.fetch_companies()
        mgr.record_fetch_result(result)

    return result.outcome, len(result.companies), result.error_detail


def run_manual_login(
    profile_dir: Path,
    *,
    verify: bool = True,
    cdp_url: str | None = None,
) -> int:
    settings = get_settings()
    profile_dir.mkdir(parents=True, exist_ok=True)
    restrict_directory_permissions(profile_dir)

    if not cdp_url:
        print(f"Opening persistent real Chrome profile at {profile_dir} ...")
        print(f"1. Log in to {settings.tpo_frontend_url} with Google Authenticator MFA.")
        print("2. Wait until you land on /home (or open Companies Dashboard once).")
        print("3. Close the Chrome window (or press ENTER here) when done.")

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                str(profile_dir),
                channel="chrome",
                headless=False,
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(settings.tpo_frontend_url, wait_until="commit", timeout=90000)
            input("\nPress ENTER after you are logged in on /home... ")
            context.close()
    else:
        print(f"Using existing local Chrome via CDP ({cdp_url}).")
        input("Ensure you are logged in on /home, then press ENTER to verify... ")

    if not verify:
        return 0

    print("Verifying persistent profile via ProfileBrowserClient...")
    outcome, count, err = asyncio.run(_verify_profile(profile_dir, cdp_url))
    if outcome == FetchOutcome.OK:
        print(f"SUCCESS: Verified persistent profile ({count} companies).")
        return 0

    print(f"WARNING: Verification returned {outcome.value}: {err}")
    return 1


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="Manual MFA login into the persistent real-Chrome profile."
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=settings.browser_profile_dir,
        help="Persistent Chrome user-data-dir path.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip immediate ProfileBrowserClient verification after login.",
    )
    parser.add_argument(
        "--cdp",
        type=str,
        default=None,
        help="Optional local Chrome CDP URL (127.0.0.1 / localhost only).",
    )
    args = parser.parse_args(argv)
    return run_manual_login(
        args.profile_dir,
        verify=not args.no_verify,
        cdp_url=args.cdp,
    )


if __name__ == "__main__":
    sys.exit(main())
