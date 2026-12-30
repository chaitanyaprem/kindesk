"""Logos phase 2a — ``sync_uid`` (UUIDv7), hybrid logical clocks and the event fold.

The engine stays the only reader/writer of SQLite. Every synced row carries an
immutable ``sync_uid``; events reference ``sync_uid`` only, so two devices that
inserted the same local ``AUTOINCREMENT`` id still fold to the same logical row.

This module is deliberately dependency-free (stdlib + :mod:`backend.db` /
:mod:`backend.vault`) and never disables ``PRAGMA foreign_keys``: an event whose
parent has not landed yet is buffered in ``sync_deferred_events`` and replayed
when the parent arrives.
"""
from __future__ import annotations

import functools
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from .db import (
    _LEGACY_CLINICAL_LISTS,
    SYNCED_ENTITY_TABLES,
    delete_document_fts,
    delete_member_documents_fts,
    mark_typed_lists_handled,
    reconcile_member_document_mismatches,
    sync_document_fts,
)
from .vault import delete_member_files

logger = logging.getLogger("kindesk.sync")

# Maximum number of events buffered in ``sync_deferred_events`` before a new
# event that would defer is rejected instead (M11 — bounded queue).
MAX_DEFERRED_EVENTS = 5000

# A remote clock further than this into the future is rejected outright (B7):
# otherwise one peer could pin every other vault's HLC far ahead forever.
MAX_HLC_FUTURE_DRIFT_MS = 300_000

# The canonical HLC prints its counter in exactly six digits, so 999_999 is the
# largest representable counter. A local increment that would overflow carries
# into the next millisecond instead, and a remote counter is capped a little
# lower so an accepted remote clock can never push us past the ceiling.
MAX_HLC_COUNTER = 999_999
MAX_REMOTE_HLC_COUNTER = 999_000

# Largest id-only page (``/sync/event-ids``): ids are small, so a far larger page
# than the payload-bearing pull surface keeps a catch-up scan cheap.
MAX_SYNC_EVENT_IDS_LIMIT = 10_000

# Default byte budget for one ``/sync/events`` page (the C++ core asks for a
# bounded page; a page that would exceed it is truncated with ``has_more``).
DEFAULT_SYNC_PAGE_MAX_BYTES = 8 * 1024 * 1024

__all__ = [
    "SYNCED_ENTITY_TABLES",
    "TABLE_META",
    "JOIN_META",
    "MAX_DEFERRED_EVENTS",
    "MAX_HLC_FUTURE_DRIFT_MS",
    "generate_uuid7",
    "is_valid_sync_uid",
    "is_safe_vault_relpath",
    "resolve_vault_member_relpath",
    "collect_cascade_descendants",
    "ensure_device_id",
    "hlc_tick",
    "hlc_receive",
    "compare_clocks",
    "backfill_sync_uids",
    "canonical_json",
    "enable_sync_capture",
    "add_typed_list_items",
    "record_existing_rows",
    "sync_in_use",
    "is_demo_entity",
    "emit_genesis_events",
    "apply_sync_events",
    "canonical_synced_state",
    "ensure_row_sync_uid",
    "resolve_link_uids",
    "collect_descendant_sync_uids",
    "emit_local_upsert",
    "emit_local_patch",
    "emit_local_delete",
    "emit_local_hard_delete",
    "emit_local_link_upsert",
    "emit_local_link_delete",
    "emit_local_extraction_completed",
    "list_sync_events",
    "list_sync_event_ids",
    "MAX_SYNC_EVENT_IDS_LIMIT",
    "DEFAULT_SYNC_PAGE_MAX_BYTES",
]


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Monotonic RFC 9562 UUIDv7
# ---------------------------------------------------------------------------

_UUID7_LOCK = threading.Lock()
_UUID7_LAST_MS = 0
_UUID7_COUNTER = 0
_MAX_48 = (1 << 48) - 1
_MAX_12 = 0xFFF
_MAX_62 = (1 << 62) - 1


def generate_uuid7() -> str:
    """A UUIDv7 whose lexicographic order is strictly increasing per process.

    48-bit Unix milliseconds, version ``0b0111``, a 12-bit counter that advances
    on every call inside the same millisecond, variant ``0b10`` and 62 CSPRNG
    bits. Rapid calls never collide and never sort backwards.
    """
    global _UUID7_LAST_MS, _UUID7_COUNTER
    with _UUID7_LOCK:
        now_ms = int(time.time() * 1000)
        if now_ms > _UUID7_LAST_MS:
            _UUID7_LAST_MS = now_ms
            _UUID7_COUNTER = 0
        else:
            _UUID7_COUNTER += 1
            if _UUID7_COUNTER > _MAX_12:
                # Counter exhausted: borrow the next millisecond so ordering holds.
                _UUID7_LAST_MS += 1
                _UUID7_COUNTER = 0
        millis = _UUID7_LAST_MS & _MAX_48
        counter = _UUID7_COUNTER
    random_bits = int.from_bytes(os.urandom(8), "big") & _MAX_62
    value = (
        (millis << 80)
        | (0x7 << 76)
        | (counter << 64)
        | (0b10 << 62)
        | random_bits
    )
    return str(uuid.UUID(int=value))


_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def is_valid_sync_uid(val: object) -> bool:
    """True only for a canonical lowercase UUID (what ``generate_uuid7`` mints).

    Strict on purpose (B3): a loose token regex let a crafted ``sync_uid`` act as
    a substring key inside the log purge and the join-clock keys.
    """
    return isinstance(val, str) and bool(_UUID_RE.fullmatch(val))


# ---------------------------------------------------------------------------
# Vault path containment (B1 / B5)
# ---------------------------------------------------------------------------

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_FILE_UUID_RE = re.compile(r"^[0-9a-fA-F-]{16,64}$")
_LOCAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def is_valid_file_uuid(value: object) -> bool:
    """True for a plain hex/dash token; never a glob pattern or path (B5)."""
    return isinstance(value, str) and bool(_FILE_UUID_RE.fullmatch(value))


def is_safe_local_id(value: object) -> bool:
    """True for a member/document id usable as a single path segment (B5)."""
    return isinstance(value, str) and bool(_LOCAL_ID_RE.fullmatch(value))


def is_safe_vault_relpath(value: object) -> bool:
    """True for ``None`` or a relative ``files/<segment>/<segment…>`` path.

    Rejects absolute paths, backslashes, NUL bytes, ``.``/``..`` segments and any
    segment outside ``[A-Za-z0-9._-]`` — the exact shape the vault writes.
    """
    if value is None:
        return True
    if not isinstance(value, str) or not value:
        return False
    if "\\" in value or "\x00" in value or value.startswith("/"):
        return False
    segments = value.split("/")
    if len(segments) < 3 or segments[0] != "files":
        return False
    for segment in segments[1:]:
        if segment in ("", ".", "..") or not _SAFE_SEGMENT_RE.fullmatch(segment):
            return False
    return True


def resolve_vault_member_relpath(
    data_dir: Path, member_id: object, relpath: object
) -> Path:
    """Resolve ``relpath`` strictly inside ``<data_dir>/files/<member_id>``.

    Raises ``ValueError`` when the stored path is malformed, escapes the member
    directory, or is a symlink pointing outside it. Callers turn that into a
    404 (router) or skip the page (ingestion) — never a file read.
    """
    if not is_safe_local_id(member_id):
        raise ValueError("invalid member id")
    if not is_safe_vault_relpath(relpath):
        raise ValueError("unsafe vault relpath")
    files_root = (Path(data_dir) / "files").resolve()
    member_dir = (files_root / str(member_id)).resolve()
    try:
        member_dir.relative_to(files_root)
    except ValueError:
        raise ValueError("member directory escapes the vault") from None
    resolved = (Path(data_dir) / str(relpath)).resolve()
    try:
        resolved.relative_to(files_root)
        resolved.relative_to(member_dir)
    except ValueError:
        raise ValueError("relpath escapes the member directory") from None
    return resolved



# ---------------------------------------------------------------------------
# Hybrid logical clock
# ---------------------------------------------------------------------------

_HLC_RE = re.compile(r"^(\d{16})-(\d{6})-([A-Za-z0-9_.:-]{1,64})$")

_DEVICE_ID_KEY = "device_id"
_LAST_HLC_KEY = "last_hlc"
_CAPTURE_KEY = "capture"
# Fixed for good: devices must derive the same ids.
_PROFILE_LIST_NAMESPACE = uuid.UUID("6f1b0c5e-7f0e-4c55-9a53-0f6a3f3f8a21")


def format_hlc(wall_ms: int, counter: int, device_id: str) -> str:
    """Fixed-width canonical HLC: string order == (wall_ms, counter, device_id)."""
    return f"{int(wall_ms):016d}-{int(counter):06d}-{device_id}"


def _carry_hlc(wall_ms: int, counter: int) -> tuple[int, int]:
    """Keep the six-digit counter inside ``000000..999999`` without regressing.

    An increment past :data:`MAX_HLC_COUNTER` carries into the next millisecond
    with counter ``0``, which is still strictly greater than the previous clock
    (the wall component wins over the counter in the canonical order).
    """
    if counter > MAX_HLC_COUNTER:
        return int(wall_ms) + 1, 0
    return int(wall_ms), int(counter)


def parse_hlc(hlc: str) -> tuple[int, int, str] | None:
    if not isinstance(hlc, str):
        return None
    match = _HLC_RE.match(hlc)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), match.group(3)


def _ensure_sync_meta(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sync_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )


