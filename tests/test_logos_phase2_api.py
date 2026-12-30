"""Logos phase 2b — UDS sync routes, live mutation capture and API-to-rebuild exits.

100% synthetic data in throwaway ``tmp_path`` vaults only. Nothing here reads
``data/`` or ``.env``; every name, value and file in this module is invented.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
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
    enable_sync_capture,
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


def _live_vault(
    tmp_path: Path, name: str, *, sync: bool = True, **overrides
) -> Settings:
    """A materialized, empty, synthetic vault (0700 dirs + schema)."""
    settings = _settings(tmp_path, name, **overrides)
    init_vault(Path(settings.data_dir))
    init_db(settings.db_path)
    if sync:
        conn = get_connection(settings.db_path)
        try:
            enable_sync_capture(conn)
        finally:
            conn.close()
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
            "/sync/files/missing",
            "/sync/files/describe",
            "/sync/files/piece",
            "/control/sync/events",
            "/control/sync/files/missing",
            "/control/sync/files/describe",
            "/control/sync/files/piece",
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


# ---------------------------------------------------------------------------
# 6. id-only pull surface + byte-budgeted pull pages
# ---------------------------------------------------------------------------


def _emit_synthetic_members(settings: Settings, count: int) -> None:
    """Insert ``count`` synthetic members and emit one upsert event for each."""
    conn = get_connection(settings.db_path)
    try:
        for index in range(count):
            member_id = f"synthetic-member-{index:04d}"
            conn.execute(
                "INSERT INTO members (id, name, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (member_id, f"Synthetic Member {index:04d}", NOW, NOW),
            )
            emit_local_upsert(conn, "members", member_id)
        conn.commit()
    finally:
        conn.close()


def test_sync_event_ids_pagination_and_tcp_404(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-event-ids")
    _emit_synthetic_members(settings, 7)
    ctl = _control(settings)

    for path in ("/sync/event-ids", "/control/sync/event-ids"):
        assert ctl.get(path).status_code == 401
        assert (
            ctl.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
        )
        assert ctl.get(path, params={"after_seq": -1}, headers=AUTH).status_code == 400
        assert ctl.get(path, params={"limit": 0}, headers=AUTH).status_code == 400
        assert ctl.get(path, params={"limit": 10001}, headers=AUTH).status_code == 400

    full_events = _pull_all(ctl, limit=100)
    expected = [event["event_id"] for event in full_events]
    assert len(expected) == 7
    last_event_seq = full_events[-1]["seq"]

    first = _ok(
        ctl.get("/sync/event-ids", params={"after_seq": 0, "limit": 2}, headers=AUTH)
    )
    assert set(first) == {"event_ids", "last_seq", "has_more"}
    assert first["event_ids"] == expected[:2]
    assert first["has_more"] is True

    collected: list[str] = []
    after = 0
    pages = 0
    while True:
        body = _ok(
            ctl.get(
                "/sync/event-ids",
                params={"after_seq": after, "limit": 2},
                headers=AUTH,
            )
        )
        collected.extend(body["event_ids"])
        after = body["last_seq"]
        pages += 1
        assert pages < 20
        if not body["has_more"]:
            break
    assert pages > 1
    assert collected == expected

    # The alias answers the same page as the primary path.
    alias = _ok(
        ctl.get(
            "/control/sync/event-ids",
            params={"after_seq": 0, "limit": 10000},
            headers=AUTH,
        )
    )
    assert alias["event_ids"] == expected
    assert alias["has_more"] is False
    assert alias["last_seq"] == last_event_seq

    # An exhausted page reports the caller's own cursor back.
    empty = _ok(
        ctl.get(
            "/sync/event-ids",
            params={"after_seq": alias["last_seq"], "limit": 5},
            headers=AUTH,
        )
    )
    assert empty == {
        "event_ids": [],
        "last_seq": alias["last_seq"],
        "has_more": False,
    }

    browser = _browser(settings)
    try:
        for path in ("/sync/event-ids", "/control/sync/event-ids"):
            assert browser.get(path).status_code == 404, path
            assert browser.post(path, json={}).status_code == 404, path
    finally:
        browser.__exit__(None, None, None)


def test_sync_events_max_bytes_pagination(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-max-bytes")
    _emit_synthetic_members(settings, 40)
    ctl = _control(settings)

    full = _pull_all(ctl, limit=500)
    assert len(full) == 40

    first = _ok(
        ctl.get(
            "/sync/events",
            params={"after_seq": 0, "limit": 500, "max_bytes": 1024},
            headers=AUTH,
        )
    )
    assert 1 <= len(first["events"]) < len(full)
    assert first["has_more"] is True

    collected: list[dict] = []
    after = 0
    for _ in range(500):
        body = _ok(
            ctl.get(
                "/sync/events",
                params={"after_seq": after, "limit": 500, "max_bytes": 1024},
                headers=AUTH,
            )
        )
        assert body["events"], "a budgeted page must always make progress"
        collected.extend(body["events"])
        after = body["last_seq"]
        if not body["has_more"]:
            break
    ids = [event["event_id"] for event in collected]
    assert ids == [event["event_id"] for event in full]
    assert len(set(ids)) == len(ids)

    for bad in (1023, 16 * 1024 * 1024 + 1):
        assert (
            ctl.get(
                "/sync/events", params={"max_bytes": bad}, headers=AUTH
            ).status_code
            == 400
        )


# ---------------------------------------------------------------------------
# Phase 3 rev3 — per-event outcomes and UTF-8 byte budgets
# ---------------------------------------------------------------------------


def test_sync_apply_returns_per_event_outcomes_isolated_from_deferred_orphans(
    tmp_path: Path,
) -> None:
    """A deferred orphan the caller never submitted must not decide its outcome.

    The batch counters are global: an unrelated row already waiting in
    ``sync_deferred_events`` makes ``deferred`` non-zero for *every* request. A
    peer that keyed off the counters would index a frame the engine actually
    skipped, so a hard-deleted event could be resurrected and re-broadcast.
    """
    from backend.sync_fold import generate_uuid7, hlc_tick

    settings = _live_vault(tmp_path, "vault-outcomes")
    _emit_synthetic_members(settings, 3)
    ctl = _control(settings)

    pulled = _pull_all(ctl, limit=100)
    assert len(pulled) == 3
    duplicate = pulled[0]

    orphan_id = "synthetic-deferred-orphan-0001"
    fresh_hlc = ""
    conn = get_connection(settings.db_path)
    try:
        # An orphan waiting on a parent that never arrives — planted directly so
        # it is in the queue before this request is made.
        conn.execute(
            "INSERT INTO sync_deferred_events"
            "(event_id, hlc, kind, origin_device, payload, created_at, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                orphan_id,
                duplicate["hlc"],
                "entity.upsert",
                "synthetic-remote-device",
                json.dumps(
                    {
                        "table": "documents",
                        "sync_uid": generate_uuid7(),
                        "fields": {"title": "SYNTHETIC_ORPHAN_DOCUMENT"},
                        "refs": {"member_id": generate_uuid7()},
                    }
                ),
                NOW,
                "missing parent",
            ),
        )
        fresh_hlc = hlc_tick(conn)
        conn.commit()
    finally:
        conn.close()

    body = _apply(ctl, [duplicate])
    # The submitted event was already in the log, so *its* outcome is "skipped"
    # even though the global deferred count is 1 because of the orphan.
    assert body["outcomes"] == {duplicate["event_id"]: "skipped"}
    assert orphan_id not in body["outcomes"]
    assert body["skipped"] == 1
    assert body["applied"] == 0
    assert body["deferred"] == 1

    # A brand-new event still reports its own "applied" outcome.
    fresh = {
        "event_id": "synthetic-outcome-fresh-0001",
        "hlc": fresh_hlc,
        "kind": "entity.upsert",
        "origin_device": "synthetic-remote-device",
        "payload": {
            "table": "members",
            "sync_uid": generate_uuid7(),
            "fields": {
                "name": "Synthetic Remote Member",
                "created_at": NOW,
                "updated_at": NOW,
            },
            "refs": {},
        },
        "created_at": NOW,
    }
    body = _apply(ctl, [fresh])
    assert body["outcomes"] == {fresh["event_id"]: "applied"}
    assert body["applied"] == 1
    assert orphan_id not in body["outcomes"]

    # A malformed event the caller named is reported as "rejected" under its id.
    bad = {"event_id": "synthetic-outcome-bad-0001", "hlc": "not-a-canonical-hlc"}
    body = _apply(ctl, [bad])
    assert body["outcomes"] == {"synthetic-outcome-bad-0001": "rejected"}
    assert body["rejected"] == 1


def test_sync_events_max_bytes_counts_utf8_bytes_for_multibyte_text(
    tmp_path: Path,
) -> None:
    """``max_bytes`` is a wire budget: it must count UTF-8 bytes, not characters."""
    settings = _live_vault(tmp_path, "vault-utf8-bytes")
    conn = get_connection(settings.db_path)
    try:
        for index in range(6):
            member_id = f"synthetic-member-utf8-{index:04d}"
            conn.execute(
                "INSERT INTO members (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (
                    member_id,
                    "सिंथेटिक सदस्य " + ("क" * 150),
                    NOW,
                    NOW,
                ),
            )
            emit_local_upsert(conn, "members", member_id)
        conn.commit()
    finally:
        conn.close()

    ctl = _control(settings)
    full = _pull_all(ctl, limit=500)
    assert len(full) == 6

    def _serialized(event: dict) -> str:
        return json.dumps(event, ensure_ascii=False, separators=(",", ":"))

    byte_costs = [len(_serialized(event).encode("utf-8")) + 1 for event in full]
    char_costs = [len(_serialized(event)) + 1 for event in full]
    # The rows really are multibyte: bytes strictly exceed characters.
    assert all(b > c for b, c in zip(byte_costs, char_costs))

    def _rows_that_fit(costs: list[int], budget: int) -> int:
        rows = 0
        total = 0
        for cost in costs:
            if rows and total + cost > budget:
                break
            total += cost
            rows += 1
        return rows

    budget = 2048
    assert _rows_that_fit(byte_costs, budget) < _rows_that_fit(char_costs, budget)

    page = _ok(
        ctl.get(
            "/sync/events",
            params={"after_seq": 0, "limit": 500, "max_bytes": budget},
            headers=AUTH,
        )
    )
    assert len(page["events"]) == _rows_that_fit(byte_costs, budget)
    assert page["has_more"] is True

    # Paging with the byte budget still walks the whole log exactly once.
    collected: list[dict] = []
    after = 0
    for _ in range(50):
        body = _ok(
            ctl.get(
                "/sync/events",
                params={"after_seq": after, "limit": 500, "max_bytes": budget},
                headers=AUTH,
            )
        )
        assert body["events"], "a budgeted page must always make progress"
        collected.extend(body["events"])
        after = body["last_seq"]
        if not body["has_more"]:
            break
    assert [event["event_id"] for event in collected] == [
        event["event_id"] for event in full
    ]


# ---------------------------------------------------------------------------
# A KinDesk that never syncs records nothing
# ---------------------------------------------------------------------------

_SYNC_LOG_TABLES = (
    "sync_events",
    "sync_field_clocks",
    "sync_tombstones",
    "sync_extraction_runs",
    "sync_extraction_rows",
)


def _count(settings: Settings, table: str) -> int:
    conn = get_connection(settings.db_path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def test_a_vault_that_never_syncs_records_no_changes(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-plain", sync=False)
    browser = _browser(settings)
    try:
        member = _ok(browser.post("/api/members", json={"name": "Synthetic One"}), 201)["id"]
        base = f"/api/members/{member}"
        med = _ok(browser.post(f"{base}/medications", json={"name": "Samplemed"}), 201)
        _ok(browser.patch(f"{base}/medications/{med['id']}", json={"dose": "5 mg"}))
        _ok(browser.delete(f"{base}/medications/{med['id']}"))
        _ok(browser.post(f"{base}/allergies", json={"substance": "Synthetic pollen"}), 201)
        gone = _ok(browser.post("/api/members", json={"name": "Synthetic Two"}), 201)["id"]
        _ok(browser.delete(f"/api/members/{gone}"))
    finally:
        browser.__exit__(None, None, None)

    for table in _SYNC_LOG_TABLES:
        assert _count(settings, table) == 0, table
    # Rows still get their permanent id, so sync can start later.
    conn = get_connection(settings.db_path)
    try:
        assert conn.execute("SELECT sync_uid FROM allergies").fetchone()[0]
    finally:
        conn.close()


def test_sync_started_later_carries_old_rows_and_edits_made_while_off(
    tmp_path: Path,
) -> None:
    plain = _live_vault(tmp_path, "vault-a", sync=False)
    logos = _settings(tmp_path, "vault-a", logos_mode=True)

    def edit(settings: Settings, work) -> None:
        client = TestClient(create_app(settings), base_url="http://127.0.0.1:8770")
        with client:
            _ok(client.post("/api/auth/login", json={"passphrase": TEST_PASSPHRASE}))
            work(client)

    ids: dict = {}

    def before_sync(client) -> None:
        ids["member"] = _ok(
            client.post("/api/members", json={"name": "Synthetic One"}), 201
        )["id"]
        base = f"/api/members/{ids['member']}"
        ids["med"] = _ok(
            client.post(f"{base}/medications", json={"name": "Samplemed", "dose": "5 mg"}), 201
        )["id"]
        ids["old"] = _ok(
            client.post(f"{base}/allergies", json={"substance": "Synthetic pollen"}), 201
        )["id"]

    def change(dose: str):
        def work(client) -> None:
            base = f"/api/members/{ids['member']}"
            _ok(client.patch(f"{base}/medications/{ids['med']}", json={"dose": dose}))

        return work

    def delete_old(client) -> None:
        _ok(client.delete(f"/api/members/{ids['member']}/allergies/{ids['old']}"))

    edit(plain, before_sync)
    assert _count(plain, "sync_events") == 0

    # Logos mode starts: the core asks for genesis, and a peer gets everything.
    edit(logos, change("10 mg"))
    ctl = _control(logos)
    _ok(ctl.post("/sync/genesis", headers=AUTH))
    peer = _live_vault(tmp_path, "vault-b", sync=False)
    _apply(_control(peer), _pull_all(ctl))
    assert _state(peer) == _state(logos)
    assert _state(peer)["tables"]["medications"]
    assert _state(peer)["tables"]["allergies"]

    # The same vault opened without Logos keeps recording, so nothing is lost.
    edit(plain, change("20 mg"))
    edit(plain, delete_old)
    edit(logos, change("30 mg"))
    ctl = _control(logos)
    _ok(ctl.post("/sync/genesis", headers=AUTH))
    _apply(_control(peer), _pull_all(ctl))
    assert _state(peer) == _state(logos)
    assert not _state(peer)["tables"]["allergies"]
    assert "30 mg" in json.dumps(_state(peer)["tables"]["medications"])


# ---------------------------------------------------------------------------
# Medications, allergies and conditions typed into the member form
# ---------------------------------------------------------------------------


def _start(settings: Settings, work=None):
    """One run of the engine: start, sign in, do ``work``, stop."""
    app = create_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:8770") as client:
        _ok(client.post("/api/auth/login", json={"passphrase": TEST_PASSPHRASE}))
        return work(client) if work else None


def _exchange(*vaults: Settings) -> None:
    for _ in range(2):
        for source in vaults:
            events = _pull_all(_control(source))
            for target in vaults:
                if target is not source:
                    assert _apply(_control(target), events)["rejected"] == 0


_LISTS = {
    "medications": ["Samplemed"],
    "allergies": ["Synthetic pollen"],
    "conditions": ["Sample condition"],
}


def _add_member_with_lists(client) -> None:
    _ok(client.post("/api/members", json={"name": "Asha Sample", **_LISTS}), 201)


def _profile(client) -> dict:
    member = _ok(client.get("/api/members"))[0]["id"]
    return {
        table: [
            (row.get("name") or row.get("substance"), row.get("dose"))
            for row in _ok(client.get(f"/api/members/{member}/{table}"))
        ]
        for table in _LISTS
    }


def _edit_and_delete(client) -> None:
    member = _ok(client.get("/api/members"))[0]["id"]
    base = f"/api/members/{member}"
    med = _ok(client.get(f"{base}/medications"))[0]["id"]
    _ok(client.patch(f"{base}/medications/{med}", json={"dose": "10 mg"}))
    allergy = _ok(client.get(f"{base}/allergies"))[0]["id"]
    _ok(client.delete(f"{base}/allergies/{allergy}"))


_AFTER_EDIT = {
    "medications": [("Samplemed", "10 mg")],
    "allergies": [],
    "conditions": [("Sample condition", None)],
}


@pytest.fixture
def older_version(monkeypatch):
    """Up to v0.4.3 saving the form made no rows; each device did it at its next start."""
    monkeypatch.setattr("backend.routers.members.add_typed_list_items", lambda *_: 0)


def test_lists_typed_into_the_member_form_sync_between_devices(
    tmp_path: Path, older_version
) -> None:
    a = _settings(tmp_path, "a", logos_mode=True)
    b = _settings(tmp_path, "b", logos_mode=True)
    _start(b)
    _start(a, _add_member_with_lists)
    _exchange(a, b)
    # Both turn the lists into rows on their own, before hearing from the other.
    _start(a)
    _start(b)
    _exchange(a, b)
    assert _start(a, _profile) == _start(b, _profile)

    _start(a, _edit_and_delete)
    _exchange(a, b)
    for settings in (a, b):
        # Starting again must not bring the deleted allergy back.
        _start(settings)
        assert _start(settings, _profile) == _AFTER_EDIT
    _exchange(a, b)
    assert _state(a) == _state(b)


def test_an_edit_survives_a_device_that_starts_later(tmp_path: Path, older_version) -> None:
    a = _settings(tmp_path, "a", logos_mode=True)
    b = _settings(tmp_path, "b", logos_mode=True)
    _start(b)
    _start(a, _add_member_with_lists)
    _exchange(a, b)
    _start(a)
    _start(a, _edit_and_delete)
    # B was off the network: it makes its own rows after A's edit.
    _start(b)
    _exchange(a, b)
    assert _start(a, _profile) == _start(b, _profile) == _AFTER_EDIT
    assert _state(a) == _state(b)


def test_devices_that_already_made_separate_copies_agree_after_an_update(
    tmp_path: Path, older_version
) -> None:
    """Up to v0.4.2 each device kept its own copy under its own random id."""
    a = _settings(tmp_path, "a", logos_mode=True)
    b = _settings(tmp_path, "b", logos_mode=True)
    _start(b)
    _start(a, _add_member_with_lists)
    _exchange(a, b)
    for settings in (a, b):
        init_db(settings.db_path)  # what v0.4.2 did at a start
    _start(a)
    _exchange(a, b)
    _start(b)
    _exchange(a, b)
    assert _start(a, _profile) == _start(b, _profile)
    assert all(len(rows) == 1 for rows in _start(b, _profile).values())
    _start(a, _edit_and_delete)
    _exchange(a, b)
    assert _start(b, _profile) == _AFTER_EDIT


def test_a_restart_records_nothing_twice(tmp_path: Path, older_version) -> None:
    a = _settings(tmp_path, "a", logos_mode=True)
    b = _settings(tmp_path, "b", logos_mode=True)
    _start(b)
    _start(a, _add_member_with_lists)
    _start(a)
    _exchange(a, b)
    before = _count(a, "sync_events"), _count(b, "sync_events")
    for settings in (a, b):
        _start(settings)
        _start(settings)
    assert (_count(a, "sync_events"), _count(b, "sync_events")) == before


def _member_path(client) -> str:
    return f"/api/members/{_ok(client.get('/api/members'))[0]['id']}"


def _delete_all_items(client) -> None:
    base = _member_path(client)
    for table in _LISTS:
        for row in _ok(client.get(f"{base}/{table}")):
            _ok(client.delete(f"{base}/{table}/{row['id']}"))


def test_items_typed_into_the_form_are_there_at_once_on_every_device(tmp_path: Path) -> None:
    a = _settings(tmp_path, "a", logos_mode=True)
    b = _settings(tmp_path, "b", logos_mode=True)
    _start(b)

    def add(client) -> dict:
        _add_member_with_lists(client)
        return _profile(client)

    typed = _start(a, add)
    assert typed == {table: [(names[0], None)] for table, names in _LISTS.items()}
    _exchange(a, b)
    assert _start(b, _profile) == typed
    before = _count(a, "sync_events"), _count(b, "sync_events")
    _start(a)
    _start(b)
    assert (_count(a, "sync_events"), _count(b, "sync_events")) == before

    _start(b, _delete_all_items)
    _exchange(a, b)
    for settings in (a, b):
        _start(settings)
        assert not any(_start(settings, _profile).values())
    _exchange(a, b)
    assert _state(a) == _state(b)


@pytest.mark.parametrize("typed_first", [True, False])
@pytest.mark.parametrize("old", [True, False])
def test_an_item_both_typed_and_added_by_hand_stays_deleted_everywhere(
    tmp_path: Path, monkeypatch, typed_first: bool, old: bool
) -> None:
    if old:
        monkeypatch.setattr("backend.routers.members.add_typed_list_items", lambda *_: 0)
    a, b, late = (_settings(tmp_path, name, logos_mode=True) for name in ("a", "b", "late"))
    _start(b)

    def add_both_ways(client) -> None:
        _ok(client.post("/api/members", json={"name": "Asha Sample"}), 201)
        base = _member_path(client)
        steps = [
            lambda: _ok(client.patch(base, json={"medications": ["Samplemed"]})),
            lambda: _ok(client.post(f"{base}/medications", json={"name": "Samplemed"}), 201),
        ]
        for step in steps if typed_first else reversed(steps):
            step()

    _start(a, add_both_ways)
    _exchange(a, b)
    _start(b, _delete_all_items)
    _exchange(a, b)
    # A device that joins only now gets the list and the deletes together.
    _start(late)
    _exchange(a, b, late)
    for settings in (a, b, late):
        _start(settings)
        assert _start(settings, _profile)["medications"] == []
    _exchange(a, b, late)
    assert _state(a) == _state(b) == _state(late)


def test_the_same_item_typed_on_two_devices_is_one_item(tmp_path: Path) -> None:
    a = _settings(tmp_path, "a", logos_mode=True)
    b = _settings(tmp_path, "b", logos_mode=True)
    _start(b)
    _start(a, lambda c: _ok(c.post("/api/members", json={"name": "Asha Sample"}), 201))
    _exchange(a, b)
    for settings in (a, b):
        _start(settings, lambda c: _ok(c.patch(_member_path(c), json=_LISTS)))
    _exchange(a, b)
    assert _start(a, _profile) == _start(b, _profile)
    assert all(len(rows) == 1 for rows in _start(a, _profile).values())
    assert _state(a) == _state(b)
