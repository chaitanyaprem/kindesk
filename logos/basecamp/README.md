# KinDesk on Logos Basecamp

KinDesk is a local app for keeping a household's medical records on your own computer: lab reports, scans, medications, and a timeline. Nothing is uploaded to a cloud service. It is an early prototype and not a medical device. Do not make health decisions from it.

> **Synthetic data only:** use the built-in fictional demo family (**Aarav & Priya**) and made-up names. Do not add real people or upload real reports, photos, or scans. Use a throwaway passphrase, not one you use anywhere else.

This build (v0.4.0) runs KinDesk inside **Logos Basecamp**: a household passphrase and a 24-word recovery phrase, the local engine, encrypted backup and restore, and two or more devices that stay in sync.

New in v0.4.0:
- **Pair a device with a short code.** Type the code on the second device and check that both show the same 6 digits.
- **Automatic sync.** Changes reach your other devices by themselves, usually within seconds. A device that was locked or away catches up when it returns.
- **Sync over your home network.** Two devices on the same Wi-Fi or wired network sync directly, with no server in between. If you have also installed the Logos Delivery module, KinDesk uses it as well.
- **Find the latest backup.** Every paired device knows where the household's latest encrypted backup is, so restoring needs only the recovery phrase.
- **Safer restore.** The backup is downloaded and checked before it replaces anything. If a restore fails, the vault on that device stays as it was.

