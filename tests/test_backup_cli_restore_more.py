"""Backup CLI: lock refusal while server runs and new-machine restore flow."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup_cli as cli
from backend import backup_config as bc
from backend import backup_engine as be
from backend.backup import canonical_db_dump
from backend.db import init_db
from backend.main import create_app
from backend.vault import init_vault
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_cli_restore_refused_while_server_holds_lock(tmp_path: Path, monkeypatch, capsys) -> None:
    settings, dest, _, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    (data_dir / "files" / "member" / "note.txt").write_text("live", encoding="utf-8")

    with TestClient(create_app(settings)):
        assert cli.main(["restore", "--destination", "USB", "--yes"]) == 1
        err = capsys.readouterr().err
        assert "Stop KinDesk first" in err
        assert (data_dir / "files" / "member" / "note.txt").read_text(encoding="utf-8") == "live"
        assert not list(data_dir.glob("before-restore-*"))


@REQUIRES_RESTIC
def test_cli_import_key_join_restore_new_machine_and_multiple_installs(tmp_path: Path, monkeypatch, capsys) -> None:
    settings_a, dest_a, repo_path, key_a = sup.prepare_cli(
        tmp_path, monkeypatch, name="vault-a"
    )
    data_a = Path(settings_a.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    original_dump = canonical_db_dump(data_a / "kindesk.db")
    original_files = sup.hash_tree(data_a / "files")
    snap_a = be.fetch_snapshots(settings_a, dest_a)
    assert len(snap_a) == 1
    snap_a_id = snap_a[0]["id"]

    data_b = tmp_path / "vault-b"
    init_vault(data_b)
    init_db(data_b / "kindesk.db")
    settings_b = sup.settings(tmp_path, "vault-b")
    messy = key_a.replace("-", " ").lower()
    bc.import_recovery_key(data_b, messy)
    assert bc.key_status(data_b) == "ready"
    dest_b = bc.new_destination_record(
        data_b, {"name": "USB", "kind": "local", "path": str(repo_path)}
    )
    be.add_destination(settings_b, dest_b)
    config_b = bc.ensure_config(data_b)
    config_b["destinations"].append(dest_b)
    config_b["schedule"]["enabled"] = False
    bc.save_config(data_b, config_b)

    sup.use_cli_env(monkeypatch, data_b)
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "restore complete" in out.lower()
    assert canonical_db_dump(data_b / "kindesk.db") == original_dump
    assert sup.hash_tree(data_b / "files") == original_files
    assert list(data_b.glob("before-restore-*"))

    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    snaps_b = be.fetch_snapshots(settings_b, dest_b)
    ids = {snap["id"] for snap in snaps_b}
    assert snap_a_id in ids and len(ids) == 2
    assert cli.main(["restore", "--destination", "USB", "--yes"]) == 1
    captured = capsys.readouterr()
    assert "more than one KinDesk install" in captured.err
    assert all(snapshot_id in captured.err for snapshot_id in ids)

    explicit_target = tmp_path / "from-a-explicit"
    assert cli.main(
        [
            "restore",
            "--destination",
            "USB",
            "--snapshot",
            snap_a_id,
            "--target",
            str(explicit_target),
            "--yes",
        ]
    ) == 0
    capsys.readouterr()
    assert canonical_db_dump(explicit_target / "kindesk.db") == original_dump
    assert sup.hash_tree(explicit_target / "files") == original_files
