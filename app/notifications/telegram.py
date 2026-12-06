"""Telegram Bot API client using HTTPX (with strict token redaction)."""

from dataclasses import dataclass
from enum import StrEnum

import httpx

from app.config.settings import Settings
from app.utils.logger import get_logger, redact_string

logger = get_logger(__name__)


class TelegramSendOutcome(StrEnum):
    """Result classification for a Telegram sendMessage call."""

    SENT = "SENT"
    RETRYABLE_ERROR = "RETRYABLE_ERROR"
    PERMANENT_ERROR = "PERMANENT_ERROR"
    NOT_CONFIGURED = "NOT_CONFIGURED"


@dataclass(slots=True)
class TelegramSendResult:
    """Outcome of a single Telegram sendMessage attempt."""

    outcome: TelegramSendOutcome
    message_id: str | None = None
    error_detail: str | None = None
    retry_after_seconds: float | None = None


class TelegramClient:
    """Minimal async Telegram Bot API client."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self._settings.telegram_bot_token and self._settings.telegram_chat_id)

    async def __aenter__(self) -> "TelegramClient":
        timeout = httpx.Timeout(timeout=20.0, connect=10.0, read=15.0)
        self._client = httpx.AsyncClient(
            base_url="https://api.telegram.org",
            timeout=timeout,
            verify=True,
            transport=self._transport,
        )
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def send_message(self, html_text: str) -> TelegramSendResult:
        """Send an HTML-formatted message to the configured Telegram chat."""
        if not self.is_configured:
            return TelegramSendResult(
                outcome=TelegramSendOutcome.NOT_CONFIGURED,
                error_detail="TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured",
            )
        if self._client is None:
            raise RuntimeError("TelegramClient must be used as an async context manager.")

        token = self._settings.telegram_bot_token
        chat_id = self._settings.telegram_chat_id
        path = f"/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }

        try:
            resp = await self._client.post(path, json=payload)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError) as exc:
            err = redact_string(f"{type(exc).__name__}: {exc}")
            logger.warning("Telegram network error: %s", err)
            return TelegramSendResult(
                outcome=TelegramSendOutcome.RETRYABLE_ERROR,
                error_detail=err,
            )

        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError as exc:
                return TelegramSendResult(
                    outcome=TelegramSendOutcome.RETRYABLE_ERROR,
                    error_detail=f"Invalid JSON from Telegram: {exc}",
                )
            if isinstance(data, dict) and data.get("ok") is True:
                msg_id = str(data.get("result", {}).get("message_id", "")) or None
                return TelegramSendResult(
                    outcome=TelegramSendOutcome.SENT,
                    message_id=msg_id,
                )
            return TelegramSendResult(
                outcome=TelegramSendOutcome.PERMANENT_ERROR,
                error_detail=redact_string(f"Telegram ok=false: {data}"),
            )

        if resp.status_code == 429:
            retry_after: float | None = None
            try:
                body = resp.json()
                ra = body.get("parameters", {}).get("retry_after")
                if ra is not None:
                    retry_after = float(ra)
            except (ValueError, TypeError):
                pass
            if retry_after is None and resp.headers.get("retry-after"):
                try:
                    retry_after = float(resp.headers["retry-after"])
                except ValueError:
                    retry_after = None
            return TelegramSendResult(
                outcome=TelegramSendOutcome.RETRYABLE_ERROR,
                error_detail="Telegram rate limited (HTTP 429)",
                retry_after_seconds=retry_after,
            )

        if resp.status_code >= 500:
            return TelegramSendResult(
                outcome=TelegramSendOutcome.RETRYABLE_ERROR,
                error_detail=f"Telegram server error (HTTP {resp.status_code})",
            )

        # Permanent 4xx (bad token, invalid chat_id, malformed HTML)
        return TelegramSendResult(
            outcome=TelegramSendOutcome.PERMANENT_ERROR,
            error_detail=redact_string(f"Telegram HTTP {resp.status_code}: {resp.text[:200]}"),
        )

