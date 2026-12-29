"""Logos phase 0 — localhost hardening, UDS control app and the dual-server launcher.

100% synthetic data in throwaway ``tmp_path`` vaults only; nothing here reads
``data/`` or ``.env``, and every LLM tier points at a closed port so the suite stays
offline.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path

import httpx
import numpy as np
import pydicom
import pytest
from fastapi.testclient import TestClient
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid

from backend.auth import HandoffTokenStore
from backend.config import DEFAULT_AUTH_PASSPHRASE, Settings
from backend.control import MIN_CONTROL_TOKEN_LENGTH, create_control_app
from backend.launcher import (
    MAX_UDS_PATH_BYTES,
    cleanup_uds_path,
    prepare_uds_path,
    run_dual_server,
)
from backend.main import _validate_auth_settings, build_runtime, create_app

TEST_PASSPHRASE = "synthetic-test-passphrase"
CONTROL_TOKEN = "synthetic-control-token-0123456789"
BROWSER_HOST = "127.0.0.1:8770"
BLOCKED_DETAIL = {"detail": "cross-origin mutation blocked"}


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    kwargs: dict = {
        "data_dir": str(tmp_path / "vault"),
        "auth_passphrase": TEST_PASSPHRASE,
        "auth_disabled": False,
        "cookie_secure": False,
        "session_secret": "synthetic-session-secret",
        "chat_fallback_llm_url": "",
        # Closed port on every tier: health probes fail instantly and stay offline.
        "primary_llm_url": "http://127.0.0.1:1/v1",
        "secondary_llm_url": "http://127.0.0.1:1/v1",
        "fallback_llm_url": "http://127.0.0.1:1/v1",
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _synthetic_dicom() -> bytes:
    """A minimal valid Part-10 MR slice with synthetic pixel data (zero PHI)."""
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = MRImageStorage
    sop_uid = generate_uid()
    file_meta.MediaStorageSOPInstanceUID = sop_uid
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    file_meta.ImplementationClassUID = generate_uid()

    ds = FileDataset(None, {}, file_meta=file_meta, preamble=b"\0" * 128)
    ds.SOPClassUID = MRImageStorage
    ds.SOPInstanceUID = sop_uid
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.PatientName = "SYNTHETIC^PATIENT"
    ds.StudyDate = "20250514"
    ds.StudyDescription = "SYNTHETIC MRI"
    ds.SeriesDescription = "AXIAL T2"
    ds.SeriesNumber = 1
    ds.InstanceNumber = 1
    ds.Modality = "MR"
    ds.BodyPartExamined = "BRAIN"
    ds.InstitutionName = "Synthetic Imaging Center"
    ds.ImagePositionPatient = [0.0, 0.0, 0.0]
    ds.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
    ds.PixelSpacing = [0.5, 0.5]
    ds.SliceThickness = 4.0
    ds.Rows = 16
    ds.Columns = 16
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 1
    ds.RescaleSlope = 1.0
    ds.RescaleIntercept = 0.0
    ds.WindowCenter = 400
    ds.WindowWidth = 800
    ds.PixelData = np.full((16, 16), 400, dtype=np.int16).tobytes()

    buf = io.BytesIO()
    pydicom.dcmwrite(buf, ds, enforce_file_format=True)
    return buf.getvalue()


def _upload_synthetic_study(client: TestClient) -> tuple[str, str, str, str]:
    """Log in, create a member and upload one synthetic DICOM study.

    Returns ``(member_id, doc_id, series_id, instance_id)``.
    """
    login = client.post("/api/auth/login", json={"passphrase": TEST_PASSPHRASE})
    assert login.status_code == 200
    member_id = client.post("/api/members", json={"name": "Synthetic Meera"}).json()["id"]

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("CD_EXPORT/DICOM/IM00001", _synthetic_dicom())
    upload = client.post(
        f"/api/members/{member_id}/dicom/upload",
        files=[("files", ("synthetic_mri.zip", zip_buf.getvalue(), "application/zip"))],
        data={"title": "Synthetic MRI"},
    )
    assert upload.status_code == 201, upload.text
    body = upload.json()
    series = body["series"][0]
    return member_id, body["document"]["id"], series["id"], series["instances"][0]["id"]


# ---------------------------------------------------------------------------
# 1. .env suppression
# ---------------------------------------------------------------------------


def _write_synthetic_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "KINDESK_AUTH_PASSPHRASE=dotenv-passphrase\nKINDESK_PORT=9123\n", encoding="utf-8"
    )


def _clear_kindesk_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "KINDESK_LOGOS_MODE",
        "KINDESK_DISABLE_DOTENV",
        "KINDESK_AUTH_PASSPHRASE",
        "KINDESK_PORT",
        "KINDESK_ALLOWED_HOSTS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_dotenv_is_loaded_from_cwd_by_default(tmp_path: Path, monkeypatch) -> None:
    _write_synthetic_dotenv(tmp_path)
    _clear_kindesk_env(monkeypatch)
    monkeypatch.chdir(tmp_path)

    settings = Settings()
    assert settings.auth_passphrase == "dotenv-passphrase"
    assert settings.port == 9123


@pytest.mark.parametrize("env_name", ["KINDESK_LOGOS_MODE", "KINDESK_DISABLE_DOTENV"])
@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", "on"])
def test_dotenv_never_opened_under_logos_or_disable_flag(
    tmp_path: Path, monkeypatch, env_name: str, value: str
) -> None:
    _write_synthetic_dotenv(tmp_path)
    _clear_kindesk_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(env_name, value)

    settings = Settings()
    assert settings.auth_passphrase == DEFAULT_AUTH_PASSPHRASE
    assert settings.port == 8770


def test_dotenv_suppressed_by_init_kwargs(tmp_path: Path, monkeypatch) -> None:
    _write_synthetic_dotenv(tmp_path)
    _clear_kindesk_env(monkeypatch)
    monkeypatch.chdir(tmp_path)

    assert Settings(logos_mode=True).auth_passphrase == DEFAULT_AUTH_PASSPHRASE
    assert Settings(disable_dotenv=True).auth_passphrase == DEFAULT_AUTH_PASSPHRASE
    # Explicit init kwargs still win, and the flag itself is honoured.
    explicit = Settings(logos_mode=True, auth_passphrase="explicit-passphrase")
    assert explicit.auth_passphrase == "explicit-passphrase"
    assert explicit.logos_mode is True


def test_effective_host_and_allowed_hosts() -> None:
    assert Settings().effective_host == "0.0.0.0"
    assert Settings(host="0.0.0.0", logos_mode=True).effective_host == "127.0.0.1"

    assert Settings().effective_allowed_hosts == []
    assert Settings(logos_mode=True).effective_allowed_hosts == [
        "localhost",
        "127.0.0.1",
        "[::1]",
    ]
    # Behind a proxy a loopback install still receives the public name.
    assert Settings(host="127.0.0.1").effective_allowed_hosts == []
    assert Settings(allowed_hosts=" kindesk.lan , 127.0.0.1 ,").effective_allowed_hosts == [
        "kindesk.lan",
        "127.0.0.1",
    ]
    assert Settings(logos_mode=True, allowed_hosts="kindesk.lan").effective_allowed_hosts == [
        "kindesk.lan"
    ]
    assert Settings(allowed_hosts="*").effective_allowed_hosts == ["*"]


# ---------------------------------------------------------------------------
# 2. TrustedHostMiddleware
# ---------------------------------------------------------------------------


def test_logos_mode_rejects_forged_host(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, logos_mode=True)
    with TestClient(create_app(settings)) as client:
        for host in ("127.0.0.1:8770", "localhost:8770", "[::1]:8770"):
            resp = client.get("/api/health", headers={"Host": host})
            assert resp.status_code == 200, host
        forged = client.get("/api/health", headers={"Host": "evil.example"})
        assert forged.status_code == 400
        # TrustedHost is outermost: it rejects the forged Host before the mutation guard.
        forged_post = client.post(
            "/api/auth/logout",
            headers={"Host": "evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        assert forged_post.status_code == 400


def test_allowed_hosts_override(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, allowed_hosts="kindesk.lan,127.0.0.1")
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/health", headers={"Host": "kindesk.lan"}).status_code == 200
        assert client.get("/api/health", headers={"Host": "127.0.0.1"}).status_code == 200
        assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 400


def test_wildcard_allowed_hosts_disables_the_filter(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, allowed_hosts="*")
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 200


def test_logos_mode_refuses_wildcard_allowed_hosts(tmp_path: Path) -> None:
    """Fail closed: Logos mode must never run with the Host filter switched off."""
    with pytest.raises(RuntimeError, match="wildcard allowed_hosts"):
        _validate_auth_settings(_make_settings(tmp_path, logos_mode=True, allowed_hosts="*"))


def test_default_lan_install_keeps_no_host_filter(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 200


@pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1"])
def test_self_hosted_sign_in_works_behind_a_proxy(tmp_path: Path, host: str) -> None:
    settings = _make_settings(tmp_path, host=host)
    public = {"Origin": "https://kindesk.example", "Sec-Fetch-Site": "same-origin"}
    with TestClient(create_app(settings)) as client:
        # Caddy and Tailscale forward the public Host; nginx rewrites it by default.
        for forwarded in ("kindesk.example", "127.0.0.1:8770"):
            resp = client.post(
                "/api/auth/login",
                json={"passphrase": settings.auth_passphrase},
                headers={**public, "Host": forwarded},
            )
            assert resp.status_code == 200, forwarded


# ---------------------------------------------------------------------------
# 3. SameOriginMutationMiddleware
# ---------------------------------------------------------------------------


def test_cross_origin_mutations_are_blocked(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        base = {"Host": BROWSER_HOST}

        # No Origin / Sec-Fetch-Site at all (curl, CLI, TestClient) → allowed.
        assert client.post("/api/auth/logout", headers=base).status_code == 200

        for extra in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": "http://127.0.0.1:9999"},  # same host, different port
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},  # another localhost port
            {"Sec-Fetch-Site": "SAME-SITE"},
        ):
            resp = client.post("/api/auth/logout", headers={**base, **extra})
            assert resp.status_code == 403, extra
            assert resp.json() == BLOCKED_DETAIL
            # SecurityHeaders wraps the guard, so the 403 is still hardened.
            assert "default-src 'self'" in resp.headers["content-security-policy"]

        ok = client.post(
            "/api/auth/logout",
            headers={
                **base,
                "Origin": f"http://{BROWSER_HOST}",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert ok.status_code == 200

        # Reads are never blocked by the mutation guard.
        read = client.get("/api/health", headers={**base, "Sec-Fetch-Site": "cross-site"})
        assert read.status_code == 200


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_every_mutating_method_is_guarded(tmp_path: Path, method: str) -> None:
    settings = _make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        resp = client.request(
            method,
            "/api/auth/logout",
            headers={"Host": BROWSER_HOST, "Sec-Fetch-Site": "cross-site"},
        )
        assert resp.status_code == 403
        assert resp.json() == BLOCKED_DETAIL


# ---------------------------------------------------------------------------
# 4. Cache-Control: no-store
# ---------------------------------------------------------------------------


def test_api_responses_are_no_store(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        status = client.get("/api/auth/status")
        assert status.status_code == 200
        assert status.headers["cache-control"] == "no-store"

        login = client.post("/api/auth/login", json={"passphrase": TEST_PASSPHRASE})
        assert login.status_code == 200
        assert login.headers["cache-control"] == "no-store"

        system = client.get("/api/system/status")
        assert system.status_code == 200
        assert system.headers["cache-control"] == "no-store"


def test_dicom_image_routes_never_advertise_caching(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        member_id, doc_id, series_id, instance_id = _upload_synthetic_study(client)
        urls = [
            f"/api/members/{member_id}/dicom/studies/{doc_id}/instances/{instance_id}/pixels",
            f"/api/members/{member_id}/dicom/studies/{doc_id}/series/{series_id}/thumbnail",
        ]
        for url in urls:
            resp = client.get(url)
            assert resp.status_code == 200, url
            assert resp.headers["cache-control"] == "no-store"
            assert "max-age" not in resp.headers["cache-control"]

        # Second thumbnail read serves the on-disk PNG cache — still no-store.
        again = client.get(urls[1])
        assert again.status_code == 200
        assert again.headers["cache-control"] == "no-store"


def test_sse_stream_keeps_no_cache_and_gains_no_store(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        member_id, doc_id, _, _ = _upload_synthetic_study(client)
        with client.stream(
            "GET", f"/api/members/{member_id}/documents/{doc_id}/events"
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers["cache-control"] == "no-cache, no-store"


# ---------------------------------------------------------------------------
# 5. Control app isolation + auth
# ---------------------------------------------------------------------------


def test_control_app_fails_closed_on_a_weak_token(tmp_path: Path) -> None:
    runtime = build_runtime(_make_settings(tmp_path, logos_mode=True))
    for bad in ("", "   ", "short-token", "x" * (MIN_CONTROL_TOKEN_LENGTH - 1)):
        with pytest.raises(ValueError):
            create_control_app(runtime, bad)


def test_control_app_requires_a_bearer_token(tmp_path: Path) -> None:
    runtime = build_runtime(_make_settings(tmp_path, logos_mode=True))
    with TestClient(create_control_app(runtime, CONTROL_TOKEN)) as ctl:
        assert ctl.get("/control/health").status_code == 401
        assert (
            ctl.get("/control/health", headers={"Authorization": "Bearer wrong-token"}).status_code
            == 401
        )
        assert (
            ctl.get("/control/health", headers={"Authorization": f"Basic {CONTROL_TOKEN}"}).status_code
            == 401
        )
        assert ctl.post("/control/shutdown").status_code == 401

        ok = ctl.get("/control/health", headers={"Authorization": f"Bearer {CONTROL_TOKEN}"})
        assert ok.status_code == 200
        body = ok.json()
        assert set(body) == {
            "status",
            "logos_mode",
            "host",
            "port",
            "uptime_seconds",
            "worker_running",
            "user_idle_ms",
        }
        assert body["status"] == "ok"
        assert body["logos_mode"] is True
        assert body["host"] == "127.0.0.1"
        assert body["port"] == 8770
        assert body["uptime_seconds"] >= 0.0
        assert body["worker_running"] is False  # runtime built, engine not started

        blob = json.dumps(body).lower()
        assert TEST_PASSPHRASE.lower() not in blob
        assert "passphrase" not in blob
        assert "secret" not in blob
        assert "member" not in blob

        for path in ("/docs", "/redoc", "/openapi.json"):
            assert ctl.get(path).status_code == 404


def test_control_routes_are_never_mounted_on_the_browser_app(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, logos_mode=True)
    with TestClient(create_app(settings)) as client:
        for method, path in (
            ("GET", "/control/health"),
            ("POST", "/control/login-handoff"),
            ("POST", "/control/shutdown"),
        ):
            resp = client.request(method, path, headers={"Host": BROWSER_HOST})
            assert resp.status_code == 404, (method, path)


# ---------------------------------------------------------------------------
# 6. One-time login handoff
# ---------------------------------------------------------------------------


def test_handoff_token_store_is_single_use_and_capped() -> None:
    store = HandoffTokenStore()
    token, ttl = store.mint()
    assert ttl == 60
    assert store.consume(token) is True
    assert store.consume(token) is False  # replay

    expired, _ = store.mint(0.01)
    time.sleep(0.05)
    assert store.consume(expired) is False
    assert store.consume("never-minted") is False

    capped = HandoffTokenStore(max_live_tokens=2)
    oldest, _ = capped.mint()
    capped.mint()
    newest, _ = capped.mint()
    assert capped.consume(oldest) is False  # evicted as the oldest live token
    assert capped.consume(newest) is True


def test_one_time_login_handoff(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, logos_mode=True)
    app = create_app(settings)
    ctl_app = create_control_app(app.state.runtime, CONTROL_TOKEN)
    headers = {"Host": BROWSER_HOST}
    auth = {"Authorization": f"Bearer {CONTROL_TOKEN}"}

    with TestClient(app) as client, TestClient(ctl_app) as ctl:
        assert client.get("/api/auth/status", headers=headers).json()["authenticated"] is False

        mint = ctl.post("/control/login-handoff", headers=auth)
        assert mint.status_code == 200
        body = mint.json()
        token = body["token"]
        assert body["expires_in_seconds"] == 15
        assert body["url"] == f"http://127.0.0.1:8770/api/auth/handoff?token={token}"

        resp = client.get(
            f"/api/auth/handoff?token={token}", follow_redirects=False, headers=headers
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/?from=basecamp"
        assert resp.headers["cache-control"] == "no-store"
        set_cookie = resp.headers["set-cookie"]
        assert "kindesk_session=" in set_cookie
        assert "HttpOnly" in set_cookie

        assert client.get("/api/auth/status", headers=headers).json()["authenticated"] is True

        replay = client.get(
            f"/api/auth/handoff?token={token}", follow_redirects=False, headers=headers
        )
        assert replay.status_code == 401
        assert "set-cookie" not in replay.headers

        unknown = client.get(
            "/api/auth/handoff?token=not-a-real-token", follow_redirects=False, headers=headers
        )
        assert unknown.status_code == 401
        assert "set-cookie" not in unknown.headers

        expired_token, _ = app.state.handoff_store.mint(0.05)
        time.sleep(0.1)
        expired = client.get(
            f"/api/auth/handoff?token={expired_token}", follow_redirects=False, headers=headers
        )
        assert expired.status_code == 401
        assert "set-cookie" not in expired.headers


# ---------------------------------------------------------------------------
# 7. Real dual-server launcher
# ---------------------------------------------------------------------------


@pytest.fixture
def short_uds_dir() -> Iterator[Path]:
    """A socket parent short enough for ``sun_path`` whatever the host ``TMPDIR`` is.

    ``prepare_uds_path`` refuses a pre-existing group/world-accessible parent, so the
    fixture hands out a private ``0700`` directory.
    """
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="kd-") as tmp:
        path = Path(tmp)
        os.chmod(path, 0o700)
        yield path


def test_prepare_uds_path_clears_stale_sockets_and_refuses_other_files(
    short_uds_dir: Path,
) -> None:
    run_dir = short_uds_dir / "run"
    run_dir.mkdir()
    os.chmod(run_dir, 0o700)
    uds_path = run_dir / "control.sock"

    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(uds_path))
    stale.close()
    assert stat.S_ISSOCK(uds_path.lstat().st_mode)

    prepare_uds_path(uds_path)
    assert not uds_path.exists()
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700

    regular = run_dir / "not-a-socket"
    regular.write_text("keep me", encoding="utf-8")
    with pytest.raises(RuntimeError):
        prepare_uds_path(regular)
    assert regular.read_text(encoding="utf-8") == "keep me"

    cleanup_uds_path(regular)  # only sockets are ever unlinked
    assert regular.exists()
    cleanup_uds_path(uds_path)  # missing path is a no-op


def test_prepare_uds_path_rejects_an_overlong_path(tmp_path: Path) -> None:
    overlong = tmp_path / ("k" * (MAX_UDS_PATH_BYTES + 1)) / "control.sock"
    assert len(os.fsencode(overlong)) > MAX_UDS_PATH_BYTES

    with pytest.raises(ValueError, match="AF_UNIX path too long"):
        prepare_uds_path(overlong)
    # The guard runs before any filesystem mutation.
    assert not overlong.parent.exists()


async def test_run_dual_server_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="KINDESK_LOGOS_MODE"):
        await run_dual_server(
            _make_settings(
                tmp_path,
                uds_path=str(tmp_path / "run" / "control.sock"),
                control_token=CONTROL_TOKEN,
            )
        )
    with pytest.raises(RuntimeError, match="UDS_PATH"):
        await run_dual_server(_make_settings(tmp_path, logos_mode=True, control_token=CONTROL_TOKEN))
    with pytest.raises(RuntimeError, match="CONTROL_TOKEN"):
        await run_dual_server(
            _make_settings(
                tmp_path,
                logos_mode=True,
                uds_path=str(tmp_path / "run" / "control.sock"),
                control_token="too-short",
            )
        )


async def test_dual_server_end_to_end(tmp_path: Path, short_uds_dir: Path) -> None:
    port = _free_port()
    uds_path = short_uds_dir / "run" / "control.sock"
    uds_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(uds_path.parent, 0o700)

    # A stale socket left by a crashed run must be cleared before bind.
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(uds_path))
    stale.close()
    assert uds_path.exists()

    settings = _make_settings(
        tmp_path,
        logos_mode=True,
        uds_path=str(uds_path),
        control_token=CONTROL_TOKEN,
        port=port,
    )
    ready = asyncio.Event()
    task = asyncio.create_task(
        run_dual_server(settings, install_signals=False, ready_event=ready)
    )
    auth = {"Authorization": f"Bearer {CONTROL_TOKEN}"}

    try:
        await asyncio.wait_for(ready.wait(), timeout=30)

        assert stat.S_IMODE(uds_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(uds_path.parent.stat().st_mode) == 0o700

        uds_transport = httpx.AsyncHTTPTransport(uds=str(uds_path))
        async with httpx.AsyncClient(
            transport=uds_transport, base_url="http://control", timeout=10.0
        ) as ctl:
            assert (await ctl.get("/control/health")).status_code == 401
            health = await ctl.get("/control/health", headers=auth)
            assert health.status_code == 200
            assert health.json()["worker_running"] is True
            assert health.json()["host"] == "127.0.0.1"
            assert health.json()["port"] == port

            handoff = await ctl.post("/control/login-handoff", headers=auth)
            assert handoff.status_code == 200
            token = handoff.json()["token"]
            assert handoff.json()["url"] == (
                f"http://127.0.0.1:{port}/api/auth/handoff?token={token}"
            )

            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=10.0
            ) as browser:
                assert (await browser.get("/api/auth/status")).json()["authenticated"] is False

                redirect = await browser.get(
                    f"/api/auth/handoff?token={token}", follow_redirects=False
                )
                assert redirect.status_code == 303
                assert redirect.headers["location"] == "/?from=basecamp"
                assert redirect.headers["cache-control"] == "no-store"
                assert "HttpOnly" in redirect.headers["set-cookie"]
                session = redirect.cookies["kindesk_session"]
                browser.cookies.set("kindesk_session", session)

                status = await browser.get("/api/auth/status")
                assert status.json()["authenticated"] is True

                assert (await browser.get("/control/health")).status_code == 404
                forged = await browser.get("/api/health", headers={"Host": "evil.example"})
                assert forged.status_code == 400

            shutdown = await ctl.post("/control/shutdown", headers=auth)
            assert shutdown.status_code == 200
            assert shutdown.json() == {"status": "shutting_down"}

        await asyncio.wait_for(task, timeout=30)
        assert task.exception() is None
        assert not uds_path.exists()
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _launcher_env(tmp_path: Path, uds_path: Path, port: int) -> dict[str, str]:
    """Environment for a real ``python -m backend.launcher`` subprocess (synthetic only)."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "KINDESK_LOGOS_MODE": "true",
        "KINDESK_DISABLE_DOTENV": "true",
        "KINDESK_DATA_DIR": str(tmp_path / "vault"),
        "KINDESK_AUTH_PASSPHRASE": TEST_PASSPHRASE,
        "KINDESK_SESSION_SECRET": "synthetic-session-secret",
        "KINDESK_CONTROL_TOKEN": CONTROL_TOKEN,
        "KINDESK_UDS_PATH": str(uds_path),
        "KINDESK_PORT": str(port),
        "KINDESK_PRIMARY_LLM_URL": "http://127.0.0.1:1/v1",
        "KINDESK_SECONDARY_LLM_URL": "http://127.0.0.1:1/v1",
        "KINDESK_FALLBACK_LLM_URL": "http://127.0.0.1:1/v1",
    }


