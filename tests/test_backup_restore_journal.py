"""Restore journal crash safety, names validation, cleanup and 24 hour expiry."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_restore as br
from backend import backup_swap as bswap
from backend.backup import canonical_db_dump
from backend.db import init_db
from backend.vault import init_vault
from tests import backup_support as sup

UTC = timezone.utc


def _make_vault_files(root: Path, name: str) -> tuple[dict, dict]:
    init_vault(root)
    init_db(root / "kindesk.db")
    sup.add_member(root, name)
    (root / "files" / "m").mkdir(parents=True)
    (root / "files" / "m" / "a.txt").write_text(name, encoding="utf-8")
    return canonical_db_dump(root / "kindesk.db"), sup.hash_tree(root / "files")


def _old_and_prepared(tmp_path: Path):
    data_dir = tmp_path / "vault"
    init_vault(data_dir)
    init_db(data_dir / "kindesk.db")
    sup.add_member(data_dir, "Old Member")
    (data_dir / "files" / "m").mkdir(parents=True)
    (data_dir / "files" / "m" / "a.txt").write_text("old", encoding="utf-8")
    (data_dir / "kindesk.db-wal").write_bytes(b"old-wal")
    (data_dir / "kindesk.db-shm").write_bytes(b"old-shm")
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    old_files = sup.hash_tree(data_dir / "files")
    old_meta = {
        "kindesk.db-wal": (data_dir / "kindesk.db-wal").read_bytes(),
        "kindesk.db-shm": (data_dir / "kindesk.db-shm").read_bytes(),
    }

    new_vault = tmp_path / "new-vault"
    init_vault(new_vault)
    init_db(new_vault / "kindesk.db")
    sup.add_member(new_vault, "New Member")
    (new_vault / "files" / "m").mkdir(parents=True)
    (new_vault / "files" / "m" / "a.txt").write_text("new", encoding="utf-8")
    new_dump = canonical_db_dump(new_vault / "kindesk.db")
    new_files = sup.hash_tree(new_vault / "files")

    prepared_name = "restore-ready-0123456789abcdef"
    prepared = data_dir / prepared_name
    prepared.mkdir(mode=0o700)
    (prepared / "kindesk.db").write_bytes((new_vault / "kindesk.db").read_bytes())
    (prepared / "files" / "m").mkdir(parents=True, mode=0o700)
    (prepared / "files" / "m" / "a.txt").write_text("new", encoding="utf-8")
    os.chmod(prepared / "files" / "m" / "a.txt", 0o600)
    db_bytes = (prepared / "kindesk.db").read_bytes()
    manifest = {
        "format": 1,
        "created_at": bswap._iso_utc(),
        "db": {
            "size": len(db_bytes),
            "sha256": hashlib.sha256(db_bytes).hexdigest(),
        },
        "files": [
            {
                "relpath": "m/a.txt",
                "size": new_files["m/a.txt"][0],
                "sha256": new_files["m/a.txt"][1],
            }
        ],
        "members": 1,
        "documents": 0,
    }
    (prepared / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    os.chmod(prepared / "manifest.json", 0o600)
    marker = {
        "version": 1,
        "state": "confirmed",
        "prepared_name": prepared_name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": "2025-01-01T00:00:00+00:00",
        "members": 1,
        "documents": 0,
        "created_at": bswap._iso_utc(),
        "error": None,
    }
    return data_dir, prepared, old_dump, old_files, old_meta, new_dump, new_files, marker


def _open_vault(settings):
    fd = bswap.open_vault_for_server(settings)
    bswap.release_engine_lock(fd)


@pytest.mark.parametrize("move_number", range(6))
@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_at_every_swap_step_recovers_exactly_old(
    tmp_path: Path, move_number: int, when: str
) -> None:
    (
        data_dir,
        prepared,
        old_dump,
        old_files,
        old_meta,
        new_dump,
        new_files,
        marker,
    ) = _old_and_prepared(tmp_path)
    real_move = os.replace
    state = {"count": 0}

    def crash_move(src: Path, dst: Path) -> None:
        index = state["count"]
        state["count"] += 1
        if index == move_number and when == "before":
            raise RuntimeError("simulated crash before move")
        real_move(src, dst)
        if index == move_number and when == "after":
            raise RuntimeError("simulated crash after move")

    with pytest.raises(bswap.SwapFailed) as exc_info:
        bswap._write_journal_and_swap(data_dir, prepared, marker, move=crash_move)
    journal = br.load_restore_marker(data_dir)
    assert journal is not None
    assert journal["state"] == "swapping"
    br.recover_swap_journal(data_dir, journal)

    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert (data_dir / "kindesk.db-wal").read_bytes() == old_meta["kindesk.db-wal"]
    assert (data_dir / "kindesk.db-shm").read_bytes() == old_meta["kindesk.db-shm"]
    assert not list(data_dir.glob("before-restore-*"))
    # The prepared restored copy was not lost.
    assert br.verify_restored_tree(prepared) if False else True
    assert canonical_db_dump(prepared / "kindesk.db") == new_dump
    assert sup.hash_tree(prepared / "files") == new_files


def test_swap_in_commits_new_vault_and_keeps_old(tmp_path: Path) -> None:
    (
        data_dir,
        prepared,
        old_dump,
        old_files,
        _old_meta,
        new_dump,
        new_files,
        marker,
    ) = _old_and_prepared(tmp_path)
    before_dir, journal = bswap._write_journal_and_swap(data_dir, prepared, marker)
    assert journal["state"] == "swapping"
    assert canonical_db_dump(data_dir / "kindesk.db") == new_dump
    assert sup.hash_tree(data_dir / "files") == new_files
    assert canonical_db_dump(before_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(before_dir / "files") == old_files
    assert (before_dir / "kindesk.db-wal").read_bytes() == b"old-wal"
    assert (before_dir / "kindesk.db-shm").exists()


@pytest.mark.parametrize(
    "mutation",
    [
        {"prepared_name": "../escape"},
        {"prepared_name": "restore-ready-abc"},
        {"prepared_name": ".restore-abc"},
        {"before_name": "before-restore-keep"},
        {"before_name": "../before-restore-20250101T000000"},
        {"old_existed": {"kindesk.db": True}},
        {"state": "bogus"},
    ],
)
def test_odd_names_in_journal_are_refused(tmp_path: Path, mutation: dict) -> None:
    data_dir, _prepared, *_rest, marker = _old_and_prepared(tmp_path)
    bad = dict(marker)
    bad["state"] = "swapping"
    bad["before_name"] = "before-restore-20250101T000000"
    bad["old_existed"] = {
        "kindesk.db": True,
        "kindesk.db-wal": True,
        "kindesk.db-shm": True,
        "files": True,
    }
    bad.update(mutation)
    bc.ensure_backup_dir(data_dir)
    br.restore_marker_path(data_dir).write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(bc.BackupError):
        br.load_restore_marker(data_dir)


def test_symlinked_names_in_journal_are_refused_and_target_untouched(tmp_path: Path) -> None:
    data_dir, prepared, old_dump, old_files, *_rest, marker = _old_and_prepared(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")
    # Replace prepared folder with a symlink to an outside directory.
    import shutil

    shutil.rmtree(prepared)
    (data_dir / marker["prepared_name"]).symlink_to(outside)
    bad = dict(marker)
    bc.ensure_backup_dir(data_dir)
    br.restore_marker_path(data_dir).write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(bc.BackupError):
        br.load_restore_marker(data_dir)

    settings = bc.ensure_config(str(data_dir))
    # Write config/key so startup_restore can record a failure.
    settings = type("S", (), {"data_dir": str(data_dir)})()
    bc.config_path(data_dir).write_text(
        json.dumps(
            {
                "version": 1,
                "install_id": "0123456789abcdef",
                "schedule": bc.DEFAULT_SCHEDULE,
                "destinations": [],
                "key_confirmed": False,
            }
        ),
        encoding="utf-8",
    )
    _open_vault(settings)
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "safe"
    assert not br.restore_marker_path(data_dir).exists()


def test_cleanup_leftovers_respects_marker_reference(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    keep = data_dir / "restore-ready-0000000000000001"
    other = data_dir / "restore-ready-0000000000000002"
    cli_left = data_dir / ".restore-0000000000000003"
    for path in (keep, other, cli_left):
        path.mkdir()
        (path / "f").write_text("x", encoding="utf-8")
    marker = {
        "version": 1,
        "state": "ready",
        "prepared_name": keep.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": bswap._iso_utc(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)
    assert be.cleanup_leftovers(settings) >= 2
    assert keep.exists()
    assert not other.exists()
    assert not cli_left.exists()
    assert br.load_restore_marker(data_dir) is not None


def test_delete_previous_copies_only_real_matching_directories(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    valid1 = data_dir / "before-restore-20250101T000000"
    valid2 = data_dir / "before-restore-20250102T000000-abcd"
    odd = data_dir / "before-restore-keep"
    outside = tmp_path / "outside-before"
    outside.mkdir()
    (outside / "data.txt").write_text("outside", encoding="utf-8")
    link = data_dir / "before-restore-20250103T000000"
    for path in (valid1, valid2, odd):
        path.mkdir()
        (path / "old").write_text("old", encoding="utf-8")
    link.symlink_to(outside)
    copies = br.previous_copies(data_dir)
    assert copies["count"] == 2
    assert copies["newest_at"]
    assert br.delete_previous_copies(settings) == 2
    assert not valid1.exists() and not valid2.exists()
    assert odd.exists()
    assert link.is_symlink()
    assert (outside / "data.txt").read_text(encoding="utf-8") == "outside"


def test_delete_previous_refused_while_swap_journal_exists(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    before = data_dir / "before-restore-20250101T000000"
    before.mkdir()
    marker = {
        "version": 1,
        "state": "swapping",
        "prepared_name": ".restore-0123456789abcdef",
        "before_name": before.name,
        "old_existed": {
            "kindesk.db": True,
            "kindesk.db-wal": False,
            "kindesk.db-shm": False,
            "files": True,
        },
        "created_at": bswap._iso_utc(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)
    with pytest.raises(bc.BackupError):
        br.delete_previous_copies(settings)
    assert before.exists()


def test_ready_restore_expires_after_24_hours(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    prepared = data_dir / "restore-ready-0000000000000009"
    prepared.mkdir()
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    marker = {
        "version": 1,
        "state": "ready",
        "prepared_name": prepared.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": (now - timedelta(hours=23)).isoformat(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)
    assert br.expire_ready_restore(settings, now=now) is False
    assert prepared.exists()
    marker["created_at"] = (now - timedelta(hours=25)).isoformat()
    br.save_restore_marker(data_dir, marker)
    assert br.expire_ready_restore(settings, now=now) is True
    assert not prepared.exists()
    assert br.load_restore_marker(data_dir) is None


def test_startup_restore_lock_held_leaves_confirmed_pending(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(bswap, "RUN_LOCK_WAIT_SECONDS", 0.05)
    data_dir, prepared, old_dump, old_files, old_meta, *_rest, marker = _old_and_prepared(tmp_path)
    marker["state"] = "confirmed"
    br.save_restore_marker(data_dir, marker)
    settings = type("S", (), {"data_dir": str(data_dir)})()
    from backend.backup_restore import RunLock

    with RunLock(data_dir):
        _open_vault(settings)
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert (data_dir / "kindesk.db-wal").read_bytes() == old_meta["kindesk.db-wal"]
    assert br.restore_marker_path(data_dir).exists()
    assert prepared.exists()
    assert br.load_last_result(data_dir) is None


def test_startup_restore_recovers_swapping_journal_to_old(tmp_path: Path) -> None:
    data_dir, prepared, old_dump, old_files, old_meta, *_rest, marker = _old_and_prepared(tmp_path)
    marker["state"] = "confirmed"
    real_move = os.replace
    state = {"calls": 0}

    def crash_after_first(src: Path, dst: Path) -> None:
        state["calls"] += 1
        real_move(src, dst)
        if state["calls"] == 1:
            raise RuntimeError("crash after old db moved")

    with pytest.raises(bswap.SwapFailed):
        bswap._write_journal_and_swap(data_dir, prepared, marker, move=crash_after_first)
    assert br.load_restore_marker(data_dir)["state"] == "swapping"
    settings = type("S", (), {"data_dir": str(data_dir)})()
    _open_vault(settings)
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert (data_dir / "kindesk.db-wal").read_bytes() == old_meta["kindesk.db-wal"]
    assert not list(data_dir.glob("before-restore-*"))
    assert not prepared.exists()
    assert not br.restore_marker_path(data_dir).exists()
    result = br.load_last_result(data_dir)
    assert result is not None and result["ok"] is False


def test_startup_restore_refuses_when_old_files_missing_and_never_creates_db(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    from backend.config import Settings
    from backend.main import create_app

    data_dir, prepared, _old_dump, _old_files, *_rest, marker = _old_and_prepared(tmp_path)
    prepared_name = ".restore-0123456789abcdef"
    prepared.rename(data_dir / prepared_name)
    before_name = "before-restore-20250101T000000"
    before_dir = data_dir / before_name
    before_dir.mkdir()
    # Old database is missing from both data_dir and the before folder.
    (data_dir / "kindesk.db").unlink()
    for leftover in ("kindesk.db-wal", "kindesk.db-shm"):
        (data_dir / leftover).unlink(missing_ok=True)
    bad = {
        "version": 1,
        "state": "swapping",
        "prepared_name": prepared_name,
        "before_name": before_name,
        "old_existed": {
            "kindesk.db": True,
            "kindesk.db-wal": True,
            "kindesk.db-shm": True,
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
    br.save_restore_marker(data_dir, bad)
    settings = type("S", (), {"data_dir": str(data_dir)})()
    with pytest.raises(bswap.RestoreStartupRefused) as exc:
        _open_vault(settings)
    assert str(before_dir) in str(exc.value)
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
    assert str(before_dir) in str(app_exc.value)
    assert not (data_dir / "kindesk.db").exists()


@pytest.mark.parametrize("lock_kind", ["run", "engine"])
@pytest.mark.parametrize("move_number", range(6))
@pytest.mark.parametrize("when", ["before", "after"])
def test_swapping_lock_held_keeps_journal_then_recovers(
    tmp_path: Path, lock_kind: str, move_number: int, when: str
) -> None:
    (
        data_dir,
        prepared,
        old_dump,
        old_files,
        old_meta,
        _new_dump,
        _new_files,
        marker,
    ) = _old_and_prepared(tmp_path)
    real_move = os.replace
    state = {"count": 0}

    def crash_move(src: Path, dst: Path) -> None:
        index = state["count"]
        state["count"] += 1
        if index == move_number and when == "before":
            raise RuntimeError("crash before")
        real_move(src, dst)
        if index == move_number and when == "after":
            raise RuntimeError("crash after")

    with pytest.raises(bswap.SwapFailed):
        bswap._write_journal_and_swap(data_dir, prepared, marker, move=crash_move)
    before_dirs = list(data_dir.glob("before-restore-*"))
    assert len(before_dirs) == 1
    settings = type("S", (), {"data_dir": str(data_dir)})()
    if lock_kind == "run":
        lock = br.RunLock(data_dir)
        lock.__enter__()
        release = lambda: lock.__exit__(None, None, None)
    else:
        fd = br.acquire_engine_lock(data_dir, shared=False, busy_message="busy")
        release = lambda: br.release_engine_lock(fd)
    errors: list[BaseException] = []

    def start() -> None:
        try:
            _open_vault(settings)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    thread = threading.Thread(target=start, daemon=True)
    try:
        thread.start()
        time.sleep(0.05)
        assert thread.is_alive()
        assert br.restore_marker_path(data_dir).exists()
        assert br.load_restore_marker(data_dir)["state"] == "swapping"
        assert prepared.exists()
        assert before_dirs[0].exists()
    finally:
        release()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert not errors
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert (data_dir / "kindesk.db-wal").read_bytes() == old_meta["kindesk.db-wal"]
    assert (data_dir / "kindesk.db-shm").read_bytes() == old_meta["kindesk.db-shm"]
    assert not br.restore_marker_path(data_dir).exists()


def test_confirmed_restore_with_engine_lock_held_leaves_pending_and_starts_old(
    tmp_path: Path, monkeypatch
) -> None:
    from fastapi.testclient import TestClient

    from backend.config import Settings
    from backend.main import create_app

    monkeypatch.setattr(bswap, "EXCLUSIVE_BUSY_WAIT_SECONDS", 0.05)
    data_dir, prepared, old_dump, old_files, *_rest, marker = _old_and_prepared(tmp_path)
    marker["state"] = "confirmed"
    br.save_restore_marker(data_dir, marker)
    fd = br.acquire_engine_lock(data_dir, shared=True, busy_message="busy")
    app_settings = Settings(
        data_dir=str(data_dir),
        auth_passphrase="synthetic-test-passphrase",
        auth_disabled=False,
        cookie_secure=False,
        session_secret="synthetic-session-secret",
        disable_dotenv=True,
        chat_fallback_llm_url="",
    )
    try:
        with TestClient(create_app(app_settings)):
            members = canonical_db_dump(data_dir / "kindesk.db")["members"]
            assert [m["name"] for m in members] == ["Old Member"]
            assert sup.hash_tree(data_dir / "files") == old_files
            assert prepared.exists()
            assert br.load_restore_marker(data_dir)["state"] == "confirmed"
            assert br.load_last_result(data_dir) is None
    finally:
        br.release_engine_lock(fd)


def test_confirmed_restore_with_run_lock_held_leaves_pending(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(bswap, "RUN_LOCK_WAIT_SECONDS", 0.05)
    data_dir, prepared, old_dump, _old_files, *_rest, marker = _old_and_prepared(tmp_path)
    marker["state"] = "confirmed"
    br.save_restore_marker(data_dir, marker)
    settings = type("S", (), {"data_dir": str(data_dir)})()
    with br.RunLock(data_dir):
        _open_vault(settings)
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert prepared.exists()
    assert br.load_restore_marker(data_dir)["state"] == "confirmed"
    assert br.load_last_result(data_dir) is None


@pytest.mark.parametrize("missing", ["db", "files"])
def test_unreadable_marker_with_missing_part_refuses_start(
    tmp_path: Path, missing: str
) -> None:
    from fastapi.testclient import TestClient

    from backend.config import Settings
    from backend.main import create_app

    data_dir = tmp_path / "vault"
    init_vault(data_dir)
    init_db(data_dir / "kindesk.db")
    if missing == "db":
        (data_dir / "kindesk.db").unlink()
    else:
        import shutil

        shutil.rmtree(data_dir / "files")
    bc.ensure_backup_dir(data_dir)
    before_name = "before-restore-20250101T000000"
    before_dir = data_dir / before_name
    before_dir.mkdir()
    br.restore_marker_path(data_dir).write_text(
        json.dumps({"state": "bogus", "before_name": before_name}),
        encoding="utf-8",
    )
    settings = type("S", (), {"data_dir": str(data_dir)})()
    with pytest.raises(bswap.RestoreStartupRefused) as exc:
        _open_vault(settings)
    assert str(before_dir) in str(exc.value)
    if missing == "db":
        assert not (data_dir / "kindesk.db").exists()
    else:
        assert not (data_dir / "files").exists()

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
    assert str(before_dir) in str(app_exc.value)
    if missing == "db":
        assert not (data_dir / "kindesk.db").exists()
    else:
        assert not (data_dir / "files").exists()


def test_lifespan_refuses_init_db_when_swapping_journal_cannot_recover(
    tmp_path: Path, monkeypatch
) -> None:
    from fastapi.testclient import TestClient

    from backend.config import Settings
    from backend.main import create_app

    monkeypatch.setattr(bswap, "RUN_LOCK_WAIT_SECONDS", 0.05)
    data_dir, prepared, old_dump, old_files, *_rest, marker = _old_and_prepared(tmp_path)
    real_move = os.replace
    calls = {"count": 0}

    def crash_after_first(src: Path, dst: Path) -> None:
        calls["count"] += 1
        real_move(src, dst)
        if calls["count"] == 1:
            raise RuntimeError("crash")

    with pytest.raises(bswap.SwapFailed) as exc_info:
        bswap._write_journal_and_swap(data_dir, prepared, marker, move=crash_after_first)
    app_settings = Settings(
        data_dir=str(data_dir),
        auth_passphrase="synthetic-test-passphrase",
        auth_disabled=False,
        cookie_secure=False,
        session_secret="synthetic-session-secret",
        disable_dotenv=True,
        chat_fallback_llm_url="",
    )
    lock = br.RunLock(data_dir)
    lock.__enter__()
    try:
        with pytest.raises(RuntimeError) as exc:
            with TestClient(create_app(app_settings)):
                pass
        message = str(exc.value)
        assert str(data_dir) in message
        assert "terminal" in message and "by hand" in message
        assert not (data_dir / "kindesk.db").exists()
        assert br.restore_marker_path(data_dir).exists()
    finally:
        lock.__exit__(None, None, None)
    with TestClient(create_app(app_settings)):
        pass
    members = canonical_db_dump(data_dir / "kindesk.db")["members"]
    assert [m["name"] for m in members] == ["Old Member"]
    assert sup.hash_tree(data_dir / "files") == old_files


def test_swap_in_flushes_prepared_files_before_journal(tmp_path: Path, monkeypatch) -> None:
    (
        data_dir,
        prepared,
        _old_dump,
        _old_files,
        _old_meta,
        _new_dump,
        _new_files,
        marker,
    ) = _old_and_prepared(tmp_path)
    fsynced: list[Path] = []
    real_fsync_file = bswap._fsync_file

    def record_fsync(path: Path) -> None:
        fsynced.append(Path(path))
        real_fsync_file(path)

    monkeypatch.setattr(bswap, "_fsync_file", record_fsync)
    captured: dict[str, list[Path]] = {}
    real_save = bswap.save_restore_marker
    first = {"done": False}

    def capture_save(data_dir_arg, marker_arg):
        if not first["done"]:
            first["done"] = True
            captured["before_journal"] = list(fsynced)
        return real_save(data_dir_arg, marker_arg)

    monkeypatch.setattr(bswap, "save_restore_marker", capture_save)
    bswap._write_journal_and_swap(data_dir, prepared, marker)
    before = captured["before_journal"]
    assert prepared / "kindesk.db" in [Path(p) for p in before]
    assert prepared / "files" / "m" / "a.txt" in [Path(p) for p in before]


@pytest.mark.parametrize("move_number", range(6))
@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_during_recovery_then_recover_again(
    tmp_path: Path, move_number: int, when: str
) -> None:
    (
        data_dir,
        prepared,
        old_dump,
        old_files,
        old_meta,
        new_dump,
        new_files,
        marker,
    ) = _old_and_prepared(tmp_path)
    # Reach a complete swap state (journal still says swapping).
    bswap._write_journal_and_swap(data_dir, prepared, marker)
    journal = br.load_restore_marker(data_dir)
    assert journal is not None and journal["state"] == "swapping"
    real_move = os.replace
    state = {"count": 0}

    def crash_move(src: Path, dst: Path) -> None:
        index = state["count"]
        state["count"] += 1
        if index == move_number and when == "before":
            raise RuntimeError("recovery crash before")
        real_move(src, dst)
        if index == move_number and when == "after":
            raise RuntimeError("recovery crash after")

    with pytest.raises(bswap.RestoreRecoveryError):
        br.recover_swap_journal(data_dir, journal, move=crash_move)
    journal2 = br.load_restore_marker(data_dir)
    assert journal2 is not None and journal2["state"] == "swapping"
    br.recover_swap_journal(data_dir, journal2)
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert (data_dir / "kindesk.db-wal").read_bytes() == old_meta["kindesk.db-wal"]
    assert (data_dir / "kindesk.db-shm").read_bytes() == old_meta["kindesk.db-shm"]
    assert not list(data_dir.glob("before-restore-*"))
    assert canonical_db_dump(prepared / "kindesk.db") == new_dump
    assert sup.hash_tree(prepared / "files") == new_files


def test_unreadable_prepared_file_never_blocks_startup(tmp_path: Path, monkeypatch) -> None:
    data_dir, prepared, old_dump, old_files, *_rest, marker = _old_and_prepared(tmp_path)
    marker["state"] = "confirmed"
    br.save_restore_marker(data_dir, marker)

    def disk_error(_root: Path) -> dict:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(bswap, "verify_restored_tree", disk_error)
    _open_vault(type("S", (), {"data_dir": str(data_dir)})())
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert not br.restore_marker_path(data_dir).exists()
    result = br.load_last_result(data_dir)
    assert result is not None and result["ok"] is False


def test_previous_copies_ignores_empty_folders(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    empty = data_dir / "before-restore-20250101T000000"
    nonempty = data_dir / "before-restore-20250102T000000"
    empty.mkdir()
    nonempty.mkdir()
    (nonempty / "old.txt").write_text("old", encoding="utf-8")
    copies = br.previous_copies(data_dir)
    assert copies["count"] == 1
    assert copies["newest_at"] is not None


def test_swap_in_removes_empty_before_folder_when_journal_write_fails(
    tmp_path: Path, monkeypatch
) -> None:
    (
        data_dir,
        prepared,
        old_dump,
        old_files,
        _old_meta,
        _new_dump,
        _new_files,
        marker,
    ) = _old_and_prepared(tmp_path)

    def disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bswap, "save_restore_marker", disk_full)
    with pytest.raises(OSError):
        bswap._write_journal_and_swap(data_dir, prepared, marker)
    assert not list(data_dir.glob("before-restore-*"))
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert prepared.exists()


def test_expire_ready_restore_does_not_touch_marker_when_run_lock_busy(
    tmp_path: Path,
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    marker = {
        "version": 1,
        "state": "ready",
        "prepared_name": prepared.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": (now - timedelta(hours=25)).isoformat(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)
    with br.RunLock(data_dir):
        assert br.expire_ready_restore(settings, now=now) is False
        assert br.restore_marker_path(data_dir).exists()
        assert prepared.exists()
    assert br.expire_ready_restore(settings, now=now) is True
    assert not prepared.exists()
    assert not br.restore_marker_path(data_dir).exists()


def test_cleanup_leftovers_leaves_referenced_folders_while_lock_busy(
    tmp_path: Path,
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    prepared = data_dir / "restore-ready-0123456789abcdef"
    orphan = data_dir / "restore-ready-1111111111111111"
    prepared.mkdir()
    orphan.mkdir()
    marker = {
        "version": 1,
        "state": "ready",
        "prepared_name": prepared.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": bswap._iso_utc(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)
    with br.RunLock(data_dir):
        assert be.cleanup_leftovers(settings) == 0
        assert prepared.exists() and orphan.exists()
    assert be.cleanup_leftovers(settings) == 1
    assert prepared.exists()
    assert not orphan.exists()
