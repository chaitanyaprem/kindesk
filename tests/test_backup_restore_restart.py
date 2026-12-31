"""Restart helpers and streaming-task tracking for chat streams."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import restart
from backend.db import get_connection
from backend.routers import chat as chat_routes
from tests import backup_support as sup


def test_can_restart_rules(monkeypatch) -> None:
    monkeypatch.delitem(sys.modules, "pytest", raising=False)
    monkeypatch.delitem(sys.modules, "starlette.testclient", raising=False)
    monkeypatch.delitem(sys.modules, "fastapi.testclient", raising=False)
    monkeypatch.setattr(
        restart.sys, "orig_argv", [sys.executable, "uvicorn", "backend.main:app"]
    )
    monkeypatch.setattr(restart.sys, "argv", ["uvicorn", "backend.main:app"])
    assert restart.can_restart() is True
    for args in (
        [sys.executable, "uvicorn", "backend.main:app", "--workers", "2"],
        [sys.executable, "uvicorn", "backend.main:app", "--reload"],
        [sys.executable, "-c", "import uvicorn; uvicorn.run('backend.main:app')"],
    ):
        monkeypatch.setattr(restart.sys, "orig_argv", args)
        monkeypatch.setattr(restart.sys, "argv", args[1:])
        assert restart.can_restart() is False


def test_closing_chat_stream_closes_generator_and_unregisters_task(
    tmp_path: Path, monkeypatch
) -> None:
    settings = sup.settings(tmp_path)
    data_dir = Path(settings.data_dir)
    sup.add_member(data_dir, "Synthetic")
    conn = get_connection(settings.db_path)
    try:
        member_id = conn.execute("SELECT id FROM members LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    closed: list[bool] = []

    async def fake_stream(*args, **kwargs):
        try:
            yield ("token", {"text": "hello"})
            await asyncio.sleep(30)
        finally:
            closed.append(True)

    monkeypatch.setattr(chat_routes, "stream_agent_chat", fake_stream)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(settings=settings, llm_router=object())
        )
    )

    async def scenario() -> None:
        response = await chat_routes.post_chat(
            member_id, chat_routes.ChatBody(message="hi"), request
        )
        iterator = response.body_iterator
        first = await iterator.__anext__()
        assert "token" in first
        assert restart.streaming_task_count() == 1
        await iterator.aclose()
        assert closed == [True]
        assert restart.streaming_task_count() == 0

    asyncio.run(scenario())
    assert restart.streaming_task_count() == 0


def test_reset_restart_state_clears_streaming_tasks(monkeypatch) -> None:
    monkeypatch.setattr(restart.os, "kill", lambda pid, sig: None)

    async def scenario() -> None:
        task = asyncio.create_task(asyncio.sleep(30))
        restart.register_streaming_task(task)
        assert restart.streaming_task_count() == 1
        restart.reset_restart_state()
        assert restart.streaming_task_count() == 0
        assert restart.is_restart_requested() is False
        restart.register_streaming_task(task)
        restart.request_restart()
        assert restart.is_restart_requested() is True
        await asyncio.sleep(0)
        assert task.cancelled() or task.done()
        if not task.done():
            task.cancel()
        try:
            await task
        except BaseException:
            pass
        restart.reset_restart_state()

    asyncio.run(scenario())
    assert restart.streaming_task_count() == 0
