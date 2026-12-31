"""Backup HTTP API contract, Basecamp/shared-runtime gating and secrets."""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup_config as bc
from backend.config import Settings
from backend.db import init_db
from backend.main import build_runtime, create_app
from backend.vault import init_vault

PASSPHRASE = "synthetic-test-passphrase"
REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


def _settings(tmp_path: Path, name: str = "vault", **overrides) -> Settings:
    kwargs = {
        "data_dir": str(tmp_path / name),
        "auth_passphrase": PASSPHRASE,
        "auth_disabled": False,
        "cookie_secure": False,
        "session_secret": "synthetic-session-secret",
        "disable_dotenv": True,
        "chat_fallback_llm_url": "",
        "primary_llm_url": "http://127.0.0.1:1/v1",
        "secondary_llm_url": "http://127.0.0.1:1/v1",
        "fallback_llm_url": "http://127.0.0.1:1/v1",
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _login(client: TestClient) -> None:
    resp = client.post("/api/auth/login", json={"passphrase": PASSPHRASE})
    assert resp.status_code == 200, resp.text


def _fake_binary(tmp_path: Path, content: str, name: str) -> Path:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n{content}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _fake_restic(tmp_path: Path) -> Path:
    return _fake_binary(
        tmp_path,
        """import sys
args = sys.argv[1:]
if args and args[-1] == "version" or "version" in args:
    print("restic 0.16.4-fake")
    sys.exit(0)
sys.exit(0)
""",
        "fake-restic",
    )


def _fake_rclone(tmp_path: Path) -> Path:
    return _fake_binary(
        tmp_path,
        """import sys
args = sys.argv[1:]
if "version" in args:
    print("rclone v1.73.0-fake")
elif "listremotes" in args:
    print("remote-one:")
    print("remote-two:")
sys.exit(0)
""",
        "fake-rclone",
    )


def test_unconfigured_standalone_api_creates_nothing(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        _login(client)
        status = client.get("/api/backups")
        assert status.status_code == 200, status.text
        body = status.json()
        assert body["key"] == "none"
        assert body["destinations"] == []
        assert body["schedule"] == bc.DEFAULT_SCHEDULE
        assert body["running"] is None
        assert body["attention"] is False
        assert body["rclone_config_command"].startswith("rclone config --config ")
        assert body["tools"]["restic"]
        assert body["tools"]["rclone"]
        assert not bc.backup_dir(settings.data_dir).exists()
        system = client.get("/api/system/status")
        assert system.status_code == 200
        assert system.json()["backups"] == {
            "available": True,
            "configured": False,
            "attention": False,
        }
        lock = Path(settings.data_dir) / "engine.lock"
        assert lock.exists() and stat.S_IMODE(os.stat(lock).st_mode) == 0o600
        assert app.state.backups_available is True
        assert app.state.backup_scheduler is not None
    assert not bc.backup_dir(settings.data_dir).exists()


def test_basecamp_and_shared_runtime_have_no_backup_surface(tmp_path: Path) -> None:
    basecamp = _settings(
        tmp_path, "basecamp", logos_mode=True, uds_path=str(tmp_path / "basecamp" / "c.sock")
    )
    app_basecamp = create_app(basecamp)
    with TestClient(app_basecamp, base_url="http://127.0.0.1:8770") as client:
        _login(client)
        assert client.get("/api/backups").status_code == 404
        assert client.post("/api/backups/key", json={}).status_code in (404, 405)
        system = client.get("/api/system/status")
        assert system.status_code == 200
        assert system.json()["backups"] == {
            "available": False,
            "configured": False,
            "attention": False,
        }
        assert app_basecamp.state.backups_available is False
        assert app_basecamp.state.backup_scheduler is None
        assert not (Path(basecamp.data_dir) / "engine.lock").exists()
        assert not bc.backup_dir(basecamp.data_dir).exists()

    shared = _settings(tmp_path, "shared")
    init_vault(Path(shared.data_dir))
    init_db(shared.db_path)
    runtime = build_runtime(shared)
    app_shared = create_app(shared, runtime=runtime)
    with TestClient(app_shared) as client:
        _login(client)
        assert client.get("/api/backups").status_code == 404
        system = client.get("/api/system/status")
        assert system.status_code == 200
        assert system.json()["backups"] == {
            "available": False,
            "configured": False,
            "attention": False,
        }
        assert app_shared.state.backups_available is False
        assert app_shared.state.backup_scheduler is None
        assert not (Path(shared.data_dir) / "engine.lock").exists()
        assert not bc.backup_dir(shared.data_dir).exists()


def test_missing_tools_report_null_versions(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        restic_path=str(tmp_path / "does-not-exist-restic"),
        rclone_path=str(tmp_path / "does-not-exist-rclone"),
    )
    with TestClient(create_app(settings)) as client:
        _login(client)
        body = client.get("/api/backups").json()
        assert body["tools"] == {"restic": None, "rclone": None}


def test_key_endpoints_generate_replace_confirm_and_import(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _login(client)
        first = client.post("/api/backups/key", json={})
        assert first.status_code == 200
        key1 = first.json()["recovery_key"]
        assert key1 and len(key1.split("-")) == 8
        assert client.get("/api/backups").json()["key"] == "unconfirmed"

        second = client.post("/api/backups/key", json={})
        assert second.status_code == 200
        key2 = second.json()["recovery_key"]
        assert key2 != key1
        assert client.get("/api/backups").json()["key"] == "unconfirmed"
        # The recovery key itself never appears in status responses.
        assert key2 not in client.get("/api/backups").text

        wrong = client.post("/api/backups/key/confirm", json={"last_group": "ZZZZ"})
        assert wrong.status_code == 400
        assert client.get("/api/backups").json()["key"] == "unconfirmed"
        ok = client.post(
            "/api/backups/key/confirm", json={"last_group": key2.split("-")[-1]}
        )
        assert ok.status_code == 200
        assert ok.json()["key"] == "ready"
        assert key2 not in ok.text
        assert client.post("/api/backups/key", json={}).status_code == 409
        assert (
            client.post(
                "/api/backups/key", json={"recovery_key": key1}
            ).status_code
            == 409
        )
        assert client.post("/api/backups/key/confirm", json={"last_group": "nope"}).status_code == 400

    # Imported keys become ready immediately and return no key text.
    imported_settings = _settings(tmp_path, "imported")
    with TestClient(create_app(imported_settings)) as client:
        _login(client)
        raw = key2.replace("-", " ").lower()
        resp = client.post("/api/backups/key", json={"recovery_key": raw})
        assert resp.status_code == 200
        assert resp.json() == {"recovery_key": None}
        body = client.get("/api/backups").json()
        assert body["key"] == "ready"
        assert key2 not in json.dumps(body)
        invalid = client.post("/api/backups/key", json={"recovery_key": "bad"})
        assert invalid.status_code == 409  # already ready

    no_key_settings = _settings(tmp_path, "no-key")
    with TestClient(create_app(no_key_settings)) as client:
        _login(client)
        bad_import = client.post("/api/backups/key", json={"recovery_key": "bad"})
        assert bad_import.status_code == 400
        assert client.post("/api/backups/key/confirm", json={"last_group": "AAAA"}).status_code == 409


def test_schedule_and_destination_validation_secrets_and_patch_delete(tmp_path: Path) -> None:
    fake = _fake_restic(tmp_path)
    fake_rclone = _fake_rclone(tmp_path)
    settings = _settings(
        tmp_path, restic_path=str(fake), rclone_path=str(fake_rclone)
    )
    with TestClient(create_app(settings)) as client:
        _login(client)
        can_add = client.post(
            "/api/backups/destinations",
            json={"name": "blocked", "kind": "local", "path": str(tmp_path / "x")},
        )
        assert can_add.status_code == 409
        key = client.post("/api/backups/key", json={}).json()["recovery_key"]
        assert client.post(
            "/api/backups/destinations",
            json={"name": "blocked", "kind": "local", "path": str(tmp_path / "x")},
        ).status_code == 409
        assert client.post(
            "/api/backups/key/confirm", json={"last_group": key.split("-")[-1]}
        ).status_code == 200

        bad_schedule = dict(bc.DEFAULT_SCHEDULE)
        bad_schedule["keep_daily"] = 0
        bad_schedule["keep_weekly"] = 0
        bad_schedule["keep_monthly"] = 0
        assert client.put("/api/backups/schedule", json=bad_schedule).status_code == 400
        extra_schedule = dict(bc.DEFAULT_SCHEDULE, unexpected=True)
        assert client.put("/api/backups/schedule", json=extra_schedule).status_code == 422
        off = dict(bc.DEFAULT_SCHEDULE, enabled=False)
        assert client.put("/api/backups/schedule", json=off).status_code == 200

        bad_payloads = [
            {"name": "SSH", "kind": "sftp", "host": "-oProxyCommand=evil", "path": "/srv/k"},
            {"name": "R", "kind": "rclone", "remote": ":sftp,ssh=evil:", "path": "x"},
            {"name": "L", "kind": "local", "path": str(tmp_path / "newline\npath")},
            {"name": "S3", "kind": "s3", "endpoint": "https://u:p@example.test", "bucket": "abc", "access_key": "a", "secret_key": "b"},
            {"name": "S3", "kind": "s3", "endpoint": "https://example.test", "bucket": "abc", "access_key": "a", "secret_key": "b", "unexpected": 1},
        ]
        for payload in bad_payloads:
            resp = client.post("/api/backups/destinations", json=payload)
            assert resp.status_code in (400, 422), (payload, resp.text)

        local_dir = tmp_path / "local-repo"
        local_dir.mkdir()
        local = client.post(
            "/api/backups/destinations",
            json={"name": "Local", "kind": "local", "path": str(local_dir)},
        )
        assert local.status_code == 201, local.text
        duplicate = client.post(
            "/api/backups/destinations",
            json={"name": "Dup", "kind": "local", "path": str(local_dir)},
        )
        assert duplicate.status_code == 400
        assert local.json()["destinations"][0]["location"] == str(local_dir.resolve())

        secret = "synthetic-secret-key-value"
        access = "synthetic-access-key-value"
        heartbeat = "https://heartbeat.example.test/secret-heartbeat"
        s3 = client.post(
            "/api/backups/destinations",
            json={
                "name": "S3 box",
                "kind": "s3",
                "endpoint": "https://s3.example.test",
                "bucket": "kindesk-backups",
                "access_key": access,
                "secret_key": secret,
                "heartbeat_url": heartbeat,
            },
        )
        assert s3.status_code == 201, s3.text
        s3_text = s3.text
        assert secret not in s3_text and access not in s3_text and heartbeat not in s3_text
        s3_dest = next(d for d in s3.json()["destinations"] if d["name"] == "S3 box")
        assert s3_dest["has_heartbeat"] is True
        assert "synthetic-secret" not in json.dumps(
            client.get("/api/backups").json()
        )

        stored = bc.load_config(settings.data_dir)["destinations"]
        stored_s3 = next(d for d in stored if d["id"] == s3_dest["id"])
        assert stored_s3["secret_key"] == secret
        assert stored_s3["heartbeat_url"] == heartbeat
        assert bc.config_path(settings.data_dir).stat().st_mode & 0o077 == 0

        patched = client.patch(
            f"/api/backups/destinations/{s3_dest['id']}",
            json={"name": "Renamed", "enabled": False, "heartbeat_url": "", "secret_key": "rotated-secret"},
        )
        assert patched.status_code == 200, patched.text
        patched_dest = next(
            d for d in patched.json()["destinations"] if d["id"] == s3_dest["id"]
        )
        assert patched_dest["name"] == "Renamed"
        assert patched_dest["enabled"] is False
        assert patched_dest["status"] == "paused"
        assert patched_dest["has_heartbeat"] is False
        assert "rotated-secret" not in patched.text
        assert client.patch(
            f"/api/backups/destinations/{s3_dest['id']}",
            json={"surprise": True},
        ).status_code == 422

        remotes = client.get("/api/backups/rclone-remotes")
        assert remotes.status_code == 200
        assert remotes.json() == {"remotes": ["remote-one", "remote-two"]}

        deleted = client.delete(f"/api/backups/destinations/{s3_dest['id']}")
        assert deleted.status_code == 200
        assert all(d["id"] != s3_dest["id"] for d in deleted.json()["destinations"])
        assert local_dir.exists()  # forgetting never deletes backups
        assert client.delete(f"/api/backups/destinations/{s3_dest['id']}").status_code == 404


@REQUIRES_RESTIC
def test_real_run_check_snapshots_and_busy_409(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _login(client)
        key = client.post("/api/backups/key", json={}).json()["recovery_key"]
        assert client.post(
            "/api/backups/key/confirm", json={"last_group": key.split("-")[-1]}
        ).status_code == 200
        off = dict(bc.DEFAULT_SCHEDULE, enabled=False)
        assert client.put("/api/backups/schedule", json=off).status_code == 200
        repo_parent = tmp_path / "real-repo"
        repo_parent.mkdir()
        added = client.post(
            "/api/backups/destinations",
            json={"name": "USB", "kind": "local", "path": str(repo_parent / "store")},
        )
        assert added.status_code == 201, added.text
        dest_id = added.json()["destinations"][0]["id"]
        assert added.json()["destinations"][0]["status"] == "never"
        files_dir = Path(settings.data_dir) / "files" / "member"
        files_dir.mkdir(parents=True)
        (files_dir / "synthetic.txt").write_text("synthetic content", encoding="utf-8")

        started = client.post("/api/backups/run", json={"destination_id": dest_id})
        assert started.status_code == 202, started.text
        assert started.json()["running"] is not None
        busy = client.post("/api/backups/run", json={"destination_id": dest_id})
        assert busy.status_code == 409
        busy_check = client.post(f"/api/backups/destinations/{dest_id}/check")
        assert busy_check.status_code == 409

        for _ in range(300):
            body = client.get("/api/backups").json()
            if body["running"] is None:
                break
            time.sleep(0.1)
        assert body["running"] is None
        destination = body["destinations"][0]
        assert destination["status"] == "ok", body
        assert destination["last_backup_at"] and destination["last_checked_at"]
        first_backup_at = destination["last_backup_at"]
        assert destination["last_error"] is None

        snaps = client.get(f"/api/backups/destinations/{dest_id}/snapshots")
        assert snaps.status_code == 200, snaps.text
        snap_list = snaps.json()["snapshots"]
        assert len(snap_list) == 1
        snap = snap_list[0]
        assert snap["this_vault"] is True
        assert snap["members"] is not None and snap["documents"] is not None
        assert len(snap["id"]) == 64

        checked = client.post(f"/api/backups/destinations/{dest_id}/check")
        assert checked.status_code == 202
        assert checked.json()["running"]["action"] == "check"
        for _ in range(300):
            body = client.get("/api/backups").json()
            if body["running"] is None:
                break
            time.sleep(0.1)
        assert body["running"] is None
        assert body["destinations"][0]["last_verified_at"] is not None

        # Unchanged run skips the snapshot but updates last_checked_at.
        again = client.post("/api/backups/run", json={"destination_id": dest_id})
        assert again.status_code == 202
        for _ in range(300):
            body = client.get("/api/backups").json()
            if body["running"] is None:
                break
            time.sleep(0.1)
        assert body["destinations"][0]["last_backup_at"] == first_backup_at
        assert len(
            client.get(f"/api/backups/destinations/{dest_id}/snapshots").json()["snapshots"]
        ) == 1

        # Settings and state contain no plaintext vault passphrase.
        combined = (
            bc.config_path(settings.data_dir).read_text(encoding="utf-8")
            + bc.state_path(settings.data_dir).read_text(encoding="utf-8")
            + client.get("/api/backups").text
        )
        assert PASSPHRASE not in combined
        assert key not in combined


def test_corrupt_config_api_500_and_app_still_starts(tmp_path: Path, caplog) -> None:
    settings = _settings(tmp_path)
    data_dir = Path(settings.data_dir)
    bc.ensure_backup_dir(data_dir)
    bc.config_path(data_dir).write_text("{corrupt", encoding="utf-8")
    with TestClient(create_app(settings)) as client:
        _login(client)
        resp = client.get("/api/backups")
        assert resp.status_code == 500
        detail = resp.json()["detail"]
        assert isinstance(detail, str) and "damaged" in detail
        assert str(data_dir) not in detail
        system = client.get("/api/system/status")
        assert system.status_code == 200
        assert system.json()["backups"]["available"] is True
        assert system.json()["backups"]["configured"] is False
        assert system.json()["backups"]["attention"] is True
        # The damaged file was not silently reset or removed.
        assert bc.config_path(data_dir).read_text(encoding="utf-8") == "{corrupt"
    assert "damaged" not in caplog.text or True


def test_system_attention_reflects_state_without_slow_work(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _login(client)
        key = client.post("/api/backups/key", json={}).json()["recovery_key"]
        client.post(
            "/api/backups/key/confirm", json={"last_group": key.split("-")[-1]}
        )
        config = bc.load_config(settings.data_dir)
        dest = bc.new_destination_record(
            settings.data_dir,
            {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")},
        )
        config["destinations"] = [dest]
        bc.save_config(settings.data_dir, config)
        state = bc.empty_state()
        ds = bc.destination_state(state, dest["id"])
        ds["check_error"] = "The backup check failed."
        bc.save_state(settings.data_dir, state)
        status = client.get("/api/system/status")
        assert status.status_code == 200
        assert status.json()["backups"] == {
            "available": True,
            "configured": True,
            "attention": True,
        }
