"""Tests for complete patient name-change support (former_names / aliases).

Covers:
- Given-name mismatch detection with current + former/alternate names (while
  still flagging other family members who share a surname).
- Member CRUD normalization, ``keep_previous_name`` on rename, and idempotent
  ``init_db()`` migration for legacy ``members`` tables.
- Automatic reconciliation of existing documents' ``patient_mismatch`` flags
  when a member's ``name`` or ``former_names`` changes, strictly scoped to that
  member.
- Ingestion matching against ``former_names`` on newly uploaded documents.
- Downstream context: chat system prompt, ``query_member_records``, Doctor
  Visit Brief, and HL7 FHIR R4 ``Patient.name`` export.

100% synthetic & offline (zero real PHI).
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from backend.agent import (
    _system_prompt,
    build_member_brief,
    dispatch_server_bound_tool,
)
from backend.db import get_connection, get_member, init_db
from backend.llm_router import LLMTier
from backend.normalizer import detect_patient_mismatch

DIST_DIR = Path(__file__).resolve().parents[1] / "frontend" / "dist"
NOW = "2026-06-05T09:00:00+00:00"

LEGACY_MEMBERS_SCHEMA = """
CREATE TABLE members (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    relationship        TEXT,
    birth_year          INTEGER,
    blood_group         TEXT,
    date_of_birth       TEXT,
    sex_at_birth        TEXT,
    avatar_color        TEXT,
    allergies_json      TEXT NOT NULL DEFAULT '[]',
    medications_json    TEXT NOT NULL DEFAULT '[]',
    conditions_json     TEXT NOT NULL DEFAULT '[]',
    is_demo             INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
"""


class FakeRouter:
    def __init__(self):
        self.patient_name = "Ananya Nair"
        self.tiers = [
            LLMTier(
                name=n,
                label=n,
                base_url="http://fake/v1",
                model="fake",
                connect_timeout=1.0,
            )
            for n in ("primary", "secondary", "fallback")
        ]
        self.active_tier = "primary"
        self.last_failover_at = None
        self.last_failover_reason = None
        self.tier_errors = {"primary": 0, "secondary": 0, "fallback": 0}

    async def chat_completion(
        self,
        messages,
        *,
        tools=None,
        response_format=None,
        enable_thinking=False,
        require_vision=False,
        max_tokens=4096,
        temperature=0.2,
    ):
        payload = {
            "document_type": "lab_report",
            "document_date": "03/04/2026",
            "patient": {"name": self.patient_name},
            "provider": {"organization": "Synthetic Diagnostics"},
            "lab_results": [
                {"test_name": "Hemoglobin", "value_num": 13.2, "unit": "g/dL"}
            ],
            "summary": f"Synthetic report for {self.patient_name}.",
            "title": f"Lab report ({self.patient_name})",
        }
        return {
            "tier": "primary",
            "model": "fake-medgemma",
            "content": json.dumps(payload),
            "thinking": "",
            "tool_calls": None,
            "raw": {},
        }

    async def probe_health(self):
        return [{"name": t.name, "ok": True} for t in self.tiers]


def _synthetic_pdf(text: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text, fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


def _wait_completed(client: TestClient, member_id: str, doc_id: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/members/{member_id}/documents/{doc_id}/status")
        assert resp.status_code == 200
        status = resp.json()["document"]["status"]
        if status in ("completed", "failed"):
            return status
        time.sleep(0.05)
    raise AssertionError(f"document {doc_id} did not finish within {timeout}s")


@pytest.fixture()
def env(app, settings, passphrase):
    router = FakeRouter()
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        login = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert login.status_code == 200
        yield client, settings, router


# ---------------------------------------------------------------------------
# Unit tests: detect_patient_mismatch with former_names
# ---------------------------------------------------------------------------


def test_detect_patient_mismatch_supports_complete_name_changes():
    # Complete change: both first and last name changed.
    mismatch, note = detect_patient_mismatch(
        "Ananya Nair",
        "Meera Kapoor",
        former_names=["Ananya Nair"],
    )
    assert mismatch is False
    assert note is None

    # Honorific + initial variants of a former name also match.
    mismatch, _ = detect_patient_mismatch(
        "Ms. Ananya Nair",
        "Meera Kapoor",
        former_names=["Ananya Nair"],
    )
    assert mismatch is False
    mismatch, _ = detect_patient_mismatch(
        "Dr. A. Nair",
        "Meera Kapoor",
        former_names=["Ananya Nair"],
    )
    assert mismatch is False

    # Multiple sequential name changes all match.
    mismatch, _ = detect_patient_mismatch(
        "Riya Deshmukh",
        "Meera Kapoor",
        former_names=["Ananya Nair", "Riya Deshmukh"],
    )
    assert mismatch is False

    # Another family member sharing the current surname MUST still mismatch.
    mismatch, note = detect_patient_mismatch(
        "Rohan Kapoor",
        "Meera Kapoor",
        former_names=["Ananya Nair"],
    )
    assert mismatch is True
    assert note is not None
    assert "Rohan Kapoor" in note
    assert "Meera Kapoor" in note
    assert "Ananya Nair" in note


# ---------------------------------------------------------------------------
# Migration + Member CRUD
# ---------------------------------------------------------------------------


def test_legacy_members_table_gains_former_names_column(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(LEGACY_MEMBERS_SCHEMA)
    conn.execute(
        "INSERT INTO members (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
        ("m-legacy", "Meera Kapoor", NOW, NOW),
    )
    conn.commit()
    conn.close()

    init_db(db_path)
    conn = get_connection(db_path)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(members)")}
        assert "former_names_json" in cols
        member = get_member(conn, "m-legacy")
        assert member is not None
        assert member["name"] == "Meera Kapoor"
        assert member["former_names"] == []
    finally:
        conn.close()


def test_member_crud_former_names_and_keep_previous_name(env):
    client, _, _ = env
    created = client.post(
        "/api/members",
        json={
            "name": "Ananya Nair",
            "former_names": ["  Ananya  Nair ", "Riya Deshmukh", "riya deshmukh", ""],
        },
    )
    assert created.status_code == 201
    member = created.json()
    # Current name omitted; duplicates & blanks stripped.
    assert member["former_names"] == ["Riya Deshmukh"]
    member_id = member["id"]

    # Complete rename keeping the previous name.
    renamed = client.patch(
        f"/api/members/{member_id}",
        json={"name": "Meera Kapoor", "keep_previous_name": True},
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Meera Kapoor"
    assert renamed.json()["former_names"] == ["Riya Deshmukh", "Ananya Nair"]

    # Renaming back to a former name removes it from former_names cleanly.
    reverted = client.patch(
        f"/api/members/{member_id}",
        json={"name": "Ananya Nair", "keep_previous_name": True},
    )
    assert reverted.status_code == 200
    assert reverted.json()["name"] == "Ananya Nair"
    assert reverted.json()["former_names"] == ["Riya Deshmukh", "Meera Kapoor"]


# ---------------------------------------------------------------------------
# Ingestion + automatic reconciliation + isolation + downstream surfaces
# ---------------------------------------------------------------------------


def test_name_change_reconciles_existing_and_future_documents_and_surfaces(env):
    client, settings, router = env
    meera = client.post(
        "/api/members",
        json={"name": "Meera Kapoor", "sex_at_birth": "female", "birth_year": 1990},
    ).json()
    other = client.post(
        "/api/members",
        json={"name": "Vikram Rao", "sex_at_birth": "male", "birth_year": 1985},
    ).json()

    # 1. Upload an older report under Meera's former name BEFORE adding the alias.
    router.patient_name = "Ananya Nair"
    up1 = client.post(
        f"/api/members/{meera['id']}/documents",
        files={"file": ("old_lab.pdf", _synthetic_pdf("Patient: Ananya Nair Hb 13.2"), "application/pdf")},
        data={"kind": "lab_pdf"},
    )
    assert up1.status_code == 201
    doc1_id = up1.json()["document"]["id"]
    assert _wait_completed(client, meera["id"], doc1_id) == "completed"

    # Also upload an Ananya Nair report to another member to verify isolation.
    up_other = client.post(
        f"/api/members/{other['id']}/documents",
        files={"file": ("other_lab.pdf", _synthetic_pdf("Patient: Ananya Nair Hb 13.2"), "application/pdf")},
        data={"kind": "lab_pdf"},
    )
    assert up_other.status_code == 201
    other_doc_id = up_other.json()["document"]["id"]
    assert _wait_completed(client, other["id"], other_doc_id) == "completed"

    detail1 = client.get(f"/api/members/{meera['id']}/documents/{doc1_id}").json()
    assert detail1["document"]["patient_mismatch"] == 1
    assert detail1["document"]["extracted_patient_name"] == "Ananya Nair"

    # 2. Save "Ananya Nair" as a former name on Meera -> existing doc reconciles immediately!
    patched = client.patch(
        f"/api/members/{meera['id']}",
        json={"former_names": ["Ananya Nair"]},
    )
    assert patched.status_code == 200
    assert patched.json()["former_names"] == ["Ananya Nair"]

    detail1_after = client.get(f"/api/members/{meera['id']}/documents/{doc1_id}").json()
    assert detail1_after["document"]["patient_mismatch"] == 0
    assert detail1_after["document"]["patient_mismatch_note"] is None

    # Cross-member isolation: Vikram's document with "Ananya Nair" is still flagged!
    other_detail = client.get(f"/api/members/{other['id']}/documents/{other_doc_id}").json()
    assert other_detail["document"]["patient_mismatch"] == 1

    # 3. Newly uploaded report under the former name matches right away.
    router.patient_name = "Ms. Ananya Nair"
    up2 = client.post(
        f"/api/members/{meera['id']}/documents",
        files={"file": ("older_rx.pdf", _synthetic_pdf("Patient: Ms. Ananya Nair Rx"), "application/pdf")},
        data={"kind": "prescription"},
    )
    assert up2.status_code == 201
    doc2_id = up2.json()["document"]["id"]
    assert _wait_completed(client, meera["id"], doc2_id) == "completed"
    detail2 = client.get(f"/api/members/{meera['id']}/documents/{doc2_id}").json()
    assert detail2["document"]["patient_mismatch"] == 0

    # 4. Shared-surname relative still triggers a mismatch.
    router.patient_name = "Rohan Kapoor"
    up3 = client.post(
        f"/api/members/{meera['id']}/documents",
        files={"file": ("relative.pdf", _synthetic_pdf("Patient: Rohan Kapoor"), "application/pdf")},
        data={"kind": "lab_pdf"},
    )
    assert up3.status_code == 201
    doc3_id = up3.json()["document"]["id"]
    assert _wait_completed(client, meera["id"], doc3_id) == "completed"
    detail3 = client.get(f"/api/members/{meera['id']}/documents/{doc3_id}").json()
    assert detail3["document"]["patient_mismatch"] == 1

    # 5. Downstream surfaces: brief, chat tool, system prompt, FHIR Patient.name.
    conn = get_connection(settings.db_path)
    try:
        member_row = get_member(conn, meera["id"])
        assert member_row is not None
        prompt = _system_prompt(member_row)
        assert "Meera Kapoor" in prompt
        assert "Ananya Nair" in prompt

        brief = build_member_brief(conn, meera["id"])
        assert brief["member"]["former_names"] == ["Ananya Nair"]
    finally:
        conn.close()

    tool_out = dispatch_server_bound_tool(
        "query_member_records",
        {"category": "documents"},
        bound_member_id=meera["id"],
        db_path=settings.db_path,
    )
    assert tool_out["data"]["former_names"] == ["Ananya Nair"]

    fhir = client.get(f"/api/members/{meera['id']}/documents/{doc1_id}/fhir").json()
    patient = next(
        e["resource"] for e in fhir["entry"] if e["resource"]["resourceType"] == "Patient"
    )
    assert len(patient["name"]) == 2
    assert patient["name"][0]["text"] == "Meera Kapoor"
    assert patient["name"][0]["use"] == "official"
    assert patient["name"][1]["text"] == "Ananya Nair"
    assert patient["name"][1]["use"] == "old"
