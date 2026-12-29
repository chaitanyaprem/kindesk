"""M2 gate: LLM router invariants/failover, 88+ biomarker normalizer, FHIR R4,
magic-byte upload gate, RAM-only encrypted PDF unlock (zero password
persistence), inline verification, member isolation.

100% offline & synthetic: httpx is faked via the router's injectable client
factory and the ingestion worker's LLM router is replaced with a fake.
"""
from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3
import time
import uuid

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.config import Settings
from backend.ingestion import (
    MAX_PDF_PAGES,
    MAX_UPLOAD_BYTES,
    TEXT_CHUNK_MAX_CHARS,
    TEXT_CHUNK_MAX_PAGES,
    VISION_CHUNK_MAX_PAGES,
    build_text_chunks,
    build_vision_chunks,
    detect_magic_mime,
    merge_chunk_extractions,
    robust_json_parse,
    wrap_untrusted_document,
)
from backend.llm_router import (
    LLMRouter,
    LLMTier,
    LLMUnavailableError,
    ThoughtStreamParser,
    build_chat_payload,
    strip_thinking_blocks,
)
from backend.normalizer import (
    BIOMARKER_CATALOG,
    detect_patient_mismatch,
    lookup_biomarker,
    normalize_biomarker,
    normalize_drug_name,
    parse_indian_date,
    resolve_observed_on,
)

ENCRYPTED_PDF_PASSWORD = "SYNTH-pw-9f3kQzX7-not-a-real-secret"

LAB_EXTRACTION_RESULT = {
    "document_type": "lab_report",
    "document_date": "03/04/2026",
    "patient": {"name": "Aarav Verma"},
    "provider": {"organization": "Synthetic Diagnostic Labs"},
    "lab_results": [
        {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL",
         "ref_low": 13.0, "ref_high": 17.5},
        {"test_name": "FBS", "value_num": 102, "unit": "mg/dL"},
        {"test_name": "SGPT", "value_num": 58, "unit": "U/L"},
        {"test_name": "TLC", "value_num": 7.2, "unit": "10*3/uL"},
        {"test_name": "PCV", "value_num": 42.0, "unit": "%"},
    ],
    "summary": "Synthetic CBC and fasting sugar panel; mildly elevated ALT.",
    "title": "Synthetic CBC + FBS panel",
}

SCAN_EXTRACTION_RESULT = {
    "summary": "Synthetic teaching chest X-ray walkthrough.",
    "modality": "x-ray",
    "structured_notes": [
        {"title": "Lungs", "note": "Synthetic clear lung fields."},
        {"title": "Heart", "note": "Synthetic normal cardiac silhouette."},
        {"title": "Bones", "note": "Synthetic no acute bony abnormality."},
        {"title": "Impression", "note": "Synthetic normal study."},
    ],
    "reasoning_summary": "Step-by-step synthetic visual reasoning.",
}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeRouter:
    """Drop-in LLMRouter stand-in for ingestion integration tests."""

    def __init__(self, result: dict | None = None, tier: str = "primary"):
        self.result = result if result is not None else dict(LAB_EXTRACTION_RESULT)
        self.tier = tier
        self.tiers = [
            LLMTier(
                name=n,
                label=n,
                base_url="http://fake/v1",
                model="fake",
                connect_timeout=1.0,
            )
            for n in ("primary", "secondary", "fallback")
        ]
        self.calls: list[dict] = []
        self.active_tier = tier
        self.last_failover_at = None
        self.last_failover_reason = None
        self.tier_errors = {"primary": 0, "secondary": 0, "fallback": 0}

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
        self.calls.append(
            {
                "messages": messages,
                "tools": tools,
                "response_format": response_format,
                "enable_thinking": enable_thinking,
                "require_vision": require_vision,
            }
        )
        return {
            "tier": self.tier,
            "model": "fake-medgemma",
            "content": json.dumps(self.result),
            "thinking": "",
            "tool_calls": None,
            "raw": {},
        }

    async def probe_health(self):
        return [
            {
                "tier": name,
                "label": name,
                "status": "online",
                "latency_ms": 1,
                "models_count": 1,
                "url": "http://fake/v1",
                "model": "fake",
                "error": None,
            }
            for name in ("primary", "secondary", "fallback")
        ]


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


_OK_PAYLOAD = {
    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]
}


class FakeChatClient:
    """httpx.AsyncClient stand-in consuming a scripted list of outcomes."""

    def __init__(self, script: list, timeouts_seen: list | None = None):
        self._script = script  # shared list: consumed sequentially across attempts
        self._timeouts = timeouts_seen
        self.calls: list[dict] = []
        self.closed = False

    def _next(self):
        if not self._script:
            return FakeResponse(200, _OK_PAYLOAD)
        return self._script.pop(0)

    async def post(self, url, json=None, **kw):
        if self._timeouts is not None:
            self._timeouts.append(("post", self._connect_timeout))
        self.calls.append({"url": url, "json": json})
        item = self._next()
        if isinstance(item, BaseException):
            raise item
        return item

    async def get(self, url, **kw):
        item = self._next()
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        self.closed = True


def make_failover_router(settings: Settings, script: list) -> tuple[LLMRouter, list]:
    """Router whose every client attempt draws from the shared script."""
    timeouts_seen: list = []
    clients: list[FakeChatClient] = []

    def factory(connect_timeout: float):
        client = FakeChatClient(script, timeouts_seen)
        client._connect_timeout = connect_timeout
        clients.append(client)
        return client

    router = LLMRouter(settings, client_factory=factory)
    return router, clients


# ---------------------------------------------------------------------------
# Fixtures (extend conftest with a mocked-LLM app/client)
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_router() -> FakeRouter:
    return FakeRouter()


@pytest.fixture
def mock_app(app, fake_router: FakeRouter):
    app.state.llm_router = fake_router
    app.state.ingestion_worker.llm_router = fake_router
    return app


@pytest.fixture
def auth_mock_client(mock_app, passphrase: str) -> TestClient:
    with TestClient(mock_app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        yield client


def create_member(client: TestClient, name: str = "Synthetic Aarav", **kw) -> str:
    payload = {"name": name, "sex_at_birth": kw.get("sex_at_birth", "male"),
               "birth_year": kw.get("birth_year", 1975)}
    resp = client.post("/api/members", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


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


def encrypted_pdf(user_pw: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Hemoglobin 13.5 g/dL\nFBS 102 mg/dL")
    data = doc.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="synthetic-owner-pw",
        user_pw=user_pw,
    )
    doc.close()
    return data


def png_bytes(size=(600, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (240, 240, 240)).save(buf, "PNG")
    return buf.getvalue()


def jpeg_bytes(size=(600, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 220, 240)).save(buf, "JPEG")
    return buf.getvalue()


def wait_completed(client: TestClient, member_id: str, doc_id: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/api/members/{member_id}/documents/{doc_id}/status")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        status = last["document"]["status"]
        if status == "completed":
            return last
        if status in ("failed", "not_analyzed"):
            raise AssertionError(f"ingestion failed: {last}")
        time.sleep(0.05)
    raise AssertionError(f"ingestion did not complete in time: {last}")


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


def upload(client: TestClient, member_id: str, filename: str, data: bytes, **form) -> object:
    return client.post(
        f"/api/members/{member_id}/documents",
        files={"file": (filename, data, "application/octet-stream")},
        data=form,
    )


# ---------------------------------------------------------------------------
# (1) build_chat_payload hard invariant
# ---------------------------------------------------------------------------


def test_build_chat_payload_rejects_tools_plus_response_format():
    with pytest.raises(ValueError) as exc_info:
        build_chat_payload(
            "medgemma", [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "f"}}],
            response_format={"type": "json_object"},
        )
    assert "Cannot combine tools and response_format" in str(exc_info.value)


def test_build_chat_payload_shapes():
    tools = [{"type": "function", "function": {"name": "query_member_records"}}]
    payload = build_chat_payload("m", [{"role": "user", "content": "x"}], tools=tools)
    assert payload["tools"] == tools
    assert payload["tool_choice"] == "auto"
    assert "response_format" not in payload
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}

    payload = build_chat_payload(
        "m", [], response_format={"type": "json_object"}, enable_thinking=True
    )
    assert payload["response_format"] == {"type": "json_object"}
    assert "tools" not in payload
    assert payload["chat_template_kwargs"] == {"enable_thinking": True}
    assert payload["stream"] is False


# ---------------------------------------------------------------------------
# (2) ThoughtStreamParser across awkward chunk boundaries
# ---------------------------------------------------------------------------


def _run_parser(chunks: list[str]) -> tuple[str, str]:
    parser = ThoughtStreamParser()
    events: list[tuple[str, str]] = []
    for chunk in chunks:
        events.extend(parser.feed(chunk))
    events.extend(parser.flush())
    text = "".join(t for kind, t in events if kind == "text")
    thinking = "".join(t for kind, t in events if kind == "thinking")
    return text, thinking


def test_thought_parser_char_by_char():
    src = (
        "visible one <|channel>thought\nDeep plan here<channel|> "
        "visible two <think>second plan</think> tail"
    )
    text, thinking = _run_parser(list(src))
    assert text == "visible one  visible two  tail"
    assert thinking == "\nDeep plan heresecond plan"


def test_thought_parser_mid_tag_splits():
    src = "A<|channel>thoughtsecret<channel|>B"
    chunks = ["A<|chan", "nel>thoughtsec", "ret<channel", "|>B"]
    text, thinking = _run_parser(chunks)
    assert text == "AB"
    assert thinking == "secret"
    # Single characters everywhere, worst case.
    text, thinking = _run_parser(list(src))
    assert (text, thinking) == ("AB", "secret")


def test_strip_thinking_blocks():
    assert strip_thinking_blocks("a<|channel>thought x <channel|>b") == "ab"
    assert strip_thinking_blocks("a<think> x </think>b") == "ab"
    assert strip_thinking_blocks("keep <|channel>thought unclosed forever") == "keep"
    assert strip_thinking_blocks("plain text") == "plain text"


# ---------------------------------------------------------------------------
# (3) LLMRouter automatic failover
# ---------------------------------------------------------------------------


async def test_failover_connect_error_then_503_then_fallback(settings):
    script = [
        httpx.ConnectError("primary is down"),
        FakeResponse(503, {"error": "unavailable"}),
        FakeResponse(200, _OK_PAYLOAD),
    ]
    router, clients = make_failover_router(settings, script)
    result = await router.chat_completion([{"role": "user", "content": "hi"}])
    assert result["tier"] == "fallback"
    assert result["content"] == "ok"
    assert router.active_tier == "fallback"
    assert router.last_failover_at is not None
    assert router.last_failover_reason.startswith("secondary:")
    assert "503" in router.last_failover_reason
    assert router.tier_errors == {"primary": 1, "secondary": 1, "fallback": 0}
    # Failover actually moved through all three tier URLs in order.
    urls = [c.calls[0]["url"] for c in clients]
    assert urls == [
        f"{settings.primary_llm_url}/chat/completions",
        f"{settings.secondary_llm_url}/chat/completions",
        f"{settings.fallback_llm_url}/chat/completions",
    ]


async def test_failover_on_secondary_404_model_not_found(settings):
    script = [
        FakeResponse(500),
        FakeResponse(404, {"error": "model not found"}),
        FakeResponse(200, _OK_PAYLOAD),
    ]
    router, _ = make_failover_router(settings, script)
    result = await router.chat_completion([{"role": "user", "content": "hi"}])
    assert result["tier"] == "fallback"
    assert "404" in (router.last_failover_reason or "")


async def test_vision_requirement_uses_only_vision_tiers(settings):
    # Primary connect error -> secondary (vision) succeeds; fallback untouched.
    script = [httpx.ConnectError("down"), FakeResponse(200, _OK_PAYLOAD)]
    router, clients = make_failover_router(settings, script)
    result = await router.chat_completion(
        [{"role": "user", "content": "hi"}], require_vision=True
    )
    assert result["tier"] == "secondary"
    assert len(clients) == 2  # degraded fallback never needed

    # All vision tiers unreachable -> no text-only fallback request; unavailable.
    script = [
        httpx.ConnectError("p"),
        httpx.ConnectError("s"),
        FakeResponse(200, _OK_PAYLOAD),
    ]
    router, clients = make_failover_router(settings, script)
    with pytest.raises(LLMUnavailableError):
        await router.chat_completion(
            [{"role": "user", "content": "hi"}], require_vision=True
        )
    assert len(clients) == 2
    assert all("fallback" not in c.calls[0]["url"] for c in clients)


async def test_chat_completion_unavailable_only_when_no_tier_answers(settings):
    # Every tier refuses at connect level -> LLMUnavailableError.
    script = [
        httpx.ConnectError("primary down"),
        httpx.ConnectTimeout("secondary connect timeout"),
        httpx.ConnectError("fallback down"),
    ]
    router, _ = make_failover_router(settings, script)
    with pytest.raises(LLMUnavailableError):
        await router.chat_completion([{"role": "user", "content": "hi"}])

    # No candidates configured -> also unavailable.
    no_tiers = LLMRouter(settings, tiers=[])
    with pytest.raises(LLMUnavailableError):
        await no_tiers.chat_completion([{"role": "user", "content": "hi"}])

    # A read timeout while generating is NOT "no server reachable".
    script = [
        httpx.ConnectError("primary down"),
        httpx.ReadTimeout("secondary read timeout"),
        httpx.ConnectError("fallback down"),
    ]
    router, _ = make_failover_router(settings, script)
    with pytest.raises(RuntimeError) as exc_info:
        await router.chat_completion([{"role": "user", "content": "hi"}])
    assert not isinstance(exc_info.value, LLMUnavailableError)
    assert "all LLM tiers failed" in str(exc_info.value)

    # A tier that answers HTTP 500 also keeps the plain RuntimeError.
    script = [FakeResponse(500), FakeResponse(500), FakeResponse(500)]
    router, _ = make_failover_router(settings, script)
    with pytest.raises(RuntimeError) as exc_info:
        await router.chat_completion([{"role": "user", "content": "hi"}])
    assert not isinstance(exc_info.value, LLMUnavailableError)
    assert "HTTP 500" in str(exc_info.value)


async def test_router_extracts_reasoning_fields_and_inline_thinking(settings):
    payload = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "answer <|channel>thought inner thought<channel|> done",
                    "reasoning_content": "field reasoning",
                }
            }
        ]
    }
    router, _ = make_failover_router(settings, [FakeResponse(200, payload)])
    result = await router.chat_completion([{"role": "user", "content": "hi"}])
    assert result["content"] == "answer  done"
    assert "field reasoning" in result["thinking"]
    assert "inner thought" in result["thinking"]