def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return str(row[0]) if row and row[0] else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    _ensure_sync_meta(conn)
    conn.execute(
        "INSERT INTO sync_meta(key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def ensure_device_id(conn: sqlite3.Connection, *, commit: bool = True) -> str:
    """Read (or mint once) this vault's persistent 16-char hex device id."""
    existing = _get_meta(conn, _DEVICE_ID_KEY)
    if existing:
        return existing
    _ensure_sync_meta(conn)
    conn.execute(
        "INSERT INTO sync_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
        (_DEVICE_ID_KEY, secrets.token_hex(8)),
    )
    if commit:
        conn.commit()
    return _get_meta(conn, _DEVICE_ID_KEY) or ""


def enable_sync_capture(conn: sqlite3.Connection, *, commit: bool = True) -> None:
    """Start recording local changes in this vault. It stays on for good."""
    conn.execute(
        "INSERT OR IGNORE INTO sync_meta(key, value) VALUES (?, '1')", (_CAPTURE_KEY,)
    )
    if commit:
        conn.commit()


def sync_in_use(conn: sqlite3.Connection) -> bool:
    """True once this vault has run in Logos mode or holds sync history.

    A KinDesk that never syncs records nothing, so its vault does not keep a second
    copy of every record. When sync starts, ``emit_genesis_events`` adds the rows
    that already exist; from then on a missed change would never reach a peer.
    """
    return (
        conn.execute(
            "SELECT EXISTS(SELECT 1 FROM sync_meta WHERE key = ?)"
            " OR EXISTS(SELECT 1 FROM sync_events)",
            (_CAPTURE_KEY,),
        ).fetchone()[0]
        == 1
    )


def hlc_tick(conn: sqlite3.Connection, *, commit: bool = True) -> str:
    """Advance the local HLC. Never regresses, even if the wall clock moves back."""
    device = ensure_device_id(conn, commit=False)
    last = parse_hlc(_get_meta(conn, _LAST_HLC_KEY) or "")
    wall = int(time.time() * 1000)
    if last is None or wall > last[0]:
        new_wall, new_counter = wall, 0
    else:
        new_wall, new_counter = last[0], last[1] + 1
    new_wall, new_counter = _carry_hlc(new_wall, new_counter)
    hlc = format_hlc(new_wall, new_counter, device)
    _set_meta(conn, _LAST_HLC_KEY, hlc)
    if commit:
        conn.commit()
    return hlc


def hlc_receive(
    conn: sqlite3.Connection, remote_hlc: str, *, commit: bool = True
) -> str:
    """Merge a remote HLC into the local one and return the advanced local HLC."""
    parsed = parse_hlc(remote_hlc)
    if parsed is None:
        raise ValueError("invalid remote hlc")
    device = ensure_device_id(conn, commit=False)
    last = parse_hlc(_get_meta(conn, _LAST_HLC_KEY) or "")
    wall = int(time.time() * 1000)
    remote_wall, remote_counter, _ = parsed
    if last is None:
        new_wall = max(wall, remote_wall)
        new_counter = remote_counter + 1 if new_wall == remote_wall else 0
    else:
        local_wall, local_counter, _ = last
        new_wall = max(wall, local_wall, remote_wall)
        if new_wall == local_wall and new_wall == remote_wall:
            new_counter = max(local_counter, remote_counter) + 1
        elif new_wall == local_wall:
            new_counter = local_counter + 1
        elif new_wall == remote_wall:
            new_counter = remote_counter + 1
        else:
            new_counter = 0
    new_wall, new_counter = _carry_hlc(new_wall, new_counter)
    hlc = format_hlc(new_wall, new_counter, device)
    _set_meta(conn, _LAST_HLC_KEY, hlc)
    if commit:
        conn.commit()
    return hlc


def compare_clocks(
    hlc_a: str, event_id_a: str, hlc_b: str, event_id_b: str
) -> int:
    """Deterministic total order over ``(hlc, event_id)``: -1, 0 or 1."""
    key_a = (str(hlc_a or ""), str(event_id_a or ""))
    key_b = (str(hlc_b or ""), str(event_id_b or ""))
    return (key_a > key_b) - (key_a < key_b)


# ---------------------------------------------------------------------------
# Canonical JSON + sync_uid backfill
# ---------------------------------------------------------------------------


def canonical_json(obj: dict) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def backfill_sync_uids(conn: sqlite3.Connection) -> int:
    """Give every row without a ``sync_uid`` a fresh UUIDv7. Idempotent."""
    total = 0
    for table in SYNCED_ENTITY_TABLES:
        try:
            rows = conn.execute(
                f"SELECT rowid FROM {table}"
                " WHERE sync_uid IS NULL OR sync_uid = '' ORDER BY rowid ASC"
            ).fetchall()
        except sqlite3.OperationalError:
            continue  # table not created yet (pre-schema call)
        for (rowid,) in rows:
            conn.execute(
                f"UPDATE {table} SET sync_uid = ? WHERE rowid = ?",
                (generate_uuid7(), rowid),
            )
            total += 1
    if total:
        conn.commit()
    return total


# ---------------------------------------------------------------------------
# Table metadata registry
# ---------------------------------------------------------------------------


class TableMeta:
    """Everything the fold needs to know about one synced entity table."""

    __slots__ = (
        "table",
        "pk_col",
        "pk_is_text",
        "fk_refs",
        "synced_columns",
        "has_verified",
        "patchable",
    )

    def __init__(
        self,
        table: str,
        pk_col: str,
        pk_is_text: bool,
        fk_refs: dict[str, tuple[str, str, bool]],
        synced_columns: tuple[str, ...],
        has_verified: bool = False,
        patchable: bool = True,
    ) -> None:
        self.table = table
        self.pk_col = pk_col
        self.pk_is_text = pk_is_text
        self.fk_refs = fk_refs
        self.synced_columns = synced_columns
        self.has_verified = has_verified
        self.patchable = patchable

    @property
    def member_col(self) -> str | None:
        ref = self.fk_refs.get("member_sync_uid")
        return ref[0] if ref else None

    @property
    def document_col(self) -> str | None:
        ref = self.fk_refs.get("document_sync_uid")
        return ref[0] if ref else None


_MEMBER_REF = ("member_id", "members", True)
_DOC_REQUIRED = ("document_id", "documents", True)
_DOC_OPTIONAL = ("document_id", "documents", False)
_CONDITION_OPTIONAL = ("condition_id", "conditions", False)
_SERIES_REQUIRED = ("series_id", "dicom_series", True)

TABLE_META: dict[str, TableMeta] = {
    "members": TableMeta(
        "members",
        "id",
        True,
        {},
        (
            "name",
            "former_names_json",
            "relationship",
            "birth_year",
            "blood_group",
            "date_of_birth",
            "sex_at_birth",
            "avatar_color",
            "allergies_json",
            "medications_json",
            "conditions_json",
            "is_demo",
            "created_at",
            "updated_at",
        ),
    ),
    "documents": TableMeta(
        "documents",
        "id",
        True,
        {"member_sync_uid": _MEMBER_REF},
        (
            "kind",
            "modality",
            "title",
            "original_filename",
            "mime_type",
            "file_uuid",
            "page_count",
            "report_date",
            "extracted_patient_name",
            "patient_mismatch",
            "patient_mismatch_note",
            "summary",
            "notes",
            "sha256",
            "structured_notes_json",
            "reasoning_trace",
            "provider_org",
            "status",
            "error_message",
            "llm_tier_used",
            "is_demo",
            "created_at",
            "updated_at",
        ),
    ),
    "document_pages": TableMeta(
        "document_pages",
        "id",
        False,
        {"document_sync_uid": _DOC_REQUIRED},
        ("page_num", "image_relpath", "extracted_text"),
    ),
    "biomarkers": TableMeta(
        "biomarkers",
        "id",
        False,
        {"member_sync_uid": _MEMBER_REF, "document_sync_uid": _DOC_OPTIONAL},
        (
            "canonical_key",
            "display_name",
            "raw_name",
            "method",
            "loinc_code",
            "value_num",
            "value_text",
            "comparator",
            "unit",
            "ucum_code",
            "raw_value_num",
            "raw_unit",
            "ref_low",
            "ref_high",
            "ref_text",
            "status",
            "page_num",
            "observed_on",
            "verified",
            "original_ai_value",
            "created_at",
            "updated_at",
        ),
        has_verified=True,
    ),
    "medications": TableMeta(
        "medications",
        "id",
        False,
        {
            "member_sync_uid": _MEMBER_REF,
            "document_sync_uid": _DOC_OPTIONAL,
            "condition_sync_uid": _CONDITION_OPTIONAL,
        },
        (
            "name",
            "dose",
            "route",
            "frequency",
            "started_on",
            "ended_on",
            "indication",
            "prescriber",
            "notes",
            "active",
            "verified",
            "created_at",
            "updated_at",
        ),
        has_verified=True,
    ),
    "allergies": TableMeta(
        "allergies",
        "id",
        False,
        {"member_sync_uid": _MEMBER_REF, "document_sync_uid": _DOC_OPTIONAL},
        (
            "substance",
            "reaction",
            "severity",
            "noted_on",
            "notes",
            "verified",
            "created_at",
            "updated_at",
        ),
        has_verified=True,
    ),
    "conditions": TableMeta(
        "conditions",
        "id",
        False,
        {"member_sync_uid": _MEMBER_REF, "document_sync_uid": _DOC_OPTIONAL},
        (
            "name",
            "icd10",
            "diagnosed_on",
            "resolved_on",
            "status",
            "course",
            "tracked_biomarkers_json",
            "notes",
            "verified",
            "created_at",
            "updated_at",
        ),
        has_verified=True,
    ),
    "vitals": TableMeta(
        "vitals",
        "id",
        False,
        {"member_sync_uid": _MEMBER_REF, "document_sync_uid": _DOC_OPTIONAL},
        (
            "kind",
            "value_num",
            "unit",
            "observed_at",
            "notes",
            "verified",
            "created_at",
            "updated_at",
        ),
        has_verified=True,
        patchable=False,  # insert-and-delete only (§3.3)
    ),
    "immunizations": TableMeta(
        "immunizations",
        "id",
        False,
        {"member_sync_uid": _MEMBER_REF, "document_sync_uid": _DOC_OPTIONAL},
        (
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
            "created_at",
            "updated_at",
        ),
        has_verified=True,
    ),
    "scenarios": TableMeta(
        "scenarios",
        "id",
        False,
        {"member_sync_uid": _MEMBER_REF, "condition_sync_uid": _CONDITION_OPTIONAL},
        (
            "title",
            "description",
            "started_on",
            "ended_on",
            "status",
            "color",
            "created_at",
            "updated_at",
        ),
    ),
    "dicom_studies": TableMeta(
        "dicom_studies",
        "document_id",
        True,
        {"member_sync_uid": _MEMBER_REF, "document_sync_uid": _DOC_REQUIRED},
        (
            "study_uid",
            "study_date",
            "study_description",
            "modalities_json",
            "body_part",
            "institution_name",
            "patient_name_raw",
            "series_count",
            "instance_count",
            "total_bytes",
            "created_at",
            "updated_at",
        ),
    ),
    "dicom_series": TableMeta(
        "dicom_series",
        "id",
        True,
        {"member_sync_uid": _MEMBER_REF, "document_sync_uid": _DOC_REQUIRED},
        (
            "series_uid",
            "series_number",
            "series_description",
            "modality",
            "body_part",
            "rows",
            "cols",
            "slice_count",
            "window_center",
            "window_width",
            "pixel_spacing_y",
            "pixel_spacing_x",
            "slice_thickness",
            "created_at",
        ),
    ),
    "dicom_instances": TableMeta(
        "dicom_instances",
        "id",
        True,
        {
            "member_sync_uid": _MEMBER_REF,
            "document_sync_uid": _DOC_REQUIRED,
            "series_sync_uid": _SERIES_REQUIRED,
        },
        (
            "sop_instance_uid",
            "instance_number",
            "slice_location",
            "relpath",
            "rows",
            "cols",
            "num_frames",
            "window_center",
            "window_width",
            "rescale_slope",
            "rescale_intercept",
            "photometric",
            "pixel_spacing_y",
            "pixel_spacing_x",
            "slice_thickness",
            "file_size",
            "sha256",
            "created_at",
        ),
    ),
}

# Topological order used by the genesis snapshot.
GENESIS_ORDER = (
    "members",
    "documents",
    "document_pages",
    "conditions",
    "scenarios",
    "biomarkers",
    "medications",
    "allergies",
    "vitals",
    "immunizations",
    "dicom_studies",
    "dicom_series",
    "dicom_instances",
)

JOIN_META: dict[str, dict[str, str]] = {
    "scenario_documents": {
        "parent_ref": "scenario_sync_uid",
        "parent_table": "scenarios",
        "parent_col": "scenario_id",
        "document_col": "document_id",
    },
    "condition_documents": {
        "parent_ref": "condition_sync_uid",
        "parent_table": "conditions",
        "parent_col": "condition_id",
        "document_col": "document_id",
    },
}

# ``document_pages`` has no ``member_id`` column, but it still belongs to exactly
# one member through its document. Emitting that optional ref lets a peer that
# never held the document block (and purge) a page the moment the member is hard
# deleted — see :func:`_cascade_ref_names`.
_PAGE_MEMBER_REF = "member_sync_uid"


# Nullable refs whose FK is nevertheless ``ON DELETE CASCADE``: the row does not
# survive its parent, so a hard delete of that parent must block / purge it even
# though ``required`` is False (a manual row may legitimately carry no parent).
_CASCADE_OPTIONAL_REFS: dict[str, tuple[str, ...]] = {
    "biomarkers": ("document_sync_uid",),
}


def _cascade_ref_names(table: str) -> tuple[str, ...]:
    """Ref names whose target a hard delete must block / cascade.

    Every ``required == True`` ref (FK ``ON DELETE CASCADE``) qualifies, plus the
    member ref ``document_pages`` carries for the transitive hard-delete guard
    and the nullable-but-cascading refs in :data:`_CASCADE_OPTIONAL_REFS`.
    """
    meta = TABLE_META.get(table)
    if meta is None:
        return ()
    names = [name for name, (_col, _target, required) in meta.fk_refs.items() if required]
    if table == "document_pages" and _PAGE_MEMBER_REF not in names:
        names.append(_PAGE_MEMBER_REF)
    for name in _CASCADE_OPTIONAL_REFS.get(table, ()):
        if name not in names:
            names.append(name)
    return tuple(names)


def _set_null_ref_names(table: str) -> tuple[str, ...]:
    """Ref names whose target only ever nulls the local FK (``SET NULL``)."""
    meta = TABLE_META.get(table)
    if meta is None:
        return ()
    cascade = set(_cascade_ref_names(table))
    return tuple(
        name
        for name, (_col, _target, required) in meta.fk_refs.items()
        if not required and name not in cascade
    )


def _document_member_uid(conn: sqlite3.Connection, document_id: object) -> str | None:
    """``members.sync_uid`` for a document's owner, or ``None`` when unknown."""
    if document_id is None:
        return None
    row = conn.execute(
        "SELECT m.sync_uid FROM documents d JOIN members m ON m.id = d.member_id"
        " WHERE d.id = ?",
        (str(document_id),),
    ).fetchone()
    return str(row[0]) if row and row[0] else None

# ---------------------------------------------------------------------------
# Demo helpers
# ---------------------------------------------------------------------------


def _member_is_demo(conn: sqlite3.Connection, member_id: object) -> bool:
    if not member_id:
        return False
    row = conn.execute(
        "SELECT is_demo FROM members WHERE id = ?", (str(member_id),)
    ).fetchone()
    return bool(row and row[0])


def _document_is_demo(conn: sqlite3.Connection, document_id: object) -> bool:
    if not document_id:
        return False
    row = conn.execute(
        "SELECT is_demo, member_id FROM documents WHERE id = ?", (str(document_id),)
    ).fetchone()
    if row is None:
        return False
    if row[0]:
        return True
    return _member_is_demo(conn, row[1])


def is_demo_entity(conn: sqlite3.Connection, table: str, row_or_member_id) -> bool:
    """True when a row (or a member id) belongs to a demo member/document.

    ``is_demo`` only exists on ``members`` and ``documents``; every child row is
    resolved through its member (or its document's member).
    """
    if table not in TABLE_META:
        return False
    if isinstance(row_or_member_id, str):
        if table == "members":
            row = conn.execute(
                "SELECT is_demo FROM members WHERE id = ? OR sync_uid = ?",
                (row_or_member_id, row_or_member_id),
            ).fetchone()
            return bool(row and row[0])
        if table == "documents":
            row = conn.execute(
                "SELECT id FROM documents WHERE id = ? OR sync_uid = ?",
                (row_or_member_id, row_or_member_id),
            ).fetchone()
            return _document_is_demo(conn, row[0]) if row else False
        return _member_is_demo(conn, row_or_member_id)

    row = row_or_member_id
    keys = set(row.keys())
    if "is_demo" in keys and row["is_demo"]:
        return True
    meta = TABLE_META[table]
    if table == "members":
        return _member_is_demo(conn, row["id"]) if "id" in keys else False
    member_col = meta.member_col
    if member_col and member_col in keys and row[member_col]:
        return _member_is_demo(conn, row[member_col])
    document_col = meta.document_col
    if document_col and document_col in keys and row[document_col]:
        return _document_is_demo(conn, row[document_col])
    return False


def _payload_is_demo(
    conn: sqlite3.Connection, table: str, payload: dict
) -> bool:
    fields = payload.get("fields") or {}
    refs = payload.get("refs") or {}
    if fields.get("is_demo"):
        return True
    member_uid = refs.get("member_sync_uid")
    if member_uid:
        row = conn.execute(
            "SELECT is_demo FROM members WHERE sync_uid = ?", (member_uid,)
        ).fetchone()
        if row is not None and row[0]:
            return True
    document_uid = refs.get("document_sync_uid")
    if document_uid:
        row = conn.execute(
            "SELECT is_demo, member_id FROM documents WHERE sync_uid = ?",
            (document_uid,),
        ).fetchone()
        if row is not None:
            if row[0] or _member_is_demo(conn, row[1]):
                return True
    return False


# ---------------------------------------------------------------------------
# Field clocks, tombstones, event log
# ---------------------------------------------------------------------------


def _get_clock(
    conn: sqlite3.Connection, table: str, uid: str, field: str
) -> tuple[str, str] | None:
    row = conn.execute(
        "SELECT hlc, event_id FROM sync_field_clocks"
        " WHERE entity_table = ? AND entity_sync_uid = ? AND field_name = ?",
        (table, uid, field),
    ).fetchone()
    return (str(row[0]), str(row[1])) if row else None


def _set_clock(
    conn: sqlite3.Connection, table: str, uid: str, field: str, hlc: str, event_id: str
) -> None:
    """Advance one field clock. Never moves a clock backwards (B7)."""
    existing = _get_clock(conn, table, uid, field)
    if existing is not None and compare_clocks(
        existing[0], existing[1], hlc, event_id
    ) > 0:
        return
    conn.execute(
        "INSERT INTO sync_field_clocks(entity_table, entity_sync_uid, field_name, hlc, event_id)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(entity_table, entity_sync_uid, field_name)"
        " DO UPDATE SET hlc = excluded.hlc, event_id = excluded.event_id",
        (table, uid, field, hlc, event_id),
    )


def _get_tombstone(
    conn: sqlite3.Connection, table: str, uid: str
) -> tuple[str, str, int] | None:
    row = conn.execute(
        "SELECT hlc, event_id, hard_deleted FROM sync_tombstones"
        " WHERE entity_table = ? AND entity_sync_uid = ?",
        (table, uid),
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1]), int(row[2] or 0)


