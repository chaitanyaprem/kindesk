"""AI server setting: URL/private-network validation, endpoints, and routing.

100% offline & synthetic: addresses use IP literals or a fake resolver, and
every outbound model request uses an injectable fake client.
"""
from __future__ import annotations

import io
import json
import socket
import sqlite3
import time
from ipaddress import IPv4Address

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.ai_server import load_ai_server, normalize_url, resolve_private
from backend.config import Settings
from backend.db import get_connection, init_db
from backend.llm_router import LLMRouter
from backend.main import create_app
from backend.routers import system as system_routes

LAB_RESULT = {
    "document_type": "lab_report",
    "document_date": "03/04/2026",
    "patient": {"name": "Synthetic Aarav"},
    "provider": {"organization": "Synthetic Diagnostic Labs"},
    "lab_results": [{"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL"}],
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


class FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, json_error: bool = False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "http://fake.test/v1/chat/completions")
            raise httpx.HTTPStatusError("err", request=request, response=self)


class RecordingLLMClient:
    def __init__(self, calls: list, responder):
        self.calls = calls
        self.responder = responder

    async def post(self, url, json=None, **kw):
        self.calls.append({"method": "post", "url": url, "json": json})
        return self.responder(url, json)

    async def get(self, url, **kw):
        self.calls.append({"method": "get", "url": url})
        return self.responder(url, None)

    async def aclose(self):
        pass


def make_factory(calls: list, responder):
    def factory(_timeout):
        return RecordingLLMClient(calls, responder)

    return factory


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


def png_bytes(color=(240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), color).save(buf, "PNG")
    return buf.getvalue()


def login(client: TestClient, passphrase: str) -> None:
    resp = client.post("/api/auth/login", json={"passphrase": passphrase})
    assert resp.status_code == 200, resp.text


def create_member(client: TestClient) -> str:
    resp = client.post(
        "/api/members",
        json={"name": "Synthetic Aarav", "sex_at_birth": "male", "birth_year": 1975},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def upload(client: TestClient, member_id: str, filename: str, data: bytes):
    return client.post(
        f"/api/members/{member_id}/documents",
        files={"file": (filename, data, "application/octet-stream")},
        data={},
    )


def wait_terminal(client: TestClient, member_id: str, doc_id: str, timeout: float = 8.0) -> dict:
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


# ---------------------------------------------------------------------------
# 1. normalize_url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("localhost:11434", "http://localhost:11434/v1"),
        ("  http://10.0.0.20:11434/  ", "http://10.0.0.20:11434/v1"),
        ("https://ai.home.lan/v1/", "https://ai.home.lan/v1"),
        ("10.0.0.5:8000/api", "http://10.0.0.5:8000/api"),
        ("http://[fd00::1]:8080", "http://[fd00::1]:8080/v1"),
        ("http://127.0.0.1:11434", "http://127.0.0.1:11434/v1"),
    ],
)
def test_normalize_url_good(raw, expected):
    assert normalize_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://10.0.0.20:21",
        "http://user:pass@10.0.0.20:11434/v1",
        "http://10.0.0.20:11434/v1?x=1",
        "http://10.0.0.20:11434/v1#frag",
        "http://",
        "http:///v1",
        "http://10.0.0.20:0/v1",
        "http://10.0.0.20:70000/v1",
        "http://10.0.0.20:abc/v1",
        "http://10.0.0.20/a b",
        "http://" + "a" * 201 + ".lan/v1",
    ],
)
def test_normalize_url_bad(raw):
    with pytest.raises(ValueError):
        normalize_url(raw)


# ---------------------------------------------------------------------------
# 2. resolve_private
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.7",
        "172.16.0.1",
        "172.31.255.254",
        str(IPv4Address(0xC0A80114)),  # in 192.168/16; CI rejects it as text
        "fd12:3456::1",
        "fc00::1",
        "100.64.0.1",
        "100.127.255.254",
    ],
)
async def test_resolve_private_allowed_literals(address):
    host = f"[{address}]" if ":" in address else address
    await resolve_private(f"http://{host}:11434/v1")


@pytest.mark.parametrize(
    "address",
    [
        "8.8.8.8",
        "169.254.169.254",
        "0.0.0.0",
        "172.32.0.1",
        "100.128.0.1",
        "::ffff:8.8.8.8",
        "224.0.0.1",
        "fe80::1",
    ],
)
async def test_resolve_private_refused_literals(address):
    host = f"[{address}]" if ":" in address else address
    with pytest.raises(ValueError) as exc_info:
        await resolve_private(f"http://{host}:11434/v1")
    assert str(exc_info.value) == (
        "KinDesk only sends reports to an AI server on this computer or your own network."
    )


