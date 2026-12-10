"""P5 gate: clinical episodes / scenarios (scenarios + scenario_documents).

Covers scenario CRUD (ordering, partial PATCH, document_count), validation
(blank title / invalid status), attach & detach with ``scenario_ids`` echoed on
the document list / detail / PATCH payloads, ``?scenario_id=`` filtering,
upload-time grouping (cross-member ids ignored), FK cascade behaviour, and
strict member isolation (404, never 403) plus the unauthenticated 401.

100% synthetic & offline: the ingestion worker never drains its queue here
(``_drain_queue`` is a no-op), so no LLM is contacted and uploads stay queued.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from backend.db import SCENARIO_STATUSES
from backend.ingestion import IngestionWorker


@pytest.fixture(autouse=True)
def no_background_ingestion(monkeypatch):
    """Keep jobs queued: P5 asserts on grouping state only, never on extraction."""

    async def _noop(self):
        return None

    monkeypatch.setattr(IngestionWorker, "_drain_queue", _noop)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def create_member(client: TestClient, name: str) -> str:
    resp = client.post(
        "/api/members",
        json={"name": name, "sex_at_birth": "female", "birth_year": 1982},
    )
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


def upload_ok(client: TestClient, member_id: str, filename: str, **form) -> dict:
    data = synthetic_pdf([f"Synthetic panel {filename}"])
    resp = client.post(
        f"/api/members/{member_id}/documents",
        files={"file": (filename, data)},
        data=form or None,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["document"]


def create_scenario(client: TestClient, member_id: str, title: str, **body) -> dict:
    resp = client.post(
        f"/api/members/{member_id}/scenarios", json={"title": title, **body}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def list_scenarios(client: TestClient, member_id: str) -> list[dict]:
    resp = client.get(f"/api/members/{member_id}/scenarios")
    assert resp.status_code == 200, resp.text
    return resp.json()


def attach(client: TestClient, member_id: str, scenario_id: int, doc_id: str):
    return client.post(
        f"/api/members/{member_id}/scenarios/{scenario_id}/documents/{doc_id}"
    )


def detach(client: TestClient, member_id: str, scenario_id: int, doc_id: str):
    return client.delete(
        f"/api/members/{member_id}/scenarios/{scenario_id}/documents/{doc_id}"
    )


def doc_scenario_ids(client: TestClient, member_id: str, doc_id: str) -> list[int]:
    resp = client.get(f"/api/members/{member_id}/documents/{doc_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()["document"]["scenario_ids"]


def attachment_count(db_path: Path, scenario_id: int) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM scenario_documents WHERE scenario_id = ?", (scenario_id,)
        ).fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (1) Schema + closed vocabulary
# ---------------------------------------------------------------------------


def test_schema_has_scenario_tables_indexes_and_statuses(settings):
    from backend.db import init_db

    init_db(settings.db_path)
    conn = sqlite3.connect(settings.db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
    finally:
        conn.close()
    assert {"scenarios", "scenario_documents"} <= tables
    assert "idx_scenarios_member_id" in indexes
    assert "idx_scenario_documents_document_id" in indexes
    assert SCENARIO_STATUSES == ("active", "monitoring", "resolved", "archived")


# ---------------------------------------------------------------------------
# (2) CRUD
# ---------------------------------------------------------------------------


def test_create_scenario_defaults_and_list_shape(auth_client):
    member_id = create_member(auth_client, "Synthetic Episode Owner")
    created = create_scenario(auth_client, member_id, "Thyroid workup 2026")

    assert created["member_id"] == member_id
    assert created["title"] == "Thyroid workup 2026"
    assert created["status"] == "active"
    assert created["description"] is None
    assert created["started_on"] is None
    assert created["ended_on"] is None
    assert created["color"] is None
    assert created["document_count"] == 0
    assert isinstance(created["id"], int)
    assert created["created_at"] and created["updated_at"]

    assert list_scenarios(auth_client, member_id) == [created]


def test_create_scenario_persists_every_field(auth_client):
    member_id = create_member(auth_client, "Synthetic Full Episode")
    created = create_scenario(
        auth_client,
        member_id,
        "  Knee surgery follow-up  ",
        description="  Post-op physio  ",
        started_on="2026-02-01",
        ended_on="2026-04-30",
        status="monitoring",
        color="#5b7fa6",
    )
    assert created["title"] == "Knee surgery follow-up"
    assert created["description"] == "Post-op physio"
    assert created["started_on"] == "2026-02-01"
    assert created["ended_on"] == "2026-04-30"
    assert created["status"] == "monitoring"
    assert created["color"] == "#5b7fa6"


def test_scenario_list_orders_by_status_then_recency(auth_client):
    member_id = create_member(auth_client, "Synthetic Ordering")
    archived = create_scenario(
        auth_client, member_id, "Archived episode", status="archived", started_on="2026-01-01"
    )
    resolved = create_scenario(
        auth_client, member_id, "Resolved episode", status="resolved", started_on="2026-05-01"
    )
    monitoring = create_scenario(
        auth_client, member_id, "Monitoring episode", status="monitoring", started_on="2026-03-01"
    )
    active_old = create_scenario(
        auth_client, member_id, "Active older", status="active", started_on="2026-02-01"
    )
    active_new = create_scenario(
        auth_client, member_id, "Active newer", status="active", started_on="2026-06-01"
    )
    # Same status + same started_on → newest row (highest id) first.
    tie_first = create_scenario(
        auth_client, member_id, "Tie one", status="active", started_on="2026-04-01"
    )
    tie_second = create_scenario(
        auth_client, member_id, "Tie two", status="active", started_on="2026-04-01"
    )

    ids = [s["id"] for s in list_scenarios(auth_client, member_id)]
    assert ids == [
        active_new["id"],
        tie_second["id"],
        tie_first["id"],
        active_old["id"],
        monitoring["id"],
        resolved["id"],
        archived["id"],
    ]


def test_patch_scenario_is_partial_and_keeps_document_count(auth_client):
    member_id = create_member(auth_client, "Synthetic Patcher")
    doc = upload_ok(auth_client, member_id, "patch.pdf")
    scenario = create_scenario(
        auth_client,
        member_id,
        "Initial title",
        description="Initial description",
        started_on="2026-01-05",
        color="#5f8f76",
    )
    assert attach(auth_client, member_id, scenario["id"], doc["id"]).status_code == 200

    resp = auth_client.patch(
        f"/api/members/{member_id}/scenarios/{scenario['id']}",
        json={
            "title": "  Renamed episode ",
            "status": "resolved",
            "ended_on": "2026-03-09",
        },
    )
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["title"] == "Renamed episode"
    assert updated["status"] == "resolved"
    assert updated["ended_on"] == "2026-03-09"
    # Untouched fields survive, and the attachment count is still honest.
    assert updated["description"] == "Initial description"
    assert updated["started_on"] == "2026-01-05"
    assert updated["color"] == "#5f8f76"
    assert updated["document_count"] == 1

    # An empty patch changes nothing (exclude_unset).
    resp = auth_client.patch(
        f"/api/members/{member_id}/scenarios/{scenario['id']}", json={}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == updated


def test_patch_scenario_can_clear_optional_fields(auth_client):
    member_id = create_member(auth_client, "Synthetic Clearer")
    scenario = create_scenario(
        auth_client,
        member_id,
        "Clearable",
        description="temporary",
        started_on="2026-01-05",
        ended_on="2026-02-05",
        color="#c08552",
    )
    resp = auth_client.patch(
        f"/api/members/{member_id}/scenarios/{scenario['id']}",
        json={"description": None, "started_on": "", "ended_on": None, "color": "  "},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["description"] is None
    assert body["started_on"] is None
    assert body["ended_on"] is None
    assert body["color"] is None
    assert body["title"] == "Clearable"


def test_delete_scenario_leaves_documents_intact(auth_client, settings):
    member_id = create_member(auth_client, "Synthetic Deleter")
    doc = upload_ok(auth_client, member_id, "keep-me.pdf")
    scenario = create_scenario(auth_client, member_id, "Doomed episode")
    assert attach(auth_client, member_id, scenario["id"], doc["id"]).status_code == 200
    assert attachment_count(settings.db_path, scenario["id"]) == 1

    resp = auth_client.delete(
        f"/api/members/{member_id}/scenarios/{scenario['id']}"
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"deleted": True, "id": scenario["id"]}

    assert list_scenarios(auth_client, member_id) == []
    # FK cascade cleaned the join rows…
    assert attachment_count(settings.db_path, scenario["id"]) == 0
    # …and the document itself is untouched.
    listing = auth_client.get(f"/api/members/{member_id}/documents")
    assert listing.status_code == 200, listing.text
    rows = listing.json()
    assert [r["id"] for r in rows] == [doc["id"]]
    assert rows[0]["scenario_ids"] == []
    assert auth_client.get(
        f"/api/members/{member_id}/documents/{doc['id']}"
    ).status_code == 200


def test_delete_scenario_twice_is_404(auth_client):
    member_id = create_member(auth_client, "Synthetic Double Delete")
    scenario = create_scenario(auth_client, member_id, "One shot")
    assert auth_client.delete(
        f"/api/members/{member_id}/scenarios/{scenario['id']}"
    ).status_code == 200
    assert auth_client.delete(
        f"/api/members/{member_id}/scenarios/{scenario['id']}"
    ).status_code == 404


# ---------------------------------------------------------------------------
# (3) Validation
# ---------------------------------------------------------------------------


def test_blank_title_is_rejected(auth_client):
    member_id = create_member(auth_client, "Synthetic Blank Title")
    for body in ({"title": ""}, {"title": "   "}, {}):
        resp = auth_client.post(f"/api/members/{member_id}/scenarios", json=body)
        assert resp.status_code == 400, (body, resp.text)

    scenario = create_scenario(auth_client, member_id, "Valid title")
    for title in ("", "   "):
        resp = auth_client.patch(
            f"/api/members/{member_id}/scenarios/{scenario['id']}", json={"title": title}
        )
        assert resp.status_code == 400, (title, resp.text)
    # The rejected patch never mutated the row.
    assert list_scenarios(auth_client, member_id)[0]["title"] == "Valid title"


def test_invalid_status_is_rejected(auth_client):
    member_id = create_member(auth_client, "Synthetic Bad Status")
    for status in ("bogus", "", "   "):
        resp = auth_client.post(
            f"/api/members/{member_id}/scenarios",
            json={"title": "Episode", "status": status},
        )
        assert resp.status_code == 400, (status, resp.text)

    # An omitted or explicitly null status on create falls back to 'active'.
    for body in ({"title": "Episode"}, {"title": "Episode", "status": None}):
        resp = auth_client.post(f"/api/members/{member_id}/scenarios", json=body)
        assert resp.status_code == 201, (body, resp.text)
        assert resp.json()["status"] == "active"

    scenario = create_scenario(auth_client, member_id, "Episode")
    for status in ("bogus", "", None):
        resp = auth_client.patch(
            f"/api/members/{member_id}/scenarios/{scenario['id']}",
            json={"status": status},
        )
        assert resp.status_code == 400, (status, resp.text)
    assert list_scenarios(auth_client, member_id)[0]["status"] == "active"


def test_every_declared_status_is_accepted(auth_client):
    member_id = create_member(auth_client, "Synthetic Vocabulary")
    for status in SCENARIO_STATUSES:
        created = create_scenario(auth_client, member_id, f"Episode {status}", status=status)
        assert created["status"] == status
    assert len(list_scenarios(auth_client, member_id)) == len(SCENARIO_STATUSES)


# ---------------------------------------------------------------------------
# (4) Attach / detach + scenario_ids on document payloads
# ---------------------------------------------------------------------------


def test_attach_detach_and_scenario_ids_on_every_document_payload(auth_client):
    member_id = create_member(auth_client, "Synthetic Grouping")
    doc_one = upload_ok(auth_client, member_id, "one.pdf")
    doc_two = upload_ok(auth_client, member_id, "two.pdf")
    first = create_scenario(auth_client, member_id, "Episode one")
    second = create_scenario(auth_client, member_id, "Episode two")

    resp = attach(auth_client, member_id, first["id"], doc_one["id"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "attached": True,
        "scenario_id": first["id"],
        "document_id": doc_one["id"],
    }
    assert attach(auth_client, member_id, second["id"], doc_one["id"]).status_code == 200
    assert attach(auth_client, member_id, first["id"], doc_two["id"]).status_code == 200
    # Idempotent: re-attaching is a 200 and never double-counts.
    assert attach(auth_client, member_id, first["id"], doc_one["id"]).status_code == 200

    counts = {s["id"]: s["document_count"] for s in list_scenarios(auth_client, member_id)}
    assert counts == {first["id"]: 2, second["id"]: 1}

    # Document list
    listing = auth_client.get(f"/api/members/{member_id}/documents")
    assert listing.status_code == 200, listing.text
    by_id = {row["id"]: row for row in listing.json()}
    assert by_id[doc_one["id"]]["scenario_ids"] == sorted([first["id"], second["id"]])
    assert by_id[doc_two["id"]]["scenario_ids"] == [first["id"]]

    # Document detail
    assert doc_scenario_ids(auth_client, member_id, doc_one["id"]) == sorted(
        [first["id"], second["id"]]
    )
    assert doc_scenario_ids(auth_client, member_id, doc_two["id"]) == [first["id"]]

    # Document PATCH
    resp = auth_client.patch(
        f"/api/members/{member_id}/documents/{doc_one['id']}",
        json={"title": "Renamed report"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["scenario_ids"] == sorted([first["id"], second["id"]])

    # Detach
    resp = detach(auth_client, member_id, second["id"], doc_one["id"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "detached": True,
        "scenario_id": second["id"],
        "document_id": doc_one["id"],
    }
    assert doc_scenario_ids(auth_client, member_id, doc_one["id"]) == [first["id"]]
    # Detaching twice is a no-op 200, and the document survives.
    assert detach(auth_client, member_id, second["id"], doc_one["id"]).status_code == 200
    assert doc_scenario_ids(auth_client, member_id, doc_one["id"]) == [first["id"]]

    counts = {s["id"]: s["document_count"] for s in list_scenarios(auth_client, member_id)}
    assert counts == {first["id"]: 2, second["id"]: 0}


def test_document_list_scenario_filter(auth_client):
    member_id = create_member(auth_client, "Synthetic Filter")
    other_id = create_member(auth_client, "Synthetic Filter Other")
    grouped = upload_ok(auth_client, member_id, "grouped.pdf")
    loose = upload_ok(auth_client, member_id, "loose.pdf")
    episode = create_scenario(auth_client, member_id, "Grouped episode")
    empty = create_scenario(auth_client, member_id, "Empty episode")
    foreign = create_scenario(auth_client, other_id, "Foreign episode")
    assert attach(auth_client, member_id, episode["id"], grouped["id"]).status_code == 200

    resp = auth_client.get(
        f"/api/members/{member_id}/documents", params={"scenario_id": episode["id"]}
    )
    assert resp.status_code == 200, resp.text
    assert [row["id"] for row in resp.json()] == [grouped["id"]]

    # Owned episode with nothing attached → empty list, not an error.
    resp = auth_client.get(
        f"/api/members/{member_id}/documents", params={"scenario_id": empty["id"]}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == []

    # Another member's episode and an unknown id are both 404.
    for scenario_id in (foreign["id"], 999999):
        resp = auth_client.get(
            f"/api/members/{member_id}/documents", params={"scenario_id": scenario_id}
        )
        assert resp.status_code == 404, (scenario_id, resp.text)

    # The unfiltered list still carries both documents.
    resp = auth_client.get(f"/api/members/{member_id}/documents")
    assert resp.status_code == 200, resp.text
    assert {row["id"] for row in resp.json()} == {grouped["id"], loose["id"]}


def test_deleting_a_document_drops_its_attachments(auth_client, settings):
    member_id = create_member(auth_client, "Synthetic Cascade")
    doc = upload_ok(auth_client, member_id, "cascade.pdf")
    episode = create_scenario(auth_client, member_id, "Cascade episode")
    assert attach(auth_client, member_id, episode["id"], doc["id"]).status_code == 200

    assert auth_client.delete(
        f"/api/members/{member_id}/documents/{doc['id']}"
    ).status_code == 200

    assert attachment_count(settings.db_path, episode["id"]) == 0
    assert list_scenarios(auth_client, member_id)[0]["document_count"] == 0


# ---------------------------------------------------------------------------
# (5) Upload-time grouping
# ---------------------------------------------------------------------------


def test_upload_attaches_member_scenarios_and_ignores_foreign_ids(
    auth_client, settings
):
    member_id = create_member(auth_client, "Synthetic Uploader")
    other_id = create_member(auth_client, "Synthetic Uploader Other")
    mine = create_scenario(auth_client, member_id, "My episode")
    also_mine = create_scenario(auth_client, member_id, "My second episode")
    foreign = create_scenario(auth_client, other_id, "Someone else's episode")

    doc = upload_ok(
        auth_client,
        member_id,
        "grouped-upload.pdf",
        scenario_ids=f"{mine['id']},{foreign['id']},999999,not-an-int, {also_mine['id']} ",
    )

    assert doc_scenario_ids(auth_client, member_id, doc["id"]) == sorted(
        [mine["id"], also_mine["id"]]
    )
    counts = {s["id"]: s["document_count"] for s in list_scenarios(auth_client, member_id)}
    assert counts == {mine["id"]: 1, also_mine["id"]: 1}
    # The foreign episode never gained a row.
    assert attachment_count(settings.db_path, foreign["id"]) == 0
    assert list_scenarios(auth_client, other_id)[0]["document_count"] == 0


def test_upload_without_scenario_ids_groups_nothing(auth_client):
    member_id = create_member(auth_client, "Synthetic Plain Upload")
    episode = create_scenario(auth_client, member_id, "Untouched episode")
    doc = upload_ok(auth_client, member_id, "plain.pdf")
    assert doc_scenario_ids(auth_client, member_id, doc["id"]) == []
    assert list_scenarios(auth_client, member_id)[0]["document_count"] == 0
    assert episode["document_count"] == 0


# ---------------------------------------------------------------------------
# (6) Member isolation
# ---------------------------------------------------------------------------


def test_cross_member_scenario_access_is_404(auth_client):
    owner_id = create_member(auth_client, "Synthetic Owner")
    intruder_id = create_member(auth_client, "Synthetic Intruder")
    doc = upload_ok(auth_client, owner_id, "private.pdf")
    scenario = create_scenario(auth_client, owner_id, "Private episode")
    intruder_scenario = create_scenario(auth_client, intruder_id, "Intruder episode")

    # Read: the intruder sees only their own episodes.
    assert [s["id"] for s in list_scenarios(auth_client, intruder_id)] == [
        intruder_scenario["id"]
    ]

    # Write: every cross-member mutation is a 404, never a 403.
    assert auth_client.patch(
        f"/api/members/{intruder_id}/scenarios/{scenario['id']}", json={"title": "Hijacked"}
    ).status_code == 404
    assert auth_client.delete(
        f"/api/members/{intruder_id}/scenarios/{scenario['id']}"
    ).status_code == 404
    # Attach needs BOTH ids to belong to the member in the path.
    assert attach(auth_client, intruder_id, scenario["id"], doc["id"]).status_code == 404
    assert attach(
        auth_client, intruder_id, intruder_scenario["id"], doc["id"]
    ).status_code == 404
    assert detach(auth_client, intruder_id, scenario["id"], doc["id"]).status_code == 404

    # Nothing leaked into either member's state.
    assert doc_scenario_ids(auth_client, owner_id, doc["id"]) == []
    assert list_scenarios(auth_client, owner_id)[0]["document_count"] == 0
    assert list_scenarios(auth_client, intruder_id)[0]["document_count"] == 0
    assert list_scenarios(auth_client, owner_id)[0]["title"] == "Private episode"


def test_unknown_member_and_unknown_scenario_are_404(auth_client):
    member_id = create_member(auth_client, "Synthetic Known Member")
    assert auth_client.get("/api/members/does-not-exist/scenarios").status_code == 404
    assert auth_client.post(
        "/api/members/does-not-exist/scenarios", json={"title": "Nope"}
    ).status_code == 404
    assert auth_client.patch(
        f"/api/members/{member_id}/scenarios/424242", json={"title": "Nope"}
    ).status_code == 404
    assert auth_client.delete(
        f"/api/members/{member_id}/scenarios/424242"
    ).status_code == 404
    assert attach(auth_client, member_id, 424242, "missing-doc").status_code == 404


def test_scenario_routes_require_auth(client):
    """No session cookie → 401 on every P5 route (never a data leak)."""
    assert client.get("/api/members/m1/scenarios").status_code == 401
    assert client.post(
        "/api/members/m1/scenarios", json={"title": "x"}
    ).status_code == 401
    assert client.patch(
        "/api/members/m1/scenarios/1", json={"title": "x"}
    ).status_code == 401
    assert client.delete("/api/members/m1/scenarios/1").status_code == 401
    assert client.post("/api/members/m1/scenarios/1/documents/d1").status_code == 401
    assert client.delete("/api/members/m1/scenarios/1/documents/d1").status_code == 401
    assert (
        client.get("/api/members/m1/scenarios/matching-documents?started_on=2026-01-01").status_code
        == 401
    )
    assert (
        client.post(
            "/api/members/m1/scenarios/1/documents/bulk", json={"document_ids": ["d1"]}
        ).status_code
        == 401
    )


def test_matching_documents_by_date_range_and_bulk_attach(auth_client):
    """Date-range preview finds only this member's dated docs in [start, end],
    marks already-attached docs, and bulk attach skips cross-member IDs cleanly."""
    owner_id = create_member(auth_client, "Synthetic Date Owner")
    other_id = create_member(auth_client, "Synthetic Date Other")

    d_before = upload_ok(auth_client, owner_id, "jan.pdf")
    d_in_1 = upload_ok(auth_client, owner_id, "mar.pdf")
    d_in_2 = upload_ok(auth_client, owner_id, "apr.pdf")
    d_after = upload_ok(auth_client, owner_id, "jul.pdf")
    d_undated = upload_ok(auth_client, owner_id, "undated.pdf")
    d_other = upload_ok(auth_client, other_id, "other-mar.pdf")

    for doc_id, rdate in [
        (d_before["id"], "2026-01-15"),
        (d_in_1["id"], "2026-03-10"),
        (d_in_2["id"], "2026-04-20"),
        (d_after["id"], "2026-07-05"),
    ]:
        resp = auth_client.patch(
            f"/api/members/{owner_id}/documents/{doc_id}",
            json={"report_date": rdate},
        )
        assert resp.status_code == 200
    assert (
        auth_client.patch(
            f"/api/members/{other_id}/documents/{d_other['id']}",
            json={"report_date": "2026-03-15"},
        ).status_code
        == 200
    )

    # Closed range matches only owner's March + April reports (newest first)
    m_resp = auth_client.get(
        f"/api/members/{owner_id}/scenarios/matching-documents"
        "?started_on=2026-03-01&ended_on=2026-05-01"
    )
    assert m_resp.status_code == 200, m_resp.text
    matched = m_resp.json()["documents"]
    assert [d["id"] for d in matched] == [d_in_2["id"], d_in_1["id"]]
    assert all(d["already_attached"] is False for d in matched)
    assert d_undated["id"] not in [d["id"] for d in matched]

    # Open-ended start matches March, April, July
    open_resp = auth_client.get(
        f"/api/members/{owner_id}/scenarios/matching-documents?started_on=2026-03-01"
    )
    assert open_resp.status_code == 200
    assert [d["id"] for d in open_resp.json()["documents"]] == [
        d_after["id"],
        d_in_2["id"],
        d_in_1["id"],
    ]

    # Inverted date range & bad date format are 400
    assert (
        auth_client.get(
            f"/api/members/{owner_id}/scenarios/matching-documents"
            "?started_on=2026-05-01&ended_on=2026-03-01"
        ).status_code
        == 400
    )
    assert (
        auth_client.get(
            f"/api/members/{owner_id}/scenarios/matching-documents?started_on=not-a-date"
        ).status_code
        == 400
    )

    # Create episode & bulk-attach one matching doc + attempt cross-member doc (silently skipped)
    scn = create_scenario(
        auth_client, owner_id, "Spring Workup", started_on="2026-03-01", ended_on="2026-05-01"
    )
    bulk = auth_client.post(
        f"/api/members/{owner_id}/scenarios/{scn['id']}/documents/bulk",
        json={"document_ids": [d_in_1["id"], d_other["id"], "nonexistent"]},
    )
    assert bulk.status_code == 200, bulk.text
    assert bulk.json()["attached"] == 1
    assert bulk.json()["scenario"]["document_count"] == 1

    # Re-querying with scenario_id marks d_in_1 as already_attached=True and d_in_2 as False
    m2 = auth_client.get(
        f"/api/members/{owner_id}/scenarios/matching-documents"
        f"?started_on=2026-03-01&ended_on=2026-05-01&scenario_id={scn['id']}"
    )
    assert m2.status_code == 200
    by_id = {d["id"]: d["already_attached"] for d in m2.json()["documents"]}
    assert by_id == {d_in_1["id"]: True, d_in_2["id"]: False}

    # Cross-member scenario_id in matching-documents or bulk attach is 404
    assert (
        auth_client.get(
            f"/api/members/{other_id}/scenarios/matching-documents"
            f"?started_on=2026-03-01&scenario_id={scn['id']}"
        ).status_code
        == 404
    )
    assert (
        auth_client.post(
            f"/api/members/{other_id}/scenarios/{scn['id']}/documents/bulk",
            json={"document_ids": [d_other["id"]]},
        ).status_code
        == 404
    )
