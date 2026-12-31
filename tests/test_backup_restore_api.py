"""Restore-from-page API: prepare/cancel/apply/start, tamper, auth and Basecamp."""
from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_restore as br
from backend import backup_swap as bswap
from backend import restart
from backend.backup import canonical_db_dump
from backend.config import Settings
from backend.db import init_db
from backend.main import build_runtime, create_app
from backend.vault import init_vault
from tests import backup_support as sup

PASSPHRASE = "synthetic-test-passphrase"
REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


def _login(client: TestClient) -> None:
    resp = client.post("/api/auth/login", json={"passphrase": PASSPHRASE})
    assert resp.status_code == 200, resp.text


def _wait_restore(client: TestClient, *, state: str | None = None, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    body: dict = {}
    while time.monotonic() < deadline:
        body = client.get("/api/backups").json()
        restore = body["restore"]
        if state is not None:
            if restore["state"] == state and body["running"] is None:
                return body
        elif body["running"] is None:
            return body
        time.sleep(0.05)
    raise AssertionError(f"restore did not reach {state!r}: {body}")


def test_wrong_passphrase_and_lockout_for_restore_routes(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _login(client)
        for _ in range(5):
            resp = client.post(
                "/api/backups/restore/prepare",
                json={
                    "destination_id": "missing",
                    "snapshot_id": "a" * 64,
                    "passphrase": "wrong",
                },
            )
            assert resp.status_code == 403
        blocked = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": "missing",
                "snapshot_id": "a" * 64,
                "passphrase": "wrong",
            },
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1
        # delete-previous uses the same counter.
        assert (
            client.post(
                "/api/backups/restore/delete-previous", json={"passphrase": "wrong"}
            ).status_code
            == 429
        )


def test_auth_disabled_does_not_require_passphrase(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path, auth_disabled=True)
    before = tmp_path / "vault" / "before-restore-20250101T000000"
    before.mkdir()
    with TestClient(create_app(settings)) as client:
        body = client.get("/api/backups").json()
        assert body["passphrase_required"] is False
        resp = client.post("/api/backups/restore/delete-previous", json={})
        assert resp.status_code == 200
        assert resp.json()["restore"]["previous_copies"]["count"] == 0
        assert not before.exists()


@REQUIRES_RESTIC
def test_prepare_cancel_ready_apply_next_start_and_dismiss(tmp_path: Path) -> None:
    settings, dest, _repo, _key = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "m").mkdir(parents=True)
    (data_dir / "files" / "m" / "a.txt").write_text("old data", encoding="utf-8")
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    old_files = sup.hash_tree(data_dir / "files")
    assert be.run_backup_pass(settings)[0]["ok"] is True
    snapshot_id = be.fetch_snapshots(settings, dest)[0]["id"]

    (data_dir / "files" / "m" / "a.txt").write_text("live change", encoding="utf-8")
    sup.add_member(data_dir, "Live Change")
    live_dump = canonical_db_dump(data_dir / "kindesk.db")

    with TestClient(create_app(settings)) as client:
        _login(client)
        status = client.get("/api/backups").json()
        assert status["restore"] == {
            "state": "none",
            "destination_name": None,
            "snapshot_id": None,
            "backup_created_at": None,
            "members": None,
            "documents": None,
            "error": None,
            "can_restart": False,
            "last_result": None,
            "previous_copies": {"count": 0, "newest_at": None},
        }
        assert status["passphrase_required"] is True

        prepared = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": snapshot_id,
                "passphrase": PASSPHRASE,
            },
        )
        assert prepared.status_code == 202, prepared.text
        assert prepared.json()["restore"]["state"] in ("preparing", "ready")
        ready = _wait_restore(client, state="ready")
        restore = ready["restore"]
        assert restore["destination_name"] == dest["name"]
        assert restore["snapshot_id"] == snapshot_id
        assert restore["backup_created_at"]
        assert restore["members"] == 0 and restore["documents"] == 0
        assert restore["error"] is None
        prepared_dirs = list(data_dir.glob("restore-ready-*"))
        assert len(prepared_dirs) == 1

        cancelled = client.post("/api/backups/restore/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["restore"]["state"] == "none"
        assert cancelled.json()["restore"]["error"] is None
        assert not list(data_dir.glob("restore-ready-*"))
        assert not br.restore_marker_path(data_dir).exists()

        again = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": snapshot_id,
                "passphrase": PASSPHRASE,
            },
        )
        assert again.status_code == 202
        _wait_restore(client, state="ready")
        applied = client.post("/api/backups/restore/apply")
        assert applied.status_code == 202, applied.text
        body = applied.json()
        assert body["restore"]["state"] == "restarting"
        assert body["restore"]["can_restart"] is False
        assert client.post("/api/backups/restore/cancel").status_code == 409
        assert bc.load_config(data_dir) is not None
        assert json.loads(br.restore_marker_path(data_dir).read_text())["state"] == "confirmed"

    # Next start applies the confirmed restore before opening the database.
    with TestClient(create_app(settings)) as client:
        _login(client)
        body = client.get("/api/backups").json()
        assert body["restore"]["state"] == "none"
        assert body["restore"]["last_result"]["ok"] is True
        assert body["restore"]["previous_copies"]["count"] == 1
        assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
        assert sup.hash_tree(data_dir / "files") == old_files
        before_dirs = list(data_dir.glob("before-restore-*"))
        assert len(before_dirs) == 1
        assert (before_dirs[0] / "files" / "m" / "a.txt").read_text(
            encoding="utf-8"
        ) == "live change"
        before_members = canonical_db_dump(before_dirs[0] / "kindesk.db")["members"]
        assert any(m["name"] == "Live Change" for m in before_members)
        assert not br.restore_marker_path(data_dir).exists()
        dismissed = client.post("/api/backups/restore/dismiss")
        assert dismissed.status_code == 200
        assert dismissed.json()["restore"]["last_result"] is None
        assert dismissed.json()["restore"]["previous_copies"]["count"] == 1


