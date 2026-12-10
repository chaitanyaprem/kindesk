"""Tests for single-page, multi-page, and 16-bit grayscale TIFF report uploads.

100% synthetic & offline (zero real PHI).
"""
from __future__ import annotations

import io
import json
import time

from fastapi.testclient import TestClient
from PIL import Image

from backend.ingestion import detect_magic_mime, normalize_raster_pages
from backend.llm_router import LLMTier


class FakeVisionRouter:
    def __init__(self):
        self.calls: list[dict] = []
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
        self.active_tier = "primary"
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
        self.calls.append({"messages": messages, "require_vision": require_vision})
        payload = {
            "document_type": "lab_report",
            "document_date": "03/04/2026",
            "patient": {"name": "Synthetic Tiff"},
            "provider": {"organization": "Synthetic Scanner Lab"},
            "lab_results": [
                {"test_name": "Hemoglobin", "value_num": 13.8, "unit": "g/dL"}
            ],
            "summary": "Synthetic scanned TIFF lab report.",
            "title": "Scanned TIFF lab report",
        }
        return {
            "tier": "primary",
            "model": "fake-vision",
            "content": json.dumps(payload),
            "thinking": "",
            "tool_calls": None,
            "raw": {},
        }

    async def probe_health(self):
        return [{"name": t.name, "ok": True} for t in self.tiers]


def _make_tiff_bytes(page_count: int = 1, mode: str = "RGB") -> bytes:
    frames: list[Image.Image] = []
    for idx in range(page_count):
        if mode == "I;16":
            img = Image.new("I;16", (64, 48), color=32768)
        else:
            img = Image.new("RGB", (64, 48), color=(240 - idx * 20, 240, 240))
        frames.append(img)
    buf = io.BytesIO()
    if len(frames) == 1:
        frames[0].save(buf, format="TIFF")
    else:
        frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    return buf.getvalue()


def _wait_completed(client: TestClient, member_id: str, doc_id: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/members/{member_id}/documents/{doc_id}/status")
        assert resp.status_code == 200
        status = resp.json()["document"]["status"]
        if status in ("completed", "failed"):
            return status
        time.sleep(0.05)
    raise AssertionError(f"document {doc_id} did not finish within {timeout}s")


def test_detect_magic_mime_and_multipage_16bit_tiff():
    single = _make_tiff_bytes(1, mode="RGB")
    multi = _make_tiff_bytes(3, mode="RGB")
    gray16 = _make_tiff_bytes(1, mode="I;16")

    assert detect_magic_mime(single) == "image/tiff"
    assert detect_magic_mime(multi) == "image/tiff"
    assert detect_magic_mime(gray16) == "image/tiff"
    assert detect_magic_mime(b"MM\x00*\x00\x00\x00\x08") == "image/tiff"

    pages = normalize_raster_pages(multi)
    assert len(pages) == 3
    for png in pages:
        assert detect_magic_mime(png) == "image/png"

    # 16-bit grayscale (mid-gray 32768) must scale to ~128, not clip to pure white 255.
    gray_png = normalize_raster_pages(gray16)[0]
    decoded = Image.open(io.BytesIO(gray_png))
    assert decoded.mode == "RGB"
    px = decoded.getpixel((10, 10))
    assert 120 <= px[0] <= 135


def test_multipage_tiff_report_upload_extracts_biomarkers_and_downloads(app, passphrase):
    router = FakeVisionRouter()
    app.state.llm_router = router
    app.state.ingestion_worker.llm_router = router

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"passphrase": passphrase}).status_code == 200
        member_id = client.post("/api/members", json={"name": "Synthetic Tiff"}).json()["id"]

        tiff_data = _make_tiff_bytes(2, mode="RGB")
        up = client.post(
            f"/api/members/{member_id}/documents",
            files={"file": ("report_scan.tif", tiff_data, "image/tiff")},
            data={"kind": "lab_pdf"},
        )
        assert up.status_code == 201, up.text
        doc_id = up.json()["document"]["id"]
        assert up.json()["document"]["page_count"] == 2
        assert up.json()["document"]["mime_type"] == "image/tiff"

        assert _wait_completed(client, member_id, doc_id) == "completed"
        detail = client.get(f"/api/members/{member_id}/documents/{doc_id}").json()
        assert len(detail["pages"]) == 2
        assert detail["pages"][0]["has_image"] is True
        assert detail["pages"][1]["has_image"] is True
        assert len(detail["biomarkers"]) == 1
        assert detail["biomarkers"][0]["canonical_key"] == "hemoglobin"

        # Original TIFF bytes download cleanly.
        dl = client.get(f"/api/members/{member_id}/documents/{doc_id}/file")
        assert dl.status_code == 200
        assert dl.content == tiff_data
