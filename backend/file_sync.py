"""Logos file sync — missing-file discovery, piece serving, and verified intake.

The engine remains the only reader/writer of SQLite and vault files. A file is
named by the ``sync_uid`` of the row that implies it, so keys are identical on
every device while every local path is built from *local* row ids. No new sync
event kinds are introduced: the records already say which files should exist.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import stat
from collections import OrderedDict
from pathlib import Path

from .dicom import MAX_DICOM_INSTANCE_BYTES
from .ingestion import _MIME_EXT, MAX_UPLOAD_BYTES
from .sync_fold import (
    is_safe_local_id,
    is_valid_file_uuid,
    is_valid_sync_uid,
    resolve_vault_member_relpath,
)
from .vault import ensure_member_files_dir

PAGE_MAX_BYTES = 64 * 1024 * 1024
AUTO_FETCH_MAX_BYTES = 200 * 1024 * 1024
_MIN_FREE_EXTRA_BYTES = 512 * 1024 * 1024

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PART_RE = re.compile(r"^([0-9a-f]{64})\.([0-9a-f]{64})\.(\d+)\.part$")
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_HASH_CACHE_MAX = 512
_HASH_CHUNK = 64 * 1024

# Bounded content-hash cache keyed by ``(path, size, mtime_ns)``.
_HASH_CACHE: "OrderedDict[tuple[Path, int, int], str]" = OrderedDict()


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _number(value: object) -> int | float | None:
    """A real number, or ``None``: SQLite keeps text a peer put in a number column."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _resolve_regular_relpath(
    data_dir: Path, member_id: object, relpath: object
) -> Path | None:
    """Resolve one vault relpath safely and require a regular, non-symlink file."""
    if not isinstance(relpath, str) or not relpath:
        return None
    try:
        # Cheapest test first: a waiting study can have thousands of absent files.
        if not stat.S_ISREG(os.lstat(Path(data_dir) / relpath).st_mode):
            return None
        return resolve_vault_member_relpath(Path(data_dir), member_id, relpath)
    except (ValueError, OSError):
        return None


# ---------------------------------------------------------------------------
# Path helpers — the single source of truth for readers
# ---------------------------------------------------------------------------


def page_image_path(
    data_dir: Path,
    member_id: str,
    document_id: str,
    page_num: int,
    stored_relpath: object,
) -> Path | None:
    """Canonical page image for local ids, else a safe legacy stored path."""
    canonical: str | None = None
    if (
        is_safe_local_id(member_id)
        and is_safe_local_id(document_id)
        and _is_positive_int(page_num)
    ):
        canonical = f"files/{member_id}/{document_id}_p{page_num}.png"
    path = _resolve_regular_relpath(Path(data_dir), member_id, canonical)
    if path is not None:
        return path
    return _resolve_regular_relpath(Path(data_dir), member_id, stored_relpath)


def dicom_instance_path(
    data_dir: Path,
    member_id: str,
    document_id: str,
    series_id: str,
    instance_id: str,
    stored_relpath: object,
) -> Path | None:
    """Canonical DICOM instance for local ids, else a safe legacy stored path."""
    canonical: str | None = None
    if (
        is_safe_local_id(member_id)
        and is_safe_local_id(document_id)
        and is_safe_local_id(series_id)
        and is_safe_local_id(instance_id)
    ):
        canonical = (
            f"files/{member_id}/dicom/{document_id}/{series_id}/{instance_id}.dcm"
        )
    path = _resolve_regular_relpath(Path(data_dir), member_id, canonical)
    if path is not None:
        return path
    return _resolve_regular_relpath(Path(data_dir), member_id, stored_relpath)


def _original_path(
    data_dir: Path, member_id: str, file_uuid: object, mime_type: object
) -> Path | None:
    if not is_safe_local_id(member_id) or not is_valid_file_uuid(file_uuid):
        return None
    ext = _MIME_EXT.get(str(mime_type or ""))
    if not ext:
        return None
    relpath = f"files/{member_id}/{file_uuid}{ext}"
    return _resolve_regular_relpath(Path(data_dir), member_id, relpath)


