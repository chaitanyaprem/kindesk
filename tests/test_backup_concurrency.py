"""Review fixes: concurrent config edits/adds and deleted destinations during runs."""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import httpx
import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend.main import create_app
from tests import backup_support as sup


def _api_app(tmp_path: Path):
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    config = bc.ensure_config(data_dir)
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    app = create_app(settings)
    app.state.backup_scheduler = None
    return app, settings, data_dir


async def _login(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("same_location", [True, False])
def test_two_concurrent_adds_do_not_lose_data_or_duplicate(
    tmp_path: Path, monkeypatch, same_location: bool
) -> None:
    app, settings, data_dir = _api_app(tmp_path)
    outside_a = tmp_path / "a"
    outside_b = tmp_path / "b"
    outside_a.mkdir()
    outside_b.mkdir()
    barrier = threading.Barrier(2, timeout=5)

    def fake_add(settings_arg, record, *, cancel_token=None):
        barrier.wait()

    monkeypatch.setattr(be, "add_destination", fake_add)

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await _login(client)
            path_b = str(outside_a) if same_location else str(outside_b)
            responses = await asyncio.gather(
                client.post(
                    "/api/backups/destinations",
                    json={"name": "One", "kind": "local", "path": str(outside_a)},
                ),
                client.post(
                    "/api/backups/destinations",
                    json={"name": "Two", "kind": "local", "path": path_b},
                ),
            )
            statuses = sorted(r.status_code for r in responses)
            stored = bc.load_config(data_dir) or {}
            names = sorted(
                (d["name"] for d in stored.get("destinations", []))
            )
            if same_location:
                assert statuses == [201, 400], [r.text for r in responses]
                assert len(stored.get("destinations", [])) == 1
            else:
                assert statuses == [201, 201], [r.text for r in responses]
                assert names == ["One", "Two"]

    asyncio.run(scenario())


def test_edit_during_long_add_is_not_lost(tmp_path: Path, monkeypatch) -> None:
    app, settings, data_dir = _api_app(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    entered = threading.Event()
    release = threading.Event()

    def slow_add(settings_arg, record, *, cancel_token=None):
        entered.set()
        assert release.wait(timeout=5)

    monkeypatch.setattr(be, "add_destination", slow_add)

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await _login(client)
            add_task = asyncio.create_task(
                client.post(
                    "/api/backups/destinations",
                    json={"name": "USB", "kind": "local", "path": str(outside)},
                )
            )
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set()
            schedule = dict(bc.DEFAULT_SCHEDULE, enabled=False, alert_after_days=9)
            edited = await client.put("/api/backups/schedule", json=schedule)
            assert edited.status_code == 200, edited.text
            release.set()
            added = await add_task
            assert added.status_code == 201, added.text
            stored = bc.load_config(data_dir)
            assert stored is not None
            assert len(stored["destinations"]) == 1
            assert stored["schedule"]["alert_after_days"] == 9
            assert stored["schedule"]["enabled"] is False

    asyncio.run(scenario())


def test_destination_deleted_during_its_run_does_not_come_back_in_state(
    tmp_path: Path, monkeypatch
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")}
    )
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    entered = threading.Event()
    release = threading.Event()

    def slow_backup(settings_arg, destination, state, staging, *, cancel_token, now=None):
        entered.set()
        assert release.wait(timeout=5)
        ds = bc.destination_state(state, destination["id"])
        ds["last_success_at"] = be._now_iso(now)
        ds["last_backup_at"] = be._now_iso(now)
        ds["snapshot_id"] = "a" * 64
        return {"ok": True, "changed": True, "skipped": False, "error": None}

    monkeypatch.setattr(be, "_backup_one", slow_backup)
    errors: list[BaseException] = []

    def runner():
        try:
            be.run_backup_pass(settings)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=runner)
    thread.start()
    assert entered.wait(timeout=5)
    # Delete the destination while the pass is working on it.
    with bc.data_lock():
        loaded = bc.load_config(data_dir)
        loaded["destinations"] = []
        bc.save_config(data_dir, loaded)
        state = bc.empty_state()
        bc.save_state(data_dir, state)
    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert not errors
    assert dest["id"] not in bc.load_state(data_dir)["destinations"]
