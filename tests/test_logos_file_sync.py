"""Logos B1b — engine side of file sync (synthetic throwaway vaults only)."""
from __future__ import annotations

import hashlib
import io
import time
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pydicom
import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid

from backend import file_sync
from backend.config import Settings
from backend.control import create_control_app
from backend.db import get_connection, init_db
from backend.demo_seed import reset_demo_family
from backend.file_sync import (
    describe_files,
    dicom_instance_path,
    document_file_state,
    list_missing_files,
    page_image_path,
    read_piece,
    receive_piece,
    sweep_incoming,
)
from backend.ingestion import MAX_UPLOAD_BYTES
from backend.main import build_runtime, create_app
from backend.sync_fold import canonical_synced_state, generate_uuid7
from backend.vault import ensure_member_files_dir, init_vault, write_private_bytes

TEST_PASSPHRASE = "synthetic-test-passphrase"
CONTROL_TOKEN = "synthetic-control-token-0123456789"
AUTH = {"Authorization": f"Bearer {CONTROL_TOKEN}"}
BROWSER_BASE_URL = "http://127.0.0.1:8770"
ENCRYPTED_PASSWORD = "SyntheticPw-2026"
TERMINAL_DOC_STATES = ("completed", "failed", "not_analyzed", "password_required")
FILES_MISSING_MESSAGE = "This report's files haven't arrived on this device yet."

# ---------------------------------------------------------------------------
# vault / client helpers (style of tests/test_logos_phase4.py)
# ---------------------------------------------------------------------------


