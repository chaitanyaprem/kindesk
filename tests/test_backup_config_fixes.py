"""Review fixes: config loading, key safety, attention/configured, duplicate names."""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup_config as bc
from backend import backup_engine as be
from backend.main import create_app
from tests import backup_support as sup


def _manual_local(data_dir: Path, name: str, path: str, dest_id: str) -> dict:
    return {
        "id": dest_id,
        "name": name,
        "kind": "local",
        "path": path,
        "heartbeat_url": None,
        "enabled": True,
        "created_at": "2025-01-01T00:00:00+00:00",
    }


def test_load_config_does_not_resolve_paths_or_block_on_mounts(tmp_path: Path, monkeypatch) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(outside / "store")}
    )
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    bc.save_config(data_dir, config)

    def fail_resolve(self, *args, **kwargs):
        raise AssertionError("load/save config must not resolve paths")

    monkeypatch.setattr(Path, "resolve", fail_resolve)
    loaded = bc.load_config(data_dir)
    assert loaded is not None
    assert loaded["destinations"][0]["path"] == str(outside / "store")
    saved = bc.save_config(data_dir, loaded)
    assert saved["destinations"][0]["path"] == str(outside / "store")


def test_odd_local_path_does_not_damage_config_and_only_that_destination_fails(
    tmp_path: Path,
) -> None:
    script, _ = sup.fake_restic(
        tmp_path,
        """
if "backup" in args:
    print(json.dumps({"message_type": "summary", "snapshot_id": "a" * 64}))
sys.exit(0)
""",
    )
    settings = sup.settings(tmp_path, restic_path=str(script))
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    valid = bc.new_destination_record(
        data_dir, {"name": "Good", "kind": "local", "path": str(outside / "store")}
    )
    inside = _manual_local(data_dir, "Inside", str(data_dir / "inside"), "2" * 16)
    config = bc.ensure_config(data_dir)
    config["destinations"] = [valid, inside]
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    loaded = bc.load_config(data_dir)
    assert loaded is not None and len(loaded["destinations"]) == 2

    results = be.run_backup_pass(settings)
    by_id = {item["destination_id"]: item for item in results}
    assert by_id[valid["id"]]["ok"] is True
    assert by_id[valid["id"]]["changed"] is True
    assert by_id[inside["id"]]["ok"] is False
    assert "outside the KinDesk vault" in by_id[inside["id"]]["error"]
    state = bc.load_state(data_dir)
    assert state["destinations"][inside["id"]]["backup_error"]
    assert state["destinations"][valid["id"]]["backup_error"] is None


