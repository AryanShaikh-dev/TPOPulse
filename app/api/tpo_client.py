"""Standalone HTTPX client for the TPO portal API."""

import asyncio
import json
import random
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx
from pydantic import ValidationError

from app.api.schemas import CompanyListResponse, CompanyRecord
from app.config.settings import Settings
from app.utils.logger import get_logger

logger = get_logger(__name__)


class FetchOutcome(StrEnum):
    """Explicit classification of a TPO API fetch attempt."""

    OK = "OK"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    SERVER_ERROR = "SERVER_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"
    INVALID_RESPONSE = "INVALID_RESPONSE"


@dataclass(slots=True)
class FetchResult:
    """Result returned by `TPOClient.fetch_companies`."""

    outcome: FetchOutcome
    http_status: int | None = None
    companies: list[CompanyRecord] = field(default_factory=list)
    raw_records: list[dict[str, Any]] = field(default_factory=list)
    error_detail: str | None = None
    retry_after_seconds: float | None = None


def _parse_retry_after(header_value: str | None) -> float | None:
    """Parse numeric Retry-After header seconds if present."""
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
        return max(0.0, seconds)
    except ValueError:
        return None


def _looks_like_html(body_text: str, content_type: str) -> bool:
    """Detect HTML login/error pages returned with HTTP 200 or other codes."""
    ct_lower = content_type.lower()
    if "text/html" in ct_lower or "application/xhtml" in ct_lower:
        return True
    stripped = body_text.lstrip()[:200].lower()
    return stripped.startswith("<!doctype html") or stripped.startswith("<html")


