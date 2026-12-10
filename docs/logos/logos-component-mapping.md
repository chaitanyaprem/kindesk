# KinDesk → Logos: current-to-target component map

> Companion to [`logos-architecture-proposal.md`](logos-architecture-proposal.md) (v4). Uses the merged phase
> plan (0 launcher + hardening · 1 Storage backups · 2 event log + fold + `sync_uid` · 3 sync over Messaging ·
> 4 gate · 5 QML waves A/B/C, only if the gate passes · 6 later). Proposal only. Nothing implemented.

**Legend:**
- **Keep:** unchanged.
- **Keep+:** stays where it is, with additions.
- **New:** doesn't exist today.
- **Replaced:** superseded by a Logos module or the new core.
- **Optional:** later, if wanted.

## 1. Big picture

```
TODAY                                         TARGET (every family device)
─────                                         ───────────────────────────
Browser ──LAN/VPN/TLS──► uvicorn :8770        Browser ──127.0.0.1:8770──► KinDesk engine (Python, same code)
                          (0.0.0.0)                                          ▲ 0600 unix socket
                          FastAPI + SPA                                       │ separate ASGI app, bearer token
                          SQLite vault                                        │ backend/launcher.py
                                              Basecamp ─► kindesk_ui (QML) ─► kindesk_core (C++ module)
systemd user unit starts it                    (+ kindesk_ui_backend,         ├─ supervises the engine
                                                holds no keys)                ├─ backups ─► storage_module
                                                                              ├─ sync (loam-sync) ─► loam_core ─► delivery_module
                                                                              └─ keys / pairing  ─► loam_core identity (+ keycard)
One server, devices browse to it              Each device holds its own vault; devices sync sealed events
```

## 2. Backend (`backend/`) → stays in the **KinDesk engine**

| Current | Fate | Target change | Phase |
| --- | --- | --- | --- |
| `main.py` (app factory, lifespan, CSP, SPA serving) | **Keep+** | Under Logos, bind **`127.0.0.1`** (not `0.0.0.0`, `config.py:21`). Add `TrustedHostMiddleware` (`KINDESK_ALLOWED_HOSTS` override), Origin / `Sec-Fetch-Site` checks on mutating requests, and `Cache-Control: no-store` on `/api/*`. Lifespan unchanged | 0 |
| `launcher.py` *(new)* | **New** | **One lifespan, two `uvicorn.Server` instances** — TCP `127.0.0.1:8770` for the browser, `0600` UDS for `kindesk_core`. Stock uvicorn cannot bind both | 0 |
| `config.py` (`KINDESK_*`) | **Keep+** | New `KINDESK_UDS_PATH`, `KINDESK_LOGOS_MODE`, `KINDESK_ALLOWED_HOSTS`, `KINDESK_SYNC_*`. `KINDESK_DATA_DIR` becomes the fixed data folder, not Logos's per-module folder (wiped on uninstall). `.env` loading off under the core — `config.py:16` reads it from the CWD | 0 |
| `vault.py` (umask, 0700/0600) | **Keep** | Also applies to backup staging files. Documented Linux-only (`vault.py:1-3`); macOS needs Spotlight + Time Machine exclusions | 0 |
| `db.py` (schema, migrations, FTS5) | **Keep+** | `sync_uid` (UUIDv7) + unique index on every synced table (the synced AUTOINCREMENT tables plus the UUID-PK tables), via the pre-schema `PRAGMA table_info` + `ALTER TABLE` rule (`db.py:386-447`) plus an idempotent backfill. New `sync_events` (**one** table — no `sync_outbox` / `sync_inbox`) and `blob_refs(blob_id, storage_cid)`. New **fold/apply** functions that turn events into rows idempotently, with deferred-dependency buffering (FKs are ON, `db.py:380`) and deterministic `sync_document_fts` / `reconcile_member_document_mismatches` calls | 2 |
| `auth.py`, `routers/auth.py` (passphrase, cookie, backoff) | **Keep** | **Stays enabled through phases 0–3** — `main.py:36-52` fails closed without a passphrase. The core opens the browser with a **one-time login handoff** exchanged for the signed `HttpOnly` cookie (`auth.py:52`). Core access is authorised by the `0600` socket plus a bearer token | 0 |
| `llm_router.py` (4-tier router) | **Keep** | Unchanged. `ai_gateway_core` stays out of v1 | — |
| `ingestion.py` (upload gate, RAM-only unlock, worker) | **Keep+** | Writes extraction results as **events** tagged with `extraction_run_id`; results >150 KB are chunked or sent as a blob + pointer event. Original files **and rendered page PNGs** (`document_pages.image_relpath`, full pages at `PDF_RENDER_DPI = 160`, `ingestion.py:68,178`) get a `blob_id` and are handed to the core for Storage replication. The job queue stays **local-only** | 2–3 |
| `normalizer.py`, `dicom.py`, `calculators.py`, `safety.py`, `guidelines.py`, `vaccines.py` | **Keep** | Pure domain logic, untouched. `dicom.py:4` names `pylibjpeg`, which is not in `pyproject.toml` — verify native deps on `darwin-arm64` | 0 |
| `agent.py` (5 server-bound tools, SSE) | **Keep** | Unchanged. `chat_messages` sync is decision D2 | — |
| `fhir.py` (FHIR R4 export) | **Keep** | Becomes the payload for sharing with a doctor (sealed file + link) | 6 |
| `demo_seed.py` | **Keep+** | Also the synthetic fixture for two-device sync / convergence tests. `is_demo = 1` rows never sync — the column exists only on `members` and `documents` (`db.py:28,56`), so child rows are excluded by join | 2–3 |

