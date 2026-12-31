# KinDesk architecture

KinDesk is a single-process, single-port web application. One `uvicorn` process serves the
JSON/SSE API, the built React 19 SPA, and a local SQLite vault. Nothing leaves the machine
unless you point a model tier at a remote host yourself, or set up backups and an optional
heartbeat URL.

```
                    ┌──────────────────── Local Linux host ────────────────────┐
  browser ────────► │  uvicorn  (single port, default 8770)                    │
  LAN / VPN / TLS   │  ├─ FastAPI  /api/*   (JSON + SSE)                       │
  reverse proxy     │  ├─ Static React 19 SPA  (frontend/dist, SPA fallback)   │
                    │  ├─ SecurityHeadersMiddleware (strict CSP)               │
                    │  ├─ SQLite vault  data/kindesk.db   (WAL + FTS5, 0600)   │
                    │  └─ Ingestion worker  (crash-safe SQLite job queue)      │
                    │            │                                             │
                    │            ▼   Multi-tier LLM router (auto failover)     │
                    │  Tier 1  primary         vision + thinking + tools       │
                    │  Tier 2  secondary       vision + thinking + tools       │
                    │  Tier 2b chat fallback   chat only (optional)            │
                    │  Tier 3  Ollama fallback text only                       │
                    └──────────────────────────────────────────────────────────┘
```

Source layout: `backend/` (FastAPI app, routers, ingestion, router, agent), `frontend/`
(React 19 + Vite + Tailwind v4), `scripts/` (systemd template, E2E smoke), `tests/` (offline
pytest suite). See [`AGENTS.md`](../AGENTS.md) for the module map.

---

## 1. Process lifecycle

`backend/main.py` builds the app in `create_app()`:

1. **Lifespan startup**
   - `_validate_auth_settings()` — fails closed unless the passphrase is unique and ≥ 8
     characters (or auth is explicitly disabled for loopback development).
   - `init_vault()` — `os.umask(0o077)` and creates `data/`, `data/files/`, `data/tmp/` at `0700`.
   - `init_db()` — schema creation, pre-schema `ALTER TABLE` migrations, idempotent backfills.
   - `seed_guidelines_fts()` — curated offline guideline library (idempotent).
   - Load any stored per-device AI server setting (`app_settings`) and apply it to the LLM router.
   - `IngestionWorker.start()` — resumes any job left in `running` by a crash as `queued`.
2. **Routing** — every `/api/*` router is registered **before** the SPA fallback, so unknown
   `/api/*` paths always return JSON `404`, never HTML.
3. **SPA serving** — mounted only when `frontend/dist/index.html` exists. Static files are
   resolved with a `relative_to(dist_root)` guard, so path traversal cannot escape `dist`.
4. **API docs** — `/docs`, `/redoc`, and `/openapi.json` exist only when
   `KINDESK_ENABLE_API_DOCS=true` (default `false`).

## 2. Vault schema (`backend/db.py`)

SQLite in WAL mode with `PRAGMA foreign_keys = ON`. All tables are created in `_SCHEMA`;
columns added after a release are applied by `PRAGMA table_info(...)` + `ALTER TABLE`
**before** `conn.executescript(_SCHEMA)`, so old vaults upgrade in place.