def _settings(tmp_path: Path, name: str, **overrides) -> Settings:
    kwargs: dict = {
        "data_dir": str(tmp_path / name),
        "auth_passphrase": TEST_PASSPHRASE,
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


def _live_vault(tmp_path: Path, name: str, **overrides) -> Settings:
    settings = _settings(tmp_path, name, **overrides)
    init_vault(Path(settings.data_dir))
    init_db(settings.db_path)
    return settings


def _browser(settings: Settings) -> TestClient:
    client = TestClient(create_app(settings), base_url=BROWSER_BASE_URL)
    client.__enter__()
    response = client.post("/api/auth/login", json={"passphrase": TEST_PASSPHRASE})
    assert response.status_code == 200, response.text
    return client


def _control(settings: Settings) -> TestClient:
    return TestClient(create_control_app(build_runtime(settings), CONTROL_TOKEN))


def _pull_all(ctl: TestClient, limit: int = 200) -> list[dict]:
    events: list[dict] = []
    after = 0
    while True:
        response = ctl.get(
            "/sync/events",
            params={"after_seq": after, "limit": limit},
            headers=AUTH,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        events.extend(body["events"])
        after = body["last_seq"]
        if not body["has_more"]:
            return events


def _apply(ctl: TestClient, events: list[dict]) -> dict:
    response = ctl.post("/sync/apply", json={"events": events}, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def _ok(response, *expected: int):
    assert response.status_code in (expected or (200,)), (
        response.status_code,
        response.text[:400],
    )
    return response.json()


def _settle(client: TestClient, member_id: str, doc_id: str, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    payload: dict = {}
    while time.monotonic() < deadline:
        payload = _ok(client.get(f"/api/members/{member_id}/documents/{doc_id}/status"))
        if payload["document"]["status"] in TERMINAL_DOC_STATES:
            return payload
        time.sleep(0.2)
    raise AssertionError(f"document {doc_id} never reached a terminal state: {payload}")


def _all_missing(ctl: TestClient, limit: int = 500) -> list[dict]:
    items: list[dict] = []
    after = ""
    while True:
        params: dict = {"limit": limit}
        if after:
            params["after"] = after
        body = _ok(ctl.get("/sync/files/missing", params=params, headers=AUTH))
        items.extend(body["items"])
        if not body.get("next"):
            return items
        after = body["next"]


def _describe_one(ctl: TestClient, key: str) -> dict | None:
    body = _ok(ctl.post("/sync/files/describe", json={"keys": [key]}, headers=AUTH))
    files = body["files"]
    return files[0] if files else None


def transfer(a_ctl: TestClient, b_ctl: TestClient) -> int:
    """Act like the C++ core: move every missing file A holds to B."""
    transferred = 0
    for item in _all_missing(b_ctl):
        key = item["key"]
        info = _describe_one(a_ctl, key)
        if info is None:
            continue
        total = int(info["size"])
        sha = info["sha256"]
        offset = 0
        while offset < total:
            length = min(1024 * 1024, total - offset)
            piece_resp = a_ctl.get(
                "/sync/files/piece",
                params={"key": key, "offset": offset, "length": length},
                headers=AUTH,
            )
            assert piece_resp.status_code == 200, piece_resp.text
            piece = piece_resp.content
            assert len(piece) == length
            resp = b_ctl.post(
                "/sync/files/piece",
                params={
                    "key": key,
                    "sha256": sha,
                    "total": total,
                    "offset": offset,
                },
                content=piece,
                headers=AUTH,
            )
            body = _ok(resp)
            if body["state"] == "complete":
                offset = total
                break
            assert body["state"] == "partial", body
            offset = int(body["received"])
        transferred += 1
    return transferred


def _missing_keys(ctl: TestClient) -> list[str]:
    return [item["key"] for item in _all_missing(ctl)]


def _parts(data_dir: Path) -> list[Path]:
    root = Path(data_dir) / "tmp" / "incoming"
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_file())


def _regular_files(data_dir: Path) -> list[Path]:
    root = Path(data_dir) / "files"
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def _sync_two(ctl_a: TestClient, ctl_b: TestClient) -> None:
    events = _pull_all(ctl_a)
    result = _apply(ctl_b, events)
    assert result["rejected"] == 0, result
    assert result["deferred"] == 0, result


def _member_map(browser_a: TestClient, browser_b: TestClient) -> tuple[str, str]:
    members_a = _ok(browser_a.get("/api/members"))
    members_b = _ok(browser_b.get("/api/members"))
    assert len(members_a) == 1 and len(members_b) == 1
    assert members_a[0]["sync_uid"] == members_b[0]["sync_uid"]
    return members_a[0]["id"], members_b[0]["id"]


def _doc_map(
    browser_a: TestClient, browser_b: TestClient, a_member: str, b_member: str
) -> tuple[dict[str, str], dict[str, str]]:
    docs_a = _ok(browser_a.get(f"/api/members/{a_member}/documents"))
    docs_b = _ok(browser_b.get(f"/api/members/{b_member}/documents"))
    return (
        {row["sync_uid"]: row["id"] for row in docs_a},
        {row["sync_uid"]: row["id"] for row in docs_b},
    )


# ---------------------------------------------------------------------------
# synthetic fixtures (all invented, generated in RAM)
# ---------------------------------------------------------------------------


def _make_lab_pdf(pages: int = 2) -> bytes:
    doc = pymupdf.open()
    for index in range(1, pages + 1):
        page = doc.new_page()
        y = 64
        for line in (
            f"SYNTHETIC LAB REPORT PAGE {index} — TEST FIXTURE, NOT REAL DATA",
            "Patient Name: B1b Synthetic Patient",
            "Hemoglobin 13.9 g/dL 13.0 - 17.0",
            "HbA1c 5.6 % 4.0 - 6.0",
            "Fasting Blood Sugar (FBS) 99 mg/dL 70 - 100",
        ):
            page.insert_text((40, y), line, fontsize=10, fontname="cour")
            y += 18
    data = doc.tobytes()
    doc.close()
    return data


def _make_encrypted_pdf(password: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((56, 72), "SYNTHETIC ENCRYPTED REPORT — TEST FIXTURE", fontsize=10)
    page.insert_text((56, 92), "Hemoglobin 14.2 g/dL", fontsize=10)
    data = doc.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="synthetic-owner-pw",
        user_pw=password,
    )
    doc.close()
    return data


def _make_png(color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    image = Image.new("RGB", (32, 24), color=color)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _make_synthetic_dicom(
    *,
    study_uid: str,
    series_uid: str,
    instance_number: int = 1,
    slice_z: float = 0.0,
    rows: int = 32,
    cols: int = 32,
    fill_value: int = 400,
) -> bytes:
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = MRImageStorage
    sop = generate_uid()
    file_meta.MediaStorageSOPInstanceUID = sop
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    file_meta.ImplementationClassUID = generate_uid()

    ds = FileDataset(None, {}, file_meta=file_meta, preamble=b"\0" * 128)
    ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
    ds.SOPInstanceUID = sop
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.PatientName = "SYNTHETIC^B1B"
    ds.StudyDate = "20260101"
    ds.StudyDescription = "SYNTHETIC MR BRAIN"
    ds.SeriesDescription = "SYNTHETIC AXIAL T2"
    ds.SeriesNumber = 1
    ds.InstanceNumber = instance_number
    ds.Modality = "MR"
    ds.BodyPartExamined = "BRAIN"
    ds.InstitutionName = "Synthetic Imaging Center"
    ds.ImagePositionPatient = [0.0, 0.0, float(slice_z)]
    ds.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
    ds.PixelSpacing = [0.5, 0.5]
    ds.SliceThickness = 4.0
    ds.Rows = rows
    ds.Columns = cols
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 1
    ds.RescaleSlope = 1.0
    ds.RescaleIntercept = 0.0
    ds.WindowCenter = 400
    ds.WindowWidth = 800
    arr = np.full((rows, cols), fill_value, dtype=np.int16)
    arr[0:4, 0:4] = fill_value + 250
    ds.PixelData = arr.tobytes()
    buf = io.BytesIO()
    pydicom.dcmwrite(buf, ds, enforce_file_format=True)
    return buf.getvalue()


def _make_dicom_zip(slices: int = 3) -> bytes:
    study_uid = generate_uid()
    series_uid = generate_uid()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for index in range(1, slices + 1):
            zf.writestr(
                f"CD_EXPORT/IM{index:05d}",
                _make_synthetic_dicom(
                    study_uid=study_uid,
                    series_uid=series_uid,
                    instance_number=index,
                    slice_z=(index - 1) * 5.0,
                    fill_value=300 + index * 50,
                ),
            )
    return buf.getvalue()


def _insert_unverified_biomarker(
    settings: Settings, member_id: str, document_id: str, key: str = "hba1c"
) -> int:
    now = "2026-01-01T00:00:00+00:00"
    conn = get_connection(settings.db_path)
    try:
        cur = conn.execute(
            "INSERT INTO biomarkers (document_id, member_id, canonical_key,"
            " display_name, raw_name, loinc_code, value_num, unit, ref_low, ref_high,"
            " status, page_num, observed_on, verified, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (document_id, member_id, key, key, key, "4548-4", 5.6, "%", 4.0, 6.0,
             "normal", 1, "2026-01-01", now, now),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 0. A scan uploaded the way the web page does it: start, slices, finish
# ---------------------------------------------------------------------------


def test_a_scan_uploaded_in_steps_is_the_same_on_the_other_device(tmp_path: Path) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)

    def state(settings: Settings) -> dict:
        conn = get_connection(settings.db_path)
        try:
            return canonical_synced_state(conn)
        finally:
            conn.close()

    try:
        a_member = _ok(browser_a.post("/api/members", json={"name": "Asha Sample"}), 201)["id"]
        studies = f"/api/members/{a_member}/dicom/studies"
        study = _ok(browser_a.post(studies, json={}), 201)["document_id"]

        def add_slices(count: int) -> None:
            files = [("files", ("scan.zip", _make_dicom_zip(count), "application/zip"))]
            _ok(browser_a.post(f"{studies}/{study}/instances", files=files))

        add_slices(3)
        _sync_two(ctl_a, ctl_b)  # auto-sync does not wait for the upload to finish
        _ok(browser_a.post(f"{studies}/{study}/finalize", json={}))
        _sync_two(ctl_a, ctl_b)
        assert state(settings_a) == state(settings_b)

        _, b_member = _member_map(browser_a, browser_b)
        _, b_map = _doc_map(browser_a, browser_b, a_member, b_member)
        a_url = f"/api/members/{a_member}/documents/{study}"
        a_doc = _ok(browser_a.get(a_url))["document"]
        b_url = f"/api/members/{b_member}/documents/{b_map[a_doc['sync_uid']]}"
        b_doc = _ok(browser_b.get(b_url))["document"]
        assert (b_doc["status"], b_doc["page_count"]) == ("completed", 3)

        # More slices are added on A while B renames the scan: both must survive.
        _ok(browser_b.patch(b_url, json={"title": "Renamed on B", "notes": "Note from B"}))
        add_slices(2)
        _ok(browser_a.post(f"{studies}/{study}/finalize", json={}))
        _sync_two(ctl_a, ctl_b)
        _sync_two(ctl_b, ctl_a)
        for browser, url in ((browser_a, a_url), (browser_b, b_url)):
            doc = _ok(browser.get(url))["document"]
            assert (doc["title"], doc["notes"]) == ("Renamed on B", "Note from B")
            assert doc["page_count"] == 5
        assert state(settings_a) == state(settings_b)
    finally:
        for client in (browser_a, browser_b):
            client.__exit__(None, None, None)
        for client in (ctl_a, ctl_b):
            client.close()


# ---------------------------------------------------------------------------
# 1. Full two-vault file roundtrip
# ---------------------------------------------------------------------------


def test_two_vault_file_sync_roundtrip(tmp_path: Path) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        member = _ok(
            browser_a.post("/api/members", json={"name": "B1b Synthetic Patient"}),
            201,
        )
        a_member = member["id"]

        pdf_bytes = _make_lab_pdf(pages=2)
        pdf_upload = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("synthetic_labs.pdf", pdf_bytes, "application/pdf")},
            ),
            201,
        )
        a_pdf = pdf_upload["document"]["id"]

        png_bytes = _make_png()
        png_upload = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("synthetic_scan.png", png_bytes, "image/png")},
            ),
            201,
        )
        a_png = png_upload["document"]["id"]

        dicom_upload = _ok(
            browser_a.post(
                f"/api/members/{a_member}/dicom/upload",
                files=[
                    ("files", ("synthetic_mri.zip", _make_dicom_zip(3), "application/zip"))
                ],
                data={"title": "Synthetic MRI Export"},
            ),
            201,
        )
        a_dicom = dicom_upload["document"]["id"]

        _settle(browser_a, a_member, a_pdf)
        _settle(browser_a, a_member, a_png)
        _settle(browser_a, a_member, a_dicom)
        _sync_two(ctl_a, ctl_b)

        _, b_member = _member_map(browser_a, browser_b)
        _, b_map = _doc_map(browser_a, browser_b, a_member, b_member)
        a_pdf_uid = _ok(
            browser_a.get(f"/api/members/{a_member}/documents/{a_pdf}")
        )["document"]["sync_uid"]
        a_png_uid = _ok(
            browser_a.get(f"/api/members/{a_member}/documents/{a_png}")
        )["document"]["sync_uid"]
        a_dicom_uid = _ok(
            browser_a.get(f"/api/members/{a_member}/documents/{a_dicom}")
        )["document"]["sync_uid"]
        b_pdf, b_png, b_dicom = (
            b_map[a_pdf_uid],
            b_map[a_png_uid],
            b_map[a_dicom_uid],
        )

        # Before files arrive: waiting detail and a 404 page.
        for doc_id, total in ((b_pdf, 3), (b_png, 2), (b_dicom, 3)):
            detail = _ok(
                browser_b.get(f"/api/members/{b_member}/documents/{doc_id}")
            )
            files = detail["files"]
            assert files["state"] == "waiting"
            assert files["missing"] == total
            assert files["total"] == total
            if doc_id == b_dicom:
                assert isinstance(files["missing_bytes"], int)
                assert files["missing_bytes"] > 0
            else:
                assert files["missing_bytes"] is None
        assert (
            browser_b.get(
                f"/api/members/{b_member}/documents/{b_pdf}/pages/1"
            ).status_code
            == 404
        )
        before = _ok(ctl_b.get("/sync/files/missing", headers=AUTH))
        assert before["missing_total"] == 8
        assert before["held_back_total"] == 0
        assert len(before["items"]) == 8

        assert transfer(ctl_a, ctl_b) == 8

        # Page PNGs are byte-identical.
        for page_num in (1, 2):
            page_a = browser_a.get(
                f"/api/members/{a_member}/documents/{a_pdf}/pages/{page_num}"
            )
            page_b = browser_b.get(
                f"/api/members/{b_member}/documents/{b_pdf}/pages/{page_num}"
            )
            assert page_a.status_code == 200 and page_b.status_code == 200
            assert page_a.content == page_b.content
        png_page_a = browser_a.get(
            f"/api/members/{a_member}/documents/{a_png}/pages/1"
        )
        png_page_b = browser_b.get(
            f"/api/members/{b_member}/documents/{b_png}/pages/1"
        )
        assert png_page_a.status_code == 200 and png_page_b.status_code == 200
        assert png_page_a.content == png_page_b.content

        # Original report files are byte-identical.
        for a_doc, b_doc, original in (
            (a_pdf, b_pdf, pdf_bytes),
            (a_png, b_png, png_bytes),
        ):
            orig_a = browser_a.get(f"/api/members/{a_member}/documents/{a_doc}/file")
            orig_b = browser_b.get(f"/api/members/{b_member}/documents/{b_doc}/file")
            assert orig_a.status_code == 200 and orig_b.status_code == 200
            assert orig_a.content == original
            assert orig_b.content == original

        # DICOM pixels are byte-identical.
        study_a = _ok(
            browser_a.get(f"/api/members/{a_member}/dicom/studies/{a_dicom}")
        )
        study_b = _ok(
            browser_b.get(f"/api/members/{b_member}/dicom/studies/{b_dicom}")
        )
        insts_a = [inst for s in study_a["series"] for inst in s["instances"]]
        insts_b = [inst for s in study_b["series"] for inst in s["instances"]]
        assert len(insts_a) == 3 and len(insts_b) == 3
        for ia, ib in zip(insts_a, insts_b):
            px_a = browser_a.get(
                f"/api/members/{a_member}/dicom/studies/{a_dicom}"
                f"/instances/{ia['id']}/pixels"
            )
            px_b = browser_b.get(
                f"/api/members/{b_member}/dicom/studies/{b_dicom}"
                f"/instances/{ib['id']}/pixels"
            )
            assert px_a.status_code == 200 and px_b.status_code == 200
            assert px_a.content == px_b.content

        for doc_id in (b_pdf, b_png, b_dicom):
            files = _ok(
                browser_b.get(f"/api/members/{b_member}/documents/{doc_id}")
            )["files"]
            assert files == {
                "state": "complete",
                "missing": 0,
                "total": files["total"],
                "missing_bytes": 0,
            }
            assert files["total"] > 0
        after = _ok(ctl_b.get("/sync/files/missing", headers=AUTH))
        assert after == {
            "items": [],
            "next": None,
            "missing_total": 0,
            "held_back_total": 0,
        }
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 2. Local ids differ and files live only under B's ids
# ---------------------------------------------------------------------------


