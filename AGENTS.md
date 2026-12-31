# KinDesk — Contributor & AI Coding Agent Guide

KinDesk is a 100% local, multi-device family medical companion for Linux: a FastAPI
backend, a React 19 SPA, and a SQLite vault served from a single port. This file is the
single source of truth for contributors and AI coding agents. `CLAUDE.md` imports it.

Deeper references: [`docs/architecture.md`](docs/architecture.md),
[`docs/deploy.md`](docs/deploy.md), [`docs/llm-setup.md`](docs/llm-setup.md),
[`docs/security.md`](docs/security.md), [`docs/basecamp.md`](docs/basecamp.md), [`CONTRIBUTING.md`](CONTRIBUTING.md),
[`SECURITY.md`](SECURITY.md).

---

## 1. Privacy & Safety Invariants (non-negotiable)

These rules override convenience. A change that breaks one of them is not mergeable.

- **Zero real PHI anywhere.** No real patient data in code, tests, fixtures, logs, issues,
  pull requests, screenshots, or external LLM prompts. Never read or modify `data/`, `.env`,
  or any external PHI vault — not even to "check something". All dev, test, demo, and smoke
  vaults use **100% synthetic data** in throwaway `tmp_path` / `mktemp -d` directories.
- **Strict member scoping.** Every `/api/members/{member_id}/...` route requires
  `require_auth`, scopes **all** SQL by `member_id`, validates ownership of every linked
  `document_id`, `scenario_id`, and `condition_id`, and returns `404` (never `403`) for
  cross-member IDs so existence is never leaked.
- **Zero `member_id` in LLM tool schemas.** All 5 chat tools in `backend/agent.py`
  (`query_member_records`, `calculate_clinical_score`, `compute_trend_stats`,
  `search_local_guidelines`, `search_member_documents`) bind `member_id` strictly
  server-side. Tests assert `"member_id" not in json.dumps(TOOL_SCHEMAS)` — keep it that way.
- **RAM-only PDF unlock.** PDF passwords live only in memory for the duration of the
  request. They are never persisted to SQLite, `ingestion_jobs`, disk, or logs.
- **Strict CSP & zero external assets.** No external CDNs, web fonts, or
  `dangerouslySetInnerHTML`. The SPA ships entirely from `frontend/dist`.
- **Fail-closed startup.** `backend/main.py` refuses to boot when auth is enabled with the
  placeholder passphrase or one shorter than 8 characters; `backend/routers/auth.py` applies
  per-IP login backoff (`429` after 5 failures in 5 minutes); `/docs`, `/redoc`, and
  `/openapi.json` are disabled unless `KINDESK_ENABLE_API_DOCS=true`.
- **AI extraction is unverified by default.** Extracted clinical rows land with
  `verified = 0` ("Needs review") and must be human-verified against the original report.
- **Backups are opt-in and encrypted before leaving.** Built-in backups are off until set up,
  are encrypted by restic before leaving the machine, keep configuration and keys under
  `<data_dir>/backup/` and never in SQLite, take program paths only from environment settings
  and never the API, and do not exist in Basecamp or shared-runtime apps.
- **No medical claims.** KinDesk is an educational health organizer — never a diagnostic,
  treatment, or triage tool. Keep non-diagnostic notices intact in prompts and UI.

## 2. SQLite Migration Rule

`backend/db.py:init_db()` runs `PRAGMA table_info(...)` + `ALTER TABLE` migrations **before**
`conn.executescript(_SCHEMA)`.

- Any new column referenced by an index (or by `CREATE TABLE IF NOT EXISTS` on an
  already-existing legacy table) **must** be added via `PRAGMA table_info(...)` +
  `ALTER TABLE` before `conn.executescript(_SCHEMA)`, otherwise startup crashes on
  pre-existing vaults.
- Startup backfills (date normalization, SHA-256, FTS5 `documents_fts`, legacy clinical
  lists) must be **idempotent** and resilient to legacy table shapes — they run on every
  boot against vaults that may be months old.
- `_migrate_legacy_clinical_lists()` seeds from `members.*_json` only when the member's
  corresponding normalized table is empty.

## 3. Module Map

