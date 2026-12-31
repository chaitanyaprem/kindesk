"""Real local restic: truncated pack, index and snapshot are reported as damaged."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_restic as br
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_truncated_pack_index_and_snapshot_report_damaged(tmp_path: Path) -> None:
    settings, first_dest, repository, _ = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "a.txt").write_text("synthetic" * 100, encoding="utf-8")
    assert be.run_backup_pass(settings)[0]["ok"] is True

    for kind in ("pack", "index", "snapshot"):
        copy_repo = tmp_path / f"damaged-{kind}"
        shutil.copytree(repository, copy_repo)
        if kind == "pack":
            files = [p for p in (copy_repo / "data").rglob("*") if p.is_file()]
            target = max(files, key=lambda p: p.stat().st_size)
        elif kind == "index":
            target = next(p for p in (copy_repo / "index").iterdir() if p.is_file())
        else:
            target = next(p for p in (copy_repo / "snapshots").iterdir() if p.is_file())
        os.chmod(target, 0o600)
        raw = target.read_bytes()
        target.write_bytes(raw[: max(1, len(raw) // 3)])

        dest = bc.new_destination_record(
            data_dir,
            {"name": f"Damaged {kind}", "kind": "local", "path": str(copy_repo)},
        )
        config = bc.load_config(data_dir)
        config["destinations"] = [dest]
        config["schedule"]["enabled"] = False
        bc.save_config(data_dir, config)
        result = be.run_check_pass(settings, dest["id"])
        assert result["ok"] is False
        assert result["transient"] is False
        assert result["error"] == br.DAMAGED_BACKUP_MESSAGE
        state = bc.load_state(data_dir)["destinations"][dest["id"]]
        assert state["check_error"] == br.DAMAGED_BACKUP_MESSAGE
        assert state["check_subset"] == 1
        from backend import backup_scheduler as sched

        assert sched.attention_now(settings) is True
