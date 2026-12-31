"""Real local restic: unchanged skip, retention, other installs, cleanup retry."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_backup_unchanged_skip_change_retention_and_other_install_kept(tmp_path: Path) -> None:
    settings, dest, repository, _ = sup.configured_local(
        tmp_path,
        schedule_updates={"enabled": False, "keep_daily": 1, "keep_weekly": 0, "keep_monthly": 0},
    )
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "m").mkdir(parents=True)
    (data_dir / "files" / "m" / "a.txt").write_text("one", encoding="utf-8")

    first = be.run_backup_pass(settings)
    assert first[0]["ok"] is True and first[0]["changed"] is True
    snaps = be.fetch_snapshots(settings, dest)
    assert len(snaps) == 1
    first_id = first[0]["snapshot_id"]
    assert snaps[0]["id"] == first_id
    assert "kindesk" in snaps[0]["tags"]
    assert f"vault-{bc.load_config(data_dir)['install_id']}" in snaps[0]["tags"]
    assert "members-0" in snaps[0]["tags"] and "documents-0" in snaps[0]["tags"]
    state = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state["last_backup_at"] and state["last_success_at"]
    assert state["snapshot_id"] == first_id
    assert len(state["fingerprint"]) == 64

    skipped = be.run_backup_pass(settings)
    assert skipped[0]["ok"] is True and skipped[0]["changed"] is False
    assert skipped[0]["skipped"] is True
    assert len(be.fetch_snapshots(settings, dest)) == 1
    state_after_skip = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state_after_skip["last_backup_at"] == state["last_backup_at"]
    assert state_after_skip["snapshot_id"] == first_id

    other_src = tmp_path / "other-install"
    other_src.mkdir()
    (other_src / "other.txt").write_text("other", encoding="utf-8")
    env = be.build_environment(settings, dest, password_file=bc.key_path(data_dir))
    subprocess.run(
        [
            str(settings.restic_path),
            "-r",
            str(repository),
            "backup",
            "--tag",
            "kindesk",
            "--tag",
            "vault-0123456789abcdef",
            "--tag",
            "members-0",
            "--tag",
            "documents-0",
            "--host",
            "kindesk",
            str(other_src),
        ],
        env=env,
        check=True,
        capture_output=True,
    )

    (data_dir / "files" / "m" / "a.txt").write_text("two", encoding="utf-8")
    changed = be.run_backup_pass(settings)
    assert changed[0]["ok"] is True and changed[0]["changed"] is True
    assert changed[0]["snapshot_id"] != first_id
    snaps = be.fetch_snapshots(settings, dest)
    tags_by_id = {snap["id"]: snap.get("tags", []) for snap in snaps}
    other_ids = [sid for sid, tags in tags_by_id.items() if "vault-0123456789abcdef" in tags]
    own_ids = [
        sid
        for sid, tags in tags_by_id.items()
        if f"vault-{bc.load_config(data_dir)['install_id']}" in tags
    ]
    assert len(other_ids) == 1
    assert len(own_ids) == 1
    assert changed[0]["snapshot_id"] in own_ids


@REQUIRES_RESTIC
def test_cleanup_failure_retried_and_cleared_on_unchanged_pass(tmp_path: Path) -> None:
    settings, dest, _, _ = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "a.txt").write_text("one", encoding="utf-8")
    assert be.run_backup_pass(settings)[0]["ok"] is True
    state = bc.load_state(data_dir)
    dest_state = state["destinations"][dest["id"]]
    dest_state["cleanup_error"] = "The backup was made, but old backups could not be cleaned up."
    dest_state["cleanup_error_at"] = be._now_iso()
    bc.save_state(data_dir, state)

    skipped = be.run_backup_pass(settings)
    assert skipped[0]["ok"] is True
    assert skipped[0]["changed"] is False
    assert skipped[0]["skipped"] is True
    assert skipped[0]["error"] is None
    after = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert after["cleanup_error"] is None
    assert after["cleanup_error_at"] is None
