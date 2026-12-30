"""Member-scoped DICOM study upload (folder batches & .zip), metadata, pixel frames,
and series thumbnails.

Every route requires the household session AND is strictly scoped by
``member_id`` (returning 404 — never 403 — on unknown or cross-member IDs).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from ..auth import require_auth
from ..db import get_connection, get_member, sync_document_fts
from ..dicom import (
    MAX_DICOM_INSTANCE_BYTES,
    MAX_DICOM_ZIP_BYTES,
    MAX_STUDY_INSTANCES,
    DicomInstanceMeta,
    decode_dicom_frame,
    iter_zip_dicom_entries,
    parse_dicom_metadata,
    render_dicom_thumbnail_png,
)
from ..file_sync import dicom_instance_path
from ..normalizer import detect_patient_mismatch, parse_indian_date
from ..sync_fold import (
    TABLE_META,
    collect_descendant_sync_uids,
    emit_local_hard_delete,
    emit_local_link_upsert,
    emit_local_patch,
    emit_local_upsert,
    ensure_row_sync_uid,
    is_demo_entity,
)
from ..vault import ensure_member_files_dir, write_private_bytes
from .documents import _attach_to_owned_scenarios, _parse_id_list, _with_link_ids

router = APIRouter(tags=["dicom"], dependencies=[Depends(require_auth)])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _row_already_captured(conn, table: str, sync_uid: str) -> bool:
    """True when this row already produced sync events (its field clocks exist)."""
    return (
        conn.execute(
            "SELECT 1 FROM sync_field_clocks"
            " WHERE entity_table = ? AND entity_sync_uid = ? LIMIT 1",
            (table, sync_uid),
        ).fetchone()
        is not None
    )


def _emit_new_rows(conn, table: str, doc_id: str) -> None:
    """Capture only the rows of a study that were never emitted (M14).

    Batch uploads previously re-emitted the whole study tree on every call,
    which is O(n²) events across a folder upload.
    """
    meta = TABLE_META[table]
    rows = conn.execute(
        f"SELECT {meta.pk_col} AS pk, sync_uid FROM {table} WHERE document_id = ?"
        " ORDER BY rowid",
        (doc_id,),
    ).fetchall()
    for row in rows:
        uid = row["sync_uid"]
        if not uid:
            uid = ensure_row_sync_uid(conn, table, row["pk"], commit=False)
        if not uid or _row_already_captured(conn, table, str(uid)):
            continue
        emit_local_upsert(conn, table, row["pk"])


def _study_rows(conn, doc_id: str) -> dict:
    """The study's document, header and series as they are now, by (table, key)."""
    rows: dict = {}
    for table, column in (
        ("documents", "id"),
        ("dicom_studies", "document_id"),
        ("dicom_series", "document_id"),
    ):
        pk = TABLE_META[table].pk_col
        for row in conn.execute(f"SELECT * FROM {table} WHERE {column} = ?", (doc_id,)):
            rows[(table, row[pk])] = dict(row)
    return rows


def _emit_study_events(conn, doc_id: str, before: dict | None = None) -> None:
    """Capture the study tree: new rows in full, known rows by what changed.

    A scan is uploaded in steps, and each step fills in more of the document, the
    header and the series. ``before`` is ``_study_rows`` from the start of the step.
    Only real changes are sent: a column repeated with its old value would beat a
    newer edit from another device.
    """
    for (table, pk), row in _study_rows(conn, doc_id).items():
        uid = ensure_row_sync_uid(conn, table, pk, commit=False)
        if not uid:
            continue
        if not _row_already_captured(conn, table, str(uid)):
            emit_local_upsert(conn, table, pk)
            continue
        old = (before or {}).get((table, pk), row)
        changed = {name for name, value in row.items() if value != old[name]} - {"updated_at"}
        if changed:
            emit_local_patch(conn, table, pk, changed)
    _emit_new_rows(conn, "dicom_instances", doc_id)
    conn.commit()


def _emit_owned_scenario_links(conn, member_id: str, doc_id: str, scenario_ids) -> None:
    """Link events only for episodes this member actually owns."""
    for scenario_id in scenario_ids or []:
        owned = conn.execute(
            "SELECT 1 FROM scenarios WHERE id = ? AND member_id = ?",
            (scenario_id, member_id),
        ).fetchone()
        if owned is not None:
            emit_local_link_upsert(conn, "scenario_documents", scenario_id, doc_id)
    conn.commit()


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_report_date(value: str | None) -> str | None:
    """Normalize a user-supplied date to ISO ``YYYY-MM-DD``; 400 on garbage."""
    if value is None or not value.strip():
        return None
    parsed = parse_indian_date(value)
    if parsed is None:
        raise HTTPException(
            status_code=400,
            detail="report_date must be a valid date (YYYY-MM-DD)",
        )
    return parsed


