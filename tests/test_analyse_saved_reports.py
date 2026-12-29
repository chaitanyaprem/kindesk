"""Analysis of saved (not_analyzed) reports, vision-only routing, and model health.

100% offline & synthetic: all vaults live in pytest tmp dirs, LLM routers are
fakes or use an injectable httpx client.
"""
from __future__ import annotations

import io
import json
import time
from pathlib import Path

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.config import Settings
from backend.llm_router import (
    LLMRouter,
    LLMTier,
    LLMUnavailableError,
)

LAB_RESULT = {
    "document_type": "lab_report",
    "document_date": "03/04/2026",
    "patient": {"name": "Aarav Verma"},
    "provider": {"organization": "Synthetic Diagnostic Labs"},
    "lab_results": [
        {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL"},
        {"test_name": "FBS", "value_num": 102, "unit": "mg/dL"},
    ],
    "summary": "Synthetic panel.",
    "title": "Synthetic panel",
}

SCAN_RESULT = {
    "summary": "Synthetic teaching image walkthrough.",
    "modality": "photo",
    "structured_notes": [
        {"title": "A", "note": "Synthetic note A."},
        {"title": "B", "note": "Synthetic note B."},
        {"title": "C", "note": "Synthetic note C."},
        {"title": "D", "note": "Synthetic note D."},
    ],
    "reasoning_summary": "Synthetic visual reasoning.",
}

_OK_PAYLOAD = {
    "choices": [
        {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    ]
}


def make_tier(
    name: str,
    *,
    supports_vision: bool = True,
    chat_only: bool = False,
    model: str | None = None,
) -> LLMTier:
    return LLMTier(
        name=name,
        label=name,
        base_url=f"http://fake/{name}/v1",
        model=model or f"model-{name}",
        connect_timeout=1.0,
        supports_vision=supports_vision,
        chat_only=chat_only,
    )


class FakeAnalysisRouter:
    def __init__(self, tiers=None, probes=None):
        self.tiers = tiers or [
            make_tier("primary"),
            make_tier("secondary"),
            make_tier("fallback", supports_vision=False),
        ]
        self.probes = probes or {}
        self.extract_ok = False
        self.probe_calls = 0
        self.calls: list[dict] = []
        self.active_tier = self.tiers[0].name if self.tiers else "primary"
        self.last_failover_at = None
        self.last_failover_reason = None
        self.tier_errors = {t.name: 0 for t in self.tiers}

    async def probe_health(self):
        self.probe_calls += 1
        out = []
        for tier in self.tiers:
            spec = self.probes.get(tier.name, {"status": "offline"})
            out.append(
                {
                    "tier": tier.name,
                    "label": tier.label,
                    "status": spec.get("status", "offline"),
                    "latency_ms": 1,
                    "models_count": 1,
                    "url": tier.base_url,
                    "model": spec.get("model", tier.model),
                    "model_available": spec.get("model_available"),
                    "error": None,
                }
            )
        return out

    async def chat_completion(
        self,
        messages,
        *,
        tools=None,
        response_format=None,
        enable_thinking=False,
        require_vision=False,
        max_tokens=4096,
        temperature=0.2,
    ):
        self.calls.append({"messages": messages, "require_vision": require_vision})
        if not self.extract_ok:
            raise LLMUnavailableError("all LLM tiers failed (last: primary: ConnectError)")
        result = SCAN_RESULT if require_vision else LAB_RESULT
        return {
            "tier": self.tiers[0].name,
            "model": self.tiers[0].model,
            "content": json.dumps(result),
            "thinking": "",
            "tool_calls": None,
            "raw": {},
        }


class ScriptedClient:
    """httpx.AsyncClient stand-in with scripted post/get responses."""

    def __init__(self, script: list):
        self._script = script
        self.calls: list[dict] = []

    def _next(self):
        if not self._script:
            return FakeResponse(200, _OK_PAYLOAD)
        return self._script.pop(0)

    async def post(self, url, json=None, **kw):
        self.calls.append({"method": "post", "url": url, "json": json})
        item = self._next()
        if isinstance(item, BaseException):
            raise item
        return item

    async def get(self, url, **kw):
        self.calls.append({"method": "get", "url": url})
        item = self._next()
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        pass


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "http://fake.test/v1/chat/completions")
            raise httpx.HTTPStatusError("err", request=request, response=self)


class FakeStreamResponse:
    def __init__(self, lines: list[str], status_code: int = 200):
        self._lines = lines
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"unexpected HTTP {self.status_code}")

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _StreamCM:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class StreamingClient(ScriptedClient):
    def stream(self, method, url, json=None, **kw):
        self.calls.append({"method": "stream", "url": url, "json": json})
        item = self._next()
        if isinstance(item, BaseException):
            raise item
        return _StreamCM(item)


