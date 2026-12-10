"""Phase C gate: India vaccination parsing, combo-vaccine normalizer and the
age-aware schedule status.

Covers the deterministic brand/combo normalizer, the IAP / UIP pediatric and
India adult schedule evaluator, the member-scoped immunization CRUD router,
vaccination-card extraction persistence + re-extraction, timeline / chat-tool /
brief / FHIR integration, and strict member isolation.

100% synthetic & offline: every name, brand and date is invented, the LLM is a
fake router, and no network is contacted.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import date
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from backend.agent import TOOL_SCHEMAS, build_member_brief, dispatch_server_bound_tool
from backend.db import get_connection
from backend.llm_router import LLMTier
from backend.vaccines import (
    evaluate_immunization_schedule,
    normalize_vaccine,
    parse_antigens,
)

TODAY = date(2026, 12, 9)

# ---------------------------------------------------------------------------
# Synthetic vaccination-card extraction (fake LLM output)
# ---------------------------------------------------------------------------

VACCINE_CARD_EXTRACTION = {
    "document_type": "vaccination_card",
    "document_date": "10/08/2026",
    "patient": {"name": "Synthetic Child"},
    "provider": {"organization": "Synthetic Clinic"},
    "lab_results": [],
    "medications": [],
    "allergies": [],
    "conditions": [],
    "vitals": [],
    "immunizations": [
        {
            "vaccine_name": "Hexaxim",
            "brand_name": "Hexaxim",
            "dose_label": "Dose 1",
            "administered_on": "20/09/2025",
            "status": "completed",
            "lot_number": "SYN-001",
            "provider_org": "Synthetic Clinic",
        },
        {
            "vaccine_name": "BCG",
            "dose_label": "Birth",
            "administered_on": "06/08/2025",
            "status": "completed",
        },
        # Same vaccine, same date, same dose label -> de-duplicated.
        {
            "vaccine_name": "hexaxim",
            "dose_label": "Dose 1",
            "administered_on": "20/09/2025",
        },
        # Only a printed future due date: scheduled, never a completed dose.
        {
            "vaccine_name": "MMR",
            "dose_label": "Dose 2",
            "due_on": "05/05/2027",
        },
    ],
    "summary": "Synthetic vaccination card with combo and single doses.",
    "title": "Synthetic vaccination card",
}


class FakeRouter:
    """Drop-in LLMRouter stand-in: always returns the vaccination-card JSON."""

    def __init__(self, result: dict | None = None):
        self.result = dict(result or VACCINE_CARD_EXTRACTION)
        self.calls: list[dict] = []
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def create_member(client: TestClient, name: str = "Synthetic Child", **body) -> str:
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


def upload_pdf(client: TestClient, member_id: str, lines: list[str], **form) -> str:
    resp = client.post(
        f"/api/members/{member_id}/documents",
        files={"file": ("synthetic-card.pdf", synthetic_pdf(lines), "application/pdf")},
        data=form,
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


def make_row(
    row_id: int,
    vaccine_name: str,
    administered_on: str | None,
    *,
    brand_name: str | None = None,
    dose_label: str | None = None,
    status: str = "completed",
    verified: int = 1,
    document_id: str | None = None,
) -> dict:
    """An in-memory immunization row shaped exactly like a stored one."""
    normalized = normalize_vaccine(vaccine_name, brand_name)
    return {
        "id": row_id,
        "member_id": "synthetic",
        "document_id": document_id,
        "vaccine_key": normalized["vaccine_key"],
        "vaccine_name": vaccine_name,
        "brand_name": brand_name,
        "antigens_json": json.dumps(normalized["antigens"]),
        "dose_label": dose_label,
        "administered_on": administered_on,
        "due_on": None,
        "status": status,
        "lot_number": None,
        "provider_org": None,
        "notes": None,
        "verified": verified,
    }


def insert_document(db_path, member_id: str, doc_id: str, kind: str = "vaccination_card") -> str:
    """A stored document row without running the ingestion queue."""
    conn = get_connection(db_path)
    try:
        now = "2026-06-05T09:00:00+00:00"
        conn.execute(
            "INSERT INTO documents (id, member_id, kind, title, status, created_at,"
            " updated_at) VALUES (?, ?, ?, 'Synthetic card', 'completed', ?, ?)",
            (doc_id, member_id, kind, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return doc_id


def antigen(status: dict, name: str) -> dict:
    return next(entry for entry in status["antigens"] if entry["antigen"] == name)


def milestone(entry: dict, dose_label: str) -> dict:
    return next(m for m in entry["milestones"] if m["dose_label"] == dose_label)


# ---------------------------------------------------------------------------
# (1) Combo + Indian brand normalizer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,brand,key,antigens",
    [
        ("Hexaxim", None, "hexavalent", ["dtap", "ipv", "hib", "hepb"]),
        ("Infanrix Hexa", None, "hexavalent", ["dtap", "ipv", "hib", "hepb"]),
        ("Pentaxim", None, "pentavalent_ipv", ["dtap", "ipv", "hib"]),
        ("Easyfive", None, "pentavalent_hepb", ["dtap", "hib", "hepb"]),
        ("Priorix-Tetra", None, "mmrv", ["mmr", "varicella"]),
        ("Prevenar 13", None, "pcv", ["pcv"]),
        ("Rotavac", None, "rotavirus", ["rotavirus"]),
        ("Typbar-TCV", None, "typhoid_tcv", ["typhoid_tcv"]),
        ("Havrix", None, "hepa", ["hepa"]),
        ("Varilrix", None, "varicella", ["varicella"]),
        ("Vaxigrip Tetra", None, "influenza", ["influenza"]),
        # Tdap / Td must satisfy BOTH the adolescent/adult Tdap slot and a
        # diphtheria-tetanus booster slot.
        ("Boostrix", None, "tdap", ["tdap", "dtap"]),
        ("Gardasil 9", None, "hpv", ["hpv"]),
        ("Covishield", None, "covid19", ["covid19"]),
        ("Shingrix", None, "shingles", ["shingles"]),
    ],
)
def test_normalizer_resolves_indian_brands(name, brand, key, antigens):
    result = normalize_vaccine(name, brand)
    assert result["vaccine_key"] == key
    assert result["antigens"] == antigens
    assert result["canonical_label"]


def test_normalizer_matches_brand_before_generic_printed_name():
    # "Pentavalent vaccine" alone means the HepB combo; the sticker says otherwise.
    assert normalize_vaccine("Pentavalent vaccine")["vaccine_key"] == "pentavalent_hepb"
    resolved = normalize_vaccine("Pentavalent vaccine", "Pentaxim")
    assert resolved["vaccine_key"] == "pentavalent_ipv"
    assert resolved["antigens"] == ["dtap", "ipv", "hib"]


def test_normalizer_handles_compound_names_and_unknown_vaccines():
    compound = normalize_vaccine("Hep A + Typhoid")
    assert compound["vaccine_key"] is None
    assert compound["antigens"] == ["hepa", "typhoid_tcv"]

    # "DTaP + IPV + Hib" is exactly the pentavalent IPV combo.
    assert normalize_vaccine("DTaP + IPV + Hib")["antigens"] == ["dtap", "ipv", "hib"]

    unknown = normalize_vaccine("Synthetic Unicorn Elixir")
    assert unknown == {"vaccine_key": None, "antigens": [], "canonical_label": None}


def test_parse_antigens_falls_back_to_the_normalizer():
    stored = {
        "vaccine_name": "Hexaxim",
        "brand_name": None,
        "antigens_json": "[]",
    }
    assert parse_antigens(stored) == ["dtap", "ipv", "hib", "hepb"]
    explicit = {"vaccine_name": "Hexaxim", "antigens_json": '["dtap"]'}
    assert parse_antigens(explicit) == ["dtap"]


# ---------------------------------------------------------------------------
# (2) IAP pediatric schedule
# ---------------------------------------------------------------------------


def test_iap_combo_dose_credits_every_antigen():
    member = {"id": "m1", "date_of_birth": "2025-08-05"}  # 16 months on TODAY
    rows = [
        make_row(1, "BCG", "2025-08-06"),
        make_row(2, "OPV", "2025-08-06"),
        make_row(3, "Hexaxim", "2025-09-20"),
        make_row(4, "Hexaxim", "2025-10-18"),
        make_row(5, "Hexaxim", "2025-11-15"),
        make_row(6, "Prevenar 13", "2025-09-20"),
        make_row(7, "Prevenar 13", "2025-10-18"),
        make_row(8, "Prevenar 13", "2025-11-15"),
        make_row(9, "Rotavac", "2025-09-20"),
        make_row(10, "Rotavac", "2025-10-18"),
        make_row(11, "Rotavac", "2025-11-15"),
        make_row(12, "MMR", "2026-05-10"),
        make_row(13, "Typbar-TCV", "2026-02-10"),
        make_row(14, "Havrix", "2026-08-10"),
    ]
    status = evaluate_immunization_schedule(member, rows, schedule="iap", today=TODAY)

    assert status["member_id"] == "m1"
    assert status["schedule"] == "iap"
    assert status["schedule_label"] == "IAP India (Pediatric)"
    assert status["age_group"] == "pediatric"
    assert status["dob_missing"] is False
    assert 15.5 < status["age_months"] < 17.0

    # ONE Hexaxim row credits DTaP, IPV, Hib and HepB simultaneously.
    for name in ("dtap", "ipv", "hib", "hepb"):
        assert antigen(status, name)["completed_doses"] == 3
    assert milestone(antigen(status, "dtap"), "Dose 1 (6w)")["record_id"] == 3
    assert milestone(antigen(status, "ipv"), "Dose 2 (10w)")["record_id"] == 4
    assert milestone(antigen(status, "hib"), "Dose 3 (14w)")["record_id"] == 5

    # 16-18 month boosters are due now; the 4-6 year ones are still upcoming.
    for name in ("dtap", "ipv"):
        assert milestone(antigen(status, name), "Booster 1 (16–18m)")["status"] == "due"
        assert milestone(antigen(status, name), "Booster 2 (4–6y)")["status"] == "upcoming"
    assert milestone(antigen(status, "hib"), "Booster (16–18m)")["status"] == "due"

    # A satisfied 3-dose HepB primary series is never flagged overdue.
    assert antigen(status, "hepb")["status"] == "up_to_date"
    assert antigen(status, "rotavirus")["status"] == "up_to_date"
    assert antigen(status, "typhoid_tcv")["status"] == "up_to_date"

    # Only verified completed rows count; none here are drafts.
    assert status["counts"]["pending_review"] == 0
    assert status["counts"]["total_recorded"] == 14
    assert status["next_due"]
    assert len(status["next_due"]) <= 4
    assert status["other_records"] == []


def test_missed_rotavirus_is_past_window_not_overdue():
    member = {"id": "m2", "date_of_birth": "2020-06-01"}  # 6 years old
    rows = [make_row(1, "BCG", "2020-06-02")]
    status = evaluate_immunization_schedule(member, rows, schedule="iap", today=TODAY)

    rotavirus = antigen(status, "rotavirus")
    assert rotavirus["status"] == "past_window"
    assert all(m["status"] == "past_window" for m in rotavirus["milestones"])
    assert "overdue" not in {m["status"] for m in rotavirus["milestones"]}
    # A past-window antigen is never counted as an overdue one.
    assert status["counts"]["overdue"] >= 1  # other antigens are genuinely overdue
    assert all(item["antigen"] != "rotavirus" for item in status["next_due"])


def test_uip_preset_differs_from_iap():
    member = {"id": "m3", "date_of_birth": "2025-08-05"}
    iap = evaluate_immunization_schedule(member, [], schedule="iap", today=TODAY)
    uip = evaluate_immunization_schedule(member, [], schedule="uip", today=TODAY)

    assert uip["schedule_label"] == "UIP India (National)"
    iap_antigens = {entry["antigen"] for entry in iap["antigens"]}
    uip_antigens = {entry["antigen"] for entry in uip["antigens"]}
    assert iap_antigens - uip_antigens == {
        "typhoid_tcv",
        "hepa",
        "varicella",
        "hpv",
    }
    # UIP adds a second Td at 16 years that IAP does not schedule.
    assert [m["dose_label"] for m in antigen(uip, "tdap")["milestones"]] == [
        "Td (10y)",
        "Td (16y)",
    ]


def test_invalid_schedule_raises():
    with pytest.raises(ValueError):
        evaluate_immunization_schedule({"id": "x"}, [], schedule="bogus", today=TODAY)


def test_birth_year_fallback_and_missing_dob():
    approx = evaluate_immunization_schedule(
        {"id": "m4", "birth_year": 2024}, [], schedule="iap", today=TODAY
    )
    assert approx["dob_missing"] is True
    assert approx["age_group"] == "pediatric"
    assert approx["age_months"] is not None

    unknown = evaluate_immunization_schedule({"id": "m5"}, [], schedule="iap", today=TODAY)
    assert unknown["age_months"] is None
    assert unknown["age_group"] == "unknown"
    assert unknown["dob_missing"] is True
    assert all(entry["status"] == "unknown" for entry in unknown["antigens"])
    assert unknown["next_due"] == []


# ---------------------------------------------------------------------------
# (3) India adult schedule
# ---------------------------------------------------------------------------


def test_adult_flu_and_tdap_windows():
    member = {"id": "a1", "date_of_birth": "1991-03-14"}  # 35 years old
    rows = [
        make_row(1, "Vaxigrip Tetra", "2026-02-01"),  # ~10 months ago
        make_row(2, "Boostrix", "2014-05-01"),  # > 10 years ago
    ]
    status = evaluate_immunization_schedule(member, rows, schedule="iap", today=TODAY)

    assert status["age_group"] == "adult"
    assert status["schedule_label"] == "India Adult Immunization"

    flu = antigen(status, "influenza")
    assert flu["recurring"] is True
    assert flu["status"] == "up_to_date"

    tdap = antigen(status, "tdap")
    assert tdap["recurring"] is True
    assert tdap["status"] == "overdue"

    # HepB is a 3-dose adult series; nothing recorded yet.
    assert antigen(status, "hepb")["expected_doses"] == 3
    assert antigen(status, "hepb")["status"] == "due"

    # 50+ only antigens stay out of a 35-year-old's schedule.
    assert "shingles" not in {entry["antigen"] for entry in status["antigens"]}
    assert "pneumococcal_adult" not in {entry["antigen"] for entry in status["antigens"]}


def test_adult_fifty_plus_includes_shingles_and_pneumococcal():
    member = {"id": "a2", "date_of_birth": "1971-05-05"}  # 55 years old
    status = evaluate_immunization_schedule(member, [], schedule="iap", today=TODAY)
    names = {entry["antigen"] for entry in status["antigens"]}
    assert {"shingles", "pneumococcal_adult"} <= names
    assert antigen(status, "shingles")["expected_doses"] == 2
    assert antigen(status, "pneumococcal_adult")["expected_doses"] == 1


def test_adult_tdap_due_soon_inside_the_ten_year_window():
    member = {"id": "a3", "date_of_birth": "1991-03-14"}
    # 10 years minus ~45 days -> due soon, not yet overdue.
    rows = [make_row(1, "Boostrix", "2016-12-25")]
    status = evaluate_immunization_schedule(member, rows, schedule="iap", today=TODAY)
    assert antigen(status, "tdap")["status"] == "due_soon"


# ---------------------------------------------------------------------------
# (4) Verification gate
# ---------------------------------------------------------------------------


def test_unverified_rows_never_count_until_confirmed(auth_client):
    member_id = create_member(auth_client, date_of_birth="2025-08-05")
    created = auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={
            "vaccine_name": "Hexaxim",
            "brand_name": "Hexaxim",
            "dose_label": "Dose 1",
            "administered_on": "2025-09-20",
            "verified": False,
        },
    )
    assert created.status_code == 201, created.text
    imm_id = created.json()["id"]

    status = auth_client.get(
        f"/api/members/{member_id}/immunizations/status"
    ).json()
    assert status["counts"]["pending_review"] == 1
    assert status["counts"]["total_recorded"] == 1
    assert antigen(status, "dtap")["completed_doses"] == 0
    assert milestone(antigen(status, "dtap"), "Dose 1 (6w)")["status"] != "completed"
    # The draft is still visible for review.
    assert antigen(status, "dtap")["records"][0]["verified"] is False

    confirmed = auth_client.patch(
        f"/api/members/{member_id}/immunizations/{imm_id}", json={"verified": True}
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["verified"] is True

    status = auth_client.get(f"/api/members/{member_id}/immunizations/status").json()
    assert status["counts"]["pending_review"] == 0
    assert antigen(status, "dtap")["completed_doses"] == 1
    assert milestone(antigen(status, "dtap"), "Dose 1 (6w)")["status"] == "completed"


def test_scheduled_skipped_and_contraindicated_rows_are_visible_not_credited():
    member = {"id": "m6", "date_of_birth": "2025-01-01"}
    rows = [
        make_row(1, "MMR", "2026-02-02", status="skipped"),
        make_row(2, "Varilrix", "2026-02-02", status="contraindicated"),
        make_row(3, "Prevenar 13", None, status="scheduled"),
    ]
    status = evaluate_immunization_schedule(member, rows, schedule="iap", today=TODAY)
    mmr = antigen(status, "mmr")
    assert mmr["completed_doses"] == 0
    assert [r["status"] for r in mmr["records"]] == ["skipped"]
    assert antigen(status, "varicella")["completed_doses"] == 0
    assert antigen(status, "pcv")["completed_doses"] == 0


# ---------------------------------------------------------------------------
# (5) CRUD + strict member scoping
# ---------------------------------------------------------------------------


def test_immunization_crud_round_trip(auth_client):
    member_id = create_member(auth_client, date_of_birth="2025-08-05")

    created = auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={
            "vaccine_name": "Hexaxim",
            "brand_name": "Hexaxim",
            "dose_label": "Dose 1",
            "administered_on": "2025-09-20",
            "lot_number": "SYN-001",
            "provider_org": "Synthetic Clinic",
            "notes": "synthetic note",
        },
    )
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["vaccine_key"] == "hexavalent"
    assert row["antigens"] == ["dtap", "ipv", "hib", "hepb"]
    assert "antigens_json" not in row
    assert row["status"] == "completed"
    assert row["verified"] is True

    # Newest first by effective date.
    auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={"vaccine_name": "BCG", "administered_on": "2025-08-06"},
    )
    listed = auth_client.get(f"/api/members/{member_id}/immunizations").json()
    assert [r["vaccine_name"] for r in listed] == ["Hexaxim", "BCG"]
    assert all("antigens_json" not in r for r in listed)

    patched = auth_client.patch(
        f"/api/members/{member_id}/immunizations/{row['id']}",
        json={"vaccine_name": "Pentaxim", "brand_name": None},
    )
    assert patched.status_code == 200, patched.text
    # A renamed vaccine re-resolves its antigens automatically.
    assert patched.json()["vaccine_key"] == "pentavalent_ipv"
    assert patched.json()["antigens"] == ["dtap", "ipv", "hib"]

    # An explicit antigen list is respected verbatim.
    explicit = auth_client.patch(
        f"/api/members/{member_id}/immunizations/{row['id']}",
        json={"antigens": ["dtap", "IPV", "dtap"]},
    )
    assert explicit.json()["antigens"] == ["dtap", "ipv"]

    deleted = auth_client.delete(
        f"/api/members/{member_id}/immunizations/{row['id']}"
    )
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": row["id"]}
    assert auth_client.delete(
        f"/api/members/{member_id}/immunizations/{row['id']}"
    ).status_code == 404


def test_immunization_validation(auth_client):
    member_id = create_member(auth_client)
    url = f"/api/members/{member_id}/immunizations"

    assert auth_client.post(url, json={"vaccine_name": "  "}).status_code == 400
    assert auth_client.post(
        url, json={"vaccine_name": "BCG", "status": "bogus"}
    ).status_code == 400
    assert auth_client.post(
        url, json={"vaccine_name": "BCG", "administered_on": "20-09-2025"}
    ).status_code == 400
    assert auth_client.post(
        url, json={"vaccine_name": "BCG", "due_on": "2026-02-30"}
    ).status_code == 400
    assert auth_client.get(
        f"/api/members/{member_id}/immunizations/status?schedule=bogus"
    ).status_code == 400
    assert auth_client.get(
        f"/api/members/{member_id}/immunizations/status?schedule=uip"
    ).status_code == 200


def test_immunization_member_isolation_and_auth(client, auth_client, settings):
    owner = create_member(auth_client, "Synthetic Owner")
    other = create_member(auth_client, "Synthetic Other")

    created = auth_client.post(
        f"/api/members/{owner}/immunizations",
        json={"vaccine_name": "Hexaxim", "administered_on": "2025-09-20"},
    )
    assert created.status_code == 201
    imm_id = created.json()["id"]

    # Another member's row reads as absent — 404, never 403.
    assert auth_client.get(f"/api/members/{other}/immunizations").json() == []
    assert auth_client.patch(
        f"/api/members/{other}/immunizations/{imm_id}", json={"notes": "x"}
    ).status_code == 404
    assert auth_client.delete(
        f"/api/members/{other}/immunizations/{imm_id}"
    ).status_code == 404
    assert (
        auth_client.get(f"/api/members/{other}/immunizations/status").json()["counts"][
            "total_recorded"
        ]
        == 0
    )
    # Unknown members read as 404 too.
    assert auth_client.get("/api/members/ghost/immunizations").status_code == 404
    assert auth_client.post(
        "/api/members/ghost/immunizations", json={"vaccine_name": "BCG"}
    ).status_code == 404

    # A document owned by another member can never be linked.
    foreign_doc = insert_document(settings.db_path, other, "doc-foreign")
    refused = auth_client.post(
        f"/api/members/{owner}/immunizations",
        json={"vaccine_name": "BCG", "document_id": foreign_doc},
    )
    assert refused.status_code == 404
    assert (
        auth_client.get(f"/api/members/{owner}/immunizations").json()[0]["document_id"]
        is None
    )

    # Without the session cookie every immunization route is 401.
    client.cookies.clear()
    assert client.get(f"/api/members/{owner}/immunizations").status_code == 401
    assert client.get(f"/api/members/{owner}/immunizations/status").status_code == 401
    assert client.post(
        f"/api/members/{owner}/immunizations", json={"vaccine_name": "BCG"}
    ).status_code == 401
    assert client.delete(
        f"/api/members/{owner}/immunizations/{imm_id}"
    ).status_code == 401


# ---------------------------------------------------------------------------
# (6) Vaccination-card extraction + re-extraction
# ---------------------------------------------------------------------------


def test_extraction_persists_normalized_unverified_immunizations(
    auth_mock_client, settings
):
    member_id = create_member(auth_mock_client, "Synthetic Child", date_of_birth="2025-08-05")
    doc_id = upload_pdf(
        auth_mock_client,
        member_id,
        ["Synthetic vaccination card page one."],
        kind="vaccination_card",
    )
    wait_completed(auth_mock_client, member_id, doc_id)

    rows = auth_mock_client.get(f"/api/members/{member_id}/immunizations").json()
    by_name = {row["vaccine_name"].lower(): row for row in rows}
    # De-duplicated on (name, date, dose label).
    assert len(rows) == 3
    assert set(by_name) == {"hexaxim", "bcg", "mmr"}

    hexaxim = by_name["hexaxim"]
    assert hexaxim["vaccine_key"] == "hexavalent"
    assert hexaxim["antigens"] == ["dtap", "ipv", "hib", "hepb"]
    assert hexaxim["administered_on"] == "2025-09-20"  # DD/MM/YYYY parsed
    assert hexaxim["status"] == "completed"
    assert hexaxim["verified"] is False  # AI drafts need review
    assert hexaxim["document_id"] == doc_id
    assert hexaxim["lot_number"] == "SYN-001"

    mmr = by_name["mmr"]
    assert mmr["status"] == "scheduled"  # only a future due date was printed
    assert mmr["administered_on"] is None
    assert mmr["due_on"] == "2027-05-05"

    status = auth_mock_client.get(
        f"/api/members/{member_id}/immunizations/status"
    ).json()
    assert status["counts"]["pending_review"] == 3
    assert antigen(status, "dtap")["completed_doses"] == 0

    # A second upload of the same card must not spam the profile.
    doc2 = upload_pdf(
        auth_mock_client,
        member_id,
        ["Synthetic vaccination card page two."],
        kind="vaccination_card",
    )
    wait_completed(auth_mock_client, member_id, doc2)
    assert len(auth_mock_client.get(f"/api/members/{member_id}/immunizations").json()) == 3


def test_reextract_replaces_drafts_and_keeps_confirmed_rows(auth_mock_client):
    member_id = create_member(auth_mock_client, "Synthetic Child", date_of_birth="2025-08-05")
    doc_id = upload_pdf(
        auth_mock_client,
        member_id,
        ["Synthetic vaccination card page one."],
        kind="vaccination_card",
    )
    wait_completed(auth_mock_client, member_id, doc_id)

    rows = auth_mock_client.get(f"/api/members/{member_id}/immunizations").json()
    hexaxim = next(r for r in rows if r["vaccine_name"].lower() == "hexaxim")
    confirmed = auth_mock_client.patch(
        f"/api/members/{member_id}/immunizations/{hexaxim['id']}",
        json={"verified": True},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["verified"] is True

    resp = auth_mock_client.post(
        f"/api/members/{member_id}/documents/{doc_id}/reextract"
    )
    assert resp.status_code == 200, resp.text
    wait_completed(auth_mock_client, member_id, doc_id)

    after = auth_mock_client.get(f"/api/members/{member_id}/immunizations").json()
    # The confirmed row survived; unverified drafts were replaced, not doubled.
    assert len(after) == 3
    survivor = next(r for r in after if r["id"] == hexaxim["id"])
    assert survivor["verified"] is True


def test_vaccination_card_image_uses_structured_extraction(mock_app, passphrase):
    """A photographed vaccination card must not fall back to the scan walkthrough."""
    from PIL import Image
    import io

    image = Image.new("RGB", (240, 240), "white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    with TestClient(mock_app) as client:
        client.post("/api/auth/login", json={"passphrase": passphrase})
        member_id = create_member(client, "Synthetic Child", date_of_birth="2025-08-05")
        resp = client.post(
            f"/api/members/{member_id}/documents",
            files={"file": ("card.png", buffer.getvalue(), "image/png")},
            data={"kind": "vaccination_card"},
        )
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        wait_completed(client, member_id, doc_id)
        rows = client.get(f"/api/members/{member_id}/immunizations").json()
        assert {r["vaccine_name"].lower() for r in rows} == {"hexaxim", "bcg", "mmr"}


# ---------------------------------------------------------------------------
# (7) Timeline / chat tool / brief integration
# ---------------------------------------------------------------------------


def test_timeline_emits_immunization_events(auth_client):
    member_id = create_member(auth_client, "Synthetic Child", date_of_birth="2025-08-05")
    created = auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={
            "vaccine_name": "Hexaxim",
            "brand_name": "Hexaxim",
            "dose_label": "Dose 1",
            "administered_on": "2025-09-20",
            "lot_number": "SYN-001",
            "provider_org": "Synthetic Clinic",
        },
    )
    imm_id = created.json()["id"]

    body = auth_client.get(f"/api/members/{member_id}/timeline").json()
    assert body["counts_by_type"]["immunization"] == 1
    event = next(e for e in body["events"] if e["id"] == f"immunization:{imm_id}")
    assert event["event_type"] == "immunization"
    assert event["event_date"] == "2025-09-20"
    assert event["title"] == "Hexaxim"
    assert event["subtitle"] == "Hexaxim · Dose 1 · Synthetic Clinic"
    assert event["status"] == "completed"
    assert event["verified"] is True
    assert event["link"] == {
        "route": "profile",
        "doc_id": None,
        "scenario_id": None,
        "tab": "vaccinations",
        "item_id": imm_id,
    }
    assert event["meta"]["antigens"] == ["dtap", "ipv", "hib", "hepb"]
    assert event["meta"]["vaccine_key"] == "hexavalent"
    assert event["meta"]["lot_number"] == "SYN-001"

    only = auth_client.get(
        f"/api/members/{member_id}/timeline?types=immunization"
    ).json()
    assert [e["id"] for e in only["events"]] == [f"immunization:{imm_id}"]
    assert auth_client.get(
        f"/api/members/{member_id}/timeline?types=bogus"
    ).status_code == 400


def test_chat_tool_and_brief_include_immunizations(auth_client, settings):
    member_id = create_member(auth_client, "Synthetic Child", date_of_birth="2025-08-05")
    auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={"vaccine_name": "Hexaxim", "administered_on": "2025-09-20"},
    )
    auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={"vaccine_name": "BCG", "administered_on": "2025-08-06", "verified": False},
    )

    result = dispatch_server_bound_tool(
        "query_member_records",
        {"category": "all"},
        bound_member_id=member_id,
        db_path=settings.db_path,
    )
    data = result["data"]
    assert data["counts"]["immunizations"] == 2
    assert {row["vaccine_name"] for row in data["immunizations"]} == {"Hexaxim", "BCG"}
    assert data["immunizations"][0]["antigens"]
    assert "antigens_json" not in data["immunizations"][0]
    assert data["vaccination_status"]["schedule"] == "iap"
    assert data["vaccination_status"]["counts"]["pending_review"] == 1

    only = dispatch_server_bound_tool(
        "query_member_records",
        {"category": "immunizations"},
        bound_member_id=member_id,
        db_path=settings.db_path,
    )
    assert len(only["data"]["immunizations"]) == 2

    conn = get_connection(settings.db_path)
    try:
        brief = build_member_brief(conn, member_id)
    finally:
        conn.close()
    # Only verified rows reach the printable brief.
    assert [row["vaccine_name"] for row in brief["immunizations"]] == ["Hexaxim"]
    assert brief["vaccination_status"]["counts"]["pending_review"] == 1
    assert "next_due" in brief["vaccination_status"]


def test_tool_schemas_never_expose_a_member_id():
    blob = json.dumps(TOOL_SCHEMAS)
    assert "member_id" not in blob
    tool = next(
        t for t in TOOL_SCHEMAS if t["function"]["name"] == "query_member_records"
    )
    enum = tool["function"]["parameters"]["properties"]["category"]["enum"]
    assert "immunizations" in enum
    # A smuggled identity argument stays structurally ignored.
    assert "member_id" not in json.dumps(tool["function"]["parameters"])


# ---------------------------------------------------------------------------
# (8) FHIR export
# ---------------------------------------------------------------------------


def test_fhir_bundle_includes_document_immunizations(auth_client, settings):
    member_id = create_member(auth_client, "Synthetic Child", date_of_birth="2025-08-05")
    doc_id = insert_document(settings.db_path, member_id, "doc-fhir")

    linked = auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={
            "vaccine_name": "Hexaxim",
            "administered_on": "2025-09-20",
            "lot_number": "SYN-001",
            "document_id": doc_id,
        },
    )
    assert linked.status_code == 201, linked.text
    # An unlinked dose must not leak into this document's bundle.
    auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={"vaccine_name": "BCG", "administered_on": "2025-08-06"},
    )

    bundle = auth_client.get(
        f"/api/members/{member_id}/documents/{doc_id}/fhir"
    ).json()
    assert bundle["resourceType"] == "Bundle"
    immunizations = [
        entry["resource"]
        for entry in bundle["entry"]
        if entry["resource"]["resourceType"] == "Immunization"
    ]
    assert len(immunizations) == 1
    resource = immunizations[0]
    assert resource["status"] == "completed"
    assert resource["vaccineCode"]["text"] == "Hexaxim"
    assert resource["occurrenceDateTime"] == "2025-09-20"
    assert resource["lotNumber"] == "SYN-001"
    patient = next(
        entry["resource"]
        for entry in bundle["entry"]
        if entry["resource"]["resourceType"] == "Patient"
    )
    assert resource["patient"]["reference"].startswith("urn:uuid:")
    assert patient["id"] in resource["patient"]["reference"]

    # A skipped dose exports as not-done.
    skipped = auth_client.post(
        f"/api/members/{member_id}/immunizations",
        json={
            "vaccine_name": "MMR",
            "administered_on": "2026-02-02",
            "status": "skipped",
            "document_id": doc_id,
        },
    )
    assert skipped.status_code == 201
    bundle = auth_client.get(
        f"/api/members/{member_id}/documents/{doc_id}/fhir"
    ).json()
    statuses = {
        entry["resource"]["vaccineCode"]["text"]: entry["resource"]["status"]
        for entry in bundle["entry"]
        if entry["resource"]["resourceType"] == "Immunization"
    }
    assert statuses == {"Hexaxim": "completed", "MMR": "not-done"}


def test_schema_creates_immunizations_table(client, settings):
    conn = sqlite3.connect(settings.db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "immunizations" in tables
        columns = {row[1] for row in conn.execute("PRAGMA table_info(immunizations)")}
        assert {
            "member_id",
            "document_id",
            "vaccine_key",
            "vaccine_name",
            "brand_name",
            "antigens_json",
            "dose_label",
            "administered_on",
            "due_on",
            "status",
            "lot_number",
            "provider_org",
            "notes",
            "verified",
        } <= columns
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND tbl_name = 'immunizations'"
            )
        }
        assert "idx_immunizations_member_id" in indexes
        assert "idx_immunizations_member_date" in indexes
    finally:
        conn.close()
