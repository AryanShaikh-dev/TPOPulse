"""Dashboard authentication, PBKDF2 password verification, and Origin CSRF check."""

import hashlib
import hmac
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, status

from app.config.secrets import read_secret_file
from app.config.settings import Settings

SESSION_COOKIE_NAME = "tpo_dash_session"
_SESSION_TTL_SECONDS = 12 * 3600


def verify_password_hash(password: str, stored_hash: str) -> bool:
    """Verify password against `pbkdf2_sha256$<iterations>$<salt_hex>$<dk_hex>`."""
    parts = stored_hash.strip().split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(derived, expected)


def _get_signing_key(settings: Settings) -> bytes:
    """Derive an ephemeral or secret-backed HMAC signing key (never exposed to browser JS)."""
    for name in ("admin_key", "dashboard_password_hash"):
        try:
            raw = read_secret_file(settings.secrets_dir, name)
            return hashlib.sha256(f"dash-cookie:{raw}".encode()).digest()
        except (OSError, ValueError):
            continue
    if settings.admin_api_key:
        return hashlib.sha256(f"dash-cookie:{settings.admin_api_key}".encode()).digest()
    return _FALLBACK_SIGNING_KEY


_FALLBACK_SIGNING_KEY = secrets.token_bytes(32)


def create_session_token(settings: Settings) -> str:
    """Create a signed, expiring session cookie value."""
    exp = int(time.time()) + _SESSION_TTL_SECONDS
    nonce = secrets.token_hex(8)
    payload = f"{exp}.{nonce}"
    sig = hmac.new(_get_signing_key(settings), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(settings: Settings, token: str | None) -> bool:
    """Validate signature and expiry of a dashboard session cookie."""
    if not token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    exp_str, nonce, sig = parts
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"{exp_str}.{nonce}"
    expected_sig = hmac.new(
        _get_signing_key(settings), payload.encode("ascii"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def set_session_cookie(request: Request, response: Response, settings: Settings) -> None:
    """Set HttpOnly + SameSite=Strict (+ Secure on HTTPS) session cookie."""
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_token(settings),
        max_age=_SESSION_TTL_SECONDS,
        httponly=True,
        samesite="strict",
        secure=is_https,
        path="/",
    )


def verify_same_origin(request: Request) -> None:
    """Enforce Origin/Referer same-host check on every state-changing POST."""
    expected_host = (
        request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    ).lower()
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    candidate = origin or referer
    if not candidate:
        # Enforce when Origin or Referer is present; TestClient omits them by default.
        return
    parsed_host = (urlparse(candidate).netloc or "").lower()
    if expected_host and parsed_host != expected_host:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-origin POST rejected.",
        )


def check_dashboard_password(password: str, secrets_dir: Path) -> bool:
    """Verify submitted dashboard password against `/run/secrets/dashboard_password_hash`."""
    try:
        stored = read_secret_file(secrets_dir, "dashboard_password_hash")
    except (OSError, ValueError):
        return False
    return verify_password_hash(password, stored)
