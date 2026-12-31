"""CLI restore drops a pending confirmed restore instead of refusing."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from backend import backup_cli as cli
from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_restore as br
from backend.backup import canonical_db_dump
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_cli_restore_drops_confirmed_pending_restore(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    settings, dest, _, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    old_files = sup.hash_tree(data_dir / "files")
    snapshot_id = be.fetch_snapshots(settings, dest)[0]["id"]
    (data_dir / "files" / "member" / "note.txt").write_text("live", encoding="utf-8")

    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    (prepared / "junk").write_text("junk", encoding="utf-8")
    marker = {
        "version": 1,
        "state": "confirmed",
        "prepared_name": prepared.name,
        "destination_name": dest["name"],
        "snapshot_id": snapshot_id,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": br._iso_utc(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)

    assert cli.main(["restore", "--destination", "USB", "--snapshot", snapshot_id, "--yes"]) == 0
    out = capsys.readouterr().out
    assert "restore complete" in out.lower()
    assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
    assert sup.hash_tree(data_dir / "files") == old_files
    assert not prepared.exists()
    assert not br.restore_marker_path(data_dir).exists()
