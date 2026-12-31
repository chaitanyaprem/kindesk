"""Restore review fixes: slow folder removal runs off the event loop and delete-previous locks."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import httpx

from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_restore as br
from backend import backup_swap as bswap
from backend.main import create_app
from tests import backup_support as sup

PASSPHRASE = "synthetic-test-passphrase"


def _ready_marker(tmp_path: Path):
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    marker = {
        "version": 1,
        "state": "ready",
        "prepared_name": prepared.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": br._iso_utc(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)
    app = create_app(settings)
    app.state.backup_scheduler = None
    return app, data_dir, prepared


async def _login(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        "/api/auth/login", json={"passphrase": PASSPHRASE}
    )
    assert resp.status_code == 200


def test_cancel_ready_removes_folder_in_a_thread(tmp_path: Path, monkeypatch) -> None:
    app, data_dir, prepared = _ready_marker(tmp_path)
    real_remove = bswap._remove_prepared_if_safe
    threads: list[threading.Thread] = []

    def slow_remove(data_dir_arg, name):
        threads.append(threading.current_thread())
        time.sleep(0.4)
        real_remove(data_dir_arg, name)

    monkeypatch.setattr(bswap, "_remove_prepared_if_safe", slow_remove)

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await _login(client)
            cancel_task = asyncio.create_task(
                client.post("/api/backups/restore/cancel")
            )
            await asyncio.sleep(0.15)
            start = time.monotonic()
            health = await client.get("/api/health")
            elapsed = time.monotonic() - start
            assert health.status_code == 200
            assert elapsed < 0.25
            cancelled = await cancel_task
            assert cancelled.status_code == 200
            assert cancelled.json()["restore"]["state"] == "none"

    asyncio.run(scenario())
    assert threads
    assert not prepared.exists()
    assert not br.restore_marker_path(data_dir).exists()


def test_delete_previous_holds_run_lock_and_answers_409(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    before = data_dir / "before-restore-20250101T000000"
    before.mkdir()
    app = create_app(settings)
    app.state.backup_scheduler = None

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await _login(client)
            with be.RunLock(data_dir):
                blocked = await client.post(
                    "/api/backups/restore/delete-previous",
                    json={"passphrase": PASSPHRASE},
                )
                assert blocked.status_code == 409
                assert before.exists()
            allowed = await client.post(
                "/api/backups/restore/delete-previous",
                json={"passphrase": PASSPHRASE},
            )
            assert allowed.status_code == 200
            assert allowed.json()["restore"]["previous_copies"]["count"] == 0
            assert not before.exists()

    asyncio.run(scenario())


def test_cancel_ready_leaves_marker_when_run_lock_busy(tmp_path: Path) -> None:
    app, data_dir, prepared = _ready_marker(tmp_path)

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await _login(client)
            with be.RunLock(data_dir):
                resp = await client.post("/api/backups/restore/cancel")
                assert resp.status_code == 409
                assert br.restore_marker_path(data_dir).exists()
                assert prepared.exists()
            resp = await client.post("/api/backups/restore/cancel")
            assert resp.status_code == 200
            assert not br.restore_marker_path(data_dir).exists()
            assert not prepared.exists()

    asyncio.run(scenario())
