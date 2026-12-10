"""Shared fetch outcome types for TPO monitoring."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from app.api.schemas import CompanyRecord


class FetchOutcome(StrEnum):
    """Explicit classification of a TPO fetch attempt."""

    OK = "OK"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    SERVER_ERROR = "SERVER_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"
    INVALID_RESPONSE = "INVALID_RESPONSE"


@dataclass(slots=True)
class FetchResult:
    """Result returned by `ProfileBrowserClient.fetch_companies`."""

    outcome: FetchOutcome
    http_status: int | None = None
    companies: list[CompanyRecord] = field(default_factory=list)
    raw_records: list[dict[str, Any]] = field(default_factory=list)
    error_detail: str | None = None
    retry_after_seconds: float | None = None
    security_alert: bool = False
    jwt_exp: datetime | None = None

