# KinDesk on Logos Basecamp

KinDesk is a local app for keeping a household's medical records on your own computer: lab reports, scans, medications, and a timeline. Nothing is uploaded to a cloud service. It is an early prototype and not a medical device. Do not make health decisions from it.

> **Synthetic data only:** use the built-in fictional demo family (**Aarav & Priya**) and made-up names. Do not add real people or upload real reports, photos, or scans. Use a throwaway passphrase, not one you use anywhere else.

This build (v0.4.4) runs KinDesk inside **Logos Basecamp**: a household passphrase and a 24-word recovery phrase, the app itself in your browser, encrypted backups, and two or more devices that stay in sync.

New in v0.4.4: medications, allergies and conditions typed into the member form show up straight away and stay deleted when you delete them. See the [release notes](RELEASE_NOTES.md).

New in v0.4.2:
- **Choose your AI server in Settings.** It can run on this computer or on another one on your own network.
- **Analyse saved reports later.** Once an AI server is available, analyse one report or all that are waiting.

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
   git clone -b kindesk-basecamp-v0.4.4 https://github.com/chaitanyaprem/kindesk.git
   cd kindesk
   python3 -m venv .venv
   .venv/bin/pip install -e .
   cd frontend && pnpm install && pnpm build && cd ..
   ```

   If `pnpm` fails straight away, run `npx pnpm@9 install` and `npx pnpm@9 build` inside `frontend/`.

2. **Open Logos Basecamp once, then quit it completely.** This creates Basecamp's data directory.

3. **Install the packages:**

   ```bash
   KINDESK_RELEASE=kindesk-basecamp-v0.4.4 logos/basecamp/install.sh
   ```

   The script downloads the packages for your platform from the [GitHub release](https://github.com/chaitanyaprem/kindesk/releases/tag/kindesk-basecamp-v0.4.4), checks them against `SHA256SUMS`, and unpacks them into Basecamp. Nix and `lgpm` are not needed. It also writes a private local-only `host-paths.txt` outside the hashed module directory — under the user config dir (`~/Library/Application Support/KinDesk/host-paths.txt` on macOS, `${XDG_CONFIG_HOME:-~/.config}/kindesk/host-paths.txt` on Linux) — pointing at this checkout and its `.venv`. Installed `.lgx` files and their `manifest.json` stay byte-for-byte unmodified.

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
     sudo ufw allow from 10.0.0.0/24 to any port 7393 proto udp
     sudo ufw allow from 10.0.0.0/24 to any port 7394 proto tcp
     ```

---

## Using KinDesk

**New to KinDesk?** Read the short [user guide](../../docs/user-guide.md) first: it explains what the Basecamp tile and the browser page are each for. The steps below are a full test of every feature.

Sample files are in [`samples/`](samples): a lab report, a picture, and a DICOM scan. They are invented; please use them instead of anything real.

### Set up

1. Open the **KinDesk** tile (green shield with a leaf). The bar at the bottom of the screen shows the result of each action.
2. Type a throwaway passphrase (8 or more characters) and click **Create Household**. A 24-word recovery phrase appears **once**.
3. Click **Copy & Clear Recovery Phrase** and paste it somewhere safe. You need it to open a backup. Nobody can recover it for you, and please never share it in feedback.
4. In **Local App**, click **Start Engine**, then **Open KinDesk in Browser**. You are already signed in.

To look around first, open Settings (the gear) and click **Reset Demo Family**. It adds two fictional people with reports and lab trends. They stay on this device and never sync.

### Keep a family member's records

5. Click **Add** at the top and create a member with a made-up name.
6. Open **Reports & Scans**, click **Add Lab PDF** and choose `sample-lab-report.pdf`. The report opens page by page.
   - **With an AI server:** KinDesk reads the values. Check each one against the page and mark it verified; until then it says *Needs review*. To use a server on another computer, open Settings (the gear), go to **AI server**, enter its address and model, and click **Test connection**, then **Save**. See [LLM setup](../../docs/llm-setup.md). On a computer without a fast graphics card this can take ten minutes or more.
   - **Without one:** the report says **Saved, not analysed**. You can still read and download it. When a server is available, **Reports & Scans** offers to analyse everything that is waiting, or open one report and click **Analyse now**.
