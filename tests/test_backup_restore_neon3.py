"""Regression tests for the final restore review fixes."""
from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup_cli as cli
from backend import backup_config as bc
from backend import backup_swap as bswap
from backend.backup import canonical_db_dump
from backend.config import Settings
from backend.main import create_app
from tests import backup_support as sup
from tests.test_backup_restore_redesign import (
    PASSPHRASE,
    _fixture,
    _open,
    _patch_cli_fake,
    _prepare_api_setup,
    _seed_cli,
)

OLD_NAMES = ("kindesk.db", "kindesk.db-wal", "kindesk.db-shm", "files")


def _marker_bytes(data_dir: Path) -> bytes:
    return bswap.restore_marker_path(data_dir).read_bytes()


def _old_bytes_marker(data_dir: Path, state: str = "swapping") -> bytes:
    old_existed = {name: os.path.lexists(data_dir / name) for name in OLD_NAMES}
    marker = {
        "version": 1,
        "state": state,
        "prepared_name": ".restore-1111111111111111",
        "before_name": "before-restore-20250101T000000",
        "old_existed": old_existed,
        "destination_id": "d1",
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": bswap._iso_utc(),
        "error": None,
    }
    return json.dumps(marker, sort_keys=True, indent=2).encode("utf-8")


@pytest.mark.parametrize("damaged", [True, False])
def test_cli_failure_before_journal_keeps_old_marker_bytes(
    tmp_path: Path, monkeypatch, damaged: bool
) -> None:
    _settings, data_dir, source, old_dump, _new_dump = _seed_cli(tmp_path, monkeypatch)
    _patch_cli_fake(monkeypatch, source)
    marker_path = bswap.restore_marker_path(data_dir)
    old_bytes = (
        b'{"state": "swapping", broken\n'
        if damaged
        else _old_bytes_marker(data_dir)
    )
    marker_path.write_bytes(old_bytes)

    def fail_verify(_root):
        raise bswap.BackupError("The restored backup failed verification.")

    monkeypatch.setattr(bswap, "verify_restored_tree", fail_verify)
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 1
    assert marker_path.read_bytes() == old_bytes
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump


