"""Session state management, auth state machine, and lifetime tracking."""

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from app.api.tpo_client import FetchOutcome, FetchResult, TPOClient
from app.utils.logger import get_logger

logger = get_logger(__name__)

_VIERP_DOMAINS = ("vierp.in", "tpo.vierp.in", "tpoapi.vierp.in")
_CAPTURED_HEADER_ALLOWLIST = frozenset(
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


class AuthState(StrEnum):
    """Authentication state machine (Section 9)."""

    UNAUTHENTICATED = "UNAUTHENTICATED"
    AUTHENTICATED = "AUTHENTICATED"
    EXPIRED = "EXPIRED"
    INVALID = "INVALID"


@dataclass(slots=True)
class SessionMetadata:
    """Non-secret metadata about the current authentication session."""

    state: AuthState = AuthState.UNAUTHENTICATED
    source_path: str | None = None
    loaded_at: datetime | None = None
    authenticated_at: datetime | None = None
    last_verified_at: datetime | None = None
    expired_at: datetime | None = None
    measured_lifetime_seconds: float | None = None
    last_error: str | None = None
    cookie_names: list[str] = field(default_factory=list)
    local_storage_keys: list[str] = field(default_factory=list)

    def to_public_dict(self) -> dict[str, Any]:
        """Return safe, secret-free dictionary for health endpoints and logs."""
        return {
            "state": self.state.value,
            "loaded_at": self.loaded_at.isoformat() if self.loaded_at else None,
            "authenticated_at": (
                self.authenticated_at.isoformat() if self.authenticated_at else None
            ),
            "last_verified_at": (
                self.last_verified_at.isoformat() if self.last_verified_at else None
            ),
            "expired_at": self.expired_at.isoformat() if self.expired_at else None,
            "measured_lifetime_seconds": self.measured_lifetime_seconds,
            "last_error": self.last_error,
            "cookie_count": len(self.cookie_names),
            "cookie_names": self.cookie_names,
            "local_storage_keys": self.local_storage_keys,
        }


def restrict_file_permissions(path: Path) -> None:
    """Apply restrictive file permissions (0600 on POSIX)."""
    if os.name == "posix":
        os.chmod(path, 0o600)


class SessionManager:
    """Manages loading, validating, and tracking TPO portal session state.

    Never logs or exposes raw cookies, tokens, or header values.
    """

    def __init__(self, session_state_path: Path) -> None:
        self._path = session_state_path
        self._headers: dict[str, str] = {}
        self._cookies: dict[str, str] = {}
        self._local_storage: dict[str, str] = {}
        self.metadata = SessionMetadata(source_path=str(session_state_path))

    @property
    def is_polling_allowed(self) -> bool:
        """Polling is paused in EXPIRED/INVALID states; allowed in AUTHENTICATED/UNAUTHENTICATED.

        UNAUTHENTICATED is only allowed when a session file has been loaded and awaits
        initial verification by a real API call.
        """
        if self.metadata.state == AuthState.AUTHENTICATED:
            return True
        return self.metadata.state == AuthState.UNAUTHENTICATED and self.has_credentials

    @property
    def has_credentials(self) -> bool:
        """Whether any cookies or headers are currently loaded in memory."""
        return bool(self._cookies or self._headers)

    def load(self) -> bool:
        """Load session state from disk. Returns True if valid structure was loaded."""
        self._headers.clear()
        self._cookies.clear()
        self._local_storage.clear()

        if not self._path.exists():
            self.metadata.state = AuthState.UNAUTHENTICATED
            self.metadata.last_error = "Session state file does not exist"
            logger.warning("Session state file not found at %s", self._path)
            return False

        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.metadata.state = AuthState.INVALID
            self.metadata.last_error = f"Failed to parse session state: {exc}"
            logger.error("Invalid session state file at %s: %s", self._path, exc)
            return False

        if not isinstance(raw, dict):
            self.metadata.state = AuthState.INVALID
            self.metadata.last_error = "Session state JSON must be an object"
            return False

        self._extract_from_payload(raw)

        now = datetime.now(UTC)
        self.metadata.loaded_at = now
        self.metadata.expired_at = None
        self.metadata.last_error = None
        self.metadata.cookie_names = sorted(self._cookies.keys())
        self.metadata.local_storage_keys = sorted(self._local_storage.keys())
        # Must be validated by a real API call before transitioning to AUTHENTICATED
        self.metadata.state = AuthState.UNAUTHENTICATED
        self.metadata.authenticated_at = None

        if not self.has_credentials:
            self.metadata.state = AuthState.INVALID
            self.metadata.last_error = "No cookies or session headers found in session file"
            logger.warning("Session file %s contained no usable credentials", self._path)
            return False

        logger.info(
            "Loaded session state (cookies=%d, headers=%d, local_storage_keys=%d)",
            len(self._cookies),
            len(self._headers),
            len(self._local_storage),
        )
        return True

    def _extract_from_payload(self, raw: dict[str, Any]) -> None:
        """Extract cookies, localStorage, and optional captured headers without logging values."""
        # Format 1: Playwright storage_state.json
        cookies_raw = raw.get("cookies")
        if isinstance(cookies_raw, list):
            for item in cookies_raw:
                if not isinstance(item, dict):
                    continue
                domain = str(item.get("domain", "")).lstrip(".").lower()
                name = item.get("name")
                value = item.get("value")
                if name and value is not None and any(domain.endswith(d) for d in _VIERP_DOMAINS):
                    self._cookies[str(name)] = str(value)
        elif isinstance(cookies_raw, dict):
            # Format 2: Simple {"cookies": {"name": "val"}}
            for k, v in cookies_raw.items():
                if v is not None:
                    self._cookies[str(k)] = str(v)

        origins = raw.get("origins")
        if isinstance(origins, list):
            for origin_entry in origins:
                if not isinstance(origin_entry, dict):
                    continue
                origin_url = str(origin_entry.get("origin", "")).lower()
                if "vierp.in" not in origin_url:
                    continue
                ls_items = origin_entry.get("localStorage")
                if isinstance(ls_items, list):
                    for ls in ls_items:
                        if isinstance(ls, dict) and ls.get("name") and ls.get("value") is not None:
                            self._local_storage[str(ls["name"])] = str(ls["value"])

        # Populate confirmed eps-* headers from localStorage if not explicitly overridden
        if "EPS-tenant" in self._local_storage and "eps-tenant" not in self._headers:
            self._headers["eps-tenant"] = self._local_storage["EPS-tenant"]
        if "EPS-uid" in self._local_storage and "eps-uid" not in self._headers:
            self._headers["eps-uid"] = self._local_storage["EPS-uid"]

        # Optional captured request headers from login.py
        for key in ("captured_headers", "headers"):
            hdrs = raw.get(key)
            if isinstance(hdrs, dict):
                for k, v in hdrs.items():
                    lowered = str(k).lower()
                    if lowered in _CAPTURED_HEADER_ALLOWLIST and v is not None:
                        self._headers[lowered] = str(v)

    def apply_to_client(self, client: TPOClient) -> None:
        """Apply current session headers and cookies to a TPOClient instance."""
        client.update_session(
            session_headers=self._headers,
            session_cookies=self._cookies,
        )

    def record_fetch_result(self, result: FetchResult) -> AuthState:
        """Update auth state machine based on a real TPOClient fetch result."""
        now = datetime.now(UTC)
        if result.outcome == FetchOutcome.OK:
            if self.metadata.authenticated_at is None:
                self.metadata.authenticated_at = now
            self.metadata.last_verified_at = now
            self.metadata.expired_at = None
            self.metadata.last_error = None
            self.metadata.state = AuthState.AUTHENTICATED
            return self.metadata.state

        if result.outcome == FetchOutcome.AUTH_REQUIRED:
            was_authenticated = self.metadata.state == AuthState.AUTHENTICATED
            self.metadata.state = AuthState.EXPIRED if was_authenticated else AuthState.INVALID
            self.metadata.expired_at = now
            self.metadata.last_error = result.error_detail or "Authentication required"
            if self.metadata.authenticated_at is not None:
                self.metadata.measured_lifetime_seconds = (
                    now - self.metadata.authenticated_at
                ).total_seconds()
                logger.warning(
                    "Session expired after %.1f seconds (%s)",
                    self.metadata.measured_lifetime_seconds,
                    self.metadata.last_error,
                )
            else:
                logger.warning("Session invalid: %s", self.metadata.last_error)
            return self.metadata.state

        return self.metadata.state

    def reload(self) -> bool:
        """Reload session state from disk after manual re-authentication."""
        logger.info("Reloading session state from %s", self._path)
        return self.load()
