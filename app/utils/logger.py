"""Structured JSON logging with secret redaction."""

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

correlation_id_ctx: ContextVar[str | None] = ContextVar("correlation_id", default=None)

_SENSITIVE_KEY_PATTERNS = (
    "authorization",
    "cookie",
    "set-cookie",
    "token",
    "secret",
    "password",
    "otp",
    "session",
    "api_key",
    "apikey",
)

_TELEGRAM_BOT_URL_RE = re.compile(r"(https://api\.telegram\.org/bot)([^/\s]+)", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9\-._~+/]+=*)", re.IGNORECASE)


def redact_string(value: str) -> str:
    """Redact sensitive tokens from freeform strings (e.g., Telegram bot URLs, Bearer tokens)."""
    redacted = _TELEGRAM_BOT_URL_RE.sub(r"\1[REDACTED]", value)
    redacted = _BEARER_RE.sub(r"\1[REDACTED]", redacted)
    return redacted


def redact_mapping(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a mapping with sensitive keys redacted."""
    sanitized: dict[str, Any] = {}
    for key, val in data.items():
        lowered = key.lower()
        if any(pat in lowered for pat in _SENSITIVE_KEY_PATTERNS):
            sanitized[key] = "[REDACTED]"
        elif isinstance(val, dict):
            sanitized[key] = redact_mapping(val)
        elif isinstance(val, str):
            sanitized[key] = redact_string(val)
        else:
            sanitized[key] = val
    return sanitized


class SecretRedactionFilter(logging.Filter):
    """Logging filter that redacts secrets from messages and extra fields."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_string(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_string(arg) if isinstance(arg, str) else arg for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = redact_mapping(record.args)
        return True


class JsonFormatter(logging.Formatter):
    """JSON log formatter with correlation ID and redacted structured extras."""

    _RESERVED_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys())

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_string(record.getMessage()),
        }
        corr_id = correlation_id_ctx.get()
        if corr_id:
            payload["correlation_id"] = corr_id

        extras = {
            k: v for k, v in record.__dict__.items() if k not in self._RESERVED_ATTRS
        }
        if extras:
            payload["extra"] = redact_mapping(extras)

        if record.exc_info:
            payload["exception"] = redact_string(self.formatException(record.exc_info))

        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO", json_format: bool = True) -> None:
    """Configure root logger with redaction filter and optional JSON formatting."""
    root = logging.getLogger()
    root.setLevel(level.upper())
    root.handlers.clear()

    handler = logging.StreamHandler()
    handler.addFilter(SecretRedactionFilter())
    if json_format:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
    root.addHandler(handler)


def get_logger(name: str) -> logging.Logger:
    """Get a module logger."""
    return logging.getLogger(name)

