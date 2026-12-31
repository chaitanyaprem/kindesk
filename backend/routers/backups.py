"""HTTP API for configurable backups (self-hosted browser mode only)."""
from __future__ import annotations

import asyncio
import shlex
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .. import backup_config as cfg
from .. import backup_engine as engine
from .. import backup_restore as restore
from .. import backup_swap as swap
from .. import restart
from ..auth import require_auth
from .auth import check_passphrase_with_backoff
from ..backup_scheduler import (
    compute_attention,
    destination_overdue,
    latest_slot_at_or_before,
    next_slot,
    system_clock,
)

router = APIRouter(prefix="/api/backups", tags=["backups"])


class KeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recovery_key: str | None = None


class ConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    last_group: str


class ScheduleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    frequency: str
    time: str
    weekday: int
    keep_daily: int
    keep_weekly: int
    keep_monthly: int
    alert_after_days: int


class TargetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    kind: str
    path: str | None = None
    host: str | None = None
    user: str | None = None
    port: int | None = None
    endpoint: str | None = None
    bucket: str | None = None
    prefix: str | None = None
    region: str | None = None
    access_key: str | None = None
    secret_key: str | None = None
    remote: str | None = None
    heartbeat_url: str | None = None


class PatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    enabled: bool | None = None
    heartbeat_url: str | None = None
    access_key: str | None = None
    secret_key: str | None = None


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    destination_id: str | None = None


class RestorePrepareBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    destination_id: str
    snapshot_id: str
    passphrase: str | None = None


class RestorePassphraseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passphrase: str | None = None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _latest_error(dest_state: dict) -> tuple[str | None, str | None]:
    candidates: list[tuple[datetime, str, str | None]] = []
    for err_key, at_key in (
        ("backup_error", "backup_error_at"),
        ("check_error", "check_error_at"),
        ("cleanup_error", "cleanup_error_at"),
    ):
        message = dest_state.get(err_key)
        if not isinstance(message, str) or not message:
            continue
        at_raw = dest_state.get(at_key)
        parsed = _parse_iso(at_raw) or datetime.min.replace(tzinfo=timezone.utc)
        candidates.append((parsed, message, at_raw if isinstance(at_raw, str) else None))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: item[0])
    _, message, at_raw = candidates[-1]
    return message, at_raw


def _next_run_at(
    destination: dict,
    dest_state: dict,
    schedule: dict,
    now_local: datetime,
    *,
    key_ready: bool,
) -> str | None:
    if not destination.get("enabled") or not key_ready or not schedule.get("enabled"):
        return None
    now_utc = now_local.astimezone(timezone.utc)
    retry = _parse_iso(dest_state.get("next_retry_at"))
    if int(dest_state.get("failure_count") or 0) > 0 and retry is not None:
        if retry > now_utc:
            return _iso_utc(retry)
        return _iso_utc(now_utc)
    last_success = _parse_iso(dest_state.get("last_success_at"))
    if last_success is None:
        return _iso_utc(now_utc)
    latest = latest_slot_at_or_before(schedule, now_local)
    if last_success < latest.astimezone(timezone.utc):
        return _iso_utc(now_utc)
    return _iso_utc(next_slot(schedule, now_local))


def _destination_payload(
    destination: dict,
    dest_state: dict,
    schedule: dict,
    now_local: datetime,
    *,
    key_ready: bool,
) -> dict:
    overdue = destination_overdue(
        destination, dest_state, schedule, now_local, key_ready=key_ready
    )
    last_error, last_error_at = _latest_error(dest_state)
    last_success = dest_state.get("last_success_at")
    if not destination.get("enabled"):
        status = "paused"
    elif overdue:
        status = "overdue"
    elif last_error is not None:
        status = "failed"
    elif last_success:
        status = "ok"
    else:
        status = "never"
    return {
        "id": destination["id"],
        "name": destination["name"],
        "kind": destination["kind"],
        "enabled": bool(destination.get("enabled")),
        "location": cfg.display_location(destination),
        "has_heartbeat": bool(destination.get("heartbeat_url")),
        "status": status,
        "last_checked_at": dest_state.get("last_success_at"),
        "last_backup_at": dest_state.get("last_backup_at"),
        "last_verified_at": dest_state.get("last_verified_at"),
        "last_error": last_error,
        "last_error_at": last_error_at,
        "next_run_at": _next_run_at(
            destination, dest_state, schedule, now_local, key_ready=key_ready
        ),
    }