# ---------------------------------------------------------------------------
# Row -> file descriptor
# ---------------------------------------------------------------------------


def _parse_key(key: object) -> tuple[str, str] | None:
    if not isinstance(key, str) or ":" not in key:
        return None
    prefix, _sep, uid = key.partition(":")
    if prefix not in ("original", "page", "dicom"):
        return None
    if not is_valid_sync_uid(uid):
        return None
    return prefix, uid


def _resolve_original_row(row: sqlite3.Row) -> dict | None:
    if row["document_is_demo"] or row["member_is_demo"]:
        return None
    uid = row["document_sync_uid"]
    if not is_valid_sync_uid(uid):
        return None
    if str(row["document_modality"] or "") == "dicom":
        return None
    member_id = str(row["member_id"] or "")
    doc_id = str(row["document_id"] or "")
    if not is_safe_local_id(member_id) or not is_safe_local_id(doc_id):
        return None
    file_uuid = row["file_uuid"]
    if not is_valid_file_uuid(file_uuid):
        return None
    ext = _MIME_EXT.get(str(row["mime_type"] or ""))
    if not ext:
        return None
    return {
        "kind": "original",
        "key": f"original:{uid}",
        "document_sync_uid": str(uid),
        "member_id": member_id,
        "document_id": doc_id,
        "document_modality": row["document_modality"],
        "document_created_at": row["document_created_at"],
        "canonical_relpath": f"files/{member_id}/{file_uuid}{ext}",
        "stored_relpath": None,
        "page_num": None,
        "series_id": None,
        "instance_id": None,
        "file_uuid": file_uuid,
        "mime_type": row["mime_type"],
        "sha256": row["document_sha256"] or None,
        "size": None,
        "expected_size": None,
        "series_sort": None,
        "instance_sort": None,
    }


def _resolve_page_row(row: sqlite3.Row) -> dict | None:
    if row["document_is_demo"] or row["member_is_demo"]:
        return None
    if row["image_relpath"] is None:
        return None
    uid = row["page_sync_uid"]
    if not is_valid_sync_uid(uid):
        return None
    member_id = str(row["member_id"] or "")
    doc_id = str(row["document_id"] or "")
    page_num = row["page_num"]
    if (
        not is_safe_local_id(member_id)
        or not is_safe_local_id(doc_id)
        or not _is_positive_int(page_num)
    ):
        return None
    return {
        "kind": "page",
        "key": f"page:{uid}",
        "document_sync_uid": str(row["document_sync_uid"] or ""),
        "member_id": member_id,
        "document_id": doc_id,
        "document_modality": row["document_modality"],
        "document_created_at": row["document_created_at"],
        "canonical_relpath": f"files/{member_id}/{doc_id}_p{page_num}.png",
        "stored_relpath": row["image_relpath"],
        "page_num": page_num,
        "series_id": None,
        "instance_id": None,
        "file_uuid": None,
        "mime_type": None,
        "sha256": None,
        "size": None,
        "expected_size": None,
        "series_sort": None,
        "instance_sort": None,
    }


