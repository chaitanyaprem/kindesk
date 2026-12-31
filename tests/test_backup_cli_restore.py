"""Backup CLI: verified target restore, in-place restore and failed swap rollback."""
from __future__ import annotations

import os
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
def test_cli_restore_target_and_in_place_round_trip(tmp_path: Path, monkeypatch, capsys) -> None:
    settings, dest, repo_path, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    original_dump = canonical_db_dump(data_dir / "kindesk.db")
    original_files = sup.hash_tree(data_dir / "files")
    state_after_backup = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state_after_backup["fingerprint"]

    sup.add_member(data_dir, "Later Synthetic")
    (data_dir / "files" / "member" / "note.txt").write_text(
        "changed after backup", encoding="utf-8"
    )
    (data_dir / "files" / "member" / "extra.txt").write_text("extra", encoding="utf-8")
    changed_dump = canonical_db_dump(data_dir / "kindesk.db")
    changed_note = (data_dir / "files" / "member" / "note.txt").read_text(encoding="utf-8")

    target = tmp_path / "restored-target"
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")
    assert cli.main(["restore", "--destination", "USB", "--target", str(target)]) == 1
    assert "cancelled" in capsys.readouterr().out.lower()
    assert not target.exists()

    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert cli.main(["restore", "--destination", "USB", "--target", str(target)]) == 0
    capsys.readouterr()
    assert canonical_db_dump(target / "kindesk.db") == original_dump
    assert sup.hash_tree(target / "files") == original_files
    assert sup.mode(target / "kindesk.db") == 0o600
    assert sup.mode(target / "files" / "member") == 0o700
    assert sup.mode(target / "files" / "member" / "note.txt") == 0o600
    assert canonical_db_dump(data_dir / "kindesk.db") == changed_dump
    assert (data_dir / "files" / "member" / "note.txt").read_text(encoding="utf-8") == changed_note

    assert cli.main(["restore", "--destination", "USB", "--target", str(target), "--yes"]) == 1
    assert "already exists" in capsys.readouterr().err

    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "restore complete" in out.lower()
    assert "can be deleted later" in out
    assert canonical_db_dump(data_dir / "kindesk.db") == original_dump
    assert sup.hash_tree(data_dir / "files") == original_files
    assert sup.mode(data_dir / "kindesk.db") == 0o600
    assert sup.mode(data_dir / "files" / "member" / "note.txt") == 0o600
    before_dirs = [p for p in data_dir.glob("before-restore-*") if p.is_dir()]
    assert len(before_dirs) == 1
    assert sup.mode(before_dirs[0]) == 0o700
    assert (before_dirs[0] / "files" / "member" / "note.txt").read_text(encoding="utf-8") == changed_note
    assert not list(data_dir.glob(".restore-*"))
    assert repo_path.is_dir()
    assert (data_dir / "backup" / "config.json").exists()
    state_after = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state_after["fingerprint"] is None
    assert state_after["snapshot_id"] is None


@REQUIRES_RESTIC
def test_cli_failed_swap_rolls_back_everything(tmp_path: Path, monkeypatch, capsys) -> None:
    settings, dest, _, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    sup.add_member(data_dir, "Changed Member")
    (data_dir / "files" / "member" / "note.txt").write_text("before failed swap", encoding="utf-8")
    (data_dir / "files" / "member" / "extra.txt").write_text("extra live", encoding="utf-8")
    live_dump = canonical_db_dump(data_dir / "kindesk.db")
    live_files = sup.hash_tree(data_dir / "files")

    real_move = bswap._move
    failures = {"left": 1}

    def flaky_move(src: Path, dst: Path) -> None:
        src_path = Path(src)
        if failures["left"] and ".restore-" in str(src_path) and src_path.name == "kindesk.db":
            failures["left"] -= 1
            raise OSError("simulated move failure")
        real_move(src, dst)

    monkeypatch.setattr(bswap, "_move", flaky_move)
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 1
    assert "previous data was kept" in capsys.readouterr().err
    assert canonical_db_dump(data_dir / "kindesk.db") == live_dump
    assert sup.hash_tree(data_dir / "files") == live_files
    assert not list(data_dir.glob("before-restore-*"))
    assert not list(data_dir.glob(".restore-*"))