def _db(request: Request):
    return get_connection(request.app.state.settings.db_path)


def _require_member(conn, member_id: str) -> dict:
    member = get_member(conn, member_id)
    if member is None:
        raise HTTPException(status_code=404, detail="member not found")
    return member


def _require_dicom_doc(conn, member_id: str, doc_id: str) -> dict:
    row = conn.execute(
        "SELECT * FROM documents WHERE id = ? AND member_id = ? AND modality = 'dicom'",
        (doc_id, member_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="DICOM study not found")
    return dict(row)


def _member_dicom_dir(data_dir: Path, member_id: str, doc_id: str) -> Path:
    member_dir = ensure_member_files_dir(data_dir, member_id).resolve()
    study_dir = (member_dir / "dicom" / doc_id).resolve()
    study_dir.relative_to(member_dir)
    study_dir.mkdir(parents=True, exist_ok=True)
    return study_dir


def _is_zip_upload(filename: str | None, data: bytes) -> bool:
    if len(data) >= 4 and data[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return True
    return (filename or "").lower().endswith(".zip")


def _create_draft_study(
    conn,
    member_id: str,
    *,
    title: str | None = None,
    notes: str | None = None,
    original_filename: str | None = None,
    report_date: str | None = None,
) -> str:
    now = _utcnow()
    doc_id = str(uuid.uuid4())
    file_uuid = str(uuid.uuid4())
    clean_title = (title or "").strip() or "DICOM Imaging Study"
    clean_notes = (notes or "").strip() or None
    conn.execute(
        "INSERT INTO documents (id, member_id, kind, modality, title,"
        " original_filename, mime_type, file_uuid, page_count, notes, report_date, status,"
        " is_demo, created_at, updated_at)"
        " VALUES (?, ?, 'dicom', 'dicom', ?, ?, 'application/dicom', ?, 0, ?, ?, 'processing', 0, ?, ?)",
        (doc_id, member_id, clean_title, original_filename or "dicom_study", file_uuid, clean_notes, report_date, now, now),
    )
    conn.execute(
        "INSERT INTO dicom_studies (document_id, member_id, study_uid, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (doc_id, member_id, f"pending.{doc_id}", now, now),
    )
    conn.commit()
    return doc_id


def _cleanup_study(conn, data_dir: Path, member_id: str, doc_id: str) -> None:
    """Roll a failed study back — rows, files AND the sync log, atomically.

    M14: peers must never keep a ghost study, and ``patient_name_raw`` /
    ``institution_name`` must not survive in ``sync_events``.
    """
    doc_uid, descendants = collect_descendant_sync_uids(conn, "documents", doc_id)
    is_demo = is_demo_entity(conn, "documents", doc_id)
    conn.execute("PRAGMA secure_delete = ON;")
    conn.execute("DELETE FROM documents WHERE id = ? AND member_id = ?", (doc_id, member_id))
    if doc_uid:
        emit_local_hard_delete(
            conn, "documents", doc_uid, descendants, is_demo=is_demo, commit=False
        )
    conn.commit()
    # Outside the transaction: the purged pages must leave the WAL too, so a
    # rolled-back study leaves no recoverable bytes behind.
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    member_dir = (Path(data_dir) / "files" / member_id).resolve()
    study_dir = (member_dir / "dicom" / doc_id).resolve()
    try:
        study_dir.relative_to(member_dir)
    except ValueError:
        return
    if study_dir.is_dir():
        shutil.rmtree(study_dir, ignore_errors=True)


def _extract_candidates_from_uploads(
    raw_items: list[tuple[str, bytes]],
) -> tuple[list[tuple[DicomInstanceMeta, bytes]], int]:
    """Parse uploaded bytes (raw DICOMs and/or .zip archives) in a worker thread.

    Returns ``(parsed_instances, skipped_count)``. No SQLite handles are held here.
    """
    parsed: list[tuple[DicomInstanceMeta, bytes]] = []
    skipped = 0
    seen_sops: set[tuple[str, str]] = set()

    for fname, raw in raw_items:
        if not raw:
            skipped += 1
            continue
        if _is_zip_upload(fname, raw):
            for entry_name, entry_bytes in iter_zip_dicom_entries(raw):
                meta = parse_dicom_metadata(entry_bytes, entry_name)
                if meta is None:
                    skipped += 1
                    continue
                key = (meta.series_uid, meta.sop_instance_uid)
                if key in seen_sops:
                    continue
                seen_sops.add(key)
                parsed.append((meta, entry_bytes))
        else:
            meta = parse_dicom_metadata(raw, fname)
            if meta is None:
                skipped += 1
                continue
            key = (meta.series_uid, meta.sop_instance_uid)
            if key in seen_sops:
                continue
            seen_sops.add(key)
            parsed.append((meta, raw))

    return parsed, skipped


def _write_instances_to_disk_and_db(
    db_path: Path,
    data_dir: Path,
    member_id: str,
    doc_id: str,
    parsed: list[tuple[DicomInstanceMeta, bytes]],
) -> tuple[int, int]:
    """Persist parsed DICOM files privately on disk, then record rows in SQLite.

    Disk writes happen outside the SQLite write transaction so concurrent workers
    never contend on a database lock.
    """
    if not parsed:
        return 0, 0

    # 1. Read existing series_uid -> series_id map and existing SOP UIDs (short read).
    conn = get_connection(db_path)
    try:
        existing_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM dicom_instances WHERE document_id = ? AND member_id = ?",
                (doc_id, member_id),
            ).fetchone()[0]
        )
        series_map: dict[str, str] = {
            r["series_uid"]: r["id"]
            for r in conn.execute(
                "SELECT id, series_uid FROM dicom_series WHERE document_id = ? AND member_id = ?",
                (doc_id, member_id),
            ).fetchall()
        }
        existing_sops: set[tuple[str, str]] = {
            (r["series_id"], r["sop_instance_uid"])
            for r in conn.execute(
                "SELECT series_id, sop_instance_uid FROM dicom_instances WHERE document_id = ? AND member_id = ?",
                (doc_id, member_id),
            ).fetchall()
        }
    finally:
        conn.close()

    if existing_count + len(parsed) > MAX_STUDY_INSTANCES:
        raise ValueError(f"Study exceeds maximum of {MAX_STUDY_INSTANCES} DICOM instances")

    # 2. Assign IDs and write private .dcm files to disk (no DB lock held).
    study_dir = _member_dicom_dir(data_dir, member_id, doc_id)
    new_series_rows: dict[str, tuple[str, DicomInstanceMeta]] = {}
    staged_instances: list[tuple[str, str, str, DicomInstanceMeta, int]] = []
    duplicates = 0

    for meta, raw_bytes in parsed:
        series_id = series_map.get(meta.series_uid)
        if series_id is None:
            series_id = str(uuid.uuid4())
            series_map[meta.series_uid] = series_id
            new_series_rows[meta.series_uid] = (series_id, meta)
        if (series_id, meta.sop_instance_uid) in existing_sops:
            duplicates += 1
            continue
        existing_sops.add((series_id, meta.sop_instance_uid))
        inst_id = str(uuid.uuid4())
        relpath = f"files/{member_id}/dicom/{doc_id}/{series_id}/{inst_id}.dcm"
        dest = (study_dir / series_id / f"{inst_id}.dcm").resolve()
        dest.relative_to(study_dir)
        write_private_bytes(dest, raw_bytes)
        staged_instances.append((inst_id, series_id, relpath, meta, len(raw_bytes)))

    if not staged_instances:
        return 0, duplicates

    # 3. Commit series & instance metadata in one short SQLite transaction.
    now = _utcnow()
    conn = get_connection(db_path)
    try:
        for series_uid, (series_id, meta) in new_series_rows.items():
            conn.execute(
                "INSERT OR IGNORE INTO dicom_series"
                " (id, document_id, member_id, series_uid, series_number,"
                "  series_description, modality, body_part, rows, cols, slice_count,"
                "  window_center, window_width, pixel_spacing_y, pixel_spacing_x,"
                "  slice_thickness, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)",
                (
                    series_id,
                    doc_id,
                    member_id,
                    series_uid,
                    meta.series_number,
                    meta.series_description,
                    meta.modality,
                    meta.body_part,
                    meta.rows,
                    meta.cols,
                    meta.window_center,
                    meta.window_width,
                    meta.pixel_spacing_y,
                    meta.pixel_spacing_x,
                    meta.slice_thickness,
                    now,
                ),
            )
            # Re-fetch actual id in case a concurrent batch inserted the same series_uid
            row = conn.execute(
                "SELECT id FROM dicom_series WHERE document_id = ? AND series_uid = ?",
                (doc_id, series_uid),
            ).fetchone()
            if row:
                series_map[series_uid] = row["id"]

        added = 0
        for inst_id, orig_series_id, relpath, meta, file_size in staged_instances:
            actual_series_id = series_map.get(meta.series_uid, orig_series_id)
            cur = conn.execute(
                "INSERT OR IGNORE INTO dicom_instances"
                " (id, series_id, document_id, member_id, sop_instance_uid,"
                "  instance_number, slice_location, relpath, rows, cols, num_frames,"
                "  window_center, window_width, rescale_slope, rescale_intercept,"
                "  photometric, pixel_spacing_y, pixel_spacing_x, slice_thickness,"
                "  file_size, sha256, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    inst_id,
                    actual_series_id,
                    doc_id,
                    member_id,
                    meta.sop_instance_uid,
                    meta.instance_number,
                    meta.slice_location,
                    relpath,
                    meta.rows,
                    meta.cols,
                    meta.num_frames,
                    meta.window_center,
                    meta.window_width,
                    meta.rescale_slope,
                    meta.rescale_intercept,
                    meta.photometric,
                    meta.pixel_spacing_y,
                    meta.pixel_spacing_x,
                    meta.slice_thickness,
                    file_size,
                    meta.sha256,
                    now,
                ),
            )
            if cur.rowcount > 0:
                added += 1
            else:
                duplicates += 1

        # Update study-level header fields opportunistically from the first instance
        first_meta = staged_instances[0][3]
        study_row = conn.execute(
            "SELECT study_uid, study_date, study_description, body_part,"
            " institution_name, patient_name_raw FROM dicom_studies WHERE document_id = ?",
            (doc_id,),
        ).fetchone()
        if study_row is not None:
            cur_uid = study_row["study_uid"] or ""
            new_uid = first_meta.study_uid if cur_uid.startswith("pending.") else cur_uid
            conn.execute(
                "UPDATE dicom_studies SET"
                " study_uid = ?,"
                " study_date = COALESCE(study_date, ?),"
                " study_description = COALESCE(study_description, ?),"
                " body_part = COALESCE(body_part, ?),"
                " institution_name = COALESCE(institution_name, ?),"
                " patient_name_raw = COALESCE(patient_name_raw, ?),"
                " updated_at = ?"
                " WHERE document_id = ?",
                (
                    new_uid,
                    first_meta.study_date,
                    first_meta.study_description,
                    first_meta.body_part,
                    first_meta.institution_name,
                    first_meta.patient_name,
                    now,
                    doc_id,
                ),
            )
        conn.commit()
        return added, duplicates
    finally:
        conn.close()


