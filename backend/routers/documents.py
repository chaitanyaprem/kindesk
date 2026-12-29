"""Document upload/unlock/list/detail/delete, SSE status stream, page PNGs,
FHIR R4 export, and inline biomarker verification.

Every route requires the household session AND is strictly scoped by
``member_id`` — member B can never read, verify, or delete member A's data
(404, not 403, so existence is not leaked).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from ..auth import require_auth
from ..db import (
    delete_document_fts,
    get_connection,
    get_member,
    search_documents_fts,
    sync_document_fts,
)
from ..dicom import safe_zip_component
from ..fhir import build_fhir_r4_bundle
from ..file_sync import (
    dicom_instance_path,
    document_file_state,
    page_image_path,
)
from ..ingestion import (
    MAX_UPLOAD_BYTES,
    DuplicateDocumentError,
    UnsupportedFileError,
    UploadTooLargeError,
    _MIME_EXT,
)
from ..normalizer import compute_visual_bar, get_entry, normalize_biomarker, parse_indian_date
from ..sync_fold import (
    collect_descendant_sync_uids,
    emit_local_hard_delete,
    emit_local_link_upsert,
    emit_local_patch,
    is_demo_entity,
    is_safe_local_id,
    is_valid_file_uuid,
)

router = APIRouter(tags=["documents"], dependencies=[Depends(require_auth)])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _db(request: Request):
    return get_connection(request.app.state.settings.db_path)


def _worker(request: Request):
    worker = getattr(request.app.state, "ingestion_worker", None)
    if worker is None:
        raise HTTPException(status_code=503, detail="ingestion worker unavailable")
    return worker


def _require_member(conn, member_id: str) -> dict:
    member = get_member(conn, member_id)
    if member is None:
        raise HTTPException(status_code=404, detail="member not found")
    return member


def _require_document(conn, member_id: str, doc_id: str) -> dict:
    row = conn.execute(
        "SELECT d.*, ds.study_date AS study_date FROM documents d"
        " LEFT JOIN dicom_studies ds ON ds.document_id = d.id AND ds.member_id = d.member_id"
        " WHERE d.id = ? AND d.member_id = ?",
        (doc_id, member_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="document not found")
    return dict(row)


def _job_for(conn, doc_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM ingestion_jobs WHERE document_id = ? ORDER BY id DESC LIMIT 1",
        (doc_id,),
    ).fetchone()
    return dict(row) if row else None


def _page_has_image(
    data_dir,
    member_id: str,
    document_id: str,
    page_num: int,
    relpath: object,
) -> bool:
    """True only when the locally built page path (or legacy safe path) exists."""
    return (
        page_image_path(
            Path(data_dir), member_id, document_id, page_num, relpath
        )
        is not None
    )


# --- P5 clinical episodes / scenarios --------------------------------------


def _scenario_ids_map(conn, member_id: str, doc_ids: list[str]) -> dict[str, list[int]]:
    """document_id -> ascending scenario ids, restricted to this member's episodes."""
    if not doc_ids:
        return {}
    placeholders = ", ".join("?" * len(doc_ids))
    rows = conn.execute(
        "SELECT sd.document_id AS document_id, sd.scenario_id AS scenario_id"
        " FROM scenario_documents sd JOIN scenarios s ON s.id = sd.scenario_id"
        f" WHERE s.member_id = ? AND sd.document_id IN ({placeholders})"
        " ORDER BY sd.scenario_id",
        (member_id, *doc_ids),
    ).fetchall()
    out: dict[str, list[int]] = {}
    for row in rows:
        out.setdefault(row["document_id"], []).append(int(row["scenario_id"]))
    return out


def _with_scenario_ids(conn, member_id: str, documents: list[dict]) -> list[dict]:
    """Stamp ``scenario_ids`` on every document payload (always present, [] when none)."""
    mapping = _scenario_ids_map(conn, member_id, [d["id"] for d in documents])
    for document in documents:
        document["scenario_ids"] = mapping.get(document["id"], [])
    return documents


def _parse_id_list(raw: str | None) -> list[int]:
    """Comma-separated form field -> unique positive ints; junk tokens are dropped."""
    ids: list[int] = []
    for chunk in (raw or "").split(","):
        text = chunk.strip()
        if not text:
            continue
        try:
            value = int(text)
        except ValueError:
            continue
        if value > 0 and value not in ids:
            ids.append(value)
    return ids


