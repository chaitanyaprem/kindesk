"""Backup CLI: unconfigured behaviour, status, run, list, check, show-key."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from backend import backup_cli as cli
from backend import backup_config as bc
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


def test_cli_unconfigured_show_key_and_logos_mode_refusal(tmp_path: Path, monkeypatch, capsys) -> None:
    data_dir = tmp_path / "unconfigured"
    sup.use_cli_env(monkeypatch, data_dir)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Recovery key: none" in out
    assert not bc.backup_dir(data_dir).exists()
    assert cli.main(["show-key"]) == 1
    assert "No recovery key" in capsys.readouterr().err
    assert not bc.backup_dir(data_dir).exists()

    monkeypatch.setenv("KINDESK_LOGOS_MODE", "true")
    assert cli.main(["status"]) == 1
    assert "Basecamp" in capsys.readouterr().err


@REQUIRES_RESTIC
def test_cli_run_status_list_check_and_show_key(tmp_path: Path, monkeypatch, capsys) -> None:
    _, dest, _, key = sup.prepare_cli(tmp_path, monkeypatch)
    assert cli.main(["show-key"]) == 0
    assert capsys.readouterr().out.strip() == key

    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Recovery key: ready" in out
    assert "USB" in out

    assert cli.main(["run", "--destination", "USB"]) == 0
    assert "backup made" in capsys.readouterr().out
    assert cli.main(["run", "--destination", "USB"]) == 0
    assert "unchanged" in capsys.readouterr().out

    assert cli.main(["list", "--destination", "USB"]) == 0
    out = capsys.readouterr().out
    assert "this vault" in out
    snapshot_id = out.split()[0]
    assert len(snapshot_id) == 64

    assert cli.main(["check", "--destination", "USB"]) == 0
    assert "Backup check passed" in capsys.readouterr().out

    monkeypatch.setenv("KINDESK_DATA_DIR", str(tmp_path / "missing"))
    assert cli.main(["run", "--destination", "USB"]) == 1
    assert "not set up" in capsys.readouterr().err
