# Peer review of the v3 proposal — Gemini 4 Neon (high thinking), 2026-12-10

Read-only review of `logos-architecture-proposal.md` (v3), `logos-component-mapping.md` and
`logos-reference-apps.md`, checked against `backend/`, `frontend/` and public Logos sources.
**Verdict: strong direction, revise before phase 0/1.** Claude spot-checked the code claims marked ✔.

## Blockers

| ID | Finding | Evidence | Recommendation | Status |
| --- | --- | --- | --- | --- |
| B1 | 10 synced tables use `INTEGER PRIMARY KEY AUTOINCREMENT` and integer FKs, so offline devices collide on IDs and events hit the wrong rows | `backend/db.py` ✔ (10 AUTOINCREMENT tables) | Add immutable `sync_uid` (UUIDv7) + unique index to every synced table before phase 2. Events reference entities by `sync_uid` only | Accepted |
| B2 | Event-log ownership between C++ core and Python engine is contradictory | proposal §2/§3 | Engine is the sole DB owner. The core keeps its own sealed-event index and uses a cursor pull (`GET /sync/events?after_seq=`) + idempotent `POST /sync/apply` on a separate unix-socket ASGI app | Accepted |
| B3 | Basecamp `--access-policy` is off by default, so any module can call `kindesk_core` | logos-basecamp docs | Never expose PHI, secrets or plaintext export on the core's Logos interface in phases 0–4. Before QML, require enforced policy or core-enforced auth | Accepted |
| B4 | Key management under-specified: rotation/epochs, deleted PHI living forever in the append-only log, passphrase handling | `backend/main.py:36-52`, `db.py:1171-1187` | Crypto spec before phase 1: key hierarchy, 24-word recovery, `key_id` per envelope, compaction + hard-delete, one-time browser login handoff (auth stays on) | Accepted |

## Major

| ID | Finding | Status |
| --- | --- | --- |
| M1 | Localhost: no Host-header check (DNS rebinding), no `Cache-Control: no-store` on `/api/*`. DICOM sends `private, max-age=3600/86400` ✔ (`routers/dicom.py:901,948,962`), so the browser caches decrypted images on disk. Cookies aren't port-scoped on 127.0.0.1. Browser extensions can read the page | Accepted, phase 0 |
| M2 | Encrypted PDFs: the password is RAM-only, so another device can't render pages. Sync rendered page PNGs as encrypted blobs | Accepted |
| M3 | Monolithic snapshots vs 2 GB DICOM + WAL: use online backup (`VACUUM INTO`) + manifest + dedup chunked blobs. Exit test should be "row-identical + file SHA-256", not "byte-identical" | Accepted |
| M4 | Merge rules don't match the code: clinical rows are mutable (PATCH). **Re-extraction deletes verified biomarkers** ✔ (`ingestion.py:1495` lacks `AND verified = 0`). FK/out-of-order events, FTS, backfills and demo seed are unspecified. A genesis snapshot is needed for existing vaults | Accepted; bug fix queued |
| M5 | Concurrent AI extraction on two devices: needs `extraction_run_id` + deterministic winner. Results >150 KB need chunking | Accepted |
| M6 | uvicorn can't bind TCP + UDS at once, so add a `launcher.py` with two servers. The supervisor must set `TMPDIR`/umask and ignore `.env` (`config.py:16` ✔). macOS: Spotlight/Time Machine exclusions; `vault.py` says Linux-only; `pylibjpeg` isn't in `pyproject.toml` | Accepted |
| M7 | The QML image cache sits in the view's install dir, outside `KINDESK_DATA_DIR` | Accepted as a gate condition |
| M8 | The three docs contradict each other (phase numbers, QML scope, intents, restic/podman, a missing `kindesk_ui_backend`) | Accepted |

## Minor / nits

- m1: the `labs` router is read-only ✔ (two GETs). PDF pages are already rendered as full PNGs. "Logos SQL"
  is rejected because data there is public, whether or not it exists. Desktop Delivery Store history needs
  verifying on a real Basecamp (loam-sync README says there's no desktop Store query; WhisperBox v2 uses Store).
- m2: gate additions: device removal + rotation + recovery test, RLN load, access policy, DICOM/PDF QML spike.
- m3: drop `kindesk_cli`; keep `ai_gateway_core` / `chat_module` out of v1.
- m4: metadata: a random nonce per blob, padded fixed-size chunks.
- N1–N3: `POST /snapshot` missing from phase 1; `pylibjpeg` dependency; Print Brief needs a PDF generator for QML.

## Claude's qualifications

- "Logos SQL ships in v0.3": not confirmed by the v0.3 release notes we read. Moot, since the owner
  rejects it: **data there would be public, and KinDesk data must stay private.**
- Delivery Store history: mark it "to verify". The design (catch up from online family peers, optional
  always-on peer) holds either way.
