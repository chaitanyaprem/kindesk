"""Household passphrase auth: signed session cookie + strict security headers."""
from __future__ import annotations

import hashlib
import hmac

from fastapi import HTTPException, Request, Response
from itsdangerous import BadData, URLSafeTimedSerializer
from starlette.middleware.base import BaseHTTPMiddleware

COOKIE_NAME = "kindesk_session"
SESSION_SALT = "kindesk-session-v1"

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' blob: data:; "
    "font-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def _serializer(settings) -> URLSafeTimedSerializer:
    base = settings.session_secret or settings.auth_passphrase
    secret = hashlib.sha256(f"{SESSION_SALT}:{base}".encode("utf-8")).hexdigest()
    return URLSafeTimedSerializer(secret, salt=SESSION_SALT)


def issue_session_token(settings) -> str:
    return _serializer(settings).dumps("household-member")


def verify_session_token(settings, token: str) -> bool:
    try:
        _serializer(settings).loads(token, max_age=settings.session_max_age_seconds)
    except (BadData, ValueError, TypeError):
        return False
    return True


def verify_passphrase(settings, passphrase: str) -> bool:
    return hmac.compare_digest(
        (passphrase or "").encode("utf-8"),
        settings.auth_passphrase.encode("utf-8"),
    )


def set_session_cookie(response: Response, settings) -> None:
    response.set_cookie(
        COOKIE_NAME,
        issue_session_token(settings),
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_max_age_seconds,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


def is_authenticated(request: Request, settings=None) -> bool:
    if settings is None:
        settings = request.app.state.settings
    if settings.auth_disabled:
        return True
    token = request.cookies.get(COOKIE_NAME)
    return bool(token) and verify_session_token(settings, token)


def require_auth(request: Request) -> None:
    """FastAPI dependency: 401 unless the household session cookie is valid."""
    if not is_authenticated(request):
        raise HTTPException(status_code=401, detail="authentication required")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach the strict CSP and hardening headers to every response."""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP_HEADER
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response
