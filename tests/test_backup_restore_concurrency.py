"""Concurrent starts, interrupted journals and running-server restores."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_restore as br
from backend import backup_swap as bswap
from backend.backup import _hash_file, canonical_db_dump
from backend.db import init_db
from backend.vault import init_vault
from tests import backup_support as sup

PROJECT_ROOT = Path(__file__).resolve().parents[1]
UTC = __import__("datetime").timezone.utc


def _valid_prepared(data_dir: Path) -> tuple[Path, dict, dict]:
    new_root = data_dir.parent / "new-source"
    init_vault(new_root)
    init_db(new_root / "kindesk.db")
    sup.add_member(new_root, "New Member")
    (new_root / "files" / "m").mkdir(parents=True)
    (new_root / "files" / "m" / "a.txt").write_text("new", encoding="utf-8")
    new_dump = canonical_db_dump(new_root / "kindesk.db")
    new_files = sup.hash_tree(new_root / "files")
    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    db_dst = prepared / "kindesk.db"
    shutil.copyfile(new_root / "kindesk.db", db_dst)
    os.chmod(db_dst, 0o600)
    (prepared / "files" / "m").mkdir(parents=True, mode=0o700)
    os.chmod(prepared / "files", 0o700)
    os.chmod(prepared / "files" / "m", 0o700)
    shutil.copyfile(new_root / "files" / "m" / "a.txt", prepared / "files" / "m" / "a.txt")
    os.chmod(prepared / "files" / "m" / "a.txt", 0o600)
    size, sha = _hash_file(db_dst)
    files = [{"relpath": "m/a.txt", "size": new_files["m/a.txt"][0], "sha256": new_files["m/a.txt"][1]}]
    manifest = {
        "format": 1,
        "created_at": bswap._iso_utc(),
        "db": {"size": size, "sha256": sha},
        "files": files,
        "members": 1,
        "documents": 0,
    }
    manifest_path = prepared / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    os.chmod(manifest_path, 0o600)
    return prepared, new_dump, new_files


def _confirmed_fixture(tmp_path: Path, *, with_wal: bool = True):
    data_dir = tmp_path / "vault"
    init_vault(data_dir)
    init_db(data_dir / "kindesk.db")
    sup.add_member(data_dir, "Old Member")
    (data_dir / "files" / "m").mkdir(parents=True)
    (data_dir / "files" / "m" / "a.txt").write_text("old", encoding="utf-8")
    if with_wal:
        (data_dir / "kindesk.db-wal").write_bytes(b"old-wal")
        (data_dir / "kindesk.db-shm").write_bytes(b"old-shm")
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    old_files = sup.hash_tree(data_dir / "files")
    prepared, new_dump, new_files = _valid_prepared(data_dir)
    marker = {
        "version": 1,
        "state": "confirmed",
        "prepared_name": prepared.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": "2025-01-01T00:00:00+00:00",
        "members": 1,
        "documents": 0,
        "created_at": bswap._iso_utc(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)
    settings = type("S", (), {"data_dir": str(data_dir)})()
    return settings, data_dir, prepared, marker, old_dump, old_files, new_dump, new_files


def _assert_exact_new(data_dir: Path, new_dump: dict, new_files: dict) -> None:
    assert canonical_db_dump(data_dir / "kindesk.db") == new_dump
    assert sup.hash_tree(data_dir / "files") == new_files


def _assert_exact_old(data_dir: Path, old_dump: dict, old_files: dict) -> None:
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files


def _open_vault(settings) -> None:
    fd = bswap.open_vault_for_server(settings)
    bswap.release_engine_lock(fd)


@pytest.mark.parametrize("move_number", range(6))
@pytest.mark.parametrize("when", ["before", "after"])
def test_two_threads_start_together_at_every_move(
    tmp_path: Path, monkeypatch, move_number: int, when: str
) -> None:
    monkeypatch.setattr(bswap, "SHARED_LOCK_WAIT_SECONDS", 5.0)
    monkeypatch.setattr(bswap, "RUN_LOCK_WAIT_SECONDS", 5.0)
    settings, data_dir, prepared, _marker, _old_dump, _old_files, new_dump, new_files = (
        _confirmed_fixture(tmp_path)
    )
    real_move = os.replace
    state = {"count": 0}
    reached = threading.Event()
    release = threading.Event()

    def paused_move(src: Path, dst: Path) -> None:
        index = state["count"]
        state["count"] += 1
        if index == move_number and when == "before":
            reached.set()
            assert release.wait(timeout=5)
        real_move(src, dst)
        if index == move_number and when == "after":
            reached.set()
            assert release.wait(timeout=5)

    monkeypatch.setattr(bswap, "_move", paused_move)
    errors: list[BaseException] = []

    def run_start() -> None:
        try:
            _open_vault(settings)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    first = threading.Thread(target=run_start)
    first.start()
    assert reached.wait(timeout=5)
    second = threading.Thread(target=run_start)
    second.start()
    time.sleep(0.15)
    assert br.restore_marker_path(data_dir).exists()
    assert prepared.exists()
    release.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not first.is_alive() and not second.is_alive()
    assert not errors
    _assert_exact_new(data_dir, new_dump, new_files)
    assert not br.restore_marker_path(data_dir).exists()
    assert not prepared.exists()
    assert br.load_last_result(data_dir)["ok"] is True


@pytest.mark.parametrize("move_number", range(6))
def test_two_real_processes_start_together_at_every_move(
    tmp_path: Path, move_number: int
) -> None:
    settings, data_dir, _prepared, _marker, old_dump, old_files, new_dump, new_files = (
        _confirmed_fixture(tmp_path)
    )
    script = tmp_path / "start_worker.py"
    script.write_text(
        """import os, sys, time
