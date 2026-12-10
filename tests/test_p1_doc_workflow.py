"""P1 gate: document workflow & file management.

Original-file download, metadata PATCH, SHA-256 duplicate detection, kind
filtering, and the non-destructive ``init_db()`` migration.

100% synthetic & offline: the ingestion worker never drains its queue here
(``_drain_queue`` is a no-op), so no LLM is contacted and no background write
can race the assertions — uploads stay ``queued`` with their bytes on disk.
"""
from __future__ import annotations

import hashlib
import io
import re
import sqlite3
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.db import init_db
from backend.ingestion import IngestionWorker


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_background_ingestion(monkeypatch):
    """Keep jobs queued: P1 asserts on upload/patch/download state only."""

    async def _noop(self):
        return None

    monkeypatch.setattr(IngestionWorker, "_drain_queue", _noop)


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


def png_bytes(size=(320, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (235, 235, 235)).save(buf, "PNG")
    return buf.getvalue()


def upload(client: TestClient, member_id: str, filename: str, data: bytes, **form):
    return client.post(
        f"/api/members/{member_id}/documents",
        files={"file": (filename, data)},
        data=form or None,
    )


def upload_ok(client: TestClient, member_id: str, filename: str, data: bytes, **form) -> dict:
    resp = upload(client, member_id, filename, data, **form)
    assert resp.status_code == 201, resp.text
    return resp.json()["document"]


def document_rows(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT id, sha256 FROM documents ORDER BY id").fetchall()
    finally:
        conn.close()


def member_files(data_dir: Path, member_id: str) -> list[str]:
    member_dir = data_dir / "files" / member_id
    return sorted(p.name for p in member_dir.iterdir()) if member_dir.is_dir() else []


def set_document_field(db_path: Path, doc_id: str, **fields) -> None:
    conn = sqlite3.connect(db_path)
    try:
        set_clause = ", ".join(f"{column} = ?" for column in fields)
        conn.execute(
            f"UPDATE documents SET {set_clause} WHERE id = ?",
            (*fields.values(), doc_id),
        )
        conn.commit()
    finally:
        conn.close()


def disposition_filename(header: str) -> str:
    match = re.search(r'filename="([^"]*)"', header)
    assert match is not None, header
    return match.group(1)


# ---------------------------------------------------------------------------
# (1) Original file download
# ---------------------------------------------------------------------------


def test_original_file_download_returns_exact_bytes_and_headers(auth_client):
    member_id = create_member(auth_client, "Synthetic Downloader")
    data = synthetic_pdf(["Synthetic panel", "Hemoglobin 13.5 g/dL"])
    doc = upload_ok(auth_client, member_id, "Synthetic Lab Report.pdf", data)

    resp = auth_client.get(f"/api/members/{member_id}/documents/{doc['id']}/file")
    assert resp.status_code == 200, resp.text
    assert resp.content == data
    assert resp.headers["content-type"].startswith("application/pdf")
    assert resp.headers["content-disposition"].startswith(
        'attachment; filename="Synthetic Lab Report.pdf"'
    )


def test_original_file_download_sanitizes_filename(auth_client, settings):
    member_id = create_member(auth_client, "Synthetic Sanitizer")
    data = synthetic_pdf(["Synthetic sanitize panel"])
    doc = upload_ok(auth_client, member_id, "panel.pdf", data)
    set_document_field(
        settings.db_path, doc["id"], original_filename='evil"\r\n/\\name.pdf'
    )

    resp = auth_client.get(f"/api/members/{member_id}/documents/{doc['id']}/file")
    assert resp.status_code == 200, resp.text
    assert resp.content == data
    header = resp.headers["content-disposition"]
    assert "\r" not in header and "\n" not in header
    assert "/" not in disposition_filename(header)
    assert disposition_filename(header) == "evilname.pdf"


def test_original_file_download_falls_back_to_document_id(auth_client, settings):
    member_id = create_member(auth_client, "Synthetic Fallback")
    data = synthetic_pdf(["Synthetic fallback panel"])
    doc = upload_ok(auth_client, member_id, "panel.pdf", data)
    set_document_field(settings.db_path, doc["id"], original_filename=None)

    resp = auth_client.get(f"/api/members/{member_id}/documents/{doc['id']}/file")
    assert resp.status_code == 200, resp.text
    assert disposition_filename(resp.headers["content-disposition"]) == f"{doc['id']}.pdf"


def test_original_file_download_cross_member_is_404(auth_client):
    member_a = create_member(auth_client, "Synthetic Owner A")
    member_b = create_member(auth_client, "Synthetic Owner B")
    data = synthetic_pdf(["Synthetic private panel"])
    doc = upload_ok(auth_client, member_a, "panel.pdf", data)

    resp = auth_client.get(f"/api/members/{member_b}/documents/{doc['id']}/file")
    assert resp.status_code == 404, resp.text
    # The owner still gets the bytes — the 404 is scoping, not a broken route.
    assert auth_client.get(
        f"/api/members/{member_a}/documents/{doc['id']}/file"
    ).status_code == 200


def test_original_file_download_missing_file_is_404(auth_client, settings, data_dir):
    member_id = create_member(auth_client, "Synthetic Missing")
    data = synthetic_pdf(["Synthetic vanishing panel"])
    doc = upload_ok(auth_client, member_id, "panel.pdf", data)

    member_dir = data_dir / "files" / member_id
    originals = [p for p in member_dir.iterdir() if p.name.startswith(doc["file_uuid"])]
    assert originals, "upload should have written the original file"
    for path in originals:
        path.unlink()

    resp = auth_client.get(f"/api/members/{member_id}/documents/{doc['id']}/file")
    assert resp.status_code == 404, resp.text


def test_document_routes_require_auth(client):
    """No session cookie → 401 on the new routes (never a data leak)."""
    assert client.get("/api/members/m1/documents").status_code == 401
    assert client.patch("/api/members/m1/documents/d1", json={"title": "x"}).status_code == 401
    assert client.get("/api/members/m1/documents/d1/file").status_code == 401


# ---------------------------------------------------------------------------
# (2) PATCH metadata
# ---------------------------------------------------------------------------


def test_patch_document_updates_metadata(auth_client):
    member_id = create_member(auth_client, "Synthetic Editor")
    data = synthetic_pdf(["Synthetic editable panel"])
    doc = upload_ok(
        auth_client, member_id, "panel.pdf", data, kind="lab_pdf", notes="initial note"
    )
    assert doc["notes"] == "initial note"
    assert doc["sha256"] == hashlib.sha256(data).hexdigest()

    resp = auth_client.patch(
        f"/api/members/{member_id}/documents/{doc['id']}",
        json={
            "title": "  Corrected title  ",
            "report_date": "2026-04-03",
            "kind": "prescription",
            "notes": "Fasting sample",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == doc["id"]
    assert body["title"] == "Corrected title"
    assert body["report_date"] == "2026-04-03"
    assert body["kind"] == "prescription"
    assert body["notes"] == "Fasting sample"
    assert body["biomarker_count"] == 0

    detail = auth_client.get(
        f"/api/members/{member_id}/documents/{doc['id']}"
    ).json()["document"]
    assert detail["title"] == "Corrected title"
    assert detail["notes"] == "Fasting sample"
    assert detail["report_date"] == "2026-04-03"

    listed = auth_client.get(f"/api/members/{member_id}/documents").json()
    assert [d["id"] for d in listed] == [doc["id"]]
    assert listed[0]["title"] == "Corrected title"


def test_patch_document_clears_notes_and_report_date_with_null(auth_client):
    member_id = create_member(auth_client, "Synthetic Clearer")
    data = synthetic_pdf(["Synthetic clearable panel"])
    doc = upload_ok(auth_client, member_id, "panel.pdf", data, notes="to be cleared")
    auth_client.patch(
        f"/api/members/{member_id}/documents/{doc['id']}",
        json={"report_date": "2026-04-03"},
    )

    resp = auth_client.patch(
        f"/api/members/{member_id}/documents/{doc['id']}",
        json={"notes": None, "report_date": None},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["notes"] is None
    assert resp.json()["report_date"] is None

    detail = auth_client.get(
        f"/api/members/{member_id}/documents/{doc['id']}"
    ).json()["document"]
    assert detail["notes"] is None
    assert detail["report_date"] is None


def test_patch_document_leaves_unset_fields_untouched(auth_client):
    member_id = create_member(auth_client, "Synthetic Partial")
    data = synthetic_pdf(["Synthetic partial panel"])
    doc = upload_ok(
        auth_client, member_id, "panel.pdf", data, kind="lab_pdf", notes="keep me"
    )

    resp = auth_client.patch(
        f"/api/members/{member_id}/documents/{doc['id']}", json={"title": "Only the title"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["kind"] == "lab_pdf"
    assert resp.json()["notes"] == "keep me"


@pytest.mark.parametrize("blank", ["", "   ", "\t\n "])
def test_patch_document_rejects_blank_title(auth_client, blank):
    member_id = create_member(auth_client, "Synthetic Blank")
    data = synthetic_pdf(["Synthetic blank-title panel"])
    doc = upload_ok(auth_client, member_id, "panel.pdf", data)

    resp = auth_client.patch(
        f"/api/members/{member_id}/documents/{doc['id']}", json={"title": blank}
    )
    assert resp.status_code == 400, resp.text
    detail = auth_client.get(
        f"/api/members/{member_id}/documents/{doc['id']}"
    ).json()["document"]
    assert detail["title"] == "panel.pdf"


def test_patch_document_cross_member_is_404(auth_client):
    member_a = create_member(auth_client, "Synthetic Patch Owner")
    member_b = create_member(auth_client, "Synthetic Patch Intruder")
    data = synthetic_pdf(["Synthetic patch panel"])
    doc = upload_ok(auth_client, member_a, "panel.pdf", data)

    resp = auth_client.patch(
        f"/api/members/{member_b}/documents/{doc['id']}", json={"title": "hijacked"}
    )
    assert resp.status_code == 404, resp.text
    # Blank title must not leak existence either: scoping wins over validation.
    assert (
        auth_client.patch(
            f"/api/members/{member_b}/documents/{doc['id']}", json={"title": "  "}
        ).status_code
        == 404
    )
    detail = auth_client.get(
        f"/api/members/{member_a}/documents/{doc['id']}"
    ).json()["document"]
    assert detail["title"] == "panel.pdf"


# ---------------------------------------------------------------------------
# (3) SHA-256 duplicate detection
# ---------------------------------------------------------------------------


def test_duplicate_upload_returns_409_and_writes_nothing(auth_client, settings, data_dir):
    member_id = create_member(auth_client, "Synthetic Duplicator")
    data = synthetic_pdf(["Synthetic duplicate panel", "FBS 102 mg/dL"])
    first = upload_ok(auth_client, member_id, "panel.pdf", data)
    assert first["sha256"] == hashlib.sha256(data).hexdigest()

    files_before = member_files(data_dir, member_id)
    rows_before = document_rows(settings.db_path)

    resp = upload(auth_client, member_id, "panel-copy.pdf", data)
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["duplicate"] is True
    assert body["existing_document_id"] == first["id"]
    assert body["existing_title"] == first["title"]
    assert isinstance(body["detail"], str) and body["detail"]

    # Nothing was written: no file, no row.
    assert member_files(data_dir, member_id) == files_before
    assert document_rows(settings.db_path) == rows_before


def test_force_upload_bypasses_duplicate_gate(auth_client, settings):
    member_id = create_member(auth_client, "Synthetic Forcer")
    data = synthetic_pdf(["Synthetic forced panel"])
    first = upload_ok(auth_client, member_id, "panel.pdf", data)
    rows_before = document_rows(settings.db_path)

    resp = upload(auth_client, member_id, "panel-again.pdf", data, force="true")
    assert resp.status_code == 201, resp.text
    second = resp.json()["document"]
    assert second["id"] != first["id"]
    assert second["sha256"] == first["sha256"]
    assert len(document_rows(settings.db_path)) == len(rows_before) + 1


def test_same_file_for_another_member_is_not_a_duplicate(auth_client, settings):
    member_a = create_member(auth_client, "Synthetic Twin A")
    member_b = create_member(auth_client, "Synthetic Twin B")
    data = synthetic_pdf(["Synthetic shared panel"])
    first = upload_ok(auth_client, member_a, "panel.pdf", data)
    rows_before = document_rows(settings.db_path)

    resp = upload(auth_client, member_b, "panel.pdf", data)
    assert resp.status_code == 201, resp.text
    assert resp.json()["document"]["id"] != first["id"]
    assert len(document_rows(settings.db_path)) == len(rows_before) + 1


def test_notes_are_persisted_on_upload(auth_client):
    member_id = create_member(auth_client, "Synthetic Notekeeper")
    data = synthetic_pdf(["Synthetic noted panel"])
    doc = upload_ok(
        auth_client, member_id, "panel.pdf", data, notes="  Dr. Rao asked for a repeat  "
    )
    assert doc["notes"] == "  Dr. Rao asked for a repeat  "

    listed = auth_client.get(f"/api/members/{member_id}/documents").json()
    assert listed[0]["notes"] == "  Dr. Rao asked for a repeat  "


# ---------------------------------------------------------------------------
# (4) Kind filter
# ---------------------------------------------------------------------------


def test_list_documents_kind_filter(auth_client):
    member_id = create_member(auth_client, "Synthetic Filter")
    lab = upload_ok(
        auth_client, member_id, "lab.pdf", synthetic_pdf(["Synthetic lab panel"]),
        kind="lab_pdf",
    )
    # No explicit kind: PDF uploads default to kind='lab'.
    default_lab = upload_ok(
        auth_client, member_id, "default.pdf", synthetic_pdf(["Synthetic default panel"])
    )
    assert default_lab["kind"] == "lab"
    prescription = upload_ok(
        auth_client, member_id, "rx.pdf", synthetic_pdf(["Synthetic prescription"]),
        kind="prescription",
    )
    scan = upload_ok(
        auth_client, member_id, "scan.png", png_bytes(), kind="scan"
    )

    def ids(query: str = "") -> set[str]:
        resp = auth_client.get(f"/api/members/{member_id}/documents{query}")
        assert resp.status_code == 200, resp.text
        return {d["id"] for d in resp.json()}

    assert ids() == {lab["id"], default_lab["id"], prescription["id"], scan["id"]}
    # 'lab_pdf' is the UI label and also matches the stored 'lab' default.
    assert ids("?kind=lab_pdf") == {lab["id"], default_lab["id"]}
    assert ids("?kind=prescription") == {prescription["id"]}
    assert ids("?kind=scan") == {scan["id"]}
    assert ids("?kind=lab") == {default_lab["id"]}
    assert ids("?kind=unknown") == set()
    # An empty filter is ignored rather than matching nothing.
    assert ids("?kind=") == {lab["id"], default_lab["id"], prescription["id"], scan["id"]}


def test_kind_filter_is_member_scoped(auth_client):
    member_a = create_member(auth_client, "Synthetic Filter A")
    member_b = create_member(auth_client, "Synthetic Filter B")
    upload_ok(
        auth_client, member_a, "lab.pdf", synthetic_pdf(["Synthetic A panel"]),
        kind="lab_pdf",
    )
    upload_ok(
        auth_client, member_b, "lab.pdf", synthetic_pdf(["Synthetic B panel"]),
        kind="lab_pdf",
    )

    resp = auth_client.get(f"/api/members/{member_b}/documents?kind=lab_pdf")
    assert resp.status_code == 200, resp.text
    assert [d["member_id"] for d in resp.json()] == [member_b]


# ---------------------------------------------------------------------------
# (5) Non-destructive migration
# ---------------------------------------------------------------------------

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

CREATE TABLE documents (
    id                      TEXT PRIMARY KEY,
    member_id               TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    kind                    TEXT,
    modality                TEXT,
    title                   TEXT,
    original_filename       TEXT,
    mime_type               TEXT,
    file_uuid               TEXT,
    page_count              INTEGER,
    report_date             TEXT,
    extracted_patient_name  TEXT,
    patient_mismatch        INTEGER NOT NULL DEFAULT 0,
    patient_mismatch_note   TEXT,
    summary                 TEXT,
    structured_notes_json   TEXT,
    reasoning_trace         TEXT,
    provider_org            TEXT,
    status                  TEXT,
    error_message           TEXT,
    llm_tier_used           TEXT,
    is_demo                 INTEGER NOT NULL DEFAULT 0,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
"""


def test_init_db_migrates_legacy_documents_table(tmp_path: Path):
    """A pre-P1 database gains notes/sha256 without losing a single row."""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO members (id, name, created_at, updated_at)"
            " VALUES ('m1', 'Legacy Member', '2026-01-01T00:00:00+00:00',"
            " '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO documents (id, member_id, title, status, created_at, updated_at)"
            " VALUES ('d1', 'm1', 'Legacy report', 'completed',"
            " '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    init_db(db_path)
    init_db(db_path)  # idempotent: a second boot must not fail or duplicate columns

    conn = sqlite3.connect(db_path)
    try:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(documents)")]
        assert "notes" in columns
        assert "sha256" in columns
        assert columns.count("notes") == 1
        assert columns.count("sha256") == 1

        row = conn.execute(
            "SELECT id, member_id, title, status, notes, sha256 FROM documents WHERE id = 'd1'"
        ).fetchone()
        assert row == ("d1", "m1", "Legacy report", "completed", None, None)

        indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert "idx_documents_member_sha256" in indexes

        # The migrated columns are writable, and the per-member dedupe index is usable.
        conn.execute(
            "UPDATE documents SET notes = 'kept', sha256 = ? WHERE id = 'd1'",
            (hashlib.sha256(b"legacy").hexdigest(),),
        )
        conn.commit()
        assert conn.execute(
            "SELECT id FROM documents WHERE member_id = 'm1' AND sha256 = ?",
            (hashlib.sha256(b"legacy").hexdigest(),),
        ).fetchone() == ("d1",)
    finally:
        conn.close()


def test_fresh_schema_has_notes_sha256_and_index(tmp_path: Path):
    db_path = tmp_path / "fresh.db"
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
        assert {"notes", "sha256"} <= columns
        indexes = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert "idx_documents_member_sha256" in indexes
    finally:
        conn.close()


def test_init_db_backfills_missing_sha256_and_enables_dedup(auth_client, settings):
    """Legacy pre-P1 uploads (sha256 IS NULL) get hashed on init_db() so
    re-uploading the exact same file triggers 409 duplicate detection."""
    member_id = create_member(auth_client, "Synthetic Legacy Hash")
    data = synthetic_pdf(["Synthetic legacy pre-P1 report"])
    expected_sha = hashlib.sha256(data).hexdigest()

    doc = upload_ok(auth_client, member_id, "legacy.pdf", data)

    # Simulate a pre-P1 database row whose sha256 was NULL.
    conn = sqlite3.connect(settings.db_path)
    try:
        conn.execute("UPDATE documents SET sha256 = NULL WHERE id = ?", (doc["id"],))
        conn.commit()
    finally:
        conn.close()

    # Startup backfill recomputes sha256 from the stored original file.
    init_db(settings.db_path)

    conn = sqlite3.connect(settings.db_path)
    try:
        stored = conn.execute(
            "SELECT sha256 FROM documents WHERE id = ?", (doc["id"],)
        ).fetchone()
        assert stored == (expected_sha,)
    finally:
        conn.close()

    # Re-uploading the identical bytes is now caught with 409 Conflict.
    dup = auth_client.post(
        f"/api/members/{member_id}/documents",
        files={"file": ("legacy-again.pdf", data, "application/pdf")},
    )
    assert dup.status_code == 409
    assert dup.json()["existing_document_id"] == doc["id"]

    # Second init_db() is a clean no-op (idempotent).
    init_db(settings.db_path)


def test_sha256_backfill_blocks_path_traversal(tmp_path: Path):
    """A malformed file_uuid containing path traversal must never be hashed."""
    db_path = tmp_path / "traversal.db"
    init_db(db_path)
    secret_outside = tmp_path / "outside.pdf"
    secret_outside.write_bytes(b"%PDF-1.4 secret outside vault")
    (tmp_path / "files" / "m1").mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO members (id, name, created_at, updated_at)"
            " VALUES ('m1', 'Synthetic Guard', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO documents (id, member_id, title, mime_type, file_uuid,"
            " sha256, status, created_at, updated_at)"
            " VALUES ('d-bad', 'm1', 'Bad', 'application/pdf', '../../outside',"
            " NULL, 'completed', '2026-01-01', '2026-01-01')"
        )
        conn.commit()
    finally:
        conn.close()

    init_db(db_path)

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute(
            "SELECT sha256 FROM documents WHERE id = 'd-bad'"
        ).fetchone() == (None,)
    finally:
        conn.close()
