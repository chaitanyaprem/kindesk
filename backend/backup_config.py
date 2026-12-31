"""Backup configuration, recovery key and per-destination state.

Everything lives under ``<data_dir>/backup/`` (0700, files 0600). Reading the
status of an unconfigured install never creates the directory or any file, and
nothing here is stored in SQLite: writing to the vault database would change it
and defeat the unchanged check.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import secrets
import stat
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import vault

_DIR_MODE = 0o700
_FILE_MODE = 0o600

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_INSTALL_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")
_SFTP_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SFTP_HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BUCKET_RE = re.compile(r"^[a-z0-9.-]{3,63}$")
_RCLONE_REMOTE_RE = re.compile(r"^[A-Za-z0-9_. -]+$")
_S3_PREFIX_RE = re.compile(r"^[A-Za-z0-9._/-]*$")
_REGION_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_FIELD_CHARS = re.compile(r"^[A-Za-z0-9._/@+=,-]+$")

DEFAULT_SCHEDULE: dict = {
    "enabled": True,
    "frequency": "daily",
    "time": "03:00",
    "weekday": 6,
    "keep_daily": 7,
    "keep_weekly": 4,
    "keep_monthly": 6,
    "alert_after_days": 3,
}

_FREQUENCIES = ("every_6_hours", "daily", "weekly")

_DATA_LOCK = threading.RLock()


def data_lock() -> threading.RLock:
    """One in-process lock for read-modify-write of config/state files."""
    return _DATA_LOCK


class BackupError(Exception):
    """A backup failure whose message is a plain sentence safe to show."""


class BackupConfigError(BackupError):
    """The backup config/key/state file exists but cannot be read."""


class BackupValidationError(BackupError):
    """A supplied destination or schedule value is not acceptable."""


class KeyAlreadyReadyError(BackupError):
    """A ready recovery key must not be replaced."""


class KeyNotReadyError(BackupError):
    """An operation needs a confirmed recovery key."""


class BackupBusyError(BackupError):
    """Another backup operation is already running."""


class KeyRequiredError(BackupError):
    """A new key cannot be generated while destinations still exist."""


def backup_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / "backup"


def config_path(data_dir: Path | str) -> Path:
    return backup_dir(data_dir) / "config.json"


def key_path(data_dir: Path | str) -> Path:
    return backup_dir(data_dir) / "key"


def state_path(data_dir: Path | str) -> Path:
    return backup_dir(data_dir) / "state.json"


def rclone_config_path(settings) -> Path:
    configured = getattr(settings, "rclone_config", "") or ""
    if configured:
        return Path(configured)
    return backup_dir(settings.data_dir) / "rclone.conf"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_backup_dir(data_dir: Path | str) -> Path:
    """Create ``<data_dir>/backup`` as a private 0700 directory."""
    path = backup_dir(data_dir)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        path.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        os.chmod(path, _DIR_MODE)
        return path
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise BackupConfigError("The backup folder is not a safe directory.")
    if st.st_uid != os.geteuid():
        raise BackupConfigError("The backup folder belongs to another user.")
    if stat.S_IMODE(st.st_mode) != _DIR_MODE:
        os.chmod(path, _DIR_MODE)
    return path


def _read_private_text(path: Path, *, missing_ok: bool) -> str | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise BackupConfigError("A backup file is missing.") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise BackupConfigError("A backup file is not a regular file.")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError:
        raise BackupConfigError("A backup file could not be read.") from None
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    except OSError:
        raise BackupConfigError("A backup file could not be read.") from None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BackupConfigError("A backup file is damaged and could not be read.") from None


def _load_json(path: Path, missing_ok: bool) -> dict | None:
    text = _read_private_text(path, missing_ok=missing_ok)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise BackupConfigError("A backup settings file is damaged and could not be read.") from None
    if not isinstance(data, dict):
        raise BackupConfigError("A backup settings file is damaged and could not be read.")
    return data


def _save_json(path: Path, data: dict) -> None:
    ensure_backup_dir(path.parent.parent)
    payload = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False).encode("utf-8")
    vault.write_private_bytes(path, payload)
    try:
        os.chmod(path, _FILE_MODE)
    except OSError:
        pass


def default_config() -> dict:
    return {
        "version": 1,
        "install_id": secrets.token_hex(8),
        "schedule": dict(DEFAULT_SCHEDULE),
        "destinations": [],
        "key_confirmed": False,
    }


def _validate_loaded_config(data: dict) -> dict:
    install_id = data.get("install_id")
    if not isinstance(install_id, str) or not _INSTALL_ID_RE.fullmatch(install_id):
        raise BackupConfigError("The backup settings file is damaged and could not be read.")
    schedule = data.get("schedule")
    if not isinstance(schedule, dict):
        raise BackupConfigError("The backup settings file is damaged and could not be read.")
    try:
        schedule = validate_schedule(schedule)
    except BackupValidationError:
        raise BackupConfigError("The backup settings file is damaged and could not be read.") from None
    destinations = data.get("destinations")
    if not isinstance(destinations, list):
        raise BackupConfigError("The backup settings file is damaged and could not be read.")
    seen_ids: set[str] = set()
    seen_locations: set[tuple] = set()
    clean_destinations: list[dict] = []
    for item in destinations:
        if not isinstance(item, dict):
            raise BackupConfigError("The backup settings file is damaged and could not be read.")
        try:
            record = _validate_stored_destination(item)
        except BackupValidationError:
            raise BackupConfigError("The backup settings file is damaged and could not be read.") from None
        if record["id"] in seen_ids:
            raise BackupConfigError("The backup settings file is damaged and could not be read.")
        seen_ids.add(record["id"])
        loc = location_key(record)
        if loc in seen_locations:
            raise BackupConfigError("The backup settings file is damaged and could not be read.")
        seen_locations.add(loc)
        clean_destinations.append(record)
    key_confirmed = data.get("key_confirmed", False)
    if not isinstance(key_confirmed, bool):
        raise BackupConfigError("The backup settings file is damaged and could not be read.")
    return {
        "version": 1,
        "install_id": install_id,
        "schedule": schedule,
        "destinations": clean_destinations,
        "key_confirmed": key_confirmed,
    }


def load_config(data_dir: Path | str) -> dict | None:
    """Return the stored config, or ``None`` on an unconfigured install.

    Never creates a directory or file. A damaged file raises ``BackupConfigError``.
    """
    data = _load_json(config_path(data_dir), missing_ok=True)
    if data is None:
        return None
    return _validate_loaded_config(data)


def save_config(data_dir: Path | str, config: dict) -> dict:
    clean = _validate_loaded_config(config)
    with _DATA_LOCK:
        _save_json(config_path(data_dir), clean)
    return clean


def ensure_config(data_dir: Path | str) -> dict:
    with _DATA_LOCK:
        existing = load_config(data_dir)
        if existing is not None:
            return existing
        fresh = default_config()
        return save_config(data_dir, fresh)


# ---------------------------------------------------------------------------
# Recovery key (Crockford base32, 160 bits, 8 groups of 4)
# ---------------------------------------------------------------------------


def normalize_recovery_key(value: str) -> str:
    """Normalise a recovery key or raise ``ValueError`` when it is invalid."""
    if not isinstance(value, str):
        raise ValueError("The recovery key is not valid.")
    cleaned_chars: list[str] = []
    for raw in value:
        if raw in " -":
            continue
        ch = raw.upper()
        if ch in ("I", "L"):
            ch = "1"
        elif ch == "O":
            ch = "0"
        cleaned_chars.append(ch)
    cleaned = "".join(cleaned_chars)
    if len(cleaned) != 32 or any(ch not in _CROCKFORD for ch in cleaned):
        raise ValueError("The recovery key is not valid.")
    return "-".join(cleaned[i : i + 4] for i in range(0, 32, 4))


def generate_recovery_key() -> str:
    """Return 160 random bits as 8 Crockford base32 groups joined by dashes."""
    value = int.from_bytes(secrets.token_bytes(20), "big")
    chars: list[str] = []
    for shift in range(155, -1, -5):
        chars.append(_CROCKFORD[(value >> shift) & 31])
    text = "".join(chars)
    return "-".join(text[i : i + 4] for i in range(0, 32, 4))


def read_recovery_key(data_dir: Path | str) -> str | None:
    text = _read_private_text(key_path(data_dir), missing_ok=True)
    if text is None:
        return None
    try:
        return normalize_recovery_key(text.strip())
    except ValueError:
        raise BackupConfigError("The recovery key file is damaged and could not be read.") from None


def key_status(data_dir: Path | str, config: dict | None = None) -> str:
    """Return ``none``, ``unconfirmed`` or ``ready`` without creating anything."""
    if read_recovery_key(data_dir) is None:
        return "none"
    if config is None:
        config = load_config(data_dir)
    if config is None:
        return "unconfirmed"
    return "ready" if config.get("key_confirmed") else "unconfirmed"


def set_generated_key(data_dir: Path | str) -> str:
    """Generate and store a new unconfirmed key, replacing an unconfirmed one."""
    with _DATA_LOCK:
        config = load_config(data_dir)
        status = key_status(data_dir, config)
        if status == "ready":
            raise KeyAlreadyReadyError("A recovery key is already set up.")
        if config is not None and config.get("destinations"):
            raise KeyRequiredError("Enter your saved recovery key to continue.")
        config = ensure_config(data_dir)
        key = generate_recovery_key()
        ensure_backup_dir(data_dir)
        vault.write_private_bytes(key_path(data_dir), key.encode("ascii"))
        try:
            os.chmod(key_path(data_dir), _FILE_MODE)
        except OSError:
            pass
        config["key_confirmed"] = False
        save_config(data_dir, config)
        return key


def import_recovery_key(data_dir: Path | str, raw_key: str) -> str:
    """Import a key, store it normalised and mark it ready immediately."""
    with _DATA_LOCK:
        config = load_config(data_dir)
        status = key_status(data_dir, config)
        if status == "ready":
            raise KeyAlreadyReadyError("A recovery key is already set up.")
        key = normalize_recovery_key(raw_key)
        config = ensure_config(data_dir)
        ensure_backup_dir(data_dir)
        vault.write_private_bytes(key_path(data_dir), key.encode("ascii"))
        try:
            os.chmod(key_path(data_dir), _FILE_MODE)
        except OSError:
            pass
        config["key_confirmed"] = True
        save_config(data_dir, config)
        return key


def normalize_last_group(value: str) -> str:
    if not isinstance(value, str):
        return ""
    chars: list[str] = []
    for raw in value:
        if raw in " -":
            continue
        ch = raw.upper()
        if ch in ("I", "L"):
            ch = "1"
        elif ch == "O":
            ch = "0"
        chars.append(ch)
    return "".join(chars)


def confirm_recovery_key(data_dir: Path | str, last_group: str) -> bool:
    with _DATA_LOCK:
        key = read_recovery_key(data_dir)
        if key is None:
            raise KeyNotReadyError("No recovery key has been set up yet.")
        expected = key.replace("-", "")[-4:]
        provided = normalize_last_group(last_group)
        if not hmac.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        ):
            return False
        config = ensure_config(data_dir)
        config["key_confirmed"] = True
        save_config(data_dir, config)
        return True


def get_restic_password(data_dir: Path | str) -> str:
    key = read_recovery_key(data_dir)
    if key is None:
        raise KeyNotReadyError("No recovery key has been set up yet.")
    return key


# ---------------------------------------------------------------------------
# State (per destination results)
# ---------------------------------------------------------------------------


def empty_state() -> dict:
    return {"version": 1, "destinations": {}}


def empty_destination_state() -> dict:
    return {
        "last_success_at": None,
        "last_backup_at": None,
        "last_verified_at": None,
        "fingerprint": None,
        "snapshot_id": None,
        "backup_error": None,
        "backup_error_at": None,
        "check_error": None,
        "check_error_at": None,
        "cleanup_error": None,
        "cleanup_error_at": None,
        "failure_count": 0,
        "next_retry_at": None,
        "next_check_at": None,
        "check_subset": 1,
    }


def load_state(data_dir: Path | str) -> dict:
    data = _load_json(state_path(data_dir), missing_ok=True)
    if data is None:
        return empty_state()
    if not isinstance(data.get("destinations"), dict):
        raise BackupConfigError("The backup state file is damaged and could not be read.")
    destinations: dict[str, dict] = {}
    for dest_id, raw in data["destinations"].items():
        if not isinstance(dest_id, str) or not isinstance(raw, dict):
            raise BackupConfigError("The backup state file is damaged and could not be read.")
        merged = empty_destination_state()
        merged.update(raw)
        for str_key in (
            "last_success_at",
            "last_backup_at",
            "last_verified_at",
            "fingerprint",
            "snapshot_id",
            "backup_error",
            "backup_error_at",
            "check_error",
            "check_error_at",
            "cleanup_error",
            "cleanup_error_at",
            "next_retry_at",
            "next_check_at",
        ):
            if merged.get(str_key) is not None and not isinstance(merged.get(str_key), str):
                raise BackupConfigError("The backup state file is damaged and could not be read.")
        if not isinstance(merged.get("failure_count"), int):
            raise BackupConfigError("The backup state file is damaged and could not be read.")
        subset = merged.get("check_subset")
        if (
            isinstance(subset, bool)
            or not isinstance(subset, int)
            or not 1 <= subset <= 12
        ):
            raise BackupConfigError("The backup state file is damaged and could not be read.")
        destinations[dest_id] = merged
    return {"version": 1, "destinations": destinations}


def save_state(data_dir: Path | str, state: dict) -> None:
    with _DATA_LOCK:
        _save_json(state_path(data_dir), state)


def destination_state(state: dict, dest_id: str) -> dict:
    existing = state.setdefault("destinations", {}).get(dest_id)
    if existing is None:
        existing = empty_destination_state()
        state["destinations"][dest_id] = existing
    else:
        merged = empty_destination_state()
        merged.update(existing)
        state["destinations"][dest_id] = merged
        existing = merged
    return existing


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_schedule(schedule: dict) -> dict:
    if not isinstance(schedule, dict):
        raise BackupValidationError("The backup schedule is not valid.")
    required = set(DEFAULT_SCHEDULE)
    if set(schedule) - required or required - set(schedule):
        raise BackupValidationError("The backup schedule is not valid.")
    enabled = schedule["enabled"]
    if not isinstance(enabled, bool):
        raise BackupValidationError("The schedule enabled flag must be true or false.")
    frequency = schedule["frequency"]
    if frequency not in _FREQUENCIES:
        raise BackupValidationError("The backup frequency is not valid.")
    time_value = schedule["time"]
    if not isinstance(time_value, str) or not _TIME_RE.fullmatch(time_value):
        raise BackupValidationError("The backup time must be HH:MM in 24-hour time.")
    weekday = schedule["weekday"]
    if isinstance(weekday, bool) or not isinstance(weekday, int) or not 0 <= weekday <= 6:
        raise BackupValidationError("The backup weekday must be between 0 and 6.")
    limits = {
        "keep_daily": 365,
        "keep_weekly": 260,
        "keep_monthly": 240,
    }
    clean: dict = {
        "enabled": enabled,
        "frequency": frequency,
        "time": time_value,
        "weekday": weekday,
    }
    for field, maximum in limits.items():
        value = schedule[field]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
            raise BackupValidationError("The backup retention values are not valid.")
        clean[field] = value
    if clean["keep_daily"] == 0 and clean["keep_weekly"] == 0 and clean["keep_monthly"] == 0:
        raise BackupValidationError("At least one retention count must be greater than zero.")
    alert = schedule["alert_after_days"]
    if isinstance(alert, bool) or not isinstance(alert, int) or not 1 <= alert <= 60:
        raise BackupValidationError("The overdue warning must be between 1 and 60 days.")
    clean["alert_after_days"] = alert
    return clean


def _check_common(value: object, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise BackupValidationError(f"{label} is not valid.")
    if not allow_empty and value == "":
        raise BackupValidationError(f"{label} is required.")
    if value.startswith("-"):
        raise BackupValidationError(f"{label} must not start with a dash.")
    if any(ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch).startswith("C") for ch in value):
        raise BackupValidationError(f"{label} contains a control character.")
    return value


def _validate_heartbeat_url(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BackupValidationError("The heartbeat URL is not valid.")
    if value == "":
        return None
    text = _check_common(value, "The heartbeat URL")
    if len(text) > 500:
        raise BackupValidationError("The heartbeat URL is too long.")
    try:
        parsed = urlsplit(text)
        hostname = parsed.hostname
        parsed.port
    except ValueError:
        raise BackupValidationError("The heartbeat URL is not valid.") from None
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not hostname:
        raise BackupValidationError("The heartbeat URL must start with http:// or https://.")
    return text


def local_path_overlaps_vault(data_dir: Path | str, path: str) -> bool:
    """True when the resolved path is inside, equal to or contains the vault."""
    try:
        normalized = os.path.normpath(path)
        resolved = Path(normalized).resolve(strict=False)
        root = Path(data_dir).resolve(strict=False)
    except OSError:
        return True
    return (
        resolved == root
        or resolved.is_relative_to(root)
        or root.is_relative_to(resolved)
    )


def _validate_local_path(data_dir: Path | str | None, value: object) -> str:
    text = _check_common(value, "The folder path")
    normalized = os.path.normpath(text)
    if not Path(normalized).is_absolute():
        raise BackupValidationError("The backup folder must be an absolute path.")
    if data_dir is not None and local_path_overlaps_vault(data_dir, normalized):
        raise BackupValidationError("The backup folder must be outside the KinDesk vault.")
    return normalized


def _validate_sftp_host(value: object) -> str:
    text = _check_common(value, "The SSH host")
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1]
        try:
            return str(ipaddress.IPv6Address(inner))
        except ValueError:
            raise BackupValidationError("The SSH host is not valid.") from None
    if ":" in text:
        try:
            return str(ipaddress.IPv6Address(text))
        except ValueError:
            raise BackupValidationError("The SSH host is not valid.") from None
    if not _SFTP_HOST_RE.fullmatch(text):
        raise BackupValidationError("The SSH host is not valid.")
    return text


def _validate_sftp_user(value: object) -> str | None:
    if value is None or value == "":
        return None
    text = _check_common(value, "The SSH user")
    if not _SFTP_USER_RE.fullmatch(text):
        raise BackupValidationError("The SSH user is not valid.")
    return text


def _validate_sftp_port(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise BackupValidationError("The SSH port must be a number between 1 and 65535.")
    if not 1 <= value <= 65535:
        raise BackupValidationError("The SSH port must be between 1 and 65535.")
    return value


def _validate_sftp_path(value: object) -> str:
    text = _check_common(value, "The remote folder path")
    if not text.startswith("/"):
        raise BackupValidationError("The remote folder must be an absolute path.")
    forbidden = set(";&|`$()<>\\'\"*?[]{}~!#%")
    if any(ch in forbidden for ch in text):
        raise BackupValidationError("The remote folder path contains unsafe characters.")
    if not _SAFE_FIELD_CHARS.fullmatch(text):
        raise BackupValidationError("The remote folder path contains unsafe characters.")
    return text


def _validate_s3_endpoint(value: object) -> str:
    text = _check_common(value, "The S3 endpoint")
    try:
        parsed = urlsplit(text)
        hostname = parsed.hostname
        parsed.port
    except ValueError:
        raise BackupValidationError("The S3 endpoint is not valid.") from None
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not hostname:
        raise BackupValidationError("The S3 endpoint must start with http:// or https://.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise BackupValidationError("The S3 endpoint must not include credentials.")
    if parsed.query or parsed.fragment or "?" in text or "#" in text:
        raise BackupValidationError("The S3 endpoint must not include a query or fragment.")
    if parsed.path not in ("", "/"):
        raise BackupValidationError("The S3 endpoint must not include a path.")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, "", "", ""))


def _validate_s3_bucket(value: object) -> str:
    text = _check_common(value, "The S3 bucket")
    if not _BUCKET_RE.fullmatch(text):
        raise BackupValidationError("The S3 bucket name is not valid.")
    return text


def _validate_s3_prefix(value: object) -> str:
    if value is None or value == "":
        return ""
    text = _check_common(value, "The S3 prefix")
    if not _S3_PREFIX_RE.fullmatch(text):
        raise BackupValidationError("The S3 prefix contains unsafe characters.")
    stripped = text.strip("/")
    if any(part in ("..", ".") for part in stripped.split("/") if part):
        raise BackupValidationError("The S3 prefix must not contain relative path parts.")
    return stripped


def _validate_region(value: object) -> str | None:
    if value is None or value == "":
        return None
    text = _check_common(value, "The S3 region")
    if not _REGION_RE.fullmatch(text):
        raise BackupValidationError("The S3 region is not valid.")
    return text


def _validate_credential(value: object, label: str) -> str:
    text = _check_common(value, label)
    if len(text) > 1024:
        raise BackupValidationError(f"{label} is too long.")
    return text


def _validate_rclone_remote(value: object) -> str:
    text = _check_common(value, "The rclone remote name")
    if ":" in text or not _RCLONE_REMOTE_RE.fullmatch(text) or not text.strip():
        raise BackupValidationError("The rclone remote name is not valid.")
    return text


def _validate_rclone_path(value: object) -> str:
    if value is None or value == "":
        return ""
    text = _check_common(value, "The rclone folder path")
    if ":" in text:
        raise BackupValidationError("The rclone folder path must not contain a colon.")
    parts = text.split("/")
    if any(part == ".." for part in parts):
        raise BackupValidationError("The rclone folder path must not contain '..'.")
    return text


def _validate_name(value: object) -> str:
    text = _check_common(value, "The destination name")
    stripped = text.strip()
    if not 1 <= len(stripped) <= 60:
        raise BackupValidationError("The destination name must be 1 to 60 characters.")
    return stripped


def _validate_kind_fields(data: dict) -> dict:
    kind = data.get("kind")
    if kind not in ("local", "sftp", "s3", "rclone"):
        raise BackupValidationError("The backup type is not valid.")
    out: dict = {"kind": kind}
    if kind == "local":
        data_dir = data.get("_data_dir")
        out["path"] = _validate_local_path(data_dir, data.get("path"))
    elif kind == "sftp":
        out["host"] = _validate_sftp_host(data.get("host"))
        out["user"] = _validate_sftp_user(data.get("user"))
        out["port"] = _validate_sftp_port(data.get("port"))
        out["path"] = _validate_sftp_path(data.get("path"))
    elif kind == "s3":
        out["endpoint"] = _validate_s3_endpoint(data.get("endpoint"))
        out["bucket"] = _validate_s3_bucket(data.get("bucket"))
        out["prefix"] = _validate_s3_prefix(data.get("prefix"))
        out["region"] = _validate_region(data.get("region"))
        out["access_key"] = _validate_credential(data.get("access_key"), "The S3 access key")
        out["secret_key"] = _validate_credential(data.get("secret_key"), "The S3 secret key")
    else:
        out["remote"] = _validate_rclone_remote(data.get("remote"))
        out["path"] = _validate_rclone_path(data.get("path"))
    out["heartbeat_url"] = _validate_heartbeat_url(data.get("heartbeat_url"))
    return out


def validate_new_destination(data_dir: Path | str, data: dict) -> dict:
    """Validate a ``BackupTargetInput``-shaped dict and return its stored fields."""
    if not isinstance(data, dict):
        raise BackupValidationError("The backup destination is not valid.")
    name = _validate_name(data.get("name"))
    kind_data = dict(data)
    kind_data["_data_dir"] = str(data_dir)
    fields = _validate_kind_fields(kind_data)
    return {"name": name, **fields}


def _validate_stored_destination(record: dict) -> dict:
    if not isinstance(record, dict):
        raise BackupValidationError("The backup destination is not valid.")
    dest_id = record.get("id")
    if not isinstance(dest_id, str) or not dest_id or any(c not in "0123456789abcdef" for c in dest_id):
        raise BackupValidationError("The backup destination id is not valid.")
    kind_data = dict(record)
    kind_data["_data_dir"] = None
    fields = _validate_kind_fields(kind_data)
    name = _validate_name(record.get("name"))
    enabled = record.get("enabled", True)
    if not isinstance(enabled, bool):
        raise BackupValidationError("The backup destination enabled flag is not valid.")
    created_at = record.get("created_at")
    if not isinstance(created_at, str) or not created_at:
        raise BackupValidationError("The backup destination timestamp is not valid.")
    return {
        "id": dest_id,
        "name": name,
        **fields,
        "enabled": enabled,
        "created_at": created_at,
    }


def new_destination_record(data_dir: Path | str, payload: dict) -> dict:
    fields = validate_new_destination(data_dir, payload)
    return {
        "id": secrets.token_hex(8),
        "name": fields["name"],
        **{k: v for k, v in fields.items() if k != "name"},
        "enabled": True,
        "created_at": _now_iso(),
    }


def update_destination_record(
    data_dir: Path | str,
    record: dict,
    updates: dict,
    *,
    other_destinations: list[dict] | None = None,
) -> dict:
    updated = dict(record)
    if "name" in updates:
        updated["name"] = _validate_name(updates["name"])
    if "enabled" in updates:
        if not isinstance(updates["enabled"], bool):
            raise BackupValidationError("The enabled flag must be true or false.")
        updated["enabled"] = updates["enabled"]
    if "heartbeat_url" in updates:
        updated["heartbeat_url"] = _validate_heartbeat_url(updates["heartbeat_url"])
    if "access_key" in updates:
        if record.get("kind") != "s3":
            raise BackupValidationError("Only S3 destinations have an access key.")
        updated["access_key"] = _validate_credential(updates["access_key"], "The S3 access key")
    if "secret_key" in updates:
        if record.get("kind") != "s3":
            raise BackupValidationError("Only S3 destinations have a secret key.")
        updated["secret_key"] = _validate_credential(updates["secret_key"], "The S3 secret key")
    clean = _validate_stored_destination(updated)
    for other in other_destinations or []:
        if other.get("id") == clean["id"]:
            continue
        if location_key(other) == location_key(clean):
            raise BackupValidationError("Another destination already uses that location.")
        if str(other.get("name", "")).strip().casefold() == clean["name"].casefold():
            raise BackupValidationError("Another destination already uses that name.")
    return clean


def location_key(dest: dict) -> tuple:
    kind = dest.get("kind")
    if kind == "local":
        return ("local", dest.get("path"))
    if kind == "sftp":
        return (
            "sftp",
            dest.get("user") or "",
            dest.get("host") or "",
            str(dest.get("port") or ""),
            dest.get("path") or "",
        )
    if kind == "s3":
        return (
            "s3",
            dest.get("endpoint") or "",
            dest.get("bucket") or "",
            dest.get("prefix") or "",
        )
    return ("rclone", dest.get("remote") or "", dest.get("path") or "")


def display_location(dest: dict) -> str:
    kind = dest.get("kind")
    if kind == "local":
        return str(dest.get("path") or "")
    if kind == "sftp":
        host = str(dest.get("host") or "")
        host_display = f"[{host}]" if ":" in host else host
        user = dest.get("user")
        auth = f"{user}@" if user else ""
        port = dest.get("port")
        port_part = f":{port}" if port else ""
        return f"{auth}{host_display}{port_part}:{dest.get('path') or ''}"
    if kind == "s3":
        prefix = dest.get("prefix") or ""
        suffix = f"/{prefix}" if prefix else ""
        return f"{dest.get('endpoint')}/{dest.get('bucket')}{suffix}"
    return f"{dest.get('remote')}:{dest.get('path') or ''}"


def find_destination(config: dict, dest_id_or_name: str) -> dict | None:
    for dest in config.get("destinations", []):
        if dest.get("id") == dest_id_or_name or dest.get("name") == dest_id_or_name:
            return dest
    return None