def _finalize_study_db(
    conn,
    member: dict,
    doc_id: str,
    title_override: str | None = None,
    notes_override: str | None = None,
    scenario_ids: list[int] | None = None,
    report_date_override: str | None = None,
) -> dict:
    """Recompute counts, title/summary, patient mismatch, and FTS index for a study."""
    member_id = member["id"]
    now = _utcnow()

    series_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM dicom_series WHERE document_id = ? AND member_id = ?"
            " ORDER BY COALESCE(series_number, 999999), COALESCE(series_description, ''), id",
            (doc_id, member_id),
        ).fetchall()
    ]
    inst_agg = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(num_frames), 0) AS frames,"
        " COALESCE(SUM(file_size), 0) AS total_bytes"
        " FROM dicom_instances WHERE document_id = ? AND member_id = ?",
        (doc_id, member_id),
    ).fetchone()
    instance_count = int(inst_agg["cnt"] or 0)
    total_frames = int(inst_agg["frames"] or 0)
    total_bytes = int(inst_agg["total_bytes"] or 0)

    if instance_count == 0:
        raise ValueError("No valid DICOM images were found in the uploaded files.")

    # Refresh per-series slice counts (summing num_frames for multi-frame support)
    modalities_set: list[str] = []
    series_labels: list[str] = []
    for s in series_rows:
        s_cnt = int(
            conn.execute(
                "SELECT COALESCE(SUM(num_frames), 0) FROM dicom_instances WHERE series_id = ?",
                (s["id"],),
            ).fetchone()[0]
            or 0
        )
        conn.execute(
            "UPDATE dicom_series SET slice_count = ? WHERE id = ?",
            (s_cnt, s["id"]),
        )
        s["slice_count"] = s_cnt
        mod = (s.get("modality") or "").upper()
        if mod and mod not in modalities_set:
            modalities_set.append(mod)
        label = (s.get("series_description") or "").strip()
        if label and label not in series_labels:
            series_labels.append(label)

    study = dict(
        conn.execute(
            "SELECT * FROM dicom_studies WHERE document_id = ? AND member_id = ?",
            (doc_id, member_id),
        ).fetchone()
    )
    doc = dict(
        conn.execute(
            "SELECT * FROM documents WHERE id = ? AND member_id = ?",
            (doc_id, member_id),
        ).fetchone()
    )

    modalities_label = "/".join(modalities_set) if modalities_set else "DICOM"
    body_part = study.get("body_part")
    study_desc = study.get("study_description")

    # Compute a friendly title unless user supplied a custom title
    existing_title = (doc.get("title") or "").strip()
    custom_title = (title_override or "").strip()
    if custom_title:
        final_title = custom_title
    elif existing_title and existing_title != "DICOM Imaging Study":
        final_title = existing_title
    elif study_desc:
        final_title = f"{modalities_label} · {study_desc}" if modalities_label not in study_desc.upper() else study_desc
    elif body_part:
        final_title = f"{modalities_label} {body_part}"
    else:
        final_title = f"{modalities_label} Imaging Study"

    # Build a concise plain-English summary (also indexed in FTS5)
    summary_parts = [f"{modalities_label} imaging study"]
    if body_part:
        summary_parts[0] += f" ({body_part})"
    summary_parts.append(
        f"{len(series_rows)} series · {total_frames} slice{'s' if total_frames == 1 else ''}"
    )
    if series_labels:
        preview = ", ".join(series_labels[:6])
        if len(series_labels) > 6:
            preview += f" (+{len(series_labels) - 6} more)"
        summary_parts.append(f"Series: {preview}")
    summary = " · ".join(summary_parts) + "."

    patient_name = study.get("patient_name_raw")
    mismatch, mismatch_note = detect_patient_mismatch(
        patient_name,
        member["name"],
        former_names=member.get("former_names"),
    )

    # Deterministic study hash across sorted instance hashes
    inst_hashes = [
        r["sha256"] or ""
        for r in conn.execute(
            "SELECT sha256 FROM dicom_instances WHERE document_id = ? ORDER BY sop_instance_uid",
            (doc_id,),
        ).fetchall()
    ]
    study_sha = hashlib.sha256(",".join(inst_hashes).encode("utf-8")).hexdigest()

    final_notes = (
        (notes_override.strip() or None)
        if notes_override is not None
        else doc.get("notes")
    )

    conn.execute(
        "UPDATE dicom_studies SET modalities_json = ?, series_count = ?,"
        " instance_count = ?, total_bytes = ?, updated_at = ?"
        " WHERE document_id = ?",
        (json.dumps(modalities_set), len(series_rows), instance_count, total_bytes, now, doc_id),
    )
    conn.execute(
        "UPDATE documents SET title = ?, report_date = COALESCE(?, report_date, ?),"
        " page_count = ?, extracted_patient_name = ?, patient_mismatch = ?,"
        " patient_mismatch_note = ?, summary = ?, notes = ?, sha256 = ?,"
        " provider_org = COALESCE(provider_org, ?), status = 'completed',"
        " error_message = NULL, updated_at = ?"
        " WHERE id = ? AND member_id = ?",
        (
            final_title,
            report_date_override,
            study.get("study_date"),
            total_frames,
            patient_name,
            1 if mismatch else 0,
            mismatch_note,
            summary,
            final_notes,
            study_sha,
            study.get("institution_name"),
            now,
            doc_id,
            member_id,
        ),
    )
    sync_document_fts(conn, doc_id)
    conn.commit()

    if scenario_ids:
        _attach_to_owned_scenarios(conn, member_id, doc_id, scenario_ids)

    return _build_study_payload(conn, member_id, doc_id)


