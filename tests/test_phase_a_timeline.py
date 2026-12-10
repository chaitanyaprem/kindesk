"""Phase A gate: unified patient history timeline.

Covers ``GET /api/members/{member_id}/timeline`` — auth, member existence,
strict cross-member isolation (404, never 403), the normalized event envelope
for every source (documents incl. DICOM study-date fallback and abnormal
biomarker previews, conditions, medications, allergies, episodes), the daily
vitals roll-up, every filter (``types`` / ``year`` / ``date_from`` /
``date_to`` / ``scenario_id``) with its 400 validation, scope-level aggregates
that survive a ``year`` filter, and the dated-descending ordering with undated
events last.

100% synthetic & offline: rows are inserted straight into the test vault DB and
no ingestion job is ever queued, so no LLM is contacted and no background write
can race the assertions.
"""
from __future__ import annotations

import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.db import get_connection

NOW = "2026-06-05T09:00:00+00:00"


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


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


def _insert(conn: sqlite3.Connection, table: str, payload: dict) -> int:
    """Insert one row; table/column names are literals from this module only."""
    columns = ", ".join(payload)
    marks = ", ".join("?" * len(payload))
    cur = conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(payload.values())
    )
    conn.commit()
    return cur.lastrowid


def add_document(
    conn: sqlite3.Connection,
    member_id: str,
    *,
    doc_id: str | None = None,
    created_at: str = NOW,
    **fields,
) -> str:
    payload = {
        "id": doc_id or str(uuid.uuid4()),
        "member_id": member_id,
        "status": "completed",
        "created_at": created_at,
        "updated_at": created_at,
        **fields,
    }
    _insert(conn, "documents", payload)
    return payload["id"]


