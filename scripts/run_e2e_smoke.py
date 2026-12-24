#!/usr/bin/env python3
"""KinDesk live E2E smoke test.

Drives a RUNNING KinDesk server over real HTTP through the full household
journey:

  a)  SPA serving + strict CSP + JSON-404 API guard
  b)  auth gate (401) + HttpOnly session cookie login
  c)  /api/system/status vault modes (0700/0600) + live LLM tier probes
  d)  temporary synthetic member creation
  e)  lab PDF upload -> LLM extraction -> LOINC biomarkers -> page PNG ->
      inline verify (original_ai_value preserved) -> FHIR R4 bundle
  f)  encrypted PDF: password_required -> wrong-password 400 -> RAM unlock ->
      completion -> password-persistence scan of DB + vault files
  g)  synthetic chest-radiograph teaching PNG: vision walkthrough summary
  h)  Ask KinDesk SSE: 0 ms emergency pre-check (112/108/911) + agentic
      streaming chat with tool calls
  i)  overview + 1-page brief payloads
  j)  cascade delete of the synthetic member (vault stays clean)
  k)  in-process LLMRouter failover check: unreachable primary/secondary ->
      local Ollama ``gemma4:e4b`` fallback serves the completion

PRIVACY: 100% synthetic data only — never reads any real PHI vault.
The household passphrase comes from --passphrase / $KINDESK_AUTH_PASSPHRASE /
.env and is NEVER printed.

Usage:
    .venv/bin/python scripts/run_e2e_smoke.py \
        [--base-url http://127.0.0.1:8770] \
        [--passphrase SECRET] [--db-path /path/to/kindesk.db]

Exits 0 only if every check passes.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_VENV_PY = REPO_ROOT / ".venv" / "bin" / "python"


def _ensure_deps() -> None:
    """Re-exec under the project venv when started with a bare interpreter."""
    try:
        import httpx  # noqa: F401
        import pymupdf  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError:
        if _VENV_PY.exists() and Path(sys.executable).resolve() != _VENV_PY.resolve():
            os.execv(str(_VENV_PY), [str(_VENV_PY), str(Path(__file__).resolve()), *sys.argv[1:]])
        raise


_ensure_deps()

import httpx  # noqa: E402

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Optional synthetic PDF fixture override via env; otherwise an equivalent
# multi-biomarker PDF is generated in memory below.
SAMPLE_LAB_PDF = Path(os.environ.get("KINDESK_SAMPLE_LAB_PDF", "")) if os.environ.get("KINDESK_SAMPLE_LAB_PDF") else None
ENCRYPTED_PASSWORD = "TestDob1990"
WRONG_PASSWORD = "WrongPass-2026!"
VALID_TIERS = ("primary", "secondary", "fallback")
TERMINAL_DOC_STATES = ("completed", "failed", "not_analyzed", "password_required")
EMERGENCY_BUDGET_MS = 200.0

RESULTS: list[tuple[str, bool, str]] = []


class CheckError(RuntimeError):
    """A smoke assertion failed."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise CheckError(message)


def note(msg: str) -> None:
    print(f"    · {msg}", flush=True)


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)


# ---------------------------------------------------------------------------
# Synthetic fixtures (100% fake data, generated in RAM)
# ---------------------------------------------------------------------------