def _rclone_command(settings) -> str:
    config_path = cfg.rclone_config_path(settings)
    return f"rclone config --config {shlex.quote(str(config_path))}"


def _restore_status(settings, scheduler=None) -> dict:
    data_dir = settings.data_dir
    preparing_info = None
    prep_error = None
    if scheduler is not None:
        preparing_info, prep_error = scheduler.restore_memory()
    marker = None
    marker_error = None
    try:
        marker = swap.load_restore_marker(data_dir)
    except cfg.BackupError as exc:
        marker_error = str(exc)
    state = "none"
    destination_name = None
    snapshot_id = None
    backup_created_at = None
    members = None
    documents = None
    error = marker_error or prep_error
    if preparing_info is not None:
        state = "preparing"
        destination_name = preparing_info.get("destination_name")
        snapshot_id = preparing_info.get("snapshot_id")
        backup_created_at = preparing_info.get("backup_created_at")
        members = preparing_info.get("members")
        documents = preparing_info.get("documents")
        error = None
    elif marker is not None:
        raw_state = marker.get("state")
        state = "ready" if raw_state == "ready" else "restarting"
        destination_name = marker.get("destination_name")
        snapshot_id = marker.get("snapshot_id")
        backup_created_at = marker.get("backup_created_at")
        members = marker.get("members")
        documents = marker.get("documents")
        error = None
    last_result = None
    try:
        last_result = swap.load_last_result(data_dir)
    except cfg.BackupError:
        last_result = None
    return {
        "state": state,
        "destination_name": destination_name,
        "snapshot_id": snapshot_id,
        "backup_created_at": backup_created_at,
        "members": members,
        "documents": documents,
        "error": error,
        "can_restart": restart.can_restart(),
        "last_result": last_result,
        "previous_copies": swap.previous_copies(data_dir),
    }

def _build_status(request: Request) -> dict:
    settings = request.app.state.settings
    data_dir = settings.data_dir
    config = cfg.load_config(data_dir)
    state = cfg.load_state(data_dir)
    if config is None:
        schedule = dict(cfg.DEFAULT_SCHEDULE)
        destinations: list[dict] = []
    else:
        schedule = config["schedule"]
        destinations = config.get("destinations", [])
    status_key = cfg.key_status(data_dir, config)
    key_ready = status_key == "ready"
    now_local = system_clock()
    destinations_payload = [
        _destination_payload(
            destination,
            state.get("destinations", {}).get(destination["id"]) or {},
            schedule,
            now_local,
            key_ready=key_ready,
        )
        for destination in destinations
    ]
    scheduler = getattr(request.app.state, "backup_scheduler", None)
    running = scheduler.running if scheduler is not None else None
    attention = compute_attention(config, state, now_local, key_ready=key_ready)
    return {
        "tools": {
            "restic": engine.restic_version(settings),
            "rclone": engine.rclone_version(settings),
        },
        "key": status_key,
        "schedule": schedule,
        "destinations": destinations_payload,
        "running": running,
        "attention": attention,
        "rclone_config_command": _rclone_command(settings),
        "restore": _restore_status(settings, scheduler),
        "passphrase_required": not settings.auth_disabled,
    }


def _status_response(request: Request) -> dict:
    try:
        return _build_status(request)
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except cfg.BackupError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except OSError:
        raise HTTPException(
            status_code=500, detail="The backup status could not be read."
        ) from None


def _load_config(request: Request):
    settings = request.app.state.settings
    try:
        return settings, cfg.load_config(settings.data_dir)
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None


