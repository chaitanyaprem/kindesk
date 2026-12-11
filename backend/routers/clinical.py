"""Structured clinical profile: medications, allergies, conditions, vitals (P4).

Every route requires the household session AND is strictly scoped by
``member_id`` — member B can never read or mutate member A's clinical rows
(404, not 403, so existence is not leaked).
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from ..auth import require_auth
from ..db import (
    ALLERGY_SEVERITIES,
    CONDITION_COURSES,
    CONDITION_STATUSES,
    IMMUNIZATION_STATUSES,
    VACCINE_SCHEDULES,
    condition_document_ids,
    enrich_conditions,
    get_connection,
    get_member,
    normalize_vital_kind,
)
from ..vaccines import (
    evaluate_immunization_schedule,
    normalize_vaccine,
    parse_antigens,
)
from ..sync_fold import (
    emit_local_delete,
    emit_local_link_delete,
    emit_local_link_upsert,
    emit_local_patch,
    emit_local_upsert,
    is_demo_entity,
    resolve_link_uids,
)

router = APIRouter(tags=["clinical"], dependencies=[Depends(require_auth)])

# Table names are literals from this module only — never request input.
_SINGULAR = {
    "medications": "medication",
    "allergies": "allergy",
    "conditions": "condition",
    "vitals": "vital",
    "immunizations": "immunization",
}

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Pinned lab markers per condition and sparkline points per marker.
_MAX_TRACKED_BIOMARKERS = 12
_MAX_MARKER_POINTS = 12


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _db(request: Request):
    return get_connection(request.app.state.settings.db_path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_member(conn, member_id: str) -> None:
    if get_member(conn, member_id) is None:
        raise HTTPException(status_code=404, detail="member not found")


def _text(value) -> str | None:
    """Blank strings collapse to None so payloads never carry ''."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _flag(value) -> int:
    return 1 if value else 0


def _required_text(value, field: str) -> str:
    text = _text(value)
    if text is None:
        raise HTTPException(status_code=400, detail=f"{field} must not be empty")
    return text


def _choice(value, allowed: tuple[str, ...], field: str, default: str) -> str:
    text = (_text(value) or default).lower()
    if text not in allowed:
        raise HTTPException(
            status_code=400, detail=f"{field} must be one of: {', '.join(allowed)}"
        )
    return text


