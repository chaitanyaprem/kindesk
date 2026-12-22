# KinDesk → Logos: handoff (2026-12-10)

**Where:** `/home/prem/gnosis/kindesk-logos` is a git worktree of `kindesk` on branch
`logos/integration`, created from `main` @ `b8a7555`. The working project `/home/prem/gnosis/kindesk`
(`main`) is untouched. Do all Logos work here.

**Safety:** this worktree has **no `data/` and no `.env`** (both gitignored), so there is no real PHI.
Use synthetic data and throwaway `mktemp -d` vaults only (AGENTS.md §1). It has its own `.venv`; never
point it at the main project's venv or data dir.

## Docs in this folder

| File | What |
| --- | --- |
| [`logos-architecture-proposal.md`](logos-architecture-proposal.md) | Main proposal, **v3** (to become v4) |
| [`logos-component-mapping.md`](logos-component-mapping.md) | Current → target component map |
| [`logos-reference-apps.md`](logos-reference-apps.md) | Survey of official + vpavlin + xAlisher Basecamp apps (source-level) |
| [`peer-review-neon-2026-12-10.md`](peer-review-neon-2026-12-10.md) | Accepted peer review (blockers B1–B4, majors M1–M8) |
| [`PROGRESS-2026-12-11.md`](PROGRESS-2026-12-11.md) | Detailed Phase 0–4 completion summary, commit stack, invariants, and next-session handoff |
| [`phase4-gate-review.md`](phase4-gate-review.md) | Evidence-backed 10-point Phase-4 Gate Review & verdict (HOLD Phase 5 QML; ship Logos-native + Browser UI) |

## Decisions so far

1. **Logos-native data layer first; React UI stays in the browser on 127.0.0.1.** The UI moves to QML **only
   if** the phase-4 gate passes (everything works Logos-native via the browser).