The installer adds four packages: `kindesk_core`, `kindesk_ui`, and two modules from [Loam](https://github.com/vpavlin/loam-basecamp), `loam_core` and `lan_mesh`, which carry the sync traffic. The Loam packages are built from [a fork](https://github.com/chaitanyaprem/loam-basecamp) while [the local-network change](https://github.com/vpavlin/loam-basecamp/pull/11) is under review. They are MIT/Apache-2.0 licensed; see [`third_party/loam`](third_party/loam).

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
   git clone -b kindesk-basecamp-v0.4.0 https://github.com/chaitanyaprem/kindesk.git
   cd kindesk
   python3 -m venv .venv
   .venv/bin/pip install -e .
   cd frontend && pnpm install && pnpm build && cd ..
   ```

   If `pnpm` fails straight away, run `npx pnpm@9 install` and `npx pnpm@9 build` inside `frontend/`.

2. **Open Logos Basecamp once, then quit it completely.** This creates Basecamp's data directory.

3. **Install the packages:**

   ```bash
   KINDESK_RELEASE=kindesk-basecamp-v0.4.0 logos/basecamp/install.sh
   ```

   The script downloads the packages for your platform from the [GitHub release](https://github.com/chaitanyaprem/kindesk/releases/tag/kindesk-basecamp-v0.4.0), checks them against `SHA256SUMS`, and unpacks them into Basecamp. Nix and `lgpm` are not needed. It also writes a private local-only `host-paths.txt` outside the hashed module directory — under the user config dir (`~/Library/Application Support/KinDesk/host-paths.txt` on macOS, `${XDG_CONFIG_HOME:-~/.config}/kindesk/host-paths.txt` on Linux) — pointing at this checkout and its `.venv`. Installed `.lgx` files and their `manifest.json` stay byte-for-byte unmodified.

   If you already have a newer `loam_core` or `lan_mesh`, for example from another app, the installer keeps it. An older one is replaced.

   Upgrading from v0.2.0 also removes the old standalone `kindesk_ui_backend` module directory, which is now bundled in `kindesk_ui`.

   Other ways to get the packages:
   - `KINDESK_LGX_DIR=<dir>`: install `.lgx` files you already have, such as a CI artifact.
   - Neither variable set: build the packages here with Nix.
   - `KINDESK_MODULES_DIR` and `KINDESK_PLUGINS_DIR` override where they are installed.

4. **Restart Basecamp:** quit it completely (on macOS use **Quit**, not just closing the window) and open it again.

5. **Let your devices find each other** (only needed for two devices). They must be on the same network, and it must let devices talk to each other; guest Wi-Fi often doesn't.
   - **macOS:** if you are asked whether to accept incoming connections or to allow access to the local network, click **Allow**.
   - **Linux with a firewall:** open UDP port 7393 and TCP port 7394 to your own network. With `ufw`, replacing the address range with yours:

     ```bash
     sudo ufw allow from 192.168.1.0/24 to any port 7393 proto udp
     sudo ufw allow from 192.168.1.0/24 to any port 7394 proto tcp
     ```

---

## Test walkthrough: one device

Open the **KinDesk** tile (green shield with a leaf). The result of each action appears in the pinned status bar at the very bottom of the screen.

1. **Locked state:** the **Household Vault** card shows status `Not set up yet — create a new household or join an existing one`. Local App, backup, and sync buttons are dimmed.
2. Type a throwaway passphrase (8+ characters) into **Passphrase** and click **Create Household**. The **Household Vault** card shows `Unlocked · Household active`, and a 24-word recovery phrase appears once.
3. Click **Copy & Clear Recovery Phrase**. The phrase disappears from the screen and is on your clipboard. Keep it somewhere for the backup and key rotation steps, and do not share it in feedback.
4. In the **Local App** card, click **Start Engine**. The status dot turns green and reads `Running · http://… · Ready (PID …)`.
5. Click **Open KinDesk in Browser**. The browser opens already signed in. Click the gear icon: Settings shows **Logos mode** and **UDS control** badges.
6. In Settings, click **Reset Demo Family**. The note reads `Seeded synthetic demo family: 2 members · 5 documents · 28 biomarkers`. *(Chat and automatic lab parsing need a local LLM server this test does not set up. Skip them if they say no model is reachable.)*
7. Back in Basecamp, in the **Encrypted Backup & Restore** card, click **Create Encrypted Backup** and wait for `Backup stored`. Click **Use latest backup**, paste the 24 words into **24-word recovery phrase**, then click **Restore from Backup** and click it again to confirm. The note reads `Restore finished. epoch 1, …`.
8. In **Local App**, click **Start Engine** and open the browser again. The demo family is back.
9. Look at the **Sync & Devices** card. It shows `Transport: Loam (lan)`, or `Loam (delivery, lan)` if you have the Logos Delivery module, and `Storage: Logos Storage (online, …)`. Storage can take a minute to come online after Basecamp starts.
10. Click **Lock Vault**, then unlock with your passphrase — press Enter or click **Unlock & Open** (or **Unlock Only**) to unlock, start the engine if needed, and open the browser in one step. Lock again and enter a wrong passphrase five times: the **Household Vault** card shows `Locked out (5 failed attempts) — wait 5 minutes before retrying` and even the right passphrase is refused. After 5 minutes the right passphrase unlocks it again.

## Test walkthrough: two devices

You need two computers with KinDesk installed, on the same network. Call them **A** (the household) and **B** (the new device).

11. On **A**, unlock KinDesk and start the engine. In **Sync & Devices**, expand **Add Device** and click the **Add Device** button. A code starting with `KDP-` appears. It works once and expires after 5 minutes.
12. On **B**, type a passphrase for that device and click **Join Existing Household** (not Create Household). Type A's code into the **Add Device** section and click **Join**.
13. Both screens show a 6-digit number. If they are the same, click **Yes, they match** on both. B says `Paired. Syncing your household…`, and both show two active devices. If the numbers differ, click **No** and start again.
14. Click **Open KinDesk in Browser** on both. Add a member with a made-up name on A: it appears on B by itself, without **Sync Now**. Refresh the page if you don't see it. Do the same the other way round. The demo family never syncs: it stays on the device that seeded it.
15. Click **Lock Vault** on **B**, add another member on A, then unlock B with **Unlock & Open**. The new member arrives shortly after.
16. On **A**, click **Create Encrypted Backup**. On **B**, the card soon shows `Latest backup: … from another device`. Click **Use latest backup**, paste A's 24 words, and restore as in step 7. Keep A open: B downloads the backup from it, which can take a minute or two. Then click **Start Engine** on B and check that the members are there.
17. Optional: on **A**, expand **Rotate Encryption Key (Advanced)** in **Sync & Devices**, paste the 24 words, and click **Rotate Encryption Key**. A shows `Epoch 2`, and B follows by itself. Then click **Create Encrypted Backup** on A: the note ends in `epoch 2`.

---

## Troubleshooting

- **Tile will not open, or Basecamp says files changed after install:** quit Basecamp, run `install.sh` again, and reopen Basecamp.
- **Tile shows "Connecting to KinDesk background service...":** wait a moment for the bundled backend to load; if it stays there, quit Basecamp completely and reopen it.
- **Linux, Open KinDesk in Browser fails:** install `xdg-utils` and click the button again.
- **B says "No device answered":** check the code and that both devices are on the same network. Check the firewall ports in install step 5, then start again with a new code.
- **The Transport line does not say Loam:** wait half a minute after unlocking. If it stays that way, quit Basecamp, run `install.sh` again, and reopen it.
- **A restore says the backup is not available yet:** keep the device that made the backup open and unlocked, wait a moment, and click **Retry**. Your vault has not been changed.
- **The session locks itself:** it times out when idle. Unlock again with your passphrase.

---

## Feedback to send back

- Your OS and architecture (macOS Apple Silicon, Linux x86_64 or ARM, Windows + WSL)
- Basecamp version
- Which numbered steps (1–17) worked and where anything failed
- Exact error text from the note at the bottom of the KinDesk screen or from the terminal
- A screenshot of the KinDesk screen (and the browser if anything looked wrong). **Crop out the 24-word phrase if it is visible.**
- Anything confusing, including labels that assumed you already knew KinDesk
