#!/usr/bin/env python3
"""KinDesk Logos — live two-engine Phase 4 Gate suite + Gate #9 latency benchmark.

Spawns two REAL KinDesk engines (Device A and Device B) via ``python -m
backend.launcher`` in throwaway ``/tmp/kd-gate-*`` vaults on dynamically chosen
loopback ports and 0600 UDS control sockets, exercises every browser feature over
real HTTP, replicates the event log over the real UDS control surfaces, and
benchmarks the PDF-page / DICOM-frame round trip.

100% synthetic data only: every name, PDF, DICOM and passphrase below is invented,
every LLM tier points at a closed port, and the script never reads or writes
``data/`` or ``.env``. The throwaway vault directory is always removed in
``finally``.

Exit status is 0 iff every check passed.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_VENV_PY = REPO_ROOT / ".venv" / "bin" / "python"


def _ensure_deps() -> None:
    """Re-exec under the project venv when started with a bare interpreter."""
    if os.environ.get("KINDESK_GATE_SUITE_REEXEC") == "1":
        return
    try:
        import httpx  # noqa: F401
        import numpy  # noqa: F401
        import pydicom  # noqa: F401
        import pymupdf  # noqa: F401
    except ImportError:
        if not _VENV_PY.is_file():
            print(f"ERROR: project venv interpreter missing at {_VENV_PY}", file=sys.stderr)
            raise SystemExit(2) from None
        env = dict(os.environ, KINDESK_GATE_SUITE_REEXEC="1")
        raise SystemExit(subprocess.call([str(_VENV_PY), *sys.argv], env=env))


_ensure_deps()

import httpx  # noqa: E402
import numpy as np  # noqa: E402
import pydicom  # noqa: E402
import pymupdf  # noqa: E402
from pydicom.dataset import FileDataset, FileMetaDataset  # noqa: E402
from pydicom.uid import (  # noqa: E402
    ExplicitVRLittleEndian,
    MRImageStorage,
    generate_uid,
)

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.db import get_connection  # noqa: E402
from backend.sync_fold import emit_local_upsert, format_hlc  # noqa: E402

SYNTHETIC_MEMBER_NAME = "Gate Synthetic Patient"
ENCRYPTED_PASSWORD = "SyntheticGatePw-2026"
WRONG_PASSWORD = "SyntheticGateWrong-2026"
TERMINAL_DOC_STATES = ("completed", "failed", "not_analyzed", "password_required")
BENCH_ITERATIONS = 20
EMERGENCY_BUDGET_MS = 200.0
POLL_TIMEOUT_SECONDS = 120.0

RESULTS: list[tuple[str, bool, str]] = []


class CheckError(RuntimeError):
    """A gate assertion failed."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise CheckError(message)


def note(message: str) -> None:
    print(f"    · {message}", flush=True)


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)


# ---------------------------------------------------------------------------
# Synthetic fixtures (100% invented, generated in RAM)
# ---------------------------------------------------------------------------


def make_lab_pdf(pages: int = 2) -> bytes:
    doc = pymupdf.open()
    for index in range(1, pages + 1):
        page = doc.new_page()
        y = 64
        for line in (
            f"SYNTHETIC LAB REPORT PAGE {index} — GATE FIXTURE, NOT REAL DATA",
            "Patient Name: Gate Synthetic Patient",
            "Hemoglobin 13.9 g/dL 13.0 - 17.0",
            "HbA1c 5.6 % 4.0 - 6.0",
            "Fasting Blood Sugar (FBS) 99 mg/dL 70 - 100",
        ):
            page.insert_text((40, y), line, fontsize=10, fontname="cour")
            y += 18
    data = doc.tobytes()
    doc.close()
    return data


def make_encrypted_pdf(password: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((56, 72), "SYNTHETIC ENCRYPTED REPORT — GATE FIXTURE", fontsize=10)
    page.insert_text((56, 92), "Hemoglobin 14.2 g/dL", fontsize=10)
    data = doc.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="synthetic-owner-pw",
        user_pw=password,
    )
    doc.close()
    return data


