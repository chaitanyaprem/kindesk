"""M1 gate: vault hardening, auth gate, CSP headers, member CRUD, cascade delete."""
from __future__ import annotations

import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import db as db_mod
from backend import vault
from backend.config import Settings
from backend.main import create_app
from backend.vault import ensure_member_files_dir, write_private_bytes

CSP_EXPECTED = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' blob: data:; font-src 'self'; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
)

ALL_TABLES = {
    "members",
    "documents",
    "document_pages",
    "biomarkers",
    "ingestion_jobs",
    "chat_messages",
    "guidelines_fts",
}


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# (a) Vault permissions + SQLite hardening
# ---------------------------------------------------------------------------


def test_vault_permissions_and_sqlite_setup(client, data_dir):
    assert _mode(data_dir) == 0o700
    assert _mode(data_dir / "files") == 0o700
    assert _mode(data_dir / "tmp") == 0o700

    db_path = data_dir / "kindesk.db"
    assert db_path.exists()
    assert _mode(db_path) == 0o600

    conn = db_mod.get_connection(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        names = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert ALL_TABLES <= names
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (b) Strict security headers
# ---------------------------------------------------------------------------


def test_security_headers_present(client, auth_client):
    for resp in (client.get("/api/health"), auth_client.get("/api/members")):
        assert resp.headers["content-security-policy"] == CSP_EXPECTED
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["x-frame-options"] == "DENY"


# ---------------------------------------------------------------------------
# (c) Auth gate
# ---------------------------------------------------------------------------


def test_unauthenticated_members_request_is_401(client):
    assert client.get("/api/members").status_code == 401


def test_login_with_bad_passphrase_is_401(client):
    resp = client.post("/api/auth/login", json={"passphrase": "definitely-wrong"})
    assert resp.status_code == 401
    assert "kindesk_session" not in resp.cookies


def test_login_sets_httponly_lax_cookie_without_secure(client, passphrase):
    resp = client.post("/api/auth/login", json={"passphrase": passphrase})
    assert resp.status_code == 200
    assert resp.json() == {"authenticated": True}

    set_cookie = resp.headers["set-cookie"]
    assert "kindesk_session=" in set_cookie
    attrs = [part.strip().lower() for part in set_cookie.split(";")[1:]]
    assert "httponly" in attrs
    assert "samesite=lax" in attrs
    assert "secure" not in attrs  # cookie_secure=False -> no Secure attribute
    assert "path=/" in attrs

    # The issued session cookie now grants access.
    assert client.get("/api/members").status_code == 200


def test_auth_status_reports_state(client, passphrase):
    before = client.get("/api/auth/status").json()
    assert before == {"authenticated": False, "auth_disabled": False}

    client.post("/api/auth/login", json={"passphrase": passphrase})
    after = client.get("/api/auth/status").json()
    assert after == {"authenticated": True, "auth_disabled": False}


def test_logout_clears_auth(client, passphrase):
    client.post("/api/auth/login", json={"passphrase": passphrase})
    assert client.get("/api/members").status_code == 200

    resp = client.post("/api/auth/logout")
    assert resp.status_code == 200
    assert resp.json() == {"authenticated": False}

    assert client.get("/api/members").status_code == 401


# ---------------------------------------------------------------------------
# (d) auth_disabled override
# ---------------------------------------------------------------------------


def test_auth_disabled_allows_access_without_cookie(tmp_path):
    disabled_settings = Settings(
        data_dir=str(tmp_path / "vault-disabled"),
        auth_passphrase="whatever",
        auth_disabled=True,
    )
    with TestClient(create_app(disabled_settings)) as anon:
        assert anon.get("/api/members").status_code == 200
        assert anon.get("/api/auth/status").json() == {
            "authenticated": True,
            "auth_disabled": True,
        }


# ---------------------------------------------------------------------------
# (e) Member CRUD
# ---------------------------------------------------------------------------


def test_member_crud(auth_client):
    payload = {
        "name": "Synthetic Aarav",
        "relationship": "self",
        "birth_year": 1975,
        "sex_at_birth": "male",
        "avatar_color": "#63B99E",
        "allergies": ["Penicillin"],
        "medications": ["SyntheticMetformin"],
        "conditions": ["SyntheticPrediabetes"],
    }
    created = auth_client.post("/api/members", json=payload)
    assert created.status_code == 201
    member = created.json()
    assert member["name"] == payload["name"]
    assert member["allergies"] == ["Penicillin"]
    assert member["document_count"] == 0
    member_id = member["id"]

    listing = auth_client.get("/api/members").json()
    assert any(m["id"] == member_id for m in listing)

    fetched = auth_client.get(f"/api/members/{member_id}")
    assert fetched.status_code == 200
    assert fetched.json()["relationship"] == "self"

    patched = auth_client.patch(
        f"/api/members/{member_id}", json={"name": "Renamed Synthetic", "birth_year": 1976}
    )
    assert patched.status_code == 200
    updated = patched.json()
    assert updated["name"] == "Renamed Synthetic"
    assert updated["birth_year"] == 1976
    assert updated["relationship"] == "self"  # untouched fields preserved
    assert updated["allergies"] == ["Penicillin"]

    assert auth_client.get("/api/members/no-such-member").status_code == 404
    assert (
        auth_client.patch("/api/members/no-such-member", json={"name": "x"}).status_code
        == 404
    )
    assert auth_client.delete("/api/members/no-such-member").status_code == 404


# ---------------------------------------------------------------------------
# (f) Member deletion cascade: DB rows + files + WAL checkpoint
# ---------------------------------------------------------------------------


def test_member_delete_cascades_rows_files_and_wal(auth_client, data_dir):
    created = auth_client.post("/api/members", json={"name": "Cascade Test Member"})
    assert created.status_code == 201
    member_id = created.json()["id"]

    db_path = data_dir / "kindesk.db"
    conn = db_mod.get_connection(db_path)
    try:
        now = _now()
        doc_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO documents (id, member_id, kind, modality, title, status,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, member_id, "lab_report", "text", "Synthetic CBC panel",
             "completed", now, now),
        )
        conn.execute(
            "INSERT INTO biomarkers (member_id, document_id, canonical_key,"
            " display_name, value_num, unit, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (member_id, doc_id, "glucose", "Glucose", 99.0, "mg/dL", "normal",
             now, now),
        )
        conn.commit()
    finally:
        conn.close()

    member_files = ensure_member_files_dir(data_dir, member_id)
    write_private_bytes(member_files / "test.txt", b"synthetic cascade fixture")
    assert (member_files / "test.txt").exists()

    resp = auth_client.delete(f"/api/members/{member_id}")
    assert resp.status_code == 200
    assert resp.json() == {"deleted": True, "id": member_id}

    conn = db_mod.get_connection(db_path)
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM members WHERE id = ?", (member_id,)
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM documents WHERE member_id = ?", (member_id,)
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM biomarkers WHERE member_id = ?", (member_id,)
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()

    assert not (data_dir / "files" / member_id).exists()

    wal_path = Path(str(db_path) + "-wal")
    assert (not wal_path.exists()) or wal_path.stat().st_size == 0


