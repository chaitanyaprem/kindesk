"""Shared helpers for backup tests (synthetic tmp_path data only)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from backend import backup_config as bc
from backend import backup_engine as be
from backend.config import Settings
from backend.db import get_connection, init_db
from backend.vault import init_vault


def mode(path: Path) -> int:
    return os.stat(path).st_mode & 0o777


def settings(tmp_path: Path, name: str = "vault", **overrides) -> Settings:
    data_dir = tmp_path / name
    init_vault(data_dir)
    init_db(data_dir / "kindesk.db")
    kwargs = {
        "data_dir": str(data_dir),
        "auth_passphrase": "synthetic-test-passphrase",
        "auth_disabled": False,
        "cookie_secure": False,
        "session_secret": "synthetic-session-secret",
        "disable_dotenv": True,
        "chat_fallback_llm_url": "",
        "primary_llm_url": "http://127.0.0.1:1/v1",
        "secondary_llm_url": "http://127.0.0.1:1/v1",
        "fallback_llm_url": "http://127.0.0.1:1/v1",
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def add_member(data_dir: Path, name: str = "Synthetic Member") -> None:
    conn = get_connection(data_dir / "kindesk.db")
    try:
        conn.execute(
            "INSERT INTO members(id,name,relationship,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            (
                "m" + os.urandom(4).hex(),
                name,
                "self",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def ready_key(data_dir: Path) -> str:
    key = bc.set_generated_key(data_dir)
    assert bc.confirm_recovery_key(data_dir, key.split("-")[-1])
    return key


def configured_local(
    tmp_path: Path,
    *,
    name: str = "vault",
    repo_name: str = "repo",
    schedule_updates: dict | None = None,
    **overrides,
):
    s = settings(tmp_path, name, **overrides)
    key = ready_key(Path(s.data_dir))
    parent = tmp_path / repo_name
    parent.mkdir()
    repository = parent / "store"
    dest = bc.new_destination_record(
        Path(s.data_dir),
        {"name": "USB", "kind": "local", "path": str(repository)},
    )
    be.add_destination(s, dest)
    config = bc.ensure_config(s.data_dir)
    config["destinations"].append(dest)
    if schedule_updates:
        config["schedule"].update(schedule_updates)
    bc.save_config(s.data_dir, config)
    return s, dest, repository, key


def fake_binary(tmp_path: Path, content: str, name: str) -> Path:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n{content}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def fake_restic(tmp_path: Path, body: str, name: str = "fake-restic") -> tuple[Path, Path]:
    log_path = tmp_path / "fake-restic-calls.jsonl"
    script = fake_binary(
        tmp_path,
        f"""import json, os, signal, sys, time
LOG = {str(log_path)!r}
with open(LOG, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
args = sys.argv[1:]
{body}
""",
        name,
    )
    return script, log_path


def read_calls(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def hash_tree(root: Path) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = be._hash_file(path)
    return result


def use_cli_env(monkeypatch, data_dir: Path) -> None:
    monkeypatch.setenv("KINDESK_DATA_DIR", str(data_dir))
    monkeypatch.setenv("KINDESK_AUTH_PASSPHRASE", "synthetic-test-passphrase")
    monkeypatch.setenv("KINDESK_DISABLE_DOTENV", "true")
    monkeypatch.setenv("KINDESK_LOGOS_MODE", "false")
    monkeypatch.setenv("KINDESK_CHAT_FALLBACK_LLM_URL", "")


def prepare_cli(
    tmp_path: Path,
    monkeypatch,
    *,
    name: str = "vault",
    repo_name: str = "repo",
    repo_path: Path | None = None,
):
    data_dir = tmp_path / name
    init_vault(data_dir)
    init_db(data_dir / "kindesk.db")
    add_member(data_dir)
    (data_dir / "files" / "member").mkdir(parents=True)
    os.chmod(data_dir / "files" / "member", 0o700)
    (data_dir / "files" / "member" / "note.txt").write_text(
        "synthetic note", encoding="utf-8"
    )
    os.chmod(data_dir / "files" / "member" / "note.txt", 0o600)
    s = settings(tmp_path, name)
    key = ready_key(data_dir)
    if repo_path is None:
        parent = tmp_path / repo_name
        parent.mkdir()
        repo_path = parent / "store"
    dest = bc.new_destination_record(
        data_dir, {"name": "USB", "kind": "local", "path": str(repo_path)}
    )
    be.add_destination(s, dest)
    config = bc.ensure_config(data_dir)
    config["destinations"].append(dest)
    config["schedule"]["enabled"] = False
    bc.save_config(data_dir, config)
    use_cli_env(monkeypatch, data_dir)
    return s, dest, repo_path, key