def test_b_uses_its_own_member_and_document_ids_for_paths(tmp_path: Path) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        a_member = _ok(
            browser_a.post("/api/members", json={"name": "B1b ID Patient"}), 201
        )["id"]
        pdf_upload = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("ids.pdf", _make_lab_pdf(1), "application/pdf")},
            ),
            201,
        )
        a_doc = pdf_upload["document"]["id"]
        _settle(browser_a, a_member, a_doc)
        _sync_two(ctl_a, ctl_b)
        _, b_member = _member_map(browser_a, browser_b)
        a_map, b_map = _doc_map(browser_a, browser_b, a_member, b_member)
        doc_uid = _ok(
            browser_a.get(f"/api/members/{a_member}/documents/{a_doc}")
        )["document"]["sync_uid"]
        b_doc = b_map[doc_uid]
        assert a_member != b_member
        assert a_doc != b_doc
        assert transfer(ctl_a, ctl_b) == 2

        b_dir = Path(settings_b.data_dir) / "files" / b_member
        assert (b_dir / f"{b_doc}_p1.png").is_file()
        assert (b_dir / f"{pdf_upload['document']['file_uuid']}.pdf").is_file()
        assert not (Path(settings_b.data_dir) / "files" / a_member).exists()
        files_b = _regular_files(Path(settings_b.data_dir))
        assert files_b
        assert all(
            (Path(settings_b.data_dir) / "files" / b_member) in p.parents
            for p in files_b
        )
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 3. Resume, duplicate and wrong-offset pieces
# ---------------------------------------------------------------------------


def test_resume_after_new_control_client_and_harmless_duplicates(
    tmp_path: Path,
) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        a_member = _ok(
            browser_a.post("/api/members", json={"name": "B1b Resume Patient"}), 201
        )["id"]
        upload = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("resume.pdf", _make_lab_pdf(1), "application/pdf")},
            ),
            201,
        )
        a_doc = upload["document"]["id"]
        _settle(browser_a, a_member, a_doc)
        _sync_two(ctl_a, ctl_b)
        _, b_member = _member_map(browser_a, browser_b)
        _, b_map = _doc_map(browser_a, browser_b, a_member, b_member)
        doc_uid = _ok(
            browser_a.get(f"/api/members/{a_member}/documents/{a_doc}")
        )["document"]["sync_uid"]
        b_doc = b_map[doc_uid]

        key = f"original:{doc_uid}"
        info = _describe_one(ctl_a, key)
        assert info is not None
        total = int(info["size"])
        sha = info["sha256"]
        half = total // 2
        assert half > 0
        first = ctl_a.get(
            "/sync/files/piece",
            params={"key": key, "offset": 0, "length": half},
            headers=AUTH,
        )
        assert first.status_code == 200
        part_resp = _ok(
            ctl_b.post(
                "/sync/files/piece",
                params={"key": key, "sha256": sha, "total": total, "offset": 0},
                content=first.content,
                headers=AUTH,
            )
        )
        assert part_resp == {"state": "partial", "received": half}
        parts = _parts(settings_b.data_dir)
        assert len(parts) == 1 and parts[0].stat().st_size == half
        part_name = parts[0].name

        duplicate = _ok(
            ctl_b.post(
                "/sync/files/piece",
                params={"key": key, "sha256": sha, "total": total, "offset": 0},
                content=first.content,
                headers=AUTH,
            )
        )
        assert duplicate == {"state": "partial", "received": half}
        wrong_offset = _ok(
            ctl_b.post(
                "/sync/files/piece",
                params={
                    "key": key,
                    "sha256": sha,
                    "total": total,
                    "offset": half + 7,
                },
                content=first.content[:1],
                headers=AUTH,
            )
        )
        assert wrong_offset == {"state": "partial", "received": half}
        parts_after = _parts(settings_b.data_dir)
        assert len(parts_after) == 1
        assert parts_after[0].name == part_name
        assert parts_after[0].stat().st_size == half

        ctl_b2 = _control(settings_b)
        remainder = ctl_a.get(
            "/sync/files/piece",
            params={"key": key, "offset": half, "length": total - half},
            headers=AUTH,
        )
        assert remainder.status_code == 200
        complete = _ok(
            ctl_b2.post(
                "/sync/files/piece",
                params={"key": key, "sha256": sha, "total": total, "offset": half},
                content=remainder.content,
                headers=AUTH,
            )
        )
        assert complete == {"state": "complete", "received": total}
        assert not _parts(settings_b.data_dir)
        assert transfer(ctl_a, ctl_b2) == 1
        original_b = browser_b.get(
            f"/api/members/{b_member}/documents/{b_doc}/file"
        )
        assert original_b.status_code == 200
        assert hashlib.sha256(original_b.content).hexdigest() == sha
        # Duplicate after completion is still harmless.
        again = _ok(
            ctl_b2.post(
                "/sync/files/piece",
                params={"key": key, "sha256": sha, "total": total, "offset": 0},
                content=first.content,
                headers=AUTH,
            )
        )
        assert again["state"] == "complete"
        assert hashlib.sha256(
            Path(
                settings_b.data_dir,
                "files",
                b_member,
                f"{_ok(browser_b.get(f'/api/members/{b_member}/documents/{b_doc}'))['document']['file_uuid']}.pdf",
            ).read_bytes()
        ).hexdigest() == sha
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 4. Validation and corrupted bytes
# ---------------------------------------------------------------------------


