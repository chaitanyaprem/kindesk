# How community apps are built on Logos — survey of vpavlin and xAlisher repos

> Research note, 2026-12-10. Sources: public READMEs at github.com/vpavlin and github.com/xAlisher
> (68 and 84 Logos-related repos pushed in 2026, respectively). Hobby/experimental projects,
> not official Logos products. Some READMEs say "not audited". They are a strong signal of the
> *idiomatic* architecture, not a spec.

## 1. The common shape (nearly every app)

```
┌──────────── Basecamp (desktop) ────────────┐          ┌── always-on box ──┐
│  <app> view   (ui_qml, pure QML)           │          │  logosctl/logoscore│
│     │ logos.callModule / .rep typed API    │          │   <app>_core       │  ← same binary,
│     ▼                                      │          │   (headless "hub") │    no server
│  <app>_core   (core module, C++ or Rust)   │◄─Delivery─►                   │
│     │  event log · crypto · engine · SQLite│          └────────────────────┘
│     ▼                                      │                    ▲
│  shared infra modules: loam_core →         │                    │ Delivery
│  delivery_module, storage_module, keycard, │          ┌── Android (RN/Expo) ┐
│  ai_gateway_core, eth_rpc_module …         │          │ TS mirror of the fold│
└────────────────────────────────────────────┘          └──────────────────────┘
```

1. **Core + view split.** All logic lives in `<app>_core` (`"type": "core"`, `"interface": "universal"`
   C++ *or* Rust `cdylib`). The view is a **thin, pure-QML** `ui_qml` module that calls the core and
   renders JSON. Examples: `kym_core` + `kym`, `whisperbox_core` + view, `perun_core` + `perun_analytics`,
   `fileverse_core` + `fileverse_ui`, `reflection_core` + `reflection`, Scala `scala` + `scala-ui`.
   - xAlisher's `rln-basecamp` is called "the first `backend: module` reference implementation":
     a `ui_qml` module whose C++ backend runs as its own core module and reaches other modules through
     **generated typed clients** (`modules().delivery_module …`), with a `.rep` file as the view contract.
2. **The core doubles as a headless hub.** The same core binary runs under `logoscore`/`logosctl` on an
   always-on machine, giving availability without a server (KYM, Perun, WhisperBox, Scala).
3. **No web UIs inside Basecamp.** None of the apps embed a web view. Perun *rebuilt* its React web app
   as native mobile + Basecamp QML, and archived the web version as `perun-legacy`.
4. **Mobile = React Native/Expo with a TypeScript mirror of the core**, kept honest by cross-language
   parity tests (C++ ↔ TS golden vectors and convergence property tests).

## 2. Data & sync pattern (KYM, Scala, WhisperBox, Reflection)

- **Append-only event-log CRDT.** State is a pure fold over the merged log. Merge = union-by-id
  (+ signer) ordered by a **Hybrid Logical Clock**, which is idempotent, commutative and convergent.
- **Catch-up via recursive RBSR** (range-based set reconciliation): a returning device pulls only the
  id-exact delta.
- **Shared libraries** instead of per-app sync code: vpavlin's `loam-sync` / `logos-sync` (envelope,
  HLC, merge, RBSR) and `logos-transport`.
- **Everything signed + sealed.** Events are always signed (secp256k1, identity = address). Payloads
  are E2E encrypted (household key in KYM; ECIES to a form key in WhisperBox; AES-256-GCM key carried in
  an invite link in Scala). "The network only ever moves sealed bytes."
- **Local persistence** in the core (SQLite in Perun, KV/event-log files in Scala).
- **Message size matters.** Perun benchmarks that a normal run fits in one **150 KB Delivery message**.
  Larger blobs go to Storage.

## 2b. How DB / state data is actually persisted (from source, 2026-12-10)

- **No surveyed app uses a Logos-hosted DB.** Each core module keeps its own files on local disk.
  The network carries only sealed events and blobs. (KinDesk rejects a Logos-hosted DB for a separate
  reason: data there would be public, and KinDesk data must stay private.)