def _document_id(conn, member_id: str, document_id: str | None) -> str | None:
    """Resolve an optional source document, rejecting another member's id."""
    doc_id = _text(document_id)
    if doc_id is None:
        return None
    row = conn.execute(
        "SELECT id FROM documents WHERE id = ? AND member_id = ?", (doc_id, member_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="document not found")
    return doc_id


def _condition_id(conn, member_id: str, condition_id: int | None) -> int | None:
    """Resolve an optional parent condition; a foreign id reads as absent."""
    if condition_id is None:
        return None
    row = conn.execute(
        "SELECT 1 FROM conditions WHERE id = ? AND member_id = ?",
        (condition_id, member_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="condition not found")
    return condition_id


def _iso_date_opt(value: str | None, field: str) -> str | None:
    """Blank collapses to None; anything present must be a real YYYY-MM-DD."""
    text = _text(value)
    if text is None:
        return None
    if not _ISO_DATE_RE.fullmatch(text):
        raise HTTPException(status_code=400, detail=f"{field} must be YYYY-MM-DD")
    try:
        date.fromisoformat(text)
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"{field} must be a valid YYYY-MM-DD date"
        )
    return text


def _check_date_span(diagnosed_on: str | None, resolved_on: str | None) -> None:
    """Reject a condition that ends before it started.

    Only two comparable ISO dates are ordered; a legacy free-text date stored
    by AI extraction is never guessed at.
    """
    if not diagnosed_on or not resolved_on:
        return
    if not (
        _ISO_DATE_RE.fullmatch(diagnosed_on) and _ISO_DATE_RE.fullmatch(resolved_on)
    ):
        return
    if diagnosed_on > resolved_on:
        raise HTTPException(
            status_code=400, detail="diagnosed_on must not be after resolved_on"
        )


def _normalize_tracked_biomarkers(items: list[str] | None) -> str:
    """Pinned lab keys -> JSON: trimmed, de-duplicated (case-insensitive),
    order-preserving, capped."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items or []:
        text = _text(item)
        if text is None or text.lower() in seen:
            continue
        seen.add(text.lower())
        cleaned.append(text)
    return json.dumps(cleaned[:_MAX_TRACKED_BIOMARKERS])


def _enrich_conditions(conn, member_id: str, rows: list[dict]) -> list[dict]:
    """Add ``tracked_biomarkers`` + linked document/medication/episode counts."""
    return enrich_conditions(conn, member_id, rows)


def _enrich_medications(conn, member_id: str, rows: list[dict]) -> list[dict]:
    """Add ``condition_name`` next to ``condition_id`` (member-scoped names only)."""
    ids = sorted({row["condition_id"] for row in rows if row.get("condition_id")})
    names: dict[int, str] = {}
    if ids:
        placeholders = ", ".join("?" * len(ids))
        names = {
            row[0]: row[1]
            for row in conn.execute(
                f"SELECT id, name FROM conditions"
                f" WHERE member_id = ? AND id IN ({placeholders})",
                (member_id, *ids),
            ).fetchall()
        }
    out: list[dict] = []
    for row in rows:
        data = dict(row)
        condition_id = data.get("condition_id")
        data["condition_name"] = names.get(condition_id) if condition_id else None
        out.append(data)
    return out


def _day(value) -> str | None:
    """Effective date as ``YYYY-MM-DD`` (timestamps collapse to their date)."""
    text = _text(value)
    return text[:10] if text else None


def _tracked_marker(conn, member_id: str, key: str) -> dict:
    """Chronological readings for one pinned lab key.

    The key matches ``canonical_key``, ``display_name`` or ``raw_name``
    case-insensitively. Only the newest ``_MAX_MARKER_POINTS`` readings are
    returned for the sparkline; ``point_count`` is the full match count.
    """
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT display_name, raw_name, value_num, value_text, unit, status,"
            " observed_on, created_at FROM biomarkers"
            " WHERE member_id = ?"
            " AND (LOWER(canonical_key) = LOWER(?) OR LOWER(display_name) = LOWER(?)"
            " OR LOWER(raw_name) = LOWER(?))"
            " ORDER BY COALESCE(observed_on, created_at) ASC, id ASC",
            (member_id, key, key, key),
        ).fetchall()
    ]
    points = [
        {
            "observed_on": _day(row["observed_on"] or row["created_at"]),
            "value_num": row["value_num"],
            "status": _text(row["status"]),
        }
        for row in rows[-_MAX_MARKER_POINTS:]
    ]
    latest = rows[-1] if rows else None
    return {
        "key": key,
        "display_name": (
            (_text(latest["display_name"]) or _text(latest["raw_name"]) or key)
            if latest
            else key
        ),
        "unit": _text(latest["unit"]) if latest else None,
        "latest_value_num": latest["value_num"] if latest else None,
        "latest_value_text": _text(latest["value_text"]) if latest else None,
        "latest_status": _text(latest["status"]) if latest else None,
        "latest_observed_on": points[-1]["observed_on"] if points else None,
        "point_count": len(rows),
        "points": points,
    }


def _row(conn, table: str, member_id: str, row_id: int) -> dict:
    """One clinical row of THIS member; a cross-member id reads as absent."""
    row = conn.execute(
        f"SELECT * FROM {table} WHERE id = ? AND member_id = ?", (row_id, member_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"{_SINGULAR[table]} not found")
    return dict(row)


def _capture_delete(conn, table: str, member_id: str, row_id: int) -> tuple[str | None, bool]:
    """``(sync_uid, is_demo)`` of a row about to be deleted — read BEFORE the delete."""
    row = conn.execute(
        f"SELECT * FROM {table} WHERE id = ? AND member_id = ?", (row_id, member_id)
    ).fetchone()
    if row is None:
        return None, False
    uid = str(row["sync_uid"] or "") or None
    return uid, is_demo_entity(conn, table, row)


def _apply_patch(conn, table: str, member_id: str, row_id: int, assignments: dict) -> dict:
    """Apply a partial update scoped to one member; 404 when the row is not theirs."""
    if not assignments:
        return _row(conn, table, member_id, row_id)
    assignments = {**assignments, "updated_at": _now()}
    params = [*assignments.values(), row_id, member_id]
    cur = conn.execute(
        f"UPDATE {table} SET {', '.join(f'{column} = ?' for column in assignments)}"
        " WHERE id = ? AND member_id = ?",
        tuple(params),
    )
    conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail=f"{_SINGULAR[table]} not found")
    return _row(conn, table, member_id, row_id)


# ---------------------------------------------------------------------------
# Bodies
# ---------------------------------------------------------------------------


class MedicationCreate(BaseModel):
    name: str
    dose: str | None = None
    route: str | None = None
    frequency: str | None = None
    started_on: str | None = None
    ended_on: str | None = None
    indication: str | None = None
    prescriber: str | None = None
    notes: str | None = None
    active: bool = True
    verified: bool = True
    document_id: str | None = None
    condition_id: int | None = None


class MedicationPatch(BaseModel):
    name: str | None = None
    dose: str | None = None
    route: str | None = None
    frequency: str | None = None
    started_on: str | None = None
    ended_on: str | None = None
    indication: str | None = None
    prescriber: str | None = None
    notes: str | None = None
    active: bool | None = None
    verified: bool | None = None
    document_id: str | None = None
    condition_id: int | None = None


class AllergyCreate(BaseModel):
    substance: str
    reaction: str | None = None
    severity: str | None = None
    noted_on: str | None = None
    notes: str | None = None
    verified: bool = True
    document_id: str | None = None


class AllergyPatch(BaseModel):
    substance: str | None = None
    reaction: str | None = None
    severity: str | None = None
    noted_on: str | None = None
    notes: str | None = None
    verified: bool | None = None
    document_id: str | None = None


class ConditionCreate(BaseModel):
    name: str
    icd10: str | None = None
    diagnosed_on: str | None = None
    resolved_on: str | None = None
    status: str | None = None
    course: str | None = None
    tracked_biomarkers: list[str] | None = None
    notes: str | None = None
    verified: bool = True
    document_id: str | None = None


class ConditionPatch(BaseModel):
    name: str | None = None
    icd10: str | None = None
    diagnosed_on: str | None = None
    resolved_on: str | None = None
    status: str | None = None
    course: str | None = None
    tracked_biomarkers: list[str] | None = None
    notes: str | None = None
    verified: bool | None = None
    document_id: str | None = None


class VitalCreate(BaseModel):
    kind: str
    value_num: float
    observed_at: str
    unit: str | None = None
    notes: str | None = None
    verified: bool = True
    document_id: str | None = None


class ImmunizationCreate(BaseModel):
    vaccine_name: str
    brand_name: str | None = None
    dose_label: str | None = None
    administered_on: str | None = None
    due_on: str | None = None
    status: str | None = None
    lot_number: str | None = None
    provider_org: str | None = None
    notes: str | None = None
    verified: bool = True
    document_id: str | None = None
    vaccine_key: str | None = None
    antigens: list[str] | None = None


class ImmunizationPatch(BaseModel):
    vaccine_name: str | None = None
    brand_name: str | None = None
    dose_label: str | None = None
    administered_on: str | None = None
    due_on: str | None = None
    status: str | None = None
    lot_number: str | None = None
    provider_org: str | None = None
    notes: str | None = None
    verified: bool | None = None
    document_id: str | None = None
    vaccine_key: str | None = None
    antigens: list[str] | None = None


# ---------------------------------------------------------------------------
# Medications
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/medications")
def list_medications(member_id: str, request: Request, active_only: bool = False) -> list[dict]:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        sql = "SELECT * FROM medications WHERE member_id = ?"
        if active_only:
            sql += " AND active = 1"
        rows = [
            dict(row) for row in conn.execute(sql + " ORDER BY id", (member_id,)).fetchall()
        ]
        return _enrich_medications(conn, member_id, rows)
    finally:
        conn.close()


@router.post("/api/members/{member_id}/medications", status_code=201)
def create_medication(member_id: str, body: MedicationCreate, request: Request) -> dict:
    name = _required_text(body.name, "name")
    now = _now()
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document_id = _document_id(conn, member_id, body.document_id)
        condition_id = _condition_id(conn, member_id, body.condition_id)
        cur = conn.execute(
            "INSERT INTO medications (member_id, document_id, condition_id, name, dose,"
            " route, frequency, started_on, ended_on, indication, prescriber, notes,"
            " active, verified, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                member_id,
                document_id,
                condition_id,
                name,
                _text(body.dose),
                _text(body.route),
                _text(body.frequency),
                _text(body.started_on),
                _text(body.ended_on),
                _text(body.indication),
                _text(body.prescriber),
                _text(body.notes),
                _flag(body.active),
                _flag(body.verified),
                now,
                now,
            ),
        )
        conn.commit()
        emit_local_upsert(conn, "medications", cur.lastrowid)
        conn.commit()
        return _enrich_medications(
            conn, member_id, [_row(conn, "medications", member_id, cur.lastrowid)]
        )[0]
    finally:
        conn.close()


@router.patch("/api/members/{member_id}/medications/{med_id}")
def patch_medication(
    member_id: str, med_id: int, body: MedicationPatch, request: Request
) -> dict:
    updates = body.model_dump(exclude_unset=True)
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        assignments: dict = {}
        for key, value in updates.items():
            if key == "name":
                assignments["name"] = _required_text(value, "name")
            elif key in ("active", "verified"):
                assignments[key] = _flag(value)
            elif key == "document_id":
                assignments["document_id"] = _document_id(conn, member_id, value)
            elif key == "condition_id":
                assignments["condition_id"] = _condition_id(conn, member_id, value)
            else:
                assignments[key] = _text(value)
        row = _apply_patch(conn, "medications", member_id, med_id, assignments)
        emit_local_patch(conn, "medications", med_id, assignments)
        conn.commit()
        return _enrich_medications(conn, member_id, [row])[0]
    finally:
        conn.close()


@router.delete("/api/members/{member_id}/medications/{med_id}")
def delete_medication(member_id: str, med_id: int, request: Request) -> dict:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        sync_uid, is_demo = _capture_delete(conn, "medications", member_id, med_id)
        cur = conn.execute(
            "DELETE FROM medications WHERE id = ? AND member_id = ?", (med_id, member_id)
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="medication not found")
        emit_local_delete(conn, "medications", sync_uid, is_demo=is_demo)
        conn.commit()
        return {"deleted": True, "id": med_id}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Allergies
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/allergies")
def list_allergies(member_id: str, request: Request) -> list[dict]:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        rows = conn.execute(
            "SELECT * FROM allergies WHERE member_id = ? ORDER BY id", (member_id,)
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


@router.post("/api/members/{member_id}/allergies", status_code=201)
def create_allergy(member_id: str, body: AllergyCreate, request: Request) -> dict:
    substance = _required_text(body.substance, "substance")
    severity = _choice(body.severity, ALLERGY_SEVERITIES, "severity", "unknown")
    now = _now()
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document_id = _document_id(conn, member_id, body.document_id)
        cur = conn.execute(
            "INSERT INTO allergies (member_id, document_id, substance, reaction, severity,"
            " noted_on, notes, verified, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                member_id,
                document_id,
                substance,
                _text(body.reaction),
                severity,
                _text(body.noted_on),
                _text(body.notes),
                _flag(body.verified),
                now,
                now,
            ),
        )
        conn.commit()
        emit_local_upsert(conn, "allergies", cur.lastrowid)
        conn.commit()
        return _row(conn, "allergies", member_id, cur.lastrowid)
    finally:
        conn.close()


@router.patch("/api/members/{member_id}/allergies/{allergy_id}")
def patch_allergy(
    member_id: str, allergy_id: int, body: AllergyPatch, request: Request
) -> dict:
    updates = body.model_dump(exclude_unset=True)
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        assignments: dict = {}
        for key, value in updates.items():
            if key == "substance":
                assignments["substance"] = _required_text(value, "substance")
            elif key == "severity":
                assignments["severity"] = _choice(
                    value, ALLERGY_SEVERITIES, "severity", "unknown"
                )
            elif key == "verified":
                assignments["verified"] = _flag(value)
            elif key == "document_id":
                assignments["document_id"] = _document_id(conn, member_id, value)
            else:
                assignments[key] = _text(value)
        row = _apply_patch(conn, "allergies", member_id, allergy_id, assignments)
        emit_local_patch(conn, "allergies", allergy_id, assignments)
        conn.commit()
        return row
    finally:
        conn.close()


@router.delete("/api/members/{member_id}/allergies/{allergy_id}")
def delete_allergy(member_id: str, allergy_id: int, request: Request) -> dict:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        sync_uid, is_demo = _capture_delete(conn, "allergies", member_id, allergy_id)
        cur = conn.execute(
            "DELETE FROM allergies WHERE id = ? AND member_id = ?", (allergy_id, member_id)
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="allergy not found")
        emit_local_delete(conn, "allergies", sync_uid, is_demo=is_demo)
        conn.commit()
        return {"deleted": True, "id": allergy_id}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Conditions
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/conditions")
def list_conditions(member_id: str, request: Request) -> list[dict]:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM conditions WHERE member_id = ? ORDER BY id", (member_id,)
            ).fetchall()
        ]
        return _enrich_conditions(conn, member_id, rows)
    finally:
        conn.close()


@router.post("/api/members/{member_id}/conditions", status_code=201)
def create_condition(member_id: str, body: ConditionCreate, request: Request) -> dict:
    name = _required_text(body.name, "name")
    status = _choice(body.status, CONDITION_STATUSES, "status", "active")
    course = _choice(body.course, CONDITION_COURSES, "course", "chronic")
    diagnosed_on = _iso_date_opt(body.diagnosed_on, "diagnosed_on")
    resolved_on = _iso_date_opt(body.resolved_on, "resolved_on")
    _check_date_span(diagnosed_on, resolved_on)
    tracked = _normalize_tracked_biomarkers(body.tracked_biomarkers)
    now = _now()
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document_id = _document_id(conn, member_id, body.document_id)
        cur = conn.execute(
            "INSERT INTO conditions (member_id, document_id, name, icd10, diagnosed_on,"
            " resolved_on, status, course, tracked_biomarkers_json, notes, verified,"
            " created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                member_id,
                document_id,
                name,
                _text(body.icd10),
                diagnosed_on,
                resolved_on,
                status,
                course,
                tracked,
                _text(body.notes),
                _flag(body.verified),
                now,
                now,
            ),
        )
        conn.commit()
        emit_local_upsert(conn, "conditions", cur.lastrowid)
        conn.commit()
        return _enrich_conditions(
            conn, member_id, [_row(conn, "conditions", member_id, cur.lastrowid)]
        )[0]
    finally:
        conn.close()


@router.patch("/api/members/{member_id}/conditions/{condition_id}")
def patch_condition(
    member_id: str, condition_id: int, body: ConditionPatch, request: Request
) -> dict:
    updates = body.model_dump(exclude_unset=True)
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        existing = _row(conn, "conditions", member_id, condition_id)
        assignments: dict = {}
        for key, value in updates.items():
            if key == "name":
                assignments["name"] = _required_text(value, "name")
            elif key == "status":
                assignments["status"] = _choice(value, CONDITION_STATUSES, "status", "active")
            elif key == "course":
                assignments["course"] = _choice(
                    value, CONDITION_COURSES, "course", "chronic"
                )
            elif key == "tracked_biomarkers":
                assignments["tracked_biomarkers_json"] = _normalize_tracked_biomarkers(
                    value
                )
            elif key in ("diagnosed_on", "resolved_on"):
                assignments[key] = _iso_date_opt(value, key)
            elif key == "verified":
                assignments["verified"] = _flag(value)
            elif key == "document_id":
                assignments["document_id"] = _document_id(conn, member_id, value)
            else:
                assignments[key] = _text(value)
        # Patching ONE date still has to agree with the stored other date.
        _check_date_span(
            assignments.get("diagnosed_on", existing["diagnosed_on"]),
            assignments.get("resolved_on", existing["resolved_on"]),
        )
        row = _apply_patch(conn, "conditions", member_id, condition_id, assignments)
        emit_local_patch(conn, "conditions", condition_id, assignments)
        conn.commit()
        return _enrich_conditions(conn, member_id, [row])[0]
    finally:
        conn.close()


@router.delete("/api/members/{member_id}/conditions/{condition_id}")
def delete_condition(member_id: str, condition_id: int, request: Request) -> dict:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        sync_uid, is_demo = _capture_delete(conn, "conditions", member_id, condition_id)
        cur = conn.execute(
            "DELETE FROM conditions WHERE id = ? AND member_id = ?",
            (condition_id, member_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="condition not found")
        emit_local_delete(conn, "conditions", sync_uid, is_demo=is_demo)
        conn.commit()
        return {"deleted": True, "id": condition_id}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Condition <-> document links + condition summary (Phase B)
# ---------------------------------------------------------------------------


@router.post("/api/members/{member_id}/conditions/{condition_id}/documents/{doc_id}")
def attach_condition_document(
    member_id: str, condition_id: int, doc_id: str, request: Request
) -> dict:
    """Idempotent attach. BOTH the condition and the document must belong to
    ``member_id`` — otherwise 404, so no cross-member linking is possible."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _condition_id(conn, member_id, condition_id)
        document_id = _document_id(conn, member_id, doc_id)
        conn.execute(
            "INSERT OR IGNORE INTO condition_documents (condition_id, document_id)"
            " VALUES (?, ?)",
            (condition_id, document_id),
        )
        conn.commit()
        emit_local_link_upsert(conn, "condition_documents", condition_id, document_id)
        conn.commit()
        return {"attached": True, "condition_id": condition_id, "document_id": doc_id}
    finally:
        conn.close()


@router.delete("/api/members/{member_id}/conditions/{condition_id}/documents/{doc_id}")
def detach_condition_document(
    member_id: str, condition_id: int, doc_id: str, request: Request
) -> dict:
    """Idempotent detach; the document itself is never touched."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _condition_id(conn, member_id, condition_id)
        document_id = _document_id(conn, member_id, doc_id)
        parent_uid, document_uid = resolve_link_uids(
            conn, "condition_documents", condition_id, document_id
        )
        is_demo = is_demo_entity(
            conn, "conditions", _row(conn, "conditions", member_id, condition_id)
        ) or is_demo_entity(conn, "documents", document_id)
        conn.execute(
            "DELETE FROM condition_documents WHERE condition_id = ? AND document_id = ?",
            (condition_id, document_id),
        )
        conn.commit()
        emit_local_link_delete(
            conn, "condition_documents", parent_uid, document_uid, is_demo=is_demo
        )
        conn.commit()
        return {"detached": True, "condition_id": condition_id, "document_id": doc_id}
    finally:
        conn.close()


@router.get("/api/members/{member_id}/conditions/{condition_id}/summary")
def condition_summary(member_id: str, condition_id: int, request: Request) -> dict:
    """Everything one condition spans: linked reports, medications, episodes and
    the chronological series of each pinned lab marker."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        condition = _enrich_conditions(
            conn, member_id, [_row(conn, "conditions", member_id, condition_id)]
        )[0]

        doc_ids = sorted(condition_document_ids(conn, member_id, condition_id))
        documents: list[dict] = []
        if doc_ids:
            placeholders = ", ".join("?" * len(doc_ids))
            documents = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, title, report_date, kind, modality, provider_org, status"
                    f" FROM documents WHERE member_id = ? AND id IN ({placeholders})"
                    " ORDER BY COALESCE(report_date, created_at) DESC, id DESC",
                    (member_id, *doc_ids),
                ).fetchall()
            ]

        medications = _enrich_medications(
            conn,
            member_id,
            [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM medications WHERE member_id = ? AND condition_id = ?"
                    " ORDER BY id",
                    (member_id, condition_id),
                ).fetchall()
            ],
        )
        scenarios = [
            dict(row)
            for row in conn.execute(
                "SELECT s.*,"
                " (SELECT COUNT(*) FROM scenario_documents sd"
                "  WHERE sd.scenario_id = s.id) AS document_count"
                " FROM scenarios s"
                " WHERE s.member_id = ? AND s.condition_id = ?"
                " ORDER BY COALESCE(s.started_on, s.created_at) DESC, s.id DESC",
                (member_id, condition_id),
            ).fetchall()
        ]
        return {
            "condition": condition,
            "documents": documents,
            "medications": medications,
            "scenarios": scenarios,
            "tracked_markers": [
                _tracked_marker(conn, member_id, key)
                for key in condition["tracked_biomarkers"]
            ],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Vitals
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/vitals")
def list_vitals(
    member_id: str, request: Request, kind: str | None = Query(default=None)
) -> list[dict]:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        sql = "SELECT * FROM vitals WHERE member_id = ?"
        params: list[object] = [member_id]
        vital_kind = _text(kind)
        if vital_kind is not None:
            sql += " AND LOWER(kind) = LOWER(?)"
            params.append(vital_kind)
        rows = conn.execute(sql + " ORDER BY observed_at ASC, id ASC", tuple(params)).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


@router.post("/api/members/{member_id}/vitals", status_code=201)
def create_vital(member_id: str, body: VitalCreate, request: Request) -> dict:
    kind = normalize_vital_kind(_required_text(body.kind, "kind"))
    observed_at = _required_text(body.observed_at, "observed_at")
    if not math.isfinite(body.value_num):
        raise HTTPException(status_code=400, detail="value_num must be a finite number")
    now = _now()
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document_id = _document_id(conn, member_id, body.document_id)
        cur = conn.execute(
            "INSERT INTO vitals (member_id, document_id, kind, value_num, unit,"
            " observed_at, notes, verified, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                member_id,
                document_id,
                kind,
                float(body.value_num),
                _text(body.unit),
                observed_at,
                _text(body.notes),
                _flag(body.verified),
                now,
                now,
            ),
        )
        conn.commit()
        emit_local_upsert(conn, "vitals", cur.lastrowid)
        conn.commit()
        return _row(conn, "vitals", member_id, cur.lastrowid)
    finally:
        conn.close()