def test_receive_piece_rejects_bad_metadata_and_corrupted_bytes(
    tmp_path: Path,
) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        a_member = _ok(
            browser_a.post("/api/members", json={"name": "B1b Reject Patient"}), 201
        )["id"]
        pdf_bytes = _make_lab_pdf(1)
        pdf_upload = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("reject.pdf", pdf_bytes, "application/pdf")},
            ),
            201,
        )
        a_pdf = pdf_upload["document"]["id"]
        a_png = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("reject.png", _make_png(), "image/png")},
            ),
            201,
        )["document"]["id"]
        a_dicom = _ok(
            browser_a.post(
                f"/api/members/{a_member}/dicom/upload",
                files=[
                    ("files", ("reject.zip", _make_dicom_zip(1), "application/zip"))
                ],
            ),
            201,
        )["document"]["id"]
        _settle(browser_a, a_member, a_pdf)
        _settle(browser_a, a_member, a_png)
        _settle(browser_a, a_member, a_dicom)
        _sync_two(ctl_a, ctl_b)
        _, b_member = _member_map(browser_a, browser_b)
        a_map, _ = _doc_map(browser_a, browser_b, a_member, b_member)
        doc_uids = {}
        for doc_id in (a_pdf, a_png, a_dicom):
            doc_uids[doc_id] = _ok(
                browser_a.get(f"/api/members/{a_member}/documents/{doc_id}")
            )["document"]["sync_uid"]
        pdf_original = f"original:{doc_uids[a_pdf]}"
        page_key = next(
            item["key"]
            for item in _all_missing(ctl_b)
            if item["key"].startswith("page:")
            and item["document_sync_uid"] == doc_uids[a_pdf]
        )
        dicom_key = next(
            item["key"]
            for item in _all_missing(ctl_b)
            if item["key"].startswith("dicom:")
        )
        page_info = _describe_one(ctl_a, page_key)
        dicom_info = _describe_one(ctl_a, dicom_key)
        pdf_info = _describe_one(ctl_a, pdf_original)
        assert page_info and dicom_info and pdf_info

        def post_piece(key, sha, total, offset, data):
            return _ok(
                ctl_b.post(
                    "/sync/files/piece",
                    params={"key": key, "sha256": sha, "total": total, "offset": offset},
                    content=data,
                    headers=AUTH,
                )
            )

        # Wrong declared sha (row has a different sha256).
        wrong_sha = "0" * 64
        if wrong_sha == pdf_info["sha256"]:
            wrong_sha = "1" * 64
        assert post_piece(pdf_original, wrong_sha, pdf_info["size"], 0, b"x") == {
            "state": "rejected",
            "received": 0,
        }
        # Oversize total for a page and an original.
        assert post_piece(
            page_key,
            page_info["sha256"],
            file_sync.PAGE_MAX_BYTES + 1,
            0,
            b"x",
        ) == {"state": "rejected", "received": 0}
        assert post_piece(
            pdf_original,
            pdf_info["sha256"],
            MAX_UPLOAD_BYTES + 1,
            0,
            b"x",
        ) == {"state": "rejected", "received": 0}
        # Wrong total against a scan row's file_size.
        assert post_piece(
            dicom_key, dicom_info["sha256"], dicom_info["size"] + 1, 0, b"x"
        ) == {"state": "rejected", "received": 0}
        # Piece past the end and empty piece.
        assert post_piece(page_key, page_info["sha256"], 5, 0, b"123456") == {
            "state": "rejected",
            "received": 0,
        }
        assert post_piece(page_key, page_info["sha256"], 100, 0, b"") == {
            "state": "rejected",
            "received": 0,
        }
        assert not _parts(settings_b.data_dir)
        assert not _regular_files(settings_b.data_dir)

        # Corrupted bytes fail the whole-file hash and leave no part file.
        corrupted = bytes([pdf_bytes[0] ^ 0xFF]) + pdf_bytes[1:]
        assert post_piece(
            pdf_original,
            pdf_info["sha256"],
            len(corrupted),
            0,
            corrupted,
        ) == {"state": "rejected", "received": 0}
        assert not _parts(settings_b.data_dir)
        assert not _regular_files(settings_b.data_dir)
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 5. Delete wins (local HTTP route, remote hard_delete, and the replace race)
# ---------------------------------------------------------------------------


def _partial_for_doc(
    ctl_a: TestClient, ctl_b: TestClient, doc_uid: str
) -> tuple[str, str, int, bytes, int]:
    key = next(
        item["key"]
        for item in _all_missing(ctl_b)
        if item["key"] == f"original:{doc_uid}"
    )
    info = _describe_one(ctl_a, key)
    assert info is not None
    total = int(info["size"])
    sha = info["sha256"]
    half = total // 2
    first = ctl_a.get(
        "/sync/files/piece",
        params={"key": key, "offset": 0, "length": half},
        headers=AUTH,
    )
    assert first.status_code == 200
    body = _ok(
        ctl_b.post(
            "/sync/files/piece",
            params={"key": key, "sha256": sha, "total": total, "offset": 0},
            content=first.content,
            headers=AUTH,
        )
    )
    assert body == {"state": "partial", "received": half}
    return key, sha, total, first.content, half


