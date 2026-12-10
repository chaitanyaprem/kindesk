# T2 — Architecture docs v4 (fold in the accepted peer review)

**Repo:** `/home/prem/gnosis/kindesk-logos`. Read `AGENTS.md` first.
- Never read or open `data/` or `.env`.
- Edit ONLY `docs/logos/logos-architecture-proposal.md`, `docs/logos/logos-component-mapping.md` and
  `docs/logos/logos-reference-apps.md`.
- No code changes. Don't commit.
- Keep the style: concise markdown, tables.
- You may read `backend/` and `frontend/` to verify facts.

Context: [`../HANDOFF.md`](../HANDOFF.md) (decisions) and
[`../peer-review-neon-2026-12-10.md`](../peer-review-neon-2026-12-10.md) (findings).

## Unchanged direction

- The data layer goes Logos-native first, while the React UI stays in the browser on 127.0.0.1.
- A C++ `kindesk_core` supervises the Python engine.
- Encrypted backups go to Logos Storage.
- An event log + fold live in the engine.
- Encrypted events sync over Logos Messaging via `vpavlin/loam-sync`.
- No server; every device holds a full vault; an always-on peer is optional.
- QML ONLY if the phase-4 gate passes.

## Changes (all accepted)

A. **Global entity IDs.** 10 tables use `INTEGER PRIMARY KEY AUTOINCREMENT` + integer FKs (verify in
   `backend/db.py`: document_pages, biomarkers, medications, allergies, conditions, vitals, immunizations,
   scenarios, scenario_documents, condition_documents, chat_messages).
   - Before phase 2, add an immutable `sync_uid TEXT` (UUIDv7) + unique index to each synced table, via the
     pre-schema `PRAGMA table_info` + `ALTER TABLE` rule plus an idempotent backfill.
   - Events reference entities and FKs by `sync_uid` only. The integer id stays a local API alias.