def _condition_ids_map(conn, member_id: str, doc_ids: list[str]) -> dict[str, list[int]]:
    """document_id -> ascending condition ids, restricted to this member.

    A document counts as linked directly (``condition_documents``), as the
    report a condition was diagnosed from (``conditions.document_id``), or
    through an episode grouped under a condition (``scenarios.condition_id``).
    """
    if not doc_ids:
        return {}
    placeholders = ", ".join("?" * len(doc_ids))
    rows = conn.execute(
        "SELECT cd.document_id AS document_id, cd.condition_id AS condition_id"
        " FROM condition_documents cd JOIN conditions c ON c.id = cd.condition_id"
        f" WHERE c.member_id = ? AND cd.document_id IN ({placeholders})"
        " UNION"
        " SELECT c.document_id AS document_id, c.id AS condition_id FROM conditions c"
        f" WHERE c.member_id = ? AND c.document_id IN ({placeholders})"
        " UNION"
        " SELECT sd.document_id AS document_id, s.condition_id AS condition_id"
        " FROM scenario_documents sd JOIN scenarios s ON s.id = sd.scenario_id"
        f" WHERE s.member_id = ? AND s.condition_id IS NOT NULL"
        f" AND sd.document_id IN ({placeholders})",
        (member_id, *doc_ids, member_id, *doc_ids, member_id, *doc_ids),
    ).fetchall()
    out: dict[str, list[int]] = {}
    for row in rows:
        ids = out.setdefault(row["document_id"], [])
        condition_id = int(row["condition_id"])
        if condition_id not in ids:
            ids.append(condition_id)
    for ids in out.values():
        ids.sort()
    return out


def _with_condition_ids(conn, member_id: str, documents: list[dict]) -> list[dict]:
    """Stamp ``condition_ids`` on every document payload (always present, [] when none)."""
    mapping = _condition_ids_map(conn, member_id, [d["id"] for d in documents])
    for document in documents:
        document["condition_ids"] = mapping.get(document["id"], [])
    return documents


def _with_link_ids(conn, member_id: str, documents: list[dict]) -> list[dict]:
    """Stamp BOTH ``scenario_ids`` and ``condition_ids`` on document payloads."""
    return _with_condition_ids(
        conn, member_id, _with_scenario_ids(conn, member_id, documents)
    )


def _attach_to_owned_scenarios(
    conn, member_id: str, doc_id: str, scenario_ids: list[int]
) -> int:
    """Attach ``doc_id`` to the listed scenarios that belong to ``member_id``.

    An id owned by another member (or unknown) is skipped silently, so a
    cross-member attachment is impossible even through this bulk path.
    """
    attached = 0
    for scenario_id in scenario_ids:
        owned = conn.execute(
            "SELECT 1 FROM scenarios WHERE id = ? AND member_id = ?",
            (scenario_id, member_id),
        ).fetchone()
        if owned is None:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO scenario_documents (scenario_id, document_id)"
            " VALUES (?, ?)",
            (scenario_id, doc_id),
        )
        attached += 1
    if attached:
        conn.commit()
    return attached


def _enriched_biomarker(row: dict, previous_value: dict | None) -> dict:
    out = dict(row)
    entry = get_entry(out["canonical_key"]) if out.get("canonical_key") else None
    out["visual_bar"] = compute_visual_bar(
        entry, out.get("value_num"), out.get("ref_low"), out.get("ref_high")
    )
    if previous_value is not None:
        out["previous_value"] = previous_value
    return out


def _previous_value_map(conn, member_id: str, doc_biomarker_ids: set[int]) -> dict:
    """Map biomarker id -> most recent strictly-older value of the same
    canonical_key from a *different* document.

    Chronology follows ``COALESCE(biomarkers.observed_on, documents.report_date)``
    so uploading an older report later (or clicking Re-extract) never makes a
    newer report appear as "Previous" or creates mutual vice-versa links.
    """
    if not doc_biomarker_ids:
        return {}
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT b.id, b.canonical_key, b.value_num, b.value_text,"
            " b.comparator, b.unit,"
            " COALESCE(b.observed_on, d.report_date) AS eff_date,"
            " b.document_id, d.created_at AS doc_created_at"
            " FROM biomarkers b"
            " LEFT JOIN documents d ON d.id = b.document_id"
            " WHERE b.member_id = ? AND b.canonical_key IS NOT NULL"
            " AND (b.value_num IS NOT NULL OR b.value_text IS NOT NULL)",
            (member_id,),
        ).fetchall()
    ]
    by_key: dict[str, list[dict]] = {}
    for row in rows:
        by_key.setdefault(row["canonical_key"], []).append(row)

    prev: dict[int, dict | None] = {}
    for row in rows:
        if row["id"] not in doc_biomarker_ids:
            continue
        cur_date = row["eff_date"] or ""
        cur_doc = row["document_id"]
        cur_created = row["doc_created_at"] or ""
        best: dict | None = None
        best_rank: tuple | None = None
        for cand in by_key.get(row["canonical_key"], ()):
            if cand["id"] == row["id"] or cand["document_id"] == cur_doc:
                continue
            cand_date = cand["eff_date"] or ""
            cand_created = cand["doc_created_at"] or ""
            if cur_date and cand_date:
                if cand_date >= cur_date:
                    continue
            elif not cur_date and not cand_date:
                if (cand_created, cand["document_id"] or "") >= (cur_created, cur_doc or ""):
                    continue
            else:
                # Ambiguous (one dated, one undated): never guess direction.
                continue
            rank = (cand_date, cand_created, cand["id"])
            if best_rank is None or rank > best_rank:
                best_rank = rank
                best = cand
        prev[row["id"]] = (
            {
                "value_num": best["value_num"],
                "value_text": best["value_text"],
                "comparator": best["comparator"],
                "unit": best["unit"],
                "observed_on": best["eff_date"],
                "document_id": best["document_id"],
            }
            if best is not None
            else None
        )
    return prev