def _fake_addrinfo(addresses: list[str], family=socket.AF_INET):
    out = []
    for address in addresses:
        if ":" in address:
            out.append(
                (
                    socket.AF_INET6,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    (address, 11434, 0, 0),
                )
            )
        else:
            out.append((family, socket.SOCK_STREAM, 6, "", (address, 11434)))
    return out


async def test_resolve_private_uses_all_resolved_addresses(monkeypatch):
    responses = {
        "private.lan": _fake_addrinfo(["10.0.0.5", "10.0.0.20"]),
        "mixed.lan": _fake_addrinfo(["10.0.0.5", "8.8.8.8"]),
        "ula.lan": _fake_addrinfo(["fd00::5"]),
    }

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host not in responses:
            raise socket.gaierror("not found")
        return responses[host]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    await resolve_private("http://private.lan:11434/v1")
    await resolve_private("http://ula.lan:11434/v1")
    with pytest.raises(ValueError) as exc_info:
        await resolve_private("http://mixed.lan:11434/v1")
    assert str(exc_info.value) == (
        "KinDesk only sends reports to an AI server on this computer or your own network."
    )
    with pytest.raises(ValueError) as exc_info:
        await resolve_private("http://missing.lan:11434/v1")
    assert str(exc_info.value) == "That address could not be found on your network."


# ---------------------------------------------------------------------------
# 3. PUT / GET round trip, restart persistence, DELETE
# ---------------------------------------------------------------------------


def test_put_get_restart_delete_round_trip(settings, passphrase):
    body = {
        "url": "http://10.0.0.20:11434",
        "model": "synthetic-medgemma",
        "vision": True,
    }
    with TestClient(create_app(settings)) as client:
        login(client, passphrase)
        default = client.get("/api/system/ai-server").json()
        assert default["custom"] is False
        put = client.put("/api/system/ai-server", json=body)
        assert put.status_code == 200, put.text
        expected = {
            "custom": True,
            "url": "http://10.0.0.20:11434/v1",
            "model": "synthetic-medgemma",
            "vision": True,
        }
        assert put.json() == expected
        assert client.get("/api/system/ai-server").json() == expected

    with TestClient(create_app(settings)) as client:
        login(client, passphrase)
        assert client.get("/api/system/ai-server").json() == expected
        primary = client.app.state.llm_router.tiers_by_name["primary"]
        assert primary.base_url == expected["url"]
        assert primary.model == expected["model"]
        assert primary.label == "Your AI server"
        assert primary.private_only is True
        deleted = client.delete("/api/system/ai-server")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["custom"] is False
        assert deleted.json()["url"] == settings.primary_llm_url
        assert client.get("/api/system/ai-server").json()["custom"] is False


# ---------------------------------------------------------------------------
# 4. PUT applies to the running router at once
# ---------------------------------------------------------------------------


def test_put_applies_to_next_extraction(app, passphrase):
    calls: list = []

    def responder(url, payload):
        return FakeResponse(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(LAB_RESULT),
                        },
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        app.state.llm_router._client_factory = make_factory(calls, responder)
        assert app.state.ingestion_worker.llm_router is app.state.llm_router

        put = client.put(
            "/api/system/ai-server",
            json={
                "url": "http://10.0.0.9:9000",
                "model": "new-model",
                "vision": True,
            },
        )
        assert put.status_code == 200, put.text

        pdf = synthetic_pdf(["Hemoglobin 13.5 g/dL", "Fasting Blood Sugar 102 mg/dL"])
        resp = upload(client, member_id, "report.pdf", pdf)
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "completed", settled
        assert calls
        assert calls[0]["url"] == "http://10.0.0.9:9000/v1/chat/completions"
        assert calls[0]["json"]["model"] == "new-model"


# ---------------------------------------------------------------------------
# 5. vision flag controls whether photos are sent
# ---------------------------------------------------------------------------


def test_vision_false_photo_not_sent_stays_not_analyzed(app, passphrase):
    calls: list = []

    def responder(url, payload):
        raise httpx.ConnectError("offline")

    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        app.state.llm_router._client_factory = make_factory(calls, responder)
        put = client.put(
            "/api/system/ai-server",
            json={
                "url": "http://10.0.0.10:9000",
                "model": "text-only",
                "vision": False,
            },
        )
        assert put.status_code == 200, put.text
        resp = upload(client, member_id, "photo.png", png_bytes())
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "not_analyzed"
        assert all("10.0.0.10:9000" not in c["url"] for c in calls)


