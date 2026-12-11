"""Online vault snapshots (phase 1a) — backup, staging hygiene and canonical dumps.

A snapshot is an *online* ``sqlite3.Connection.backup()`` of the live WAL database
into a private staging directory, plus a deterministic manifest of the vault files.
Copying ``kindesk.db`` alone would silently miss uncheckpointed ``-wal`` transactions,
so a raw file copy is never used here.

Everything is fail-closed: symlinks under ``files/`` or ``tmp/snapshots`` are
refused, staging directories must be real ``0700`` directories owned by this euid,
and snapshot files are ``0600``. Nothing in this module ever logs or returns a
vault path or file name — HTTP callers only ever see the manifest.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

SNAPSHOT_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_CHUNK_BYTES = 64 * 1024
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_DB_NAME = "kindesk.db"


def validate_snapshot_id(snapshot_id: str) -> str:
    """Return ``snapshot_id`` unchanged, or raise ``ValueError`` when it is not 32 hex."""
    if not isinstance(snapshot_id, str) or not SNAPSHOT_ID_RE.match(snapshot_id):
        raise ValueError("invalid snapshot id")
    return snapshot_id


def snapshots_root(data_dir: Path) -> Path:
    """The private staging root for snapshots: ``<data_dir>/tmp/snapshots``."""
    return Path(data_dir) / "tmp" / "snapshots"


def _ensure_private_dir(path: Path) -> None:
    """Create ``path`` as a ``0700`` directory, or verify an existing one is safe.

    A pre-existing directory is never chmod-ed: if it is a symlink, not a directory,
    owned by another user, or group/world accessible, we fail closed.
    """
    path = Path(path)
    try:
        os.lstat(path)
    except FileNotFoundError:
        try:
            os.mkdir(path, _DIR_MODE)
        except FileNotFoundError:
            os.makedirs(path.parent, exist_ok=True)
            os.mkdir(path, _DIR_MODE)
        os.chmod(path, _DIR_MODE)
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:  # symlink (ELOOP), not a directory (ENOTDIR), ...
        raise RuntimeError("refusing to use an unsafe snapshot directory") from exc
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError("refusing to use an unsafe snapshot directory")
    if st.st_uid != os.geteuid():
        raise RuntimeError("refusing to use a snapshot directory owned by another user")
    if st.st_mode & 0o077:
        raise RuntimeError("refusing to use a group/world accessible snapshot directory")


def _remove_entry(path: Path) -> None:
    """Remove a file, symlink or directory tree without ever following a symlink."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def sweep_stale_snapshots(data_dir: Path) -> int:
    """Delete leftover staging entries from a crashed run; return how many were removed.

    Called during engine startup. A missing ``tmp/snapshots`` is a no-op; a symlinked
    one is refused outright.
    """
    root = snapshots_root(data_dir)
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return 0
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError("refusing to sweep an unsafe snapshot directory")
    if st.st_uid != os.geteuid():
        raise RuntimeError("refusing to sweep a snapshot directory owned by another user")

    removed = 0
    with os.scandir(root) as entries:
        targets = [Path(entry.path) for entry in entries]
    for target in targets:
        _remove_entry(target)
        removed += 1
    return removed


def _hash_file(path: Path) -> tuple[int, str]:
    """Return ``(size, sha256)`` of a regular file, streamed in 64 KiB chunks."""
    digest = hashlib.sha256()
    size = 0
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _validate_relpath(relpath: str) -> str:
    """Reject absolute paths, ``..`` components and NUL bytes in a manifest path."""
    if not relpath or relpath.startswith("/") or "\0" in relpath:
        raise RuntimeError("unsafe path in vault files")
    if any(part == ".." for part in PurePosixPath(relpath).parts):
        raise RuntimeError("unsafe path in vault files")
    return relpath


def _enumerate_vault_files(files_root: Path) -> list[dict]:
    """Hash every regular file under ``files_root``; fail closed on anything else."""
    try:
        st = os.lstat(files_root)
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError("vault files root is not a real directory")

    manifest: list[dict] = []
    pending = [files_root]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise RuntimeError("symlink not permitted in vault files")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise RuntimeError("non-regular file not permitted in vault files")
                relpath = _validate_relpath(
                    PurePosixPath(os.path.relpath(entry.path, files_root)).as_posix()
                )
                size, sha256 = _hash_file(Path(entry.path))
                manifest.append({"relpath": relpath, "size": size, "sha256": sha256})

    manifest.sort(key=lambda item: item["relpath"])
    return manifest