# ---------------------------------------------------------------------------
# Upload / unlock
# ---------------------------------------------------------------------------


@router.post("/api/members/{member_id}/documents", status_code=201)
async def upload_document(
    member_id: str,
    request: Request,
    file: UploadFile = File(...),
    kind: str | None = Form(None),
    title: str | None = Form(None),
    password: str | None = Form(None),
    notes: str | None = Form(None),
    report_date: str | None = Form(None),
    force: bool = Form(False),
    scenario_ids: str | None = Form(None),
    condition_ids: str | None = Form(None),
):
    """Multipart upload. ``password`` is used RAM-only for encrypted PDFs and
    is never persisted anywhere.

    ``force=true`` stores a byte-identical file again; otherwise the SHA-256
    duplicate gate answers 409 with the existing document id.

    ``scenario_ids`` is a comma-separated list of episode ids the new document
    is grouped into. Only ids owned by ``member_id`` are attached; anything
    else (another member's episode, junk tokens) is ignored.

    ``condition_ids`` is the same for long-term conditions, but stricter: every
    id must belong to ``member_id`` or the whole upload is refused with a 404
    BEFORE any byte is stored.

    ``report_date`` is an optional user-supplied date; non-blank values are
    normalized to ISO ``YYYY-MM-DD`` (Indian day-first prints accepted) and a
    value that cannot be parsed is a 400.
    """
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        wanted_conditions = _parse_id_list(condition_ids)
        for condition_id in wanted_conditions:
            owned = conn.execute(
                "SELECT 1 FROM conditions WHERE id = ? AND member_id = ?",
                (condition_id, member_id),
            ).fetchone()
            if owned is None:
                raise HTTPException(status_code=404, detail="condition not found")
    finally:
        conn.close()

    buf = bytearray()
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"upload exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB size limit",
            )
    data = bytes(buf)
    if not data:
        raise HTTPException(status_code=400, detail="empty file")

    normalized_report_date: str | None = None
    if report_date is not None and report_date.strip():
        normalized_report_date = parse_indian_date(report_date)
        if normalized_report_date is None:
            raise HTTPException(
                status_code=400,
                detail="report_date must be a valid date (YYYY-MM-DD)",
            )

    worker = _worker(request)
    try:
        result = await worker.ingest_upload(
            member_id,
            file.filename,
            data,
            kind=kind,
            title=title,
            password=password,
            notes=notes,
            report_date=normalized_report_date,
            force=force,
        )
    except DuplicateDocumentError as exc:
        # Caught before the generic ValueError branch below: it subclasses ValueError.
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "duplicate": True,
                "existing_document_id": exc.existing_document_id,
                "existing_title": exc.existing_title,
            },
        )
    except UploadTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc))
    except UnsupportedFileError as exc:
        raise HTTPException(status_code=415, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Group the fresh document into this member's episodes / conditions
    # (episodes owner-checked; conditions already validated above).
    wanted_scenarios = _parse_id_list(scenario_ids)
    new_doc_id = (result.get("document") or {}).get("id")
    if (wanted_scenarios or wanted_conditions) and new_doc_id:
        conn = _db(request)
        try:
            if wanted_scenarios:
                _attach_to_owned_scenarios(conn, member_id, new_doc_id, wanted_scenarios)
                for scenario_id in wanted_scenarios:
                    owned = conn.execute(
                        "SELECT 1 FROM scenarios WHERE id = ? AND member_id = ?",
                        (scenario_id, member_id),
                    ).fetchone()
                    if owned is not None:
                        emit_local_link_upsert(
                            conn, "scenario_documents", scenario_id, new_doc_id
                        )
            for condition_id in wanted_conditions:
                conn.execute(
                    "INSERT OR IGNORE INTO condition_documents"
                    " (condition_id, document_id) VALUES (?, ?)",
                    (condition_id, new_doc_id),
                )
                emit_local_link_upsert(
                    conn, "condition_documents", condition_id, new_doc_id
                )
            conn.commit()
        finally:
            conn.close()
    return result


class UnlockBody(BaseModel):
    password: str | None = None


@router.post("/api/members/{member_id}/documents/{doc_id}/unlock")
async def unlock_document(
    member_id: str, doc_id: str, body: UnlockBody, request: Request
):
    """Unlock a password-protected PDF strictly in RAM."""
    password = body.password
    if not password:
        raise HTTPException(status_code=400, detail="password is required")

    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_document(conn, member_id, doc_id)
    finally:
        conn.close()

    worker = _worker(request)
    try:
        result = await worker.unlock_encrypted_document(doc_id, member_id, password)
    except LookupError:
        raise HTTPException(status_code=404, detail="document not found")
    except ValueError as exc:
        if str(exc) == "Invalid PDF password":
            return JSONResponse(
                status_code=400,
                content={"detail": "Invalid PDF password", "password_required": True},
            )
        raise HTTPException(status_code=400, detail=str(exc))
    return result


@router.post("/api/members/{member_id}/documents/{doc_id}/reextract")
async def reextract_document(member_id: str, doc_id: str, request: Request):
    """One-click re-extraction: wipes the document's extracted biomarkers and
    re-queues the ingestion job from the stored pages."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document = _require_document(conn, member_id, doc_id)
    finally:
        conn.close()

    if document.get("modality") == "dicom":
        raise HTTPException(
            status_code=400,
            detail="Re-extract is not applicable to DICOM imaging studies",
        )

    worker = _worker(request)
    try:
        result = await worker.reextract_document(doc_id, member_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="document not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return result


@router.get("/api/members/{member_id}/analysis")
async def analysis_overview(member_id: str, request: Request):
    conn = _db(request)
    try:
        _require_member(conn, member_id)
    finally:
        conn.close()
    worker = _worker(request)
    return await worker.analysis_overview(member_id)


@router.post("/api/members/{member_id}/analysis")
async def analyse_saved_reports(member_id: str, request: Request):
    conn = _db(request)
    try:
        _require_member(conn, member_id)
    finally:
        conn.close()
    worker = _worker(request)
    overview, ready_ids = await worker._analysis_plan(member_id)
    if not ready_ids:
        raise HTTPException(
            status_code=409,
            detail="No saved report can be analysed right now",
        )
    queued = 0
    for doc_id in ready_ids:
        try:
            await worker.reextract_document(doc_id, member_id)
            queued += 1
        except (LookupError, ValueError):
            continue
    remaining = overview["waiting"] - queued
    fresh = {
        "waiting": remaining,
        "ready": overview["ready"] - queued,
        "reason": overview["reason"] if remaining > 0 else None,
        "model": overview["model"] if remaining > 0 else None,
    }
    return {"queued": queued, "overview": fresh}


# ---------------------------------------------------------------------------
# List / detail / delete / status
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/documents")
def list_documents(
    member_id: str,
    request: Request,
    kind: str | None = None,
    scenario_id: int | None = None,
    condition_id: int | None = None,
):
    """List this member's documents, newest first.

    ``kind`` is an exact match on ``documents.kind`` with one normalization:
    ``lab_pdf`` (the UI label) also matches ``lab``, which is what PDF uploads
    without an explicit kind are stored as.

    ``scenario_id`` narrows the list to one clinical episode; an id that does
    not belong to this member is a 404 (never another member's documents).

    ``condition_id`` narrows the list to one long-term condition: documents
    attached to it directly, the report it was diagnosed from, and documents of
    episodes grouped under it. A foreign id is a 404.

    Every row carries ``scenario_ids`` and ``condition_ids``.
    """
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        sql = (
            "SELECT d.*, ds.study_date AS study_date,"
            " (SELECT COUNT(*) FROM biomarkers b WHERE b.document_id = d.id)"
            " AS biomarker_count FROM documents d"
            " LEFT JOIN dicom_studies ds ON ds.document_id = d.id"
            " AND ds.member_id = d.member_id WHERE d.member_id = ?"
        )
        params: list = [member_id]
        wanted = (kind or "").strip()
        if wanted:
            kinds = ["lab_pdf", "lab"] if wanted == "lab_pdf" else [wanted]
            sql += f" AND d.kind IN ({', '.join('?' * len(kinds))})"
            params.extend(kinds)
        if scenario_id is not None:
            owned = conn.execute(
                "SELECT 1 FROM scenarios WHERE id = ? AND member_id = ?",
                (scenario_id, member_id),
            ).fetchone()
            if owned is None:
                raise HTTPException(status_code=404, detail="scenario not found")
            sql += (
                " AND EXISTS (SELECT 1 FROM scenario_documents sd"
                " WHERE sd.scenario_id = ? AND sd.document_id = d.id)"
            )
            params.append(scenario_id)
        if condition_id is not None:
            owned = conn.execute(
                "SELECT 1 FROM conditions WHERE id = ? AND member_id = ?",
                (condition_id, member_id),
            ).fetchone()
            if owned is None:
                raise HTTPException(status_code=404, detail="condition not found")
            sql += (
                " AND (EXISTS (SELECT 1 FROM condition_documents cd"
                "              WHERE cd.condition_id = ? AND cd.document_id = d.id)"
                " OR EXISTS (SELECT 1 FROM conditions c"
                "            WHERE c.id = ? AND c.member_id = d.member_id"
                "              AND c.document_id = d.id)"
                " OR EXISTS (SELECT 1 FROM scenario_documents sd"
                "            JOIN scenarios s ON s.id = sd.scenario_id"
                "            WHERE s.condition_id = ? AND s.member_id = d.member_id"
                "              AND sd.document_id = d.id))"
            )
            params.extend([condition_id, condition_id, condition_id])
        sql += " ORDER BY d.created_at DESC, d.id DESC"
        rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
        return _with_link_ids(conn, member_id, rows)
    finally:
        conn.close()


@router.get("/api/members/{member_id}/search")
def search_member_documents(
    member_id: str, request: Request, q: str = "", limit: int = 30
):
    """BM25 full-text search across ONE member's documents (titles, notes,
    summaries, provider names, extracted page text). Strictly member-scoped;
    an unknown member is a 404 so existence is never leaked."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        return {"query": q, "hits": search_documents_fts(conn, member_id, q, limit)}
    finally:
        conn.close()


@router.get("/api/members/{member_id}/documents/{doc_id}")
def document_detail(member_id: str, doc_id: str, request: Request):
    settings = request.app.state.settings
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document = _require_document(conn, member_id, doc_id)
        _with_link_ids(conn, member_id, [document])
        pages = [
            dict(r)
            for r in conn.execute(
                "SELECT page_num, image_relpath, extracted_text FROM document_pages"
                " WHERE document_id = ? ORDER BY page_num",
                (doc_id,),
            )
        ]
        pages_meta = [
            {
                "page_num": p["page_num"],
                "image_relpath": p["image_relpath"],
                "has_image": _page_has_image(
                    settings.data_dir,
                    member_id,
                    doc_id,
                    p["page_num"],
                    p["image_relpath"],
                ),
                "text_length": len(p["extracted_text"] or ""),
            }
            for p in pages
        ]
        biomarker_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM biomarkers WHERE document_id = ? ORDER BY id", (doc_id,)
            )
        ]
        prev_map = _previous_value_map(conn, member_id, {b["id"] for b in biomarker_rows})
        biomarkers = [
            _enriched_biomarker(b, prev_map.get(b["id"])) for b in biomarker_rows
        ]
        structured_notes = None
        if document.get("structured_notes_json"):
            try:
                structured_notes = json.loads(document["structured_notes_json"])
            except ValueError:
                structured_notes = None
        return {
            "document": document,
            "pages": pages_meta,
            "biomarkers": biomarkers,
            "structured_notes": structured_notes,
            "job": _job_for(conn, doc_id),
            "files": document_file_state(
                conn,
                Path(settings.data_dir),
                document,
                logos_mode=bool(settings.logos_mode),
            ),
        }
    finally:
        conn.close()