2. **No server.** Every family device holds its own SQLite vault (owned by the Python engine). Devices sync
   **encrypted events** over Logos Messaging using `vpavlin/loam-sync` (header-only C++, hence a **C++**
   `kindesk_core`). An always-on peer is optional. (Alisher's guidance.)
3. **Logos Storage** = files + encrypted backups only, never a live DB. Encrypt before upload.
4. **Logos SQL rejected:** data there would be public; KinDesk data must stay private.
5. The engine is supervised by `kindesk_core` (the reelcut/shrooms pattern). No rewrite of the Python backend.
6. Peer review accepted. v4 must fold in B1–B4 and M1–M8 (see the review file).

## Phases (v4 numbering)

0 launcher (+ localhost hardening, supervisor hardening) · 1 encrypted backups · 2 event log + fold +
`sync_uid` migration · 3 sync over Messaging · 4 **gate** · 5 QML waves A/B/C (only if the gate passes) ·
6 later (Tor remote access, doctor share, mobile).

## Next tasks (queued; not started)

Full briefs: [`tasks/T1-reextract-keeps-verified-biomarkers.md`](tasks/T1-reextract-keeps-verified-biomarkers.md)
and [`tasks/T2-docs-v4.md`](tasks/T2-docs-v4.md). T1 and T2 touch different files, so they can run in parallel.

Execution model requested by the owner: **OMP with OpenRouter MiniMax M4**, with the main session as
orchestrator and reviewer.
- On 2026-12-10 the orchestrator did not advertise `openrouter/minimax/minimax-m4` (or `:high`) for OMP.
  Its visible models were the local vllm/lemonade ones; the OMP default is `vllm-radiance/Qwen4-35B-A3B`.
- Past OMP sessions on this project used provider `openrouter`, model `minimax/minimax-m4`.
- Confirm with the owner how MiniMax is exposed before delegating. Don't silently switch models.

- [x] **T1 bug fix:** `backend/ingestion.py:1495-1499`, where re-extraction ran `DELETE FROM biomarkers WHERE document_id = ?`
      without `AND member_id = ? AND verified = 0`, deleting human-verified biomarkers. Fixed with regression
      test `test_reextract_keeps_verified_biomarkers` (`tests/test_m2_llm_router_ingestion.py:1890`) and full
      `pytest` green (357 passed, 12 skipped). Duplicate risk confirmed: `_finalize()` (`ingestion.py:1993-2026`)
      still inserts a fresh `verified = 0` draft alongside a surviving verified row (follow-up dedupe). *This
      bug also exists on `main`; port it there separately only when the owner asks.*
- [x] **T2 docs v4:** folded the peer review (B1–B4, M1–M8, A–N) into the three docs. Reconciled phase
      numbers (0–6), QML scope (conditional full port), intents (none with PHI), backups (online backup +
      dedup chunked blobs), key custody (`kindesk_core` seals/opens at the UDS boundary), and `kindesk_cli` (dropped).
- [x] **T3 phase-0 spike** (approved by Claude Opus 5.5):
      - **T3a (Python launcher & hardening):** `backend/launcher.py` (dual-server TCP `127.0.0.1` + self-bound `0600` UDS control socket, vault `flock`, live-socket check, hardened parent-dir validation, `PR_SET_PDEATHSIG` + `getppid()` poll, bounded graceful shutdown + SSE wakeup), `backend/control.py` (`/control/health`, `/control/login-handoff` 15s TTL, `/control/shutdown`), `backend/auth.py` (`Cache-Control: no-store`, `SameOriginMutationMiddleware`, `HandoffTokenStore`), `backend/main.py` (`TrustedHostMiddleware`, fail-closed Logos checks, `/control*` 404 on TCP), `backend/config.py` (case-insensitive `.env` suppression), `tests/test_logos_phase0.py` (53 tests).
      - **T3b (C++20 `kindesk_core`):** `logos/kindesk_core/` (`metadata.json`, `CMakeLists.txt` with `-Werror` + `-fPIC`, `EngineSupervisor`, `UdsControlClient`, `KinDeskCoreModule` + `LogosSdkAdapter`, 10 ctests including real-engine E2E, ASan/UBSan/TSan clean).
- [x] **Phase 1 (Encrypted Online Backups + Restore + Crypto Key Hierarchy)** (approved by Claude Opus 5.5):
      - **P1a (Python online snapshot):** `backend/backup.py` (`create_online_snapshot` via `Connection.backup()`, `PRAGMA journal_mode=DELETE` + `integrity_check`, symlink-safe vault file walk, `sweep_stale_snapshots` on boot, `canonical_db_dump`), UDS-only `POST /control/snapshot` & `DELETE /control/snapshot/{id}` in `backend/control.py`, `tests/test_logos_phase1.py` (11 tests).
      - **P1b (C++20 `kindesk_core` crypto & backup/restore):** OpenSSL 3.0 `src/crypto.{hpp,cpp}` (`HouseholdRootKey` + 24-word checksummed recovery phrase, independent random `EpochKey` + `EpochKeyring` + `EpochKeyRecovery` wrap, HKDF-SHA256 subkeys, `KDL1` fixed-size padded AEAD envelopes), `src/storage_adapter.{hpp,cpp}` (`LocalDirStorageAdapter`, `kdc1_` content-addressed verification), `src/backup_manager.{hpp,cpp}` (256 KiB padded chunks, verified dedup, atomic `renameat2(RENAME_NOREPLACE)` staging restore, strict RFC 8259 JSON parser), `tests/test_backup_restore.cpp` (8 ctests incl. no-plaintext-egress byte scan, atomic restore, cryptographic epoch isolation, and live engine backup/wipe/restore E2E; 18/18 ctests ASan+UBSan+`-Werror` clean).
- [x] **Phase 2 (Event Log, `sync_uid` UUIDv7 Migration, Deterministic Fold & UDS Sync Routes)** (approved by Claude Opus 5.5):
      - **P2a (`sync_uid` migration & fold):** pre-schema `PRAGMA table_info` + `ALTER TABLE` migration adding `sync_uid` (RFC 9562 monotonic UUIDv7) + unique indexes across all 13 synced tables in `backend/db.py`, plus `sync_events`/`sync_meta`/`sync_field_clocks`/`sync_tombstones`/`sync_deferred_events`/`sync_extraction_runs`/`sync_extraction_rows`/`blob_refs`. `backend/sync_fold.py` implements bounded HLC with carry/merge, strict UUID/path/FK validation, per-field LWW with sticky `verified = max` and verified-row protection, commutative delete/patch/upsert, deferred FK buffering (`PRAGMA foreign_keys = ON`), §3.4 concurrent extraction winner rule, atomic `hard_delete` with transitive cascade + `ON DELETE SET NULL` survival + `PRAGMA secure_delete = ON` + `wal_checkpoint(TRUNCATE)` + PHI-free compaction, and idempotent genesis snapshot excluding `is_demo = 1`.
      - **P2b (UDS sync routes & live capture):** UDS-only `/sync/events`, `/sync/apply` (8 MiB body cap), `/sync/genesis` (and `/control/sync/*` aliases) in `backend/control.py`, explicit TCP 404 `/sync*` guard in `backend/main.py`, live mutation capture across `members`, `documents`, `clinical`, `scenarios`, `dicom`, and `ingestion.py`. `tests/test_logos_phase2_fold.py` + `tests/test_logos_phase2_api.py` (34 tests; full suite 455 passed, 12 skipped).
- [x] **Phase 3 (C++20 `kindesk_core` Multi-Device Encrypted Sync Layer)** (approved by Claude Opus 5.5):
      - **Engine sync extensions:** UDS-only `GET /sync/event-ids` (IDs-only compaction paging, 404 on TCP), UTF-8 byte-budgeted `max_bytes` on `GET /sync/events`, and per-event `outcomes` map on `POST /sync/apply` (`backend/sync_fold.py`, `backend/control.py`, `tests/test_logos_phase2_api.py` — 38 Phase 2+3 tests; **459 passed, 12 skipped** across pytest).
      - **`kindesk_core` sync engine (`logos/kindesk_core/`):**
        - `src/device_identity.{hpp,cpp}`: OpenSSL 3.0 Ed25519 + X25519 `DeviceIdentity`, `TrustedPeerSet` with per-peer `revoked_at_epoch` + frozen per-frame SHA-256 allowlist (`isTrustedForFrame`), `KDP1` single-epoch & `KDP2` full-keyring+roster atomic invites (with revoked-sender gate), and `KDS1` signed sealed event frames.
        - `src/sync_store.{hpp,cpp}`: PHI-free disk-persisted `SealedEventStore` (`0700`/`0600` `<sha256(event_id)>.kds1` + `state.bin` v2 with crash-safe persisted `purged_event_ids_` suppression) + 128-bit XOR RBSR range fingerprinting.
        - `src/sync_engine.{hpp,cpp}` + `src/json_min.hpp`: `MessagingTransport`, `InMemoryMessagingBus`, `SyncEngine` with 150 KiB Delivery budget + >96 KiB padded Storage pointer offload + 7 MiB aligned cap, real wire-protocol `KDR1` RBSR (`initiateCatchup` with signed `(session_id, timestamp_ms, seq)`, 60 s skew check, 4096-entry FIFO replay cache, per-signer reply rate limiter), strict duplicate-key JSON rejection, exact pre-reserved plaintext wiping, atomic `rotateActiveEpoch`, and IDs-only hard-delete compaction.
        - `tests/test_sync_core.cpp` + `tests/test_sync_engine.cpp`: **33/33 ctests** passing in both RelWithDebInfo `-Werror` and ASan+UBSan `-fno-sanitize-recover=all` (including 3-real-engine offline-edit/reconnect/convergence, post-rotation `KDP2` joiner, revoked-peer epoch-1 forgery refusal, stale-peer hard-delete suppression, `KDR1` replay/rate-limit, 180 KiB Storage offload, and full wire/Storage/index no-plaintext-egress byte scan).
- [x] **Phase 4 (Gate review & Basecamp packaging)** (approved by Claude Opus 5.5):
      - `HouseholdController` (core-enforced PBKDF2+HKDF session auth, lockout, idle auto-lock, encrypted `keyring_state.kdl1`, never-persisted `HouseholdRootKey`, `KDP2` pairing, epoch rotation, epoch-isolated backup/recovery) and adapter seams (`CallbackStorageAdapter`, `CallbackMessagingTransport`, `SharedDirMessagingTransport`) in `logos/kindesk_core/` (**39/39 ctests** RelWithDebInfo + ASan/UBSan `-Werror`).
      - Basecamp `kindesk_core`, stateless `kindesk_ui_backend`, `kindesk_ui/Main.qml`, 3-target `flake.nix` (`x86_64-linux`, `aarch64-linux`, `aarch64-darwin`), and `install-linux.sh` in `logos/basecamp/`.
      - PHI-free `logos` status block in `backend/routers/system.py` + `SettingsModal.tsx`, deterministic `COALESCE(sync_uid, id)` tie-breakers in `backend/agent.py`, `tests/test_logos_phase4.py` (**473 passed, 0 skipped**), and live two-engine `scripts/run_phase4_gate_suite.py` (5/5 PASS).
      - **Gate verdict ([`phase4-gate-review.md`](phase4-gate-review.md)):** 8/10 PASS, 2 HOLD (Gate #5 Basecamp/Logos stability, Gate #9 DICOM WL/WW latency + Print Brief PDF gap) → **HOLD Phase 5 QML; ship Logos-native KinDesk with the Browser UI**.
- [x] **Phase 4.5 / Basecamp v0.3.0 (Live Delivery/Storage, `KDK1` Epoch Distribution, Module Backend & Console Polish)** (all commits reviewed and `APPROVE`d by Claude Opus 5.5):
      - **`0df1b2f` (Live Transport, Storage, `KDK1` v2 & External `host-paths.txt`):**
        - Wired live Logos Delivery (`delivery_module` v0.4.2) and Logos Storage (`storage_module` v3.1.1) inside `logos/basecamp/kindesk_core/` behind `CallbackMessagingTransport` and `CallbackStorageAdapter`, keeping automatic offline fallback (`shared_dir_fallback` / `local_only`) and exposing live availability & fallback counters in `syncStatusJson()`.
        - Implemented dual-CID Storage locators (`kdc1_<64hex>[@<remote_cid>]`) with fail-closed `kdc1_<sha256>` verification inside encrypted `KDL1` envelopes, automatic remote promotion when Storage comes back online, and generation-scoped bounded/cancellable async SDK RPCs outside `Host::mu`.
        - Implemented authority-signed over-the-wire encrypted epoch rotation (`KDK1` v2, bound to household topic and derived from the 24-word recovery phrase without ever persisting the root key), embedding the sealed recovery wrap so adopting peers can immediately create next-epoch backups, and offloading >140 KiB large-roster `KDP2` payloads to Storage.
        - Moved `host-paths.txt` lookup to the user config directory (`~/.config/kindesk/host-paths.txt` on Linux, `~/Library/Application Support/KinDesk/host-paths.txt` on macOS, `0600` in `0700` dir) so `lgx_install.py` leaves installed `.lgx` `manifest.json` files byte-for-byte unmodified. Updated portable `logos/basecamp/flake.lock`.
      - **`fab4f35` (Basecamp 0.4 `"backend": "module"` Migration, `R3-m1` Guard & SPA Polish):**
        - Migrated `kindesk_ui` to Basecamp 0.4's `"backend": "module"` + QtRO `.rep` bridge (`logos.module("kindesk_ui")`), removing the standalone `kindesk_ui_backend` package and eliminating `DEPRECATED: logos.callModuleAsync` warnings. Stateless `KindeskUiBackend` uses mutex-guarded `RelayState` and `LogosShutdown::Asynchronous`.
        - Updated `logos/basecamp/{flake.nix,install.sh,lgx_install.py,README.md}` and `.github/workflows/basecamp-packages.yml` for the 2-package v0.3.0 layout (`kindesk_core` + `kindesk_ui`), with automatic safe removal of legacy standalone `modules/kindesk_ui_backend` on upgrade.
        - Added `StorageAdapter::isRemotelyFetchableLocator` + shared overflow-safe `keyUpdateFrameWireBytes` so >140 KiB `KDK1` offloads fail closed under `peers_failed` when Storage is local-only (`R3-m1`).
        - Disambiguated same-first-word member chips in `frontend/src/components/Header.tsx` (Unicode astral-plane safe) and rebuilt `frontend/dist`. Updated `docs/logos/phase4-gate-review.md` with Apple Silicon Gate #9 numbers (PDF p95 `2.84 ms`, DICOM p95 `3.20 ms`).
      - **`4f8863a` (User-Facing Basecamp Console UI):**
        - Replaced internal `Phase 0` / `Phase 1` / `Phase 3 / 4` headings and raw debug flags in `logos/basecamp/kindesk_ui/src/qml/Main.qml` with **Household Vault**, **Local App**, **Sync & Devices**, and **Encrypted Backup & Restore**, contextual vault actions + Enter-to-unlock, collapsible Pair / Rotate / Restore sections that clear secret fields on collapse, and a pinned bottom status bar. Updated `logos/basecamp/README.md` and `tests/test_logos_phase4.py`.
      - **Verified baseline:** **477 pytest** passed, **52/52 ASan+UBSan `-Werror` ctests** passed, frontend `tsc -b && vite build` clean, and CI workflow run `49755155685` green across `x86_64-linux`, `aarch64-linux`, and `aarch64-darwin`.

## Confirmed Architectural Decisions (2026-12-16)

- **Single canonical React SPA (no full QML medical UI):** Confirmed **HOLD** on Phase 5 QML rewrite. Keeping one React SPA (`frontend/src`) avoids maintaining two clinical UIs across standalone/LAN/mobile and Basecamp; `kindesk_ui` stays a compact vault, backup, pairing, and sync console with one-click **Unlock & Open** browser handoff.
- **Direct `delivery_module` + KinDesk `SyncEngine` (not `loam_core`):** Wired official Basecamp `delivery_module` directly behind `CallbackMessagingTransport` rather than replacing our sync layer with `loam_core`, preserving epoch key isolation, authority-signed `KDK1` rotation, frozen revocation digests, hard-delete purge suppression, and 150 KiB frame offload.

## Current Handoff / Pending Next Steps

1. **Live 2-node validation (`kindesk-basecamp-v0.3.0`) — COMPLETE (2026-12-22):**
   - Validated end-to-end across **Omarchy Linux (`x86_64`, Basecamp 0.4.2)** and **Apple Silicon MacBook (`aarch64-darwin`, Basecamp 0.4.2)** on `4f8863a`, 100% synthetic data:
     - Clean 2-package install (`kindesk_core 0.3.0` + `kindesk_ui 0.3.0`), legacy `modules/kindesk_ui_backend` absent, `host-paths.txt` (`0600`) outside hashed module dir, `0` `DEPRECATED: logos.callModuleAsync` warnings.
     - Single-node smoke, demo family isolation (`Aarav & Priya` stayed local), and SPA header chip disambiguation (`Rohan V.` / `Rohan N.`).
     - 2-node KDP2 pairing (`Epoch 1 · 2 active devices`) and bidirectional encrypted sync (`Rohan Verma`, `Rohan Nair` Omarchy → MacBook; `Meera Iyer` MacBook → Omarchy) via `shared_dir_fallback` (`delivery_module` had no active RLN membership on `logos.test`).
     - Live `KDK1` v2 over-the-wire Epoch Rotation (**Epoch 1 → Epoch 2** pushed to 1 active peer); MacBook **auto-adopted Epoch 2 with no new invite**, decrypted Epoch-2 member **Kabir Rao**, and immediately created an Epoch-2 encrypted backup on live **Logos Storage** (`0 local fallback`).
     - **Cross-device encrypted restore over live Logos Storage P2P:** Omarchy downloaded MacBook's Epoch-2 manifest & DB chunks over Logos Storage (`11 up / 3 down / 0 local fallback`), verified `kdc1_` SHA-256 digests, and atomically restored MacBook's 4-member Epoch-2 vault (`Rohan Verma`, `Rohan Nair`, `Meera Iyer`, `Kabir Rao`).
   - **Tag `kindesk-basecamp-v0.3.0`** published as the verified crypto/sync/Storage baseline.
   - **Local Linux Nix 2.18.1 note:** Nix 2.18.1 rejects portable relative `path:../kindesk_core` in `logos/basecamp/flake.lock` (CI Nix 2.24+ accepts it). For local Linux `.lgx` builds without dirtying `flake.lock`, copy `logos/basecamp/` to a throwaway `/tmp` dir, remove `flake.lock`, substitute the absolute path to `logos/kindesk_core`, run `nix build`, and delete the `/tmp` copy.
2. **Next Milestone — v0.4.0 (`loam` Upstream Contributions + Zero-Friction Family UX):**
   - Full execution plan ready for `pi` / `omp` (`openrouter/deepseek/deepseek-v4.1-flash-1214`) in [`v0.4-loam-ux-plan.md`](v0.4-loam-ux-plan.md).
   - **Track 1 (Upstream `vpavlin/loam-sync`):** contribute optional medical-privacy layers (purged-ID anti-resurrection, epoch-scoped frozen-digest revocation, signed RBSR anti-replay/rate-limiting, `KDK1` epoch rotation).
   - **Track 2 (Upstream `vpavlin/loam-basecamp` / `loam_core`):** LAN/mDNS bearer fallback when RLN is offline, Basecamp 0.4.2 ABI verification, and 1-step QR/short-code pairing rendezvous.
   - **Track 3 (KinDesk v0.4.0 UX):** wire `loam_core` as preferred optional transport (`loam_core` → `delivery_module` → `shared_dir_fallback`), event-driven auto-sync on write + incoming drain (no manual **Sync Now**), 1-step QR/LAN pairing, synced latest-backup pointer (no CID copy/paste), and friendly Logos Storage P2P restore retry/progress.
3. **Deferred optional backlog:**
   - Short negative cache on repeatedly unfetchable offloaded `KDK1` frames (Opus Rev-3 minor `R3-m2`).
   - Optional local-only PWA manifest (`display: standalone`, zero external assets) for frameless browser window launch.
   - Eventual `logos/integration` → `main` merge once v0.4.0 UX is field-validated.

## Open decisions (owner)

D1 household key unlock + recovery (24-word phrase? Keycard?) · D2 does chat history sync? · D3 which
devices run AI extraction · D4 macOS engine packaging · D5 public vs private package catalog · D6 an
always-on peer, and on which box.

## Key sources

docs.logos.co · roadmap.logos.co/testnets (v0.3, v0.4) · logos-co/logos-basecamp `docs/project.md`
(QML sandbox) · logos-co/logos-cpp-sdk (`instancePersistencePath`) · github.com/vpavlin/loam-sync ·
catalogs: logos-co/logos-modules-release, vpavlin/logos-apps, modules.alisher.xyz.