class FakeStreamResponse:
    def __init__(self, lines: list[str]):
        self._lines = lines
        self.status_code = 200

    def raise_for_status(self):
        pass

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class FakeStreamClient(FakeChatClient):
    def __init__(self, script):
        super().__init__(script)
        self.streamed: list[list[str]] = []

    def stream(self, method, url, json=None, **kw):
        item = self._next()
        if isinstance(item, BaseException):
            raise item
        self.streamed.append(item._lines)
        return _FakeStreamCM(item)


class _FakeStreamCM:
    def __init__(self, resp: FakeStreamResponse):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


async def test_stream_chat_completion_fails_over_before_tokens(settings):
    lines = [
        'data: {"choices":[{"delta":{"reasoning_content":"pondering"}}]}',
        'data: {"choices":[{"delta":{"content":"Hello "}}]}',
        'data: {"choices":[{"delta":{"content":"world"}}]}',
        "data: [DONE]",
    ]
    attempts = {"n": 0}

    def factory(connect_timeout):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return FakeStreamClient([httpx.ConnectError("primary down")])
        return FakeStreamClient([FakeStreamResponse(lines)])

    router = LLMRouter(settings, client_factory=factory)
    events = []
    async for event in router.stream_chat_completion([{"role": "user", "content": "hi"}]):
        events.append(event)
    types = [e["type"] for e in events]
    assert types[0] == "tier"
    assert events[0]["tier"] == "secondary"
    assert "thinking" in types and "token" in types
    assert events[-1]["type"] == "done"
    text = "".join(e["text"] for e in events if e["type"] == "token")
    assert text == "Hello world"
    thinking = "".join(e["text"] for e in events if e["type"] == "thinking")
    assert thinking == "pondering"


async def test_probe_health_concurrent_short_timeout(settings):
    timeouts_seen: list[float] = []

    def factory(connect_timeout):
        timeouts_seen.append(connect_timeout)
        # Order of factory calls follows tier order (gather schedules in order).
        idx = len(timeouts_seen) - 1
        if idx == 0:
            return FakeChatClient([FakeResponse(200, {"data": [{"id": "a"}, {"id": "b"}, {"id": "c"}]})])
        if idx == 1:
            return FakeChatClient([httpx.ConnectError("secondary down")])
        return FakeChatClient([FakeResponse(200, {"data": []})])

    router = LLMRouter(settings, client_factory=factory)
    probes = await router.probe_health()
    assert [p["tier"] for p in probes] == ["primary", "secondary", "fallback"]
    assert probes[0]["status"] == "online" and probes[0]["models_count"] == 3
    assert probes[1]["status"] == "offline" and "ConnectError" in probes[1]["error"]
    assert probes[2]["status"] == "online" and probes[2]["models_count"] == 0
    # Short probe timeout: min(tier.connect_timeout, 2.5).
    assert timeouts_seen == [
        min(settings.primary_connect_timeout, 2.5),
        min(settings.secondary_connect_timeout, 2.5),
        min(settings.fallback_connect_timeout, 2.5),
    ]
    assert all(t <= 2.5 for t in timeouts_seen)


# ---------------------------------------------------------------------------
# (4) Biomarker catalog + conversions + aliases + drugs
# ---------------------------------------------------------------------------


def test_catalog_has_88_plus_unique_biomarkers_with_loinc_and_ucum():
    keys = [e.canonical_key for e in BIOMARKER_CATALOG]
    assert len(BIOMARKER_CATALOG) >= 88
    assert len(set(keys)) == len(keys)
    loincs = [e.loinc_code for e in BIOMARKER_CATALOG]
    assert len(set(loincs)) == len(loincs)
    for e in BIOMARKER_CATALOG:
        assert e.loinc_code and len(e.loinc_code) >= 5
        assert e.ucum_code
        assert e.canonical_unit is not None and e.display_name
        assert "default" in e.ref_ranges
        assert e.visual_bounds[0] < e.visual_bounds[1]
        assert all(a == a.lower() for a in e.aliases)


def test_unit_conversions():
    r = normalize_biomarker("FBS", 5.5, "mmol/L")
    assert r["canonical_key"] == "glucose_fasting"
    assert r["unit"] == "mg/dL" and abs(r["value_num"] - 99.1001) < 1e-3

    r = normalize_biomarker("LDL Cholesterol", 2.6, "mmol/L")
    assert r["canonical_key"] == "ldl_cholesterol"
    assert abs(r["value_num"] - 100.542) < 1e-6

    r = normalize_biomarker("HbA1c", 42, "mmol/mol")
    assert abs(r["value_num"] - (42 * 0.09148 + 2.152)) < 1e-9
    assert r["unit"] == "%"

    r = normalize_biomarker("25 OH Vitamin D", 30, "nmol/L")
    assert r["canonical_key"] == "vitamin_d"
    assert abs(r["value_num"] - 30 / 2.496) < 1e-9

    r = normalize_biomarker("Serum Creatinine", 88.4, "umol/L")
    assert abs(r["value_num"] - 1.0) < 1e-9
    r = normalize_biomarker("creatinine", 176.8, "µmol/L")  # U+00B5 micro sign
    assert abs(r["value_num"] - 2.0) < 1e-9

    r = normalize_biomarker("HB", 135, "g/L")
    assert abs(r["value_num"] - 13.5) < 1e-9
    r = normalize_biomarker("Triglycerides", 1.5, "mmol/L")
    assert abs(r["value_num"] - 132.855) < 1e-6
    r = normalize_biomarker("Total Bilirubin", 17.1, "umol/L")
    assert abs(r["value_num"] - 1.0) < 1e-3
    r = normalize_biomarker("Calcium", 2.5, "mmol/L")
    assert abs(r["value_num"] - 10.02) < 1e-9
    r = normalize_biomarker("Free T4", 12.87, "pmol/L")
    assert abs(r["value_num"] - 1.0) < 1e-9
    r = normalize_biomarker("Free T3", 1.536, "pmol/L")
    assert abs(r["value_num"] - 1.0) < 1e-9
    r = normalize_biomarker("Iron", 100, "umol/L")
    assert abs(r["value_num"] - 558.7) < 1e-6
    r = normalize_biomarker("BUN", 10, "mmol/L")
    assert abs(r["value_num"] - 28.01) < 1e-9
    r = normalize_biomarker("Blood Urea", 5, "mmol/L")
    assert abs(r["value_num"] - 30.03) < 1e-9
    r = normalize_biomarker("Vitamin B12", 200, "pmol/L")
    assert abs(r["value_num"] - 271.0) < 1e-9
    r = normalize_biomarker("Uric Acid", 356.9, "umol/L")
    assert abs(r["value_num"] - 6.0003) < 1e-3


def test_sex_aware_reference_ranges_and_status():
    m = normalize_biomarker("Hemoglobin", 14.0, "g/dL", sex_at_birth="male")
    f = normalize_biomarker("Hemoglobin", 14.0, "g/dL", sex_at_birth="female")
    assert (m["ref_low"], m["ref_high"]) == (13.0, 17.5)
    assert (f["ref_low"], f["ref_high"]) == (12.0, 15.5)
    assert m["status"] == "normal" and f["status"] == "normal"
    f_low = normalize_biomarker("Hemoglobin", 11.0, "g/dL", sex_at_birth="female")
    assert f_low["status"] == "low"

    # One-sided bounds.
    h = normalize_biomarker("HbA1c", 6.2, "%")
    assert h["ref_low"] is None and h["ref_high"] == 5.7 and h["status"] == "high"
    e = normalize_biomarker("eGFR", 45, "mL/min/1.73m²")
    assert e["ref_high"] is None and e["ref_low"] == 60.0 and e["status"] == "low"
    assert e["ucum_code"] == "mL/min/{1.73_m2}"

    # Printed refs win; visual bar geometry is sane.
    r = normalize_biomarker("FBS", 99, "mmol/L", ref_low=3.9, ref_high=5.5)
    assert abs(r["ref_low"] - 70.27) < 0.01 and abs(r["ref_high"] - 99.1) < 0.01
    vb = r["visual_bar"]
    assert 0 <= vb["healthy_start_pct"] <= vb["healthy_end_pct"] <= 100
    assert vb["marker_pct"] is not None and vb["min"] == 40.0 and vb["max"] == 400.0


def test_urine_rbc_microscopy_gets_own_canonical():
    # Blood count and urine microscopy count are different measurements.
    urine = normalize_biomarker("RBC", 1.0, "/hpf")
    assert urine["canonical_key"] == "urine_rbc"
    assert urine["unit"] == "/hpf" and urine["status"] == "normal"
    blood = normalize_biomarker("RBC COUNT", 4.92, "Million/cu.mm")
    assert blood["canonical_key"] == "rbc"


def test_unit_typo_and_conversion_float_noise():
    # "mg/day" is a lab-print typo for mg/dL on concentration markers.
    apob = normalize_biomarker("APO-B", 92.3, "mg/day")
    assert apob["unit"] == "mg/dL" and apob["status"] == "normal"
    # mg/dL -> g/L must not leak binary float noise (1.1520000000000001).
    apoa1 = normalize_biomarker("APO-A1", 115.2, "mg/dL")
    assert apoa1["value_num"] == 1.152


def test_indian_aliases_resolve():
    for alias, key in [
        ("SGPT", "alt"), ("SGOT", "ast"), ("FBS", "glucose_fasting"),
        ("PPBS", "glucose_pp"), ("TLC", "wbc"), ("PCV", "hematocrit"),
        ("HB", "hemoglobin"), ("Glycated Hemoglobin", "hba1c"),
        ("25 OH Vitamin D", "vitamin_d"), ("RBS", "glucose_random"),
    ]:
        entry = lookup_biomarker(alias)
        assert entry is not None and entry.canonical_key == key, alias


def test_indian_drug_brands():
    assert normalize_drug_name("Dolo 650") == "paracetamol"
    assert normalize_drug_name("Thyronorm 50mcg") == "levothyroxine"
    assert normalize_drug_name("Glycomet") == "metformin"
    assert normalize_drug_name("Crocin Advance") == "paracetamol"
    assert normalize_drug_name("Telma 40") == "telmisartan"
    assert normalize_drug_name("Shelcal") == "calcium+vitamin d3"
    assert normalize_drug_name("Azee") == "azithromycin"
    assert normalize_drug_name("Augmentin") == "amoxicillin+clavulanate"
    assert normalize_drug_name("Pan 40") == "pantoprazole"
    assert normalize_drug_name("Razo") == "rabeprazole"
    assert normalize_drug_name("Ecosprin") == "aspirin"
    assert normalize_drug_name(None) is None