def test_cancel_while_preparing_and_shutdown_cancel(tmp_path: Path, monkeypatch) -> None:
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
    snapshot_id = "a" * 64
    monkeypatch.setattr(
        bswap,
        "fetch_snapshots",
        lambda *args, **kwargs: [
            {
                "id": snapshot_id,
                "time": "2025-01-01T00:00:00Z",
                "tags": ["kindesk", f"vault-x", "members-1", "documents-2"],
            }
        ],
    )
    started = threading.Event()

    def fake_restore(settings_arg, destination, sid, target, *, cancel_token=None):
        started.set()
        while cancel_token is not None and not cancel_token.is_set():
            time.sleep(0.01)
        return {"format": 1, "db": {}, "files": []}

    monkeypatch.setattr(bswap, "restore_into_directory", fake_restore)

    with TestClient(create_app(settings)) as client:
        _login(client)
        prep = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": snapshot_id,
                "passphrase": PASSPHRASE,
            },
        )
        assert prep.status_code == 202
        assert started.wait(timeout=3)
        status = client.get("/api/backups").json()
        assert status["restore"]["state"] == "preparing"
        assert status["running"] == {"destination_id": dest["id"], "action": "restore"}
        assert client.post("/api/backups/run", json={}).status_code == 409
        assert client.post(f"/api/backups/destinations/{dest['id']}/check").status_code == 409
        assert client.post("/api/backups/restore/apply").status_code == 409
        cancelled = client.post("/api/backups/restore/cancel")
        assert cancelled.status_code == 200
        body = _wait_restore(client)
        assert body["restore"]["state"] == "none"
        assert body["running"] is None
        assert not list(data_dir.glob("restore-ready-*"))
        assert not br.restore_marker_path(data_dir).exists()

        # A second prepare is cancelled by shutdown too.
        started.clear()
        prep2 = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": snapshot_id,
                "passphrase": PASSPHRASE,
            },
        )
        assert prep2.status_code == 202
        assert started.wait(timeout=3)

    assert not list(data_dir.glob("restore-ready-*"))
    assert not br.restore_marker_path(data_dir).exists()


def test_snapshot_without_kindesk_tag_is_refused(tmp_path: Path, monkeypatch) -> None:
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
    snapshot_id = "b" * 64
    monkeypatch.setattr(
        bswap,
        "fetch_snapshots",
        lambda *args, **kwargs: [
            {"id": snapshot_id, "time": "2025-01-01T00:00:00Z", "tags": ["other-vault"]}
        ],
    )
    with TestClient(create_app(settings)) as client:
        _login(client)
        resp = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": snapshot_id,
                "passphrase": PASSPHRASE,
            },
        )
        assert resp.status_code == 202
        body = _wait_restore(client)
        assert body["restore"]["state"] == "none"
        assert body["restore"]["error"]
        assert "KinDesk" in body["restore"]["error"]


