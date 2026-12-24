"""Logos control surface — a separate ASGI app served only on the 0600 unix socket.

The core talks to the engine here (status, one-time login handoff, shutdown); the
browser listener never mounts these routes (invariant 4). Every response is
PHI-free and carries no passphrase or secret beyond the single-use handoff token
the caller itself requested.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response

from .backup import create_online_snapshot, delete_snapshot, validate_snapshot_id
from .db import get_connection
from .file_sync import (
    describe_files,
    list_missing_files,
    read_piece,
    receive_piece,
    sweep_incoming,
)
from .sync_fold import (
    DEFAULT_SYNC_PAGE_MAX_BYTES,
    MAX_SYNC_EVENT_IDS_LIMIT,
    apply_sync_events,
    emit_genesis_events,
    ensure_device_id,
    list_sync_event_ids,
    list_sync_events,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .main import EngineRuntime

MIN_CONTROL_TOKEN_LENGTH = 16
# Hard ceiling on one sync page / one apply batch: keeps a single UDS call bounded.
MAX_SYNC_PAGE = 1000
# Accepted ``max_bytes`` budget for one ``/sync/events`` page.
MIN_SYNC_PAGE_MAX_BYTES = 1024
MAX_SYNC_PAGE_MAX_BYTES = 16 * 1024 * 1024
# Hard ceiling on one apply request body (Minor 2 / B2): the batch is parsed
# before anything touches SQLite, so an oversize body is refused, not buffered.
MAX_SYNC_APPLY_BODY_BYTES = 8 * 1024 * 1024
# File transfer surface limits.
MIN_FILE_MISSING_LIMIT = 1
MAX_FILE_MISSING_LIMIT = 500
DEFAULT_FILE_MISSING_LIMIT = 100
MAX_FILE_DESCRIBE_KEYS = 16
MAX_FILE_DESCRIBE_BODY_BYTES = 64 * 1024
MIN_FILE_PIECE_LENGTH = 1
MAX_FILE_PIECE_LENGTH = 1024 * 1024
# Short on purpose: a URL handoff token is visible in /proc/<pid>/cmdline of the
# browser process on a single-user desktop, so it must expire almost immediately.
HANDOFF_TTL_SECONDS = 15.0


def validate_control_token(token: str) -> str:
    """Return the stripped control token, or raise ``ValueError`` when it is unusable.

    Single source of truth for the control-token floor: both the control app and
    ``backend/launcher.py`` go through this, so they can never drift apart.
    """
    candidate = (token or "").strip()
    if len(candidate) < MIN_CONTROL_TOKEN_LENGTH:
        raise ValueError(
            "Refusing to build the KinDesk control app without a KINDESK_CONTROL_TOKEN "
            f"of at least {MIN_CONTROL_TOKEN_LENGTH} characters."
        )
    return candidate


def _handoff_host(settings) -> str:
    """Loopback host for the browser handoff URL.

    Logos mode always hands the browser ``127.0.0.1``: never ``0.0.0.0`` (not
    routable) and never a bare ``::1`` (an unbracketed IPv6 literal breaks the URL).
    """
    if settings.logos_mode:
        return "127.0.0.1"
    host = (settings.effective_host or "").strip()
    if not host or host in ("0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def create_control_app(
    runtime: EngineRuntime,
    control_token: str,
    shutdown_callback: Callable[[], None] | None = None,
) -> FastAPI:
    """Build the UDS-only control app. Fails closed on a missing/short token."""
    token = validate_control_token(control_token)

    app = FastAPI(
        title="KinDesk control",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    async def require_control_token(request: Request) -> None:
        scheme, _, provided = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            provided.encode("utf-8"), token.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="control authentication required")

    control_auth = Depends(require_control_token)
    # Serialises concurrent UDS snapshot create/delete operations against the same
    # engine: two online backups (or a backup and a delete) would otherwise race
    # over the same staging root. The startup sweep is not guarded by this lock.
    snapshot_lock = asyncio.Lock()
    # Serialises every sync read/apply/genesis against the same vault: the fold
    # commits per event and must never interleave with a second apply batch.
    sync_lock = asyncio.Lock()

    def _read_sync_events(
        db_path, after_seq: int, limit: int, max_bytes: int
    ) -> dict:
        conn = get_connection(db_path)
        try:
            return list_sync_events(
                conn, after_seq=after_seq, limit=limit, max_bytes=max_bytes
            )
        finally:
            conn.close()

    def _read_sync_event_ids(db_path, after_seq: int, limit: int) -> dict:
        conn = get_connection(db_path)
        try:
            return list_sync_event_ids(conn, after_seq=after_seq, limit=limit)
        finally:
            conn.close()

    def _apply_sync(db_path, data_dir: Path, events: list) -> dict:
        conn = get_connection(db_path)
        try:
            return apply_sync_events(conn, events, data_dir=data_dir)
        finally:
            conn.close()

    def _emit_genesis(db_path) -> dict:
        conn = get_connection(db_path)
        try:
            emitted = emit_genesis_events(conn)
            return {"device_id": ensure_device_id(conn), "emitted": int(emitted)}
        finally:
            conn.close()

    def _list_missing(db_path, data_dir: Path, after: str | None, limit: int) -> dict:
        conn = get_connection(db_path)
        try:
            if after is None:
                # A report deleted mid-transfer must not leave its part files behind.
                sweep_incoming(conn, data_dir)
            return list_missing_files(conn, data_dir, after, limit)
        finally:
            conn.close()

    def _describe(db_path, data_dir: Path, keys: list) -> dict:
        conn = get_connection(db_path)
        try:
            return {"files": describe_files(conn, data_dir, keys)}
        finally:
            conn.close()

    def _read_piece(db_path, data_dir: Path, key: str, offset: int, length: int):
        conn = get_connection(db_path)
        try:
            return read_piece(conn, data_dir, key, offset, length)
        finally:
            conn.close()

    def _receive_piece(
        db_path,
        data_dir: Path,
        key: str,
        sha256: str,
        total: int,
        offset: int,
        data: bytes,
    ) -> dict:
        conn = get_connection(db_path)
        try:
            return receive_piece(conn, data_dir, key, sha256, total, offset, data)
        finally:
            conn.close()

    @app.get("/sync/events", dependencies=[control_auth])
    @app.get("/control/sync/events", dependencies=[control_auth])
    async def sync_events(
        after_seq: int = 0,
        limit: int = 500,
        max_bytes: int = DEFAULT_SYNC_PAGE_MAX_BYTES,
    ) -> dict:
        """Pull one page of the local event log. ``payload`` is verbatim JSON text."""
        if after_seq < 0 or not (1 <= limit <= MAX_SYNC_PAGE):
            raise HTTPException(status_code=400, detail="invalid sync query parameters")
        if not (MIN_SYNC_PAGE_MAX_BYTES <= max_bytes <= MAX_SYNC_PAGE_MAX_BYTES):
            raise HTTPException(status_code=400, detail="invalid sync query parameters")
        try:
            return await asyncio.to_thread(
                _read_sync_events,
                runtime.settings.db_path,
                after_seq,
                limit,
                max_bytes,
            )
        except (RuntimeError, OSError, sqlite3.Error):
            raise HTTPException(status_code=500, detail="sync read failed") from None

    @app.get("/sync/event-ids", dependencies=[control_auth])
    @app.get("/control/sync/event-ids", dependencies=[control_auth])
    async def sync_event_ids(after_seq: int = 0, limit: int = 5000) -> dict:
        """Pull one page of event ids only (no payloads), ordered by ``seq ASC``."""
        if after_seq < 0 or not (1 <= limit <= MAX_SYNC_EVENT_IDS_LIMIT):
            raise HTTPException(status_code=400, detail="invalid sync query parameters")
        try:
            return await asyncio.to_thread(
                _read_sync_event_ids, runtime.settings.db_path, after_seq, limit
            )
        except (RuntimeError, OSError, sqlite3.Error):
            # Never echo the underlying message: it can name vault paths.
            raise HTTPException(status_code=500, detail="sync read failed") from None

    @app.post("/sync/apply", dependencies=[control_auth])
    @app.post("/control/sync/apply", dependencies=[control_auth])
    async def sync_apply(request: Request) -> dict:
        """Fold a batch of remote events into the vault (idempotent by event_id)."""
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > MAX_SYNC_APPLY_BODY_BYTES:
                    raise HTTPException(status_code=413, detail="sync body too large")
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid sync body") from None
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_SYNC_APPLY_BODY_BYTES:
                raise HTTPException(status_code=413, detail="sync body too large")
            chunks.append(chunk)
        try:
            body = json.loads(b"".join(chunks) or b"null")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid sync body") from None
        events = body.get("events") if isinstance(body, dict) else None
        if not isinstance(events, list) or len(events) > MAX_SYNC_PAGE:
            raise HTTPException(status_code=400, detail="invalid sync body")
        settings = runtime.settings
        async with sync_lock:
            try:
                result = await asyncio.to_thread(
                    _apply_sync,
                    settings.db_path,
                    Path(settings.data_dir),
                    events,
                )
            except (RuntimeError, OSError, sqlite3.Error):
                # Never echo the underlying message: it can name vault paths.
                raise HTTPException(status_code=500, detail="sync apply failed") from None
        return {
            "applied": int(result.get("applied", 0)),
            "skipped": int(result.get("skipped", 0)),
            "deferred": int(result.get("deferred", 0)),
            "rejected": int(result.get("rejected", 0)),
            # Per-event outcomes for the ids this request submitted. The counters
            # above stay for backward compatibility, but a peer must key off this
            # map: an unrelated deferred orphan in the engine's queue must never
            # decide what happened to the caller's own event.
            "outcomes": {
                str(key): str(value)
                for key, value in (result.get("outcomes") or {}).items()
            },
        }

    @app.post("/sync/genesis", dependencies=[control_auth])
    @app.post("/control/sync/genesis", dependencies=[control_auth])
    async def sync_genesis() -> dict:
        """Emit one idempotent genesis event per pre-existing non-demo row."""
        async with sync_lock:
            try:
                return await asyncio.to_thread(_emit_genesis, runtime.settings.db_path)
            except (RuntimeError, OSError, sqlite3.Error):
                raise HTTPException(status_code=500, detail="sync genesis failed") from None

    @app.get("/sync/files/missing", dependencies=[control_auth])
    @app.get("/control/sync/files/missing", dependencies=[control_auth])
    async def sync_files_missing(
        after: str = "",
        limit: int = DEFAULT_FILE_MISSING_LIMIT,
    ) -> dict:
        """List missing files, paged by the last returned key."""
        if not (MIN_FILE_MISSING_LIMIT <= limit <= MAX_FILE_MISSING_LIMIT):
            raise HTTPException(status_code=400, detail="invalid file sync query parameters")
        settings = runtime.settings
        async with sync_lock:
            try:
                return await asyncio.to_thread(
                    _list_missing,
                    settings.db_path,
                    Path(settings.data_dir),
                    after or None,
                    limit,
                )
            except (RuntimeError, OSError, sqlite3.Error):
                raise HTTPException(status_code=500, detail="file sync read failed") from None

    @app.post("/sync/files/describe", dependencies=[control_auth])
    @app.post("/control/sync/files/describe", dependencies=[control_auth])
    async def sync_files_describe(request: Request) -> dict:
        """Return size + SHA-256 for held keys; unknown keys are omitted."""
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > MAX_FILE_DESCRIBE_BODY_BYTES:
                    raise HTTPException(status_code=413, detail="file sync body too large")
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid file sync body") from None
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_FILE_DESCRIBE_BODY_BYTES:
                raise HTTPException(status_code=413, detail="file sync body too large")
            chunks.append(chunk)
        try:
            body = json.loads(b"".join(chunks) or b"null")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid file sync body") from None
        keys = body.get("keys") if isinstance(body, dict) else None
        if (
            not isinstance(keys, list)
            or not (1 <= len(keys) <= MAX_FILE_DESCRIBE_KEYS)
        ):
            raise HTTPException(status_code=400, detail="invalid file sync body")
        settings = runtime.settings
        try:
            return await asyncio.to_thread(
                _describe,
                settings.db_path,
                Path(settings.data_dir),
                keys,
            )
        except (RuntimeError, OSError, sqlite3.Error):
            raise HTTPException(status_code=500, detail="file sync read failed") from None

    @app.get("/sync/files/piece", dependencies=[control_auth])
    @app.get("/control/sync/files/piece", dependencies=[control_auth])
    async def sync_files_piece_get(
        key: str = "",
        offset: int = 0,
        length: int = 1,
    ) -> Response:
        """Serve one piece of a locally held file."""
        if not (MIN_FILE_PIECE_LENGTH <= length <= MAX_FILE_PIECE_LENGTH):
            raise HTTPException(status_code=400, detail="invalid file sync query parameters")
        if offset < 0:
            raise HTTPException(status_code=400, detail="invalid file sync query parameters")
        settings = runtime.settings
        try:
            data = await asyncio.to_thread(
                _read_piece,
                settings.db_path,
                Path(settings.data_dir),
                key,
                offset,
                length,
            )
        except (RuntimeError, OSError, sqlite3.Error, ValueError):
            raise HTTPException(status_code=500, detail="file sync read failed") from None
        if data is None:
            raise HTTPException(status_code=404, detail="file not held")
        if data == b"":
            raise HTTPException(status_code=416, detail="offset out of range")
        return Response(content=data, media_type="application/octet-stream")

    @app.post("/sync/files/piece", dependencies=[control_auth])
    @app.post("/control/sync/files/piece", dependencies=[control_auth])
    async def sync_files_piece_post(
        request: Request,
        key: str = "",
        sha256: str = "",
        total: int = 0,
        offset: int = 0,
    ) -> dict:
        """Receive one piece of a file under the sync lock."""
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > MAX_FILE_PIECE_LENGTH:
                    raise HTTPException(status_code=413, detail="file sync piece too large")
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid file sync piece") from None
        chunks: list[bytes] = []
        body_total = 0
        async for chunk in request.stream():
            body_total += len(chunk)
            if body_total > MAX_FILE_PIECE_LENGTH:
                raise HTTPException(status_code=413, detail="file sync piece too large")
            chunks.append(chunk)
        body = b"".join(chunks)
        settings = runtime.settings
        async with sync_lock:
            try:
                return await asyncio.to_thread(
                    _receive_piece,
                    settings.db_path,
                    Path(settings.data_dir),
                    key,
                    sha256,
                    total,
                    offset,
                    body,
                )
            except (RuntimeError, OSError, sqlite3.Error):
                raise HTTPException(status_code=500, detail="file sync receive failed") from None

    @app.get("/control/health", dependencies=[control_auth])
    async def control_health() -> dict:
        settings = runtime.settings
        return {
            "status": "ok",
            "logos_mode": bool(settings.logos_mode),
            "host": settings.effective_host,
            "port": int(settings.port),
            "uptime_seconds": max(0.0, time.monotonic() - runtime.started_at),
            "worker_running": bool(runtime.ingestion_worker.running),
            "user_idle_ms": (
                None
                if runtime.last_user_activity is None
                else int(max(0.0, time.monotonic() - runtime.last_user_activity) * 1000)
            ),
        }

    @app.post("/control/login-handoff", dependencies=[control_auth])
    async def control_login_handoff() -> dict:
        """Mint a single-use token the browser exchanges for the session cookie."""
        handoff_token, ttl = runtime.handoff_store.mint(HANDOFF_TTL_SECONDS)
        settings = runtime.settings
        return {
            "token": handoff_token,
            "url": (
                f"http://{_handoff_host(settings)}:{settings.port}"
                f"/api/auth/handoff?token={handoff_token}"
            ),
            "expires_in_seconds": ttl,
        }

    @app.post("/control/shutdown", dependencies=[control_auth])
    async def control_shutdown() -> dict:
        if shutdown_callback is not None:
            shutdown_callback()
        return {"status": "shutting_down"}

    @app.post("/control/snapshot", dependencies=[control_auth])
    async def control_snapshot() -> dict:
        """Stage an online snapshot of the live vault (DB + file manifest)."""
        settings = runtime.settings
        async with snapshot_lock:
            try:
                return await asyncio.to_thread(
                    create_online_snapshot, Path(settings.data_dir), settings.db_path
                )
            except (RuntimeError, OSError, sqlite3.Error):
                # Never echo the underlying message: it can name vault paths.
                raise HTTPException(status_code=500, detail="snapshot failed") from None

    @app.delete("/control/snapshot/{snapshot_id:path}", dependencies=[control_auth])
    async def control_snapshot_delete(snapshot_id: str) -> dict:
        try:
            validate_snapshot_id(snapshot_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid snapshot id") from None
        settings = runtime.settings
        async with snapshot_lock:
            try:
                deleted = await asyncio.to_thread(
                    delete_snapshot, Path(settings.data_dir), snapshot_id
                )
            except (RuntimeError, OSError):
                # Never echo the underlying message: it can name vault paths.
                raise HTTPException(
                    status_code=500, detail="snapshot delete failed"
                ) from None
        if not deleted:
            raise HTTPException(status_code=404, detail="snapshot not found")
        return {"deleted": True, "snapshot_id": snapshot_id}

    return app
