# KinDesk on Logos Basecamp

KinDesk is a local app for keeping a household's medical records on your own computer: lab reports, scans, medications, and a timeline. Nothing is uploaded to a cloud service. It is an early prototype and not a medical device. Do not make health decisions from it.

> **Synthetic data only:** use the built-in fictional demo family (**Aarav & Priya**) and made-up names. Do not add real people or upload real reports, photos, or scans. Use a throwaway passphrase, not one you use anywhere else.

This build (v0.3.0) runs KinDesk inside **Logos Basecamp**: a household passphrase and a 24-word recovery phrase, the local engine, encrypted backup and restore, pairing a second device, syncing between the two, and rotating the household key.

Highlights:
- **One-click Unlock & Open** unlocks the session, starts the local engine if needed, and opens the React SPA in your browser.
- **Live Logos Delivery & Storage**: sync uses the Logos Delivery and Storage modules when they are available, with automatic fallback to the shared-directory spool and local-only storage when they are offline. The Sync card shows the active transport/storage mode and warns when encrypted blobs fell back to local-only storage.
- **Automatic encrypted epoch-key distribution**: **Rotate Epoch** pushes the new key to active peers and queues offline peers for catch-up, with a clear notice when peers failed and need a fresh KDP2 invite.
- **Two packages only**: `kindesk_core` and `kindesk_ui`; `kindesk_ui` bundles the stateless `kindesk_ui_backend` and talks to it over a same-user local QtRO channel (restricted to kindesk_ui by Basecamp).

---

## Prerequisites

