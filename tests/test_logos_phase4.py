"""Logos phase 4c — engine status block, full browser feature gate and a live
two-vault convergence gate.

100% synthetic data in throwaway ``tmp_path`` vaults only. Nothing here reads
``data/`` or ``.env``; every name, value, PDF and DICOM in this module is invented
and every LLM tier points at a closed port so the suite stays offline.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tarfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pydicom
import pymupdf
from fastapi.testclient import TestClient
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid

from backend.config import Settings
from backend.control import create_control_app
from backend.db import get_connection, init_db
from backend.main import build_runtime, create_app
from backend.sync_fold import (
    canonical_synced_state,
    emit_local_upsert,
    format_hlc,
)
from backend.vault import init_vault

TEST_PASSPHRASE = "synthetic-test-passphrase"
CONTROL_TOKEN = "synthetic-control-token-0123456789"
AUTH = {"Authorization": f"Bearer {CONTROL_TOKEN}"}
ENCRYPTED_PASSWORD = "SyntheticPw-2026"
WRONG_PASSWORD = "SyntheticWrong-2026"
SYNTHETIC_MEMBER_NAME = "Phase4 Synthetic Patient"
BROWSER_BASE_URL = "http://127.0.0.1:8770"
TERMINAL_DOC_STATES = ("completed", "failed", "not_analyzed", "password_required")


# ---------------------------------------------------------------------------
# vault helpers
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
        # Closed ports: the ingestion worker fails fast and stays offline.
        "primary_llm_url": "http://127.0.0.1:1/v1",
        "secondary_llm_url": "http://127.0.0.1:1/v1",
        "fallback_llm_url": "http://127.0.0.1:1/v1",
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _live_vault(tmp_path: Path, name: str, **overrides) -> Settings:
    """A materialized, empty, synthetic vault (0700 dirs + schema)."""
    settings = _settings(tmp_path, name, **overrides)
    init_vault(Path(settings.data_dir))
    init_db(settings.db_path)
    return settings


def _browser(settings: Settings) -> TestClient:
    """A logged-in browser client running the real lifespan (worker included)."""
    # Logos mode pins the Host allow-list to loopback, so the client must speak
    # to 127.0.0.1 rather than TestClient's default "testserver".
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


def _transfer_files(a_ctl: TestClient, b_ctl: TestClient) -> int:
    """Act like the C++ core: move every missing file A holds to B."""
    moved = 0
    after = ""
    items: list[dict] = []
    while True:
        params = {"limit": 500}
        if after:
            params["after"] = after
        body = _ok(b_ctl.get("/sync/files/missing", params=params, headers=AUTH))
        items.extend(body["items"])
        if not body.get("next"):
            break
        after = body["next"]
    for item in items:
        key = item["key"]
        described = _ok(
            a_ctl.post("/sync/files/describe", json={"keys": [key]}, headers=AUTH)
        )["files"]
        if not described:
            continue
        info = described[0]
        total = int(info["size"])
        sha = info["sha256"]
        offset = 0
        while offset < total:
            length = min(1024 * 1024, total - offset)
            piece = a_ctl.get(
                "/sync/files/piece",
                params={"key": key, "offset": offset, "length": length},
                headers=AUTH,
            )
            assert piece.status_code == 200, piece.text
            result = _ok(
                b_ctl.post(
                    "/sync/files/piece",
                    params={
                        "key": key,
                        "sha256": sha,
                        "total": total,
                        "offset": offset,
                    },
                    content=piece.content,
                    headers=AUTH,
                )
            )
            if result["state"] == "complete":
                offset = total
                break
            assert result["state"] == "partial", result
            offset = int(result["received"])
        moved += 1
    return moved


def _state(settings: Settings) -> dict:
    conn = get_connection(settings.db_path)
    try:
        return canonical_synced_state(conn)
    finally:
        conn.close()


def _ok(response, *expected: int):
    assert response.status_code in (expected or (200,)), (
        response.status_code,
        response.text[:400],
    )
    return response.json()


def _settle(client: TestClient, member_id: str, doc_id: str, timeout: float = 60.0) -> dict:
    """Wait until the ingestion worker parks the document in a terminal state."""
    deadline = time.monotonic() + timeout
    payload: dict = {}
    while time.monotonic() < deadline:
        payload = _ok(client.get(f"/api/members/{member_id}/documents/{doc_id}/status"))
        if payload["document"]["status"] in TERMINAL_DOC_STATES:
            return payload
        time.sleep(0.2)
    raise AssertionError(f"document {doc_id} never reached a terminal state: {payload}")


# ---------------------------------------------------------------------------
# synthetic fixtures (100% invented, generated in RAM)
# ---------------------------------------------------------------------------


def _make_lab_pdf(pages: int = 2) -> bytes:
    doc = pymupdf.open()
    for index in range(1, pages + 1):
        page = doc.new_page()
        y = 64
        for line in (
            f"SYNTHETIC LAB REPORT PAGE {index} — TEST FIXTURE, NOT REAL DATA",
            "Patient Name: Phase4 Synthetic Patient",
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
    ds.PatientName = "SYNTHETIC^PHASE4"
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


def _make_dicom_zip() -> bytes:
    study_uid = generate_uid()
    series_uid = generate_uid()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for index, slice_z in enumerate((0.0, 5.0), start=1):
            zf.writestr(
                f"CD_EXPORT/IM{index:05d}",
                _make_synthetic_dicom(
                    study_uid=study_uid,
                    series_uid=series_uid,
                    instance_number=index,
                    slice_z=slice_z,
                    fill_value=300 + index * 50,
                ),
            )
    return buf.getvalue()


def _scan_for_password(data_dir: Path, password: str) -> int:
    """Fail when the PDF password survives anywhere on disk (RAM-only invariant)."""
    needle = password.encode("utf-8")
    scanned = 0
    for path in sorted(data_dir.rglob("*")):
        if not path.is_file():
            continue
        blob = path.read_bytes()
        scanned += 1
        assert needle not in blob, f"PDF password persisted on disk at {path}"
    return scanned


def _sse_events(client: TestClient, url: str, payload: dict) -> list[tuple[str | None, dict]]:
    events: list[tuple[str | None, dict]] = []
    with client.stream("POST", url, json=payload) as response:
        assert response.status_code == 200, response.text
        event_type: str | None = None
        for line in response.iter_lines():
            if line.startswith("event:"):
                event_type = line[len("event:") :].strip()
            elif line.startswith("data:"):
                raw = line[len("data:") :].strip()
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {"raw": raw}
                events.append((event_type, body))
    return events


# Local primary keys are per-vault: a replicated text-PK row adopts its sync_uid
# and an integer-PK row gets a fresh local id, so cross-vault route payloads are
# compared on everything except those local ids (identity stays on sync_uid).
def _is_local_id_key(key: str) -> bool:
    return key == "id" or key.endswith("_id") or key.endswith("_ids")


def _comparable(value):
    if isinstance(value, dict):
        return {
            key: _comparable(item)
            for key, item in value.items()
            if not _is_local_id_key(key)
        }
    if isinstance(value, list):
        items = [_comparable(item) for item in value]
        if items and all(isinstance(item, dict) for item in items):
            # Ordering that falls back to a per-vault local id is not comparable
            # across vaults; canonical_synced_state already proves exact equality.
            return sorted(items, key=lambda item: json.dumps(item, sort_keys=True))
        return items
    return value


def _insert_biomarker(settings: Settings, member_id: str, document_id: str) -> int:
    """Insert one unverified synthetic biomarker and capture it for sync.

    Extraction needs a live LLM, which an offline suite must not have, so the row
    is written directly and captured exactly the way the routers capture theirs.
    """
    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection(settings.db_path)
    try:
        cur = conn.execute(
            "INSERT INTO biomarkers (document_id, member_id, canonical_key,"
            " display_name, raw_name, loinc_code, value_num, unit, ref_low, ref_high,"
            " status, page_num, observed_on, verified, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                document_id,
                member_id,
                "hba1c",
                "HbA1c",
                "HbA1c",
                "4548-4",
                5.6,
                "%",
                4.0,
                6.0,
                "normal",
                1,
                "2026-01-01",
                now,
                now,
            ),
        )
        conn.commit()
        biomarker_id = int(cur.lastrowid)
        emit_local_upsert(conn, "biomarkers", biomarker_id)
        conn.commit()
        return biomarker_id
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. /api/system/status exposes a PHI-free Logos block in both modes
# ---------------------------------------------------------------------------


def test_system_status_exposes_phi_free_logos_block_in_both_modes(tmp_path: Path) -> None:
    plain = _live_vault(tmp_path, "vault-plain", logos_mode=False, uds_path="")
    logos = _live_vault(
        tmp_path,
        "vault-logos",
        logos_mode=True,
        uds_path=str(tmp_path / "vault-logos" / "control.sock"),
        control_token=CONTROL_TOKEN,
    )

    for settings, expect_mode, expect_uds in (
        (plain, False, False),
        (logos, True, True),
    ):
        client = _browser(settings)
        try:
            before = _ok(client.get("/api/system/status"))["logos"]
            assert before["logos_mode"] is expect_mode
            assert before["uds_enabled"] is expect_uds
            assert set(before) == {
                "logos_mode",
                "uds_enabled",
                "sync_events_count",
                "latest_sync_seq",
                "deferred_events_count",
                "tombstones_count",
                "blob_refs_count",
            }
            assert before["sync_events_count"] == 0
            assert before["latest_sync_seq"] == 0

            created = client.post(
                "/api/members",
                json={"name": SYNTHETIC_MEMBER_NAME, "relationship": "synthetic"},
            )
            assert created.status_code == 201, created.text

            after = _ok(client.get("/api/system/status"))["logos"]
            # Without Logos nothing syncs, so nothing is recorded.
            assert (after["sync_events_count"] > 0) is expect_mode
            assert (after["latest_sync_seq"] > 0) is expect_mode
            assert after["deferred_events_count"] == 0
            assert after["tombstones_count"] == 0
            assert after["blob_refs_count"] == 0

            # The block is counts only: no path, no token, no passphrase, no PHI.
            serialized = json.dumps(after)
            for forbidden in (
                settings.uds_path,
                CONTROL_TOKEN,
                TEST_PASSPHRASE,
                SYNTHETIC_MEMBER_NAME,
                "uds_path",
                "control_token",
                "auth_passphrase",
            ):
                if forbidden:
                    assert forbidden not in serialized, forbidden
        finally:
            client.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 2. Gate 1 + Gate 2 — every browser feature, then two-vault convergence
# ---------------------------------------------------------------------------


def test_gate1_gate2_full_browser_features_and_two_vault_convergence(
    tmp_path: Path,
) -> None:
    settings_a = _live_vault(
        tmp_path, "vault-a", logos_mode=True, uds_path=str(tmp_path / "a.sock")
    )
    settings_b = _live_vault(
        tmp_path, "vault-b", logos_mode=True, uds_path=str(tmp_path / "b.sock")
    )
    ctl_a = _control(settings_a)
    ctl_b = _control(settings_b)
    browser_a = _browser(settings_a)
    browser_b = _browser(settings_b)
    try:
        # -- member ---------------------------------------------------------
        member = _ok(
            browser_a.post(
                "/api/members",
                json={
                    "name": SYNTHETIC_MEMBER_NAME,
                    "relationship": "synthetic",
                    "birth_year": 1990,
                    "sex_at_birth": "female",
                },
            ),
            201,
        )
        member_id = member["id"]

        # -- lab PDF (multi-page, rendered page PNG) --------------------------
        upload = _ok(
            browser_a.post(
                f"/api/members/{member_id}/documents",
                files={
                    "file": (
                        "synthetic_labs.pdf",
                        _make_lab_pdf(pages=2),
                        "application/pdf",
                    )
                },
            ),
            201,
        )
        lab_doc_id = upload["document"]["id"]
        assert upload["document"]["page_count"] == 2
        page = browser_a.get(f"/api/members/{member_id}/documents/{lab_doc_id}/pages/1")
        assert page.status_code == 200, page.text
        assert page.content.startswith(b"\x89PNG\r\n\x1a\n")

        # -- encrypted PDF: wrong password 400, right password RAM-only -------
        encrypted = _ok(
            browser_a.post(
                f"/api/members/{member_id}/documents",
                files={
                    "file": (
                        "synthetic_encrypted.pdf",
                        _make_encrypted_pdf(ENCRYPTED_PASSWORD),
                        "application/pdf",
                    )
                },
            ),
            201,
        )
        enc_doc_id = encrypted["document"]["id"]
        assert encrypted["status"] == "password_required"
        wrong = browser_a.post(
            f"/api/members/{member_id}/documents/{enc_doc_id}/unlock",
            json={"password": WRONG_PASSWORD},
        )
        assert wrong.status_code == 400, wrong.text
        assert wrong.json().get("password_required") is True
        unlocked = _ok(
            browser_a.post(
                f"/api/members/{member_id}/documents/{enc_doc_id}/unlock",
                json={"password": ENCRYPTED_PASSWORD},
            )
        )
        assert unlocked["document"]["status"] == "queued"
        scanned = _scan_for_password(Path(settings_a.data_dir), ENCRYPTED_PASSWORD)
        assert scanned > 0

        # -- biomarker linked to the lab doc, human-verified ------------------
        biomarker_id = _insert_biomarker(settings_a, member_id, lab_doc_id)
        verified = _ok(
            browser_a.patch(
                f"/api/members/{member_id}/biomarkers/{biomarker_id}",
                json={"verified": True},
            )
        )
        assert verified["verified"] == 1
        assert verified["original_ai_value"]

        parameters = _ok(
            browser_a.get(f"/api/members/{member_id}/biomarkers/parameters")
        )
        assert any(p["key"] == "hba1c" for p in parameters), parameters
        series = _ok(
            browser_a.get(
                f"/api/members/{member_id}/biomarkers/series", params={"key": "hba1c"}
            )
        )
        assert series["points"][0]["value_num"] == 5.6

        # -- clinical profile ------------------------------------------------
        medication = _ok(
            browser_a.post(
                f"/api/members/{member_id}/medications",
                json={
                    "name": "Synthetic Medication",
                    "dose": "5 mg",
                    "frequency": "once daily",
                    "started_on": "2026-01-01",
                },
            ),
            201,
        )
        allergy = _ok(
            browser_a.post(
                f"/api/members/{member_id}/allergies",
                json={
                    "substance": "Synthetic Allergen",
                    "reaction": "rash",
                    "severity": "mild",
                },
            ),
            201,
        )
        condition = _ok(
            browser_a.post(
                f"/api/members/{member_id}/conditions",
                json={
                    "name": "Synthetic Condition",
                    "status": "active",
                    "course": "chronic",
                    "diagnosed_on": "2025-06-01",
                },
            ),
            201,
        )
        vital = _ok(
            browser_a.post(
                f"/api/members/{member_id}/vitals",
                json={
                    "kind": "bp_systolic",
                    "value_num": 128.0,
                    "observed_at": "2026-01-01T09:00:00+00:00",
                    "unit": "mmHg",
                },
            ),
            201,
        )
        immunization = _ok(
            browser_a.post(
                f"/api/members/{member_id}/immunizations",
                json={
                    "vaccine_name": "Synthetic Influenza Vaccine",
                    "administered_on": "2026-01-02",
                    "status": "completed",
                },
            ),
            201,
        )
        scenario = _ok(
            browser_a.post(
                f"/api/members/{member_id}/scenarios",
                json={
                    "title": "Synthetic Episode",
                    "started_on": "2026-01-01",
                    "condition_id": condition["id"],
                },
            ),
            201,
        )

        # -- timeline / overview / 1-page brief --------------------------------
        timeline = _ok(
            browser_a.get(
                f"/api/members/{member_id}/timeline", params={"include_vitals": True}
            )
        )
        assert timeline["events"], timeline
        overview = _ok(browser_a.get(f"/api/members/{member_id}/overview"))
        assert overview["hero_headline"]
        brief = _ok(browser_a.get(f"/api/members/{member_id}/brief"))
        assert brief["hai_def_notice"]

        # -- DICOM study ------------------------------------------------------
        dicom = _ok(
            browser_a.post(
                f"/api/members/{member_id}/dicom/upload",
                files=[("files", ("synthetic_mri.zip", _make_dicom_zip(), "application/zip"))],
                data={"title": "Synthetic MRI Export"},
            ),
            201,
        )
        dicom_doc_id = dicom["document"]["id"]
        instance_id = dicom["series"][0]["instances"][0]["id"]
        listed = _ok(
            browser_a.get(f"/api/members/{member_id}/documents", params={"kind": "dicom"})
        )
        assert [d["id"] for d in listed] == [dicom_doc_id]
        study = _ok(browser_a.get(f"/api/members/{member_id}/dicom/studies/{dicom_doc_id}"))
        assert study["series"][0]["instances"]
        frame = browser_a.get(
            f"/api/members/{member_id}/dicom/studies/{dicom_doc_id}"
            f"/instances/{instance_id}/pixels"
        )
        assert frame.status_code == 200, frame.text
        assert frame.headers["X-Dicom-Format"] == "int16"
        assert len(frame.content) == 32 * 32 * 2

        # -- Ask KinDesk 0 ms emergency pre-check (no LLM involved) -------------
        events = _sse_events(
            browser_a,
            f"/api/members/{member_id}/chat",
            {"message": "I have crushing chest pain right now"},
        )
        kinds = [kind for kind, _ in events]
        assert "emergency" in kinds, kinds
        assert "token" not in kinds, kinds

        # -- settle the ingestion worker before replicating --------------------
        _settle(browser_a, member_id, lab_doc_id)
        _settle(browser_a, member_id, enc_doc_id)

        # -- replicate A -> B over the control apps ---------------------------
        events_a = _pull_all(ctl_a)
        assert events_a, "vault A emitted no sync events"
        result = _apply(ctl_b, events_a)
        assert result["rejected"] == 0, result
        assert result["deferred"] == 0, result

        # -- sticky verified: a remote unverified patch with a higher HLC ------
        conn_b = get_connection(settings_b.db_path)
        try:
            rows_b = conn_b.execute(
                "SELECT id, member_id, sync_uid, verified FROM biomarkers"
            ).fetchall()
        finally:
            conn_b.close()
        assert rows_b, (
            "biomarker did not replicate to vault B "
            f"(apply={result}, pulled={len(events_a)})"
        )
        biomarker_uid = str(rows_b[0]["sync_uid"])
        assert biomarker_uid, "replicated biomarker carries no sync_uid"
        remote_hlc = format_hlc(
            int(time.time() * 1000) + 10_000, 0, "synthetic-remote-device"
        )
        sticky = _apply(
            ctl_b,
            [
                {
                    "event_id": uuid.uuid4().hex,
                    "hlc": remote_hlc,
                    "kind": "entity.patch",
                    "origin_device": "synthetic-remote-device",
                    "payload": {
                        "table": "biomarkers",
                        "sync_uid": biomarker_uid,
                        "fields": {
                            "verified": 0,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        },
                        "refs": {},
                    },
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            ],
        )
        assert sticky["rejected"] == 0, sticky

        conn_b = get_connection(settings_b.db_path)
        try:
            verified_b = conn_b.execute(
                "SELECT verified FROM biomarkers WHERE sync_uid = ?", (biomarker_uid,)
            ).fetchone()[0]
        finally:
            conn_b.close()
        assert verified_b == 1, "verified=1 must survive a remote verified=0 overwrite"

        # -- every synced record converged on vault B -------------------------
        assert _state(settings_a) == _state(settings_b)

        # -- move the report/scan files themselves (B1b engine surface) --------
        assert _transfer_files(ctl_a, ctl_b) > 0

        a_members = _ok(browser_a.get("/api/members"))
        assert len(a_members) == 1, a_members
        b_members = _ok(browser_b.get("/api/members"))
        assert len(b_members) == 1, b_members
        assert b_members[0]["sync_uid"] == a_members[0]["sync_uid"]
        b_member_id = b_members[0]["id"]

        a_docs = {
            row["sync_uid"]: row["id"]
            for row in _ok(browser_a.get(f"/api/members/{member_id}/documents"))
        }
        b_docs = {
            row["sync_uid"]: row["id"]
            for row in _ok(browser_b.get(f"/api/members/{b_member_id}/documents"))
        }
        assert set(a_docs) == set(b_docs) and len(a_docs) == 3, a_docs
        lab_uid = _ok(
            browser_a.get(f"/api/members/{member_id}/documents/{lab_doc_id}")
        )["document"]["sync_uid"]
        dicom_uid = _ok(
            browser_a.get(f"/api/members/{member_id}/documents/{dicom_doc_id}")
        )["document"]["sync_uid"]
        b_lab_doc_id = b_docs[lab_uid]
        b_dicom_doc_id = b_docs[dicom_uid]

        # After the file transfer, page 1 opens on B and matches A byte-for-byte.
        page_a = browser_a.get(
            f"/api/members/{member_id}/documents/{lab_doc_id}/pages/1"
        )
        page_b = browser_b.get(
            f"/api/members/{b_member_id}/documents/{b_lab_doc_id}/pages/1"
        )
        assert page_a.status_code == 200, page_a.text
        assert page_b.status_code == 200, page_b.text
        assert page_b.content == page_a.content
        b_lab_detail = _ok(
            browser_b.get(
                f"/api/members/{b_member_id}/documents/{b_lab_doc_id}"
            )
        )
        assert b_lab_detail["files"]["state"] == "complete"
        assert b_lab_detail["files"]["missing"] == 0

        routes = {
            "members": ("/api/members", "/api/members"),
            "overview": (
                f"/api/members/{member_id}/overview",
                f"/api/members/{b_member_id}/overview",
            ),
            "timeline": (
                f"/api/members/{member_id}/timeline?include_vitals=true",
                f"/api/members/{b_member_id}/timeline?include_vitals=true",
            ),
            "labs-parameters": (
                f"/api/members/{member_id}/biomarkers/parameters",
                f"/api/members/{b_member_id}/biomarkers/parameters",
            ),
            "labs-series": (
                f"/api/members/{member_id}/biomarkers/series?key=hba1c",
                f"/api/members/{b_member_id}/biomarkers/series?key=hba1c",
            ),
            "brief": (
                f"/api/members/{member_id}/brief",
                f"/api/members/{b_member_id}/brief",
            ),
            "medications": (
                f"/api/members/{member_id}/medications",
                f"/api/members/{b_member_id}/medications",
            ),
            "allergies": (
                f"/api/members/{member_id}/allergies",
                f"/api/members/{b_member_id}/allergies",
            ),
            "conditions": (
                f"/api/members/{member_id}/conditions",
                f"/api/members/{b_member_id}/conditions",
            ),
            "vitals": (
                f"/api/members/{member_id}/vitals",
                f"/api/members/{b_member_id}/vitals",
            ),
            "immunizations": (
                f"/api/members/{member_id}/immunizations",
                f"/api/members/{b_member_id}/immunizations",
            ),
            "scenarios": (
                f"/api/members/{member_id}/scenarios",
                f"/api/members/{b_member_id}/scenarios",
            ),
            "documents": (
                f"/api/members/{member_id}/documents",
                f"/api/members/{b_member_id}/documents",
            ),
            "dicom": (
                f"/api/members/{member_id}/dicom/studies/{dicom_doc_id}",
                f"/api/members/{b_member_id}/dicom/studies/{b_dicom_doc_id}",
            ),
        }
        for label, (path_a, path_b) in routes.items():
            a_body = _comparable(_ok(browser_a.get(path_a)))
            b_body = _comparable(_ok(browser_b.get(path_b)))
            assert a_body == b_body, f"{label} diverged between vault A and vault B"

        # The converged rows are the ones vault A created (identity via sync_uid).
        def _uids(body, key="sync_uid"):
            return {row[key] for row in body}

        assert _uids(_ok(browser_b.get(f"/api/members/{b_member_id}/medications"))) == {
            medication["sync_uid"]
        }
        assert _uids(_ok(browser_b.get(f"/api/members/{b_member_id}/allergies"))) == {
            allergy["sync_uid"]
        }
        assert _uids(_ok(browser_b.get(f"/api/members/{b_member_id}/conditions"))) == {
            condition["sync_uid"]
        }
        assert _uids(_ok(browser_b.get(f"/api/members/{b_member_id}/vitals"))) == {
            vital["sync_uid"]
        }
        assert _uids(_ok(browser_b.get(f"/api/members/{b_member_id}/immunizations"))) == {
            immunization["sync_uid"]
        }
        assert _uids(_ok(browser_b.get(f"/api/members/{b_member_id}/scenarios"))) == {
            scenario["sync_uid"]
        }
        b_series = _ok(
            browser_b.get(f"/api/members/{b_member_id}/biomarkers/series?key=hba1c")
        )
        assert b_series["points"][0]["verified"] == 1
        assert b_series["points"][0]["value_num"] == 5.6

        # Strict member scoping survives replication: a foreign member id is 404.
        other = _ok(browser_b.post("/api/members", json={"name": "Other Synthetic"}), 201)
        assert browser_b.get(f"/api/members/{other['id']}/documents").status_code == 200
        assert (
            browser_b.get(
                f"/api/members/{other['id']}/documents/{b_lab_doc_id}"
            ).status_code
            == 404
        )
        assert (
            browser_b.get(
                f"/api/members/{other['id']}/dicom/studies/{b_dicom_doc_id}"
            ).status_code
            == 404
        )
    finally:
        browser_a.__exit__(None, None, None)
        browser_b.__exit__(None, None, None)


def test_lgx_install_writes_external_host_paths_without_mutating_manifest(tmp_path: Path) -> None:
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Linux" and machine in ("x86_64", "amd64"):
        variant = "linux-x86_64"
    elif system == "Linux" and machine in ("aarch64", "arm64"):
        variant = "linux-arm64"
    elif system == "Darwin" and machine in ("arm64", "aarch64"):
        variant = "darwin-arm64"
    else:
        raise AssertionError(f"unsupported test platform: {system} {machine}")

    manifest_bytes = json.dumps(
        {
            "name": "kindesk_core",
            "version": "0.3.0",
            "type": "core",
            "interface": "universal",
            "hashes": {"variants": "synthetic-tree-hash"},
        },
        indent=2,
        sort_keys=True,
    ).encode()
    lgx = tmp_path / f"kindesk_core-0.3.0-{variant}.lgx"
    with tarfile.open(lgx, "w:gz") as tar:
        for name, data in (
            ("manifest.json", manifest_bytes),
            (f"variants/{variant}/kindesk_core_plugin.so", b"synthetic-plugin-bytes"),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))

    modules_dir = tmp_path / "modules"
    plugins_dir = tmp_path / "plugins"
    python_path = tmp_path / "venv" / "bin" / "python"
    repo_root = tmp_path / "repo"
    host_paths = tmp_path / "config" / "kindesk" / "host-paths.txt"
    installer = Path(__file__).resolve().parents[1] / "logos" / "basecamp" / "lgx_install.py"
    result = subprocess.run(
        [
            sys.executable,
            str(installer),
            "--modules-dir",
            str(modules_dir),
            "--plugins-dir",
            str(plugins_dir),
            "--python",
            str(python_path),
            "--repo-root",
            str(repo_root),
            "--host-paths-file",
            str(host_paths),
            str(lgx),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    core_dir = modules_dir / "kindesk_core"
    assert (core_dir / "manifest.json").read_bytes() == manifest_bytes
    assert not (core_dir / "host-paths.txt").exists()
    assert host_paths.is_file()
    assert stat.S_IMODE(os.stat(host_paths).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(host_paths.parent).st_mode) == 0o700
    assert host_paths.read_text() == f"python={python_path}\nrepo_root={repo_root}\n"


def test_lgx_install_keeps_a_newer_shared_loam_module(tmp_path: Path) -> None:
    """Other Basecamp apps use loam_core too, so an upgrade must not downgrade it."""
    basecamp = Path(__file__).resolve().parents[1] / "logos" / "basecamp"
    spec = importlib.util.spec_from_file_location("lgx_install", basecamp / "lgx_install.py")
    assert spec is not None and spec.loader is not None
    lgx_install = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lgx_install)
    variant = lgx_install.host_variants()[0]

    def package(name: str, version: str) -> Path:
        path = tmp_path / f"{name}-{version}.lgx"
        manifest = json.dumps({"name": name, "version": version, "type": "core"}).encode()
        with tarfile.open(path, "w:gz") as tar:
            for entry, data in (
                ("manifest.json", manifest),
                (f"variants/{variant}/{name}_plugin.so", version.encode()),
            ):
                info = tarfile.TarInfo(name=entry)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return path

    modules = tmp_path / "modules"

    def installed_after(name: str, *versions: str) -> str:
        for version in versions:
            lgx_install.install_package(package(name, version), modules, tmp_path / "plugins")
        return (modules / name / f"{name}_plugin.so").read_text()

    assert installed_after("loam_core", "0.9.0", "0.10.0") == "0.10.0"
    assert installed_after("loam_core", "0.11.0", "0.10.0") == "0.11.0"
    # KinDesk's own modules always match the release being installed.
    assert installed_after("kindesk_core", "0.5.0", "0.4.0") == "0.4.0"


def test_lgx_install_refuses_home_as_host_paths_parent(tmp_path: Path) -> None:
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Linux" and machine in ("x86_64", "amd64"):
        variant = "linux-x86_64"
    elif system == "Linux" and machine in ("aarch64", "arm64"):
        variant = "linux-arm64"
    elif system == "Darwin" and machine in ("arm64", "aarch64"):
        variant = "darwin-arm64"
    else:
        raise AssertionError(f"unsupported test platform: {system} {machine}")

    manifest_bytes = json.dumps(
        {
            "name": "kindesk_core",
            "version": "0.3.0",
            "type": "core",
            "interface": "universal",
            "hashes": {"variants": "synthetic-tree-hash"},
        },
        indent=2,
        sort_keys=True,
    ).encode()
    lgx = tmp_path / f"kindesk_core-0.3.0-{variant}.lgx"
    with tarfile.open(lgx, "w:gz") as tar:
        for name, data in (
            ("manifest.json", manifest_bytes),
            (f"variants/{variant}/kindesk_core_plugin.so", b"synthetic-plugin-bytes"),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))

    home = Path.home()
    home_mode_before = stat.S_IMODE(os.stat(home).st_mode)
    forbidden_host_paths = home / f"kindesk-host-paths-{uuid.uuid4().hex}.txt"
    installer = Path(__file__).resolve().parents[1] / "logos" / "basecamp" / "lgx_install.py"
    result = subprocess.run(
        [
            sys.executable,
            str(installer),
            "--modules-dir",
            str(tmp_path / "modules"),
            "--plugins-dir",
            str(tmp_path / "plugins"),
            "--python",
            str(tmp_path / "venv" / "bin" / "python"),
            "--repo-root",
            str(tmp_path / "repo"),
            "--host-paths-file",
            str(forbidden_host_paths),
            str(lgx),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "refusing" in result.stderr
    assert not forbidden_host_paths.exists()
    assert stat.S_IMODE(os.stat(home).st_mode) == home_mode_before


# ---------------------------------------------------------------------------
# Milestone 2 — Basecamp v0.3.0 module backend & installer migration
# ---------------------------------------------------------------------------


def _host_variant() -> str:
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Linux" and machine in ("x86_64", "amd64"):
        return "linux-x86_64"
    if system == "Linux" and machine in ("aarch64", "arm64"):
        return "linux-arm64"
    if system == "Darwin" and machine in ("arm64", "aarch64"):
        return "darwin-arm64"
    raise AssertionError(f"unsupported test platform: {system} {machine}")


def _write_synthetic_lgx(
    path: Path, variant: str, manifest: dict, extra_files: dict[str, bytes]
) -> None:
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode()
    with tarfile.open(path, "w:gz") as tar:
        entries = [("manifest.json", manifest_bytes), *extra_files.items()]
        for name, data in entries:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))


def test_lgx_install_removes_legacy_standalone_ui_backend(tmp_path: Path) -> None:
    variant = _host_variant()
    core_lgx = tmp_path / f"kindesk_core-0.3.0-{variant}.lgx"
    _write_synthetic_lgx(
        core_lgx,
        variant,
        {
            "name": "kindesk_core",
            "version": "0.3.0",
            "type": "core",
            "interface": "universal",
            "hashes": {"variants": "synthetic-tree-hash"},
        },
        {f"variants/{variant}/kindesk_core_plugin.so": b"synthetic-plugin-bytes"},
    )
    ui_manifest_bytes = json.dumps(
        {
            "name": "kindesk_ui",
            "version": "0.3.0",
            "type": "ui_qml",
            "backend": "kindesk_ui_backend",
            "hashes": {"variants": "synthetic-tree-hash"},
        },
        indent=2,
        sort_keys=True,
    ).encode()
    ui_variant_metadata = json.dumps(
        {
            "name": "kindesk_ui",
            "version": "0.3.0",
            "type": "ui_qml",
            "backend": "kindesk_ui_backend",
            "view": "qml/Main.qml",
        },
        indent=2,
        sort_keys=True,
    ).encode()
    ui_lgx = tmp_path / f"kindesk_ui-0.3.0-{variant}.lgx"
    with tarfile.open(ui_lgx, "w:gz") as tar:
        entries = (
            ("manifest.json", ui_manifest_bytes),
            (f"variants/{variant}/metadata.json", ui_variant_metadata),
            (f"variants/{variant}/kindesk_ui_backend_plugin.so", b"synthetic-backend-bytes"),
            (f"variants/{variant}/qml/Main.qml", b"import QtQuick\nItem {}\n"),
        )
        for name, data in entries:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))

    modules_dir = tmp_path / "modules"
    plugins_dir = tmp_path / "plugins"
    legacy_backend = modules_dir / "kindesk_ui_backend"
    legacy_backend.mkdir(parents=True)
    (legacy_backend / "manifest.json").write_text('{"name": "kindesk_ui_backend"}')
    other_module = modules_dir / "other_module"
    other_module.mkdir(parents=True)
    (other_module / "sentinel.txt").write_text("keep")

    installer = Path(__file__).resolve().parents[1] / "logos" / "basecamp" / "lgx_install.py"
    host_paths = tmp_path / "config" / "kindesk" / "host-paths.txt"
    args = [
        sys.executable,
        str(installer),
        "--modules-dir",
        str(modules_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--python",
        str(tmp_path / "venv" / "bin" / "python"),
        "--repo-root",
        str(tmp_path / "repo"),
        "--host-paths-file",
        str(host_paths),
        str(core_lgx),
        str(ui_lgx),
    ]
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert not legacy_backend.exists()
    assert "removed legacy standalone module kindesk_ui_backend" in result.stdout
    assert (other_module / "sentinel.txt").read_text() == "keep"
    assert (plugins_dir / "kindesk_ui" / "manifest.json").read_bytes() == ui_manifest_bytes
    assert (plugins_dir / "kindesk_ui" / "metadata.json").read_bytes() == ui_variant_metadata

    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("do not delete")
    legacy_backend.symlink_to(victim, target_is_directory=True)
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "symlinked legacy module" in result.stderr
    assert legacy_backend.is_symlink()
    assert (victim / "keep.txt").read_text() == "do not delete"


def test_basecamp_qml_uses_module_backend_without_deprecated_calls() -> None:
    repo = Path(__file__).resolve().parents[1]
    ui_dir = repo / "logos" / "basecamp" / "kindesk_ui"
    metadata = json.loads((ui_dir / "metadata.json").read_text())
    assert metadata["backend"] == "module"
    assert metadata["view"] == "qml/Main.qml"
    assert metadata["codegen"] == {"rep": "src/kindesk_ui.rep"}
    assert "kindesk_ui_backend" not in metadata["dependencies"]

    qml = (ui_dir / "src" / "qml" / "Main.qml").read_text()
    assert "logos.callModule" not in qml
    assert "logos.callModuleAsync" not in qml
    assert "console." not in qml
    for internal_label in ("Phase 0", "Phase 1", "Phase 3", "Wipe & Restore Test"):
        assert internal_label not in qml, internal_label
    for heading in ("Household Vault", "Local App", "Sync & Devices", "Encrypted Backup & Restore"):
        assert heading in qml, heading
    text_blocks = re.findall(r"\b(?:Text|TextEdit)\s*\{([^{}]*)\}", qml)
    assert text_blocks
    assert len(text_blocks) == len(re.findall(r"\b(?:Text|TextEdit)\s*\{", qml))
    for block in text_blocks:
        assert "textFormat: Text.PlainText" in block, block
    assert 'logos.module("kindesk_ui")' in qml
    assert "onViewModuleReadyChanged" in qml
    assert "viewInstanceId" in qml
    assert 'var reqId = root.viewInstanceId + "_" + (++root.nextRequestId)' in qml
    lock_start = qml.index("function lockSessionNow()")
    lock_body = qml[lock_start:qml.index("Connections {", lock_start)]
    assert "obj && obj.ok === true" in lock_body
    assert "Lock failed:" in lock_body
    for field in (
        "transport_mode",
        "storage_mode",
        "storage_uploads_fallback",
        "peers_pushed",
        "peers_pending",
        "peers_failed",
    ):
        assert field in qml

    rep = (ui_dir / "src" / "kindesk_ui.rep").read_text()
    assert "class KindeskUi" in rep
    assert "SIGNAL(callFinished(QString request_id, QString json_reply))" in rep
    backend_h = (ui_dir / "src" / "kindesk_ui_backend.h").read_text()
    backend_cpp = (ui_dir / "src" / "kindesk_ui_backend.cpp").read_text()
    assert "class KindeskUiBackend" in backend_h
    assert "KindeskUiSimpleSource" in backend_h
    assert "LogosModuleContext" in backend_h
    assert "statusJsonAsyncResult" in backend_cpp
    assert "LogosShutdown::Asynchronous" in backend_cpp
    assert "unloadFinished()" in backend_cpp

    assert not (repo / "logos" / "basecamp" / "kindesk_ui_backend").exists()