def make_synthetic_lab_pdf() -> bytes:
    """Realistic multi-biomarker synthetic lab report (in-memory PyMuPDF)."""
    import pymupdf

    lines = [
        "SYNTHETIC FAMILY HEALTH LAB — E2E SMOKE FIXTURE, NOT REAL DATA",
        "Patient Name: E2E Synthetic Patient",
        "Age/Sex: 36 Yrs / Male",
        "Sample Collected on: 05/06/2026",
        "Reported on: 05/06/2026",
        "Provider: Synthetic Diagnostics Centre (test fixture)",
        "",
        "TEST                              VALUE     UNIT      REF. RANGE",
        "Hemoglobin                        13.9      g/dL      13.0 - 17.0",
        "Total Leucocyte Count (TLC)       7400      /cumm     4000 - 11000",
        "Platelet Count                    262000    /cumm     150000 - 410000",
        "Serum Creatinine                  0.95      mg/dL     0.7 - 1.3",
        "Fasting Blood Sugar (FBS)         99        mg/dL     70 - 100",
        "HbA1c                             5.6       %         4.0 - 6.0",
        "Total Cholesterol                 188       mg/dL     < 200",
        "HDL Cholesterol                   46        mg/dL     > 40",
        "LDL Cholesterol                   118       mg/dL     < 100",
        "Triglycerides                     142       mg/dL     < 150",
        "TSH                               2.4       uIU/mL    0.4 - 4.0",
        "Vitamin D (25-OH)                 33        ng/mL     30 - 100",
        "Vitamin B12                       468       pg/mL     200 - 900",
        "Serum Uric Acid                   5.4       mg/dL     3.4 - 7.0",
        "Sodium                            140       mmol/L    135 - 145",
        "Potassium                         4.1       mmol/L    3.5 - 5.1",
    ]
    doc = pymupdf.open()
    page = doc.new_page()
    y = 56
    for line in lines:
        page.insert_text((36, y), line, fontsize=9, fontname="cour")
        y += 16
    data = doc.tobytes()
    doc.close()
    return data


def make_encrypted_pdf(password: str) -> bytes:
    """AES-256 encrypted synthetic lab PDF (user password required to open)."""
    import pymupdf

    lines = [
        "SYNTHETIC ENCRYPTED LAB REPORT — E2E SMOKE FIXTURE, NOT REAL DATA",
        "Patient Name: E2E Synthetic Patient",
        "Hemoglobin 14.2 g/dL",
        "Fasting Blood Sugar (FBS) 104 mg/dL",
        "HbA1c 5.9 %",
        "Serum Creatinine 1.02 mg/dL",
        "Total Cholesterol 205 mg/dL",
    ]
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((56, y), line, fontsize=10)
        y += 20
    data = doc.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="synthetic-owner-pw",
        user_pw=password,
    )
    doc.close()
    return data


