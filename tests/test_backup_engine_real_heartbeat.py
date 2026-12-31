"""Real local restic: heartbeat after changed and unchanged passes."""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from backend import backup_config as bc
from backend import backup_engine as be
from tests import backup_support as sup

REQUIRES_RESTIC = pytest.mark.skipif(
    shutil.which("restic") is None, reason="restic is not installed"
)


@REQUIRES_RESTIC
def test_heartbeat_called_after_success_and_unchanged_skip(tmp_path: Path, monkeypatch, caplog) -> None:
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
    settings, dest, _, _ = sup.configured_local(
        tmp_path, schedule_updates={"enabled": False}
    )
    config = bc.load_config(settings.data_dir)
    config["destinations"][0]["heartbeat_url"] = url
    bc.save_config(settings.data_dir, config)
    (Path(settings.data_dir) / "files" / "a.txt").write_text("one", encoding="utf-8")
    with caplog.at_level(logging.INFO, logger="httpx"):
        assert be.run_backup_pass(settings)[0]["ok"] is True
        assert len(calls) == 1
        assert calls[0]["url"] == url
        assert calls[0]["client"]["timeout"] == 10.0
        assert calls[0]["client"]["follow_redirects"] is False
        assert be.run_backup_pass(settings)[0]["skipped"] is True
        assert len(calls) == 2
    assert "secret-heartbeat-path" not in caplog.text
