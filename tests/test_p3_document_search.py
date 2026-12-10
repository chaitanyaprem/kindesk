"""P3 gate: FTS5 full-text document search + the chat agent's document tool.

100% synthetic & offline: the LLM is a fake router, no network is contacted,
and every "patient" name / value is invented.
"""
from __future__ import annotations

import json
import sqlite3
import time

import pymupdf
import pytest
from fastapi.testclient import TestClient

from backend.agent import TOOL_SCHEMAS, dispatch_server_bound_tool
from backend.db import (
    backfill_documents_fts,
    create_member as db_create_member,
    get_connection,
    init_db,
    search_documents_fts,
    sync_document_fts,
)
from backend.llm_router import LLMTier

DISCHARGE_LINES = [
    "Synthetic discharge summary",
    "Discharge instructions: synthetic follow up with Dr. Placebo in two weeks.",
    "Radiology impression: no acute cardiopulmonary abnormality (synthetic).",
    "Medication: synthetic levothyroxine 50 mcg once daily.",
]

EXTRACTION_RESULT = {
    "document_type": "lab_report",
    "document_date": "03/04/2026",
    "patient": {"name": "Synthetic Searcher"},
    "provider": {"organization": "Synthetic Diagnostic Labs"},
    "lab_results": [{"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL"}],
    "summary": "Synthetic discharge summary with a cardiology follow up.",
    "title": "Synthetic discharge summary",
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


def create_member(client: TestClient, name: str = "Synthetic Searcher") -> str:
    resp = client.post("/api/members", json={"name": name, "sex_at_birth": "male"})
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
        files={"file": ("synthetic.pdf", synthetic_pdf(lines), "application/pdf")},
        data=form or None,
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


def search(client: TestClient, member_id: str, q: str, **params) -> dict:
    resp = client.get(f"/api/members/{member_id}/search", params={"q": q, **params})
    assert resp.status_code == 200, resp.text
    return resp.json()


def fts_count(db_path, where: str = "1=1", params: tuple = ()) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM documents_fts WHERE {where}", params).fetchone()[0]
    finally:
        conn.close()


def insert_raw_document(
    conn,
    doc_id: str,
    member_id: str,
    *,
    title: str,
    body: str,
    notes: str | None = None,
    summary: str | None = None,
    provider_org: str | None = None,
) -> None:
    """Write documents + document_pages WITHOUT touching the FTS mirror — the
    exact shape of a pre-P3 row."""
    now = "2026-01-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO documents (id, member_id, kind, modality, title, page_count,"
        " report_date, summary, notes, provider_org, status, created_at, updated_at)"
        " VALUES (?, ?, 'lab', 'pdf', ?, 1, '2026-04-03', ?, ?, ?, 'completed', ?, ?)",
        (doc_id, member_id, title, summary, notes, provider_org, now, now),
    )
    conn.execute(
        "INSERT INTO document_pages (document_id, page_num, extracted_text)"
        " VALUES (?, 1, ?)",
        (doc_id, body),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# (1) Indexing lifecycle: upload → extraction → PATCH → DELETE
# ---------------------------------------------------------------------------


def test_upload_indexes_pages_and_extraction_refreshes_fts(auth_mock_client, settings):
    member_id = create_member(auth_mock_client)
    doc_id = upload_pdf(auth_mock_client, member_id, DISCHARGE_LINES)

    # Indexed at upload: page text is searchable before extraction finishes.
    hits = search(auth_mock_client, member_id, "placebo")["hits"]
    assert [h["document_id"] for h in hits] == [doc_id]
    assert "[[" in hits[0]["snippet"] and "]]" in hits[0]["snippet"]
    assert "<" not in hits[0]["snippet"]  # plain markers, never HTML
    assert isinstance(hits[0]["score"], float)

    wait_completed(auth_mock_client, member_id, doc_id)

    # Extraction writes summary / provider_org — both must be searchable.
    assert [h["document_id"] for h in search(auth_mock_client, member_id, "cardiology")["hits"]] == [doc_id]
    assert [h["document_id"] for h in search(auth_mock_client, member_id, "diagnostic labs")["hits"]] == [doc_id]
    body = search(auth_mock_client, member_id, "radiology impression")["hits"][0]
    assert body["provider_org"] == "Synthetic Diagnostic Labs"
    assert body["kind"] == "lab_report" or body["modality"] == "pdf"
    # One row per document — sync must never accumulate duplicates.
    assert fts_count(settings.db_path, "document_id = ?", (doc_id,)) == 1


def test_patch_updates_fts_and_delete_removes_it(auth_mock_client, settings):
    member_id = create_member(auth_mock_client)
    doc_id = upload_pdf(auth_mock_client, member_id, DISCHARGE_LINES)

    resp = auth_mock_client.patch(
        f"/api/members/{member_id}/documents/{doc_id}",
        json={"notes": "Household note: ask about the synthetic thyroid dose."},
    )
    assert resp.status_code == 200, resp.text
    assert [h["document_id"] for h in search(auth_mock_client, member_id, "thyroid")["hits"]] == [doc_id]

    resp = auth_mock_client.patch(
        f"/api/members/{member_id}/documents/{doc_id}",
        json={"title": "Synthetic endocrinology follow up"},
    )
    assert resp.status_code == 200, resp.text
    hits = search(auth_mock_client, member_id, "endocrinology")["hits"]
    assert [h["document_id"] for h in hits] == [doc_id]
    assert hits[0]["title"] == "Synthetic endocrinology follow up"

    resp = auth_mock_client.delete(f"/api/members/{member_id}/documents/{doc_id}")
    assert resp.status_code == 200, resp.text
    assert search(auth_mock_client, member_id, "placebo")["hits"] == []
    assert fts_count(settings.db_path) == 0


def test_member_delete_leaves_zero_orphan_fts_rows(auth_mock_client, settings):
    member_id = create_member(auth_mock_client)
    upload_pdf(auth_mock_client, member_id, DISCHARGE_LINES)
    upload_pdf(auth_mock_client, member_id, DISCHARGE_LINES + ["Synthetic second page."])
    assert fts_count(settings.db_path, "member_id = ?", (member_id,)) == 2

    resp = auth_mock_client.delete(f"/api/members/{member_id}")
    assert resp.status_code == 200, resp.text
    assert fts_count(settings.db_path) == 0


# ---------------------------------------------------------------------------
# (2) Backfill of pre-P3 databases
# ---------------------------------------------------------------------------


def test_init_db_backfills_pre_p3_rows(settings):
    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        db_create_member(conn, "m-legacy", name="Synthetic Legacy")
        insert_raw_document(
            conn,
            "doc-legacy",
            "m-legacy",
            title="Legacy discharge summary",
            body="Legacy discharge instructions: synthetic follow up with Dr. Placebo.",
        )
        conn.execute("DELETE FROM documents_fts")
        conn.commit()
    finally:
        conn.close()

    init_db(settings.db_path)  # startup sync must heal the empty mirror

    conn = get_connection(settings.db_path)
    try:
        hits = search_documents_fts(conn, "m-legacy", "discharge")
        assert [h["document_id"] for h in hits] == ["doc-legacy"]
    finally:
        conn.close()


def test_backfill_is_idempotent_and_prunes_orphans(settings):
    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        db_create_member(conn, "m-legacy", name="Synthetic Legacy")
        insert_raw_document(
            conn,
            "doc-legacy",
            "m-legacy",
            title="Legacy radiology",
            body="Legacy radiology impression: synthetic normal study.",
        )
        conn.execute("DELETE FROM documents_fts")
        conn.execute(
            "INSERT INTO documents_fts (document_id, member_id, title, notes, summary,"
            " provider_org, body_text) VALUES ('ghost-doc', 'm-legacy', 'ghost', NULL,"
            " NULL, NULL, 'ghost text')"
        )
        conn.commit()

        assert backfill_documents_fts(conn) == 2  # 1 written + 1 orphan pruned
        assert backfill_documents_fts(conn) == 0  # idempotent
        assert conn.execute(
            "SELECT COUNT(*) FROM documents_fts WHERE document_id = 'ghost-doc'"
        ).fetchone()[0] == 0
        assert [h["document_id"] for h in search_documents_fts(conn, "m-legacy", "radiology")] == [
            "doc-legacy"
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (3) Hostile queries must never raise
# ---------------------------------------------------------------------------


HOSTILE_QUERIES = [
    'HbA1c (fasting): 6.5% OR NOT "foo"',
    '")"',
    '"*"',
    ":",
    "NEAR(a b)",
    "a AND b OR c NOT d",
    '"""',
    "^$",
    "!!! ??? ...",
    "",
    "   ",
]


@pytest.mark.parametrize("query", HOSTILE_QUERIES)
def test_hostile_queries_never_error(auth_mock_client, query):
    member_id = create_member(auth_mock_client)
    upload_pdf(auth_mock_client, member_id, DISCHARGE_LINES)
    body = search(auth_mock_client, member_id, query)
    assert body["query"] == query
    assert isinstance(body["hits"], list)


def test_hostile_query_still_matches_real_tokens(auth_mock_client):
    member_id = create_member(auth_mock_client)
    doc_id = upload_pdf(auth_mock_client, member_id, DISCHARGE_LINES)
    body = search(auth_mock_client, member_id, 'HbA1c (fasting): 6.5% OR NOT "placebo"')
    assert [h["document_id"] for h in body["hits"]] == [doc_id]


def test_limit_is_clamped(auth_mock_client):
    member_id = create_member(auth_mock_client)
    doc_id = upload_pdf(auth_mock_client, member_id, DISCHARGE_LINES)
    assert len(search(auth_mock_client, member_id, "synthetic", limit=1)["hits"]) == 1
    assert len(search(auth_mock_client, member_id, "synthetic", limit=999)["hits"]) == 1
    assert search(auth_mock_client, member_id, "synthetic", limit=0)["hits"]
    assert [h["document_id"] for h in search(auth_mock_client, member_id, "synthetic")["hits"]] == [doc_id]


# ---------------------------------------------------------------------------
# (4) Member isolation + auth
# ---------------------------------------------------------------------------


def test_search_is_strictly_member_scoped(auth_mock_client):
    member_a = create_member(auth_mock_client, "Synthetic A")
    member_b = create_member(auth_mock_client, "Synthetic B")
    doc_a = upload_pdf(auth_mock_client, member_a, DISCHARGE_LINES)

    assert [h["document_id"] for h in search(auth_mock_client, member_a, "placebo")["hits"]] == [doc_a]
    assert search(auth_mock_client, member_b, "placebo")["hits"] == []


def test_search_unknown_member_is_404(auth_mock_client):
    resp = auth_mock_client.get("/api/members/ghost-member/search", params={"q": "synthetic"})
    assert resp.status_code == 404


def test_search_requires_auth(client):
    resp = client.get("/api/members/any-member/search", params={"q": "synthetic"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# (5) Chat agent tool
# ---------------------------------------------------------------------------


def test_agent_tool_schema_has_no_member_id_and_dispatch_is_member_bound(settings):
    blob = json.dumps(TOOL_SCHEMAS)
    assert "member_id" not in blob
    tool = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "search_member_documents")
    properties = tool["function"]["parameters"]["properties"]
    assert set(properties) == {"query", "limit"}
    assert tool["function"]["parameters"]["required"] == ["query"]

    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        db_create_member(conn, "member-a", name="Synthetic A")
        db_create_member(conn, "member-b", name="Synthetic B")
        insert_raw_document(
            conn,
            "doc-a",
            "member-a",
            title="Radiology impression",
            body="Radiology impression: synthetic no acute abnormality.",
        )
        insert_raw_document(
            conn,
            "doc-b",
            "member-b",
            title="Radiology impression",
            body="Radiology impression: synthetic nodule follow up.",
        )
        sync_document_fts(conn, "doc-a")
        sync_document_fts(conn, "doc-b")
        conn.commit()
    finally:
        conn.close()

    result = dispatch_server_bound_tool(
        "search_member_documents",
        {"query": "radiology impression", "member_id": "member-b", "limit": 5},
        bound_member_id="member-a",
        db_path=settings.db_path,
    )
    assert result["tool"] == "search_member_documents"
    assert [h["document_id"] for h in result["data"]["hits"]] == ["doc-a"]

    other = dispatch_server_bound_tool(
        "search_member_documents",
        {"query": "radiology impression"},
        bound_member_id="member-b",
        db_path=settings.db_path,
    )
    assert [h["document_id"] for h in other["data"]["hits"]] == ["doc-b"]

    empty = dispatch_server_bound_tool(
        "search_member_documents",
        {"query": "!!! ???"},
        bound_member_id="member-a",
        db_path=settings.db_path,
    )
    assert empty["data"]["hits"] == []