def _destination_by_id(config: dict, destination_id: str) -> dict | None:
    return next(
        (
            dest
            for dest in config.get("destinations", [])
            if str(dest.get("id")) == destination_id
        ),
        None,
    )


def _restore_blocks_backup(settings, scheduler) -> None:
    if scheduler is not None and scheduler.restore_preparing:
        raise HTTPException(
            status_code=409, detail="A restore is waiting to finish."
        )
    try:
        with cfg.data_lock():
            marker = swap.load_restore_marker(settings.data_dir)
    except cfg.BackupError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    if marker is not None and marker.get("state") in (
        swap.STATE_CONFIRMED,
        swap.STATE_SWAPPING,
    ):
        raise HTTPException(
            status_code=409, detail="A restore is waiting to finish."
        )


def _wake_scheduler(request: Request) -> None:
    scheduler = getattr(request.app.state, "backup_scheduler", None)
    if scheduler is not None:
        scheduler.wake()


def _parse_iso_time(value: object) -> str:
    parsed = _parse_iso(value)
    if parsed is None:
        return str(value or "")
    return _iso_utc(parsed)


@router.get("", dependencies=[Depends(require_auth)])
async def get_backups(request: Request) -> dict:
    return await asyncio.to_thread(_status_response, request)


@router.post("/key", dependencies=[Depends(require_auth)])
async def post_key(request: Request, body: KeyBody | None = None) -> dict:
    settings = request.app.state.settings
    try:
        if body is not None and "recovery_key" in body.model_fields_set:
            raw_key = body.recovery_key
            if not isinstance(raw_key, str) or raw_key == "":
                raise HTTPException(
                    status_code=400, detail="That recovery key is not valid."
                )
            try:
                cfg.import_recovery_key(settings.data_dir, raw_key)
            except ValueError:
                raise HTTPException(
                    status_code=400, detail="That recovery key is not valid."
                ) from None
            _wake_scheduler(request)
            return {"recovery_key": None}
        key = cfg.set_generated_key(settings.data_dir)
        _wake_scheduler(request)
        return {"recovery_key": key}
    except cfg.KeyAlreadyReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except cfg.KeyRequiredError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None


@router.post("/key/confirm", dependencies=[Depends(require_auth)])
async def post_key_confirm(request: Request, body: ConfirmBody) -> dict:
    settings = request.app.state.settings
    try:
        matched = cfg.confirm_recovery_key(settings.data_dir, body.last_group)
    except cfg.KeyNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    if not matched:
        raise HTTPException(
            status_code=400,
            detail="That does not match the last group of your recovery key.",
        )
    _wake_scheduler(request)
    return await asyncio.to_thread(_status_response, request)


@router.put("/schedule", dependencies=[Depends(require_auth)])
async def put_schedule(request: Request, body: ScheduleBody) -> dict:
    settings = request.app.state.settings
    try:
        schedule = cfg.validate_schedule(body.model_dump())
        with cfg.data_lock():
            config = cfg.ensure_config(settings.data_dir)
            config["schedule"] = schedule
            cfg.save_config(settings.data_dir, config)
    except cfg.BackupValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    _wake_scheduler(request)
    return await asyncio.to_thread(_status_response, request)


@router.get("/rclone-remotes", dependencies=[Depends(require_auth)])
async def get_rclone_remotes(request: Request) -> dict:
    settings = request.app.state.settings
    try:
        remotes = await asyncio.to_thread(engine.list_rclone_remotes, settings)
    except engine.BackupToolMissing:
        remotes = []
    except engine.BackupCancelled as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except cfg.BackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"remotes": remotes}


def _name_conflict(
    destinations: list[dict], name: str, ignore_id: str | None = None
) -> bool:
    folded = name.strip().casefold()
    return any(
        dest.get("id") != ignore_id
        and str(dest.get("name", "")).strip().casefold() == folded
        for dest in destinations
    )


