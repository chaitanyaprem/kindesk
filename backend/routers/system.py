"""Health (public) and system status (authenticated) endpoints."""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..ai_server import (
    clear_ai_server,
    load_ai_server,
    normalize_model,
    normalize_url,
    resolve_private,
    save_ai_server,
)
from ..auth import is_authenticated, require_auth
from ..backup_scheduler import backup_system_flags
from ..db import get_connection
from ..demo_seed import clear_demo_data, reset_demo_family

router = APIRouter(tags=["system"])


class AiServerTestBody(BaseModel):
    url: str


class AiServerBody(BaseModel):
    url: str
    model: str
    vision: bool = False


def _mode_str(path: Path) -> str | None:
    try:
        return format(os.stat(path).st_mode & 0o777, "04o")
    except OSError:
        return None


def _safe_count(conn, sql: str) -> int:
    """Run a COUNT/MAX query, returning ``0`` when a legacy vault lacks the table.

    ``init_db`` creates every Logos table, so this only ever guards a vault opened
    before the schema landed. The query text is a module constant — never input.
    """
    try:
        row = conn.execute(sql).fetchone()
    except sqlite3.Error:
        return 0
    if row is None or row[0] is None:
        return 0
    return int(row[0])


@router.get("/api/health")
def health() -> dict:
    return {"status": "ok"}


@router.get("/api/system/status", dependencies=[Depends(require_auth)])
async def system_status(request: Request) -> dict:
    settings = request.app.state.settings
    data_dir = Path(settings.data_dir)
    db_path = settings.db_path

    conn = get_connection(db_path)
    try:
        member_count = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
        document_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        # PHI-free Logos sync counters — counts and a sequence number only.
        sync_events_count = _safe_count(conn, "SELECT COUNT(*) FROM sync_events")
        latest_sync_seq = _safe_count(conn, "SELECT COALESCE(MAX(seq), 0) FROM sync_events")
        deferred_events_count = _safe_count(
            conn, "SELECT COUNT(*) FROM sync_deferred_events"
        )
        tombstones_count = _safe_count(conn, "SELECT COUNT(*) FROM sync_tombstones")
        blob_refs_count = _safe_count(conn, "SELECT COUNT(*) FROM blob_refs")
    finally:
        conn.close()

    # Live LLM tier health: concurrent /models probes with a short timeout.
    llm_router = getattr(request.app.state, "llm_router", None)
    llm: dict = {
        "active_tier": None,
        "last_failover_at": None,
        "last_failover_reason": None,
        "tier_errors": {},
        "primary": {"status": "not_probed"},
        "secondary": {"status": "not_probed"},
        "fallback": {"status": "not_probed"},
    }
    if llm_router is not None:
        probes = await llm_router.probe_health()
        connect_timeouts = {t.name: t.connect_timeout for t in llm_router.tiers}
        for probe in probes:
            probe = dict(probe)
            probe["connect_timeout"] = connect_timeouts.get(probe["tier"])
            if probe["tier"] in ("primary", "secondary", "chat_fallback", "fallback"):
                llm[probe["tier"]] = probe
        llm["active_tier"] = llm_router.active_tier
        llm["last_failover_at"] = llm_router.last_failover_at
        llm["last_failover_reason"] = llm_router.last_failover_reason
        llm["tier_errors"] = dict(llm_router.tier_errors)

    backups_available = bool(getattr(request.app.state, "backups_available", False))
    if backups_available:
        backups_configured, backups_attention = backup_system_flags(settings)
    else:
        backups_configured, backups_attention = False, False
    return {
        "vault": {
            "path": str(data_dir),
            "dir_mode": _mode_str(data_dir),
            "files_dir_mode": _mode_str(data_dir / "files"),
            "db_path": str(db_path),
            "db_mode": _mode_str(db_path),
        },
        "counts": {"members": member_count, "documents": document_count},
        "auth": {
            "auth_disabled": settings.auth_disabled,
            "cookie_secure": settings.cookie_secure,
            "authenticated": is_authenticated(request, settings),
        },
        "llm": llm,
        "backups": {
            "available": backups_available,
            "configured": backups_configured,
            "attention": backups_attention,
        },
        # Never includes uds_path, control_token, auth_passphrase or any PHI.
        "logos": {
            "logos_mode": bool(settings.logos_mode),
            "uds_enabled": bool(settings.uds_path),
            "sync_events_count": sync_events_count,
            "latest_sync_seq": latest_sync_seq,
            "deferred_events_count": deferred_events_count,
            "tombstones_count": tombstones_count,
            "blob_refs_count": blob_refs_count,
        },
    }