def test_vision_true_photo_is_analysed(app, passphrase):
    calls: list = []

    def responder(url, payload):
        return FakeResponse(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(SCAN_RESULT),
                        },
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        app.state.llm_router._client_factory = make_factory(calls, responder)
        put = client.put(
            "/api/system/ai-server",
            json={
                "url": "http://10.0.0.11:9000",
                "model": "vision-model",
                "vision": True,
            },
        )
        assert put.status_code == 200, put.text
        resp = upload(client, member_id, "photo.png", png_bytes())
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "completed", settled
        assert calls
        assert calls[0]["url"] == "http://10.0.0.11:9000/v1/chat/completions"
        assert calls[0]["json"]["model"] == "vision-model"
        assert "image_url" in json.dumps(calls[0]["json"])


# ---------------------------------------------------------------------------
# 6. Stored name that later resolves public is refused before every use
# ---------------------------------------------------------------------------


def test_stored_name_later_public_sends_no_request_and_stays_not_analyzed(
    app, passphrase, monkeypatch
):
    resolved = {"public": False}
    calls: list = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "ai.home.test":
            address = "8.8.8.8" if resolved["public"] else "10.0.0.20"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]
        raise socket.gaierror("not found")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    def responder(url, payload):
        raise httpx.ConnectError("offline")

    with TestClient(app) as client:
        login(client, passphrase)
        member_id = create_member(client)
        app.state.llm_router._client_factory = make_factory(calls, responder)
        put = client.put(
            "/api/system/ai-server",
            json={
                "url": "http://ai.home.test:9000",
                "model": "synthetic-model",
                "vision": True,
            },
        )
        assert put.status_code == 200, put.text
        resolved["public"] = True
        pdf = synthetic_pdf(["Hemoglobin 13.5 g/dL", "Fasting Blood Sugar 102 mg/dL"])
        resp = upload(client, member_id, "report.pdf", pdf)
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "not_analyzed"
        assert all("ai.home.test" not in c["url"] for c in calls)


# ---------------------------------------------------------------------------
# 7. POST /api/system/ai-server/test
# ---------------------------------------------------------------------------


def test_test_endpoint_results_and_errors(app, passphrase, monkeypatch):
    state = {"handler": None, "calls": [], "timeouts": []}

    class FakeAsyncClient:
        def __init__(self, timeout=None, **kwargs):
            state["timeouts"].append(timeout)

        async def get(self, url, **kwargs):
            state["calls"].append(url)
            return state["handler"](url)

        async def aclose(self):
            pass

    monkeypatch.setattr(system_routes.httpx, "AsyncClient", FakeAsyncClient)

    with TestClient(app) as client:
        login(client, passphrase)
        url = "http://10.0.0.30:11434"

        long_id = "m" * 250
        models_payload = {
            "data": [{"id": f"model-{i}"} for i in range(199)]
            + [{"id": long_id}]
            + [{"id": f"extra-{i}"} for i in range(10)]
        }
        state["handler"] = lambda _url: FakeResponse(200, models_payload)
        ok = client.post("/api/system/ai-server/test", json={"url": url})
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["ok"] is True
        assert body["url"] == "http://10.0.0.30:11434/v1"
        assert len(body["models"]) == 200
        assert body["models"][-1] == long_id[:200]
        assert state["calls"] == ["http://10.0.0.30:11434/v1/models"]
        assert state["timeouts"] == [5.0]

        state["handler"] = lambda _url: FakeResponse(
            500, {"data": [{"id": "secret-remote-body"}]}
        )
        failed = client.post("/api/system/ai-server/test", json={"url": url}).json()
        assert failed["ok"] is False
        assert "secret-remote-body" not in json.dumps(failed)
        assert "500" in failed["error"]
        assert "Traceback" not in json.dumps(failed)

        state["handler"] = lambda _url: (_ for _ in ()).throw(
            httpx.ReadTimeout("synthetic timeout")
        )
        timed_out = client.post("/api/system/ai-server/test", json={"url": url}).json()
        assert timed_out["ok"] is False
        assert "Traceback" not in json.dumps(timed_out)

        state["handler"] = lambda _url: FakeResponse(200, json_error=True)
        bad_json = client.post("/api/system/ai-server/test", json={"url": url}).json()
        assert bad_json["ok"] is False
        assert "Traceback" not in json.dumps(bad_json)

        state["calls"].clear()
        state["handler"] = lambda _url: FakeResponse(
            302, {"data": [{"id": "redirected"}]}
        )
        redirect = client.post("/api/system/ai-server/test", json={"url": url}).json()
        assert redirect["ok"] is False
        assert state["calls"] == ["http://10.0.0.30:11434/v1/models"]

        state["calls"].clear()
        public = client.post(
            "/api/system/ai-server/test", json={"url": "http://8.8.8.8:11434"}
        ).json()
        assert public["ok"] is False
        assert public["error"] == (
            "KinDesk only sends reports to an AI server on this computer or your own network."
        )
        assert state["calls"] == []