def test_symlink_appearing_after_add_does_not_change_stored_path(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    outside = tmp_path / "outside-link"
    outside.symlink_to(data_dir)
    dest = _manual_local(data_dir, "Linked", str(outside), "3" * 16)
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    bc.save_config(data_dir, config)

    loaded = bc.load_config(data_dir)
    assert loaded is not None
    assert loaded["destinations"][0]["path"] == str(outside)
    assert bc.display_location(loaded["destinations"][0]) == str(outside)
    # The overlap is caught when a pass starts, as that destination's failure.
    script, _ = sup.fake_restic(tmp_path, "sys.exit(0)")
    settings.restic_path = str(script)
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    results = be.run_backup_pass(settings)
    assert results[0]["ok"] is False
    assert "outside the KinDesk vault" in results[0]["error"]


def test_lost_key_with_destinations_refuses_generation_but_allows_import(
    tmp_path: Path,
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    saved_key = sup.ready_key(data_dir)
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")}
    )
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    bc.key_path(data_dir).unlink()

    with pytest.raises(bc.KeyRequiredError) as exc:
        bc.set_generated_key(data_dir)
    assert str(exc.value) == "Enter your saved recovery key to continue."

    with TestClient(create_app(settings)) as client:
        assert client.post(
            "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
        ).status_code == 200
        refused = client.post("/api/backups/key", json={})
        assert refused.status_code == 409
        assert refused.json()["detail"] == "Enter your saved recovery key to continue."
        assert client.get("/api/backups").json()["key"] == "none"
        imported = client.post(
            "/api/backups/key", json={"recovery_key": saved_key.lower().replace("-", " ")}
        )
        assert imported.status_code == 200
        assert imported.json() == {"recovery_key": None}
        assert client.get("/api/backups").json()["key"] == "ready"


def test_non_ascii_confirm_and_empty_key_import(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    key = sup.ready_key(data_dir)
    assert bc.confirm_recovery_key(data_dir, "éééé") is False

    # A key file with surrounding whitespace still reads normally.
    bc.key_path(data_dir).write_text(f"  {key}\n", encoding="utf-8")
    assert bc.read_recovery_key(data_dir) == key
    assert bc.confirm_recovery_key(data_dir, key.split("-")[-1]) is True

    other = sup.settings(tmp_path, "other")
    with TestClient(create_app(other)) as client:
        assert client.post(
            "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
        ).status_code == 200
        resp = client.post("/api/backups/key", json={"recovery_key": ""})
        assert resp.status_code == 400
        assert client.get("/api/backups").json()["key"] == "none"
        generated = client.post("/api/backups/key", json={}).json()["recovery_key"]
        bad_confirm = client.post(
            "/api/backups/key/confirm", json={"last_group": "éééé"}
        )
        assert bad_confirm.status_code == 400
        ok = client.post(
            "/api/backups/key/confirm", json={"last_group": generated.split("-")[-1]}
        )
        assert ok.status_code == 200 and ok.json()["key"] == "ready"


@pytest.mark.parametrize("damaged", ["config", "state", "key"])
def test_system_status_attention_true_for_damaged_files(tmp_path: Path, damaged: str) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    key = sup.ready_key(data_dir)
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")}
    )
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    bc.save_state(data_dir, bc.empty_state())
    if damaged == "config":
        bc.config_path(data_dir).write_text("{bad", encoding="utf-8")
    elif damaged == "state":
        bc.state_path(data_dir).write_text("{bad", encoding="utf-8")
    else:
        bc.key_path(data_dir).write_text("not a key", encoding="utf-8")
    with TestClient(create_app(settings)) as client:
        assert client.post(
            "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
        ).status_code == 200
        body = client.get("/api/system/status").json()["backups"]
        assert body["available"] is True
        assert body["attention"] is True
        assert body["configured"] is False


def test_system_configured_flag_requires_ready_key_enabled_dest_and_schedule(
    tmp_path: Path,
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")}
    )
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    with TestClient(create_app(settings)) as client:
        client.post(
            "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
        )
        assert client.get("/api/system/status").json()["backups"]["configured"] is False
        off = dict(bc.DEFAULT_SCHEDULE, enabled=True)
        assert client.put("/api/backups/schedule", json=off).status_code == 200
        assert client.get("/api/system/status").json()["backups"]["configured"] is True


def test_duplicate_destination_names_rejected_case_insensitively(tmp_path: Path) -> None:
    script, _ = sup.fake_restic(tmp_path, """
if "version" in args:
    print("restic 0.16.4-fake")
sys.exit(0)
""")
    settings = sup.settings(tmp_path, restic_path=str(script))
    with TestClient(create_app(settings)) as client:
        client.post("/api/auth/login", json={"passphrase": "synthetic-test-passphrase"})
        key = client.post("/api/backups/key", json={}).json()["recovery_key"]
        client.post("/api/backups/key/confirm", json={"last_group": key.split("-")[-1]})
        off = dict(bc.DEFAULT_SCHEDULE, enabled=False)
        client.put("/api/backups/schedule", json=off)
        one = tmp_path / "one"
        two = tmp_path / "two"
        one.mkdir()
        two.mkdir()
        first = client.post(
            "/api/backups/destinations",
            json={"name": "Alpha", "kind": "local", "path": str(one)},
        )
        assert first.status_code == 201, first.text
        duplicate = client.post(
            "/api/backups/destinations",
            json={"name": " alpha ", "kind": "local", "path": str(two)},
        )
        assert duplicate.status_code == 400
        second = client.post(
            "/api/backups/destinations",
            json={"name": "Beta", "kind": "local", "path": str(two)},
        )
        assert second.status_code == 201, second.text
        second_id = next(
            d["id"] for d in second.json()["destinations"] if d["name"] == "Beta"
        )
        rename = client.patch(
            f"/api/backups/destinations/{second_id}", json={"name": "ALPHA"}
        )
        assert rename.status_code == 400
        assert len(bc.load_config(settings.data_dir)["destinations"]) == 2


def test_missing_key_with_destinations_raises_attention(tmp_path: Path) -> None:
    from backend import backup_scheduler as sched

    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")}
    )
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    bc.save_config(data_dir, config)
    bc.key_path(data_dir).unlink()
    configured, attention = sched.backup_system_flags(settings)
    assert configured is False
    assert attention is True
    with TestClient(create_app(settings)) as client:
        client.post(
            "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
        )
        status = client.get("/api/system/status").json()
        assert status["backups"]["available"] is True
        assert status["backups"]["attention"] is True
        backups = client.get("/api/backups").json()
        assert backups["key"] == "none"
        assert backups["destinations"]