@router.delete("/api/members/{member_id}/vitals/{vital_id}")
def delete_vital(member_id: str, vital_id: int, request: Request) -> dict:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        sync_uid, is_demo = _capture_delete(conn, "vitals", member_id, vital_id)
        cur = conn.execute(
            "DELETE FROM vitals WHERE id = ? AND member_id = ?", (vital_id, member_id)
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="vital not found")
        emit_local_delete(conn, "vitals", sync_uid, is_demo=is_demo)
        conn.commit()
        return {"deleted": True, "id": vital_id}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Immunizations (Phase C)
# ---------------------------------------------------------------------------


def _clean_antigens(items: list[str] | None) -> list[str]:
    """Explicit antigen list -> trimmed, lowercased, de-duplicated, order-preserving."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items or []:
        text = _text(item)
        if text is None:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(key)
    return cleaned


def _enrich_immunization(row) -> dict:
    """``antigens_json`` -> a real ``antigens`` list; ``verified`` -> bool."""
    data = dict(row)
    data.pop("antigens_json", None)
    data["antigens"] = parse_antigens(row)
    data["verified"] = bool(row["verified"])
    return data


@router.get("/api/members/{member_id}/immunizations")
def list_immunizations(member_id: str, request: Request) -> list[dict]:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        rows = conn.execute(
            "SELECT * FROM immunizations WHERE member_id = ?"
            " ORDER BY COALESCE(administered_on, due_on, created_at) DESC, id DESC",
            (member_id,),
        ).fetchall()
        return [_enrich_immunization(row) for row in rows]
    finally:
        conn.close()


@router.get("/api/members/{member_id}/immunizations/status")
def immunization_status(
    member_id: str,
    request: Request,
    schedule: str = Query(default="iap"),
) -> dict:
    """Age-aware IAP / UIP / adult schedule status for this member's doses."""
    key = (_text(schedule) or "iap").lower()
    if key not in VACCINE_SCHEDULES:
        raise HTTPException(
            status_code=400,
            detail=f"schedule must be one of: {', '.join(VACCINE_SCHEDULES)}",
        )
    conn = _db(request)
    try:
        member = get_member(conn, member_id)
        if member is None:
            raise HTTPException(status_code=404, detail="member not found")
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM immunizations WHERE member_id = ?", (member_id,)
            ).fetchall()
        ]
    finally:
        conn.close()
    return evaluate_immunization_schedule(member, rows, schedule=key)