@router.post("/destinations", status_code=201, dependencies=[Depends(require_auth)])
async def post_destination(request: Request, body: TargetInput) -> dict:
    settings = request.app.state.settings
    try:
        with cfg.data_lock():
            config = cfg.load_config(settings.data_dir)
            if config is None or cfg.key_status(settings.data_dir, config) != "ready":
                raise HTTPException(
                    status_code=409, detail="Set up and confirm the recovery key first."
                )
            record = cfg.new_destination_record(settings.data_dir, body.model_dump())
            existing_destinations = config.get("destinations", [])
            for existing in existing_destinations:
                if cfg.location_key(existing) == cfg.location_key(record):
                    raise HTTPException(
                        status_code=400,
                        detail="Another destination already uses that location.",
                    )
            if _name_conflict(existing_destinations, record["name"]):
                raise HTTPException(
                    status_code=400,
                    detail="Another destination already uses that name.",
                )
    except cfg.BackupValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None

    try:
        await asyncio.to_thread(engine.add_destination, settings, record)
    except cfg.BackupBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except cfg.BackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    try:
        with cfg.data_lock():
            config = cfg.load_config(settings.data_dir)
            if config is None:
                raise HTTPException(
                    status_code=500, detail="The backup settings file is missing."
                )
            current_destinations = config.get("destinations", [])
            for existing in current_destinations:
                if cfg.location_key(existing) == cfg.location_key(record):
                    raise HTTPException(
                        status_code=400,
                        detail="Another destination already uses that location.",
                    )
            if _name_conflict(current_destinations, record["name"]):
                raise HTTPException(
                    status_code=400,
                    detail="Another destination already uses that name.",
                )
            config["destinations"].append(record)
            cfg.save_config(settings.data_dir, config)
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    _wake_scheduler(request)
    return await asyncio.to_thread(_status_response, request)


@router.patch("/destinations/{destination_id}", dependencies=[Depends(require_auth)])
async def patch_destination(request: Request, destination_id: str, body: PatchBody) -> dict:
    settings = request.app.state.settings
    updates = body.model_dump(exclude_unset=True)
    try:
        with cfg.data_lock():
            config = cfg.load_config(settings.data_dir)
            if config is None:
                raise HTTPException(
                    status_code=404, detail="That backup destination was not found."
                )
            destinations = config.get("destinations", [])
            index = next(
                (i for i, dest in enumerate(destinations) if dest.get("id") == destination_id),
                None,
            )
            if index is None:
                raise HTTPException(
                    status_code=404, detail="That backup destination was not found."
                )
            updated = cfg.update_destination_record(
                settings.data_dir,
                destinations[index],
                updates,
                other_destinations=destinations,
            )
            destinations[index] = updated
            cfg.save_config(settings.data_dir, config)
    except cfg.BackupValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    _wake_scheduler(request)
    return await asyncio.to_thread(_status_response, request)


@router.delete("/destinations/{destination_id}", dependencies=[Depends(require_auth)])
async def delete_destination(request: Request, destination_id: str) -> dict:
    settings = request.app.state.settings
    try:
        with cfg.data_lock():
            config = cfg.load_config(settings.data_dir)
            if config is None:
                raise HTTPException(
                    status_code=404, detail="That backup destination was not found."
                )
            destinations = config.get("destinations", [])
            remaining = [dest for dest in destinations if dest.get("id") != destination_id]
            if len(remaining) == len(destinations):
                raise HTTPException(
                    status_code=404, detail="That backup destination was not found."
                )
            config["destinations"] = remaining
            cfg.save_config(settings.data_dir, config)
            state = cfg.load_state(settings.data_dir)
            if destination_id in state.get("destinations", {}):
                state["destinations"].pop(destination_id, None)
                cfg.save_state(settings.data_dir, state)
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    _wake_scheduler(request)
    return await asyncio.to_thread(_status_response, request)


