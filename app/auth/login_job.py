"""Guided manual-MFA login job (`login(page, ask_user)`).

Reads credentials strictly from Docker secret files (`tpo_user`, `tpo_pass`),
never stores or logs passwords/MFA codes, disables tracing/screenshots, and
never auto-retries wrong passwords or codes.
"""

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app.api.types import FetchOutcome, FetchResult
from app.auth.selectors import (
    SEL_COMPANY_DASHBOARD,
    SEL_MFA,
    SEL_MFA_SUBMIT,
    SEL_PASS,
    SEL_SUBMIT,
    SEL_USER,
)
from app.auth.session_manager import AuthState
from app.config.secrets import read_secret_file
from app.config.settings import Settings
from app.utils.logger import get_logger

logger = get_logger(__name__)

AskCodeFn = Callable[[], Awaitable[str]]
StateHookFn = Callable[[AuthState], None]
_OTP_RE = re.compile(r"^[0-9]{6}$")


async def run_login_flow(
    page: Any,
    ask_user: AskCodeFn,
    *,
    settings: Settings,
    on_state_change: StateHookFn | None = None,
    secrets_dir: Path | None = None,
) -> FetchResult:
    """Execute one login + MFA attempt on `page` without retrying failures."""
    s_dir = secrets_dir or settings.secrets_dir
    try:
        username = read_secret_file(s_dir, "tpo_user")
        password = read_secret_file(s_dir, "tpo_pass")
    except (OSError, ValueError) as exc:
        if on_state_change:
            on_state_change(AuthState.LOGIN_FAILED)
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            error_detail=f"Secret configuration error: {exc}",
        )

    if on_state_change:
        on_state_change(AuthState.LOGGING_IN)

    try:
        logger.info("Login job: navigating to %s", settings.tpo_frontend_url)
        await page.goto(
            settings.tpo_frontend_url,
            wait_until="domcontentloaded",
            timeout=int(max(120000, settings.http_total_timeout_seconds * 1000)),
        )
        logger.info("Login job: domcontentloaded (url=%s); waiting for login form", page.url)
        # Wait up to 60s for the Vue SPA login form (or dashboard if already logged in).
        user_loc = page.locator(SEL_USER).first
        dash_early = page.locator(SEL_COMPANY_DASHBOARD).first
        for _ in range(120):
            if await dash_early.is_visible():
                logger.info("Login job: dashboard already visible; authenticated")
                if on_state_change:
                    on_state_change(AuthState.AUTHENTICATED)
                return FetchResult(outcome=FetchOutcome.OK, http_status=200)
            if await user_loc.is_visible():
                break
            await asyncio.sleep(0.5)
        else:
            logger.warning("Login form not visible after 60s (url=%s)", page.url)
            await user_loc.wait_for(state="visible", timeout=5000)
        logger.info("Login job: login form visible; filling credentials")
        await user_loc.fill(username)
        await page.locator(SEL_PASS).first.fill(password)
    finally:
        # Drop credential references promptly
        username = ""
        password = ""

    await page.locator(SEL_SUBMIT).first.click()
    logger.info("Login job: submitted credentials; waiting for MFA prompt")

    # Wait for either MFA prompt or direct dashboard (e.g. Remember Device)
    mfa_loc = page.locator(SEL_MFA)
    dash_loc = page.locator(SEL_COMPANY_DASHBOARD)

    mfa_visible = False
    for _ in range(120):
        if await dash_loc.count() > 0 and await dash_loc.first.is_visible():
            if on_state_change:
                on_state_change(AuthState.AUTHENTICATED)
            return FetchResult(outcome=FetchOutcome.OK, http_status=200)
        if await mfa_loc.count() > 0 and await mfa_loc.first.is_visible():
            mfa_visible = True
            break
        await asyncio.sleep(0.5)

    if not mfa_visible:
        alert_text = ""
        with contextlib.suppress(Exception):
            alert_loc = page.locator(".v-alert__content, .v-snack__content").first
            if await alert_loc.count() > 0 and await alert_loc.is_visible():
                alert_text = (await alert_loc.inner_text()).strip()[:160]
        logger.warning(
            "Login job: MFA prompt not visible after 60s (url=%s, alert=%r)",
            page.url,
            alert_text,
        )
        if on_state_change:
            on_state_change(AuthState.LOGIN_FAILED)
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            error_detail="Login failed or MFA prompt did not appear (check credentials).",
        )

    if on_state_change:
        on_state_change(AuthState.AWAITING_CODE)

    try:
        code = (await ask_user()).strip()
    except TimeoutError:
        if on_state_change:
            on_state_change(AuthState.AUTH_REQUIRED)
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            error_detail="MFA code prompt timed out after 120s.",
        )
    except asyncio.CancelledError:
        if on_state_change:
            on_state_change(AuthState.AUTH_REQUIRED)
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            error_detail="Login cancelled by user.",
        )

    if not _OTP_RE.fullmatch(code):
        if on_state_change:
            on_state_change(AuthState.LOGIN_FAILED)
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            error_detail="Invalid MFA code format (must be 6 digits).",
        )

    box_count = await mfa_loc.count()
    if box_count >= 6:
        for idx in range(6):
            await mfa_loc.nth(idx).fill(code[idx])
    else:
        await mfa_loc.first.fill(code)
    code = ""

    await page.locator(SEL_MFA_SUBMIT).first.click()

    try:
        await dash_loc.first.wait_for(state="visible", timeout=60000)
    except Exception as exc:
        logger.warning(
            "Login job: MFA verification failed (url=%s, error=%s)",
            page.url,
            exc,
        )
        if on_state_change:
            on_state_change(AuthState.LOGIN_FAILED)
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            error_detail="MFA verification failed (company-dashboard link did not appear).",
        )

    if on_state_change:
        on_state_change(AuthState.AUTHENTICATED)
    logger.info("Guided login succeeded (company-dashboard sidebar link visible).")
    return FetchResult(outcome=FetchOutcome.OK, http_status=200)