def make_synthetic_dicom(
    *,
    study_uid: str,
    series_uid: str,
    instance_number: int,
    slice_z: float,
    num_frames: int = 3,
    rows: int = 64,
    cols: int = 64,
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
    ds.PatientName = "SYNTHETIC^GATE"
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
    ds.NumberOfFrames = num_frames
    stack = np.zeros((num_frames, rows, cols), dtype=np.int16)
    for frame in range(num_frames):
        stack[frame] = fill_value + frame * 100
        stack[frame][0:4, 0:4] = fill_value + 250
    ds.PixelData = stack.tobytes()

    buf = io.BytesIO()
    pydicom.dcmwrite(buf, ds, enforce_file_format=True)
    return buf.getvalue()


def make_dicom_zip() -> bytes:
    study_uid = generate_uid()
    series_uid = generate_uid()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for index, slice_z in enumerate((0.0, 5.0), start=1):
            zf.writestr(
                f"CD_EXPORT/IM{index:05d}",
                make_synthetic_dicom(
                    study_uid=study_uid,
                    series_uid=series_uid,
                    instance_number=index,
                    slice_z=slice_z,
                    fill_value=300 + index * 50,
                ),
            )
    return buf.getvalue()


def scan_for_password(data_dir: Path, password: str) -> int:
    needle = password.encode("utf-8")
    scanned = 0
    for path in sorted(data_dir.rglob("*")):
        if not path.is_file():
            continue
        scanned += 1
        if needle in path.read_bytes():
            raise CheckError(f"PDF password persisted on disk at {path}")
    return scanned


# ---------------------------------------------------------------------------
# Engine lifecycle
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Engine:
    """One real KinDesk Logos engine: TCP browser listener + 0600 UDS control app."""

    def __init__(self, label: str, root: Path, passphrase: str, control_token: str) -> None:
        self.label = label
        self.data_dir = root / f"vault-{label}"
        self.uds_path = root / f"control-{label}.sock"
        self.port = _free_port()
        self.passphrase = passphrase
        self.control_token = control_token
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.process: subprocess.Popen | None = None
        self.log_path = root / f"engine-{label}.log"
        self._log = None

    def start(self) -> None:
        env = dict(os.environ)
        env.update(
            {
                "KINDESK_LOGOS_MODE": "true",
                "KINDESK_DISABLE_DOTENV": "true",
                "KINDESK_DATA_DIR": str(self.data_dir),
                "KINDESK_PORT": str(self.port),
                "KINDESK_UDS_PATH": str(self.uds_path),
                "KINDESK_CONTROL_TOKEN": self.control_token,
                "KINDESK_AUTH_PASSPHRASE": self.passphrase,
                "KINDESK_SESSION_SECRET": secrets.token_hex(16),
                "KINDESK_COOKIE_SECURE": "false",
                "KINDESK_AUTH_DISABLED": "false",
                "KINDESK_ENABLE_API_DOCS": "false",
                "KINDESK_CHAT_FALLBACK_LLM_URL": "",
                # Closed ports: the engines stay fully offline.
                "KINDESK_PRIMARY_LLM_URL": "http://127.0.0.1:1/v1",
                "KINDESK_SECONDARY_LLM_URL": "http://127.0.0.1:1/v1",
                "KINDESK_FALLBACK_LLM_URL": "http://127.0.0.1:1/v1",
            }
        )
        env.pop("KINDESK_ALLOWED_HOSTS", None)
        self._log = self.log_path.open("wb")
        self.process = subprocess.Popen(
            [str(_VENV_PY), "-m", "backend.launcher"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    def wait_ready(self, timeout: float = 90.0) -> None:
        deadline = time.monotonic() + timeout
        last: Exception | None = None
        while time.monotonic() < deadline:
            if self.process is not None and self.process.poll() is not None:
                raise CheckError(
                    f"engine {self.label} exited early ({self.process.returncode});"
                    f" see {self.log_path}"
                )
            try:
                with httpx.Client(base_url=self.base_url, timeout=5.0) as client:
                    if client.get("/api/health").status_code == 200:
                        with self.control_client() as ctl:
                            if ctl.get("/control/health").status_code == 200:
                                return
            except (httpx.HTTPError, OSError) as exc:  # not up yet
                last = exc
            time.sleep(0.3)
        raise CheckError(f"engine {self.label} never became ready: {last}")

    def browser_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=10.0),
        )

    def control_client(self) -> httpx.Client:
        transport = httpx.HTTPTransport(uds=str(self.uds_path))
        return httpx.Client(
            transport=transport,
            base_url="http://kindesk-control",
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=10.0),
            headers={"Authorization": f"Bearer {self.control_token}"},
        )

    def stop(self) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        if self._log is not None:
            self._log.close()
            self._log = None


