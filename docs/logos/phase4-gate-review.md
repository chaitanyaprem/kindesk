# KinDesk on Logos — Phase 4 Gate Review

> Date: **2026-12-11** · Branch: `logos/integration` · Evaluated against
> [`logos-architecture-proposal.md`](logos-architecture-proposal.md) §8 (10-point QML gate) and §9 (invariants).
> All tests, benchmarks, and probes ran on **100% synthetic data in throwaway `/tmp` vaults** — zero real PHI.

---

## Executive Verdict: **HOLD Phase 5 (QML Rewrite) — Ship Logos-Native KinDesk with Browser UI**

Per [`logos-architecture-proposal.md`](logos-architecture-proposal.md) §8:
> *"Move the UI to QML only if **all** of these hold, with the browser UI on Logos-native data… If the gate fails, KinDesk stays **Logos-native with the browser UI**, which is a complete product in its own right."*

- **8 of 10 engineering, security, crypto, sync, backup, auth, and RLN criteria PASS** with automated offline + live multi-engine + ASan/UBSan + adversarial Claude Opus 5.5 verification.
- **2 criteria block an immediate ~14.8k-LOC QML UI rewrite:**
  - **Gate #5 (Basecamp / Logos stability — HOLD):** Real macOS Basecamp testing (`logos/mac-basecamp-test`) surfaced active packaging and platform churn (`lgpm` dropping package-root `assets/`, post-install `manifest.json` re-hashing for `host-paths.txt`, `--allow-unsigned` / WARN signature policy, `--access-policy` off by default, C3A module interface still draft, Nix 2.18 vs 2.24 relative flake-input lock behavior, and `storage_module`/`loam_core` SDK ABI version pinning).
  - **Gate #9 (QML DICOM/PDF spike — CAUTION / HOLD):** Measured warm loopback round-trip latencies (**p50 53.9–90.9 ms, p95 111.3–163.8 ms** per DICOM frame decode; **p50 50.3–80.3 ms, p95 103.3 ms** per PDF page PNG) are fine for discrete PDF page turns, but too slow for smooth 30–60 fps interactive DICOM window/level dragging compared to the React SPA's in-memory `<canvas>` renderer (~1–2 ms). In addition, Print Brief currently uses HTML + `window.print()`, which Basecamp's QML sandbox does not support (requiring a new PDF generator).

**Recommendation:** Ship **Logos-native KinDesk with the Browser UI** (Basecamp `kindesk_core` + stateless `kindesk_ui_backend` + `kindesk_ui` status/auth/backup/sync/pairing screen launching the React SPA on `127.0.0.1:8770` via single-use 15 s login handoff). Revisit Phase 5 QML only when Basecamp ships stable `lgpm` packaging, default-on `--access-policy`, and a RAM-only `QQuickImageProvider`.

---

## 10-Point Gate Scorecard

