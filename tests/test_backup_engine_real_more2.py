"""Real local restic: one destination down, weekly check and heartbeat."""
from __future__ import annotations

import logging
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_one_destination_down_other_still_succeeds(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    parent = tmp_path / "repos"
    parent.mkdir()
    destinations = []
    repos = []
    for index in range(2):
        repo = parent / f"store{index}"
        dest = bc.new_destination_record(
            data_dir, {"name": f"USB{index}", "kind": "local", "path": str(repo)}
        )
        be.add_destination(settings, dest)
        destinations.append(dest)
        repos.append(repo)
    config = bc.ensure_config(data_dir)
    config["destinations"].extend(destinations)
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    (data_dir / "files" / "a.txt").write_text("one", encoding="utf-8")
    assert all(item["ok"] for item in be.run_backup_pass(settings))
    shutil.rmtree(repos[0])
    (data_dir / "files" / "a.txt").write_text("two", encoding="utf-8")
    results = be.run_backup_pass(settings)
    by_id = {item["destination_id"]: item for item in results}
    assert by_id[destinations[0]["id"]]["ok"] is False
    assert by_id[destinations[1]["id"]]["ok"] is True
    assert by_id[destinations[1]["id"]]["changed"] is True
    assert len(be.fetch_snapshots(settings, destinations[1])) == 2
    state = bc.load_state(data_dir)
    assert state["destinations"][destinations[0]["id"]]["backup_error"]
    assert state["destinations"][destinations[1]["id"]]["backup_error"] is None


@REQUIRES_RESTIC
def test_weekly_check_success_and_failure(tmp_path: Path) -> None:
    settings, dest, repository, _ = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "a.txt").write_text("one", encoding="utf-8")
    assert be.run_backup_pass(settings)[0]["ok"] is True
    ok = be.run_check_pass(settings, dest["id"])
    assert ok["ok"] is True
    state = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state["last_verified_at"]
    assert state["check_error"] is None
    assert state["next_check_at"]

    shutil.rmtree(repository)
    now = datetime.now(timezone.utc)
    failed = be.run_check_pass(settings, dest["id"], now=now)
    assert failed["ok"] is False
    assert failed["transient"] is True
    state = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state["check_error"] is None
    assert state["next_check_at"] == (now + timedelta(hours=6)).isoformat()
    from backend import backup_scheduler as sched

    assert sched.backup_system_flags(settings, now=now)[1] is False

    # The backup pass still fails and the destination becomes overdue.
    config = bc.load_config(data_dir)
    config["schedule"]["alert_after_days"] = 1
    config["schedule"]["enabled"] = True
    bc.save_config(data_dir, config)
    with bc.data_lock():
        state_all = bc.load_state(data_dir)
        state_all["destinations"][dest["id"]]["last_success_at"] = (
            now - timedelta(days=5)
        ).isoformat()
        bc.save_state(data_dir, state_all)
    backup_failed = be.run_backup_pass(settings, now=now)
    assert backup_failed[0]["ok"] is False
    assert "not found" in backup_failed[0]["error"]
    configured, attention = sched.backup_system_flags(settings, now=now)
    assert configured is True
    assert attention is True
