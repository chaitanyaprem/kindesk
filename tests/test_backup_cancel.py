"""Cancellation during staging, hashing, verification, heartbeat and shutdown."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import httpx
import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_restore as br
from backend import backup_scheduler as sched
from tests import backup_support as sup


def _settings_with_dest(tmp_path: Path):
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
    return settings, dest


def test_build_staging_cancels_before_and_between_hashes(tmp_path: Path, monkeypatch) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    for name in ("a.txt", "b.txt"):
        path = data_dir / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    token = be.CancelToken()
    token.cancel()
    with pytest.raises(be.BackupCancelled):
        be.build_staging(settings, cancel_token=token)
    assert not be.staging_path(settings).exists()

    token = be.CancelToken()
    real_hash = be._hash_file
    calls = {"count": 0}

    def hash_then_cancel(path: Path):
        result = real_hash(path)
        calls["count"] += 1
        if calls["count"] == 1:
            token.cancel()
        return result

    monkeypatch.setattr(be, "_hash_file", hash_then_cancel)
    with pytest.raises(be.BackupCancelled):
        be.build_staging(settings, cancel_token=token)
    assert calls["count"] == 1
    assert not be.staging_path(settings).exists()


def test_verify_restored_tree_cancels_between_files(tmp_path: Path, monkeypatch) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    for name in ("a.txt", "b.txt"):
        path = data_dir / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    staging = be.build_staging(settings)
    try:
        token = be.CancelToken()
        real_hash = br._hash_file
        calls = {"count": 0}

        def hash_then_cancel(path: Path):
            result = real_hash(path)
            calls["count"] += 1
            if calls["count"] == 1:
                token.cancel()
            return result

        monkeypatch.setattr(br, "_hash_file", hash_then_cancel)
        with pytest.raises(be.BackupCancelled):
            br.verify_restored_tree(staging["path"], cancel_token=token)
        assert calls["count"] == 1
    finally:
        be.cleanup_staging(settings)


def test_heartbeat_not_started_when_cancelled_and_stops_in_flight(monkeypatch) -> None:
    calls: list[str] = []
    started = threading.Event()
    release = threading.Event()

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url, **kwargs):
            calls.append(url)
            started.set()
            release.wait(timeout=5)
            return object()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    token = be.CancelToken()
    token.cancel()
    be.send_heartbeat("https://heartbeat.example.test/one", token)
    assert calls == []

    token = be.CancelToken()
    holder: dict = {}

    def sender():
        be.send_heartbeat("https://heartbeat.example.test/two", token)

    thread = threading.Thread(target=sender)
    thread.start()
    assert started.wait(timeout=2)
    start = time.monotonic()
    token.cancel()
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert time.monotonic() - start < 1.0
    release.set()


def test_run_backup_pass_skips_heartbeat_once_cancelled(
    tmp_path: Path, monkeypatch
) -> None:
    settings, dest = _settings_with_dest(tmp_path)
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "a.txt").write_text("one", encoding="utf-8")
    token = be.CancelToken()
    heartbeat_calls: list[str] = []

    def fake_backup_one(settings_arg, destination, state, staging, *, cancel_token, now=None):
        cancel_token.cancel()
        return {"ok": True, "changed": True, "skipped": False, "error": None}

    monkeypatch.setattr(be, "_backup_one", fake_backup_one)
    monkeypatch.setattr(
        be, "send_heartbeat", lambda url, cancel_token=None: heartbeat_calls.append(url)
    )
    config = bc.load_config(data_dir)
    config["destinations"][0]["heartbeat_url"] = "https://heartbeat.example.test/x"
    bc.save_config(data_dir, config)
    results = be.run_backup_pass(settings, cancel_token=token)
    assert results[0]["ok"] is True
    assert heartbeat_calls == []


def test_scheduler_stop_waits_for_all_tasks_with_bounded_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sched, "STOP_TIMEOUT_SECONDS", 0.05)
    settings = sup.settings(tmp_path)
    scheduler = sched.BackupScheduler(settings, interval=10.0)

    async def scenario() -> None:
        never = asyncio.Event()
        stuck = asyncio.create_task(never.wait())
        scheduler._active_tasks.add(stuck)
        start = time.monotonic()
        await scheduler.stop()
        elapsed = time.monotonic() - start
        assert elapsed < 0.5
        assert stuck.done()

    asyncio.run(scenario())