def _resolve_dicom_row(row: sqlite3.Row) -> dict | None:
    if row["document_is_demo"] or row["member_is_demo"]:
        return None
    uid = row["instance_sync_uid"]
    if not is_valid_sync_uid(uid):
        return None
    member_id = str(row["member_id"] or "")
    doc_id = str(row["document_id"] or "")
    series_id = str(row["series_id"] or "")
    instance_id = str(row["instance_id"] or "")
    if not all(
        is_safe_local_id(value)
        for value in (member_id, doc_id, series_id, instance_id)
    ):
        return None
    series_number = _number(row["series_number"])
    slice_location = _number(row["slice_location"])
    instance_number = _number(row["instance_number"])
    file_size = row["file_size"] if _is_positive_int(row["file_size"]) else None
    return {
        "kind": "dicom",
        "key": f"dicom:{uid}",
        "document_sync_uid": str(row["document_sync_uid"] or ""),
        "member_id": member_id,
        "document_id": doc_id,
        "document_modality": row["document_modality"],
        "document_created_at": row["document_created_at"],
        "canonical_relpath": (
            f"files/{member_id}/dicom/{doc_id}/{series_id}/{instance_id}.dcm"
        ),
        "stored_relpath": row["relpath"],
        "page_num": None,
        "series_id": series_id,
        "instance_id": instance_id,
        "file_uuid": None,
        "mime_type": None,
        "sha256": row["instance_sha256"] or None,
        "size": file_size,
        "expected_size": file_size,
        "series_sort": (
            999999 if series_number is None else series_number,
            str(row["series_description"] or ""),
            series_id,
        ),
        "instance_sort": (
            1 if slice_location is None else 0,
            slice_location if slice_location is not None else 0.0,
            1 if instance_number is None else 0,
            instance_number if instance_number is not None else 0,
            instance_id,
        ),
    }


def _lookup_key(conn: sqlite3.Connection, key: object) -> dict | None:
    parsed = _parse_key(key)
    if parsed is None:
        return None
    prefix, uid = parsed
    if prefix == "original":
        row = conn.execute(
            "SELECT d.id AS document_id, d.member_id AS member_id,"
            " d.modality AS document_modality, d.file_uuid AS file_uuid,"
            " d.mime_type AS mime_type, d.sha256 AS document_sha256,"
            " d.sync_uid AS document_sync_uid, d.is_demo AS document_is_demo,"
            " m.is_demo AS member_is_demo, d.created_at AS document_created_at"
            " FROM documents d JOIN members m ON m.id = d.member_id"
            " WHERE d.sync_uid = ?",
            (uid,),
        ).fetchone()
        return _resolve_original_row(row) if row is not None else None
    if prefix == "page":
        row = conn.execute(
            "SELECT p.document_id AS document_id, p.page_num AS page_num,"
            " p.image_relpath AS image_relpath, p.sync_uid AS page_sync_uid,"
            " d.member_id AS member_id, d.modality AS document_modality,"
            " d.sync_uid AS document_sync_uid, d.is_demo AS document_is_demo,"
            " m.is_demo AS member_is_demo, d.created_at AS document_created_at"
            " FROM document_pages p"
            " JOIN documents d ON d.id = p.document_id"
            " JOIN members m ON m.id = d.member_id"
            " WHERE p.sync_uid = ?",
            (uid,),
        ).fetchone()
        return _resolve_page_row(row) if row is not None else None
    row = conn.execute(
        "SELECT i.id AS instance_id, i.series_id AS series_id,"
        " i.document_id AS document_id, i.member_id AS member_id,"
        " i.relpath AS relpath, i.sha256 AS instance_sha256,"
        " i.file_size AS file_size, i.sync_uid AS instance_sync_uid,"
        " i.instance_number AS instance_number,"
        " i.slice_location AS slice_location,"
        " d.modality AS document_modality, d.sync_uid AS document_sync_uid,"
        " d.is_demo AS document_is_demo, m.is_demo AS member_is_demo,"
        " d.created_at AS document_created_at,"
        " s.series_number AS series_number,"
        " s.series_description AS series_description"
        " FROM dicom_instances i"
        " JOIN documents d ON d.id = i.document_id"
        " JOIN members m ON m.id = i.member_id"
        " LEFT JOIN dicom_series s ON s.id = i.series_id"
        " WHERE i.sync_uid = ?",
        (uid,),
    ).fetchone()
    return _resolve_dicom_row(row) if row is not None else None