def _put_tombstone(
    conn: sqlite3.Connection,
    table: str,
    uid: str,
    hlc: str,
    event_id: str,
    hard_deleted: int,
) -> None:
    existing = _get_tombstone(conn, table, uid)
    if existing is not None and compare_clocks(
        existing[0], existing[1], hlc, event_id
    ) > 0:
        return  # never regress a tombstone
    conn.execute(
        "INSERT INTO sync_tombstones(entity_table, entity_sync_uid, hlc, event_id, hard_deleted)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(entity_table, entity_sync_uid)"
        " DO UPDATE SET hlc = excluded.hlc, event_id = excluded.event_id,"
        " hard_deleted = excluded.hard_deleted",
        (table, uid, hlc, event_id, int(hard_deleted)),
    )


def _event_exists(conn: sqlite3.Connection, event_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sync_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    return row is not None


def _insert_event(
    conn: sqlite3.Connection,
    event_id: str,
    hlc: str,
    kind: str,
    origin_device: str,
    payload: dict,
    created_at: str,
) -> None:
    conn.execute(
        "INSERT INTO sync_events(event_id, hlc, kind, origin_device, payload, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (event_id, hlc, kind, origin_device, canonical_json(payload), created_at),
    )


# ---------------------------------------------------------------------------
# Event validation
# ---------------------------------------------------------------------------

_REQUIRED_EVENT_KEYS = (
    "event_id",
    "hlc",
    "kind",
    "origin_device",
    "payload",
    "created_at",
)

# A blob id is a content address: bare 64-hex SHA-256 or the ``kdc1_`` form.
_BLOB_ID_RE = re.compile(r"^(?:kdc1_)?[0-9a-f]{64}$")
_STORAGE_CID_RE = re.compile(r"^kdc1_[0-9a-f]{64}$")

_KNOWN_KINDS = frozenset(
    {
        "entity.upsert",
        "entity.patch",
        "entity.unverify",
        "entity.delete",
        "link.upsert",
        "link.delete",
        "extraction.completed",
        "extraction.reextract",
        "hard_delete",
        "blob.ref",
    }
)


def _normalize_event(raw: object) -> tuple[dict | None, str | None]:
    if not isinstance(raw, dict):
        return None, "event must be an object"
    for key in _REQUIRED_EVENT_KEYS:
        if key not in raw:
            return None, f"missing field: {key}"
    event_id = raw["event_id"]
    if not isinstance(event_id, str) or not event_id.strip():
        return None, "event_id must be a non-empty string"
    hlc = raw["hlc"]
    parsed_hlc = parse_hlc(hlc)
    if parsed_hlc is None:
        return None, "hlc is not a canonical hybrid logical clock"
    if parsed_hlc[1] < 0 or parsed_hlc[1] > MAX_REMOTE_HLC_COUNTER:
        return None, "hlc counter is outside the accepted range"
    kind = raw["kind"]
    if not isinstance(kind, str) or kind not in _KNOWN_KINDS:
        return None, f"unknown kind: {kind!r}"
    origin_device = raw["origin_device"]
    if not isinstance(origin_device, str) or not origin_device.strip():
        return None, "origin_device must be a non-empty string"
    created_at = raw["created_at"]
    if not isinstance(created_at, str) or not created_at.strip():
        return None, "created_at must be a non-empty string"
    payload = raw["payload"]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None, "payload is not valid JSON"
    if not isinstance(payload, dict):
        return None, "payload must be an object"
    event = {
        "event_id": event_id,
        "hlc": hlc,
        "kind": kind,
        "origin_device": origin_device,
        "payload": payload,
        "created_at": created_at,
    }
    return event, _validate_payload(event)


def _validate_payload(event: dict) -> str | None:
    kind = event["kind"]
    payload = event["payload"]
    if kind.startswith("entity."):
        table = payload.get("table")
        if table not in TABLE_META:
            return f"unknown entity table: {table!r}"
        meta = TABLE_META[table]
        if not is_valid_sync_uid(payload.get("sync_uid", "")):
            return "invalid sync_uid"
        if kind in ("entity.upsert", "entity.patch"):
            fields = payload.get("fields") or {}
            if not isinstance(fields, dict):
                return "fields must be an object"
            refs = payload.get("refs") or {}
            if not isinstance(refs, dict):
                return "refs must be an object"
            for ref_name, (_col, _target, required) in meta.fk_refs.items():
                ref_value = refs.get(ref_name)
                if ref_value is None:
                    if kind == "entity.upsert" and required:
                        return f"missing required ref: {ref_name}"
                    continue
                if not is_valid_sync_uid(ref_value):
                    return f"invalid ref: {ref_name}"
            if table == "document_pages":
                page_member = refs.get(_PAGE_MEMBER_REF)
                if page_member is not None and not is_valid_sync_uid(page_member):
                    return f"invalid ref: {_PAGE_MEMBER_REF}"
            if "image_relpath" in fields and not is_safe_vault_relpath(
                fields.get("image_relpath")
            ):
                return "unsafe image_relpath"
            if "relpath" in fields and not is_safe_vault_relpath(fields.get("relpath")):
                return "unsafe relpath"
            if "file_uuid" in fields and not (
                fields.get("file_uuid") is None
                or is_valid_file_uuid(fields.get("file_uuid"))
            ):
                return "invalid file_uuid"
        elif kind == "entity.unverify":
            if not meta.has_verified:
                return f"{table} has no verified column"
        return None
    if kind.startswith("link."):
        table = payload.get("table")
        if table not in JOIN_META:
            return f"unknown join table: {table!r}"
        join = JOIN_META[table]
        if not is_valid_sync_uid(payload.get(join["parent_ref"], "")):
            return f"invalid {join['parent_ref']}"
        if not is_valid_sync_uid(payload.get("document_sync_uid", "")):
            return "invalid document_sync_uid"
        return None
    if kind.startswith("extraction."):
        if not is_valid_sync_uid(payload.get("document_sync_uid", "")):
            return "invalid document_sync_uid"
        run_id = payload.get("extraction_run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            return "invalid extraction_run_id"
        return None
    if kind == "hard_delete":
        if payload.get("table") not in ("members", "documents"):
            return "hard_delete only supports members and documents"
        if not is_valid_sync_uid(payload.get("sync_uid", "")):
            return "invalid sync_uid"
        return None
    if kind == "blob.ref":
        blob_id = payload.get("blob_id")
        if not isinstance(blob_id, str) or not _BLOB_ID_RE.fullmatch(blob_id):
            return "invalid blob_id"
        storage_cid = payload.get("storage_cid")
        if storage_cid is not None and not (
            isinstance(storage_cid, str) and _STORAGE_CID_RE.fullmatch(storage_cid)
        ):
            return "invalid storage_cid"
        if not is_safe_vault_relpath(payload.get("relpath")):
            return "unsafe relpath"
        for field in ("size", "chunk_count"):
            value = payload.get(field)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return f"invalid {field}"
        return None
    return None


# ---------------------------------------------------------------------------
# Fold engine
# ---------------------------------------------------------------------------


def _as_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


_UPSERT_CLOCK_FIELD = "__upsert__"

# Ref targets that carry their own ``member_id`` column (M8 cross-member guard).
_TARGETS_WITH_MEMBER = frozenset({"members", "documents", "conditions", "dicom_series"})


def _referenced_uids(payload: dict) -> set[str]:
    """Every structured uid an event touches (own uid, refs and link/extraction uids)."""
    uids: set[str] = set()
    for key in (
        "sync_uid",
        "document_sync_uid",
        "scenario_sync_uid",
        "condition_sync_uid",
        "member_sync_uid",
    ):
        value = payload.get(key)
        if isinstance(value, str) and value:
            uids.add(value)
    refs = payload.get("refs")
    if isinstance(refs, dict):
        for value in refs.values():
            if isinstance(value, str) and value:
                uids.add(value)
    return uids


def _any_hard_deleted(conn: sqlite3.Connection, uids: set[str]) -> bool:
    """True when any of ``uids`` carries a ``hard_deleted`` tombstone (B4)."""
    for uid in uids:
        row = conn.execute(
            "SELECT 1 FROM sync_tombstones"
            " WHERE entity_sync_uid = ? AND hard_deleted = 1 LIMIT 1",
            (uid,),
        ).fetchone()
        if row is not None:
            return True
    return False


def _record_extraction_run(
    conn: sqlite3.Connection,
    document_uid: str,
    run_id: str,
    hlc: str,
    is_reextract: bool,
) -> None:
    conn.execute(
        "INSERT INTO sync_extraction_runs"
        "(document_sync_uid, extraction_run_id, hlc, is_reextract, is_winner)"
        " VALUES (?, ?, ?, ?, 0)"
        " ON CONFLICT(document_sync_uid, extraction_run_id)"
        " DO UPDATE SET hlc = excluded.hlc, is_reextract = excluded.is_reextract",
        (document_uid, run_id, hlc, int(bool(is_reextract))),
    )


def _reconcile_extraction_runs(
    conn: sqlite3.Connection, document_uid: str
) -> set[str]:
    """Pick the deterministic winner run and prune the losers' unverified rows.

    The single implementation used by BOTH a remote ``extraction.completed`` /
    ``extraction.reextract`` event and the local ``emit_local_extraction_completed``
    capture, so two devices always converge (B6). Returns the local document ids
    whose FTS mirror must be refreshed.
    """
    touched: set[str] = set()
    runs = conn.execute(
        "SELECT extraction_run_id, hlc, is_reextract FROM sync_extraction_runs"
        " WHERE document_sync_uid = ?",
        (document_uid,),
    ).fetchall()
    if not runs:
        return touched
    reextracts = [row for row in runs if int(row[2] or 0)]
    pool = reextracts or list(runs)
    if reextracts:
        winner = max(pool, key=lambda row: (str(row[1]), str(row[0])))
    else:
        winner = min(pool, key=lambda row: (str(row[1]), str(row[0])))
    winner_id = str(winner[0])
    conn.execute(
        "UPDATE sync_extraction_runs SET is_winner ="
        " CASE WHEN extraction_run_id = ? THEN 1 ELSE 0 END"
        " WHERE document_sync_uid = ?",
        (winner_id, document_uid),
    )
    for row in runs:
        loser_id = str(row[0])
        if loser_id == winner_id:
            continue
        tracked = conn.execute(
            "SELECT entity_table, entity_sync_uid FROM sync_extraction_rows"
            " WHERE document_sync_uid = ? AND extraction_run_id = ?",
            (document_uid, loser_id),
        ).fetchall()
        for tracked_row in tracked:
            entity_table = str(tracked_row[0])
            entity_uid = str(tracked_row[1])
            meta = TABLE_META.get(entity_table)
            if meta is None:
                continue
            entity = conn.execute(
                f"SELECT * FROM {entity_table} WHERE sync_uid = ?", (entity_uid,)
            ).fetchone()
            if (
                entity is not None
                and meta.has_verified
                and _as_int(entity["verified"]) == 0
            ):
                if entity_table == "documents":
                    delete_document_fts(conn, str(entity["id"]))
                    touched.add(str(entity["id"]))
                conn.execute(
                    f"DELETE FROM {entity_table} WHERE sync_uid = ?", (entity_uid,)
                )
                conn.execute(
                    "DELETE FROM sync_field_clocks"
                    " WHERE entity_table = ? AND entity_sync_uid = ?",
                    (entity_table, entity_uid),
                )
            conn.execute(
                "DELETE FROM sync_extraction_rows"
                " WHERE document_sync_uid = ? AND extraction_run_id = ?"
                " AND entity_table = ? AND entity_sync_uid = ?",
                (document_uid, loser_id, entity_table, entity_uid),
            )
    return touched


# Children removed by the FK cascade of a member / document / series delete.
_MEMBER_CASCADE = (
    "documents",
    "document_pages",
    "biomarkers",
    "medications",
    "allergies",
    "conditions",
    "vitals",
    "immunizations",
    "scenarios",
    "dicom_studies",
    "dicom_series",
    "dicom_instances",
)
# Only true ON DELETE CASCADE children — never the ON DELETE SET NULL tables
# (medications, allergies, conditions, vitals, immunizations survive a document).
_DOCUMENT_CASCADE = (
    "document_pages",
    "biomarkers",
    "dicom_studies",
    "dicom_series",
    "dicom_instances",
)
_SERIES_CASCADE = ("dicom_instances",)


def collect_cascade_descendants(
    conn: sqlite3.Connection, table: str, local_pk: object
) -> list[tuple[str, str]]:
    """The ``(table, sync_uid)`` rows an FK cascade removes with ``table``/``local_pk``.

    The ONE canonical helper (M12): local ``emit_local_hard_delete`` and the
    remote ``_fold_hard_delete`` / soft ``entity.delete`` all use it, so a peer
    can never keep a ghost child row.
    """
    descendants: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _collect(child: str, sql: str, params: tuple) -> None:
        for (child_uid,) in conn.execute(sql, params).fetchall():
            if not child_uid:
                continue
            pair = (child, str(child_uid))
            if pair in seen:
                continue
            seen.add(pair)
            descendants.append(pair)

    if table == "members":
        document_ids = [
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM documents WHERE member_id = ?", (local_pk,)
            ).fetchall()
        ]
        for child in _MEMBER_CASCADE:
            child_meta = TABLE_META[child]
            member_col = child_meta.member_col
            if member_col:
                _collect(
                    child,
                    f"SELECT sync_uid FROM {child} WHERE {member_col} = ?",
                    (local_pk,),
                )
                continue
            document_col = child_meta.document_col
            if document_col and document_ids:
                placeholders = ", ".join("?" * len(document_ids))
                _collect(
                    child,
                    f"SELECT sync_uid FROM {child}"
                    f" WHERE {document_col} IN ({placeholders})",
                    tuple(document_ids),
                )
        return descendants

    if table == "documents":
        for child in _DOCUMENT_CASCADE:
            col = TABLE_META[child].document_col
            if col:
                _collect(
                    child, f"SELECT sync_uid FROM {child} WHERE {col} = ?", (local_pk,)
                )
        return descendants

    if table == "dicom_series":
        _collect(
            "dicom_instances",
            "SELECT sync_uid FROM dicom_instances WHERE series_id = ?",
            (local_pk,),
        )
        return descendants

    return descendants


class _Fold:
    def __init__(
        self,
        conn: sqlite3.Connection,
        data_dir: Path | None,
        allow_demo: bool,
    ) -> None:
        self.conn = conn
        self.data_dir = data_dir
        self.allow_demo = allow_demo
        self.touched_doc_ids: set[str] = set()
        self.renamed_member_ids: set[str] = set()
        self.applied = 0
        self.skipped = 0
        self.rejected = 0
        self.errors: list[str] = []
        # True once any event changed the vault — gates the deferred replay pass.
        self.progress = False

    # -- helpers ---------------------------------------------------------

    def _resolve_ref(
        self,
        event: dict,
        ref_name: str,
        target: str,
        uid: object,
        *,
        cascade: bool = True,
    ) -> tuple[object, str | None]:
        """Return ``(local_pk, None)`` or ``(None, "defer" | "skip")``.

        A ``SET NULL`` ref never blocks an event: when its target is tombstoned
        the local FK simply resolves to ``NULL``, which is exactly what the
        database cascade does for a surviving row. A cascading ref (``ON DELETE
        CASCADE`` — see :func:`_cascade_ref_names`) has no surviving row, so a
        tombstoned target skips the event instead. A missing uid on a nullable
        ref (a manual biomarker without a document) still resolves to ``NULL``.
        """
        if not uid:
            return None, None
        target_meta = TABLE_META[target]
        row = self.conn.execute(
            f"SELECT {target_meta.pk_col} FROM {target} WHERE sync_uid = ?", (uid,)
        ).fetchone()
        if row is not None:
            return row[0], None
        tomb = _get_tombstone(self.conn, target, str(uid))
        if tomb is not None and (
            tomb[2] or compare_clocks(tomb[0], tomb[1], event["hlc"], event["event_id"]) >= 0
        ):
            return (None, "skip") if cascade else (None, None)
        return None, "defer"

    def _entity_row(self, table: str, uid: str) -> sqlite3.Row | None:
        return self.conn.execute(
            f"SELECT * FROM {table} WHERE sync_uid = ?", (uid,)
        ).fetchone()

    def _tombstone_blocks(self, event: dict, table: str, uid: str) -> bool:
        """True when a soft tombstone at or after this event kills the incarnation."""
        tomb = _get_tombstone(self.conn, table, uid)
        if tomb is None:
            return False
        if tomb[2]:
            return True
        return compare_clocks(tomb[0], tomb[1], event["hlc"], event["event_id"]) >= 0

    def _incarnation_deleted(self, table: str, uid: str) -> bool:
        """True when the row's current incarnation is provably deleted (M10).

        A tombstone only kills an incarnation it is at or after. When no
        incarnation clock is known yet the answer is "not yet" — an upsert may
        still arrive, so a patch waits (deferred) instead of being dropped, which
        is what keeps every arrival order commutative.
        """
        tomb = _get_tombstone(self.conn, table, uid)
        if tomb is None:
            return False
        if tomb[2]:
            return True
        upsert_clock = _get_clock(self.conn, table, uid, _UPSERT_CLOCK_FIELD)
        if upsert_clock is None:
            return False
        return (
            compare_clocks(tomb[0], tomb[1], upsert_clock[0], upsert_clock[1]) >= 0
        )

    def _touch_document(self, doc_id: object) -> None:
        if doc_id:
            self.touched_doc_ids.add(str(doc_id))

    def _drop_deferred_for(self, uid: str) -> None:
        """Drop buffered events that wait on a now-tombstoned uid (M11)."""
        _purge_deferred_for_uids(self.conn, {uid})

    def _ref_member_mismatch(
        self, meta: TableMeta, resolved: dict[str, object]
    ) -> bool:
        """True when a resolved FK target belongs to another member (M8)."""
        member_col = meta.member_col
        if not member_col:
            return False
        member_pk = resolved.get(member_col)
        if member_pk is None:
            return False
        for ref_name, (col, target, _required) in meta.fk_refs.items():
            if ref_name == "member_sync_uid" or target not in _TARGETS_WITH_MEMBER:
                continue
            local_pk = resolved.get(col)
            if local_pk is None:
                continue
            target_meta = TABLE_META[target]
            row = self.conn.execute(
                f"SELECT member_id FROM {target}"
                f" WHERE {target_meta.pk_col} = ?",
                (local_pk,),
            ).fetchone()
            if row is not None and str(row[0]) != str(member_pk):
                return True
        return False

    @staticmethod
    def _verified_row_protected(
        event: dict, meta: TableMeta, existing: sqlite3.Row, fields: dict
    ) -> bool:
        """True when an unverified/AI write must not touch a verified row (M9)."""
        if not meta.has_verified or _as_int(existing["verified"]) != 1:
            return False
        payload = event["payload"]
        if "verified" in fields and _as_int(fields.get("verified")) == 0:
            return True
        run_id = payload.get("extraction_run_id")
        if run_id and _as_int(fields.get("verified")) != 1:
            return True
        return False

    # -- entity events ---------------------------------------------------

    def _fold_entity_upsert(self, event: dict) -> str:
        conn = self.conn
        payload = event["payload"]
        table = payload["table"]
        meta = TABLE_META[table]
        uid = payload["sync_uid"]
        # M10: a tombstone at or after this incarnation wins; an older one loses.
        if self._tombstone_blocks(event, table, uid):
            # Record the rejected incarnation so a patch already waiting on it
            # resolves to "deleted" instead of buffering forever.
            _set_clock(
                self.conn, table, uid, _UPSERT_CLOCK_FIELD, event["hlc"], event["event_id"]
            )
            return "skipped"
        fields = payload.get("fields") or {}
        refs = payload.get("refs") or {}
        if not self.allow_demo and _payload_is_demo(conn, table, payload):
            return "skipped"

        run_id = payload.get("extraction_run_id")
        document_uid = refs.get("document_sync_uid")
        if run_id and document_uid and meta.has_verified:
            run = conn.execute(
                "SELECT is_winner FROM sync_extraction_runs"
                " WHERE document_sync_uid = ? AND extraction_run_id = ?",
                (document_uid, run_id),
            ).fetchone()
            if run is not None and not int(run[0] or 0) and not _as_int(fields.get("verified")):
                return "skipped"  # a losing run never lands unverified rows

        resolved: dict[str, object] = {}
        for ref_name, (col, target, required) in meta.fk_refs.items():
            ref_uid = refs.get(ref_name)
            if ref_uid is None:
                if required:
                    return "rejected"
                resolved[col] = None
                continue
            local, problem = self._resolve_ref(
                event,
                ref_name,
                target,
                ref_uid,
                cascade=ref_name in _cascade_ref_names(table),
            )
            if problem == "skip":
                return "skipped"
            if problem == "defer":
                return "defer"
            resolved[col] = local

        if self._ref_member_mismatch(meta, resolved):
            return "rejected"  # M8: a cross-member FK is never applied

        existing = self._entity_row(table, uid)
        if existing is None:
            columns: dict[str, object] = {}
            # B5: ``local_id`` from the wire is ignored outright — the local PK of
            # a text-PK row is its validated sync_uid (or the resolved parent FK).
            if meta.pk_is_text and meta.pk_col not in resolved:
                columns[meta.pk_col] = uid
            columns.update(resolved)
            for column in meta.synced_columns:
                if column in fields:
                    columns[column] = fields[column]
            columns["sync_uid"] = uid
            names = list(columns)
            conn.execute(
                f"INSERT INTO {table} ({', '.join(names)})"
                f" VALUES ({', '.join('?' for _ in names)})",
                tuple(columns[name] for name in names),
            )
            for column in meta.synced_columns:
                if column in fields:
                    _set_clock(conn, table, uid, column, event["hlc"], event["event_id"])
            for ref_name in meta.fk_refs:
                if refs.get(ref_name) is not None:
                    _set_clock(conn, table, uid, ref_name, event["hlc"], event["event_id"])
            if table == "documents":
                self._touch_document(columns.get(meta.pk_col))
            if table == "document_pages":
                self._touch_document(resolved.get("document_id"))
            if table == "members":
                self.renamed_member_ids.add(str(columns.get(meta.pk_col)))
        else:
            if self._verified_row_protected(event, meta, existing, fields):
                return "skipped"  # M9: an unverified write never edits a verified row
            self._apply_lww(event, meta, uid, existing, fields, refs, resolved)

        _set_clock(
            conn, table, uid, _UPSERT_CLOCK_FIELD, event["hlc"], event["event_id"]
        )
        if run_id and document_uid:
            conn.execute(
                "INSERT OR IGNORE INTO sync_extraction_rows"
                "(document_sync_uid, extraction_run_id, entity_table, entity_sync_uid)"
                " VALUES (?, ?, ?, ?)",
                (document_uid, run_id, table, uid),
            )
        return "applied"

    def _apply_lww(
        self,
        event: dict,
        meta: TableMeta,
        uid: str,
        existing: sqlite3.Row,
        fields: dict,
        refs: dict,
        resolved: dict[str, object],
    ) -> None:
        conn = self.conn
        table = meta.table
        updates: dict[str, object] = {}
        clocked: list[str] = []
        for column in meta.synced_columns:
            if column not in fields:
                continue
            value = fields[column]
            if column == "verified" and meta.has_verified:
                # Invariant 7: verified is sticky unless an explicit unverify lands.
                value = max(_as_int(existing[column]), _as_int(value))
            clock = _get_clock(conn, table, uid, column)
            if clock is not None and compare_clocks(
                clock[0], clock[1], event["hlc"], event["event_id"]
            ) >= 0:
                continue
            updates[column] = value
            clocked.append(column)
        for ref_name, (col, _target, _required) in meta.fk_refs.items():
            if ref_name not in refs:
                continue
            clock = _get_clock(conn, table, uid, ref_name)
            if clock is not None and compare_clocks(
                clock[0], clock[1], event["hlc"], event["event_id"]
            ) >= 0:
                continue
            updates[col] = resolved.get(col)
            clocked.append(ref_name)
        if not updates:
            return
        assignments = ", ".join(f"{column} = ?" for column in updates)
        conn.execute(
            f"UPDATE {table} SET {assignments} WHERE sync_uid = ?",
            (*updates.values(), uid),
        )
        for name in clocked:
            _set_clock(conn, table, uid, name, event["hlc"], event["event_id"])
        if table == "documents":
            self._touch_document(existing["id"])
        if table == "document_pages":
            self._touch_document(existing["document_id"])
        if table == "members" and ("name" in updates or "former_names_json" in updates):
            self.renamed_member_ids.add(str(existing["id"]))

    def _fold_entity_patch(self, event: dict) -> str:
        payload = event["payload"]
        table = payload["table"]
        meta = TABLE_META[table]
        if not meta.patchable:
            return "rejected"
        uid = payload["sync_uid"]
        # M10: a patch only lands while its incarnation is alive — never deferred
        # forever behind a tombstone, and never resurrecting a deleted row.
        if self._incarnation_deleted(table, uid):
            return "skipped"
        existing = self._entity_row(table, uid)
        if existing is None:
            return "defer"
        fields = payload.get("fields") or {}
        refs = payload.get("refs") or {}
        if not self.allow_demo and _payload_is_demo(self.conn, table, payload):
            return "skipped"
        resolved: dict[str, object] = {}
        for ref_name, (col, target, required) in meta.fk_refs.items():
            if ref_name not in refs:
                continue
            ref_uid = refs.get(ref_name)
            if ref_uid is None:
                resolved[col] = None
                continue
            local, problem = self._resolve_ref(
                event,
                ref_name,
                target,
                ref_uid,
                cascade=ref_name in _cascade_ref_names(table),
            )
            if problem == "skip":
                return "skipped"
            if problem == "defer":
                return "defer"
            resolved[col] = local
        if self._ref_member_mismatch(meta, resolved):
            return "rejected"  # M8
        if self._verified_row_protected(event, meta, existing, fields):
            return "skipped"  # M9
        self._apply_lww(event, meta, uid, existing, fields, refs, resolved)
        return "applied"

    def _fold_entity_unverify(self, event: dict) -> str:
        payload = event["payload"]
        table = payload["table"]
        meta = TABLE_META[table]
        if not meta.has_verified:
            return "rejected"
        uid = payload["sync_uid"]
        if self._incarnation_deleted(table, uid):
            return "skipped"
        existing = self._entity_row(table, uid)
        if existing is None:
            return "defer"
        clock = _get_clock(self.conn, table, uid, "verified")
        if clock is not None and compare_clocks(
            clock[0], clock[1], event["hlc"], event["event_id"]
        ) >= 0:
            return "skipped"
        self.conn.execute(
            f"UPDATE {table} SET verified = 0 WHERE sync_uid = ?", (uid,)
        )
        _set_clock(self.conn, table, uid, "verified", event["hlc"], event["event_id"])
        if table == "documents":
            self._touch_document(existing["id"])
        return "applied"

    def _fold_entity_delete(self, event: dict) -> str:
        payload = event["payload"]
        table = payload["table"]
        meta = TABLE_META[table]
        uid = payload["sync_uid"]
        conn = self.conn
        upsert_clock = _get_clock(conn, table, uid, _UPSERT_CLOCK_FIELD)
        # The tombstone always advances to max(C_tomb, C_del) so arrival order
        # cannot change the outcome (M10).
        _put_tombstone(conn, table, uid, event["hlc"], event["event_id"], 0)
        existing = self._entity_row(table, uid)
        if existing is None:
            # Buffered events waiting on this uid are NOT dropped here: a newer
            # incarnation may still land (M10). The replay pass skips them once
            # the tombstone provably kills every incarnation it has seen.
            return "applied"
        if upsert_clock is not None and compare_clocks(
            event["hlc"], event["event_id"], upsert_clock[0], upsert_clock[1]
        ) < 0:
            # A newer incarnation already superseded this delete: keep the row.
            return "applied"
        local_pk = existing[meta.pk_col]
        for child_table, child_uid in collect_cascade_descendants(
            conn, table, local_pk
        ):
            _put_tombstone(
                conn, child_table, child_uid, event["hlc"], event["event_id"], 0
            )
            self._drop_deferred_for(child_uid)
        if table == "documents":
            delete_document_fts(conn, str(local_pk))
            self._touch_document(local_pk)
        elif table == "members":
            delete_member_documents_fts(conn, str(local_pk))
        conn.execute(f"DELETE FROM {table} WHERE sync_uid = ?", (uid,))
        return "applied"

    # -- join tables -----------------------------------------------------

    def _fold_link(self, event: dict, upsert: bool) -> str:
        payload = event["payload"]
        table = payload["table"]
        join = JOIN_META[table]
        parent_uid = payload[join["parent_ref"]]
        document_uid = payload["document_sync_uid"]
        parent_meta = TABLE_META[join["parent_table"]]
        parent_pk, problem = self._resolve_ref(
            event, join["parent_ref"], join["parent_table"], parent_uid
        )
        if problem == "skip":
            return "skipped"
        if problem == "defer":
            return "defer"
        document_pk, problem = self._resolve_ref(
            event, "document_sync_uid", "documents", document_uid
        )
        if problem == "skip":
            return "skipped"
        if problem == "defer":
            return "defer"
        parent_member = self.conn.execute(
            f"SELECT member_id FROM {join['parent_table']}"
            f" WHERE {parent_meta.pk_col} = ?",
            (parent_pk,),
        ).fetchone()
        document_member = self.conn.execute(
            "SELECT member_id FROM documents WHERE id = ?", (document_pk,)
        ).fetchone()
        if (
            parent_member is not None
            and document_member is not None
            and str(parent_member[0]) != str(document_member[0])
        ):
            return "rejected"  # M8: a link may never cross members
        if not self.allow_demo:
            parent_row = self.conn.execute(
                f"SELECT * FROM {join['parent_table']}"
                f" WHERE {parent_meta.pk_col} = ?",
                (parent_pk,),
            ).fetchone()
            if parent_row is not None and is_demo_entity(
                self.conn, join["parent_table"], parent_row
            ):
                return "skipped"
            if _document_is_demo(self.conn, document_pk):
                return "skipped"
        key = f"{parent_uid}:{document_uid}"
        clock = _get_clock(self.conn, table, key, "linked")
        if clock is not None and compare_clocks(
            clock[0], clock[1], event["hlc"], event["event_id"]
        ) >= 0:
            return "skipped"
        if upsert:
            self.conn.execute(
                f"INSERT OR IGNORE INTO {table} ({join['parent_col']}, {join['document_col']})"
                " VALUES (?, ?)",
                (parent_pk, document_pk),
            )
        else:
            self.conn.execute(
                f"DELETE FROM {table} WHERE {join['parent_col']} = ?"
                f" AND {join['document_col']} = ?",
                (parent_pk, document_pk),
            )
        _set_clock(self.conn, table, key, "linked", event["hlc"], event["event_id"])
        return "applied"

    # -- extraction reconciliation --------------------------------------

    def _fold_extraction(self, event: dict) -> str:
        conn = self.conn
        payload = event["payload"]
        document_uid = payload["document_sync_uid"]
        run_id = payload["extraction_run_id"]
        is_reextract = bool(payload.get("is_reextract")) or event["kind"] == (
            "extraction.reextract"
        )
        _document_pk, problem = self._resolve_ref(
            event, "document_sync_uid", "documents", document_uid
        )
        if problem == "skip":
            return "skipped"
        if problem == "defer":
            return "defer"
        _record_extraction_run(
            conn, document_uid, run_id, event["hlc"], is_reextract
        )
        for doc_id in _reconcile_extraction_runs(conn, document_uid):
            self._touch_document(doc_id)
        return "applied"

    # -- hard delete -----------------------------------------------------

    def _fold_hard_delete(self, event: dict) -> str:
        conn = self.conn
        payload = event["payload"]
        table = payload["table"]
        uid = payload["sync_uid"]
        target = self._entity_row(table, uid)

        pairs: list[tuple[str, str]] = [(table, uid)]
        seen = {(table, uid)}
        local_id: str | None = None
        if target is not None:
            local_id = str(target[TABLE_META[table].pk_col])
            # M12: the ONE canonical cascade helper — a document hard delete must
            # never tombstone the ON DELETE SET NULL tables that survive it.
            for child_table, child_uid in collect_cascade_descendants(
                conn, table, local_id
            ):
                pair = (child_table, str(child_uid))
                if pair not in seen:
                    seen.add(pair)
                    pairs.append(pair)

        for child_table, child_uid in pairs:
            _put_tombstone(
                conn, child_table, child_uid, event["hlc"], event["event_id"], 1
            )

        if target is not None and local_id is not None:
            if table == "members":
                delete_member_documents_fts(conn, local_id)
                conn.execute("DELETE FROM members WHERE id = ?", (local_id,))
            else:
                delete_document_fts(conn, local_id)
                self._touch_document(local_id)
                conn.execute("DELETE FROM documents WHERE id = ?", (local_id,))
            if self.data_dir is not None:
                self._delete_files(table, target, local_id)

        self._purge_log(
            pairs, event["event_id"], tombstone=(event["hlc"], event["event_id"])
        )
        return "applied"

    def _delete_files(self, table: str, target: sqlite3.Row, local_id: str) -> None:
        data_dir = self.data_dir
        assert data_dir is not None
        if table == "members":
            try:
                delete_member_files(data_dir, local_id)
            except ValueError:
                pass  # an id that never passed the vault guard has no directory
            return
        member_id = target["member_id"]
        file_uuid = target["file_uuid"]
        # B5: never glob with an unvalidated pattern or an unvalidated directory.
        if not is_safe_local_id(member_id) or not is_safe_local_id(local_id):
            return
        files_root = (Path(data_dir) / "files").resolve()
        member_dir = (files_root / str(member_id)).resolve()
        try:
            member_dir.relative_to(files_root)
        except ValueError:
            return
        patterns = []
        if is_valid_file_uuid(file_uuid):
            patterns.append(f"{file_uuid}.*")
        patterns.append(f"{local_id}_p*")
        for pattern in patterns:
            try:
                candidates = list(member_dir.glob(pattern))
            except OSError:
                continue
            for path in candidates:
                try:
                    resolved = path.resolve()
                    resolved.relative_to(member_dir)
                except (ValueError, OSError):
                    continue
                if resolved.is_file():
                    resolved.unlink(missing_ok=True)
        study_dir = (member_dir / "dicom" / local_id).resolve()
        try:
            study_dir.relative_to(member_dir)
        except (ValueError, OSError):
            return
        if study_dir.is_dir():
            shutil.rmtree(study_dir, ignore_errors=True)

    def _purge_log(
        self,
        pairs: list[tuple[str, str]],
        keep_event_id: str,
        *,
        tombstone: tuple[str, str] | None = None,
    ) -> None:
        _purge_log(self.conn, pairs, keep_event_id, tombstone=tombstone)

    # -- blobs -----------------------------------------------------------

    def _fold_blob_ref(self, event: dict) -> str:
        payload = event["payload"]
        blob_id = str(payload["blob_id"])
        now = event["created_at"]
        row = self.conn.execute(
            "SELECT created_at FROM blob_refs WHERE blob_id = ?", (blob_id,)
        ).fetchone()
        created_at = str(row[0]) if row else now
        self.conn.execute(
            "INSERT INTO blob_refs(blob_id, storage_cid, relpath, size, chunk_count,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(blob_id) DO UPDATE SET storage_cid = excluded.storage_cid,"
            " relpath = excluded.relpath, size = excluded.size,"
            " chunk_count = excluded.chunk_count, updated_at = excluded.updated_at",
            (
                blob_id,
                payload.get("storage_cid"),
                payload.get("relpath"),
                _as_int(payload.get("size")),
                _as_int(payload.get("chunk_count")),
                created_at,
                now,
            ),
        )
        return "applied"

    # -- dispatch --------------------------------------------------------

    def _hard_delete_blocked(self, event: dict) -> bool:
        """B4: an entity event must never land on a hard-deleted uid.

        Only the entity's own uid and its cascading (FK ``ON DELETE CASCADE``)
        refs block; a ``SET NULL`` ref merely nulls its local FK. When a
        cascading ref is hard deleted the block is *transitive*: the event's own
        uid is hard-tombstoned too and everything already buffered for it is
        purged, so a child waiting on this entity (a page waiting on its
        document) can never land later.
        """
        payload = event["payload"]
        table = payload.get("table")
        if table not in TABLE_META:
            return False
        own = payload.get("sync_uid")
        if isinstance(own, str) and own and _any_hard_deleted(self.conn, {own}):
            return True
        refs = payload.get("refs")
        if not isinstance(refs, dict):
            return False
        cascading = {
            refs[name]
            for name in _cascade_ref_names(table)
            if isinstance(refs.get(name), str) and refs[name]
        }
        if not cascading or not _any_hard_deleted(self.conn, cascading):
            return False
        if isinstance(own, str) and is_valid_sync_uid(own):
            _put_tombstone(self.conn, table, own, event["hlc"], event["event_id"], 1)
            _purge_log(
                self.conn,
                {own},
                None,
                tombstone=(event["hlc"], event["event_id"]),
            )
        return True

    def fold(self, event: dict) -> str:
        kind = event["kind"]
        # B4: nothing may land on a hard-deleted uid — not the entity itself and
        # not any required uid it references. Checked before every fold so a
        # replayed old event can never resurrect purged PHI.
        if kind.startswith("entity."):
            if self._hard_delete_blocked(event):
                return "skipped"
        elif kind.startswith(("link.", "extraction.")) and _any_hard_deleted(
            self.conn, _referenced_uids(event["payload"])
        ):
            return "skipped"
        if kind == "entity.upsert":
            return self._fold_entity_upsert(event)
        if kind == "entity.patch":
            return self._fold_entity_patch(event)
        if kind == "entity.unverify":
            return self._fold_entity_unverify(event)
        if kind == "entity.delete":
            return self._fold_entity_delete(event)
        if kind == "link.upsert":
            return self._fold_link(event, True)
        if kind == "link.delete":
            return self._fold_link(event, False)
        if kind in ("extraction.completed", "extraction.reextract"):
            return self._fold_extraction(event)
        if kind == "hard_delete":
            return self._fold_hard_delete(event)
        if kind == "blob.ref":
            return self._fold_blob_ref(event)
        return "rejected"


_FOLD_ERRORS = (KeyError, TypeError, ValueError, sqlite3.Error)


def _fold_guarded(fold: _Fold, event: dict) -> str:
    """Fold one already-logged event (deferred replay) inside its own SAVEPOINT."""
    conn = fold.conn
    conn.execute("SAVEPOINT kindesk_fold_event")
    try:
        outcome = fold.fold(event)
    except _FOLD_ERRORS as exc:
        conn.execute("ROLLBACK TO SAVEPOINT kindesk_fold_event")
        conn.execute("RELEASE SAVEPOINT kindesk_fold_event")
        fold.errors.append(f"{event['event_id']}: {exc}")
        return "rejected"
    conn.execute("RELEASE SAVEPOINT kindesk_fold_event")
    return outcome


def _apply_one(fold: _Fold, event: dict) -> str:
    """Fold one incoming event and log it ONLY when it applied or deferred (B4)."""
    conn = fold.conn
    conn.execute("SAVEPOINT kindesk_fold_event")
    try:
        outcome = fold.fold(event)
        if outcome in ("applied", "defer"):
            _insert_event(
                conn,
                event["event_id"],
                event["hlc"],
                event["kind"],
                event["origin_device"],
                event["payload"],
                event["created_at"],
            )
            # B7: the local clock always advances past every accepted remote clock.
            hlc_receive(conn, event["hlc"], commit=False)
        if outcome == "defer":
            buffered = conn.execute(
                "SELECT COUNT(*) FROM sync_deferred_events"
            ).fetchone()[0]
            if buffered >= MAX_DEFERRED_EVENTS:
                raise ValueError("deferred queue is full")
            conn.execute(
                "INSERT OR REPLACE INTO sync_deferred_events"
                "(event_id, hlc, kind, origin_device, payload, created_at, reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    event["event_id"],
                    event["hlc"],
                    event["kind"],
                    event["origin_device"],
                    canonical_json(event["payload"]),
                    event["created_at"],
                    "missing parent",
                ),
            )
    except _FOLD_ERRORS as exc:
        conn.execute("ROLLBACK TO SAVEPOINT kindesk_fold_event")
        conn.execute("RELEASE SAVEPOINT kindesk_fold_event")
        fold.errors.append(f"{event['event_id']}: {exc}")
        return "rejected"
    conn.execute("RELEASE SAVEPOINT kindesk_fold_event")
    return outcome


