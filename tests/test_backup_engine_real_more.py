"""Real local restic: add/join/wrong key, deleted backup, live file deletion."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend.db import init_db
from backend.vault import init_vault
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_add_parent_must_exist_and_wrong_key_refused_then_join(tmp_path: Path) -> None:
    settings_a, dest_a, repository, key_a = sup.configured_local(
        tmp_path, name="vault-a", repo_name="repo"
    )
    data_a = Path(settings_a.data_dir)
    (data_a / "files" / "a.txt").write_text("one", encoding="utf-8")
    first = be.run_backup_pass(settings_a)
    assert first[0]["ok"] is True

    settings_b = sup.settings(tmp_path, "vault-b")
    data_b = Path(settings_b.data_dir)
    key_b = sup.ready_key(data_b)
    assert key_b != key_a
    same_dest = bc.new_destination_record(
        data_b, {"name": "USB", "kind": "local", "path": str(repository)}
    )
    with pytest.raises(bc.BackupError) as exc:
        be.add_destination(settings_b, same_dest)
    assert "another recovery key" in str(exc.value)
    assert len(be.fetch_snapshots(settings_a, dest_a)) == 1

    data_c = tmp_path / "vault-c"
    init_vault(data_c)
    init_db(data_c / "kindesk.db")
    settings_c = sup.settings(tmp_path, "vault-c")
    bc.import_recovery_key(data_c, key_a.replace("-", " ").lower())
    join_dest = bc.new_destination_record(
        data_c, {"name": "USB", "kind": "local", "path": str(repository)}
    )
    be.add_destination(settings_c, join_dest)
    snaps = be.fetch_snapshots(settings_c, join_dest)
    assert len(snaps) == 1

    missing_parent = tmp_path / "does-not-exist" / "store"
    dest_missing = bc.new_destination_record(
        data_a, {"name": "Missing", "kind": "local", "path": str(missing_parent)}
    )
    with pytest.raises(bc.BackupError) as exc2:
        be.add_destination(settings_a, dest_missing)
    assert "parent folder" in str(exc2.value)
    assert not missing_parent.parent.exists()


@REQUIRES_RESTIC
def test_repository_deleted_fails_and_is_not_recreated(tmp_path: Path) -> None:
    settings, dest, repository, _ = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "a.txt").write_text("one", encoding="utf-8")
    assert be.run_backup_pass(settings)[0]["ok"] is True
    shutil.rmtree(repository)
    assert not repository.exists()
    (data_dir / "files" / "a.txt").write_text("changed", encoding="utf-8")
    result = be.run_backup_pass(settings)
    assert result[0]["ok"] is False
    assert str(repository) not in result[0]["error"]
    assert not repository.exists()
    state = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state["backup_error"]
    assert "not found" in state["backup_error"] or "could not be reached" in state["backup_error"]


@REQUIRES_RESTIC
def test_deleted_live_file_during_staging_and_live_modes_preserved(tmp_path: Path, monkeypatch) -> None:
    settings, dest, _, _ = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    data_dir = Path(settings.data_dir)
    files_dir = data_dir / "files"
    (files_dir / "sub").mkdir(parents=True)
    os.chmod(files_dir / "sub", 0o700)
    keep = files_dir / "sub" / "keep.txt"
    vanish = files_dir / "sub" / "vanish.txt"
    keep.write_text("keep-content", encoding="utf-8")
    vanish.write_text("vanish-content", encoding="utf-8")
    keep.chmod(0o600)
    vanish.chmod(0o600)
    original_stage = be._stage_live_files

    def stage_and_delete(live: Path, staged: Path) -> None:
        original_stage(live, staged)
        vanish.unlink()

    monkeypatch.setattr(be, "_stage_live_files", stage_and_delete)
    results = be.run_backup_pass(settings)
    assert results[0]["ok"] is True and results[0]["changed"] is True
    assert keep.read_text(encoding="utf-8") == "keep-content"
    assert sup.mode(keep) == 0o600
    assert sup.mode(files_dir / "sub") == 0o700
    assert not vanish.exists()
    assert not be.staging_path(settings).exists()

    restored = tmp_path / "restored"
    be.restore_to_new_directory(settings, dest, results[0]["snapshot_id"], restored)
    assert (restored / "files" / "sub" / "keep.txt").read_text(encoding="utf-8") == "keep-content"
    assert (restored / "files" / "sub" / "vanish.txt").read_text(encoding="utf-8") == "vanish-content"
    assert sup.mode(restored / "files" / "sub" / "keep.txt") == 0o600
    assert sup.mode(restored / "files" / "sub") == 0o700
