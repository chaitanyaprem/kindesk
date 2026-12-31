"""Agentic chat SSE endpoints — strictly scoped per member, household auth
required. Member B can never read, stream, or clear member A's chat (the SQL
is parameterized by member_id everywhere)."""
from __future__ import annotations

import asyncio
import contextlib
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .. import restart
from ..agent import stream_agent_chat
from ..auth import require_auth
from ..db import get_connection, get_member

router = APIRouter(
    prefix="/api/members/{member_id}/chat",
    tags=["chat"],
    dependencies=[Depends(require_auth)],
)


class ChatBody(BaseModel):
    message: str


def _db(request: Request):
    return get_connection(request.app.state.settings.db_path)


@router.post("")
async def post_chat(member_id: str, body: ChatBody, request: Request):
    """SSE stream of the agentic chat pipeline: ``emergency`` (pre-check fired,
    zero LLM calls), ``tier``, ``thinking``, ``tool_call``, ``tool_result``,
    ``token``, ``done``, ``error``."""
    conn = _db(request)
    try:
        member = get_member(conn, member_id)
    finally:
        conn.close()
    if member is None:
        raise HTTPException(status_code=404, detail="member not found")

    settings = request.app.state.settings
    llm_router = getattr(request.app.state, "llm_router", None)
    if llm_router is None:
        raise HTTPException(status_code=503, detail="llm router unavailable")

    async def event_stream():
        task = restart.register_streaming_task(asyncio.current_task())
        try:
            try:
                async with contextlib.aclosing(
                    stream_agent_chat(
                        member_id,
                        body.message,
                        db_path=settings.db_path,
                        llm_router=llm_router,
                    )
                ) as stream:
                    async for kind, payload in stream:
                        yield f"event: {kind}\ndata: {json.dumps(payload, default=str)}\n\n"
            except Exception as exc:  # last-resort surface; never leak stack traces
                yield f"event: error\ndata: {json.dumps({'message': str(exc)})}\n\n"
        finally:
            restart.unregister_streaming_task(task)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/history")
def get_history(member_id: str, request: Request) -> list[dict]:
    """Chronological chat history for this member only, with parsed tool
    traces."""
    conn = _db(request)
    try:
        rows = conn.execute(
            "SELECT id, member_id, role, content, thinking, tool_traces_json,"
            " llm_tier, created_at FROM chat_messages WHERE member_id = ?"
            " ORDER BY id",
            (member_id,),
        ).fetchall()
    finally:
        conn.close()
    history: list[dict] = []
    for row in rows:
        item = dict(row)
        raw = item.pop("tool_traces_json", None)
        try:
            item["tool_traces"] = json.loads(raw) if raw else []
        except ValueError:
            item["tool_traces"] = []
        history.append(item)
    return history


@router.delete("/history")
def delete_history(member_id: str, request: Request) -> dict:
    conn = _db(request)
    try:
        cur = conn.execute(
            "DELETE FROM chat_messages WHERE member_id = ?", (member_id,)
        )
        conn.commit()
        count = cur.rowcount
    finally:
        conn.close()
    return {"deleted": True, "count": count}
