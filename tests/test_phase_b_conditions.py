"""Phase B gate: long-term / chronic conditions linking & the Condition Lens.

Covers the non-destructive ``init_db()`` migration of a pre-Phase-B vault, the
condition course / date-span / tracked-marker contract, condition <-> document
linking (attach, detach, idempotency, upload tagging), ``medications.condition_id``
and ``scenarios.condition_id`` with ``ON DELETE SET NULL``, the condition summary
(linked reports incl. child-episode reports + chronological pinned markers), and
the timeline Condition Lens with its always-populated ``ongoing_conditions`` strip.

100% synthetic & offline: clinical rows are written through the API, documents and
biomarkers straight into the throwaway test vault DB, and the ingestion worker
never drains its queue (``_drain_queue`` is a no-op), so no LLM is contacted.
Every ``/api/members/{member_id}/...`` route is exercised for strict member
scoping — a cross-member id must read as 404, never 403.
"""
from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from backend.db import get_connection, init_db
from backend.ingestion import IngestionWorker

NOW = "2026-06-05T09:00:00+00:00"

# A pre-Phase-B vault: no conditions.course / tracked_biomarkers_json, no
# medications.condition_id, no scenarios.condition_id, no condition_documents.
LEGACY_SCHEMA = """
CREATE TABLE members (
    id                TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    medications_json  TEXT NOT NULL DEFAULT '[]',
    allergies_json    TEXT NOT NULL DEFAULT '[]',
    conditions_json   TEXT NOT NULL DEFAULT '[]',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE documents (
    id           TEXT PRIMARY KEY,
    member_id    TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    title        TEXT,
    summary      TEXT,
    provider_org TEXT,
    status       TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE conditions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id    TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    document_id  TEXT REFERENCES documents(id) ON DELETE SET NULL,
    name         TEXT NOT NULL,
    icd10        TEXT,
    diagnosed_on TEXT,
    resolved_on  TEXT,
    status       TEXT NOT NULL DEFAULT 'active',
    notes        TEXT,
    verified     INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE medications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id   TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    document_id TEXT REFERENCES documents(id) ON DELETE SET NULL,
    name        TEXT NOT NULL,
    dose        TEXT,
    started_on  TEXT,
    notes       TEXT,
    active      INTEGER NOT NULL DEFAULT 1,
    verified    INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE scenarios (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id   TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    description TEXT,
    started_on  TEXT,
    ended_on    TEXT,
    status      TEXT NOT NULL DEFAULT 'active',
    color       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_background_ingestion(monkeypatch):
    """Keep jobs queued so uploads never contact an LLM."""

    async def _noop(self):
        return None

    monkeypatch.setattr(IngestionWorker, "_drain_queue", _noop)


@pytest.fixture
def conn(auth_client, settings):
    """Vault DB connection, opened only after the app lifespan created it."""
    connection = get_connection(settings.db_path)
    try:
        yield connection
    finally:
        connection.close()


def create_member(client: TestClient, name: str) -> str:
    resp = client.post("/api/members", json={"name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def create_condition(client: TestClient, member_id: str, **body) -> dict:
    resp = client.post(f"/api/members/{member_id}/conditions", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _insert(conn: sqlite3.Connection, table: str, payload: dict) -> int:
    """Insert one row; table/column names are literals from this module only."""
    columns = ", ".join(payload)
    marks = ", ".join("?" * len(payload))
    cur = conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(payload.values())
    )
    conn.commit()
    return cur.lastrowid


def add_document(conn: sqlite3.Connection, member_id: str, **fields) -> str:
    payload = {
        "id": str(uuid.uuid4()),
        "member_id": member_id,
        "status": "completed",
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    _insert(conn, "documents", payload)
    return payload["id"]


def add_biomarker(conn: sqlite3.Connection, member_id: str, **fields) -> int:
    payload = {
        "member_id": member_id,
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    return _insert(conn, "biomarkers", payload)


def synthetic_pdf(text_lines: list[str]) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in text_lines:
        page.insert_text((72, y), line)
        y += 18
    data = doc.tobytes()
    doc.close()
    return data


def document_ids(client: TestClient, member_id: str, query: str = "") -> list[str]:
    resp = client.get(f"/api/members/{member_id}/documents{query}")
    assert resp.status_code == 200, resp.text
    return [doc["id"] for doc in resp.json()]


# ---------------------------------------------------------------------------
# (1) Non-destructive migration of a pre-Phase-B vault
# ---------------------------------------------------------------------------


def test_pre_phase_b_vault_migrates_non_destructively(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO members (id, name, created_at, updated_at)"
            " VALUES ('m1', 'Synthetic Legacy', ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO conditions (member_id, name, icd10, status, created_at,"
            " updated_at) VALUES ('m1', 'Synthetic Legacy Condition', 'E11.9',"
            " 'active', ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO medications (member_id, name, created_at, updated_at)"
            " VALUES ('m1', 'Synthetic Legacy Med', ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO scenarios (member_id, title, created_at, updated_at)"
            " VALUES ('m1', 'Synthetic Legacy Episode', ?, ?)",
            (NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()

    init_db(db_path)
    # Re-running the migration must be a no-op, not a failure.
    init_db(db_path)

    conn = sqlite3.connect(db_path)
    try:
        assert {"course", "tracked_biomarkers_json"} <= {
            row[1] for row in conn.execute("PRAGMA table_info(conditions)")
        }
        assert "condition_id" in {
            row[1] for row in conn.execute("PRAGMA table_info(medications)")
        }
        assert "condition_id" in {
            row[1] for row in conn.execute("PRAGMA table_info(scenarios)")
        }
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "condition_documents" in tables
        indexes = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert {
            "idx_condition_documents_document_id",
            "idx_medications_condition_id",
            "idx_scenarios_condition_id",
        } <= indexes

        # Existing rows survive, widened in place with the new defaults.
        assert conn.execute(
            "SELECT name, course, tracked_biomarkers_json FROM conditions"
        ).fetchall() == [("Synthetic Legacy Condition", "chronic", "[]")]
        assert conn.execute(
            "SELECT name, condition_id FROM medications"
        ).fetchall() == [("Synthetic Legacy Med", None)]
        assert conn.execute(
            "SELECT title, condition_id FROM scenarios"
        ).fetchall() == [("Synthetic Legacy Episode", None)]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (2) Condition CRUD: course, date span, tracked markers
# ---------------------------------------------------------------------------


def test_condition_crud_course_dates_and_tracked_markers(auth_client):
    member_id = create_member(auth_client, "Synthetic Profile")
    base = f"/api/members/{member_id}/conditions"

    condition = create_condition(
        auth_client,
        member_id,
        name="Synthetic Type 2 Diabetes",
        icd10="E11.9",
        status="active",
        course="chronic",
        diagnosed_on="2019-05-15",
        tracked_biomarkers=[" hba1c ", "", "HBA1C", "egfr", "hba1c"],
        notes="synthetic note",
    )
    assert condition["course"] == "chronic"
    assert condition["diagnosed_on"] == "2019-05-15"
    assert condition["resolved_on"] is None
    # Trimmed, blanks dropped, case-insensitively de-duplicated, order kept.
    assert condition["tracked_biomarkers"] == ["hba1c", "egfr"]
    assert condition["document_count"] == 0
    assert condition["medication_count"] == 0
    assert condition["scenario_count"] == 0
    assert "tracked_biomarkers_json" not in condition

    default = create_condition(auth_client, member_id, name="Synthetic Flu")
    assert default["course"] == "chronic"
    assert default["tracked_biomarkers"] == []

    # Closed vocabulary + real ISO dates only.
    assert auth_client.post(
        base, json={"name": "Synthetic Bad Course", "course": "lifelong"}
    ).status_code == 400
    assert auth_client.post(
        base, json={"name": "Synthetic Bad Date", "diagnosed_on": "15/05/2019"}
    ).status_code == 400
    assert auth_client.post(
        base, json={"name": "Synthetic Impossible Date", "diagnosed_on": "2019-02-30"}
    ).status_code == 400
    assert auth_client.post(
        base,
        json={
            "name": "Synthetic Reversed Span",
            "diagnosed_on": "2024-01-10",
            "resolved_on": "2019-05-15",
        },
    ).status_code == 400

    capped = create_condition(
        auth_client,
        member_id,
        name="Synthetic Many Markers",
        tracked_biomarkers=[f"marker{index}" for index in range(20)],
    )
    assert capped["tracked_biomarkers"] == [f"marker{index}" for index in range(12)]

    # Patching ONE date still has to agree with the stored other date.
    url = f"{base}/{condition['id']}"
    assert auth_client.patch(url, json={"resolved_on": "2018-01-01"}).status_code == 400
    patched = auth_client.patch(
        url, json={"status": "resolved", "resolved_on": "2024-01-10", "course": "recurrent"}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["status"] == "resolved"
    assert patched.json()["course"] == "recurrent"
    assert auth_client.patch(url, json={"diagnosed_on": "2025-01-01"}).status_code == 400
    assert auth_client.patch(url, json={"course": "acute"}).json()["course"] == "acute"
    assert auth_client.patch(url, json={"course": "bogus"}).status_code == 400

    cleared = auth_client.patch(url, json={"tracked_biomarkers": [], "resolved_on": ""})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["tracked_biomarkers"] == []
    assert cleared.json()["resolved_on"] is None


# ---------------------------------------------------------------------------
# (3) Condition <-> document linking, payloads, filters, upload tagging
# ---------------------------------------------------------------------------


def test_condition_document_linking_payloads_and_filters(auth_client, conn):
    member_a = create_member(auth_client, "Synthetic A")
    member_b = create_member(auth_client, "Synthetic B")
    condition_a = create_condition(auth_client, member_a, name="Synthetic Diabetes")
    condition_b = create_condition(auth_client, member_b, name="Synthetic Asthma")

    doc_a1 = add_document(conn, member_a, title="Synthetic A1")
    doc_a2 = add_document(conn, member_a, title="Synthetic A2")
    doc_b1 = add_document(conn, member_b, title="Synthetic B1")

    attach_url = (
        f"/api/members/{member_a}/conditions/{condition_a['id']}/documents/{doc_a1}"
    )
    attached = auth_client.post(attach_url)
    assert attached.status_code == 200, attached.text
    assert attached.json() == {
        "attached": True,
        "condition_id": condition_a["id"],
        "document_id": doc_a1,
    }
    # Idempotent.
    assert auth_client.post(attach_url).status_code == 200

    docs = {doc["id"]: doc for doc in auth_client.get(f"/api/members/{member_a}/documents").json()}
    assert docs[doc_a1]["condition_ids"] == [condition_a["id"]]
    assert docs[doc_a2]["condition_ids"] == []
    assert docs[doc_a1]["scenario_ids"] == []

    detail = auth_client.get(f"/api/members/{member_a}/documents/{doc_a1}").json()
    assert detail["document"]["condition_ids"] == [condition_a["id"]]

    assert document_ids(auth_client, member_a, f"?condition_id={condition_a['id']}") == [doc_a1]
    assert (
        auth_client.get(
            f"/api/members/{member_a}/documents?condition_id={condition_b['id']}"
        ).status_code
        == 404
    )

    listed = auth_client.get(f"/api/members/{member_a}/conditions").json()
    assert listed[0]["document_count"] == 1

    # Cross-member condition OR document reads as absent.
    assert auth_client.post(
        f"/api/members/{member_a}/conditions/{condition_b['id']}/documents/{doc_a1}"
    ).status_code == 404
    assert auth_client.post(
        f"/api/members/{member_a}/conditions/{condition_a['id']}/documents/{doc_b1}"
    ).status_code == 404
    assert auth_client.delete(
        f"/api/members/{member_a}/conditions/{condition_b['id']}/documents/{doc_a1}"
    ).status_code == 404

    detached = auth_client.delete(attach_url)
    assert detached.status_code == 200, detached.text
    assert detached.json() == {
        "detached": True,
        "condition_id": condition_a["id"],
        "document_id": doc_a1,
    }
    # Idempotent detach; the document itself is untouched.
    assert auth_client.delete(attach_url).status_code == 200
    docs = {doc["id"]: doc for doc in auth_client.get(f"/api/members/{member_a}/documents").json()}
    assert docs[doc_a1]["condition_ids"] == []
    assert docs[doc_a1]["title"] == "Synthetic A1"
    assert auth_client.get(f"/api/members/{member_a}/conditions").json()[0][
        "document_count"
    ] == 0


def test_upload_tags_owned_conditions_and_rejects_foreign_ids(auth_client, settings):
    member_a = create_member(auth_client, "Synthetic A")
    member_b = create_member(auth_client, "Synthetic B")
    condition_a = create_condition(auth_client, member_a, name="Synthetic Diabetes")
    condition_b = create_condition(auth_client, member_b, name="Synthetic Asthma")

    before = document_ids(auth_client, member_a)
    refused = auth_client.post(
        f"/api/members/{member_a}/documents",
        files={"file": ("synthetic.pdf", synthetic_pdf(["Synthetic report"]))},
        data={"condition_ids": f"{condition_a['id']},{condition_b['id']}"},
    )
    assert refused.status_code == 404
    # Nothing was stored: the whole upload is refused before any byte lands.
    assert document_ids(auth_client, member_a) == before

    accepted = auth_client.post(
        f"/api/members/{member_a}/documents",
        files={"file": ("synthetic.pdf", synthetic_pdf(["Synthetic report"]))},
        data={"condition_ids": f"{condition_a['id']},junk,0"},
    )
    assert accepted.status_code == 201, accepted.text
    doc_id = accepted.json()["document"]["id"]
    assert document_ids(auth_client, member_a, f"?condition_id={condition_a['id']}") == [doc_id]


# ---------------------------------------------------------------------------
# (4) medications.condition_id / scenarios.condition_id + ON DELETE SET NULL
# ---------------------------------------------------------------------------


def test_medication_and_scenario_condition_links(auth_client):
    member_a = create_member(auth_client, "Synthetic A")
    member_b = create_member(auth_client, "Synthetic B")
    condition_a = create_condition(auth_client, member_a, name="Synthetic Diabetes")
    condition_b = create_condition(auth_client, member_b, name="Synthetic Asthma")

    med = auth_client.post(
        f"/api/members/{member_a}/medications",
        json={"name": "Synthetic Metformin", "condition_id": condition_a["id"]},
    )
    assert med.status_code == 201, med.text
    assert med.json()["condition_id"] == condition_a["id"]
    assert med.json()["condition_name"] == "Synthetic Diabetes"
    assert (
        auth_client.post(
            f"/api/members/{member_a}/medications",
            json={"name": "Synthetic Foreign", "condition_id": condition_b["id"]},
        ).status_code
        == 404
    )
    med_url = f"/api/members/{member_a}/medications/{med.json()['id']}"
    assert auth_client.patch(med_url, json={"condition_id": condition_b["id"]}).status_code == 404
    unlinked = auth_client.patch(med_url, json={"condition_id": None})
    assert unlinked.json()["condition_id"] is None
    assert unlinked.json()["condition_name"] is None
    relinked = auth_client.patch(med_url, json={"condition_id": condition_a["id"]})
    assert relinked.json()["condition_name"] == "Synthetic Diabetes"
    listed_meds = auth_client.get(f"/api/members/{member_a}/medications").json()
    assert listed_meds[0]["condition_name"] == "Synthetic Diabetes"

    scenario = auth_client.post(
        f"/api/members/{member_a}/scenarios",
        json={"title": "Synthetic Flare", "condition_id": condition_a["id"]},
    )
    assert scenario.status_code == 201, scenario.text
    assert scenario.json()["condition_id"] == condition_a["id"]
    assert scenario.json()["condition_name"] == "Synthetic Diabetes"
    assert (
        auth_client.post(
            f"/api/members/{member_a}/scenarios",
            json={"title": "Synthetic Foreign", "condition_id": condition_b["id"]},
        ).status_code
        == 404
    )
    scenario_url = f"/api/members/{member_a}/scenarios/{scenario.json()['id']}"
    assert (
        auth_client.patch(scenario_url, json={"condition_id": condition_b["id"]}).status_code
        == 404
    )
    # Every listed episode exposes the parent link, even when unlinked.
    unlinked_episode = auth_client.post(
        f"/api/members/{member_a}/scenarios", json={"title": "Synthetic Standalone"}
    ).json()
    for episode in auth_client.get(f"/api/members/{member_a}/scenarios").json():
        assert "condition_id" in episode
        assert "condition_name" in episode
    assert unlinked_episode["condition_id"] is None
    assert unlinked_episode["condition_name"] is None

    condition = auth_client.get(f"/api/members/{member_a}/conditions").json()[0]
    assert condition["medication_count"] == 1
    assert condition["scenario_count"] == 1

    # Deleting the condition must NOT delete the linked clinical rows.
    assert auth_client.delete(f"/api/members/{member_a}/conditions/{condition_a['id']}").status_code == 200
    surviving_med = auth_client.get(f"/api/members/{member_a}/medications").json()
    assert len(surviving_med) == 1
    assert surviving_med[0]["condition_id"] is None
    assert surviving_med[0]["condition_name"] is None
    surviving_scenario = next(
        episode
        for episode in auth_client.get(f"/api/members/{member_a}/scenarios").json()
        if episode["id"] == scenario.json()["id"]
    )
    assert surviving_scenario["condition_id"] is None
    assert surviving_scenario["condition_name"] is None


# ---------------------------------------------------------------------------
# (5) Condition summary
# ---------------------------------------------------------------------------


def test_condition_summary_links_documents_meds_episodes_and_markers(auth_client, conn):
    member_a = create_member(auth_client, "Synthetic A")
    member_b = create_member(auth_client, "Synthetic B")
    condition = create_condition(
        auth_client,
        member_a,
        name="Synthetic Diabetes",
        course="chronic",
        tracked_biomarkers=["hba1c", "eGFR", "unmeasured_marker"],
    )
    foreign_condition = create_condition(auth_client, member_b, name="Synthetic Asthma")

    doc_direct = add_document(conn, member_a, title="Synthetic Direct", report_date="2025-01-10")
    doc_episode = add_document(
        conn, member_a, title="Synthetic Episode Report", report_date="2025-06-01"
    )
    doc_other = add_document(conn, member_a, title="Synthetic Unrelated", report_date="2024-01-01")

    assert auth_client.post(
        f"/api/members/{member_a}/conditions/{condition['id']}/documents/{doc_direct}"
    ).status_code == 200
    episode = auth_client.post(
        f"/api/members/{member_a}/scenarios",
        json={"title": "Synthetic Episode", "condition_id": condition["id"]},
    ).json()
    assert auth_client.post(
        f"/api/members/{member_a}/scenarios/{episode['id']}/documents/{doc_episode}"
    ).status_code == 200
    med = auth_client.post(
        f"/api/members/{member_a}/medications",
        json={"name": "Synthetic Metformin", "condition_id": condition["id"]},
    )
    assert med.status_code == 201, med.text
    auth_client.post(
        f"/api/members/{member_a}/medications", json={"name": "Synthetic Unrelated Med"}
    )

    # Chronology is member-wide and follows observed_on (then created_at).
    add_biomarker(
        conn,
        member_a,
        document_id=doc_other,
        canonical_key="hba1c",
        display_name="HbA1c",
        value_num=5.9,
        unit="%",
        status="normal",
        observed_on="2024-01-01",
    )
    add_biomarker(
        conn,
        member_a,
        document_id=doc_direct,
        canonical_key="hba1c",
        display_name="HbA1c",
        value_num=7.4,
        unit="%",
        status="high",
        observed_on="2025-01-10",
    )
    add_biomarker(
        conn,
        member_a,
        document_id=doc_episode,
        canonical_key="hba1c",
        display_name="HbA1c",
        value_num=6.8,
        unit="%",
        status="high",
        observed_on="2025-06-01",
    )
    # Matched through display_name only (case-insensitively).
    add_biomarker(
        conn,
        member_a,
        document_id=doc_direct,
        canonical_key="egfr_ckd_epi",
        display_name="eGFR",
        value_num=71,
        unit="mL/min/1.73m2",
        status="low",
        observed_on="2025-01-10",
    )

    summary = auth_client.get(
        f"/api/members/{member_a}/conditions/{condition['id']}/summary"
    )
    assert summary.status_code == 200, summary.text
    payload = summary.json()

    assert payload["condition"]["id"] == condition["id"]
    assert payload["condition"]["document_count"] == 2
    assert payload["condition"]["tracked_biomarkers"] == [
        "hba1c",
        "eGFR",
        "unmeasured_marker",
    ]
    # Reports of child episodes count as linked; unrelated reports do not.
    assert {doc["id"] for doc in payload["documents"]} == {doc_direct, doc_episode}
    assert payload["documents"][0]["id"] == doc_episode  # newest report_date first
    assert set(payload["documents"][0]) == {
        "id",
        "title",
        "report_date",
        "kind",
        "modality",
        "provider_org",
        "status",
    }

    assert [row["name"] for row in payload["medications"]] == ["Synthetic Metformin"]
    assert payload["medications"][0]["condition_name"] == "Synthetic Diabetes"

    assert [row["id"] for row in payload["scenarios"]] == [episode["id"]]
    assert payload["scenarios"][0]["document_count"] == 1

    hba1c, egfr, unmeasured = payload["tracked_markers"]
    assert hba1c["key"] == "hba1c"
    assert hba1c["display_name"] == "HbA1c"
    assert hba1c["unit"] == "%"
    assert hba1c["point_count"] == 3
    assert hba1c["latest_value_num"] == 6.8
    assert hba1c["latest_value_text"] is None
    assert hba1c["latest_status"] == "high"
    assert hba1c["latest_observed_on"] == "2025-06-01"
    assert hba1c["points"] == [
        {"observed_on": "2024-01-01", "value_num": 5.9, "status": "normal"},
        {"observed_on": "2025-01-10", "value_num": 7.4, "status": "high"},
        {"observed_on": "2025-06-01", "value_num": 6.8, "status": "high"},
    ]
    assert egfr["key"] == "eGFR"
    assert egfr["point_count"] == 1
    assert egfr["latest_status"] == "low"
    # A pinned marker with no readings is still listed.
    assert unmeasured == {
        "key": "unmeasured_marker",
        "display_name": "unmeasured_marker",
        "unit": None,
        "latest_value_num": None,
        "latest_value_text": None,
        "latest_status": None,
        "latest_observed_on": None,
        "point_count": 0,
        "points": [],
    }

    assert (
        auth_client.get(
            f"/api/members/{member_a}/conditions/{foreign_condition['id']}/summary"
        ).status_code
        == 404
    )
    assert (
        auth_client.get(
            f"/api/members/{member_b}/conditions/{condition['id']}/summary"
        ).status_code
        == 404
    )


# ---------------------------------------------------------------------------
# (6) Timeline Condition Lens
# ---------------------------------------------------------------------------


def test_timeline_condition_lens_filters_and_ongoing_strip(auth_client, conn):
    member_a = create_member(auth_client, "Synthetic A")
    member_b = create_member(auth_client, "Synthetic B")
    condition = create_condition(
        auth_client,
        member_a,
        name="Synthetic Diabetes",
        course="chronic",
        diagnosed_on="2019-05-15",
        tracked_biomarkers=["hba1c"],
    )
    resolved_other = create_condition(
        auth_client,
        member_a,
        name="Synthetic Resolved Flu",
        course="acute",
        status="resolved",
        diagnosed_on="2021-01-01",
        resolved_on="2021-01-10",
    )
    foreign_condition = create_condition(auth_client, member_b, name="Synthetic Asthma")

    doc_linked = add_document(conn, member_a, title="Synthetic Linked", report_date="2025-03-10")
    doc_episode = add_document(
        conn, member_a, title="Synthetic Episode Report", report_date="2025-04-01"
    )
    doc_other = add_document(conn, member_a, title="Synthetic Unrelated", report_date="2025-05-01")
    assert auth_client.post(
        f"/api/members/{member_a}/conditions/{condition['id']}/documents/{doc_linked}"
    ).status_code == 200
    episode = auth_client.post(
        f"/api/members/{member_a}/scenarios",
        json={
            "title": "Synthetic Episode",
            "condition_id": condition["id"],
            "started_on": "2025-04-01",
        },
    ).json()
    assert auth_client.post(
        f"/api/members/{member_a}/scenarios/{episode['id']}/documents/{doc_episode}"
    ).status_code == 200
    standalone = auth_client.post(
        f"/api/members/{member_a}/scenarios",
        json={"title": "Synthetic Standalone Episode", "started_on": "2025-05-01"},
    ).json()

    med_linked = auth_client.post(
        f"/api/members/{member_a}/medications",
        json={
            "name": "Synthetic Metformin",
            "condition_id": condition["id"],
            "started_on": "2025-01-01",
        },
    ).json()
    med_from_doc = auth_client.post(
        f"/api/members/{member_a}/medications",
        json={
            "name": "Synthetic Statin",
            "document_id": doc_linked,
            "started_on": "2025-02-01",
        },
    ).json()
    med_other = auth_client.post(
        f"/api/members/{member_a}/medications",
        json={"name": "Synthetic Unrelated Med", "started_on": "2025-05-02"},
    ).json()

    base = f"/api/members/{member_a}/timeline"
    full = auth_client.get(base).json()

    strip = full["ongoing_conditions"]
    assert [row["id"] for row in strip] == [condition["id"], resolved_other["id"]]
    assert strip[0]["course"] == "chronic"
    assert strip[0]["tracked_biomarkers"] == ["hba1c"]
    assert strip[0]["document_count"] == 2
    assert strip[0]["medication_count"] == 1
    assert strip[0]["scenario_count"] == 1
    assert strip[1]["status"] == "resolved"

    events = {event["id"]: event for event in full["events"]}
    assert events[f"document:{doc_linked}"]["meta"]["condition_ids"] == [condition["id"]]
    assert events[f"document:{doc_other}"]["meta"]["condition_ids"] == []
    condition_meta = events[f"condition:{condition['id']}"]["meta"]
    assert condition_meta["course"] == "chronic"
    assert condition_meta["tracked_biomarkers"] == ["hba1c"]
    assert condition_meta["document_count"] == 2
    assert condition_meta["medication_count"] == 1
    assert condition_meta["scenario_count"] == 1
    assert events[f"medication:{med_linked['id']}"]["meta"]["condition_id"] == condition["id"]
    assert events[f"medication:{med_other['id']}"]["meta"]["condition_id"] is None
    episode_meta = events[f"scenario:{episode['id']}"]["meta"]
    assert episode_meta["condition_id"] == condition["id"]
    assert episode_meta["condition_name"] == "Synthetic Diabetes"
    assert events[f"scenario:{standalone['id']}"]["meta"]["condition_id"] is None

    lens = auth_client.get(f"{base}?condition_id={condition['id']}").json()
    assert {event["id"] for event in lens["events"]} == {
        f"condition:{condition['id']}",
        f"document:{doc_linked}",
        f"document:{doc_episode}",
        f"scenario:{episode['id']}",
        f"medication:{med_linked['id']}",
        f"medication:{med_from_doc['id']}",
    }
    # The strip stays complete and interactive while the lens is on.
    assert lens["ongoing_conditions"] == strip

    both = auth_client.get(
        f"{base}?condition_id={condition['id']}&scenario_id={episode['id']}"
    ).json()
    assert {event["id"] for event in both["events"] if event["event_type"] == "document"} == {
        f"document:{doc_episode}"
    }
    assert f"medication:{med_from_doc['id']}" not in {
        event["id"] for event in both["events"]
    }

    assert auth_client.get(f"{base}?condition_id={foreign_condition['id']}").status_code == 404
    assert (
        auth_client.get(
            f"/api/members/{member_b}/timeline?condition_id={condition['id']}"
        ).status_code
        == 404
    )
    assert auth_client.get(f"{base}?condition_id=999999").status_code == 404
