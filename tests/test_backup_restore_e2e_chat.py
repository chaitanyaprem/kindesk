"""Real uvicorn: a silent chat stream does not hold up a restore restart."""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from backend import backup_engine as be
from backend import backup_restore as br
from tests import backup_support as sup

PASSPHRASE = "synthetic-test-passphrase"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_health(base: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base}/api/health", timeout=1.0).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise AssertionError("server did not become healthy")


def _login(client: httpx.Client) -> None:
    resp = client.post("/api/auth/login", json={"passphrase": PASSPHRASE})
    assert resp.status_code == 200, resp.text


def _write_ready_restore(data_dir: Path) -> Path:
    prepared = data_dir / "restore-ready-0123456789abcdef"
    prepared.mkdir(mode=0o700)
    db_path = prepared / "kindesk.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE synthetic (x INTEGER)")
        conn.execute("INSERT INTO synthetic(x) VALUES (1)")
        conn.commit()
    finally:
        conn.close()
    os.chmod(db_path, 0o600)
    files_dir = prepared / "files"
    files_dir.mkdir(mode=0o700)
    os.chmod(files_dir, 0o700)
    size, sha = be._hash_file(db_path)
    manifest = {
        "format": 1,
        "created_at": br._iso_utc(),
        "db": {"size": size, "sha256": sha},
        "files": [],
        "members": 0,
        "documents": 0,
    }
    manifest_path = prepared / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    os.chmod(manifest_path, 0o600)
    marker = {
        "version": 1,
        "state": "ready",
        "prepared_name": prepared.name,
        "destination_name": "USB",
        "snapshot_id": "a" * 64,
        "backup_created_at": None,
        "members": 0,
        "documents": 0,
        "created_at": br._iso_utc(),
        "error": None,
    }
    br.save_restore_marker(data_dir, marker)
    return prepared


def test_silent_chat_stream_does_not_block_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    # Silent model server: accepts connections and never answers.
    model_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    model_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    model_sock.bind(("127.0.0.1", 0))
    model_sock.listen(5)
    model_sock.settimeout(0.1)
    model_port = int(model_sock.getsockname()[1])
    accepted = threading.Event()
    stop_model = threading.Event()
    connections: list[socket.socket] = []

    def model_server() -> None:
        while not stop_model.is_set():
            try:
                conn, _addr = model_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            connections.append(conn)
            accepted.set()

    model_thread = threading.Thread(target=model_server, daemon=True)
    model_thread.start()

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
            member = client.post(
                "/api/members", json={"name": "Synthetic Chat", "relationship": "self"}
            )
            assert member.status_code == 201
            member_id = member.json()["id"]
            put = client.put(
                "/api/system/ai-server",
                json={
                    "url": f"http://127.0.0.1:{model_port}",
                    "model": "synthetic-silent",
                    "vision": False,
                },
            )
            assert put.status_code == 200, put.text
            _write_ready_restore(data_dir)

        chat_started = threading.Event()
        chat_closed = threading.Event()
        chat_error: list[BaseException] = []

        def open_chat() -> None:
            try:
                with httpx.Client(base_url=base, timeout=30.0) as chat_client:
                    _login(chat_client)
                    with chat_client.stream(
                        "POST",
                        f"/api/members/{member_id}/chat",
                        json={"message": "hello there"},
                    ) as response:
                        assert response.status_code == 200
                        chat_started.set()
                        for _chunk in response.iter_bytes():
                            pass
            except BaseException as exc:  # noqa: BLE001
                chat_error.append(exc)
            finally:
                chat_closed.set()

        chat_thread = threading.Thread(target=open_chat, daemon=True)
        chat_thread.start()
        assert chat_started.wait(timeout=5), chat_error
        assert accepted.wait(timeout=5), "chat did not connect to the model server"

        with httpx.Client(base_url=base, timeout=15.0) as client:
            _login(client)
            start = time.monotonic()
            applied = client.post("/api/backups/restore/apply")
            assert applied.status_code == 202, applied.text
            assert applied.json()["restore"]["state"] == "restarting"
            deadline = time.monotonic() + 15.0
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
                time.sleep(0.1)
            elapsed = time.monotonic() - start
            assert last_body is not None
            assert last_body["restore"]["last_result"]["ok"] is True
            assert elapsed < 10.0
            assert chat_closed.wait(timeout=10.0 - min(elapsed, 9.0))
            assert time.monotonic() - start < 10.0
            assert proc.pid == original_pid
            assert proc.poll() is None
            assert not chat_error
    finally:
        stop_model.set()
        try:
            model_sock.close()
        except OSError:
            pass
        for conn in connections:
            try:
                conn.close()
            except OSError:
                pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_file.close()
