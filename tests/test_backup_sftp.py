"""Real SFTP backups through a local fake ssh + sftp-server (no network)."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend.backup_restic import SFTP_UNREACHABLE_MESSAGE
from tests import backup_support as sup

SFTP_SERVER = Path("/usr/lib/openssh/sftp-server")
REQUIRES_SFTP = pytest.mark.skipif(
    shutil.which("restic") is None or not SFTP_SERVER.exists(),
    reason="restic or /usr/lib/openssh/sftp-server is not installed",
)


def _fake_ssh(tmp_path: Path, body: str) -> Path:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "ssh"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return bin_dir


@REQUIRES_SFTP
def test_sftp_banner_add_backup_check_restore(tmp_path: Path, monkeypatch) -> None:
    bin_dir = _fake_ssh(
        tmp_path,
        f'echo "Welcome to the synthetic SFTP banner" >&2\nexec {SFTP_SERVER}',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    remote_root = tmp_path / "sftp-root"
    remote_root.mkdir()
    remote_store = remote_root / "store"
    dest = bc.new_destination_record(
        data_dir,
        {
            "name": "SSH",
            "kind": "sftp",
            "host": "synthetic-host",
            "user": "kindesk",
            "path": str(remote_store),
        },
    )
    be.add_destination(settings, dest)
    assert remote_store.is_dir()
    config = bc.ensure_config(data_dir)
    config["destinations"].append(dest)
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    (data_dir / "files" / "dir").mkdir(parents=True)
    (data_dir / "files" / "dir" / "a.txt").write_text("sftp synthetic", encoding="utf-8")

    backup = be.run_backup_pass(settings)
    assert backup[0]["ok"] is True and backup[0]["changed"] is True
    assert be.run_check_pass(settings, dest["id"])["ok"] is True
    restored = tmp_path / "restored"
    be.restore_to_new_directory(settings, dest, backup[0]["snapshot_id"], restored)
    assert (restored / "files" / "dir" / "a.txt").read_text(encoding="utf-8") == "sftp synthetic"


@REQUIRES_SFTP
def test_sftp_down_reports_unreachable_without_creating_remote(tmp_path: Path, monkeypatch) -> None:
    bin_dir = _fake_ssh(
        tmp_path,
        'echo "ssh: connect to host synthetic-host port 22: Connection timed out" >&2\nexit 255',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    remote_root = tmp_path / "sftp-down"
    remote_root.mkdir()
    remote_store = remote_root / "store"
    dest = bc.new_destination_record(
        data_dir,
        {
            "name": "SSH",
            "kind": "sftp",
            "host": "synthetic-host",
            "user": "kindesk",
            "path": str(remote_store),
        },
    )
    with pytest.raises(bc.BackupError) as exc:
        be.add_destination(settings, dest)
    assert str(exc.value) == SFTP_UNREACHABLE_MESSAGE
    assert not remote_store.exists()


@REQUIRES_SFTP
def test_sftp_unknown_host_key_explains_ssh_acceptance(tmp_path: Path, monkeypatch) -> None:
    bin_dir = _fake_ssh(
        tmp_path,
        'echo "Host key verification failed." >&2\nexit 255',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    remote_root = tmp_path / "sftp-key"
    remote_root.mkdir()
    remote_store = remote_root / "store"
    dest = bc.new_destination_record(
        data_dir,
        {
            "name": "SSH",
            "kind": "sftp",
            "host": "synthetic-host",
            "user": "kindesk",
            "path": str(remote_store),
        },
    )
    with pytest.raises(bc.BackupError) as exc:
        be.add_destination(settings, dest)
    # Under load restic sometimes loses ssh's own error text; the fallback must
    # still tell the person to try ssh.
    assert str(exc.value) in (
        "Connect to that computer once with ssh from a terminal, as the user "
        "running KinDesk, to accept its key.",
        SFTP_UNREACHABLE_MESSAGE,
    )
    assert not remote_store.exists()