sys.path.insert(0, %r)
from backend import backup_swap as bswap
bswap.SHARED_LOCK_WAIT_SECONDS = 5.0
bswap.RUN_LOCK_WAIT_SECONDS = 5.0
move_at = int(os.environ["MOVE_AT"])
state = {"count": 0}
real = bswap._move
def slow_move(src, dst):
    index = state["count"]
    state["count"] += 1
    if index == move_at:
        time.sleep(0.15)
    real(src, dst)
bswap._move = slow_move
while not os.path.exists(os.environ["START_FILE"]):
    time.sleep(0.005)
class S:
    data_dir = os.environ["TEST_DATA_DIR"]
try:
    fd = bswap.open_vault_for_server(S())
    bswap.release_engine_lock(fd)
except bswap.RestoreStartupRefused as exc:
    print("REFUSED", exc)
    sys.exit(0)
except Exception as exc:
    print("ERROR", repr(exc))
    sys.exit(1)
print("OK")
"""
        % str(PROJECT_ROOT),
        encoding="utf-8",
    )
    start_file = tmp_path / "start.flag"
    env = dict(os.environ)
    env.update(
        {
            "TEST_DATA_DIR": str(data_dir),
            "MOVE_AT": str(move_number),
            "START_FILE": str(start_file),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    procs = [
        subprocess.Popen(
            [sys.executable, str(script)],
            env=env,
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    start_file.write_text("go", encoding="utf-8")
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, err
        assert "ERROR" not in out
        outputs.append(out)
    assert not br.restore_marker_path(data_dir).exists()
    if canonical_db_dump(data_dir / "kindesk.db") == new_dump:
        _assert_exact_new(data_dir, new_dump, new_files)
    else:
        _assert_exact_old(data_dir, old_dump, old_files)


def test_swap_interrupted_recovers_from_memory_when_marker_deleted(
    tmp_path: Path, monkeypatch
) -> None:
    settings, data_dir, prepared, _marker, old_dump, old_files, _new_dump, _new_files = (
        _confirmed_fixture(tmp_path)
    )
    real_move = os.replace
    state = {"count": 0}

    def crash_and_delete_marker(src: Path, dst: Path) -> None:
        state["count"] += 1
        real_move(src, dst)
        if state["count"] == 1:
            br.restore_marker_path(data_dir).unlink()
            raise RuntimeError("crash after deleting marker")

    monkeypatch.setattr(bswap, "_move", crash_and_delete_marker)
    _open_vault(settings)
    _assert_exact_old(data_dir, old_dump, old_files)
    assert not br.restore_marker_path(data_dir).exists()
    assert not prepared.exists()
    result = br.load_last_result(data_dir)
    assert result is not None and result["ok"] is False


@pytest.mark.parametrize("state", ["ready", "confirmed"])
def test_second_start_leaves_running_server_restore_alone(
    tmp_path: Path, monkeypatch, state: str
) -> None:
    monkeypatch.setattr(bswap, "EXCLUSIVE_BUSY_WAIT_SECONDS", 0.05)
    data_dir = tmp_path / "vault"
    init_vault(data_dir)
    init_db(data_dir / "kindesk.db")
    sup.add_member(data_dir, "Old Member")
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    marker = {
        "version": 1,
        "state": state,
        "prepared_name": prepared.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": bswap._iso_utc(),
        "error": None,
    }
    bswap.save_restore_marker(data_dir, marker)
    settings = type("S", (), {"data_dir": str(data_dir)})()
    shared_fd = bswap.acquire_engine_lock(data_dir, shared=True, busy_message="busy")
    run_lock = bswap.RunLock(data_dir)
    run_lock.__enter__()
    try:
        _open_vault(settings)
        assert bswap.restore_marker_path(data_dir).exists()
        assert bswap.load_restore_marker(data_dir)["state"] == state
        assert prepared.exists()
        assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
        leftovers = be.cleanup_leftovers(settings)
        assert leftovers == 0
        assert prepared.exists()
        assert bswap.restore_marker_path(data_dir).exists()
    finally:
        run_lock.__exit__(None, None, None)
        bswap.release_engine_lock(shared_fd)


def test_guard_refuses_missing_db_when_before_copy_has_db(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from backend.config import Settings
    from backend.main import create_app

    data_dir = tmp_path / "vault"
    init_vault(data_dir)
    init_db(data_dir / "kindesk.db")
    before = data_dir / "before-restore-20250101T000000"
    before.mkdir()
    os.replace(data_dir / "kindesk.db", before / "kindesk.db")
    settings = type("S", (), {"data_dir": str(data_dir)})()
    with pytest.raises(bswap.RestoreStartupRefused) as exc:
        bswap.open_vault_for_server(settings)
    assert str(before) in str(exc.value)
    assert not (data_dir / "kindesk.db").exists()
    app_settings = Settings(
        data_dir=str(data_dir),
        auth_passphrase="synthetic-test-passphrase",
        auth_disabled=False,
        cookie_secure=False,
        session_secret="synthetic-session-secret",
        disable_dotenv=True,
        chat_fallback_llm_url="",
    )
    with pytest.raises(RuntimeError) as app_exc:
        with TestClient(create_app(app_settings)):
            pass
    assert str(before) in str(app_exc.value)
    assert not (data_dir / "kindesk.db").exists()