| Table | Purpose |
| --- | --- |
| `members` | Household members: name, relationship, birth year / DOB, sex at birth, blood group, avatar colour, legacy `*_json` clinical lists, demo flag |
| `documents` | One row per uploaded file: kind, modality, title, original filename, MIME type, file UUID, SHA-256, page count, report date, extracted patient name + mismatch flags, summary, structured notes, reasoning trace, provider org, status, error, LLM tier used |
| `document_pages` | Rendered page images (`image_relpath`) and extracted text per page |
| `biomarkers` | Extracted lab values: canonical key, display/raw name, LOINC code, numeric/text value, comparator, unit + UCUM code, raw value/unit, reference range, status, page number, observed date, `verified`, `original_ai_value` |
| `ingestion_jobs` | Crash-safe queue: state, stage, progress, error, attempts |
| `chat_messages` | Per-member chat history with thinking text, tool traces, and tier used |
| `app_settings` | Per-device key/value settings (`ai_server` JSON: URL, model, vision flag); never synced |
| `medications` | Normalized medications (active flag, dose, condition link) |
| `allergies` | Normalized allergies |
| `conditions` | Long-term conditions with `course` (`chronic` / `acute` / `recurrent`) and tracked biomarkers |
| `vitals` | Normalized vitals by kind and observation time |
| `immunizations` | Vaccination records (antigens, dose, dates) feeding the schedule engine |
| `scenarios` | Clinical episodes, optionally linked to a condition |
| `scenario_documents` | Join table: episode ↔ document |
| `condition_documents` | Join table: condition ↔ document |
| `dicom_studies` | DICOM study metadata per document |
| `dicom_series` | Series metadata (modality, description, instance counts) |
| `dicom_instances` | Per-instance metadata and on-disk pixel paths |
| `sync_*`, `blob_refs`, `file_fetch_approvals` | Change history and file state for the Logos Basecamp edition; empty in a KinDesk that never syncs. See [`basecamp.md`](basecamp.md) |
| `guidelines_fts` | FTS5 virtual table of curated educational guideline summaries |
| `documents_fts` | FTS5 virtual table over document text, kept in sync on upload, unlock, extraction, patch, delete, and member deletion |

Condition ↔ document linkage is resolved in one place (`condition_document_ids`,
`enrich_conditions`) and reused by every router, so a document counts as linked through
`condition_documents`, `conditions.document_id`, **or** an episode whose
`scenarios.condition_id` points at the condition.

Deleting a member cascades DB rows, removes `data/files/<member_id>/`, and runs
`PRAGMA wal_checkpoint(TRUNCATE)` so deleted data does not linger in the WAL.

## 3. Multi-tier LLM router (`backend/llm_router.py`)

Tiers are built from `KINDESK_*` settings by `tiers_from_settings()`:

| Tier | Name | Capabilities | Notes |
| --- | --- | --- | --- |
| 1 | `primary` | vision + thinking + tools | GPU host (vLLM / llama.cpp) |
| 2 | `secondary` | vision + thinking + tools | Optional second local server |
| 2b | `chat_fallback` | tools + thinking, **no vision** | Optional; excluded from non-chat work; disabled when its URL is empty |
| 3 | `fallback` | tools only, text-only | Local Ollama; chat strips image parts when degrading |

**Failover** triggers on `ConnectTimeout`, `ConnectError`, `ReadTimeout`, read/write/pool
errors, `RemoteProtocolError`, HTTP 5xx, and — on any non-final tier — HTTP 404 (model not
deployed there). For chat, vision requests try vision tiers first and then fall back to
text-only tiers with image parts removed; document extraction with `require_vision=True` only
uses vision-capable tiers and raises `LLMUnavailableError` when none are reachable. Active tier,
last failover timestamp and reason, and per-tier error counts are exposed by
`GET /api/system/status`.

**Hard payload invariant.** `build_chat_payload()` raises `ValueError` if `tools` and
`response_format` are supplied together, because OpenAI-compatible servers reject that
combination:

- Structured extraction → `response_format={"type": "json_object"}`, `tools=None`, thinking off.
- Agentic chat → `tools=[...]`, `response_format=None`, thinking on.

**Streaming thought parser.** `ThoughtStreamParser` splits visible text from reasoning across
arbitrary SSE chunk boundaries for `<|channel>thought…<channel|>` and `<think>…</think>`
markers, and also understands OpenAI-style `reasoning_content` / `reasoning` deltas.
`strip_thinking_blocks()` removes historical reasoning before tool results are sent back.

**Health probes.** `probe_health()` concurrently probes each tier's `/models` with a short
timeout; the Settings modal and `/api/system/status` show online/offline, latency, model
counts, and whether the configured model is available.