def test_delete_wins_local_remote_and_race(tmp_path: Path, monkeypatch) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        a_member = _ok(
            browser_a.post("/api/members", json={"name": "B1b Delete Patient"}), 201
        )["id"]
        doc_ids: list[str] = []
        for index, color in enumerate(((10, 20, 30), (40, 50, 60), (70, 80, 90))):
            if index == 0:
                payload = _make_lab_pdf(1)
                filename, mime = "delete1.pdf", "application/pdf"
            else:
                payload = _make_png(color)
                filename, mime = f"delete{index}.png", "image/png"
            upload = _ok(
                browser_a.post(
                    f"/api/members/{a_member}/documents",
                    files={"file": (filename, payload, mime)},
                ),
                201,
            )
            doc_id = upload["document"]["id"]
            _settle(browser_a, a_member, doc_id)
            doc_ids.append(doc_id)
        _sync_two(ctl_a, ctl_b)
        _, b_member = _member_map(browser_a, browser_b)
        _, b_map = _doc_map(browser_a, browser_b, a_member, b_member)
        b_docs: list[str] = []
        uids: list[str] = []
        for doc_id in doc_ids:
            uid = _ok(
                browser_a.get(f"/api/members/{a_member}/documents/{doc_id}")
            )["document"]["sync_uid"]
            uids.append(uid)
            b_docs.append(b_map[uid])

        # (a) delete via B's HTTP route mid-transfer
        key1, sha1, total1, first1, half1 = _partial_for_doc(ctl_a, ctl_b, uids[0])
        deleted_b = browser_b.delete(
            f"/api/members/{b_member}/documents/{b_docs[0]}"
        )
        assert deleted_b.status_code == 200
        rest1 = ctl_a.get(
            "/sync/files/piece",
            params={"key": key1, "offset": half1, "length": total1 - half1},
            headers=AUTH,
        )
        assert rest1.status_code == 200
        assert _ok(
            ctl_b.post(
                "/sync/files/piece",
                params={
                    "key": key1,
                    "sha256": sha1,
                    "total": total1,
                    "offset": half1,
                },
                content=rest1.content,
                headers=AUTH,
            )
        ) == {"state": "not_wanted", "received": 0}
        assert not _parts(settings_b.data_dir)
        assert (
            Path(settings_b.data_dir) / "files" / b_member / f"{uids[0]}_p1.png"
        ).exists() is False

        # (b) delete on A, replicate the hard_delete to B mid-transfer
        key2, sha2, total2, first2, half2 = _partial_for_doc(ctl_a, ctl_b, uids[1])
        deleted_a = browser_a.delete(
            f"/api/members/{a_member}/documents/{doc_ids[1]}"
        )
        assert deleted_a.status_code == 200
        result = _apply(ctl_b, _pull_all(ctl_a))
        assert result["rejected"] == 0, result
        assert (
            browser_b.get(f"/api/members/{b_member}/documents/{b_docs[1]}").status_code
            == 404
        )
        rest2 = ctl_a.get(
            "/sync/files/piece",
            params={"key": key2, "offset": half2, "length": total2 - half2},
            headers=AUTH,
        )
        # A deleted its own file too, so rebuild the remainder from the missing
        # test data: ask A's control for the key now returns 404.
        assert rest2.status_code == 404
        assert _ok(
            ctl_b.post(
                "/sync/files/piece",
                params={
                    "key": key2,
                    "sha256": sha2,
                    "total": total2,
                    "offset": half2,
                },
                content=b"x",
                headers=AUTH,
            )
        ) == {"state": "not_wanted", "received": 0}
        assert not _parts(settings_b.data_dir)

        # (c) race: the row vanishes between os.replace and the re-check.
        key3 = f"original:{uids[2]}"
        info3 = _describe_one(ctl_a, key3)
        assert info3 is not None
        all_bytes = ctl_a.get(
            "/sync/files/piece",
            params={"key": key3, "offset": 0, "length": int(info3["size"])},
            headers=AUTH,
        )
        assert all_bytes.status_code == 200
        original_replace = __import__("os").replace

        def disappearing_replace(src, dst):
            original_replace(src, dst)
            conn = get_connection(settings_b.db_path)
            try:
                conn.execute("DELETE FROM documents WHERE id = ?", (b_docs[2],))
                conn.commit()
            finally:
                conn.close()

        monkeypatch.setattr(file_sync.os, "replace", disappearing_replace)
        try:
            body = _ok(
                ctl_b.post(
                    "/sync/files/piece",
                    params={
                        "key": key3,
                        "sha256": info3["sha256"],
                        "total": info3["size"],
                        "offset": 0,
                    },
                    content=all_bytes.content,
                    headers=AUTH,
                )
            )
        finally:
            monkeypatch.setattr(file_sync.os, "replace", original_replace)
        assert body == {"state": "not_wanted", "received": 0}
        assert not _parts(settings_b.data_dir)
        doc3_files = [
            p
            for p in _regular_files(settings_b.data_dir)
            if p.name.startswith(b_docs[2]) or p.name.startswith(uids[2])
        ]
        assert doc3_files == []
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 6. Hostile rows, symlink at canonical path, bad keys
# ---------------------------------------------------------------------------