# ---------------------------------------------------------------------------
# HTTP / UDS helpers
# ---------------------------------------------------------------------------


def ok(response: httpx.Response, *expected: int):
    codes = expected or (200,)
    if response.status_code not in codes:
        raise CheckError(f"HTTP {response.status_code} (expected {codes}): {response.text[:300]}")
    return response.json()


def handoff_login(engine: Engine, client: httpx.Client) -> dict:
    """Mint a single-use token over the UDS control app and redeem it for a cookie."""
    with engine.control_client() as ctl:
        minted = ok(ctl.post("/control/login-handoff"))
    redeemed = client.post("/api/auth/handoff", json={"token": minted["token"]})
    body = ok(redeemed)
    require(body.get("authenticated") is True, "handoff did not authenticate")
    replay = client.post("/api/auth/handoff", json={"token": minted["token"]})
    require(replay.status_code == 401, f"handoff replay -> {replay.status_code} (expected 401)")
    return {"minted": minted, "replay_status": replay.status_code}


def pull_all(ctl: httpx.Client, limit: int = 200) -> list[dict]:
    events: list[dict] = []
    after = 0
    while True:
        body = ok(ctl.get("/sync/events", params={"after_seq": after, "limit": limit}))
        events.extend(body["events"])
        after = body["last_seq"]
        if not body["has_more"]:
            return events


def apply_events(ctl: httpx.Client, events: list[dict]) -> dict:
    return ok(ctl.post("/sync/apply", json={"events": events}))


def settle(client: httpx.Client, member_id: str, doc_id: str) -> dict:
    deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
    payload: dict = {}
    while time.monotonic() < deadline:
        payload = ok(client.get(f"/api/members/{member_id}/documents/{doc_id}/status"))
        if payload["document"]["status"] in TERMINAL_DOC_STATES:
            return payload
        time.sleep(0.3)
    raise CheckError(f"document {doc_id} never reached a terminal state: {payload}")


def sse_events(client: httpx.Client, url: str, payload: dict) -> list[tuple[str | None, dict, float]]:
    events: list[tuple[str | None, dict, float]] = []
    started = time.perf_counter()
    with client.stream("POST", url, json=payload) as response:
        response.raise_for_status()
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
                events.append((event_type, body, (time.perf_counter() - started) * 1000.0))
    return events


def insert_biomarker(data_dir: Path, member_id: str, document_id: str) -> int:
    """Write one unverified synthetic biomarker straight into Device A's vault.

    Extraction needs a live LLM, which an offline gate must not have, so the row
    is written here and captured exactly the way the routers capture theirs.
    """
    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection(Path(data_dir) / "kindesk.db")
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


def _is_local_id_key(key: str) -> bool:
    return key == "id" or key.endswith("_id") or key.endswith("_ids")


def comparable(value):
    """Strip per-vault local ids (identity stays on sync_uid) and order-insensitively
    sort dict lists, so two converged vaults compare equal."""
    if isinstance(value, dict):
        return {k: comparable(v) for k, v in value.items() if not _is_local_id_key(k)}
    if isinstance(value, list):
        items = [comparable(item) for item in value]
        if items and all(isinstance(item, dict) for item in items):
            return sorted(items, key=lambda item: json.dumps(item, sort_keys=True))
        return items
    return value


