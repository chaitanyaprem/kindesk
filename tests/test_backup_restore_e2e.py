"""Real uvicorn E2E: restore from the page restarts in place with the same PID."""
from __future__ import annotations

import io
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from tests import backup_support as sup

PASSPHRASE = "synthetic-test-passphrase"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_health(base: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base}/api/health", timeout=1.0)
            if resp.status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise AssertionError("server did not become healthy")


def _login(client: httpx.Client) -> None:
    resp = client.post("/api/auth/login", json={"passphrase": PASSPHRASE})
    assert resp.status_code == 200, resp.text


def _tiny_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (220, 220, 220)).save(buf, "PNG")
    return buf.getvalue()


@REQUIRES_RESTIC
def test_uvicorn_restore_restarts_same_pid_and_restores_old_data(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("KINDESK_")}
    env.update(
        {
            "KINDESK_DATA_DIR": str(data_dir),
            "KINDESK_AUTH_PASSPHRASE": PASSPHRASE,
            "KINDESK_SESSION_SECRET": "synthetic-session-secret",
            "KINDESK_DISABLE_DOTENV": "true",
            "KINDESK_CHAT_FALLBACK_LLM_URL": "",
            "KINDESK_PRIMARY_LLM_URL": "http://127.0.0.1:1/v1",
            "KINDESK_SECONDARY_LLM_URL": "http://127.0.0.1:1/v1",
            "KINDESK_FALLBACK_LLM_URL": "http://127.0.0.1:1/v1",
        }
    )
    log_path = tmp_path / "uvicorn.log"
    log_file = log_path.open("wb")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "backend.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    original_pid = proc.pid
    try:
        _wait_health(base)
        with httpx.Client(base_url=base, timeout=15.0) as client:
            _login(client)
            key_resp = client.post("/api/backups/key", json={})
            key = key_resp.json()["recovery_key"]
            assert client.post(
                "/api/backups/key/confirm",
                json={"last_group": key.split("-")[-1]},
            ).status_code == 200
            off = dict(sup.bc.DEFAULT_SCHEDULE, enabled=False)
            assert client.put("/api/backups/schedule", json=off).status_code == 200
            repo_parent = tmp_path / "repo"
            repo_parent.mkdir()
            added = client.post(
                "/api/backups/destinations",
                json={"name": "USB", "kind": "local", "path": str(repo_parent / "store")},
            )
            assert added.status_code == 201, added.text
            dest_id = added.json()["destinations"][0]["id"]

            member = client.post(
                "/api/members", json={"name": "Old Synthetic", "relationship": "self"}
            ).json()
            member_id = member["id"]
            upload = client.post(
                f"/api/members/{member_id}/documents",
                files={"file": ("tiny.png", _tiny_png(), "image/png")},
            )
            assert upload.status_code == 201, upload.text
            doc_id = upload.json()["document"]["id"]
            # Wait for the upload job to settle so the backup is stable.
            for _ in range(100):
                status = client.get(
                    f"/api/members/{member_id}/documents/{doc_id}/status"
                ).json()
                if status.get("status") in ("completed", "failed", "not_analyzed"):
                    break
                time.sleep(0.05)
            old_file = data_dir / "files" / member_id / "old-note.txt"
            old_file.parent.mkdir(parents=True, exist_ok=True)
            old_file.write_text("old file", encoding="utf-8")

            run = client.post("/api/backups/run", json={"destination_id": dest_id})
            assert run.status_code == 202, run.text
            for _ in range(300):
                body = client.get("/api/backups").json()
                if body["running"] is None:
                    break
                time.sleep(0.05)
            assert body["destinations"][0]["status"] == "ok", body
            snapshots = client.get(
                f"/api/backups/destinations/{dest_id}/snapshots"
            ).json()["snapshots"]
            assert len(snapshots) == 1
            snapshot_id = snapshots[0]["id"]

            # Change the live vault after the backup.
            newer = client.post(
                "/api/members", json={"name": "Newer Synthetic", "relationship": "child"}
            )
            assert newer.status_code == 201
            extra = data_dir / "files" / member_id / "extra.txt"
            extra.write_text("extra after backup", encoding="utf-8")
            old_file.write_text("changed after backup", encoding="utf-8")

            # Open a streaming SSE connection to exercise restart shutdown.
            stream_ready = threading.Event()
            stream_closed = threading.Event()
            stream_error: list[BaseException] = []

            def open_stream() -> None:
                try:
                    with httpx.Client(base_url=base, timeout=30.0) as stream_client:
                        _login(stream_client)
                        with stream_client.stream(
                            "GET",
                            f"/api/members/{member_id}/documents/{doc_id}/events",
                        ) as response:
                            assert response.status_code == 200
                            stream_ready.set()
                            for _chunk in response.iter_bytes():
                                pass
                except BaseException as exc:  # noqa: BLE001
                    stream_error.append(exc)
                finally:
                    stream_closed.set()

            stream_thread = threading.Thread(target=open_stream, daemon=True)
            stream_thread.start()
            assert stream_ready.wait(timeout=5), stream_error

            prepared = client.post(
                "/api/backups/restore/prepare",
                json={
                    "destination_id": dest_id,
                    "snapshot_id": snapshot_id,
                    "passphrase": PASSPHRASE,
                },
            )
            assert prepared.status_code == 202, prepared.text
            for _ in range(300):
                body = client.get("/api/backups").json()
                if body["restore"]["state"] == "ready" and body["running"] is None:
                    break
                time.sleep(0.05)
            assert body["restore"]["state"] == "ready", body
            assert body["restore"]["can_restart"] is True

            start = time.monotonic()
            applied = client.post("/api/backups/restore/apply")
            assert applied.status_code == 202, applied.text
            assert applied.json()["restore"]["state"] == "restarting"
            # Wait for the new process image to finish startup and record result.
            deadline = time.monotonic() + 40.0
            last_body = None
            while time.monotonic() < deadline:
                assert proc.poll() is None, (
                    f"uvicorn exited; log:\n{log_path.read_text(errors='replace')[-4000:]}"
                )
                try:
                    probe = httpx.Client(base_url=base, timeout=2.0)
                    try:
                        _login(probe)
                        last_body = probe.get("/api/backups").json()
                    finally:
                        probe.close()
                    if (
                        last_body["restore"]["state"] == "none"
                        and last_body["restore"]["last_result"]
                        and last_body["restore"]["last_result"]["ok"] is True
                    ):
                        break
                except Exception:
                    pass
                time.sleep(0.15)
            assert last_body is not None
            assert last_body["restore"]["last_result"]["ok"] is True
            assert time.monotonic() - start < 20.0
            assert proc.pid == original_pid
            assert proc.poll() is None
            assert stream_closed.wait(timeout=10.0)
            assert time.monotonic() - start < 20.0
            assert not stream_error

        with httpx.Client(base_url=base, timeout=15.0) as client:
            _login(client)
            members = client.get("/api/members").json()
            names = sorted(m["name"] for m in members)
            assert names == ["Old Synthetic"]
            assert old_file.read_text(encoding="utf-8") == "old file"
            assert not extra.exists()
            doc_file = client.get(
                f"/api/members/{member_id}/documents/{doc_id}/file"
            )
            assert doc_file.status_code == 200
            assert doc_file.content == _tiny_png()
            assert list(data_dir.glob("before-restore-*"))
            assert not list(data_dir.glob("restore-ready-*"))
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_file.close()