@router.post("/run", status_code=202, dependencies=[Depends(require_auth)])
async def post_run(request: Request, body: RunBody | None = None) -> dict:
    settings, config = _load_config(request)
    if config is None:
        raise HTTPException(status_code=400, detail="No backup destination is set up yet.")
    if cfg.key_status(settings.data_dir, config) != "ready":
        raise HTTPException(
            status_code=409, detail="Set up and confirm the recovery key first."
        )
    destination_id = body.destination_id if body is not None else None
    if destination_id is not None:
        destination = _destination_by_id(config, destination_id)
        if destination is None:
            raise HTTPException(
                status_code=404, detail="That backup destination was not found."
            )
        destination_id = str(destination.get("id"))
    elif not any(dest.get("enabled") for dest in config.get("destinations", [])):
        raise HTTPException(status_code=400, detail="No backup destination is set up yet.")
    scheduler = getattr(request.app.state, "backup_scheduler", None)
    _restore_blocks_backup(settings, scheduler)
    if scheduler is None:
        raise HTTPException(status_code=500, detail="Backups are not available.")
    try:
        scheduler.launch_run(destination_id)
    except cfg.BackupBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    _wake_scheduler(request)
    return await asyncio.to_thread(_status_response, request)


@router.post(
    "/destinations/{destination_id}/check",
    status_code=202,
    dependencies=[Depends(require_auth)],
)
async def post_check(request: Request, destination_id: str) -> dict:
    settings, config = _load_config(request)
    destination = (
        _destination_by_id(config, destination_id) if config is not None else None
    )
    if destination is None:
        raise HTTPException(status_code=404, detail="That backup destination was not found.")
    if cfg.key_status(settings.data_dir, config) != "ready":
        raise HTTPException(
            status_code=409, detail="Set up and confirm the recovery key first."
        )
    scheduler = getattr(request.app.state, "backup_scheduler", None)
    _restore_blocks_backup(settings, scheduler)
    if scheduler is None:
        raise HTTPException(status_code=500, detail="Backups are not available.")
    try:
        scheduler.launch_check(str(destination.get("id")))
    except cfg.BackupBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return await asyncio.to_thread(_status_response, request)


