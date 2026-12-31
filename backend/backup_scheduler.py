"""Background backup scheduler.

The slot/overdue/due functions are pure and take an injectable ``now`` so tests
can exercise DST changes, missed slots and retry timing without sleeping.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .backup_config import (
    BackupBusyError,
    BackupConfigError,
    BackupError,
    destination_state,
    key_status,
    load_config,
    load_state,
)
from .backup_engine import (
    BackupCancelled,
    CancelToken,
    cleanup_leftovers,
    run_backup_pass,
    run_check_pass,
)
from . import backup_swap as swap

_LOGGER = logging.getLogger("kindesk.backup_scheduler")
STOP_TIMEOUT_SECONDS = 8.0


# ---------------------------------------------------------------------------
# Local timezone and slots
# ---------------------------------------------------------------------------


def local_timezone():
    env_tz = os.environ.get("TZ")
    if env_tz:
        try:
            return ZoneInfo(env_tz.lstrip(":"))
        except Exception:
            pass
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "zoneinfo/"
        if marker in target:
            return ZoneInfo(target.split(marker, 1)[1])
    except Exception:
        pass
    return datetime.now().astimezone().tzinfo


def system_clock() -> datetime:
    return datetime.now(local_timezone())


def _parse_hhmm(value: str) -> tuple[int, int]:
    hour_text, minute_text = value.split(":")
    return int(hour_text), int(minute_text)


def _slot_on(day: date, hour: int, minute: int, like: datetime) -> datetime:
    naive = datetime.combine(day, time(hour=hour, minute=minute))
    if like.tzinfo is None:
        return naive
    return naive.replace(tzinfo=like.tzinfo)


def _slot_candidates(schedule: dict, now: datetime, *, forward: bool):
    frequency = schedule["frequency"]
    hour, minute = _parse_hhmm(schedule["time"])
    if frequency == "every_6_hours":
        offsets = range(0, 3) if forward else range(-2, 1)
        for offset in offsets:
            day = now.date() + timedelta(days=offset)
            for k in range(4):
                total = (hour * 60 + minute + k * 360) % (24 * 60)
                yield _slot_on(day, total // 60, total % 60, now)
    elif frequency == "daily":
        offsets = range(0, 3) if forward else range(-2, 1)
        for offset in offsets:
            day = now.date() + timedelta(days=offset)
            yield _slot_on(day, hour, minute, now)
    else:  # weekly
        weekday = int(schedule["weekday"])
        offsets = range(0, 15) if forward else range(-14, 1)
        for offset in offsets:
            day = now.date() + timedelta(days=offset)
            if day.weekday() == weekday:
                yield _slot_on(day, hour, minute, now)


def _instant(value: datetime) -> datetime:
    """Compare aware local datetimes by UTC instant, never by wall clock."""
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    return value


def latest_slot_at_or_before(schedule: dict, now: datetime) -> datetime:
    """The newest scheduled slot that is at or before ``now``."""
    now_instant = _instant(now)
    candidates = [
        slot
        for slot in _slot_candidates(schedule, now, forward=False)
        if _instant(slot) <= now_instant
    ]
    if not candidates:
        # Weekly schedules can need more than two weeks back for unusual zones.
        day = now.date() - timedelta(days=21)
        hour, minute = _parse_hhmm(schedule["time"])
        weekday = int(schedule["weekday"])
        while day.weekday() != weekday:
            day -= timedelta(days=1)
        return _slot_on(day, hour, minute, now)
    return max(candidates, key=_instant)


def next_slot(schedule: dict, now: datetime) -> datetime:
    """The first scheduled slot strictly after ``now``."""
    now_instant = _instant(now)
    candidates = [
        slot
        for slot in _slot_candidates(schedule, now, forward=True)
        if _instant(slot) > now_instant
    ]
    if not candidates:
        day = now.date() + timedelta(days=21)
        hour, minute = _parse_hhmm(schedule["time"])
        weekday = int(schedule["weekday"])
        while day.weekday() != weekday:
            day += timedelta(days=1)
        return _slot_on(day, hour, minute, now)
    return min(candidates, key=_instant)


# ---------------------------------------------------------------------------
# Due / overdue / attention
# ---------------------------------------------------------------------------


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


def _aware_now(now: datetime | None) -> datetime:
    if now is None:
        return system_clock()
    if now.tzinfo is not None:
        return now
    return now.replace(tzinfo=local_timezone())


def _compare_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def backup_due(
    destination: dict,
    dest_state: dict,
    schedule: dict,
    now: datetime,
    *,
    key_ready: bool,
) -> bool:
    if not key_ready or not schedule.get("enabled") or not destination.get("enabled"):
        return False
    current = _compare_utc(now)
    retry = _parse_iso(dest_state.get("next_retry_at"))
    failure_count = int(dest_state.get("failure_count") or 0)
    if failure_count > 0 and retry is not None:
        return _compare_utc(retry) <= current
    last_success = _parse_iso(dest_state.get("last_success_at"))
    if last_success is None:
        return True
    latest = latest_slot_at_or_before(schedule, now)
    return _compare_utc(last_success) < _compare_utc(latest)


def check_due(
    destination: dict,
    dest_state: dict,
    schedule: dict,
    now: datetime,
    *,
    key_ready: bool,
) -> bool:
    if not key_ready or not schedule.get("enabled") or not destination.get("enabled"):
        return False
    if not dest_state.get("last_backup_at") and not dest_state.get("snapshot_id"):
        return False
    current = _compare_utc(now)
    next_check = _parse_iso(dest_state.get("next_check_at"))
    if next_check is not None:
        return _compare_utc(next_check) <= current
    return True


def destination_overdue(
    destination: dict,
    dest_state: dict,
    schedule: dict,
    now: datetime,
    *,
    key_ready: bool,
) -> bool:
    if not key_ready or not schedule.get("enabled") or not destination.get("enabled"):
        return False
    current = _compare_utc(now)
    alert_days = int(schedule.get("alert_after_days", 3))
    last_success = _parse_iso(dest_state.get("last_success_at"))
    if last_success is None:
        added = _parse_iso(destination.get("created_at")) or current
        return (current - _compare_utc(added)) > timedelta(days=alert_days)
    local_now = _aware_now(now)
    last_success_local = (
        last_success.astimezone(local_now.tzinfo)
        if local_now.tzinfo is not None
        else last_success.replace(tzinfo=None)
    )
    first_missed = next_slot(schedule, last_success_local)
    if _compare_utc(first_missed) > current:
        return False
    return (current - _compare_utc(first_missed)) > timedelta(days=alert_days)


def compute_attention(
    config: dict | None,
    state: dict,
    now: datetime,
    *,
    key_ready: bool,
) -> bool:
    if config is None:
        return False
    if config.get("destinations") and not key_ready:
        return True
    schedule = config["schedule"]
    destinations_state = state.get("destinations", {})
    for destination in config.get("destinations", []):
        if not destination.get("enabled"):
            continue
        dest_state = destinations_state.get(destination.get("id"))
        if dest_state is None:
            dest_state = {}
        if dest_state.get("check_error"):
            return True
        if destination_overdue(
            destination, dest_state, schedule, now, key_ready=key_ready
        ):
            return True
    return False


def backup_system_flags(
    settings, now: datetime | None = None
) -> tuple[bool, bool]:
    """Return ``(configured, attention)`` for /api/system/status; never raises.

    A config, state or key file that exists but cannot be read raises attention.
    """
    current = _aware_now(now)
    try:
        config = load_config(settings.data_dir)
    except BackupConfigError:
        return False, True
    try:
        status = key_status(settings.data_dir, config)
    except BackupConfigError:
        return False, True
    key_ready = status == "ready"
    configured = False
    if config is not None:
        configured = (
            key_ready
            and bool(config["schedule"].get("enabled"))
            and any(dest.get("enabled") for dest in config.get("destinations", []))
        )
    try:
        state = load_state(settings.data_dir)
    except BackupConfigError:
        return configured, True
    try:
        attention = compute_attention(config, state, current, key_ready=key_ready)
    except Exception:
        return configured, True
    return configured, attention


def attention_now(settings, now: datetime | None = None) -> bool:
    """Quick attention flag for /api/system/status; never raises."""
    return backup_system_flags(settings, now)[1]


def collect_due(
    config: dict,
    state: dict,
    now: datetime,
    *,
    key_ready: bool,
) -> tuple[list[str], list[str]]:
    schedule = config["schedule"]
    if not key_ready or not schedule.get("enabled"):
        return [], []
    due_backups: list[str] = []
    due_checks: list[str] = []
    destinations_state = state.get("destinations", {})
    for destination in config.get("destinations", []):
        if not destination.get("enabled"):
            continue
        dest_id = str(destination.get("id"))
        dest_state = destinations_state.get(dest_id) or {}
        if backup_due(
            destination, dest_state, schedule, now, key_ready=key_ready
        ):
            due_backups.append(dest_id)
        elif check_due(
            destination, dest_state, schedule, now, key_ready=key_ready
        ):
            due_checks.append(dest_id)
    return due_backups, due_checks


# ---------------------------------------------------------------------------
# Scheduler task
# ---------------------------------------------------------------------------


class BackupScheduler:
    def __init__(self, settings, *, clock=None, interval: float = 30.0) -> None:
        self.settings = settings
        self._clock = clock or system_clock
        self.interval = interval
        self._running: dict | None = None
        self._running_lock = threading.Lock()
        self._loop_task: asyncio.Task | None = None
        self._stopped = asyncio.Event()
        self._wake = asyncio.Event()
        self._tokens: set[CancelToken] = set()
        self._active_tasks: set[asyncio.Task] = set()
        self._startup_cleanup_done = False
        self._restore_token: CancelToken | None = None
        self._restore_task: asyncio.Task | None = None
        self._preparing_info: dict | None = None
        self._restore_error: str | None = None

    @property
    def running(self) -> dict | None:
        with self._running_lock:
            return dict(self._running) if self._running is not None else None

    def now(self) -> datetime:
        return self._clock()

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self._loop_task is None or self._loop_task.done():
            self._stopped.clear()
            self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopped.set()
        self._wake.set()
        for token in list(self._tokens):
            token.cancel()
        tasks: list[asyncio.Task] = []
        if self._loop_task is not None and not self._loop_task.done():
            tasks.append(self._loop_task)
        for task in list(self._active_tasks):
            if not task.done() and task not in tasks:
                tasks.append(task)
        self._loop_task = None
        if not tasks:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=STOP_TIMEOUT_SECONDS,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError):
            for task in tasks:
                if not task.done():
                    task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=0.1
                )
    async def cleanup_startup(self) -> None:
        if self._startup_cleanup_done:
            return
        self._startup_cleanup_done = True
        try:
            await asyncio.to_thread(cleanup_leftovers, self.settings)
        except Exception:
            _LOGGER.warning("backup leftover cleanup failed")

    async def _loop(self) -> None:
        await self.cleanup_startup()
        while not self._stopped.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.warning("backup scheduler tick failed")
            if self._stopped.is_set():
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            else:
                self._wake.clear()

    def _set_running(self, destination_id: str, action: str) -> dict:
        marker = {"destination_id": destination_id, "action": action}
        with self._running_lock:
            self._running = marker
        return marker

    def _update_running(self, marker: dict, destination_id: str) -> None:
        with self._running_lock:
            if self._running is marker:
                marker["destination_id"] = destination_id

    def _clear_running(self, marker: dict) -> None:
        with self._running_lock:
            if self._running is marker:
                self._running = None

    def _first_destination_id(self) -> str:
        try:
            config = load_config(self.settings.data_dir)
        except BackupError:
            config = None
        if config:
            for dest in config.get("destinations", []):
                if dest.get("enabled"):
                    return str(dest.get("id"))
            destinations = config.get("destinations", [])
            if destinations:
                return str(destinations[0].get("id"))
        return ""

    def launch_run(self, destination_id: str | None = None) -> None:
        if self.running is not None:
            raise BackupBusyError("A backup is already running.")
        marker = self._set_running(
            destination_id or self._first_destination_id(), "backup"
        )
        task = asyncio.create_task(self._manual_backup(destination_id, marker))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    def launch_check(self, destination_id: str) -> None:
        if self.running is not None:
            raise BackupBusyError("A backup is already running.")
        marker = self._set_running(destination_id, "check")
        task = asyncio.create_task(self._manual_check(destination_id, marker))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    @property
    def restore_preparing(self) -> bool:
        with self._running_lock:
            return self._restore_token is not None

    def restore_memory(self) -> tuple[dict | None, str | None]:
        with self._running_lock:
            info = dict(self._preparing_info) if self._preparing_info is not None else None
            return info, self._restore_error

    def clear_restore_error(self) -> None:
        with self._running_lock:
            self._restore_error = None

    def request_cancel_restore_prepare(self) -> bool:
        with self._running_lock:
            token = self._restore_token
            if token is None:
                return False
            self._restore_error = None
        token.cancel()
        return True

    def launch_restore_prepare(self, destination_id: str, info: dict, prepare) -> None:
        if self.running is not None:
            raise BackupBusyError("A backup or restore is already running.")
        marker = self._set_running(destination_id, "restore")
        token = CancelToken()
        with self._running_lock:
            self._restore_token = token
            self._preparing_info = dict(info or {})
            self._restore_error = None
        task = asyncio.create_task(
            self._restore_prepare_worker(prepare, token, marker)
        )
        self._restore_task = task
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def _restore_prepare_worker(
        self, prepare, token: CancelToken, marker: dict
    ) -> None:
        self._tokens.add(token)
        error: str | None = None
        cancelled = False
        succeeded = False
        try:
            await asyncio.to_thread(prepare, token)
            succeeded = True
        except BackupCancelled:
            cancelled = True
        except BackupError as exc:
            error = str(exc)
        except Exception:
            _LOGGER.warning("restore preparation failed")
            error = "The restore could not be prepared."
        finally:
            if token.is_set():
                cancelled = True
                error = None
                if succeeded:
                    # Cancel arrived after the thread wrote "ready"; remove it
                    # before the running marker is cleared.
                    with contextlib.suppress(BaseException):
                        await asyncio.to_thread(
                            swap.cancel_pending_restore, self.settings
                        )
            self._tokens.discard(token)
            with self._running_lock:
                if self._restore_token is token:
                    self._restore_token = None
                    self._preparing_info = None
                    if not cancelled and error is not None:
                        self._restore_error = error
                if self._running is marker:
                    self._running = None
            if self._restore_task is asyncio.current_task():
                self._restore_task = None

    async def _manual_backup(
        self, destination_id: str | None, marker: dict
    ) -> None:
        token = CancelToken()
        self._tokens.add(token)
        try:
            await asyncio.to_thread(
                run_backup_pass,
                self.settings,
                [destination_id] if destination_id else None,
                cancel_token=token,
                now=self._clock(),
                progress=lambda dest_id: self._update_running(marker, dest_id),
            )
        except BackupCancelled:
            pass
        except BackupError:
            pass
        except Exception:
            _LOGGER.warning("manual backup failed")
        finally:
            self._tokens.discard(token)
            self._clear_running(marker)

    async def _manual_check(self, destination_id: str, marker: dict) -> None:
        token = CancelToken()
        self._tokens.add(token)
        try:
            await asyncio.to_thread(
                run_check_pass,
                self.settings,
                destination_id,
                cancel_token=token,
                now=self._clock(),
            )
        except BackupCancelled:
            pass
        except BackupError:
            pass
        except Exception:
            _LOGGER.warning("manual backup check failed")
        finally:
            self._tokens.discard(token)
            self._clear_running(marker)

    async def tick(self, now: datetime | None = None) -> None:
        current = _aware_now(now if now is not None else self._clock())
        try:
            await asyncio.to_thread(swap.expire_ready_restore, self.settings, current)
        except Exception:
            pass
        try:
            marker = await asyncio.to_thread(swap.load_restore_marker, self.settings.data_dir)
        except Exception:
            marker = None
        if marker is not None and marker.get("state") in (
            "confirmed",
            "swapping",
        ):
            return
        try:
            config = load_config(self.settings.data_dir)
        except BackupConfigError:
            _LOGGER.warning("backup settings could not be read; scheduler idling")
            return
        if config is None:
            return
        try:
            status = key_status(self.settings.data_dir, config)
        except BackupConfigError:
            _LOGGER.warning("backup key could not be read; scheduler idling")
            return
        key_ready = status == "ready"
        if not key_ready or not config["schedule"].get("enabled"):
            return
        if not any(dest.get("enabled") for dest in config.get("destinations", [])):
            return
        if self.running is not None:
            return
        try:
            state = load_state(self.settings.data_dir)
        except BackupConfigError:
            _LOGGER.warning("backup state could not be read; scheduler idling")
            return
        due_backups, due_checks = collect_due(
            config, state, current, key_ready=key_ready
        )
        if due_backups:
            marker = self._set_running(due_backups[0], "backup")
            token = CancelToken()
            self._tokens.add(token)
            try:
                await asyncio.to_thread(
                    run_backup_pass,
                    self.settings,
                    due_backups,
                    cancel_token=token,
                    now=current,
                    progress=lambda dest_id: self._update_running(marker, dest_id),
                )
            except (BackupCancelled, BackupError):
                pass
            except Exception:
                _LOGGER.warning("scheduled backup failed")
            finally:
                self._tokens.discard(token)
                self._clear_running(marker)
            if self._stopped.is_set():
                return
        for dest_id in due_checks:
            if self._stopped.is_set() or self.running is not None:
                break
            marker = self._set_running(dest_id, "check")
            token = CancelToken()
            self._tokens.add(token)
            try:
                await asyncio.to_thread(
                    run_check_pass,
                    self.settings,
                    dest_id,
                    cancel_token=token,
                    now=current,
                )
            except (BackupCancelled, BackupError):
                pass
            except Exception:
                _LOGGER.warning("scheduled backup check failed")
            finally:
                self._tokens.discard(token)
                self._clear_running(marker)