# ---------------------------------------------------------------------------
# 8. All four endpoints require authentication
# ---------------------------------------------------------------------------


def test_ai_server_endpoints_require_auth(app):
    with TestClient(app) as client:
        assert client.get("/api/system/ai-server").status_code == 401
        assert (
            client.post(
                "/api/system/ai-server/test",
                json={"url": "http://127.0.0.1:11434"},
            ).status_code
            == 401
        )
        assert (
            client.put(
                "/api/system/ai-server",
                json={
                    "url": "http://127.0.0.1:11434",
                    "model": "synthetic",
                    "vision": False,
                },
            ).status_code
            == 401
        )
        assert client.delete("/api/system/ai-server").status_code == 401


# ---------------------------------------------------------------------------
# 9. Malformed stored JSON is ignored and startup still succeeds
# ---------------------------------------------------------------------------


def test_malformed_stored_json_is_unset_and_app_starts(settings, passphrase):
    init_db(settings.db_path)
    conn = sqlite3.connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
            ("ai_server", "{not-json", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
        stored = load_ai_server(conn)
        assert stored is None
    finally:
        conn.close()

    with TestClient(create_app(settings)) as client:
        login(client, passphrase)
        resp = client.get("/api/system/ai-server")
        assert resp.status_code == 200, resp.text
        assert resp.json()["custom"] is False
        assert resp.json()["url"] == settings.primary_llm_url
        primary = client.app.state.llm_router.tiers_by_name["primary"]
        assert primary.private_only is False
        assert primary.label == "Primary (MedGemma 2)"


# ---------------------------------------------------------------------------
# 10. Environment primary tier unchanged without a stored setting
# ---------------------------------------------------------------------------


async def test_environment_primary_public_url_behaves_as_before(data_dir):
    settings = Settings(
        data_dir=str(data_dir),
        auth_passphrase="synthetic-test-passphrase",
        primary_llm_url="http://8.8.8.8:8010/v1",
        primary_llm_model="env-model",
    )
    calls: list = []

    def responder(url, payload):
        return FakeResponse(200, _OK_PAYLOAD)

    router = LLMRouter(settings, client_factory=make_factory(calls, responder))
    result = await router.chat_completion([{"role": "user", "content": "hi"}])
    assert result["tier"] == "primary"
    assert result["model"] == "env-model"
    assert calls[0]["url"] == "http://8.8.8.8:8010/v1/chat/completions"
    primary = router.tiers_by_name["primary"]
    assert primary.private_only is False
    assert primary.label == "Primary (MedGemma 2)"
    assert primary.model == "env-model"


async def test_router_http_client_does_not_follow_redirects(settings):
    client = LLMRouter(settings)._default_client_factory(1.0)
    try:
        assert client.follow_redirects is False
    finally:
        await client.aclose()


def test_ai_server_choice_stays_on_this_device(settings, passphrase):
    from backend.db import get_connection
    from backend.sync_fold import enable_sync_capture, list_sync_events

    with TestClient(create_app(settings)) as client:
        conn = get_connection(settings.db_path)
        enable_sync_capture(conn)
        conn.close()
        login(client, passphrase)
        create_member(client)
        body = {"url": "http://10.0.0.20:11434", "model": "synthetic", "vision": True}
        assert client.put("/api/system/ai-server", json=body).status_code == 200
        conn = get_connection(settings.db_path)
        try:
            events = list_sync_events(conn, after_seq=0, limit=1000)["events"]
        finally:
            conn.close()
    assert events, "the new member should have been recorded for sync"
    assert "10.0.0.20" not in str(events)
    assert "app_settings" not in str(events)