| # | Criterion | Status | Evidence & Measured Numbers |
| --- | --- | --- | --- |
| **1** | Every current browser feature works unchanged on a synced device | **PASS** | `tests/test_logos_phase4.py` (16/16 consecutive runs, 0 flakes) and live two-engine `scripts/run_phase4_gate_suite.py` (5/5 PASS) verified 14 HTTP endpoints on synced Device B: cookie + POST one-time handoff auth, `/api/system/status` (`logos` block + `0700`/`0600`), lab PDF upload & page PNG, AES-256 encrypted PDF wrong-password 400 + RAM-only unlock (0 password hits across DB/WAL/vault files), biomarker verify, clinical profile CRUD (meds/allergies/conditions/vitals/immunizations/scenarios), labs trends, timeline, overview, 1-page print brief, DICOM study/pixel decode, Ask KinDesk 0 ms emergency pre-check, and cross-member 404s. |
| **2** | Sync convergence & sticky `verified = 1` across ≥2 devices | **PASS** | Proven in `test_three_real_engines_offline_edit_reconnect_and_converge_e2e`, `test_household_kdp2_pairing_rotation_and_recovery_restore_e2e`, `tests/test_logos_phase4.py`, and `scripts/run_phase4_gate_suite.py`: `canonical_synced_state(A) == canonical_synced_state(B)` across offline edits and reconnect; higher-HLC remote `verified = 0` patch never downgrades `verified = 1`; all read-model tie-breakers in `backend/agent.py` use `COALESCE(sync_uid, id)` for identical cross-device ordering. |
| **3** | Backup → restore on a fresh machine end to end | **PASS** | Verified in `test_real_engine_backup_wipe_restore_e2e`, `test_restore_is_atomic_when_a_chunk_is_corrupt`, `test_household_kdp2_pairing_rotation_and_recovery_restore_e2e`, and live on macOS Basecamp (`logos/mac-basecamp-test`): online SQLite snapshot + 256 KiB padded chunks + verified dedup + atomic `renameat2(RENAME_NOREPLACE)` staging restore → row-identical DB dump + SHA-256-identical files. |
| **4** | No-plaintext-egress test + full pytest + `pnpm build` + sanitizers green | **PASS** | Zero-plaintext byte scans pass across wire frames (`KDS1`/`KDR1`), Storage blobs (`kdc1_*`), `SealedEventStore` files, and encrypted `keyring_state.kdl1`. Full test suites green: `.venv/bin/pytest -q` → **473 passed, 0 skipped**; `cd frontend && tsc -b && vite build` → **0 errors**; C++20 `kindesk_core` RelWithDebInfo `-Werror` & ASan+UBSan `-fno-sanitize-recover=all -Werror` → **39/39 ctests passed, 0 warnings, 0 sanitizer findings**. |
| **5** | Basecamp / Logos stability (no pending C3A rewrite / ABI churn) | **HOLD** | Real macOS Basecamp integration (`logos/mac-basecamp-test`) required workarounds for `lgpm` dropping `assets/`, post-install `manifest.json` hash recomputation for `host-paths.txt`, `--allow-unsigned` installs, `--access-policy` off by default, and exact `logos-module-builder` commit pinning (`9d3b7cc1`). Linux Nix 2.18 also rejects the relative `path:../kindesk_core` lock entry accepted by Nix 2.24+ on macOS. Upstream C3A module contracts remain draft. |
| **6** | Device removal + key rotation + recovery-phrase restore end to end | **PASS** | Verified in `test_household_kdp2_pairing_rotation_and_recovery_restore_e2e`, `test_epoch_key_isolation_and_recovery`, `test_revoked_peer_cannot_forge_new_epoch1_events_after_removal`, and `test_revoked_sender_keyring_invite_is_refused`: independent random `EpochKey`s, frozen per-frame SHA-256 allowlist on revocation, `KDP2` post-rotation joiner catch-up across epoch-1 + epoch-2, and offline 24-word recovery phrase recovering epoch-2 via `EpochKeyRecovery` wraps without ever persisting `HouseholdRootKey` on disk. |
| **7** | RLN-budget load stays inside one node's shared message budget | **PASS** | Measured in `test_rln_budget_100_events_benchmark` (ASan+UBSan): **0 idle messages** (no timer chatter — on-change & on-reconnect only); **100 synthetic clinical events** offline catch-up via wire `KDR1` RBSR = **102 wire frames** (`2 KDR1` control frames + `100 KDS1` data frames), **436,592 B** total, **max frame 4,363 B** (vs 153,600 B / 150 KiB hard Delivery cap); oversize >96 KiB payloads offload to Storage. Protected against amplification by 60 s timestamp skew window, 4096-entry FIFO replay cache, and per-signer reply rate limiter. |
| **8** | Enforced `--access-policy` or core-enforced auth ready | **PASS** | **Core-enforced session auth** implemented in `HouseholdController` (`logos/kindesk_core/src/household_controller.{hpp,cpp}`) and wired into Basecamp `kindesk_core`: PBKDF2-HMAC-SHA256 (210,000 iterations, 10M cap) + HKDF-SHA256 domain separation + `CRYPTO_memcmp`, 5-failure / 300 s lockout, 15-minute idle auto-lock with RAM key wipe & engine shutdown, encrypted `keyring_state.kdl1` (`EnvelopeKind::LocalKeyringState`), never-persisted `HouseholdRootKey`, zero PHI/secrets/`device_id` on unauthenticated status endpoints, and stateless `kindesk_ui_backend`. |
| **9** | QML spike: DICOM window/level round trips & PDF page latency acceptable | **HOLD** | Measured by `scripts/run_phase4_gate_suite.py` (20 warm loopback requests each): **PDF page PNG** `p50 = 50.3 ms` (idle) / `80.3 ms` (under load), `p95 = 100.1–103.3 ms`, `max = 107.3–112.3 ms`; **DICOM pixel decode** `p50 = 53.9 ms` (idle) / `90.9 ms` (under load), `p95 = 111.3–163.8 ms`, `max = 116.8–177.1 ms`. Acceptable for PDF page flips, but ~50–160 ms per round-trip is inadequate for fluid DICOM window/level dragging compared to React's local `<canvas>`. Print Brief also needs a new server-side PDF generator. |
| **10** | Decrypted image cache decided (RAM-only provider vs hardened disk cache) | **DECIDED** | **Decision: Do not write decrypted PHI images outside `KINDESK_DATA_DIR` while the browser UI serves them in-memory.** Basecamp's QML sandbox blocks `data:` URLs and restricts `Image` loads to `<view install dir>/cache/` (outside `KINDESK_DATA_DIR`, exposed to Spotlight/Time Machine unless explicitly excluded and vulnerable to crash leftovers). Any future Phase 5 QML port MUST either (a) use a Basecamp-supported RAM-only `QQuickImageProvider`, or (b) implement a dedicated `0700`/`0600` LRU cache excluded from Spotlight/Time Machine (`com.apple.metadata:com_apple_backup_excludeItem` / `.metadata_never_index`), purged on `lockSession()`, and crash-swept on boot before rendering any page/DICOM frame. |