def make_chest_xray_png() -> bytes:
    """Synthetic teaching chest radiograph fixture drawn with Pillow (RAM)."""
    from PIL import Image, ImageDraw

    width, height = 720, 860
    img = Image.new("L", (width, height), 12)
    draw = ImageDraw.Draw(img)

    # Lung fields.
    for cx in (width // 2 - 150, width // 2 + 150):
        draw.ellipse([cx - 130, 150, cx + 130, 620], fill=70, outline=110, width=3)
    # Spine, clavicles, heart silhouette.
    draw.rectangle([width // 2 - 14, 120, width // 2 + 14, 760], fill=150)
    draw.line([width // 2 - 240, 150, width // 2 - 20, 190], fill=170, width=8)
    draw.line([width // 2 + 240, 150, width // 2 + 20, 190], fill=170, width=8)
    draw.ellipse([width // 2 - 40, 430, width // 2 + 190, 680], fill=120)
    # Ribs.
    for i in range(7):
        yy = 200 + i * 62
        draw.arc([80, yy, width // 2 - 10, yy + 90], 200, 340, fill=160, width=4)
        draw.arc([width // 2 + 10, yy, width - 80, yy + 90], 200, 340, fill=160, width=4)
    # Captions so no downstream system can mistake this for real imagery.
    draw.text((40, 30), "SYNTHETIC TEACHING CXR - E2E SMOKE FIXTURE", fill=235)
    draw.text((40, height - 44), "NOT REAL PATIENT DATA - NO DIAGNOSIS", fill=235)

    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def resolve_passphrase(cli_value: str | None) -> str | None:
    """--passphrase > $KINDESK_AUTH_PASSPHRASE > .env. Never printed."""
    if cli_value:
        return cli_value
    env_value = os.environ.get("KINDESK_AUTH_PASSPHRASE")
    if env_value:
        return env_value
    env_file = REPO_ROOT / ".env"
    if env_file.is_file():
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line.startswith("KINDESK_AUTH_PASSPHRASE="):
                value = line.split("=", 1)[1].strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                return value or None
    return None


def poll_until_completed(client: httpx.Client, member_id: str, doc_id: str, timeout_s: float, label: str) -> dict:
    """Poll the JSON status endpoint until the document reaches a terminal state."""
    deadline = time.monotonic() + timeout_s
    last_stage = None
    while time.monotonic() < deadline:
        resp = client.get(f"/api/members/{member_id}/documents/{doc_id}/status")
        resp.raise_for_status()
        payload = resp.json()
        status = payload["document"]["status"]
        stage = (payload.get("job") or {}).get("stage")
        if stage != last_stage:
            note(f"{label}: status={status} stage={stage}")
            last_stage = stage
        if status in TERMINAL_DOC_STATES:
            return payload
        time.sleep(2.0)
    raise CheckError(f"{label}: ingestion did not finish within {timeout_s:.0f}s")


def sse_chat(client: httpx.Client, member_id: str, message: str) -> list[tuple[str | None, dict, float]]:
    """POST the chat and collect (event, data, ms-since-request-start) triples."""
    events: list[tuple[str | None, dict, float]] = []
    t0 = time.perf_counter()
    with client.stream("POST", f"/api/members/{member_id}/chat", json={"message": message}) as resp:
        resp.raise_for_status()
        event_type: str | None = None
        for line in resp.iter_lines():
            if line.startswith("event:"):
                event_type = line[len("event:") :].strip()
            elif line.startswith("data:"):
                raw = line[len("data:") :].strip()
                try:
                    payload = json.loads(raw)
                except ValueError:
                    payload = {"raw": raw}
                events.append((event_type, payload, (time.perf_counter() - t0) * 1000.0))
    return events


def scan_for_password(db_path: Path, password: str) -> None:
    """Fail if the PDF password appears anywhere in the SQLite DB or vault files."""
    needle = password.encode("utf-8")
    vault_root = db_path.parent
    candidates = [db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")]
    candidates.extend(p for p in sorted(vault_root.rglob("*")) if p.is_file())
    scanned = 0
    for path in candidates:
        try:
            if not path.is_file() or path.stat().st_size > 64 * 1024 * 1024:
                continue
            blob = path.read_bytes()
        except OSError:
            continue
        scanned += 1
        if needle in blob:
            raise CheckError(f"PDF password persisted on disk at {path} — RAM-only guarantee violated")
    note(f"scanned {scanned} vault file(s) incl. DB/WAL for password persistence — clean")


def print_summary() -> int:
    width = max((len(name) for name, _, _ in RESULTS), default=10)
    bar = "=" * (width + 30)
    print()
    print(bar)
    print("KinDesk E2E smoke — PASS/FAIL summary")
    print(bar)
    for name, ok, detail in RESULTS:
        print(f"  [{'PASS' if ok else 'FAIL'}]  {name.ljust(width)}")
        if detail:
            print(f"          {detail[:400]}")
    failures = sum(1 for _, ok, _ in RESULTS if not ok)
    print("-" * (width + 30))
    print(f"  {len(RESULTS) - failures}/{len(RESULTS)} checks passed")
    return 0 if failures == 0 else 1


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="KinDesk live E2E smoke test (100% synthetic data).",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8770", help="running KinDesk server URL")
    parser.add_argument("--passphrase", default=None, help="household passphrase (default: $KINDESK_AUTH_PASSPHRASE or .env)")
    parser.add_argument("--db-path", default=None, type=Path, help="SQLite DB path enabling the password-persistence scan")
    parser.add_argument("--poll-timeout", default=300, type=int, help="seconds to wait per ingestion job (default 300)")
    args = parser.parse_args(argv)

    base_url = args.base_url.rstrip("/")
    db_path: Path | None = args.db_path
    poll_timeout = float(args.poll_timeout)
    ctx: dict = {}

    client = httpx.Client(
        base_url=base_url,
        timeout=httpx.Timeout(connect=10.0, read=330.0, write=60.0, pool=10.0),
    )

    # -- preflight ----------------------------------------------------------
    print(f"KinDesk E2E smoke → {base_url}", flush=True)
    try:
        health = client.get("/api/health", timeout=5.0)
    except httpx.HTTPError as exc:
        print(
            f"ERROR: cannot reach KinDesk at {base_url} ({exc}).\n"
            "Start the server first, e.g.:\n"
            f"  cd {REPO_ROOT} && .venv/bin/uvicorn backend.main:app --host 0.0.0.0 --port 8770\n"
            "(or install scripts/kindesk.service.template as a systemd --user unit — see README.md)"
        )
        return 2
    require(health.status_code == 200, f"/api/health -> {health.status_code}")

    auth_status = client.get("/api/auth/status").json()
    auth_disabled = bool(auth_status.get("auth_disabled"))
    passphrase = None
    if not auth_disabled:
        passphrase = resolve_passphrase(args.passphrase)
        if not passphrase:
            print(
                "ERROR: household passphrase required but not provided.\n"
                "Pass --passphrase, set KINDESK_AUTH_PASSPHRASE, or add it to .env."
            )
            return 2

    def member_id() -> str:
        mid = ctx.get("member_id")
        if not mid:
            raise CheckError("no synthetic member available (creation step failed)")
        return mid

    # -- a) SPA serving ------------------------------------------------------
    def step_a() -> str:
        resp = client.get("/")
        require(resp.status_code == 200, f"GET / -> {resp.status_code}")
        require("text/html" in resp.headers.get("content-type", ""), f"GET / content-type {resp.headers.get('content-type')!r}")
        require(b'id="root"' in resp.content, "GET / did not serve the built SPA index.html")
        csp = resp.headers.get("content-security-policy", "")
        require("default-src 'self'" in csp and "script-src 'self'" in csp, f"strict CSP missing/incomplete on /: {csp[:100]!r}")
        resp = client.get("/print-brief/test")
        require(resp.status_code == 200 and b'id="root"' in resp.content, f"SPA fallback for /print-brief/test -> {resp.status_code}")
        resp = client.get("/api/does-not-exist")
        require(resp.status_code == 404, f"unknown API path -> {resp.status_code} (expected 404)")
        require("application/json" in resp.headers.get("content-type", ""), "unknown API 404 is not JSON — HTML leaked!")
        resp.json()
        return "SPA + print-brief fallback + JSON-404 API guard + strict CSP verified"

    # -- b) auth gate ---------------------------------------------------------
    def step_b() -> str:
        if auth_disabled:
            return "KINDESK_AUTH_DISABLED=true — login cookie assertions skipped"
        resp = client.get("/api/members")
        require(resp.status_code == 401, f"unauthenticated /api/members -> {resp.status_code} (expected 401)")
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        require(resp.status_code == 200, f"login -> {resp.status_code}")
        set_cookie = resp.headers.get("set-cookie", "")
        require("kindesk_session=" in set_cookie, "login did not set a kindesk_session cookie")
        require("httponly" in set_cookie.lower(), "session cookie missing HttpOnly")
        attrs = {part.strip().lower().split("=", 1)[0] for part in set_cookie.split(";")[1:]}
        if base_url.startswith("http://"):
            require("secure" not in attrs, "Secure flag set on a plain-HTTP deploy (expected only under HTTPS)")
        return "401 gate enforced; HttpOnly session cookie issued (no Secure on plain HTTP)"

    # -- c) system status -----------------------------------------------------
    def step_c() -> str:
        resp = client.get("/api/system/status")
        require(resp.status_code == 200, f"system status -> {resp.status_code}")
        payload = resp.json()
        vault = payload.get("vault") or {}

        def octal(value: object, expected: int) -> bool:
            """Accept '700' or '0700' style octal mode strings."""
            try:
                return int(str(value), 8) == expected
            except (TypeError, ValueError):
                return False

        require(octal(vault.get("dir_mode"), 0o700), f"vault dir mode {vault.get('dir_mode')!r} != 0700")
        require(octal(vault.get("files_dir_mode"), 0o700), f"files dir mode {vault.get('files_dir_mode')!r} != 0700")
        require(octal(vault.get("db_mode"), 0o600), f"db mode {vault.get('db_mode')!r} != 0600")
        llm = payload.get("llm") or {}
        for tier_name in ("primary", "secondary", "fallback"):
            probe = llm.get(tier_name) or {}
            note(
                f"LLM {tier_name:<9} {str(probe.get('status')):<8} "
                f"model={probe.get('model')} latency={probe.get('latency_ms')}ms url={probe.get('url')}"
            )
        require(llm.get("active_tier") in VALID_TIERS, f"active_tier {llm.get('active_tier')!r} unexpected")
        return f"vault 0700/0600 verified; active tier '{llm.get('active_tier')}'"

    # -- d) synthetic member ----------------------------------------------------
    def step_d() -> str:
        resp = client.post(
            "/api/members",
            json={
                "name": "E2E Synthetic Patient",
                "relationship": "synthetic-smoke",
                "birth_year": 1990,
                "sex_at_birth": "male",
            },
        )
        require(resp.status_code == 201, f"create member -> {resp.status_code}: {resp.text[:200]}")
        member = resp.json()
        mid = member.get("id") or (member.get("member") or {}).get("id")
        require(mid, f"create member response has no id: {member}")
        ctx["member_id"] = mid
        return f"member {mid} created (male, birth year 1990)"

    # -- e) lab PDF end-to-end ---------------------------------------------------
    def step_e() -> str:
        mid = member_id()
        if SAMPLE_LAB_PDF is not None and SAMPLE_LAB_PDF.is_file():
            data = SAMPLE_LAB_PDF.read_bytes()
            filename = SAMPLE_LAB_PDF.name
            source = "repo synthetic sample"
        else:
            data = make_synthetic_lab_pdf()
            filename = "synthetic_multimarker_labs.pdf"
            source = "in-memory PyMuPDF synthetic"
        resp = client.post(f"/api/members/{mid}/documents", files={"file": (filename, data, "application/pdf")})
        require(resp.status_code == 201, f"lab PDF upload -> HTTP {resp.status_code}: {resp.text[:200]}")
        payload = resp.json()
        doc_id = payload["document"]["id"]
        require(payload.get("status") != "password_required", "unencrypted PDF unexpectedly reported password_required")
        note(f"uploaded {source} lab PDF ({len(data)} bytes); polling ingestion…")
        final = poll_until_completed(client, mid, doc_id, poll_timeout, "lab PDF")
        document = final["document"]
        require(document["status"] == "completed", f"ingestion ended '{document['status']}': {document.get('error_message')}")
        tier = document.get("llm_tier_used")
        require(tier in VALID_TIERS, f"llm_tier_used={tier!r} is not primary/secondary/fallback")

        resp = client.get(f"/api/members/{mid}/documents/{doc_id}")
        require(resp.status_code == 200, f"document detail -> {resp.status_code}")
        biomarkers = resp.json().get("biomarkers") or []
        require(biomarkers, "extraction produced zero biomarkers")
        coded = [b for b in biomarkers if b.get("loinc_code")]
        require(coded, "no biomarkers carry a normalized LOINC code")
        first = coded[0]
        note(
            f"tier='{tier}'; {len(biomarkers)} biomarkers, {len(coded)} LOINC-coded; e.g. "
            f"{first.get('display_name')} = {first.get('value_num')} {first.get('unit')} [{first['loinc_code']}]"
        )

        resp = client.get(f"/api/members/{mid}/documents/{doc_id}/pages/1")
        require(resp.status_code == 200, f"page 1 -> {resp.status_code}")
        require(resp.content.startswith(b"\x89PNG\r\n\x1a\n"), "page 1 is not a PNG")

        target = next((b for b in biomarkers if b.get("value_num") is not None), biomarkers[0])
        resp = client.patch(f"/api/members/{mid}/biomarkers/{target['id']}", json={})
        require(resp.status_code == 200, f"biomarker PATCH -> {resp.status_code}: {resp.text[:200]}")
        updated = resp.json()
        require(updated.get("verified") == 1, "PATCH did not set verified=1")
        original = updated.get("original_ai_value")
        require(original, "original_ai_value not preserved after verification")
        try:
            parsed_original = json.loads(original)
        except ValueError:
            parsed_original = None
        require(isinstance(parsed_original, dict), "original_ai_value is not a JSON snapshot")
        if target.get("value_num") is not None:
            require(
                parsed_original.get("value_num") == target.get("value_num"),
                f"original_ai_value lost the AI value: {parsed_original.get('value_num')} != {target.get('value_num')}",
            )

        resp = client.get(f"/api/members/{mid}/documents/{doc_id}/fhir")
        require(resp.status_code == 200, f"FHIR export -> {resp.status_code}")
        bundle = resp.json()
        require(bundle.get("resourceType") == "Bundle", f"FHIR resourceType {bundle.get('resourceType')!r}")
        require(bundle.get("type") == "collection", f"FHIR bundle type {bundle.get('type')!r} != collection")
        entries = bundle.get("entry") or []  # FHIR R4 Bundle key is "entry"
        kinds = {(entry.get("resource") or {}).get("resourceType") for entry in entries}
        require({"Patient", "DiagnosticReport", "Observation"} <= kinds, f"FHIR bundle missing kinds: {sorted(map(str, kinds))}")
        loinc_seen = any(
            coding.get("system") == "http://loinc.org"
            for entry in entries
            if (entry.get("resource") or {}).get("resourceType") == "Observation"
            for coding in (((entry.get("resource") or {}).get("code") or {}).get("coding") or [])
        )
        require(loinc_seen, "FHIR Observations carry no LOINC codings")
        return f"{len(biomarkers)} biomarkers via tier '{tier}'; page PNG, verify+preserve, FHIR R4 collection all OK"

    # -- f) encrypted PDF RAM unlock ---------------------------------------------
    def step_f() -> str:
        mid = member_id()
        encrypted = make_encrypted_pdf(ENCRYPTED_PASSWORD)
        resp = client.post(
            f"/api/members/{mid}/documents",
            files={"file": ("encrypted_synthetic_labs.pdf", encrypted, "application/pdf")},
        )
        require(resp.status_code == 201, f"encrypted upload -> HTTP {resp.status_code}: {resp.text[:200]}")
        payload = resp.json()
        doc_id = payload["document"]["id"]
        require(payload.get("status") == "password_required", f"expected status password_required, got {payload.get('status')!r}")
        require(payload["document"].get("status") == "password_required", "document row not parked at password_required")
        note("encrypted PDF parked at password_required (blob stored encrypted; password RAM-only)")

        resp = client.post(f"/api/members/{mid}/documents/{doc_id}/unlock", json={"password": WRONG_PASSWORD})
        require(resp.status_code == 400, f"wrong-password unlock -> HTTP {resp.status_code} (expected 400)")
        require(resp.json().get("password_required") is True, "wrong-password response lacks password_required:true")

        resp = client.post(f"/api/members/{mid}/documents/{doc_id}/unlock", json={"password": ENCRYPTED_PASSWORD})
        require(resp.status_code == 200, f"correct unlock -> HTTP {resp.status_code}: {resp.text[:200]}")
        final = poll_until_completed(client, mid, doc_id, poll_timeout, "encrypted PDF")
        document = final["document"]
        require(document["status"] == "completed", f"unlocked ingestion ended '{document['status']}': {document.get('error_message')}")
        require(document.get("llm_tier_used") in VALID_TIERS, f"llm_tier_used={document.get('llm_tier_used')!r} unexpected")

        resp = client.get(f"/api/members/{mid}/documents/{doc_id}")
        biomarkers = (resp.json().get("biomarkers") or []) if resp.status_code == 200 else []
        require(biomarkers, "unlocked PDF produced zero biomarkers")
        detail = f"{len(biomarkers)} biomarkers via tier '{document.get('llm_tier_used')}'"
        if db_path is not None:
            scan_for_password(db_path, ENCRYPTED_PASSWORD)
            detail += "; password absent from SQLite DB + vault files"
        else:
            detail += "; re-run with --db-path to also scan for password persistence"
        return detail

    # -- g) scan vision walkthrough ------------------------------------------------
    def step_g() -> str:
        mid = member_id()
        png = make_chest_xray_png()
        resp = client.post(
            f"/api/members/{mid}/documents",
            files={"file": ("synthetic_teaching_cxr.png", png, "image/png")},
            data={"kind": "scan"},
        )
        require(resp.status_code == 201, f"scan upload -> HTTP {resp.status_code}: {resp.text[:200]}")
        doc_id = resp.json()["document"]["id"]
        note("synthetic teaching CXR uploaded (kind=scan); polling vision walkthrough…")
        final = poll_until_completed(client, mid, doc_id, poll_timeout, "scan")
        document = final["document"]
        require(document["status"] == "completed", f"scan ingestion ended '{document['status']}': {document.get('error_message')}")
        require(document.get("llm_tier_used") in VALID_TIERS, f"llm_tier_used={document.get('llm_tier_used')!r} unexpected")
        # The status payload omits summary/trace — read them from full detail.
        resp = client.get(f"/api/members/{mid}/documents/{doc_id}")
        require(resp.status_code == 200, f"document detail -> {resp.status_code}")
        detail = resp.json()
        doc_row = detail.get("document") or {}
        summary = (doc_row.get("summary") or "").strip()
        structured_notes = detail.get("structured_notes") or []
        trace = (doc_row.get("reasoning_trace") or "").strip()
        require(structured_notes or trace, "vision walkthrough left neither structured notes nor a reasoning trace")
        return (
            f"summary {len(summary)} chars; {len(structured_notes)} structured card(s); "
            f"reasoning trace {'yes' if trace else 'no'}; tier '{document.get('llm_tier_used')}'"
        )

    # -- h) chat SSE ----------------------------------------------------------------
    def step_h1() -> str:
        mid = member_id()
        events = sse_chat(client, mid, "I have crushing chest pain right now")
        emergencies = [(payload, elapsed) for (etype, payload, elapsed) in events if etype == "emergency"]
        require(emergencies, f"no 'emergency' event in SSE stream (got {[e for e, _, _ in events]})")
        payload, elapsed_ms = emergencies[0]
        require(elapsed_ms < EMERGENCY_BUDGET_MS, f"emergency banner arrived after {elapsed_ms:.0f} ms (must be < {EMERGENCY_BUDGET_MS:.0f} ms)")
        numbers = {num for hotline in payload.get("hotlines", []) for num in hotline.get("numbers", [])}
        require({"112", "108", "911"} <= numbers, f"emergency hotlines incomplete: {sorted(numbers)}")
        dones = [p for (etype, p, _) in events if etype == "done"]
        require(dones and dones[0].get("emergency") is True, "stream did not close with an emergency done")
        require(not any(etype == "token" for etype, _, _ in events), "emergency path must not stream LLM tokens")
        return f"banner in {elapsed_ms:.0f} ms; hotlines 112/108/911 present; zero LLM calls"

    def step_h2() -> str:
        mid = member_id()
        events = sse_chat(client, mid, "What are my latest lab results and what is my eGFR?")
        errors = [p for (etype, p, _) in events if etype == "error"]
        require(not errors, f"chat stream emitted error: {errors[0] if errors else ''}")
        streamed = "".join(p.get("text", "") for (etype, p, _) in events if etype == "token")
        require(streamed.strip(), "agentic chat streamed zero tokens")
        require(any(etype == "done" for etype, _, _ in events), "chat stream never emitted 'done'")
        tiers = sorted({p.get("tier") for (etype, p, _) in events if etype == "tier" and p.get("tier")})
        tool_calls = sum(1 for etype, _, _ in events if etype == "tool_call")
        note(f"streamed {len(streamed)} chars; tiers={tiers or ['?']}; tool calls={tool_calls}")
        return f"{len(streamed)} streamed chars + done; {tool_calls} server-bound tool call(s)"

    # -- i) overview + brief ------------------------------------------------------------
    def step_i() -> str:
        mid = member_id()
        resp = client.get(f"/api/members/{mid}/overview")
        require(resp.status_code == 200, f"overview -> {resp.status_code}")
        overview = resp.json()
        require(overview.get("hero_headline"), "overview missing hero headline")
        require(isinstance(overview.get("key_markers"), list), "overview missing key_markers")
        require(overview.get("recent_documents"), "overview missing recent documents")
        resp = client.get(f"/api/members/{mid}/brief")
        require(resp.status_code == 200, f"brief -> {resp.status_code}")
        brief = resp.json()
        require(brief.get("hai_def_notice"), "brief missing HAI-DEF notice")
        require(brief.get("biomarker_trends"), "brief missing biomarker trends")
        note(f"hero: {str(overview.get('hero_headline'))[:100]}")
        return f"overview ('{str(overview.get('hero_headline'))[:70]}') + brief with {len(brief['biomarker_trends'])} trend group(s)"

    # -- j) cleanup -------------------------------------------------------------------------
    def step_j() -> str:
        mid = ctx.get("member_id")
        if not mid:
            return "SKIPPED — no member was created upstream; nothing to clean"
        resp = client.delete(f"/api/members/{mid}")
        require(resp.status_code == 200, f"DELETE member -> {resp.status_code}")
        require(resp.json().get("deleted") is True, f"delete response: {resp.json()}")
        resp = client.get(f"/api/members/{mid}")
        require(resp.status_code == 404, f"member {mid} still reachable after delete ({resp.status_code})")
        ctx.pop("member_id", None)
        return "cascade delete verified (member GET -> 404); production vault untouched"

    # -- k) live failover ----------------------------------------------------------------------
    def step_k() -> str:
        from backend.config import Settings
        from backend.llm_router import LLMRouter

        settings = Settings(
            primary_llm_url="http://127.0.0.1:19999/v1",  # deliberately unreachable
            secondary_llm_url="http://127.0.0.1:8103/v1",  # deliberately unreachable here
            fallback_llm_url="http://127.0.0.1:11434/v1",
            fallback_llm_model="gemma4:e4b",
        )
        router = LLMRouter(settings)
        result = asyncio.run(
            router.chat_completion(
                [{"role": "user", "content": "Reply with exactly one word: OK"}],
                max_tokens=32,
                temperature=0.0,
            )
        )
        note(f"failover chain reason: {router.last_failover_reason}")
        require(result.get("tier") == "fallback", f"expected automatic failover to 'fallback', got {result.get('tier')!r}")
        require(bool((result.get("content") or "").strip()), "fallback tier returned empty content")
        return f"served by '{result.get('model')}' via the 'fallback' tier (local Ollama)"

    def run_step(label: str, fn) -> None:
        try:
            detail = fn() or ""
            record(label, True, detail)
        except CheckError as exc:
            record(label, False, str(exc))
        except httpx.HTTPError as exc:
            record(label, False, f"http error: {exc}")
        except Exception as exc:  # noqa: BLE001 — surface anything, keep the run going
            record(label, False, f"{type(exc).__name__}: {exc}")

    print("[preflight] server reachable; running checks…", flush=True)
    run_step("a. SPA serving + strict CSP + JSON-404 API guard", step_a)
    run_step("b. auth gate + HttpOnly session cookie", step_b)
    run_step("c. system status: vault modes + LLM tier probes", step_c)
    run_step("d. create synthetic member", step_d)
    try:
        run_step("e. lab PDF upload → extraction → LOINC → verify → FHIR", step_e)
        run_step("f. encrypted PDF: password_required → RAM unlock → no persistence", step_f)
        run_step("g. synthetic scan: vision walkthrough summary", step_g)
        run_step("h1. emergency pre-check SSE (<200 ms, 112/108/911)", step_h1)
        run_step("h2. agentic chat SSE: tokens + done", step_h2)
        run_step("i. overview + 1-page brief", step_i)
    finally:
        run_step("j. delete synthetic member (cleanup)", step_j)
    run_step("k. live LLM failover → local Ollama gemma4:e4b", step_k)
    client.close()
    return print_summary()


if __name__ == "__main__":
    sys.exit(main())
