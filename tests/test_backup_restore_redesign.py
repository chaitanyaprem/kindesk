"""Regression tests for the simplified restore state machine."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup_cli as cli
from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_scheduler as bsched
from backend import backup_swap as bswap
from backend import vault as bvault
from backend.backup import _hash_file, canonical_db_dump
from backend.config import Settings
from backend.db import init_db
from backend.main import create_app
from backend.vault import init_vault
from tests import backup_support as sup

PASSPHRASE = "synthetic-test-passphrase"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


def _make_vault(root: Path, name: str) -> tuple[dict, dict]:
    init_vault(root)
    init_db(root / "kindesk.db")
    sup.add_member(root, name)
    member_dir = root / "files" / "m"
    member_dir.mkdir(parents=True, mode=0o700)
    os.chmod(member_dir, 0o700)
    note = member_dir / "a.txt"
    note.write_text(name, encoding="utf-8")
    os.chmod(note, 0o600)
    return canonical_db_dump(root / "kindesk.db"), sup.hash_tree(root / "files")


def _new_source(tmp_path: Path, name: str = "new-source") -> tuple[Path, dict, dict]:
    source = tmp_path / name
    _old_dump, new_files = _make_vault(source, "New Member")
    shutil.rmtree(source / "tmp", ignore_errors=True)
    for leftover in ("kindesk.db-wal", "kindesk.db-shm"):
        (source / leftover).unlink(missing_ok=True)
    new_dump = canonical_db_dump(source / "kindesk.db")
    for leftover in ("kindesk.db-wal", "kindesk.db-shm"):
        (source / leftover).unlink(missing_ok=True)
    db_bytes = (source / "kindesk.db").read_bytes()
    manifest = {
        "format": 1,
        "created_at": bswap._iso_utc(),
        "db": {
            "size": len(db_bytes),
            "sha256": hashlib.sha256(db_bytes).hexdigest(),
        },
        "files": [
            {
                "relpath": rel,
                "size": new_files[rel][0],
                "sha256": new_files[rel][1],
            }
            for rel in sorted(new_files)
        ],
        "members": 1,
        "documents": 0,
    }
    manifest_path = source / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    os.chmod(manifest_path, 0o600)
    return source, new_dump, new_files


def _fixture(tmp_path: Path, *, with_wal: bool = True, name: str = "vault"):
    data_dir = tmp_path / name
    old_dump, old_files = _make_vault(data_dir, "Old Member")
    old_meta: dict[str, bytes] = {}
    if with_wal:
        for leftover, value in (
            ("kindesk.db-wal", b"old-wal"),
            ("kindesk.db-shm", b"old-shm"),
        ):
            (data_dir / leftover).write_bytes(value)
            old_meta[leftover] = value
    source, new_dump, new_files = _new_source(tmp_path, f"{name}-new-source")
    prepared_name = "restore-ready-0123456789abcdef"
    prepared = data_dir / prepared_name
    shutil.copytree(source, prepared)
    os.chmod(prepared, 0o700)
    marker = {
        "version": 1,
        "state": "confirmed",
        "prepared_name": prepared_name,
        "destination_id": "d1",
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": "2025-01-01T00:00:00+00:00",
        "members": 1,
        "documents": 0,
        "created_at": bswap._iso_utc(),
        "error": None,
    }
    bswap.save_restore_marker(data_dir, marker)
    settings = type("S", (), {"data_dir": str(data_dir)})()
    return data_dir, prepared, marker, old_dump, old_files, old_meta, new_dump, new_files, settings


def _open(settings) -> None:
    fd = bswap.open_vault_for_server(settings)
    bswap.release_engine_lock(fd)


def _assert_tree(data_dir: Path, dump: dict, files: dict) -> None:
    assert canonical_db_dump(data_dir / "kindesk.db") == dump
    assert sup.hash_tree(data_dir / "files") == files


def _seed_cli(tmp_path: Path, monkeypatch) -> tuple[Settings, Path, Path, dict, dict]:
    data_dir, _prepared, _marker, old_dump, old_files, _meta, new_dump, new_files, _s = (
        _fixture(tmp_path, with_wal=False)
    )
    # Remove the confirmed marker/prepared copy; CLI makes its own.
    bswap.delete_restore_marker(data_dir)
    for child in list(data_dir.glob("restore-ready-*")):
        shutil.rmtree(child)
    sup.ready_key(data_dir)
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(repo)}
    )
    config = bc.ensure_config(data_dir)
    config["destinations"].append(dest)
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    state = bc.empty_state()
    state["destinations"]["d1"] = {"fingerprint": "old-fingerprint"}
    bc.save_state(data_dir, state)
    sup.use_cli_env(monkeypatch, data_dir)
    settings = type("S", (), {"data_dir": str(data_dir)})()
    return settings, data_dir, tmp_path / "vault-new-source", old_dump, new_dump  # type: ignore[return-value]


def _patch_cli_fake(monkeypatch, source: Path) -> None:
    snapshot = {
        "id": "a" * 64,
        "time": "2025-01-01T00:00:00Z",
        "tags": ["kindesk", "members-1", "documents-0"],
    }
    monkeypatch.setattr(cli.engine, "select_snapshot", lambda *a, **k: snapshot)

    def fake_restore(_settings, _dest, _sid, target, *, cancel_token=None):
        shutil.copytree(source, target, dirs_exist_ok=True)
        return {"format": 1, "db": {}, "files": []}

    monkeypatch.setattr(cli.engine, "restore_into_directory", fake_restore)


def test_cli_swap_crash_between_server_check_and_lock(tmp_path: Path, monkeypatch) -> None:
    data_dir, prepared, marker, old_dump, old_files, old_meta, _nd, _nf, settings = (
        _fixture(tmp_path)
    )
    real_acquire = bswap.acquire_engine_lock
    real_move = os.replace
    state = {"done": False, "moves": 0}

    def crash_move(src: Path, dst: Path) -> None:
        state["moves"] += 1
        real_move(src, dst)
        if state["moves"] == 1:
            raise RuntimeError("CLI crashed after moving old database")

    def acquire(data_dir_arg, *, shared, busy_message):
        if not shared and not state["done"]:
            state["done"] = True
            with pytest.raises(bswap.SwapFailed):
                bswap._write_journal_and_swap(
                    data_dir, prepared, marker, move=crash_move
                )
        return real_acquire(data_dir_arg, shared=shared, busy_message=busy_message)

    monkeypatch.setattr(bswap, "acquire_engine_lock", acquire)
    _open(settings)
    assert state["done"] is True
    _assert_tree(data_dir, old_dump, old_files)
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not prepared.exists()
    assert not list(data_dir.glob("before-restore-*"))


def test_two_workers_verification_slower_than_waits(tmp_path: Path, monkeypatch) -> None:
    data_dir, prepared, _marker, _od, _of, _om, new_dump, new_files, settings = (
        _fixture(tmp_path)
    )
    monkeypatch.setattr(bswap, "SHARED_LOCK_WAIT_SECONDS", 2.0)
    monkeypatch.setattr(bswap, "RUN_LOCK_WAIT_SECONDS", 0.05)
    real_verify = bswap.verify_restored_tree
    calls = {"count": 0}

    def slow_verify(root: Path, cancel_token=None):
        calls["count"] += 1
        time.sleep(0.35)
        return real_verify(root, cancel_token=cancel_token)

    monkeypatch.setattr(bswap, "verify_restored_tree", slow_verify)
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def start() -> None:
        try:
            barrier.wait(timeout=5)
            _open(settings)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert all(not thread.is_alive() for thread in threads)
    assert not errors
    assert calls["count"] >= 1
    _assert_tree(data_dir, new_dump, new_files)
    assert not prepared.exists()
    assert not bswap.restore_marker_path(data_dir).exists()


def test_apply_and_cancel_and_expiry_wait_for_another_process(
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
    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    now = bswap._utc_now()
    marker = {
        "version": 1,
        "state": "ready",
        "prepared_name": prepared.name,
        "destination_id": str(dest["id"]),
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": now.isoformat(),
        "error": None,
    }
    bswap.save_restore_marker(data_dir, marker)
    monkeypatch.setattr(bswap, "RUN_LOCK_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(bswap, "SHARED_LOCK_WAIT_SECONDS", 0.1)
    script = tmp_path / "hold_run.py"
    script.write_text(
        "import sys, time\n"
        f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
        "from backend.backup_restic import RunLock\n"
        f"lock = RunLock({str(data_dir)!r} if False else {str(data_dir)!r})\n"
        "lock.__enter__()\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line == "LOCKED", proc.stderr.read() if proc.stderr else ""
        with TestClient(create_app(settings)) as client:
            assert (
                client.post(
                    "/api/auth/login", json={"passphrase": PASSPHRASE}
                ).status_code
                == 200
            )
            apply = client.post("/api/backups/restore/apply")
            assert apply.status_code == 409
            cancel = client.post("/api/backups/restore/cancel")
            assert cancel.status_code == 409
            assert bswap.load_restore_marker(data_dir)["state"] == "ready"
            assert prepared.exists()
            assert (
                bswap.expire_ready_restore(settings, now=now.replace(year=now.year + 1))
                is False
            )
            assert bswap.load_restore_marker(data_dir)["state"] == "ready"
            assert prepared.exists()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    assert bswap.expire_ready_restore(settings, now=now.replace(year=now.year + 1))
    assert not prepared.exists()
    assert not bswap.restore_marker_path(data_dir).exists()


def _prepare_api_setup(tmp_path: Path, monkeypatch):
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
    return settings, data_dir, dest


def test_cancel_while_preparing_keeps_running_until_thread_ends(
    tmp_path: Path, monkeypatch
) -> None:
    settings, data_dir, dest = _prepare_api_setup(tmp_path, monkeypatch)
    snapshot_id = "a" * 64
    monkeypatch.setattr(
        bswap,
        "fetch_snapshots",
        lambda *a, **k: [
            {
                "id": snapshot_id,
                "time": "2025-01-01T00:00:00Z",
                "tags": ["kindesk", "members-1", "documents-0"],
            }
        ],
    )
    started = threading.Event()
    release = threading.Event()

    def slow_restore(_settings, _dest, _sid, target, *, cancel_token=None):
        started.set()
        assert release.wait(timeout=5)
        return {"format": 1, "db": {}, "files": []}

    monkeypatch.setattr(bswap, "restore_into_directory", slow_restore)
    with TestClient(create_app(settings)) as client:
        assert (
            client.post("/api/auth/login", json={"passphrase": PASSPHRASE}).status_code
            == 200
        )
        prep = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": snapshot_id,
                "passphrase": PASSPHRASE,
            },
        )
        assert prep.status_code == 202
        assert started.wait(timeout=3)
        cancelled = client.post("/api/backups/restore/cancel")
        assert cancelled.status_code == 200
        body = client.get("/api/backups").json()
        assert body["restore"]["state"] == "preparing"
        assert body["running"] == {"destination_id": dest["id"], "action": "restore"}
        assert not bswap.restore_marker_path(data_dir).exists()
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            body = client.get("/api/backups").json()
            if body["running"] is None:
                break
            time.sleep(0.02)
        assert body["running"] is None
        assert body["restore"]["state"] == "none"
        assert body["restore"]["error"] is None
        assert not bswap.restore_marker_path(data_dir).exists()
        assert not list(data_dir.glob("restore-ready-*"))


def test_cancel_at_ready_write_leaves_nothing_ready(tmp_path: Path, monkeypatch) -> None:
    settings, data_dir, dest = _prepare_api_setup(tmp_path, monkeypatch)
    snapshot_id = "a" * 64
    monkeypatch.setattr(
        bswap,
        "fetch_snapshots",
        lambda *a, **k: [
            {
                "id": snapshot_id,
                "time": "2025-01-01T00:00:00Z",
                "tags": ["kindesk", "members-1", "documents-0"],
            }
        ],
    )

    def quick_restore(_settings, _dest, _sid, target, *, cancel_token=None):
        return {"format": 1, "db": {}, "files": []}

    monkeypatch.setattr(bswap, "restore_into_directory", quick_restore)
    real_save = bswap.save_restore_marker

    def save_and_cancel(data_dir_arg, marker_arg):
        if isinstance(marker_arg, dict) and marker_arg.get("state") == "ready":
            scheduler = app.state.backup_scheduler
            if scheduler is not None:
                scheduler.request_cancel_restore_prepare()
        return real_save(data_dir_arg, marker_arg)

    app = create_app(settings)
    with TestClient(app) as client:
        assert (
            client.post("/api/auth/login", json={"passphrase": PASSPHRASE}).status_code
            == 200
        )
        monkeypatch.setattr(bswap, "save_restore_marker", save_and_cancel)
        prep = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": snapshot_id,
                "passphrase": PASSPHRASE,
            },
        )
        assert prep.status_code == 202
        deadline = time.monotonic() + 5
        body = client.get("/api/backups").json()
        while time.monotonic() < deadline:
            body = client.get("/api/backups").json()
            if body["running"] is None:
                break
            time.sleep(0.02)
        assert body["running"] is None
        assert body["restore"]["state"] == "none"
        assert body["restore"]["error"] is None
        assert not bswap.restore_marker_path(data_dir).exists()
        assert not list(data_dir.glob("restore-ready-*"))


@REQUIRES_RESTIC
@pytest.mark.parametrize("way", ["cli", "manual"])
def test_refused_start_is_resolved_by_each_message_way(tmp_path: Path, way: str) -> None:
    settings, _dest, _repo, _key = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    data_dir = Path(settings.data_dir)
    sup.add_member(data_dir, "Old Member")
    (data_dir / "files" / "member").mkdir(parents=True, mode=0o700)
    os.chmod(data_dir / "files" / "member", 0o700)
    (data_dir / "files" / "member" / "note.txt").write_text(
        "synthetic old note", encoding="utf-8"
    )
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    old_files = sup.hash_tree(data_dir / "files")
    assert be.run_backup_pass(settings)[0]["ok"] is True

    before = data_dir / "before-restore-20250101T000000"
    before.mkdir(mode=0o700)
    old_meta: dict[str, bytes] = {}
    for name in ("kindesk.db", "kindesk.db-wal", "kindesk.db-shm", "files"):
        source = data_dir / name
        if not os.path.lexists(source):
            continue
        if source.is_file():
            old_meta[name] = source.read_bytes()
        os.replace(source, before / name)
    marker_path = bswap.restore_marker_path(data_dir)
    marker_path.write_text(
        json.dumps({"state": "bogus", "before_name": before.name}),
        encoding="utf-8",
    )
    with pytest.raises(bswap.RestoreStartupRefused) as exc:
        bswap.open_vault_for_server(settings)
    message = str(exc.value)
    assert str(data_dir) in message
    assert str(before) in message
    assert "terminal" in message and "by hand" in message
    assert "backup/restore.json" in message
    match = re.search(r"terminal: (.+?); or \(2\)", message)
    assert match is not None
    command = shlex.split(match.group(1))

    if way == "cli":
        # The message names the documented venv; CI installs without one.
        assert command[0] == ".venv/bin/python"
        command[0] = sys.executable
        env = dict(os.environ)
        env.update(
            {
                "KINDESK_DATA_DIR": str(data_dir),
                "KINDESK_AUTH_PASSPHRASE": "synthetic-test-passphrase",
                "KINDESK_DISABLE_DOTENV": "true",
                "KINDESK_LOGOS_MODE": "false",
                "KINDESK_CHAT_FALLBACK_LLM_URL": "",
            }
        )
        proc = subprocess.run(
            command,
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not marker_path.exists()
        assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
        assert sup.hash_tree(data_dir / "files") == old_files
        # The old before-restore folder was never touched.
        assert (before / "kindesk.db").exists()
    else:
        for name in ("kindesk.db", "kindesk.db-wal", "kindesk.db-shm", "files"):
            source = before / name
            if os.path.lexists(source):
                os.replace(source, data_dir / name)
        marker_path.unlink()
        _open(settings)
        assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
        assert sup.hash_tree(data_dir / "files") == old_files
        for name, value in old_meta.items():
            assert (data_dir / name).read_bytes() == value


@pytest.mark.parametrize("failure_point", ["before_mkdir", "journal_save"])
def test_cli_restore_onto_empty_vault_failing_before_journal(
    tmp_path: Path, monkeypatch, failure_point: str
) -> None:
    _settings, data_dir, source, _old_dump, _new_dump = _seed_cli(tmp_path, monkeypatch)
    _patch_cli_fake(monkeypatch, source)
    for name in ("kindesk.db", "kindesk.db-wal", "kindesk.db-shm"):
        (data_dir / name).unlink(missing_ok=True)
    shutil.rmtree(data_dir / "files", ignore_errors=True)
    if failure_point == "before_mkdir":
        real_mkdir = os.mkdir
        failed = {"done": False}

        def fail_mkdir(path, *args, **kwargs):
            if (
                not failed["done"]
                and Path(path).name.startswith("before-restore-")
            ):
                failed["done"] = True
                raise OSError(28, "No space left on device")
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(bswap.os, "mkdir", fail_mkdir)
    else:
        def fail_save(_data_dir, marker):
            if isinstance(marker, dict) and marker.get("state") == "swapping":
                raise OSError(28, "No space left on device")
            return None

        monkeypatch.setattr(bswap, "save_restore_marker", fail_save)
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 1
    assert not (data_dir / "kindesk.db").exists()
    assert not (data_dir / "files").exists()
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not list(data_dir.glob("before-restore-*"))
    assert not list(data_dir.glob(".restore-*"))


_PRE_COMMIT_POINTS = [
    "before_mkdir",
    "journal_save",
    "move_0",
    "move_1",
    "move_2",
    "move_3",
    "move_4",
    "move_5",
    "commit_unlink",
]
_POST_COMMIT_POINTS = ["remove_prepared", "fingerprints", "result"]
WRITE_POINTS = _PRE_COMMIT_POINTS + _POST_COMMIT_POINTS


def _inject_write_failure(point: str, data_dir: Path, monkeypatch) -> None:
    if point == "before_mkdir":
        real_mkdir = os.mkdir
        failed = {"done": False}

        def fail_mkdir(path, *args, **kwargs):
            if (
                not failed["done"]
                and Path(path).name.startswith("before-restore-")
            ):
                failed["done"] = True
                raise OSError(28, "No space left on device")
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(bswap.os, "mkdir", fail_mkdir)
    elif point == "journal_save":
        real_save = bswap.save_restore_marker
        failed = {"done": False}

        def fail_save(data_dir_arg, marker):
            if (
                not failed["done"]
                and isinstance(marker, dict)
                and marker.get("state") == "swapping"
            ):
                failed["done"] = True
                raise OSError(28, "No space left on device")
            return real_save(data_dir_arg, marker)

        monkeypatch.setattr(bswap, "save_restore_marker", fail_save)
    elif point.startswith("move_"):
        target = int(point.split("_", 1)[1])
        real_move = bswap._move
        calls = {"count": 0}

        def fail_move(src, dst):
            index = calls["count"]
            calls["count"] += 1
            if index == target:
                raise OSError(28, "No space left on device")
            return real_move(src, dst)

        monkeypatch.setattr(bswap, "_move", fail_move)
    elif point == "commit_unlink":
        real_unlink = os.unlink
        marker_path = bswap.restore_marker_path(data_dir)
        failed = {"done": False}

        def fail_unlink(path, *args, **kwargs):
            if not failed["done"] and Path(path) == marker_path:
                failed["done"] = True
                raise OSError(28, "No space left on device")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(bswap.os, "unlink", fail_unlink)
    elif point == "remove_prepared":
        real_remove = bswap._remove_entry
        failed = {"done": False}

        def fail_remove(path):
            if not failed["done"]:
                failed["done"] = True
                raise OSError(28, "No space left on device")
            return real_remove(path)

        monkeypatch.setattr(bswap, "_remove_entry", fail_remove)
    elif point == "fingerprints":
        real_save = bc.save_state
        failed = {"done": False}

        def fail_state(data_dir_arg, state):
            if not failed["done"]:
                failed["done"] = True
                raise OSError(28, "No space left on device")
            return real_save(data_dir_arg, state)

        monkeypatch.setattr(bswap.cfg, "save_state", fail_state)
    elif point == "result":
        real_write = bvault.write_private_bytes
        failed = {"done": False}

        def fail_write(path, payload):
            if (
                not failed["done"]
                and Path(path).name == "restore-result.json"
            ):
                failed["done"] = True
                raise OSError(28, "No space left on device")
            return real_write(path, payload)

        monkeypatch.setattr(bswap.vault, "write_private_bytes", fail_write)


def _seed_fingerprint(data_dir: Path) -> None:
    state = bc.empty_state()
    state["destinations"]["d1"] = {"fingerprint": "old-fingerprint"}
    bc.save_state(data_dir, state)


def _assert_old_after_failed_swap(
    data_dir: Path,
    old_dump: dict,
    old_files: dict,
    old_meta: dict[str, bytes],
) -> None:
    for name, value in old_meta.items():
        assert (data_dir / name).read_bytes() == value
    _assert_tree(data_dir, old_dump, old_files)
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not list(data_dir.glob("restore-ready-*"))
    assert not list(data_dir.glob(".restore-*"))
    assert not list(data_dir.glob("before-restore-*"))


def _assert_new_after_commit_failure(
    data_dir: Path, old_dump: dict, new_dump: dict, new_files: dict
) -> None:
    _assert_tree(data_dir, new_dump, new_files)
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not list(data_dir.glob("restore-ready-*"))
    assert not list(data_dir.glob(".restore-*"))
    copies = [
        path
        for path in data_dir.glob("before-restore-*")
        if (path / "kindesk.db").is_file()
    ]
    assert copies
    assert any(
        canonical_db_dump(path / "kindesk.db") == old_dump for path in copies
    )


@pytest.mark.parametrize("point", WRITE_POINTS)
def test_full_disk_at_every_write_for_start(
    tmp_path: Path, monkeypatch, point: str
) -> None:
    (
        data_dir,
        _prepared,
        _marker,
        old_dump,
        old_files,
        old_meta,
        new_dump,
        new_files,
        settings,
    ) = _fixture(tmp_path)
    _seed_fingerprint(data_dir)
    _inject_write_failure(point, data_dir, monkeypatch)
    _open(settings)
    if point in _PRE_COMMIT_POINTS:
        _assert_old_after_failed_swap(data_dir, old_dump, old_files, old_meta)
    else:
        _assert_new_after_commit_failure(data_dir, old_dump, new_dump, new_files)


@pytest.mark.parametrize("point", WRITE_POINTS)
def test_full_disk_at_every_write_for_cli(
    tmp_path: Path, monkeypatch, point: str
) -> None:
    _settings, data_dir, source, old_dump, new_dump = _seed_cli(tmp_path, monkeypatch)
    # Seed old files/wal from the fixture for exact comparisons.
    old_files = sup.hash_tree(data_dir / "files")
    _patch_cli_fake(monkeypatch, source)
    _seed_fingerprint(data_dir)
    old_meta: dict[str, bytes] = {}
    _inject_write_failure(point, data_dir, monkeypatch)
    rc = cli.main(["restore", "--destination", "USB", "--yes"])
    if point in _PRE_COMMIT_POINTS:
        assert rc == 1
        _assert_old_after_failed_swap(data_dir, old_dump, old_files, old_meta)
    else:
        assert rc == 0
        # CLI source used the *_new_source tree; read expected new files from it.
        _assert_new_after_commit_failure(
            data_dir, old_dump, new_dump, sup.hash_tree(source / "files")
        )


_CRASH_WORKER = r'''
import os, secrets, shutil, signal, sys, time
from pathlib import Path
sys.path.insert(0, os.environ["PROJECT_ROOT"])
from backend import backup_swap as bswap
from backend import vault as bvault

data_dir = Path(os.environ["TEST_DATA_DIR"])
mode = os.environ["MODE"]
kill_at = int(os.environ["KILL_AT"])
kill_after = os.environ["KILL_AFTER"] == "1"
sentinel = Path(os.environ["SENTINEL"])
source = Path(os.environ["NEW_SOURCE"])
marker_path = bswap.restore_marker_path(data_dir)
state = {"count": 0}

real_move = bswap._move
real_save = bswap.save_restore_marker
real_remove = bswap._remove_entry
real_unlink = os.unlink
real_write = bvault.write_private_bytes

def intercept(real, *args, **kwargs):
    state["count"] += 1
    if state["count"] == kill_at and not sentinel.exists():
        winner = False
        try:
            fd = os.open(sentinel, os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            winner = True
        except FileExistsError:
            winner = False
        if winner:
            if not kill_after:
                os.kill(os.getpid(), signal.SIGKILL)
            result = real(*args, **kwargs)
            os.kill(os.getpid(), signal.SIGKILL)
            return result
    return real(*args, **kwargs)

def hooked_move(src, dst):
    return intercept(real_move, src, dst)

def hooked_save(data_dir_arg, marker):
    if isinstance(marker, dict) and marker.get("state") == "swapping":
        return intercept(real_save, data_dir_arg, marker)
    return real_save(data_dir_arg, marker)

def hooked_remove(path):
    return intercept(real_remove, path)

def hooked_unlink(path, *args, **kwargs):
    if Path(path) == marker_path:
        return intercept(real_unlink, path, *args, **kwargs)
    return real_unlink(path, *args, **kwargs)

def hooked_write(path, payload):
    if Path(path).name in ("restore-result.json", "state.json"):
        return intercept(real_write, path, payload)
    return real_write(path, payload)

bswap._move = hooked_move
bswap.save_restore_marker = hooked_save
bswap._remove_entry = hooked_remove
os.unlink = hooked_unlink
bvault.write_private_bytes = hooked_write

class S:
    data_dir = str(data_dir)

def run_server():
    try:
        fd = bswap.open_vault_for_server(S())
        bswap.release_engine_lock(fd)
    except bswap.RestoreStartupRefused:
        pass

def run_cli():
    try:
        engine_fd = bswap.acquire_engine_lock(
            data_dir, shared=False, busy_message="busy"
        )
    except bswap.BackupBusyError:
        return
    lock = bswap.RunLock(data_dir)
    try:
        lock.__enter__()
    except bswap.BackupError:
        bswap.release_engine_lock(engine_fd)
        return
    root = None
    try:
        old_prepared = None
        try:
            with bswap.cfg.data_lock():
                old_marker = bswap.load_restore_marker(data_dir)
                if old_marker is not None:
                    old_prepared = old_marker.get("prepared_name")
        except bswap.BackupError:
            old_prepared = None
        root = data_dir / (".restore-" + secrets.token_hex(8))
        os.mkdir(root, 0o700)
        os.chmod(root, 0o700)
        shutil.copytree(source, root, dirs_exist_ok=True)
        marker = {
            "destination_id": "d1",
            "destination_name": "USB",
            "snapshot_id": "c" * 64,
            "backup_created_at": "2025-01-01T00:00:00+00:00",
            "members": 1,
            "documents": 0,
            "created_at": bswap._iso_utc(),
        }
        before = bswap.apply_prepared(data_dir, root, marker)
        if before is not None and isinstance(old_prepared, str):
            if old_prepared != root.name:
                bswap._remove_prepared_if_safe(data_dir, old_prepared)
    except bswap.BackupError:
        pass
    finally:
        try:
            if root is not None and os.path.lexists(root):
                shutil.rmtree(root)
        except OSError:
            pass
        lock.__exit__(None, None, None)
        bswap.release_engine_lock(engine_fd)

if mode == "server":
    run_server()
else:
    run_cli()
'''


def test_random_crash_rounds_keep_old_or_restored_vault(
    tmp_path: Path, monkeypatch
) -> None:
    script = tmp_path / "crash_worker.py"
    script.write_text(_CRASH_WORKER, encoding="utf-8")
    seeds = [11, 23, 37, 41, 53, 67]
    for round_index, seed in enumerate(seeds):
        rng = __import__("random").Random(seed)
        round_dir = tmp_path / f"round-{round_index}"
        round_dir.mkdir()
        data_dir, _prepared, _marker, old_dump, old_files, _meta, new_dump, new_files, settings = (
            _fixture(round_dir)
        )
        source = round_dir / "vault-new-source"
        sentinel = round_dir / "killed.flag"
        order = ["server1", "cli", "server2"]
        rng.shuffle(order)
        procs = []
        for label in order:
            mode = "cli" if label == "cli" else "server"
            env = dict(os.environ)
            env.update(
                {
                    "PROJECT_ROOT": str(PROJECT_ROOT),
                    "TEST_DATA_DIR": str(data_dir),
                    "MODE": mode,
                    "KILL_AT": str(rng.randint(1, 3)),
                    "KILL_AFTER": "1" if rng.choice([True, False]) else "0",
                    "SENTINEL": str(sentinel),
                    "NEW_SOURCE": str(source),
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
            )
            procs.append(
                subprocess.Popen(
                    [sys.executable, str(script)],
                    cwd=str(PROJECT_ROOT),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
        for proc in procs:
            out, err = proc.communicate(timeout=20)
            assert proc.returncode in (0, -9), (proc.returncode, out, err)
        assert sentinel.exists(), f"no process was killed in seed {seed}"
        _open(settings)
        db_path = data_dir / "kindesk.db"
        assert db_path.exists()
        if canonical_db_dump(db_path) == old_dump:
            _assert_tree(data_dir, old_dump, old_files)
        else:
            _assert_tree(data_dir, new_dump, new_files)
            copies = list(data_dir.glob("before-restore-*"))
            assert copies, f"old data missing after seed {seed}"
            db_copies = [
                path
                for path in copies
                if (path / "kindesk.db").is_file()
                and canonical_db_dump(path / "kindesk.db") == old_dump
            ]
            file_copies = [
                path
                for path in copies
                if (path / "files").is_dir()
                and sup.hash_tree(path / "files") == old_files
            ]
            assert db_copies, f"old database missing after seed {seed}"
            assert file_copies, f"old files missing after seed {seed}"


def test_legacy_preparing_marker_is_nothing_pending(tmp_path: Path) -> None:
    data_dir, prepared, _marker, old_dump, old_files, _om, _nd, _nf, settings = (
        _fixture(tmp_path, with_wal=False)
    )
    bswap.delete_restore_marker(data_dir)
    marker_path = bswap.restore_marker_path(data_dir)
    marker_path.write_text(
        json.dumps(
            {
                "version": 1,
                "state": "preparing",
                "prepared_name": prepared.name,
                "created_at": bswap._iso_utc(),
            }
        ),
        encoding="utf-8",
    )
    assert bswap.load_restore_marker(data_dir) is None
    _open(settings)
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert not marker_path.exists()


def test_cli_restore_works_with_unrecoverable_swapping_marker(
    tmp_path: Path, monkeypatch
) -> None:
    _settings, data_dir, source, old_dump, new_dump = _seed_cli(tmp_path, monkeypatch)
    _patch_cli_fake(monkeypatch, source)
    # Move the live vault aside into an existing before-restore copy.
    old_files = sup.hash_tree(data_dir / "files")
    existing = data_dir / "before-restore-20250101T000000"
    existing.mkdir(mode=0o700)
    for name in ("kindesk.db", "kindesk.db-wal", "kindesk.db-shm", "files"):
        src = data_dir / name
        if os.path.lexists(src):
            os.replace(src, existing / name)
    # A swapping marker whose named before folder has no database cannot recover.
    empty_before = data_dir / "before-restore-20250102T000000"
    empty_before.mkdir(mode=0o700)
    bswap.restore_marker_path(data_dir).write_text(
        json.dumps(
            {
                "version": 1,
                "state": "swapping",
                "prepared_name": ".restore-1111111111111111",
                "before_name": empty_before.name,
                "old_existed": {
                    "kindesk.db": True,
                    "kindesk.db-wal": False,
                    "kindesk.db-shm": False,
                    "files": True,
                },
                "destination_name": "USB",
                "snapshot_id": "a" * 64,
                "backup_created_at": None,
                "members": None,
                "documents": None,
                "created_at": bswap._iso_utc(),
                "error": None,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(bswap.RestoreStartupRefused):
        bswap.open_vault_for_server(
            type("S", (), {"data_dir": str(data_dir)})()
        )
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 0
    # The old before copy was never touched.
    assert canonical_db_dump(existing / "kindesk.db") == old_dump
    assert sup.hash_tree(existing / "files") == old_files
    assert canonical_db_dump(data_dir / "kindesk.db") == new_dump
    assert sup.hash_tree(data_dir / "files") == sup.hash_tree(source / "files")
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not list(data_dir.glob(".restore-*"))


def test_shared_lock_wait_times_out_with_clear_refusal(
    tmp_path: Path, monkeypatch
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    monkeypatch.setattr(bswap, "SHARED_LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(bswap, "POLL_SECONDS", 0.01)
    fd = bswap.acquire_engine_lock(data_dir, shared=False, busy_message="busy")
    try:
        with pytest.raises(bswap.RestoreStartupRefused) as exc:
            bswap.open_vault_for_server(settings)
    finally:
        bswap.release_engine_lock(fd)
    message = str(exc.value)
    assert "Another KinDesk process" in message
    assert "timed out" in message


def test_classify_swapping_with_empty_recovery_plan_is_waiting(
    tmp_path: Path,
) -> None:
    data_dir, prepared, marker, old_dump, old_files, old_meta, _nd, _nf, settings = (
        _fixture(tmp_path)
    )
    marker = dict(marker)
    marker["state"] = "swapping"
    marker["before_name"] = "before-restore-20250101T000000"
    marker["old_existed"] = {
        "kindesk.db": True,
        "kindesk.db-wal": True,
        "kindesk.db-shm": True,
        "files": True,
    }
    bswap.save_restore_marker(data_dir, marker)
    assert bswap.classify(data_dir) == bswap.PENDING_WAITING
    _open(settings)
    for name, value in old_meta.items():
        assert (data_dir / name).read_bytes() == value
    _assert_tree(data_dir, old_dump, old_files)
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not prepared.exists()


def test_swapping_after_skip_is_never_skipped(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir, prepared, marker, old_dump, old_files, old_meta, _nd, _nf, settings = (
        _fixture(tmp_path)
    )
    monkeypatch.setattr(bswap, "EXCLUSIVE_BUSY_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(bswap, "POLL_SECONDS", 0.01)
    real_acquire = bswap.acquire_engine_lock
    real_shared_wait = bswap._wait_for_shared_lock
    real_move = os.replace
    calls = {"shared": 0, "exclusive_busy": 0, "crashed": False}

    def acquire(data_dir_arg, *, shared, busy_message):
        if not shared:
            calls["exclusive_busy"] += 1
            if calls["exclusive_busy"] == 1:
                raise bswap.BackupBusyError("busy")
        return real_acquire(data_dir_arg, shared=shared, busy_message=busy_message)

    def wait_shared(data_dir_arg, deadline):
        calls["shared"] += 1
        if calls["shared"] == 2 and not calls["crashed"]:
            calls["crashed"] = True
            moves = {"count": 0}

            def crash_move(src, dst):
                index = moves["count"]
                moves["count"] += 1
                real_move(src, dst)
                if index == 4:
                    raise RuntimeError("CLI crashed with new db present and files missing")

            with pytest.raises(bswap.SwapFailed):
                bswap._write_journal_and_swap(
                    data_dir_arg, prepared, marker, move=crash_move
                )
            assert (data_dir_arg / "kindesk.db").exists()
            assert not (data_dir_arg / "files").exists()
            assert bswap.classify(data_dir_arg) == bswap.PENDING_SWAPPING
        return real_shared_wait(data_dir_arg, deadline)

    monkeypatch.setattr(bswap, "acquire_engine_lock", acquire)
    monkeypatch.setattr(bswap, "_wait_for_shared_lock", wait_shared)
    _open(settings)
    assert calls["crashed"] is True
    for name, value in old_meta.items():
        assert (data_dir / name).read_bytes() == value
    _assert_tree(data_dir, old_dump, old_files)
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not prepared.exists()
    assert not list(data_dir.glob("before-restore-*"))


def test_cli_recovers_swapping_first_and_prints_complete_old_folder(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _settings, data_dir, source, old_dump, new_dump = _seed_cli(tmp_path, monkeypatch)
    _patch_cli_fake(monkeypatch, source)
    old_files = sup.hash_tree(data_dir / "files")
    prepared = data_dir / ".restore-1111111111111111"
    shutil.copytree(source, prepared)
    os.chmod(prepared, 0o700)
    marker = {
        "version": 1,
        "state": "confirmed",
        "destination_id": "d1",
        "destination_name": "USB",
        "snapshot_id": "b" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": bswap._iso_utc(),
    }
    real_move = os.replace

    def crash_move(src, dst):
        real_move(src, dst)
        if (
            Path(dst) == data_dir / "kindesk.db"
            and ".restore-" in Path(src).parent.name
        ):
            raise RuntimeError("crash with new db present and files missing")

    with pytest.raises(bswap.SwapFailed):
        bswap._write_journal_and_swap(data_dir, prepared, marker, move=crash_move)
    assert (data_dir / "kindesk.db").exists()
    assert not (data_dir / "files").exists()
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 0
    out = capsys.readouterr().out
    match = re.search(
        r"The previous vault data is in (.+?) and can be deleted later\.", out
    )
    assert match is not None, out
    printed = Path(match.group(1))
    before_dirs = list(data_dir.glob("before-restore-*"))
    assert len(before_dirs) == 1
    assert before_dirs[0] == printed
    assert canonical_db_dump(printed / "kindesk.db") == old_dump
    assert sup.hash_tree(printed / "files") == old_files
    assert canonical_db_dump(data_dir / "kindesk.db") == new_dump
    assert sup.hash_tree(data_dir / "files") == sup.hash_tree(source / "files")
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not list(data_dir.glob(".restore-*"))