def _wait_for_control_health(uds_path: Path, proc: subprocess.Popen, timeout: float = 45.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and proc.poll() is None:
        if uds_path.exists():
            try:
                with httpx.Client(
                    transport=httpx.HTTPTransport(uds=str(uds_path)),
                    base_url="http://control",
                    timeout=2.0,
                ) as ctl:
                    resp = ctl.get(
                        "/control/health",
                        headers={"Authorization": f"Bearer {CONTROL_TOKEN}"},
                    )
                    if resp.status_code == 200:
                        return True
            except httpx.HTTPError:
                pass
        time.sleep(0.1)
    return False


def test_launcher_cli_stops_on_sigterm(tmp_path: Path, short_uds_dir: Path) -> None:
    port = _free_port()
    uds_path = short_uds_dir / "run" / "control.sock"
    proc = subprocess.Popen(
        [sys.executable, "-m", "backend.launcher"],
        cwd=str(tmp_path),
        env=_launcher_env(tmp_path, uds_path, port),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        healthy = _wait_for_control_health(uds_path, proc)

        assert proc.poll() is None, f"launcher exited early: {proc.communicate()[0]}"
        assert healthy, "control app never became healthy over the UDS"

        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=45)
        assert proc.returncode == 0, output
        assert not uds_path.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


# ---------------------------------------------------------------------------
# 8. Launcher hardening — single instance, socket mode, parent dir, bind order
# ---------------------------------------------------------------------------


async def test_control_socket_is_never_wider_than_0600(
    tmp_path: Path, short_uds_dir: Path
) -> None:
    """M1: the socket must be 0600 from the instant the path exists — never 0666."""
    port = _free_port()
    uds_path = short_uds_dir / "run" / "control.sock"
    settings = _make_settings(
        tmp_path,
        logos_mode=True,
        uds_path=str(uds_path),
        control_token=CONTROL_TOKEN,
        port=port,
    )

    observed: set[int] = set()
    stop = threading.Event()

    def poll() -> None:
        while not stop.is_set():
            try:
                observed.add(stat.S_IMODE(os.lstat(uds_path).st_mode))
            except FileNotFoundError:
                pass
            time.sleep(0.001)

    watcher = threading.Thread(target=poll, name="uds-mode-probe", daemon=True)
    watcher.start()

    ready = asyncio.Event()
    task = asyncio.create_task(
        run_dual_server(settings, install_signals=False, ready_event=ready)
    )
    try:
        await asyncio.wait_for(ready.wait(), timeout=30)
        # Give the 1 ms probe time to sample the bound socket.
        await asyncio.sleep(0.25)
        assert stat.S_IMODE(uds_path.lstat().st_mode) == 0o600

        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(uds_path)),
            base_url="http://control",
            timeout=10.0,
        ) as ctl:
            shutdown = await ctl.post(
                "/control/shutdown", headers={"Authorization": f"Bearer {CONTROL_TOKEN}"}
            )
            assert shutdown.status_code == 200

        await asyncio.wait_for(task, timeout=30)
        assert task.exception() is None
    finally:
        stop.set()
        watcher.join(timeout=5)
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    assert observed == {0o600}, f"socket was observed at a wider mode: {observed}"