def test_save_marker_failure_restores_old_bytes(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir = tmp_path / "vault"
    sup.ready_key(data_dir)
    marker_path = bswap.restore_marker_path(data_dir)
    old_bytes = b'{"state": "swapping", old: true}\n'
    marker_path.write_bytes(old_bytes)
    real_fsync_file = bswap._fsync_file

    def fail_marker_fsync(path):
        if Path(path) == marker_path:
            raise OSError(errno.EIO, "Input/output error")
        return real_fsync_file(path)

    monkeypatch.setattr(bswap, "_fsync_file", fail_marker_fsync)
    with pytest.raises(OSError):
        bswap.save_restore_marker(
            data_dir,
            {
                "version": 1,
                "state": "ready",
                "prepared_name": "restore-ready-0123456789abcdef",
                "created_at": bswap._iso_utc(),
            },
        )
    assert marker_path.read_bytes() == old_bytes


def test_classify_refuses_missing_files_when_before_copy_has_files(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "vault"
    sup.settings(tmp_path)
    (data_dir / "files").rename(tmp_path / "old-data-files")
    before = data_dir / "before-restore-20250101T000000"
    before.mkdir(mode=0o700)
    (before / "files").mkdir(mode=0o700)
    with pytest.raises(bswap.RestoreStartupRefused):
        bswap.classify(data_dir)
    assert bswap._missing_files_with_old_copy(data_dir) is True


@pytest.mark.parametrize(
    "func", ["plan", "recover", "write", "classify", "missing_db", "before_db"]
)
def test_chmod_000_before_folder_fails_closed(
    tmp_path: Path, func: str
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can read chmod 000 folders")
    if func in ("write", "missing_db", "before_db"):
        if func == "write":
            data_dir, prepared, marker, *_rest = _fixture(tmp_path)
            before = data_dir / "before-restore-20250101T000000"
        else:
            data_dir = tmp_path / "vault"
            sup.settings(tmp_path)
            prepared = data_dir / "restore-ready-0123456789abcdef"
            marker = {
                "destination_id": "d1",
                "snapshot_id": "a" * 64,
                "created_at": bswap._iso_utc(),
            }
            before = data_dir / "before-restore-20250101T000000"
        before.mkdir(mode=0o700)
        if func in ("missing_db", "before_db"):
            (before / "kindesk.db").write_bytes(b"old")
        if func in ("write", "missing_db"):
            for name in ("kindesk.db", "kindesk.db-wal", "kindesk.db-shm", "files"):
                path = data_dir / name
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
        os.chmod(before, 0)
        try:
            if func == "write":
                with pytest.raises(OSError):
                    bswap._write_journal_and_swap(data_dir, prepared, marker)
            elif func == "missing_db":
                with pytest.raises(OSError):
                    bswap._missing_db_with_old_copy(data_dir)
            else:
                with pytest.raises(OSError):
                    bswap._before_dir_with_db(data_dir)
        finally:
            os.chmod(before, 0o700)
        return

    data_dir, _prepared, marker, _od, _of, _om, _nd, _nf, _s = _fixture(tmp_path)
    before = data_dir / "before-restore-20250101T000000"
    before.mkdir(mode=0o700)
    marker = dict(marker)
    marker["state"] = "swapping"
    marker["before_name"] = before.name
    marker["old_existed"] = {name: True for name in OLD_NAMES}
    bswap.save_restore_marker(data_dir, marker)
    if func == "classify":
        (data_dir / "kindesk.db").unlink()
    os.chmod(before, 0)
    try:
        if func == "plan":
            with pytest.raises(bswap.RestoreRecoveryError):
                bswap._plan_recovery(data_dir, marker)
        elif func == "recover":
            with pytest.raises(bswap.RestoreRecoveryError):
                bswap.recover_swap_journal(data_dir, marker)
        else:
            with pytest.raises(bswap.RestoreStartupRefused):
                bswap.classify(data_dir)
    finally:
        os.chmod(before, 0o700)


@pytest.mark.parametrize(
    "func", ["plan", "recover", "write", "classify", "missing_db", "before_db"]
)
def test_eio_on_one_lstat_fails_closed(
    tmp_path: Path, monkeypatch, func: str
) -> None:
    real_lstat = os.lstat
    if func in ("write", "missing_db", "before_db"):
        if func == "write":
            data_dir, prepared, marker, *_rest = _fixture(tmp_path)
            target = data_dir / "kindesk.db"
        else:
            data_dir = tmp_path / "vault"
            sup.settings(tmp_path)
            if func == "before_db":
                before = data_dir / "before-restore-20250101T000000"
                before.mkdir(mode=0o700)
                (before / "kindesk.db").write_bytes(b"old")
                target = before / "kindesk.db"
            else:
                target = data_dir / "kindesk.db"
            prepared = data_dir / "restore-ready-0123456789abcdef"
            marker = {
                "destination_id": "d1",
                "snapshot_id": "a" * 64,
                "created_at": bswap._iso_utc(),
            }
    else:
        data_dir, _prepared, marker, _od, _of, _om, _nd, _nf, _s = _fixture(tmp_path)
        before = data_dir / "before-restore-20250101T000000"
        before.mkdir(mode=0o700)
        marker = dict(marker)
        marker["state"] = "swapping"
        marker["before_name"] = before.name
        marker["old_existed"] = {name: True for name in OLD_NAMES}
        bswap.save_restore_marker(data_dir, marker)
        target = data_dir / "kindesk.db"

    def fail_one(path, *args, **kwargs):
        if Path(path) == target:
            raise OSError(errno.EIO, "Input/output error")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fail_one)
    if func == "plan":
        with pytest.raises(bswap.RestoreRecoveryError):
            bswap._plan_recovery(data_dir, marker)
    elif func == "recover":
        with pytest.raises(bswap.RestoreRecoveryError):
            bswap.recover_swap_journal(data_dir, marker)
    elif func == "write":
        old_marker = _marker_bytes(data_dir) if bswap.restore_marker_path(data_dir).exists() else None
        with pytest.raises(OSError):
            bswap._write_journal_and_swap(data_dir, prepared, marker)
        if old_marker is not None:
            assert _marker_bytes(data_dir) == old_marker
    elif func == "classify":
        with pytest.raises(bswap.RestoreStartupRefused):
            bswap.classify(data_dir)
    elif func == "missing_db":
        with pytest.raises(OSError):
            bswap._missing_db_with_old_copy(data_dir)
    else:
        with pytest.raises(OSError):
            bswap._before_dir_with_db(data_dir)


def test_healthy_vault_with_unreadable_old_copy_is_not_refused(
    tmp_path: Path,
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    before = data_dir / "before-restore-20250101T000000"
    before.mkdir(mode=0o700)
    (before / "kindesk.db").write_bytes(b"old")
    (before / "files").mkdir()
    if os.geteuid() != 0:
        os.chmod(before, 0)
    try:
        assert bswap.classify(data_dir) == bswap.PENDING_NONE
        _open(settings)
    finally:
        if os.geteuid() != 0:
            os.chmod(before, 0o700)


def test_bad_passphrase_fails_before_touching_vault(tmp_path: Path) -> None:
    data_dir = tmp_path / "brand-new-vault"
    settings = Settings(
        data_dir=str(data_dir),
        auth_passphrase="short",
        auth_disabled=False,
        cookie_secure=False,
        session_secret="synthetic-session-secret",
        disable_dotenv=True,
        chat_fallback_llm_url="",
        primary_llm_url="http://127.0.0.1:1/v1",
        secondary_llm_url="http://127.0.0.1:1/v1",
        fallback_llm_url="http://127.0.0.1:1/v1",
    )
    with pytest.raises(RuntimeError):
        with TestClient(create_app(settings)):
            pass
    assert not data_dir.exists()


def test_apply_returns_409_while_restore_is_preparing(
    tmp_path: Path, monkeypatch
) -> None:
    settings, data_dir, dest = _prepare_api_setup(tmp_path, monkeypatch)
    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    started = threading.Event()
    release = threading.Event()

    def fake_prepare(_settings, dest_id, snapshot_id, _token, lock):
        marker = {
            "version": 1,
            "state": "ready",
            "prepared_name": prepared.name,
            "destination_id": dest_id,
            "destination_name": "USB",
            "snapshot_id": snapshot_id,
            "backup_created_at": None,
            "members": None,
            "documents": None,
            "created_at": bswap._iso_utc(),
            "error": None,
        }
        with bswap.cfg.data_lock():
            bswap.save_restore_marker(data_dir, marker)
        lock.__exit__(None, None, None)
        started.set()
        assert release.wait(timeout=5)
        return marker

    monkeypatch.setattr(bswap, "prepare_restore", fake_prepare)
    with TestClient(create_app(settings)) as client:
        assert (
            client.post("/api/auth/login", json={"passphrase": PASSPHRASE}).status_code
            == 200
        )
        prep = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": "a" * 64,
                "passphrase": PASSPHRASE,
            },
        )
        assert prep.status_code == 202
        assert started.wait(timeout=3)
        assert client.app.state.backup_scheduler.restore_preparing is True
        apply = client.post("/api/backups/restore/apply")
        assert apply.status_code == 409
        assert bswap.load_restore_marker(data_dir)["state"] == "ready"
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            body = client.get("/api/backups").json()
            if body["running"] is None:
                break
            time.sleep(0.02)


def test_cancel_on_completion_before_lock_release_removes_ready(
    tmp_path: Path, monkeypatch
) -> None:
    settings, data_dir, dest = _prepare_api_setup(tmp_path, monkeypatch)

    def quick_restore(_settings, _dest, _sid, target, *, cancel_token=None):
        return {"format": 1, "db": {}, "files": []}

    monkeypatch.setattr(bswap, "restore_into_directory", quick_restore)
    monkeypatch.setattr(
        bswap,
        "fetch_snapshots",
        lambda *a, **k: [
            {
                "id": "a" * 64,
                "time": "2025-01-01T00:00:00Z",
                "tags": ["kindesk", "members-1", "documents-0"],
            }
        ],
    )
    lock, _destination = bswap.claim_prepare(settings, dest["id"])
    token = bswap.CancelToken()
    real_lock = bswap.cfg.data_lock
    calls = {"exits": 0}

    class LockWrap:
        def __enter__(self):
            self.inner = real_lock()
            return self.inner.__enter__()

        def __exit__(self, *args):
            result = self.inner.__exit__(*args)
            calls["exits"] += 1
            if calls["exits"] == 3:
                token.cancel()
            return result

    monkeypatch.setattr(bswap.cfg, "data_lock", lambda: LockWrap())
    with pytest.raises(bswap.BackupCancelled):
        bswap.prepare_restore(settings, dest["id"], "a" * 64, token, lock)
    assert not bswap.restore_marker_path(data_dir).exists()
    assert not list(data_dir.glob("restore-ready-*"))


def test_ctrl_c_after_unlink_does_not_roll_back(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir, prepared, marker, _od, _of, _om, new_dump, new_files, _s = _fixture(
        tmp_path
    )
    real_fsync_dir = bswap._fsync_dir
    backup = bswap.cfg.backup_dir(data_dir)
    calls = {"backup": 0}

    def interrupt_after_commit(path):
        if Path(path) == backup:
            calls["backup"] += 1
            if calls["backup"] == 3:
                raise KeyboardInterrupt()
        return real_fsync_dir(path)

    monkeypatch.setattr(bswap, "_fsync_dir", interrupt_after_commit)
    with pytest.raises(KeyboardInterrupt):
        bswap.apply_prepared(data_dir, prepared, marker)
    assert canonical_db_dump(data_dir / "kindesk.db") == new_dump
    assert sup.hash_tree(data_dir / "files") == new_files
    assert not bswap.restore_marker_path(data_dir).exists()
    assert list(data_dir.glob("before-restore-*"))


@pytest.mark.parametrize(
    "err_value",
    [
        errno.EINVAL,
        errno.ENOSYS,
        errno.EOPNOTSUPP,
        errno.ENOTSUP,
        errno.EBADF,
    ],
)
def test_fsync_ignores_expected_errnos(tmp_path: Path, monkeypatch, err_value: int) -> None:
    file_path = tmp_path / "file"
    file_path.write_text("x")
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(err_value, "x")))
    bswap._fsync_file(file_path)
    bswap._fsync_dir(tmp_path)