---

## Phase 4 Implementation Summary

1. **C++20 `HouseholdController` & Adapter Seams (`logos/kindesk_core/`):**
   - `src/crypto.{hpp,cpp}`: `EnvelopeKind::LocalKeyringState = 5`, `fromHex`, `deriveLocalAuthAndWrapKeys` (PBKDF2-HMAC-SHA256 + HKDF-SHA256, 10k–10M iteration bounds).
   - `src/device_identity.{hpp,cpp}`: `fromPrivateSeeds`, `exportPrivateSeeds`, `clear()`, atomic `unsealKeyringInvite` output handling.
   - `src/logos_adapters.{hpp,cpp}`: `CallbackStorageAdapter` (digest-verified seam for `storage_module`), `CallbackMessagingTransport` (150 KiB-enforcing seam for `loam_core`/`delivery_module`), and `SharedDirMessagingTransport` (cross-process `0700`/`0600` atomic `.part`→`.wire` spool).
   - `src/household_controller.{hpp,cpp}`: core-enforced session auth, idle expiry on every entry point, encrypted `keyring_state.kdl1`, never-persisted `HouseholdRootKey`, `KDP2` pairing (atomic topic check), epoch-isolated backups & recovery-phrase restore, atomic epoch rotation & peer revocation, and sync orchestration.
   - `tests/test_phase4_gate.cpp`: 6 ctests covering auth/lockout/encrypted state, adapter tamper/oversize refusal, 100-event RLN benchmark, 3-real-engine pairing→rotation→recovery E2E, bad-invite preservation, and idle expiry + spool hygiene.
2. **Basecamp Packaging & QML Status/Sync UI (`logos/basecamp/`):**
   - `kindesk_core` v0.2.0: 23 PHI-free methods over `HouseholdController` (`kSyntheticPassphrase` and `testingRecoveryPhrase()` removed), `reconcileLockStateLocked()` engine teardown on lock/expiry, atomic `initializeHousehold` phrase preservation, safe cross-platform browser launch (`open` on macOS, double-fork `execv` `/usr/bin/xdg-open` with `pipe2(O_CLOEXEC)` on Linux), and `wipeAndRestoreTest` refused under `KINDESK_VAULT_DIR`.
   - `kindesk_ui_backend` v0.2.0: pure stateless relay (0 keys, 0 tokens, 0 passphrases).
   - `kindesk_ui/Main.qml` v0.2.0: pure `QtQuick`/`QtQml` Session Auth, Phase 0 Engine, Phase 1 Backup/Restore (2-click armed wipe, masked phrase inputs), and Phase 3/4 Sync, Pairing & Epoch Rotation controls.
   - `flake.nix` (`x86_64-linux`, `aarch64-linux`, `aarch64-darwin`) and `install-linux.sh` (alongside `install-macos.sh`).
3. **Engine Status & Gate Suite (`backend/`, `frontend/`, `tests/`, `scripts/`):**
   - `backend/routers/system.py`: PHI-free `logos` block on `/api/system/status` (backwards-compatible with non-Logos installs).
   - `backend/agent.py`: deterministic `COALESCE(sync_uid, id)` tie-breakers across read models.
   - `frontend/src/types.ts` + `frontend/src/components/SettingsModal.tsx`: read-only "Logos Sync Engine" status block when `logos_mode` is active.
   - `tests/test_logos_phase4.py` & `scripts/run_phase4_gate_suite.py`: automated offline and live two-engine Gate #1/#2/#9 suites.

## Adversarial Review Trail
- **Phase 4 v1 review:** REVISE (1 Blocker `B1`, 4 Majors `M1–M4`, Minors/Nits).
- **Phase 4 rev2 re-review (Claude Opus 5.5, high effort):** **APPROVE** — all prior Blockers, Majors, and Minors verified fixed under ASan+UBSan + adversarial probes; remaining non-blocking polish items (`N1`, `N2`, `N3`, `N5`) applied and re-verified before commit.
