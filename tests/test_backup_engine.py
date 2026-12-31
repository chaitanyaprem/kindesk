"""Fast backup engine tests: command/env, fakes, staging, cleanup and checks."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from backend.config import Settings
from backend.db import init_db
from backend.vault import init_vault
from tests import backup_support as sup

UTC = timezone.utc


def _fake_configured(tmp_path: Path, body: str, **overrides):
    script, log_path = sup.fake_restic(tmp_path, body)
    settings = sup.settings(tmp_path, restic_path=str(script), **overrides)
    data_dir = Path(settings.data_dir)
    key = sup.ready_key(data_dir)
    dest = bc.new_destination_record(
        data_dir,
        {"name": "USB", "kind": "local", "path": str(tmp_path / "repo" / "store")},
    )
    config = bc.ensure_config(data_dir)
    config["destinations"].append(dest)
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    return settings, dest, script, log_path, key


def _calls_by_command(calls: list[dict], command: str) -> list[dict]:
    return [call for call in calls if command in call["argv"]]


# ---------------------------------------------------------------------------
# Command construction and fake restic
# ---------------------------------------------------------------------------


def test_build_command_argv_env_repository_strings_and_secrets(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KINDESK_AUTH_PASSPHRASE", "synthetic-kindesk-secret")
    settings = sup.settings(tmp_path)
    key = sup.ready_key(Path(settings.data_dir))

    local = bc.new_destination_record(
        Path(settings.data_dir), {"name": "L", "kind": "local", "path": str(tmp_path / "repo")}
    )
    argv, env = be.build_restic_command(settings, local, ["cat", "config"])
    assert argv[:3] == [settings.restic_path, "-r", str(tmp_path / "repo")]
    assert argv[3:] == ["cat", "config"]
    assert env["RESTIC_PASSWORD_FILE"] == str(bc.key_path(settings.data_dir))
    assert env["RCLONE_CONFIG"] == str(bc.rclone_config_path(settings))
    assert "KINDESK_AUTH_PASSPHRASE" not in env
    assert not any(name.startswith("KINDESK_") for name in env)
    assert key not in " ".join(argv)
    assert key not in " ".join(env.values())

    sftp = bc.new_destination_record(
        Path(settings.data_dir),
        {
            "name": "S",
            "kind": "sftp",
            "host": "2001:db8::1",
            "user": "kindesk",
            "port": 2222,
            "path": "/srv/kindesk",
        },
    )
    assert be.repository_string(sftp) == "sftp://kindesk@[2001:db8::1]:2222//srv/kindesk"
    argv, _ = be.build_restic_command(settings, sftp, ["cat", "config"])
    assert "-o" in argv
    idx = argv.index("-o")
    assert argv[idx + 1] == "sftp.args=-o BatchMode=yes -o ConnectTimeout=20"
    assert argv[idx + 2 :] == ["cat", "config"]

    s3 = bc.new_destination_record(
        Path(settings.data_dir),
        {
            "name": "S3",
            "kind": "s3",
            "endpoint": "https://s3.example.test",
            "bucket": "kindesk-backups",
            "prefix": "house/kindesk",
            "region": "eu-central-1",
            "access_key": "synthetic-access",
            "secret_key": "synthetic-secret",
        },
    )
    assert be.repository_string(s3) == "s3:https://s3.example.test/kindesk-backups/house/kindesk"
    argv, env = be.build_restic_command(settings, s3, ["snapshots", "--json"])
    assert "synthetic-secret" not in " ".join(argv)
    assert "synthetic-access" not in " ".join(argv)
    assert env["AWS_ACCESS_KEY_ID"] == "synthetic-access"
    assert env["AWS_SECRET_ACCESS_KEY"] == "synthetic-secret"
    assert env["AWS_DEFAULT_REGION"] == "eu-central-1"

    rclone = bc.new_destination_record(
        Path(settings.data_dir),
        {"name": "R", "kind": "rclone", "remote": "my remote", "path": "kindesk/current"},
    )
    assert be.repository_string(rclone) == "rclone:my remote:kindesk/current"


def test_fake_restic_argv_env_never_leaks_kindesk_or_secret(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KINDESK_AUTH_PASSPHRASE", "kindesk-passphrase-secret")
    monkeypatch.setenv("KINDESK_OTHER", "should-not-leak")
    script, log_path = sup.fake_restic(tmp_path, 'print("[]")')
    settings = sup.settings(tmp_path, restic_path=str(script))
    sup.ready_key(Path(settings.data_dir))

    sftp = bc.new_destination_record(
        Path(settings.data_dir),
        {
            "name": "S",
            "kind": "sftp",
            "host": "host.example.test",
            "user": "kindesk",
            "path": "/srv/kindesk",
            "heartbeat_url": "https://heartbeat.example.test/secret-heartbeat",
        },
    )
    assert be.fetch_snapshots(settings, sftp) == []
    calls = sup.read_calls(log_path)
    assert len(calls) == 1
    call = calls[0]
    assert call["argv"][0] == "-r"
    assert call["argv"][1] == "sftp://kindesk@host.example.test//srv/kindesk"
    assert "sftp.args=-o BatchMode=yes -o ConnectTimeout=20" in call["argv"]
    assert "heartbeat.example.test" not in json.dumps(call["argv"])
    assert "kindesk-passphrase-secret" not in json.dumps(call["argv"])
    assert "KINDESK_AUTH_PASSPHRASE" not in call["env"]
    assert "KINDESK_OTHER" not in call["env"]
    assert not any(name.startswith("KINDESK_") for name in call["env"])
    assert call["env"]["RESTIC_PASSWORD_FILE"] == str(bc.key_path(settings.data_dir))

    s3 = bc.new_destination_record(
        Path(settings.data_dir),
        {
            "name": "S3",
            "kind": "s3",
            "endpoint": "https://s3.example.test",
            "bucket": "kindesk-backups",
            "access_key": "synthetic-access",
            "secret_key": "synthetic-secret-value",
        },
    )
    assert be.fetch_snapshots(settings, s3) == []
    last = sup.read_calls(log_path)[-1]
    assert "synthetic-secret-value" not in json.dumps(last["argv"])
    assert "synthetic-access" not in json.dumps(last["argv"])
    assert last["env"]["AWS_ACCESS_KEY_ID"] == "synthetic-access"
    assert last["env"]["AWS_SECRET_ACCESS_KEY"] == "synthetic-secret-value"


def test_failure_mapping_is_plain_and_never_includes_stderr(tmp_path: Path, caplog) -> None:
    secret = "very-secret-token"
    cases = [
        (b"Fatal: wrong password " + secret.encode(), None, "recovery key does not open"),
        (b"Fatal: repository is already locked " + secret.encode(), None, "locked"),
        (b"Fatal: no space left on device " + secret.encode(), None, "out of space"),
        (b"Fatal: permission denied " + secret.encode(), None, "refused access"),
        (b"Fatal: connection refused " + secret.encode(), None, "could not be reached"),
        (b"Fatal: unable to open config file: no such file or directory " + secret.encode(), None, "not found"),
        (b"Fatal: something strange " + secret.encode(), None, "backup command failed"),
    ]
    for stderr, _, fragment in cases:
        message = be._map_failure(be.ProcessResult(returncode=1, stderr=stderr))
        assert fragment in message
        assert secret not in message
        assert "/" not in message
    missing = be._map_failure(be.ProcessResult(returncode=None, missing=True))
    assert "restic" in missing and "installed" in missing
    wrong_add = be._map_failure(
        be.ProcessResult(returncode=1, stderr=b"wrong password " + secret.encode()),
        wrong_key_message="This place already holds backups made with another recovery key.",
    )
    assert "another recovery key" in wrong_add

    script, _ = sup.fake_restic(
        tmp_path,
        'sys.stderr.write("Fatal: connection refused path=/secret/place " + "secret-token")\\nsys.exit(1)',
    )
    settings = sup.settings(tmp_path, restic_path=str(script))
    sup.ready_key(Path(settings.data_dir))
    dest = bc.new_destination_record(
        Path(settings.data_dir),
        {"name": "USB", "kind": "local", "path": str(tmp_path / "repo" / "store")},
    )
    (tmp_path / "repo").mkdir()
    config = bc.ensure_config(settings.data_dir)
    config["destinations"].append(dest)
    config["schedule"]["enabled"] = False
    bc.save_config(settings.data_dir, config)
    with caplog.at_level(logging.DEBUG):
        results = be.run_backup_pass(settings)
    assert len(results) == 1 and results[0]["ok"] is False
    message = results[0]["error"]
    assert message == "The backup destination could not be reached."
    state = bc.load_state(settings.data_dir)
    dest_state = state["destinations"][dest["id"]]
    assert dest_state["backup_error"] == message
    assert dest_state["failure_count"] == 1
    assert dest_state["next_retry_at"] is not None
    serialized = json.dumps(results) + json.dumps(state)
    assert "secret-token" not in serialized
    assert "/secret/place" not in serialized
    assert "secret-token" not in caplog.text
    assert "/secret/place" not in caplog.text


# ---------------------------------------------------------------------------
# Staging
# ---------------------------------------------------------------------------


def test_staging_falls_back_to_copy_when_hardlink_fails(tmp_path: Path, monkeypatch) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    (data_dir / "files" / "d").mkdir(parents=True)
    source = data_dir / "files" / "d" / "a.txt"
    source.write_text("content", encoding="utf-8")
    source.chmod(0o600)

    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("link")))
    try:
        staging = be.build_staging(settings)
        staged = staging["path"] / "files" / "d" / "a.txt"
        assert staged.read_text(encoding="utf-8") == "content"
        assert staging["manifest"]["files"][0]["relpath"] == "d/a.txt"
        manifest_a = dict(staging["manifest"], created_at="2000-01-01T00:00:00+00:00")
        assert be.manifest_fingerprint(manifest_a) == staging["fingerprint"]
        assert sup.mode(source) == 0o600
    finally:
        be.cleanup_staging(settings)
    assert not be.staging_path(settings).exists()


def test_copy_fallback_handles_partial_os_write(tmp_path: Path, monkeypatch) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    payload = "synthetic content that must survive a one-byte-at-a-time write" * 10
    (data_dir / "files" / "d").mkdir(parents=True)
    (data_dir / "files" / "d" / "a.txt").write_text(payload, encoding="utf-8")
    real_write = os.write

    def short_write(fd: int, data) -> int:
        return real_write(fd, bytes(data)[:1])

    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("link")))
    monkeypatch.setattr(os, "write", short_write)
    try:
        staging = be.build_staging(settings)
        assert (staging["path"] / "files" / "d" / "a.txt").read_text(encoding="utf-8") == payload
    finally:
        monkeypatch.setattr(os, "write", real_write)
        be.cleanup_staging(settings)


# ---------------------------------------------------------------------------
# Backup command flags and transient check failures
# ---------------------------------------------------------------------------


def test_backup_command_uses_json_and_quiet(tmp_path: Path) -> None:
    script_body = """
