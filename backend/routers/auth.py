"""Household passphrase login / logout / status endpoints."""
from __future__ import annotations

import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request, Response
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


@router.get("/status")
def auth_status(request: Request) -> dict:
    settings = request.app.state.settings
    return {
        "authenticated": is_authenticated(request, settings),
        "auth_disabled": settings.auth_disabled,
    }


@router.post("/login")
def login(body: LoginRequest, request: Request, response: Response) -> dict:
    settings = request.app.state.settings
    if settings.auth_disabled:
        return {"authenticated": True}
    bucket = _failure_bucket(request)
    if len(bucket) >= _LOGIN_MAX_FAILURES:
        retry_after = max(1, int(_LOGIN_WINDOW_SECONDS - (time.monotonic() - bucket[0])))
        raise HTTPException(
            status_code=429,
            detail="too many failed login attempts; try again later",
            headers={"Retry-After": str(retry_after)},
        )
    if not verify_passphrase(settings, body.passphrase):
        bucket.append(time.monotonic())
        raise HTTPException(status_code=401, detail="invalid passphrase")
    bucket.clear()
    set_session_cookie(response, settings)
    return {"authenticated": True}


@router.post("/logout")
def logout(response: Response) -> dict:
    clear_session_cookie(response)
    return {"authenticated": False}
