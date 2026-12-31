"""KinDesk FastAPI application factory (Linux Edition)."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .ai_server import load_ai_server
from .auth import HandoffTokenStore, SameOriginMutationMiddleware, SecurityHeadersMiddleware
from .backup import sweep_stale_snapshots
from . import restart
from .backup_engine import release_engine_lock
from .backup_scheduler import BackupScheduler
from .backup_swap import RestoreStartupRefused, open_vault_for_server
from .config import DEFAULT_AUTH_PASSPHRASE, MIN_PASSPHRASE_LENGTH, Settings
from .db import get_connection, init_db
from .file_sync import sweep_incoming
from .guidelines import seed_guidelines_fts
from .ingestion import IngestionWorker
from .llm_router import LLMRouter
from .routers import chat as chat_routes
from .routers import auth as auth_routes
from .routers import backups as backups_routes
from .routers import clinical as clinical_routes
from .routers import dicom as dicom_routes
from .routers import documents as documents_routes
from .routers import labs as labs_routes
from .routers import members as members_routes
from .routers import scenarios as scenarios_routes
from .routers import system as system_routes
from .routers import timeline as timeline_routes
from .sync_fold import record_existing_rows
from .vault import init_vault


_DEFAULT_FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
_LOGGER = logging.getLogger("kindesk.startup")
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_CONTROL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def _validate_auth_settings(settings: Settings) -> None:
    """Fail closed if auth is enabled with the placeholder or an empty/short passphrase."""
    if settings.logos_mode:
        # Logos mode is the hardened path: it must never be the *weaker* one.
        if settings.auth_disabled:
            raise RuntimeError(
                "Refusing to start in Logos mode with authentication disabled "
                "(KINDESK_AUTH_DISABLED=true). The Logos core opens the browser through "
                "a one-time login handoff, which requires the household passphrase."
            )
        if "*" in settings.effective_allowed_hosts:
            raise RuntimeError(
                "Refusing to start in Logos mode with wildcard allowed_hosts "
                "(KINDESK_ALLOWED_HOSTS='*') — the Host header must stay validated."
            )
        if settings.cookie_secure:
            raise RuntimeError(
                "Refusing to start in Logos mode with cookie_secure=True on plain "
                "http://127.0.0.1 — the browser would never send the session cookie."
            )
    if settings.auth_disabled:
        if settings.host not in _LOOPBACK_HOSTS:
            _LOGGER.warning(
                "KINDESK_AUTH_DISABLED=true with non-loopback host %s — do not expose publicly.",
                settings.host,
            )
        return
    phrase = (settings.auth_passphrase or "").strip()
    if not phrase or phrase == DEFAULT_AUTH_PASSPHRASE or len(phrase) < MIN_PASSPHRASE_LENGTH:
        raise RuntimeError(
            "Refusing to start KinDesk with the default or weak KINDESK_AUTH_PASSPHRASE. "
            f"Set a unique passphrase (at least {MIN_PASSPHRASE_LENGTH} characters) in .env, "
            "or set KINDESK_AUTH_DISABLED=true for local-only development."
        )


@dataclass
class EngineRuntime:
    """Process-wide engine singletons shared by every listener.

    ``backend/launcher.py`` builds one of these and runs :func:`engine_lifespan`
    around both uvicorn servers; standalone ``uvicorn backend.main:app`` builds its
    own inside the FastAPI lifespan. Either way the startup sequence runs once.
    """

    settings: Settings
    llm_router: LLMRouter
    ingestion_worker: IngestionWorker
    handoff_store: HandoffTokenStore
    started_at: float
    # When someone last clicked or typed in the browser app (monotonic clock).
    last_user_activity: float | None = None


def build_runtime(settings: Settings) -> EngineRuntime:
    llm_router = LLMRouter(settings)
    return EngineRuntime(
        settings=settings,
        llm_router=llm_router,
        ingestion_worker=IngestionWorker(settings, llm_router),
        handoff_store=HandoffTokenStore(),
        started_at=time.monotonic(),
    )


@asynccontextmanager
async def engine_lifespan(settings: Settings, state_target: EngineRuntime) -> AsyncIterator[None]:
    """The single engine startup/shutdown sequence (vault, schema, seed, worker)."""
    _validate_auth_settings(settings)
    # Vault + schema are materialized at startup only, never at import time,
    # so tests can construct isolated apps cleanly.
    init_vault(Path(settings.data_dir))
    # Crash recovery: drop staging directories a killed snapshot run left behind.
    sweep_stale_snapshots(Path(settings.data_dir))
    init_db(settings.db_path)
    # Curated offline guideline library (idempotent FTS5 seed).
    conn = get_connection(settings.db_path)
    try:
        # Crash recovery for file transfers: drop parts whose row is no longer
        # missing. A failure here must never stop startup.
        try:
            sweep_incoming(conn, Path(settings.data_dir))
        except Exception:  # noqa: BLE001 — recovery hygiene is best-effort
            _LOGGER.warning("startup file-incoming sweep failed", exc_info=True)
        seed_guidelines_fts(conn)
        if settings.logos_mode:
            record_existing_rows(conn)
        # This device's own AI server choice, if one was saved in Settings.
        state_target.llm_router.apply_ai_server(load_ai_server(conn))
    finally:
        conn.close()
    state_target.started_at = time.monotonic()
    # Crash recovery: stale 'running' jobs resume as 'queued' automatically.
    await state_target.ingestion_worker.start()
    try:
        yield
    finally:
        await state_target.ingestion_worker.stop()


def create_app(
    settings: Settings | None = None,
    frontend_dist: str | Path | None = None,
    runtime: EngineRuntime | None = None,
) -> FastAPI:
    """Build the browser-facing app.

    Pass ``runtime`` (from ``backend/launcher.py``) to share an already-started
    engine: the app then binds the runtime's singletons and runs **no** lifespan of
    its own, so the startup sequence never runs twice.
    """
    owns_runtime = runtime is None
    if runtime is not None:
        settings = runtime.settings
    elif settings is None:
        settings = Settings()

    backups_available = owns_runtime and not settings.logos_mode
    scheduler: BackupScheduler | None = BackupScheduler(settings) if backups_available else None

    if owns_runtime:
        runtime = build_runtime(settings)

        @asynccontextmanager
        async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
            lock_fd: int | None = None
            try:
                _validate_auth_settings(settings)
                if backups_available:
                    try:
                        lock_fd = await asyncio.to_thread(
                            open_vault_for_server, settings
                        )
                    except RestoreStartupRefused as exc:
                        raise RuntimeError(str(exc)) from exc
                try:
                    async with engine_lifespan(settings, runtime):
                        if scheduler is not None:
                            await scheduler.cleanup_startup()
                            scheduler.start()
                        try:
                            yield
                        finally:
                            if scheduler is not None:
                                await scheduler.stop()
                finally:
                    if lock_fd is not None:
                        release_engine_lock(lock_fd)
                        lock_fd = None
            finally:
                if restart.is_restart_requested():
                    restart.perform_restart()
    else:
        lifespan = None

    app = FastAPI(
        title="KinDesk",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_api_docs else None,
        redoc_url="/redoc" if settings.enable_api_docs else None,
        openapi_url="/openapi.json" if settings.enable_api_docs else None,
    )
    app.state.runtime = runtime
    app.state.settings = settings
    app.state.llm_router = runtime.llm_router
    app.state.ingestion_worker = runtime.ingestion_worker
    app.state.handoff_store = runtime.handoff_store
    app.state.started_at = runtime.started_at
    app.state.backups_available = backups_available
    app.state.backup_scheduler = scheduler

    # Middleware is added innermost-first: Starlette wraps the last one added on the
    # outside, so TrustedHost rejects a forged Host with 400 before routing, and
    # SecurityHeaders still stamps every response the mutation guard produces.
    app.add_middleware(SameOriginMutationMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    allowed_hosts = settings.effective_allowed_hosts
    if allowed_hosts and "*" not in allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    else:
        _LOGGER.warning(
            "TrustedHostMiddleware is inactive (allowed_hosts=%r) — the Host header is "
            "not validated, so DNS rebinding can reach this API. Set KINDESK_ALLOWED_HOSTS "
            "to the names you open KinDesk with to turn it on.",
            allowed_hosts,
        )

    app.include_router(auth_routes.router)
    app.include_router(members_routes.router)
    app.include_router(documents_routes.router)
    app.include_router(dicom_routes.router)
    app.include_router(scenarios_routes.router)
    app.include_router(labs_routes.router)
    app.include_router(clinical_routes.router)
    app.include_router(chat_routes.router)
    app.include_router(system_routes.router)
    app.include_router(timeline_routes.router)
    if backups_available:
        app.include_router(backups_routes.router)

    # The Logos control surface lives only on the 0600 UDS app (invariant 4). Register
    # an explicit 404 for /control* on the browser listener so the SPA fallback can
    # never answer it — and never with a 405 for non-GET methods.
    @app.api_route("/control", methods=_CONTROL_METHODS, include_in_schema=False)
    @app.api_route("/control/{rest_of_path:path}", methods=_CONTROL_METHODS, include_in_schema=False)
    async def control_never_mounted() -> None:
        raise HTTPException(status_code=404, detail="not found")

    # Same for the sync surface: /sync* exists only on the UDS app behind the
    # control token, so the browser listener must 404 — never serve index.html.
    @app.api_route("/sync", methods=_CONTROL_METHODS, include_in_schema=False)
    @app.api_route("/sync/{rest_of_path:path}", methods=_CONTROL_METHODS, include_in_schema=False)
    async def sync_never_mounted() -> None:
        raise HTTPException(status_code=404, detail="not found")

    # --- Single-port SPA serving (registered AFTER every /api/* router, so the
    # API surface always wins: unknown /api/* paths 404 as JSON, never HTML).
    dist_dir = Path(frontend_dist) if frontend_dist is not None else _DEFAULT_FRONTEND_DIST
    index_html = dist_dir / "index.html"
    if dist_dir.is_dir() and index_html.is_file():
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="spa-assets")

        dist_root = dist_dir.resolve()

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str):
            """Serve a static file when it exists inside dist, else index.html
            (client-side routes like /reports and /print-brief/<id> refresh)."""
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="not found")
            if not settings.enable_api_docs and full_path in ("docs", "redoc", "openapi.json"):
                raise HTTPException(status_code=404, detail="not found")
            candidate = (dist_root / full_path).resolve()
            try:
                candidate.relative_to(dist_root)
            except ValueError:
                # Path traversal attempt — never escape frontend/dist.
                raise HTTPException(status_code=404, detail="not found")
            # Always revalidate: a browser that reuses a stored index.html keeps
            # showing the old app after an upgrade. Hashed /assets stay cacheable.
            headers = {"Cache-Control": "no-cache"}
            if candidate.is_file():
                return FileResponse(candidate, headers=headers)
            return FileResponse(index_html, headers=headers)
    return app


app = create_app()