@router.post("/api/members/{member_id}/documents/{doc_id}/files/download")
def approve_document_files_download(
    member_id: str, doc_id: str, request: Request
):
    """Approve fetching a held-back study (over the automatic size limit)."""
    settings = request.app.state.settings
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document = _require_document(conn, member_id, doc_id)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO file_fetch_approvals(document_id, created_at)"
            " VALUES (?, ?)"
            " ON CONFLICT(document_id) DO UPDATE SET created_at = excluded.created_at",
            (doc_id, now),
        )
        conn.commit()
        return document_file_state(
            conn,
            Path(settings.data_dir),
            document,
            logos_mode=bool(settings.logos_mode),
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Metadata edit + original file download
# ---------------------------------------------------------------------------

_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f"\\/]')


def _attachment_header(filename: str) -> str:
    """RFC 6266 attachment header: ASCII-safe ``filename`` plus UTF-8 ``filename*``."""
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").strip() or "document"
    header = f'attachment; filename="{ascii_name}"'
    if ascii_name != filename:
        header += f"; filename*=UTF-8''{quote(filename)}"
    return header


class DocumentPatch(BaseModel):
    title: str | None = None
    report_date: str | None = None
    kind: str | None = None
    notes: str | None = None


@router.patch("/api/members/{member_id}/documents/{doc_id}")
def patch_document(member_id: str, doc_id: str, body: DocumentPatch, request: Request):
    """Edit document metadata (household correction of extraction mistakes).

    Only fields present in the body are touched (``exclude_unset``). Explicit
    ``null`` — or a blank string — clears ``report_date`` / ``kind`` / ``notes``;
    a blank ``title`` is rejected so the list never shows an untitled row.
    """
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_document(conn, member_id, doc_id)

        patch = body.model_dump(exclude_unset=True)
        updates: dict = {}
        if "title" in patch:
            title = (patch["title"] or "").strip()
            if not title:
                raise HTTPException(status_code=400, detail="title cannot be blank")
            updates["title"] = title
        if "report_date" in patch:
            value = patch["report_date"]
            if value is None or (isinstance(value, str) and not value.strip()):
                updates["report_date"] = None
            else:
                parsed = parse_indian_date(value)
                if parsed is None:
                    raise HTTPException(
                        status_code=400,
                        detail="report_date must be a valid date (YYYY-MM-DD)",
                    )
                updates["report_date"] = parsed
        for field in ("kind", "notes"):
            if field in patch:
                value = patch[field]
                updates[field] = (value.strip() or None) if isinstance(value, str) else value

        if updates:
            updates["updated_at"] = datetime.now(timezone.utc).isoformat()
            set_clause = ", ".join(f"{column} = ?" for column in updates)
            conn.execute(
                f"UPDATE documents SET {set_clause} WHERE id = ? AND member_id = ?",
                (*updates.values(), doc_id, member_id),
            )
            # title / notes feed the full-text index — keep the mirror in step.
            sync_document_fts(conn, doc_id)
            conn.commit()
            emit_local_patch(conn, "documents", doc_id, updates)
            conn.commit()

        row = conn.execute(
            "SELECT d.*, ds.study_date AS study_date,"
            " (SELECT COUNT(*) FROM biomarkers b WHERE b.document_id = d.id)"
            " AS biomarker_count FROM documents d"
            " LEFT JOIN dicom_studies ds ON ds.document_id = d.id"
            " AND ds.member_id = d.member_id"
            " WHERE d.id = ? AND d.member_id = ?",
            (doc_id, member_id),
        ).fetchone()
        return _with_link_ids(conn, member_id, [dict(row)])[0]
    finally:
        conn.close()


@router.get("/api/members/{member_id}/documents/{doc_id}/file")
def document_original_file(member_id: str, doc_id: str, request: Request):
    """Stream the bytes exactly as uploaded (never a re-render), member-scoped."""
    settings = request.app.state.settings
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document = _require_document(conn, member_id, doc_id)
        dicom_rows = None
        if document.get("modality") == "dicom":
            dicom_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT i.id AS id, i.series_id AS series_id, i.relpath,"
                    " i.instance_number, s.series_number,"
                    " s.series_description, s.modality"
                    " FROM dicom_instances i"
                    " JOIN dicom_series s ON s.id = i.series_id"
                    " WHERE i.document_id = ? AND i.member_id = ?"
                    " ORDER BY COALESCE(s.series_number, 999999), s.id,"
                    "  COALESCE(i.instance_number, 999999), i.id",
                    (doc_id, member_id),
                ).fetchall()
            ]
    finally:
        conn.close()

    if document.get("modality") == "dicom":
        if not dicom_rows:
            raise HTTPException(status_code=404, detail="original DICOM files missing")
        data_dir = Path(settings.data_dir)
        dicom_paths = [
            dicom_instance_path(
                data_dir, member_id, doc_id, row["series_id"], row["id"], row["relpath"]
            )
            for row in dicom_rows
        ]
        if settings.logos_mode and None in dicom_paths:
            # Never hand out a scan with slices silently left out.
            raise HTTPException(
                status_code=409,
                detail="This report's files haven't all arrived on this device yet.",
            )
        tmp_dir = data_dir / ".tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(tmp_dir, 0o700)
        fd, tmp_name = tempfile.mkstemp(dir=str(tmp_dir), prefix="dicom_dl_", suffix=".zip")
        os.close(fd)
        tmp_path = Path(tmp_name)
        os.chmod(tmp_path, 0o600)
        written = 0
        try:
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
                per_series_idx: dict[str, int] = {}
                for row, candidate in zip(dicom_rows, dicom_paths):
                    if candidate is None:
                        continue
                    s_num = f"{int(row['series_number']):03d}" if row["series_number"] is not None else "000"
                    s_label = safe_zip_component(row["series_description"] or row["modality"], "Series")
                    folder = f"S{s_num}_{s_label}"
                    seq = per_series_idx.get(folder, 0) + 1
                    per_series_idx[folder] = seq
                    i_num = int(row["instance_number"]) if row["instance_number"] is not None else seq
                    arcname = f"{folder}/IM{i_num:05d}.dcm"
                    zf.write(candidate, arcname=arcname)
                    written += 1
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        if written == 0:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=404, detail="original DICOM files missing")
        zip_base = safe_zip_component(document.get("title"), f"dicom_{doc_id[:8]}")
        return FileResponse(
            tmp_path,
            media_type="application/zip",
            headers={"Content-Disposition": _attachment_header(f"{zip_base}.zip")},
            background=BackgroundTask(tmp_path.unlink, missing_ok=True),
        )

    file_uuid = document.get("file_uuid")
    if not file_uuid:
        raise HTTPException(status_code=404, detail="original file not found")

    member_dir = (Path(settings.data_dir) / "files" / member_id).resolve()
    ext = _MIME_EXT.get(document.get("mime_type") or "")
    candidates: list[Path] = []
    if ext:
        candidates.append(member_dir / f"{file_uuid}{ext}")
    candidates.extend(sorted(member_dir.glob(f"{file_uuid}.*")))

    path: Path | None = None
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            resolved.relative_to(member_dir)
        except (ValueError, OSError):
            continue  # traversal attempt — never serve outside the member directory
        if resolved.is_file():
            path = resolved
            break
    if path is None:
        raise HTTPException(status_code=404, detail="original file missing")

    safe_name = _UNSAFE_FILENAME_RE.sub("", document.get("original_filename") or "").strip()
    if not safe_name or safe_name in {".", ".."}:
        safe_name = f"{doc_id}{ext or ''}"
    return FileResponse(
        path,
        media_type=document.get("mime_type") or "application/octet-stream",
        headers={"Content-Disposition": _attachment_header(safe_name)},
    )


