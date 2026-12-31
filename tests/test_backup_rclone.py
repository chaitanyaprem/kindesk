"""Real rclone alias remote backups into tmp_path (no network)."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from tests import backup_support as sup

REQUIRES_RCLONE = pytest.mark.skipif(
    shutil.which("restic") is None or shutil.which("rclone") is None,
    reason="restic or rclone is not installed",
)


def _write_rclone_config(settings, remote_root: Path) -> None:
    config_path = bc.rclone_config_path(settings)
    bc.ensure_backup_dir(settings.data_dir)
    config_path.write_text(
        f"[aliasremote]\ntype = alias\nremote = {remote_root}\n",
        encoding="utf-8",
    )
    os.chmod(config_path, 0o600)


@REQUIRES_RCLONE
def test_rclone_alias_add_backup_check_restore(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    remote_root = tmp_path / "rclone-root"
    remote_root.mkdir()
    _write_rclone_config(settings, remote_root)
    dest = bc.new_destination_record(
        data_dir,
        {"name": "Cloud", "kind": "rclone", "remote": "aliasremote", "path": "kindesk"},
    )
    be.add_destination(settings, dest)
    config = bc.ensure_config(data_dir)
    config["destinations"].append(dest)
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    (data_dir / "files" / "d").mkdir(parents=True)
    (data_dir / "files" / "d" / "a.txt").write_text("rclone synthetic", encoding="utf-8")

    backup = be.run_backup_pass(settings)
    assert backup[0]["ok"] is True and backup[0]["changed"] is True
    assert be.run_check_pass(settings, dest["id"])["ok"] is True
    restored = tmp_path / "restored"
    be.restore_to_new_directory(settings, dest, backup[0]["snapshot_id"], restored)
    assert (restored / "files" / "d" / "a.txt").read_text(encoding="utf-8") == "rclone synthetic"


@REQUIRES_RCLONE
def test_rclone_unknown_remote_message(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    remote_root = tmp_path / "rclone-root2"
    remote_root.mkdir()
    _write_rclone_config(settings, remote_root)
    dest = bc.new_destination_record(
        data_dir,
        {"name": "Cloud", "kind": "rclone", "remote": "nope", "path": "kindesk"},
    )
    with pytest.raises(bc.BackupError) as exc:
        be.add_destination(settings, dest)
    message = str(exc.value)
    assert "rclone" in message
    assert "remote" in message


@REQUIRES_RCLONE
def test_rclone_add_works_when_rclone_is_not_on_path(tmp_path: Path, monkeypatch) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    remote_root = tmp_path / "rclone-root-nopath"
    remote_root.mkdir()
    _write_rclone_config(settings, remote_root)
    restic_bin = shutil.which("restic")
    rclone_bin = shutil.which("rclone")
    assert restic_bin and rclone_bin
    settings.restic_path = restic_bin
    settings.rclone_path = rclone_bin
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    dest = bc.new_destination_record(
        data_dir,
        {"name": "Cloud", "kind": "rclone", "remote": "aliasremote", "path": "nopath"},
    )
    be.add_destination(settings, dest)
    assert be.fetch_snapshots(settings, dest) == []