@router.post(
    "/restore/prepare",
    status_code=202,
    dependencies=[Depends(require_auth)],
)
async def post_restore_prepare(request: Request, body: RestorePrepareBody) -> dict:
    settings = request.app.state.settings
    check_passphrase_with_backoff(
        request,
        body.passphrase,
        wrong_status=403,
        wrong_detail="That passphrase is not correct.",
    )
    try:
        restore.normalize_snapshot_arg(body.snapshot_id)
    except cfg.BackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    scheduler = getattr(request.app.state, "backup_scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=500, detail="Backups are not available.")
    if scheduler.running is not None:
        raise HTTPException(
            status_code=409, detail="A backup or restore is already running."
        )
    scheduler.clear_restore_error()
    try:
        lock, destination = await asyncio.to_thread(
            swap.claim_prepare, settings, body.destination_id
        )
    except swap.RestoreDestinationNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except (swap.RestoreStateError, cfg.BackupBusyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except cfg.BackupError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except OSError:
        raise HTTPException(
            status_code=500, detail="The restore could not be prepared."
        ) from None
    info = {
        "destination_name": str(destination.get("name")),
        "snapshot_id": body.snapshot_id,
        "backup_created_at": None,
        "members": None,
        "documents": None,
    }
    dest_id = str(destination.get("id"))
    try:
        scheduler.launch_restore_prepare(
            dest_id,
            info,
            lambda token: swap.prepare_restore(
                settings, dest_id, body.snapshot_id, token, lock
            ),
        )
    except cfg.BackupBusyError as exc:
        lock.__exit__(None, None, None)
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except BaseException:
        lock.__exit__(None, None, None)
        raise
    return await asyncio.to_thread(_status_response, request)


@router.post(
    "/restore/apply",
    status_code=202,
    dependencies=[Depends(require_auth)],
)
async def post_restore_apply(request: Request) -> dict:
    settings = request.app.state.settings
    scheduler = getattr(request.app.state, "backup_scheduler", None)
    if scheduler is not None and scheduler.restore_preparing:
        raise HTTPException(
            status_code=409, detail="A restore is waiting to finish."
        )
    try:
        await asyncio.to_thread(swap.confirm_restore, settings)
    except (swap.RestoreStateError, cfg.BackupBusyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except cfg.BackupError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except OSError:
        raise HTTPException(
            status_code=500, detail="The restore could not be applied."
        ) from None
    if restart.can_restart():
        worker = getattr(request.app.state, "ingestion_worker", None)

        def _go() -> None:
            if worker is not None:
                try:
                    worker.notify_shutdown()
                except Exception:
                    pass
            restart.request_restart()

        asyncio.get_running_loop().call_later(0.5, _go)
    return await asyncio.to_thread(_status_response, request)


@router.post("/restore/cancel", dependencies=[Depends(require_auth)])
async def post_restore_cancel(request: Request) -> dict:
    settings = request.app.state.settings
    scheduler = getattr(request.app.state, "backup_scheduler", None)
    if scheduler is not None and scheduler.restore_preparing:
        if scheduler.request_cancel_restore_prepare():
            return await asyncio.to_thread(_status_response, request)
    try:
        await asyncio.to_thread(swap.cancel_pending_restore, settings)
    except (swap.RestoreStateError, cfg.BackupBusyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except cfg.BackupError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except OSError:
        raise HTTPException(
            status_code=500, detail="The restore could not be cancelled."
        ) from None
    if scheduler is not None:
        scheduler.clear_restore_error()
    return await asyncio.to_thread(_status_response, request)


@router.post("/restore/dismiss", dependencies=[Depends(require_auth)])
async def post_restore_dismiss(request: Request) -> dict:
    settings = request.app.state.settings
    try:
        await asyncio.to_thread(swap.clear_last_result, settings.data_dir)
    except cfg.BackupError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except OSError:
        raise HTTPException(
            status_code=500, detail="The restore result could not be cleared."
        ) from None
    return await asyncio.to_thread(_status_response, request)


@router.post("/restore/delete-previous", dependencies=[Depends(require_auth)])
async def post_restore_delete_previous(
    request: Request, body: RestorePassphraseBody | None = None
) -> dict:
    settings = request.app.state.settings
    passphrase = body.passphrase if body is not None else None
    check_passphrase_with_backoff(
        request,
        passphrase,
        wrong_status=403,
        wrong_detail="That passphrase is not correct.",
    )
    try:
        await asyncio.to_thread(swap.delete_previous_copies, settings)
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except cfg.BackupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return await asyncio.to_thread(_status_response, request)


@router.get(
    "/destinations/{destination_id}/snapshots", dependencies=[Depends(require_auth)]
)
async def get_snapshots(request: Request, destination_id: str) -> dict:
    settings, config = _load_config(request)
    if config is None:
        raise HTTPException(status_code=404, detail="That backup destination was not found.")
    destination = _destination_by_id(config, destination_id)
    if destination is None:
        raise HTTPException(status_code=404, detail="That backup destination was not found.")
    if cfg.key_status(settings.data_dir, config) == "none":
        raise HTTPException(
            status_code=409, detail="Set up and confirm the recovery key first."
        )
    try:
        snapshots = await asyncio.to_thread(
            engine.fetch_snapshots, settings, destination
        )
    except cfg.BackupConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except cfg.BackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    install_id = config["install_id"]
    own_tag = f"vault-{install_id}"
    output: list[dict] = []
    for snap in snapshots:
        tags = snap.get("tags") if isinstance(snap.get("tags"), list) else []
        tag_strs = [str(tag) for tag in tags]
        members = None
        documents = None
        for tag in tag_strs:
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
        output.append(
            {
                "id": str(snap.get("id") or ""),
                "created_at": _parse_iso_time(snap.get("time")),
                "members": members,
                "documents": documents,
                "this_vault": own_tag in tag_strs,
                "_sort": _parse_iso(snap.get("time"))
                or datetime.min.replace(tzinfo=timezone.utc),
            }
        )
    output.sort(key=lambda item: (item["_sort"], item["id"]), reverse=True)
    for item in output:
        item.pop("_sort", None)
    return {"snapshots": output}
