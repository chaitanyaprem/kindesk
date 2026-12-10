"""Member CRUD endpoints (all require the household session)."""
from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import require_auth
from ..agent import build_member_brief, build_member_overview
from ..db import (
    create_member,
    delete_member_with_cleanup,
    get_connection,
    get_member,
    list_members,
    update_member,
)

router = APIRouter(
    prefix="/api/members",
    tags=["members"],
    dependencies=[Depends(require_auth)],
)


class MemberCreate(BaseModel):
    name: str
    former_names: list[str] = Field(default_factory=list)
    relationship: str | None = None
    birth_year: int | None = None
    blood_group: str | None = None
    date_of_birth: str | None = None
    sex_at_birth: str | None = None
    avatar_color: str | None = None
    allergies: list[str] = Field(default_factory=list)
    medications: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)


class MemberPatch(BaseModel):
    name: str | None = None
    former_names: list[str] | None = None
    keep_previous_name: bool | None = None
    relationship: str | None = None
    birth_year: int | None = None
    blood_group: str | None = None
    date_of_birth: str | None = None
    sex_at_birth: str | None = None
    avatar_color: str | None = None
    allergies: list[str] | None = None
    medications: list[str] | None = None
    conditions: list[str] | None = None


def _require_valid_name(name: str | None) -> None:
    if name is None or not str(name).strip():
        raise HTTPException(status_code=400, detail="name must not be empty")


def _validate_birth_year(birth_year: int | None) -> None:
    if birth_year is None:
        return
    current_year = date.today().year
    if not (1900 <= birth_year <= current_year):
        raise HTTPException(
            status_code=400,
            detail=f"birth_year must be between 1900 and {current_year}",
        )


def _db(request: Request):
    return get_connection(request.app.state.settings.db_path)


@router.get("")
def list_members_route(request: Request) -> list[dict]:
    conn = _db(request)
    try:
        return list_members(conn)
    finally:
        conn.close()


@router.post("", status_code=201)
def create_member_route(body: MemberCreate, request: Request) -> dict:
    _require_valid_name(body.name)
    _validate_birth_year(body.birth_year)
    member_id = uuid.uuid4().hex
    conn = _db(request)
    try:
        return create_member(
            conn,
            member_id,
            name=body.name,
            former_names=body.former_names,
            relationship=body.relationship,
            birth_year=body.birth_year,
            blood_group=body.blood_group,
            date_of_birth=body.date_of_birth,
            sex_at_birth=body.sex_at_birth,
            avatar_color=body.avatar_color,
            allergies=body.allergies,
            medications=body.medications,
            conditions=body.conditions,
        )
    finally:
        conn.close()


@router.get("/{member_id}")
def get_member_route(member_id: str, request: Request) -> dict:
    conn = _db(request)
    try:
        member = get_member(conn, member_id)
    finally:
        conn.close()
    if member is None:
        raise HTTPException(status_code=404, detail="member not found")
    return member


@router.patch("/{member_id}")
def patch_member_route(member_id: str, body: MemberPatch, request: Request) -> dict:
    # Partial update: only explicitly provided fields change. Nullable fields
    # (relationship, birth_year, sex_at_birth, avatar_color) can be cleared by
    # sending an explicit null; name is NOT NULL in the schema, so a blank or
    # null name is rejected instead of written.
    updates = body.model_dump(exclude_unset=True)
    if "name" in updates:
        _require_valid_name(updates["name"])
    if "birth_year" in updates:
        _validate_birth_year(updates["birth_year"])
    conn = _db(request)
    try:
        member = update_member(conn, member_id, updates)
    finally:
        conn.close()
    if member is None:
        raise HTTPException(status_code=404, detail="member not found")
    return member


@router.delete("/{member_id}")
def delete_member_route(member_id: str, request: Request) -> dict:
    settings = request.app.state.settings
    deleted = delete_member_with_cleanup(
        settings.db_path, Path(settings.data_dir), member_id
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="member not found")
    return {"deleted": True, "id": member_id}


@router.get("/{member_id}/overview")
def get_member_overview(member_id: str, request: Request):
    """Hero headline + key range-bar marker cards + recent documents +
    auto-prepped doctor questions for the Overview view."""
    conn = _db(request)
    try:
        return build_member_overview(conn, member_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="member not found")
    finally:
        conn.close()


@router.get("/{member_id}/brief")
def get_member_brief(member_id: str, request: Request):
    """Structured payload for the printable 1-Page Doctor Visit Brief."""
    conn = _db(request)
    try:
        return build_member_brief(conn, member_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="member not found")
    finally:
        conn.close()
