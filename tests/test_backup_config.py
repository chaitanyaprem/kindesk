"""Backup configuration, key format, validation and private storage."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend.config import Settings


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_unconfigured_install_creates_nothing(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    data_dir.mkdir()
    assert bc.load_config(data_dir) is None
    assert bc.key_status(data_dir) == "none"
    assert bc.load_state(data_dir) == bc.empty_state()
    assert not bc.backup_dir(data_dir).exists()
    assert list(data_dir.iterdir()) == []


def test_default_schedule_matches_contract(tmp_path: Path) -> None:
    config = bc.ensure_config(tmp_path / "vault")
    assert config["schedule"] == bc.DEFAULT_SCHEDULE
    assert config["schedule"] == {
        "enabled": True,
        "frequency": "daily",
        "time": "03:00",
        "weekday": 6,
        "keep_daily": 7,
        "keep_weekly": 4,
        "keep_monthly": 6,
        "alert_after_days": 3,
    }
    assert len(config["install_id"]) == 16
    assert all(ch in "0123456789abcdef" for ch in config["install_id"])


def test_private_modes_for_backup_files(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    key = bc.set_generated_key(data_dir)
    bc.confirm_recovery_key(data_dir, key.split("-")[-1])
    bc.save_state(data_dir, bc.empty_state())
    assert _mode(bc.backup_dir(data_dir)) == 0o700
    for path in (bc.config_path(data_dir), bc.key_path(data_dir), bc.state_path(data_dir)):
        assert _mode(path) == 0o600


def test_recovery_key_generation_normalisation_and_confirmation(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    key = bc.set_generated_key(data_dir)
    groups = key.split("-")
    assert len(groups) == 8 and all(len(group) == 4 for group in groups)
    assert all(ch in "0123456789ABCDEFGHJKMNPQRSTVWXYZ" for ch in key.replace("-", ""))
    assert bc.key_status(data_dir) == "unconfirmed"
    assert bc.read_recovery_key(data_dir) == key

    # Import accepts lower case, spaces, missing dashes, I/L -> 1 and O -> 0.
    raw = key.replace("-", " ").lower()
    raw = raw.replace("1", "i").replace("0", "o")
    assert bc.normalize_recovery_key(raw) == key
    assert bc.normalize_last_group(raw.split()[-1].replace("1", "i")) == groups[-1]

    assert bc.confirm_recovery_key(data_dir, "XXXX") is False
    assert bc.key_status(data_dir) == "unconfirmed"
    assert bc.confirm_recovery_key(data_dir, groups[-1].lower()) is True
    assert bc.key_status(data_dir) == "ready"

    with pytest.raises(bc.KeyAlreadyReadyError):
        bc.set_generated_key(data_dir)
    with pytest.raises(bc.KeyAlreadyReadyError):
        bc.import_recovery_key(data_dir, bc.generate_recovery_key())


def test_unconfirmed_key_can_be_replaced_import_is_ready(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    first = bc.set_generated_key(data_dir)
    second = bc.set_generated_key(data_dir)
    assert first != second
    assert bc.read_recovery_key(data_dir) == second
    assert bc.key_status(data_dir) == "unconfirmed"

    imported = bc.generate_recovery_key()
    raw = imported.replace("-", "").lower().replace("1", "l")
    bc.import_recovery_key(data_dir, raw)
    assert bc.key_status(data_dir) == "ready"
    assert bc.read_recovery_key(data_dir) == imported


@pytest.mark.parametrize("bad", ["", "short", "0" * 31, "U" * 32, "0" * 33])
def test_invalid_recovery_key_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        bc.normalize_recovery_key(bad)


def test_corrupt_config_raises_clear_error_and_never_resets(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    bc.ensure_config(data_dir)
    bc.config_path(data_dir).write_text("{not json", encoding="utf-8")
    with pytest.raises(bc.BackupConfigError) as exc:
        bc.load_config(data_dir)
    assert "damaged" in str(exc.value)
    assert bc.config_path(data_dir).read_text(encoding="utf-8") == "{not json"

    bc.config_path(data_dir).write_text(json.dumps({"install_id": "nope"}), encoding="utf-8")
    with pytest.raises(bc.BackupConfigError):
        bc.load_config(data_dir)


def test_corrupt_state_and_key_files_raise(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    bc.ensure_backup_dir(data_dir)
    bc.state_path(data_dir).write_text("[]", encoding="utf-8")
    with pytest.raises(bc.BackupConfigError):
        bc.load_state(data_dir)
    bc.key_path(data_dir).write_text("not a key", encoding="utf-8")
    with pytest.raises(bc.BackupConfigError):
        bc.key_status(data_dir)


def test_validate_schedule_rejections() -> None:
    good = dict(bc.DEFAULT_SCHEDULE)
    assert bc.validate_schedule(good) == good
    bad_cases = [
        {"enabled": "yes"},
        {"frequency": "hourly"},
        {"time": "3:00"},
        {"time": "24:00"},
        {"weekday": 7},
        {"keep_daily": -1},
        {"keep_daily": 0, "keep_weekly": 0, "keep_monthly": 0},
        {"alert_after_days": 0},
        {"alert_after_days": 61},
        {"extra": 1},
    ]
    for update in bad_cases:
        bad = dict(good)
        bad.update(update)
        if update == {"extra": 1}:
            bad.pop("extra")
            bad["surprise"] = 1
        with pytest.raises(bc.BackupValidationError):
            bc.validate_schedule(bad)


def _valid(kind: str, data_dir: Path, tmp_path: Path) -> dict:
    outside = tmp_path / "outside-target"
    if kind == "local":
        return {"name": "USB", "kind": "local", "path": str(outside)}
    if kind == "sftp":
        return {
            "name": "SSH",
            "kind": "sftp",
            "host": "backup.example.test",
            "user": "kindesk",
            "port": 2222,
            "path": "/srv/kindesk",
        }
    if kind == "s3":
        return {
            "name": "S3",
            "kind": "s3",
            "endpoint": "https://s3.example.test",
            "bucket": "kindesk-backups",
            "prefix": "household/kindesk",
            "region": "eu-central-1",
            "access_key": "synthetic-access",
            "secret_key": "synthetic-secret",
        }
    return {
        "name": "Rclone",
        "kind": "rclone",
        "remote": "my remote",
        "path": "kindesk/current",
    }


@pytest.mark.parametrize("kind", ["local", "sftp", "s3", "rclone"])
def test_valid_destinations_accepted(kind: str, tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    data_dir.mkdir()
    record = bc.new_destination_record(data_dir, _valid(kind, data_dir, tmp_path))
    assert record["kind"] == kind
    assert record["enabled"] is True
    assert len(record["id"]) == 16
    assert bc.display_location(record)


def test_destination_rejections(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    data_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_symlink = outside / "link-inside"
    outside_symlink.symlink_to(data_dir)

    cases: list[tuple[str, dict]] = [
        ("local", {"path": "relative/folder"}),
        ("local", {"path": str(data_dir)}),
        ("local", {"path": str(data_dir / "inside")}),
        ("local", {"path": str(tmp_path)}),
        ("local", {"path": str(outside_symlink)}),
        ("local", {"path": "-oProxyCommand=evil"}),
        ("local", {"path": str(outside) + "\nnext"}),
        ("sftp", {"host": "-oProxyCommand=evil"}),
        ("sftp", {"host": "bad host"}),
        ("sftp", {"host": "host;rm"}),
        ("sftp", {"user": "bad user"}),
        ("sftp", {"user": "-oProxyCommand=evil"}),
        ("sftp", {"port": 0}),
        ("sftp", {"port": 70000}),
        ("sftp", {"port": True}),
        ("sftp", {"path": "relative"}),
        ("sftp", {"path": "/srv/x;rm -rf /"}),
        ("sftp", {"path": '/srv/"quoted"'}),
        ("sftp", {"path": "/srv/x\nnext"}),
        ("s3", {"endpoint": "https://user:pass@example.test"}),
        ("s3", {"endpoint": "https://example.test?x=1"}),
        ("s3", {"endpoint": "https://example.test#frag"}),
        ("s3", {"endpoint": "ftp://example.test"}),
        ("s3", {"endpoint": "https://example.test/extra"}),
        ("s3", {"bucket": "AB"}),
        ("s3", {"bucket": "Uppercase"}),
        ("s3", {"bucket": "bad_bucket"}),
        ("s3", {"prefix": "../escape"}),
        ("s3", {"prefix": "bad\nprefix"}),
        ("s3", {"prefix": "-danger"}),
        ("s3", {"region": "bad region"}),
        ("s3", {"access_key": "-danger"}),
        ("s3", {"secret_key": "with\nnewline"}),
        ("rclone", {"remote": ":sftp,ssh=evil:"}),
        ("rclone", {"remote": "evil:remote"}),
        ("rclone", {"remote": "-leading"}),
        ("rclone", {"remote": "bad/name"}),
        ("rclone", {"path": "../outside"}),
        ("rclone", {"path": "a:b"}),
        ("rclone", {"path": "with\nnewline"}),
        ("rclone", {"path": "-leading"}),
        ("rclone", {"remote": "ok", "heartbeat_url": "ftp://example.test"}),
        ("rclone", {"remote": "ok", "heartbeat_url": "https://example.test/" + "a" * 500}),
        ("rclone", {"remote": "ok", "heartbeat_url": "https://example.test/\n"}),
        ("rclone", {"remote": "ok", "name": ""}),
        ("rclone", {"remote": "ok", "name": "x" * 61}),
        ("rclone", {"remote": "ok", "name": "bad\nname"}),
        ("rclone", {"remote": "ok", "name": "-leading"}),
    ]
    for kind, update in cases:
        payload = _valid(kind, data_dir, tmp_path)
        payload.update(update)
        with pytest.raises(bc.BackupValidationError):
            bc.new_destination_record(data_dir, payload)


def test_sftp_ipv6_literal_and_unicode_control_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    data_dir.mkdir()
    payload = _valid("sftp", data_dir, tmp_path)
    payload["host"] = "[2001:db8::1]"
    record = bc.new_destination_record(data_dir, payload)
    assert record["host"] == "2001:db8::1"
    payload["host"] = "2001:db8::1"
    assert bc.new_destination_record(data_dir, payload)["host"] == "2001:db8::1"
    payload["host"] = "not-an-ip::1"
    with pytest.raises(bc.BackupValidationError):
        bc.new_destination_record(data_dir, payload)
    payload = _valid("local", data_dir, tmp_path)
    payload["path"] = str(tmp_path / "outside") + "\u202e"
    with pytest.raises(bc.BackupValidationError):
        bc.new_destination_record(data_dir, payload)


def test_duplicate_locations_rejected_when_loading_config(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    config = bc.ensure_config(data_dir)
    one = bc.new_destination_record(
        data_dir, {"name": "one", "kind": "local", "path": str(tmp_path / "repo")}
    )
    two = bc.new_destination_record(
        data_dir, {"name": "two", "kind": "local", "path": str(tmp_path / "repo")}
    )
    config["destinations"] = [one, two]
    with pytest.raises(bc.BackupConfigError):
        bc.save_config(data_dir, config)


def test_destination_record_patch_validation(tmp_path: Path) -> None:
    data_dir = tmp_path / "vault"
    data_dir.mkdir()
    record = bc.new_destination_record(
        data_dir, _valid("s3", data_dir, tmp_path)
    )
    updated = bc.update_destination_record(
        data_dir,
        record,
        {
            "name": "renamed",
            "enabled": False,
            "heartbeat_url": "https://heartbeat.example.test/ping",
            "secret_key": "new-synthetic-secret",
        },
    )
    assert updated["name"] == "renamed"
    assert updated["enabled"] is False
    assert updated["heartbeat_url"].endswith("/ping")
    assert updated["secret_key"] == "new-synthetic-secret"
    cleared = bc.update_destination_record(
        data_dir, updated, {"heartbeat_url": ""}
    )
    assert cleared["heartbeat_url"] is None
    with pytest.raises(bc.BackupValidationError):
        bc.update_destination_record(data_dir, record, {"heartbeat_url": "javascript:alert(1)"})


def test_rclone_config_path_default_and_override(tmp_path: Path) -> None:
    plain = Settings(data_dir=str(tmp_path / "vault"), disable_dotenv=True)
    assert bc.rclone_config_path(plain) == tmp_path / "vault" / "backup" / "rclone.conf"
    custom = Settings(
        data_dir=str(tmp_path / "vault"),
        rclone_config=str(tmp_path / "custom.conf"),
        disable_dotenv=True,
    )
    assert bc.rclone_config_path(custom) == tmp_path / "custom.conf"
