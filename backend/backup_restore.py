"""Restore extraction, verification and backup selection."""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
from pathlib import Path

from .backup import _hash_file, _remove_entry
from .backup_config import BackupError
from .backup_restic import (
    LONG_TIMEOUT_SECONDS,
    BackupCancelled,
    CancelToken,
    ResticCommandError,
    _map_failure,
    _raise_for_result,
    _run_restic,
    _snapshot_tags,
    fetch_snapshots,
)

_SNAPSHOT_ARG_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")


class MultipleInstallsError(BackupError):
    def __init__(self, message: str, snapshots: list[dict]) -> None:
        super().__init__(message)
        self.snapshots = snapshots


def _verify_db_file(
    db_file: Path,
    expected_sha: str | None,
    expected_size: int | None = None,
    cancel_token: CancelToken | None = None,
) -> None:
    if cancel_token is not None and cancel_token.is_set():
        raise BackupCancelled("The restore was stopped.")
    if not db_file.is_file() or db_file.is_symlink():
        raise BackupError("The backup is missing its database.")
    size, digest = _hash_file(db_file)
    if cancel_token is not None and cancel_token.is_set():
        raise BackupCancelled("The restore was stopped.")
    if expected_size is not None and size != expected_size:
        raise BackupError("The backup failed verification.")
    if expected_sha is not None and not hmac.compare_digest(digest, expected_sha):
        raise BackupError("The backup failed verification.")
    if cancel_token is not None and cancel_token.is_set():
        raise BackupCancelled("The restore was stopped.")
    uri = db_file.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if row != ("ok",):
            raise BackupError("The restored database did not pass its integrity check.")
    except sqlite3.Error:
        raise BackupError("The restored database did not pass its integrity check.") from None
    finally:
        conn.close()


def normalize_snapshot_arg(value: str) -> str:
    if not isinstance(value, str) or not _SNAPSHOT_ARG_RE.fullmatch(value):
        raise BackupError("That backup ID is not valid.")
    return value


def select_snapshot(
    settings,
    destination: dict,
    snapshot_id: str | None = None,
    *,
    cancel_token: CancelToken | None = None,
) -> dict:
    snapshots = fetch_snapshots(settings, destination, cancel_token=cancel_token)
    if not snapshots:
        raise BackupError("This backup destination has no backups.")
    if snapshot_id is not None:
        normalized = normalize_snapshot_arg(snapshot_id)
        matches = [
            snap
            for snap in snapshots
            if str(snap.get("id") or "") == normalized
            or str(snap.get("id") or "").startswith(normalized)
        ]
        if not matches:
            raise BackupError("That backup was not found.")
        if len(matches) > 1:
            raise BackupError("That backup ID matches more than one backup.")
        return matches[0]

    installs: set[str] = set()
    for snap in snapshots:
        tags = _snapshot_tags(snap)
        vault_tags = [tag for tag in tags if tag.startswith("vault-")]
        if vault_tags:
            installs.update(vault_tags)
        else:
            installs.add("unknown")
    if len(installs) > 1:
        raise MultipleInstallsError(
            "This backup destination holds backups from more than one KinDesk "
            "install. Specify a backup ID.",
            snapshots,
        )

    def sort_key(snap: dict) -> tuple:
        return (str(snap.get("time") or ""), str(snap.get("id") or ""))

    return sorted(snapshots, key=sort_key)[-1]


def _apply_private_modes(
    root: Path, cancel_token: CancelToken | None = None
) -> None:
    for current, dirs, files in os.walk(root, followlinks=False):
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The restore was stopped.")
        current_path = Path(current)
        for name in dirs:
            child = current_path / name
            st = os.lstat(child)
            if stat.S_ISLNK(st.st_mode):
                raise BackupError("The restored backup contains a link that is not allowed.")
            os.chmod(child, 0o700)
        for name in files:
            if cancel_token is not None and cancel_token.is_set():
                raise BackupCancelled("The restore was stopped.")
            child = current_path / name
            st = os.lstat(child)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise BackupError("The restored backup contains an unsafe entry.")
            os.chmod(child, 0o600)
    os.chmod(root, 0o700)


