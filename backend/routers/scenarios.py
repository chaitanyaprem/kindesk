"""Clinical episodes / scenarios (P5): member-scoped grouping of documents.

Every route requires the household session AND is strictly scoped by
``member_id`` — member B can never read or mutate member A's episodes, and an
attachment is refused unless BOTH the scenario and the document belong to the
member in the path (404, not 403, so existence is not leaked).
"""
from __future__ import annotations

from datetime import datetime, timezone
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..auth import require_auth
from ..db import SCENARIO_STATUSES, get_connection, get_member
from ..sync_fold import (
    emit_local_delete,
    emit_local_link_delete,
    emit_local_link_upsert,
    emit_local_patch,
    emit_local_upsert,
    is_demo_entity,
    resolve_link_uids,
)

router = APIRouter(tags=["scenarios"], dependencies=[Depends(require_auth)])

_SELECT_SQL = (
    "SELECT s.*, c.name AS condition_name,"
    " (SELECT COUNT(*) FROM scenario_documents sd WHERE sd.scenario_id = s.id)"
    " AS document_count"
    " FROM scenarios s"
    " LEFT JOIN conditions c ON c.id = s.condition_id AND c.member_id = s.member_id"
    " WHERE s.member_id = ?"
)

# Active episodes first, then monitoring, resolved, and anything else (archived).
_ORDER_SQL = (
    " ORDER BY CASE s.status WHEN 'active' THEN 0 WHEN 'monitoring' THEN 1"
    " WHEN 'resolved' THEN 2 ELSE 3 END,"
    " COALESCE(s.started_on, s.created_at) DESC, s.id DESC"
)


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


