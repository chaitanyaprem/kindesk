# KinDesk on Logos Basecamp

KinDesk is a local app for keeping a household's medical records on your own computer: lab reports, scans, medications, and a timeline. Nothing is uploaded to a cloud service. It is an early prototype and not a medical device. Do not make health decisions from it.

> **Synthetic data only:** use the built-in fictional demo family (**Aarav & Priya**) and made-up names. Do not add real people or upload real reports, photos, or scans. Use a throwaway passphrase, not one you use anywhere else.

KinDesk runs inside **Logos Basecamp**: a household passphrase and a 24-word recovery phrase, the app itself in your browser, encrypted backups, and two or more devices that stay in sync. What changed in each version is in the [release notes](RELEASE_NOTES.md).

---

## Install

You need **Logos Basecamp 0.4** on an Apple Silicon Mac or on Linux (`x86_64` or `aarch64`), from the [logos-basecamp releases](https://github.com/logos-co/logos-basecamp/releases/latest). On Windows, use the Linux version in WSL. You don't need a terminal or any other software.

1. In Basecamp, open **Settings** (the gear at the bottom left) and click **Package Repositories**.
2. Paste this address under **Add a repository** and click **Add**:

   ```
   https://apps.cprem.xyz/basecamp/logos-repo.json
   ```

   ![Settings, Package Repositories, with the KinDesk repository address typed in](../../docs/images/basecamp-add-repository.png)

3. Open the **Package Manager** (the box icon above the gear). The list can take up to a minute to load the first time. Search for **KinDesk** and click **Install** on the **KinDesk** row, not the `kindesk_core` one. The three packages it needs come with it: `kindesk_core`, `loam_core` and `lan_mesh`.

   ![Package Manager search results with the kindesk_core and KinDesk rows](../../docs/images/basecamp-package-manager.png)

   - To save about 500 MB, untick the **Optional Packages**. KinDesk syncs on your home network without them. Untick **Delivery** first, then **Storage**, **RLN** and **membership**: RLN and membership only get a tick box once Delivery is off. The list is short, so scroll inside it, and stop when nothing is ticked. If you leave them ticked, installing just takes longer.
   - **On a Mac, untick keycard if it is in the list.** Some repositories offer it for Linux only, and the install then fails. KinDesk does not use it.
   - Basecamp warns that KinDesk is not from a publisher you trust, because the packages are not signed. Click **Install anyway** if you trust this repository.

   <img src="../../docs/images/basecamp-optional-packages.png" width="420" alt="Install dialog with the optional packages still ticked and the Install anyway button">

4. Click the **KinDesk** tile (green shield with a leaf) in the sidebar.

**To update,** open the Package Manager and click **Upgrade** next to **KinDesk**, then **Upgrade anyway**. If it isn't offered yet, click **Reload** first; in a narrow window it is in the **⋮** menu. Your household is kept. Update all your devices.

**For two devices,** let them find each other. They must be on the same network, and it must let devices talk to each other; guest Wi-Fi often doesn't.
- **macOS:** if you are asked whether to accept incoming connections or to allow access to the local network, click **Allow**.
- **Linux with a firewall:** open UDP port 7393 and TCP port 7394 to your own network. With `ufw`, replacing the address range with yours:

  ```bash
  sudo ufw allow from 10.0.0.0/24 to any port 7393 proto udp
  sudo ufw allow from 10.0.0.0/24 to any port 7394 proto tcp
  ```

To build the packages yourself or run KinDesk from its source, see [How it works](../../docs/basecamp.md#9-run-from-source). `loam_core` and `lan_mesh` come from [Loam](https://github.com/vpavlin/loam-basecamp) (MIT/Apache-2.0; see [`third_party/loam`](third_party/loam)), built from [a fork](https://github.com/chaitanyaprem/loam-basecamp) while [the local-network change](https://github.com/vpavlin/loam-basecamp/pull/11) is under review.

---

## Using KinDesk

**New to KinDesk?** Read the short [user guide](../../docs/user-guide.md) first: it explains what the Basecamp tile and the browser page are each for. The steps below are a full test of every feature.

First download the three sample files from [`samples/`](samples): open each one and click the download button. They are an invented lab report, picture and DICOM scan; please use them instead of anything real.

### Set up

1. Open the **KinDesk** tile (green shield with a leaf). The bar at the bottom of the screen shows the result of each action.
2. Type a throwaway passphrase (8 or more characters) and click **Create Household**. A 24-word recovery phrase appears **once**.
3. Click **Copy & Clear Recovery Phrase** and paste it somewhere safe. You need it to open a backup. Nobody can recover it for you, and please never share it in feedback.
4. In **Local App**, click **Start Engine**, then **Open KinDesk in Browser**. You are already signed in.

To look around first, open Settings (the gear) and click **Reset Demo Family**. It adds two fictional people with reports and lab trends. They stay on this device and never sync.

### Keep a family member's records

5. Click **Add** at the top and create a member with a made-up name.
6. Open **Reports & Scans**, click **Add Lab PDF** and choose `sample-lab-report.pdf`. The report opens page by page.
   - **With an AI server:** KinDesk reads the values. Compare each one with the page, then click it to correct or verify it. Checked values show **✓ Verified**. To use a server on another computer, open Settings (the gear), go to **AI server**, enter its address and model, tick **This model can read pictures** if it can, and click **Test connection**, then **Save**. See [LLM setup](../../docs/llm-setup.md). On a computer without a fast graphics card this can take ten minutes or more.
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

On a new computer, install KinDesk, create a household there, and restore the file in the same way with the **old** recovery phrase. Keep the new recovery phrase too: backups you make on the new computer need that one.

**Back up to Logos Storage** is still there as a second option. Restoring it on a different device is slow and can fail when it contains reports or scans, so use a backup file for those.

### Lock it

20. Click **Lock Vault** with the browser still open. The page returns to the sign-in screen. KinDesk also locks itself after 15 minutes without use. **Unlock & Open** brings you back in one step.

---

## Troubleshooting

- **Tile will not open, or Basecamp says files changed after install:** in the Package Manager, uninstall **KinDesk** and then `kindesk_core` with the bin next to each, install **KinDesk** again, and reopen Basecamp. Your household is kept.
- **Tile shows "Connecting to KinDesk background service...":** wait a moment for the bundled backend to load; if it stays there, quit Basecamp completely (on macOS use **Quit**, not just closing the window) and reopen it.
- **Linux, Open KinDesk in Browser fails:** install `xdg-utils` and click the button again.
- **B says "No device answered":** check the code and that both devices are on the same network. Check the firewall ports under [Install](#install), then start again with a new code.
- **Install Failed, "keycard: Package does not contain variant for platform: darwin-arm64":** another repository you added offers `keycard` for Linux only. Click **Install** again, scroll down inside **Optional Packages**, untick **keycard**, and click **Install anyway**. If you can't find it in the list, switch off **Logos Apps — vpavlin** under **Settings → Package Repositories** while you install.
- **The Transport line does not say Loam:** wait half a minute after unlocking. If it stays that way, check that `loam_core` and `lan_mesh` are installed in the Package Manager, then quit Basecamp and reopen it.
- **A report stays on "Waiting for files":** unlock the device where you added it, and check that both are on the same network. **Sync & Devices** shows how many files are waiting.
- **"This recovery phrase doesn't match this backup":** use the phrase of the household that made the backup, not the one on this computer.
- **A restore from Logos Storage says the backup is not available yet:** keep the device that made it open and unlocked, and click **Retry**. Your vault has not been changed. A backup file is more reliable.
- **The session locks itself:** it times out when idle. Unlock again with your passphrase.

---

## Feedback to send back

- Your OS and architecture (macOS Apple Silicon, Linux x86_64 or ARM, Windows + WSL)
- Basecamp version
- Which numbered steps (1–20) worked and where anything failed
- Exact error text from the note at the bottom of the KinDesk screen
- A screenshot of the KinDesk screen (and the browser if anything looked wrong). **Crop out the 24-word phrase if it is visible.**
- Anything confusing, including labels that assumed you already knew KinDesk