@REQUIRES_RESTIC
def test_tampered_prepared_copy_refused_on_start_keeps_old_data(tmp_path: Path) -> None:
    settings, dest, _repo, _key = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "a.txt").write_text("old", encoding="utf-8")
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    assert be.run_backup_pass(settings)[0]["ok"] is True
    snapshot_id = be.fetch_snapshots(settings, dest)[0]["id"]
    (data_dir / "files" / "a.txt").write_text("live", encoding="utf-8")

    with TestClient(create_app(settings)) as client:
        _login(client)
        resp = client.post(
            "/api/backups/restore/prepare",
            json={
                "destination_id": dest["id"],
                "snapshot_id": snapshot_id,
                "passphrase": PASSPHRASE,
            },
        )
        assert resp.status_code == 202
        _wait_restore(client, state="ready")
        prepared = next(data_dir.glob("restore-ready-*"))
        (prepared / "files" / "a.txt").write_text("tampered", encoding="utf-8")
        assert client.post("/api/backups/restore/apply").status_code == 202

    with TestClient(create_app(settings)) as client:
        _login(client)
        body = client.get("/api/backups").json()
        assert body["restore"]["state"] == "none"
        assert body["restore"]["last_result"]["ok"] is False
        assert canonical_db_dump(data_dir / "kindesk.db") == old_dump
        assert (data_dir / "files" / "a.txt").read_text(encoding="utf-8") == "live"
        assert not list(data_dir.glob("restore-ready-*"))
        assert not list(data_dir.glob("before-restore-*"))