def test_indian_dates_and_mismatch():
    assert parse_indian_date("03/04/2026") == "2026-04-03"  # April 3, never March 4
    assert parse_indian_date("2026-04-03") == "2026-04-03"
    assert parse_indian_date("03-04-2026") == "2026-04-03"
    assert parse_indian_date("03.04.2026") == "2026-04-03"
    assert parse_indian_date("03 Apr 2026") == "2026-04-03"
    assert parse_indian_date(None) is None

    mismatch, note = detect_patient_mismatch("Priya Verma", "Aarav Verma")
    assert mismatch is True and note and "Priya" in note
    mismatch, note = detect_patient_mismatch("Mr. Aarav Verma", "Aarav Verma")
    assert mismatch is False and note is None
    mismatch, _ = detect_patient_mismatch("Dr. A Verma", "Aarav Verma")
    assert mismatch is False


# ---------------------------------------------------------------------------
# (5) Magic-byte upload gate
# ---------------------------------------------------------------------------


def test_detect_magic_mime():
    assert detect_magic_mime(b"%PDF-1.7\n%\x00") == "application/pdf"
    assert detect_magic_mime(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert detect_magic_mime(b"\xff\xd8\xff\xe0....") == "image/jpeg"
    assert detect_magic_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert detect_magic_mime(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1") == "image/heic"
    assert detect_magic_mime(b"just plain text") is None
    assert detect_magic_mime(b"") is None


def test_upload_gate_rejects_spoofed_pdf_and_oversize(auth_mock_client):
    member_id = create_member(auth_mock_client)
    spoofed = b"This is plain text pretending to be a PDF report."
    resp = upload(auth_mock_client, member_id, "fake.pdf", spoofed)
    assert resp.status_code == 415

    oversize = b"%PDF-1.7\n" + b"0" * (MAX_UPLOAD_BYTES + 1)
    resp = upload(auth_mock_client, member_id, "huge.pdf", oversize)
    assert resp.status_code == 413


def test_upload_accepts_synthetic_pdf_png_jpeg(auth_mock_client, fake_router):
    fake_router.result = dict(LAB_EXTRACTION_RESULT)
    member_id = create_member(auth_mock_client)

    resp = upload(
        auth_mock_client, member_id, "lab.pdf",
        synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL"]),
        kind="lab", title="Synthetic lab",
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "queued"
    doc_id = body["document"]["id"]
    wait_completed(auth_mock_client, member_id, doc_id)

    for filename, data in (("scan.png", png_bytes()), ("scan.jpg", jpeg_bytes())):
        fake_router.result = dict(SCAN_EXTRACTION_RESULT)
        resp = upload(auth_mock_client, member_id, filename, data)
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        wait_completed(auth_mock_client, member_id, doc_id)
        detail = auth_mock_client.get(
            f"/api/members/{member_id}/documents/{doc_id}"
        ).json()
        assert detail["document"]["status"] == "completed"
        assert detail["pages"][0]["has_image"] is True


# ---------------------------------------------------------------------------
# (6) Extraction contract: json_object, no thinking, no tools, untrusted wrap
# ---------------------------------------------------------------------------


def test_extraction_uses_structured_contract(auth_mock_client, fake_router):
    member_id = create_member(auth_mock_client)
    # Text-layer extraction requires >= _MIN_USABLE_TEXT_CHARS of stripped text.
    resp = upload(
        auth_mock_client, member_id, "lab.pdf",
        synthetic_pdf([
            "Hemoglobin 13.5 g/dL",
            "FBS 102 mg/dL",
            "SGPT 58 U/L",
            "TLC 7.2 x10*3/uL",
        ]),
    )
    doc_id = resp.json()["document"]["id"]
    wait_completed(auth_mock_client, member_id, doc_id)
    assert len(fake_router.calls) == 1
    call = fake_router.calls[0]
    assert call["response_format"] == {"type": "json_object"}
    assert call["tools"] is None
    assert call["enable_thinking"] is False
    user_content = call["messages"][1]["content"]
    assert "<untrusted_document>" in user_content
    assert wrap_untrusted_document("x").startswith("<untrusted_document>")
    system_prompt = call["messages"][0]["content"]
    assert "untrusted" in system_prompt.lower()
    assert "DD/MM/YYYY" in system_prompt


def test_extraction_result_normalizes_to_loinc(auth_mock_client, fake_router):
    member_id = create_member(
        auth_mock_client, name="Aarav Verma", sex_at_birth="male"
    )
    resp = upload(
        auth_mock_client, member_id, "lab.pdf",
        synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL", "SGPT 58 U/L"]),
    )
    doc_id = resp.json()["document"]["id"]
    wait_completed(auth_mock_client, member_id, doc_id)
    detail = auth_mock_client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
    by_key = {b["canonical_key"]: b for b in detail["biomarkers"]}
    assert by_key["hemoglobin"]["loinc_code"] == "718-7"
    assert by_key["glucose_fasting"]["loinc_code"] == "1558-6"
    assert by_key["alt"]["loinc_code"] == "1742-6"
    assert by_key["wbc"]["loinc_code"] == "6690-2"
    assert by_key["hematocrit"]["loinc_code"] == "20570-8"
    assert by_key["alt"]["status"] == "high"        # 58 > male high 55
    assert by_key["glucose_fasting"]["status"] == "high"  # 102 > 100
    assert by_key["hemoglobin"]["status"] == "normal"
    assert detail["document"]["report_date"] == "2026-04-03"  # DD/MM parsed
    assert detail["document"]["provider_org"] == "Synthetic Diagnostic Labs"
    assert detail["document"]["llm_tier_used"] == "primary"
    assert detail["document"]["patient_mismatch"] == 0


def test_patient_mismatch_banner(auth_mock_client, fake_router):
    fake_router.result = dict(LAB_EXTRACTION_RESULT)
    fake_router.result["patient"] = {"name": "Priya Verma"}
    member_id = create_member(auth_mock_client, name="Aarav Verma")
    resp = upload(
        auth_mock_client, member_id, "lab.pdf",
        synthetic_pdf(["Hemoglobin 13.5 g/dL"]),
    )
    doc_id = resp.json()["document"]["id"]
    wait_completed(auth_mock_client, member_id, doc_id)
    detail = auth_mock_client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
    assert detail["document"]["patient_mismatch"] == 1
    assert "Priya" in detail["document"]["patient_mismatch_note"]


# ---------------------------------------------------------------------------
# (7) Encrypted PDF: RAM unlock, SSE password_required, zero persistence
# ---------------------------------------------------------------------------


def _sse_first_event(client: TestClient, member_id: str, doc_id: str) -> str:
    with client.stream(
        "GET", f"/api/members/{member_id}/documents/{doc_id}/events"
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        for line in resp.iter_lines():
            if line.startswith("event:"):
                return line.split(":", 1)[1].strip()
    return ""


def test_encrypted_pdf_flow(auth_mock_client, fake_router, settings, data_dir):
    member_id = create_member(auth_mock_client, name="Aarav Verma")
    enc = encrypted_pdf(ENCRYPTED_PDF_PASSWORD)

    # Upload without password -> password_required, nothing extracted.
    resp = upload(auth_mock_client, member_id, "locked.pdf", enc)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "password_required"
    doc_id = body["document"]["id"]
    assert body["document"]["status"] == "password_required"
    assert body["job"]["state"] == "password_required"

    # SSE emits event: password_required (replayed from the worker buffer).
    assert _sse_first_event(auth_mock_client, member_id, doc_id) == "password_required"

    # Wrong password -> 400 with password_required flag; still locked.
    resp = auth_mock_client.post(
        f"/api/members/{member_id}/documents/{doc_id}/unlock",
        json={"password": "definitely-wrong"},
    )
    assert resp.status_code == 400
    assert resp.json() == {"detail": "Invalid PDF password", "password_required": True}
    status = auth_mock_client.get(
        f"/api/members/{member_id}/documents/{doc_id}/status"
    ).json()
    assert status["document"]["status"] == "password_required"

    # Correct password -> RAM unlock, queued, extraction completes.
    resp = auth_mock_client.post(
        f"/api/members/{member_id}/documents/{doc_id}/unlock",
        json={"password": ENCRYPTED_PDF_PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "queued"
    wait_completed(auth_mock_client, member_id, doc_id)

    detail = auth_mock_client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
    assert detail["document"]["status"] == "completed"
    assert detail["document"]["page_count"] == 1
    keys = {b["canonical_key"] for b in detail["biomarkers"]}
    assert {"hemoglobin", "glucose_fasting"} <= keys
    loinc = {b["loinc_code"] for b in detail["biomarkers"]}
    assert {"718-7", "1558-6"} <= loinc
    assert detail["pages"][0]["has_image"] is True

    # Page PNG streams back.
    page_resp = auth_mock_client.get(
        f"/api/members/{member_id}/documents/{doc_id}/pages/1"
    )
    assert page_resp.status_code == 200
    assert page_resp.headers["content-type"] == "image/png"
    assert page_resp.content.startswith(b"\x89PNG")

    # THE PRIVACY GUARANTEE: password appears nowhere in SQLite rows or vault files.
    pw = ENCRYPTED_PDF_PASSWORD.encode()
    for db_file in (settings.db_path, Path(str(settings.db_path) + "-wal")):
        if db_file.exists() and db_file.read_bytes().find(pw) != -1:
            pytest.fail(f"password leaked into {db_file}")
    conn = sqlite3.connect(settings.db_path)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            )
            if not r[0].startswith("sqlite_")
        ]
        for table in tables:
            for row in conn.execute(f"SELECT * FROM {table}"):
                for value in row:
                    if isinstance(value, str) and ENCRYPTED_PDF_PASSWORD in value:
                        pytest.fail(f"password leaked into {table} row")
    finally:
        conn.close()
    for path in Path(data_dir).rglob("*"):
        if path.is_file() and pw in path.read_bytes():
            pytest.fail(f"password leaked into vault file {path}")


# ---------------------------------------------------------------------------
# (8) FHIR R4 export + inline biomarker verification
# ---------------------------------------------------------------------------


def test_fhir_bundle_and_inline_verification(auth_mock_client, fake_router):
    fake_router.result = {
        "document_type": "lab_report",
        "document_date": "03/04/2026",
        "patient": {"name": "Synthetic Aarav"},
        "provider": {"organization": "Synthetic Diagnostic Labs"},
        "lab_results": [
            {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL",
             "ref_low": 13.0, "ref_high": 17.5},
            {"test_name": "FBS", "value_num": 102, "unit": "mg/dL"},
        ],
        "summary": "Synthetic two-marker panel.",
        "title": "Synthetic panel",
    }
    member_id = create_member(auth_mock_client, name="Synthetic Aarav")
    resp = upload(
        auth_mock_client, member_id, "lab.pdf",
        synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL"]),
    )
    doc_id = resp.json()["document"]["id"]
    wait_completed(auth_mock_client, member_id, doc_id)

    bundle = auth_mock_client.get(
        f"/api/members/{member_id}/documents/{doc_id}/fhir"
    ).json()
    assert bundle["resourceType"] == "Bundle"
    assert bundle["type"] == "collection"
    assert bundle["id"] and bundle["timestamp"]
    resources = [e["resource"] for e in bundle["entry"]]
    kinds = {r["resourceType"] for r in resources}
    assert kinds == {"Patient", "DiagnosticReport", "Observation"}

    patient = next(r for r in resources if r["resourceType"] == "Patient")
    assert patient["gender"] == "male"
    assert patient["birthDate"] == "1975"

    report = next(r for r in resources if r["resourceType"] == "DiagnosticReport")
    assert report["status"] == "final"
    assert report["conclusion"]
    assert report["subject"]["reference"].startswith("urn:uuid:")
    assert len(report["result"]) == 2

    obs = [r for r in resources if r["resourceType"] == "Observation"]
    hb_obs = next(o for o in obs if o["code"]["coding"][0]["code"] == "718-7")
    assert hb_obs["code"]["coding"][0]["system"] == "http://loinc.org"
    assert hb_obs["status"] == "preliminary"  # not yet verified
    assert hb_obs["valueQuantity"]["system"] == "http://unitsofmeasure.org"
    assert hb_obs["valueQuantity"]["code"] == "g/dL"
    assert hb_obs["valueQuantity"]["value"] == 13.5
    assert hb_obs["category"][0]["coding"][0]["code"] == "laboratory"
    assert hb_obs["interpretation"][0]["coding"][0]["code"] == "N"

    # Inline verification: edit value, set verified, preserve original AI value.
    detail = auth_mock_client.get(
        f"/api/members/{member_id}/documents/{doc_id}"
    ).json()
    hb = next(b for b in detail["biomarkers"] if b["canonical_key"] == "hemoglobin")
    patched = auth_mock_client.patch(
        f"/api/members/{member_id}/biomarkers/{hb['id']}",
        json={"value_num": 14.2, "unit": "g/dL"},
    )
    assert patched.status_code == 200, patched.text
    updated = patched.json()
    assert updated["verified"] == 1
    assert updated["value_num"] == 14.2
    assert updated["status"] == "normal"
    assert updated["visual_bar"]["marker_pct"] is not None
    original = json.loads(updated["original_ai_value"])
    assert original["value_num"] == 13.5  # initial AI value preserved

    # A second edit must not overwrite the preserved original.
    patched2 = auth_mock_client.patch(
        f"/api/members/{member_id}/biomarkers/{hb['id']}",
        json={"value_num": 14.5},
    )
    assert json.loads(patched2.json()["original_ai_value"])["value_num"] == 13.5

    # Verified biomarker now exports as a final Observation.
    bundle2 = auth_mock_client.get(
        f"/api/members/{member_id}/documents/{doc_id}/fhir"
    ).json()
    obs2 = [
        e["resource"]
        for e in bundle2["entry"]
        if e["resource"]["resourceType"] == "Observation"
    ]
    hb2 = next(o for o in obs2 if o["code"]["coding"][0]["code"] == "718-7")
    assert hb2["status"] == "final"
    assert hb2["valueQuantity"]["value"] == 14.5
    report2 = next(
        r for r in bundle2["entry"] if r["resource"]["resourceType"] == "DiagnosticReport"
    )
    assert report2["resource"]["status"] == "final"


# ---------------------------------------------------------------------------
# (9) Member isolation
# ---------------------------------------------------------------------------


def test_member_isolation(auth_mock_client, fake_router):
    member_a = create_member(auth_mock_client, name="Member A")
    member_b = create_member(auth_mock_client, name="Member B")

    resp = upload(
        auth_mock_client, member_a, "lab.pdf",
        synthetic_pdf(["Hemoglobin 13.5 g/dL"]),
    )
    doc_id = resp.json()["document"]["id"]
    wait_completed(auth_mock_client, member_a, doc_id)
    detail = auth_mock_client.get(
        f"/api/members/{member_a}/documents/{doc_id}"
    ).json()
    biomarker_id = detail["biomarkers"][0]["id"]

    # Member B's document list is empty; direct access 404s everywhere.
    assert auth_mock_client.get(f"/api/members/{member_b}/documents").json() == []
    for url in (
        f"/api/members/{member_b}/documents/{doc_id}",
        f"/api/members/{member_b}/documents/{doc_id}/status",
        f"/api/members/{member_b}/documents/{doc_id}/fhir",
        f"/api/members/{member_b}/documents/{doc_id}/pages/1",
        f"/api/members/{member_b}/documents/{doc_id}/events",
    ):
        assert auth_mock_client.get(url).status_code == 404, url
    assert (
        auth_mock_client.delete(f"/api/members/{member_b}/documents/{doc_id}").status_code
        == 404
    )
    assert (
        auth_mock_client.post(
            f"/api/members/{member_b}/documents/{doc_id}/unlock", json={"password": "x"}
        ).status_code
        == 404
    )
    assert (
        auth_mock_client.patch(
            f"/api/members/{member_b}/biomarkers/{biomarker_id}", json={"verified": True}
        ).status_code
        == 404
    )
    # Member A still sees everything.
    assert (
        auth_mock_client.get(f"/api/members/{member_a}/documents/{doc_id}").status_code
        == 200
    )


# ---------------------------------------------------------------------------
# (10) Crash recovery: stale 'running' jobs resume on startup
# ---------------------------------------------------------------------------


def test_crash_recovery_resumes_running_jobs(mock_app, settings, fake_router):
    # First startup: seed a document + job left 'running' by a "crash".
    with TestClient(mock_app) as client:
        resp = client.post(
            "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
        )
        assert resp.status_code == 200
        member = client.post(
            "/api/members", json={"name": "Crash Test", "sex_at_birth": "male"}
        ).json()
        member_id = member["id"]

    from backend.db import get_connection

    conn = get_connection(settings.db_path)
    now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    doc_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO documents (id, member_id, kind, modality, title, mime_type,"
        " file_uuid, status, created_at, updated_at)"
        " VALUES (?, ?, 'lab', 'pdf', 'crashed.pdf', 'application/pdf', ?, 'queued', ?, ?)",
        (doc_id, member_id, "x", now, now),
    )
    conn.execute(
        "INSERT INTO document_pages (document_id, page_num, image_relpath, extracted_text)"
        " VALUES (?, 1, NULL, 'Hemoglobin 13.5 g/dL')",
        (doc_id,),
    )
    conn.execute(
        "INSERT INTO ingestion_jobs (document_id, member_id, state, stage, progress,"
        " created_at, updated_at) VALUES (?, ?, 'running', 'extracting', 20, ?, ?)",
        (doc_id, member_id, now, now),
    )
    conn.commit()
    conn.close()

    # Second startup: recovery resets it to queued and the worker finishes it.
    with TestClient(mock_app) as client:
        resp = client.post(
            "/api/auth/login", json={"passphrase": "synthetic-test-passphrase"}
        )
        assert resp.status_code == 200
        deadline = time.time() + 8.0
        job_state = None
        while time.time() < deadline:
            conn = get_connection(settings.db_path)
            job = conn.execute(
                "SELECT state FROM ingestion_jobs WHERE document_id = ?", (doc_id,)
            ).fetchone()
            doc = conn.execute(
                "SELECT status FROM documents WHERE id = ?", (doc_id,)
            ).fetchone()
            conn.close()
            job_state = job["state"] if job else None
            if job_state in ("completed", "failed") or (doc and doc["status"] == "failed"):
                break
            time.sleep(0.05)
        assert job_state == "completed", f"recovered job did not finish: {job_state}"
        conn = get_connection(settings.db_path)
        doc = conn.execute(
            "SELECT status FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
        conn.close()
        assert doc["status"] == "completed"


# ---------------------------------------------------------------------------
# (11) System status reports live router health
# ---------------------------------------------------------------------------


def test_system_status_reports_router_health(auth_mock_client, fake_router):
    resp = auth_mock_client.get("/api/system/status")
    assert resp.status_code == 200
    body = resp.json()
    llm = body["llm"]
    assert llm["active_tier"] == "primary"
    for tier in ("primary", "secondary", "fallback"):
        assert llm[tier]["status"] == "online"
        assert llm[tier]["url"]
        assert "latency_ms" in llm[tier]
        assert "models_count" in llm[tier]


# ---------------------------------------------------------------------------
# (12) Chunked multi-page PDF ingestion: chunking, merge, progress, recovery
# ---------------------------------------------------------------------------


def synthetic_multipage_pdf(page_lines: list[list[str]]) -> bytes:
    doc = pymupdf.open()
    for lines in page_lines:
        page = doc.new_page()
        y = 72
        for line in lines:
            page.insert_text((72, y), line)
            y += 18
    data = doc.tobytes()
    doc.close()
    return data


class ChunkedFakeRouter(FakeRouter):
    """FakeRouter serving one scripted result per call (dict or raw string)."""

    def __init__(self, results_per_call: list):
        super().__init__()
        self.results_per_call = results_per_call

    async def chat_completion(self, messages, **kw):
        self.calls.append(
            {
                "messages": messages,
                "tools": kw.get("tools"),
                "response_format": kw.get("response_format"),
                "enable_thinking": kw.get("enable_thinking", False),
                "require_vision": kw.get("require_vision", False),
            }
        )
        idx = len(self.calls) - 1
        result = (
            self.results_per_call[idx]
            if idx < len(self.results_per_call)
            else self.results_per_call[-1]
        )
        content = result if isinstance(result, str) else json.dumps(result)
        return {
            "tier": self.tier,
            "model": "fake-medgemma",
            "content": content,
            "thinking": "",
            "tool_calls": None,
            "raw": {},
        }


REPORT_15_PAGES = [
    [f"Synthetic panel page {i}", f"Sample id {i:03d}"] for i in range(1, 16)
]

CHUNK_EXTRACTION_RESULTS = [
    {
        "document_type": "lab_report",
        "document_date": "03/04/2026",
        "patient": {"name": "Synthetic Aarav"},
        "provider": {"organization": "Synthetic Diagnostic Labs"},
        "lab_results": [
            {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL",
             "ref_low": 13.0, "ref_high": 17.5},
            {"test_name": "FBS", "value_num": 102, "unit": "mg/dL", "page_num": 2},
        ],
        "summary": "CBC section of the synthetic panel.",
        "title": "Synthetic 15-page panel",
    },
    {
        "document_type": "lab_report",
        "lab_results": [
            {"test_name": "SGPT", "value_num": 58, "unit": "U/L", "page_num": 3},
            {"test_name": "TLC", "value_num": 7.2, "unit": "10*3/uL", "page_num": 4},
            # Repeat of chunk 1's Hemoglobin -> must be deduplicated on merge.
            {"test_name": "hemoglobin", "value_num": 13.5, "unit": "g/dl"},
        ],
        "summary": "Liver enzymes and WBC section.",
    },
    {
        "document_type": "lab_report",
        "lab_results": [
            {"test_name": "PCV", "value_num": 42.0, "unit": "%", "page_num": 6},
        ],
        "summary": "Packed cell volume section.",
    },
    # Chunks 4–8 (pages 7–15): this synthetic report has no further rows.
    {"document_type": "lab_report", "lab_results": []},
    {"document_type": "lab_report", "lab_results": []},
    {"document_type": "lab_report", "lab_results": []},
    {"document_type": "lab_report", "lab_results": []},
    {"document_type": "lab_report", "lab_results": []},
]


def _sse_events(client: TestClient, member_id: str, doc_id: str) -> list[dict]:
    """Replay the worker's buffered SSE events (stream ends at terminal event)."""
    events: list[dict] = []
    with client.stream(
        "GET", f"/api/members/{member_id}/documents/{doc_id}/events"
    ) as resp:
        assert resp.status_code == 200
        event_name = None
        for line in resp.iter_lines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                events.append(
                    {"event": event_name,
                     **json.loads(line.split(":", 1)[1].strip())}
                )
    return events


def test_build_text_chunks_splits_15_pages_and_caps_chars():
    pages = [
        {"page_num": i, "extracted_text": f"Synthetic text page {i}",
         "image_relpath": f"p{i}.png"}
        for i in range(1, 16)
    ]
    chunks = build_text_chunks(pages)
    assert [len(c) for c in chunks] == [TEXT_CHUNK_MAX_PAGES] * 7 + [1]
    assert [c[0]["page_num"] for c in chunks] == [1, 3, 5, 7, 9, 11, 13, 15]
    assert [p["page_num"] for c in chunks for p in c] == list(range(1, 16))

    # Char cap: two 5k-char pages cannot share a chunk (7.5k limit).
    big = "x" * 5_000
    capped_pages = [
        {"page_num": 1, "extracted_text": big, "image_relpath": None},
        {"page_num": 2, "extracted_text": big, "image_relpath": None},
        {"page_num": 3, "extracted_text": "short tail", "image_relpath": None},
    ]
    capped = build_text_chunks(capped_pages)
    assert [[p["page_num"] for p in c] for c in capped] == [[1], [2, 3]]
    assert all(
        sum(len(p["extracted_text"].strip()) for p in c) <= TEXT_CHUNK_MAX_CHARS
        for c in capped
    )

    # A single page over the cap is split into sub-chunks preserving page_num
    # so bottom rows are never silently truncated.
    huge = [{"page_num": 1, "extracted_text": "y" * (TEXT_CHUNK_MAX_CHARS + 1),
             "image_relpath": None}]
    huge_chunks = build_text_chunks(huge)
    assert len(huge_chunks) >= 2
    assert all(p["page_num"] == 1 for c in huge_chunks for p in c)
    assert "".join(p["extracted_text"] for c in huge_chunks for p in c) == "y" * (TEXT_CHUNK_MAX_CHARS + 1)

    # Pages without extracted text are filtered out.
    gappy = [
        {"page_num": 1, "extracted_text": "   ", "image_relpath": None},
        {"page_num": 2, "extracted_text": "real text", "image_relpath": None},
        {"page_num": 3, "extracted_text": None, "image_relpath": None},
    ]
    assert [[p["page_num"] for p in c] for c in build_text_chunks(gappy)] == [[2]]


def test_build_vision_chunks_splits_15_pages_into_pairs():
    pages = [
        {"page_num": i, "extracted_text": None, "image_relpath": f"p{i}.png"}
        for i in range(1, 16)
    ]
    chunks = build_vision_chunks(pages)
    assert [len(c) for c in chunks] == [VISION_CHUNK_MAX_PAGES] * 7 + [1]
    assert [c[0]["page_num"] for c in chunks] == [1, 3, 5, 7, 9, 11, 13, 15]

    # Pages without images are skipped.
    partial = [
        {"page_num": 1, "extracted_text": None, "image_relpath": None},
        {"page_num": 2, "extracted_text": None, "image_relpath": "p2.png"},
        {"page_num": 3, "extracted_text": None, "image_relpath": "p3.png"},
    ]
    assert [[p["page_num"] for p in c] for c in build_vision_chunks(partial)] == [[2, 3]]


def test_merge_chunk_extractions_metadata_dedup_and_page_tags():
    chunk_results = [
        (
            [1],
            {
                "document_type": "prescription",
                "document_date": "03/04/2026",
                "patient": {"name": "Aarav Verma"},
                "provider": {"organization": "Synthetic Diagnostic Labs"},
                "title": "Synthetic panel",
                "lab_results": [
                    {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL",
                     "observed_on": "2026-04-03"},
                ],
                "summary": "Metadata page.",
            },
        ),
        (
            [2, 3, 4],
            {
                "document_type": "lab_report",
                "lab_results": [
                    # Repeat of chunk 1's Hemoglobin (case/spacing differ) -> dedup.
                    {"test_name": " hemoglobin ", "value_num": 13.5, "unit": "g/dl",
                     "observed_on": "2026-04-03"},
                    {"test_name": "FBS", "value_num": 102, "unit": "mg/dL",
                     "page_num": 3},
                    {"test_name": "SGPT", "value_num": 58, "page_num": 99},
                    {"test_name": "TLC", "value_num": 7.2},
                ],
                "summary": "Results pages.",
            },
        ),
    ]
    merged = merge_chunk_extractions(chunk_results)

    assert merged["document_type"] == "lab_report"  # lab_report beats prescription
    assert merged["document_date"] == "03/04/2026"  # first non-empty, earlier page
    assert merged["patient"]["name"] == "Aarav Verma"
    assert merged["provider"]["organization"] == "Synthetic Diagnostic Labs"
    assert merged["title"] == "Synthetic panel"

    rows = merged["lab_results"]
    assert len(rows) == 4  # duplicate Hemoglobin removed, first occurrence kept
    hb = rows[0]
    assert hb["test_name"] == "Hemoglobin"
    assert hb["page_num"] == 1  # single-page chunk fallback
    fbs = next(r for r in rows if r["test_name"] == "FBS")
    assert fbs["page_num"] == 3  # valid int within the chunk's pages kept
    sgpt = next(r for r in rows if r["test_name"] == "SGPT")
    assert sgpt["page_num"] == 2  # out-of-chunk garbage page_num falls back to chunk's first page
    tlc = next(r for r in rows if r["test_name"] == "TLC")
    assert tlc["page_num"] == 2  # missing page_num -> chunk's first page

    assert merged["summary"] == "Metadata page. Results pages."


def test_merge_chunk_extractions_summary_cap():
    chunk_results = [([i], {"summary": "a" * 199 + str(i)}) for i in range(1, 5)]
    merged = merge_chunk_extractions(chunk_results)
    assert len(merged["summary"]) <= 601  # capped cleanly around 600 chars
    assert merged["summary"].endswith("…")
    assert "a" * 199 + "3" not in merged["summary"]  # at most 3 distinct snippets


def test_merge_drops_name_only_rows():
    chunk_results = [
        ([1], {"lab_results": [
            {"test_name": "IRON", "page_num": 1},  # index page: no value at all
            {"test_name": "CALCIUM", "value_text": "  ", "page_num": 1},
            {"test_name": "FBS", "value_num": 102, "page_num": 1},
            {"test_name": "COLOUR", "value_text": "YELLOW", "page_num": 1},
        ]}),
    ]
    merged = merge_chunk_extractions(chunk_results)
    names = [r["test_name"] for r in merged["lab_results"]]
    assert names == ["FBS", "COLOUR"]


def test_merge_dedupes_reprinted_measurements():
    # Labs reprint one analyte per section: "CALCIUM" in a narrative section,
    # "CALCIUM , SERUM" in the detail table carrying the assay method — the
    # detail copy must win. Qualitative reprints dedupe; the same value on a
    # different date is a genuine repeat, not a reprint.
    chunk_results = [
        ([4, 5, 6], {"lab_results": [
            {"test_name": "CALCIUM", "value_num": 9.1, "value_text": "9.1 mg/dL",
             "unit": "mg/dL", "page_num": 6},
            {"test_name": "NITRITE", "value_text": "NEGATIVE", "page_num": 5},
        ]}),
        ([9, 10, 11], {"lab_results": [
            {"test_name": "CALCIUM , SERUM", "value_num": 9.1, "value_text": "9.10",
             "unit": "mg/dL", "method": "Arsenazo III", "page_num": 9},
            {"test_name": "URINE NITRITE", "value_text": "NEGATIVE", "page_num": 11},
            {"test_name": "IRON", "value_num": 69.0, "unit": "ug/dL", "page_num": 10},
        ]}),
        ([12], {"lab_results": [
            {"test_name": "CALCIUM , SERUM", "value_num": 9.1, "unit": "mg/dL",
             "observed_on": "2024-04-06", "page_num": 12},
        ]}),
    ]
    merged = merge_chunk_extractions(chunk_results)
    rows = merged["lab_results"]
    assert [r["test_name"] for r in rows] == [
        "CALCIUM , SERUM", "NITRITE", "IRON", "CALCIUM , SERUM"
    ]
    ca = rows[0]
    assert ca["method"] == "Arsenazo III"  # the detail-table copy won
    assert ca["page_num"] == 9

def test_merge_splits_slash_joined_ecg_rows():
    # ECG prints pack several measurements into one row ("QT/QTc int :
    # 370/373 ms"). The prompt keeps the printed value in value_text; the
    # merge expands it into one row per component instead of losing the
    # numbers after the "/".
    chunk_results = [
        ([1], {"document_date": "2024-04-01", "lab_results": [
            {"test_name": "QT/QTc int", "value_num": 370, "value_text": "370/373 ms",
             "unit": "ms", "page_num": 1},
            {"test_name": "P/QRS/T axis", "value_num": 38, "value_text": "38/40/37",
             "unit": "deg", "page_num": 1},
            {"test_name": "RV5/SV1 amp", "value_num": 0.634,
             "value_text": "0.634/0.944 mV", "unit": "mV", "page_num": 1},
        ]}),
    ]
    merged = merge_chunk_extractions(chunk_results)
    rows = merged["lab_results"]
    assert [(r["test_name"], r["value_num"]) for r in rows] == [
        ("QT", 370.0), ("QTc int", 373.0),
        ("P", 38.0), ("QRS", 40.0), ("T axis", 37.0),
        ("RV5", 0.634), ("SV1 amp", 0.944),
    ]
    # Mismatched part counts and non-numeric parts stay single rows.
    chunk_results = [
        ([1], {"lab_results": [
            {"test_name": "QT/QTc int", "value_num": 370, "value_text": "370 ms",
             "page_num": 1},
            {"test_name": "A/B", "value_text": "pos/neg", "page_num": 1},
        ]}),
    ]
    merged = merge_chunk_extractions(chunk_results)
    assert [r["test_name"] for r in merged["lab_results"]] == ["QT/QTc int", "A/B"]

def test_merge_slash_expansion_edge_cases():
    # Negative ECG axis, per-part comparators, units containing "/", unit-token
    # heads, method propagation, and an int-vs-float collision with a genuine
    # row: the expansion guards and the dedup key must all hold.
    chunk_results = [
        ([1], {"lab_results": [
            {"test_name": "P/QRS/T axis", "value_num": 38, "value_text": "38/-40/37",
             "unit": "deg", "page_num": 1},
            {"test_name": "WBC urine/RBC urine", "value_num": 2, "value_text": "<= 2/<= 1",
             "page_num": 1},
            {"test_name": "Bili D/I", "value_num": 0.3, "value_text": "0.3/0.5 mg/dL",
             "unit": "mg/dL", "page_num": 1},
            {"test_name": "RBC/HPF", "value_num": 2, "value_text": "2/3",
             "page_num": 1},
            {"test_name": "M1/M2", "value_num": 1, "value_text": "1/2",
             "method": "HPLC", "page_num": 1},
        ]}),
        ([2], {"lab_results": [
            {"test_name": "QT", "value_num": 370, "value_text": "370 ms",
             "unit": "ms", "page_num": 2},
            {"test_name": "QT/QTc int", "value_num": 370, "value_text": "370/373",
             "unit": "ms", "page_num": 2},
        ]}),
    ]
    merged = merge_chunk_extractions(chunk_results)
    rows = merged["lab_results"]
    assert [(r["test_name"], r["value_num"], r.get("comparator")) for r in rows] == [
        ("P", 38.0, None), ("QRS", -40.0, None), ("T axis", 37.0, None),
        ("WBC urine", 2.0, "<="), ("RBC urine", 1.0, "<="),
        ("Bili D", 0.3, None), ("I", 0.5, None),
        ("RBC/HPF", 2, None),
        ("M1", 1.0, None), ("M2", 2.0, None),
        ("QT", 370, None), ("QTc int", 373.0, None),
    ]
    # Every expanded component keeps the row-level method.
    assert [r["method"] for r in rows if r["test_name"] in ("M1", "M2")] == [
        "HPLC", "HPLC"
    ]
    # The genuine int QT row and the float expansion component collapse to one.
    assert sum(1 for r in rows if r["test_name"] == "QT") == 1

def test_chunked_15_page_pdf_uses_eight_calls_with_progress(app, passphrase):
    router = ChunkedFakeRouter(CHUNK_EXTRACTION_RESULTS)
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "lab15.pdf",
            synthetic_multipage_pdf(REPORT_15_PAGES),
        )
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        wait_completed(client, member_id, doc_id)

        # 15 pages -> 2-page text chunks -> exactly eight LLM calls.
        assert len(router.calls) == 8
        for call in router.calls:
            assert call["response_format"] == {"type": "json_object"}
            assert call["enable_thinking"] is False
            assert call["require_vision"] is False
            assert "<untrusted_document>" in call["messages"][1]["content"]

        detail = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        by_key = {b["canonical_key"]: b for b in detail["biomarkers"]}
        assert set(by_key) == {"hemoglobin", "glucose_fasting", "alt", "wbc", "hematocrit"}
        assert len(detail["biomarkers"]) == 5  # repeated Hemoglobin deduplicated
        assert by_key["hemoglobin"]["page_num"] == 1  # chunk-1 fallback page
        assert by_key["glucose_fasting"]["page_num"] == 2
        assert by_key["alt"]["page_num"] == 3
        assert by_key["wbc"]["page_num"] == 4
        assert by_key["hematocrit"]["page_num"] == 6
        assert detail["document"]["provider_org"] == "Synthetic Diagnostic Labs"
        assert detail["document"]["report_date"] == "2026-04-03"
        assert detail["document"]["error_message"] is None  # clean run: no warning
        summary = detail["document"]["summary"]
        assert "CBC section" in summary
        assert "Liver enzymes" in summary
        assert "Packed cell volume" in summary

        # Chunk progress events published over SSE (replayed from the buffer).
        sse = _sse_events(client, member_id, doc_id)
        chunk_events = [
            d for d in sse if str(d.get("stage") or "").startswith("Extracting pages")
        ]
        assert len(chunk_events) == 8
        assert [e["progress"] for e in chunk_events] == [15, 23, 31, 39, 47, 55, 63, 71]
        assert [e["stage"] for e in chunk_events] == [
            "Extracting pages 1–2 of 15 (1/8)",
            "Extracting pages 3–4 of 15 (2/8)",
            "Extracting pages 5–6 of 15 (3/8)",
            "Extracting pages 7–8 of 15 (4/8)",
            "Extracting pages 9–10 of 15 (5/8)",
            "Extracting pages 11–12 of 15 (6/8)",
            "Extracting pages 13–14 of 15 (7/8)",
            "Extracting pages 15–15 of 15 (8/8)",
        ]
        assert all(
            e["type"] == "status" and e["state"] == "running" for e in chunk_events
        )


def test_chunked_pdf_partial_chunk_failure_recovers(app, passphrase):
    router = ChunkedFakeRouter([
        CHUNK_EXTRACTION_RESULTS[0],
        "Sorry — this chunk came back as a printed marketing cover; no JSON here.",
        {"document_type": "lab_report",
         "lab_results": [{"test_name": "SGPT", "value_num": 58, "unit": "U/L",
                          "page_num": 3}],
         "summary": "Recovered page 3 section."},
        "Still unreadable — no JSON object at all.",
        CHUNK_EXTRACTION_RESULTS[2],
        *CHUNK_EXTRACTION_RESULTS[3:],
    ])
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "lab15.pdf",
            synthetic_multipage_pdf(REPORT_15_PAGES),
        )
        doc_id = resp.json()["document"]["id"]
        wait_completed(client, member_id, doc_id)

        # 8 chunks; chunk 2 (pages 3–4) fails combined -> bisected into two
        # single-page calls: page 3 recovers, page 4 stays failed.
        assert len(router.calls) == 10
        detail = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        by_key = {b["canonical_key"]: b for b in detail["biomarkers"]}
        assert {"hemoglobin", "glucose_fasting"} <= set(by_key)  # chunk 1 survived
        assert "alt" in by_key  # page 3 recovered via bisection
        assert "hematocrit" in by_key  # chunk 3 survived
        assert "wbc" not in by_key  # page 4 failed even after bisection

        # Non-silent partial warning: completed, but the failed page is visible.
        assert detail["document"]["status"] == "completed"
        assert "pages 4" in detail["document"]["error_message"]


def test_chunked_pdf_bisects_failed_chunk_and_recovers_pages(app, passphrase):
    router = ChunkedFakeRouter([
        "Prose instead of JSON for the combined chunk — sorry.",
        {"document_type": "lab_report",
         "lab_results": [
             {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL",
              "page_num": 1},
         ],
         "summary": "Page one CBC section."},
        {"document_type": "lab_report",
         "lab_results": [
             {"test_name": "FBS", "value_num": 102, "unit": "mg/dL", "page_num": 2},
         ],
         "summary": "Page two sugar section."},
    ])
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "lab2.pdf",
            synthetic_multipage_pdf([
                ["Synthetic panel page 1", "Sample id 001"],
                ["Synthetic panel page 2", "Sample id 002"],
            ]),
        )
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]
        wait_completed(client, member_id, doc_id)

        # Combined 2-page call fails -> bisect into two 1-page calls.
        assert len(router.calls) == 3
        detail = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        assert detail["document"]["status"] == "completed"
        assert detail["document"]["error_message"] is None  # zero error_message
        by_key = {b["canonical_key"]: b for b in detail["biomarkers"]}
        assert set(by_key) == {"hemoglobin", "glucose_fasting"}
        assert by_key["hemoglobin"]["page_num"] == 1
        assert by_key["glucose_fasting"]["page_num"] == 2


def test_robust_json_parse_salvages_truncated_lab_results():
    truncated = (
        '{"document_type": "lab_report", "document_date": "03/04/2026",'
        ' "patient": {"name": "Aarav Verma"},'
        ' "provider": {"organization": "Synthetic Diagnostic Labs"},'
        ' "lab_results": ['
        '{"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL", "page_num": 1},'
        '{"test_name": "FBS", "value_num": 102, "unit": "mg/dL", "page_num": 2},'
        '{"test_name": "SGPT", "value_num": 58, "unit": "U/L"'  # cut off mid-object
    )
    parsed = robust_json_parse(truncated)
    assert [r["test_name"] for r in parsed["lab_results"]] == ["Hemoglobin", "FBS"]
    assert parsed["document_type"] == "lab_report"
    assert parsed["document_date"] == "03/04/2026"
    assert parsed["patient"]["name"] == "Aarav Verma"
    assert parsed["provider"]["organization"] == "Synthetic Diagnostic Labs"

    # Clean JSON still parses through the normal paths.
    clean = robust_json_parse('```json\n{"lab_results": []}\n```')
    assert clean == {"lab_results": []}

    # Not a single complete row survives -> the parse error surfaces.
    with pytest.raises(ValueError):
        robust_json_parse('{"lab_results": [{"test_name": "Hb"')


# Legacy biomarkers table without the 'method' column (pre-migration KinDesk).
LEGACY_BIOMARKERS_DDL = """
CREATE TABLE biomarkers (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id         TEXT REFERENCES documents(id) ON DELETE CASCADE,
    member_id           TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    canonical_key       TEXT,
    display_name        TEXT,
    raw_name            TEXT,
    loinc_code          TEXT,
    value_num           REAL,
    value_text          TEXT,
    comparator          TEXT,
    unit                TEXT,
    ucum_code           TEXT,
    raw_value_num       REAL,
    raw_unit            TEXT,
    ref_low             REAL,
    ref_high            REAL,
    ref_text            TEXT,
    status              TEXT,
    page_num            INTEGER,
    observed_on         TEXT,
    verified            INTEGER NOT NULL DEFAULT 0,
    original_ai_value   TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
"""


def test_method_migration_persists_and_exports(mock_app, passphrase, settings, fake_router):
    # A legacy database: biomarkers table without 'method', one pre-existing row.
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(LEGACY_BIOMARKERS_DDL)
    conn.execute(
        "INSERT INTO biomarkers (document_id, member_id, canonical_key,"
        " display_name, raw_name, loinc_code, value_num, unit, status,"
        " page_num, observed_on, verified, created_at, updated_at)"
        " VALUES (NULL, 'legacy-member', 'legacy_marker', 'Legacy Marker',"
        " 'Legacy Marker', '123-4', 5.0, 'x', 'normal', 1, '2020-01-01', 0, ?, ?)",
        ("2020-01-01T00:00:00+00:00", "2020-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    fake_router.result = {
        "document_type": "lab_report",
        "document_date": "03/04/2026",
        "patient": {"name": "Synthetic Aarav"},
        "provider": {"organization": "Synthetic Diagnostic Labs"},
        "lab_results": [
            {"test_name": "Hemoglobin", "value_num": 13.5, "unit": "g/dL",
             "method": "Photometry"},
            {"test_name": "Serum Creatinine", "value_num": 0.9, "unit": "mg/dL",
             "method": "Enzymatic"},
        ],
        "summary": "Synthetic panel with assay methods.",
        "title": "Synthetic method panel",
    }
    with TestClient(mock_app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "lab.pdf",
            synthetic_pdf(["Hemoglobin 13.5 g/dL", "Serum Creatinine 0.9 mg/dL"]),
        )
        doc_id = resp.json()["document"]["id"]
        wait_completed(client, member_id, doc_id)

        # SQLite: method persisted into the migrated column; legacy row intact.
        conn = sqlite3.connect(settings.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = {
                r["canonical_key"]: r["method"]
                for r in conn.execute(
                    "SELECT canonical_key, method FROM biomarkers"
                )
            }
        finally:
            conn.close()
        assert rows["hemoglobin"] == "Photometry"
        assert rows["creatinine"] == "Enzymatic"
        assert rows["legacy_marker"] is None  # non-destructive migration

        # FHIR R4: Observation.method.text carries the assay method.
        bundle = client.get(
            f"/api/members/{member_id}/documents/{doc_id}/fhir"
        ).json()
        obs = [
            e["resource"]
            for e in bundle["entry"]
            if e["resource"]["resourceType"] == "Observation"
        ]
        hb_obs = next(o for o in obs if o["code"]["coding"][0]["code"] == "718-7")
        assert hb_obs["method"] == {"text": "Photometry"}
        creat_obs = next(o for o in obs if o["code"]["coding"][0]["code"] == "2160-0")
        assert creat_obs["method"] == {"text": "Enzymatic"}

    # init_db is idempotent and non-destructive on re-run.
    from backend.db import init_db

    init_db(settings.db_path)
    init_db(settings.db_path)
    conn = sqlite3.connect(settings.db_path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(biomarkers)")}
        assert "method" in cols
        total = conn.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0]
        assert total == 3  # legacy row + 2 fresh rows
    finally:
        conn.close()

    # Agent query_member_records returns method.
    from backend.agent import dispatch_server_bound_tool

    result = dispatch_server_bound_tool(
        "query_member_records", {"category": "biomarkers"},
        bound_member_id=member_id, db_path=settings.db_path,
    )
    markers = {m["canonical_key"]: m for m in result["data"]["biomarkers"]}
    assert markers["hemoglobin"]["method"] == "Photometry"
    assert markers["creatinine"]["method"] == "Enzymatic"


def test_reextract_endpoint_clears_and_repopulates(mock_app, passphrase):
    with TestClient(mock_app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "lab.pdf",
            synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL"]),
        )
        doc_id = resp.json()["document"]["id"]
        wait_completed(client, member_id, doc_id)
        detail = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        old_ids = {b["id"] for b in detail["biomarkers"]}
        assert old_ids

        # Another member cannot re-extract this document.
        other_member = create_member(client, name="Stranger")
        assert client.post(
            f"/api/members/{other_member}/documents/{doc_id}/reextract"
        ).status_code == 404

        resp = client.post(f"/api/members/{member_id}/documents/{doc_id}/reextract")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "queued"
        assert body["document"]["status"] == "queued"
        assert body["document"]["error_message"] is None

        wait_completed(client, member_id, doc_id)
        detail2 = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        assert detail2["document"]["status"] == "completed"
        new_ids = {b["id"] for b in detail2["biomarkers"]}
        assert new_ids and not (new_ids & old_ids)  # wiped + re-inserted fresh
        rows = [
            (b["canonical_key"], b["value_num"], b["page_num"])
            for b in detail2["biomarkers"]
        ]
        assert len(rows) == len(set(rows))  # zero duplicates


def test_reextract_keeps_verified_biomarkers(mock_app, passphrase):
    """Re-extraction replaces AI drafts only: a biomarker the household
    verified (verified = 1) survives untouched, while the document's
    unverified drafts are wiped and re-inserted fresh."""
    with TestClient(mock_app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "lab.pdf",
            synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL"]),
        )
        doc_id = resp.json()["document"]["id"]
        wait_completed(client, member_id, doc_id)

        detail = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        by_key = {b["canonical_key"]: b for b in detail["biomarkers"]}
        verified_row = by_key["hemoglobin"]
        draft_row = by_key["glucose_fasting"]
        assert draft_row["verified"] == 0

        # The household verifies (and corrects) one marker; the other stays a draft.
        patched = client.patch(
            f"/api/members/{member_id}/biomarkers/{verified_row['id']}",
            json={"value_num": 14.2, "unit": "g/dL"},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["verified"] == 1

        resp = client.post(f"/api/members/{member_id}/documents/{doc_id}/reextract")
        assert resp.status_code == 200, resp.text
        wait_completed(client, member_id, doc_id)

        after = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        by_id = {b["id"]: b for b in after["biomarkers"]}

        # The verified row survived untouched: same id, human value, still verified.
        kept = by_id[verified_row["id"]]
        assert kept["canonical_key"] == "hemoglobin"
        assert kept["value_num"] == 14.2
        assert kept["verified"] == 1
        # The same result read again is not added next to it.
        assert [b["canonical_key"] for b in after["biomarkers"]].count("hemoglobin") == 1

        # The unverified draft was wiped and re-created fresh by the re-extraction.
        assert draft_row["id"] not in by_id
        fresh = [
            b for b in after["biomarkers"] if b["canonical_key"] == "glucose_fasting"
        ]
        assert len(fresh) == 1
        assert fresh[0]["verified"] == 0
        assert fresh[0]["value_num"] == draft_row["value_num"]


def test_rejects_pdf_over_sixty_pages(auth_mock_client):
    member_id = create_member(auth_mock_client)
    big = synthetic_multipage_pdf(
        [[f"Filler line {i}"] for i in range(MAX_PDF_PAGES + 1)]
    )
    resp = upload(auth_mock_client, member_id, "big.pdf", big)
    assert resp.status_code == 400
    assert str(MAX_PDF_PAGES) in resp.json()["detail"]


def test_previous_value_is_strictly_chronological_never_vice_versa(
    mock_app, passphrase
):
    """Uploading a newer report before an older report (or re-extracting) must
    never show the newer report as 'previous' on the older report, nor show
    vice-versa previous values across two reports."""
    responses = [
        {
            "document_type": "lab_report",
            "document_date": "10/04/2026",
            "patient": {"name": "Aarav Verma"},
            "provider": {"organization": "Newer Lab"},
            "lab_results": [
                {"test_name": "Hemoglobin", "value_num": 14.5, "unit": "g/dL", "page_num": 1},
            ],
            "summary": "Newer 2026 report.",
            "title": "Lab 2026",
        },
        {
            "document_type": "lab_report",
            "document_date": "10/04/2025",
            "patient": {"name": "Aarav Verma"},
            "provider": {"organization": "Older Lab"},
            "lab_results": [
                {"test_name": "Hemoglobin", "value_num": 13.2, "unit": "g/dL", "page_num": 1},
            ],
            "summary": "Older 2025 report.",
            "title": "Lab 2025",
        },
    ]

    class SeqRouter(FakeRouter):
        async def chat_completion(self, messages, **kwargs):
            idx = len(self.calls)
            self.calls.append({"messages": messages, **kwargs})
            payload = responses[min(idx, len(responses) - 1)]
            return {
                "content": json.dumps(payload),
                "thinking": "",
                "tool_calls": [],
                "tier": "primary",
                "model": "fake",
            }

    router = SeqRouter()
    app = mock_app
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"passphrase": passphrase}).status_code == 200
        member_id = create_member(client)

        # Upload NEWER (2026) report first, then OLDER (2025) report second.
        doc_2026 = upload(
            client, member_id, "lab_2026.pdf",
            synthetic_pdf(["Hemoglobin 14.5 g/dL on 10/04/2026 for Aarav Verma"]),
        ).json()["document"]["id"]
        wait_completed(client, member_id, doc_2026)

        doc_2025 = upload(
            client, member_id, "lab_2025.pdf",
            synthetic_pdf(["Hemoglobin 13.2 g/dL on 10/04/2025 for Aarav Verma"]),
        ).json()["document"]["id"]
        wait_completed(client, member_id, doc_2025)

        detail_2025 = client.get(f"/api/members/{member_id}/documents/{doc_2025}").json()
        detail_2026 = client.get(f"/api/members/{member_id}/documents/{doc_2026}").json()

        hb_2025 = detail_2025["biomarkers"][0]
        hb_2026 = detail_2026["biomarkers"][0]

        # Older report has NO previous value; newer report points strictly to 2025.
        assert hb_2025.get("previous_value") is None
        assert hb_2026["previous_value"] is not None
        assert hb_2026["previous_value"]["value_num"] == 13.2
        assert hb_2026["previous_value"]["observed_on"] == "2025-04-10"
        assert hb_2026["previous_value"]["document_id"] == doc_2025

        # Overview must also pick 2026 as latest and 2025 as previous.
        overview = client.get(f"/api/members/{member_id}/overview").json()
        hb_card = next(m for m in overview["key_markers"] if m["canonical_key"] == "hemoglobin")
        assert hb_card["latest_value"] == 14.5
        assert hb_card["previous_value"] == 13.2


def test_audit_indian_units_unconverted_safety_and_parentheticals():
    # Indian count units convert cleanly instead of 1000x mislabeling.
    tlc = normalize_biomarker("TLC", 7500, "/cumm")
    assert tlc["canonical_key"] == "wbc"
    assert tlc["unit"] == "10*3/uL"
    assert pytest.approx(tlc["value_num"], rel=1e-3) == 7.5
    assert tlc["status"] == "normal"

    plt = normalize_biomarker("Platelet Count", 2.5, "lakhs/cumm")
    assert plt["canonical_key"] == "platelets"
    assert plt["unit"] == "10*3/uL"
    assert pytest.approx(plt["value_num"], rel=1e-3) == 250.0
    assert plt["status"] == "normal"

    alb = normalize_biomarker("Albumin", 42, "g/L")
    assert alb["unit"] == "g/dL"
    assert pytest.approx(alb["value_num"], rel=1e-3) == 4.2
    assert alb["status"] == "normal"

    # Unrecognized/unconverted unit must NOT be relabeled to canonical or compared
    # against canonical catalog ranges.
    weird = normalize_biomarker("Hemoglobin", 140, "arbitrary_unit")
    assert weird["unit"] == "arbitrary_unit"
    assert weird["ucum_code"] is None
    assert weird["status"] == "unknown"
    assert weird["visual_bar"]["healthy_start_pct"] is None

    # mIU/mL is NOT 1:1 with uIU/mL (must not silently relabel 1000x off).
    ins = normalize_biomarker("Fasting Insulin", 10, "mIU/mL")
    assert ins["unit"] != "uIU/mL" or pytest.approx(ins["value_num"], rel=1e-2) != 10.0

    # Parenthetical clinical qualifiers must NOT be stripped before lookup.
    assert normalize_biomarker("Lipoprotein(a)", 25, "mg/dL")["canonical_key"] == "lipoprotein_a"
    assert normalize_biomarker("Lp(a)", 25, "mg/dL")["canonical_key"] == "lipoprotein_a"
    assert normalize_biomarker("Bilirubin (Direct)", 0.2, "mg/dL")["canonical_key"] == "bilirubin_direct"
    assert normalize_biomarker("Bilirubin (Indirect)", 0.5, "mg/dL")["canonical_key"] == "bilirubin_indirect"
    assert normalize_biomarker("T4 (Free)", 1.2, "ng/dL")["canonical_key"] == "free_t4"
    assert normalize_biomarker("Cholesterol (LDL)", 95, "mg/dL")["canonical_key"] == "ldl_cholesterol"
    assert normalize_biomarker("Cholesterol (HDL)", 52, "mg/dL")["canonical_key"] == "hdl_cholesterol"
    assert normalize_biomarker("Neutrophils (Absolute)", 3.5, "10*3/uL")["canonical_key"] != "neutrophils_pct"

    # Comparators affect status: < 30 against ref_low=30 is low; > 0.04 against ref_high=0.04 is high.
    vitd = normalize_biomarker("Vitamin D", None, "ng/mL", value_text="< 30", ref_low=30.0)
    assert vitd["comparator"] == "<"
    assert vitd["status"] == "low"

    trop = normalize_biomarker("Troponin I", 0.04, "ng/mL", comparator=">", ref_high=0.04)
    assert trop["status"] == "high"

    # Indian dates with timestamps and month-first formats.
    assert parse_indian_date("03/04/2026 08:30 AM") == "2026-04-03"
    assert parse_indian_date("14-05-2025 14:22:00") == "2025-05-14"
    assert parse_indian_date("Apr 03, 2026") == "2026-04-03"


def test_audit_fhir_ele1_and_biomarker_member_patch(auth_mock_client):
    from backend.fhir import build_fhir_r4_bundle

    # FHIR R4 ele-1: no empty coding, given, family, unit, or result arrays.
    bundle = build_fhir_r4_bundle(
        {"id": "m1", "name": "Mom"},
        {"id": "d1", "title": "Scan", "report_date": "2026-04-03"},
        [
            {
                "display_name": "Custom Marker",
                "value_num": 5.0,
                "comparator": "<",
                "unit": "",
                "ref_text": "Negative < 5",
                "status": "normal",
                "verified": 0,
            }
        ],
    )
    patient = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Patient")
    assert "given" not in patient["name"][0]
    obs = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Observation")
    assert "coding" not in obs["code"]
    assert obs["valueQuantity"]["comparator"] == "<"
    assert "unit" not in obs["valueQuantity"]
    assert obs["referenceRange"][0]["text"] == "Negative < 5"

    empty_scan_bundle = build_fhir_r4_bundle(
        {"id": "m1", "name": "Mom"},
        {"id": "d2", "title": "X-Ray"},
        [],
    )
    diag = next(e["resource"] for e in empty_scan_bundle["entry"] if e["resource"]["resourceType"] == "DiagnosticReport")
    assert "result" not in diag

    # Member PATCH can clear nullable fields and rejects invalid birth_year.
    m_id = create_member(auth_mock_client, name="Test Person", birth_year=1990, relationship="Self")
    assert auth_mock_client.patch(
        f"/api/members/{m_id}", json={"birth_year": None, "relationship": None}
    ).status_code == 200
    m = auth_mock_client.get(f"/api/members/{m_id}").json()
    assert m["birth_year"] is None
    assert m["relationship"] is None
    assert auth_mock_client.patch(
        f"/api/members/{m_id}", json={"birth_year": 2099}
    ).status_code == 400
    assert auth_mock_client.patch(
        f"/api/members/{m_id}", json={"name": "   "}
    ).status_code == 400


def test_printed_name_variants_resolve():
    # Lab-printed shapes that the alias index missed before: abbreviation-
    # first commas, dash-separated expansions, internal dots, hyphenated
    # abbreviations behind qualifier-bearing annotations.
    for name, key in [
        ("HBA1C, GLYCATED HEMOGLOBIN", "hba1c"),
        ("R.D.W", "rdw"),
        ("eGFR - ESTIMATED GLOMERULAR FILTRATION RATE", "egfr"),
        ("PHOSPHORUS, INORGANIC", "phosphorus"),
        ("PROTEIN, TOTAL", "total_protein"),
        ("BILIRUBIN CONJUGATED (DIRECT)", "bilirubin_direct"),
        ("TRI-IODOTHYRONINE (T3, TOTAL)", "total_t3"),
        ("THYROXINE (T4, TOTAL)", "total_t4"),
        ("% OF SATURATION", "transferrin_saturation"),
        ("SP. GRAVITY", "specific_gravity"),
        ("URINE KETONES (RANDOM)", "urine_ketones"),
        ("LEUCOCYTE ESTERASE", "urine_leukocyte_esterase"),
    ]:
        entry = lookup_biomarker(name)
        assert entry is not None and entry.canonical_key == key, name
    # Ambiguous bare names stay unmapped rather than guessing wrong.
    assert lookup_biomarker("GLUCOSE") is None


def test_hba1c_printed_name_gets_catalog_status():
    # "HBA1C, GLYCATED HEMOGLOBIN" printed no reference range; once mapped,
    # the catalog range must decide the status (5.9 % is above 5.7).
    row = normalize_biomarker("HBA1C, GLYCATED HEMOGLOBIN", 5.9, "%")
    assert row["canonical_key"] == "hba1c"
    assert row["status"] == "high"


def test_resolve_observed_on_day_month_transposition():
    # Smart-report page tables print the collection date US-style (3/6/2024
    # for 6 March) while the document header says 2024-03-06.
    assert resolve_observed_on("3/6/2024", "2024-03-06") == "2024-03-06"
    assert resolve_observed_on("2024-06-03", "2024-03-06") == "2024-06-03"
    assert resolve_observed_on("Jun 3, 2024", "2024-03-06") == "2024-06-03"
    assert resolve_observed_on("3 Jun 2024", "2024-03-06") == "2024-06-03"
    assert resolve_observed_on("06/Mar/2024", "2024-03-06") == "2024-03-06"
    # Without a document date the day-first default stands.
    assert resolve_observed_on("3/6/2024", None) == "2024-06-03"
    # A genuinely different date is untouched.
    assert resolve_observed_on("15/01/2024", "2024-03-06") == "2024-01-15"


def test_lookup_guardrails_and_specimen_splits():
    # Identity qualifiers in annotations must not collapse onto the generic
    # entry when the catalog has no dedicated one.
    for name in ("PSA (FREE)", "TESTOSTERONE (FREE)", "CORTISOL (PM)",
                 "T3 (REVERSE)", "CALCIUM (IONIZED)"):
        assert lookup_biomarker(name) is None, name
    # Joined head+annotation forms still reach their entries.
    assert lookup_biomarker(
        "BILIRUBIN CONJUGATED (DIRECT)").canonical_key == "bilirubin_direct"
    assert lookup_biomarker("THYROXINE (T4, TOTAL)").canonical_key == "total_t4"
    assert lookup_biomarker("RBC (URINE)").canonical_key == "urine_rbc"
    # A specimen token beats bare split parts: urine must not become serum.
    assert lookup_biomarker("CALCIUM, URINE") is None
    assert lookup_biomarker("CALCIUM , SERUM").canonical_key == "calcium"
    # Stripped-whole-name forms beat generic split parts.
    assert lookup_biomarker("H.D.L, CHOLESTEROL").canonical_key == "hdl_cholesterol"
    assert lookup_biomarker("TRI-IODOTHYRONINE").canonical_key == "total_t3"
    assert lookup_biomarker("HEMOGLOBIN A1C").canonical_key == "hba1c"
    assert lookup_biomarker("% SATURATION").canonical_key == "transferrin_saturation"
    assert lookup_biomarker("UBG").canonical_key == "urine_urobilinogen"
    # Printed ref-suffix stripping still works (previously inline behaviour).
    assert lookup_biomarker("SERUM CREATININE").canonical_key == "creatinine"
    assert lookup_biomarker("CREATININE LEVEL").canonical_key == "creatinine"


def test_microscopy_units_remap_to_urine_entries():
    assert normalize_biomarker("WBC", 5.0, "/hpf")["canonical_key"] == "pus_cells"
    assert normalize_biomarker("RBC", 2.0, "HPF")["canonical_key"] == "urine_rbc"
    assert normalize_biomarker("RBC", 2.0, "cells/hpf")["canonical_key"] == "urine_rbc"
    assert normalize_biomarker("RBC", 4.92, "10*3/uL")["canonical_key"] == "rbc"


def test_unitless_markers_keep_refs_when_unit_printed():
    ph = normalize_biomarker("pH", 6.0, "pH")
    assert ph["canonical_key"] == "urine_ph"
    assert ph["status"] == "normal"
    sg = normalize_biomarker("SPECIFIC GRAVITY", 1.012, "1")
    assert sg["canonical_key"] == "specific_gravity"
    assert sg["status"] == "normal"


def test_merge_dedupes_mixed_value_representations():
    # The narrative copy carries the value in value_text only, the detail copy
    # in value_num, and the two print the same date in different formats.
    chunk_results = [
        ([4], {"document_date": "2024-03-06", "lab_results": [
            {"test_name": "CALCIUM", "value_num": 9.1, "unit": "mg/dL",
             "observed_on": "3/6/2024", "page_num": 4},
        ]}),
        ([9], {"document_date": "2024-03-06", "lab_results": [
            {"test_name": "CALCIUM , SERUM", "value_text": "9.10 mg/dL",
             "unit": "mg/dL", "observed_on": "2024-03-06", "page_num": 9},
        ]}),
    ]
    merged = merge_chunk_extractions(chunk_results)
    assert len(merged["lab_results"]) == 1
    assert merged["lab_results"][0]["test_name"] == "CALCIUM"


# ---------------------------------------------------------------------------
# (13) Chat-only fallback tier (e.g. MedPsy-4B) + tools_not_enabled resilience
# ---------------------------------------------------------------------------


class _FakeStreamResponse:
    def __init__(self, status_code: int, lines: list[str] | None = None, body: bytes = b""):
        self.status_code = status_code
        self._lines = lines or []
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aread(self) -> bytes:
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "http://fake.test/v1/chat/completions")
            raise httpx.HTTPStatusError("err", request=request, response=self)

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamClient:
    def __init__(self, script: list):
        self._script = script
        self.calls: list[dict] = []

    def stream(self, method: str, url: str, json=None, **kw):
        self.calls.append({"method": method, "url": url, "json": json})
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        pass


async def test_chat_fallback_skipped_for_extraction_used_for_chat(data_dir):
    cfg = Settings(
        data_dir=str(data_dir),
        auth_passphrase="synthetic-test-passphrase",
        session_secret="synthetic-session-secret",
        chat_fallback_llm_url="http://127.0.0.1:11435/v1",
        chat_fallback_llm_model="medpsy-4b",
    )
    # 1) Non-chat extraction (chat_completion) MUST skip chat_fallback entirely.
    ext_script = [
        httpx.ConnectError("primary down"),
        httpx.ConnectError("secondary down"),
        FakeResponse(200, _OK_PAYLOAD),
    ]
    router, ext_clients = make_failover_router(cfg, ext_script)
    res = await router.chat_completion([{"role": "user", "content": "parse"}])
    assert res["tier"] == "fallback"
    urls = [c.calls[0]["url"] for c in ext_clients]
    assert urls == [
        f"{cfg.primary_llm_url}/chat/completions",
        f"{cfg.secondary_llm_url}/chat/completions",
        f"{cfg.fallback_llm_url}/chat/completions",
    ]
    assert all("11435" not in u for u in urls)

    # 2) Streaming chat MUST hit chat_fallback right after primary & secondary.
    sse_lines = [
        'data: {"choices":[{"delta":{"reasoning_content":"check range"}}]}',
        'data: {"choices":[{"delta":{"content":"Prediabetes range."},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ]
    stream_script = [
        httpx.ConnectError("primary down"),
        httpx.ConnectError("secondary down"),
        _FakeStreamResponse(200, lines=sse_lines),
    ]
    stream_clients: list[_FakeStreamClient] = []

    def stream_factory(_timeout: float):
        c = _FakeStreamClient(stream_script)
        stream_clients.append(c)
        return c

    chat_router = LLMRouter(cfg, client_factory=stream_factory)
    events = [
        ev
        async for ev in chat_router.stream_chat_completion(
            [{"role": "user", "content": "HbA1c 5.9?"}],
            enable_thinking=True,
        )
    ]
    tier_events = [e for e in events if e["type"] == "tier"]
    assert tier_events == [{"type": "tier", "tier": "chat_fallback", "model": "medpsy-4b"}]
    assert "".join(e["text"] for e in events if e["type"] == "thinking") == "check range"
    assert "".join(e["text"] for e in events if e["type"] == "token") == "Prediabetes range."
    assert stream_clients[-1].calls[0]["url"] == "http://127.0.0.1:11435/v1/chat/completions"
    assert stream_clients[-1].calls[0]["json"]["chat_template_kwargs"] == {
        "enable_thinking": True
    }


async def test_stream_chat_retries_without_tools_on_tools_not_enabled(data_dir):
    cfg = Settings(
        data_dir=str(data_dir),
        auth_passphrase="synthetic-test-passphrase",
        session_secret="synthetic-session-secret",
        chat_fallback_llm_url="http://127.0.0.1:11435/v1",
        chat_fallback_llm_model="medpsy-4b",
    )
    err_body = json.dumps(
        {
            "error": {
                "message": 'Model "medpsy-4b" was loaded without tool calling.',
                "code": "tools_not_enabled",
            }
        }
    ).encode("utf-8")
    sse_lines = [
        'data: {"choices":[{"delta":{"content":"Fallback answer."},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ]
    stream_script = [
        httpx.ConnectError("primary down"),
        httpx.ConnectError("secondary down"),
        _FakeStreamResponse(400, body=err_body),
        _FakeStreamResponse(200, lines=sse_lines),
    ]
    stream_clients: list[_FakeStreamClient] = []

    def stream_factory(_timeout: float):
        c = _FakeStreamClient(stream_script)
        stream_clients.append(c)
        return c

    router = LLMRouter(cfg, client_factory=stream_factory)
    dummy_tools = [{"type": "function", "function": {"name": "demo", "parameters": {}}}]
    events = [
        ev
        async for ev in router.stream_chat_completion(
            [{"role": "user", "content": "Explain TSH"}],
            tools=dummy_tools,
            enable_thinking=True,
        )
    ]
    assert [e for e in events if e["type"] == "tier"] == [
        {"type": "tier", "tier": "chat_fallback", "model": "medpsy-4b"}
    ]
    assert "".join(e["text"] for e in events if e["type"] == "token") == "Fallback answer."
    # First attempt sent tools; retry on same tier omitted tools.
    assert "tools" in stream_clients[-2].calls[0]["json"]
    assert "tools" not in stream_clients[-1].calls[0]["json"]


def test_system_status_includes_chat_fallback_when_configured(auth_mock_client, fake_router):
    fake_router.tiers.insert(
        2,
        LLMTier(
            name="chat_fallback",
            label="Chat Fallback (medpsy-4b)",
            base_url="http://127.0.0.1:11435/v1",
            model="medpsy-4b",
            connect_timeout=5.0,
            supports_vision=False,
            supports_tools=True,
            supports_thinking=True,
            chat_only=True,
        ),
    )

    async def _probe_with_chat_fb():
        return [
            {
                "tier": t.name,
                "label": t.label,
                "status": "online",
                "latency_ms": 12,
                "models_count": 1,
                "url": t.base_url,
                "model": t.model,
                "error": None,
            }
            for t in fake_router.tiers
        ]

    fake_router.probe_health = _probe_with_chat_fb
    resp = auth_mock_client.get("/api/system/status")
    assert resp.status_code == 200
    llm = resp.json()["llm"]
    assert llm["chat_fallback"]["status"] == "online"
    assert llm["chat_fallback"]["model"] == "medpsy-4b"
    assert llm["chat_fallback"]["url"] == "http://127.0.0.1:11435/v1"


# ---------------------------------------------------------------------------
# (14) B0: saved-not-analysed when no AI server is reachable
# ---------------------------------------------------------------------------


def test_unreachable_llm_marks_document_not_analyzed(app, settings, passphrase):
    router, _ = make_failover_router(
        settings,
        [
            httpx.ConnectError("primary down"),
            httpx.ConnectError("secondary down"),
            httpx.ConnectError("fallback down"),
        ],
    )
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"passphrase": passphrase}).status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "saved_only.pdf",
            synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL"]),
        )
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]

        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "not_analyzed"
        assert settled["document"]["error_message"] is None
        assert settled["job"]["state"] == "failed"
        assert settled["job"]["stage"] == "failed"

        page = client.get(f"/api/members/{member_id}/documents/{doc_id}/pages/1")
        assert page.status_code == 200, page.text
        assert page.headers["content-type"] == "image/png"

        sse = _sse_events(client, member_id, doc_id)
        assert sse[-1]["event"] == "not_analyzed"
        assert sse[-1]["type"] == "not_analyzed"
        assert sse[-1]["state"] == "not_analyzed"
        assert sse[-1]["progress"] == 100