if "backup" in args:
    print(json.dumps({"message_type": "summary", "snapshot_id": "a" * 64}))
sys.exit(0)
"""
    settings, dest, script, log_path, _ = _fake_configured(tmp_path, script_body)
    (Path(settings.data_dir) / "files" / "a.txt").write_text("one", encoding="utf-8")
    results = be.run_backup_pass(settings)
    assert results[0]["ok"] is True
    backup_calls = _calls_by_command(sup.read_calls(log_path), "backup")
    assert len(backup_calls) == 1
    argv = backup_calls[0]["argv"]
    assert "--json" in argv and "--quiet" in argv


@pytest.mark.parametrize(
    "stderr",
    [
        "subprocess ssh: ssh: connect to host x port 22: Connection timed out\\n"
        "Fatal: unable to open repository at sftp://x: unable to start the sftp session, "
        "error: error receiving version packet from server: server unexpectedly closed "
        "connection: unexpected EOF",
        "Fatal: repository is already locked",
        "Fatal: unable to open config file: Stat /tmp/unplugged/store/config: "
        "no such file or directory\nIs there a repository at the following location?",
    ],
)
def test_transient_check_failure_does_not_set_check_error(tmp_path: Path, stderr: str) -> None:
    script_body = f"""
if "check" in args:
    sys.stderr.write({stderr!r})
    sys.exit(1)