def test_basecamp_and_shared_runtime_never_touch_restore_json(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    init_vault(data_dir)
    init_db(data_dir / "kindesk.db")
    sup.add_member(data_dir, "Old")
    (data_dir / "files" / "a.txt").write_text("old", encoding="utf-8")
    old_dump = canonical_db_dump(data_dir / "kindesk.db")
    old_files = sup.hash_tree(data_dir / "files")
    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir()
    (prepared / "files").mkdir()
    (data_dir / "backup").mkdir(mode=0o700)
    marker = {
        "version": 1,
        "state": "confirmed",
        "prepared_name": prepared.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": None,
        "documents": None,
        "created_at": br._iso_utc(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)

    basecamp = Settings(
        data_dir=str(data_dir),
        auth_passphrase=PASSPHRASE,
        auth_disabled=False,
        cookie_secure=False,
        session_secret="synthetic-session-secret",
        disable_dotenv=True,
        chat_fallback_llm_url="",
        logos_mode=True,
        uds_path=str(data_dir / "control.sock"),
    )
    with TestClient(create_app(basecamp), base_url="http://127.0.0.1:8770"):
        assert sup.hash_tree(data_dir / "files") == old_files
        members = canonical_db_dump(data_dir / "kindesk.db")["members"]
        assert [m["name"] for m in members] == ["Old"]
        assert br.restore_marker_path(data_dir).exists()
        assert prepared.exists()
        assert not br.restore_result_path(data_dir).exists()

    shared_main = Settings(
        data_dir=str(data_dir),
        auth_passphrase=PASSPHRASE,
        auth_disabled=False,
        cookie_secure=False,
        session_secret="synthetic-session-secret",
        disable_dotenv=True,
        chat_fallback_llm_url="",
    )
    app = create_app(shared_main, runtime=build_runtime(shared_main))
    with TestClient(app):
        assert sup.hash_tree(data_dir / "files") == old_files
        members = canonical_db_dump(data_dir / "kindesk.db")["members"]
        assert [m["name"] for m in members] == ["Old"]
        assert br.restore_marker_path(data_dir).exists()
        assert prepared.exists()
        assert not br.restore_result_path(data_dir).exists()


def test_apply_requires_ready_and_ready_cancel_409_after_restarting(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        _login(client)
        assert client.post("/api/backups/restore/apply").status_code == 409
        assert client.post("/api/backups/restore/cancel").status_code == 200
        # Confirmed marker blocks cancel with 409.
        data_dir = Path(settings.data_dir)
        bc.ensure_backup_dir(data_dir)
        prepared = data_dir / "restore-ready-0123456789abcdef"
        prepared.mkdir()
        marker = {
            "version": 1,
            "state": "confirmed",
            "prepared_name": prepared.name,
            "destination_name": "USB",
            "snapshot_id": "a" * 64,
            "backup_created_at": None,
            "members": None,
            "documents": None,
            "created_at": br._iso_utc(),
            "error": None,
        }
        br.save_restore_marker(data_dir, marker)
        assert client.post("/api/backups/restore/cancel").status_code == 409


def test_can_restart_false_under_pytest_and_testclient() -> None:
    assert restart.can_restart() is False


def _api_backup_setup(tmp_path: Path, monkeypatch=None):
    if monkeypatch is not None:
        script, _log = sup.fake_restic(
            tmp_path,
            """
if "backup" in args:
    print(json.dumps({"message_type": "summary", "snapshot_id": "a" * 64}))
if "snapshots" in args:
    print("[]")
sys.exit(0)
""",
        )
        settings = sup.settings(tmp_path, restic_path=str(script))
    else:
        settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    dest = bc.new_destination_record(
        data_dir,
        {"name": "USB Name", "kind": "local", "path": str(tmp_path / "repo")},
    )
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    return settings, dest, data_dir


@pytest.mark.parametrize("state", ["confirmed", "swapping"])
def test_run_and_check_409_while_restore_waiting(
    tmp_path: Path, state: str
) -> None:
    settings, dest, data_dir = _api_backup_setup(tmp_path)
    with TestClient(create_app(settings)) as client:
        _login(client)
        prepared = None
        marker = {
            "version": 1,
            "state": state,
            "prepared_name": None,
            "before_name": None,
            "old_existed": None,
            "destination_name": "USB Name",
            "snapshot_id": "a" * 64,
            "backup_created_at": None,
            "members": None,
            "documents": None,
            "created_at": br._iso_utc(),
            "error": None,
        }
        prepared = data_dir / "restore-ready-0123456789abcdef"
        prepared.mkdir(mode=0o700)
        marker["prepared_name"] = prepared.name
        if state == "swapping":
            marker["before_name"] = "before-restore-20250101T000000"
            marker["old_existed"] = {
                "kindesk.db": True,
                "kindesk.db-wal": False,
                "kindesk.db-shm": False,
                "files": True,
            }
        br.save_restore_marker(data_dir, marker)
        run = client.post("/api/backups/run", json={"destination_id": dest["id"]})
        assert run.status_code == 409
        assert run.json()["detail"] == "A restore is waiting to finish."
        check = client.post(f"/api/backups/destinations/{dest['id']}/check")
        assert check.status_code == 409
        assert check.json()["detail"] == "A restore is waiting to finish."


def test_ready_restore_still_allows_run_and_check(
    tmp_path: Path, monkeypatch
) -> None:
    settings, dest, data_dir = _api_backup_setup(tmp_path, monkeypatch)
    with TestClient(create_app(settings)) as client:
        _login(client)
        prepared = data_dir / "restore-ready-0123456789abcdef"
        prepared.mkdir(mode=0o700)
        marker = {
            "version": 1,
            "state": "ready",
            "prepared_name": prepared.name,
            "destination_name": "USB Name",
            "snapshot_id": "a" * 64,
            "backup_created_at": None,
            "members": None,
            "documents": None,
            "created_at": br._iso_utc(),
            "error": None,
        }
        br.save_restore_marker(data_dir, marker)
        run = client.post("/api/backups/run", json={"destination_id": dest["id"]})
        assert run.status_code == 202, run.text
        for _ in range(100):
            if client.get("/api/backups").json()["running"] is None:
                break
            time.sleep(0.02)
        check = client.post(f"/api/backups/destinations/{dest['id']}/check")
        assert check.status_code == 202, check.text


def test_run_and_check_accept_ids_only_not_names(tmp_path: Path) -> None:
    settings, dest, _data_dir = _api_backup_setup(tmp_path)
    with TestClient(create_app(settings)) as client:
        _login(client)
        run = client.post("/api/backups/run", json={"destination_id": dest["name"]})
        assert run.status_code == 404
        check = client.post(f"/api/backups/destinations/{dest['name']}/check")
        assert check.status_code == 404