def test_llm_lost_midway_keeps_pages_already_extracted(app, settings, passphrase):
    class LostAfterFirstChunk(FakeRouter):
        served = 0

        async def chat_completion(self, *args, **kwargs):
            if self.served:
                raise LLMUnavailableError("all LLM tiers failed (last: fallback: ConnectError)")
            self.served += 1
            return await super().chat_completion(*args, **kwargs)

    router = LostAfterFirstChunk()
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"passphrase": passphrase}).status_code == 200
        member_id = create_member(client)
        pdf = pymupdf.open()
        for number in range(1, 5):
            pdf.new_page().insert_text((72, 72), f"Page {number} Hemoglobin 13.5 g/dL")
        resp = upload(client, member_id, "lost_midway.pdf", pdf.tobytes())
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]

        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "completed"
        assert "could not be parsed" in settled["document"]["error_message"]
        assert client.get(f"/api/members/{member_id}/documents/{doc_id}").json()["biomarkers"]


def test_llm_http_500_still_marks_document_failed(app, settings, passphrase):
    router, _ = make_failover_router(
        settings,
        [FakeResponse(500), FakeResponse(500), FakeResponse(500)],
    )
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"passphrase": passphrase}).status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "server_error.pdf",
            synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL"]),
        )
        assert resp.status_code == 201, resp.text
        doc_id = resp.json()["document"]["id"]

        settled = wait_terminal(client, member_id, doc_id)
        assert settled["document"]["status"] == "failed"
        assert "all LLM tiers failed" in settled["document"]["error_message"]
        assert "HTTP 500" in settled["document"]["error_message"]


