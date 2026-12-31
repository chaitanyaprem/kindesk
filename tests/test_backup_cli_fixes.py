"""Backup CLI fixes: run.lock on in-place restore, Ctrl-C rollback, rollback failure."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from backend import backup_cli as cli
from backend import backup_swap as bswap
from backend import backup_config as bc
from backend import backup_engine as be
from backend.backup import canonical_db_dump
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_in_place_restore_refused_while_run_lock_is_held(tmp_path: Path, monkeypatch, capsys) -> None:
    settings, dest, _, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    (data_dir / "files" / "member" / "note.txt").write_text("live", encoding="utf-8")
    with be.RunLock(data_dir):
        assert cli.main(["restore", "--destination", "USB", "--yes"]) == 1
        assert "already running" in capsys.readouterr().err
        assert (data_dir / "files" / "member" / "note.txt").read_text(encoding="utf-8") == "live"
        assert not list(data_dir.glob("before-restore-*"))


@REQUIRES_RESTIC
def test_swap_rolls_back_on_keyboard_interrupt(tmp_path: Path, monkeypatch, capsys) -> None:
    settings, dest, _, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    sup.add_member(data_dir, "Changed")
    (data_dir / "files" / "member" / "note.txt").write_text("live note", encoding="utf-8")
    live_dump = canonical_db_dump(data_dir / "kindesk.db")
    live_files = sup.hash_tree(data_dir / "files")
    real_move = bswap._move
    fired = {"done": False}

    def interrupting_move(src: Path, dst: Path) -> None:
        src_path = Path(src)
        if (
            not fired["done"]
            and ".restore-" in str(src_path)
            and src_path.name == "kindesk.db"
        ):
            fired["done"] = True
            raise KeyboardInterrupt()
        real_move(src, dst)

    monkeypatch.setattr(bswap, "_move", interrupting_move)
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 1
    assert "previous data was kept" in capsys.readouterr().err
    assert canonical_db_dump(data_dir / "kindesk.db") == live_dump
    assert sup.hash_tree(data_dir / "files") == live_files
    assert not list(data_dir.glob("before-restore-*"))
    assert not list(data_dir.glob(".restore-*"))


@REQUIRES_RESTIC
def test_rollback_failure_names_where_old_data_is(tmp_path: Path, monkeypatch, capsys) -> None:
    settings, dest, _, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    sup.add_member(data_dir, "Changed")
    (data_dir / "files" / "member" / "note.txt").write_text("live note", encoding="utf-8")
    live_dump = canonical_db_dump(data_dir / "kindesk.db")
    real_move = bswap._move
    state = {"new_failed": False}

    def broken_move(src: Path, dst: Path) -> None:
        src_path = Path(src)
        if (
            not state["new_failed"]
            and ".restore-" in str(src_path)
            and src_path.name == "kindesk.db"
        ):
            state["new_failed"] = True
            raise OSError("fail new move")
        if "before-restore-" in str(src_path) and src_path.name == "kindesk.db":
            raise OSError("fail rollback move")
        real_move(src, dst)

    monkeypatch.setattr(bswap, "_move", broken_move)
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 1
    err = capsys.readouterr().err
    before_dirs = list(data_dir.glob("before-restore-*"))
    assert before_dirs and str(before_dirs[0]) in err
    assert (before_dirs[0] / "kindesk.db").exists()
    assert canonical_db_dump(before_dirs[0] / "kindesk.db") == live_dump