def test_hostile_rows_symlinks_and_bad_keys_are_refused(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-hostile", logos_mode=True)
    ctl = _control(settings)
    browser = _browser(settings)
    conn = get_connection(settings.db_path)
    try:
        m1 = _ok(browser.post("/api/members", json={"name": "Hostile Owner"}), 201)["id"]
        m2 = _ok(browser.post("/api/members", json={"name": "Victim Owner"}), 201)["id"]
        victim_upload = _ok(
            browser.post(
                f"/api/members/{m2}/documents",
                files={"file": ("victim.png", _make_png((1, 2, 3)), "image/png")},
            ),
            201,
        )
        victim_doc = victim_upload["document"]["id"]
        now = "2026-01-01T00:00:00+00:00"
        doc_id = uuid.uuid4().hex
        doc_uid = generate_uuid7()
        page_uid = generate_uuid7()
        hostile_relpath = f"files/{m2}/{victim_doc}_p1.png"
        conn.execute(
            "INSERT INTO documents (sync_uid, id, member_id, kind, modality, title,"
            " original_filename, mime_type, file_uuid, page_count, status,"
            " is_demo, created_at, updated_at)"
            " VALUES (?, ?, ?, 'scan', 'image', 'Hostile Synthetic', 'hostile.png',"
            " 'image/png', ?, 1, 'completed', 0, ?, ?)",
            (doc_uid, doc_id, m1, uuid.uuid4().hex, now, now),
        )
        conn.execute(
            "INSERT INTO document_pages (sync_uid, document_id, page_num,"
            " image_relpath, extracted_text) VALUES (?, ?, 1, ?, '')",
            (page_uid, doc_id, hostile_relpath),
        )
        conn.commit()

        page_key = f"page:{page_uid}"
        # Never served.
        assert (
            browser.get(f"/api/members/{m1}/documents/{doc_id}/pages/1").status_code
            == 404
        )
        # Never described/served by the file-sync surface.
        assert _describe_one(ctl, page_key) is None
        assert (
            ctl.get(
                "/sync/files/piece",
                params={"key": page_key, "offset": 0, "length": 8},
                headers=AUTH,
            ).status_code
            == 404
        )
        assert (
            read_piece(conn, Path(settings.data_dir), page_key, 0, 8) is None
        )
        # Never used by extraction / re-extract.
        assert (
            page_image_path(
                Path(settings.data_dir), m1, doc_id, 1, hostile_relpath
            )
            is None
        )
        reextract = browser.post(
            f"/api/members/{m1}/documents/{doc_id}/reextract"
        )
        assert reextract.status_code == 400, reextract.text
        assert reextract.json()["detail"] == FILES_MISSING_MESSAGE
        detail = _ok(browser.get(f"/api/members/{m1}/documents/{doc_id}"))
        assert detail["pages"][0]["has_image"] is False
        missing = list_missing_files(conn, Path(settings.data_dir), None, 500)
        assert page_key in {item["key"] for item in missing["items"]}

        # A symlink at the canonical local path is refused, too.
        member_dir = ensure_member_files_dir(Path(settings.data_dir), m1)
        canonical = member_dir / f"{doc_id}_p1.png"
        victim_path = Path(settings.data_dir) / hostile_relpath
        canonical.symlink_to(victim_path)
        assert (
            page_image_path(
                Path(settings.data_dir), m1, doc_id, 1, hostile_relpath
            )
            is None
        )
        assert (
            browser.get(f"/api/members/{m1}/documents/{doc_id}/pages/1").status_code
            == 404
        )
        assert _describe_one(ctl, page_key) is None
        missing_links = list_missing_files(conn, Path(settings.data_dir), None, 500)
        assert page_key in {item["key"] for item in missing_links["items"]}

        # Bad keys are ignored everywhere.
        bad_keys = [
            "nope",
            "page:not-a-uuid",
            "original:",
            f"dicom:{generate_uuid7()}",
            "page:" + "z" * 36,
        ]
        assert (
            _ok(
                ctl.post(
                    "/sync/files/describe",
                    json={"keys": bad_keys},
                    headers=AUTH,
                )
            )["files"]
            == []
        )
        assert describe_files(conn, Path(settings.data_dir), bad_keys) == []
        assert (
            ctl.get(
                "/sync/files/piece",
                params={"key": "not-a-key", "offset": 0, "length": 5},
                headers=AUTH,
            ).status_code
            == 404
        )
        assert receive_piece(
            conn,
            Path(settings.data_dir),
            "not-a-key",
            "0" * 64,
            5,
            0,
            b"hello",
        ) == {"state": "not_wanted", "received": 0}
        assert not _parts(settings.data_dir)
    finally:
        conn.close()
        browser.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 7. Demo family stays local
# ---------------------------------------------------------------------------


def test_demo_family_has_no_keys_and_is_not_served(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-demo", logos_mode=True)
    reset_demo_family(settings.db_path, Path(settings.data_dir))
    conn = get_connection(settings.db_path)
    ctl = _control(settings)
    try:
        doc = conn.execute(
            "SELECT id, member_id FROM documents WHERE is_demo = 1 ORDER BY id LIMIT 1"
        ).fetchone()
        assert doc is not None
        doc_uid = generate_uuid7()
        page_uid = generate_uuid7()
        conn.execute(
            "UPDATE documents SET sync_uid = ? WHERE id = ?", (doc_uid, doc["id"])
        )
        conn.execute(
            "UPDATE document_pages SET sync_uid = ? WHERE document_id = ? AND page_num = 1",
            (page_uid, doc["id"]),
        )
        conn.commit()
        assert list_missing_files(conn, Path(settings.data_dir), None, 500) == {
            "items": [],
            "next": None,
            "missing_total": 0,
            "held_back_total": 0,
        }
        keys = [f"original:{doc_uid}", f"page:{page_uid}"]
        assert describe_files(conn, Path(settings.data_dir), keys) == []
        assert (
            _ok(
                ctl.post("/sync/files/describe", json={"keys": keys}, headers=AUTH)
            )["files"]
            == []
        )
        for key in keys:
            assert (
                ctl.get(
                    "/sync/files/piece",
                    params={"key": key, "offset": 0, "length": 8},
                    headers=AUTH,
                ).status_code
                == 404
            )
            assert read_piece(conn, Path(settings.data_dir), key, 0, 8) is None
        assert any(p.stat().st_size > 0 for p in _regular_files(settings.data_dir))
        assert receive_piece(
            conn,
            Path(settings.data_dir),
            f"original:{doc_uid}",
            hashlib.sha256(b"demo").hexdigest(),
            4,
            0,
            b"demo",
        ) == {"state": "not_wanted", "received": 0}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 8. Held-back DICOM study and approval route
# ---------------------------------------------------------------------------


def test_held_back_dicom_study_requires_local_approval(
    tmp_path: Path, monkeypatch
) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        a_member = _ok(
            browser_a.post("/api/members", json={"name": "B1b Held Patient"}), 201
        )["id"]
        a_dicom = _ok(
            browser_a.post(
                f"/api/members/{a_member}/dicom/upload",
                files=[
                    ("files", ("held.zip", _make_dicom_zip(3), "application/zip"))
                ],
            ),
            201,
        )["document"]["id"]
        _settle(browser_a, a_member, a_dicom)
        _sync_two(ctl_a, ctl_b)
        _, b_member = _member_map(browser_a, browser_b)
        a_map, b_map = _doc_map(browser_a, browser_b, a_member, b_member)
        a_uid = _ok(
            browser_a.get(f"/api/members/{a_member}/documents/{a_dicom}")
        )["document"]["sync_uid"]
        b_dicom = b_map[a_uid]
        study = _ok(
            browser_b.get(f"/api/members/{b_member}/dicom/studies/{b_dicom}")
        )
        expected_bytes = sum(
            int(inst["file_size"])
            for s in study["series"]
            for inst in s["instances"]
        )
        assert expected_bytes > 0

        monkeypatch.setattr(file_sync, "AUTO_FETCH_MAX_BYTES", 1)
        detail = _ok(
            browser_b.get(f"/api/members/{b_member}/documents/{b_dicom}")
        )
        assert detail["files"] == {
            "state": "held_back",
            "missing": 3,
            "total": 3,
            "missing_bytes": expected_bytes,
        }
        listing = _ok(ctl_b.get("/sync/files/missing", headers=AUTH))
        assert listing["items"] == []
        assert listing["missing_total"] == 3
        assert listing["held_back_total"] == 3

        other = _ok(
            browser_b.post("/api/members", json={"name": "Other Synthetic"}), 201
        )["id"]
        assert (
            browser_b.post(
                f"/api/members/{other}/documents/{b_dicom}/files/download"
            ).status_code
            == 404
        )
        approval = _ok(
            browser_b.post(
                f"/api/members/{b_member}/documents/{b_dicom}/files/download"
            )
        )
        assert approval == {
            "state": "waiting",
            "missing": 3,
            "total": 3,
            "missing_bytes": expected_bytes,
        }
        released = _ok(ctl_b.get("/sync/files/missing", headers=AUTH))
        assert len(released["items"]) == 3
        assert released["missing_total"] == 3
        assert released["held_back_total"] == 0
        assert transfer(ctl_a, ctl_b) == 3
        done = _ok(
            browser_b.get(f"/api/members/{b_member}/documents/{b_dicom}")
        )["files"]
        assert done["state"] == "complete"
        assert done["missing"] == 0
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 9. Legacy local stored path differing from canonical
# ---------------------------------------------------------------------------


def test_legacy_local_stored_path_opens_and_is_not_missing(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-legacy", logos_mode=True)
    ctl = _control(settings)
    browser = _browser(settings)
    conn = get_connection(settings.db_path)
    try:
        member_id = _ok(
            browser.post("/api/members", json={"name": "Legacy Synthetic"}), 201
        )["id"]
        upload = _ok(
            browser.post(
                f"/api/members/{member_id}/documents",
                files={"file": ("legacy.pdf", _make_lab_pdf(1), "application/pdf")},
            ),
            201,
        )
        doc_id = upload["document"]["id"]
        canonical_page = (
            Path(settings.data_dir) / "files" / member_id / f"{doc_id}_p1.png"
        )
        legacy_page = (
            Path(settings.data_dir) / "files" / member_id / "legacy_page.png"
        )
        page_bytes = canonical_page.read_bytes()
        canonical_page.rename(legacy_page)
        conn.execute(
            "UPDATE document_pages SET image_relpath = ?"
            " WHERE document_id = ? AND page_num = 1",
            (f"files/{member_id}/legacy_page.png", doc_id),
        )
        conn.commit()

        page = browser.get(f"/api/members/{member_id}/documents/{doc_id}/pages/1")
        assert page.status_code == 200
        assert page.content == page_bytes
        detail = _ok(browser.get(f"/api/members/{member_id}/documents/{doc_id}"))
        assert detail["pages"][0]["has_image"] is True
        assert detail["files"]["missing"] == 0
        assert detail["files"]["state"] == "complete"
        listing = _ok(ctl.get("/sync/files/missing", headers=AUTH))
        assert listing["missing_total"] == 0

        # DICOM legacy relpath differs from canonical too.
        dicom_upload = _ok(
            browser.post(
                f"/api/members/{member_id}/dicom/upload",
                files=[
                    ("files", ("legacy.zip", _make_dicom_zip(1), "application/zip"))
                ],
            ),
            201,
        )
        dicom_doc = dicom_upload["document"]["id"]
        series_id = dicom_upload["series"][0]["id"]
        inst_id = dicom_upload["series"][0]["instances"][0]["id"]
        canonical_dcm = (
            Path(settings.data_dir)
            / "files"
            / member_id
            / "dicom"
            / dicom_doc
            / series_id
            / f"{inst_id}.dcm"
        )
        legacy_dcm = (
            Path(settings.data_dir) / "files" / member_id / "legacy_instance.dcm"
        )
        canonical_dcm.rename(legacy_dcm)
        conn.execute(
            "UPDATE dicom_instances SET relpath = ? WHERE id = ?",
            (f"files/{member_id}/legacy_instance.dcm", inst_id),
        )
        conn.commit()
        px = browser.get(
            f"/api/members/{member_id}/dicom/studies/{dicom_doc}"
            f"/instances/{inst_id}/pixels"
        )
        assert px.status_code == 200
        thumb = browser.get(
            f"/api/members/{member_id}/dicom/studies/{dicom_doc}"
            f"/series/{series_id}/thumbnail"
        )
        assert thumb.status_code == 200
        assert (
            dicom_instance_path(
                Path(settings.data_dir),
                member_id,
                dicom_doc,
                series_id,
                inst_id,
                f"files/{member_id}/legacy_instance.dcm",
            )
            is not None
        )
        assert _ok(ctl.get("/sync/files/missing", headers=AUTH))["missing_total"] == 0
    finally:
        conn.close()
        browser.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 10. No free space
# ---------------------------------------------------------------------------


def test_no_free_space_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    settings = _live_vault(tmp_path, "vault-nospace", logos_mode=True)
    browser = _browser(settings)
    conn = get_connection(settings.db_path)
    try:
        member_id = _ok(
            browser.post("/api/members", json={"name": "No Space Synthetic"}), 201
        )["id"]
        png_bytes = _make_png((9, 8, 7))
        upload = _ok(
            browser.post(
                f"/api/members/{member_id}/documents",
                files={"file": ("space.png", png_bytes, "image/png")},
            ),
            201,
        )
        doc_id = upload["document"]["id"]
        page_row = conn.execute(
            "SELECT sync_uid FROM document_pages WHERE document_id = ? AND page_num = 1",
            (doc_id,),
        ).fetchone()
        page_uid = page_row["sync_uid"]
        canonical = (
            Path(settings.data_dir) / "files" / member_id / f"{doc_id}_p1.png"
        )
        canonical.unlink()
        key = f"page:{page_uid}"
        monkeypatch.setattr(
            file_sync.shutil,
            "disk_usage",
            lambda _path: SimpleNamespace(total=1, used=1, free=0),
        )
        result = receive_piece(
            conn,
            Path(settings.data_dir),
            key,
            hashlib.sha256(png_bytes).hexdigest(),
            len(png_bytes),
            0,
            png_bytes,
        )
        assert result == {"state": "no_space", "received": 0}
        assert not canonical.exists()
        assert not _parts(settings.data_dir)
        assert not (Path(settings.data_dir) / "tmp" / "incoming").exists()
    finally:
        conn.close()
        browser.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 11. Re-extract and unlock on B without files
# ---------------------------------------------------------------------------


def test_reextract_and_unlock_without_files_are_400_and_keep_biomarkers(
    tmp_path: Path,
) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        a_member = _ok(
            browser_a.post("/api/members", json={"name": "B1b Missing Files"}), 201
        )["id"]
        a_pdf = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("lowtext.pdf", _make_lab_pdf(1), "application/pdf")},
            ),
            201,
        )["document"]["id"]
        a_png = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("scan.png", _make_png((5, 6, 7)), "image/png")},
            ),
            201,
        )["document"]["id"]
        a_enc = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={
                    "file": (
                        "locked.pdf",
                        _make_encrypted_pdf(ENCRYPTED_PASSWORD),
                        "application/pdf",
                    )
                },
            ),
            201,
        )["document"]["id"]
        _settle(browser_a, a_member, a_pdf)
        _settle(browser_a, a_member, a_png)
        _settle(browser_a, a_member, a_enc)
        _sync_two(ctl_a, ctl_b)
        _, b_member = _member_map(browser_a, browser_b)
        _, b_map = _doc_map(browser_a, browser_b, a_member, b_member)
        uids = {}
        for label, doc_id in (("pdf", a_pdf), ("png", a_png), ("enc", a_enc)):
            uids[label] = _ok(
                browser_a.get(f"/api/members/{a_member}/documents/{doc_id}")
            )["document"]["sync_uid"]
        b_pdf, b_png, b_enc = (
            b_map[uids["pdf"]],
            b_map[uids["png"]],
            b_map[uids["enc"]],
        )

        marker_pdf = _insert_unverified_biomarker(
            settings_b, b_member, b_pdf, "marker_pdf"
        )
        marker_png = _insert_unverified_biomarker(
            settings_b, b_member, b_png, "marker_png"
        )
        marker_enc = _insert_unverified_biomarker(
            settings_b, b_member, b_enc, "marker_enc"
        )
        # Force the PDF into low-text mode on B without files.
        conn_b = get_connection(settings_b.db_path)
        try:
            conn_b.execute(
                "UPDATE document_pages SET extracted_text = '' WHERE document_id = ?",
                (b_pdf,),
            )
            conn_b.commit()
        finally:
            conn_b.close()

        for doc_id in (b_pdf, b_png):
            resp = browser_b.post(
                f"/api/members/{b_member}/documents/{doc_id}/reextract"
            )
            assert resp.status_code == 400, resp.text
            assert resp.json()["detail"] == FILES_MISSING_MESSAGE

        unlock = browser_b.post(
            f"/api/members/{b_member}/documents/{b_enc}/unlock",
            json={"password": ENCRYPTED_PASSWORD},
        )
        assert unlock.status_code == 400, unlock.text
        assert unlock.json()["detail"] == FILES_MISSING_MESSAGE
        enc_detail = _ok(
            browser_b.get(f"/api/members/{b_member}/documents/{b_enc}")
        )
        assert enc_detail["document"]["status"] == "password_required"

        conn_b = get_connection(settings_b.db_path)
        try:
            remaining = {
                int(row[0])
                for row in conn_b.execute(
                    "SELECT id FROM biomarkers WHERE id IN (?, ?, ?)",
                    (marker_pdf, marker_png, marker_enc),
                ).fetchall()
            }
        finally:
            conn_b.close()
        assert remaining == {marker_pdf, marker_png, marker_enc}
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 12. sweep_incoming
# ---------------------------------------------------------------------------


