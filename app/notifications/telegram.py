"""Telegram Bot API client using HTTPX (with strict token redaction)."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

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
        timeout = httpx.Timeout(
            timeout=float(self._settings.telegram_poll_timeout_seconds) + 15.0,
            connect=10.0,
            read=float(self._settings.telegram_poll_timeout_seconds) + 10.0,
        )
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

    async def send_message(
        self,
        html_text: str,
        *,
        chat_id: int | str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> TelegramSendResult:
        """Send an HTML-formatted message to the configured (or specified) Telegram chat."""
        target_chat = chat_id if chat_id is not None else self._settings.telegram_chat_id
        if not self._settings.telegram_bot_token or not target_chat:
            return TelegramSendResult(
                outcome=TelegramSendOutcome.NOT_CONFIGURED,
                error_detail="TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured",
            )
        if self._client is None:
            raise RuntimeError("TelegramClient must be used as an async context manager.")

        token = self._settings.telegram_bot_token
        path = f"/bot{token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": target_chat,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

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

    async def get_updates(
        self, *, offset: int | None = None, timeout: int = 25
    ) -> list[dict[str, Any]]:
        """Long-poll Telegram getUpdates (outbound only). Never logs token."""
        if not self._settings.telegram_bot_token or self._client is None:
            return []
        token = self._settings.telegram_bot_token
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        try:
            resp = await self._client.post(f"/bot{token}/getUpdates", json=params)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError) as exc:
            logger.warning("Telegram getUpdates error: %s", redact_string(str(exc)))
            return []
        if resp.status_code != 200:
            logger.warning("Telegram getUpdates HTTP %s", resp.status_code)
            return []
        try:
            data = resp.json()
        except ValueError:
            return []
        if not isinstance(data, dict) or data.get("ok") is not True:
            return []
        result = data.get("result")
        return [u for u in result if isinstance(u, dict)] if isinstance(result, list) else []

    async def delete_message(self, chat_id: int | str, message_id: int | str) -> bool:
        """Delete a message (e.g. user's MFA code reply). Never logs token."""
        if not self._settings.telegram_bot_token or self._client is None:
            return False
        token = self._settings.telegram_bot_token
        try:
            resp = await self._client.post(
                f"/bot{token}/deleteMessage",
                json={"chat_id": chat_id, "message_id": message_id},
            )
            return resp.status_code == 200
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError):
            return False