async def test_second_instance_on_the_same_vault_is_refused(
    tmp_path: Path, short_uds_dir: Path
) -> None:
    """B1: one engine per vault — and the loser must not unlink the winner's socket."""
    port = _free_port()
    uds_path = short_uds_dir / "run" / "control.sock"
    settings = _make_settings(
        tmp_path,
        logos_mode=True,
        uds_path=str(uds_path),
        control_token=CONTROL_TOKEN,
        port=port,
    )
    auth = {"Authorization": f"Bearer {CONTROL_TOKEN}"}
    ready = asyncio.Event()
    task = asyncio.create_task(
        run_dual_server(settings, install_signals=False, ready_event=ready)
    )
    try:
        await asyncio.wait_for(ready.wait(), timeout=30)

        second = _make_settings(
            tmp_path,
            logos_mode=True,
            uds_path=str(uds_path),
            control_token=CONTROL_TOKEN,
            port=_free_port(),
        )
        with pytest.raises(RuntimeError, match="already holds the vault lock"):
            await run_dual_server(second, install_signals=False)

        # The first instance is untouched: same socket, still serving.
        assert uds_path.exists()
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(uds_path)),
            base_url="http://control",
            timeout=10.0,
        ) as ctl:
            assert (await ctl.get("/control/health", headers=auth)).status_code == 200
            assert (await ctl.post("/control/shutdown", headers=auth)).status_code == 200

        await asyncio.wait_for(task, timeout=30)
        assert task.exception() is None
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def test_prepare_uds_path_never_unlinks_a_live_socket(short_uds_dir: Path) -> None:
    """B1: an actively listening control socket is never removed."""
    run_dir = short_uds_dir / "run"
    run_dir.mkdir()
    os.chmod(run_dir, 0o700)
    uds_path = run_dir / "control.sock"

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(uds_path))
    listener.listen(1)
    try:
        with pytest.raises(RuntimeError, match="already active"):
            prepare_uds_path(uds_path)

        assert stat.S_ISSOCK(uds_path.lstat().st_mode)
        # The liveness probe connects and then closes. On macOS that connection
        # stays in a listen(1) accept queue until accept(), so a second connect
        # is refused even though the listener is still the same socket. Drain
        # the probe, then prove the listener still accepts.
        listener.settimeout(1.0)
        try:
            queued, _ = listener.accept()
        except TimeoutError:
            queued = None
        else:
            queued.close()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5.0)
            client.connect(str(uds_path))
    finally:
        listener.close()


