# KinDesk on Logos — architecture proposal (v4)

> Status: **proposal** (rev 4, 2026-12-10). Nothing implemented.
> Inputs: the source-level survey in [`logos-reference-apps.md`](logos-reference-apps.md), the
> component map in [`logos-component-mapping.md`](logos-component-mapping.md), the accepted peer review in
> [`peer-review-neon-2026-12-10.md`](peer-review-neon-2026-12-10.md), docs.logos.co (Testnet v0.3 guides),
> the Testnet v0.3/v0.4 release notes, and guidance from Alisher (Logos ecosystem).
> Logos Core specs are raw drafts and v0.4 ships the C3A proof of concept, so interfaces may move.
> Every `file:line` claim below was re-checked against this worktree on 2026-12-10.

## Changes from v3

| # | Change | Review item |
| --- | --- | --- |
| A | Immutable `sync_uid` (UUIDv7) + unique index on every synced table; events and FKs reference `sync_uid` only | B1 |
| B | The engine is the **sole** SQLite reader/writer. One `sync_events` table, no outbox/inbox, control endpoints on a separate UDS ASGI app, new `backend/launcher.py` | B2, M6 |
| C | The core's Logos interface exposes no PHI, secrets or plaintext export in phases 0–4; enforced policy or core-enforced auth before QML | B3 |
| D | Key hierarchy, 24-word recovery, `key_id`/epoch per envelope, compaction + hard delete, auth stays **on** with a one-time login handoff | B4 |
| E | Phase-0 localhost hardening: `TrustedHostMiddleware`, Origin / `Sec-Fetch-Site`, `Cache-Control: no-store` on `/api/*`, bind `127.0.0.1` | M1 |
| F | Encrypted **online** backup + manifest + deduplicated padded chunks; exit test is row-identical + SHA-256-identical | M3, N1 |
| G | Encrypted PDFs sync as rendered page-PNG blobs | M2 |
| H | Merge rules match the code: PATCH is real, `verified` = max, deferred FKs, deterministic FTS/mismatch calls, genesis snapshot, `is_demo` excluded | M4 |
| I | `extraction_run_id` + deterministic winner; results over 150 KB chunked or blob + pointer | M5 |
| J | Supervisor hardening: `TMPDIR`, umask, CWD, no `.env` from CWD, SIGTERM, macOS exclusions, native deps | M6, N2 |
| K | Gate additions: device removal/rotation/recovery, RLN load, policy or core auth, QML DICOM/PDF spike, decrypted image cache decision, Print Brief PDF generator | M7, m2, N3 |
| L | Scope trims: no `kindesk_cli`, no `ai_gateway_core` / `chat_module` in v1, `kindesk_ui_backend` listed | m3 |
| M | Factual fixes: `labs` is read-only, full-page PNGs already exist, Logos SQL rejected because it is public, Delivery Store history "to verify", T1 bug, metadata guardrails | m1, m4 |
| N | Phase numbering 0–6 and cross-document consistency | M8 |

## 1. Principles

1. **Logos-native first, UI later.** Make KinDesk's *data layer* Logos-native while the **existing React
   UI keeps working in the browser**. Move the UI to QML **only if** the gate in §8 passes.
2. **SQLite stays local and is owned by the engine alone.** One process reads and writes the vault. Sync
   moves **encrypted events** over Logos Messaging. Logos Storage holds **files**: scans, PDFs, rendered
   pages, encrypted backups. It is never a live DB.
3. **No server.** Every family device holds its own full vault. An always-on peer is optional, for
   availability, and is never required.
4. **Encrypt before anything leaves the device.** Storage is content-addressed: anyone with a CID can fetch it.
5. **KinDesk keeps working without Logos.**
6. **The core's Logos interface is PHI-free.** In phases 0–4 it exposes status, pairing and sync plumbing
   only — never member data, secrets or a plaintext export.

## 2. Components

The full current → target table is in [`logos-component-mapping.md`](logos-component-mapping.md).