def _held_path(data_dir: Path, resolved: dict) -> Path | None:
    kind = resolved["kind"]
    if kind == "original":
        return _original_path(
            data_dir,
            resolved["member_id"],
            resolved["file_uuid"],
            resolved["mime_type"],
        )
    if kind == "page":
        return page_image_path(
            data_dir,
            resolved["member_id"],
            resolved["document_id"],
            resolved["page_num"],
            resolved["stored_relpath"],
        )
    return dicom_instance_path(
        data_dir,
        resolved["member_id"],
        resolved["document_id"],
        resolved["series_id"],
        resolved["instance_id"],
        resolved["stored_relpath"],
    )


# ---------------------------------------------------------------------------
# Collecting rows for listing / document state
# ---------------------------------------------------------------------------


def _collect_entries(
    conn: sqlite3.Connection,
    data_dir: Path,
    *,
    document_id: str | None = None,
    member_id: str | None = None,
) -> list[dict]:
    doc_clauses = ["d.is_demo = 0", "m.is_demo = 0"]
    params: list[object] = []
    if document_id is not None:
        doc_clauses.append("d.id = ?")
        params.append(document_id)
    if member_id is not None:
        doc_clauses.append("d.member_id = ?")
        params.append(member_id)
    where_doc = " AND ".join(doc_clauses)
    entries: list[dict] = []

    original_rows = conn.execute(
        "SELECT d.id AS document_id, d.member_id AS member_id,"
        " d.modality AS document_modality, d.file_uuid AS file_uuid,"
        " d.mime_type AS mime_type, d.sha256 AS document_sha256,"
        " d.sync_uid AS document_sync_uid, d.is_demo AS document_is_demo,"
        " m.is_demo AS member_is_demo, d.created_at AS document_created_at"
        " FROM documents d JOIN members m ON m.id = d.member_id"
        f" WHERE {where_doc} AND COALESCE(d.modality, '') != 'dicom'",
        tuple(params),
    ).fetchall()
    for row in original_rows:
        entry = _resolve_original_row(row)
        if entry is not None:
            entries.append(entry)

    page_rows = conn.execute(
        "SELECT p.document_id AS document_id, p.page_num AS page_num,"
        " p.image_relpath AS image_relpath, p.sync_uid AS page_sync_uid,"
        " d.member_id AS member_id, d.modality AS document_modality,"
        " d.sync_uid AS document_sync_uid, d.is_demo AS document_is_demo,"
        " m.is_demo AS member_is_demo, d.created_at AS document_created_at"
        " FROM document_pages p"
        " JOIN documents d ON d.id = p.document_id"
        " JOIN members m ON m.id = d.member_id"
        f" WHERE {where_doc}",
        tuple(params),
    ).fetchall()
    for row in page_rows:
        entry = _resolve_page_row(row)
        if entry is not None:
            entries.append(entry)

    dicom_rows = conn.execute(
        "SELECT i.id AS instance_id, i.series_id AS series_id,"
        " i.document_id AS document_id, i.member_id AS member_id,"
        " i.relpath AS relpath, i.sha256 AS instance_sha256,"
        " i.file_size AS file_size, i.sync_uid AS instance_sync_uid,"
        " i.instance_number AS instance_number,"
        " i.slice_location AS slice_location,"
        " d.modality AS document_modality, d.sync_uid AS document_sync_uid,"
        " d.is_demo AS document_is_demo, m.is_demo AS member_is_demo,"
        " d.created_at AS document_created_at,"
        " s.series_number AS series_number,"
        " s.series_description AS series_description"
        " FROM dicom_instances i"
        " JOIN documents d ON d.id = i.document_id"
        " JOIN members m ON m.id = i.member_id"
        " LEFT JOIN dicom_series s ON s.id = i.series_id"
        f" WHERE {where_doc}",
        tuple(params),
    ).fetchall()
    for row in dicom_rows:
        entry = _resolve_dicom_row(row)
        if entry is not None:
            entries.append(entry)

    for entry in entries:
        entry["path"] = _held_path(data_dir, entry)
        entry["missing"] = entry["path"] is None
    return entries


