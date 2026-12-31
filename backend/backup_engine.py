"""Backup staging, passes, checks and leftover cleanup."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .backup import (
    _backup_database,
    _ensure_private_dir,
    _hash_file,
    _remove_entry,
    _validate_relpath,
)
from .backup_config import (
    BackupError,
    backup_dir,
    data_lock,
    destination_state,
    ensure_backup_dir,
    get_restic_password,
    key_status,
    load_config,
    load_state,
    local_path_overlaps_vault,
    save_state,
)
from .backup_restic import (
    ADD_TIMEOUT_SECONDS,
    LONG_TIMEOUT_SECONDS,
    PROBE_TIMEOUT_SECONDS,
    BackupCancelled,
    BackupToolMissing,
    CancelToken,
    ProcessResult,
    ResticCommandError,
    RunLock,
    _HEARTBEAT_TIMEOUT_SECONDS,
    _base_env,
    _classify_failure,
    _ensure_runtime_dirs,
    _looks_missing_repository,
    _map_failure,
    _raise_for_result,
    _run_restic,
    _snapshot_tags,
    acquire_engine_lock,
    build_environment,
    build_restic_command,
    fetch_snapshots,
    list_rclone_remotes,
    rclone_version,
    release_engine_lock,
    repository_string,
    restic_version,
    run_process,
)
from .backup_swap import cleanup_leftovers
from .backup_restore import (
    MultipleInstallsError,
    _verify_db_file,
    restore_into_directory,
    restore_to_new_directory,
    select_snapshot,
)
from .vault import write_private_bytes

_LOGGER = logging.getLogger("kindesk.backups")

_CHUNK_BYTES = 64 * 1024


# ---------------------------------------------------------------------------
# Add destination (probe, init only here)
# ---------------------------------------------------------------------------


def _add_deadline_error() -> BackupError:
    return BackupError("Setting up this destination took too long and was stopped.")


def add_destination(
    settings,
    destination: dict,
    *,
    cancel_token: CancelToken | None = None,
) -> None:
    """Connect to an existing backup or create one for a new destination.

    This is the only function that may ever run ``restic init``.
    """
    status = key_status(settings.data_dir)
    if status != "ready":
        raise BackupError("Set up and confirm the recovery key first.")
    get_restic_password(settings.data_dir)
    _ensure_runtime_dirs(settings)

    if destination.get("kind") == "local":
        target = Path(str(destination.get("path")))
        parent = target.parent
        if not parent.is_dir():
            raise BackupError("The parent folder does not exist. Create it first.")
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise BackupError("The backup folder must not be a symbolic link.")
        if st is not None and not stat.S_ISDIR(st.st_mode):
            raise BackupError("The backup folder is not a folder.")

    deadline = time.monotonic() + ADD_TIMEOUT_SECONDS

    def remaining() -> float:
        value = deadline - time.monotonic()
        if value <= 0:
            raise _add_deadline_error()
        return value

    probe = _run_restic(
        settings,
        destination,
        ["cat", "config"],
        timeout=min(PROBE_TIMEOUT_SECONDS, remaining()),
        cancel_token=cancel_token,
    )
    if probe.missing:
        raise BackupToolMissing("restic is not installed or could not be started.")
    if probe.cancelled:
        raise BackupCancelled("Setting up the destination was stopped.")
    if probe.returncode == 0 and not probe.timed_out:
        return

    if probe.timed_out:
        raise BackupError("The backup destination could not be reached.")

    code, message = _classify_failure(probe, destination)
    if code == "wrong_key":
        raise BackupError("This place already holds backups made with another recovery key.")

    if code == "missing" and _looks_missing_repository(probe, destination):
        init = _run_restic(
            settings,
            destination,
            ["init"],
            timeout=remaining(),
            cancel_token=cancel_token,
        )
        if init.missing:
            raise BackupToolMissing("restic is not installed or could not be started.")
        if init.cancelled:
            raise BackupCancelled("Setting up the destination was stopped.")
        if init.returncode != 0 or init.timed_out:
            raise BackupError(_map_failure(init, destination=destination))
        return

    raise BackupError(message)


# ---------------------------------------------------------------------------
# Staging and manifests
# ---------------------------------------------------------------------------


def staging_path(settings) -> Path:
    return Path(settings.data_dir) / "tmp" / "backup-staging"


def cleanup_staging(settings) -> None:
    path = staging_path(settings)
    try:
        _remove_entry(path)
    except OSError:
        pass


def _copy_regular_file(
    src: Path, dst: Path, cancel_token: CancelToken | None = None
) -> bool:
    """Copy ``src`` to a new ``dst``; return False if ``src`` vanished."""
    try:
        in_fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        out_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(out_fd, 0o600)
            while chunk := os.read(in_fd, _CHUNK_BYTES):
                if cancel_token is not None and cancel_token.is_set():
                    raise BackupCancelled("The backup was stopped.")
                view = memoryview(chunk)
                while view:
                    written = os.write(out_fd, view)
                    if written <= 0:
                        raise OSError("short write")
                    view = view[written:]
        finally:
            os.close(out_fd)
    except BaseException:
        try:
            os.unlink(dst)
        except OSError:
            pass
        raise
    finally:
        os.close(in_fd)
    return True


def _stage_live_files(
    live_files: Path,
    staged_files: Path,
    cancel_token: CancelToken | None = None,
) -> None:
    try:
        st = os.lstat(live_files)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise BackupError("The vault files folder is not a real directory.")
    pending = [live_files]
    while pending:
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The backup was stopped.")
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                items = list(entries)
        except FileNotFoundError:
            continue
        for entry in items:
            if cancel_token is not None and cancel_token.is_set():
                raise BackupCancelled("The backup was stopped.")
            rel = Path(entry.path).relative_to(live_files)
            dst = staged_files / rel
            try:
                entry_st = os.lstat(entry.path)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(entry_st.st_mode):
                raise BackupError("The vault contains a link that cannot be backed up.")
            if stat.S_ISDIR(entry_st.st_mode):
                dst.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    os.chmod(dst, 0o700)
                except OSError:
                    pass
                pending.append(Path(entry.path))
                continue
            if not stat.S_ISREG(entry_st.st_mode):
                raise BackupError("The vault contains a file that cannot be backed up.")
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                os.link(entry.path, dst)
            except FileNotFoundError:
                continue
            except OSError:
                try:
                    _copy_regular_file(Path(entry.path), dst, cancel_token)
                except FileNotFoundError:
                    continue


def _enumerate_staged_files(
    files_root: Path, cancel_token: CancelToken | None = None
) -> list[dict]:
    try:
        st = os.lstat(files_root)
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise BackupError("vault files root is not a real directory")
    manifest: list[dict] = []
    pending = [files_root]
    while pending:
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The backup was stopped.")
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if cancel_token is not None and cancel_token.is_set():
                    raise BackupCancelled("The backup was stopped.")
                if entry.is_symlink():
                    raise BackupError("symlink not permitted in vault files")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise BackupError("non-regular file not permitted in vault files")
                relpath = _validate_relpath(
                    Path(os.path.relpath(entry.path, files_root)).as_posix()
                )
                size, sha256 = _hash_file(Path(entry.path))
                if cancel_token is not None and cancel_token.is_set():
                    raise BackupCancelled("The backup was stopped.")
                manifest.append({"relpath": relpath, "size": size, "sha256": sha256})
    manifest.sort(key=lambda item: item["relpath"])
    return manifest


def _count_rows(db_file: Path, table: str) -> int:
    uri = db_file.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        try:
            row = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
        except sqlite3.Error:
            return 0
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        conn.close()


def manifest_fingerprint(manifest: dict) -> str:
    """Hash the database hash and file list, ignoring created_at."""
    payload = {
        "db_sha256": manifest["db"]["sha256"],
        "files": manifest.get("files", []),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_staging(settings, cancel_token: CancelToken | None = None) -> dict:
    """Build the private staging tree and return manifest plus fingerprint."""
    if cancel_token is not None and cancel_token.is_set():
        raise BackupCancelled("The backup was stopped.")
    data_dir = Path(settings.data_dir)
    tmp_dir = data_dir / "tmp"
    _ensure_private_dir(tmp_dir)
    staging = staging_path(settings)
    cleanup_staging(settings)
    _ensure_private_dir(staging)
    try:
        db_dst = staging / "kindesk.db"
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The backup was stopped.")
        _backup_database(Path(settings.db_path), db_dst)
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The backup was stopped.")
        files_root = staging / "files"
        _ensure_private_dir(files_root)
        if cancel_token is None:
            _stage_live_files(data_dir / "files", files_root)
        else:
            _stage_live_files(data_dir / "files", files_root, cancel_token)
        files = _enumerate_staged_files(files_root, cancel_token)
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The backup was stopped.")
        db_size, db_sha = _hash_file(db_dst)
        if cancel_token is not None and cancel_token.is_set():
            raise BackupCancelled("The backup was stopped.")
        manifest = {
            "format": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "db": {"size": db_size, "sha256": db_sha},
            "files": files,
            "members": _count_rows(db_dst, "members"),
            "documents": _count_rows(db_dst, "documents"),
        }
        write_private_bytes(
            staging / "manifest.json",
            json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8"),
        )
        return {
            "path": staging,
            "manifest": manifest,
            "fingerprint": manifest_fingerprint(manifest),
        }
    except BaseException:
        cleanup_staging(settings)
        raise


# ---------------------------------------------------------------------------
# Backup pass
# ---------------------------------------------------------------------------


def _to_utc(value: datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _now_iso(value: datetime | None = None) -> str:
    return _to_utc(value).isoformat()


def _future_iso(minutes: int, base: datetime | None = None) -> str:
    return (_to_utc(base) + timedelta(minutes=minutes)).isoformat()


def _parse_backup_snapshot_id(stdout: bytes) -> str | None:
    for line in reversed(stdout.decode("utf-8", errors="replace").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            sid = payload.get("snapshot_id")
            if isinstance(sid, str) and sid:
                return sid
    return None


def _snapshot_exists(
    settings,
    destination: dict,
    snapshot_id: str,
    *,
    cancel_token: CancelToken | None = None,
) -> bool:
    snapshots = fetch_snapshots(settings, destination, cancel_token=cancel_token)
    for snap in snapshots:
        sid = str(snap.get("id") or "")
        if sid == snapshot_id or sid.startswith(snapshot_id):
            return True
    return False


def _ensure_local_path_outside_vault(settings, destination: dict) -> None:
    if destination.get("kind") != "local":
        return
    if local_path_overlaps_vault(settings.data_dir, str(destination.get("path") or "")):
        raise BackupError("The backup folder must be outside the KinDesk vault.")


def _apply_retention(
    settings,
    destination: dict,
    dest_state: dict,
    *,
    install_id: str,
    schedule: dict,
    now: datetime | None,
    cancel_token: CancelToken | None,
) -> str | None:
    forget_args = [
        "forget",
        "--tag",
        f"kindesk,vault-{install_id}",
        "--group-by",
        "host",
    ]
    if schedule.get("keep_daily", 0) > 0:
        forget_args.extend(["--keep-daily", str(schedule["keep_daily"])])
    if schedule.get("keep_weekly", 0) > 0:
        forget_args.extend(["--keep-weekly", str(schedule["keep_weekly"])])
    if schedule.get("keep_monthly", 0) > 0:
        forget_args.extend(["--keep-monthly", str(schedule["keep_monthly"])])
    forget_args.append("--prune")
    forget = _run_restic(
        settings,
        destination,
        forget_args,
        timeout=LONG_TIMEOUT_SECONDS,
        cancel_token=cancel_token,
    )
    if forget.cancelled:
        raise BackupCancelled("The backup was stopped.")
    if forget.returncode != 0 or forget.timed_out or forget.missing:
        reason = _map_failure(forget, destination=destination)
        cleanup_error = (
            "The backup was made, but old backups could not be cleaned up. " + reason
        )
        dest_state["cleanup_error"] = cleanup_error
        dest_state["cleanup_error_at"] = _now_iso(now)
        return cleanup_error
    dest_state["cleanup_error"] = None
    dest_state["cleanup_error_at"] = None
    return None


def _backup_one(
    settings,
    destination: dict,
    state: dict,
    staging: dict,
    *,
    cancel_token: CancelToken | None,
    now: datetime | None = None,
) -> dict:
    dest_id = str(destination["id"])
    dest_state = destination_state(state, dest_id)
    manifest = staging["manifest"]
    fingerprint = staging["fingerprint"]
    config = load_config(settings.data_dir)
    install_id = config["install_id"]  # type: ignore[index]
    schedule = config["schedule"]  # type: ignore[index]

    unlock = _run_restic(
        settings,
        destination,
        ["unlock"],
        timeout=PROBE_TIMEOUT_SECONDS,
        cancel_token=cancel_token,
    )
    _raise_for_result(unlock, destination=destination)

    if (
        dest_state.get("fingerprint") == fingerprint
        and dest_state.get("snapshot_id")
        and _snapshot_exists(
            settings, destination, str(dest_state["snapshot_id"]), cancel_token=cancel_token
        )
    ):
        now_iso = _now_iso(now)
        dest_state["last_success_at"] = now_iso
        dest_state["backup_error"] = None
        dest_state["backup_error_at"] = None
        dest_state["failure_count"] = 0
        dest_state["next_retry_at"] = None
        cleanup_error: str | None = None
        if dest_state.get("cleanup_error"):
            cleanup_error = _apply_retention(
                settings,
                destination,
                dest_state,
                install_id=install_id,
                schedule=schedule,
                now=now,
                cancel_token=cancel_token,
            )
        return {
            "ok": True,
            "changed": False,
            "skipped": True,
            "cleanup_error": cleanup_error,
            "error": cleanup_error,
        }

    tags = [
        "--tag",
        "kindesk",
        "--tag",
        f"vault-{install_id}",
        "--tag",
        f"members-{manifest['members']}",
        "--tag",
        f"documents-{manifest['documents']}",
    ]
    backup = _run_restic(
        settings,
        destination,
        [
            "backup",
            "--json",
            "--quiet",
            "--ignore-ctime",
            "--host",
            "kindesk",
            *tags,
            ".",
        ],
        timeout=LONG_TIMEOUT_SECONDS,
        cwd=staging["path"],
        cancel_token=cancel_token,
    )
    _raise_for_result(backup, destination=destination)
    if backup.returncode != 0:
        raise ResticCommandError(_map_failure(backup, destination=destination), backup)
    snapshot_id = _parse_backup_snapshot_id(backup.stdout)
    if not snapshot_id:
        raise BackupError("The backup did not report a backup ID.")

    now_iso = _now_iso(now)
    dest_state["last_backup_at"] = now_iso
    dest_state["last_success_at"] = now_iso
    dest_state["fingerprint"] = fingerprint
    dest_state["snapshot_id"] = snapshot_id
    dest_state["backup_error"] = None
    dest_state["backup_error_at"] = None
    dest_state["failure_count"] = 0
    dest_state["next_retry_at"] = None

    cleanup_error = _apply_retention(
        settings,
        destination,
        dest_state,
        install_id=install_id,
        schedule=schedule,
        now=now,
        cancel_token=cancel_token,
    )

    return {
        "ok": True,
        "changed": True,
        "skipped": False,
        "snapshot_id": snapshot_id,
        "cleanup_error": cleanup_error,
        "error": cleanup_error,
    }


def send_heartbeat(
    url: str | None, cancel_token: CancelToken | None = None
) -> None:
    """Call the heartbeat URL with httpx, never logging the URL."""
    if not url or (cancel_token is not None and cancel_token.is_set()):
        return

    def do_request() -> None:
        if cancel_token is not None and cancel_token.is_set():
            return
        import httpx

        httpx_logger = logging.getLogger("httpx")
        httpcore_logger = logging.getLogger("httpcore")
        old_httpx = httpx_logger.level
        old_httpcore = httpcore_logger.level
        httpx_logger.setLevel(logging.WARNING)
        httpcore_logger.setLevel(logging.WARNING)
        try:
            with httpx.Client(
                timeout=_HEARTBEAT_TIMEOUT_SECONDS, follow_redirects=False
            ) as client:
                client.get(url, follow_redirects=False)
        except Exception:
            pass
        finally:
            httpx_logger.setLevel(old_httpx)
            httpcore_logger.setLevel(old_httpcore)

    if cancel_token is None:
        do_request()
        return
    import threading

    worker = threading.Thread(target=do_request, daemon=True)
    worker.start()
    while worker.is_alive():
        if cancel_token.is_set():
            return
        worker.join(0.05)


def _record_failure(
    state: dict, destination: dict, message: str, now: datetime | None = None
) -> None:
    dest_state = destination_state(state, str(destination["id"]))
    count = int(dest_state.get("failure_count") or 0) + 1
    dest_state["failure_count"] = count
    if count == 1:
        minutes = 15
    elif count == 2:
        minutes = 30
    else:
        minutes = 60
    dest_state["backup_error"] = message
    dest_state["backup_error_at"] = _now_iso(now)
    dest_state["next_retry_at"] = _future_iso(minutes, now)


def _merge_state_updates(settings, updates: dict[str, dict]) -> None:
    """Merge per-destination state under the in-process lock.

    A destination deleted while a pass was running must not reappear in state.
    """
    with data_lock():
        latest = load_state(settings.data_dir)
        config = load_config(settings.data_dir)
        valid_ids = {
            str(dest.get("id"))
            for dest in (config.get("destinations", []) if config else [])
        }
        for dest_id, dest_state in updates.items():
            if dest_id in valid_ids:
                latest.setdefault("destinations", {})[dest_id] = dict(dest_state)
            else:
                latest.setdefault("destinations", {}).pop(dest_id, None)
        save_state(settings.data_dir, latest)


def run_backup_pass(
    settings,
    destination_ids: list[str] | None = None,
    *,
    cancel_token: CancelToken | None = None,
    now: datetime | None = None,
    progress: Callable[[str], None] | None = None,
) -> list[dict]:
    """Back up the selected (or all enabled) destinations from one staging build."""
    config = load_config(settings.data_dir)
    if config is None:
        raise BackupError("Backup is not set up yet.")
    if key_status(settings.data_dir, config) != "ready":
        raise BackupError("Set up and confirm the recovery key first.")
    get_restic_password(settings.data_dir)

    all_destinations = list(config.get("destinations", []))
    if destination_ids is None:
        selected = [dest for dest in all_destinations if dest.get("enabled")]
    else:
        wanted = set(destination_ids)
        selected = [dest for dest in all_destinations if dest.get("id") in wanted]
        missing = wanted - {str(dest.get("id")) for dest in selected}
        if missing:
            raise BackupError("That backup destination was not found.")
    if not selected:
        return []

    results: list[dict] = []
    with RunLock(settings.data_dir):
        state = load_state(settings.data_dir)
        try:
            staging = build_staging(settings, cancel_token=cancel_token)
        except BackupCancelled:
            raise
        except BackupError as exc:
            updates: dict[str, dict] = {}
            for destination in selected:
                _record_failure(state, destination, str(exc), now)
                updates[str(destination["id"])] = dict(
                    state["destinations"][str(destination["id"])]
                )
                results.append(
                    {
                        "destination_id": str(destination["id"]),
                        "ok": False,
                        "changed": False,
                        "skipped": False,
                        "error": str(exc),
                    }
                )
            _merge_state_updates(settings, updates)
            return results
        except Exception:  # noqa: BLE001
            _LOGGER.error("backup staging failed unexpectedly")
            message = "The backup could not be prepared."
            updates = {}
            for destination in selected:
                _record_failure(state, destination, message, now)
                updates[str(destination["id"])] = dict(
                    state["destinations"][str(destination["id"])]
                )
                results.append(
                    {
                        "destination_id": str(destination["id"]),
                        "ok": False,
                        "changed": False,
                        "skipped": False,
                        "error": message,
                    }
                )
            _merge_state_updates(settings, updates)
            return results
        try:
            for destination in selected:
                if cancel_token is not None and cancel_token.is_set():
                    raise BackupCancelled("The backup was stopped.")
                dest_id = str(destination["id"])
                if progress is not None:
                    progress(dest_id)
                try:
                    _ensure_local_path_outside_vault(settings, destination)
                    result = _backup_one(
                        settings,
                        destination,
                        state,
                        staging,
                        cancel_token=cancel_token,
                        now=now,
                    )
                    dest_state = state.get("destinations", {}).get(dest_id) or {}
                    _merge_state_updates(settings, {dest_id: dest_state})
                    if result.get("ok") and not (
                        cancel_token is not None and cancel_token.is_set()
                    ):
                        send_heartbeat(
                            destination.get("heartbeat_url"), cancel_token
                        )
                    result["destination_id"] = dest_id
                    results.append(result)
                except BackupCancelled:
                    raise
                except BackupError as exc:
                    _record_failure(state, destination, str(exc), now)
                    _merge_state_updates(
                        settings,
                        {dest_id: dict(state["destinations"][dest_id])},
                    )
                    results.append(
                        {
                            "destination_id": dest_id,
                            "ok": False,
                            "changed": False,
                            "skipped": False,
                            "error": str(exc),
                        }
                    )
                except Exception:  # noqa: BLE001 — one destination never stops others
                    _LOGGER.error("backup failed unexpectedly")
                    message = "The backup failed."
                    _record_failure(state, destination, message, now)
                    _merge_state_updates(
                        settings,
                        {dest_id: dict(state["destinations"][dest_id])},
                    )
                    results.append(
                        {
                            "destination_id": dest_id,
                            "ok": False,
                            "changed": False,
                            "skipped": False,
                            "error": message,
                        }
                    )
        finally:
            cleanup_staging(settings)
    return results


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def _pick_latest_own_snapshot(
    snapshots: list[dict], install_id: str
) -> dict | None:
    tag = f"vault-{install_id}"
    own = [snap for snap in snapshots if tag in _snapshot_tags(snap)]
    if not own:
        return None

    def sort_key(snap: dict) -> tuple:
        value = str(snap.get("time") or "")
        return (value, str(snap.get("id") or ""))

    return sorted(own, key=sort_key)[-1]


def _check_one(
    settings,
    destination: dict,
    state: dict,
    *,
    cancel_token: CancelToken | None,
    now: datetime | None = None,
) -> dict:
    config = load_config(settings.data_dir)
    install_id = config["install_id"]  # type: ignore[index]
    dest_state = destination_state(state, str(destination["id"]))
    subset = dest_state.get("check_subset")
    if (
        isinstance(subset, bool)
        or not isinstance(subset, int)
        or not 1 <= subset <= 12
    ):
        subset = 1

    unlock = _run_restic(
        settings,
        destination,
        ["unlock"],
        timeout=PROBE_TIMEOUT_SECONDS,
        cancel_token=cancel_token,
    )
    _raise_for_result(unlock, destination=destination)
    check = _run_restic(
        settings,
        destination,
        ["check", f"--read-data-subset={subset}/12"],
        timeout=LONG_TIMEOUT_SECONDS,
        cancel_token=cancel_token,
    )
    _raise_for_result(check, destination=destination)
    if check.returncode != 0:
        raise ResticCommandError(_map_failure(check, destination=destination), check)

    snapshots = fetch_snapshots(settings, destination, cancel_token=cancel_token)
    latest = _pick_latest_own_snapshot(snapshots, install_id)
    if latest is None:
        raise BackupError("No backup was found to check.")
    sid = str(latest.get("id"))

    manifest_dump = _run_restic(
        settings,
        destination,
        ["dump", sid, "/manifest.json"],
        timeout=LONG_TIMEOUT_SECONDS,
        cancel_token=cancel_token,
    )
    _raise_for_result(manifest_dump, destination=destination)
    try:
        manifest = json.loads(manifest_dump.stdout.decode("utf-8"))
        if not isinstance(manifest, dict) or manifest.get("format") != 1:
            raise ValueError
        db_info = manifest.get("db")
        if not isinstance(db_info, dict):
            raise ValueError
        expected_sha = str(db_info.get("sha256") or "")
        expected_size = int(db_info.get("size"))
    except (ValueError, TypeError, UnicodeDecodeError):
        raise BackupError("The backup is damaged.") from None

    ensure_backup_dir(settings.data_dir)
    fd, temp_name = tempfile.mkstemp(
        dir=str(backup_dir(settings.data_dir)), prefix=".check-", suffix=".db"
    )
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        os.chmod(temp_path, 0o600)
        dump = _run_restic(
            settings,
            destination,
            ["dump", sid, "/kindesk.db"],
            timeout=LONG_TIMEOUT_SECONDS,
            cancel_token=cancel_token,
            stdout_path=temp_path,
        )
        _raise_for_result(dump, destination=destination)
        _verify_db_file(temp_path, expected_sha, expected_size, cancel_token=cancel_token)
    finally:
        try:
            temp_path.unlink()
        except OSError:
            pass

    now_iso = _now_iso(now)
    dest_state["last_verified_at"] = now_iso
    dest_state["check_error"] = None
    dest_state["check_error_at"] = None
    dest_state["next_check_at"] = (_to_utc(now) + timedelta(days=7)).isoformat()
    dest_state["check_subset"] = 1 if subset == 12 else subset + 1
    return {"ok": True, "verified_at": now_iso, "snapshot_id": sid, "error": None}


def run_check_pass(
    settings,
    destination_id: str,
    *,
    cancel_token: CancelToken | None = None,
    now: datetime | None = None,
) -> dict:
    config = load_config(settings.data_dir)
    if config is None:
        raise BackupError("Backup is not set up yet.")
    if key_status(settings.data_dir, config) != "ready":
        raise BackupError("Set up and confirm the recovery key first.")
    destination = next(
        (d for d in config.get("destinations", []) if d.get("id") == destination_id),
        None,
    )
    if destination is None:
        raise BackupError("That backup destination was not found.")
    with RunLock(settings.data_dir):
        state = load_state(settings.data_dir)
        try:
            _ensure_local_path_outside_vault(settings, destination)
            result = _check_one(
                settings, destination, state, cancel_token=cancel_token, now=now
            )
            dest_state = state.get("destinations", {}).get(destination_id) or {}
            _merge_state_updates(settings, {destination_id: dest_state})
            result["destination_id"] = destination_id
            return result
        except BackupCancelled:
            raise
        except BackupError as exc:
            dest_state = destination_state(state, destination_id)
            transient = isinstance(exc, ResticCommandError) and exc.code in (
                "unreachable",
                "locked",
                "missing",
            )
            if transient:
                dest_state["next_check_at"] = (
                    _to_utc(now) + timedelta(hours=6)
                ).isoformat()
            else:
                dest_state["check_error"] = str(exc)
                dest_state["check_error_at"] = _now_iso(now)
                dest_state["next_check_at"] = (
                    _to_utc(now) + timedelta(days=1)
                ).isoformat()
            _merge_state_updates(settings, {destination_id: dict(dest_state)})
            return {
                "destination_id": destination_id,
                "ok": False,
                "verified_at": None,
                "transient": transient,
                "error": str(exc),
            }
        except Exception:  # noqa: BLE001
            _LOGGER.error("backup check failed unexpectedly")
            dest_state = destination_state(state, destination_id)
            message = "The backup check failed."
            dest_state["check_error"] = message
            dest_state["check_error_at"] = _now_iso(now)
            dest_state["next_check_at"] = (
                _to_utc(now) + timedelta(days=1)
            ).isoformat()
            _merge_state_updates(settings, {destination_id: dict(dest_state)})
            return {
                "destination_id": destination_id,
                "ok": False,
                "verified_at": None,
                "transient": False,
                "error": message,
            }