B. **Event-log ownership.** The engine is the SOLE reader/writer of SQLite, including one `sync_events` table.
   - Drop sync_outbox/sync_inbox; use a monotonic local seq + a replication cursor.
   - `kindesk_core` keeps its own index (event id, HLC, sealed bytes) for loam-sync `allEvents()`/`append()`/RBSR.
   - It pulls via `GET /sync/events?after_seq=` and pushes via `POST /sync/apply`, idempotent by event_id.
   - These control endpoints are a SEPARATE ASGI app on a 0600 unix socket with a bearer token, and are never
     on 127.0.0.1:8770.
   - Plan `backend/launcher.py`: one lifespan, two `uvicorn.Server` instances (stock uvicorn can't bind TCP + UDS).

C. **Access policy off by default.** `capability_module` is defense in depth only.
   - Phases 0–4: the core's Logos interface exposes no PHI, plaintext export or secrets.
   - Before QML: enforced policy or core-enforced auth (an unlocked household session token).

D. **Key-management spec (before phase 1).**
   - Hierarchy: household root key → KDF subkeys (sync epochs, backup, topic id, local auth token).
   - Recovery: a 24-word paper phrase, with Keycard optional.
   - `key_id`/epoch in every AEAD envelope; forward-only revocation on device removal.
   - A random per-object nonce/DEK, so no identical ciphertext or blob ids.
   - Compaction + a "hard delete" event peers honour, so deleted PHI (a wrong-patient upload, a deleted
     member) doesn't live forever in the log.
   - Phases 0–3 auth stays ENABLED: the core opens the browser with a one-time login handoff (note
     `backend/main.py` fails closed without a passphrase).

E. **Localhost hardening (phase 0).**
   - `TrustedHostMiddleware`: localhost/127.0.0.1/[::1] when on loopback or in Logos mode; overridable via
     `KINDESK_ALLOWED_HOSTS` so LAN/VPN deployments keep working.
   - Origin / Sec-Fetch-Site checks on mutating requests.
   - `Cache-Control: no-store` on `/api/*`, replacing `private, max-age=…` in `backend/routers/dicom.py`
     (~901, 948, 962).
   - Bind 127.0.0.1 under Logos (default `0.0.0.0` in `backend/config.py`).
   - Document the browser-extension risk and recommend a clean browser profile.

F. **Backups.**
   - An encrypted SQLite online backup (`VACUUM INTO` / `Connection.backup()`) + a manifest of (blob_id, storage_cid).
   - Blobs are uploaded/fetched once, deduplicated, in fixed-size padded chunks (2 GB DICOM limits in `backend/dicom.py`).
   - Phase-1 exit test: "row-identical DB dump + SHA-256-identical files".
   - A manual CID-paste fallback if the v0.4 naming service isn't stable.
   - Keep the "Storage survives only while some node holds it" caveat.

G. **Encrypted PDFs.** The password is RAM-only, so sync the rendered page PNGs (`document_pages.image_relpath`)
   as encrypted blobs.

H. **Merge rules.**
   - Clinical tables are mutable (PATCH in `routers/clinical.py`, `routers/documents.py`): per-field LWW by
     HLC. vitals has no PATCH.
   - `verified` = max(old, new), unless there's an explicit human unverify event.
   - Deferred-dependency buffering in the fold (FKs are ON).
   - The fold calls `sync_document_fts` and `reconcile_member_document_mismatches` deterministically.
   - A genesis-snapshot migration for existing vaults.
   - Backfills and `demo_seed` write outside routers: exclude `is_demo=1` rows from sync.

I. **Concurrent extraction.**
   - `extraction_run_id` (HLC + device).
   - The earliest `extraction.completed` wins unless an explicit `reextract` supersedes it.
   - The loser's unverified rows are dropped; verified rows always survive.
   - Results >150 KB are chunked or sent as a blob + pointer event.

J. **Supervisor hardening (phase 0).**
   - The core launches the engine with `TMPDIR=<data>/tmp`, umask 0077 and a controlled CWD (as in
     `scripts/kindesk.service.template`).
   - `.env` loading disabled (`config.py` loads `.env` from CWD).
   - Clean SIGTERM handling and orphan cleanup.
   - macOS: Spotlight + Time Machine exclusions. `vault.py` says Linux-only; `pylibjpeg` isn't in
     `pyproject.toml`, so verify native deps on darwin-arm64.

K. **Gate additions.**
   - Device removal + rotation + recovery-phrase restore end to end.
   - RLN-budget load.
   - Access policy or core auth ready.
   - A QML spike for DICOM window/level + PDF page latency.
   - A decision on the decrypted image cache (QML loads images only from the view's install dir, outside
     `KINDESK_DATA_DIR`): a RAM-only image provider if possible, else 0700/0600 + a crash sweep + an LRU cap +
     exclusion from backups/indexing.
   - Note: Print Brief is HTML + `window.print()` today; QML needs a PDF generator.

L. **Scope trims.**
   - Drop `kindesk_cli` (use `logosctl`).
   - `ai_gateway_core` / `chat_module` stay out of v1.
   - List `kindesk_ui_backend` (holds no keys) in the proposal's component table.

M. **Factual fixes.**
   - The `labs` router is read-only; biomarker edits are in `documents.py`.
   - The engine already renders full PDF page PNGs.
   - **Logos SQL rejected: data there is public, and KinDesk data must stay private.** Don't claim it doesn't exist.
   - Desktop Delivery Store history: "to verify on real Basecamp" (loam-sync README says there's no desktop
     Store query; WhisperBox ADR 0024 uses Store). The design is unchanged either way.
   - Note the separately fixed re-extraction bug (T1).
   - Metadata guardrails: size/timing leakage, mitigated by padding/chunking; catch up only on change/reconnect.

N. **Consistency.**
   - Phases everywhere: 0 launcher · 1 backups · 2 event log + fold + `sync_uid` · 3 sync · 4 gate ·
     5 QML A/B/C (only if the gate passes) · 6 later (Tor, doctor share, mobile).
   - The component map: remove the stale "partial QML twin" text; the interim table = phases 0–3.
   - `logos-reference-apps.md` §6: add a "superseded by proposal v4" banner; remove the
     `kindesk.brief.share`/`kindesk.ask` intents; restic becomes chunked dedup blobs (F); podman becomes a
     local venv first.
   - Proposal header: "v4 (2026-12-10)" + a "Changes from v3" table; update the decisions list.

## Report back

A per-file bullet list of changes, plus any review point you couldn't apply or that contradicts the code (file:line).