def test_sweep_incoming_removes_stale_and_keeps_live_parts(tmp_path: Path) -> None:
    settings = _live_vault(tmp_path, "vault-sweep", logos_mode=True)
    browser = _browser(settings)
    conn = get_connection(settings.db_path)
    try:
        member_id = _ok(
            browser.post("/api/members", json={"name": "Sweep Synthetic"}), 201
        )["id"]
        png_bytes = _make_png((11, 22, 33))
        upload = _ok(
            browser.post(
                f"/api/members/{member_id}/documents",
                files={"file": ("sweep.png", png_bytes, "image/png")},
            ),
            201,
        )
        doc_id = upload["document"]["id"]
        page_uid = conn.execute(
            "SELECT sync_uid FROM document_pages WHERE document_id = ? AND page_num = 1",
            (doc_id,),
        ).fetchone()["sync_uid"]
        canonical = (
            Path(settings.data_dir) / "files" / member_id / f"{doc_id}_p1.png"
        )
        canonical.unlink()
        key = f"page:{page_uid}"
        sha = hashlib.sha256(png_bytes).hexdigest()
        total = len(png_bytes)
        half = total // 2
        result = receive_piece(
            conn, Path(settings.data_dir), key, sha, total, 0, png_bytes[:half]
        )
        assert result == {"state": "partial", "received": half}
        live_part = _parts(settings.data_dir)
        assert len(live_part) == 1
        live_path = live_part[0]

        incoming = Path(settings.data_dir) / "tmp" / "incoming"
        stale_hash = hashlib.sha256(f"page:{generate_uuid7()}".encode()).hexdigest()
        stale = incoming / f"{stale_hash}.{sha}.{total}.part"
        stale.write_bytes(b"stale")

        removed = sweep_incoming(conn, Path(settings.data_dir))
        assert removed >= 1
        assert not stale.exists()
        assert live_path.exists()
        assert live_path.stat().st_size == half
        assert _parts(settings.data_dir) == [live_path]

        # Refuse to follow a symlinked incoming directory.
        other_dir = tmp_path / "symlink-vault"
        init_vault(other_dir)
        init_db(other_dir / "kindesk.db")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        victim = elsewhere / "keep.part"
        victim.write_bytes(b"keep")
        (other_dir / "tmp" / "incoming").symlink_to(elsewhere)
        conn2 = get_connection(other_dir / "kindesk.db")
        try:
            with pytest.raises(RuntimeError):
                sweep_incoming(conn2, other_dir)
        finally:
            conn2.close()
        assert victim.read_bytes() == b"keep"
    finally:
        conn.close()
        browser.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 13. Missing-file paging