def test_reextract_from_not_analyzed_completes(app, settings, passphrase):
    unavailable, _ = make_failover_router(
        settings,
        [
            httpx.ConnectError("primary down"),
            httpx.ConnectError("secondary down"),
            httpx.ConnectError("fallback down"),
        ],
    )
    app.state.llm_router = unavailable
    app.state.ingestion_worker.llm_router = unavailable
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"passphrase": passphrase}).status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "retry_later.pdf",
            synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL"]),
        )
        doc_id = resp.json()["document"]["id"]
        assert wait_terminal(client, member_id, doc_id)["document"]["status"] == "not_analyzed"

        working = FakeRouter()
        app.state.llm_router = working
        app.state.ingestion_worker.llm_router = working
        retry = client.post(f"/api/members/{member_id}/documents/{doc_id}/reextract")
        assert retry.status_code == 200, retry.text
        assert retry.json()["status"] == "queued"

        wait_completed(client, member_id, doc_id)
        detail = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        assert detail["document"]["status"] == "completed"
        assert detail["biomarkers"]


def test_not_analyzed_status_syncs_to_second_vault(app, settings, passphrase, tmp_path):
    from backend.db import get_connection, init_db
    from backend.sync_fold import apply_sync_events, enable_sync_capture, list_sync_events
    from backend.vault import init_vault

    router, _ = make_failover_router(
        settings,
        [
            httpx.ConnectError("primary down"),
            httpx.ConnectError("secondary down"),
            httpx.ConnectError("fallback down"),
        ],
    )
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router
    with TestClient(app) as client:
        conn = get_connection(settings.db_path)
        enable_sync_capture(conn)
        conn.close()
        assert client.post("/api/auth/login", json={"passphrase": passphrase}).status_code == 200
        member_id = create_member(client)
        resp = upload(
            client, member_id, "sync_status.pdf",
            synthetic_pdf(["Hemoglobin 13.5 g/dL", "FBS 102 mg/dL"]),
        )
        doc_id = resp.json()["document"]["id"]
        assert wait_terminal(client, member_id, doc_id)["document"]["status"] == "not_analyzed"

    conn_a = get_connection(settings.db_path)
    try:
        doc_uid = conn_a.execute(
            "SELECT sync_uid FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()["sync_uid"]
        events: list[dict] = []
        after = 0
        while True:
            page = list_sync_events(conn_a, after_seq=after, limit=1000)
            events.extend(page["events"])
            after = page["last_seq"]
            if not page["has_more"]:
                break
    finally:
        conn_a.close()

    patches = [
        json.loads(event["payload"])
        for event in events
        if event["kind"] == "entity.patch"
        and json.loads(event["payload"]).get("table") == "documents"
        and json.loads(event["payload"]).get("fields", {}).get("status") == "not_analyzed"
    ]
    assert patches, "no entity.patch carrying not_analyzed was emitted"
    assert patches[-1]["fields"]["error_message"] is None

    second_dir = tmp_path / "second-vault"
    init_vault(second_dir)
    init_db(second_dir / "kindesk.db")
    conn_b = get_connection(second_dir / "kindesk.db")
    try:
        result = apply_sync_events(conn_b, events, data_dir=second_dir)
        assert result["rejected"] == 0, result
        row = conn_b.execute(
            "SELECT status, error_message FROM documents WHERE sync_uid = ?",
            (doc_uid,),
        ).fetchone()
        assert row is not None
        assert row["status"] == "not_analyzed"
        assert row["error_message"] is None
    finally:
        conn_b.close()

