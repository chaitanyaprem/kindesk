"""Logos phase 2b — UDS sync routes, live mutation capture and API-to-rebuild exits.

100% synthetic data in throwaway ``tmp_path`` vaults only. Nothing here reads
``data/`` or ``.env``; every name, value and file in this module is invented.
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.config import Settings
from backend.control import create_control_app
from backend.db import get_connection, init_db, sync_document_fts
from backend.demo_seed import reset_demo_family
from backend.main import build_runtime, create_app
from backend.sync_fold import (
    canonical_synced_state,
    collect_descendant_sync_uids,
    emit_local_hard_delete,
    emit_local_upsert,
)
from backend.vault import init_vault

TEST_PASSPHRASE = "synthetic-test-passphrase"
CONTROL_TOKEN = "synthetic-control-token-0123456789"
AUTH = {"Authorization": f"Bearer {CONTROL_TOKEN}"}
NOW = "2026-01-01T00:00:00+00:00"
CANARY_NAME = "CANARY_HARD_DEL_MEMBER_99"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _settings(tmp_path: Path, name: str, **overrides) -> Settings:
    kwargs: dict = {
        "data_dir": str(tmp_path / name),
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


def _live_vault(tmp_path: Path, name: str, **overrides) -> Settings:
    """A materialized, empty, synthetic vault (0700 dirs + schema)."""
    settings = _settings(tmp_path, name, **overrides)
    init_vault(Path(settings.data_dir))
    init_db(settings.db_path)
    return settings


def _control(settings: Settings) -> TestClient:
    return TestClient(create_control_app(build_runtime(settings), CONTROL_TOKEN))


def _browser(settings: Settings) -> TestClient:
    client = TestClient(create_app(settings))
    client.__enter__()
    response = client.post(
        "/api/auth/login", json={"passphrase": TEST_PASSPHRASE}
    )
    assert response.status_code == 200
    return client


def _pull_all(ctl: TestClient, limit: int = 5) -> list[dict]:
    events: list[dict] = []
    after = 0
    while True:
        response = ctl.get(
            "/sync/events",
            params={"after_seq": after, "limit": limit},
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        events.extend(body["events"])
        after = body["last_seq"]
        if not body["has_more"]:
            return events


def _apply(ctl: TestClient, events: list[dict]) -> dict:
    response = ctl.post("/sync/apply", json={"events": events}, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def _state(settings: Settings) -> dict:
    conn = get_connection(settings.db_path)
    try:
        return canonical_synced_state(conn)
    finally:
        conn.close()


def _ok(response, *expected: int):
    assert response.status_code in (expected or (200,)), (
        response.status_code,
        response.text,
    )
    return response.json()


# ---------------------------------------------------------------------------
# 1. auth + TCP isolation
# ---------------------------------------------------------------------------


def test_sync_endpoints_uds_auth_and_tcp_404(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-auth")
    ctl = _control(settings)

    for path in ("/sync/events", "/control/sync/events"):
        assert ctl.get(path).status_code == 401
        assert ctl.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    for path in (
        "/sync/apply",
        "/control/sync/apply",
        "/sync/genesis",
        "/control/sync/genesis",
    ):
        assert ctl.post(path, json={}).status_code == 401

    for path in ("/sync/events", "/control/sync/events"):
        assert ctl.get(path, params={"after_seq": -1}, headers=AUTH).status_code == 400
        assert ctl.get(path, params={"limit": 0}, headers=AUTH).status_code == 400
        assert ctl.get(path, params={"limit": 1001}, headers=AUTH).status_code == 400
        assert ctl.get(path, params={"after_seq": 0, "limit": 500}, headers=AUTH).status_code == 200

    for path in ("/sync/apply", "/control/sync/apply"):
        assert ctl.post(path, json={}, headers=AUTH).status_code == 400
        assert ctl.post(path, json={"events": "nope"}, headers=AUTH).status_code == 400
        assert (
            ctl.post(path, json={"events": [{}] * 1001}, headers=AUTH).status_code == 400
        )

    for path in ("/sync/genesis", "/control/sync/genesis"):
        assert ctl.post(path, headers=AUTH).status_code == 200

    browser = _browser(settings)
    try:
        for path in (
            "/sync",
            "/sync/",
            "/sync/events",
            "/sync/apply",
            "/sync/genesis",
            "/control/sync/events",
        ):
            assert browser.get(path).status_code == 404, path
            assert browser.post(path, json={}).status_code == 404, path
    finally:
        browser.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 2. live API mutations -> events -> identical rebuild (in order and reversed)
# ---------------------------------------------------------------------------


def test_http_api_mutations_emit_sync_events_and_rebuild_identically(
    tmp_path: Path,
) -> None:
    settings_a = _live_vault(tmp_path, "vault-a")
    browser = _browser(settings_a)
    try:
        member = _ok(
            browser.post("/api/members", json={"name": "Synthetic Alice"}), 201
        )
        member_id = member["id"]

        _ok(
            browser.patch(
                f"/api/members/{member_id}",
                json={"name": "Synthetic Alice Renamed", "blood_group": "O+"},
            )
        )

        condition = _ok(
            browser.post(
                f"/api/members/{member_id}/conditions",
                json={"name": "Synthetic Hypertension"},
            ),
            201,
        )
        condition_id = condition["id"]

        medication = _ok(
            browser.post(
                f"/api/members/{member_id}/medications",
                json={"name": "Synthetic Drug", "condition_id": condition_id},
            ),
            201,
        )
        _ok(
            browser.patch(
                f"/api/members/{member_id}/medications/{medication['id']}",
                json={"dose": "5 mg"},
            )
        )

        allergy = _ok(
            browser.post(
                f"/api/members/{member_id}/allergies",
                json={"substance": "Synthetic Dust"},
            ),
            201,
        )
        _ok(
            browser.patch(
                f"/api/members/{member_id}/allergies/{allergy['id']}",
                json={"severity": "mild"},
            )
        )

        _ok(
            browser.post(
                f"/api/members/{member_id}/vitals",
                json={
                    "kind": "pulse",
                    "value_num": 72,
                    "observed_at": "2026-01-01T00:00:00+00:00",
                },
            ),
            201,
        )
        doomed_vital = _ok(
            browser.post(
                f"/api/members/{member_id}/vitals",
                json={
                    "kind": "weight_kg",
                    "value_num": 61.5,
                    "observed_at": "2026-01-02T00:00:00+00:00",
                },
            ),
            201,
        )
        _ok(
            browser.delete(
                f"/api/members/{member_id}/vitals/{doomed_vital['id']}"
            )
        )

        immunization = _ok(
            browser.post(
                f"/api/members/{member_id}/immunizations",
                json={
                    "vaccine_name": "Synthetic Vaccine",
                    "administered_on": "2026-01-02",
                },
            ),
            201,
        )
        _ok(
            browser.patch(
                f"/api/members/{member_id}/immunizations/{immunization['id']}",
                json={"notes": "synthetic lot note"},
            )
        )

        scenario = _ok(
            browser.post(
                f"/api/members/{member_id}/scenarios",
                json={"title": "Synthetic Episode", "condition_id": condition_id},
            ),
            201,
        )
        scenario_id = scenario["id"]

        # A synthetic document + biomarker, written straight into the vault and
        # captured with the same helpers the routers use.
        doc_id = "synthetic-document-0001"
        conn = get_connection(settings_a.db_path)
        try:
            conn.execute(
                "INSERT INTO documents (id, member_id, kind, modality, title,"
                " original_filename, mime_type, file_uuid, page_count, status,"
                " notes, report_date, sha256, created_at, updated_at)"
                " VALUES (?, ?, 'lab', 'pdf', ?, ?, 'application/pdf', ?, 1,"
                " 'completed', NULL, ?, ?, ?, ?)",
                (
                    doc_id,
                    member_id,
                    "Synthetic Report",
                    "synthetic.pdf",
                    "abcdef0123456789abcdef",
                    "2026-01-01",
                    "synthetic-sha256",
                    NOW,
                    NOW,
                ),
            )
            conn.execute(
                "INSERT INTO document_pages (document_id, page_num, image_relpath,"
                " extracted_text) VALUES (?, 1, ?, ?)",
                (doc_id, f"files/{member_id}/{doc_id}_p1.png", "synthetic page text"),
            )
            cursor = conn.execute(
                "INSERT INTO biomarkers (document_id, member_id, canonical_key,"
                " display_name, raw_name, value_num, unit, status, page_num,"
                " observed_on, verified, created_at, updated_at)"
                " VALUES (?, ?, 'synthetic_key', 'Synthetic Marker', 'Synthetic Marker',"
                " 4.1, 'mg/dL', 'normal', 1, '2026-01-01', 0, ?, ?)",
                (doc_id, member_id, NOW, NOW),
            )
            biomarker_id = cursor.lastrowid
            sync_document_fts(conn, doc_id)
            conn.commit()
            emit_local_upsert(conn, "documents", doc_id)
            for (page_id,) in conn.execute(
                "SELECT id FROM document_pages WHERE document_id = ?", (doc_id,)
            ).fetchall():
                emit_local_upsert(conn, "document_pages", page_id)
            emit_local_upsert(conn, "biomarkers", biomarker_id)
            conn.commit()
        finally:
            conn.close()

        _ok(
            browser.post(
                f"/api/members/{member_id}/conditions/{condition_id}/documents/{doc_id}"
            )
        )
        _ok(
            browser.post(
                f"/api/members/{member_id}/scenarios/{scenario_id}/documents/{doc_id}"
            )
        )
        _ok(
            browser.patch(
                f"/api/members/{member_id}/documents/{doc_id}",
                json={"notes": "synthetic household note"},
            )
        )
        _ok(
            browser.patch(
                f"/api/members/{member_id}/biomarkers/{biomarker_id}",
                json={"value_num": 4.2},
            )
        )

        canary = _ok(
            browser.post("/api/members", json={"name": CANARY_NAME}), 201
        )
        _ok(browser.delete(f"/api/members/{canary['id']}"))
    finally:
        browser.__exit__(None, None, None)

    ctl_a = _control(settings_a)
    events = _pull_all(ctl_a)
    assert events, "the live mutations must have produced sync events"
    for event in events:
        assert CANARY_NAME not in json.dumps(event), event
    kinds = {event["kind"] for event in events}
    assert {"entity.upsert", "entity.patch", "entity.delete", "link.upsert", "hard_delete"} <= kinds

    settings_b = _live_vault(tmp_path, "vault-b")
    settings_c = _live_vault(tmp_path, "vault-c")
    result_b = _apply(_control(settings_b), events)
    result_c = _apply(_control(settings_c), list(reversed(events)))
    assert result_b["rejected"] == 0, result_b
    assert result_c["rejected"] == 0, result_c

    state_a = _state(settings_a)
    assert len(state_a["tables"]["members"]) == 1
    assert len(state_a["tables"]["documents"]) == 1
    assert len(state_a["tables"]["vitals"]) == 1
    assert state_a["links"]["condition_documents"]
    assert state_a["links"]["scenario_documents"]
    assert state_a == _state(settings_b)
    assert state_a == _state(settings_c)


# ---------------------------------------------------------------------------
# 3. demo rows never sync
# ---------------------------------------------------------------------------


def test_demo_family_never_emits_sync_events(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-demo")
    reset_demo_family(settings.db_path, Path(settings.data_dir))

    ctl = _control(settings)
    genesis = _ok(ctl.post("/sync/genesis", headers=AUTH))
    assert genesis["emitted"] == 0
    assert genesis["device_id"]

    pulled = _ok(ctl.get("/sync/events", headers=AUTH))
    assert pulled["events"] == []
    assert pulled["has_more"] is False


# ---------------------------------------------------------------------------
# 4. legacy vault: genesis + live edits rebuild identically
# ---------------------------------------------------------------------------


def test_legacy_vault_genesis_plus_live_api_edits_rebuilds_identically(
    tmp_path: Path,
) -> None:
    settings_a = _live_vault(tmp_path, "vault-legacy-a")
    member_id = "synthetic-member-0001"
    doc_id = "synthetic-document-0002"

    conn = get_connection(settings_a.db_path)
    try:
        conn.execute(
            "INSERT INTO members (id, name, relationship, birth_year, blood_group,"
            " created_at, updated_at) VALUES (?, ?, 'self', 1980, 'A+', ?, ?)",
            (member_id, "Synthetic Legacy Member", NOW, NOW),
        )
        conn.execute(
            "INSERT INTO documents (id, member_id, kind, modality, title,"
            " original_filename, mime_type, file_uuid, page_count, status,"
            " report_date, sha256, created_at, updated_at)"
            " VALUES (?, ?, 'lab', 'pdf', ?, ?, 'application/pdf', ?, 1,"
            " 'completed', '2025-12-31', ?, ?, ?)",
            (
                doc_id,
                member_id,
                "Synthetic Legacy Report",
                "legacy.pdf",
                "abcdef0123456789abcdef",
                "legacy-sha256",
                NOW,
                NOW,
            ),
        )
        conn.execute(
            "INSERT INTO document_pages (document_id, page_num, image_relpath,"
            " extracted_text) VALUES (?, 1, ?, ?)",
            (doc_id, f"files/{member_id}/{doc_id}_p1.png", "legacy page text"),
        )
        conn.execute(
            "INSERT INTO conditions (member_id, name, status, course,"
            " tracked_biomarkers_json, verified, created_at, updated_at)"
            " VALUES (?, 'Synthetic Legacy Condition', 'active', 'chronic', '[]', 1, ?, ?)",
            (member_id, NOW, NOW),
        )
        sync_document_fts(conn, doc_id)
        conn.commit()
        legacy_condition_id = conn.execute(
            "SELECT id FROM conditions WHERE member_id = ?", (member_id,)
        ).fetchone()[0]
    finally:
        conn.close()

    ctl_a = _control(settings_a)
    first = _ok(ctl_a.post("/sync/genesis", headers=AUTH))
    assert first["emitted"] > 0
    second = _ok(ctl_a.post("/sync/genesis", headers=AUTH))
    assert second["emitted"] == 0

    browser = _browser(settings_a)
    try:
        _ok(
            browser.patch(
                f"/api/members/{member_id}",
                json={"name": "Synthetic Legacy Member Renamed"},
            )
        )
        _ok(
            browser.patch(
                f"/api/members/{member_id}/documents/{doc_id}",
                json={"notes": "synthetic legacy note"},
            )
        )
        _ok(
            browser.delete(
                f"/api/members/{member_id}/conditions/{legacy_condition_id}"
            )
        )
    finally:
        browser.__exit__(None, None, None)

    events = _pull_all(ctl_a)
    settings_b = _live_vault(tmp_path, "vault-legacy-b")
    result = _apply(_control(settings_b), events)
    assert result["rejected"] == 0, result

    assert _state(settings_a) == _state(settings_b)


# ---------------------------------------------------------------------------
# Phase 2 rev2 — request-level guards
# ---------------------------------------------------------------------------


def test_sync_apply_rejects_oversize_body(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-oversize")
    ctl = _control(settings)

    padding = "a" * (9 * 1024 * 1024)
    response = ctl.post(
        "/sync/apply", json={"events": [{"event_id": "big", "pad": padding}]}, headers=AUTH
    )
    assert response.status_code == 413, response.text

    # A malformed body is still a 400, never a 500.
    assert (
        ctl.post(
            "/sync/apply", content=b"not json", headers={**AUTH, "Content-Type": "application/json"}
        ).status_code
        == 400
    )


# ---------------------------------------------------------------------------
# Phase 2 rev3 — ON DELETE SET NULL rows survive a document hard delete
# ---------------------------------------------------------------------------


def test_document_hard_delete_preserves_verified_medication_across_all_peers(
    tmp_path: Path,
) -> None:
    settings_a = _live_vault(tmp_path, "vault-med-a")
    member_id = "synthetic-member-med"
    doc_id = "synthetic-document-med"

    conn = get_connection(settings_a.db_path)
    try:
        conn.execute(
            "INSERT INTO members (id, name, created_at, updated_at)"
            " VALUES (?, ?, ?, ?)",
            (member_id, "Synthetic Med Member", NOW, NOW),
        )
        conn.execute(
            "INSERT INTO documents (id, member_id, kind, modality, title,"
            " original_filename, mime_type, file_uuid, page_count, status,"
            " report_date, sha256, created_at, updated_at)"
            " VALUES (?, ?, 'lab', 'pdf', ?, ?, 'application/pdf', ?, 1,"
            " 'completed', '2026-01-01', 'synthetic-sha256', ?, ?)",
            (
                doc_id,
                member_id,
                "Synthetic Report",
                "synthetic.pdf",
                "abcdef0123456789abcdef",
                NOW,
                NOW,
            ),
        )
        cursor = conn.execute(
            "INSERT INTO medications (member_id, document_id, name, verified,"
            " created_at, updated_at) VALUES (?, ?, 'Synthetic Drug', 1, ?, ?)",
            (member_id, doc_id, NOW, NOW),
        )
        medication_id = cursor.lastrowid
        conn.commit()
        emit_local_upsert(conn, "members", member_id)
        emit_local_upsert(conn, "documents", doc_id)
        emit_local_upsert(conn, "medications", medication_id)
        conn.commit()
    finally:
        conn.close()

    ctl_a = _control(settings_a)
    before = _pull_all(ctl_a)
    assert before

    conn = get_connection(settings_a.db_path)
    try:
        doc_uid, descendants = collect_descendant_sync_uids(conn, "documents", doc_id)
        assert doc_uid
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        emit_local_hard_delete(
            conn, "documents", doc_uid, descendants, commit=False
        )
        conn.commit()
        row = conn.execute(
            "SELECT document_id, verified FROM medications WHERE id = ?",
            (medication_id,),
        ).fetchone()
        assert row["document_id"] is None and row["verified"] == 1
    finally:
        conn.close()

    after = _pull_all(ctl_a)
    hard_deletes = [event for event in after if event["kind"] == "hard_delete"]
    assert len(hard_deletes) == 1

    # Peer B: a fresh vault rebuilt from Peer A's log.
    settings_b = _live_vault(tmp_path, "vault-med-b")
    result_b = _apply(_control(settings_b), after)
    assert result_b["rejected"] == 0, result_b
    assert _state(settings_a) == _state(settings_b)
    conn_b = get_connection(settings_b.db_path)
    try:
        row = conn_b.execute(
            "SELECT document_id, verified FROM medications"
        ).fetchone()
        assert row is not None
        assert row["document_id"] is None and row["verified"] == 1
    finally:
        conn_b.close()

    # Peer C: the document hard delete lands BEFORE the medication upsert.
    def _pick(table: str) -> dict:
        for event in before:
            if event["kind"] != "entity.upsert":
                continue
            if json.loads(event["payload"])["table"] == table:
                return event
        raise AssertionError(f"no {table} upsert in the log")

    settings_c = _live_vault(tmp_path, "vault-med-c")
    result_c = _apply(
        _control(settings_c),
        [_pick("members"), _pick("documents"), hard_deletes[0], _pick("medications")],
    )
    assert result_c["rejected"] == 0, result_c
    conn_c = get_connection(settings_c.db_path)
    try:
        row = conn_c.execute(
            "SELECT document_id, verified FROM medications"
        ).fetchone()
        assert row is not None
        assert row["document_id"] is None and row["verified"] == 1
    finally:
        conn_c.close()