def _entry_sort_key(entry: dict) -> tuple:
    is_dicom = 1 if str(entry["document_modality"] or "") == "dicom" else 0
    kind = entry["kind"]
    if kind == "original":
        kind_rank = 0
        inner: tuple = ()
    elif kind == "page":
        kind_rank = 1
        inner = (int(entry["page_num"]), entry["key"])
    else:
        kind_rank = 2
        inner = (entry["series_sort"], entry["instance_sort"], entry["key"])
    return (
        is_dicom,
        str(entry["document_created_at"] or ""),
        str(entry["document_id"] or ""),
        kind_rank,
        inner,
    )


def _approved_document_ids(conn: sqlite3.Connection) -> set[str]:
    try:
        rows = conn.execute("SELECT document_id FROM file_fetch_approvals").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[0]) for row in rows}


def _study_total_bytes(conn: sqlite3.Connection, document_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(COALESCE(file_size, 0)), 0) FROM dicom_instances"
        " WHERE document_id = ?",
        (document_id,),
    ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def _held_back_keys(
    conn: sqlite3.Connection, missing: list[dict], approvals: set[str]
) -> set[str]:
    totals: dict[str, int] = {}
    held: set[str] = set()
    for entry in missing:
        if entry["kind"] != "dicom":
            continue
        doc_id = entry["document_id"]
        if doc_id in approvals:
            continue
        if doc_id not in totals:
            totals[doc_id] = _study_total_bytes(conn, doc_id)
        if totals[doc_id] > AUTO_FETCH_MAX_BYTES:
            held.add(entry["key"])
    return held


# ---------------------------------------------------------------------------
# Public sync-surface functions
# ---------------------------------------------------------------------------


def _partial_transfers(data_dir: Path) -> dict[str, dict]:
    """Part files on disk by key hash, so a transfer can resume where it stopped."""
    root = _incoming_dir(data_dir, create=False)
    if root is None:
        return {}
    out: dict[str, dict] = {}
    with os.scandir(root) as entries:
        for entry in entries:
            match = _PART_RE.fullmatch(entry.name)
            if match and entry.is_file(follow_symlinks=False):
                out[match.group(1)] = {
                    "sha256": match.group(2),
                    "total": int(match.group(3)),
                    "received": entry.stat(follow_symlinks=False).st_size,
                }
    return out


def list_missing_files(
    conn: sqlite3.Connection, data_dir: Path, after: str | None, limit: int
) -> dict:
    """One page of missing non-demo files, with DICOM auto-fetch holds."""
    data_dir = Path(data_dir)
    entries = _collect_entries(conn, data_dir)
    missing = sorted(
        (entry for entry in entries if entry["missing"]),
        key=_entry_sort_key,
    )
    approvals = _approved_document_ids(conn)
    held = _held_back_keys(conn, missing, approvals)
    missing_total = len(missing)
    held_back_total = len(held)

    partials = _partial_transfers(data_dir)
    start = 0
    if after:
        for index, entry in enumerate(missing):
            if entry["key"] == after:
                start = index + 1
                break

    items: list[dict] = []
    next_key: str | None = None
    try:
        page_limit = max(1, int(limit))
    except (TypeError, ValueError):
        page_limit = 1
    for entry in missing[start:]:
        if entry["key"] in held:
            continue
        if len(items) >= page_limit:
            next_key = items[-1]["key"]
            break
        items.append(
            {
                "key": entry["key"],
                "document_sync_uid": entry["document_sync_uid"],
                "sha256": entry["sha256"],
                "size": entry["size"],
                "partial": partials.get(_key_hash(entry["key"])),
            }
        )
    return {
        "items": items,
        "next": next_key,
        "missing_total": missing_total,
        "held_back_total": held_back_total,
    }