@router.post("/api/members/{member_id}/immunizations", status_code=201)
def create_immunization(member_id: str, body: ImmunizationCreate, request: Request) -> dict:
    vaccine_name = _required_text(body.vaccine_name, "vaccine_name")
    brand_name = _text(body.brand_name)
    status = _choice(body.status, IMMUNIZATION_STATUSES, "status", "completed")
    administered_on = _iso_date_opt(body.administered_on, "administered_on")
    due_on = _iso_date_opt(body.due_on, "due_on")
    normalized = normalize_vaccine(vaccine_name, brand_name)
    antigens = (
        _clean_antigens(body.antigens)
        if body.antigens is not None
        else normalized["antigens"]
    )
    vaccine_key = _text(body.vaccine_key) or normalized["vaccine_key"]
    now = _now()
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        document_id = _document_id(conn, member_id, body.document_id)
        cur = conn.execute(
            "INSERT INTO immunizations (member_id, document_id, vaccine_key,"
            " vaccine_name, brand_name, antigens_json, dose_label, administered_on,"
            " due_on, status, lot_number, provider_org, notes, verified, created_at,"
            " updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                member_id,
                document_id,
                vaccine_key,
                vaccine_name,
                brand_name,
                json.dumps(antigens),
                _text(body.dose_label),
                administered_on,
                due_on,
                status,
                _text(body.lot_number),
                _text(body.provider_org),
                _text(body.notes),
                _flag(body.verified),
                now,
                now,
            ),
        )
        conn.commit()
        emit_local_upsert(conn, "immunizations", cur.lastrowid)
        conn.commit()
        return _enrich_immunization(_row(conn, "immunizations", member_id, cur.lastrowid))
    finally:
        conn.close()


