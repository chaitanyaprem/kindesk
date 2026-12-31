"""Real uvicorn with two workers applies one confirmed restore safely."""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from backend import backup_restore as br
from backend.config import Settings
from tests.test_backup_restore_concurrency import _confirmed_fixture

PASSPHRASE = "synthetic-test-passphrase"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_uvicorn_two_workers_apply_confirmed_restore(tmp_path: Path) -> None:
    _settings_obj, data_dir, prepared, _marker, _old_dump, _old_files, new_dump, _new_files = (
        _confirmed_fixture(tmp_path, with_wal=False)
    )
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
    log_path = tmp_path / "uvicorn-workers.log"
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
            "--workers",
            "2",
            "--log-level",
            "warning",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30.0
        healthy = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(
                    log_path.read_text(errors="replace")[-4000:]
                )
            try:
                if httpx.get(f"{base}/api/health", timeout=1.0).status_code == 200:
                    healthy = True
                    break
            except Exception:
                pass
            time.sleep(0.1)
        assert healthy, log_path.read_text(errors="replace")[-4000:]
        with httpx.Client(base_url=base, timeout=15.0) as client:
            resp = client.post(
                "/api/auth/login", json={"passphrase": PASSPHRASE}
            )
            assert resp.status_code == 200, resp.text
            members = client.get("/api/members").json()
            assert [m["name"] for m in members] == ["New Member"]
        assert (data_dir / "files" / "m" / "a.txt").read_text(encoding="utf-8") == "new"
        assert not prepared.exists()
        assert not br.restore_marker_path(data_dir).exists()
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=5)
        log_file.close()