def test_prepare_uds_path_requires_an_absolute_path() -> None:
    with pytest.raises(ValueError, match="absolute"):
        prepare_uds_path(Path("run/control.sock"))


def test_prepare_uds_path_refuses_a_symlinked_parent(short_uds_dir: Path) -> None:
    real = short_uds_dir / "real"
    real.mkdir()
    os.chmod(real, 0o700)
    link = short_uds_dir / "link"
    link.symlink_to(real, target_is_directory=True)

    with pytest.raises(RuntimeError, match="symlink"):
        prepare_uds_path(link / "control.sock")
    assert not (real / "control.sock").exists()


def test_prepare_uds_path_refuses_a_world_accessible_parent(short_uds_dir: Path) -> None:
    run_dir = short_uds_dir / "run"
    run_dir.mkdir()
    os.chmod(run_dir, 0o755)

    with pytest.raises(RuntimeError, match="group/world-accessible"):
        prepare_uds_path(run_dir / "control.sock")
    # A directory we did not create is never chmodded.
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o755
    assert not (run_dir / "control.sock").exists()


def test_prepare_uds_path_creates_a_private_parent(short_uds_dir: Path) -> None:
    uds_path = short_uds_dir / "run" / "control.sock"
    prepare_uds_path(uds_path)
    assert stat.S_IMODE(uds_path.parent.stat().st_mode) == 0o700