**Per-device AI server setting.** `backend/ai_server.py` stores one `ai_server` row in
`app_settings` (URL, model, vision flag) and validates URLs and their resolved addresses
(loopback, RFC 1918, IPv6 ULA, Tailscale only). `apply_ai_server()` rebuilds the primary tier as
`Your AI server` with `private_only=True`; every request and health probe re-checks that
address before sending anything. The setting is managed by `/api/system/ai-server`
(`GET`, `PUT`, `DELETE`, and `POST .../test`) and the `AiServerSettings` section in Settings.

## 4. Ingestion pipeline (`backend/ingestion.py`)

**Upload gate.** File type is sniffed from magic bytes — never from the filename — for
`%PDF-`, PNG, JPEG, WebP, HEIC/HEIF brands, TIFF, and DICOM. Limits: **50 MB** and **60 PDF
pages** per document; multi-page images are capped at the same page budget. Uploads are
stored under `data/files/<member_id>/` with UUID filenames and mode `0600` via atomic
temp-file + `os.replace` writes.

**Duplicate detection.** A per-member SHA-256 match is rejected with `409` **before** any byte
is written, unless the caller passes `force=true`.

**Encrypted PDFs.** Unlocked strictly in RAM (`pymupdf.open(stream=...)` +
`doc.authenticate(password)`). If a password is required, the document is parked with
`status = 'password_required'`, an SSE `password_required` event is emitted, and extraction
resumes after `POST /api/members/{member_id}/documents/{doc_id}/unlock`. The password is never
written to SQLite, `ingestion_jobs`, disk, or logs.

**Images.** HEIC via `pillow-heif`, `ImageOps.exif_transpose()`, RGB conversion (including
16-bit grayscale TIFFs), longest edge clamped to **1536 px**, written as normalized PNGs.

**DICOM** (`backend/dicom.py`, `backend/routers/dicom.py`). Single `.dcm` up to **250 MB**;
`.zip` up to **2 GB** with at most 5 000 entries and 5 000 instances per study. Zip member
paths are sanitized, non-image SOP classes are skipped, and metadata is normalized into
`dicom_studies` / `dicom_series` / `dicom_instances`. Frames are decoded on demand and
thumbnails rendered for the series rail.

**Extraction.** Text is chunked (≤ 2 pages / 7 500 chars) and vision chunks (≤ 2 pages) are
sent as page images; long documents are split and merged. Extracted text is wrapped in
`<untrusted_document>` markers with explicit system-prompt rules that treat it as data only —
a prompt-injection boundary. A given-name-aware `detect_patient_mismatch()` raises a
non-blocking banner when the report's patient name does not match the member.

**Normalization** (`backend/normalizer.py`). A curated catalog of **108 biomarkers** with
verified LOINC codes, canonical keys, display names, UCUM codes, aliases (including Indian lab
abbreviations), unit-conversion factors, sex-aware reference intervals, and range-bar bounds.
LLM-invented LOINC codes are never trusted. Indian drug brands are mapped to generics for the
medication list.

**Verification & export.** `PATCH /api/members/{member_id}/biomarkers/{biomarker_id}` sets
`verified = 1`, preserves `original_ai_value`, and re-normalizes units and status.
`GET /api/members/{member_id}/documents/{doc_id}/fhir` returns a spec-valid HL7 FHIR R4
`Bundle` (`type: "collection"`) with `Patient`, `DiagnosticReport`, and `Observation` entries
coded in LOINC and UCUM.

**Job queue.** `ingestion_jobs` is polled by an in-process `asyncio` worker; progress is
streamed over SSE (`GET .../documents/{doc_id}/events`) and also pollable as JSON
(`GET .../documents/{doc_id}/status`). Interrupted `running` jobs are re-queued on restart, so
slow local failovers survive a reload.

## 5. Agentic chat (`backend/agent.py`, `safety.py`, `calculators.py`, `guidelines.py`)

1. **0 ms emergency pre-check** — before any LLM call, `check_emergency_symptoms()` splits the
   message into clauses and applies negation (`no`, `not`, `without`, `denies`, …) and
   past-tense/historical (`years ago`, `history of`, `previously had`, …) guards. Acute
   cardiac, stroke, respiratory/anaphylaxis, severe-bleeding, and self-harm phrases emit an
   immediate `emergency` SSE event with hotlines (India 112/108, US/Canada 911, UK 999,
   Tele-MANAS 14416, 988).