@router.delete("/api/members/{member_id}/documents/{doc_id}")
def delete_document(member_id: str, doc_id: str, request: Request):
    settings = request.app.state.settings
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document = _require_document(conn, member_id, doc_id)
        # Capture the sync uids BEFORE the cascade drops the child rows.
        doc_uid, descendants = collect_descendant_sync_uids(conn, "documents", doc_id)
        is_demo = is_demo_entity(conn, "documents", document)
        # M13: the row delete, the FTS clear and the log purge are ONE transaction.
        conn.execute("PRAGMA secure_delete = ON;")
        # FK cascade removes document_pages, biomarkers, ingestion_jobs; the FTS
        # mirror has no FK, so it is cleared explicitly in the same transaction.
        delete_document_fts(conn, doc_id)
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        emit_local_hard_delete(
            conn, "documents", doc_uid, descendants, is_demo=is_demo, commit=False
        )
        conn.commit()
    finally:
        conn.close()

    removed = 0
    # B5: never glob with an unvalidated pattern or an unvalidated directory.
    if is_safe_local_id(member_id) and is_safe_local_id(doc_id):
        files_root = (Path(settings.data_dir) / "files").resolve()
        member_dir = (files_root / member_id).resolve()
        try:
            member_dir.relative_to(files_root)
        except ValueError:
            member_dir = None
        if member_dir is not None and member_dir.is_dir():
            patterns = []
            if is_valid_file_uuid(document["file_uuid"]):
                patterns.append(f"{document['file_uuid']}.*")
            patterns.append(f"{doc_id}_p*")
            for pattern in patterns:
                for path in member_dir.glob(pattern):
                    try:
                        resolved = path.resolve()
                        resolved.relative_to(member_dir)
                    except (ValueError, OSError):
                        continue
                    if resolved.is_file():
                        resolved.unlink(missing_ok=True)
                        removed += 1
            dicom_study_dir = (member_dir / "dicom" / doc_id).resolve()
            try:
                dicom_study_dir.relative_to(member_dir)
                if dicom_study_dir.is_dir():
                    for p in dicom_study_dir.rglob("*"):
                        if p.is_file():
                            removed += 1
                    shutil.rmtree(dicom_study_dir, ignore_errors=True)
            except (ValueError, OSError):
                pass

    # Checkpoint only AFTER the purge has committed and the files are gone.
    checkpoint = _db(request)
    try:
        checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        checkpoint.close()
    return {"deleted": True, "id": doc_id, "files_removed": removed}


