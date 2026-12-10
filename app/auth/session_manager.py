"""Auth-state metadata, JWT exp cross-check, and persistent profile health manager."""

import base64
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from app.api.types import FetchOutcome, FetchResult
from app.utils.logger import get_logger

logger = get_logger(__name__)

_SESSION_TTL = timedelta(hours=2)
_EXPIRING_SOON_WINDOW = timedelta(minutes=10)


class AuthState(StrEnum):
    """Authentication state machine (Milestone 2 + existing lifecycle states)."""

    UNAUTHENTICATED = "UNAUTHENTICATED"
    AUTHENTICATED = "AUTHENTICATED"
    EXPIRING_SOON = "EXPIRING_SOON"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    LOGGING_IN = "LOGGING_IN"
    AWAITING_CODE = "AWAITING_CODE"
    LOGIN_FAILED = "LOGIN_FAILED"
    EXPIRED = "EXPIRED"
    INVALID = "INVALID"


def parse_jwt_exp_unverified(token: str | None) -> datetime | None:
    """Decode a JWT payload's `exp` claim (UTC) without verifying or logging the token."""
    if not token or "." not in token:
        return None
    parts = token.strip().split(".")
    if len(parts) < 2:
        return None
    payload_b64 = parts[1]
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    try:
        raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    exp_val = data.get("exp")
    if isinstance(exp_val, int | float):
        return datetime.fromtimestamp(float(exp_val), tz=UTC)
    return None


@dataclass(slots=True)
class SessionMetadata:
    """Non-secret metadata about the persistent Chrome profile and auth state."""

    state: AuthState = AuthState.UNAUTHENTICATED
    profile_path: str | None = None
    cdp_configured: bool = False
    profile_exists: bool = False
    loaded_at: datetime | None = None
    authenticated_at: datetime | None = None
    expires_at: datetime | None = None
    last_verified_at: datetime | None = None
    expired_at: datetime | None = None
    measured_lifetime_seconds: float | None = None
    last_error: str | None = None
    security_alert_flagged: bool = False

    @property
    def seconds_remaining(self) -> int | None:
        if self.expires_at is None:
            return None
        delta = (self.expires_at - datetime.now(UTC)).total_seconds()
        return max(0, int(delta))

    def to_persisted_state(self) -> str:
        """Map runtime state to one of the 6 persisted `auth_state` DB states."""
        if self.state in (
            AuthState.AUTHENTICATED,
            AuthState.EXPIRING_SOON,
            AuthState.AUTH_REQUIRED,
            AuthState.LOGGING_IN,
            AuthState.AWAITING_CODE,
            AuthState.LOGIN_FAILED,
        ):
            return self.state.value
        return AuthState.AUTH_REQUIRED.value

    def to_public_dict(self) -> dict[str, Any]:
        """Return safe, secret-free dictionary for health endpoints and dashboard."""
        return {
            "state": self.state.value,
            "profile_exists": self.profile_exists,
            "cdp_configured": self.cdp_configured,
            "loaded_at": self.loaded_at.isoformat() if self.loaded_at else None,
            "authenticated_at": (
                self.authenticated_at.isoformat() if self.authenticated_at else None
            ),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "seconds_remaining": self.seconds_remaining,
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
        """Polling is paused in EXPIRED/INVALID/AUTH_REQUIRED/LOGIN_* states."""
        if self.metadata.state in (AuthState.AUTHENTICATED, AuthState.EXPIRING_SOON):
            return True
        return self.metadata.state == AuthState.UNAUTHENTICATED and self.has_profile_ready

    def load(self) -> bool:
        """Check persistent Chrome profile health and reset state for live verification."""
        self.metadata.cdp_configured = bool(self._cdp_url)
        self.metadata.profile_exists = self._profile_dir.exists()
        self.metadata.loaded_at = datetime.now(UTC)
        self.metadata.expired_at = None
        self.metadata.expires_at = None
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

    def refresh_expiry_state(self, *, now: datetime | None = None) -> AuthState:
        """Update state to EXPIRING_SOON when within 10 minutes of expires_at."""
        ref = now or datetime.now(UTC)
        if self.metadata.state not in (AuthState.AUTHENTICATED, AuthState.EXPIRING_SOON):
            return self.metadata.state
        if self.metadata.expires_at is None:
            return self.metadata.state

        remaining = self.metadata.expires_at - ref
        if remaining <= timedelta(0):
            self.metadata.state = AuthState.EXPIRED
            self.metadata.expired_at = ref
        elif remaining <= _EXPIRING_SOON_WINDOW:
            self.metadata.state = AuthState.EXPIRING_SOON
        else:
            self.metadata.state = AuthState.AUTHENTICATED
        return self.metadata.state

    def record_fetch_result(self, result: FetchResult) -> AuthState:
        """Update auth state machine based on a real `ProfileBrowserClient` fetch result."""
        now = datetime.now(UTC)
        if result.outcome == FetchOutcome.OK:
            if self.metadata.authenticated_at is None:
                self.metadata.authenticated_at = now
            default_exp = self.metadata.authenticated_at + _SESSION_TTL
            if result.jwt_exp is not None:
                # Cross-check with JWT exp, capping at 2h from login_at
                self.metadata.expires_at = min(default_exp, result.jwt_exp)
            elif self.metadata.expires_at is None:
                self.metadata.expires_at = default_exp

            self.metadata.last_verified_at = now
            self.metadata.expired_at = None
            self.metadata.last_error = None
            self.metadata.security_alert_flagged = False
            self.metadata.state = AuthState.AUTHENTICATED
            return self.refresh_expiry_state(now=now)

        if result.outcome == FetchOutcome.AUTH_REQUIRED:
            was_authenticated = self.metadata.state in (
                AuthState.AUTHENTICATED,
                AuthState.EXPIRING_SOON,
            )
            self.metadata.state = AuthState.EXPIRED if was_authenticated else AuthState.INVALID
            self.metadata.expired_at = now
            self.metadata.expires_at = None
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

        return self.refresh_expiry_state(now=now)

    def reload(self) -> bool:
        """Re-check profile health after manual re-authentication."""
        logger.info("Reloading profile state from %s", self._profile_dir)
        return self.load()