def _backup_database(db_path: Path, dst_db: Path) -> None:
    """Online-backup ``db_path`` into a new self-contained ``dst_db`` (no sidecars)."""
    fd = os.open(dst_db, os.O_RDWR | os.O_CREAT | os.O_EXCL, _FILE_MODE)
    os.fchmod(fd, _FILE_MODE)
    os.close(fd)

    src = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        dst = sqlite3.connect(str(dst_db), timeout=30.0)
        try:
            src.backup(dst)
            # A backup of a WAL source keeps the destination's journal mode; force a
            # rollback journal so the staged file never needs -wal/-shm sidecars.
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.commit()
            row = dst.execute("PRAGMA integrity_check").fetchone()
            if row != ("ok",):
                raise RuntimeError("snapshot database failed its integrity check")
        finally:
            dst.close()
    finally:
        src.close()

    for suffix in ("-wal", "-shm"):
        if os.path.lexists(f"{dst_db}{suffix}"):
            raise RuntimeError("snapshot database is not self-contained")
    os.chmod(dst_db, _FILE_MODE)


def create_online_snapshot(data_dir: Path, db_path: Path) -> dict:
    """Take an online snapshot of the live database plus a vault-file manifest."""
    data_dir = Path(data_dir)
    db_path = Path(db_path)

    _ensure_private_dir(data_dir / "tmp")
    root = snapshots_root(data_dir)
    _ensure_private_dir(root)

    snapshot_id = secrets.token_hex(16)
    staging_dir = root / snapshot_id
    os.mkdir(staging_dir, _DIR_MODE)
    os.chmod(staging_dir, _DIR_MODE)
    try:
        dst_db = staging_dir / _DB_NAME
        _backup_database(db_path, dst_db)
        db_size, db_sha256 = _hash_file(dst_db)
        files = _enumerate_vault_files(data_dir / "files")
    except BaseException:
        _remove_entry(staging_dir)
        raise

    return {
        "snapshot_id": snapshot_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "db_relpath": f"tmp/snapshots/{snapshot_id}/{_DB_NAME}",
        "db_size": db_size,
        "db_sha256": db_sha256,
        "files": files,
    }


def delete_snapshot(data_dir: Path, snapshot_id: str) -> bool:
    """Remove a staged snapshot; ``False`` when it does not exist."""
    validate_snapshot_id(snapshot_id)
    root = snapshots_root(data_dir)
    try:
        root_st = os.lstat(root)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(root_st.st_mode):
        raise RuntimeError("refusing to use a symlinked snapshot directory")

    target = root / snapshot_id
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError("refusing to delete a symlinked snapshot")
    _remove_entry(target)
    return True


def _jsonable(value: object) -> object:
    """Make any SQLite value JSON-comparable (BLOBs become a tagged hex string)."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes__": bytes(value).hex()}
    return value


def _row_key(row: dict) -> str:
    return json.dumps({k: _jsonable(v) for k, v in row.items()}, sort_keys=True, default=str)


def canonical_db_dump(db_path: Path) -> dict[str, list[dict]]:
    """Dump every user table as sorted row dicts, so two logically equal DBs match.

    FTS5 virtual tables and their shadow tables are skipped: they are derived
    indexes, not vault content.
    """
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        virtual = {
            row["name"]
            for row in rows
            if (row["sql"] or "").lstrip().upper().startswith("CREATE VIRTUAL TABLE")
        }
        tables = sorted(
            row["name"]
            for row in rows
            if row["name"] not in virtual
            and not any(row["name"].startswith(f"{name}_") for name in virtual)
        )

        dump: dict[str, list[dict]] = {}
        for name in tables:
            quoted = '"' + name.replace('"', '""') + '"'
            records = [dict(row) for row in conn.execute(f"SELECT * FROM {quoted}")]
            records.sort(key=_row_key)
            dump[name] = records
        return dump
    finally:
        conn.close()