- **Where:** the SDK gives every module `instancePersistencePath()`, "per-instance writable data
  directory the host owns … config, caches, small databases. **Wiped on uninstall; survives
  upgrades.**" (logos-cpp-sdk README; the base path is set by liblogos
  `logos_core_set_persistence_base_path`).
  - **Gotcha:** KYM and WhisperBox deliberately *don't* use it. Basecamp can run several instances of a
    core behind one view and route calls to different instances, and a per-instance dir isolates
    them. WhisperBox also lost its identity on every launch, because an AppImage mount changed
    the working dir. Both use a fixed `~/.kym-core` / `~/.whisperbox-core`, overridable by env
    (`KYM_CORE_DATA`, `WHISPERBOX_CORE_DATA`), prove the directory is writable, and show the folder
    in the UI (WhisperBox ADR 0014).
- **Formats:**
  - Event-log apps (KYM, Scala, WhisperBox) store the log as JSON files, written atomically via
    temp + rename. For example, Scala keeps `calendars.json`, `logs/<id>.json` and `kv.json`; KYM keeps
    `budgets.json`, `<budget>/log.json` and `pair.key`. State is rebuilt by folding the log on
    load, and unreadable files are quarantined.
  - **SQLite where a query model is needed:** Perun's `perun_core` uses `sqlite3` directly (`runs`,
    `annotations` tables, JSON payload columns, additive `ALTER TABLE` migrations on open). That is
    the same pattern as KinDesk's `init_db()`.
  - Key material lives in its own module (`keystore_module`: scrypt keystore vaults). Configuration
    arrives "by method call, never as a file".
- **Sync libraries don't own storage:** `loam-sync` asks the app for a store adapter
  (`allEvents()` / `append(e)`), so each app chooses JSON files or SQLite.
- **What stays local only** (WhisperBox ADR 0014): drafts, plaintext copies of your own answers,
  seen counters, and UI preferences are never put on the network.
- **Blobs:** sealed bytes go to Logos Storage. Perun ADR 0004 keeps `blobId = sha256(sealed)` as
  the local handle and adds `storageCid` *after* upload, because Storage only issues the CID once an
  upload completes. Storage is a replication target, not something capture has to wait on. Scala
  ADR 0017 adds an always-on hub that replicates attachments so members can fetch them while the
  author is offline.
- **Scaling lesson** (WhisperBox ADR 0024): "every node holds everything + RBSR every 60 s" made
  traffic grow with the square of the node count on `logos.test`. v2 is "store first, creator served":
  the owner's node/hub holds the data, others publish/fetch via Delivery Store, and idle apps must
  not chatter, because RLN gives each node a shared message budget.
- **Desktop Delivery Store history is unverified.** The `loam-sync` README says there is no desktop
  Store query, while WhisperBox ADR 0024 describes publishing/fetching through Delivery Store. Verify
  on a real Basecamp before relying on it; the KinDesk design (catch up from online family peers,
  optional always-on peer) holds either way.

## 3. Shared infrastructure modules (compose, don't re-implement)

| Module | Author | What apps get |
| --- | --- | --- |
| `loam_core` | vpavlin | **Transport facade** (`start/join/sendSealed/received`) over Delivery + BLE mesh (LoRa later), frame dedup; **identity/signing service** with Keycard. Apps never hold private keys. Used by KYM, Qaku, Perun, WhisperBox, Reflection. |
| `ai_gateway_core` + `ai_gateway` | vpavlin | Local/private AI for every app. Connectors: Ollama, llama.cpp, LM Studio (on-device) plus opt-in remote providers labelled by privacy tier. Views call `logos.request("ai.ask"/"ai.chat", …)` intents; the user sees what's sent. Cores call `chat(caller, requestJson)` (OpenAI format, `minPrivacy`). |
| `storage_module` / `storage_gateway` | official / vpavlin | Logos Storage. The gateway has the same API but uses a *remote* always-on Storage node, because a laptop node sits behind NAT and sleeps. |
| `stash` + `beacon` | xAlisher | "Upload a file → get a CID" service for other modules; Beacon inscribes CIDs on chain. |
| `keycard` | xAlisher | Smartcard auth/signing, reused by `loam_core`. |
| `shrooms-backup` | vpavlin | **restic over Logos Storage** on your own mirrors: dedup, encryption, snapshots, a key per source, mirrors keep deletions for 30 days and only ever hold ciphertext. |
| `ipfs_module`, `tor-basecamp`, `eth_rpc_module` | vpavlin / xAlisher / official | Optional network adapters, used when present. |