def _build_study_payload(conn, member_id: str, doc_id: str) -> dict:
    doc = _require_dicom_doc(conn, member_id, doc_id)
    _with_link_ids(conn, member_id, [doc])
    study_row = conn.execute(
        "SELECT * FROM dicom_studies WHERE document_id = ? AND member_id = ?",
        (doc_id, member_id),
    ).fetchone()
    study = dict(study_row) if study_row else {}
    try:
        study["modalities"] = json.loads(study.get("modalities_json") or "[]")
    except ValueError:
        study["modalities"] = []

    series_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM dicom_series WHERE document_id = ? AND member_id = ?"
            " ORDER BY COALESCE(series_number, 999999), COALESCE(series_description, ''), id",
            (doc_id, member_id),
        ).fetchall()
    ]
    inst_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT id, series_id, sop_instance_uid, instance_number, slice_location,"
            " rows, cols, num_frames, window_center, window_width, photometric,"
            " pixel_spacing_y, pixel_spacing_x, slice_thickness, file_size"
            " FROM dicom_instances WHERE document_id = ? AND member_id = ?"
            " ORDER BY"
            "  CASE WHEN slice_location IS NULL THEN 1 ELSE 0 END,"
            "  slice_location ASC,"
            "  CASE WHEN instance_number IS NULL THEN 1 ELSE 0 END,"
            "  instance_number ASC,"
            "  id ASC",
            (doc_id, member_id),
        ).fetchall()
    ]
    by_series: dict[str, list[dict]] = {}
    for inst in inst_rows:
        by_series.setdefault(inst["series_id"], []).append(inst)

    for s in series_rows:
        s["instances"] = by_series.get(s["id"], [])

    return {
        "document": doc,
        "study": study,
        "series": series_rows,
    }