| Component | What | Phase |
| --- | --- | --- |
| **KinDesk engine** | Today's FastAPI app, **same code** + `sync_events` + fold. Serves the React UI on **`127.0.0.1:8770`**; the core talks to a **separate ASGI app on a 0600 unix socket** | 0, 2 |
| **`backend/launcher.py`** | New entry point: **one lifespan, two `uvicorn.Server` instances** (TCP for the browser, UDS for the core). Stock uvicorn cannot bind both | 0 |
| **`kindesk_core`** | Logos core module, **C++** (vendors the header-only `loam-sync`). ① starts/stops/monitors the engine ② encrypted online backups → Storage + restore ③ sync: `loam-sync` (event envelope, HLC, merge, RBSR catch-up) + seal/open + transport via `loam_core` ④ household key + QR pairing. Also runs headless under `logosctl` | 0, 1, 3 |
| **`kindesk_ui`** | `ui_qml`. Until the gate: a **status screen** (engine running, tier, backup/sync state, pairing QR) + "Open KinDesk" (the core opens the browser). After the gate: the full UI | 0, (5) |
| **`kindesk_ui_backend`** | `ui_qml` backend module for the view. **Holds no keys and caches no passphrase**; relays typed calls to `kindesk_core` | 0 |
| Logos modules used | `storage_module` (+ v0.4 naming service), `loam_core` → `delivery_module` (+ `keycard`), Basecamp package manager, `capability_module` (defense in depth only). Later/optional: `tor_module` | 1, 3, 6 |

`kindesk_cli` is dropped — `logosctl` drives `kindesk_core` headless. `ai_gateway_core` and `chat_module`
stay **out of v1**.

Phase 3 implements the `loam-sync`-compatible RBSR + HLC protocol natively in C++20
(`src/sync_store.{hpp,cpp}`, `src/sync_engine.{hpp,cpp}`) over a clean `MessagingTransport` seam ready for
`loam_core` / `delivery_module`.

## 3. Data model

### 3.1 Global entity IDs (before phase 2)

- **10 tables use `INTEGER PRIMARY KEY AUTOINCREMENT`** (`backend/db.py:62,70,98,111,122,142,156,173,187,207`):
  `document_pages`, `biomarkers`, `ingestion_jobs`, `chat_messages`, `medications`, `allergies`,
  `conditions`, `vitals`, `immunizations`, `scenarios`. Two offline devices both insert id 1, and the
  integer FKs — `medications.condition_id` (`db.py:125`), `scenarios.condition_id` (`db.py:209`),
  `scenario_documents.scenario_id` (`db.py:221`), `condition_documents.condition_id` (`db.py:227`) — then
  point at the wrong rows.
- `ingestion_jobs` is local-only (§3.6), so **9** of the ten are sync candidates — 8 if D2 keeps chat
  history local. The two join tables `scenario_documents` / `condition_documents` carry no surrogate id of
  their own, so their integer FKs are the whole problem.
- `members`, `documents`, `dicom_series` and `dicom_instances` already use random UUID text PKs
  (`routers/members.py:91`, `ingestion.py:1181`, `routers/dicom.py:119,245,252`) — unique in practice but
  unordered. They get a `sync_uid` too, so one column type carries every event reference.
- **Migration:** `sync_uid TEXT` (UUIDv7) + `CREATE UNIQUE INDEX … ON <table>(sync_uid)`, added by the
  existing `init_db()` rule — `PRAGMA table_info(...)` + `ALTER TABLE` **before**
  `conn.executescript(_SCHEMA)` (`db.py:386-447`), because the unique index references a column a legacy
  table does not have. Then an **idempotent backfill** (`WHERE sync_uid IS NULL`) that runs on every boot.
  UUIDv7 so a device's own rows sort by creation time.
- **Events and FKs reference `sync_uid` only.** The integer `id` stays a *local API alias*: routers, the
  FTS mirror and the join tables keep working unchanged.

### 3.2 Event log and ownership

- **The engine is the sole reader/writer of SQLite.** `kindesk_core` never opens `kindesk.db`; it keeps its
  own sealed-event index (event id, HLC, sealed bytes) for `loam-sync`'s `allEvents()` / `append()` / RBSR.