async def test_busy_tcp_port_aborts_before_the_vault_is_touched(
    tmp_path: Path, short_uds_dir: Path
) -> None:
    """m5: a port collision must abort before init_db() / the worker touch the vault."""
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = int(blocker.getsockname()[1])

    uds_path = short_uds_dir / "run" / "control.sock"
    settings = _make_settings(
        tmp_path,
        logos_mode=True,
        uds_path=str(uds_path),
        control_token=CONTROL_TOKEN,
        port=port,
    )
    try:
        with pytest.raises((OSError, RuntimeError)):
            await run_dual_server(settings, install_signals=False)
    finally:
        blocker.close()

    assert not uds_path.exists()
    assert not (Path(settings.data_dir) / "kindesk.db").exists()


async def test_notify_shutdown_wakes_every_sse_subscriber(tmp_path: Path) -> None:
    """M5: open /events streams get a terminal sentinel instead of pinning shutdown."""
    runtime = build_runtime(_make_settings(tmp_path, logos_mode=True))
    worker = runtime.ingestion_worker
    queue = worker.subscribe("doc-1")
    try:
        worker.notify_shutdown()
        event = queue.get_nowait()
        assert event["document_id"] == "doc-1"
        assert event["type"] == "shutdown"
        assert event["stage"] == "shutdown"
    finally:
        worker.unsubscribe("doc-1", queue)