@router.get("/api/members/{member_id}/documents/{doc_id}/status")
def document_status(member_id: str, doc_id: str, request: Request):
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document = _require_document(conn, member_id, doc_id)
        job = _job_for(conn, doc_id)
        return {
            "document": {
                "id": document["id"],
                "status": document["status"],
                "error_message": document["error_message"],
                "page_count": document["page_count"],
                "llm_tier_used": document["llm_tier_used"],
                "patient_mismatch": document["patient_mismatch"],
            },
            "job": job,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# SSE events
# ---------------------------------------------------------------------------

_SSE_TERMINAL = ("completed", "failed", "not_analyzed", "password_required", "shutdown")


@router.get("/api/members/{member_id}/documents/{doc_id}/events")
async def document_events(member_id: str, doc_id: str, request: Request):
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_document(conn, member_id, doc_id)
    finally:
        conn.close()

    worker = _worker(request)

    async def event_stream():
        queue = worker.subscribe(doc_id)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"event: {event.get('type', 'status')}\ndata: {json.dumps(event)}\n\n"
                if event.get("type") in _SSE_TERMINAL:
                    break
        finally:
            worker.unsubscribe(doc_id, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Pages / FHIR
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/documents/{doc_id}/pages/{page_num}")
def document_page(member_id: str, doc_id: str, page_num: int, request: Request):
    settings = request.app.state.settings
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_document(conn, member_id, doc_id)
        row = conn.execute(
            "SELECT image_relpath FROM document_pages"
            " WHERE document_id = ? AND page_num = ?",
            (doc_id, page_num),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="page not found")
    # Locally built path (canonical) or a safe legacy stored path; never a
    # path copied from another device.
    path = page_image_path(
        Path(settings.data_dir),
        member_id,
        doc_id,
        page_num,
        row["image_relpath"],
    )
    if path is None:
        raise HTTPException(status_code=404, detail="page image missing")
    return Response(content=path.read_bytes(), media_type="image/png")


@router.get("/api/members/{member_id}/documents/{doc_id}/fhir")
def document_fhir(member_id: str, doc_id: str, request: Request):
    conn = _db(request)
    try:
        member = _require_member(conn, member_id)
        document = _require_document(conn, member_id, doc_id)
        biomarkers = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM biomarkers WHERE document_id = ? ORDER BY id", (doc_id,)
            )
        ]
        immunizations = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM immunizations WHERE member_id = ? AND document_id = ?"
                " ORDER BY id",
                (member_id, doc_id),
            )
        ]
    finally:
        conn.close()
    return build_fhir_r4_bundle(member, document, biomarkers, immunizations=immunizations)


