"""Backup CLI: tampered backup verification refusal."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from backend import backup_cli as cli
from backend import backup_config as bc
from backend import backup_engine as be
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_cli_tampered_backup_is_refused(tmp_path: Path, monkeypatch, capsys) -> None:
    settings, dest, repo_path, _ = sup.prepare_cli(tmp_path, monkeypatch)
    data_dir = Path(settings.data_dir)
    assert cli.main(["run", "--destination", "USB"]) == 0
    capsys.readouterr()
    good_id = bc.load_state(data_dir)["destinations"][dest["id"]]["snapshot_id"]

    extracted = tmp_path / "extracted-good"
    be.restore_to_new_directory(settings, dest, good_id, extracted)
    (extracted / "files" / "member" / "note.txt").write_text(
        "tampered content", encoding="utf-8"
    )
    env = be.build_environment(settings, dest, password_file=bc.key_path(data_dir))
    config = bc.load_config(data_dir)
    subprocess.run(
        [
            str(settings.restic_path),
            "-r",
            str(repo_path),
            "backup",
            "--tag",
            "kindesk",
            "--tag",
            f"vault-{config['install_id']}",
            "--tag",
            "members-1",
            "--tag",
            "documents-0",
            "--host",
            "kindesk",
            ".",
        ],
        cwd=str(extracted),
        env=env,
        check=True,
        capture_output=True,
    )
    snapshots = be.fetch_snapshots(settings, dest)
    tampered_id = max(snapshots, key=lambda s: s["time"])["id"]
    assert tampered_id != good_id
    target = tmp_path / "tampered-out"
    (data_dir / "files" / "member" / "note.txt").write_text("live", encoding="utf-8")
    assert cli.main(
        [
            "restore",
            "--destination",
            "USB",
            "--snapshot",
            tampered_id,
            "--target",
            str(target),
            "--yes",
        ]
    ) == 1
    assert "verification" in capsys.readouterr().err.lower()
    assert not target.exists()
    assert (data_dir / "files" / "member" / "note.txt").read_text(encoding="utf-8") == "live"