sys.exit(0)
"""
    settings, dest, _, _, _ = _fake_configured(tmp_path, script_body)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    result = be.run_check_pass(settings, dest["id"], now=now)
    assert result["ok"] is False
    assert result["transient"] is True
    state = bc.load_state(settings.data_dir)["destinations"][dest["id"]]
    assert state["check_error"] is None
    assert state["check_error_at"] is None
    assert datetime.fromisoformat(state["next_check_at"]) == now + timedelta(hours=6)
    from backend import backup_scheduler as sched

    assert sched.attention_now(settings, now=now) is False


def test_nontransient_check_failure_sets_check_error(tmp_path: Path) -> None:
    script_body = """
if "check" in args:
    sys.stderr.write("Fatal: something broke inside restic")
    sys.exit(1)
sys.exit(0)
"""
    settings, dest, _, _, _ = _fake_configured(tmp_path, script_body)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    result = be.run_check_pass(settings, dest["id"], now=now)
    assert result["ok"] is False and result["transient"] is False
    state = bc.load_state(settings.data_dir)["destinations"][dest["id"]]
    assert state["check_error"]
    from backend import backup_scheduler as sched

    assert sched.attention_now(settings, now=now) is True


# ---------------------------------------------------------------------------
# Cancellation, heartbeat and cleanup
# ---------------------------------------------------------------------------


def test_cancellation_terminates_child_and_timeout(tmp_path: Path) -> None:
    script, _ = sup.fake_restic(tmp_path, "time.sleep(30)")
    env = be._base_env()
    token = be.CancelToken()
    holder: dict = {}

    def runner():
        holder["result"] = be.run_process(
            [str(script), "-r", "x", "snapshots"],
            env=env,
            timeout=10,
            cancel_token=token,
        )

    thread = threading.Thread(target=runner)
    start = time.monotonic()
    thread.start()
    time.sleep(0.3)
    token.cancel()
    thread.join(timeout=8)
    elapsed = time.monotonic() - start
    assert not thread.is_alive()
    assert holder["result"].cancelled is True
    assert elapsed < 5.0

    timed = be.run_process([str(script), "-r", "x", "snapshots"], env=env, timeout=0.3)
    assert timed.timed_out is True
    assert timed.returncode is not None


def test_send_heartbeat_url_not_logged(monkeypatch, caplog) -> None:
    calls: list[dict] = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, url, **kwargs):
            calls.append({"url": url, "client": self.kwargs, "get": kwargs})
            logging.getLogger("httpx").info("HTTP Request: GET %s", url)
            return object()

    import httpx

    monkeypatch.setattr(httpx, "Client", FakeClient)
    url = "https://heartbeat.example.test/secret-heartbeat-path"
    with caplog.at_level(logging.INFO, logger="httpx"):
        be.send_heartbeat(url)
    assert len(calls) == 1
    assert calls[0]["url"] == url
    assert calls[0]["client"]["timeout"] == 10.0
    assert calls[0]["client"]["follow_redirects"] is False
    assert calls[0]["get"]["follow_redirects"] is False
    assert "secret-heartbeat-path" not in caplog.text


def test_add_and_run_never_use_shell_metachar_argv(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    sup.ready_key(Path(settings.data_dir))
    dest = bc.new_destination_record(
        Path(settings.data_dir),
        {"name": "L", "kind": "local", "path": str(tmp_path / "repo path")},
    )
    argv, _ = be.build_restic_command(settings, dest, ["cat", "config"])
    assert isinstance(argv, list)
    assert str(tmp_path / "repo path") in argv


def test_cleanup_leftovers_removes_crash_staging_checks_and_restore(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    sup.ready_key(Path(settings.data_dir))
    data_dir = Path(settings.data_dir)
    staging = be.staging_path(settings)
    staging.mkdir(parents=True)
    (staging / "junk").write_text("junk", encoding="utf-8")
    check_file = bc.backup_dir(data_dir) / ".check-abc.db"
    check_file.write_text("plain db copy", encoding="utf-8")
    restore_dir = data_dir / ".restore-deadbeef"
    restore_dir.mkdir()
    (restore_dir / "kindesk.db").write_text("restored", encoding="utf-8")
    before_dir = data_dir / "before-restore-keep"
    before_dir.mkdir()
    (before_dir / "kindesk.db").write_text("old", encoding="utf-8")

    assert be.cleanup_leftovers(settings) >= 3
    assert not staging.exists()
    assert not check_file.exists()
    assert not restore_dir.exists()
    assert before_dir.is_dir() and (before_dir / "kindesk.db").exists()


def test_cleanup_leftovers_does_nothing_when_run_lock_is_held(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path)
    sup.ready_key(Path(settings.data_dir))
    data_dir = Path(settings.data_dir)
    staging = be.staging_path(settings)
    staging.mkdir(parents=True)
    with be.RunLock(data_dir):
        assert be.cleanup_leftovers(settings) == 0
        assert staging.exists()


def test_cleanup_leftovers_unconfigured_creates_nothing(tmp_path: Path) -> None:
    settings = Settings(data_dir=str(tmp_path / "missing"), disable_dotenv=True)
    assert be.cleanup_leftovers(settings) == 0
    assert not Path(settings.data_dir).exists()


def test_check_reads_data_subset_advances_only_on_success_and_wraps(
    tmp_path: Path, monkeypatch
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.ready_key(data_dir)
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")}
    )
    config = bc.ensure_config(data_dir)
    config["destinations"] = [dest]
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)

    valid_db = Path(settings.db_path).read_bytes()
    db_size = len(valid_db)
    db_sha = hashlib.sha256(valid_db).hexdigest()
    install_id = bc.load_config(data_dir)["install_id"]
    snapshot_payload = json.dumps(
        [
            {
                "id": "a" * 64,
                "time": "2025-01-01T00:00:00Z",
                "tags": ["kindesk", f"vault-{install_id}"],
            }
        ]
    ).encode()
    manifest_payload = json.dumps(
        {"format": 1, "db": {"size": db_size, "sha256": db_sha}, "files": []}
    ).encode()
    calls: list[list[str]] = []
    fail_next = {"flag": False}

    def fake_run(settings_arg, destination, args, *, timeout, cwd=None, cancel_token=None, stdout_path=None):
        calls.append(list(args))
        if args[0] == "check":
            if fail_next["flag"]:
                fail_next["flag"] = False
                return be.ProcessResult(returncode=1, stderr=b"Fatal: something broke")
            return be.ProcessResult(returncode=0)
        if args[0] == "snapshots":
            return be.ProcessResult(returncode=0, stdout=snapshot_payload)
        if args[0] == "dump":
            if args[2] == "/manifest.json":
                return be.ProcessResult(returncode=0, stdout=manifest_payload)
            if args[2] == "/kindesk.db":
                if stdout_path is not None:
                    Path(stdout_path).write_bytes(valid_db)
                return be.ProcessResult(returncode=0)
        return be.ProcessResult(returncode=0)

    monkeypatch.setattr(be, "_run_restic", fake_run)
    from backend import backup_restic as br
    monkeypatch.setattr(br, "_run_restic", fake_run)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    seen_subsets: list[str] = []
    for _ in range(13):
        result = be.run_check_pass(settings, dest["id"], now=now)
        assert result["ok"] is True
        check_args = next(call for call in reversed(calls) if call[0] == "check")
        seen_subsets.append(check_args[1])
    expected = [f"--read-data-subset={n}/12" for n in range(1, 13)] + [
        "--read-data-subset=1/12"
    ]
    assert seen_subsets == expected
    state = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state["check_subset"] == 2

    # A failed check must not advance the counter.
    with bc.data_lock():
        state = bc.load_state(data_dir)
        state["destinations"][dest["id"]]["check_subset"] = 5
        bc.save_state(data_dir, state)
    fail_next["flag"] = True
    failed = be.run_check_pass(settings, dest["id"], now=now)
    assert failed["ok"] is False
    assert bc.load_state(data_dir)["destinations"][dest["id"]]["check_subset"] == 5
    ok = be.run_check_pass(settings, dest["id"], now=now)
    assert ok["ok"] is True
    check_args = next(call for call in reversed(calls) if call[0] == "check")
    assert check_args[1] == "--read-data-subset=5/12"
    assert bc.load_state(data_dir)["destinations"][dest["id"]]["check_subset"] == 6


def test_unplugged_local_disk_backup_pass_fails_and_becomes_overdue(tmp_path: Path) -> None:
    script_body = """