def _hash_regular_file(
    path: Path, *, use_cache: bool = True
) -> tuple[int, str] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        cache_key = (path, int(st.st_size), int(st.st_mtime_ns))
        if use_cache:
            cached = _HASH_CACHE.get(cache_key)
            if cached is not None:
                _HASH_CACHE.move_to_end(cache_key)
                return int(st.st_size), cached
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(fd, _HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
        sha256 = digest.hexdigest()
        if use_cache:
            _HASH_CACHE[cache_key] = sha256
            _HASH_CACHE.move_to_end(cache_key)
            while len(_HASH_CACHE) > _HASH_CACHE_MAX:
                _HASH_CACHE.popitem(last=False)
        return size, sha256
    finally:
        os.close(fd)


def describe_files(
    conn: sqlite3.Connection, data_dir: Path, keys: list
) -> list[dict]:
    """Size and SHA-256 for each key held locally; unknown keys are omitted."""
    data_dir = Path(data_dir)
    out: list[dict] = []
    for key in keys or []:
        resolved = _lookup_key(conn, key)
        if resolved is None:
            continue
        path = _held_path(data_dir, resolved)
        if path is None:
            continue
        hashed = _hash_regular_file(path)
        if hashed is None:
            continue
        size, sha256 = hashed
        out.append({"key": key, "size": size, "sha256": sha256})
    return out


def read_piece(
    conn: sqlite3.Connection,
    data_dir: Path,
    key: str,
    offset: int,
    length: int,
) -> bytes | None:
    """Read at most ``length`` bytes at ``offset``; ``None`` when not held."""
    resolved = _lookup_key(conn, key)
    if resolved is None:
        return None
    path = _held_path(Path(data_dir), resolved)
    if path is None:
        return None
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("invalid offset")
    if isinstance(length, bool) or not isinstance(length, int) or length < 0:
        raise ValueError("invalid length")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if offset >= st.st_size:
            return b""
        return os.pread(fd, min(length, st.st_size - offset), offset)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Incoming part files and verified intake
# ---------------------------------------------------------------------------


def _incoming_root(data_dir: Path) -> Path:
    return Path(data_dir) / "tmp" / "incoming"


def _incoming_dir(data_dir: Path, *, create: bool) -> Path | None:
    root = _incoming_root(data_dir)
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        if not create:
            return None
        tmp = root.parent
        try:
            tmp_st = os.lstat(tmp)
        except FileNotFoundError:
            os.makedirs(tmp, mode=_DIR_MODE, exist_ok=True)
            os.chmod(tmp, _DIR_MODE)
        else:
            if stat.S_ISLNK(tmp_st.st_mode) or not stat.S_ISDIR(tmp_st.st_mode):
                raise RuntimeError("refusing to use an unsafe incoming directory")
        try:
            os.mkdir(root, _DIR_MODE)
        except FileExistsError:
            pass
        os.chmod(root, _DIR_MODE)
        st = os.lstat(root)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError("refusing to use an unsafe incoming directory")
    if st.st_uid != os.geteuid():
        raise RuntimeError("refusing to use an unsafe incoming directory")
    if create:
        os.chmod(root, _DIR_MODE)
    return root


def _key_hash(key: object) -> str:
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()


def _part_name(key_hash: str, sha256: str, total: int) -> str:
    return f"{key_hash}.{sha256}.{total}.part"


def _delete_parts_for_key(data_dir: Path, key: object) -> None:
    root = _incoming_dir(data_dir, create=False)
    if root is None:
        return
    prefix = f"{_key_hash(key)}."
    with os.scandir(root) as entries:
        targets = [
            entry.path
            for entry in entries
            if entry.name.startswith(prefix)
            and (entry.is_file(follow_symlinks=False) or entry.is_symlink())
        ]
    for path in targets:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def _delete_other_parts(root: Path, key_hash: str, keep_name: str) -> None:
    prefix = f"{key_hash}."
    with os.scandir(root) as entries:
        targets = [
            entry.path
            for entry in entries
            if entry.name.startswith(prefix)
            and entry.name != keep_name
            and (entry.is_file(follow_symlinks=False) or entry.is_symlink())
        ]
    for path in targets:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def _part_received(data_dir: Path, part_name: str) -> int:
    root = _incoming_dir(data_dir, create=False)
    if root is None:
        return 0
    part = root / part_name
    try:
        st = os.lstat(part)
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError("refusing to use an unsafe incoming part file")
    return int(st.st_size)


def _reject(received: int = 0) -> dict:
    return {"state": "rejected", "received": received}


def _piece_limit(resolved: dict) -> int:
    if resolved["kind"] == "original":
        return MAX_UPLOAD_BYTES
    if resolved["kind"] == "page":
        return PAGE_MAX_BYTES
    return MAX_DICOM_INSTANCE_BYTES


def _make_parent_dirs(
    data_dir: Path, member_id: str, canonical_relpath: str
) -> Path:
    """Create the private parent directories and return the target path."""
    member_dir = ensure_member_files_dir(data_dir, member_id)
    segments = canonical_relpath.split("/")
    if len(segments) < 3 or segments[0] != "files" or segments[1] != member_id:
        raise RuntimeError("invalid canonical file path")
    current = member_dir
    for segment in segments[2:-1]:
        current = current / segment
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            os.mkdir(current, _DIR_MODE)
            os.chmod(current, _DIR_MODE)
        else:
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise RuntimeError("refusing to use an unsafe file directory")
    return current / segments[-1]


def _remove_empty_parents(path: Path, data_dir: Path) -> None:
    files_root = (Path(data_dir) / "files").resolve()
    current = path.parent
    while True:
        try:
            current_resolved = current.resolve()
            current_resolved.relative_to(files_root)
            if current_resolved == files_root:
                return
            os.rmdir(current)
        except (OSError, ValueError):
            return
        current = current.parent


def receive_piece(
    conn: sqlite3.Connection,
    data_dir: Path,
    key: str,
    sha256: str,
    total: int,
    offset: int,
    data: bytes,
) -> dict:
    """Accept one piece of a file; returns ``{"state", "received"}``."""
    data_dir = Path(data_dir)
    resolved = _lookup_key(conn, key)
    if resolved is None:
        _delete_parts_for_key(data_dir, key)
        return {"state": "not_wanted", "received": 0}
    existing_path = _held_path(data_dir, resolved)
    if existing_path is not None:
        _delete_parts_for_key(data_dir, key)
        try:
            size = existing_path.stat().st_size
        except OSError:
            size = 0
        return {"state": "complete", "received": int(size)}

    # Step 2: strict declared metadata validation.
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
        return _reject()
    if isinstance(total, bool) or not isinstance(total, int) or total < 1:
        return _reject()
    if total > _piece_limit(resolved):
        return _reject()
    expected_sha = resolved["sha256"]
    if expected_sha and str(expected_sha) != sha256:
        return _reject()
    expected_size = resolved["expected_size"]
    if expected_size is not None and int(expected_size) != total:
        return _reject()
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        return _reject()
    if isinstance(offset, bool) or not isinstance(offset, int):
        return _reject()
    if offset + len(data) > total:
        return _reject()

    key_hash = _key_hash(key)
    part_name = _part_name(key_hash, sha256, total)
    received = _part_received(data_dir, part_name)

    # Step 3: resume cursor — duplicates and stale offsets write nothing.
    if offset != received:
        return {"state": "partial", "received": received}

    # Step 4: free space check on the first piece, before creating anything.
    if received == 0:
        usage = shutil.disk_usage(str(data_dir))
        if int(usage.free) < total + _MIN_FREE_EXTRA_BYTES:
            return {"state": "no_space", "received": 0}

    # Step 5: append to the part file.
    root = _incoming_dir(data_dir, create=True)
    assert root is not None
    part_path = root / part_name
    if received == 0:
        _delete_other_parts(root, key_hash, part_name)
    try:
        fd = os.open(
            part_path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
            _FILE_MODE,
        )
    except OSError:
        return _reject()
    try:
        os.fchmod(fd, _FILE_MODE)
        view = memoryview(bytes(data))
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        new_received = received + len(view)
        if new_received == total:
            os.fsync(fd)
    finally:
        os.close(fd)

    if new_received < total:
        return {"state": "partial", "received": new_received}

    hashed = _hash_regular_file(part_path, use_cache=False)
    if hashed is None or hashed[1] != sha256:
        try:
            os.unlink(part_path)
        except FileNotFoundError:
            pass
        return _reject()

    target = _make_parent_dirs(
        data_dir, resolved["member_id"], resolved["canonical_relpath"]
    )
    try:
        os.replace(part_path, target)
        os.chmod(target, _FILE_MODE)
    except BaseException:
        try:
            os.unlink(part_path)
        except OSError:
            pass
        raise

    # Step 6: delete wins — re-read the row after the atomic place.
    fresh = _lookup_key(conn, key)
    if fresh is None:
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass
        _remove_empty_parents(target, data_dir)
        return {"state": "not_wanted", "received": 0}
    return {"state": "complete", "received": int(new_received)}


def sweep_incoming(conn: sqlite3.Connection, data_dir: Path) -> int:
    """Delete part files that match no currently missing key; return removed count."""
    data_dir = Path(data_dir)
    root = _incoming_dir(data_dir, create=False)
    if root is None:
        return 0
    with os.scandir(root) as scanned:
        targets = [
            entry.path
            for entry in scanned
            if entry.is_file(follow_symlinks=False) or entry.is_symlink()
        ]
    if not targets:
        return 0
    entries = _collect_entries(conn, data_dir)
    live_hashes = {
        _key_hash(entry["key"]) for entry in entries if entry["missing"]
    }
    removed = 0
    for path in targets:
        name = os.path.basename(path)
        match = _PART_RE.fullmatch(name)
        key_hash = match.group(1) if match else None
        if key_hash is not None and key_hash in live_hashes:
            continue
        try:
            os.unlink(path)
            removed += 1
        except FileNotFoundError:
            pass
    return removed


def document_file_state(
    conn: sqlite3.Connection,
    data_dir: Path,
    document_row: dict | sqlite3.Row,
    *,
    logos_mode: bool = False,
) -> dict:
    """The browser ``files`` block for one document row."""
    data_dir = Path(data_dir)
    doc_id = str(document_row["id"])
    member_id = str(document_row["member_id"])
    row = conn.execute(
        "SELECT id, member_id, modality, is_demo FROM documents"
        " WHERE id = ? AND member_id = ?",
        (doc_id, member_id),
    ).fetchone()
    doc_is_demo = bool(row["is_demo"]) if row is not None else bool(
        document_row["is_demo"] if "is_demo" in document_row.keys() else 0
    )
    modality = str(row["modality"] or "") if row is not None else str(
        document_row["modality"] or "" if "modality" in document_row.keys() else ""
    )
    member_row = conn.execute(
        "SELECT is_demo FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    member_demo = bool(member_row[0]) if member_row is not None else False
    if doc_is_demo or member_demo:
        entries: list[dict] = []
    else:
        entries = _collect_entries(
            conn, data_dir, document_id=doc_id, member_id=member_id
        )
    total = len(entries)
    missing_entries = [entry for entry in entries if entry["missing"]]
    missing = len(missing_entries)
    if not missing_entries:
        missing_bytes: int | None = 0
    else:
        sizes = [entry["size"] for entry in missing_entries]
        if any(size is None for size in sizes):
            missing_bytes = None
        else:
            missing_bytes = sum(int(size) for size in sizes)

    if missing == 0:
        state = "complete"
    elif logos_mode and not doc_is_demo and not member_demo:
        approvals = _approved_document_ids(conn)
        held = False
        if modality == "dicom" and doc_id not in approvals:
            held = _study_total_bytes(conn, doc_id) > AUTO_FETCH_MAX_BYTES
        state = "held_back" if held else "waiting"
    else:
        state = "missing"
    return {
        "state": state,
        "missing": missing,
        "total": total,
        "missing_bytes": missing_bytes,
    }