| Path | Responsibility |
| --- | --- |
| `backend/main.py` | App factory, lifespan (vault + schema + guideline seed + worker), CSP middleware, single-port SPA serving with traversal guard |
| `backend/config.py` | `Settings` — every `KINDESK_*` environment variable |
| `backend/ai_server.py` | Per-device AI server setting (`app_settings`), URL normalization, private-network address check |
| `backend/vault.py` | `umask(0o077)`, `0700` dirs, `0600` private file writes, member file dirs |
| `backend/db.py` | Schema, migrations, connections (WAL + foreign keys), FTS5 sync, condition/document linkage helpers |
| `backend/auth.py` | Passphrase check, signed `HttpOnly` session cookie, `require_auth`, `SecurityHeadersMiddleware` |
| `backend/llm_router.py` | 4-tier OpenAI-compatible router, failover, `build_chat_payload` invariant, thought-stream parser, health probes |
| `backend/ingestion.py` | Upload gate (magic bytes, 50 MB / 60-page PDFs), RAM-only PDF unlock, image/TIFF decode, chunked extraction, crash-safe job worker |
| `backend/normalizer.py` | 108-biomarker LOINC/UCUM catalog, aliases, unit conversion, Indian lab/drug aliases |
| `backend/dicom.py` | DICOM detection, metadata parsing, zip traversal, frame decode, thumbnails |
| `backend/fhir.py` | HL7 FHIR R4 `Bundle` export |
| `backend/agent.py` | 5 server-bound chat tools, SSE stream, overview / brief / doctor-question builders |
| `backend/calculators.py` | 7 deterministic clinical calculators with equation traces + trend statistics |
| `backend/safety.py` | 0 ms keyword emergency pre-check (negation / past-tense guards) + hotline table |
| `backend/guidelines.py` | Curated educational guideline summaries, FTS5 seed + BM25 search |
| `backend/vaccines.py` | IAP / UIP pediatric and adult immunization schedules, status engine |
| `backend/demo_seed.py` | 100% synthetic demo family (reset / clear) |
| `backend/sync_fold.py` | Logos sync: records local changes (only once `sync_in_use()`), merges changes from other devices |
| `backend/file_sync.py` | Logos sync: file pieces, missing-file state, safe path building |
| `backend/backup.py` | Consistent SQLite snapshots, private staging helpers and canonical DB dumps |
| `backend/backup_config.py` | Backup settings, recovery key and per-place state under `<data_dir>/backup/`, destination validation, in-process config lock |
| `backend/backup_restic.py` | restic/rclone command building, minimal child environment, process groups, sanitized error classes, version cache, engine/run locks |
| `backend/backup_restore.py` | Backup selection, restore extraction and verification |
| `backend/backup_swap.py` | Restore marker states (`ready`, `confirmed`, `swapping`), prepared copies, crash-safe swap, recovery planning, start-time vault opening and refusal message |
| `backend/backup_engine.py` | Staging, backup passes, retention, weekly checks with data subsets, heartbeat, crash leftover cleanup |
| `backend/backup_scheduler.py` | Asyncio backup and restore-prepare scheduler, local-time slots, retries, overdue and attention flags |
| `backend/backup_cli.py` | CLI for status, run, list, check, show-key and verified restore with interrupted swap recovery |
| `backend/launcher.py`, `backend/control.py` | Logos mode only: browser server + `0600` unix-socket control app |
| `logos/` | Logos Basecamp edition: C++ core, QML screen, packages, installer. See [`docs/basecamp.md`](docs/basecamp.md) |
| `backend/routers/` | HTTP surface: `auth`, `members`, `documents`, `dicom`, `scenarios`, `labs`, `clinical`, `chat`, `timeline`, `system`, `backups` |
| `backend/routers/backups.py` | `/api/backups/*` routes including restore prepare, apply, cancel, dismiss and delete-previous (self-hosted browser mode only) |
| `backend/restart.py` | In-place standalone server restart with `os.execv` after a confirmed restore; declines under tests, workers, reload or `-c` |
| `frontend/src/App.tsx` | History-API routing (`/`, `/timeline`, `/reports`, `/labs`, `/profile`, `/ask`, `/backups`, `/print-brief/:memberId`) |
| `frontend/src/components/` | Views: `OverviewView`, `TimelineView`, `ReportsStudioView`, `LabsView`, `ClinicalProfileView`, `AskKinDeskView`, `BackupsView`, `PrintBriefView`, `DicomViewport`, plus `BackupKeyStep`, `BackupAddPlace`, `BackupDestinationCard`, `BackupScheduleForm`, `BackupRestorePanel`, `CommandBox`, `LoginGate`, `Header`, `NavBar`, `SettingsModal`, `AiServerSettings`, `MemberModal`, `UploadModal`, `Crest` |
| `frontend/src/lib/` | `api.ts` (typed fetch + SSE helpers), `format.ts`, `theme.ts` |
| `scripts/kindesk.service.template` | systemd **user** unit template (`UMask=0077`, private `TMPDIR`) |
| `scripts/run_e2e_smoke.py` | Live E2E smoke against a running server — synthetic data only |
| `tests/` | Offline pytest suite (`conftest.py`, shared backup helpers and 57 test modules, including backup config, restic, restore page, journal recovery, scheduler, API, CLI, SFTP, rclone, damaged backups, concurrency, cancellation and streaming restart) |

## 4. Development, Test & Build Commands

```bash
# Backend deps (editable install; add [dev] to run tests)
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'

# Backend tests: 920 tests, fully offline, synthetic data only
.venv/bin/pytest -q

# Frontend build (TypeScript project build + Vite bundle -> frontend/dist)
cd frontend && pnpm install && pnpm build
# equivalent, without relying on a pnpm shim on PATH:
cd frontend && ./node_modules/.bin/tsc -b && ./node_modules/.bin/vite build

# Run the app (the SPA must be built first — `/` returns 404 until frontend/dist exists)
.venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 8770 --proxy-headers
```

**Live E2E smoke** must run against a **throwaway** vault, never a real household one:

```bash
KINDESK_DATA_DIR="$(mktemp -d)" .venv/bin/python scripts/run_e2e_smoke.py \
  --base-url http://127.0.0.1:8770
```

## 5. Contribution Conventions

- **Conventional commits** (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`) with a
  short imperative subject and a body explaining *why*.
- **Synthetic data only** — in code, tests, fixtures, screenshots, issues, and PRs.
- Keep `.venv/bin/pytest -q` and `cd frontend && pnpm build` (`tsc -b && vite build`) green
  before opening a PR.
- Match the existing style: typed Python 3.12 with `from __future__ import annotations`,
  small focused routers, zero new runtime dependencies without discussion.
- Never commit `.env`, `data/`, vault files, personal paths, or private network addresses.
- Contributions are licensed under **GNU AGPL-3.0** (see [`LICENSE`](LICENSE)).
