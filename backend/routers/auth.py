"""Household passphrase login / logout / status endpoints."""
from __future__ import annotations

import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from ..auth import (
    clear_session_cookie,
    is_authenticated,
    set_session_cookie,
    verify_passphrase,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

_LOGIN_MAX_FAILURES = 5
_LOGIN_WINDOW_SECONDS = 300.0


def _client_key(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"


def _failure_bucket(request: Request) -> deque[float]:
    buckets: dict[str, deque[float]] = getattr(request.app.state, "login_failures", None)
    if buckets is None:
        buckets = {}
        request.app.state.login_failures = buckets
    key = _client_key(request)
    bucket = buckets.get(key)
    if bucket is None:
        bucket = deque()
        buckets[key] = bucket
    now = time.monotonic()
    cutoff = now - _LOGIN_WINDOW_SECONDS
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    return bucket


class LoginRequest(BaseModel):
    passphrase: str


class HandoffRequest(BaseModel):
    token: str


@router.get("/status")
def auth_status(request: Request) -> dict:
    settings = request.app.state.settings
    return {
        "authenticated": is_authenticated(request, settings),
        "auth_disabled": settings.auth_disabled,
    }


def check_passphrase_with_backoff(
    request: Request,
    passphrase: str | None,
    *,
    wrong_status: int = 401,
    wrong_detail: str = "invalid passphrase",
) -> None:
    """Shared constant-time passphrase check and per-IP failure counter.

    ``auth_disabled`` skips the check. Login uses 401 for a wrong passphrase;
    restore endpoints pass ``wrong_status=403``.
    """
    settings = request.app.state.settings
    if settings.auth_disabled:
        return
    bucket = _failure_bucket(request)
    if len(bucket) >= _LOGIN_MAX_FAILURES:
        retry_after = max(1, int(_LOGIN_WINDOW_SECONDS - (time.monotonic() - bucket[0])))
        raise HTTPException(
            status_code=429,
            detail="too many failed login attempts; try again later",
            headers={"Retry-After": str(retry_after)},
        )
    if not verify_passphrase(settings, passphrase or ""):
        bucket.append(time.monotonic())
        raise HTTPException(status_code=wrong_status, detail=wrong_detail)
    bucket.clear()


@router.post("/login")
def login(body: LoginRequest, request: Request, response: Response) -> dict:
    settings = request.app.state.settings
    if settings.auth_disabled:
        return {"authenticated": True}
    check_passphrase_with_backoff(
        request, body.passphrase, wrong_status=401, wrong_detail="invalid passphrase"
    )
    set_session_cookie(response, settings)
    return {"authenticated": True}


@router.post("/logout")
def logout(response: Response) -> dict:
    clear_session_cookie(response)
    return {"authenticated": False}


@router.get("/handoff")
def handoff(token: str, request: Request) -> RedirectResponse:
    """Redeem a single-use Logos handoff token for the household session cookie.

    The core mints the token over the 0600 UDS control app and hands the browser
    this URL, so the passphrase never crosses the process boundary. RAM-only and
    single-use: a replay or an expired token is a 401 with no cookie.
    """
    store = request.app.state.handoff_store
    if not store.consume(token):
        raise HTTPException(status_code=401, detail="invalid or expired handoff token")
    # Up to v0.4.1 the page at "/" had no Cache-Control, so a browser may still hold
    # that old app. A different URL is always fetched.
    response = RedirectResponse(url="/?from=basecamp", status_code=303)
    set_session_cookie(response, request.app.state.settings)
    return response


@router.post("/handoff")
def handoff_post(body: HandoffRequest, request: Request, response: Response) -> dict:
    """Redeem a handoff token from a JSON body instead of a query string.

    A token in a URL is visible in ``/proc/<pid>/cmdline`` and in browser history;
    POSTing it keeps the token out of every URL. Same single-use semantics as the
    GET route: a replay or an expired token is a 401 with no cookie.
    """
    store = request.app.state.handoff_store
    if not store.consume(body.token):
        raise HTTPException(status_code=401, detail="invalid or expired handoff token")
    set_session_cookie(response, request.app.state.settings)
    return {"authenticated": True}