7. Add `sample-scan.png` with **Add Medical Scan**, and `sample-dicom-study.zip` with **Add DICOM Study**. Scroll through the slices.
8. In **Clinical Profile**, add a medication and a vital sign.
9. Look at **Timeline** and **Overview**. Everything you added is there.

### Add your second device

Both computers need KinDesk installed and must be on the same network. **A** has your household; **B** is the new one.

10. On **A**, expand **Add Device** in **Sync & Devices** and click the **Add Device** button. A code starting with `KDP-` appears. It works once and expires after 5 minutes.
11. On **B**, type a passphrase for that device and click **Join Existing Household** (not Create Household). Enter A's code under **Add Device** and click **Join**.
12. Both screens show a 6-digit number. If they are the same, click **Yes, they match** on both. If they differ, click **No** and start again.
13. Open KinDesk in the browser on **B**. The member, medication and vital sign are there. Open each report and scan: they may say **Waiting for files** for a few seconds, then appear.
14. Change something on **B** and look for it on **A**. Refresh the page if you don't see it.
15. Click **Lock Vault** on **B** and add another report on **A**. Then unlock **B**: it catches up by itself.
16. Delete a report on **A**. It disappears from **B** as well, including its files.

Scan studies over 200 MB are not copied until you open them on the other device and click **Download**.

### Back up and restore

17. In **Encrypted Backup & Restore**, click **Save Backup File**. It goes to your Downloads folder. Copy it to another computer or a USB drive. A paired device asks for your recovery phrase the first time: paste it and click **Save with phrase**.
18. To try a restore, delete a report in the browser. Then expand **Restore from Backup**, choose **From a file**, pick the file, paste the 24 words, click **Restore from Backup**, and confirm with **Replace everything**. **This replaces everything in KinDesk on that device with the backup.** Your other devices keep their own records and may show different ones.
19. Click **Start Engine** and open the browser again. The report is back.

On a new computer, install KinDesk, create a household there, and restore the file in the same way with the **old** recovery phrase.

**Back up to Logos Storage** is still there as a second option. Restoring it on a different device is slow and can fail when it contains reports or scans, so use a backup file for those.

### Lock it

20. Click **Lock Vault** with the browser still open. The page returns to the sign-in screen. KinDesk also locks itself after 15 minutes without use. **Unlock & Open** brings you back in one step.

---

## Troubleshooting

- **Tile will not open, or Basecamp says files changed after install:** quit Basecamp, run `install.sh` again, and reopen Basecamp.
- **Tile shows "Connecting to KinDesk background service...":** wait a moment for the bundled backend to load; if it stays there, quit Basecamp completely and reopen it.
- **Linux, Open KinDesk in Browser fails:** install `xdg-utils` and click the button again.
- **B says "No device answered":** check the code and that both devices are on the same network. Check the firewall ports in install step 5, then start again with a new code.
- **The Transport line does not say Loam:** wait half a minute after unlocking. If it stays that way, quit Basecamp, run `install.sh` again, and reopen it.
- **A report stays on "Waiting for files":** unlock the device where you added it, and check that both are on the same network. **Sync & Devices** shows how many files are waiting.
- **"This recovery phrase doesn't match this backup":** use the phrase of the household that made the backup, not the one on this computer.
- **A restore from Logos Storage says the backup is not available yet:** keep the device that made it open and unlocked, and click **Retry**. Your vault has not been changed. A backup file is more reliable.
- **The session locks itself:** it times out when idle. Unlock again with your passphrase.

---

## Feedback to send back

- Your OS and architecture (macOS Apple Silicon, Linux x86_64 or ARM, Windows + WSL)
- Basecamp version
- Which numbered steps (1–20) worked and where anything failed
- Exact error text from the note at the bottom of the KinDesk screen or from the terminal
- A screenshot of the KinDesk screen (and the browser if anything looked wrong). **Crop out the 24-word phrase if it is visible.**
- Anything confusing, including labels that assumed you already knew KinDesk
