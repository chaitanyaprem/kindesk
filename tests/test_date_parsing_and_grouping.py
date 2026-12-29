"""Part 1 gate: date parsing, backfill, and date-entry fixes.

Covers ``parse_indian_date`` extensions (label prefixes, separatorless 8-digit
dates, month-precision partials), ``format_dicom_date`` month precision, the
upload/patch/DICOM ``report_date`` entry points, ingestion ``_finalize``
biomarker-date promotion with re-extract preservation, the idempotent
``init_db()`` startup backfill, and the timeline biomarker-observed fallback.

100% synthetic & offline: no LLM is contacted (``_drain_queue`` is a no-op for
upload tests; ``_finalize`` is driven directly with scripted extractions).
"""
from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from backend.dicom import format_dicom_date
from backend.db import get_connection, init_db
from backend.ingestion import IngestionWorker
from backend.normalizer import parse_indian_date

NOW = "2026-06-05T09:00:00+00:00"


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_background_ingestion(monkeypatch):
    """Keep uploads queued: this module asserts on the row state only."""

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
    resp = client.post("/api/members", json={"name": name, "sex_at_birth": "female"})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def add_document(conn: sqlite3.Connection, member_id: str, **fields) -> str:
    doc_id = str(uuid.uuid4())
    payload = {
        "id": doc_id,
        "member_id": member_id,
        "status": "completed",
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    columns = ", ".join(payload)
    conn.execute(
        f"INSERT INTO documents ({columns}) VALUES ({', '.join('?' * len(payload))})",
        tuple(payload.values()),
    )
    conn.commit()
    return doc_id


def add_biomarker(
    conn: sqlite3.Connection, member_id: str, document_id: str, *, observed_on: str
) -> None:
    conn.execute(
        "INSERT INTO biomarkers (document_id, member_id, canonical_key, display_name,"
        " raw_name, status, observed_on, created_at, updated_at)"
        " VALUES (?, ?, 'hemoglobin', 'Hemoglobin', 'Hb', 'normal', ?, ?, ?)",
        (document_id, member_id, observed_on, NOW, NOW),
    )
    conn.commit()


def add_dicom_study(conn: sqlite3.Connection, member_id: str, document_id: str, *, study_date: str) -> None:
    conn.execute(
        "INSERT INTO dicom_studies (document_id, member_id, study_uid, study_date,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (document_id, member_id, f"1.2.840.{uuid.uuid4().int}", study_date, NOW, NOW),
    )
    conn.commit()


def synthetic_pdf(text: str = "Hemoglobin 13.5 g/dL") -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def fetch_document(db_path: Path, doc_id: str) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def drive_finalize(settings, doc_id: str, member_id: str, extraction: dict) -> None:
    """Run one ingestion finalize pass with a scripted extraction (no LLM)."""
    worker = IngestionWorker(settings, llm_router=None)
    doc_conn = sqlite3.connect(settings.db_path)
    doc_conn.row_factory = sqlite3.Row
    try:
        doc = doc_conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        member = doc_conn.execute(
            "SELECT * FROM members WHERE id = ?", (member_id,)
        ).fetchone()
    finally:
        doc_conn.close()
    worker._finalize(doc, member, extraction, "primary", None)


# ---------------------------------------------------------------------------
# (1) parse_indian_date extensions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        # Existing behavior stays intact.
        ("2026-04-03", "2026-04-03"),
        ("03/04/2026", "2026-04-03"),
        ("03 Apr 2026", "2026-04-03"),
        ("Apr 03, 2026", "2026-04-03"),
        ("15May2026", "2026-05-15"),
        # Harmless label prefixes are stripped.
        ("Date: 03/04/2026", "2026-04-03"),
        ("dated 03/04/2026", "2026-04-03"),
        ("Collected on: 03/04/2026", "2026-04-03"),
        ("Reported: 2026-04-03", "2026-04-03"),
        ("report date: 03/04/2026", "2026-04-03"),
        ("sample date: 03/04/2026", "2026-04-03"),
        # Separatorless 8-digit dates.
        ("20260403", "2026-04-03"),  # YYYYMMDD
        ("03042026", "2026-04-03"),  # DDMMYYYY
        ("20260403T083000", "2026-04-03"),  # trailing time
        # Month-precision partials normalize to day 01.
        ("2024-03", "2024-03-01"),
        ("2024/03", "2024-03-01"),
        ("March 2024", "2024-03-01"),
        ("Mar 2024", "2024-03-01"),
        ("Mar-2024", "2024-03-01"),
        # Garbage still returns None.
        ("not-a-date", None),
        ("", None),
        (None, None),
        ("2026-13-45", None),
        ("99/99/9999", None),
    ],
)
def test_parse_indian_date(raw, expected):
    assert parse_indian_date(raw) == expected

