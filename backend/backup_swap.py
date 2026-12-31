"""Restore state, swap journal, recovery and start-time vault opening.

On disk there are only three states in ``backup/restore.json``:
``ready``, ``confirmed`` and ``swapping``. Preparation progress and the last
preparation error live in memory in the scheduler.

Rules:
- Every change to restore.json, restore-ready-*, .restore-* or before-restore-*
  happens while holding run.lock, after reading the marker again under it.
  Lock order is engine, run, then the in-process data lock.
- apply_prepared() is the one swap used by start and CLI. Before commit any
  failure rolls back from the in-memory journal. After commit (unlink of
  restore.json) every bookkeeping step is best effort and never rolls back.
- recover_swap_journal() plans and validates every move before moving anything.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import secrets
import shlex
import stat
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import backup_config as cfg
from . import vault
from .backup import _remove_entry
from .backup_config import (
    BackupBusyError,
    BackupConfigError,
    BackupError,
    BackupValidationError,
)
from .backup_restore import (
    normalize_snapshot_arg,
    restore_into_directory,
    verify_restored_tree,
)
from .backup_restic import (
    BackupCancelled,
    CancelToken,
    RunLock,
    _snapshot_tags,
    acquire_engine_lock,
    fetch_snapshots,
    release_engine_lock,
)

_LOGGER = logging.getLogger("kindesk.backups")

STATE_READY = "ready"
STATE_CONFIRMED = "confirmed"
STATE_SWAPPING = "swapping"
_STATES = {STATE_READY, STATE_CONFIRMED, STATE_SWAPPING}
_LEGACY_STATES = {"preparing", "none"}
_OLD_NAMES = ("kindesk.db", "kindesk.db-wal", "kindesk.db-shm", "files")
_NEW_NAMES = ("kindesk.db", "files")
_READY_NAME_RE = re.compile(r"^restore-ready-[0-9a-f]{16}$")
_PRIVATE_RESTORE_RE = re.compile(r"^\.restore-[0-9a-f]{16}$")
_BEFORE_NAME_RE = re.compile(r"^before-restore-[0-9][0-9A-Fa-fT:._-]*$")
READY_TTL = timedelta(hours=24)
SHARED_LOCK_WAIT_SECONDS = 30 * 60.0
RUN_LOCK_WAIT_SECONDS = 60.0
POLL_SECONDS = 0.05


class RestoreStateError(BackupError):
    """The restore cannot do that in its current state."""


class RestoreDestinationNotFound(BackupError):
    """The selected backup destination does not exist."""


class RestoreRecoveryError(BackupError):
    """An interrupted swap cannot be put back safely."""


class RestoreStartupRefused(RuntimeError):
    """Startup must stop because an interrupted restore left no safe vault."""


class SwapFailed(BackupError):
    """A swap failed before commit; carries the written journal."""

    def __init__(self, journal: dict, message: str = "The restore was interrupted.") -> None:
        super().__init__(message)
        self.journal = dict(journal)


# ---------------------------------------------------------------------------
# Time and basic filesystem helpers
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(value: datetime | None = None) -> str:
    if value is None:
        value = _utc_now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def restore_marker_path(data_dir: Path | str) -> Path:
    return cfg.backup_dir(data_dir) / "restore.json"


def restore_result_path(data_dir: Path | str) -> Path:
    return cfg.backup_dir(data_dir) / "restore-result.json"


_IGNORED_FSYNC_ERRNOS = {
    errno.EINVAL,
    errno.ENOSYS,
    errno.EOPNOTSUPP,
    errno.ENOTSUP,
    errno.EBADF,
}


def _fsync_error_ignored(exc: OSError) -> bool:
    return exc.errno in _IGNORED_FSYNC_ERRNOS


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        if _fsync_error_ignored(exc):
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if _fsync_error_ignored(exc):
            return
        raise
    finally:
        os.close(fd)


def _fsync_file(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        if _fsync_error_ignored(exc):
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if _fsync_error_ignored(exc):
            return
        raise
    finally:
        os.close(fd)


def _fsync_dir_best_effort(path: Path) -> None:
    try:
        _fsync_dir(path)
    except OSError as exc:
        _LOGGER.warning("could not flush directory %s: %s", path, exc)


def _fsync_file_best_effort(path: Path) -> None:
    try:
        _fsync_file(path)
    except OSError as exc:
        _LOGGER.warning("could not flush file %s: %s", path, exc)


def _move(src: Path, dst: Path) -> None:
    os.replace(src, dst)


def _move_with_fsync(
    move: Callable[[Path, Path], None],
    src: Path,
    dst: Path,
    *,
    strict: bool = True,
) -> None:
    move(src, dst)
    try:
        st = os.lstat(dst)
    except OSError:
        if strict:
            raise
        _LOGGER.warning("could not inspect restored entry %s", dst)
        return
    if stat.S_ISREG(st.st_mode):
        if strict:
            _fsync_file(dst)
        else:
            _fsync_file_best_effort(dst)
    if strict:
        _fsync_dir(Path(src).parent)
        _fsync_dir(Path(dst).parent)
    else:
        _fsync_dir_best_effort(Path(src).parent)
        _fsync_dir_best_effort(Path(dst).parent)


def _exists_strict(path: Path | str) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def validate_prepared_name(data_dir: Path | str, name: object) -> Path:
    if not isinstance(name, str) or (
        not _READY_NAME_RE.fullmatch(name) and not _PRIVATE_RESTORE_RE.fullmatch(name)
    ):
        raise BackupValidationError("The restore folder name is not valid.")
    path = Path(data_dir) / name
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(st.st_mode):
        raise BackupValidationError("The restore folder must not be a symbolic link.")
    if not stat.S_ISDIR(st.st_mode):
        raise BackupValidationError("The restore folder is not a folder.")
    return path


def validate_before_name(data_dir: Path | str, name: object) -> Path:
    if not isinstance(name, str) or not _BEFORE_NAME_RE.fullmatch(name):
        raise BackupValidationError("The previous-data folder name is not valid.")
    path = Path(data_dir) / name
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(st.st_mode):
        raise BackupValidationError("The previous-data folder must not be a symbolic link.")
    if not stat.S_ISDIR(st.st_mode):
        raise BackupValidationError("The previous-data folder is not a folder.")
    return path


def _remove_prepared_if_safe(data_dir: Path | str, prepared_name: object) -> None:
    try:
        prep = validate_prepared_name(data_dir, prepared_name)
    except BackupError:
        return
    for attempt in range(2):
        try:
            st = os.lstat(prep)
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return
        try:
            _remove_entry(prep)
        except OSError as exc:
            if attempt == 0:
                continue
            _LOGGER.warning("could not remove prepared restore folder %s: %s", prep, exc)
            return
        _fsync_dir_best_effort(Path(data_dir))
        return


def _new_prepared_name(data_dir: Path) -> str:
    for _ in range(100):
        name = f"restore-ready-{secrets.token_hex(8)}"
        if not _exists_strict(Path(data_dir) / name):
            return name
    raise BackupError("Could not make a folder for the restore.")


def _unique_before_name(data_dir: Path) -> str:
    stamp = _utc_now().strftime("%Y%m%dT%H%M%S")
    candidate = f"before-restore-{stamp}"
    if not _exists_strict(Path(data_dir) / candidate):
        return candidate
    for _ in range(100):
        candidate = f"before-restore-{stamp}-{secrets.token_hex(2)}"
        if not _exists_strict(Path(data_dir) / candidate):
            return candidate
    raise BackupError("Could not make a folder for the previous data.")


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _flush_prepared_tree(root: Path) -> None:
    for current, dirs, files in os.walk(
        root, topdown=False, followlinks=False, onerror=_raise_walk_error
    ):
        current_path = Path(current)
        for name in files:
            path = current_path / name
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                raise BackupError("The prepared backup contains a link that is not allowed.")
            if stat.S_ISREG(st.st_mode):
                _fsync_file(path)
        for name in dirs:
            path = current_path / name
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                raise BackupError("The prepared backup contains a link that is not allowed.")
        _fsync_dir(current_path)
    _fsync_dir(root)


# ---------------------------------------------------------------------------
# Marker and last-result storage
# ---------------------------------------------------------------------------


def _validate_marker_fields(data_dir: Path | str, data: object) -> dict:
    if not isinstance(data, dict):
        raise BackupConfigError("The restore settings file is damaged and could not be read.")
    state = data.get("state")
    if state in _LEGACY_STATES:
        return {}
    if state not in _STATES:
        raise BackupConfigError("The restore settings file is damaged and could not be read.")
    marker = dict(data)
    for key in (
        "prepared_name",
        "before_name",
        "destination_id",
        "destination_name",
        "snapshot_id",
        "backup_created_at",
        "created_at",
    ):
        value = marker.get(key)
        if value is not None and not isinstance(value, str):
            raise BackupConfigError(
                "The restore settings file is damaged and could not be read."
            )
    for key in ("members", "documents"):
        value = marker.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise BackupConfigError(
                "The restore settings file is damaged and could not be read."
            )
    old_existed = marker.get("old_existed")
    if old_existed is not None:
        if (
            not isinstance(old_existed, dict)
            or set(old_existed) != set(_OLD_NAMES)
            or any(not isinstance(value, bool) for value in old_existed.values())
        ):
            raise BackupConfigError(
                "The restore settings file is damaged and could not be read."
            )
    if not marker.get("prepared_name"):
        raise BackupConfigError("The restore settings file is damaged and could not be read.")
    validate_prepared_name(data_dir, marker["prepared_name"])
    if state == STATE_SWAPPING:
        if not marker.get("before_name") or old_existed is None:
            raise BackupConfigError(
                "The restore settings file is damaged and could not be read."
            )
        validate_before_name(data_dir, marker["before_name"])
    else:
        if marker.get("before_name") is not None:
            validate_before_name(data_dir, marker["before_name"])
        if not isinstance(marker.get("created_at"), str) or not marker.get("created_at"):
            raise BackupConfigError(
                "The restore settings file is damaged and could not be read."
            )
    return marker


def load_restore_marker(data_dir: Path | str) -> dict | None:
    path = restore_marker_path(data_dir)
    try:
        text = cfg._read_private_text(path, missing_ok=True)
    except BackupConfigError:
        raise BackupConfigError(
            "The restore settings file is damaged and could not be read."
        ) from None
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise BackupConfigError(
            "The restore settings file is damaged and could not be read."
        ) from None
    marker = _validate_marker_fields(data_dir, data)
    return marker or None


def _restore_marker_bytes(
    path: Path, old_existed: bool, old_bytes: bytes | None
) -> None:
    if not old_existed:
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    if old_bytes is None:
        return
    tmp = path.parent / f".{path.name}.rollback-{secrets.token_hex(4)}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(old_bytes)
            fh.flush()
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def save_restore_marker(data_dir: Path | str, marker: dict) -> None:
    with cfg.data_lock():
        cfg.ensure_backup_dir(data_dir)
        path = restore_marker_path(data_dir)
        old_existed = _exists_strict(path)
        old_bytes: bytes | None = None
        if old_existed:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as fh:
                    old_bytes = fh.read()
            except OSError:
                old_bytes = None
        payload = json.dumps(marker, sort_keys=True, indent=2).encode("utf-8")
        try:
            vault.write_private_bytes(path, payload)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            _fsync_file(path)
            _fsync_dir(path.parent)
        except BaseException:
            _restore_marker_bytes(path, old_existed, old_bytes)
            raise


def delete_restore_marker(data_dir: Path | str) -> None:
    with cfg.data_lock():
        path = restore_marker_path(data_dir)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        if stat.S_ISDIR(st.st_mode):
            return
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        _fsync_dir(path.parent)


def record_last_result(
    data_dir: Path | str,
    *,
    ok: bool,
    backup_created_at: str | None,
    message: str,
) -> bool:
    result = {
        "ok": bool(ok),
        "at": _iso_utc(),
        "backup_created_at": backup_created_at,
        "message": str(message),
    }
    try:
        with cfg.data_lock():
            cfg.ensure_backup_dir(data_dir)
            path = restore_result_path(data_dir)
            payload = json.dumps(result, sort_keys=True, indent=2).encode("utf-8")
            vault.write_private_bytes(path, payload)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            _fsync_file(path)
            _fsync_dir(path.parent)
        return True
    except Exception as exc:
        _LOGGER.warning("could not write the last restore result: %s", exc)
        return False


def load_last_result(data_dir: Path | str) -> dict | None:
    path = restore_result_path(data_dir)
    try:
        text = cfg._read_private_text(path, missing_ok=True)
    except BackupConfigError:
        raise BackupConfigError(
            "The restore result file is damaged and could not be read."
        ) from None
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise BackupConfigError(
            "The restore result file is damaged and could not be read."
        ) from None
    if not isinstance(data, dict):
        raise BackupConfigError(
            "The restore result file is damaged and could not be read."
        )
    ok = data.get("ok")
    at = data.get("at")
    backup_created_at = data.get("backup_created_at")
    message = data.get("message")
    if (
        not isinstance(ok, bool)
        or not isinstance(at, str)
        or (backup_created_at is not None and not isinstance(backup_created_at, str))
        or not isinstance(message, str)
    ):
        raise BackupConfigError(
            "The restore result file is damaged and could not be read."
        )
    return {
        "ok": ok,
        "at": at,
        "backup_created_at": backup_created_at,
        "message": message,
    }


def clear_last_result(data_dir: Path | str) -> None:
    with cfg.data_lock():
        path = restore_result_path(data_dir)
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        _fsync_dir(path.parent)


def _clear_fingerprints_best_effort(data_dir: Path | str) -> None:
    try:
        with cfg.data_lock():
            state = cfg.load_state(data_dir)
            destinations = state.get("destinations", {})
            changed = False
            for dest_state in destinations.values():
                if dest_state.get("fingerprint") is not None:
                    dest_state["fingerprint"] = None
                    changed = True
                if dest_state.get("snapshot_id") is not None:
                    dest_state["snapshot_id"] = None
                    changed = True
            if changed:
                cfg.save_state(data_dir, state)
    except Exception as exc:
        _LOGGER.warning("could not clear backup fingerprints after restore: %s", exc)


# ---------------------------------------------------------------------------
# Previous copies and cleanup
# ---------------------------------------------------------------------------


def previous_copies(data_dir: Path | str) -> dict:
    count = 0
    newest: float | None = None
    data_dir = Path(data_dir)
    try:
        with os.scandir(data_dir) as entries:
            items = list(entries)
    except OSError:
        return {"count": 0, "newest_at": None}
    for entry in items:
        if not _BEFORE_NAME_RE.fullmatch(entry.name):
            continue
        try:
            st = os.lstat(entry.path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        try:
            with os.scandir(entry.path) as children:
                if next(children, None) is None:
                    continue
        except OSError:
            continue
        count += 1
        if newest is None or st.st_mtime > newest:
            newest = st.st_mtime
    newest_at = None
    if newest is not None:
        newest_at = datetime.fromtimestamp(newest, timezone.utc).isoformat()
    return {"count": count, "newest_at": newest_at}


def _before_dir_with_entry(
    data_dir: Path | str, entry_name: str, *, want_dir: bool
) -> Path | None:
    data_dir = Path(data_dir)
    candidates: list[tuple[float, Path]] = []
    try:
        with os.scandir(data_dir) as entries:
            items = list(entries)
    except FileNotFoundError:
        return None
    for entry in items:
        if not _BEFORE_NAME_RE.fullmatch(entry.name):
            continue
        try:
            st = os.lstat(entry.path)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        try:
            child_st = os.lstat(Path(entry.path) / entry_name)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(child_st.st_mode):
            continue
        if want_dir:
            if not stat.S_ISDIR(child_st.st_mode):
                continue
        elif not stat.S_ISREG(child_st.st_mode):
            continue
        candidates.append((st.st_mtime, Path(entry.path)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], str(item[1])), reverse=True)
    return candidates[0][1]


def _before_dir_with_db(data_dir: Path | str) -> Path | None:
    return _before_dir_with_entry(data_dir, "kindesk.db", want_dir=False)


def _before_dir_with_files(data_dir: Path | str) -> Path | None:
    return _before_dir_with_entry(data_dir, "files", want_dir=True)


def _first_destination_name(data_dir: Path) -> str | None:
    try:
        config = cfg.load_config(data_dir)
    except BackupError:
        return None
    if not config:
        return None
    destinations = config.get("destinations", [])
    for dest in destinations:
        if dest.get("enabled"):
            return str(dest.get("name") or "") or None
    if destinations:
        return str(destinations[0].get("name") or "") or None
    return None


def _raw_before_hint(data_dir: Path) -> Path | None:
    try:
        text = cfg._read_private_text(restore_marker_path(data_dir), missing_ok=True)
        data = json.loads(text) if text else None
    except Exception:
        return None
    if isinstance(data, dict):
        before_name = data.get("before_name")
        if isinstance(before_name, str) and _BEFORE_NAME_RE.fullmatch(before_name):
            return Path(data_dir) / before_name
    return None


def refusal_message(
    data_dir: Path | str,
    marker: dict | None = None,
    *,
    before_folder: Path | str | None = None,
) -> str:
    """The full refusal sentence: both folders and both manual/CLI ways out."""
    data_dir = Path(data_dir)
    before: Path | None = None
    if before_folder is not None:
        before = Path(before_folder)
    elif marker is not None and isinstance(marker.get("before_name"), str):
        before_name = marker["before_name"]
        if _BEFORE_NAME_RE.fullmatch(before_name):
            before = data_dir / before_name
    if before is None:
        before = _raw_before_hint(data_dir)
    if before is None:
        for finder in (_before_dir_with_db, _before_dir_with_files):
            try:
                before = finder(data_dir)
            except OSError:
                before = None
            if before is not None:
                break
    if before is None:
        before = data_dir
    destination_name = _first_destination_name(data_dir)
    if destination_name:
        command = (
            ".venv/bin/python -m backend.backup_cli restore --destination "
            f"{shlex.quote(destination_name)} --yes"
        )
    else:
        command = (
            ".venv/bin/python -m backend.backup_cli restore --destination <name> --yes"
        )
    marker_path = restore_marker_path(data_dir)
    return (
        "KinDesk cannot start safely because the vault may be incomplete. "
        f"The vault folder is {data_dir}. The old data folder is {before}. "
        f"To recover, use one of these two ways: (1) restore from a backup in a "
        f"terminal: {command}; or (2) by hand, move kindesk.db, kindesk.db-wal, "
        f"kindesk.db-shm and files from {before} back into {data_dir}, then delete "
        f"{marker_path} (backup/restore.json)."
    )


def delete_previous_copies(settings) -> int:
    data_dir = Path(settings.data_dir)
    lock = RunLock(data_dir)
    lock.__enter__()
    try:
        with cfg.data_lock():
            marker = load_restore_marker(data_dir)
        if marker is not None and marker.get("state") == STATE_SWAPPING:
            raise RestoreStateError("A restore is in progress.")
        removed = 0
        try:
            with os.scandir(data_dir) as entries:
                items = [Path(entry.path) for entry in entries]
        except OSError:
            return 0
        for path in items:
            if not _BEFORE_NAME_RE.fullmatch(path.name):
                continue
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            try:
                _remove_entry(path)
                removed += 1
            except OSError:
                pass
        _fsync_dir(data_dir)
        return removed
    finally:
        lock.__exit__(None, None, None)


def cleanup_leftovers(settings) -> int:
    """Remove crash leftovers only while holding run.lock; never referenced copies."""
    data_dir = Path(settings.data_dir)
    if not _has_leftover_candidates(data_dir):
        return 0
    lock = RunLock(data_dir)
    try:
        lock.__enter__()
    except BackupError:
        return 0
    try:
        removed = 0
        staging = data_dir / "tmp" / "backup-staging"
        if os.path.lexists(staging):
            try:
                _remove_entry(staging)
                removed += 1
            except OSError:
                pass
        bdir = cfg.backup_dir(data_dir)
        try:
            st = os.lstat(bdir)
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                with os.scandir(bdir) as entries:
                    for entry in entries:
                        if entry.name.startswith(".check-"):
                            try:
                                _remove_entry(Path(entry.path))
                                removed += 1
                            except OSError:
                                pass
        except OSError:
            pass
        referenced: set[str] = set()
        marker_unreadable = False
        with cfg.data_lock():
            if os.path.lexists(restore_marker_path(data_dir)):
                try:
                    marker = load_restore_marker(data_dir)
                    if marker is not None:
                        referenced.add(str(marker.get("prepared_name")))
                except Exception:
                    marker_unreadable = True
        if not marker_unreadable:
            try:
                with os.scandir(data_dir) as entries:
                    for entry in entries:
                        if entry.name.startswith("restore-ready-") or entry.name.startswith(
                            ".restore-"
                        ):
                            if entry.name in referenced:
                                continue
                            try:
                                _remove_entry(Path(entry.path))
                                removed += 1
                            except OSError:
                                pass
            except OSError:
                pass
        return removed
    finally:
        lock.__exit__(None, None, None)


def _has_leftover_candidates(data_dir: Path) -> bool:
    if os.path.lexists(data_dir / "tmp" / "backup-staging"):
        return True
    bdir = cfg.backup_dir(data_dir)
    try:
        st = os.lstat(bdir)
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            with os.scandir(bdir) as entries:
                if any(entry.name.startswith(".check-") for entry in entries):
                    return True
    except OSError:
        pass
    try:
        with os.scandir(data_dir) as entries:
            if any(
                entry.name.startswith("restore-ready-")
                or entry.name.startswith(".restore-")
                for entry in entries
            ):
                return True
    except OSError:
        pass
    return False


# ---------------------------------------------------------------------------
# Swap, recovery plans and apply_prepared
# ---------------------------------------------------------------------------


def _plan_recovery(data_dir: Path, marker: dict) -> tuple[list[tuple[Path, Path]], bool]:
    prepared_name = marker.get("prepared_name")
    before_name = marker.get("before_name")
    old_existed = marker.get("old_existed")
    if not isinstance(prepared_name, str) or not isinstance(before_name, str):
        raise RestoreRecoveryError(refusal_message(data_dir, marker))
    if not isinstance(old_existed, dict) or set(old_existed) != set(_OLD_NAMES):
        raise RestoreRecoveryError(refusal_message(data_dir, marker))
    try:
        prepared_dir = validate_prepared_name(data_dir, prepared_name)
        before_dir = validate_before_name(data_dir, before_name)
    except (BackupError, OSError) as exc:
        raise RestoreRecoveryError(refusal_message(data_dir, marker)) from exc
    for path in (prepared_dir, before_dir):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RestoreRecoveryError(refusal_message(data_dir, marker)) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise RestoreRecoveryError(refusal_message(data_dir, marker))

    def exists(path: Path) -> bool:
        try:
            return _exists_strict(path)
        except OSError as exc:
            raise RestoreRecoveryError(refusal_message(data_dir, marker)) from exc

    plan_new: list[tuple[Path, Path]] = []
    new_move_names: set[str] = set()
    for name in _NEW_NAMES:
        data_path = data_dir / name
        prep_path = prepared_dir / name
        before_path = before_dir / name
        data_exists = exists(data_path)
        prep_exists = exists(prep_path)
        before_exists = exists(before_path)
        if old_existed[name]:
            if before_exists:
                if data_exists:
                    if prep_exists:
                        raise RestoreRecoveryError(refusal_message(data_dir, marker))
                    plan_new.append((data_path, prep_path))
                    new_move_names.add(name)
            else:
                if not data_exists:
                    raise RestoreRecoveryError(refusal_message(data_dir, marker))
        else:
            if before_exists:
                raise RestoreRecoveryError(refusal_message(data_dir, marker))
            if data_exists:
                if prep_exists:
                    raise RestoreRecoveryError(refusal_message(data_dir, marker))
                plan_new.append((data_path, prep_path))
                new_move_names.add(name)

    plan_old: list[tuple[Path, Path]] = []
    for name in _OLD_NAMES:
        data_path = data_dir / name
        before_path = before_dir / name
        data_exists = exists(data_path)
        before_exists = exists(before_path)
        if old_existed[name]:
            if before_exists:
                if data_exists and name not in new_move_names:
                    raise RestoreRecoveryError(refusal_message(data_dir, marker))
                plan_old.append((before_path, data_path))
            else:
                if not data_exists or name in new_move_names:
                    raise RestoreRecoveryError(refusal_message(data_dir, marker))
        else:
            if before_exists:
                raise RestoreRecoveryError(refusal_message(data_dir, marker))

    plan = plan_new + plan_old
    overrides: dict[Path, bool] = {}

    def sim_exists(path: Path) -> bool:
        if path in overrides:
            return overrides[path]
        return exists(path)

    for src, dst in plan:
        if not sim_exists(src) or sim_exists(dst):
            raise RestoreRecoveryError(refusal_message(data_dir, marker))
        overrides[src] = False
        overrides[dst] = True
    needs_prepared_dir = any(dst.parent == prepared_dir for _, dst in plan_new)
    if needs_prepared_dir and not exists(prepared_dir):
        try:
            data_st = os.lstat(data_dir)
        except OSError as exc:
            raise RestoreRecoveryError(refusal_message(data_dir, marker)) from exc
        if stat.S_ISLNK(data_st.st_mode) or not stat.S_ISDIR(data_st.st_mode):
            raise RestoreRecoveryError(refusal_message(data_dir, marker))
    return plan, needs_prepared_dir and not exists(prepared_dir)


def recover_swap_journal(
    data_dir: Path | str,
    marker: dict,
    *,
    move: Callable[[Path, Path], None] | None = None,
) -> None:
    """Undo a partial swap; plan and validate every move before moving anything."""
    data_dir = Path(data_dir)
    try:
        checked = _validate_marker_fields(data_dir, marker)
        if not checked or checked.get("state") != STATE_SWAPPING:
            raise RestoreRecoveryError(refusal_message(data_dir, marker))
        plan, make_prepared = _plan_recovery(data_dir, checked)
        prepared_dir = validate_prepared_name(data_dir, checked["prepared_name"])
        before_dir = validate_before_name(data_dir, checked["before_name"])
    except RestoreRecoveryError:
        raise
    except (BackupError, OSError) as exc:
        raise RestoreRecoveryError(refusal_message(data_dir, marker)) from exc
    move_fn = move or _move
    try:
        if make_prepared:
            os.mkdir(prepared_dir, 0o700)
            os.chmod(prepared_dir, 0o700)
            _fsync_dir_best_effort(data_dir)
        for src, dst in plan:
            _move_with_fsync(move_fn, src, dst, strict=False)
        for name in _OLD_NAMES:
            if bool(checked["old_existed"].get(name)) and not _exists_strict(
                data_dir / name
            ):
                raise RestoreRecoveryError(refusal_message(data_dir, checked))
        try:
            st = os.lstat(before_dir)
        except FileNotFoundError:
            st = None
        if st is not None and stat.S_ISDIR(st.st_mode):
            try:
                os.rmdir(before_dir)
            except OSError:
                pass
        _fsync_dir_best_effort(data_dir)
        _fsync_dir_best_effort(prepared_dir)
    except RestoreRecoveryError:
        raise
    except Exception as exc:
        raise RestoreRecoveryError(refusal_message(data_dir, checked)) from exc


def _journal_metadata(marker: dict | None) -> dict:
    marker = marker or {}
    journal: dict = {"version": 1, "error": None}
    for key in (
        "destination_id",
        "destination_name",
        "snapshot_id",
        "backup_created_at",
        "members",
        "documents",
        "created_at",
    ):
        if key in marker:
            journal[key] = marker[key]
    if not isinstance(journal.get("created_at"), str) or not journal.get("created_at"):
        journal["created_at"] = _iso_utc()
    return journal


def _write_journal_and_swap(
    data_dir: Path,
    prepared: Path,
    marker: dict | None,
    move: Callable[[Path, Path], None] | None = None,
) -> tuple[Path, dict]:
    prep = validate_prepared_name(data_dir, prepared.name)
    try:
        st = os.lstat(prep)
    except FileNotFoundError:
        raise BackupError("The prepared backup is missing.") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise BackupError("The prepared backup folder is not safe.")
    verify_restored_tree(prep)
    files_dir = prep / "files"
    if not _exists_strict(files_dir):
        os.mkdir(files_dir, 0o700)
        os.chmod(files_dir, 0o700)
        _fsync_dir(prep)
    _flush_prepared_tree(prep)
    old_existed = {name: _exists_strict(data_dir / name) for name in _OLD_NAMES}
    if not old_existed["kindesk.db"]:
        _before_dir_with_db(data_dir)
    if not old_existed["files"]:
        _before_dir_with_files(data_dir)
    before_name = _unique_before_name(data_dir)
    before_dir = data_dir / before_name
    journal = _journal_metadata(marker)
    journal.update(
        {
            "state": STATE_SWAPPING,
            "prepared_name": prep.name,
            "before_name": before_name,
            "old_existed": old_existed,
        }
    )
    created_before = False
    try:
        os.mkdir(before_dir, 0o700)
        created_before = True
        os.chmod(before_dir, 0o700)
        _fsync_dir(data_dir)
        _fsync_dir(before_dir)
        save_restore_marker(data_dir, journal)
    except BaseException:
        if created_before:
            try:
                os.rmdir(before_dir)
            except OSError:
                pass
            _fsync_dir_best_effort(data_dir)
        raise
    move_fn = move or _move
    try:
        for name in _OLD_NAMES:
            if old_existed[name]:
                _move_with_fsync(move_fn, data_dir / name, before_dir / name)
        for name in _NEW_NAMES:
            if name == "kindesk.db":
                appeared = [
                    sidecar
                    for sidecar in ("kindesk.db-wal", "kindesk.db-shm")
                    if _exists_strict(data_dir / sidecar)
                ]
                if appeared:
                    for sidecar in appeared:
                        try:
                            os.unlink(data_dir / sidecar)
                        except FileNotFoundError:
                            pass
                    raise BackupError(
                        "The vault was changed while the restore was running."
                    )
            _move_with_fsync(move_fn, prep / name, data_dir / name)
        _fsync_file(restore_marker_path(data_dir))
        _fsync_dir(cfg.backup_dir(data_dir))
        _fsync_dir(data_dir)
        _fsync_dir(before_dir)
        _fsync_dir(prep)
    except BaseException as exc:
        raise SwapFailed(journal) from exc
    return before_dir, journal


def _delete_confirmed_marker(data_dir: Path) -> None:
    try:
        with cfg.data_lock():
            current = load_restore_marker(data_dir)
            if current is not None and current.get("state") == STATE_CONFIRMED:
                delete_restore_marker(data_dir)
    except (BackupError, OSError) as exc:
        _LOGGER.warning("could not remove failed confirmed marker: %s", exc)


def apply_prepared(
    data_dir: Path | str,
    prepared: Path,
    marker: dict | None = None,
) -> Path | None:
    """Verify, journal, swap and commit a prepared vault. Returns old-data folder or None."""
    data_dir = Path(data_dir)
    prepared = Path(prepared)
    marker = dict(marker or {})
    backup_created_at = marker.get("backup_created_at")
    if not isinstance(backup_created_at, str):
        backup_created_at = None
    may_delete_confirmed = marker.get("state") == STATE_CONFIRMED
    journal: dict | None = None
    journal_written = False
    unlink_started = False
    committed = False
    pending_exc: BaseException | None = None
    before_dir: Path | None = None
    try:
        try:
            before_dir, journal = _write_journal_and_swap(data_dir, prepared, marker)
        except SwapFailed as exc:
            journal = exc.journal
            journal_written = True
            raise
        journal_written = True
        unlink_started = True
        try:
            os.unlink(restore_marker_path(data_dir))
        except FileNotFoundError:
            pass
        committed = True
        try:
            _fsync_dir(cfg.backup_dir(data_dir))
        except OSError as exc:
            _LOGGER.warning("could not flush restore marker folder after commit: %s", exc)
    except BaseException as exc:
        if journal_written and unlink_started and not committed:
            try:
                marker_present = _exists_strict(restore_marker_path(data_dir))
            except OSError:
                marker_present = True
            if not marker_present:
                committed = True
        if committed:
            if isinstance(exc, OSError):
                _LOGGER.warning("restore bookkeeping failed after commit: %s", exc)
            else:
                pending_exc = exc
        else:
            if journal_written and journal is not None:
                try:
                    recover_swap_journal(data_dir, journal)
                except RestoreRecoveryError as rec_exc:
                    record_last_result(
                        data_dir,
                        ok=False,
                        backup_created_at=backup_created_at,
                        message=str(rec_exc),
                    )
                    raise rec_exc from exc
                try:
                    delete_restore_marker(data_dir)
                except Exception as cleanup_exc:
                    _LOGGER.warning("could not remove restore journal: %s", cleanup_exc)
            elif may_delete_confirmed:
                _delete_confirmed_marker(data_dir)
            _remove_prepared_if_safe(data_dir, prepared.name)
            record_last_result(
                data_dir,
                ok=False,
                backup_created_at=backup_created_at,
                message="The restore could not be completed. The old data was kept.",
            )
            return None
    _remove_prepared_if_safe(data_dir, prepared.name)
    _clear_fingerprints_best_effort(data_dir)
    record_last_result(
        data_dir,
        ok=True,
        backup_created_at=backup_created_at,
        message="Restore complete. Your earlier records were kept in a separate copy.",
    )
    if pending_exc is not None:
        raise pending_exc
    return before_dir


# ---------------------------------------------------------------------------
# Preparing (run.lock held by caller), cancel, apply, expiry
# ---------------------------------------------------------------------------


def claim_prepare(settings, destination_id: str) -> tuple[RunLock, dict]:
    """Take run.lock without waiting and validate the place before answering 202."""
    data_dir = Path(settings.data_dir)
    lock = RunLock(data_dir)
    try:
        lock.__enter__()
    except BackupBusyError:
        raise BackupBusyError("A backup or restore is already running.") from None
    try:
        with cfg.data_lock():
            config = cfg.load_config(data_dir)
            if config is None or cfg.key_status(data_dir, config) != "ready":
                raise RestoreStateError("Set up and confirm the recovery key first.")
            destination = next(
                (d for d in config.get("destinations", []) if d.get("id") == destination_id),
                None,
            )
            if destination is None:
                raise RestoreDestinationNotFound(
                    "That backup destination was not found."
                )
            marker = load_restore_marker(data_dir)
            if marker is not None:
                state = marker.get("state")
                if state == STATE_READY:
                    raise RestoreStateError(
                        "A restore is already ready. Cancel it first."
                    )
                if state in (STATE_CONFIRMED, STATE_SWAPPING):
                    raise RestoreStateError(
                        "KinDesk is restarting to finish a restore."
                    )
        return lock, destination
    except BaseException:
        lock.__exit__(None, None, None)
        raise


def prepare_restore(
    settings,
    destination_id: str,
    snapshot_id: str,
    cancel_token: CancelToken | None,
    lock: RunLock,
) -> dict:
    """Download, verify and mark a backup ready; caller already holds run.lock."""
    data_dir = Path(settings.data_dir)
    prepared_dir: Path | None = None
    prepared_name: str | None = None
    marker_written = False
    try:
        config = cfg.load_config(data_dir)
        if config is None or cfg.key_status(data_dir, config) != "ready":
            raise BackupError("Set up and confirm the recovery key first.")
        destination = next(
            (d for d in config.get("destinations", []) if d.get("id") == destination_id),
            None,
        )
        if destination is None:
            raise BackupError("That backup destination was not found.")
        snapshots = fetch_snapshots(settings, destination, cancel_token=cancel_token)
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
        snapshot = matches[0]
        tags = _snapshot_tags(snapshot)
        if "kindesk" not in tags:
            raise BackupError("That backup was not made by KinDesk.")
        full_id = str(snapshot.get("id"))
        members = None
        documents = None
        for tag in tags:
            if tag.startswith("members-"):
                try:
                    members = int(tag.split("-", 1)[1])
                except ValueError:
                    pass
            elif tag.startswith("documents-"):
                try:
                    documents = int(tag.split("-", 1)[1])
                except ValueError:
                    pass
        backup_created_at = None
        parsed_time = _parse_utc(snapshot.get("time"))
        if parsed_time is not None:
            backup_created_at = parsed_time.isoformat()
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The restore was cancelled.")
        with cfg.data_lock():
            existing = load_restore_marker(data_dir)
            if existing is not None:
                raise RestoreStateError("A restore is already waiting.")
            prepared_name = _new_prepared_name(data_dir)
            prepared_dir = data_dir / prepared_name
            os.mkdir(prepared_dir, 0o700)
            os.chmod(prepared_dir, 0o700)
        restore_into_directory(
            settings,
            destination,
            full_id,
            prepared_dir,
            cancel_token=cancel_token,
        )
        with cfg.data_lock():
            if cancel_token is not None and cancel_token.is_set():
                raise BackupCancelled("The restore was cancelled.")
            existing = load_restore_marker(data_dir)
            if existing is not None:
                raise RestoreStateError("A restore is already waiting.")
            marker = {
                "version": 1,
                "state": STATE_READY,
                "prepared_name": prepared_name,
                "destination_id": str(destination.get("id")),
                "destination_name": str(destination.get("name")),
                "snapshot_id": full_id,
                "backup_created_at": backup_created_at,
                "members": members,
                "documents": documents,
                "created_at": _iso_utc(),
            }
            save_restore_marker(data_dir, marker)
            marker_written = True
            if cancel_token is not None and cancel_token.is_set():
                delete_restore_marker(data_dir)
                marker_written = False
                raise BackupCancelled("The restore was cancelled.")
        prepared_dir = None
        return marker
    except BaseException:
        if prepared_dir is not None:
            with cfg.data_lock():
                try:
                    existing = load_restore_marker(data_dir)
                except BackupError:
                    existing = None
                referenced = (
                    existing.get("prepared_name") if existing is not None else None
                )
                if referenced != prepared_dir.name:
                    _remove_prepared_if_safe(data_dir, prepared_dir.name)
        raise
    finally:
        cancelled_at_release = (
            marker_written
            and prepared_name is not None
            and cancel_token is not None
            and cancel_token.is_set()
        )
        if cancelled_at_release:
            try:
                with cfg.data_lock():
                    try:
                        current = load_restore_marker(data_dir)
                    except (BackupError, OSError):
                        current = None
                    if (
                        current is not None
                        and current.get("state") == STATE_READY
                        and current.get("prepared_name") == prepared_name
                    ):
                        delete_restore_marker(data_dir)
            except Exception as exc:
                _LOGGER.warning("could not remove cancelled ready marker: %s", exc)
            _remove_prepared_if_safe(data_dir, prepared_name)
        lock.__exit__(None, None, None)
        if cancelled_at_release:
            raise BackupCancelled("The restore was cancelled.")


def cancel_pending_restore(settings) -> None:
    data_dir = Path(settings.data_dir)
    lock = RunLock(data_dir)
    try:
        lock.__enter__()
    except BackupBusyError:
        raise BackupBusyError("A backup or restore is already running.") from None
    try:
        prepared_name = None
        with cfg.data_lock():
            marker = load_restore_marker(data_dir)
            if marker is not None:
                if marker.get("state") in (STATE_CONFIRMED, STATE_SWAPPING):
                    raise RestoreStateError(
                        "KinDesk is restarting to finish the restore."
                    )
                prepared_name = marker.get("prepared_name")
                delete_restore_marker(data_dir)
            elif os.path.lexists(restore_marker_path(data_dir)):
                try:
                    os.unlink(restore_marker_path(data_dir))
                except OSError:
                    pass
        if prepared_name:
            _remove_prepared_if_safe(data_dir, prepared_name)
    finally:
        lock.__exit__(None, None, None)


def confirm_restore(settings) -> None:
    data_dir = Path(settings.data_dir)
    lock = RunLock(data_dir)
    try:
        lock.__enter__()
    except BackupBusyError:
        raise BackupBusyError("A backup or restore is already running.") from None
    try:
        with cfg.data_lock():
            marker = load_restore_marker(data_dir)
            if marker is None or marker.get("state") != STATE_READY:
                raise RestoreStateError("No restore is ready to apply.")
            prepared_name = str(marker.get("prepared_name"))
            try:
                prep = validate_prepared_name(data_dir, prepared_name)
                st = os.lstat(prep)
            except (BackupError, OSError):
                delete_restore_marker(data_dir)
                _remove_prepared_if_safe(data_dir, prepared_name)
                raise RestoreStateError(
                    "The prepared backup is missing. Prepare it again."
                ) from None
            if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
                delete_restore_marker(data_dir)
                _remove_prepared_if_safe(data_dir, prepared_name)
                raise RestoreStateError(
                    "The prepared backup is missing. Prepare it again."
                )
            created = _parse_utc(marker.get("created_at"))
            if created is None or _utc_now() - created > READY_TTL:
                delete_restore_marker(data_dir)
                _remove_prepared_if_safe(data_dir, prepared_name)
                raise RestoreStateError(
                    "The prepared restore has expired. Prepare it again."
                )
            marker["state"] = STATE_CONFIRMED
            save_restore_marker(data_dir, marker)
    finally:
        lock.__exit__(None, None, None)


def expire_ready_restore(settings, now: datetime | None = None) -> bool:
    data_dir = Path(settings.data_dir)
    if not os.path.lexists(restore_marker_path(data_dir)):
        return False
    lock = RunLock(data_dir)
    try:
        lock.__enter__()
    except BackupError:
        return False
    try:
        with cfg.data_lock():
            try:
                marker = load_restore_marker(data_dir)
            except BackupError:
                return False
            if marker is None or marker.get("state") != STATE_READY:
                return False
            created = _parse_utc(marker.get("created_at"))
            if created is None:
                return False
            if isinstance(now, datetime):
                current = (
                    now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
                ).astimezone(timezone.utc)
            elif now is not None:
                current = _parse_utc(now) or _utc_now()
            else:
                current = _utc_now()
            if current - created < READY_TTL:
                return False
            prepared_name = marker.get("prepared_name")
            delete_restore_marker(data_dir)
            _remove_prepared_if_safe(data_dir, prepared_name)
            return True
    finally:
        lock.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Opening the vault at server start
# ---------------------------------------------------------------------------


EXCLUSIVE_BUSY_WAIT_SECONDS = 2.0
_WAIT_STATE = threading.local()
PENDING_NONE = "none"
PENDING_WAITING = "waiting"
PENDING_SWAPPING = "swapping"
SHARED_LOCK_TIMEOUT_MESSAGE = (
    "Another KinDesk process is still restoring the vault. KinDesk timed out "
    "waiting for it. Start KinDesk again when that process has finished."
)


def _read_marker_for_start(data_dir: Path) -> tuple[dict | None, BaseException | None]:
    try:
        with cfg.data_lock():
            return load_restore_marker(data_dir), None
    except (BackupError, OSError) as exc:
        return None, exc


def _missing_db_with_old_copy(data_dir: Path) -> bool:
    if _exists_strict(data_dir / "kindesk.db"):
        return False
    return _before_dir_with_db(data_dir) is not None


def _missing_files_with_old_copy(data_dir: Path) -> bool:
    if _exists_strict(data_dir / "files"):
        return False
    return _before_dir_with_files(data_dir) is not None


def _missing_part_with_old_copy(data_dir: Path) -> bool:
    return _missing_db_with_old_copy(data_dir) or _missing_files_with_old_copy(
        data_dir
    )


def _raise_unsafe_vault(
    data_dir: Path,
    marker: dict | None = None,
    *,
    marker_error: BaseException | None = None,
) -> None:
    if marker_error is not None:
        hint = _raw_before_hint(data_dir) or _before_dir_with_db(data_dir)
        raise RestoreStartupRefused(
            refusal_message(data_dir, None, before_folder=hint)
        )
    before = _before_dir_with_db(data_dir) or _before_dir_with_files(data_dir)
    raise RestoreStartupRefused(
        refusal_message(data_dir, marker, before_folder=before)
    )


def classify(data_dir: Path) -> str:
    """Classify the vault under the held shared lock."""
    data_dir = Path(data_dir)
    marker: dict | None = None
    try:
        marker, marker_error = _read_marker_for_start(data_dir)
        if marker_error is not None:
            if not _exists_strict(
                data_dir / "kindesk.db"
            ) or not _exists_strict(data_dir / "files"):
                _raise_unsafe_vault(data_dir, marker_error=marker_error)
            return PENDING_WAITING
        if marker is None:
            if _missing_part_with_old_copy(data_dir):
                _raise_unsafe_vault(data_dir)
            if _exists_strict(restore_marker_path(data_dir)):
                return PENDING_WAITING
            return PENDING_NONE
        if marker.get("state") == STATE_SWAPPING:
            if not _exists_strict(
                data_dir / "kindesk.db"
            ) or not _exists_strict(data_dir / "files"):
                _before_dir_with_db(data_dir)
                _before_dir_with_files(data_dir)
            try:
                plan, make_prepared = _plan_recovery(data_dir, marker)
            except (RestoreRecoveryError, OSError):
                return PENDING_SWAPPING
            if not plan and not make_prepared:
                if _missing_part_with_old_copy(data_dir):
                    _raise_unsafe_vault(data_dir, marker=marker)
                return PENDING_WAITING
            return PENDING_SWAPPING
        if _missing_part_with_old_copy(data_dir):
            _raise_unsafe_vault(data_dir, marker=marker)
        return PENDING_WAITING
    except OSError as exc:
        hint = _raw_before_hint(data_dir) or data_dir
        raise RestoreStartupRefused(
            refusal_message(data_dir, marker, before_folder=hint)
        ) from exc


def _delete_marker_safely(data_dir: Path) -> bool:
    try:
        delete_restore_marker(data_dir)
        return not _exists_strict(restore_marker_path(data_dir))
    except OSError as exc:
        _LOGGER.warning("could not remove restore marker: %s", exc)
        return False


def _resolve_ready(data_dir: Path, marker: dict) -> bool:
    _remove_prepared_if_safe(data_dir, marker.get("prepared_name"))
    return _delete_marker_safely(data_dir)


def _resolve_confirmed(data_dir: Path, marker: dict) -> bool:
    prepared_name = marker.get("prepared_name")
    try:
        prep = validate_prepared_name(data_dir, prepared_name)
    except OSError:
        return False
    except BackupError:
        prep = None
    if prep is not None:
        try:
            prep_exists = _exists_strict(prep)
        except OSError:
            return False
    else:
        prep_exists = False
    if prep_exists:
        try:
            before = apply_prepared(data_dir, prep, marker)
        except RestoreRecoveryError as exc:
            record_last_result(
                data_dir,
                ok=False,
                backup_created_at=marker.get("backup_created_at"),
                message=str(exc),
            )
            raise RestoreStartupRefused(str(exc)) from exc
        except OSError:
            return False
        try:
            if before is None and _exists_strict(restore_marker_path(data_dir)):
                return False
            return not _exists_strict(restore_marker_path(data_dir))
        except OSError:
            return False
    clean = _delete_marker_safely(data_dir)
    _remove_prepared_if_safe(data_dir, prepared_name)
    record_last_result(
        data_dir,
        ok=False,
        backup_created_at=marker.get("backup_created_at"),
        message=(
            "The prepared backup could not be found. "
            "The old data is unchanged."
        ),
    )
    return clean


def _resolve_swapping(data_dir: Path, marker: dict) -> bool:
    backup_created_at = marker.get("backup_created_at")
    try:
        recover_swap_journal(data_dir, marker)
    except RestoreRecoveryError as exc:
        record_last_result(
            data_dir,
            ok=False,
            backup_created_at=backup_created_at,
            message=str(exc),
        )
        raise RestoreStartupRefused(str(exc)) from exc
    except OSError:
        return False
    record_last_result(
        data_dir,
        ok=False,
        backup_created_at=backup_created_at,
        message="The restore was interrupted. The old data is unchanged.",
    )
    clean = _delete_marker_safely(data_dir)
    _remove_prepared_if_safe(data_dir, marker.get("prepared_name"))
    return clean


def resolve_pending(data_dir: Path) -> bool:
    """Read the marker again under locks and discard, apply or recover it."""
    data_dir = Path(data_dir)
    try:
        marker, marker_error = _read_marker_for_start(data_dir)
        if marker_error is not None:
            if not _exists_strict(
                data_dir / "kindesk.db"
            ) or not _exists_strict(data_dir / "files"):
                _raise_unsafe_vault(data_dir, marker_error=marker_error)
            return _delete_marker_safely(data_dir)
        if marker is None:
            if not _exists_strict(restore_marker_path(data_dir)):
                return True
            return _delete_marker_safely(data_dir)
        state = marker.get("state")
        if state == STATE_READY:
            return _resolve_ready(data_dir, marker)
        if state == STATE_CONFIRMED:
            return _resolve_confirmed(data_dir, marker)
        if state == STATE_SWAPPING:
            return _resolve_swapping(data_dir, marker)
        return _delete_marker_safely(data_dir)
    except RestoreStartupRefused:
        raise
    except OSError:
        return False


def _wait_for_shared_lock(data_dir: Path, deadline: float) -> int:
    logged = False
    _WAIT_STATE.waited = False
    while True:
        try:
            return acquire_engine_lock(
                data_dir,
                shared=True,
                busy_message="Another KinDesk process is using the vault.",
            )
        except BackupBusyError:
            _WAIT_STATE.waited = True
            if not logged:
                _LOGGER.warning(
                    "Another KinDesk process is restoring the vault; waiting for it"
                )
                logged = True
            if time.monotonic() >= deadline:
                raise RestoreStartupRefused(SHARED_LOCK_TIMEOUT_MESSAGE) from None
            time.sleep(POLL_SECONDS)


def _wait_for_run_lock(data_dir: Path, deadline: float) -> RunLock | None:
    while True:
        lock = RunLock(data_dir)
        try:
            lock.__enter__()
            return lock
        except BackupBusyError:
            if time.monotonic() >= deadline:
                return None
            time.sleep(POLL_SECONDS)


def _refuse_swapping(data_dir: Path) -> None:
    marker = None
    try:
        with cfg.data_lock():
            marker = load_restore_marker(data_dir)
    except (BackupError, OSError):
        marker = None
    raise RestoreStartupRefused(refusal_message(data_dir, marker))


def _try_exclusive_lock(data_dir: Path) -> int | None:
    try:
        return acquire_engine_lock(
            data_dir,
            shared=False,
            busy_message="Another KinDesk process is using the vault.",
        )
    except BackupBusyError:
        return None


def _mark_exclusive_busy(
    data_dir: Path, pending: str, busy_since: float | None
) -> tuple[float, bool]:
    if busy_since is None:
        busy_since = time.monotonic()
    if time.monotonic() - busy_since < EXCLUSIVE_BUSY_WAIT_SECONDS:
        time.sleep(POLL_SECONDS)
        return busy_since, False
    if pending == PENDING_SWAPPING:
        _refuse_swapping(data_dir)
    return busy_since, True


def open_vault_for_server(settings) -> int:
    """Open the vault at start and return the held shared engine lock fd."""
    data_dir = Path(settings.data_dir)
    skip = False
    deadline_run: float | None = None
    busy_since: float | None = None
    last_pending: str | None = None
    deadline_shared = time.monotonic() + SHARED_LOCK_WAIT_SECONDS
    while True:
        shared_fd = _wait_for_shared_lock(data_dir, deadline_shared)
        if getattr(_WAIT_STATE, "waited", False):
            busy_since = None
            deadline_run = None
            _WAIT_STATE.waited = False
        try:
            pending = classify(data_dir)
        except BaseException:
            release_engine_lock(shared_fd)
            raise
        if pending == PENDING_SWAPPING and last_pending != PENDING_SWAPPING:
            busy_since = None
            deadline_run = None
        last_pending = pending
        if pending == PENDING_NONE or (skip and pending == PENDING_WAITING):
            return shared_fd
        release_engine_lock(shared_fd)
        exclusive_fd = _try_exclusive_lock(data_dir)
        if exclusive_fd is None:
            busy_since, timed_out = _mark_exclusive_busy(data_dir, pending, busy_since)
            skip = skip or timed_out
            continue
        busy_since = None
        if deadline_run is None:
            deadline_run = time.monotonic() + RUN_LOCK_WAIT_SECONDS
        run_lock = _wait_for_run_lock(data_dir, deadline_run)
        if run_lock is None:
            release_engine_lock(exclusive_fd)
            if pending == PENDING_SWAPPING:
                _refuse_swapping(data_dir)
            skip = True
            continue
        try:
            marker_clean = resolve_pending(data_dir)
        finally:
            run_lock.__exit__(None, None, None)
            release_engine_lock(exclusive_fd)
        skip = skip or not marker_clean


def cleanup_temp_prepared(data_dir: Path | str) -> None:
    data_dir = Path(data_dir)
    try:
        with os.scandir(data_dir) as entries:
            items = list(entries)
    except OSError:
        return
    for entry in items:
        if not entry.name.startswith(".restore-"):
            continue
        try:
            st = os.lstat(entry.path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        try:
            _remove_entry(Path(entry.path))
        except OSError:
            pass
    _fsync_dir_best_effort(data_dir)