# ---------------------------------------------------------------------------
# Inline biomarker verification / edit
# ---------------------------------------------------------------------------


class BiomarkerPatch(BaseModel):
    value_num: float | None = None
    value_text: str | None = None
    comparator: str | None = None
    unit: str | None = None
    ref_low: float | None = None
    ref_high: float | None = None


@router.patch("/api/members/{member_id}/biomarkers/{biomarker_id}")
def patch_biomarker(
    member_id: str, biomarker_id: int, body: BiomarkerPatch, request: Request
):
    """Human verification & edit: sets verified=1, preserves original_ai_value
    (recorded on first edit), and re-runs deterministic status + visual bar."""
    now = datetime.now(timezone.utc).isoformat()
    conn = _db(request)
    try:
        member = _require_member(conn, member_id)
        row = conn.execute(
            "SELECT * FROM biomarkers WHERE id = ? AND member_id = ?",
            (biomarker_id, member_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="biomarker not found")
        bm = dict(row)
        original_ai_value = bm.get("original_ai_value")
        if not original_ai_value:
            original_ai_value = json.dumps(
                {
                    "value_num": bm.get("value_num"),
                    "value_text": bm.get("value_text"),
                    "unit": bm.get("unit"),
                }
            )
        updates: dict = {
            "verified": 1,
            "original_ai_value": original_ai_value,
            "updated_at": now,
        }
        # exclude_unset: explicit nulls in the body actually clear the column
        # (value_num=None / value_text=None / comparator=None).
        patch = body.model_dump(exclude_unset=True)
        for field in (
            "value_num", "value_text", "unit", "ref_low", "ref_high", "comparator",
        ):
            if field in patch:
                updates[field] = patch[field]

        # Effective post-patch field values.
        value_num = patch.get("value_num", bm.get("value_num"))
        value_text = patch.get("value_text", bm.get("value_text"))
        unit = patch.get("unit", bm.get("unit"))
        comparator = patch.get("comparator", bm.get("comparator"))
        ref_low = patch.get("ref_low", bm.get("ref_low"))
        ref_high = patch.get("ref_high", bm.get("ref_high"))

        unit_changed = "unit" in patch
        if unit_changed:
            # Stored ref bounds are in the OLD unit; only explicitly patched
            # refs (given in the new unit) may enter normalization — otherwise
            # the catalog resolves canonical-unit bounds.
            norm_low, norm_high = patch.get("ref_low"), patch.get("ref_high")
        else:
            norm_low, norm_high = ref_low, ref_high

        # Deterministic re-normalization: unit conversion, catalog ref bounds,
        # and comparator-aware status (unknown when there is no value or no
        # bounds; '<' at/below low -> low; '>' at/above high -> high).
        normalized = normalize_biomarker(
            bm.get("raw_name") or bm.get("display_name"),
            value_num,
            unit,
            sex_at_birth=str(member.get("sex_at_birth") or "unspecified").lower(),
            ref_low=norm_low,
            ref_high=norm_high,
            ref_text=bm.get("ref_text"),
            comparator=comparator,
            value_text=value_text,
        )
        if unit_changed:
            updates["unit"] = normalized["unit"]
            updates["ref_low"] = normalized["ref_low"]
            updates["ref_high"] = normalized["ref_high"]
            updates["value_num"] = normalized["value_num"]
        updates["status"] = normalized["status"]

        set_clause = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"UPDATE biomarkers SET {set_clause} WHERE id = ? AND member_id = ?",
            (*updates.values(), biomarker_id, member_id),
        )
        conn.commit()
        emit_local_patch(conn, "biomarkers", biomarker_id, updates)
        conn.commit()
        updated = dict(
            conn.execute(
                "SELECT * FROM biomarkers WHERE id = ?", (biomarker_id,)
            ).fetchone()
        )
        prev_map = _previous_value_map(conn, member_id, {biomarker_id})
    finally:
        conn.close()

    entry = get_entry(updated["canonical_key"]) if updated.get("canonical_key") else None
    # Visual bar on the effective (normalized) reference bounds.
    updated["visual_bar"] = compute_visual_bar(
        entry,
        updated.get("value_num"),
        normalized["ref_low"],
        normalized["ref_high"],
    )
    previous = prev_map.get(biomarker_id)
    if previous is not None:
        updated["previous_value"] = previous
    return updated