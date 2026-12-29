"""Household passphrase auth: signed session cookie + strict security headers."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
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

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})
_CROSS_ORIGIN_DETAIL = "cross-origin mutation blocked"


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


def _is_api_path(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach the strict CSP and hardening headers to every response.

    ``/api/*`` additionally gets ``Cache-Control: no-store`` (invariant 9): the
    browser must never keep decrypted DICOM pixels, lab rows or chat payloads on
    disk. SSE streams keep ``no-cache`` and gain ``no-store``.
    """

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP_HEADER
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if _is_api_path(request.url.path):
            content_type = response.headers.get("content-type", "")
            if content_type.startswith("text/event-stream"):
                response.headers["Cache-Control"] = "no-cache, no-store"
            else:
                response.headers["Cache-Control"] = "no-store"
        return response


class SameOriginMutationMiddleware(BaseHTTPMiddleware):
    """Reject cross-origin state-changing requests to ``/api/*``.

    A page on another origin (including another localhost port, which browsers
    report as ``Sec-Fetch-Site: same-site``) must never be able to drive the
    household API with the victim's cookie. Requests carrying neither ``Origin``
    nor ``Sec-Fetch-Site`` (curl, the CLI, TestClient) are allowed through.
    """

    async def dispatch(self, request, call_next):
        if request.method.upper() in _MUTATING_METHODS and _is_api_path(request.url.path):
            if not _mutation_is_same_origin(request):
                return JSONResponse({"detail": _CROSS_ORIGIN_DETAIL}, status_code=403)
        return await call_next(request)


def _mutation_is_same_origin(request: Request) -> bool:
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        site = fetch_site.strip().lower()
        if site == "same-origin":
            # Set by the browser itself, so it holds even when a proxy rewrote Host.
            return True
        if site not in _ALLOWED_FETCH_SITES:
            return False

    origin = request.headers.get("origin")
    if origin is None:
        return True
    origin = origin.strip()
    if origin.lower() == "null":
        return False
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    host = (request.headers.get("host") or "").strip()
    return parts.netloc.lower() == host.lower()


class HandoffTokenStore:
    """RAM-only, single-use login-handoff tokens for the Logos core.

    Never written to SQLite, disk or logs: the core mints one token over the 0600
    UDS and the browser exchanges it for the normal signed session cookie.
    """

    MAX_LIVE_TOKENS = 64

    def __init__(self, max_live_tokens: int = MAX_LIVE_TOKENS) -> None:
        self._lock = threading.Lock()
        self._expiry: dict[str, float] = {}
        self._max_live_tokens = max_live_tokens

    def _prune(self, now: float) -> None:
        for token in [t for t, exp in self._expiry.items() if exp <= now]:
            del self._expiry[token]

    def mint(self, ttl_seconds: float = 60.0) -> tuple[str, int]:
        """Return a fresh single-use token and its TTL in whole seconds."""
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            while len(self._expiry) >= self._max_live_tokens:
                # dict keeps insertion order — evict the oldest live token.
                del self._expiry[next(iter(self._expiry))]
            self._expiry[token] = now + float(ttl_seconds)
        return token, int(ttl_seconds)

    def consume(self, token: str) -> bool:
        """Atomically redeem ``token``; replays and expired tokens return False."""
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            expiry = self._expiry.pop(token, None)
        return expiry is not None and expiry > now
