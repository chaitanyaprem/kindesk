"""Health (public) and system status (authenticated) endpoints."""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, Depends, Request

from ..auth import is_authenticated, require_auth
from ..db import get_connection
from ..demo_seed import clear_demo_data, reset_demo_family

router = APIRouter(tags=["system"])


def _mode_str(path: Path) -> str | None:
    try:
        return format(os.stat(path).st_mode & 0o777, "04o")
    except OSError:
        return None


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
    }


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