### Routers (`backend/routers/`)

| Router | Fate | Change |
| --- | --- | --- |
| `members`, `documents`, `dicom`, `scenarios`, `clinical` | **Keep+** | Every **write** emits an event into `sync_events`, in the same transaction (phase 2). Reads unchanged. Member scoping and 404-on-cross-member unchanged |
| `labs` | **Keep** | **Read-only today** — two GETs (`labs.py:161,210`). Biomarker edits live in `documents.py:992` |
| `chat` | **Keep** (+ maybe) | Emits events only if D2 syncs chat history |
| `timeline` | **Keep** | Read-only |
| `system` | **Keep+** | `/api/system/status` gains Logos state (core connected, last backup CID, sync peers, replication cursor) |
| *(new)* `sync` | **New** | **Separate ASGI app on the `0600` unix socket**, bearer token, never on `127.0.0.1:8770`: `GET /sync/events?after_seq=`, `POST /sync/apply`, `POST /snapshot` |

## 3. Frontend: React is the UI for phases 0–4; QML only if the gate passes

> Revised 2026-12-10 (v4): the QML migration is **conditional**. It happens only if the gate in the proposal
> (§8, phase 4) passes. Until then — and if the gate fails — the interim table at the end of this section
> *is* the target, and the React SPA is the complete product.

### What Basecamp's QML sandbox allows (logos-basecamp `docs/project.md` → "QML Sandbox")

- **Allowed Qt modules only:** `QtQuick`, `QtQml`, `QtCore`, `Qt.labs.folderlistmodel` (non-native
  `QtQuick.Dialogs`) and `Qt.labs.qmlmodels`. **Not allowed:** QtWebEngine/WebView, QtNetwork,
  QtRemoteObjects, and anything else, including Qt PDF, Qt Charts and print support.
- **No network from QML.** Every request goes through modules via the QML bridge.
- **Files only from the view's own install dir.** `data:` URLs are blocked (fileverse TESTING.md).
  `Qt.openUrlExternally` is refused.
- **What apps do about it:**
  - Images are written by the core to `<view install dir>/cache/` and shown from there (dufs:
    "the one place the view can load an image from", capped and pruned).
  - Charts are drawn with `Canvas` (Perun).
  - Upload uses `FileDialog` / `DropArea`, with the chosen path handed to the core.
  - External links and files are opened **by the core** (fileverse `open_link`).

### Consequences for KinDesk