def _submitted_event_id(raw: object) -> str | None:
    """The batch's own event id for ``raw``, when it has a usable one.

    A malformed event still deserves a per-event outcome whenever the caller
    named it; an event with no usable id cannot be keyed and is only counted.
    """
    if not isinstance(raw, dict):
        return None
    event_id = raw.get("event_id")
    if isinstance(event_id, str) and event_id.strip():
        return event_id
    return None


def apply_sync_events(
    conn: sqlite3.Connection,
    events: list[dict],
    *,
    data_dir: Path | None = None,
    allow_demo: bool = False,
) -> dict:
    """Fold a batch of events into the vault. Never raises for a bad event."""
    enable_sync_capture(conn)
    fold = _Fold(conn, Path(data_dir) if data_dir is not None else None, allow_demo)
    now_ms = int(time.time() * 1000)
    had_hard_delete = False
    # Per-event outcomes for the ids this batch submitted. The batch counters
    # alone cannot answer "what happened to *my* event": an unrelated orphan
    # already sitting in ``sync_deferred_events`` would otherwise leak into the
    # global ``deferred`` count and make a skipped event look deferred.
    outcomes: dict[str, str] = {}
    for raw in events or []:
        submitted_id = _submitted_event_id(raw)
        event, error = _normalize_event(raw)
        # B2: a validation error is terminal — never fold a half-validated event.
        if error is not None or event is None:
            fold.rejected += 1
            fold.errors.append(error or "invalid event")
            if submitted_id is not None:
                outcomes[submitted_id] = "rejected"
            continue
        event_id = event["event_id"]
        if _event_exists(conn, event_id):
            fold.skipped += 1
            outcomes[event_id] = "skipped"
            continue
        parsed_hlc = parse_hlc(event["hlc"])
        if parsed_hlc is None or parsed_hlc[0] > now_ms + MAX_HLC_FUTURE_DRIFT_MS:
            # B7: an unbounded future clock would pin every peer's HLC forever.
            fold.rejected += 1
            fold.errors.append(f"{event_id}: hlc outside the drift window")
            outcomes[event_id] = "rejected"
            continue
        fields = event["payload"].get("fields")
        if (
            not allow_demo
            and isinstance(fields, dict)
            and fields.get("is_demo")
        ):
            # B4: a demo row is rejected outright and never enters the log.
            fold.rejected += 1
            fold.errors.append(f"{event_id}: demo rows never sync")
            outcomes[event_id] = "rejected"
            continue
        if event["kind"] == "hard_delete":
            # The stored tombstone event must stay PHI-free.
            event = dict(event)
            event["payload"] = {
                "table": event["payload"]["table"],
                "sync_uid": event["payload"]["sync_uid"],
            }
            # Parity with the local hard delete: freed pages must be overwritten,
            # not merely marked free, so the deleted bytes leave the file.
            conn.execute("PRAGMA secure_delete = ON;")
        outcome = _apply_one(fold, event)
        if outcome == "applied":
            fold.applied += 1
            fold.progress = True
            outcomes[event_id] = "applied"
            if event["kind"] == "hard_delete":
                had_hard_delete = True
        elif outcome == "skipped":
            fold.skipped += 1
            outcomes[event_id] = "skipped"
        elif outcome == "defer":
            outcomes[event_id] = "deferred"
        else:
            fold.rejected += 1
            outcomes[event_id] = "rejected"

    # Deferred replay: only worth sweeping when this batch actually changed the
    # vault (M11) — otherwise nothing a buffered event waits on has moved.
    while fold.progress:
        rows = conn.execute(
            "SELECT event_id, hlc, kind, origin_device, payload, created_at"
            " FROM sync_deferred_events ORDER BY hlc, event_id"
        ).fetchall()
        if not rows:
            break
        progress = False
        for row in rows:
            event = {
                "event_id": str(row[0]),
                "hlc": str(row[1]),
                "kind": str(row[2]),
                "origin_device": str(row[3]),
                "payload": json.loads(row[4]),
                "created_at": str(row[5]),
            }
            outcome = _fold_guarded(fold, event)
            if outcome == "defer":
                continue
            conn.execute(
                "DELETE FROM sync_deferred_events WHERE event_id = ?",
                (event["event_id"],),
            )
            progress = True
            if outcome == "applied":
                fold.applied += 1
            elif outcome == "skipped":
                fold.skipped += 1
            else:
                fold.rejected += 1
            # Only an event *this batch* submitted can have its outcome revised
            # here; an unrelated orphan resolved by the sweep must never write
            # into the submitted batch's map.
            if outcomes.get(event["event_id"]) == "deferred":
                outcomes[event["event_id"]] = (
                    "applied" if outcome == "applied"
                    else "skipped" if outcome == "skipped"
                    else "rejected"
                )
        if not progress:
            break

    # Deterministic derived state (§3.3).
    for doc_id in sorted(fold.touched_doc_ids):
        sync_document_fts(conn, doc_id)
    conn.commit()
    if had_hard_delete:
        # Outside the transaction: the deleted pages must leave the WAL too, so
        # a remote hard delete wipes the disk exactly like a local one.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    deferred = conn.execute("SELECT COUNT(*) FROM sync_deferred_events").fetchone()[0]
    for member_id in sorted(fold.renamed_member_ids):
        exists = conn.execute(
            "SELECT 1 FROM members WHERE id = ?", (member_id,)
        ).fetchone()
        if exists is not None:
            # Commits internally, so it must run outside the fold transaction.
            reconcile_member_document_mismatches(conn, member_id)

    return {
        "applied": fold.applied,
        "skipped": fold.skipped,
        "deferred": int(deferred),
        "rejected": fold.rejected,
        "errors": fold.errors,
        "outcomes": outcomes,
    }