def percentile(samples: list[float], fraction: float) -> float:
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def octal_is(value: object, expected: int) -> bool:
    try:
        return int(str(value), 8) == expected
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Gate steps
# ---------------------------------------------------------------------------


def run_gate(root: Path) -> dict:
    passphrase = f"gate-synthetic-{secrets.token_hex(8)}"
    control_token = secrets.token_hex(24)
    device_a = Engine("a", root, passphrase, control_token)
    device_b = Engine("b", root, passphrase, control_token)
    ctx: dict = {"benchmarks": {}}

    for engine in (device_a, device_b):
        engine.start()
    try:
        for engine in (device_a, device_b):
            engine.wait_ready()
        note(f"device A on {device_a.base_url}, device B on {device_b.base_url}")

        with device_a.browser_client() as client_a, device_b.browser_client() as client_b:
            # -- 1. handoff login + replay rejection + status -----------------
            handoff = handoff_login(device_a, client_a)
            handoff_login(device_b, client_b)
            status = ok(client_a.get("/api/system/status"))
            vault = status["vault"]
            require(status["logos"]["logos_mode"] is True, "logos_mode not reported")
            require(status["logos"]["uds_enabled"] is True, "uds_enabled not reported")
            require(octal_is(vault["dir_mode"], 0o700), f"dir mode {vault['dir_mode']}")
            require(octal_is(vault["files_dir_mode"], 0o700), f"files mode {vault['files_dir_mode']}")
            require(octal_is(vault["db_mode"], 0o600), f"db mode {vault['db_mode']}")
            uds_mode = stat.S_IMODE(os.stat(device_a.uds_path).st_mode)
            require(uds_mode == 0o600, f"UDS socket mode {uds_mode:04o} != 0600")
            record(
                "1. UDS handoff login, replay 401, status + 0700/0600 modes",
                True,
                f"replay -> {handoff['replay_status']}; uds {uds_mode:04o}",
            )

            # -- 2. member + lab PDF + page PNG + encrypted PDF ----------------
            member = ok(
                client_a.post(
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
            upload = ok(
                client_a.post(
                    f"/api/members/{member_id}/documents",
                    files={"file": ("synthetic_labs.pdf", make_lab_pdf(2), "application/pdf")},
                ),
                201,
            )
            lab_doc_id = upload["document"]["id"]
            require(upload["document"]["page_count"] == 2, "lab PDF page_count != 2")
            page = client_a.get(f"/api/members/{member_id}/documents/{lab_doc_id}/pages/1")
            require(page.status_code == 200, f"page PNG -> {page.status_code}")
            require(page.content.startswith(b"\x89PNG\r\n\x1a\n"), "page 1 is not a PNG")

            encrypted = ok(
                client_a.post(
                    f"/api/members/{member_id}/documents",
                    files={
                        "file": (
                            "synthetic_encrypted.pdf",
                            make_encrypted_pdf(ENCRYPTED_PASSWORD),
                            "application/pdf",
                        )
                    },
                ),
                201,
            )
            enc_doc_id = encrypted["document"]["id"]
            require(encrypted["status"] == "password_required", "encrypted PDF not parked")
            wrong = client_a.post(
                f"/api/members/{member_id}/documents/{enc_doc_id}/unlock",
                json={"password": WRONG_PASSWORD},
            )
            require(wrong.status_code == 400, f"wrong password -> {wrong.status_code} (expected 400)")
            require(wrong.json().get("password_required") is True, "no password_required flag")
            unlocked = ok(
                client_a.post(
                    f"/api/members/{member_id}/documents/{enc_doc_id}/unlock",
                    json={"password": ENCRYPTED_PASSWORD},
                )
            )
            require(unlocked["document"]["status"] == "queued", "unlock did not requeue")
            scanned = scan_for_password(device_a.data_dir, ENCRYPTED_PASSWORD)
            record(
                "2. member, lab PDF page PNG, encrypted PDF RAM-only unlock",
                True,
                f"wrong-password 400; scanned {scanned} vault file(s) — password absent",
            )

            # -- 3. biomarker + clinical profile + read models -----------------
            biomarker_id = insert_biomarker(device_a.data_dir, member_id, lab_doc_id)
            verified = ok(
                client_a.patch(
                    f"/api/members/{member_id}/biomarkers/{biomarker_id}",
                    json={"verified": True},
                )
            )
            require(verified["verified"] == 1, "biomarker not verified")
            parameters = ok(client_a.get(f"/api/members/{member_id}/biomarkers/parameters"))
            require(any(p["key"] == "hba1c" for p in parameters), "hba1c missing from parameters")
            series = ok(
                client_a.get(f"/api/members/{member_id}/biomarkers/series", params={"key": "hba1c"})
            )
            require(series["points"][0]["value_num"] == 5.6, "hba1c series value mismatch")

            medication = ok(
                client_a.post(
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
            allergy = ok(
                client_a.post(
                    f"/api/members/{member_id}/allergies",
                    json={"substance": "Synthetic Allergen", "reaction": "rash", "severity": "mild"},
                ),
                201,
            )
            condition = ok(
                client_a.post(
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
            vital = ok(
                client_a.post(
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
            immunization = ok(
                client_a.post(
                    f"/api/members/{member_id}/immunizations",
                    json={
                        "vaccine_name": "Synthetic Influenza Vaccine",
                        "administered_on": "2026-01-02",
                        "status": "completed",
                    },
                ),
                201,
            )
            scenario = ok(
                client_a.post(
                    f"/api/members/{member_id}/scenarios",
                    json={
                        "title": "Synthetic Episode",
                        "started_on": "2026-01-01",
                        "condition_id": condition["id"],
                    },
                ),
                201,
            )

            timeline = ok(
                client_a.get(f"/api/members/{member_id}/timeline", params={"include_vitals": True})
            )
            require(timeline["events"], "timeline is empty")
            overview = ok(client_a.get(f"/api/members/{member_id}/overview"))
            require(overview["hero_headline"], "overview has no hero headline")
            brief = ok(client_a.get(f"/api/members/{member_id}/brief"))
            require(brief["hai_def_notice"], "brief has no HAI-DEF notice")

            dicom = ok(
                client_a.post(
                    f"/api/members/{member_id}/dicom/upload",
                    files=[("files", ("synthetic_mri.zip", make_dicom_zip(), "application/zip"))],
                    data={"title": "Synthetic MRI Export"},
                ),
                201,
            )
            dicom_doc_id = dicom["document"]["id"]
            instance_id = dicom["series"][0]["instances"][0]["id"]
            listed = ok(client_a.get(f"/api/members/{member_id}/documents", params={"kind": "dicom"}))
            require([d["id"] for d in listed] == [dicom_doc_id], "DICOM study listing mismatch")
            frame = client_a.get(
                f"/api/members/{member_id}/dicom/studies/{dicom_doc_id}"
                f"/instances/{instance_id}/pixels"
            )
            require(frame.status_code == 200, f"DICOM frame -> {frame.status_code}")
            require(frame.headers["X-Dicom-Format"] == "int16", "unexpected DICOM pixel format")

            events = sse_events(
                client_a,
                f"/api/members/{member_id}/chat",
                {"message": "I have crushing chest pain right now"},
            )
            kinds = [kind for kind, _, _ in events]
            require("emergency" in kinds, f"no emergency event in {kinds}")
            require("token" not in kinds, "emergency path streamed LLM tokens")
            emergency_ms = next(ms for kind, _, ms in events if kind == "emergency")
            require(
                emergency_ms < EMERGENCY_BUDGET_MS,
                f"emergency banner after {emergency_ms:.0f} ms",
            )
            record(
                "3. biomarker verify, clinical CRUD, read models, DICOM, 0 ms emergency",
                True,
                f"emergency banner in {emergency_ms:.0f} ms",
            )

            # -- 4. replicate A -> B over the real UDS control surfaces --------
            settle(client_a, member_id, lab_doc_id)
            settle(client_a, member_id, enc_doc_id)
            with device_a.control_client() as ctl_a, device_b.control_client() as ctl_b:
                events_a = pull_all(ctl_a)
                require(events_a, "device A emitted no sync events")
                applied = apply_events(ctl_b, events_a)
                require(applied["rejected"] == 0, f"apply rejected: {applied}")
                require(applied["deferred"] == 0, f"apply deferred: {applied}")

                b_member = ok(client_b.get("/api/members"))[0]
                b_member_id = b_member["id"]
                biomarker_uid = None
                conn_b = get_connection(device_b.data_dir / "kindesk.db")
                try:
                    row = conn_b.execute(
                        "SELECT sync_uid FROM biomarkers WHERE member_id = ?", (b_member_id,)
                    ).fetchone()
                finally:
                    conn_b.close()
                require(row is not None and row[0], "biomarker did not replicate to device B")
                biomarker_uid = str(row[0])

                sticky = apply_events(
                    ctl_b,
                    [
                        {
                            "event_id": uuid.uuid4().hex,
                            "hlc": format_hlc(
                                int(time.time() * 1000) + 10_000,
                                0,
                                "synthetic-remote-device",
                            ),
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
                require(sticky["rejected"] == 0, f"sticky apply rejected: {sticky}")
                conn_b = get_connection(device_b.data_dir / "kindesk.db")
                try:
                    verified_b = conn_b.execute(
                        "SELECT verified FROM biomarkers WHERE sync_uid = ?", (biomarker_uid,)
                    ).fetchone()[0]
                finally:
                    conn_b.close()
                require(verified_b == 1, "verified=1 did not survive a remote verified=0 overwrite")

            a_docs = {
                row["sync_uid"]: row["id"]
                for row in ok(client_a.get(f"/api/members/{member_id}/documents"))
            }
            b_docs = {
                row["sync_uid"]: row["id"]
                for row in ok(client_b.get(f"/api/members/{b_member_id}/documents"))
            }
            require(set(a_docs) == set(b_docs), "document sets diverged")
            lab_uid = ok(client_a.get(f"/api/members/{member_id}/documents/{lab_doc_id}"))[
                "document"
            ]["sync_uid"]
            dicom_uid = ok(client_a.get(f"/api/members/{member_id}/documents/{dicom_doc_id}"))[
                "document"
            ]["sync_uid"]
            b_lab_doc_id = b_docs[lab_uid]
            b_dicom_doc_id = b_docs[dicom_uid]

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
                "brief": (f"/api/members/{member_id}/brief", f"/api/members/{b_member_id}/brief"),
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
                body_a = comparable(ok(client_a.get(path_a)))
                body_b = comparable(ok(client_b.get(path_b)))
                require(body_a == body_b, f"{label} diverged between device A and device B")

            def uids(body):
                return {row["sync_uid"] for row in body}

            require(
                uids(ok(client_b.get(f"/api/members/{b_member_id}/medications")))
                == {medication["sync_uid"]},
                "medications did not converge",
            )
            require(
                uids(ok(client_b.get(f"/api/members/{b_member_id}/allergies")))
                == {allergy["sync_uid"]},
                "allergies did not converge",
            )
            require(
                uids(ok(client_b.get(f"/api/members/{b_member_id}/conditions")))
                == {condition["sync_uid"]},
                "conditions did not converge",
            )
            require(
                uids(ok(client_b.get(f"/api/members/{b_member_id}/vitals"))) == {vital["sync_uid"]},
                "vitals did not converge",
            )
            require(
                uids(ok(client_b.get(f"/api/members/{b_member_id}/immunizations")))
                == {immunization["sync_uid"]},
                "immunizations did not converge",
            )
            require(
                uids(ok(client_b.get(f"/api/members/{b_member_id}/scenarios")))
                == {scenario["sync_uid"]},
                "scenarios did not converge",
            )

            other = ok(client_b.post("/api/members", json={"name": "Other Synthetic"}), 201)
            require(
                client_b.get(f"/api/members/{other['id']}/documents/{b_lab_doc_id}").status_code
                == 404,
                "cross-member document read was not a 404",
            )
            require(
                client_b.get(
                    f"/api/members/{other['id']}/dicom/studies/{b_dicom_doc_id}"
                ).status_code
                == 404,
                "cross-member DICOM read was not a 404",
            )
            record(
                "4. A -> B replication over UDS, sticky verified=1, all endpoints converged",
                True,
                f"{len(events_a)} events applied; {len(routes)} endpoints identical; cross-member 404",
            )

            # -- 5. Gate #9 round-trip latency benchmark -----------------------
            page_url = f"/api/members/{member_id}/documents/{lab_doc_id}/pages/1"
            frame_url = (
                f"/api/members/{member_id}/dicom/studies/{dicom_doc_id}"
                f"/instances/{instance_id}/pixels"
            )
            # Warm both endpoints before measuring.
            for _ in range(3):
                require(client_a.get(page_url).status_code == 200, "page PNG warm-up failed")
                require(client_a.get(frame_url).status_code == 200, "DICOM frame warm-up failed")

            page_ms: list[float] = []
            frame_ms: list[float] = []
            for index in range(BENCH_ITERATIONS):
                started = time.perf_counter()
                response = client_a.get(page_url)
                page_ms.append((time.perf_counter() - started) * 1000.0)
                require(response.status_code == 200, "page PNG benchmark request failed")

                started = time.perf_counter()
                # The pixels route takes no wl/ww query params; the multi-frame
                # synthetic instance lets the frame index vary instead.
                response = client_a.get(frame_url, params={"frame": index % 3})
                frame_ms.append((time.perf_counter() - started) * 1000.0)
                require(response.status_code == 200, "DICOM frame benchmark request failed")

            ctx["benchmarks"] = {
                "iterations": BENCH_ITERATIONS,
                "pdf_page_png": {
                    "p50_ms": round(percentile(page_ms, 0.50), 3),
                    "p95_ms": round(percentile(page_ms, 0.95), 3),
                    "max_ms": round(max(page_ms), 3),
                },
                "dicom_frame": {
                    "p50_ms": round(percentile(frame_ms, 0.50), 3),
                    "p95_ms": round(percentile(frame_ms, 0.95), 3),
                    "max_ms": round(max(frame_ms), 3),
                },
            }
            record(
                "5. Gate #9 PDF-page / DICOM-frame round-trip latency",
                True,
                f"page p50={ctx['benchmarks']['pdf_page_png']['p50_ms']} ms "
                f"p95={ctx['benchmarks']['pdf_page_png']['p95_ms']} ms; "
                f"frame p50={ctx['benchmarks']['dicom_frame']['p50_ms']} ms "
                f"p95={ctx['benchmarks']['dicom_frame']['p95_ms']} ms",
            )
    finally:
        for engine in (device_a, device_b):
            engine.stop()
    return ctx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="KinDesk Logos live two-engine Phase 4 gate suite (100% synthetic data)."
    )
    parser.add_argument(
        "--keep-vault",
        action="store_true",
        help="keep the throwaway /tmp/kd-gate-* directory for debugging",
    )
    args = parser.parse_args(argv)

    root = Path(tempfile.mkdtemp(prefix="kd-gate-"))
    print(f"KinDesk Logos Phase 4 gate suite — throwaway vault {root}", flush=True)
    benchmarks: dict = {}
    try:
        ctx = run_gate(root)
        benchmarks = ctx.get("benchmarks", {})
    except CheckError as exc:
        record("gate suite aborted", False, str(exc))
    except Exception as exc:  # noqa: BLE001 — surface anything, keep the summary printable
        record("gate suite crashed", False, f"{type(exc).__name__}: {exc}")
    finally:
        if args.keep_vault:
            print(f"keeping throwaway vault {root}", flush=True)
        else:
            shutil.rmtree(root, ignore_errors=True)

    failures = [name for name, ok_, _ in RESULTS if not ok_]
    summary = {
        "checks": [{"name": name, "ok": ok_, "detail": detail} for name, ok_, detail in RESULTS],
        "passed": len(RESULTS) - len(failures),
        "failed": len(failures),
        "benchmarks": benchmarks,
    }
    print()
    print(f"GATE_SUMMARY_JSON: {json.dumps(summary, sort_keys=True)}", flush=True)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