if "unlock" in args:
    sys.stderr.write(
        "Fatal: unable to open config file: Stat /tmp/unplugged/store/config: "
        "no such file or directory\\nIs there a repository at the following location?\\n"
    )
    sys.exit(1)
sys.exit(0)
"""
    settings, dest, _, _, _ = _fake_configured(tmp_path, script_body)
    data_dir = Path(settings.data_dir)
    config = bc.load_config(data_dir)
    config["destinations"][0]["created_at"] = "2025-01-01T00:00:00+00:00"
    config["schedule"]["enabled"] = True
    config["schedule"]["alert_after_days"] = 1
    bc.save_config(data_dir, config)
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    results = be.run_backup_pass(settings, now=now)
    assert results[0]["ok"] is False
    assert "not found" in results[0]["error"]
    state = bc.load_state(data_dir)["destinations"][dest["id"]]
    assert state["backup_error"]
    from backend import backup_scheduler as sched

    configured, attention = sched.backup_system_flags(settings, now=now)
    assert configured is True
    assert attention is True


def test_check_runs_unlock_before_check(tmp_path: Path, monkeypatch) -> None:
    settings, dest, _, _, _ = _fake_configured(tmp_path, "sys.exit(0)")
    calls: list[list[str]] = []

    def fake_run(settings_arg, destination, args, *, timeout, cwd=None, cancel_token=None, stdout_path=None):
        calls.append(list(args))
        if args[0] == "snapshots":
            return be.ProcessResult(returncode=0, stdout=b"[]")
        return be.ProcessResult(returncode=0)

    monkeypatch.setattr(be, "_run_restic", fake_run)
    result = be.run_check_pass(settings, dest["id"])
    assert result["ok"] is False
    assert calls[0] == ["unlock"]
    assert calls[1][0] == "check"
    assert calls[1][1].startswith("--read-data-subset=")


def test_unexpected_check_exception_sets_next_check_one_day_later(
    tmp_path: Path, monkeypatch
) -> None:
    settings, dest, _, _, _ = _fake_configured(tmp_path, "sys.exit(0)")
    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)

    def boom(*args, **kwargs):
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr(be, "fetch_snapshots", boom)
    result = be.run_check_pass(settings, dest["id"], now=now)
    assert result["ok"] is False
    state = bc.load_state(settings.data_dir)["destinations"][dest["id"]]
    assert state["check_error"] == "The backup check failed."
    assert datetime.fromisoformat(state["next_check_at"]) == now + timedelta(days=1)
