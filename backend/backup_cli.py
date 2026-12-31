"""Command-line backup tools: ``python -m backend.backup_cli ...``.

Restore is CLI-only because the vault database cannot be swapped under a running
server. The exclusive engine lock is used for an in-place restore.
"""
from __future__ import annotations

import argparse
import os
import secrets
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import backup_config as cfg
from . import backup_engine as engine
from . import backup_swap as swap
from .config import Settings


def _error(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


def _get_settings() -> Settings:
    return Settings()


def _ready_config(settings: Settings) -> dict:
    config = cfg.load_config(settings.data_dir)
    if config is None:
        raise cfg.BackupError("Backup is not set up yet.")
    if cfg.key_status(settings.data_dir, config) != "ready":
        raise cfg.BackupError("Set up and confirm the recovery key first.")
    return config


def _find_destination(config: dict, name: str) -> dict:
    destinations = config.get("destinations", [])
    matches = [
        dest
        for dest in destinations
        if dest.get("name") == name or dest.get("id") == name
    ]
    if not matches:
        folded = name.casefold()
        matches = [
            dest
            for dest in destinations
            if str(dest.get("name", "")).strip().casefold() == folded
        ]
    if not matches:
        raise cfg.BackupError("That backup destination was not found.")
    if len(matches) > 1:
        raise cfg.BackupError("More than one backup destination has that name.")
    return matches[0]


def _cmd_status(settings: Settings) -> int:
    try:
        config = cfg.load_config(settings.data_dir)
        state = cfg.load_state(settings.data_dir)
        if config is None:
            schedule = dict(cfg.DEFAULT_SCHEDULE)
            destinations: list[dict] = []
        else:
            schedule = config["schedule"]
            destinations = config.get("destinations", [])
        status_key = cfg.key_status(settings.data_dir, config)
        restic = engine.restic_version(settings)
        rclone = engine.rclone_version(settings)
        print(f"Recovery key: {status_key}")
        print(
            "Schedule: "
            + (
                f"{schedule['frequency']} at {schedule['time']}"
                if schedule.get("enabled")
                else "off"
            )
        )
        print(f"Restic: {restic or 'not found'}")
        print(f"Rclone: {rclone or 'not found'}")
        if not destinations:
            print("Destinations: none")
        else:
            print("Destinations:")
            for dest in destinations:
                dest_state = state.get("destinations", {}).get(dest.get("id"), {})
                last = dest_state.get("last_backup_at") or "never"
                err = (
                    dest_state.get("backup_error")
                    or dest_state.get("check_error")
                    or dest_state.get("cleanup_error")
                )
                enabled = "enabled" if dest.get("enabled") else "paused"
                line = (
                    f"  - {dest.get('name')} [{dest.get('kind')}] "
                    f"{cfg.display_location(dest)} ({enabled}), last backup: {last}"
                )
                if err:
                    line += f", error: {err}"
                print(line)
        return 0
    except cfg.BackupError as exc:
        return _error(str(exc))


def _cmd_show_key(settings: Settings) -> int:
    try:
        key = cfg.read_recovery_key(settings.data_dir)
    except cfg.BackupError as exc:
        return _error(str(exc))
    if key is None:
        return _error("No recovery key has been set up yet.")
    print(key)
    return 0


def _cmd_run(settings: Settings, args: argparse.Namespace) -> int:
    try:
        config = _ready_config(settings)
        destination_ids = None
        if args.destination:
            destination_ids = [str(_find_destination(config, args.destination)["id"])]
        results = engine.run_backup_pass(settings, destination_ids)
    except cfg.BackupError as exc:
        return _error(str(exc))
    failed = False
    if not results:
        print("No enabled destinations to back up.")
        return 0
    for result in results:
        if result.get("ok"):
            if result.get("changed"):
                print(
                    f"{result['destination_id']}: backup made"
                    + (
                        f" ({result['error']})"
                        if result.get("error")
                        else ""
                    )
                )
            else:
                print(f"{result['destination_id']}: unchanged, checked")
        else:
            failed = True
            print(f"{result['destination_id']}: failed: {result.get('error')}")
    return 1 if failed else 0


def _cmd_list(settings: Settings, args: argparse.Namespace) -> int:
    try:
        config = _ready_config(settings)
        destination = _find_destination(config, args.destination)
        snapshots = engine.fetch_snapshots(settings, destination)
    except cfg.BackupError as exc:
        return _error(str(exc))
    if not snapshots:
        print("No backups.")
        return 0
    own = f"vault-{config['install_id']}"
    snapshots.sort(
        key=lambda snap: (str(snap.get("time") or ""), str(snap.get("id") or "")),
        reverse=True,
    )
    for snap in snapshots:
        tags = snap.get("tags") if isinstance(snap.get("tags"), list) else []
        marker = "this vault" if own in [str(tag) for tag in tags] else "other vault"
        print(f"{snap.get('id')}  {snap.get('time')}  {marker}")
    return 0


def _cmd_check(settings: Settings, args: argparse.Namespace) -> int:
    try:
        config = _ready_config(settings)
        destination = _find_destination(config, args.destination)
        result = engine.run_check_pass(settings, str(destination["id"]))
    except cfg.BackupError as exc:
        return _error(str(exc))
    if result.get("ok"):
        print(f"Backup check passed (verified {result.get('verified_at')}).")
        return 0
    return _error(f"Backup check failed: {result.get('error')}")


def _print_snapshot_choices(config: dict, snapshots: list[dict]) -> None:
    own = f"vault-{config['install_id']}"
    ordered = sorted(
        snapshots,
        key=lambda snap: (str(snap.get("time") or ""), str(snap.get("id") or "")),
        reverse=True,
    )
    for snap in ordered:
        tags = snap.get("tags") if isinstance(snap.get("tags"), list) else []
        tag_strs = [str(tag) for tag in tags]
        vault_tags = [tag for tag in tag_strs if tag.startswith("vault-")]
        label = "this vault" if own in vault_tags else (vault_tags[0] if vault_tags else "unknown")
        print(f"  {snap.get('id')}  {snap.get('time')}  {label}", file=sys.stderr)


def _cmd_restore(settings: Settings, args: argparse.Namespace) -> int:
    try:
        config = _ready_config(settings)
        destination = _find_destination(config, args.destination)
        snapshot = engine.select_snapshot(settings, destination, args.snapshot)
    except engine.MultipleInstallsError as exc:
        print(str(exc), file=sys.stderr)
        print("Backups in this backup destination:", file=sys.stderr)
        _print_snapshot_choices(config, exc.snapshots)
        return 1
    except cfg.BackupError as exc:
        return _error(str(exc))

    snapshot_id = str(snapshot.get("id"))
    target_text = f" into {args.target}" if args.target else ""
    if not args.yes:
        prompt = (
            f"Restore backup {snapshot_id} from {destination.get('name')}{target_text}? "
            "Type yes to continue: "
        )
        try:
            answer = input(prompt)
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("yes", "y"):
            print("Restore cancelled.")
            return 1

    if args.target:
        target = Path(args.target)
        try:
            engine.restore_to_new_directory(
                settings, destination, snapshot_id, target
            )
        except cfg.BackupError as exc:
            return _error(str(exc))
        print(f"Restored backup {snapshot_id} to {target}.")
        return 0

    data_dir = Path(settings.data_dir)
    lock_fd = None
    try:
        lock_fd = engine.acquire_engine_lock(
            data_dir,
            shared=False,
            busy_message="Stop KinDesk first before restoring the vault.",
        )
    except cfg.BackupBusyError as exc:
        return _error(str(exc))
    run_lock = engine.RunLock(data_dir)
    try:
        run_lock.__enter__()
    except cfg.BackupBusyError as exc:
        engine.release_engine_lock(lock_fd)
        return _error(str(exc))
    except cfg.BackupError as exc:
        engine.release_engine_lock(lock_fd)
        return _error(str(exc))

    restore_root = data_dir / f".restore-{secrets.token_hex(8)}"
    try:
        with cfg.data_lock():
            try:
                old_marker = swap.load_restore_marker(data_dir)
            except cfg.BackupError:
                old_marker = None
            old_prepared = (
                old_marker.get("prepared_name")
                if old_marker is not None
                and isinstance(old_marker.get("prepared_name"), str)
                else None
            )
        if (
            old_marker is not None
            and old_marker.get("state") == swap.STATE_SWAPPING
        ):
            try:
                swap.recover_swap_journal(data_dir, old_marker)
            except swap.RestoreRecoveryError:
                pass
        os.makedirs(data_dir, mode=0o700, exist_ok=True)
        os.mkdir(restore_root, 0o700)
        os.chmod(restore_root, 0o700)
        try:
            engine.restore_into_directory(
                settings, destination, snapshot_id, restore_root
            )
        except cfg.BackupError as exc:
            return _error(str(exc))
        except OSError:
            return _error("The backup could not be extracted.")

        created = swap._parse_utc(snapshot.get("time"))
        marker = {
            "destination_name": str(destination.get("name") or ""),
            "snapshot_id": snapshot_id,
            "backup_created_at": created.isoformat() if created else None,
            "members": None,
            "documents": None,
            "created_at": swap._iso_utc(),
        }
        try:
            before_dir = swap.apply_prepared(data_dir, restore_root, marker)
        except cfg.BackupError as exc:
            return _error(str(exc))
        if before_dir is None:
            return _error(
                "The restore could not be completed; the previous data was kept."
            )
        with cfg.data_lock():
            try:
                current_marker = swap.load_restore_marker(data_dir)
            except cfg.BackupError:
                current_marker = None
        if current_marker is None:
            if old_prepared and old_prepared != restore_root.name:
                swap._remove_prepared_if_safe(data_dir, old_prepared)
            swap.cleanup_temp_prepared(data_dir)
        print("Restore complete.")
        print(
            f"The previous vault data is in {before_dir} and can be deleted later."
        )
        return 0
    finally:
        try:
            referenced = None
            with cfg.data_lock():
                try:
                    marker_after = swap.load_restore_marker(data_dir)
                    if marker_after is not None:
                        referenced = marker_after.get("prepared_name")
                except cfg.BackupError:
                    pass
            if (
                os.path.lexists(restore_root)
                and restore_root.name != referenced
            ):
                shutil.rmtree(restore_root)
        except OSError:
            pass
        run_lock.__exit__(None, None, None)
        engine.release_engine_lock(lock_fd)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m backend.backup_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--destination")
    list_parser = sub.add_parser("list")
    list_parser.add_argument("--destination", required=True)
    check_parser = sub.add_parser("check")
    check_parser.add_argument("--destination", required=True)
    sub.add_parser("show-key")
    restore_parser = sub.add_parser("restore")
    restore_parser.add_argument("--destination", required=True)
    restore_parser.add_argument("--snapshot")
    restore_parser.add_argument("--target")
    restore_parser.add_argument("--yes", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    settings = _get_settings()
    if settings.logos_mode:
        return _error("Backup commands are not available in Logos/Basecamp mode.")
    if args.command == "status":
        return _cmd_status(settings)
    if args.command == "show-key":
        return _cmd_show_key(settings)
    if args.command == "run":
        return _cmd_run(settings, args)
    if args.command == "list":
        return _cmd_list(settings, args)
    if args.command == "check":
        return _cmd_check(settings, args)
    if args.command == "restore":
        return _cmd_restore(settings, args)
    return 2


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