# ---------------------------------------------------------------------------


def test_missing_paging_returns_every_file_exactly_once(tmp_path: Path) -> None:
    settings_a = _live_vault(tmp_path, "vault-a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "vault-b", logos_mode=True)
    ctl_a, ctl_b = _control(settings_a), _control(settings_b)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        a_member = _ok(
            browser_a.post("/api/members", json={"name": "B1b Paging Patient"}), 201
        )["id"]
        a_pdf = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("paging.pdf", _make_lab_pdf(2), "application/pdf")},
            ),
            201,
        )["document"]["id"]
        a_png = _ok(
            browser_a.post(
                f"/api/members/{a_member}/documents",
                files={"file": ("paging.png", _make_png((3, 4, 5)), "image/png")},
            ),
            201,
        )["document"]["id"]
        a_dicom = _ok(
            browser_a.post(
                f"/api/members/{a_member}/dicom/upload",
                files=[
                    ("files", ("paging.zip", _make_dicom_zip(3), "application/zip"))
                ],
            ),
            201,
        )["document"]["id"]
        _settle(browser_a, a_member, a_pdf)
        _settle(browser_a, a_member, a_png)
        _settle(browser_a, a_member, a_dicom)
        _sync_two(ctl_a, ctl_b)

        all_items = _all_missing(ctl_b, limit=500)
        expected = [item["key"] for item in all_items]
        assert len(expected) == 8 and len(set(expected)) == 8
        seen: list[str] = []
        after = ""
        first_page: list[str] = []
        while True:
            params: dict = {"limit": 2}
            if after:
                params["after"] = after
            body = _ok(ctl_b.get("/sync/files/missing", params=params, headers=AUTH))
            assert body["missing_total"] == 8
            assert body["held_back_total"] == 0
            assert len(body["items"]) <= 2
            page_keys = [item["key"] for item in body["items"]]
            if not seen:
                first_page = page_keys
            seen.extend(page_keys)
            if not body["next"]:
                break
            after = body["next"]
        assert len(seen) == 8
        assert len(set(seen)) == 8
        assert set(seen) == set(expected)
        kinds = [key.split(":", 1)[0] for key in seen]
        first_dicom = next(
            (i for i, kind in enumerate(kinds) if kind == "dicom"), len(kinds)
        )
        assert all(kind != "dicom" for kind in kinds[:first_dicom])
        assert all(kind == "dicom" for kind in kinds[first_dicom:])
        doc_uids = {
            item["document_sync_uid"]
            for item in all_items
            if item["key"].startswith(("original:", "page:"))
        }
        for doc_uid in doc_uids:
            doc_keys = [
                item["key"]
                for item in all_items
                if item["document_sync_uid"] == doc_uid
                and item["key"].startswith(("original:", "page:"))
            ]
            originals = [i for i, key in enumerate(doc_keys) if key.startswith("original:")]
            pages = [i for i, key in enumerate(doc_keys) if key.startswith("page:")]
            if originals and pages:
                assert max(originals) < min(pages)
        # Unknown after restarts from the beginning.
        restarted = _ok(
            ctl_b.get(
                "/sync/files/missing",
                params={"after": "not-a-key", "limit": 2},
                headers=AUTH,
            )
        )
        assert [item["key"] for item in restarted["items"]] == first_page
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


def test_review_part_swept_on_listing_partial_zip_refused_and_bad_number_tolerated(
    tmp_path: Path,
) -> None:
    settings_a = _live_vault(tmp_path, "a", logos_mode=True)
    settings_b = _live_vault(tmp_path, "b", logos_mode=True)
    browser_a, browser_b = _browser(settings_a), _browser(settings_b)
    try:
        ctl_a, ctl_b = _control(settings_a), _control(settings_b)
        member = _ok(
            browser_a.post("/api/members", json={"name": "Synthetic Review"}), 200, 201
        )["id"]
        _ok(
            browser_a.post(
                f"/api/members/{member}/dicom/upload",
                files={"files": ("s.zip", _make_dicom_zip(3), "application/zip")},
            ),
            200,
            201,
        )
        _sync_two(ctl_a, ctl_b)
        keys = _missing_keys(ctl_b)
        assert len(keys) == 3
        # One slice arrives in full, the next only in part.
        for key, whole in ((keys[0], True), (keys[1], False)):
            info = _describe_one(ctl_a, key)
            assert info is not None
            size = info["size"] if whole else 10
            data = ctl_a.get(
                "/sync/files/piece",
                params={"key": key, "offset": 0, "length": size},
                headers=AUTH,
            ).content
            _ok(
                ctl_b.post(
                    "/sync/files/piece",
                    params={
                        "key": key,
                        "sha256": info["sha256"],
                        "total": info["size"],
                        "offset": 0,
                    },
                    content=data,
                    headers=AUTH,
                )
            )
        # The listing says where an interrupted transfer stopped.
        partials = {i["key"]: i["partial"] for i in _all_missing(ctl_b)}
        assert partials[keys[1]] == {
            "sha256": info["sha256"],
            "total": info["size"],
            "received": 10,
        }
        assert partials[keys[2]] is None

        conn = get_connection(settings_b.db_path)
        b_member, b_doc = conn.execute("SELECT member_id, id FROM documents").fetchone()
        url = f"/api/members/{b_member}/documents/{b_doc}"
        assert browser_b.get(f"{url}/file").status_code == 409

        # A peer's text in number columns must not block every other file.
        conn.execute(
            "UPDATE dicom_instances SET slice_location = 'x', instance_number = 'y',"
            " file_size = 'z'"
        )
        conn.execute("UPDATE dicom_series SET series_number = 'w'")
        conn.commit()
        conn.close()
        assert len(_missing_keys(ctl_b)) == 2
        assert browser_b.get(url).status_code == 200

        assert len(_parts(settings_b.data_dir)) == 1
        assert browser_b.delete(url).status_code == 200
        assert _missing_keys(ctl_b) == []
        assert _parts(settings_b.data_dir) == []
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)