- **One table**, added by the same migration rule:

  ```sql
  CREATE TABLE IF NOT EXISTS sync_events (
      seq            INTEGER PRIMARY KEY AUTOINCREMENT,  -- monotonic local order
      event_id       TEXT NOT NULL UNIQUE,               -- loam-sync event id
      hlc            TEXT NOT NULL,
      kind           TEXT NOT NULL,
      origin_device  TEXT NOT NULL,
      payload        TEXT NOT NULL,                      -- canonical event JSON (sealed/opened by kindesk_core at the UDS boundary)
      created_at     TEXT NOT NULL
  );
  ```

  `sync_outbox` / `sync_inbox` are **dropped**: a monotonic local `seq` plus a per-peer replication cursor
  (kept in the core's index) replaces them.
- The core **pulls** with `GET /sync/events?after_seq=` and **pushes** with `POST /sync/apply`, idempotent
  by `event_id`. `POST /snapshot` (phase 1) triggers an online backup on the same app.
- **These control endpoints are a separate ASGI app on a `0600` unix socket** (`KINDESK_UDS_PATH`) behind a
  bearer token. They are never mounted on `127.0.0.1:8770` and are unreachable from the browser.
- **`backend/launcher.py`** (phase 0) owns one lifespan — vault, schema, guideline seed, ingestion worker,
  exactly as `main.py:59-77` does today — and runs two `uvicorn.Server` instances against it.

### 3.3 Merge rules (the fold)

- **Per-field LWW by HLC** for mutable rows. The code really does mutate them:
  `PATCH` on documents (`routers/documents.py:655`), biomarkers (`:992`), medications
  (`routers/clinical.py:466`), allergies (`:558`), conditions (`:665`), immunizations (`:1032`), scenarios
  (`routers/scenarios.py:273`) and members (`routers/members.py:125`).
  **`vitals` has no PATCH** (`clinical.py:839,858,892` — GET / POST / DELETE), so it is insert-and-delete only.
- **`verified` = max(old, new)**, unless an explicit human `unverify` event arrives. No unverify path exists
  today — `patch_biomarker` only ever sets `verified = 1` (`documents.py:1019`).
- **Deferred-dependency buffering.** `PRAGMA foreign_keys = ON` (`db.py:380`), so applying events in HLC order
  can hit a missing parent. Buffer an event whose FK target is absent and replay it when the parent lands;
  never switch FKs off to make the fold pass.
- **Deterministic derived state.** After folding a document, call `sync_document_fts(conn, doc_id)`
  (`db.py:844`, caller owns the transaction). After folding a member rename, call
  `reconcile_member_document_mismatches(conn, member_id)` (`db.py:1004`) — note it **commits internally**
  (`db.py:1035`), so the fold must run it outside its own transaction.
- **Genesis snapshot.** Existing vaults predate the log: phase 2 opens by emitting one genesis event per
  existing row, keyed by `sync_uid` and idempotent, so a device that joins later folds the same state.
- **Writers outside routers emit too:** `ingestion.py` (extraction rows), `agent.py:562` (chat messages),
  `demo_seed.py:483,496`. **Demo rows never sync:** `is_demo` exists only on `members` and `documents`
  (`db.py:28,56`), so child rows are excluded by joining `members.is_demo = 1` — the clinical tables have
  no column of their own.
- **Deletes are tombstones**, except the hard delete in §4.

### 3.4 Concurrent extraction

- Every extraction carries `extraction_run_id = <hlc>@<device>`.
- For one document the **earliest `extraction.completed` wins**, unless an explicit `reextract` event
  supersedes it (then the newest `reextract` wins).
- The loser's rows are dropped **only when `verified = 0`**; verified rows always survive. The local half
  of this is now enforced: **T1** added `AND member_id = ? AND verified = 0` to the re-extraction delete
  (`ingestion.py:1495-1499`), which previously wiped human-verified biomarkers (note: `_finalize()` at
  `ingestion.py:1993-2026` still inserts a fresh `verified = 0` draft next to a surviving verified row;
  biomarker dedupe on re-extract is a separate follow-up).
- Results over the **150 KB** Delivery budget are chunked, or sent as a Storage blob + pointer event.

### 3.5 Blobs, encrypted PDFs and metadata

- `blob_id = sha256(sealed)` locally; `storage_cid` is recorded after upload, so capture never waits on the
  network. `blob_refs(blob_id, storage_cid, size, chunk_count)` is the local manifest.
- **Encrypted PDFs:** the password is RAM-only, so a second device cannot render the PDF. Sync the
  **rendered page PNGs** (`document_pages.image_relpath`) as encrypted blobs — the engine already writes
  full pages at `PDF_RENDER_DPI = 160` (`ingestion.py:68,178`), not thumbnails. The original PDF stays local.
- **Metadata guardrails:** a random nonce/DEK per object, fixed-size padded chunks, opaque names. Size and
  timing are the remaining side channels; padding and chunking blunt both. Catch-up runs only on change and
  on reconnect, never on a timer.

### 3.6 Local-only

Ingestion jobs, PDF passwords (RAM-only), LLM settings, UI prefs, drafts, and maybe chat history (D2).

## 4. Keys, crypto and auth

**Specified before phase 1.**

- **Hierarchy:** household root key → KDF subkeys — sync epoch key, backup key, topic id, local auth token.
- **Per-epoch keys are independent random secrets.** A device holds an `EpochKeyring` of *random* `EpochKey`s
  (one per epoch) and **never** the `HouseholdRootKey`, which stays offline on the 24-word paper phrase. Each
  epoch key is sealed for recovery with `sealEpochKeyForRecovery()` (envelope kind `EpochKeyRecovery`, stored as
  an opaque blob on Storage alongside the backup manifest; rotating to a new epoch with a fresh recovery wrap
  prompts the owner to enter the 24-word phrase during device removal — or uses a future asymmetric wrap from a
  root-derived public key), so the paper phrase alone can recover any epoch key. Removing a device therefore
  generates a fresh random `EpochKey(epoch+1)` that the removed device mathematically cannot derive — it holds
  only the old epoch key and no root key — so revocation is cryptographic, not merely a floor check. The
  deterministic `deriveDeterministicEpochKey()` mode exists only for paper-phrase-only single-device setups,
  where holding the root key means every future epoch key is derivable and revocation would require a full root
  re-key.
- **Recovery:** a 24-word paper phrase, with Keycard optional (D1).
- **`key_id` + epoch in every AEAD envelope.** Removing a device rotates to a new epoch. Revocation is
  **forward-only**: whoever held the old epoch key can still open old ciphertext, so a rotation that must
  actually forget something has to be paired with the hard delete below.
- **Random per-object nonce/DEK**, so no two objects share ciphertext or blob ids.
- **Compaction + hard delete.** Today a member delete is a genuine local delete — `delete_member_with_cleanup`
  (`db.py:1171`) drops the rows, truncates the WAL and removes the files. An append-only log would keep that
  PHI forever. So the log gets a `hard_delete` event that peers honour by dropping the rows *and* the log
  entries, plus compaction. Required for a wrong-patient upload and for a deleted member.
- **Auth stays enabled through phases 0–3.** `main.py:36-52` refuses to boot with the placeholder
  passphrase or one under 8 characters, so the core cannot simply switch auth off. It opens the browser with
  a **one-time login handoff**: a single-use token exchanged for the existing signed `HttpOnly` cookie
  (`auth.py:52`). Dropping the login gate is a phase-5 QML decision, not a phase-0 one.

## 5. Localhost and supervisor hardening (phase 0)

### Localhost

| Item | Today | Phase 0 |
| --- | --- | --- |
| Host header | unchecked — DNS rebinding reaches the API | `TrustedHostMiddleware` allowing `localhost`, `127.0.0.1`, `[::1]`; `KINDESK_ALLOWED_HOSTS` overrides it so LAN/VPN installs keep working |
| Mutating requests | no Origin check | Origin / `Sec-Fetch-Site` check on POST / PATCH / PUT / DELETE |
| Caching | `private, max-age=3600` / `86400` on DICOM frames and thumbnails (`routers/dicom.py:901,948,962`) | `Cache-Control: no-store` on all of `/api/*` — the browser must not keep decrypted images on disk |
| Bind | `host: str = "0.0.0.0"` (`config.py:21`) | `127.0.0.1` under Logos |
| Browser | — | Document the extension risk: an extension can read the page, and cookies are not port-scoped on `127.0.0.1`. Recommend a clean browser profile |
| Login handoff | — | The one-time handoff URL is visible in `/proc/<pid>/cmdline` of the browser process, so it is safe only on a **single-user desktop**; it now lives 15 s (`HANDOFF_TTL_SECONDS`), and `POST /api/auth/handoff` with `{"token": …}` is available for a `0600` local-file / core handoff that never puts the token in a URL |

### Supervisor

- The core launches the engine with `TMPDIR=<data>/tmp`, `umask 0077` and a controlled CWD — the same
  settings `scripts/kindesk.service.template` already uses (`Environment=TMPDIR=…`, `UMask=0077`,
  `WorkingDirectory=…`, `TimeoutStopSec=15`).
- **`.env` loading disabled.** `config.py:16` sets `env_file=".env"`, read from the CWD; the core passes
  configuration explicitly instead.
- Clean SIGTERM handling and orphan cleanup — no half-written blobs, no stale sockets. The worker already
  re-queues stale `running` jobs at startup (`main.py:59-77`).
- **macOS:** Spotlight and Time Machine exclusions for the vault. `backend/vault.py:1-3` is documented
  Linux-only, and `pylibjpeg` is named by `dicom.py:4` but is **not** in `pyproject.toml` — verify native
  deps on `darwin-arm64` before shipping a macOS `.lgx`.

## 6. Backups and restore (Alisher: "restore from the Storage snapshot on another machine")

- **Online backup, not a file copy:** `VACUUM INTO` or `Connection.backup()` against the live WAL database,
  then encrypt, then upload. Copying `kindesk.db` alone can miss `-wal` contents.
- **Manifest** of `(blob_id, storage_cid)` next to the encrypted DB, so a restore knows which blobs to fetch.
- **Blobs are uploaded and fetched once**, deduplicated by `blob_id`, in **fixed-size padded chunks**. Chunk
  size must respect the DICOM caps: 250 MB per instance and 2 GB per zip (`dicom.py:32-33`), 5 000 entries
  and 5 000 instances per study (`dicom.py:34-35`).
- The naming service keeps a stable "latest" pointer; keep a **manual CID-paste fallback** in case the v0.4
  naming service is not stable.
- **Every family device fetches each backup**, which is what keeps it available.
- **Caveat:** Storage content survives only while some node holds it. If the only device dies before another
  device (or the optional always-on peer) has fetched it, it is gone.
- **Restore needs the household key** (D1). Without it, a backup is unrecoverable.
- **Phase-1 exit test:** wipe a vault, restore on a second machine → **row-identical DB dump +
  SHA-256-identical files**. Not "byte-identical": a live WAL database and a fresh `VACUUM INTO` never
  match byte for byte.

## 7. Sync over Logos Messaging

- Events ≤150 KB, signed (device identity via `loam_core`), sealed with the household epoch key, on an
  opaque topic. Larger payloads become a Storage blob + a pointer event.
- Catch-up runs **on change and on reconnect only**, never on a fixed timer, because RLN gives each node one
  shared message budget.
- **Desktop Delivery Store history: to verify on a real Basecamp.** The loam-sync README says there is no
  desktop Store query; WhisperBox ADR 0024 uses Store. The design holds either way: a returning device
  catches up from any family peer that is online.
- Pairing: QR / invite link hands the household key to a new device, sealed to its key. Removing a device
  rotates the epoch (§4).
- Phase 3 implements the `loam-sync`-compatible RBSR + HLC protocol natively in C++20
  (`src/sync_store.{hpp,cpp}`, `src/sync_engine.{hpp,cpp}`) over a clean `MessagingTransport` seam ready for
  `loam_core` / `delivery_module`.

## 8. Phases and the QML gate

| # | Phase | Exit test (synthetic data, throwaway vaults) |
| --- | --- | --- |
| **0** | **Launcher + hardening:** `backend/launcher.py`, `kindesk_core` starts the engine, `kindesk_ui` status screen, React UI in the browser, signed `.lgx` in our catalog, §5 hardening in place | Install on Linux + macOS Basecamp. Start/stop from Basecamp. Every browser feature works as before. Control endpoints reachable only over the 0600 UDS |
| **1** | **Encrypted backups to Storage** + restore (`POST /snapshot`) | Wipe a vault, restore on a second machine: row-identical DB dump + SHA-256-identical files |
| **2** | **Event log + fold + `sync_uid` migration** inside the engine (no network) | Rebuild-from-events == live DB on the demo family, genesis snapshot included. Full test suite green |
| **3** | **Multi-device sync** via `loam-sync` + `loam_core` | 2–3 devices edit offline, reconnect, converge. A new device joins and catches up |
| **4** | **🚦 Gate review** | See below |
| **5** | **QML UI** (only if the gate passes): waves A (shell, Overview, Timeline, Ask) → B (Labs, dialogs, Upload) → C (Clinical Profile, Reports Studio, DICOM, export) | Feature parity per wave vs the React UI |
| **6** | Later: Tor remote access, doctor share, mobile | — |

**The gate (phase 4).** Move the UI to QML only if **all** of these hold, with the browser UI on
Logos-native data:

1. Every current browser feature works unchanged on a synced device: upload, encrypted-PDF unlock,
   extraction review/verify, labs trends, clinical profile, timeline, Ask, print brief, DICOM viewer.
2. Sync convergence and the verified-is-sticky rule hold across ≥2 devices in daily use.
3. Backup → restore on a fresh machine works end to end.
4. No-plaintext-egress test passes, and the full pytest + `pnpm build` suites are green.
5. Basecamp/Logos are stable enough to invest in (no pending C3A rewrite of the module interface).
6. **Device removal + key rotation + recovery-phrase restore** work end to end.
7. **RLN-budget load:** catch-up traffic stays inside one node's shared message budget.
8. **Enforced `--access-policy` or core-enforced auth** (an unlocked household session token) is ready —
   Basecamp's policy is off by default, so `capability_module` alone is not a boundary.
9. **QML spike:** DICOM window/level round trips and PDF page latency are acceptable.
10. **Decrypted image cache decided:** QML loads images only from the view's own install dir, outside
    `KINDESK_DATA_DIR`. A RAM-only image provider if possible; otherwise `0700`/`0600` + a crash sweep + an
    LRU cap + exclusion from backups and from Spotlight/Time Machine.

If the gate fails, KinDesk stays **Logos-native with the browser UI**, which is a complete product in its own right.

**QML constraints known today** (details in the component map §3): sandbox allows only
QtQuick/QtQml/QtCore (+ labs dialogs/models). No web view, PDF, Charts or print. No network from
QML. Images only from the view's own folder. So report pages and DICOM frames use a RAM-only image
provider if the sandbox allows one, otherwise a `0700`/`0600` cache purged on lock and crash-swept on boot
(gate #10). Charts use Canvas. **Print Brief is HTML +
`window.print()` today** (`frontend/src/components/PrintBriefView.tsx:132`), so QML needs a PDF generator;
printing becomes PDF export.

## 9. Added invariants (on top of AGENTS.md §1)

1. Only sealed bytes reach Delivery / Storage / Tor / Chat. A test at the core boundary asserts it.
2. Topics, blob names and CIDs are opaque: never derived from names, dates or titles.
3. KinDesk works fully without Logos. Sync fails open, auth fails closed.
4. Under Logos the browser listener binds `127.0.0.1` only; the core uses a `0600` unix socket, and the
   control endpoints are never on the TCP port.
5. No PHI on chain, in intents, or on the core's Logos interface (phases 0–4).
6. Testnet is disposable: local SQLite is authoritative.
7. Sync never downgrades `verified = 1`.
8. The engine is the only process that touches `kindesk.db`.
9. `/api/*` is `Cache-Control: no-store`.
10. Deleted PHI leaves the log: hard-delete event + compaction.

## 10. Decisions needed

| # | Decision | Needed before |
| --- | --- | --- |
| D1 | Household key at rest and unlock UX. v4 fixes the mechanism (root key → KDF subkeys, 24-word phrase, Keycard optional); where the root key lives and how it is unlocked is still open | Phase 1 |
| D2 | Does chat history sync, or stay per device? | Phase 2 |
| D3 | Which devices run AI extraction (model tiers present)? | Phase 3 |
| D4 | macOS engine packaging: existing install first, bundled `uv` venv later? | Phase 0 |
| D5 | Public catalog signed with your key, or private/LAN (`lgxrepo`)? | Phase 0 |
| D6 | Optional always-on peer: yes/no, and on which box? | Phase 1 |
| D7 | After a QML migration: retire React, or keep it for non-Basecamp installs? | Phase 5 |
| D8 | Blob chunk size and padding scheme (must clear the 2 GB DICOM zip cap) | Phase 1 |

## 11. Rejected

- Rewriting the engine in C++/Rust. The supervisor pattern (reelcut, shrooms) makes it unnecessary.
- A web view inside Basecamp. The sandbox forbids it.
- **Logos SQL / a Logos-hosted DB / on-chain records:** data there would be public, and KinDesk data must
  stay private.
- Every-node-gossips-everything on a fixed timer (WhisperBox v1 lesson).
- Exposing PHI through intents.
- A separate `kindesk_cli` module — `logosctl` drives `kindesk_core` headless.
- `ai_gateway_core` / `chat_module` in v1.
- Monolithic snapshot files: a 2 GB DICOM zip and a WAL database do not belong in one blob.
- Disabling auth in Logos mode (phases 0–3).
