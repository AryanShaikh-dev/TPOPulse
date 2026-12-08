"""Auth-state metadata and persistent browser profile health manager (Rule 7).

Does NOT extract or replay cookies, tokens, or headers. Authentication lives
inside the persistent real-Chrome profile managed by `ProfileBrowserClient`.
"""

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from app.api.types import FetchOutcome, FetchResult
from app.utils.logger import get_logger

logger = get_logger(__name__)


class AuthState(StrEnum):
    """Authentication state machine (Section 9)."""

    UNAUTHENTICATED = "UNAUTHENTICATED"
    AUTHENTICATED = "AUTHENTICATED"
    EXPIRED = "EXPIRED"
    INVALID = "INVALID"


@dataclass(slots=True)
class SessionMetadata:
    """Non-secret metadata about the persistent Chrome profile and auth state."""

    state: AuthState = AuthState.UNAUTHENTICATED
    profile_path: str | None = None
    cdp_configured: bool = False
    profile_exists: bool = False
    loaded_at: datetime | None = None
    authenticated_at: datetime | None = None
    last_verified_at: datetime | None = None
    expired_at: datetime | None = None
    measured_lifetime_seconds: float | None = None
    last_error: str | None = None
    security_alert_flagged: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        """Return safe, secret-free dictionary for health endpoints and logs."""
        return {
            "state": self.state.value,
            "profile_exists": self.profile_exists,
            "cdp_configured": self.cdp_configured,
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
            "security_alert_flagged": self.security_alert_flagged,
        }


def restrict_directory_permissions(path: Path) -> None:
    """Apply restrictive directory permissions (0700 on POSIX)."""
    if os.name == "posix" and path.exists():
        os.chmod(path, 0o700)


class SessionManager:
    """Tracks auth-state metadata and profile health without extracting secrets."""

    def __init__(self, profile_dir: Path, cdp_url: str | None = None) -> None:
        self._profile_dir = profile_dir
        self._cdp_url = cdp_url
        self.metadata = SessionMetadata(
            profile_path=str(profile_dir),
            cdp_configured=bool(cdp_url),
            profile_exists=profile_dir.exists(),
        )

    @property
    def has_profile_ready(self) -> bool:
        """Whether a local CDP browser or persistent Chrome profile directory is available."""
        if self._cdp_url:
            return True
        return self._profile_dir.exists()

    @property
    def is_polling_allowed(self) -> bool:
        """Polling is paused in EXPIRED/INVALID states; allowed when authenticated or ready."""
        if self.metadata.state == AuthState.AUTHENTICATED:
            return True
        return self.metadata.state == AuthState.UNAUTHENTICATED and self.has_profile_ready

    def load(self) -> bool:
        """Check persistent Chrome profile health and reset state for live verification."""
        self.metadata.cdp_configured = bool(self._cdp_url)
        self.metadata.profile_exists = self._profile_dir.exists()
        self.metadata.loaded_at = datetime.now(UTC)
        self.metadata.expired_at = None
        self.metadata.last_error = None
        self.metadata.security_alert_flagged = False
        self.metadata.authenticated_at = None
        self.metadata.state = AuthState.UNAUTHENTICATED

        if not self.has_profile_ready:
            self.metadata.last_error = "Browser profile directory does not exist"
            logger.warning("Browser profile directory not found at %s", self._profile_dir)
            return False

        logger.info(
            "Profile health check passed (profile_exists=%s, cdp_configured=%s)",
            self.metadata.profile_exists,
            self.metadata.cdp_configured,
        )
        return True

    def record_fetch_result(self, result: FetchResult) -> AuthState:
        """Update auth state machine based on a real `ProfileBrowserClient` fetch result."""
        now = datetime.now(UTC)
        if result.outcome == FetchOutcome.OK:
            if self.metadata.authenticated_at is None:
                self.metadata.authenticated_at = now
            self.metadata.last_verified_at = now
            self.metadata.expired_at = None
            self.metadata.last_error = None
            self.metadata.security_alert_flagged = False
            self.metadata.state = AuthState.AUTHENTICATED
            return self.metadata.state

        if result.outcome == FetchOutcome.AUTH_REQUIRED:
            was_authenticated = self.metadata.state == AuthState.AUTHENTICATED
            self.metadata.state = AuthState.EXPIRED if was_authenticated else AuthState.INVALID
            self.metadata.expired_at = now
            self.metadata.last_error = result.error_detail or "Authentication required"
            self.metadata.security_alert_flagged = result.security_alert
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
        """Re-check profile health after manual re-authentication."""
        logger.info("Reloading profile state from %s", self._profile_dir)
        return self.load()