# ---------------------------------------------------------------------------
# Genesis snapshot
# ---------------------------------------------------------------------------


def _genesis_payload(
    conn: sqlite3.Connection, meta: TableMeta, row: sqlite3.Row
) -> dict:
    fields = {column: row[column] for column in meta.synced_columns}
    refs: dict[str, object] = {}
    for ref_name, (col, target, _required) in meta.fk_refs.items():
        fk_value = row[col]
        if fk_value is None:
            refs[ref_name] = None
            continue
        target_meta = TABLE_META[target]
        ref_row = conn.execute(
            f"SELECT sync_uid FROM {target} WHERE {target_meta.pk_col} = ?",
            (fk_value,),
        ).fetchone()
        refs[ref_name] = ref_row[0] if ref_row else None
    if meta.table == "document_pages":
        # The page's member, resolved through its document (B4 completion): a
        # peer that never held the document still blocks the page once the
        # member is hard deleted.
        refs[_PAGE_MEMBER_REF] = _document_member_uid(conn, row["document_id"])
    return {"table": meta.table, "sync_uid": row["sync_uid"], "fields": fields, "refs": refs}


def _list_row_uid(member_uid: str, table: str, name: str) -> str:
    """The same id on every device for an item typed into the member form."""
    return str(uuid.uuid5(_PROFILE_LIST_NAMESPACE, f"{member_uid}:{table}:{name}"))