- **Logos Basecamp 0.4**: the AppImage (Linux) or Apple Silicon `.dmg` from [logos-basecamp releases](https://github.com/logos-co/logos-basecamp/releases/latest).
- **Python 3.12+**, **Node 20+**, and **pnpm** (`npx pnpm@9` works if pnpm is not installed).
- **Nix** only if you want to build the packages yourself instead of using a release.

**Platforms:**
- **macOS:** Apple Silicon only (Basecamp has no Intel Mac build).
- **Linux:** `x86_64` or `aarch64`.
- **Windows:** use WSL with the Linux AppImage, and keep the checkout on the Linux filesystem (`~/src/kindesk`, not `/mnt/c`).

---

## Install

1. **Clone the release and build the app.** The engine runs from this checkout, so keep it where it is after installing.

   ```bash
   git clone -b kindesk-basecamp-v0.3.0 https://github.com/chaitanyaprem/kindesk.git
   cd kindesk
   python3 -m venv .venv
   .venv/bin/pip install -e .
   cd frontend && pnpm install && pnpm build && cd ..
   ```

   If `pnpm` fails straight away, run `npx pnpm@9 install` and `npx pnpm@9 build` inside `frontend/`.

2. **Open Logos Basecamp once, then quit it completely.** This creates Basecamp's data directory.

3. **Install the two KinDesk packages** (`kindesk_core` and `kindesk_ui`, which bundles `kindesk_ui_backend`):

   ```bash
   KINDESK_RELEASE=kindesk-basecamp-v0.3.0 logos/basecamp/install.sh
   ```

   The script downloads the packages for your platform from the [GitHub release](https://github.com/chaitanyaprem/kindesk/releases/tag/kindesk-basecamp-v0.3.0), checks them against `SHA256SUMS`, and unpacks them into Basecamp. Nix and `lgpm` are not needed. It also writes a private local-only `host-paths.txt` outside the hashed module directory — under the user config dir (`~/Library/Application Support/KinDesk/host-paths.txt` on macOS, `${XDG_CONFIG_HOME:-~/.config}/kindesk/host-paths.txt` on Linux) — pointing at this checkout and its `.venv`. Installed `.lgx` files and their `manifest.json` stay byte-for-byte unmodified.

   Upgrading from v0.2.0 also removes the old standalone `kindesk_ui_backend` module directory so Basecamp does not try to load a duplicate backend alongside the one bundled in `kindesk_ui`.

   Other ways to get the packages:
   - `KINDESK_LGX_DIR=<dir>`: install `.lgx` files you already have, such as a CI artifact.
   - Neither variable set: build the packages here with Nix.
   - `KINDESK_MODULES_DIR` and `KINDESK_PLUGINS_DIR` override where they are installed.

4. **Restart Basecamp:** quit it completely (on macOS use **Quit**, not just closing the window) and open it again.

---

## Test walkthrough: one device

Open the **KinDesk** tile (green shield with a leaf). The result of each action appears as a note at the very bottom of the screen.

1. **Locked state:** the Session line shows `initialized false`, `unlocked false`. Start Engine, backup, and sync buttons are dimmed.
2. Type a throwaway passphrase (8+ characters) into **Passphrase** and click **Initialize Household**. The Session line shows `initialized true`, `unlocked true`, and a 24-word recovery phrase appears once.
3. Click **Copy & Clear Recovery Phrase**. The phrase disappears from the screen and is on your clipboard. Keep it somewhere for steps 7 and 13, and do not share it in feedback.
4. Click **Start Engine**. The dot turns green with a PID and `health ok`.
5. Click **Open KinDesk in Browser**. The browser opens already signed in. Click the gear icon: Settings shows **Logos mode** and **UDS control** badges.
6. In Settings, click **Reset Demo Family**. The note reads `Seeded synthetic demo family: 2 members · 5 documents · 28 biomarkers`. *(Chat and automatic lab parsing need a local LLM server this test does not set up. Skip them if they say no model is reachable.)*
7. Back in Basecamp, click **Create Encrypted Backup**. IDs starting with `kdc1_` appear under **Manifest CID** and **Recovery Wrap CIDs**. Paste the 24 words into **Recovery phrase** and click **Wipe & Restore Test**, then click it again to confirm. The note reads `Restore finished. epoch 1, …`.
8. Click **Start Engine** and open the browser again. The demo family is back.
9. Click **Sync Now**, **Reconcile Catch-Up**, and **Compact Store**. Each note ends in `finished`. The Sync card shows the live transport and storage line, for example `transport delivery (delivery online)  storage logos_storage (online, 0 up / 0 down / 0 local fallback)`.
10. Click **Lock Session**, then unlock with your passphrase — or use **Unlock & Open** to unlock, start the engine if needed, and open the browser in one click. Lock again and enter a wrong passphrase five times: the Session line shows `locked out true` and even the right passphrase is refused. After 5 minutes the right passphrase unlocks it again.

## Test walkthrough: two devices

You need two computers with KinDesk installed. Call them **A** (the household) and **B** (the new device).

11. On **B**, type a passphrase and click **Prepare Joiner Identity** (not Initialize). Then click **Show Public Keys** and **Copy Public Keys**, and send the copied block to A.
12. On **A**, paste B's block into **Invitee public keys** and click **Create KDP2 Invite**. Then click **Copy Invite** and send the copied block to B. On **B**, paste it into **Invite** and click **Accept KDP2 Invite**. Both devices now show `peers 2 active`.
13. Sync uses the live **Logos Delivery** transport for frames and **Logos Storage** for encrypted blobs when both modules are available. If Delivery is unavailable the Sync card shows `shared_dir_fallback` (spool) and Storage shows `local_only`; in that case sync works through the local spool directory `module_data/kindesk_core/<id>/synthetic-sync-spool` inside Basecamp's data directory (`~/Library/Application Support/Logos/LogosBasecamp` on macOS, `~/.local/share/Logos/LogosBasecamp` on Linux), which you can copy both ways without overwriting or deleting, for example:

    ```bash
    rsync -rt --perms --ignore-existing --exclude '.*' "$A_SPOOL/" "b-host:$B_SPOOL/"
    rsync -rt --perms --ignore-existing --exclude '.*' "b-host:$B_SPOOL/" "$A_SPOOL/"
    ```

    Add a member with a made-up name in A's browser, click **Sync Now** on A, then **Sync Now** on B. The member appears in B's browser. Do the same the other way round. The demo family never syncs: it stays on the device that seeded it. If Storage was offline and the Sync card warns that encrypted blobs fell back to local-only storage, create a fresh backup once Storage is online so another device can restore it.
14. On **A**, paste the 24 words into **Epoch rotation → Recovery phrase** and click **Rotate Epoch**. A shows `epoch 2` and the note reports how many peers were pushed, pending, or failed. Active peers adopt epoch 2 automatically; offline peers are queued and catch up on **Reconcile Catch-Up**, or can be re-paired with **Create KDP2 Invite → Accept KDP2 Invite**. Any failed peer gets an amber notice telling you to re-pair. Click **Create Encrypted Backup** on A: the note ends in `epoch 2`.

---

## Troubleshooting

- **Tile will not open, or Basecamp says files changed after install:** quit Basecamp, run `install.sh` again, and reopen Basecamp.
- **Tile shows "Connecting to kindesk_ui_backend...":** wait a moment for the bundled backend to load; if it stays there, quit Basecamp completely and reopen it.
- **Linux, Open KinDesk in Browser fails:** install `xdg-utils` and click the button again.
- **The session locks itself:** it times out when idle. Unlock again with your passphrase.

---

## Feedback to send back

- Your OS and architecture (macOS Apple Silicon, Linux x86_64 or ARM, Windows + WSL)
- Basecamp version
- Which numbered steps (1–14) worked and where anything failed
- Exact error text from the note at the bottom of the KinDesk screen or from the terminal
- A screenshot of the KinDesk screen (and the browser if anything looked wrong). **Crop out the 24-word phrase if it is visible.**
- Anything confusing, including labels that assumed you already knew KinDesk