# ---------------------------------------------------------------------------
# Upload routes: chunked folder sessions + one-shot .zip / .dcm upload
# ---------------------------------------------------------------------------


class StudyCreateBody(BaseModel):
    title: str | None = None
    notes: str | None = None
    original_filename: str | None = None
    scenario_ids: list[int] | None = None
    report_date: str | None = None


class StudyFinalizeBody(BaseModel):
    title: str | None = None
    notes: str | None = None
    scenario_ids: list[int] | None = None
    report_date: str | None = None


@router.post("/api/members/{member_id}/dicom/studies", status_code=201)
def create_dicom_study(member_id: str, body: StudyCreateBody, request: Request):
    """Open a new DICOM study upload session (used for batched folder uploads)."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        doc_id = _create_draft_study(
            conn,
            member_id,
            title=body.title,
            notes=body.notes,
            original_filename=body.original_filename,
            report_date=_normalize_report_date(body.report_date),
        )
        if body.scenario_ids:
            _attach_to_owned_scenarios(conn, member_id, doc_id, body.scenario_ids)
            _emit_owned_scenario_links(conn, member_id, doc_id, body.scenario_ids)
        _emit_study_events(conn, doc_id)
        return {"document_id": doc_id, "status": "processing"}
    finally:
        conn.close()


@router.post("/api/members/{member_id}/dicom/studies/{doc_id}/instances")
async def upload_dicom_instances(
    member_id: str,
    doc_id: str,
    request: Request,
    files: list[UploadFile] = File(...),
):
    """Upload a batch of .dcm files (or a .zip archive) into an open study."""
    settings = request.app.state.settings
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_dicom_doc(conn, member_id, doc_id)
        before = _study_rows(conn, doc_id)
    finally:
        conn.close()

    if not files:
        raise HTTPException(status_code=400, detail="no files provided")

    raw_items: list[tuple[str, bytes]] = []
    batch_bytes = 0
    for f in files:
        fname = f.filename or "slice.dcm"
        cap = MAX_DICOM_ZIP_BYTES if fname.lower().endswith(".zip") else MAX_DICOM_INSTANCE_BYTES
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = await f.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            batch_bytes += len(chunk)
            if size > cap or batch_bytes > MAX_DICOM_ZIP_BYTES:
                raise HTTPException(status_code=413, detail="DICOM upload exceeds size limit")
            chunks.append(chunk)
        raw_items.append((fname, b"".join(chunks)))

    try:
        parsed, skipped = await asyncio.to_thread(_extract_candidates_from_uploads, raw_items)
        added, duplicates = await asyncio.to_thread(
            _write_instances_to_disk_and_db,
            settings.db_path,
            Path(settings.data_dir),
            member_id,
            doc_id,
            parsed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    conn = _db(request)
    try:
        counts = conn.execute(
            "SELECT"
            " (SELECT COUNT(*) FROM dicom_series WHERE document_id = ?) AS series_count,"
            " (SELECT COUNT(*) FROM dicom_instances WHERE document_id = ?) AS total_instances",
            (doc_id, doc_id),
        ).fetchone()
        _emit_study_events(conn, doc_id, before)
        return {
            "document_id": doc_id,
            "added": added,
            "duplicates": duplicates,
            "skipped": skipped,
            "series_count": int(counts["series_count"] or 0),
            "total_instances": int(counts["total_instances"] or 0),
        }
    finally:
        conn.close()


@router.post("/api/members/{member_id}/dicom/studies/{doc_id}/finalize")
def finalize_dicom_study(
    member_id: str,
    doc_id: str,
    request: Request,
    body: StudyFinalizeBody | None = None,
):
    """Finalize an uploaded DICOM study: compute metadata, mismatch check, FTS index."""
    settings = request.app.state.settings
    conn = _db(request)
    try:
        member = _require_member(conn, member_id)
        _require_dicom_doc(conn, member_id, doc_id)
        before = _study_rows(conn, doc_id)
        try:
            payload = _finalize_study_db(
                conn,
                member,
                doc_id,
                title_override=body.title if body else None,
                notes_override=body.notes if body else None,
                scenario_ids=body.scenario_ids if body else None,
                report_date_override=_normalize_report_date(
                    body.report_date if body else None
                ),
            )
        except ValueError as exc:
            _cleanup_study(conn, Path(settings.data_dir), member_id, doc_id)
            raise HTTPException(status_code=400, detail=str(exc))
        _emit_owned_scenario_links(
            conn, member_id, doc_id, body.scenario_ids if body else None
        )
        _emit_study_events(conn, doc_id, before)
        return payload
    finally:
        conn.close()


@router.post("/api/members/{member_id}/dicom/upload", status_code=201)
async def upload_dicom_oneshot(
    member_id: str,
    request: Request,
    files: list[UploadFile] = File(...),
    title: str | None = Form(None),
    notes: str | None = Form(None),
    scenario_ids: str | None = Form(None),
    report_date: str | None = Form(None),
):
    """One-shot upload for a .zip DICOM archive or small set of .dcm files."""
    settings = request.app.state.settings
    conn = _db(request)
    try:
        member = _require_member(conn, member_id)
    finally:
        conn.close()

    if not files:
        raise HTTPException(status_code=400, detail="no files provided")

    first_name = files[0].filename or "dicom_study"
    raw_items: list[tuple[str, bytes]] = []
    total_bytes = 0
    for f in files:
        fname = f.filename or "slice.dcm"
        cap = MAX_DICOM_ZIP_BYTES if fname.lower().endswith(".zip") else MAX_DICOM_INSTANCE_BYTES
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = await f.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            total_bytes += len(chunk)
            if size > cap or total_bytes > MAX_DICOM_ZIP_BYTES:
                raise HTTPException(status_code=413, detail="DICOM upload exceeds size limit")
            chunks.append(chunk)
        raw_items.append((fname, b"".join(chunks)))

    try:
        parsed, skipped = await asyncio.to_thread(_extract_candidates_from_uploads, raw_items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not parsed:
        raise HTTPException(
            status_code=400,
            detail="No valid DICOM images were found in the uploaded file(s).",
        )

    conn = _db(request)
    try:
        doc_id = _create_draft_study(
            conn,
            member_id,
            title=title,
            notes=notes,
            original_filename=first_name,
            report_date=_normalize_report_date(report_date),
        )
    finally:
        conn.close()

    try:
        added, duplicates = await asyncio.to_thread(
            _write_instances_to_disk_and_db,
            settings.db_path,
            Path(settings.data_dir),
            member_id,
            doc_id,
            parsed,
        )
    except ValueError as exc:
        conn = _db(request)
        try:
            _cleanup_study(conn, Path(settings.data_dir), member_id, doc_id)
        finally:
            conn.close()
        raise HTTPException(status_code=400, detail=str(exc))

    wanted_scenarios = _parse_id_list(scenario_ids)
    conn = _db(request)
    try:
        payload = _finalize_study_db(
            conn,
            member,
            doc_id,
            title_override=title,
            notes_override=notes,
            scenario_ids=wanted_scenarios,
            report_date_override=_normalize_report_date(report_date),
        )
        payload["added"] = added
        payload["duplicates"] = duplicates
        payload["skipped"] = skipped
        _emit_owned_scenario_links(conn, member_id, doc_id, wanted_scenarios)
        _emit_study_events(conn, doc_id)
        return payload
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Viewing routes: study detail, 16-bit pixel frames, and series thumbnails
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/dicom/studies/{doc_id}")
def get_dicom_study(member_id: str, doc_id: str, request: Request):
    """Return study metadata, ordered series list, and ordered slice descriptors."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        return _build_study_payload(conn, member_id, doc_id)
    finally:
        conn.close()