def _held_before(conn: sqlite3.Connection, member_uid: str, table: str, name: str) -> bool:
    """True when the history already has an item of this name for this member."""
    field = {t: f for _column, t, f in _LEGACY_CLINICAL_LISTS}[table]
    return any(
        str(row[0]).strip().lower() == name
        for row in conn.execute(
            f"SELECT json_extract(payload, '$.fields.{field}') FROM sync_events"
            " WHERE kind = 'entity.upsert' AND json_extract(payload, '$.table') = ?"
            " AND json_extract(payload, '$.refs.member_sync_uid') = ?",
            (table, member_uid),
        )
    )


def add_typed_list_items(
    conn: sqlite3.Connection, member_id: str, before: dict | None = None
) -> int:
    """Turn items just typed into the member form into rows. Returns new rows.

    Call it right after the member was saved and its event recorded. ``before`` is
    the member as it was, so an item that was already in the form is left alone:
    if it has no row, someone deleted it. An item the member already has is skipped.
    """
    member = conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    member_uid = str(ensure_row_sync_uid(conn, "members", member_id, commit=False))
    now = _utcnow()
    added = 0
    for column, table, field in _LEGACY_CLINICAL_LISTS:
        skip = {str(v).strip().lower() for v in (before or {}).get(table) or []}
        skip |= {
            str(row[0]).strip().lower()
            for row in conn.execute(
                f"SELECT {field} FROM {table} WHERE member_id = ?", (member_id,)
            )
        }
        for value in json.loads(member[column] or "[]"):
            text = str(value).strip()
            name = text.lower()
            if not name or name in skip:
                continue
            skip.add(name)
            uid = _list_row_uid(member_uid, table, name)
            if (
                _get_tombstone(conn, table, uid) is not None
                or conn.execute(
                    f"SELECT 1 FROM {table} WHERE sync_uid = ?", (uid,)
                ).fetchone()
            ):
                uid = generate_uuid7()  # typed again after a delete or a rename
            cur = conn.execute(
                f"INSERT INTO {table} (member_id, sync_uid, {field}, verified, created_at,"
                " updated_at) VALUES (?, ?, ?, 1, ?, ?)",
                (member_id, uid, text, now, now),
            )
            emit_local_upsert(conn, table, cur.lastrowid)
            added += 1
    mark_typed_lists_handled(conn, member_id)
    conn.commit()
    return added


def _share_profile_list_rows(conn: sqlite3.Connection) -> dict[tuple[str, str], tuple[str, str]]:
    """Make rows from a member's typed lists identical on every device.

    ``db._migrate_legacy_clinical_lists`` turns the medications, allergies and
    conditions typed into the member form into rows at the next start. The member
    syncs, so every device does this for itself; with random ids each would keep a
    separate copy that edits and deletes from the others never reach. Only rows no
    other device has heard of are touched.

    Returns ``{(table, sync_uid): (member sync_uid, list column)}``: their event takes
    the time the list was typed, so it never beats a later edit from another device.
    """
    shared_rows: dict[tuple[str, str], tuple[str, str]] = {}
    for member in conn.execute(
        "SELECT id, sync_uid, created_at, medications_json, allergies_json,"
        " conditions_json FROM members WHERE is_demo = 0"
    ).fetchall():
        for column, table, field in _LEGACY_CLINICAL_LISTS:
            try:
                values = json.loads(member[column] or "[]")
            except ValueError:
                continue
            if not member["sync_uid"] or not isinstance(values, list):
                continue
            names = {str(value).strip().lower() for value in values if value is not None}
            for row in conn.execute(
                f"SELECT id, sync_uid, {field} AS name FROM {table} WHERE member_id = ?"
                " AND document_id IS NULL AND verified = 1 AND NOT EXISTS"
                " (SELECT 1 FROM sync_field_clocks"
                f"  WHERE entity_table = '{table}' AND entity_sync_uid = {table}.sync_uid)",
                (member["id"],),
            ).fetchall():
                name = str(row["name"]).strip().lower()
                if name not in names:
                    continue
                if table == "conditions" and any(
                    conn.execute(
                        f"SELECT 1 FROM {user} WHERE condition_id = ? LIMIT 1", (row["id"],)
                    ).fetchone()
                    for user in ("condition_documents", "medications", "scenarios")
                ):
                    continue  # already linked under its present id
                shared = _list_row_uid(str(member["sync_uid"]), table, name)
                if (
                    _get_tombstone(conn, table, shared) is not None
                    or _held_before(conn, str(member["sync_uid"]), table, name)
                    or conn.execute(
                        f"SELECT 1 FROM {table} WHERE sync_uid = ? AND id != ?",
                        (shared, row["id"]),
                    ).fetchone()
                ):
                    # Deleted somewhere already, or here under the shared or another id.
                    conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))
                else:
                    conn.execute(
                        f"UPDATE {table} SET sync_uid = ?, created_at = ?, updated_at = ?"
                        " WHERE id = ?",
                        (shared, member["created_at"], member["created_at"], row["id"]),
                    )
                    shared_rows[(table, shared)] = (str(member["sync_uid"]), column)
    conn.commit()
    return shared_rows


def record_existing_rows(conn: sqlite3.Connection) -> int:
    """Put every row that is not in the sync history yet into it. Runs at each start."""
    backfill_sync_uids(conn)
    return emit_genesis_events(conn, list_rows=_share_profile_list_rows(conn))