2. **Tool loop** — five tools, all **server-bound** (no `member_id` ever appears in a schema):
   - `query_member_records` — labs, medications, allergies, conditions, scans, immunizations
     for the bound member only.
   - `calculate_clinical_score` — 7 deterministic calculators with equation traces:
     `ckd_epi_2021_egfr` (race-free 2021 CKD-EPI; returns **both** sex bounds plus KDIGO stage
     when sex at birth is unspecified), `non_hdl_cholesterol`, `bmi` (WHO + South Asian notes),
     `anion_gap`, `corrected_calcium`, `mean_arterial_pressure`, `homa_ir`.
   - `compute_trend_stats` — count, latest, previous, delta, % change, min/max/mean, slope per
     month, direction.
   - `search_local_guidelines` — FTS5 BM25 search over curated educational summaries (KDIGO,
     ADA, ACC/AHA, ATA, Endocrine Society).
   - `search_member_documents` — FTS5 search across the member's own documents.
3. **SSE events** — `emergency`, `tier`, `thinking`, `token`, `tool_call`, `tool_result`,
   `done`, `error`.

## 6. Clinical profile, conditions & vaccinations

- `backend/routers/clinical.py` — normalized medications, allergies, conditions, vitals, and
  immunizations, plus condition↔document linking and per-condition summaries.
- `backend/routers/scenarios.py` — episodes with document attach/detach and condition links.
- `backend/routers/timeline.py` — the unified chronological rail; `?condition_id=` narrows it
  to one condition and always returns the pinned `ongoing_conditions` strip.
- `backend/vaccines.py` — age-aware status engine over the IAP and UIP pediatric schedules plus
  adult boosters (influenza, Tdap, Hep B, pneumococcal, shingles), with overdue / due /
  due-soon / upcoming / past-window states.
- AI extraction inserts `verified = 0` rows; re-extraction deletes only unverified rows for
  that document, so human-verified data is never overwritten by a model.

## 7. Frontend (`frontend/src`)

React 19 + Vite + Tailwind v4, zero external assets, system font stacks only, Warm Botanical
dark/light themes. Routing uses the History API with query-string deep links:

| Route | View |
| --- | --- |
| `/` | `OverviewView` — hero insight, key-marker range bars, recent reports, doctor questions |
| `/timeline` | `TimelineView` — unified rail + Condition Lens |
| `/reports` | `ReportsStudioView` — page viewer, inline verify, scan viewport, FHIR viewer |
| `/labs` | `LabsView` — parameter directory + responsive SVG trend charts |
| `/profile` | `ClinicalProfileView` — medications, allergies, conditions, vitals, vaccinations |
| `/ask` | `AskKinDeskView` — streaming chat, emergency banner, tool/math cards, reasoning trace |
| `/backups` | `BackupsView`: encrypted backup setup, places, schedule, checks and restore command (self-hosted only) |
| `/print-brief/:memberId` | `PrintBriefView` — locked light paper, `@media print` layout |

Supporting components: `LoginGate`, `Header`, `NavBar`, `SettingsModal`, `AiServerSettings`,
`MemberModal`, `UploadModal`, `DicomViewport`, `Crest`. Shared helpers live in
`frontend/src/lib/` (`api.ts`, `format.ts`, `theme.ts`).

## 8. Auth & security headers (`backend/auth.py`, `backend/routers/auth.py`)

- Passphrase compared with `hmac.compare_digest`; login issues a stateless, signed `HttpOnly`
  `kindesk_session` cookie (`SameSite=Lax`, `Secure` when `KINDESK_COOKIE_SECURE=true`,
  30-day default lifetime).
- Per-IP backoff: 5 failed logins inside a 5-minute window return `429` with `Retry-After`.
- `SecurityHeadersMiddleware` attaches a strict CSP
  (`default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self';
  img-src 'self' blob: data:; font-src 'self'; object-src 'none'; frame-ancestors 'none';
  base-uri 'self'`) plus `X-Content-Type-Options`, `Referrer-Policy`, and `X-Frame-Options`.