## 4. Distribution

- Packages are signed **`.lgx`** files built with Nix (`nix build .#lgx-portable`, `lgx sign`) for
  linux-x64/arm64 and darwin-arm64. CI on `module-v*` tags regenerates `index.json`.
- A **package repository** is a URL to `logos-repo.json` (name, `indexUrl`, `trustedSigners`) →
  `index.json` (`schemaVersion: 2`, versions with `url`, `rootHash`, manifest, signature) → `.lgx`.
  These are the "package sources" added in Basecamp → Settings → Package Repositories:
  - vpavlin: `https://apps.vpavlin.xyz/logos-repo.json`, also `vpavlin/logos-apps/basecamp/logos-repo.json`
  - xAlisher: `https://modules.alisher.xyz/logos-repo.json` (same index as `apps.alisher.xyz`; catalog in `logos-basecamp-modules`)
- `basecamp-repo-mgr` (`lgxrepo`) is a self-hostable repo server (LAN mode with mDNS, or server mode
  with RBAC). It is handy for a private household or dev channel.
- Android ships separately via F-Droid repos. APKs are signed locally.

## 5. Gotchas they hit (worth remembering)

- Apps depending on `loam_core` must share its **SDK ABI** (module-builder / cpp-sdk versions).
- `logoscore` silently dropped cross-module events emitted from a non-Qt thread (vpavlin repro repo).
- Stash pins `storage_module` v0.3.2 because a newer fork deadlocked `uploadUrl`.
- Never put `;` in a `metadata.json` string (CMake reads it as a list).
- Chat interop: `peers_core` forks libchat and does **not** interoperate with stock `chat_module`.
  Pick one network.
- QML views are tested offscreen with a mocked `logos.callModule` harness. xAlisher's
  `basecamp-headless-kit` drives Basecamp UI headlessly.

## 5b. The official catalog and the other public catalogs (read 2026-12-10)

| Catalog (package source) | Packages | core / ui_qml |
| --- | --- | --- |
| **Logos default:** `raw.githubusercontent.com/logos-co/logos-modules-release/refs/heads/main/logos-repo.json` (built into `package_downloader`) | 75 | 50 / 25 |
| vpavlin: `apps.vpavlin.xyz/logos-repo.json` (a mirror is at `vpavlin/logos-apps/basecamp/logos-repo.json`) | 50 | 27 / 23 |
| xAlisher: `modules.alisher.xyz/logos-repo.json` (`apps.alisher.xyz` serves the same signed index, hosted as release assets on `xAlisher/logos-basecamp-modules`) | 13 | 5 / 8 |

The `index.json` entries carry: `releasedAt`, `publisherRef`, `url(s)`, `size`, `sha256`, `rootHash`, `signature`,
and a `manifest` (`name`, `type`, `main`, `view`, `dependencies` with semver ranges like `~0.1.0`,
`provides`, `category`, `hashes`, `manifestVersion`).

### Patterns in Logos's own apps (wallets, chains, infra)