@pytest.mark.parametrize("err_value", [errno.EIO, errno.ENOSPC])
def test_fsync_raises_eio_and_enospc(tmp_path: Path, monkeypatch, err_value: int) -> None:
    file_path = tmp_path / "file"
    file_path.write_text("x")
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(err_value, "x")))
    with pytest.raises(OSError):
        bswap._fsync_file(file_path)
    with pytest.raises(OSError):
        bswap._fsync_dir(tmp_path)


@pytest.mark.parametrize("point", ["prepared", "journal", "moves"])
def test_pre_commit_fsync_error_keeps_old_data(
    tmp_path: Path, monkeypatch, point: str
) -> None:
    data_dir, prepared, marker, old_dump, old_files, _om, _nd, _nf, _s = _fixture(
        tmp_path
    )
    marker_arg = {k: v for k, v in marker.items() if k != "state"}
    old_marker = _marker_bytes(data_dir)
    real_fsync_file = bswap._fsync_file

    def fail_fsync_file(path):
        path = Path(path)
        if point == "prepared" and prepared in path.parents:
            raise OSError(errno.EIO, "Input/output error")
        if point == "journal" and path == bswap.restore_marker_path(data_dir):
            raise OSError(errno.EIO, "Input/output error")
        if point == "moves" and path.parent.name.startswith("before-restore-"):
            raise OSError(errno.EIO, "Input/output error")
        return real_fsync_file(path)

    monkeypatch.setattr(bswap, "_fsync_file", fail_fsync_file)
    result = bswap.apply_prepared(data_dir, prepared, marker_arg)
    assert result is None
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    if point in ("prepared", "journal"):
        assert _marker_bytes(data_dir) == old_marker
    else:
        assert not bswap.restore_marker_path(data_dir).exists()