def emit_genesis_events(
    conn: sqlite3.Connection,
    *,
    include_demo: bool = False,
    list_rows: dict[tuple[str, str], tuple[str, str]] | None = None,
) -> int:
    """Emit one genesis event per row that has no history yet. Returns new events."""
    enable_sync_capture(conn)
    backfill_sync_uids(conn)
    device = ensure_device_id(conn)
    emitted = 0

    for table in GENESIS_ORDER:
        meta = TABLE_META[table]
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid ASC").fetchall()
        for row in rows:
            uid = row["sync_uid"]
            if not uid:
                continue
            tomb = _get_tombstone(conn, table, str(uid))
            if tomb is not None and tomb[2]:
                continue
            if not include_demo and is_demo_entity(conn, table, row):
                continue
            if _get_clock(conn, table, str(uid), _UPSERT_CLOCK_FIELD) is not None:
                continue  # already in the history; a new event would beat a peer's edit
            event_id = f"genesis:{table}:{uid}"
            if _event_exists(conn, event_id):
                continue
            payload = _genesis_payload(conn, meta, row)
            typed = (list_rows or {}).get((table, str(uid)))
            # Members come first in GENESIS_ORDER, so the list has its clock by now.
            clock = _get_clock(conn, "members", *typed) if typed else None
            hlc = clock[0] if clock else hlc_tick(conn)
            created_at = _utcnow()
            _insert_event(
                conn, event_id, hlc, "entity.upsert", device, payload, created_at
            )
            for column in meta.synced_columns:
                _set_clock(conn, table, str(uid), column, hlc, event_id)
            for ref_name in meta.fk_refs:
                if payload["refs"].get(ref_name) is not None:
                    _set_clock(conn, table, str(uid), ref_name, hlc, event_id)
            _set_clock(conn, table, str(uid), _UPSERT_CLOCK_FIELD, hlc, event_id)
            emitted += 1

    for join_table, join in JOIN_META.items():
        parent_meta = TABLE_META[join["parent_table"]]
        rows = conn.execute(
            f"SELECT {join['parent_col']}, {join['document_col']} FROM {join_table}"
            f" ORDER BY {join['parent_col']}, {join['document_col']}"
        ).fetchall()
        for row in rows:
            parent_row = conn.execute(
                f"SELECT * FROM {join['parent_table']}"
                f" WHERE {parent_meta.pk_col} = ?",
                (row[0],),
            ).fetchone()
            document_row = conn.execute(
                "SELECT id, sync_uid FROM documents WHERE id = ?", (row[1],)
            ).fetchone()
            if parent_row is None or document_row is None:
                continue
            parent_uid = str(parent_row["sync_uid"] or "")
            document_uid = str(document_row["sync_uid"] or "")
            if not parent_uid or not document_uid:
                continue
            if not include_demo and (
                is_demo_entity(conn, join["parent_table"], parent_row)
                or _document_is_demo(conn, document_row["id"])
            ):
                continue
            link_key = f"{parent_uid}:{document_uid}"
            if _get_clock(conn, join_table, link_key, "linked") is not None:
                continue
            event_id = f"genesis:{join_table}:{parent_uid}:{document_uid}"
            if _event_exists(conn, event_id):
                continue
            payload = {
                "table": join_table,
                join["parent_ref"]: parent_uid,
                "document_sync_uid": document_uid,
            }
            hlc = hlc_tick(conn)
            _insert_event(
                conn,
                event_id,
                hlc,
                "link.upsert",
                device,
                payload,
                _utcnow(),
            )
            _set_clock(
                conn, join_table, f"{parent_uid}:{document_uid}", "linked", hlc, event_id
            )
            emitted += 1

    conn.commit()
    return emitted


# ---------------------------------------------------------------------------
# Logical rebuild comparator
# ---------------------------------------------------------------------------


def canonical_synced_state(
    conn: sqlite3.Connection, *, include_demo: bool = False
) -> dict:
    """Every synced table's logical state keyed by ``sync_uid``.

    Local integer ids never appear, so two vaults that folded the same events
    with different ``AUTOINCREMENT`` allocations compare equal.
    """
    state: dict[str, dict] = {"tables": {}, "links": {}, "documents_fts": {}}

    for table in GENESIS_ORDER:
        meta = TABLE_META[table]
        entries: dict[str, dict] = {}
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY sync_uid").fetchall():
            uid = row["sync_uid"]
            if not uid:
                continue
            if not include_demo and is_demo_entity(conn, table, row):
                continue
            entry: dict[str, object] = {
                column: row[column] for column in meta.synced_columns
            }
            refs: dict[str, object] = {}
            for ref_name, (col, target, _required) in meta.fk_refs.items():
                fk_value = row[col]
                if fk_value is None:
                    refs[ref_name] = None
                    continue
                target_meta = TABLE_META[target]
                ref_row = conn.execute(
                    f"SELECT sync_uid FROM {target} WHERE {target_meta.pk_col} = ?",
                    (fk_value,),
                ).fetchone()
                refs[ref_name] = ref_row[0] if ref_row else None
            entry["refs"] = refs
            entries[str(uid)] = entry
        state["tables"][table] = entries

    for join_table, join in JOIN_META.items():
        parent_meta = TABLE_META[join["parent_table"]]
        pairs: list[list[str]] = []
        for row in conn.execute(
            f"SELECT {join['parent_col']}, {join['document_col']} FROM {join_table}"
        ).fetchall():
            parent_row = conn.execute(
                f"SELECT * FROM {join['parent_table']}"
                f" WHERE {parent_meta.pk_col} = ?",
                (row[0],),
            ).fetchone()
            document_row = conn.execute(
                "SELECT id, sync_uid FROM documents WHERE id = ?", (row[1],)
            ).fetchone()
            if parent_row is None or document_row is None:
                continue
            if not include_demo and (
                is_demo_entity(conn, join["parent_table"], parent_row)
                or _document_is_demo(conn, document_row["id"])
            ):
                continue
            pairs.append([str(parent_row["sync_uid"]), str(document_row["sync_uid"])])
        state["links"][join_table] = sorted(pairs)

    fts: dict[str, dict] = {}
    for row in conn.execute(
        "SELECT d.id AS doc_id, d.sync_uid AS sync_uid, f.title, f.notes, f.summary,"
        " f.provider_org, f.body_text"
        " FROM documents_fts f JOIN documents d ON d.id = f.document_id"
    ).fetchall():
        if not row["sync_uid"]:
            continue
        if not include_demo and _document_is_demo(conn, row["doc_id"]):
            continue
        fts[str(row["sync_uid"])] = {
            "title": row["title"],
            "notes": row["notes"],
            "summary": row["summary"],
            "provider_org": row["provider_org"],
            "body_text": row["body_text"],
        }
    state["documents_fts"] = fts
    return state


# ---------------------------------------------------------------------------
# Log purge (invariant 10: deleted PHI leaves the log)
# ---------------------------------------------------------------------------


def _purge_decision(
    kind: str, payload: object, target_uids: set[str]
) -> tuple[bool, dict | None]:
    """``(purge, scrubbed_payload)`` for one stored event.

    Exact uid equality only (B3) — never a substring or LIKE match, so purging
    uid ``…aaaa`` can never delete the log entry of an unrelated ``…aaaab`` row.
    An event is dropped only when replaying it could resurrect deleted PHI: its
    own uid, a cascading (FK ``ON DELETE CASCADE``) ref, or a link / extraction
    document uid. An entity event whose ``SET NULL`` ref points at a purged uid
    SURVIVES with that ref scrubbed to ``None`` — the clinical row it creates
    outlives the document it came from.
    """
    if not isinstance(payload, dict):
        return False, None
    own = payload.get("sync_uid")
    if isinstance(own, str) and own in target_uids:
        return True, None
    if kind.startswith("entity."):
        table = payload.get("table")
        refs = payload.get("refs")
        if not isinstance(refs, dict):
            return False, None
        for name in _cascade_ref_names(table):
            value = refs.get(name)
            if isinstance(value, str) and value in target_uids:
                return True, None
        scrubbed: dict | None = None
        for name in _set_null_ref_names(table):
            value = refs.get(name)
            if isinstance(value, str) and value in target_uids:
                refs[name] = None
                scrubbed = payload
        return False, scrubbed
    if kind.startswith("link."):
        for key in ("scenario_sync_uid", "condition_sync_uid", "document_sync_uid"):
            value = payload.get(key)
            if isinstance(value, str) and value in target_uids:
                return True, None
        return False, None
    if kind.startswith("extraction."):
        value = payload.get("document_sync_uid")
        if isinstance(value, str) and value in target_uids:
            return True, None
    return False, None


def _purge_stored_events(
    conn: sqlite3.Connection,
    store: str,
    rowid_col: str,
    target_uids: set[str],
    keep_event_id: str | None,
    tombstone: tuple[str, str] | None,
) -> list[tuple[str, str]]:
    """Purge / scrub one event store; return the entity uids a hard delete kills.

    ``tombstone`` is the ``(hlc, event_id)`` of the hard delete that triggered
    this purge. Every purged entity event's own uid is then hard-tombstoned as
    well: such an event never landed, so nothing else records that the uid is
    gone — without the tombstone a later event that only references that entity
    (a legacy ``document_pages`` event without ``member_sync_uid``) would defer
    forever behind a row that can never arrive instead of being blocked
    unlogged.
    """
    killed: list[tuple[str, str]] = []
    for row in conn.execute(
        f"SELECT {rowid_col}, event_id, kind, payload FROM {store}"
    ).fetchall():
        if keep_event_id and str(row[1]) == keep_event_id:
            continue
        kind = str(row[2])
        if kind == "hard_delete":
            continue
        try:
            payload = json.loads(row[3])
        except (TypeError, ValueError):
            payload = None
        purge, scrubbed = _purge_decision(kind, payload, target_uids)
        if purge:
            conn.execute(f"DELETE FROM {store} WHERE {rowid_col} = ?", (row[0],))
            if (
                tombstone is not None
                and kind.startswith("entity.")
                and isinstance(payload, dict)
            ):
                own = payload.get("sync_uid")
                table = payload.get("table")
                if (
                    isinstance(own, str)
                    and is_valid_sync_uid(own)
                    and table in TABLE_META
                ):
                    _put_tombstone(conn, table, own, tombstone[0], tombstone[1], 1)
                    killed.append((table, own))
        elif scrubbed is not None:
            conn.execute(
                f"UPDATE {store} SET payload = ? WHERE {rowid_col} = ?",
                (canonical_json(scrubbed), row[0]),
            )
    return killed


def _purge_events(
    conn: sqlite3.Connection,
    target_uids: set[str],
    keep_event_id: str | None,
    tombstone: tuple[str, str] | None,
    stores: tuple[tuple[str, str], ...],
) -> list[tuple[str, str]]:
    """Purge ``stores`` for ``target_uids``, cascading onto newly killed uids."""
    pending = set(target_uids)
    seen: set[str] = set()
    killed: list[tuple[str, str]] = []
    while True:
        uids = pending - seen
        if not uids:
            return killed
        seen |= uids
        for store, rowid_col in stores:
            for pair in _purge_stored_events(
                conn, store, rowid_col, uids, keep_event_id, tombstone
            ):
                if pair not in killed:
                    killed.append(pair)
                pending.add(pair[1])


def _purge_deferred_for_uids(
    conn: sqlite3.Connection,
    target_uids: set[str],
    *,
    tombstone: tuple[str, str] | None = None,
) -> None:
    _purge_events(
        conn,
        target_uids,
        None,
        tombstone,
        (("sync_deferred_events", "event_id"),),
    )


def _purge_log(
    conn: sqlite3.Connection,
    pairs: Iterable[object],
    keep_event_id: str | None,
    *,
    tombstone: tuple[str, str] | None = None,
) -> None:
    """Drop every log entry that references one of ``pairs``.

    ``pairs`` holds ``(table, sync_uid)`` pairs, or bare uids when the table is
    unknown (the transitive hard-delete guard). Matching is exact and
    structured: an event is removed only when one of its uid fields *equals* a
    target uid, and a field clock only when its entity uid (or one half of a
    ``parent:document`` link key) equals a target uid. ``hard_delete`` events
    are PHI-free deletion records and are always kept. ``tombstone`` carries the
    ``(hlc, event_id)`` of the hard delete driving this purge so the uids of the
    events it kills are hard-tombstoned too.
    """
    normalized: list[tuple[str | None, str]] = []
    for item in pairs or ():
        if isinstance(item, tuple) and len(item) == 2:
            normalized.append((str(item[0]), str(item[1])))
        else:
            normalized.append((None, str(item)))
    target_uids = {uid for _table, uid in normalized if uid}
    if not target_uids:
        return
    killed = _purge_events(
        conn,
        target_uids,
        keep_event_id,
        tombstone,
        (("sync_events", "seq"), ("sync_deferred_events", "event_id")),
    )
    known = set(normalized)
    for pair in killed:
        if pair not in known:
            known.add(pair)
            normalized.append(pair)
    target_uids |= {uid for _table, uid in killed}
    for table, uid in normalized:
        if table is None:
            conn.execute(
                "DELETE FROM sync_field_clocks WHERE entity_sync_uid = ?", (uid,)
            )
        else:
            conn.execute(
                "DELETE FROM sync_field_clocks"
                " WHERE entity_table = ? AND entity_sync_uid = ?",
                (table, uid),
            )
        conn.execute(
            "DELETE FROM sync_extraction_rows WHERE entity_sync_uid = ?", (uid,)
        )
        conn.execute(
            "DELETE FROM sync_extraction_rows WHERE document_sync_uid = ?", (uid,)
        )
        conn.execute(
            "DELETE FROM sync_extraction_runs WHERE document_sync_uid = ?", (uid,)
        )
    for row in conn.execute(
        "SELECT entity_table, entity_sync_uid, field_name FROM sync_field_clocks"
    ).fetchall():
        key = str(row[1])
        halves = set(key.split(":")) if ":" in key else {key}
        if halves & target_uids:
            conn.execute(
                "DELETE FROM sync_field_clocks WHERE entity_table = ?"
                " AND entity_sync_uid = ? AND field_name = ?",
                (row[0], row[1], row[2]),
            )


# ---------------------------------------------------------------------------
# Local mutation capture (phase 2b)
# ---------------------------------------------------------------------------


def _local_capture(fn):
    """Local capture must never break the write path it observes.

    ``emit_local_hard_delete`` is exempt: a swallowed purge failure would leave
    deleted PHI in the log, so it is registered separately below and propagates.
    """

    @functools.wraps(fn)
    def wrapper(conn: sqlite3.Connection, *args, **kwargs):
        try:
            return fn(conn, *args, **kwargs)
        except Exception:  # noqa: BLE001 — capture is best-effort by design
            logger.warning("sync capture failed in %s", fn.__name__, exc_info=True)
            return None

    return wrapper


def ensure_row_sync_uid(
    conn: sqlite3.Connection, table: str, local_pk: object, *, commit: bool = True
) -> str | None:
    """Return the row's ``sync_uid``, minting one when the column is still empty."""
    meta = TABLE_META.get(table)
    if meta is None:
        return None
    row = conn.execute(
        f"SELECT sync_uid FROM {table} WHERE {meta.pk_col} = ?", (local_pk,)
    ).fetchone()
    if row is None:
        return None
    uid = str(row[0] or "")
    if uid:
        return uid
    uid = generate_uuid7()
    conn.execute(
        f"UPDATE {table} SET sync_uid = ? WHERE {meta.pk_col} = ?", (uid, local_pk)
    )
    if commit:
        conn.commit()
    return uid


