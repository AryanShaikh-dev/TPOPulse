"""Persistent real-Chrome profile client for TPO monitoring (Rules 1-4).

Uses one persistent real-Chrome profile (`launch_persistent_context` with
`channel="chrome"`, `headless=False` under Xvfb) or connects to a local-only
Chrome instance over CDP (`127.0.0.1` / `localhost` only).

No session replay, no fingerprint spoofing, no automation-hiding flags, and no
router-guard bypasses. Navigation happens strictly through the UI.
"""

import contextlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Response,
    async_playwright,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)
from pydantic import ValidationError

from app.api.schemas import CompanyListResponse
from app.api.types import FetchOutcome, FetchResult
from app.auth.login_job import AskCodeFn, StateHookFn, run_login_flow
from app.auth.selectors import SEL_COMPANY_DASHBOARD
from app.auth.session_manager import parse_jwt_exp_unverified
from app.config.settings import Settings
from app.utils.logger import get_logger

logger = get_logger(__name__)

_COMPANY_MENU_SELECTOR = SEL_COMPANY_DASHBOARD
_HOME_MENU_SELECTOR = "a[href='/home']"
_CHROMIUM_LOCK_FILES = ("SingletonLock", "SingletonCookie", "SingletonSocket")


def _cleanup_stale_profile_locks(profile_dir: Path) -> None:
    """Remove stale Chromium Singleton* lock files/symlinks left by crashed containers."""
    for name in _CHROMIUM_LOCK_FILES:
        lock_path = profile_dir / name
        if lock_path.is_symlink() or lock_path.exists():
            with contextlib.suppress(OSError):
                lock_path.unlink()
                logger.info("Removed stale Chrome profile lock: %s", name)


def classify_api_response(status_code: int, body_text: str) -> FetchResult:
    """Classify a captured `newschedulesdcopanies` HTTP response."""
    if status_code in (401, 403):
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            http_status=status_code,
            error_detail=f"Authentication required (HTTP {status_code})",
        )
    if status_code == 429:
        return FetchResult(
            outcome=FetchOutcome.RATE_LIMITED,
            http_status=status_code,
            error_detail="Rate limited (HTTP 429)",
        )
    if status_code >= 500:
        return FetchResult(
            outcome=FetchOutcome.SERVER_ERROR,
            http_status=status_code,
            error_detail=f"Server error (HTTP {status_code})",
        )

    try:
        payload = json.loads(body_text)
    except ValueError as exc:
        return FetchResult(
            outcome=FetchOutcome.INVALID_RESPONSE,
            http_status=status_code,
            error_detail=f"Invalid JSON from portal: {exc}",
        )

    if not isinstance(payload, dict):
        return FetchResult(
            outcome=FetchOutcome.INVALID_RESPONSE,
            http_status=status_code,
            error_detail="Top-level response is not a JSON object",
        )

    err_str = str(payload.get("error", ""))
    msg_str = str(payload.get("msg", ""))
    is_security_alert = "security alert" in err_str.lower() or "hijacking" in err_str.lower()
    if is_security_alert:
        return FetchResult(
            outcome=FetchOutcome.AUTH_REQUIRED,
            http_status=status_code,
            error_detail=f"Portal security alert: {err_str}",
            security_alert=True,
        )

    if status_code != 200 or payload.get("status") != "200":
        if (
            msg_str in ("401", "403")
            or str(payload.get("status")) in ("401", "403")
            or "token" in err_str.lower()
            or "auth" in err_str.lower()
        ):
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                http_status=status_code,
                error_detail=f"Authentication required (HTTP {status_code}: {err_str or msg_str})",
            )
        return FetchResult(
            outcome=FetchOutcome.INVALID_RESPONSE,
            http_status=status_code,
            error_detail=f"Unexpected status HTTP {status_code} / api={payload.get('status')}",
        )

    try:
        validated = CompanyListResponse.model_validate(payload)
    except ValidationError as exc:
        return FetchResult(
            outcome=FetchOutcome.INVALID_RESPONSE,
            http_status=status_code,
            error_detail=f"Schema validation failed: {exc.error_count()} error(s)",
        )

    raw_list = payload.get("company_list", [])
    raw_records = [item for item in raw_list if isinstance(item, dict)]
    return FetchResult(
        outcome=FetchOutcome.OK,
        http_status=status_code,
        companies=validated.company_list,
        raw_records=raw_records,
    )