def add_biomarker(conn: sqlite3.Connection, member_id: str, document_id: str, **fields) -> int:
    payload = {
        "member_id": member_id,
        "document_id": document_id,
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    return _insert(conn, "biomarkers", payload)


def add_dicom_study(
    conn: sqlite3.Connection,
    member_id: str,
    document_id: str,
    *,
    study_date: str,
    series_count: int = 0,
    instance_count: int = 0,
) -> None:
    _insert(
        conn,
        "dicom_studies",
        {
            "document_id": document_id,
            "member_id": member_id,
            "study_uid": f"1.2.840.{uuid.uuid4().int}",
            "study_date": study_date,
            "series_count": series_count,
            "instance_count": instance_count,
            "created_at": NOW,
            "updated_at": NOW,
        },
    )


def add_scenario(conn: sqlite3.Connection, member_id: str, **fields) -> int:
    payload = {
        "member_id": member_id,
        "status": "active",
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    return _insert(conn, "scenarios", payload)


def attach_doc(conn: sqlite3.Connection, scenario_id: int, document_id: str) -> None:
    conn.execute(
        "INSERT INTO scenario_documents (scenario_id, document_id) VALUES (?, ?)",
        (scenario_id, document_id),
    )
    conn.commit()


def add_condition(conn: sqlite3.Connection, member_id: str, **fields) -> int:
    payload = {
        "member_id": member_id,
        "status": "active",
        "verified": 1,
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    return _insert(conn, "conditions", payload)


def add_medication(conn: sqlite3.Connection, member_id: str, **fields) -> int:
    payload = {
        "member_id": member_id,
        "active": 1,
        "verified": 1,
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    return _insert(conn, "medications", payload)


def add_allergy(conn: sqlite3.Connection, member_id: str, **fields) -> int:
    payload = {
        "member_id": member_id,
        "severity": "unknown",
        "verified": 1,
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    return _insert(conn, "allergies", payload)


def add_vital(conn: sqlite3.Connection, member_id: str, **fields) -> int:
    payload = {
        "member_id": member_id,
        "verified": 1,
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    return _insert(conn, "vitals", payload)


def timeline(client: TestClient, member_id: str, **params):
    return client.get(f"/api/members/{member_id}/timeline", params=params)


def event_ids(payload: dict) -> list[str]:
    return [event["id"] for event in payload["events"]]


@pytest.fixture
def seeded(auth_client, conn):
    """One member with every timeline source populated; ids keyed by role."""
    member_id = create_member(auth_client, "Synthetic Timeline")

    lab = add_document(
        conn,
        member_id,
        title="Synthetic metabolic panel",
        report_date="2026-04-03",
        kind="lab_pdf",
        modality="pdf",
        mime_type="application/pdf",
        page_count=2,
        provider_org="Synthetic Clinic",
        summary="Synthetic summary",
        notes="Synthetic note",
        created_at="2026-04-04T10:00:00+00:00",
    )
    add_biomarker(
        conn,
        member_id,
        lab,
        canonical_key="hba1c",
        display_name="HbA1c",
        raw_name="Hemoglobin A1c",
        value_num=7.4,
        unit="%",
        status="high",
    )
    add_biomarker(
        conn,
        member_id,
        lab,
        canonical_key="ldl",
        display_name="LDL",
        raw_name="LDL cholesterol",
        value_num=3.1,
        unit="mmol/L",
        status="normal",
    )
    add_biomarker(
        conn,
        member_id,
        lab,
        canonical_key="ferritin",
        display_name="Ferritin",
        raw_name="Ferritin",
        value_num=12.0,
        unit="ng/mL",
        status="low",
    )

    dicom = add_document(
        conn,
        member_id,
        title="Synthetic CT chest",
        kind="scan",
        created_at="2025-11-10T08:00:00+00:00",
    )
    add_dicom_study(
        conn, member_id, dicom, study_date="2025-11-02", series_count=2, instance_count=64
    )

    undated = add_document(
        conn,
        member_id,
        title="Synthetic undated note",
        notes="Synthetic undated note",
        created_at="2026-01-15T12:00:00+00:00",
    )

    episode = add_scenario(
        conn,
        member_id,
        title="Synthetic episode",
        description="Synthetic episode description",
        started_on="2026-04-01",
        color="#abcabc",
    )
    attach_doc(conn, episode, lab)
    other_episode = add_scenario(
        conn, member_id, title="Synthetic older episode", started_on="2025-01-01"
    )

    linked_condition = add_condition(
        conn,
        member_id,
        name="Synthetic hypothyroidism",
        icd10="E03.9",
        diagnosed_on="2025-03-10",
        document_id=lab,
        notes="Synthetic condition note",
    )
    loose_condition = add_condition(
        conn,
        member_id,
        name="Synthetic resolved condition",
        diagnosed_on="2026-04-02",
        resolved_on="2026-04-20",
        status="resolved",
    )

    linked_medication = add_medication(
        conn,
        member_id,
        name="Synthetic levothyroxine",
        dose="50 mcg",
        frequency="once daily",
        route="oral",
        started_on="2025-03-11",
        indication="Synthetic hypothyroidism",
        prescriber="Dr. Placebo",
        notes="Synthetic medication note",
        document_id=lab,
    )
    stopped_medication = add_medication(
        conn,
        member_id,
        name="Synthetic stopped course",
        started_on="2026-04-01",
        ended_on="2026-04-20",
        active=0,
        verified=0,
    )

    allergy = add_allergy(
        conn,
        member_id,
        substance="Synthetic penicillin",
        reaction="rash",
        severity="moderate",
        noted_on="2026-02-01",
        notes="Synthetic allergy note",
    )

    add_vital(
        conn,
        member_id,
        kind="bp_systolic",
        value_num=120,
        unit="mmHg",
        observed_at="2026-04-03T08:00:00+00:00",
    )
    add_vital(
        conn,
        member_id,
        kind="bp_diastolic",
        value_num=80,
        unit="mmHg",
        observed_at="2026-04-03T08:05:00+00:00",
    )
    add_vital(
        conn,
        member_id,
        kind="pulse",
        value_num=72,
        unit="bpm",
        observed_at="2026-04-03T08:06:00+00:00",
    )
    add_vital(
        conn,
        member_id,
        kind="weight_kg",
        value_num=70,
        unit="kg",
        observed_at="2025-05-01T07:30:00+00:00",
        verified=0,
    )

    return {
        "member_id": member_id,
        "lab": lab,
        "dicom": dicom,
        "undated": undated,
        "episode": episode,
        "other_episode": other_episode,
        "linked_condition": linked_condition,
        "loose_condition": loose_condition,
        "linked_medication": linked_medication,
        "stopped_medication": stopped_medication,
        "allergy": allergy,
    }


# ---------------------------------------------------------------------------
# (1) Auth + existence
# ---------------------------------------------------------------------------


def test_timeline_requires_auth(client):
    resp = timeline(client, "any-member")
    assert resp.status_code == 401, resp.text


def test_timeline_unknown_member_404(auth_client):
    resp = timeline(auth_client, "no-such-member")
    assert resp.status_code == 404, resp.text


def test_timeline_unknown_scenario_404(auth_client, seeded):
    resp = timeline(auth_client, seeded["member_id"], scenario_id=987654)
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# (2) Strict member isolation
# ---------------------------------------------------------------------------


def test_timeline_is_member_scoped(auth_client, conn):
    alpha = create_member(auth_client, "Synthetic Alpha")
    beta = create_member(auth_client, "Synthetic Beta")

    beta_doc = add_document(
        conn, beta, title="Beta report", report_date="2026-01-05", kind="lab_pdf"
    )
    add_biomarker(
        conn,
        beta,
        beta_doc,
        canonical_key="hba1c",
        display_name="HbA1c",
        value_num=9.9,
        unit="%",
        status="high",
    )
    beta_episode = add_scenario(conn, beta, title="Beta episode", started_on="2026-01-01")
    attach_doc(conn, beta_episode, beta_doc)
    add_condition(conn, beta, name="Beta condition", diagnosed_on="2026-01-02")
    add_medication(conn, beta, name="Beta medication", started_on="2026-01-03")
    add_allergy(conn, beta, substance="Beta allergen", noted_on="2026-01-04")
    add_vital(
        conn, beta, kind="pulse", value_num=61, unit="bpm", observed_at="2026-01-05T09:00:00+00:00"
    )

    alpha_doc = add_document(
        conn, alpha, title="Alpha report", report_date="2026-02-05", kind="lab_pdf"
    )
    alpha_episode = add_scenario(conn, alpha, title="Alpha episode", started_on="2026-02-01")
    attach_doc(conn, alpha_episode, alpha_doc)
    alpha_condition = add_condition(
        conn, alpha, name="Alpha condition", diagnosed_on="2026-02-02"
    )
    alpha_medication = add_medication(
        conn, alpha, name="Alpha medication", started_on="2026-02-03"
    )
    alpha_allergy = add_allergy(conn, alpha, substance="Alpha allergen", noted_on="2026-02-04")

    resp = timeline(auth_client, alpha, include_vitals=True)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["member_id"] == alpha
    assert set(event_ids(body)) == {
        f"document:{alpha_doc}",
        f"scenario:{alpha_episode}",
        f"condition:{alpha_condition}",
        f"medication:{alpha_medication}",
        f"allergy:{alpha_allergy}",
    }
    # No Beta payload of any shape may leak — not ids, not biomarker previews.
    assert "Beta" not in resp.text
    assert "9.9" not in resp.text
    for event in body["events"]:
        assert event["meta"].get("abnormal_markers", []) == []

    # Beta's episode id must read as absent on Alpha's timeline (404, not 403).
    cross = timeline(auth_client, alpha, scenario_id=beta_episode)
    assert cross.status_code == 404, cross.text

    beta_body = timeline(auth_client, beta).json()
    assert f"document:{alpha_doc}" not in event_ids(beta_body)
    assert f"scenario:{alpha_episode}" not in event_ids(beta_body)


# ---------------------------------------------------------------------------
# (3) Full aggregation + envelope
# ---------------------------------------------------------------------------


def test_timeline_aggregates_every_source(auth_client, seeded):
    member_id = seeded["member_id"]
    resp = timeline(auth_client, member_id)
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["member_id"] == member_id
    assert body["total"] == len(body["events"]) == 10
    assert body["available_years"] == [2026, 2025]
    assert body["undated_count"] == 1
    assert body["counts_by_type"] == {
        "document": 3,
        "scenario": 2,
        "condition": 2,
        "medication": 2,
        "allergy": 1,
        "vital": 0,
        "immunization": 0,
    }

    by_id = {event["id"]: event for event in body["events"]}

    # --- document with abnormal biomarker previews + episode membership ------
    lab = by_id[f"document:{seeded['lab']}"]
    assert lab["event_type"] == "document"
    assert lab["event_date"] == "2026-04-03"
    assert lab["end_date"] is None
    assert lab["undated"] is False
    assert lab["fallback_date"] == "2026-04-04"
    assert lab["title"] == "Synthetic metabolic panel"
    assert lab["subtitle"] == "Synthetic Clinic · pdf"
    assert lab["summary"] == "Synthetic summary"
    assert lab["status"] == "completed"
    assert lab["verified"] is True
    assert lab["source_doc_id"] is None
    assert lab["link"] == {
        "route": "reports",
        "doc_id": seeded["lab"],
        "scenario_id": None,
        "tab": None,
        "item_id": None,
    }
    assert lab["meta"] == {
        "doc_id": seeded["lab"],
        "kind": "lab_pdf",
        "modality": "pdf",
        "mime_type": "application/pdf",
        "provider_org": "Synthetic Clinic",
        "page_count": 2,
        "patient_mismatch": False,
        "scenario_ids": [seeded["episode"]],
        "condition_ids": [seeded["linked_condition"]],
        "is_dicom": False,
        "dicom_series_count": 0,
        "dicom_instance_count": 0,
        "biomarker_count": 3,
        "abnormal_count": 2,
        "abnormal_markers": [
            {
                "key": "ferritin",
                "display_name": "Ferritin",
                "value_num": 12.0,
                "value_text": None,
                "unit": "ng/mL",
                "status": "low",
            },
            {
                "key": "hba1c",
                "display_name": "HbA1c",
                "value_num": 7.4,
                "value_text": None,
                "unit": "%",
                "status": "high",
            },
        ],
    }

    # --- DICOM study date fills in for a missing report_date ----------------
    dicom = by_id[f"document:{seeded['dicom']}"]
    assert dicom["event_date"] == "2025-11-02"
    assert dicom["undated"] is False
    assert dicom["fallback_date"] == "2025-11-10"
    assert dicom["subtitle"] == "scan"
    assert dicom["meta"]["is_dicom"] is True
    assert dicom["meta"]["dicom_series_count"] == 2
    assert dicom["meta"]["dicom_instance_count"] == 64
    assert dicom["meta"]["scenario_ids"] == []
    assert dicom["meta"]["condition_ids"] == []
    assert dicom["meta"]["abnormal_markers"] == []

    # --- undated document ----------------------------------------------------
    undated = by_id[f"document:{seeded['undated']}"]
    assert undated["event_date"] is None
    assert undated["undated"] is True
    assert undated["fallback_date"] == "2026-01-15"
    assert undated["subtitle"] is None
    assert undated["summary"] == "Synthetic undated note"
    assert undated["meta"]["biomarker_count"] == 0

    # --- conditions ----------------------------------------------------------
    linked_condition = by_id[f"condition:{seeded['linked_condition']}"]
    assert linked_condition["event_date"] == "2025-03-10"
    assert linked_condition["end_date"] is None
    assert linked_condition["title"] == "Synthetic hypothyroidism"
    assert linked_condition["subtitle"] == "ICD-10 E03.9"
    assert linked_condition["summary"] == "Synthetic condition note"
    assert linked_condition["status"] == "active"
    assert linked_condition["verified"] is True
    assert linked_condition["source_doc_id"] == seeded["lab"]
    assert linked_condition["link"] == {
        "route": "profile",
        "doc_id": None,
        "scenario_id": None,
        "tab": "conditions",
        "item_id": seeded["linked_condition"],
    }
    assert linked_condition["meta"] == {
        "condition_id": seeded["linked_condition"],
        "icd10": "E03.9",
        "course": "chronic",
        "tracked_biomarkers": [],
        "document_count": 1,
        "medication_count": 0,
        "scenario_count": 0,
    }

    loose_condition = by_id[f"condition:{seeded['loose_condition']}"]
    assert loose_condition["subtitle"] is None
    assert loose_condition["end_date"] == "2026-04-20"
    assert loose_condition["status"] == "resolved"
    assert loose_condition["source_doc_id"] is None

    # --- medications ---------------------------------------------------------
    linked_medication = by_id[f"medication:{seeded['linked_medication']}"]
    assert linked_medication["event_date"] == "2025-03-11"
    assert linked_medication["title"] == "Synthetic levothyroxine"
    assert linked_medication["subtitle"] == "50 mcg · once daily · oral"
    assert (
        linked_medication["summary"]
        == "Synthetic hypothyroidism · Synthetic medication note"
    )
    assert linked_medication["status"] == "active"
    assert linked_medication["verified"] is True
    assert linked_medication["link"]["tab"] == "medications"
    assert linked_medication["link"]["item_id"] == seeded["linked_medication"]
    assert linked_medication["meta"] == {
        "medication_id": seeded["linked_medication"],
        "dose": "50 mcg",
        "frequency": "once daily",
        "indication": "Synthetic hypothyroidism",
        "prescriber": "Dr. Placebo",
        "active": True,
        "condition_id": None,
    }

    stopped = by_id[f"medication:{seeded['stopped_medication']}"]
    assert stopped["status"] == "stopped"
    assert stopped["verified"] is False
    assert stopped["subtitle"] is None
    assert stopped["summary"] is None
    assert stopped["end_date"] == "2026-04-20"
    assert stopped["meta"]["active"] is False

    # --- allergy -------------------------------------------------------------
    allergy = by_id[f"allergy:{seeded['allergy']}"]
    assert allergy["event_date"] == "2026-02-01"
    assert allergy["end_date"] is None
    assert allergy["title"] == "Synthetic penicillin"
    assert allergy["subtitle"] == "rash"
    assert allergy["summary"] == "Synthetic allergy note"
    assert allergy["status"] == "moderate"
    assert allergy["link"] == {
        "route": "profile",
        "doc_id": None,
        "scenario_id": None,
        "tab": "allergies",
        "item_id": seeded["allergy"],
    }
    assert allergy["meta"] == {
        "allergy_id": seeded["allergy"],
        "severity": "moderate",
        "reaction": "rash",
    }

    # --- episodes ------------------------------------------------------------
    episode = by_id[f"scenario:{seeded['episode']}"]
    assert episode["event_date"] == "2026-04-01"
    assert episode["title"] == "Synthetic episode"
    assert episode["subtitle"] == "1 linked report"
    assert episode["summary"] == "Synthetic episode description"
    assert episode["status"] == "active"
    assert episode["verified"] is True
    assert episode["link"] == {
        "route": "reports",
        "doc_id": None,
        "scenario_id": seeded["episode"],
        "tab": None,
        "item_id": None,
    }
    assert episode["meta"] == {
        "scenario_id": seeded["episode"],
        "color": "#abcabc",
        "document_count": 1,
        "condition_id": None,
        "condition_name": None,
    }
    assert (
        by_id[f"scenario:{seeded['other_episode']}"]["subtitle"] == "0 linked reports"
    )


def test_abnormal_marker_preview_is_capped_at_six(auth_client, conn):
    member_id = create_member(auth_client, "Synthetic Cap")
    doc_id = add_document(
        conn, member_id, title="Synthetic wide panel", report_date="2026-04-03"
    )
    for index in range(7):
        add_biomarker(
            conn,
            member_id,
            doc_id,
            canonical_key=f"marker_{index}",
            display_name=f"Marker {index}",
            value_num=float(index),
            unit="u/L",
            status="high",
        )

    body = timeline(auth_client, member_id).json()
    meta = body["events"][0]["meta"]
    assert meta["biomarker_count"] == 7
    assert meta["abnormal_count"] == 7
    assert len(meta["abnormal_markers"]) == 6


# ---------------------------------------------------------------------------
# (4) Vitals roll-up
# ---------------------------------------------------------------------------


def test_vitals_excluded_by_default(auth_client, seeded):
    body = timeline(auth_client, seeded["member_id"]).json()
    assert body["counts_by_type"]["vital"] == 0
    assert all(event["event_type"] != "vital" for event in body["events"])


def test_vitals_roll_up_per_calendar_day(auth_client, seeded):
    body = timeline(auth_client, seeded["member_id"], include_vitals=True).json()
    assert body["counts_by_type"]["vital"] == 2

    by_id = {event["id"]: event for event in body["events"]}
    day = by_id["vital:2026-04-03"]
    assert day["event_type"] == "vital"
    assert day["event_date"] == "2026-04-03"
    assert day["end_date"] is None
    assert day["undated"] is False
    assert day["fallback_date"] is None
    assert day["title"] == "Vitals recorded"
    assert day["subtitle"] == "BP 120/80 mmHg · Pulse 72 bpm"
    assert day["summary"] is None
    assert day["status"] is None
    assert day["verified"] is True
    assert day["source_doc_id"] is None
    assert day["link"] == {
        "route": "profile",
        "doc_id": None,
        "scenario_id": None,
        "tab": "vitals",
        "item_id": None,
    }
    assert day["meta"]["count"] == 3
    assert [entry["kind"] for entry in day["meta"]["entries"]] == [
        "bp_systolic",
        "bp_diastolic",
        "pulse",
    ]
    for entry in day["meta"]["entries"]:
        assert set(entry) == {
            "id",
            "kind",
            "value_num",
            "unit",
            "observed_at",
            "verified",
        }
        assert entry["verified"] is True

    # One unverified reading makes the whole day's roll-up unverified.
    older = by_id["vital:2025-05-01"]
    assert older["subtitle"] == "Weight 70 kg"
    assert older["verified"] is False
    assert older["meta"]["count"] == 1


def test_types_vital_requests_only_vitals(auth_client, seeded):
    body = timeline(auth_client, seeded["member_id"], types="vital").json()
    assert event_ids(body) == ["vital:2026-04-03", "vital:2025-05-01"]
    assert body["counts_by_type"] == {
        "document": 0,
        "scenario": 0,
        "condition": 0,
        "medication": 0,
        "allergy": 0,
        "vital": 2,
        "immunization": 0,
    }


# ---------------------------------------------------------------------------
# (5) Filters + validation
# ---------------------------------------------------------------------------


def test_types_filter(auth_client, seeded):
    member_id = seeded["member_id"]

    conditions = timeline(auth_client, member_id, types="condition").json()
    assert event_ids(conditions) == [
        f"condition:{seeded['loose_condition']}",
        f"condition:{seeded['linked_condition']}",
    ]
    assert conditions["counts_by_type"]["document"] == 0
    assert conditions["counts_by_type"]["condition"] == 2

    docs_and_episodes = timeline(auth_client, member_id, types="document,scenario").json()
    assert docs_and_episodes["total"] == 5
    assert docs_and_episodes["counts_by_type"]["document"] == 3
    assert docs_and_episodes["counts_by_type"]["scenario"] == 2

    # Blank / omitted falls back to the default scope (no vitals).
    blank = timeline(auth_client, member_id, types="  ").json()
    assert blank["counts_by_type"]["vital"] == 0
    assert blank["total"] == 10


def test_year_filter_keeps_scope_aggregates(auth_client, seeded):
    member_id = seeded["member_id"]

    only_2025 = timeline(auth_client, member_id, year="2025").json()
    assert event_ids(only_2025) == [
        f"document:{seeded['dicom']}",
        f"medication:{seeded['linked_medication']}",
        f"condition:{seeded['linked_condition']}",
        f"scenario:{seeded['other_episode']}",
    ]
    # The year jump bar must stay populated while one year is selected.
    assert only_2025["available_years"] == [2026, 2025]
    assert only_2025["undated_count"] == 1
    assert only_2025["counts_by_type"]["document"] == 3

    only_2026 = timeline(auth_client, member_id, year="2026").json()
    assert all(event["event_date"][:4] == "2026" for event in only_2026["events"])
    assert only_2026["available_years"] == [2026, 2025]

    undated = timeline(auth_client, member_id, year="undated").json()
    assert event_ids(undated) == [f"document:{seeded['undated']}"]
    assert undated["events"][0]["undated"] is True
    assert undated["available_years"] == [2026, 2025]
    assert undated["undated_count"] == 1


def test_date_range_filter(auth_client, seeded):
    member_id = seeded["member_id"]

    bounded = timeline(
        auth_client, member_id, date_from="2026-01-01", date_to="2026-04-02"
    ).json()
    assert event_ids(bounded) == [
        f"condition:{seeded['loose_condition']}",
        f"scenario:{seeded['episode']}",
        f"medication:{seeded['stopped_medication']}",
        f"allergy:{seeded['allergy']}",
    ]
    assert all(not event["undated"] for event in bounded["events"])

    lower_only = timeline(auth_client, member_id, date_from="2026-04-03").json()
    assert event_ids(lower_only) == [f"document:{seeded['lab']}"]

    upper_only = timeline(auth_client, member_id, date_to="2025-03-10").json()
    assert event_ids(upper_only) == [
        f"condition:{seeded['linked_condition']}",
        f"scenario:{seeded['other_episode']}",
    ]


def test_scenario_filter_scopes_to_attached_documents(auth_client, seeded):
    member_id = seeded["member_id"]
    body = timeline(auth_client, member_id, scenario_id=seeded["episode"]).json()

    assert event_ids(body) == [
        f"document:{seeded['lab']}",
        f"scenario:{seeded['episode']}",
        f"medication:{seeded['linked_medication']}",
        f"condition:{seeded['linked_condition']}",
    ]
    assert body["counts_by_type"] == {
        "document": 1,
        "scenario": 1,
        "condition": 1,
        "medication": 1,
        "allergy": 0,
        "vital": 0,
        "immunization": 0,
    }
    assert body["available_years"] == [2026, 2025]
    assert body["undated_count"] == 0


@pytest.mark.parametrize(
    "params",
    [
        {"types": "bogus"},
        {"types": "document,bogus"},
        {"types": "Vitals"},
        {"year": "20x5"},
        {"year": "20255"},
        {"year": "2025-01"},
        {"date_from": "not-a-date"},
        {"date_from": "2026-13-01"},
        {"date_from": "2026/01/01"},
        {"date_to": "2026-02-30"},
    ],
)
def test_invalid_filters_return_400(auth_client, seeded, params):
    resp = timeline(auth_client, seeded["member_id"], **params)
    assert resp.status_code == 400, resp.text


# ---------------------------------------------------------------------------
# (6) Ordering
# ---------------------------------------------------------------------------


def test_events_are_dated_descending_with_undated_last(auth_client, seeded):
    body = timeline(auth_client, seeded["member_id"]).json()
    assert event_ids(body) == [
        f"document:{seeded['lab']}",  # 2026-04-03
        f"condition:{seeded['loose_condition']}",  # 2026-04-02
        f"scenario:{seeded['episode']}",  # 2026-04-01 (scenario outranks medication)
        f"medication:{seeded['stopped_medication']}",  # 2026-04-01
        f"allergy:{seeded['allergy']}",  # 2026-02-01
        f"document:{seeded['dicom']}",  # 2025-11-02
        f"medication:{seeded['linked_medication']}",  # 2025-03-11
        f"condition:{seeded['linked_condition']}",  # 2025-03-10
        f"scenario:{seeded['other_episode']}",  # 2025-01-01
        f"document:{seeded['undated']}",  # undated, last
    ]

    dates = [event["event_date"] for event in body["events"] if not event["undated"]]
    assert dates == sorted(dates, reverse=True)
    assert body["events"][-1]["undated"] is True
    assert all(not event["undated"] for event in body["events"][:-1])


def test_undated_events_sort_by_fallback_date(auth_client, conn):
    member_id = create_member(auth_client, "Synthetic Undated")
    older = add_document(
        conn, member_id, title="Older undated", created_at="2025-02-02T00:00:00+00:00"
    )
    newer = add_document(
        conn, member_id, title="Newer undated", created_at="2026-03-03T00:00:00+00:00"
    )
    dated = add_document(conn, member_id, title="Dated", report_date="2024-01-01")

    body = timeline(auth_client, member_id).json()
    assert event_ids(body) == [
        f"document:{dated}",
        f"document:{newer}",
        f"document:{older}",
    ]
    assert body["undated_count"] == 2
    assert body["available_years"] == [2024]