def test_post_commit_fsync_error_warns_and_keeps_restore(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    data_dir, prepared, marker, _od, _of, _om, new_dump, new_files, _s = _fixture(
        tmp_path
    )
    real_fsync_dir = bswap._fsync_dir
    backup = bswap.cfg.backup_dir(data_dir)
    calls = {"backup": 0}

    def fail_after_commit(path):
        if Path(path) == backup:
            calls["backup"] += 1
            if calls["backup"] == 3:
                raise OSError(errno.EIO, "Input/output error")
        return real_fsync_dir(path)

    monkeypatch.setattr(bswap, "_fsync_dir", fail_after_commit)
    caplog.set_level(logging.WARNING)
    before_dir = bswap.apply_prepared(data_dir, prepared, marker)
    assert before_dir is not None
    assert canonical_db_dump(data_dir / "kindesk.db") == new_dump
    assert sup.hash_tree(data_dir / "files") == new_files
    assert not bswap.restore_marker_path(data_dir).exists()
    assert "could not flush restore marker folder after commit" in caplog.text


def test_recovery_fsync_error_is_best_effort_and_logged(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    data_dir, prepared, marker, old_dump, old_files, _om, _nd, _nf, _s = _fixture(
        tmp_path
    )
    real_move = os.replace
    moves = {"count": 0}

    def crash_first(src, dst):
        real_move(src, dst)
        moves["count"] += 1
        if moves["count"] == 1:
            raise RuntimeError("crash")

    with pytest.raises(bswap.SwapFailed):
        bswap._write_journal_and_swap(data_dir, prepared, marker, move=crash_first)
    journal = bswap.load_restore_marker(data_dir)
    assert journal is not None and journal["state"] == "swapping"

    def fail_fsync(*_args, **_kwargs):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(bswap, "_fsync_file", fail_fsync)
    monkeypatch.setattr(bswap, "_fsync_dir", fail_fsync)
    caplog.set_level(logging.WARNING)
    bswap.recover_swap_journal(data_dir, journal)
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert "could not flush" in caplog.text


def test_new_sidecar_before_new_database_move_fails_and_recovers(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir, prepared, marker, old_dump, old_files, _om, _nd, _nf, _s = _fixture(
        tmp_path, with_wal=False
    )
    for sidecar in ("kindesk.db-wal", "kindesk.db-shm"):
        (data_dir / sidecar).unlink(missing_ok=True)
    real_move = bswap._move

    def move_and_inject_sidecar(src, dst):
        real_move(src, dst)
        if (
            Path(src) == data_dir / "files"
            and Path(dst).parent.name.startswith("before-restore-")
        ):
            (data_dir / "kindesk.db-wal").write_bytes(b"stray-wal")
            (data_dir / "kindesk.db-shm").write_bytes(b"stray-shm")

    monkeypatch.setattr(bswap, "_move", move_and_inject_sidecar)
    result = bswap.apply_prepared(
        data_dir, prepared, {k: v for k, v in marker.items() if k != "state"}
    )
    assert result is None
    assert not (data_dir / "kindesk.db-wal").exists()
    assert not (data_dir / "kindesk.db-shm").exists()
    assert not bswap.restore_marker_path(data_dir).exists()
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files


@pytest.mark.parametrize(
    ("route", "body", "target"),
    [
        ("/api/backups/restore/apply", None, "confirm_restore"),
        ("/api/backups/restore/cancel", None, "cancel_pending_restore"),
        ("/api/backups/restore/dismiss", None, "clear_last_result"),
        (
            "/api/backups/restore/prepare",
            {
                "destination_id": "missing",
                "snapshot_id": "a" * 64,
                "passphrase": PASSPHRASE,
            },
            "claim_prepare",
        ),
    ],
)
def test_restore_endpoints_return_json_on_oserror(
    tmp_path: Path, monkeypatch, route: str, body: dict | None, target: str
) -> None:
    settings = sup.settings(tmp_path)

    def fail_os(*_args, **_kwargs):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(bswap, target, fail_os)
    with TestClient(create_app(settings)) as client:
        assert (
            client.post("/api/auth/login", json={"passphrase": PASSPHRASE}).status_code
            == 200
        )
        response = client.post(route, json=body) if body is not None else client.post(route)
        assert response.status_code == 500, response.text
        payload = response.json()
        assert isinstance(payload.get("detail"), str) and payload["detail"]


def test_open_resets_run_deadline_when_pending_becomes_swapping(
    tmp_path: Path, monkeypatch
) -> None:
    settings = sup.settings(tmp_path)
    fake_clock = {"now": 100.0}

    def monotonic():
        fake_clock["now"] += 0.1
        return fake_clock["now"]

    pending = iter(
        [bswap.PENDING_WAITING, bswap.PENDING_SWAPPING, bswap.PENDING_NONE]
    )
    deadlines: list[float] = []

    class FakeRunLock:
        def __exit__(self, *_args):
            return None

    def wait_run(_data_dir, deadline):
        deadlines.append(deadline)
        if len(deadlines) == 1:
            return None
        return FakeRunLock()

    monkeypatch.setattr(bswap.time, "monotonic", monotonic)
    monkeypatch.setattr(bswap, "_wait_for_shared_lock", lambda *_a: 77)
    monkeypatch.setattr(bswap, "_try_exclusive_lock", lambda *_a: 88)
    monkeypatch.setattr(bswap, "release_engine_lock", lambda *_a: None)
    monkeypatch.setattr(bswap, "classify", lambda _data_dir: next(pending))
    monkeypatch.setattr(bswap, "_wait_for_run_lock", wait_run)
    monkeypatch.setattr(bswap, "resolve_pending", lambda _data_dir: True)
    assert bswap.open_vault_for_server(settings) == 77
    assert len(deadlines) == 2
    assert deadlines[1] > deadlines[0]