# ---------------------------------------------------------------------------
# 9. Fail-closed Logos settings and the POST handoff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env_name", "value"),
    [
        ("KINDESK_LOGOS_MODE", "t"),
        ("KINDESK_LOGOS_MODE", "y"),
        ("KINDESK_LOGOS_MODE", "TRUE"),
        ("kindesk_logos_mode", "true"),
        ("kindesk_disable_dotenv", "y"),
    ],
)
def test_dotenv_suppression_matches_pydantic_truthy_values(
    tmp_path: Path, monkeypatch, env_name: str, value: str
) -> None:
    _write_synthetic_dotenv(tmp_path)
    _clear_kindesk_env(monkeypatch)
    for name in ("kindesk_logos_mode", "kindesk_disable_dotenv"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(env_name, value)

    settings = Settings()
    assert settings.auth_passphrase == DEFAULT_AUTH_PASSPHRASE
    assert settings.port == 8770


def test_logos_mode_fails_closed_on_weakened_settings(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="authentication disabled"):
        _validate_auth_settings(_make_settings(tmp_path, logos_mode=True, auth_disabled=True))
    with pytest.raises(RuntimeError, match="wildcard allowed_hosts"):
        _validate_auth_settings(_make_settings(tmp_path, logos_mode=True, allowed_hosts="*"))
    with pytest.raises(RuntimeError, match="cookie_secure"):
        _validate_auth_settings(_make_settings(tmp_path, logos_mode=True, cookie_secure=True))

    # Non-Logos installs keep their existing behaviour.
    _validate_auth_settings(_make_settings(tmp_path, auth_disabled=True, host="0.0.0.0"))
    _validate_auth_settings(_make_settings(tmp_path, cookie_secure=True, allowed_hosts="*"))


def test_post_handoff_redeems_a_token_once(tmp_path: Path) -> None:
    """M6: POST keeps the token out of every URL; TTL is 15 s and replay is a 401."""
    settings = _make_settings(tmp_path, logos_mode=True)
    app = create_app(settings)
    ctl_app = create_control_app(app.state.runtime, CONTROL_TOKEN)
    headers = {"Host": BROWSER_HOST}
    auth = {"Authorization": f"Bearer {CONTROL_TOKEN}"}

    with TestClient(app) as client, TestClient(ctl_app) as ctl:
        mint = ctl.post("/control/login-handoff", headers=auth)
        assert mint.status_code == 200
        token = mint.json()["token"]
        assert mint.json()["expires_in_seconds"] == 15

        resp = client.post("/api/auth/handoff", json={"token": token}, headers=headers)
        assert resp.status_code == 200
        assert resp.json() == {"authenticated": True}
        set_cookie = resp.headers["set-cookie"]
        assert "kindesk_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert resp.headers["cache-control"] == "no-store"

        assert client.get("/api/auth/status", headers=headers).json()["authenticated"] is True

        replay = client.post("/api/auth/handoff", json={"token": token}, headers=headers)
        assert replay.status_code == 401
        assert "set-cookie" not in replay.headers

        unknown = client.post(
            "/api/auth/handoff", json={"token": "not-a-real-token"}, headers=headers
        )
        assert unknown.status_code == 401
        assert "set-cookie" not in unknown.headers


def test_sigterm_with_an_open_sse_stream_exits_within_10s(
    tmp_path: Path, short_uds_dir: Path
) -> None:
    """M5: an open /events stream must not pin shutdown past the graceful timeout."""
    port = _free_port()
    uds_path = short_uds_dir / "run" / "control.sock"
    log_path = tmp_path / "launcher.log"
    with open(log_path, "w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            [sys.executable, "-m", "backend.launcher"],
            cwd=str(tmp_path),
            env=_launcher_env(tmp_path, uds_path, port),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
    try:
        healthy = _wait_for_control_health(uds_path, proc)
        assert proc.poll() is None, f"launcher exited early: {log_path.read_text()}"
        assert healthy, "control app never became healthy over the UDS"

        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20.0) as browser:
            login = browser.post("/api/auth/login", json={"passphrase": TEST_PASSPHRASE})
            assert login.status_code == 200, login.text
            member_id = browser.post("/api/members", json={"name": "Synthetic Meera"}).json()["id"]

            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w") as zf:
                zf.writestr("CD_EXPORT/DICOM/IM00001", _synthetic_dicom())
            upload = browser.post(
                f"/api/members/{member_id}/dicom/upload",
                files=[("files", ("synthetic_mri.zip", zip_buf.getvalue(), "application/zip"))],
                data={"title": "Synthetic MRI"},
            )
            assert upload.status_code == 201, upload.text
            doc_id = upload.json()["document"]["id"]

            with browser.stream(
                "GET", f"/api/members/{member_id}/documents/{doc_id}/events"
            ) as stream:
                assert stream.status_code == 200
                assert stream.headers["content-type"].startswith("text/event-stream")
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)
                assert proc.returncode == 0, log_path.read_text()
                # The stream was open (a DICOM upload queues no ingestion job), so the
                # shutdown sentinel is what closed it — not the 15 s keep-alive.
                assert b"shutdown" in stream.read()

        assert not uds_path.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=30)