| Need | How it works in QML | Note |
| --- | --- | --- |
| View PDF reports | The engine **already renders full pages to PNG** (`ingestion.py:68,178`), the core writes them into the view cache, and QML `Image` shows them | **Decrypted PHI images on disk in the cache, outside `KINDESK_DATA_DIR`.** Gate condition: a RAM-only image provider if possible, else `0700`/`0600` + a crash sweep + an LRU cap + exclusion from backups and Spotlight/Time Machine |
| DICOM viewer (window/level, scroll frames) | Engine renders frames on request (`dicom.py` decodes frames already) into the cache | Every window/level change is a round trip, so it will feel slower than today's canvas. Pre-render common presets; a latency spike is a gate condition |
| Lab trend charts | `Canvas` / `QtQuick.Shapes` | Precedent: Perun |
| Upload (PDF, images, TIFF, DICOM zip) | `FileDialog` + `DropArea`, path → `kindesk_core` → engine | Sandbox-safe; the QML never reads the file itself |
| Print brief | Engine produces a PDF, the core saves it and opens it in the system viewer | Today it is HTML + `window.print()` (`frontend/src/components/PrintBriefView.tsx:132`), so **QML needs a PDF generator**. No in-app print dialog |
| Ask (streaming, thinking, tool calls) | Core events → backend → view | `Text.MarkdownText` for answers |
| Login gate | **Stays through phases 0–3** (one-time login handoff, auth stays on). Removed only in a phase-5 QML UI, where Basecamp + household-key unlock replace the passphrase/cookie | Kept for non-Logos installs regardless |

**Bonus when React is retired in Logos mode:** the engine no longer needs **any TCP port**. Only the
unix socket remains, so the cookie, CSP and browser attack surface disappear in Logos mode.

### View-by-view port (React LOC today → QML)

| React view | LOC | Port difficulty | Wave |
| --- | --- | --- | --- |
| `Header`, `NavBar`, `Crest`, theme/format libs | ~530 | Low (Logos design system QML) | A |
| `OverviewView` | 659 | Low–medium | A |
| `TimelineView` | 1128 | Medium (filters, year bar) | A |
| `AskKinDeskView` | 744 | Medium (streaming, emergency banner) | A |
| `LabsView` | 854 | Medium (Canvas charts, verify flow) | B |
| `MemberModal`, `SettingsModal` | 681 | Low | B |
| `UploadModal` | 1384 | Medium–high (encrypted-PDF unlock, DICOM zips, dedupe 409) | B |
| `ClinicalProfileView` | 2609 | High (conditions, meds, vaccines, many forms) | C |
| `ReportsStudioView` | 3349 | **Highest** (page viewer, extraction review, episodes, search) | C |
| `DicomViewport` | 931 | High (rendered frames, presets) | C |
| `PrintBriefView` | 456 | Low (becomes "export PDF") | C |
| `LoginGate` | 99 | Dropped only in a phase-5 QML UI | — |

About 14.8k lines of React/TS today. `lib/api.ts` (839) is replaced by the core's typed contract.

### Interim table (phases 0–3, and the target if the gate fails)

| Current | Fate | Target |
| --- | --- | --- |
| All React views (`OverviewView`, `TimelineView`, `ReportsStudioView`, `LabsView`, `ClinicalProfileView`, `AskKinDeskView`, `PrintBriefView`, `DicomViewport`, modals, `Header`, `NavBar`) | **Keep** | The full UI, opened in the browser on `127.0.0.1:8770` from Basecamp's status screen |
| `LoginGate` | **Keep** | Stays through phases 0–3; the core hands the browser a one-time login handoff |
| `lib/api.ts` | **Keep** | QML would use the core's typed contract instead |
| `SettingsModal` | **Keep+** | Shows Logos/sync/backup status, pairing QR |

## 4. Ops, scripts, tests

| Current | Fate | Target |
| --- | --- | --- |
| `scripts/kindesk.service.template` (systemd user unit) | **Replaced on Basecamp devices** | `kindesk_core` starts/stops the engine with `TMPDIR=<data>/tmp`, umask `0077`, a controlled CWD and clean SIGTERM — the template already sets `Environment=TMPDIR=…`, `UMask=0077`, `WorkingDirectory=…`, `TimeoutStopSec=15`. Kept for non-Logos installs and as an option for the always-on peer |
| LAN/VPN/TLS access to one server | **Replaced** | Each device runs locally and syncs over Logos Messaging. Remote phone access via Tor later (phase 6) |
| `scripts/run_e2e_smoke.py` | **Keep+** | Plus a two-vault sync smoke (two throwaway `mktemp -d` vaults, synthetic data) |
| `tests/` (16 modules) | **Keep+** | Plus: fold-rebuild == live DB, convergence property test, no-plaintext-egress test, backup restore round-trip (row-identical dump + SHA-256-identical files), device removal + rotation + recovery-phrase restore |
| Backups | **New** | Encrypted **online** backup (`VACUUM INTO` / `Connection.backup()`) + a manifest of `(blob_id, storage_cid)`; blobs uploaded and fetched once, deduplicated, in fixed-size padded chunks sized under the 2 GB DICOM zip cap (`dicom.py:32-35`). Not restic, not a monolithic snapshot |
| Packaging: `pyproject.toml`, `pnpm build` | **Keep+** | Local `.venv` first, bundled `uv` venv later — **no podman image in v1**. Plus Nix `flake.nix` + `metadata.json` per module (`logos-module-builder`), signed `.lgx`, own `logos-repo.json` catalog. macOS: Spotlight + Time Machine exclusions, and verify `pylibjpeg` native deps on `darwin-arm64` |

