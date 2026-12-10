"""Linux vault hardening: restrictive modes, atomic private writes, member file lifecycle.

Linux only — no macOS-specific paths, indexes, or guards.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_MEMBER_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validate_member_id(member_id: str) -> None:
    """Accept only plain [A-Za-z0-9_-] tokens; everything else is path traversal."""
    if not isinstance(member_id, str) or not _MEMBER_ID_RE.fullmatch(member_id):
        raise ValueError(f"invalid member_id: {member_id!r}")


def init_vault(data_dir: Path) -> Path:
    """Lock the process umask to 0077 and create the vault root, files/, and tmp/ at 0700."""
    os.umask(0o077)
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    files_dir = data_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = data_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(data_dir, _DIR_MODE)
    os.chmod(files_dir, _DIR_MODE)
    os.chmod(tmp_dir, _DIR_MODE)
    return data_dir


def ensure_member_files_dir(data_dir: Path, member_id: str) -> Path:
    """Create (and lock to 0700) the per-member upload directory."""
    _validate_member_id(member_id)
    path = Path(data_dir) / "files" / member_id
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, _DIR_MODE)
    return path


def write_private_bytes(path: Path, data: bytes) -> Path:
    """Write bytes atomically (temp file + os.replace) and force mode 0600."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, _FILE_MODE)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def delete_member_files(data_dir: Path, member_id: str) -> bool:
    """Recursively remove data_dir/files/<member_id>; True if it existed."""
    _validate_member_id(member_id)
    path = Path(data_dir) / "files" / member_id
    if path.is_dir():
        shutil.rmtree(path)
        return True
    return False


def harden_db_files(db_path: Path) -> None:
    """Force 0600 on the SQLite db plus any live -wal/-shm sidecar files."""
    db_path = Path(db_path)
    for candidate in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
        if candidate.exists():
            os.chmod(candidate, _FILE_MODE)