# ---------------------------------------------------------------------------
# Vault unit-level guarantees
# ---------------------------------------------------------------------------


def test_member_id_validation_rejects_path_traversal(data_dir):
    vault.init_vault(data_dir)
    for bad in ("../evil", "a/b", "..", "", "member id", "mem.ber"):
        with pytest.raises(ValueError):
            ensure_member_files_dir(data_dir, bad)
        with pytest.raises(ValueError):
            vault.delete_member_files(data_dir, bad)

    good = ensure_member_files_dir(data_dir, "member_42-abc")
    assert good.is_dir()
    assert _mode(good) == 0o700


def test_write_private_bytes_forces_0600(data_dir):
    vault.init_vault(data_dir)
    member_dir = ensure_member_files_dir(data_dir, "member_1")
    target = write_private_bytes(member_dir / "note.txt", b"synthetic note")
    assert target.read_bytes() == b"synthetic note"
    assert _mode(target) == 0o600


# ---------------------------------------------------------------------------
# Startup passphrase guard, login backoff, and disabled API docs
# ---------------------------------------------------------------------------


def test_refuses_default_or_weak_passphrase_on_startup(tmp_path):
    for bad in ("change-me-household-passphrase", "", "short"):
        bad_settings = Settings(
            data_dir=str(tmp_path / f"vault-{len(bad)}"),
            auth_passphrase=bad,
            auth_disabled=False,
        )
        with pytest.raises(RuntimeError, match="KINDESK_AUTH_PASSPHRASE"):
            with TestClient(create_app(bad_settings)):
                pass


def test_login_rate_limit_blocks_after_five_failures(client, passphrase):
    for _ in range(5):
        resp = client.post("/api/auth/login", json={"passphrase": "wrong-passphrase"})
        assert resp.status_code == 401
    blocked = client.post("/api/auth/login", json={"passphrase": passphrase})
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1


def test_openapi_and_docs_disabled_by_default(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404