## 9. Tests

`tests/` holds the offline suite (920 tests at the time of writing) covering vault permissions
and auth, the router and ingestion pipeline, AI server settings, safety/calculators/chat, SPA
serving, DICOM, TIFF uploads, document workflow, lab trends, FTS5 search, clinical entities,
scenarios, timeline, conditions, vaccinations, and Logos sync. Every test builds its own throwaway vault with synthetic data;
`scripts/run_e2e_smoke.py` exercises a **running** server and must also be pointed at a
throwaway `KINDESK_DATA_DIR`.

## 10. Backups (`backend/backup_*.py`, `backend/routers/backups.py`)

Self-hosted browser mode only. Basecamp and apps built with a shared `runtime` have no backup
routes, scheduler or vault lock. Backups are off until the user sets up a place.

- `backend/backup_config.py` keeps settings, the recovery key and per-place state under
  `<data>/backup/` (dirs `0700`, files `0600`). Nothing goes in SQLite, because writing to the
  vault database would defeat the unchanged check. Loading config does not resolve paths.
- `backend/backup_engine.py` stages a consistent database snapshot and hard-linked vault files,
  runs a pass per place from one staging build, skips unchanged data, applies retention, runs
  weekly checks with `--read-data-subset=N/12`, and cleans crash leftovers.
- `backend/backup_restic.py` builds argv and a minimal child environment. Program paths come
  only from `KINDESK_RESTIC_PATH`, `KINDESK_RCLONE_PATH` and `KINDESK_RCLONE_CONFIG`. Secrets
  never go in argv.
- `backend/backup_scheduler.py` is one asyncio task per server with an injectable clock. It
  works out local-time slots, retries, overdue state and attention flags. Changing settings
  takes effect without a restart.
- `backend/backup_restore.py` extracts, verifies and selects backups. It also keeps lazy
  aliases for the restore helpers that moved to `backend/backup_swap.py`.
- `backend/backup_swap.py` owns the restore marker `<data>/backup/restore.json`, the swap
  journal and the start-time vault check. On disk the marker has only three states: `ready`,
  `confirmed` and `swapping`. Preparation progress and the last preparation error live in
  memory in the scheduler. A prepared copy lives in `<data>/restore-ready-<16 hex>/` or
  `<data>/.restore-<16 hex>/`. One function, `apply_prepared()`, verifies the prepared copy,
  records which old entries exist, writes the `swapping` journal, moves the entries, unlinks the
  marker to commit, and then does best-effort cleanup. Every change to the marker or restore
  folders holds `run.lock`, with lock order engine, run, then the in-process data lock.
  `recover_swap_journal()` plans and validates every move before moving anything. Failed swaps
  recover from the in-memory journal and refuse to start only when the old data is not safe.
- `open_vault_for_server()` opens the vault in the standalone lifespan. It takes the shared
  `engine.lock`, inspects the marker, takes the exclusive `engine.lock` and `run.lock` to finish
  or recover a pending restore, and returns with the shared lock held for `engine_lifespan`.
  The refusal message names both folders and gives the terminal restore command and the manual
  move steps. Basecamp and shared-runtime apps never read `restore.json`.
- `backend/restart.py` restarts the standalone process in place with `os.execv` after the
  lifespan has stopped workers and released every lock. It keeps the PID and closes extra file
  descriptors so listening sockets are not inherited. It declines when running under tests,
  `--workers`, `--reload` or `-c`.
- `backend/backup_cli.py` uses the same journalled swap and recovery. In-place restore takes the
  exclusive `engine.lock` and `run.lock`, keeps old data in `<data>/before-restore-<timestamp>/`,
  and clears stored fingerprints.
- `backend/routers/backups.py` serves `/api/backups/*`, including the restore prepare, apply,
  cancel, dismiss and delete-previous routes. Responses never include the recovery key (except
  on generation), place secrets or the heartbeat URL.
