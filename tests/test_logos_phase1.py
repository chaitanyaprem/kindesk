"""Logos phase 1a — online snapshots and the UDS snapshot control endpoints.

100% synthetic data in throwaway ``tmp_path`` vaults only; nothing here reads
``data/`` or ``.env``, and every LLM tier points at a closed port so the suite stays
offline.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.backup import (
    canonical_db_dump,
    create_online_snapshot,
    delete_snapshot,
    snapshots_root,
    sweep_stale_snapshots,
    validate_snapshot_id,
)
from backend.config import Settings
from backend.control import create_control_app
from backend.db import get_connection, init_db
from backend.demo_seed import reset_demo_family
from backend.main import build_runtime, create_app, engine_lifespan
from backend.vault import init_vault

TEST_PASSPHRASE = "synthetic-test-passphrase"
CONTROL_TOKEN = "synthetic-control-token-0123456789"
BROWSER_HOST = "127.0.0.1:8770"
AUTH = {"Authorization": f"Bearer {CONTROL_TOKEN}"}
MEMBER_ID = "synthetic-member-0001"
DOCUMENT_ID = "synthetic-document-0001"


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    kwargs: dict = {
        "data_dir": str(tmp_path / "vault"),
        "auth_passphrase": TEST_PASSPHRASE,
        "auth_disabled": False,
        "cookie_secure": False,
        "session_secret": "synthetic-session-secret",
        "chat_fallback_llm_url": "",
        "primary_llm_url": "http://127.0.0.1:1/v1",
        "secondary_llm_url": "http://127.0.0.1:1/v1",
        "fallback_llm_url": "http://127.0.0.1:1/v1",
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _live_vault(tmp_path: Path, **overrides) -> Settings:
    """A materialized, empty, synthetic vault (0700 dirs + schema)."""
    settings = _make_settings(tmp_path, **overrides)
    init_vault(Path(settings.data_dir))
    init_db(settings.db_path)
    return settings


def _control_client(settings: Settings) -> TestClient:
    return TestClient(create_control_app(build_runtime(settings), CONTROL_TOKEN))


def _insert_wal_only_rows(db_path: Path) -> sqlite3.Connection:
    """Insert synthetic rows into a WAL connection that never auto-checkpoints."""
    conn = get_connection(db_path)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute(
        "INSERT INTO members (id, name, relationship, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (MEMBER_ID, "Synthetic Member", "self", "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO documents (id, member_id, kind, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            DOCUMENT_ID,
            MEMBER_ID,
            "lab_report",
            "Synthetic Report",
            "2025-01-01T00:00:00+00:00",
            "2025-01-01T00:00:00+00:00",
        ),
    )
    conn.execute(
        "INSERT INTO biomarkers (document_id, member_id, canonical_key, display_name, "
        "value_num, unit, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            DOCUMENT_ID,
            MEMBER_ID,
            "hba1c",
            "HbA1c",
            5.4,
            "%",
            "2025-01-01T00:00:00+00:00",
            "2025-01-01T00:00:00+00:00",
        ),
    )
    conn.commit()
    return conn


def _write_vault_file(files_root: Path, relpath: str, data: bytes) -> Path:
    path = files_root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------------------
# 1. Online backup captures uncheckpointed WAL
# ---------------------------------------------------------------------------


def test_online_snapshot_captures_uncheckpointed_wal(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path)
    conn = _insert_wal_only_rows(settings.db_path)
    try:
        wal_path = Path(f"{settings.db_path}-wal")
        assert wal_path.exists() and wal_path.stat().st_size > 0, "rows must live only in the WAL"

        with _control_client(settings) as ctl:
            resp = ctl.post("/control/snapshot", headers=AUTH)
        assert resp.status_code == 200, resp.text
        body = resp.json()
    finally:
        conn.close()

    snapshot_id = body["snapshot_id"]
    assert validate_snapshot_id(snapshot_id) == snapshot_id
    staged = Path(settings.data_dir) / body["db_relpath"]
    assert staged == snapshots_root(settings.data_dir) / snapshot_id / "kindesk.db"
    assert stat.S_IMODE(staged.stat().st_mode) == 0o600
    assert stat.S_IMODE(staged.parent.stat().st_mode) == 0o700
    assert not Path(f"{staged}-wal").exists()
    assert not Path(f"{staged}-shm").exists()
    assert staged.stat().st_size == body["db_size"]
    assert hashlib.sha256(staged.read_bytes()).hexdigest() == body["db_sha256"]

    snapshot = sqlite3.connect(f"file:{staged}?mode=ro", uri=True)
    try:
        assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert snapshot.execute("SELECT name FROM members").fetchall() == [("Synthetic Member",)]
        assert snapshot.execute("SELECT title FROM documents").fetchall() == [
            ("Synthetic Report",)
        ]
        assert snapshot.execute("SELECT canonical_key, value_num FROM biomarkers").fetchall() == [
            ("hba1c", 5.4)
        ]
    finally:
        snapshot.close()


# ---------------------------------------------------------------------------
# 2. Vault file manifest
# ---------------------------------------------------------------------------


def test_snapshot_enumerates_vault_files_and_hashes(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path)
    files_root = Path(settings.data_dir) / "files"
    report = b"%PDF-1.7 synthetic report bytes\n" * 8
    page = b"\x89PNG\r\n\x1a\n synthetic page bytes"
    _write_vault_file(files_root, f"{MEMBER_ID}/report.pdf", report)
    _write_vault_file(files_root, f"{MEMBER_ID}/pages/p1.png", page)

    with _control_client(settings) as ctl:
        resp = ctl.post("/control/snapshot", headers=AUTH)
    assert resp.status_code == 200, resp.text
    files = resp.json()["files"]

    assert [entry["relpath"] for entry in files] == [
        f"{MEMBER_ID}/pages/p1.png",
        f"{MEMBER_ID}/report.pdf",
    ]
    assert files[0]["size"] == len(page)
    assert files[0]["sha256"] == hashlib.sha256(page).hexdigest()
    assert files[1]["size"] == len(report)
    assert files[1]["sha256"] == hashlib.sha256(report).hexdigest()
    for entry in files:
        assert set(entry) == {"relpath", "size", "sha256"}


# ---------------------------------------------------------------------------
# 3. Fail closed on symlinks
# ---------------------------------------------------------------------------


def test_snapshot_rejects_symlink_in_vault_files(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_bytes(b"synthetic outside bytes")
    member_dir = Path(settings.data_dir) / "files" / MEMBER_ID
    member_dir.mkdir(parents=True, exist_ok=True)
    (member_dir / "evil").symlink_to(outside)

    with pytest.raises(RuntimeError, match="symlink"):
        create_online_snapshot(Path(settings.data_dir), settings.db_path)
    # The staging directory of the failed snapshot must not survive.
    assert list(snapshots_root(settings.data_dir).iterdir()) == []

    with _control_client(settings) as ctl:
        resp = ctl.post("/control/snapshot", headers=AUTH)
    assert resp.status_code == 500
    assert str(outside) not in resp.text
    assert "outside-secret.txt" not in resp.text
    assert resp.json() == {"detail": "snapshot failed"}
    assert list(snapshots_root(settings.data_dir).iterdir()) == []


# ---------------------------------------------------------------------------
# 4. Delete lifecycle + id validation
# ---------------------------------------------------------------------------


def test_snapshot_delete_lifecycle_and_validation(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path)
    with _control_client(settings) as ctl:
        created = ctl.post("/control/snapshot", headers=AUTH)
        assert created.status_code == 200, created.text
        snapshot_id = created.json()["snapshot_id"]
        staging_dir = snapshots_root(settings.data_dir) / snapshot_id
        assert staging_dir.is_dir()

        deleted = ctl.delete(f"/control/snapshot/{snapshot_id}", headers=AUTH)
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True, "snapshot_id": snapshot_id}
        assert not staging_dir.exists()

        assert ctl.delete(f"/control/snapshot/{snapshot_id}", headers=AUTH).status_code == 404

        for bad in ("not-hex", "abcd", "0" * 31, "0" * 32 + "z", "..%2Fetc", "%2E%2E%2Fetc"):
            assert ctl.delete(f"/control/snapshot/{bad}", headers=AUTH).status_code == 400

    for bad in ("../etc", "not-hex", "abcd"):
        with pytest.raises(ValueError):
            validate_snapshot_id(bad)
    with pytest.raises(ValueError):
        delete_snapshot(Path(settings.data_dir), "../etc")


# ---------------------------------------------------------------------------
# 5. Auth + TCP isolation
# ---------------------------------------------------------------------------


def test_snapshot_control_auth_and_tcp_isolation(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, logos_mode=True)
    snapshot_id = "a" * 32

    with _control_client(settings) as ctl:
        assert ctl.post("/control/snapshot").status_code == 401
        assert ctl.delete(f"/control/snapshot/{snapshot_id}").status_code == 401
        wrong = {"Authorization": "Bearer wrong-token"}
        assert ctl.post("/control/snapshot", headers=wrong).status_code == 401
        assert ctl.delete(f"/control/snapshot/{snapshot_id}", headers=wrong).status_code == 401

    with TestClient(create_app(settings)) as browser:
        for method, path in (
            ("POST", "/control/snapshot"),
            ("DELETE", f"/control/snapshot/{snapshot_id}"),
        ):
            resp = browser.request(method, path, headers={"Host": BROWSER_HOST})
            assert resp.status_code == 404, (method, path)


# ---------------------------------------------------------------------------
# 6. Startup sweep
# ---------------------------------------------------------------------------


def test_sweep_removes_stale_staging_entries(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    data_dir = Path(settings.data_dir)
    stale = snapshots_root(data_dir) / ("b" * 32)
    stale.mkdir(parents=True)
    (stale / "kindesk.db").write_bytes(b"partial snapshot")
    loose = snapshots_root(data_dir) / "leftover.tmp"
    loose.write_bytes(b"partial")

    assert sweep_stale_snapshots(data_dir) == 2
    assert list(snapshots_root(data_dir).iterdir()) == []
    assert sweep_stale_snapshots(data_dir) == 0


async def test_startup_sweeps_stale_snapshots(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    data_dir = Path(settings.data_dir)
    stale = snapshots_root(data_dir) / ("c" * 32)
    stale.mkdir(parents=True)
    (stale / "kindesk.db").write_bytes(b"partial snapshot")

    runtime = build_runtime(settings)
    async with engine_lifespan(settings, runtime):
        assert not stale.exists()


# ---------------------------------------------------------------------------
# 7. Row-identical dump of the synthetic demo family
# ---------------------------------------------------------------------------


def test_demo_family_snapshot_is_row_identical(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path)
    reset_demo_family(settings.db_path, Path(settings.data_dir))

    body = create_online_snapshot(Path(settings.data_dir), settings.db_path)
    snapshot_db = Path(settings.data_dir) / body["db_relpath"]

    live_dump = canonical_db_dump(settings.db_path)
    snapshot_dump = canonical_db_dump(snapshot_db)
    assert len(live_dump["members"]) > 0
    assert snapshot_dump == live_dump
    assert body["files"], "the demo family ships synthetic files"


def test_sweep_refuses_a_symlinked_root(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path)
    data_dir = Path(settings.data_dir)
    real = tmp_path / "elsewhere"
    real.mkdir()
    (data_dir / "tmp" / "snapshots").symlink_to(real)
    with pytest.raises(RuntimeError):
        sweep_stale_snapshots(data_dir)


def test_snapshot_unreadable_file_returns_safe_500(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses file permissions; the unreadable-file path cannot be exercised")
    settings = _live_vault(tmp_path)
    files_root = Path(settings.data_dir) / "files"
    secret = _write_vault_file(files_root, "m1/secret_name.bin", b"synthetic secret bytes")
    os.chmod(secret, 0o000)
    try:
        with _control_client(settings) as ctl:
            resp = ctl.post("/control/snapshot", headers=AUTH)
        assert resp.status_code == 500
        assert resp.json()["detail"] == "snapshot failed"
        assert "secret_name.bin" not in resp.text
        # The staging directory of the failed snapshot must not survive.
        assert list(snapshots_root(settings.data_dir).iterdir()) == []
    finally:
        os.chmod(secret, 0o600)


def test_ensure_private_dir_refuses_a_permissive_directory(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path)
    root = snapshots_root(Path(settings.data_dir))
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o755)
    with pytest.raises(RuntimeError):
        create_online_snapshot(Path(settings.data_dir), settings.db_path)
