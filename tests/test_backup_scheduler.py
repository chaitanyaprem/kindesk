"""Backup scheduler: pure slots (including DST), due/retry/overdue and ticking."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend import backup_scheduler as sched
from backend.config import Settings

UTC = timezone.utc


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=str(tmp_path / "vault"),
        auth_passphrase="synthetic-test-passphrase",
        auth_disabled=False,
        cookie_secure=False,
        session_secret="synthetic-session-secret",
        disable_dotenv=True,
        chat_fallback_llm_url="",
    )


def _schedule(**updates) -> dict:
    result = dict(bc.DEFAULT_SCHEDULE)
    result.update(updates)
    return result


def _dest(dest_id: str = "d1", created_at: str = "2025-01-01T00:00:00+00:00", **updates) -> dict:
    result = {
        "id": dest_id,
        "name": "USB",
        "kind": "local",
        "enabled": True,
        "created_at": created_at,
    }
    result.update(updates)
    return result


# ---------------------------------------------------------------------------
# Pure slot calculations
# ---------------------------------------------------------------------------


def test_daily_and_weekly_slots() -> None:
    schedule = _schedule(frequency="daily", time="03:00")
    now = datetime(2025, 1, 8, 12, 0, tzinfo=UTC)
    assert sched.latest_slot_at_or_before(schedule, now) == datetime(
        2025, 1, 8, 3, 0, tzinfo=UTC
    )
    assert sched.next_slot(schedule, now) == datetime(2025, 1, 9, 3, 0, tzinfo=UTC)
    exact = datetime(2025, 1, 8, 3, 0, tzinfo=UTC)
    assert sched.latest_slot_at_or_before(schedule, exact) == exact
    assert sched.next_slot(schedule, exact) == datetime(2025, 1, 9, 3, 0, tzinfo=UTC)

    before = datetime(2025, 1, 8, 2, 59, tzinfo=UTC)
    assert sched.latest_slot_at_or_before(schedule, before) == datetime(
        2025, 1, 7, 3, 0, tzinfo=UTC
    )
    assert sched.next_slot(schedule, before) == datetime(2025, 1, 8, 3, 0, tzinfo=UTC)

    weekly = _schedule(frequency="weekly", time="03:00", weekday=6)
    wednesday = datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    assert wednesday.weekday() == 2
    assert sched.latest_slot_at_or_before(weekly, wednesday) == datetime(
        2024, 12, 29, 3, 0, tzinfo=UTC
    )
    assert sched.next_slot(weekly, wednesday) == datetime(
        2025, 1, 5, 3, 0, tzinfo=UTC
    )


def test_every_six_hours_counts_from_time() -> None:
    schedule = _schedule(frequency="every_6_hours", time="03:17")
    now = datetime(2025, 2, 1, 10, 0, tzinfo=UTC)
    assert sched.latest_slot_at_or_before(schedule, now) == datetime(
        2025, 2, 1, 9, 17, tzinfo=UTC
    )
    assert sched.next_slot(schedule, now) == datetime(
        2025, 2, 1, 15, 17, tzinfo=UTC
    )
    midnight = datetime(2025, 2, 1, 1, 0, tzinfo=UTC)
    assert sched.latest_slot_at_or_before(schedule, midnight) == datetime(
        2025, 1, 31, 21, 17, tzinfo=UTC
    )
    assert sched.next_slot(schedule, midnight) == datetime(
        2025, 2, 1, 3, 17, tzinfo=UTC
    )


def test_dst_changes_keep_local_wall_time() -> None:
    berlin = ZoneInfo("Europe/Berlin")
    schedule = _schedule(frequency="daily", time="03:00")

    # Spring forward: 2025-03-30 02:00 CET -> 03:00 CEST.
    before_spring = datetime(2025, 3, 29, 4, 0, tzinfo=berlin)
    nxt = sched.next_slot(schedule, before_spring)
    assert (nxt.hour, nxt.minute) == (3, 0)
    assert nxt.utcoffset() == timedelta(hours=2)
    assert nxt == datetime(2025, 3, 30, 3, 0, tzinfo=berlin)
    assert sched.latest_slot_at_or_before(schedule, nxt) == nxt
    assert (nxt.astimezone(UTC) - before_spring.astimezone(UTC)) == timedelta(hours=22)

    # Fall back: 2025-10-26 03:00 CEST -> 02:00 CET.
    before_fall = datetime(2025, 10, 25, 4, 0, tzinfo=berlin)
    nxt_fall = sched.next_slot(schedule, before_fall)
    assert (nxt_fall.hour, nxt_fall.minute) == (3, 0)
    assert nxt_fall.utcoffset() == timedelta(hours=1)
    assert nxt_fall == datetime(2025, 10, 26, 3, 0, tzinfo=berlin)
    assert (nxt_fall.astimezone(UTC) - before_fall.astimezone(UTC)) == timedelta(hours=24)


# ---------------------------------------------------------------------------
# Due / retry / overdue / attention
# ---------------------------------------------------------------------------


def test_due_new_dest_and_unchanged_slot_logic() -> None:
    schedule = _schedule(frequency="daily", time="03:00")
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    dest = _dest()
    assert sched.backup_due(dest, {}, schedule, now, key_ready=True) is True
    # Successful pass an hour ago is newer than today's 03:00 slot.
    state = {"last_success_at": (now - timedelta(hours=1)).isoformat()}
    assert sched.backup_due(dest, state, schedule, now, key_ready=True) is False
    # Last success before today's slot means today is due.
    state = {"last_success_at": (now - timedelta(days=1, hours=8)).isoformat()}
    assert sched.backup_due(dest, state, schedule, now, key_ready=True) is True
    # Missed several slots while off: still just one due pass.
    state = {"last_success_at": datetime(2025, 1, 1, 4, 0, tzinfo=UTC).isoformat()}
    config = {"schedule": schedule, "destinations": [dest]}
    due, _ = sched.collect_due(config, {"destinations": {"d1": state}}, now, key_ready=True)
    assert due == ["d1"]

    assert sched.backup_due(dest, {}, _schedule(enabled=False), now, key_ready=True) is False
    assert sched.backup_due(dest, {}, schedule, now, key_ready=False) is False
    assert sched.backup_due(_dest(enabled=False), {}, schedule, now, key_ready=True) is False


def test_retry_delays_15_30_then_60_minutes() -> None:
    schedule = _schedule(frequency="daily", time="03:00")
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    dest = _dest()
    state: dict = {"destinations": {}}
    be._record_failure(state, dest, "boom", now=now)
    ds = state["destinations"]["d1"]
    assert ds["failure_count"] == 1
    assert ds["next_retry_at"] == (now + timedelta(minutes=15)).isoformat()
    assert sched.backup_due(dest, ds, schedule, now, key_ready=True) is False
    assert sched.backup_due(dest, ds, schedule, now + timedelta(minutes=14), key_ready=True) is False
    assert sched.backup_due(dest, ds, schedule, now + timedelta(minutes=15), key_ready=True) is True

    be._record_failure(state, dest, "boom", now=now + timedelta(minutes=15))
    ds = state["destinations"]["d1"]
    assert ds["failure_count"] == 2
    assert ds["next_retry_at"] == (now + timedelta(minutes=45)).isoformat()
    assert sched.backup_due(dest, ds, schedule, now + timedelta(minutes=44), key_ready=True) is False
    assert sched.backup_due(dest, ds, schedule, now + timedelta(minutes=45), key_ready=True) is True

    be._record_failure(state, dest, "boom", now=now + timedelta(minutes=45))
    ds = state["destinations"]["d1"]
    assert ds["failure_count"] == 3
    assert ds["next_retry_at"] == (now + timedelta(minutes=105)).isoformat()
    assert sched.backup_due(dest, ds, schedule, now + timedelta(minutes=104), key_ready=True) is False
    assert sched.backup_due(dest, ds, schedule, now + timedelta(minutes=105), key_ready=True) is True


def test_overdue_from_first_missed_slot_or_added_time() -> None:
    alert = _schedule(frequency="daily", time="03:00", alert_after_days=3)
    dest = _dest(created_at="2025-01-01T00:00:00+00:00")
    # Last success 2025-01-06 04:00 -> first missed slot 2025-01-07 03:00.
    state = {"last_success_at": "2025-01-06T04:00:00+00:00"}
    just_under = datetime(2025, 1, 10, 2, 59, tzinfo=UTC)
    assert sched.destination_overdue(dest, state, alert, just_under, key_ready=True) is False
    overdue = datetime(2025, 1, 10, 3, 1, tzinfo=UTC)
    assert sched.destination_overdue(dest, state, alert, overdue, key_ready=True) is True

    never = {"last_success_at": None}
    assert sched.destination_overdue(
        dest, never, alert, datetime(2025, 1, 4, 0, 0, tzinfo=UTC), key_ready=True
    ) is False
    assert sched.destination_overdue(
        dest, never, alert, datetime(2025, 1, 4, 0, 1, tzinfo=UTC), key_ready=True
    ) is True
    assert sched.destination_overdue(
        dest, state, _schedule(enabled=False), overdue, key_ready=True
    ) is False
    assert sched.destination_overdue(
        _dest(enabled=False), state, alert, overdue, key_ready=True
    ) is False
    assert sched.destination_overdue(
        dest, state, alert, overdue, key_ready=False
    ) is False


def test_attention_overdue_or_failed_check() -> None:
    schedule = _schedule(alert_after_days=1)
    dest = _dest(created_at="2025-01-01T00:00:00+00:00")
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    config = {"schedule": schedule, "destinations": [dest]}
    state = {
        "destinations": {
            "d1": {"last_success_at": now.isoformat(), "check_error": None}
        }
    }
    assert sched.compute_attention(config, state, now, key_ready=True) is False
    state["destinations"]["d1"]["check_error"] = "check failed"
    assert sched.compute_attention(config, state, now, key_ready=True) is True
    state["destinations"]["d1"]["check_error"] = None
    state["destinations"]["d1"]["last_success_at"] = (
        now - timedelta(days=5)
    ).isoformat()
    assert sched.compute_attention(config, state, now, key_ready=True) is True
    state["destinations"]["d1"]["last_success_at"] = now.isoformat()
    config["destinations"] = [_dest(enabled=False, created_at="2025-01-01T00:00:00+00:00")]
    state["destinations"]["d1"]["check_error"] = "check failed"
    assert sched.compute_attention(config, state, now, key_ready=True) is False


# ---------------------------------------------------------------------------
# Scheduler ticking (no real sleeping, injectable clock, fake engine)
# ---------------------------------------------------------------------------


def _prepare_config(settings: Settings, *, enabled: bool = True) -> tuple[dict, dict, str]:
    config = bc.ensure_config(settings.data_dir)
    key = bc.set_generated_key(settings.data_dir)
    bc.confirm_recovery_key(settings.data_dir, key.split("-")[-1])
    repo = Path(settings.data_dir).parent / "repo"
    repo.mkdir(exist_ok=True)
    dest = bc.new_destination_record(
        settings.data_dir,
        {"name": "USB", "kind": "local", "path": str(repo / "store")},
    )
    config = bc.load_config(settings.data_dir)
    config["destinations"] = [dest]
    config["schedule"]["enabled"] = enabled
    bc.save_config(settings.data_dir, config)
    return config, dest, key


def test_unconfigured_and_corrupt_config_tick_do_nothing(tmp_path: Path, caplog) -> None:
    settings = _settings(tmp_path)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    scheduler = sched.BackupScheduler(settings, clock=lambda: now)
    asyncio.run(scheduler.tick(now))
    assert not bc.backup_dir(settings.data_dir).exists()

    data_dir = Path(settings.data_dir)
    data_dir.mkdir()
    bc.ensure_backup_dir(data_dir)
    bc.config_path(data_dir).write_text("{broken", encoding="utf-8")
    calls: list = []

    async def fake_backup(*args, **kwargs):
        calls.append(args)
        return []

    import backend.backup_scheduler as module

    original = module.run_backup_pass
    module.run_backup_pass = fake_backup
    try:
        with caplog.at_level(logging.WARNING):
            asyncio.run(scheduler.tick(now))
    finally:
        module.run_backup_pass = original
    assert calls == []
    assert "could not be read" in caplog.text


def test_scheduler_tick_backs_up_once_checks_weekly_and_respects_off(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    config, dest, _ = _prepare_config(settings, enabled=True)
    dest_id = dest["id"]
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    calls: list[tuple] = []

    def fake_backup(settings_arg, destination_ids=None, *, cancel_token=None, now=None, progress=None):
        calls.append(("backup", list(destination_ids or []), now))
        if progress is not None:
            for dest_id_arg in destination_ids or []:
                progress(dest_id_arg)
        state = bc.load_state(settings_arg.data_dir)
        for dest_id_arg in destination_ids or []:
            ds = bc.destination_state(state, dest_id_arg)
            ds["last_success_at"] = be._now_iso(now)
            ds["last_backup_at"] = be._now_iso(now)
            ds["fingerprint"] = "a" * 64
            ds["snapshot_id"] = "b" * 64
            ds["backup_error"] = None
            ds["failure_count"] = 0
            ds["next_retry_at"] = None
        bc.save_state(settings_arg.data_dir, state)
        return [{"destination_id": dest_id, "ok": True, "changed": True}]

    def fake_check(settings_arg, destination_id, *, cancel_token=None, now=None):
        calls.append(("check", destination_id, now))
        state = bc.load_state(settings_arg.data_dir)
        ds = bc.destination_state(state, destination_id)
        ds["last_verified_at"] = be._now_iso(now)
        ds["check_error"] = None
        ds["next_check_at"] = (now + timedelta(days=7)).isoformat()
        bc.save_state(settings_arg.data_dir, state)
        return {"ok": True}

    import backend.backup_scheduler as module

    monkeypatch.setattr(module, "run_backup_pass", fake_backup)
    monkeypatch.setattr(module, "run_check_pass", fake_check)
    scheduler = sched.BackupScheduler(settings, clock=lambda: now)

    async def scenario() -> None:
        await scheduler.tick(now)
        assert calls == [("backup", [dest_id], now)]
        # Same day, after the successful pass: no new backup; the weekly check
        # becomes due and runs once.
        await scheduler.tick(now + timedelta(minutes=5))
        assert calls[1][0] == "check" and calls[1][1] == dest_id
        # Still the same day: nothing due.
        await scheduler.tick(now + timedelta(minutes=10))
        assert len(calls) == 2
        # Next day after the slot: backup again, but not the check (7 days).
        tomorrow = datetime(2025, 1, 11, 4, 0, tzinfo=UTC)
        await scheduler.tick(tomorrow)
        assert calls[-1][0] == "backup"
        assert calls[-1][2] == tomorrow
        # Seven days after the check, it runs again.
        week_later = now + timedelta(days=7, minutes=1)
        await scheduler.tick(week_later)
        assert calls[-1][0] in ("backup", "check")
        # Missed several days while off: only one backup pass is made.
        far_later = now + timedelta(days=12)
        calls.clear()
        await scheduler.tick(far_later)
        assert [call[0] for call in calls].count("backup") == 1

    asyncio.run(scenario())


def test_manual_run_works_with_schedule_off_and_no_key_means_idle(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    _, dest, _ = _prepare_config(settings, enabled=False)
    calls: list = []

    def fake_backup(settings_arg, destination_ids=None, *, cancel_token=None, now=None, progress=None):
        calls.append(("backup", destination_ids))
        if progress is not None:
            for dest_id_arg in destination_ids or []:
                progress(dest_id_arg)
        return []

    def fake_check(settings_arg, destination_id, *, cancel_token=None, now=None):
        calls.append(("check", destination_id))
        return {"ok": True}

    import backend.backup_scheduler as module

    monkeypatch.setattr(module, "run_backup_pass", fake_backup)
    monkeypatch.setattr(module, "run_check_pass", fake_check)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    scheduler = sched.BackupScheduler(settings, clock=lambda: now)

    async def scenario() -> None:
        await scheduler.tick(now)
        assert calls == []
        scheduler.launch_run(dest["id"])
        assert scheduler.running == {"destination_id": dest["id"], "action": "backup"}
        for _ in range(100):
            if scheduler.running is None:
                break
            await asyncio.sleep(0.01)
        assert scheduler.running is None
        assert calls == [("backup", [dest["id"]])]
        scheduler.launch_check(dest["id"])
        for _ in range(100):
            if scheduler.running is None:
                break
            await asyncio.sleep(0.01)
        assert calls[-1] == ("check", dest["id"])

        # With an unconfirmed key, even a new destination is not scheduled.
        data_dir = Path(settings.data_dir)
        config = bc.load_config(data_dir)
        config["schedule"]["enabled"] = True
        bc.save_config(data_dir, config)
        config["key_confirmed"] = False
        bc.save_config(data_dir, config)
        bc.key_path(data_dir).write_text(bc.generate_recovery_key(), encoding="utf-8")
        calls.clear()
        await scheduler.tick(now)
        assert calls == []

    asyncio.run(scenario())


def test_scheduler_start_stop_and_attention_now(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    scheduler = sched.BackupScheduler(settings, clock=lambda: now, interval=10.0)

    async def scenario() -> None:
        scheduler.start()
        await asyncio.sleep(0.02)
        await scheduler.stop()
        assert scheduler.running is None

    asyncio.run(scenario())
    assert sched.attention_now(settings) is False

    config, dest, _ = _prepare_config(settings, enabled=True)
    state = bc.empty_state()
    ds = bc.destination_state(state, dest["id"])
    ds["check_error"] = "check failed"
    bc.save_state(settings.data_dir, state)
    assert sched.attention_now(settings, now=now) is True


def test_overdue_uses_now_zone_for_slots() -> None:
    berlin = ZoneInfo("Europe/Berlin")
    schedule = _schedule(frequency="daily", time="03:00", alert_after_days=1)
    dest = _dest(created_at="2025-01-01T00:00:00+00:00")
    # Last success Jan 8 04:00 Berlin (03:00 UTC); first missed slot is Jan 9
    # 03:00 Berlin (02:00 UTC). At Jan 10 03:30 Berlin that is > 1 day ago.
    state = {"last_success_at": "2025-01-08T03:00:00+00:00"}
    now = datetime(2025, 1, 10, 3, 30, tzinfo=berlin)
    assert sched.destination_overdue(dest, state, schedule, now, key_ready=True) is True
    just_before = datetime(2025, 1, 10, 2, 59, tzinfo=berlin)
    assert sched.destination_overdue(dest, state, schedule, just_before, key_ready=True) is False


def test_scheduler_start_cleans_leftovers_in_thread(tmp_path: Path, monkeypatch) -> None:
    import threading
    from backend import backup_config as bc
    from backend import backup_engine as be

    settings = _settings(tmp_path)
    data_dir = Path(settings.data_dir)
    data_dir.mkdir()
    bc.ensure_backup_dir(data_dir)
    staging = data_dir / "tmp" / "backup-staging"
    staging.mkdir(parents=True)
    (staging / "junk").write_text("junk", encoding="utf-8")
    calls: list[str] = []

    import backend.backup_scheduler as module

    real_cleanup = module.cleanup_leftovers

    def recording_cleanup(settings_arg):
        calls.append(threading.current_thread().name)
        return real_cleanup(settings_arg)

    monkeypatch.setattr(module, "cleanup_leftovers", recording_cleanup)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    scheduler = sched.BackupScheduler(settings, clock=lambda: now, interval=10.0)

    async def scenario() -> None:
        scheduler.start()
        for _ in range(100):
            if not staging.exists():
                break
            await asyncio.sleep(0.01)
        await scheduler.stop()

    asyncio.run(scenario())
    assert calls
    assert calls[0] != threading.main_thread().name
    assert not staging.exists()


def test_running_reports_destination_being_worked_on(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    data_dir = Path(settings.data_dir)
    config = bc.ensure_config(data_dir)
    key = bc.set_generated_key(data_dir)
    bc.confirm_recovery_key(data_dir, key.split("-")[-1])
    repo = tmp_path / "repo"
    repo.mkdir()
    destinations = [
        bc.new_destination_record(
            data_dir,
            {"name": f"USB{i}", "kind": "local", "path": str(repo / f"store{i}")},
        )
        for i in range(2)
    ]
    config = bc.load_config(data_dir)
    config["destinations"] = destinations
    config["schedule"]["enabled"] = True
    bc.save_config(data_dir, config)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    observed: list[str] = []
    scheduler = sched.BackupScheduler(settings, clock=lambda: now)

    def fake_backup(settings_arg, destination_ids=None, *, cancel_token=None, now=None, progress=None):
        for dest_id in destination_ids or []:
            if progress is not None:
                progress(dest_id)
            observed.append(scheduler.running["destination_id"])
            state = bc.load_state(settings_arg.data_dir)
            ds = bc.destination_state(state, dest_id)
            ds["last_success_at"] = be._now_iso(now)
            ds["last_backup_at"] = be._now_iso(now)
            bc.save_state(settings_arg.data_dir, state)
        return [
            {"destination_id": dest_id, "ok": True, "changed": True}
            for dest_id in destination_ids or []
        ]

    import backend.backup_scheduler as module

    monkeypatch.setattr(module, "run_backup_pass", fake_backup)
    asyncio.run(scheduler.tick(now))
    assert observed == [destinations[0]["id"], destinations[1]["id"]]
    assert scheduler.running is None


@pytest.mark.parametrize("damaged", ["config", "state", "key"])
def test_damaged_files_make_attention_true(tmp_path: Path, damaged: str) -> None:
    settings = _settings(tmp_path)
    data_dir = Path(settings.data_dir)
    config = bc.ensure_config(data_dir)
    key = bc.set_generated_key(data_dir)
    bc.confirm_recovery_key(data_dir, key.split("-")[-1])
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")}
    )
    config = bc.load_config(data_dir)
    config["destinations"] = [dest]
    bc.save_config(data_dir, config)
    bc.save_state(data_dir, bc.empty_state())
    if damaged == "config":
        bc.config_path(data_dir).write_text("{bad", encoding="utf-8")
    elif damaged == "state":
        bc.state_path(data_dir).write_text("{bad", encoding="utf-8")
    else:
        bc.key_path(data_dir).write_text("not a key", encoding="utf-8")
    flags = sched.backup_system_flags(settings)
    assert flags[1] is True
    assert flags[0] is False if damaged in ("config", "key") else flags[0] is True


def test_dst_new_york_wall_clock_regressions_compare_by_utc_instant() -> None:
    ny = ZoneInfo("America/New_York")
    spring_now = datetime(2026, 3, 8, 3, 15, tzinfo=ny)
    spring_schedule = _schedule(frequency="daily", time="02:30")
    latest = sched.latest_slot_at_or_before(spring_schedule, spring_now)
    nxt = sched.next_slot(spring_schedule, spring_now)
    assert latest.astimezone(UTC) <= spring_now.astimezone(UTC) < nxt.astimezone(UTC)
    dest = {"id": "d1", "enabled": True, "created_at": spring_now.isoformat()}
    state = {"last_success_at": spring_now.isoformat()}
    assert sched.backup_due(dest, state, spring_schedule, spring_now, key_ready=True) is False

    fall_now = datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=1)
    fall_schedule = _schedule(frequency="daily", time="01:30")
    latest_fall = sched.latest_slot_at_or_before(fall_schedule, fall_now)
    next_fall = sched.next_slot(fall_schedule, fall_now)
    assert latest_fall.astimezone(UTC) <= fall_now.astimezone(UTC)
    assert next_fall.astimezone(UTC) > fall_now.astimezone(UTC)


def test_slot_properties_around_dst_changes_by_utc_instant() -> None:
    cases = [
        (ZoneInfo("America/New_York"), datetime(2026, 3, 8)),
        (ZoneInfo("America/New_York"), datetime(2026, 11, 1)),
        (ZoneInfo("Europe/Berlin"), datetime(2026, 3, 29)),
        (ZoneInfo("Europe/Berlin"), datetime(2026, 10, 25)),
        (ZoneInfo("Australia/Lord_Howe"), datetime(2026, 4, 5)),
        (ZoneInfo("Australia/Lord_Howe"), datetime(2026, 10, 4)),
    ]
    frequencies = [
        ("every_6_hours", "03:17"),
        ("daily", "02:30"),
        ("weekly", "01:30"),
    ]
    for tz, day in cases:
        start = datetime(day.year, day.month, day.day, tzinfo=tz) - timedelta(hours=24)
        steps = 48 * 4
        for step in range(steps + 1):
            now = start + timedelta(minutes=15 * step)
            for frequency, time_value in frequencies:
                schedule = _schedule(
                    frequency=frequency,
                    time=time_value,
                    weekday=day.weekday(),
                    enabled=True,
                )
                latest = sched.latest_slot_at_or_before(schedule, now)
                nxt = sched.next_slot(schedule, now)
                now_utc = now.astimezone(UTC)
                assert latest.astimezone(UTC) <= now_utc < nxt.astimezone(UTC), (
                    tz,
                    now,
                    frequency,
                    latest,
                    nxt,
                )
                dest = {"id": "d1", "enabled": True, "created_at": now.isoformat()}
                state = {"last_success_at": now.isoformat()}
                assert (
                    sched.backup_due(
                        dest, state, schedule, now, key_ready=True
                    )
                    is False
                )