- **A "family" per product, split by trust role.** For example, Monero ships 7 packages:
  `monerod_module` (node), `monero_node_module`, `monero_wallet_core_module` (engine),
  `monero_wallet_backend` (coordinator), `monero_wallet_ui` (GUI), `monero_wallet_cli` (headless
  surface) and `monerod_ui`. Zcash and Bitcoin repeat the same shape.
  - The **backend/coordinator** "holds no key material and caches no password". It keeps the
    registry, polls the engine into events, and runs writes as **build → review → broadcast**.
  - Every GUI has a **CLI twin** (`*_cli`, e.g. `evm_signer_cli`, the "logosctl equivalent of the
    signer UI"), so the same family runs headless.
- **Key custody is one module with role-based callers.** `keystore_module` (Rust: alloy,
  eth-keystore, bip39/32) only lets addresses, signed payloads and re-encrypted keystore JSON cross its
  boundary. `configure` assigns `approvers` / `custodians` / `managers` by **caller module name**.
  `evm_signer_ui` is "the only surface that renders what is to be signed and takes the vault password".
- **Intents (`provides`) connect apps.** For example: `evm.signing.approve`, `evm.transactions.send`,
  `monero.wallet.unlock`, `tor.manage`, vpavlin's `ai.ask` / `ai.chat` / `ai.session` and
  `whisperbox.respond`, and xAlisher's `feedback.open`. Another app calls `logos.request(intent, …)`.
  Basecamp routes it, shows the user what's asked, and offers to install a provider if none is present.
- **Process isolation + access policy.** `ui_qml` views load out of process (`logos-view-module-runtime`
  `ui-host`, Qt Remote Objects from the `.rep`). An app's backend can run as a core module
  (`"backend": "module"`, named `<app>_backend`). Basecamp restricts an app's backend to its own view.
  `--access-policy` with `"mode": "enforce"` turns on deny-by-default inter-module calls through
  `capability_module`, with `allowedCallers` per target. It is **off by default**, because the derived
  allow-list doesn't yet include `ui_qml` callers.
- **Install-time trust.** Packages are Ed25519-signed. Basecamp keeps a keyring of trusted
  publishers. Names in Logos's catalog are reserved, so a package using one must be Logos-signed.
  The signature policy is still WARN, so trust is a user gate, not enforcement.
- **Small sealed cores.** `feedback_core` is a single C++ module that exposes
  `seal(payloadJson) → ciphertext_b64` (libsodium `crypto_box_seal`). The QML view collects input,
  calls it, and sends the ciphertext over Delivery.
- **Most used dependencies (official):** `keystore_module`, `eth_rpc_module`, `lez_core`, `tor_module`,
  `delivery_module`. **Community:** `delivery_module` and `loam_core` dominate, then `storage_module`.

### Package → source repo → architecture (both community catalogs)

| Package(s) | Source repo | Shape |
| --- | --- | --- |
| `feedback_ui` + `feedback_core` | logos-co/feedback-app, feedback-module | Small sealing core (`crypto_box_seal`) + view; sends ciphertext over Delivery; `provides: feedback.open` |
| `radio_module` + `radio_ui` | xAlisher/booth-basecamp | Core **bundles native binaries** (`mediamtx`, `tor`, `ffmpeg`) inside the `.lgx`; announces over Delivery, streams direct or `.onion` |
| `receiver_ui` | xAlisher/receiver-basecamp | **Single `ui_qml` with C++ backend** ("logos-delivery-demo shape"): the Delivery client lives in the `ui-host` process, no separate core |
| `rln_ui` | xAlisher/rln-basecamp | `ui_qml` with `"backend": "module"`: the backend runs as core `rln_ui_backend`, with typed clients to `delivery_module` / `rln_module` / `rln_lez_module` |
| `node_remote` + `node_remote_ui` (+ `blockchain_module`) | xAlisher/node-remote | Remote control from a phone through a **Tor v3 onion service with client auth**, paired by QR. Remote access works today, without waiting for Logos peering |
| `docs_logos` | xAlisher/docs-logos | Single view + C++ backend; local BM25 over a bundled `docs.json` corpus; embedded HTML→Markdown crawler |
| `archive` + `archive_ui` | xAlisher/ia-basecamp | Reads append-only channels from LEZ; download → verify checksum → store in Logos Storage with deterministic naming, so independent copies converge on one CID |
| `zk_guess_game` | — | Game over Delivery rooms |
| `qaku_core` + `qaku` | vpavlin/qaku-logos | TS spine (`contract`/`engine`/`sync`) + C++ mirror core + QML view + RN app; SDS Reliable Channels; built from the **`vpavlin/logos-skills`** playbook |
| `drand_core` + `drand` | vpavlin/drand-relay | **Service module** for other modules: `verify`, `roundAt`, timelock `seal`/`open`; relays rounds onto a Delivery topic |
| `bubble_core` + `bubble`, `rln_gifter_module` | vpavlin/bubble2rln | Deterministic game whose PoW-backed replay earns an RLN membership |
| `reelcut_core` + `reelcut` | vpavlin/reelcut-basecamp | **The core drives a heavy external tool**: runs `ghcr.io/vpavlin/reelcut` with podman/docker (or a binary on PATH), keeps jobs, retries from the failed step; pure-QML view renders `snapshot()` |
| `dufs_core` + `dufs` | vpavlin/dufs-basecamp | File browser across HTTP servers **and Logos Storage**; `provides: dufs.open`, deep links `basecamp://intent/dufs.open?p=…` |
| `shrooms_core`, `shrooms`, `shrooms_agents`, `foray*` | vpavlin/shrooms, foray | Core talks to an **external daemon over its unix control socket** (WireGuard mesh with Waku rendezvous); Foray is a shared to-do list on that mesh |
| `kith` + `kith_ui`, `scala` + `scala_ui` | vpavlin/kith-sdk, scala, scala-sdk | Core + view, plus a TS SDK for React Native ("mobile half") |
| `ai_gateway*`, `whisperbox*`, `kym*`, `perun*`, `reflection*`, `p2panda*`, `fileverse*`, `ipfs_module`, `storage_gateway`, `loam_core`/`loam_ui`/`ble_mesh`, `keycard*` | see §1–3 above | |

Three more integration shapes appear here:

- **The core module as a supervisor of an external process or container** (reelcut, shrooms,
  ipfs_module/Kubo, booth's mediamtx).
- **A single view with an in-process backend** for apps that don't need headless operation.
- **Tor onion services** for remote device access today.

## 6. What this means for KinDesk

> **Superseded by [`logos-architecture-proposal.md`](logos-architecture-proposal.md) v4 (2026-12-10).**
> §1–§5 still describe the ecosystem accurately; the *recommendations* below are the pre-review reading.
> Where v4 decided otherwise, the v4 line is quoted inline — the numbered items are kept so the review
> trail stays readable.

The closest analogues are **KYM** (household-shared, E2EE, local-first finance) and **Perun**
(React web app → core module with SQLite + QML view + mobile). What this survey contributed to
[`logos-architecture-proposal.md`](logos-architecture-proposal.md):

1. **Don't write our own op-log/sync.** Adopt the `loam-sync` pattern (event-log CRDT + HLC + RBSR)
   and depend on `loam_core` for transport + identity/Keycard signing. *v4: the **engine** owns the event
   log and the fold; `kindesk_core` keeps its own sealed-event index and pulls/pushes over a `0600`
   unix socket (`GET /sync/events?after_seq=`, `POST /sync/apply`).*
2. **LLM:** *v4 keeps `ai_gateway_core` and `chat_module` **out of v1**.* KinDesk's own 4-tier router stays
   the only path for clinical extraction. Revisit the gateway later, pinned to on-device only for PHI.
3. **Backups:** *v4 does **not** use restic.* An encrypted **online** SQLite backup (`VACUUM INTO` /
   `Connection.backup()`) plus a manifest of `(blob_id, storage_cid)`; blobs are uploaded and fetched
   once, deduplicated, in fixed-size padded chunks. That keeps shrooms-backup's useful properties
   (ciphertext only, deduplicated, no monolithic snapshot) without a second tool.
4. **Always-on hub:** the household box runs `kindesk_core` headless under `logosctl`, which is the
   same pattern as KYM/Perun hubs. A `storage_gateway`-style split lets laptops use the hub's Storage node.
5. **UI:** expect a **pure-QML view** — nobody embeds web views. *v4: the port is **conditional** and, if
   the phase-4 gate passes, it is the **whole** UI (waves A/B/C), not a partial twin. Until then the
   React SPA on `127.0.0.1` is the product.*
6. **Follow the official family split:** `kindesk_core` (engine supervisor + vault + keys),
   `kindesk_ui_backend` (coordinator for the view; holds no keys, caches no passphrase) and `kindesk_ui`
   (view). Household-key custody stays in `kindesk_core`, whose callers are listed by name.
   *v4: **no `kindesk_cli`** — `logosctl` drives the core headless. **No intents**: the core's Logos
   interface exposes no PHI, secrets or plaintext export in phases 0–4, and `--access-policy` is off by
   default, so `capability_module` is defense in depth rather than a boundary.*
7. **Python backend** remains the outlier. Every surveyed core is C++ or Rust. **Reelcut and Shrooms
   show the accepted answer:** a thin `kindesk_core` supervises the existing FastAPI service and talks to
   it over a unix socket. *v4: a **local `.venv` first**, bundled `uv` venv later — no podman image in v1
   (reelcut's container is its own choice, not a requirement).* No port of the domain logic is needed to ship.
8. **Remote/phone access:** copy node-remote (a Tor v3 onion with client auth, paired by QR) instead of
   waiting for Logos peering. Keep LAN/VPN as the fallback. *v4: phase 6.*