def test_only_reported_browser_activity_counts_as_use(tmp_path: Path) -> None:
    """Polling never looks like use; a reported click does, and needs a login."""
    from backend.config import Settings
    from backend.control import create_control_app
    from backend.db import init_db
    from backend.main import build_runtime, create_app
    from backend.vault import init_vault

    settings = Settings(
        data_dir=str(tmp_path / "v"),
        auth_passphrase="synthetic-test-passphrase",
        disable_dotenv=True,
        logos_mode=True,
        primary_llm_url="http://127.0.0.1:1/v1",
        secondary_llm_url="http://127.0.0.1:1/v1",
        fallback_llm_url="http://127.0.0.1:1/v1",
    )
    init_vault(Path(settings.data_dir))
    init_db(settings.db_path)
    runtime = build_runtime(settings)
    ctl = TestClient(create_control_app(runtime, CONTROL_TOKEN))
    auth = {"Authorization": f"Bearer {CONTROL_TOKEN}"}

    def idle_ms():
        return ctl.get("/control/health", headers=auth).json()["user_idle_ms"]

    app = create_app(settings, runtime=runtime)
    with TestClient(app, base_url="http://127.0.0.1:8770") as browser:
        assert browser.post("/api/system/activity").status_code == 401
        login = {"passphrase": "synthetic-test-passphrase"}
        assert browser.post("/api/auth/login", json=login).status_code == 200
        browser.get("/api/auth/status")
        browser.get("/api/system/status")
        assert idle_ms() is None
        assert browser.post("/api/system/activity").status_code == 204
        assert 0 <= idle_ms() < 5000
