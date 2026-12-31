"""Command building, child processes, error mapping and locks for backups.

Program paths come only from ``Settings`` environment fields. Secrets are passed
to restic through environment variables or the private recovery-key file, never
on the command line. Every child process runs in its own session with stdin
closed, so a shutdown can terminate the whole group.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .backup import _ensure_private_dir
from .backup_config import (
    BackupBusyError,
    BackupError,
    backup_dir,
    ensure_backup_dir,
    key_path,
    rclone_config_path,
)

PROBE_TIMEOUT_SECONDS = 60.0
ADD_TIMEOUT_SECONDS = 90.0
LONG_TIMEOUT_SECONDS = 24 * 60 * 60.0
KILL_GRACE_SECONDS = 5.0
_HEARTBEAT_TIMEOUT_SECONDS = 10.0

_ALLOWED_BASE_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "TMPDIR",
    "SSH_AUTH_SOCK",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

_VERSION_TTL_SECONDS = 60.0
_MISSING_VERSION_TTL_SECONDS = 5.0
_VERSION_CACHE: dict[tuple[str, str], tuple[float, str | None]] = {}
_VERSION_LOCK = threading.Lock()
_monotonic = time.monotonic


class BackupCancelled(BackupError):
    """The operation was stopped because KinDesk is shutting down."""


class BackupBusy(BackupBusyError):
    """Another backup operation already holds the run lock."""


class BackupToolMissing(BackupError):
    """A required command-line tool could not be started."""


class ResticCommandError(BackupError):
    def __init__(
        self,
        message: str,
        result: "ProcessResult | None" = None,
        *,
        code: str = "other",
    ) -> None:
        super().__init__(message)
        self.result = result
        self.code = code


class CancelToken:
    """Cooperative cancellation shared with a running child process."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def is_set(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()


@dataclass
class ProcessResult:
    returncode: int | None
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    cancelled: bool = False
    missing: bool = False
    spawn_error: str | None = None


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------


def _base_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for name in _ALLOWED_BASE_ENV:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    return env


def _safe_cache_dir(settings) -> Path:
    return backup_dir(settings.data_dir) / "cache"


def build_environment(
    settings,
    destination: dict | None,
    *,
    password_file: Path | None = None,
) -> dict[str, str]:
    """Build the minimal child environment. Never includes KINDESK_*."""
    env = _base_env()
    env["RCLONE_CONFIG"] = str(rclone_config_path(settings))
    if destination is not None:
        env["RESTIC_CACHE_DIR"] = str(_safe_cache_dir(settings))
        if password_file is not None:
            env["RESTIC_PASSWORD_FILE"] = str(password_file)
        if destination.get("kind") == "s3":
            env["AWS_ACCESS_KEY_ID"] = str(destination.get("access_key") or "")
            env["AWS_SECRET_ACCESS_KEY"] = str(destination.get("secret_key") or "")
            region = destination.get("region")
            if region:
                env["AWS_DEFAULT_REGION"] = str(region)
    return env


def repository_string(destination: dict) -> str:
    kind = destination.get("kind")
    if kind == "local":
        return str(destination.get("path"))
    if kind == "sftp":
        host = str(destination.get("host") or "")
        host_part = f"[{host}]" if ":" in host else host
        user = destination.get("user")
        auth = f"{user}@" if user else ""
        port = destination.get("port")
        port_part = f":{port}" if port else ""
        return f"sftp://{auth}{host_part}{port_part}/{destination.get('path')}"
    if kind == "s3":
        endpoint = str(destination.get("endpoint") or "").rstrip("/")
        bucket = str(destination.get("bucket") or "")
        prefix = str(destination.get("prefix") or "")
        suffix = f"/{prefix}" if prefix else ""
        return f"s3:{endpoint}/{bucket}{suffix}"
    return f"rclone:{destination.get('remote')}:{destination.get('path') or ''}"