def verify_restored_tree(
    root: Path, cancel_token: CancelToken | None = None
) -> dict:
    """Verify a restored backup tree against its own manifest."""
    if cancel_token is not None and cancel_token.is_set():
        raise BackupCancelled("The restore was stopped.")
    root = Path(root)
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise BackupError("The restored backup is missing its manifest.")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("format") != 1:
            raise ValueError
        db_info = manifest.get("db")
        files = manifest.get("files")
        if not isinstance(db_info, dict) or not isinstance(files, list):
            raise ValueError
        expected_sha = str(db_info.get("sha256") or "")
        expected_size = int(db_info.get("size"))
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        raise BackupError("The restored backup manifest is damaged.") from None

    expected_files: dict[str, dict] = {}
    for item in files:
        if not isinstance(item, dict):
            raise BackupError("The restored backup manifest is damaged.")
        relpath = item.get("relpath")
        size = item.get("size")
        sha = item.get("sha256")
        if (
            not isinstance(relpath, str)
            or not relpath
            or relpath.startswith("/")
            or ".." in Path(relpath).parts
            or isinstance(size, bool)
            or not isinstance(size, int)
            or not isinstance(sha, str)
        ):
            raise BackupError("The restored backup manifest is damaged.")
        expected_files[relpath] = {"size": size, "sha256": sha}

    actual_files: set[str] = set()
    top_allowed = {"manifest.json", "kindesk.db", "files"}
    try:
        with os.scandir(root) as entries:
            top_entries = list(entries)
    except OSError:
        raise BackupError("The restored backup could not be read.") from None
    for entry in top_entries:
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The restore was stopped.")
        st = os.lstat(entry.path)
        if stat.S_ISLNK(st.st_mode):
            raise BackupError("The restored backup contains a link that is not allowed.")
        if entry.name == "files":
            if not stat.S_ISDIR(st.st_mode):
                raise BackupError("The restored backup is not in the expected shape.")
            continue
        if entry.name not in top_allowed:
            raise BackupError("The restored backup contains unexpected files.")
        if not stat.S_ISREG(st.st_mode):
            raise BackupError("The restored backup is not in the expected shape.")

    files_root = root / "files"
    if files_root.exists():
        if files_root.is_symlink() or not files_root.is_dir():
            raise BackupError("The restored backup is not in the expected shape.")
        for current, dirs, filenames in os.walk(files_root, followlinks=False):
            if cancel_token is not None and cancel_token.is_set():
                raise BackupCancelled("The restore was stopped.")
            current_path = Path(current)
            for name in dirs:
                child = current_path / name
                st = os.lstat(child)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    raise BackupError(
                        "The restored backup contains a link that is not allowed."
                    )
            for name in filenames:
                if cancel_token is not None and cancel_token.is_set():
                    raise BackupCancelled("The restore was stopped.")
                child = current_path / name
                st = os.lstat(child)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise BackupError(
                        "The restored backup contains a link that is not allowed."
                    )
                rel = Path(child).relative_to(files_root).as_posix()
                actual_files.add(rel)
    if actual_files != set(expected_files):
        raise BackupError("The restored backup does not match its manifest.")
    for relpath, expected in expected_files.items():
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The restore was stopped.")
        child = files_root / relpath
        size, digest = _hash_file(child)
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The restore was stopped.")
        if size != expected["size"] or not hmac.compare_digest(digest, expected["sha256"]):
            raise BackupError("The restored backup failed verification.")
    _verify_db_file(
        root / "kindesk.db", expected_sha, expected_size, cancel_token=cancel_token
    )
    return manifest


def restore_into_directory(
    settings,
    destination: dict,
    snapshot_id: str,
    target_dir: Path,
    *,
    cancel_token: CancelToken | None = None,
) -> dict:
    """Extract ``snapshot_id`` into existing empty ``target_dir`` and verify it."""
    result = _run_restic(
        settings,
        destination,
        ["restore", snapshot_id, "--target", str(target_dir)],
        timeout=LONG_TIMEOUT_SECONDS,
        cancel_token=cancel_token,
    )
    _raise_for_result(result, destination=destination)
    if result.returncode != 0:
        raise ResticCommandError(_map_failure(result, destination=destination), result)
    if cancel_token is None:
        manifest = verify_restored_tree(target_dir)
    else:
        manifest = verify_restored_tree(target_dir, cancel_token=cancel_token)
    _apply_private_modes(target_dir, cancel_token=cancel_token)
    return manifest


def restore_to_new_directory(
    settings,
    destination: dict,
    snapshot_id: str,
    target: Path,
    *,
    cancel_token: CancelToken | None = None,
) -> dict:
    target = Path(target)
    try:
        os.lstat(target)
    except FileNotFoundError:
        pass
    else:
        raise BackupError("The target folder already exists.")
    parent = target.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    temp_dir = parent / f".kindesk-restore-{secrets.token_hex(8)}"
    os.mkdir(temp_dir, 0o700)
    os.chmod(temp_dir, 0o700)
    try:
        manifest = restore_into_directory(
            settings, destination, snapshot_id, temp_dir, cancel_token=cancel_token
        )
        os.rename(temp_dir, target)
        return manifest
    except BaseException:
        try:
            _remove_entry(temp_dir)
        except OSError:
            pass
        raise


# Marker/state helpers live in backup_swap; keep lazy aliases for callers that
# still import them from this module.
_BACKUP_SWAP_NAMES = {
    "RunLock",
    "_iso_utc",
    "acquire_engine_lock",
    "delete_previous_copies",
    "expire_ready_restore",
    "load_last_result",
    "load_restore_marker",
    "previous_copies",
    "recover_swap_journal",
    "release_engine_lock",
    "restore_marker_path",
    "restore_result_path",
    "save_restore_marker",
}


def __getattr__(name: str):
    if name in _BACKUP_SWAP_NAMES:
        from . import backup_swap

        return getattr(backup_swap, name)
    raise AttributeError(name)
