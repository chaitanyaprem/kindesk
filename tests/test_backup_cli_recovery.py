"""CLI restore recovers an interrupted swap journal before starting its own swap."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from backend import backup_cli as cli
from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_restore as br
from backend import backup_swap as bswap
from backend.backup import canonical_db_dump
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_cli_restore_recovers_a_crashed_swap_first(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    settings, dest, _, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    old_files = sup.hash_tree(data_dir / "files")
    snapshot_id = be.fetch_snapshots(settings, dest)[0]["id"]
    (data_dir / "files" / "member" / "note.txt").write_text("changed", encoding="utf-8")

    # Simulate a previous CLI swap that crashed right after moving kindesk.db.
    prepared = data_dir / ".restore-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    br.restore_into_directory(settings, dest, snapshot_id, prepared)
    marker = {
        "version": 1,
        "state": "confirmed",
        "destination_name": dest["name"],
        "snapshot_id": snapshot_id,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": br._iso_utc(),
        "error": None,
    }
    real_move = bswap._move
    calls = {"count": 0}

    def crash_after_first(src: Path, dst: Path) -> None:
        calls["count"] += 1
        real_move(src, dst)
        if calls["count"] == 1:
            raise RuntimeError("simulated crash")

    with pytest.raises(bswap.SwapFailed):
        bswap._write_journal_and_swap(data_dir, prepared, marker, move=crash_after_first)
    assert not (data_dir / "kindesk.db").exists()
    assert br.load_restore_marker(data_dir)["state"] == "swapping"

    assert cli.main(["restore", "--destination", "USB", "--snapshot", snapshot_id, "--yes"]) == 0
    out = capsys.readouterr().out
    assert "restore complete" in out.lower()
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert not br.restore_marker_path(data_dir).exists()
    assert not list(data_dir.glob(".restore-*"))


@REQUIRES_RESTIC
def test_cli_recovers_in_memory_journal_when_marker_went_missing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    settings, dest, _, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    snapshot_id = be.fetch_snapshots(settings, dest)[0]["id"]
    sup.add_member(data_dir, "Changed Member")
    (data_dir / "files" / "member" / "note.txt").write_text("live", encoding="utf-8")
    live_dump = canonical_db_dump(data_dir / "kindesk.db")
    live_files = sup.hash_tree(data_dir / "files")
    real_move = bswap._move
    state = {"count": 0}

    def crash_and_delete_marker(src: Path, dst: Path) -> None:
        state["count"] += 1
        real_move(src, dst)
        if state["count"] == 1:
            br.restore_marker_path(data_dir).unlink()
            raise OSError("simulated crash after marker removed")

    monkeypatch.setattr(bswap, "_move", crash_and_delete_marker)
    rc = cli.main(
        ["restore", "--destination", "USB", "--snapshot", snapshot_id, "--yes"]
    )
    assert rc == 1
    assert "previous data was kept" in capsys.readouterr().err
    assert canonical_db_dump(data_dir / "kindesk.db") == live_dump
    assert sup.hash_tree(data_dir / "files") == live_files
    assert not br.restore_marker_path(data_dir).exists()
    assert not list(data_dir.glob("before-restore-*"))