@router.post("/api/system/activity", dependencies=[Depends(require_auth)], status_code=204)
def user_activity(request: Request) -> None:
    """The browser app reports a click or key press, at most once a minute.

    Under Logos the vault locks itself when nobody is using it. Page polling must
    not look like use, so only this call counts.
    """
    request.app.state.runtime.last_user_activity = time.monotonic()


def _ai_server_config(request: Request) -> dict:
    settings = request.app.state.settings
    conn = get_connection(settings.db_path)
    try:
        stored = load_ai_server(conn)
    finally:
        conn.close()
    if stored is not None:
        return {"custom": True, **stored}
    router_instance = getattr(request.app.state, "llm_router", None)
    primary = None
    if router_instance is not None:
        by_name = getattr(router_instance, "tiers_by_name", None)
        if isinstance(by_name, dict):
            primary = by_name.get("primary")
        if primary is None:
            for tier in getattr(router_instance, "tiers", []) or []:
                if getattr(tier, "name", None) == "primary":
                    primary = tier
                    break
    if primary is not None:
        return {
            "custom": False,
            "url": primary.base_url,
            "model": primary.model,
            "vision": bool(primary.supports_vision),
        }
    return {
        "custom": False,
        "url": settings.primary_llm_url,
        "model": settings.primary_llm_model,
        "vision": True,
    }


@router.get("/api/system/ai-server", dependencies=[Depends(require_auth)])
def get_ai_server(request: Request) -> dict:
    return _ai_server_config(request)


@router.post("/api/system/ai-server/test", dependencies=[Depends(require_auth)])
async def test_ai_server(body: AiServerTestBody) -> dict:
    try:
        url = normalize_url(body.url)
        await resolve_private(url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    client = httpx.AsyncClient(timeout=5.0)
    try:
        resp = await client.get(f"{url}/models")
    except httpx.TimeoutException:
        return {"ok": False, "error": "The AI server did not answer in time."}
    except Exception:
        return {"ok": False, "error": "Could not connect to that AI server."}
    finally:
        aclose = getattr(client, "aclose", None)
        if aclose is not None:
            await aclose()
    if resp.status_code != 200:
        return {"ok": False, "error": f"The AI server answered with HTTP {resp.status_code}."}
    try:
        data = resp.json()
    except Exception:
        return {"ok": False, "error": "That address did not return a JSON model list."}
    raw_models = data.get("data") if isinstance(data, dict) else None
    if not isinstance(raw_models, list):
        return {"ok": False, "error": "That address did not return a model list."}
    models: list[str] = []
    for item in raw_models[:200]:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            models.append(item["id"][:200])
    return {"ok": True, "url": url, "models": models}


@router.put("/api/system/ai-server", dependencies=[Depends(require_auth)])
async def put_ai_server(body: AiServerBody, request: Request) -> dict:
    try:
        url = normalize_url(body.url)
        model = normalize_model(body.model)
        await resolve_private(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    settings = request.app.state.settings
    conn = get_connection(settings.db_path)
    try:
        save_ai_server(conn, url, model, body.vision)
    finally:
        conn.close()
    llm_router = getattr(request.app.state, "llm_router", None)
    if llm_router is not None and hasattr(llm_router, "apply_ai_server"):
        llm_router.apply_ai_server({"url": url, "model": model, "vision": body.vision})
    return _ai_server_config(request)


@router.delete("/api/system/ai-server", dependencies=[Depends(require_auth)])
def delete_ai_server(request: Request) -> dict:
    settings = request.app.state.settings
    conn = get_connection(settings.db_path)
    try:
        clear_ai_server(conn)
    finally:
        conn.close()
    llm_router = getattr(request.app.state, "llm_router", None)
    if llm_router is not None and hasattr(llm_router, "apply_ai_server"):
        llm_router.apply_ai_server(None)
    return _ai_server_config(request)


@router.post("/api/system/demo/reset", dependencies=[Depends(require_auth)])
def demo_reset(request: Request) -> dict:
    """Seed the 100% synthetic demo family (Aarav & Priya) with synthetic
    lab pages and teaching CXR/ECG PNGs. Idempotent."""
    settings = request.app.state.settings
    return reset_demo_family(settings.db_path, Path(settings.data_dir))


@router.post("/api/system/demo/clear", dependencies=[Depends(require_auth)])
def demo_clear(request: Request) -> dict:
    """Remove exactly the demo members (is_demo=1); non-demo members are
    untouched."""
    settings = request.app.state.settings
    return clear_demo_data(settings.db_path, Path(settings.data_dir))