# Low-RAM Chrome flags for 1 GiB VM (each documented separately; no stealth/anti-bot flags):
# - --disable-gpu: avoids spawning a GPU process under Xvfb software rendering.
# - --disable-extensions: prevents background extension processes from consuming RAM.
# (Removed --disable-software-rasterizer and --js-flags=--max-old-space-size=256 as they
# slowed down heavy Vuetify SPA hydration on 1 vCPU.)
CHROME_LAUNCH_ARGS: tuple[str, ...] = (
    "--disable-gpu",
    "--disable-extensions",
)


class ProfileBrowserClient:
    """Fetches company snapshots inside one persistent real-Chrome profile."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._owns_context: bool = False

    async def __aenter__(self) -> "ProfileBrowserClient":
        self._pw = await async_playwright().start()
        if self._settings.browser_cdp_url:
            host = (urlparse(self._settings.browser_cdp_url).hostname or "").lower()
            if host not in ("127.0.0.1", "localhost"):
                raise ValueError("CDP connection is restricted to 127.0.0.1 / localhost.")
            self._browser = await self._pw.chromium.connect_over_cdp(
                self._settings.browser_cdp_url
            )
            self._context = (
                self._browser.contexts[0]
                if self._browser.contexts
                else await self._browser.new_context()
            )
            self._owns_context = False
        else:
            profile_dir = self._settings.browser_profile_dir
            profile_dir.mkdir(parents=True, exist_ok=True)
            _cleanup_stale_profile_locks(profile_dir)
            self._context = await self._pw.chromium.launch_persistent_context(
                str(profile_dir),
                channel="chrome",
                headless=False,
                viewport={"width": 1024, "height": 768},
                args=list(CHROME_LAUNCH_ARGS),
            )
            self._owns_context = True
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._owns_context and self._context is not None:
            await self._context.close()
        self._context = None
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None

    async def _get_or_open_page(self) -> Page:
        assert self._context is not None
        for pg in self._context.pages:
            if "tpo.vierp.in" in pg.url:
                return pg
        return self._context.pages[0] if self._context.pages else await self._context.new_page()

    async def _ensure_on_home(
        self, page: Page, logout_seen: list[bool], *, force_reload: bool = False
    ) -> FetchResult | None:
        home_url = f"{self._settings.tpo_frontend_url.rstrip('/')}/home"
        current_path = urlparse(page.url).path.rstrip("/")
        if force_reload or current_path != "/home":
            goto_timeout_ms = max(90000, int(self._settings.http_total_timeout_seconds * 1000))
            try:
                await page.goto(
                    home_url,
                    wait_until="domcontentloaded",
                    timeout=goto_timeout_ms,
                )
            except PlaywrightTimeoutError:
                return FetchResult(
                    outcome=FetchOutcome.NETWORK_ERROR,
                    error_detail="Timed out loading /home in browser profile",
                )
            except Exception as exc:
                return FetchResult(
                    outcome=FetchOutcome.NETWORK_ERROR,
                    error_detail=f"Browser navigation error on /home: {type(exc).__name__}: {exc}",
                )
            try:
                await page.wait_for_load_state("networkidle", timeout=20000)
            except PlaywrightTimeoutError:
                await page.wait_for_timeout(5000)

        if logout_seen[0]:
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                error_detail="Portal called /login/logout",
            )

        landed_path = urlparse(page.url).path.rstrip("/")
        if landed_path == "" or "login" in landed_path.lower():
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                error_detail=f"Redirected to login page ({page.url.split('?')[0]})",
            )

        if await page.locator("input[type='password']").count() > 0:
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                error_detail="Login form detected (session not active)",
            )
        return None

    async def _extract_jwt_exp(self, page: Page) -> datetime | None:
        """Read JWT `exp` claim from localStorage/cookies without storing or logging the token."""
        with contextlib.suppress(Exception):
            ls_tok = await page.evaluate("() => window.localStorage.getItem('edudesk_token')")
            if isinstance(ls_tok, str):
                exp = parse_jwt_exp_unverified(ls_tok)
                if exp is not None:
                    return exp
        if self._context is not None:
            with contextlib.suppress(Exception):
                for cookie in await self._context.cookies():
                    if cookie.get("name") == "EPS_TOKEN" and isinstance(cookie.get("value"), str):
                        exp = parse_jwt_exp_unverified(cookie["value"])
                        if exp is not None:
                            return exp
        return None

    async def _return_to_home(self, page: Page) -> None:
        home_loc = page.locator(_HOME_MENU_SELECTOR)
        if await home_loc.count() > 0 and await home_loc.first.is_visible():
            await home_loc.first.click()
        else:
            await page.go_back()
        await page.wait_for_timeout(1500)

    async def fetch_companies(self) -> FetchResult:
        """Execute one UI-driven fetch cycle in the persistent Chrome profile."""
        if self._context is None:
            raise RuntimeError("ProfileBrowserClient must be used as an async context manager.")

        page = await self._get_or_open_page()
        logout_seen = [False]
        early_response: list[tuple[int, str]] = []

        async def _on_response(resp: Response) -> None:
            if "/login/logout" in resp.url:
                logout_seen[0] = True
            elif self._settings.tpo_companies_endpoint in resp.url and not early_response:
                with contextlib.suppress(Exception):
                    early_response.append((resp.status, await resp.text()))

        page.on("response", _on_response)
        try:
            # Always load /home so the portal's own /login/refresh can extend the session
            auth_err = await self._ensure_on_home(page, logout_seen, force_reload=True)
            if auth_err is not None:
                return auth_err

            if early_response:
                status_code, body_text = early_response[0]
            else:
                menu_loc = page.locator(_COMPANY_MENU_SELECTOR)
                try:
                    await menu_loc.first.wait_for(state="visible", timeout=30000)
                except PlaywrightTimeoutError:
                    return FetchResult(
                        outcome=FetchOutcome.INVALID_RESPONSE,
                        error_detail=f"Menu selector {_COMPANY_MENU_SELECTOR!r} not visible",
                    )

                await page.wait_for_timeout(500)

                timeout_ms = int(self._settings.http_read_timeout_seconds * 1000)
                try:
                    async with page.expect_response(
                        lambda r: self._settings.tpo_companies_endpoint in r.url,
                        timeout=timeout_ms,
                    ) as resp_info:
                        await menu_loc.first.click()
                    resp = await resp_info.value
                    body_text = await resp.text()
                    status_code = resp.status
                except PlaywrightTimeoutError:
                    if early_response:
                        status_code, body_text = early_response[0]
                    elif logout_seen[0] or await page.locator("input[type='password']").count() > 0:
                        return FetchResult(
                            outcome=FetchOutcome.AUTH_REQUIRED,
                            error_detail="Session expired while navigating to Companies Dashboard",
                        )
                    else:
                        return FetchResult(
                            outcome=FetchOutcome.NETWORK_ERROR,
                            error_detail="Timed out waiting for newschedulesdcopanies response",
                        )
                except Exception as exc:
                    return FetchResult(
                        outcome=FetchOutcome.NETWORK_ERROR,
                        error_detail=f"{type(exc).__name__}: {exc}",
                    )

            if logout_seen[0]:
                return FetchResult(
                    outcome=FetchOutcome.AUTH_REQUIRED,
                    http_status=status_code,
                    error_detail="Portal called /login/logout during fetch",
                )

            result = classify_api_response(status_code, body_text)
            if result.outcome == FetchOutcome.OK:
                result.jwt_exp = await self._extract_jwt_exp(page)
                await self._return_to_home(page)
            return result
        finally:
            remove_listener: Any = getattr(page, "remove_listener", None)
            if callable(remove_listener):
                remove_listener("response", _on_response)

    async def check_auth(self) -> FetchResult:
        """Check whether the persistent Chrome profile is currently authenticated."""
        if self._context is None:
            raise RuntimeError("ProfileBrowserClient must be used as an async context manager.")

        page = await self._get_or_open_page()
        logout_seen = [False]

        async def _on_response(resp: Response) -> None:
            if "/login/logout" in resp.url:
                logout_seen[0] = True

        page.on("response", _on_response)
        try:
            auth_err = await self._ensure_on_home(page, logout_seen, force_reload=True)
            if auth_err is not None:
                return auth_err
            menu_loc = page.locator(_COMPANY_MENU_SELECTOR)
            if await menu_loc.count() > 0 and await menu_loc.first.is_visible():
                jwt_exp = await self._extract_jwt_exp(page)
                return FetchResult(outcome=FetchOutcome.OK, http_status=200, jwt_exp=jwt_exp)
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                error_detail="Company dashboard link not visible on /home",
            )
        finally:
            remove_listener: Any = getattr(page, "remove_listener", None)
            if callable(remove_listener):
                remove_listener("response", _on_response)

    async def login(
        self,
        ask_user: AskCodeFn,
        *,
        on_state_change: StateHookFn | None = None,
    ) -> FetchResult:
        """Run one guided login + MFA attempt inside the persistent Chrome profile."""
        if self._context is None:
            raise RuntimeError("ProfileBrowserClient must be used as an async context manager.")
        page = await self._get_or_open_page()
        res = await run_login_flow(
            page,
            ask_user,
            settings=self._settings,
            on_state_change=on_state_change,
        )
        if res.outcome == FetchOutcome.OK:
            res.jwt_exp = await self._extract_jwt_exp(page)
        return res