## 5. New KinDesk modules

| Module | Type / language | Contents | Phase |
| --- | --- | --- | --- |
| `kindesk_core` | Logos core module, **C++** (universal) | Engine supervisor (start/stop/health) · typed contract → engine over the `0600` UDS · online backup + encrypt + upload/restore · **sync**: vendored `loam-sync` headers (envelope, HLC, merge, RBSR catch-up) + seal/open (AEAD) + transport through `loam_core` · household key + pairing. Runs headless under `logosctl` | 0 → 1 → 3 |
| `kindesk_ui` | `ui_qml` | Phase 0: status screen + "Open KinDesk" button. Phase 5 (only if the gate passes): the full UI, waves A/B/C | 0, (5) |
| `kindesk_ui_backend` | `ui_qml` backend module | Relays typed calls from the view to `kindesk_core`. **Holds no keys and caches no passphrase** | 0 |

`kindesk_cli` is dropped — `logosctl` drives `kindesk_core` headless.

## 6. Logos modules we depend on

| Logos module | From | Used for | Phase |
| --- | --- | --- | --- |
| Basecamp shell, `package_manager`, `package_downloader` | Logos (bundled) | Install/update our signed `.lgx` from our catalog | 0 |
| `capability_module` (access policy) | Logos (bundled) | **Defense in depth only** — Basecamp's `--access-policy` is off by default, so it is not a boundary on its own. The core's Logos interface exposes no PHI, secrets or plaintext export in phases 0–4; an enforced policy (or core-enforced auth) is a gate condition | 0, 4 |
| `storage_module` | Logos catalog | Encrypted online backups + document blobs; restore on another machine | 1 |
| naming service (Storage, v0.4) | Logos | Stable "latest backup" pointer; manual CID-paste fallback if it is not stable | 1 |
| `loam_core` (→ `delivery_module`, `keycard`) | vpavlin catalog | Sealed-event transport over Logos Messaging; device identity/signing; Keycard optional | 3 |
| `loam-sync` (library, vendored) | vpavlin (MIT/Apache-2.0) | CRDT merge + RBSR catch-up | 3 |
| `tor_module` | Logos catalog | Remote phone access | 6 (optional) |

**Not used:** blockchain/LEZ modules, wallets, `eth_rpc_module`, **Logos SQL / a Logos-hosted DB** (data
there would be public, and KinDesk data must stay private), and any intent that carries PHI.
`ai_gateway_core` and `chat_module` are **out of v1**.

## 7. Decisions this map depends on

- **D1.** Where the household root key lives at rest and how it is unlocked (v4 fixes the mechanism: root key →
  KDF subkeys, 24-word recovery phrase, Keycard optional). Blocks phase 1.
- **D2.** Whether chat history syncs or stays local (affects the `chat` + `agent` rows in §2).
- **D3.** Which device runs AI extraction: only devices with a model tier. Others show "pending extraction".
- **D4.** How the engine ships on macOS: existing local install first (phase 0), bundled `uv` venv later.
- **D5.** Public or private (LAN) package catalog.
- **D6.** Optional always-on peer, and on which box.
- **D7.** After the QML migration, is the React SPA **retired** entirely, or kept for users who run KinDesk
  without Basecamp (plain Linux + browser)? Keeping it means maintaining two UIs.
- **D8.** Blob chunk size and padding scheme (must clear the 2 GB DICOM zip cap).