def build_restic_command(
    settings,
    destination: dict,
    args: list[str],
    *,
    password_file: Path | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Return ``(argv, env)`` for one restic invocation."""
    if password_file is None:
        password_file = key_path(settings.data_dir)
    argv = [str(settings.restic_path), "-r", repository_string(destination)]
    if destination.get("kind") == "sftp":
        argv.extend(["-o", "sftp.args=-o BatchMode=yes -o ConnectTimeout=20"])
    elif destination.get("kind") == "rclone":
        argv.extend(["-o", f"rclone.program={settings.rclone_path}"])
    argv.extend(args)
    env = build_environment(settings, destination, password_file=password_file)
    return argv, env


def build_rclone_command(settings, args: list[str]) -> tuple[list[str], dict[str, str]]:
    argv = [str(settings.rclone_path), *args]
    env = _base_env()
    env["RCLONE_CONFIG"] = str(rclone_config_path(settings))
    return argv, env


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------


def _terminate_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=KILL_GRACE_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def run_process(
    argv: list[str],
    *,
    env: dict[str, str],
    timeout: float,
    cwd: Path | None = None,
    cancel_token: CancelToken | None = None,
    stdout_path: Path | None = None,
) -> ProcessResult:
    stdout_file = None
    stdout_arg = subprocess.PIPE
    if stdout_path is not None:
        fd = os.open(stdout_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        stdout_file = os.fdopen(fd, "wb")
        stdout_arg = stdout_file
    proc: subprocess.Popen | None = None
    try:
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=stdout_arg,
                stderr=subprocess.PIPE,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                start_new_session=True,
            )
        except FileNotFoundError:
            return ProcessResult(returncode=None, missing=True)
        except OSError as exc:
            return ProcessResult(returncode=None, spawn_error=str(exc))

        deadline = time.monotonic() + timeout
        out_data: bytes = b""
        err_data: bytes = b""
        while True:
            if cancel_token is not None and cancel_token.is_set():
                _terminate_group(proc)
                _, err_data = proc.communicate()
                return ProcessResult(
                    returncode=proc.returncode, stderr=err_data, cancelled=True
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_group(proc)
                _, err_data = proc.communicate()
                return ProcessResult(
                    returncode=proc.returncode, stderr=err_data, timed_out=True
                )
            try:
                out_data, err_data = proc.communicate(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        return ProcessResult(
            returncode=proc.returncode,
            stdout=out_data or b"",
            stderr=err_data or b"",
        )
    finally:
        if stdout_file is not None:
            try:
                stdout_file.close()
            except OSError:
                pass
        if proc is not None and proc.poll() is None:
            _terminate_group(proc)


# ---------------------------------------------------------------------------
# Error classification (sanitised: never exposes stderr, paths or secrets)
# ---------------------------------------------------------------------------


def _stderr_text(result: ProcessResult) -> str:
    try:
        return result.stderr.decode("utf-8", errors="replace")
    except Exception:
        return ""


def _lower_stderr(result: ProcessResult) -> str:
    return _stderr_text(result).lower()


def _fatal_line(text_lower: str) -> str:
    for line in text_lower.splitlines():
        if "fatal:" in line:
            return line
    return ""


_WRONG_KEY_PATTERNS = (
    "wrong password",
    "invalid password",
    "ciphertext verification failed",
    "wrong key",
    "no key found",
    "incorrect password",
    "decrypting config",
)
_HOST_KEY_PATTERNS = ("host key verification failed",)
_SSH_LOGIN_PATTERNS = (
    "permission denied (publickey",
    "too many authentication failures",
    "authentication failed",
    "no supported authentication methods",
)
_RCLONE_REMOTE_PATTERNS = (
    "find section in config file",
    "does not have a section",
)
_RCLONE_AUTH_PATTERNS = (
    "invalid_grant",
    "token expired",
    "oauth2:",
)
_S3_AUTH_PATTERNS = (
    "access denied",
    "accessdenied",
    "invalidaccesskeyid",
    "signaturedoesnotmatch",
)
_LOCKED_PATTERNS = (
    "already locked",
    "unable to create lock",
    "lock exists",
)
_NO_SPACE_PATTERNS = (
    "no space left",
    "disk full",
    "quota exceeded",
    "enospc",
)
_PERMISSION_PATTERNS = (
    "permission denied",
    "access is denied",
    "read-only file system",
    "operation not permitted",
)
_UNREACHABLE_PATTERNS = (
    "connection refused",
    "connection timed out",
    "i/o timeout",
    "no route to host",
    "network is unreachable",
    "could not resolve host",
    "no such host",
    "dial tcp",
    "failed to connect",
    "unable to connect",
    "connection reset",
    "temporary failure in name resolution",
    "ssh: connect",
    "ssh: handshake",
    "handshake failed",
    "server refused",
    "couldn't connect",
    "cannot connect",
    "failed to dial",
    "unable to start the sftp session",
    "error receiving version packet",
    "server unexpectedly closed connection",
    "error talking http to rclone",
)
_DAMAGED_PATTERNS = (
    "unexpected file size: got",
    "invalid data returned",
    "loadindex returned errors",
    "repository contains errors",
)
SFTP_UNREACHABLE_MESSAGE = (
    "The backup destination could not be reached. Check that the computer is on, and "
    "that the user running KinDesk can connect to it with ssh from a terminal."
)
RCLONE_DOWNLOAD_MESSAGE = (
    "rclone can list this place but cannot download from it. OneDrive needs rclone "
    "1.67 or newer. Update rclone from rclone.org/downloads and try again."
)
DAMAGED_BACKUP_MESSAGE = (
    "This backup is damaged. Make a new backup in another place, then check the "
    "disk or storage."
)


def _matches_any(text: str, patterns: tuple[str, ...]) -> bool:
    return any(pattern in text for pattern in patterns)


def _has_missing_markers(text: str) -> bool:
    return "unable to open config file" in text and (
        "does not exist" in text or "no such file or directory" in text
    )


_HTTP_401_RE = re.compile(
    r"(?:\bhttp(?:/\d(?:\.\d)?)?[^\n]{0,40}?\b401\b|"
    r"\bstatus(?:\s+code)?\s*[:=]?\s*401\b|"
    r"\b401\s+unauthorized\b|"
    r"^\s*401(?:\s|$))",
    re.IGNORECASE | re.MULTILINE,
)


# restic only loads key files it has just listed, so a listed key that "does not
# exist" means the download failed. rclone before 1.67 does this with OneDrive,
# but some distros backported the fix, so do not judge by the version number.
_KEY_LISTED_NOT_LOADED_RE = re.compile(r"<key/[0-9a-f]+>[^\n]*does not exist")


def _has_401(text: str, destination: dict | None) -> bool:
    if destination is not None and destination.get("kind") != "rclone":
        return False
    return _HTTP_401_RE.search(text) is not None


def _classify_failure(
    result: ProcessResult, destination: dict | None = None
) -> tuple[str, str]:
    if result.missing:
        return "missing_tool", "restic is not installed or could not be started."
    if result.spawn_error:
        return "spawn", "restic could not be started."
    text = _lower_stderr(result)
    if (
        destination is not None
        and destination.get("kind") == "rclone"
        and not result.cancelled
        and _KEY_LISTED_NOT_LOADED_RE.search(text)
    ):
        # Older restic retries until our timeout and newer restic can add "no key
        # found", so this must come before both of those.
        return "rclone_download", RCLONE_DOWNLOAD_MESSAGE
    if result.timed_out:
        return "timeout", "The backup command took too long and was stopped."
    if result.cancelled:
        return "cancelled", "The backup was stopped."
    fatal = _fatal_line(text)

    # Specific causes can appear in detail lines (for example an SSH banner or a
    # host-key error) while the Fatal line only names the generic open failure.
    if _matches_any(text, _HOST_KEY_PATTERNS):
        return (
            "host_key",
            "Connect to that computer once with ssh from a terminal, as the user "
            "running KinDesk, to accept its key.",
        )
    if _matches_any(text, _SSH_LOGIN_PATTERNS):
        return "ssh_login", "The SSH server refused the login."
    if _matches_any(text, _RCLONE_REMOTE_PATTERNS):
        return (
            "rclone_remote",
            "rclone does not know that remote. Check the remote name in your rclone configuration.",
        )
    if _matches_any(text, _DAMAGED_PATTERNS):
        return "damaged", DAMAGED_BACKUP_MESSAGE
    if _matches_any(text, _S3_AUTH_PATTERNS):
        return (
            "s3_auth",
            "The S3 storage refused the credentials. Check the access key and secret key.",
        )
    if _matches_any(text, _WRONG_KEY_PATTERNS):
        return "wrong_key", "The recovery key does not open this backup."
    if _matches_any(text, _LOCKED_PATTERNS):
        return "locked", "The backup is locked by another operation."
    if _matches_any(text, _NO_SPACE_PATTERNS):
        return "no_space", "The backup destination is out of space."
    if _matches_any(text, _PERMISSION_PATTERNS):
        return "permission", "The backup destination refused access."
    if _matches_any(text, _RCLONE_AUTH_PATTERNS) or _has_401(text, destination):
        return (
            "rclone_auth",
            "The rclone sign-in has expired or is not valid. Sign in to that remote again in a terminal.",
        )

    # Missing/unreachable: the Fatal line leads, detail lines only refine when
    # the Fatal line leaves it open. "Missing" needs both config-file markers.
    if _has_missing_markers(fatal):
        return "missing", "The backup folder or backup was not found."
    if "unable to start the sftp session" in fatal:
        # restic can drop ssh's own last words, so name the usual causes here.
        return "unreachable", SFTP_UNREACHABLE_MESSAGE
    if _matches_any(fatal, _UNREACHABLE_PATTERNS):
        return "unreachable", "The backup destination could not be reached."
    if _has_missing_markers(text):
        return "missing", "The backup folder or backup was not found."
    if _matches_any(text, _UNREACHABLE_PATTERNS):
        return "unreachable", "The backup destination could not be reached."
    return "other", "The backup command failed."


def _map_failure(
    result: ProcessResult,
    *,
    wrong_key_message: str | None = None,
    destination: dict | None = None,
) -> str:
    code, message = _classify_failure(result, destination)
    if wrong_key_message is not None and code == "wrong_key":
        return wrong_key_message
    return message


def _is_wrong_key(result: ProcessResult) -> bool:
    return _classify_failure(result)[0] == "wrong_key"


def _is_unreachable(result: ProcessResult) -> bool:
    return _classify_failure(result)[0] == "unreachable"


def _looks_missing_repository(result: ProcessResult, destination: dict | None = None) -> bool:
    return _classify_failure(result, destination)[0] == "missing"


def _ensure_runtime_dirs(settings) -> None:
    ensure_backup_dir(settings.data_dir)
    _ensure_private_dir(_safe_cache_dir(settings))


def _run_restic(
    settings,
    destination: dict,
    args: list[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    cancel_token: CancelToken | None = None,
    stdout_path: Path | None = None,
) -> ProcessResult:
    _ensure_runtime_dirs(settings)
    argv, env = build_restic_command(settings, destination, args)
    return run_process(
        argv,
        env=env,
        timeout=timeout,
        cwd=cwd,
        cancel_token=cancel_token,
        stdout_path=stdout_path,
    )


def _raise_for_result(
    result: ProcessResult,
    *,
    context_timeout: bool = True,
    destination: dict | None = None,
) -> None:
    if result.cancelled:
        raise BackupCancelled("The operation was stopped.")
    if result.returncode == 0 and not result.timed_out and not result.missing:
        return
    code, message = _classify_failure(result, destination)
    raise ResticCommandError(message, result, code=code)


# ---------------------------------------------------------------------------
# Engine / vault locks
# ---------------------------------------------------------------------------


def acquire_engine_lock(
    data_dir: Path | str,
    *,
    shared: bool,
    busy_message: str,
) -> int:
    path = Path(data_dir)
    if not path.exists():
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    fd = os.open(path / "engine.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if isinstance(exc, BlockingIOError) or exc.errno in (
            errno.EAGAIN,
            errno.EWOULDBLOCK,
            errno.EACCES,
        ):
            raise BackupBusyError(busy_message) from None
        raise
    return fd


def release_engine_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


class RunLock:
    """Cross-process run lock shared by the server and CLI commands."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.fd: int | None = None

    def __enter__(self) -> "RunLock":
        ensure_backup_dir(self.data_dir)
        fd = os.open(backup_dir(self.data_dir) / "run.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if isinstance(exc, BlockingIOError) or exc.errno in (
                errno.EAGAIN,
                errno.EWOULDBLOCK,
                errno.EACCES,
            ):
                raise BackupBusy("A backup is already running.") from None
            raise
        self.fd = fd
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


_RunLock = RunLock


# ---------------------------------------------------------------------------
# Snapshot listing helper
# ---------------------------------------------------------------------------


def _parse_snapshots(stdout: bytes) -> list[dict]:
    try:
        data = json.loads(stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise BackupError("The backup list could not be read.") from None
    if data is None:
        return []
    if not isinstance(data, list):
        raise BackupError("The backup list could not be read.")
    return [item for item in data if isinstance(item, dict)]


def fetch_snapshots(
    settings,
    destination: dict,
    *,
    cancel_token: CancelToken | None = None,
) -> list[dict]:
    result = _run_restic(
        settings,
        destination,
        ["snapshots", "--json"],
        timeout=PROBE_TIMEOUT_SECONDS,
        cancel_token=cancel_token,
    )
    _raise_for_result(result, destination=destination)
    return _parse_snapshots(result.stdout)


def _snapshot_tags(snapshot: dict) -> list[str]:
    tags = snapshot.get("tags")
    if not isinstance(tags, list):
        return []
    return [str(tag) for tag in tags]


# ---------------------------------------------------------------------------
# Tool probes (cached) and rclone helpers
# ---------------------------------------------------------------------------


def clear_version_cache() -> None:
    with _VERSION_LOCK:
        _VERSION_CACHE.clear()


def _probe_version(argv: list[str], env: dict[str, str]) -> str | None:
    result = run_process(argv, env=env, timeout=5.0)
    if result.missing or result.returncode != 0 or result.timed_out:
        return None
    text = result.stdout.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line
    return None


def _cached_probe(kind: str, executable: str, probe) -> str | None:
    key = (kind, executable)
    now = _monotonic()
    with _VERSION_LOCK:
        entry = _VERSION_CACHE.get(key)
        if entry is not None and entry[0] > now:
            return entry[1]
        value = probe()
        ttl = _VERSION_TTL_SECONDS if value is not None else _MISSING_VERSION_TTL_SECONDS
        _VERSION_CACHE[key] = (now + ttl, value)
        return value


def restic_version(settings) -> str | None:
    executable = str(settings.restic_path)
    return _cached_probe(
        "restic",
        executable,
        lambda: _probe_version([executable, "version"], _base_env()),
    )


def rclone_version(settings) -> str | None:
    executable = str(settings.rclone_path)
    def probe() -> str | None:
        env = _base_env()
        env["RCLONE_CONFIG"] = str(rclone_config_path(settings))
        return _probe_version([executable, "version"], env)

    return _cached_probe("rclone", executable, probe)


def list_rclone_remotes(settings) -> list[str]:
    argv, env = build_rclone_command(settings, ["listremotes"])
    result = run_process(argv, env=env, timeout=PROBE_TIMEOUT_SECONDS)
    if result.missing:
        raise BackupToolMissing("rclone is not installed or could not be started.")
    if result.cancelled:
        raise BackupCancelled("Reading the rclone configuration was stopped.")
    if result.returncode != 0 or result.timed_out:
        raise BackupError("The rclone configuration could not be read.")
    remotes: list[str] = []
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        name = line.strip()
        if name.endswith(":"):
            name = name[:-1]
        if name and name not in remotes:
            remotes.append(name)
    return sorted(remotes)