# ---------------------------------------------------------------------------
# (2) format_dicom_date month precision
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("20250315", "2025-03-15"),
        ("20240300", "2024-03-01"),  # DA month precision, zero day
        ("202403", "2024-03-01"),  # 6-digit YYYYMM
        ("202413", None),
        ("not-a-date", None),
        (None, None),
    ],
)
def test_format_dicom_date(raw, expected):
    assert format_dicom_date(raw) == expected


# ---------------------------------------------------------------------------
# (3) patch_document normalizes / clears / rejects
# ---------------------------------------------------------------------------


def test_patch_document_normalizes_indian_date(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Patcher")
    doc_id = add_document(conn, member_id, report_date=None)
    resp = auth_client.patch(
        f"/api/members/{member_id}/documents/{doc_id}",
        json={"report_date": "03/04/2026"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["report_date"] == "2026-04-03"
    assert fetch_document(settings.db_path, doc_id)["report_date"] == "2026-04-03"


def test_patch_document_clears_with_null_and_blank(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Clearer")
    doc_id = add_document(conn, member_id, report_date="2026-04-03")
    for cleared in (None, ""):
        resp = auth_client.patch(
            f"/api/members/{member_id}/documents/{doc_id}",
            json={"report_date": cleared},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["report_date"] is None
        assert fetch_document(settings.db_path, doc_id)["report_date"] is None


def test_patch_document_rejects_garbage_date(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Rejector")
    doc_id = add_document(conn, member_id, report_date="2026-04-03")
    resp = auth_client.patch(
        f"/api/members/{member_id}/documents/{doc_id}",
        json={"report_date": "not-a-date"},
    )
    assert resp.status_code == 400
    assert fetch_document(settings.db_path, doc_id)["report_date"] == "2026-04-03"


# ---------------------------------------------------------------------------
# (4) upload_document report_date + study_date in list responses
# ---------------------------------------------------------------------------


def test_upload_document_accepts_and_normalizes_report_date(auth_client, conn):
    member_id = create_member(auth_client, "Synthetic Uploader")
    for raw, expected in (("2026-04-03", "2026-04-03"), ("03/04/2026", "2026-04-03")):
        resp = auth_client.post(
            f"/api/members/{member_id}/documents",
            files={"file": (f"lab-{raw}.pdf", synthetic_pdf(f"panel {raw}"), "application/pdf")},
            data={"report_date": raw},
        )
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        stored = fetch_document(auth_client.app.state.settings.db_path, doc_id)
        assert stored["report_date"] == expected


def test_upload_document_rejects_invalid_report_date(auth_client):
    member_id = create_member(auth_client, "Synthetic Reject")
    resp = auth_client.post(
        f"/api/members/{member_id}/documents",
        files={"file": ("lab.pdf", synthetic_pdf(), "application/pdf")},
        data={"report_date": "not-a-date"},
    )
    assert resp.status_code == 400


def test_list_documents_returns_study_date(auth_client, conn):
    member_id = create_member(auth_client, "Synthetic Lister")
    plain_id = add_document(conn, member_id, title="Plain", kind="lab_pdf")
    dicom_id = add_document(conn, member_id, title="Study", kind="dicom", modality="dicom")
    add_dicom_study(conn, member_id, dicom_id, study_date="2026-04-03")
    resp = auth_client.get(f"/api/members/{member_id}/documents")
    assert resp.status_code == 200, resp.text
    by_id = {row["id"]: row for row in resp.json()}
    assert "study_date" in by_id[plain_id]
    assert by_id[plain_id]["study_date"] is None
    assert by_id[dicom_id]["study_date"] == "2026-04-03"


# ---------------------------------------------------------------------------
# (5) ingestion _finalize date resolution
# ---------------------------------------------------------------------------


def test_finalize_scan_document_date_sets_report_date(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Scan")
    doc_id = add_document(conn, member_id, kind="scan", modality="xray", report_date=None)
    drive_finalize(
        settings,
        doc_id,
        member_id,
        {
            "modality": "x-ray",
            "document_date": "2026-04-03",
            "summary": "Synthetic chest X-ray.",
            "structured_notes": [],
        },
    )
    assert fetch_document(settings.db_path, doc_id)["report_date"] == "2026-04-03"


def test_finalize_promotes_max_observed_on_when_no_header_date(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Promoter")
    doc_id = add_document(conn, member_id, kind="lab_pdf", report_date=None)
    drive_finalize(
        settings,
        doc_id,
        member_id,
        {
            "document_date": None,
            "lab_results": [
                {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL",
                 "observed_on": "2026-04-01"},
                {"test_name": "FBS", "value_num": 102, "unit": "mg/dL",
                 "observed_on": "05/04/2026"},
            ],
            "summary": "Synthetic panel.",
        },
    )
    stored = fetch_document(settings.db_path, doc_id)
    assert stored["report_date"] == "2026-04-05"
    bio_conn = sqlite3.connect(settings.db_path)
    bio_conn.row_factory = sqlite3.Row
    try:
        observed = sorted(
            row["observed_on"]
            for row in bio_conn.execute(
                "SELECT observed_on FROM biomarkers WHERE document_id = ?", (doc_id,)
            )
        )
    finally:
        bio_conn.close()
    assert observed == ["2026-04-01", "2026-04-05"]


def test_finalize_preserves_existing_report_date_on_reextract(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Preserver")
    doc_id = add_document(conn, member_id, kind="lab_pdf", report_date="2026-01-01")
    # Re-extract whose header date is absent and yields no biomarkers: the
    # user-set date must survive instead of being wiped to NULL.
    drive_finalize(
        settings,
        doc_id,
        member_id,
        {"document_date": None, "lab_results": [], "summary": "Synthetic re-read."},
    )
    assert fetch_document(settings.db_path, doc_id)["report_date"] == "2026-01-01"


def test_reextract_brings_back_only_the_unverified_one_of_a_repeated_test(
    auth_client, settings, conn
):
    member_id = create_member(auth_client, "Synthetic Repeat")
    doc_id = add_document(conn, member_id, kind="lab_pdf", report_date="2026-01-01")
    result = {
        "document_date": "2026-01-01",
        "summary": "Synthetic.",
        "lab_results": [
            {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL"},
            {"test_name": "Hemoglobin", "value_num": 11.0, "unit": "g/dL"},
        ],
    }
    drive_finalize(settings, doc_id, member_id, result)
    # The second one is verified, so the first is the one still to review.
    conn.execute("UPDATE biomarkers SET verified = 1 WHERE value_num = 11.0")
    conn.execute("DELETE FROM biomarkers WHERE verified = 0")
    conn.commit()
    drive_finalize(settings, doc_id, member_id, result)
    rows = conn.execute(
        "SELECT value_num, verified FROM biomarkers WHERE document_id = ? ORDER BY verified",
        (doc_id,),
    ).fetchall()
    assert [tuple(row) for row in rows] == [(13.5, 0), (11.0, 1)]


# ---------------------------------------------------------------------------
# (6) init_db() startup backfill
# ---------------------------------------------------------------------------


def test_backfill_heals_undated_doc_from_biomarkers(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Backfill Bio")
    doc_id = add_document(conn, member_id, report_date=None)
    add_biomarker(conn, member_id, doc_id, observed_on="2026-04-01")
    add_biomarker(conn, member_id, doc_id, observed_on="05/04/2026")
    init_db(settings.db_path)
    assert fetch_document(settings.db_path, doc_id)["report_date"] == "2026-04-05"


def test_backfill_heals_undated_dicom_doc_from_study_date(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Backfill Dicom")
    doc_id = add_document(conn, member_id, kind="dicom", modality="dicom", report_date=None)
    add_dicom_study(conn, member_id, doc_id, study_date="2026-04-03")
    init_db(settings.db_path)
    assert fetch_document(settings.db_path, doc_id)["report_date"] == "2026-04-03"


def test_backfill_normalizes_non_iso_report_date(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Backfill Normalize")
    doc_id = add_document(conn, member_id, report_date="03/04/2026")
    init_db(settings.db_path)
    assert fetch_document(settings.db_path, doc_id)["report_date"] == "2026-04-03"


def test_backfill_is_idempotent(auth_client, settings, conn):
    member_id = create_member(auth_client, "Synthetic Backfill Idempotent")
    dated = add_document(conn, member_id, report_date="2026-04-03")
    undated = add_document(conn, member_id, report_date=None)
    add_biomarker(conn, member_id, undated, observed_on="2026-04-05")
    init_db(settings.db_path)
    first = fetch_document(settings.db_path, undated)["report_date"]
    init_db(settings.db_path)
    second = fetch_document(settings.db_path, undated)["report_date"]
    assert first == second == "2026-04-05"
    assert fetch_document(settings.db_path, dated)["report_date"] == "2026-04-03"


# ---------------------------------------------------------------------------
# (7) timeline document events fall back to biomarker observed dates
# ---------------------------------------------------------------------------


def test_timeline_document_event_uses_max_observed_fallback(auth_client, conn):
    member_id = create_member(auth_client, "Synthetic Timeline Fallback")
    doc_id = add_document(conn, member_id, title="Undated lab", kind="lab_pdf",
                          report_date=None)
    add_biomarker(conn, member_id, doc_id, observed_on="2026-04-01")
    add_biomarker(conn, member_id, doc_id, observed_on="2026-04-05")
    resp = auth_client.get(f"/api/members/{member_id}/timeline")
    assert resp.status_code == 200, resp.text
    events = {event["id"]: event for event in resp.json()["events"]}
    event = events[f"document:{doc_id}"]
    assert event["event_date"] == "2026-04-05"
    assert event["undated"] is False