@router.get("/api/members/{member_id}/dicom/studies/{doc_id}/instances/{instance_id}/pixels")
async def get_dicom_instance_pixels(
    member_id: str,
    doc_id: str,
    instance_id: str,
    request: Request,
    frame: int = 0,
):
    """Return decoded pixel bytes (little-endian int16 or rgb8) + W/L metadata headers."""
    settings = request.app.state.settings
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_dicom_doc(conn, member_id, doc_id)
        row = conn.execute(
            "SELECT series_id, relpath, num_frames FROM dicom_instances"
            " WHERE id = ? AND document_id = ? AND member_id = ?",
            (instance_id, doc_id, member_id),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        raise HTTPException(status_code=404, detail="DICOM slice not found")
    num_frames = int(row["num_frames"] or 1)
    if frame < 0 or frame >= num_frames:
        raise HTTPException(status_code=400, detail="frame index out of range")

    path = dicom_instance_path(
        Path(settings.data_dir),
        member_id,
        doc_id,
        row["series_id"],
        instance_id,
        row["relpath"],
    )
    if path is None:
        raise HTTPException(status_code=404, detail="DICOM file missing")
    try:
        decoded = await asyncio.to_thread(decode_dicom_frame, path, frame)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to decode DICOM pixels: {exc}")

    return Response(
        content=decoded.data,
        media_type="application/octet-stream",
        headers={
            "X-Dicom-Rows": str(decoded.rows),
            "X-Dicom-Cols": str(decoded.cols),
            "X-Dicom-Format": decoded.pixel_format,
            "X-Dicom-Window-Center": str(decoded.window_center),
            "X-Dicom-Window-Width": str(decoded.window_width),
            "X-Dicom-Photometric": decoded.photometric,
            "X-Dicom-Min": str(decoded.min_val),
            "X-Dicom-Max": str(decoded.max_val),
            "Cache-Control": "no-store",
        },
    )


@router.get("/api/members/{member_id}/dicom/studies/{doc_id}/series/{series_id}/thumbnail")
async def get_dicom_series_thumbnail(
    member_id: str, doc_id: str, series_id: str, request: Request
):
    """Return a cached 160px PNG thumbnail of the middle slice of a series."""
    settings = request.app.state.settings
    data_dir = Path(settings.data_dir)
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_dicom_doc(conn, member_id, doc_id)
        series_row = conn.execute(
            "SELECT id FROM dicom_series"
            " WHERE id = ? AND document_id = ? AND member_id = ?",
            (series_id, doc_id, member_id),
        ).fetchone()
        if series_row is None:
            raise HTTPException(status_code=404, detail="DICOM series not found")
        instances = conn.execute(
            "SELECT id, series_id, relpath FROM dicom_instances"
            " WHERE series_id = ? AND document_id = ? AND member_id = ?"
            " ORDER BY"
            "  CASE WHEN slice_location IS NULL THEN 1 ELSE 0 END,"
            "  slice_location ASC,"
            "  CASE WHEN instance_number IS NULL THEN 1 ELSE 0 END,"
            "  instance_number ASC,"
            "  id ASC",
            (series_id, doc_id, member_id),
        ).fetchall()
    finally:
        conn.close()

    if not instances:
        raise HTTPException(status_code=404, detail="series has no slices")

    study_dir = _member_dicom_dir(data_dir, member_id, doc_id)
    thumb_path = (study_dir / "thumbs" / f"{series_id}.png").resolve()
    thumb_path.relative_to(study_dir)
    if thumb_path.is_file():
        return Response(
            content=thumb_path.read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    mid = instances[len(instances) // 2]
    src_path = dicom_instance_path(
        data_dir,
        member_id,
        doc_id,
        mid["series_id"],
        mid["id"],
        mid["relpath"],
    )
    if src_path is None:
        raise HTTPException(status_code=404, detail="DICOM file missing")
    try:
        png_bytes = await asyncio.to_thread(render_dicom_thumbnail_png, src_path)
        await asyncio.to_thread(write_private_bytes, thumb_path, png_bytes)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to render thumbnail: {exc}")

    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )
