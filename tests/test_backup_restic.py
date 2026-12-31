"""Review fixes in backup_restic: classification, env, proxies, version cache, status thread."""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import httpx
import pytest

from backend import backup_config as bc
from backend import backup_restic as br
from backend.config import Settings
from backend.main import create_app
from backend.routers import backups as backups_router
from tests import backup_support as sup


def _classify(stderr: str):
    return br._classify_failure(br.ProcessResult(returncode=1, stderr=stderr.encode()))


def test_ssh_banner_missing_is_missing_not_unreachable() -> None:
    stderr = (
        "subprocess ssh: Welcome to the synthetic SSH server\n"
        "Fatal: unable to open config file: Lstat: file does not exist\n"
        "Is there a repository at the following location?\n"
    )
    code, message = br._classify_failure(
        br.ProcessResult(returncode=1, stderr=stderr.encode())
    )
    assert code == "missing"
    assert "not found" in message
    assert "snapshot" not in message and "repository" not in message
    assert br._looks_missing_repository(
        br.ProcessResult(returncode=1, stderr=stderr.encode())
    ) is True


def test_ssh_down_with_and_without_ssh_detail_is_unreachable() -> None:
    down = (
        "subprocess ssh: ssh: connect to host x port 22: Connection timed out\n"
        "Fatal: unable to open repository at sftp://x: unable to start the sftp "
        "session, error: error receiving version packet from server: server "
        "unexpectedly closed connection: unexpected EOF\n"
    )
    no_ssh = (
        "Fatal: unable to open repository at sftp://x: unable to start the sftp "
        "session, error: error receiving version packet from server: server "
        "unexpectedly closed connection: unexpected EOF\n"
    )
    for text in (down, no_ssh):
        result = br.ProcessResult(returncode=1, stderr=text.encode())
        assert br._classify_failure(result)[0] == "unreachable"
        assert br._map_failure(result) == br.SFTP_UNREACHABLE_MESSAGE


def test_unknown_host_key_and_ssh_login_refused_messages() -> None:
    host_key = (
        "subprocess ssh: Host key verification failed.\n"
        "Fatal: unable to open repository at sftp://x: unable to start the sftp "
        "session, error: error receiving version packet from server: server "
        "unexpectedly closed connection: unexpected EOF\n"
    )
    result = br.ProcessResult(returncode=1, stderr=host_key.encode())
    assert br._classify_failure(result)[0] == "host_key"
    assert br._map_failure(result) == (
        "Connect to that computer once with ssh from a terminal, as the user "
        "running KinDesk, to accept its key."
    )

    refused = (
        "subprocess ssh: Permission denied (publickey).\n"
        "Fatal: unable to open repository at sftp://x: unable to start the sftp session\n"
    )
    result = br.ProcessResult(returncode=1, stderr=refused.encode())
    assert br._classify_failure(result)[0] == "ssh_login"
    assert br._map_failure(result) == "The SSH server refused the login."


def test_rclone_and_s3_failure_classification() -> None:
    missing = br.ProcessResult(
        returncode=1,
        stderr=b"Fatal: unable to open config file: <config/> does not exist\n",
    )
    assert br._classify_failure(missing)[0] == "missing"

    down = br.ProcessResult(
        returncode=1,
        stderr=(
            b"dial tcp 127.0.0.1:1: connect: connection refused\n"
            b"Fatal: unable to open repository at rclone:r:p: error talking HTTP "
            b"to rclone: exit status 1\n"
        ),
    )
    assert br._classify_failure(down)[0] == "unreachable"

    unknown = br.ProcessResult(
        returncode=1,
        stderr=b'Fatal: didn\'t find section in config file ("nope")\n',
    )
    assert br._classify_failure(unknown)[0] == "rclone_remote"
    assert "rclone" in br._map_failure(unknown)
    assert "remote" in br._map_failure(unknown)

    for text in (
        "Fatal: oauth2: token expired",
        "Fatal: invalid_grant",
        "rclone: unexpected HTTP 401 Unauthorized",
    ):
        assert br._classify_failure(
            br.ProcessResult(returncode=1, stderr=text.encode())
        )[0] == "rclone_auth"
    for text in (
        "Fatal: Access Denied",
        "Fatal: InvalidAccessKeyId",
        "Fatal: SignatureDoesNotMatch",
    ):
        result = br.ProcessResult(returncode=1, stderr=text.encode())
        assert br._classify_failure(result)[0] == "s3_auth"
        assert "credentials" in br._map_failure(result)


@pytest.mark.parametrize(
    "stderr",
    [
        b"pack abc123: unexpected file size: got 2244, expected 6732\n"
        b"Fatal: repository contains errors\n",
        b"error: error loading index def456: invalid data returned\n"
        b"Fatal: LoadIndex returned errors\n",
        b"error: failed to load snapshot 13e13101: invalid data returned\n"
        b"Fatal: repository contains errors\n",
    ],
)
def test_damaged_pack_index_and_snapshot_errors_are_damaged(stderr: bytes) -> None:
    result = br.ProcessResult(returncode=1, stderr=stderr)
    code, message = br._classify_failure(result)
    assert code == "damaged"
    assert message == (
        "This backup is damaged. Make a new backup in another place, then "
        "check the disk or storage."
    )
    assert br._map_failure(result) == message
    assert br._is_unreachable(result) is False


def test_damaged_is_classified_before_unreachable_and_generic_eof_is_not_unreachable() -> None:
    both = br.ProcessResult(
        returncode=1,
        stderr=(
            b"connection refused\n"
            b"pack abc: unexpected file size: got 1, expected 2\n"
            b"Fatal: repository contains errors\n"
        ),
    )
    assert br._classify_failure(both)[0] == "damaged"
    eof_only = br.ProcessResult(
        returncode=1, stderr=b"Fatal: unexpected eof while reading something\n"
    )
    assert br._classify_failure(eof_only)[0] != "unreachable"
    assert br._map_failure(eof_only) != "The backup destination could not be reached."
    sftp_eof = br.ProcessResult(
        returncode=1,
        stderr=(
            b"Fatal: unable to open repository at sftp://x: unable to start the "
            b"sftp session, error: error receiving version packet from server: "
            b"server unexpectedly closed connection: unexpected EOF\n"
        ),
    )
    assert br._classify_failure(sftp_eof)[0] == "unreachable"


def test_number_401_inside_a_path_is_not_an_rclone_auth_error() -> None:
    result = br.ProcessResult(
        returncode=1,
        stderr=(
            b"Fatal: unable to open config file: Stat "
            b"/tmp/pytest-401/repo/config: no such file or directory\n"
            b"Is there a repository at the following location?\n"
        ),
    )
    assert br._classify_failure(result)[0] == "missing"


def test_missing_requires_both_config_markers() -> None:
    alone = br.ProcessResult(
        returncode=1, stderr=b"Fatal: unable to open config file: something odd\n"
    )
    assert br._classify_failure(alone)[0] != "missing"
    assert br._looks_missing_repository(alone) is False
    no_config = br.ProcessResult(
        returncode=1, stderr=b"Fatal: file does not exist: something\n"
    )
    assert br._classify_failure(no_config)[0] != "missing"


def _all_messages() -> list[str]:
    samples = [
        "Fatal: unable to open config file: Stat /x/config: no such file or directory",
        "Fatal: unable to open repository at sftp://x: unable to start the sftp session",
        "Fatal: something odd",
        "Fatal: wrong password",
        "subprocess ssh: Host key verification failed.\nFatal: unable to open repository at x",
        "Fatal: oauth2: token expired",
        "Fatal: Access Denied",
    ]
    return [
        br._map_failure(br.ProcessResult(returncode=1, stderr=s.encode()))
        for s in samples
    ]


def test_user_facing_failure_messages_say_backup_not_repository_or_snapshot() -> None:
    for message in _all_messages():
        assert "repository" not in message.lower()
        assert "snapshot" not in message.lower()


def test_base_env_does_not_inherit_other_restic_variables_but_passes_proxies(
    tmp_path: Path, monkeypatch
) -> None:
    for name, value in {
        "RESTIC_REPOSITORY": "s3:https://other/backup",
        "RESTIC_PASSWORD_COMMAND": "secret-command",
        "RESTIC_KEY_HINT": "deadbeef",
        "RESTIC_COMPRESSION": "max",
        "RESTIC_PASSWORD": "other-password",
        "HTTP_PROXY": "http://proxy.example:8080",
        "HTTPS_PROXY": "http://secure-proxy.example:8443",
        "NO_PROXY": "localhost,127.0.0.1",
        "http_proxy": "http://lower-proxy.example:8080",
        "https_proxy": "http://lower-secure.example:8443",
        "no_proxy": "localhost",
    }.items():
        monkeypatch.setenv(name, value)
    settings = sup.settings(tmp_path)
    env = br._base_env()
    assert not any(name.startswith("RESTIC_") for name in env)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
        assert name in env

    dest = bc.new_destination_record(
        Path(settings.data_dir),
        {"name": "USB", "kind": "local", "path": str(tmp_path / "repo")},
    )
    built = br.build_environment(
        settings, dest, password_file=bc.key_path(settings.data_dir)
    )
    restic_names = {name for name in built if name.startswith("RESTIC_")}
    assert restic_names == {"RESTIC_PASSWORD_FILE", "RESTIC_CACHE_DIR"}
    assert built["RESTIC_PASSWORD_FILE"] == str(bc.key_path(settings.data_dir))
    assert "other-password" not in json.dumps(built)


def test_version_cache_ttl_present_and_missing(tmp_path: Path, monkeypatch) -> None:
    br.clear_version_cache()
    clock = [1000.0]
    monkeypatch.setattr(br, "_monotonic", lambda: clock[0])
    script, log_path = sup.fake_restic(
        tmp_path,
        """
if "version" in args:
    print("restic 0.16.4-fake")
sys.exit(0)
""",
    )
    settings = Settings(data_dir=str(tmp_path / "vault"), restic_path=str(script), disable_dotenv=True)
    assert br.restic_version(settings) == "restic 0.16.4-fake"
    assert br.restic_version(settings) == "restic 0.16.4-fake"
    assert len(sup.read_calls(log_path)) == 1
    clock[0] += 59.0
    br.restic_version(settings)
    assert len(sup.read_calls(log_path)) == 1
    clock[0] += 2.0
    br.restic_version(settings)
    assert len(sup.read_calls(log_path)) == 2

    br.clear_version_cache()
    missing_clock = [2000.0]
    monkeypatch.setattr(br, "_monotonic", lambda: missing_clock[0])
    attempts = {"count": 0}

    def fake_probe(argv, env):
        attempts["count"] += 1
        return None

    monkeypatch.setattr(br, "_probe_version", fake_probe)
    missing_settings = Settings(
        data_dir=str(tmp_path / "vault2"),
        restic_path=str(tmp_path / "no-such-restic"),
        disable_dotenv=True,
    )
    assert br.restic_version(missing_settings) is None
    assert br.restic_version(missing_settings) is None
    assert attempts["count"] == 1
    missing_clock[0] += 4.0
    br.restic_version(missing_settings)
    assert attempts["count"] == 1
    missing_clock[0] += 2.0
    br.restic_version(missing_settings)
    assert attempts["count"] == 2


def test_status_building_runs_in_thread_for_every_route(tmp_path: Path, monkeypatch) -> None:
    settings = sup.settings(tmp_path)
    app = create_app(settings)
    app.state.backup_scheduler = None
    observed: list[threading.Thread] = []

    def fake_status_response(request):
        observed.append(threading.current_thread())
        return {"ok": True}

    monkeypatch.setattr(backups_router, "_status_response", fake_status_response)

    async def scenario() -> None:
        loop_thread = threading.current_thread()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
            )
            assert resp.status_code == 200
            assert (await client.get("/api/backups")).status_code == 200
            off = dict(bc.DEFAULT_SCHEDULE, enabled=False)
            assert (await client.put("/api/backups/schedule", json=off)).status_code == 200
        assert observed
        assert all(thread is not loop_thread for thread in observed)

    asyncio.run(scenario())


def test_rclone_program_option_uses_settings_path(tmp_path: Path) -> None:
    settings = sup.settings(tmp_path, rclone_path="/opt/synthetic bin/rclone")
    dest = bc.new_destination_record(
        Path(settings.data_dir),
        {"name": "Cloud", "kind": "rclone", "remote": "myremote", "path": "kindesk"},
    )
    argv, _env = br.build_restic_command(settings, dest, ["snapshots", "--json"])
    assert "-o" in argv
    idx = argv.index("-o")
    assert argv[idx + 1] == "rclone.program=/opt/synthetic bin/rclone"
    assert argv[idx + 2 :] == ["snapshots", "--json"]


def test_401_requires_rclone_http_status_and_damage_wins() -> None:
    damaged = br.ProcessResult(
        returncode=1,
        stderr=(
            b"pack abc: unexpected file size: got 401, expected 900\n"
            b"Fatal: repository contains errors\n"
        ),
    )
    for dest in (
        None,
        {"kind": "rclone"},
        {"kind": "s3"},
        {"kind": "local"},
    ):
        assert br._classify_failure(damaged, dest)[0] == "damaged"

    http_401 = br.ProcessResult(
        returncode=1, stderr=b"HTTP 401 Unauthorized"
    )
    assert br._classify_failure(http_401, {"kind": "rclone"})[0] == "rclone_auth"
    assert br._classify_failure(http_401, {"kind": "s3"})[0] != "rclone_auth"
    assert br._classify_failure(http_401, {"kind": "local"})[0] != "rclone_auth"

    s3_denied = br.ProcessResult(
        returncode=1,
        stderr=b"HTTP 401 Unauthorized\nFatal: Access Denied",
    )
    assert br._classify_failure(s3_denied, {"kind": "s3"})[0] == "s3_auth"

    not_http = br.ProcessResult(returncode=1, stderr=b"error: got 401 bytes")
    assert br._classify_failure(not_http, {"kind": "rclone"})[0] != "rclone_auth"


def test_listed_key_that_cannot_be_downloaded_names_the_rclone_version() -> None:
    stderr = (
        "Load(<key/1fdf24595b>, 0, 0) returned error, retrying after 1.4s: "
        "<key/1fdf24595b> does not exist\n"
        "Fatal: wrong password or no key found\n"
    )
    result = br.ProcessResult(returncode=1, stderr=stderr.encode())
    cloud = {"kind": "rclone"}
    assert br._classify_failure(result, cloud) == (
        "rclone_download",
        br.RCLONE_DOWNLOAD_MESSAGE,
    )
    timed_out = br.ProcessResult(
        returncode=-15, stderr=stderr.splitlines()[0].encode(), timed_out=True
    )
    assert br._classify_failure(timed_out, cloud)[0] == "rclone_download"
    assert br._classify_failure(result, {"kind": "local"})[0] == "wrong_key"
    really_wrong = br.ProcessResult(
        returncode=1, stderr=b"Fatal: wrong password or no key found\n"
    )
    assert br._classify_failure(really_wrong, cloud)[0] == "wrong_key"
