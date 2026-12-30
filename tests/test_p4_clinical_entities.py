"""P4 gate: structured medications / allergies / conditions / vitals.

Covers the clinical CRUD router (validation, ordering, filters), the
non-destructive ``init_db()`` migration of legacy ``members.*_json`` lists and
the new ``blood_group`` / ``date_of_birth`` columns, AI extraction writing
``verified = 0`` rows (de-duplicated, and re-extraction safe), the Confirm /
Dismiss review flows, the brief + chat-tool integration, and strict member
isolation.

100% synthetic & offline: the LLM is a fake router, no network is contacted,
and every name / value is invented.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from backend.agent import build_member_brief, dispatch_server_bound_tool
from backend.db import (
    create_member as db_create_member,
    get_connection,
    get_member,
    init_db,
)
from backend.llm_router import LLMTier

DIST_DIR = Path(__file__).resolve().parents[1] / "frontend" / "dist"
NOW = "2026-06-05T09:00:00+00:00"

# A pre-P4 members table: no blood_group / date_of_birth columns.
LEGACY_SCHEMA = """
CREATE TABLE members (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    relationship        TEXT,
    birth_year          INTEGER,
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

EXTRACTION_RESULT = {
    "document_type": "prescription",
    "document_date": "03/04/2026",
    "patient": {"name": "Synthetic Profile"},
    "provider": {"organization": "Synthetic Clinic"},
    "lab_results": [{"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL"}],
    "medications": [
        {
            "name": "Synthetic Levothyroxine",
            "dose": "50 mcg",
            "route": "oral",
            "frequency": "once daily",
            "started_on": "01/02/2026",
            "indication": "Synthetic hypothyroidism",
            "prescriber": "Dr. Placebo",
        }
    ],
    "allergies": [
        {"substance": "Synthetic Penicillin", "reaction": "rash", "severity": "moderate"}
    ],
    "conditions": [{"name": "Synthetic Hypothyroidism", "icd10": "E03.9", "status": "active"}],
    "vitals": [
        {"kind": "BP Systolic", "value_num": 128, "unit": "mmHg", "observed_at": "2026-04-03"},
        {"kind": "pulse", "value_num": 72, "unit": "bpm", "observed_at": "2026-04-03"},
    ],
    "summary": "Synthetic prescription with a medication, allergy, condition and vitals.",
    "title": "Synthetic prescription",
}


# ---------------------------------------------------------------------------
# Fakes / fixtures / helpers
# ---------------------------------------------------------------------------


class FakeRouter:
    """Drop-in LLMRouter stand-in: always returns EXTRACTION_RESULT."""

    def __init__(self, result: dict | None = None):
        self.result = dict(result or EXTRACTION_RESULT)
        self.calls: list[dict] = []
        self.tiers = [
            LLMTier(name=n, label=n, base_url="http://fake/v1", model="fake", connect_timeout=1.0)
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
        self.calls.append({"messages": messages, "tools": tools})
        return {
            "tier": "primary",
            "model": "fake-medgemma",
            "content": json.dumps(self.result),
            "thinking": "",
            "tool_calls": None,
            "raw": {},
        }

    async def probe_health(self):
        return [{"name": t.name, "ok": True} for t in self.tiers]


@pytest.fixture
def fake_router() -> FakeRouter:
    return FakeRouter()


@pytest.fixture
def mock_app(app, fake_router: FakeRouter):
    app.state.llm_router = fake_router
    app.state.ingestion_worker.llm_router = fake_router
    return app


@pytest.fixture
def auth_mock_client(mock_app, passphrase: str) -> TestClient:
    with TestClient(mock_app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        yield client


def create_member(client: TestClient, name: str = "Synthetic Profile", **body) -> str:
    resp = client.post("/api/members", json={"name": name, **body})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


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


def upload_pdf(client: TestClient, member_id: str, lines: list[str]) -> str:
    resp = client.post(
        f"/api/members/{member_id}/documents",
        files={"file": ("synthetic.pdf", synthetic_pdf(lines), "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["document"]["id"]


def wait_completed(client: TestClient, member_id: str, doc_id: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = client.get(f"/api/members/{member_id}/documents/{doc_id}/status").json()
        if last["document"]["status"] == "completed":
            return last
        if last["document"]["status"] == "failed":
            raise AssertionError(f"ingestion failed: {last}")
        time.sleep(0.05)
    raise AssertionError(f"ingestion did not complete in time: {last}")


def count(db_path, table: str, where: str = "1=1", params: tuple = ()) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (1) Medications CRUD
# ---------------------------------------------------------------------------


def test_medication_crud_filters_and_validation(auth_client):
    member_id = create_member(auth_client)
    base = f"/api/members/{member_id}/medications"

    resp = auth_client.post(
        base,
        json={
            "name": "Synthetic Levothyroxine",
            "dose": "50 mcg",
            "frequency": "once daily",
            "indication": "Synthetic hypothyroidism",
        },
    )
    assert resp.status_code == 201, resp.text
    med = resp.json()
    assert med["name"] == "Synthetic Levothyroxine"
    assert med["member_id"] == member_id
    assert med["document_id"] is None
    assert med["active"] == 1 and med["verified"] == 1

    # Blank name is rejected; a missing name never reaches the handler (422).
    assert auth_client.post(base, json={"name": "   "}).status_code == 400
    assert auth_client.post(base, json={"dose": "10 mg"}).status_code == 422

    # A stopped course is hidden by active_only but still listed by default.
    stopped = auth_client.post(base, json={"name": "Synthetic Old Course", "active": False})
    assert stopped.status_code == 201
    assert stopped.json()["active"] == 0

    listed = auth_client.get(base).json()
    assert [m["name"] for m in listed] == ["Synthetic Levothyroxine", "Synthetic Old Course"]
    active_only = auth_client.get(base, params={"active_only": "true"}).json()
    assert [m["name"] for m in active_only] == ["Synthetic Levothyroxine"]

    patched = auth_client.patch(f"{base}/{med['id']}", json={"active": False, "dose": "75 mcg"})
    assert patched.status_code == 200
    assert patched.json()["active"] == 0
    assert patched.json()["dose"] == "75 mcg"
    assert patched.json()["name"] == "Synthetic Levothyroxine"

    # Blank PATCH name is rejected and nothing is written.
    assert auth_client.patch(f"{base}/{med['id']}", json={"name": " "}).status_code == 400
    assert auth_client.get(base).json()[0]["name"] == "Synthetic Levothyroxine"

    deleted = auth_client.delete(f"{base}/{med['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": med["id"]}
    assert auth_client.patch(f"{base}/{med['id']}", json={"active": True}).status_code == 404
    assert auth_client.delete(f"{base}/{med['id']}").status_code == 404
    assert [m["name"] for m in auth_client.get(base).json()] == ["Synthetic Old Course"]


# ---------------------------------------------------------------------------
# (2) Allergies CRUD
# ---------------------------------------------------------------------------


def test_allergy_crud_and_severity_validation(auth_client):
    member_id = create_member(auth_client)
    base = f"/api/members/{member_id}/allergies"

    resp = auth_client.post(
        base, json={"substance": "Synthetic Penicillin", "reaction": "rash", "severity": "severe"}
    )
    assert resp.status_code == 201, resp.text
    allergy = resp.json()
    assert allergy["severity"] == "severe"
    assert allergy["reaction"] == "rash"
    assert allergy["verified"] == 1

    assert auth_client.post(base, json={"substance": "Synthetic Dust"}).json()["severity"] == "unknown"
    assert auth_client.post(
        base, json={"substance": "Synthetic Latex", "severity": "catastrophic"}
    ).status_code == 400
    assert auth_client.post(base, json={"substance": "  "}).status_code == 400

    assert auth_client.patch(f"{base}/{allergy['id']}", json={"severity": "nuclear"}).status_code == 400
    patched = auth_client.patch(f"{base}/{allergy['id']}", json={"severity": "mild", "reaction": None})
    assert patched.status_code == 200
    assert patched.json()["severity"] == "mild"
    assert patched.json()["reaction"] is None

    assert len(auth_client.get(base).json()) == 2
    assert auth_client.delete(f"{base}/{allergy['id']}").status_code == 200
    assert auth_client.delete(f"{base}/{allergy['id']}").status_code == 404
    assert len(auth_client.get(base).json()) == 1


# ---------------------------------------------------------------------------
# (3) Conditions CRUD
# ---------------------------------------------------------------------------


def test_condition_crud_and_status_validation(auth_client):
    member_id = create_member(auth_client)
    base = f"/api/members/{member_id}/conditions"

    resp = auth_client.post(
        base, json={"name": "Synthetic Hypothyroidism", "icd10": "E03.9", "status": "remission"}
    )
    assert resp.status_code == 201, resp.text
    condition = resp.json()
    assert condition["status"] == "remission"
    assert condition["icd10"] == "E03.9"

    assert auth_client.post(base, json={"name": "Synthetic Hypertension"}).json()["status"] == "active"
    assert auth_client.post(
        base, json={"name": "Synthetic Flu", "status": "cured"}
    ).status_code == 400
    assert auth_client.post(base, json={"name": ""}).status_code == 400

    patched = auth_client.patch(f"{base}/{condition['id']}", json={"status": "resolved"})
    assert patched.status_code == 200
    assert patched.json()["status"] == "resolved"
    assert auth_client.patch(f"{base}/{condition['id']}", json={"status": "gone"}).status_code == 400

    assert len(auth_client.get(base).json()) == 2
    assert auth_client.delete(f"{base}/{condition['id']}").status_code == 200
    assert len(auth_client.get(base).json()) == 1


# ---------------------------------------------------------------------------
# (4) Vitals: quick-log, ordering, kind filter
# ---------------------------------------------------------------------------


def test_vitals_log_ordering_and_kind_filter(auth_client):
    member_id = create_member(auth_client)
    base = f"/api/members/{member_id}/vitals"

    # kind, value_num and observed_at are all required.
    assert auth_client.post(base, json={"kind": "pulse", "value_num": 72}).status_code == 422
    assert auth_client.post(
        base, json={"kind": "  ", "value_num": 72, "observed_at": "2026-04-03"}
    ).status_code == 400

    later = auth_client.post(
        base, json={"kind": "pulse", "value_num": 68, "observed_at": "2026-05-01", "unit": "bpm"}
    )
    assert later.status_code == 201, later.text
    earlier = auth_client.post(
        base, json={"kind": "pulse", "value_num": 74, "observed_at": "2026-03-01", "unit": "bpm"}
    )
    assert earlier.status_code == 201
    # Known kinds are canonicalized; free text is preserved verbatim.
    bp = auth_client.post(
        base, json={"kind": "BP Systolic", "value_num": 128, "observed_at": "2026-04-03"}
    )
    assert bp.status_code == 201
    assert bp.json()["kind"] == "bp_systolic"
    free = auth_client.post(
        base, json={"kind": "Peak flow", "value_num": 420, "observed_at": "2026-04-03"}
    )
    assert free.json()["kind"] == "Peak flow"

    rows = auth_client.get(base).json()
    assert [(r["kind"], r["observed_at"]) for r in rows] == [
        ("pulse", "2026-03-01"),
        ("bp_systolic", "2026-04-03"),
        ("Peak flow", "2026-04-03"),
        ("pulse", "2026-05-01"),
    ]

    pulse = auth_client.get(base, params={"kind": "PULSE"}).json()
    assert [r["value_num"] for r in pulse] == [74.0, 68.0]
    assert auth_client.get(base, params={"kind": "weight_kg"}).json() == []

    assert auth_client.delete(f"{base}/{earlier.json()['id']}").status_code == 200
    assert auth_client.delete(f"{base}/{earlier.json()['id']}").status_code == 404
    assert len(auth_client.get(base).json()) == 3


# ---------------------------------------------------------------------------
# (5) Non-destructive migration
# ---------------------------------------------------------------------------


def test_legacy_members_table_gains_profile_columns(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO members (id, name, created_at, updated_at)"
            " VALUES ('m1', 'Synthetic Legacy', ?, ?)",
            (NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()

    init_db(db_path)
    init_db(db_path)  # idempotent: a second boot must not duplicate columns

    conn = sqlite3.connect(db_path)
    try:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(members)")]
        assert columns.count("blood_group") == 1
        assert columns.count("date_of_birth") == 1
        assert conn.execute("SELECT name FROM members WHERE id = 'm1'").fetchone() == (
            "Synthetic Legacy",
        )
        # The migrated columns are writable.
        conn.execute(
            "UPDATE members SET blood_group = 'O+', date_of_birth = '1992-04-03' WHERE id = 'm1'"
        )
        conn.commit()
        assert conn.execute(
            "SELECT blood_group, date_of_birth FROM members WHERE id = 'm1'"
        ).fetchone() == ("O+", "1992-04-03")
    finally:
        conn.close()


def test_legacy_json_lists_migrate_once_and_stay_backward_compatible(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO members (id, name, medications_json, allergies_json, conditions_json,"
            " created_at, updated_at) VALUES ('m1', 'Synthetic Legacy', ?, ?, ?, ?, ?)",
            (
                json.dumps(["Synthetic Levothyroxine", "synthetic levothyroxine", "Vitamin D3"]),
                json.dumps(["Synthetic Penicillin"]),
                json.dumps(["Synthetic Hypothyroidism"]),
                NOW,
                NOW,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    init_db(db_path)
    init_db(db_path)  # repeated boots must never duplicate a row

    conn = get_connection(db_path)
    try:
        meds = conn.execute(
            "SELECT name, verified, document_id, active FROM medications"
            " WHERE member_id = 'm1' ORDER BY id"
        ).fetchall()
        # Case-insensitive duplicates inside one legacy list collapse to one row.
        assert [row["name"] for row in meds] == ["Synthetic Levothyroxine", "Vitamin D3"]
        assert all(row["verified"] == 1 and row["active"] == 1 for row in meds)
        assert all(row["document_id"] is None for row in meds)
        assert conn.execute(
            "SELECT substance FROM allergies WHERE member_id = 'm1'"
        ).fetchall()[0]["substance"] == "Synthetic Penicillin"
        assert conn.execute(
            "SELECT name FROM conditions WHERE member_id = 'm1'"
        ).fetchall()[0]["name"] == "Synthetic Hypothyroidism"

        # The legacy JSON lists are untouched, so API responses stay compatible.
        member = get_member(conn, "m1")
        assert member["medications"] == [
            "Synthetic Levothyroxine",
            "synthetic levothyroxine",
            "Vitamin D3",
        ]
        assert member["allergies"] == ["Synthetic Penicillin"]
    finally:
        conn.close()

    # A profile the household already curated is never re-seeded from JSON.
    conn = get_connection(db_path)
    try:
        conn.execute("DELETE FROM medications WHERE member_id = 'm1'")
        conn.execute(
            "INSERT INTO medications (member_id, name, verified, created_at, updated_at)"
            " VALUES ('m1', 'Synthetic Curated', 1, ?, ?)",
            (NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()
    init_db(db_path)
    assert count(db_path, "medications", "member_id = 'm1'") == 1
    assert count(db_path, "medications", "member_id = 'm1' AND name = 'Synthetic Curated'") == 1


def test_deleting_the_last_typed_item_survives_a_restart(auth_client, settings):
    member_id = create_member(
        auth_client, medications=["Samplemed"], allergies=["Synthetic pollen"]
    )
    base = f"/api/members/{member_id}"

    def names(table: str, field: str) -> list[str]:
        return [row[field] for row in auth_client.get(f"{base}/{table}").json()]

    init_db(settings.db_path)
    assert names("medications", "name") == ["Samplemed"]
    for table in ("medications", "allergies"):
        for row in auth_client.get(f"{base}/{table}").json():
            assert auth_client.delete(f"{base}/{table}/{row['id']}").status_code < 300
    init_db(settings.db_path)
    assert names("medications", "name") == []
    assert names("allergies", "substance") == []

    # Something new typed into the form still becomes a row, the old one does not.
    changed = auth_client.patch(base, json={"medications": ["Samplemed", "Othermed"]})
    assert changed.status_code == 200
    assert "lists_done_json" not in changed.json()
    assert names("medications", "name") == ["Othermed"]


def test_items_typed_into_the_form_show_up_when_it_is_saved(auth_client, settings):
    member_id = create_member(auth_client, medications=["Samplemed", " samplemed ", ""])
    base = f"/api/members/{member_id}"

    def names() -> list[str]:
        return sorted(row["name"] for row in auth_client.get(f"{base}/medications").json())

    def save(*items: str) -> None:
        assert auth_client.patch(base, json={"medications": list(items)}).status_code == 200

    def delete_all() -> None:
        for row in auth_client.get(f"{base}/medications").json():
            assert auth_client.delete(f"{base}/medications/{row['id']}").status_code < 300

    assert names() == ["Samplemed"]
    # A new item is added next to existing ones; one the member already has is not.
    assert auth_client.post(f"{base}/medications", json={"name": "Handmed"}).status_code == 201
    save("Samplemed", "handmed", "Othermed")
    assert names() == ["Handmed", "Othermed", "Samplemed"]
    # Taking an item out of the form does not delete a record.
    save("Samplemed", "handmed")
    assert names() == ["Handmed", "Othermed", "Samplemed"]

    delete_all()
    init_db(settings.db_path)
    assert names() == []
    # The form still lists the deleted items: saving something else keeps them deleted.
    save("Samplemed", "handmed")
    assert auth_client.patch(base, json={"name": "Asha Renamed"}).status_code == 200
    assert names() == []
    # Taken out and typed again: the household wants it back.
    save()
    save("Samplemed")
    assert names() == ["Samplemed"]


def test_an_older_vault_forgets_a_typed_item_once_it_is_deleted(auth_client, settings):
    """A vault from before the marker existed: its row is there, the marker is not."""
    member_id = create_member(auth_client, medications=["Samplemed"])
    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        conn.execute("ALTER TABLE members DROP COLUMN lists_done_json")
        conn.commit()
        init_db(settings.db_path)
        conn.execute("DELETE FROM medications WHERE member_id = ?", (member_id,))
        conn.commit()
        init_db(settings.db_path)
        assert conn.execute("SELECT COUNT(*) FROM medications").fetchone()[0] == 0
    finally:
        conn.close()


def test_member_profile_fields_round_trip(auth_client):
    resp = auth_client.post(
        "/api/members",
        json={
            "name": "Synthetic Profile",
            "birth_year": 1992,
            "blood_group": "O+",
            "date_of_birth": "1992-04-03",
        },
    )
    assert resp.status_code == 201, resp.text
    member = resp.json()
    member_id = member["id"]
    assert member["blood_group"] == "O+"
    assert member["date_of_birth"] == "1992-04-03"
    # birth_year stays fully backward-compatible.
    assert member["birth_year"] == 1992

    patched = auth_client.patch(
        f"/api/members/{member_id}", json={"blood_group": "A-", "date_of_birth": None}
    )
    assert patched.status_code == 200
    assert patched.json()["blood_group"] == "A-"
    assert patched.json()["date_of_birth"] is None
    assert patched.json()["birth_year"] == 1992

    fetched = auth_client.get(f"/api/members/{member_id}").json()
    assert fetched["blood_group"] == "A-"
    assert fetched["date_of_birth"] is None


# ---------------------------------------------------------------------------
# (6) AI extraction → "Needs review" rows
# ---------------------------------------------------------------------------


def test_extraction_inserts_unverified_rows_and_skips_duplicates(auth_mock_client, settings):
    member_id = create_member(auth_mock_client)
    doc_id = upload_pdf(auth_mock_client, member_id, ["Synthetic prescription page one."])
    wait_completed(auth_mock_client, member_id, doc_id)

    meds = auth_mock_client.get(f"/api/members/{member_id}/medications").json()
    assert len(meds) == 1
    assert meds[0]["name"] == "Synthetic Levothyroxine"
    assert meds[0]["verified"] == 0
    assert meds[0]["document_id"] == doc_id
    assert meds[0]["dose"] == "50 mcg"
    assert meds[0]["started_on"] == "2026-02-01"  # Indian DD/MM/YYYY parsed

    allergies = auth_mock_client.get(f"/api/members/{member_id}/allergies").json()
    assert [(a["substance"], a["severity"], a["verified"]) for a in allergies] == [
        ("Synthetic Penicillin", "moderate", 0)
    ]
    conditions = auth_mock_client.get(f"/api/members/{member_id}/conditions").json()
    assert [(c["name"], c["icd10"], c["verified"]) for c in conditions] == [
        ("Synthetic Hypothyroidism", "E03.9", 0)
    ]
    vitals = auth_mock_client.get(f"/api/members/{member_id}/vitals").json()
    assert [(v["kind"], v["value_num"], v["verified"]) for v in vitals] == [
        ("bp_systolic", 128.0, 0),
        ("pulse", 72.0, 0),
    ]

    # A second upload of the same content must not spam the profile.
    doc2 = upload_pdf(auth_mock_client, member_id, ["Synthetic prescription page two."])
    wait_completed(auth_mock_client, member_id, doc2)
    assert len(auth_mock_client.get(f"/api/members/{member_id}/medications").json()) == 1
    assert len(auth_mock_client.get(f"/api/members/{member_id}/allergies").json()) == 1
    assert len(auth_mock_client.get(f"/api/members/{member_id}/conditions").json()) == 1
    assert len(auth_mock_client.get(f"/api/members/{member_id}/vitals").json()) == 2


def test_reextract_keeps_verified_rows(auth_mock_client, settings):
    member_id = create_member(auth_mock_client)
    doc_id = upload_pdf(auth_mock_client, member_id, ["Synthetic prescription page one."])
    wait_completed(auth_mock_client, member_id, doc_id)

    med = auth_mock_client.get(f"/api/members/{member_id}/medications").json()[0]
    # The household confirms the medication…
    confirmed = auth_mock_client.patch(
        f"/api/members/{member_id}/medications/{med['id']}", json={"verified": True}
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["verified"] == 1
    # …and dismisses the extracted allergy.
    allergy = auth_mock_client.get(f"/api/members/{member_id}/allergies").json()[0]
    assert auth_mock_client.delete(
        f"/api/members/{member_id}/allergies/{allergy['id']}"
    ).status_code == 200

    resp = auth_mock_client.post(f"/api/members/{member_id}/documents/{doc_id}/reextract")
    assert resp.status_code == 200, resp.text
    wait_completed(auth_mock_client, member_id, doc_id)

    meds = auth_mock_client.get(f"/api/members/{member_id}/medications").json()
    # The confirmed row survived; the AI draft was replaced, not duplicated.
    assert len(meds) == 1
    assert meds[0]["id"] == med["id"]
    assert meds[0]["verified"] == 1
    # Unverified rows from the first pass were wiped and re-created fresh.
    assert len(auth_mock_client.get(f"/api/members/{member_id}/conditions").json()) == 1
    assert len(auth_mock_client.get(f"/api/members/{member_id}/vitals").json()) == 2

    # The dismissed allergy is re-extracted (it was not verified), which is the
    # documented behaviour: dismissal removes the draft, re-extraction re-reads
    # the source document.
    assert len(auth_mock_client.get(f"/api/members/{member_id}/allergies").json()) == 1


# ---------------------------------------------------------------------------
# (7) Confirm / Dismiss review flows
# ---------------------------------------------------------------------------


def test_confirm_and_dismiss_review_flow(auth_client):
    member_id = create_member(auth_client)
    meds_url = f"/api/members/{member_id}/medications"
    allergies_url = f"/api/members/{member_id}/allergies"
    conditions_url = f"/api/members/{member_id}/conditions"

    med = auth_client.post(meds_url, json={"name": "Synthetic Draft Med", "verified": False}).json()
    allergy = auth_client.post(
        allergies_url, json={"substance": "Synthetic Draft Allergy", "verified": False}
    ).json()
    condition = auth_client.post(
        conditions_url, json={"name": "Synthetic Draft Condition", "verified": False}
    ).json()
    assert med["verified"] == 0 and allergy["verified"] == 0 and condition["verified"] == 0

    # Confirm the medication and the condition, dismiss the allergy.
    assert auth_client.patch(
        f"{meds_url}/{med['id']}", json={"verified": True}
    ).json()["verified"] == 1
    assert auth_client.patch(
        f"{conditions_url}/{condition['id']}", json={"verified": True}
    ).json()["verified"] == 1
    assert auth_client.delete(f"{allergies_url}/{allergy['id']}").status_code == 200

    assert [m["verified"] for m in auth_client.get(meds_url).json()] == [1]
    assert [c["verified"] for c in auth_client.get(conditions_url).json()] == [1]
    assert auth_client.get(allergies_url).json() == []


# ---------------------------------------------------------------------------
# (8) Brief + chat tool integration
# ---------------------------------------------------------------------------


def test_brief_and_query_tool_include_structured_clinical_data(settings):
    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        db_create_member(
            conn,
            "structured",
            name="Synthetic Structured",
            blood_group="O+",
            date_of_birth="1992-04-03",
        )
        db_create_member(
            conn,
            "legacy",
            name="Synthetic Legacy",
            medications=["Synthetic Legacy Med"],
        )
        conn.execute(
            "INSERT INTO medications (member_id, name, dose, frequency, indication, active,"
            " verified, created_at, updated_at)"
            " VALUES ('structured', 'Synthetic Levothyroxine', '50 mcg', 'once daily',"
            " 'Synthetic hypothyroidism', 1, 0, ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO allergies (member_id, substance, reaction, severity, verified,"
            " created_at, updated_at)"
            " VALUES ('structured', 'Synthetic Penicillin', 'rash', 'severe', 1, ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO conditions (member_id, name, icd10, status, verified, created_at,"
            " updated_at) VALUES ('structured', 'Synthetic Hypothyroidism', 'E03.9', 'active',"
            " 1, ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO vitals (member_id, kind, value_num, unit, observed_at, verified,"
            " created_at, updated_at)"
            " VALUES ('structured', 'bp_systolic', 128, 'mmHg', '2026-04-03', 1, ?, ?)",
            (NOW, NOW),
        )
        conn.commit()

        brief = build_member_brief(conn, "structured")
        assert brief["member"]["blood_group"] == "O+"
        assert brief["member"]["date_of_birth"] == "1992-04-03"
        assert brief["medications_structured"] == [
            {
                "id": brief["medications_structured"][0]["id"],
                "name": "Synthetic Levothyroxine",
                "dose": "50 mcg",
                "frequency": "once daily",
                "indication": "Synthetic hypothyroidism",
                "active": 1,
                "verified": 0,
            }
        ]
        assert brief["allergies_structured"][0]["substance"] == "Synthetic Penicillin"
        assert brief["allergies_structured"][0]["severity"] == "severe"
        assert brief["conditions_structured"][0]["icd10"] == "E03.9"
        assert brief["vitals"][0]["kind"] == "bp_systolic"
        # Legacy string lists stay populated from the structured rows.
        assert brief["active_medications"] == ["Synthetic Levothyroxine"]
        assert brief["allergies"] == ["Synthetic Penicillin"]
        assert brief["conditions"] == ["Synthetic Hypothyroidism"]
    finally:
        conn.close()

    result = dispatch_server_bound_tool(
        "query_member_records", {"category": "all"},
        bound_member_id="structured", db_path=settings.db_path,
    )
    data = result["data"]
    assert data["medications"][0]["name"] == "Synthetic Levothyroxine"
    assert data["medications"][0]["dose"] == "50 mcg"
    assert data["allergies"][0]["severity"] == "severe"
    assert data["conditions"][0]["name"] == "Synthetic Hypothyroidism"
    assert data["vitals"][0]["value_num"] == 128.0
    assert data["counts"]["vitals"] == 1

    # Empty tables fall back to the legacy free-text lists.
    legacy = dispatch_server_bound_tool(
        "query_member_records", {"category": "medications"},
        bound_member_id="legacy", db_path=settings.db_path,
    )
    assert legacy["data"]["medications"] == ["Synthetic Legacy Med"]


# ---------------------------------------------------------------------------
# (9) Isolation, auth and the /profile SPA route
# ---------------------------------------------------------------------------


def test_member_isolation_and_authentication(client, auth_client):
    member_a = create_member(auth_client, "Synthetic A")
    member_b = create_member(auth_client, "Synthetic B")

    med = auth_client.post(
        f"/api/members/{member_a}/medications", json={"name": "Synthetic Private Med"}
    ).json()
    allergy = auth_client.post(
        f"/api/members/{member_a}/allergies", json={"substance": "Synthetic Private Allergy"}
    ).json()
    condition = auth_client.post(
        f"/api/members/{member_a}/conditions", json={"name": "Synthetic Private Condition"}
    ).json()
    vital = auth_client.post(
        f"/api/members/{member_a}/vitals",
        json={"kind": "pulse", "value_num": 72, "observed_at": "2026-04-03"},
    ).json()

    # Member B sees nothing of A's — 404, never 403, and no row leaks.
    assert auth_client.get(f"/api/members/{member_b}/medications").json() == []
    assert auth_client.patch(
        f"/api/members/{member_b}/medications/{med['id']}", json={"active": False}
    ).status_code == 404
    assert auth_client.delete(f"/api/members/{member_b}/medications/{med['id']}").status_code == 404
    assert auth_client.patch(
        f"/api/members/{member_b}/allergies/{allergy['id']}", json={"severity": "mild"}
    ).status_code == 404
    assert auth_client.delete(f"/api/members/{member_b}/allergies/{allergy['id']}").status_code == 404
    assert auth_client.delete(
        f"/api/members/{member_b}/conditions/{condition['id']}"
    ).status_code == 404
    assert auth_client.delete(f"/api/members/{member_b}/vitals/{vital['id']}").status_code == 404

    # Unknown members read as 404 too.
    ghost_bodies = {
        "medications": {"name": "Synthetic"},
        "allergies": {"substance": "Synthetic"},
        "conditions": {"name": "Synthetic"},
        "vitals": {"kind": "pulse", "value_num": 72, "observed_at": "2026-04-03"},
    }
    for path, body in ghost_bodies.items():
        assert auth_client.get(f"/api/members/ghost/{path}").status_code == 404
        assert auth_client.post(f"/api/members/ghost/{path}", json=body).status_code == 404

    # A's rows are untouched by B's attempts.
    assert [m["name"] for m in auth_client.get(f"/api/members/{member_a}/medications").json()] == [
        "Synthetic Private Med"
    ]

    # Without the session cookie every clinical route is 401.
    client.cookies.clear()
    assert client.get(f"/api/members/{member_a}/medications").status_code == 401
    assert client.post(
        f"/api/members/{member_a}/medications", json={"name": "Synthetic"}
    ).status_code == 401
    assert client.delete(f"/api/members/{member_a}/vitals/{vital['id']}").status_code == 401


@pytest.mark.skipif(
    not (DIST_DIR / "index.html").is_file(),
    reason="frontend/dist not built (run tsc -b && vite build in frontend/)",
)
def test_profile_route_falls_back_to_spa(client):
    resp = client.get("/profile")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.content == (DIST_DIR / "index.html").read_bytes()

    # Unknown API paths still answer JSON, never HTML.
    api = client.get("/api/members/ghost/medications")
    assert api.status_code in (401, 404)
    assert "application/json" in api.headers["content-type"]