def synthetic_pdf(text_lines: list[str]) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in text_lines:
        page.insert_text((72, y), line)
        y += 18
    data = doc.tobytes()
    doc.close()
    return data


def png_bytes(size=(320, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (240, 240, 240)).save(buf, "PNG")
    return buf.getvalue()


def create_member(client: TestClient, name: str = "Synthetic Aarav") -> str:
    resp = client.post(
        "/api/members",
        json={"name": name, "sex_at_birth": "male", "birth_year": 1975},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def upload(client: TestClient, member_id: str, filename: str, data: bytes, **form):
    return client.post(
        f"/api/members/{member_id}/documents",
        files={"file": (filename, data, "application/octet-stream")},
        data=form,
    )


def wait_terminal(
    client: TestClient, member_id: str, doc_id: str, timeout: float = 8.0
) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/api/members/{member_id}/documents/{doc_id}/status")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last["document"]["status"] in (
            "completed",
            "failed",
            "not_analyzed",
            "password_required",
        ):
            return last
        time.sleep(0.05)
    raise AssertionError(f"ingestion did not reach a terminal state: {last}")


def wait_completed(
    client: TestClient, member_id: str, doc_id: str, timeout: float = 8.0
) -> dict:
    settled = wait_terminal(client, member_id, doc_id, timeout=timeout)
    assert settled["document"]["status"] == "completed", settled
    return settled


def upload_waiting(
    client: TestClient,
    member_id: str,
    filename: str = "report.pdf",
    data: bytes | None = None,
    **form,
) -> str:
    if data is None:
        data = synthetic_pdf(
            ["Hemoglobin 13.5 g/dL", "Fasting Blood Sugar 102 mg/dL"]
        )
    resp = upload(client, member_id, filename, data, **form)
    assert resp.status_code == 201, resp.text
    doc_id = resp.json()["document"]["id"]
    settled = wait_terminal(client, member_id, doc_id)
    assert settled["document"]["status"] == "not_analyzed", settled
    return doc_id


def wire(app, router) -> None:
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router


def login(client: TestClient, passphrase: str) -> None:
    resp = client.post("/api/auth/login", json={"passphrase": passphrase})
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Analysis overview + endpoints
# ---------------------------------------------------------------------------


def test_analysis_overview_no_waiting_docs_skips_probe(app, settings, passphrase):
    router = FakeAnalysisRouter(
        probes={"primary": {"status": "online", "model_available": True}}
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        resp = client.get(f"/api/members/{member_id}/analysis")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "waiting": 0,
            "ready": 0,
            "reason": None,
            "model": None,
        }
        assert router.probe_calls == 0


def test_two_text_pdfs_ready_and_analyse_all(app, settings, passphrase):
    router = FakeAnalysisRouter(
        probes={"primary": {"status": "online", "model_available": True}}
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        doc_a = upload_waiting(client, member_id, "a.pdf")
        doc_b = upload_waiting(client, member_id, "b.pdf")

        overview = client.get(f"/api/members/{member_id}/analysis").json()
        assert overview == {
            "waiting": 2,
            "ready": 2,
            "reason": None,
            "model": None,
        }

        router.extract_ok = True
        queued = client.post(f"/api/members/{member_id}/analysis")
        assert queued.status_code == 200, queued.text
        body = queued.json()
        assert body["queued"] == 2
        assert body["overview"]["waiting"] == 0
        assert body["overview"]["ready"] == 0
        assert body["overview"]["reason"] is None

        wait_completed(client, member_id, doc_a)
        wait_completed(client, member_id, doc_b)
        after = client.get(f"/api/members/{member_id}/analysis").json()
        assert after["waiting"] == 0 and after["ready"] == 0


def test_fallback_text_tier_analyses_pdf_only_photo_needs_vision(
    app, settings, passphrase
):
    router = FakeAnalysisRouter(
        probes={
            "fallback": {
                "status": "online",
                "model_available": True,
                "model": "synthetic-fallback",
            }
        }
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        pdf_id = upload_waiting(client, member_id, "text.pdf")
        photo_id = upload_waiting(client, member_id, "photo.png", png_bytes())

        overview = client.get(f"/api/members/{member_id}/analysis").json()
        assert overview == {
            "waiting": 2,
            "ready": 1,
            "reason": "needs_vision",
            "model": None,
        }

        router.extract_ok = True
        queued = client.post(f"/api/members/{member_id}/analysis")
        assert queued.status_code == 200, queued.text
        body = queued.json()
        assert body["queued"] == 1
        assert body["overview"] == {
            "waiting": 1,
            "ready": 0,
            "reason": "needs_vision",
            "model": None,
        }

        wait_completed(client, member_id, pdf_id)
        photo = client.get(
            f"/api/members/{member_id}/documents/{photo_id}/status"
        ).json()
        assert photo["document"]["status"] == "not_analyzed"


def test_fallback_missing_model_reports_model_missing_and_409(
    app, settings, passphrase
):
    router = FakeAnalysisRouter(
        probes={
            "fallback": {
                "status": "online",
                "model_available": False,
                "model": "gemma4:e4b",
            }
        }
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        doc_id = upload_waiting(client, member_id)

        overview = client.get(f"/api/members/{member_id}/analysis").json()
        assert overview == {
            "waiting": 1,
            "ready": 0,
            "reason": "model_missing",
            "model": "gemma4:e4b",
        }

        resp = client.post(f"/api/members/{member_id}/analysis")
        assert resp.status_code == 409
        assert resp.json()["detail"] == "No saved report can be analysed right now"
        status = client.get(
            f"/api/members/{member_id}/documents/{doc_id}/status"
        ).json()
        assert status["document"]["status"] == "not_analyzed"


def test_own_server_without_the_chosen_model_reports_model_missing(
    app, settings, passphrase
):
    own = LLMTier(
        name="primary",
        label="Your AI server",
        base_url="http://10.0.0.9:9000/v1",
        model="not-installed",
        connect_timeout=1.0,
        private_only=True,
    )
    router = FakeAnalysisRouter(
        tiers=[own, make_tier("fallback", supports_vision=False)],
        probes={"primary": {"status": "online", "model_available": False}},
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        upload_waiting(client, member_id)
        assert client.get(f"/api/members/{member_id}/analysis").json() == {
            "waiting": 1,
            "ready": 0,
            "reason": "model_missing",
            "model": "not-installed",
        }


def test_no_server_online_reports_no_server_and_409(app, settings, passphrase):
    router = FakeAnalysisRouter(probes={})
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        doc_id = upload_waiting(client, member_id)

        overview = client.get(f"/api/members/{member_id}/analysis").json()
        assert overview["waiting"] == 1
        assert overview["ready"] == 0
        assert overview["reason"] == "no_server"

        resp = client.post(f"/api/members/{member_id}/analysis")
        assert resp.status_code == 409
        assert (
            client.get(f"/api/members/{member_id}/documents/{doc_id}/status").json()[
                "document"
            ]["status"]
            == "not_analyzed"
        )


def test_chat_fallback_online_alone_is_no_server(app, settings, passphrase):
    router = FakeAnalysisRouter(
        tiers=[
            make_tier("primary"),
            make_tier("secondary"),
            make_tier(
                "chat_fallback",
                supports_vision=False,
                chat_only=True,
            ),
            make_tier("fallback", supports_vision=False),
        ],
        probes={
            "chat_fallback": {"status": "online", "model_available": True}
        },
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        upload_waiting(client, member_id)

        overview = client.get(f"/api/members/{member_id}/analysis").json()
        assert overview == {
            "waiting": 1,
            "ready": 0,
            "reason": "no_server",
            "model": None,
        }
        assert client.post(f"/api/members/{member_id}/analysis").status_code == 409


def test_member_scoping_unknown_member_and_auth(app, settings, passphrase):
    router = FakeAnalysisRouter(
        probes={"primary": {"status": "online", "model_available": True}}
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_a = create_member(client, "Synthetic Aarav")
        member_b = create_member(client, "Synthetic Priya")
        doc_a = upload_waiting(client, member_a, "a.pdf")
        doc_b = upload_waiting(client, member_b, "b.pdf")

        overview = client.get(f"/api/members/{member_a}/analysis").json()
        assert overview["waiting"] == 1 and overview["ready"] == 1

        router.extract_ok = True
        resp = client.post(f"/api/members/{member_a}/analysis")
        assert resp.status_code == 200
        assert resp.json()["queued"] == 1
        wait_completed(client, member_a, doc_a)
        b_status = client.get(
            f"/api/members/{member_b}/documents/{doc_b}/status"
        ).json()
        assert b_status["document"]["status"] == "not_analyzed"

        assert client.get("/api/members/unknown-member/analysis").status_code == 404
        assert client.post("/api/members/unknown-member/analysis").status_code == 404

        client.cookies.clear()
        assert client.get(f"/api/members/{member_a}/analysis").status_code == 401
        assert client.post(f"/api/members/{member_a}/analysis").status_code == 401


def test_server_disappears_after_post_returns_to_not_analyzed(
    app, settings, passphrase
):
    router = FakeAnalysisRouter(
        probes={"primary": {"status": "online", "model_available": True}}
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        doc_id = upload_waiting(client, member_id)

        router.extract_ok = False
        resp = client.post(f"/api/members/{member_id}/analysis")
        assert resp.status_code == 200, resp.text
        assert resp.json()["queued"] == 1

        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "not_analyzed"
        assert settled["document"]["status"] != "failed"


def test_verified_medication_survives_analyse_all(app, settings, passphrase):
    router = FakeAnalysisRouter(
        probes={"primary": {"status": "online", "model_available": True}}
    )
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        doc_id = upload_waiting(client, member_id)

        med = client.post(
            f"/api/members/{member_id}/medications",
            json={
                "name": "Synthetic Confirmed Med",
                "document_id": doc_id,
                "verified": True,
            },
        )
        assert med.status_code == 201, med.text
        med_id = med.json()["id"]

        router.extract_ok = True
        resp = client.post(f"/api/members/{member_id}/analysis")
        assert resp.status_code == 200, resp.text
        wait_completed(client, member_id, doc_id)

        meds = client.get(f"/api/members/{member_id}/medications").json()
        kept = [m for m in meds if m["id"] == med_id]
        assert len(kept) == 1
        assert kept[0]["name"] == "Synthetic Confirmed Med"
        assert kept[0]["verified"] == 1


# ---------------------------------------------------------------------------
# Router: vision only for extraction; chat unchanged; model_available probe
# ---------------------------------------------------------------------------


async def test_require_vision_never_calls_text_only_tier(settings):
    tiers = [
        make_tier("primary", supports_vision=True, model="vision-model"),
        make_tier("fallback", supports_vision=False, model="text-model"),
    ]
    scripts = [[httpx.ConnectError("vision down")]]
    clients: list[ScriptedClient] = []

    def factory(_timeout):
        client = ScriptedClient(scripts[len(clients)] if len(scripts) > len(clients) else [])
        clients.append(client)
        return client

    router = LLMRouter(settings, tiers=tiers, client_factory=factory)
    with pytest.raises(LLMUnavailableError):
        await router.chat_completion(
            [{"role": "user", "content": "read image"}], require_vision=True
        )
    assert len(clients) == 1
    assert clients[0].calls[0]["url"] == "http://fake/primary/v1/chat/completions"
    assert "fallback" not in " ".join(
        c["url"] for client in clients for c in client.calls
    )

    # No vision tier configured at all -> also LLMUnavailableError, no calls.
    text_only = [make_tier("fallback", supports_vision=False, model="text-model")]
    no_calls: list[ScriptedClient] = []

    def no_call_factory(_timeout):
        client = ScriptedClient([])
        no_calls.append(client)
        return client

    router = LLMRouter(settings, tiers=text_only, client_factory=no_call_factory)
    with pytest.raises(LLMUnavailableError):
        await router.chat_completion(
            [{"role": "user", "content": "read image"}], require_vision=True
        )
    assert no_calls == []

    # require_vision=False still uses the text-only tier after vision fails.
    scripts = [[httpx.ConnectError("primary down")], [FakeResponse(200, _OK_PAYLOAD)]]
    clients = []

    def failover_factory(_timeout):
        client = ScriptedClient(scripts[len(clients)] if len(scripts) > len(clients) else [])
        clients.append(client)
        return client

    router = LLMRouter(settings, tiers=tiers, client_factory=failover_factory)
    result = await router.chat_completion(
        [{"role": "user", "content": "plain text"}], require_vision=False
    )
    assert result["tier"] == "fallback"
    assert clients[1].calls[0]["url"] == "http://fake/fallback/v1/chat/completions"


async def test_stream_chat_completion_still_degrades_to_text_tier(settings):
    tiers = [
        make_tier("primary", supports_vision=True, model="vision-model"),
        make_tier("fallback", supports_vision=False, model="text-model"),
    ]
    sse_lines = [
        'data: {"choices":[{"delta":{"content":"hello"},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ]
    scripts = [[httpx.ConnectError("primary down")], [FakeStreamResponse(sse_lines)]]
    clients: list[StreamingClient] = []

    def factory(_timeout):
        client = StreamingClient(
            scripts[len(clients)] if len(scripts) > len(clients) else []
        )
        clients.append(client)
        return client

    router = LLMRouter(settings, tiers=tiers, client_factory=factory)
    events = [
        ev
        async for ev in router.stream_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
    ]
    tier_events = [e for e in events if e["type"] == "tier"]
    assert tier_events == [
        {"type": "tier", "tier": "fallback", "model": "text-model"}
    ]
    assert "".join(e["text"] for e in events if e["type"] == "token") == "hello"
    assert clients[1].calls[0]["url"] == "http://fake/fallback/v1/chat/completions"


async def test_probe_health_model_available_values(settings):
    tiers = [
        make_tier("primary", model="model-a"),
        make_tier("secondary", model="llava:latest"),
        make_tier("fallback", supports_vision=False, model="missing-model"),
    ]
    by_url = {
        "http://fake/primary/v1/models": FakeResponse(
            200, {"data": [{"id": "model-a"}]}
        ),
        "http://fake/secondary/v1/models": FakeResponse(
            200, {"data": [{"id": "llava"}]}
        ),
        "http://fake/fallback/v1/models": FakeResponse(
            200, {"data": [{"id": "other-model"}]}
        ),
    }

    class UrlClient(ScriptedClient):
        async def get(self, url, **kw):
            self.calls.append({"method": "get", "url": url})
            return by_url[url]

    router = LLMRouter(settings, tiers=tiers, client_factory=lambda _t: UrlClient([]))
    probes = await router.probe_health()
    assert [p["model_available"] for p in probes] == [True, True, False]

    by_url_unknown = {
        "http://fake/primary/v1/models": httpx.ConnectError("offline"),
        "http://fake/secondary/v1/models": FakeResponse(503, {}),
        "http://fake/fallback/v1/models": FakeResponse(200, {"data": "not-a-list"}),
    }

    class UnknownClient(ScriptedClient):
        async def get(self, url, **kw):
            self.calls.append({"method": "get", "url": url})
            item = by_url_unknown[url]
            if isinstance(item, BaseException):
                raise item
            return item

    router = LLMRouter(
        settings, tiers=tiers, client_factory=lambda _t: UnknownClient([])
    )
    probes = await router.probe_health()
    assert [p["model_available"] for p in probes] == [None, None, None]


# ---------------------------------------------------------------------------
# Uploaded photo with only text tier reachable
# ---------------------------------------------------------------------------


def test_photo_upload_only_text_tier_stays_not_analyzed_without_text_call(
    app, settings, passphrase
):
    calls: list[dict] = []

    class RecordingClient(ScriptedClient):
        async def post(self, url, json=None, **kw):
            calls.append({"url": url, "json": json})
            raise httpx.ConnectError("vision tier down")

    router = LLMRouter(settings, client_factory=lambda _t: RecordingClient([]))
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        resp = upload(client, member_id, "photo.png", png_bytes())
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]

        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "not_analyzed"
        assert calls, "expected vision tiers to be attempted"
        assert all("11434" not in c["url"] for c in calls)
        assert all("/fallback/" not in c["url"] for c in calls)


def test_report_with_files_on_another_device_is_not_ready(app, settings, passphrase):
    router = FakeAnalysisRouter(probes={"primary": {"status": "online"}})
    wire(app, router)
    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        pdf_id = upload_waiting(client, member_id, "text.pdf")
        photo_id = upload_waiting(client, member_id, "photo.png", png_bytes())
        page = Path(settings.data_dir) / "files" / member_id / f"{photo_id}_p1.png"
        aside = page.read_bytes()
        page.unlink()

        router.extract_ok = True
        body = client.post(f"/api/members/{member_id}/analysis").json()
        assert body["queued"] == 1
        assert body["overview"] == {
            "waiting": 1,
            "ready": 0,
            "reason": "files_pending",
            "model": None,
        }
        wait_completed(client, member_id, pdf_id)
        assert client.post(f"/api/members/{member_id}/analysis").status_code == 409

        page.write_bytes(aside)
        overview = client.get(f"/api/members/{member_id}/analysis").json()
        assert (overview["waiting"], overview["ready"]) == (1, 1)


def _pull(source_db, target_db, target_dir, after: int) -> int:
    from backend.db import get_connection
    from backend.sync_fold import apply_sync_events, list_sync_events

    source, target = get_connection(source_db), get_connection(target_db)
    try:
        while True:
            page = list_sync_events(source, after_seq=after, limit=1000)
            result = apply_sync_events(target, page["events"], data_dir=target_dir)
            assert result["rejected"] == 0, result
            after = page["last_seq"]
            if not page["has_more"]:
                return after
    finally:
        source.close()
        target.close()


def test_analysis_on_one_device_reaches_the_other(app, settings, passphrase, tmp_path):
    from backend.db import get_connection, init_db
    from backend.sync_fold import enable_sync_capture
    from backend.vault import init_vault

    other = tmp_path / "other-device"
    init_vault(other)
    init_db(other / "kindesk.db")

    def other_state():
        conn = get_connection(other / "kindesk.db")
        try:
            return (
                [r[0] for r in conn.execute("SELECT status FROM documents")],
                conn.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0],
            )
        finally:
            conn.close()

    router = FakeAnalysisRouter(probes={"primary": {"status": "online"}})
    wire(app, router)
    with TestClient(app) as client:
        conn = get_connection(settings.db_path)
        enable_sync_capture(conn)
        conn.close()
        login(client, passphrase)
        member_id = create_member(client)
        doc_id = upload_waiting(client, member_id)
        seq = _pull(settings.db_path, other / "kindesk.db", other, 0)
        assert other_state() == (["not_analyzed"], 0)

        router.extract_ok = True
        assert client.post(f"/api/members/{member_id}/analysis").json()["queued"] == 1
        detail = wait_completed(client, member_id, doc_id)
        assert detail
    _pull(settings.db_path, other / "kindesk.db", other, seq)
    status, biomarkers = other_state()
    assert status == ["completed"]
    assert biomarkers == 2