class TPOClient:
    """Read-only HTTPX client for `POST /TPOCompanyScheduling/newscheduledscopanies`."""

    def __init__(
        self,
        settings: Settings,
        *,
        session_headers: dict[str, str] | None = None,
        session_cookies: dict[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._session_headers = dict(session_headers or {})
        self._session_cookies = dict(session_cookies or {})
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _build_default_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "gzip, deflate, br",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": self._settings.tpo_frontend_url,
            "Referer": f"{self._settings.tpo_frontend_url}/",
        }
        headers.update(self._session_headers)
        return headers

    async def __aenter__(self) -> "TPOClient":
        timeout = httpx.Timeout(
            timeout=self._settings.http_total_timeout_seconds,
            connect=self._settings.http_connect_timeout_seconds,
            read=self._settings.http_read_timeout_seconds,
        )
        self._client = httpx.AsyncClient(
            base_url=self._settings.tpo_base_url,
            headers=self._build_default_headers(),
            cookies=self._session_cookies,
            timeout=timeout,
            http2=True,
            follow_redirects=False,
            verify=True,
            transport=self._transport,
        )
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def update_session(
        self,
        *,
        session_headers: dict[str, str] | None = None,
        session_cookies: dict[str, str] | None = None,
    ) -> None:
        """Update session headers/cookies on an existing client."""
        if session_headers is not None:
            self._session_headers = dict(session_headers)
        if session_cookies is not None:
            self._session_cookies = dict(session_cookies)
        if self._client is not None:
            self._client.headers.clear()
            self._client.headers.update(self._build_default_headers())
            self._client.cookies.clear()
            self._client.cookies.update(self._session_cookies)

    def _compute_backoff(self, attempt: int, retry_after: float | None = None) -> float:
        if retry_after is not None:
            return retry_after
        base = self._settings.http_backoff_base_seconds * (2**attempt)
        jitter = random.uniform(0.0, base * 0.25)
        return float(base + jitter)

    def _classify_response(self, response: httpx.Response) -> FetchResult:
        status = response.status_code
        content_type = response.headers.get("content-type", "")
        retry_after = _parse_retry_after(response.headers.get("retry-after"))

        # Redirects or explicit auth failure codes
        if status in (401, 403) or (300 <= status < 400):
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                http_status=status,
                error_detail=f"Authentication required (HTTP {status})",
            )

        if status == 429:
            return FetchResult(
                outcome=FetchOutcome.RATE_LIMITED,
                http_status=status,
                error_detail="Rate limited (HTTP 429)",
                retry_after_seconds=retry_after,
            )

        if status >= 500:
            return FetchResult(
                outcome=FetchOutcome.SERVER_ERROR,
                http_status=status,
                error_detail=f"Server error (HTTP {status})",
                retry_after_seconds=retry_after,
            )

        if status != 200:
            return FetchResult(
                outcome=FetchOutcome.INVALID_RESPONSE,
                http_status=status,
                error_detail=f"Unexpected HTTP status {status}",
            )

        body_text = response.text
        if _looks_like_html(body_text, content_type):
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                http_status=status,
                error_detail="Received HTML page instead of JSON (likely login redirect/page)",
            )

        if "json" not in content_type.lower() and content_type != "":
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                http_status=status,
                error_detail=f"Unexpected content-type '{content_type}'",
            )

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            return FetchResult(
                outcome=FetchOutcome.INVALID_RESPONSE,
                http_status=status,
                error_detail=f"Invalid JSON body: {exc}",
            )

        if not isinstance(payload, dict):
            return FetchResult(
                outcome=FetchOutcome.INVALID_RESPONSE,
                http_status=status,
                error_detail="Top-level JSON response is not an object",
            )

        api_status = payload.get("status")
        if api_status != "200":
            return FetchResult(
                outcome=FetchOutcome.AUTH_REQUIRED,
                http_status=status,
                error_detail=f"API status is {api_status!r}, expected '200'",
            )

        try:
            validated = CompanyListResponse.model_validate(payload)
        except ValidationError as exc:
            return FetchResult(
                outcome=FetchOutcome.INVALID_RESPONSE,
                http_status=status,
                error_detail=f"Schema validation failed: {exc.error_count()} error(s)",
            )

        raw_list = payload.get("company_list", [])
        raw_records = [item for item in raw_list if isinstance(item, dict)]
        return FetchResult(
            outcome=FetchOutcome.OK,
            http_status=status,
            companies=validated.company_list,
            raw_records=raw_records,
        )

    async def fetch_companies(self) -> FetchResult:
        """Fetch and validate the full company list from the confirmed endpoint."""
        if self._client is None:
            raise RuntimeError("TPOClient must be used as an async context manager.")

        endpoint = self._settings.tpo_companies_endpoint
        max_retries = self._settings.http_max_retries
        last_result: FetchResult | None = None

        for attempt in range(max_retries + 1):
            try:
                response = await self._client.post(endpoint, content=b"")
            except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError) as exc:
                last_result = FetchResult(
                    outcome=FetchOutcome.NETWORK_ERROR,
                    error_detail=f"{type(exc).__name__}: {exc}",
                )
                if attempt < max_retries:
                    delay = self._compute_backoff(attempt)
                    logger.warning(
                        "TPO network error on attempt %d/%d; retrying in %.2fs",
                        attempt + 1,
                        max_retries + 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                return last_result

            result = self._classify_response(response)
            if result.outcome in (
                FetchOutcome.OK,
                FetchOutcome.AUTH_REQUIRED,
                FetchOutcome.INVALID_RESPONSE,
            ):
                return result

            # Retryable HTTP outcomes: SERVER_ERROR (5xx) and RATE_LIMITED (429)
            last_result = result
            if attempt < max_retries:
                delay = self._compute_backoff(attempt, result.retry_after_seconds)
                logger.warning(
                    "TPO %s (HTTP %s) on attempt %d/%d; retrying in %.2fs",
                    result.outcome,
                    result.http_status,
                    attempt + 1,
                    max_retries + 1,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            return result

        return last_result or FetchResult(
            outcome=FetchOutcome.NETWORK_ERROR,
            error_detail="Exhausted retries",
        )