@router.patch("/api/members/{member_id}/immunizations/{imm_id}")
def patch_immunization(
    member_id: str, imm_id: int, body: ImmunizationPatch, request: Request
) -> dict:
    updates = body.model_dump(exclude_unset=True)
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        current = _row(conn, "immunizations", member_id, imm_id)
        assignments: dict = {}
        for key, value in updates.items():
            if key == "vaccine_name":
                assignments["vaccine_name"] = _required_text(value, "vaccine_name")
            elif key == "status":
                assignments["status"] = _choice(
                    value, IMMUNIZATION_STATUSES, "status", current["status"]
                )
            elif key in ("administered_on", "due_on"):
                assignments[key] = _iso_date_opt(value, key)
            elif key == "verified":
                assignments["verified"] = _flag(value)
            elif key == "document_id":
                assignments["document_id"] = _document_id(conn, member_id, value)
            elif key == "antigens":
                assignments["antigens_json"] = json.dumps(_clean_antigens(value))
            else:
                assignments[key] = _text(value)
        # A renamed vaccine / brand re-resolves its antigens unless the patch
        # states them explicitly.
        if ("vaccine_name" in updates or "brand_name" in updates) and (
            "antigens" not in updates
        ):
            normalized = normalize_vaccine(
                assignments.get("vaccine_name", current["vaccine_name"]),
                assignments.get("brand_name", current["brand_name"]),
            )
            assignments["antigens_json"] = json.dumps(normalized["antigens"])
            if "vaccine_key" not in updates:
                assignments["vaccine_key"] = normalized["vaccine_key"]
        row = _apply_patch(conn, "immunizations", member_id, imm_id, assignments)
        emit_local_patch(conn, "immunizations", imm_id, assignments)
        conn.commit()
        return _enrich_immunization(row)
    finally:
        conn.close()


@router.delete("/api/members/{member_id}/immunizations/{imm_id}")
def delete_immunization(member_id: str, imm_id: int, request: Request) -> dict:
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        sync_uid, is_demo = _capture_delete(conn, "immunizations", member_id, imm_id)
        cur = conn.execute(
            "DELETE FROM immunizations WHERE id = ? AND member_id = ?",
            (imm_id, member_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="immunization not found")
        emit_local_delete(conn, "immunizations", sync_uid, is_demo=is_demo)
        conn.commit()
        return {"deleted": True, "id": imm_id}
    finally:
        conn.close()