def _require_scenario(conn, member_id: str, scenario_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM scenarios WHERE id = ? AND member_id = ?", (scenario_id, member_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="scenario not found")
    return dict(row)


def _require_document(conn, member_id: str, doc_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM documents WHERE id = ? AND member_id = ?", (doc_id, member_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="document not found")


def _condition_id(conn, member_id: str, condition_id: int | None) -> int | None:
    """Optional parent long-term condition; another member's id reads as absent."""
    if condition_id is None:
        return None
    row = conn.execute(
        "SELECT 1 FROM conditions WHERE id = ? AND member_id = ?",
        (condition_id, member_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="condition not found")
    return condition_id


def _scenario(conn, member_id: str, scenario_id: int) -> dict:
    row = conn.execute(
        _SELECT_SQL + " AND s.id = ?", (member_id, scenario_id)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="scenario not found")
    return dict(row)


def _text(value) -> str | None:
    """Blank strings collapse to None so payloads never carry ''."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _status(value) -> str:
    """Closed vocabulary — anything outside SCENARIO_STATUSES is a 400."""
    text = (_text(value) or "").lower()
    if text not in SCENARIO_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"status must be one of: {', '.join(SCENARIO_STATUSES)}",
        )
    return text


# ---------------------------------------------------------------------------
# Bodies
# ---------------------------------------------------------------------------


class ScenarioCreate(BaseModel):
    title: str | None = None
    description: str | None = None
    started_on: str | None = None
    ended_on: str | None = None
    status: str | None = None
    color: str | None = None
    condition_id: int | None = None


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _iso_date(value: str | None, field_name: str) -> str | None:
    text = _text(value)
    if text is None:
        return None
    if not _ISO_DATE_RE.fullmatch(text):
        raise HTTPException(
            status_code=400, detail=f"{field_name} must be YYYY-MM-DD"
        )
    return text


class ScenarioPatch(BaseModel):
    title: str | None = None
    description: str | None = None
    started_on: str | None = None
    ended_on: str | None = None
    status: str | None = None
    color: str | None = None
    condition_id: int | None = None


class BulkAttachBody(BaseModel):
    document_ids: list[str]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/scenarios")
def list_scenarios(member_id: str, request: Request):
    """This member's episodes, most actionable first, each with ``document_count``."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        rows = conn.execute(_SELECT_SQL + _ORDER_SQL, (member_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.get("/api/members/{member_id}/scenarios/matching-documents")
def list_matching_documents(
    member_id: str,
    request: Request,
    started_on: str | None = None,
    ended_on: str | None = None,
    scenario_id: int | None = None,
):
    """Preview this member's dated documents falling within ``[started_on, ended_on]``.

    Either bound may be omitted (open-ended range). Only documents with an
    explicit ``report_date`` match. When ``scenario_id`` is provided (and owned
    by ``member_id``), each row carries ``already_attached``.
    """
    start = _iso_date(started_on, "started_on")
    end = _iso_date(ended_on, "ended_on")
    if start and end and start > end:
        raise HTTPException(
            status_code=400, detail="started_on must not be after ended_on"
        )

    conn = _db(request)
    try:
        _require_member(conn, member_id)
        attached_ids: set[str] = set()
        if scenario_id is not None:
            _require_scenario(conn, member_id, scenario_id)
            attached_ids = {
                r["document_id"]
                for r in conn.execute(
                    "SELECT document_id FROM scenario_documents WHERE scenario_id = ?",
                    (scenario_id,),
                ).fetchall()
            }
        if start is None and end is None:
            return {"started_on": None, "ended_on": None, "documents": []}

        sql = (
            "SELECT id, title, report_date, kind, modality, provider_org"
            " FROM documents"
            " WHERE member_id = ?"
            "   AND report_date IS NOT NULL"
            "   AND LENGTH(TRIM(report_date)) >= 10"
        )
        params: list = [member_id]
        if start is not None:
            sql += " AND substr(TRIM(report_date), 1, 10) >= ?"
            params.append(start)
        if end is not None:
            sql += " AND substr(TRIM(report_date), 1, 10) <= ?"
            params.append(end)
        sql += " ORDER BY substr(TRIM(report_date), 1, 10) DESC, created_at DESC, id DESC"
        rows = conn.execute(sql, tuple(params)).fetchall()
        docs = [
            {
                **dict(r),
                "already_attached": r["id"] in attached_ids,
            }
            for r in rows
        ]
        return {"started_on": start, "ended_on": end, "documents": docs}
    finally:
        conn.close()


@router.post("/api/members/{member_id}/scenarios", status_code=201)
def create_scenario(member_id: str, body: ScenarioCreate, request: Request):
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        title = _text(body.title)
        if title is None:
            raise HTTPException(status_code=400, detail="title must not be empty")
        status = "active" if body.status is None else _status(body.status)
        condition_id = _condition_id(conn, member_id, body.condition_id)
        now = _now()
        cursor = conn.execute(
            "INSERT INTO scenarios (member_id, condition_id, title, description,"
            " started_on, ended_on, status, color, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                member_id,
                condition_id,
                title,
                _text(body.description),
                _text(body.started_on),
                _text(body.ended_on),
                status,
                _text(body.color),
                now,
                now,
            ),
        )
        conn.commit()
        emit_local_upsert(conn, "scenarios", cursor.lastrowid)
        conn.commit()
        return _scenario(conn, member_id, cursor.lastrowid)
    finally:
        conn.close()


@router.patch("/api/members/{member_id}/scenarios/{scenario_id}")
def patch_scenario(
    member_id: str, scenario_id: int, body: ScenarioPatch, request: Request
):
    """Partial update: only fields present in the body are touched."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_scenario(conn, member_id, scenario_id)

        patch = body.model_dump(exclude_unset=True)
        updates: dict = {}
        if "title" in patch:
            title = _text(patch["title"])
            if title is None:
                raise HTTPException(status_code=400, detail="title cannot be blank")
            updates["title"] = title
        if "status" in patch:
            updates["status"] = _status(patch["status"])
        if "condition_id" in patch:
            updates["condition_id"] = _condition_id(
                conn, member_id, patch["condition_id"]
            )
        for field in ("description", "started_on", "ended_on", "color"):
            if field in patch:
                updates[field] = _text(patch[field])

        if updates:
            updates["updated_at"] = _now()
            set_clause = ", ".join(f"{column} = ?" for column in updates)
            conn.execute(
                f"UPDATE scenarios SET {set_clause} WHERE id = ? AND member_id = ?",
                (*updates.values(), scenario_id, member_id),
            )
            conn.commit()
            emit_local_patch(conn, "scenarios", scenario_id, updates)
            conn.commit()
        return _scenario(conn, member_id, scenario_id)
    finally:
        conn.close()


@router.delete("/api/members/{member_id}/scenarios/{scenario_id}")
def delete_scenario(member_id: str, scenario_id: int, request: Request):
    """Delete the episode only — the FK cascade drops ``scenario_documents``
    rows and never touches a document."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        existing = _require_scenario(conn, member_id, scenario_id)
        sync_uid = str(existing.get("sync_uid") or "") or None
        is_demo = is_demo_entity(conn, "scenarios", existing)
        conn.execute(
            "DELETE FROM scenarios WHERE id = ? AND member_id = ?", (scenario_id, member_id)
        )
        conn.commit()
        emit_local_delete(conn, "scenarios", sync_uid, is_demo=is_demo)
        conn.commit()
        return {"deleted": True, "id": scenario_id}
    finally:
        conn.close()


@router.post("/api/members/{member_id}/scenarios/{scenario_id}/documents/bulk")
def bulk_attach_documents(
    member_id: str, scenario_id: int, body: BulkAttachBody, request: Request
):
    """Attach multiple member-owned documents to an episode in one transaction.

    Unknown or cross-member document IDs are silently skipped so existence is
    never leaked across members.
    """
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_scenario(conn, member_id, scenario_id)
        attached = 0
        seen: set[str] = set()
        for raw_id in body.document_ids:
            doc_id = (raw_id or "").strip()
            if not doc_id or doc_id in seen:
                continue
            seen.add(doc_id)
            owned = conn.execute(
                "SELECT 1 FROM documents WHERE id = ? AND member_id = ?",
                (doc_id, member_id),
            ).fetchone()
            if owned is None:
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO scenario_documents (scenario_id, document_id)"
                " VALUES (?, ?)",
                (scenario_id, doc_id),
            )
            if cur.rowcount > 0:
                attached += 1
                emit_local_link_upsert(conn, "scenario_documents", scenario_id, doc_id)
                conn.commit()
        conn.commit()
        return {
            "attached": attached,
            "scenario_id": scenario_id,
            "scenario": _scenario(conn, member_id, scenario_id),
        }
    finally:
        conn.close()


@router.post("/api/members/{member_id}/scenarios/{scenario_id}/documents/{doc_id}")
def attach_document(
    member_id: str, scenario_id: int, doc_id: str, request: Request
):
    """Idempotent attach. BOTH the scenario and the document must belong to
    ``member_id`` — otherwise 404, so no cross-member grouping is possible."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_scenario(conn, member_id, scenario_id)
        _require_document(conn, member_id, doc_id)
        conn.execute(
            "INSERT OR IGNORE INTO scenario_documents (scenario_id, document_id)"
            " VALUES (?, ?)",
            (scenario_id, doc_id),
        )
        conn.commit()
        emit_local_link_upsert(conn, "scenario_documents", scenario_id, doc_id)
        conn.commit()
        return {"attached": True, "scenario_id": scenario_id, "document_id": doc_id}
    finally:
        conn.close()


@router.delete("/api/members/{member_id}/scenarios/{scenario_id}/documents/{doc_id}")
def detach_document(
    member_id: str, scenario_id: int, doc_id: str, request: Request
):
    """Idempotent detach; the document itself is never touched."""
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        _require_scenario(conn, member_id, scenario_id)
        parent_uid, document_uid = resolve_link_uids(
            conn, "scenario_documents", scenario_id, doc_id
        )
        is_demo = is_demo_entity(
            conn, "scenarios", _require_scenario(conn, member_id, scenario_id)
        ) or is_demo_entity(conn, "documents", doc_id)
        conn.execute(
            "DELETE FROM scenario_documents WHERE scenario_id = ? AND document_id = ?",
            (scenario_id, doc_id),
        )
        conn.commit()
        emit_local_link_delete(
            conn, "scenario_documents", parent_uid, document_uid, is_demo=is_demo
        )
        conn.commit()
        return {"detached": True, "scenario_id": scenario_id, "document_id": doc_id}
    finally:
        conn.close()