def _row_with_uid(
    conn: sqlite3.Connection, table: str, local_pk: object, *, commit: bool = True
):
    """``(meta, row, sync_uid)`` for a local row, backfilling ``sync_uid`` first."""
    meta = TABLE_META.get(table)
    if meta is None:
        return None, None, None
    uid = ensure_row_sync_uid(conn, table, local_pk, commit=commit)
    if uid is None:
        return meta, None, None
    row = conn.execute(
        f"SELECT * FROM {table} WHERE {meta.pk_col} = ?", (local_pk,)
    ).fetchone()
    return meta, row, uid


def _ref_uid(conn: sqlite3.Connection, target: str, fk_value: object) -> str | None:
    if fk_value is None:
        return None
    target_meta = TABLE_META[target]
    row = conn.execute(
        f"SELECT sync_uid FROM {target} WHERE {target_meta.pk_col} = ?", (fk_value,)
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _emit(
    conn: sqlite3.Connection, kind: str, payload: dict
) -> tuple[str, str]:
    """Append one local event; returns ``(event_id, hlc)``.

    Never commits (M13): the caller's transaction owns the write, so a local
    hard delete and its log purge land atomically or not at all.
    """
    hlc = hlc_tick(conn, commit=False)
    event_id = generate_uuid7()
    _insert_event(
        conn, event_id, hlc, kind, ensure_device_id(conn, commit=False), payload, _utcnow()
    )
    return event_id, hlc


def collect_descendant_sync_uids(
    conn: sqlite3.Connection, table: str, local_pk: object
) -> tuple[str | None, list[tuple[str, str]]]:
    """Capture ``(target_uid, [(child_table, child_uid), …])`` BEFORE a hard delete.

    The FK cascade removes the children, so this must run while the rows still
    exist. Returns ``(None, [])`` for anything that is not a member or document.
    """
    meta = TABLE_META.get(table)
    if meta is None or table not in ("members", "documents"):
        return None, []
    target = ensure_row_sync_uid(conn, table, local_pk, commit=False)
    if target is None:
        return None, []
    return target, collect_cascade_descendants(conn, table, local_pk)


@_local_capture
def emit_local_upsert(
    conn: sqlite3.Connection,
    table: str,
    local_pk: object,
    *,
    extraction_run_id: str | None = None,
    commit: bool = False,
) -> str | None:
    """Emit an ``entity.upsert`` for a freshly written local row."""
    meta, row, uid = _row_with_uid(conn, table, local_pk, commit=False)
    if meta is None or row is None or uid is None:
        return None
    if is_demo_entity(conn, table, row) or not sync_in_use(conn):
        return None
    payload = _genesis_payload(conn, meta, row)
    if extraction_run_id:
        payload["extraction_run_id"] = extraction_run_id
    event_id, hlc = _emit(conn, "entity.upsert", payload)
    for column in meta.synced_columns:
        _set_clock(conn, table, uid, column, hlc, event_id)
    for ref_name in meta.fk_refs:
        if payload["refs"].get(ref_name) is not None:
            _set_clock(conn, table, uid, ref_name, hlc, event_id)
    _set_clock(conn, table, uid, _UPSERT_CLOCK_FIELD, hlc, event_id)
    document_uid = payload["refs"].get("document_sync_uid")
    if extraction_run_id and document_uid:
        conn.execute(
            "INSERT OR IGNORE INTO sync_extraction_rows"
            "(document_sync_uid, extraction_run_id, entity_table, entity_sync_uid)"
            " VALUES (?, ?, ?, ?)",
            (document_uid, extraction_run_id, table, uid),
        )
    if commit:
        conn.commit()
    return event_id


@_local_capture
def emit_local_patch(
    conn: sqlite3.Connection,
    table: str,
    local_pk: object,
    changed_fields: Iterable[str],
    *,
    commit: bool = False,
) -> str | None:
    """Emit an ``entity.patch`` carrying only the columns that just changed."""
    meta, row, uid = _row_with_uid(conn, table, local_pk, commit=False)
    if meta is None or row is None or uid is None:
        return None
    if not meta.patchable or is_demo_entity(conn, table, row) or not sync_in_use(conn):
        return None
    wanted = {str(name) for name in changed_fields or ()}
    wanted.add("updated_at")  # a local write always stamps it
    fields = {
        column: row[column] for column in meta.synced_columns if column in wanted
    }
    refs: dict[str, object] = {}
    for ref_name, (col, target, _required) in meta.fk_refs.items():
        if col in wanted:
            refs[ref_name] = _ref_uid(conn, target, row[col])
    if not fields and not refs:
        return None
    payload = {"table": table, "sync_uid": uid, "fields": fields, "refs": refs}
    event_id, hlc = _emit(conn, "entity.patch", payload)
    for column in fields:
        _set_clock(conn, table, uid, column, hlc, event_id)
    for ref_name in refs:
        _set_clock(conn, table, uid, ref_name, hlc, event_id)
    if commit:
        conn.commit()
    return event_id


@_local_capture
def emit_local_delete(
    conn: sqlite3.Connection,
    table: str,
    sync_uid: str,
    *,
    is_demo: bool = False,
    commit: bool = False,
) -> str | None:
    """Emit an ``entity.delete`` tombstone for a row the caller already removed."""
    if not sync_uid or table not in TABLE_META or is_demo:
        return None
    if not sync_in_use(conn):
        return None
    event_id, hlc = _emit(conn, "entity.delete", {"table": table, "sync_uid": sync_uid})
    _put_tombstone(conn, table, sync_uid, hlc, event_id, 0)
    if commit:
        conn.commit()
    return event_id


def emit_local_hard_delete(
    conn: sqlite3.Connection,
    table: str,
    sync_uid: str,
    descendant_uids: list[tuple[str, str]] | None = None,
    *,
    is_demo: bool = False,
    commit: bool = False,
) -> str | None:
    """Emit a PHI-free ``hard_delete`` and purge every prior log entry it touches.

    Deliberately NOT wrapped in :func:`_local_capture` (M13): if the purge fails
    the caller's transaction must roll back rather than leave deleted PHI in the
    log behind a swallowed exception.
    """
    if not sync_uid or table not in ("members", "documents") or is_demo:
        return None
    if not sync_in_use(conn):
        return None
    payload = {"table": table, "sync_uid": sync_uid}
    event_id, hlc = _emit(conn, "hard_delete", payload)
    pairs: list[tuple[str, str]] = [(table, sync_uid)]
    seen = set(pairs)
    for child_table, child_uid in descendant_uids or []:
        pair = (str(child_table), str(child_uid))
        if pair[1] and pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    for pair_table, pair_uid in pairs:
        _put_tombstone(conn, pair_table, pair_uid, hlc, event_id, 1)
    _purge_log(conn, pairs, event_id, tombstone=(hlc, event_id))
    if commit:
        conn.commit()
    return event_id


def resolve_link_uids(
    conn: sqlite3.Connection,
    join_table: str,
    parent_local_id: object,
    document_local_id: object,
    *,
    commit: bool = False,
) -> tuple[str | None, str | None]:
    """``(parent_sync_uid, document_sync_uid)`` for a join-table row."""
    join = JOIN_META.get(join_table)
    if join is None:
        return None, None
    parent_uid = ensure_row_sync_uid(
        conn, join["parent_table"], parent_local_id, commit=commit
    )
    document_uid = ensure_row_sync_uid(
        conn, "documents", document_local_id, commit=commit
    )
    return parent_uid, document_uid


@_local_capture
def emit_local_link_upsert(
    conn: sqlite3.Connection,
    join_table: str,
    parent_local_id: object,
    document_local_id: object,
    *,
    commit: bool = False,
) -> str | None:
    """Emit a ``link.upsert`` for a freshly attached document."""
    join = JOIN_META.get(join_table)
    if join is None or not sync_in_use(conn):
        return None
    parent_uid, document_uid = resolve_link_uids(
        conn, join_table, parent_local_id, document_local_id
    )
    if not parent_uid or not document_uid:
        return None
    parent_row = conn.execute(
        f"SELECT * FROM {join['parent_table']}"
        f" WHERE {TABLE_META[join['parent_table']].pk_col} = ?",
        (parent_local_id,),
    ).fetchone()
    if parent_row is not None and is_demo_entity(conn, join["parent_table"], parent_row):
        return None
    if _document_is_demo(conn, document_local_id):
        return None
    payload = {
        "table": join_table,
        join["parent_ref"]: parent_uid,
        "document_sync_uid": document_uid,
    }
    event_id, hlc = _emit(conn, "link.upsert", payload)
    _set_clock(
        conn, join_table, f"{parent_uid}:{document_uid}", "linked", hlc, event_id
    )
    if commit:
        conn.commit()
    return event_id


@_local_capture
def emit_local_link_delete(
    conn: sqlite3.Connection,
    join_table: str,
    parent_sync_uid: str,
    document_sync_uid: str,
    *,
    is_demo: bool = False,
    commit: bool = False,
) -> str | None:
    """Emit a ``link.delete`` for a detached document."""
    join = JOIN_META.get(join_table)
    if join is None or is_demo or not sync_in_use(conn):
        return None
    if not parent_sync_uid or not document_sync_uid:
        return None
    payload = {
        "table": join_table,
        join["parent_ref"]: parent_sync_uid,
        "document_sync_uid": document_sync_uid,
    }
    event_id, hlc = _emit(conn, "link.delete", payload)
    _set_clock(
        conn,
        join_table,
        f"{parent_sync_uid}:{document_sync_uid}",
        "linked",
        hlc,
        event_id,
    )
    if commit:
        conn.commit()
    return event_id


@_local_capture
def emit_local_extraction_completed(
    conn: sqlite3.Connection,
    document_local_id: object,
    extraction_run_id: str,
    *,
    is_reextract: bool = False,
    commit: bool = False,
) -> str | None:
    """Close an extraction run so peers can reconcile concurrent extractions.

    B6: the local run is recorded in ``sync_extraction_runs`` and reconciled with
    the exact same deterministic winner rule a remote event uses, so a device that
    re-extracts never stays permanently out of step with its peers.
    """
    document_uid = ensure_row_sync_uid(
        conn, "documents", document_local_id, commit=False
    )
    if not document_uid or not extraction_run_id:
        return None
    if _document_is_demo(conn, document_local_id) or not sync_in_use(conn):
        return None
    payload = {
        "document_sync_uid": document_uid,
        "extraction_run_id": extraction_run_id,
        "is_reextract": bool(is_reextract),
    }
    kind = "extraction.reextract" if is_reextract else "extraction.completed"
    event_id, hlc = _emit(conn, kind, payload)
    _record_extraction_run(
        conn, document_uid, extraction_run_id, hlc, bool(is_reextract)
    )
    for doc_id in _reconcile_extraction_runs(conn, document_uid):
        sync_document_fts(conn, doc_id)
    if commit:
        conn.commit()
    return event_id


def list_sync_event_ids(
    conn: sqlite3.Connection, *, after_seq: int = 0, limit: int = 5000
) -> dict:
    """The id-only pull surface: event ids after ``after_seq``, ordered by ``seq``.

    A caller pages with ``after_seq=last_seq``; ``last_seq`` is the ``seq`` of the
    last id on the page (or ``after_seq`` when the page is empty), and ``has_more``
    says whether rows remain beyond it. Raises ``ValueError`` for an out-of-range
    ``after_seq`` / ``limit``.
    """
    try:
        after = int(after_seq)
        page_limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError("invalid sync id query parameters") from None
    if after < 0 or not (1 <= page_limit <= MAX_SYNC_EVENT_IDS_LIMIT):
        raise ValueError("invalid sync id query parameters")
    rows = conn.execute(
        "SELECT seq, event_id FROM sync_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
        (after, page_limit + 1),
    ).fetchall()
    has_more = len(rows) > page_limit
    page = rows[:page_limit]
    event_ids = [str(row["event_id"]) for row in page]
    last_seq = int(page[-1]["seq"]) if page else after
    return {"event_ids": event_ids, "last_seq": last_seq, "has_more": has_more}


def _serialized_size(event: dict) -> int:
    """Serialized JSON **bytes** of one pull row (plus its separator).

    ``len(str)`` counts characters, not bytes: a Devanagari or emoji field
    serialises to two to four bytes per character, so a character count would
    let a page blow past ``max_bytes`` on the wire by a factor of four.
    """
    return len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1


def list_sync_events(
    conn: sqlite3.Connection,
    *,
    after_seq: int = 0,
    limit: int = 500,
    max_bytes: int = DEFAULT_SYNC_PAGE_MAX_BYTES,
) -> dict:
    """The pull surface: events after ``after_seq`` with the payload bytes verbatim.

    ``payload`` stays the canonical JSON string stored in ``sync_events`` so the
    C++ core can seal exactly the bytes the engine wrote.

    ``max_bytes`` caps the estimated serialized JSON size of one page: rows are
    accumulated while they fit, and a page that stopped early for the budget sets
    ``has_more`` with ``last_seq`` at its last row. At least one row is always
    emitted when any row exists, so a caller always makes progress.
    """
    after = max(0, _as_int(after_seq))
    raw_limit = _as_int(limit)
    capped = 1 if raw_limit < 1 else min(1000, raw_limit)
    budget = _as_int(max_bytes)
    if budget < 1:
        raise ValueError("invalid sync max_bytes")
    rows = conn.execute(
        "SELECT seq, event_id, hlc, kind, origin_device, payload, created_at"
        " FROM sync_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
        (after, capped + 1),
    ).fetchall()
    has_more = len(rows) > capped
    events: list[dict] = []
    size = 0
    for row in rows:
        if len(events) >= capped:
            break
        event = dict(row)
        cost = _serialized_size(event)
        if events and size + cost > budget:
            has_more = True
            break
        events.append(event)
        size += cost
    last_seq = int(events[-1]["seq"]) if events else after
    return {
        "device_id": ensure_device_id(conn),
        "events": events,
        "last_seq": last_seq,
        "has_more": has_more,
    }
