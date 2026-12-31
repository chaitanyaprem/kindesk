# KinDesk user guide

How to use KinDesk day to day. It covers both ways of running it:

- **In Logos Basecamp**, on an Apple Silicon Mac or a Linux computer. You
  [install it from Basecamp's Package Manager](../logos/basecamp/README.md#install), with no terminal.
- **Self-hosted**, on a home server you open in a browser. To set it up, see the
  [README](../README.md#quick-start-fresh-clone) and [`deploy.md`](deploy.md).

The app is the same in both. Only opening, locking and backing up differ.

> KinDesk organises records. It does not diagnose or give medical advice, and it can get things wrong.
> It is early software: keep your original documents. In the Basecamp edition, use made-up data only.

## Open KinDesk

### In Basecamp

KinDesk has two parts:

| Part | What it is for |
| --- | --- |
| **The KinDesk tile in Basecamp** | The key and control panel. Create or unlock your household, add devices, make backups, lock up. Your records never appear here. |
| **The page in your browser** | The app itself. Add family members, reports and medications here. |

![The KinDesk tile in Basecamp, locked, with a passphrase box and an Unlock & Open button](images/basecamp-tile.png)

**The first time:**

1. Open the **KinDesk** tile in Basecamp.
2. Type a passphrase of 8 or more characters and click **Create Household**.
3. Click **Copy & Clear Recovery Phrase** and paste the 24 words somewhere safe. They are shown only once,
   and you need them to open a backup. Nobody can recover them for you.
4. Under **Local App**, click **Start Engine**, then **Open KinDesk in Browser**. You are already signed in.

**After that:** type your passphrase in the tile and click **Unlock & Open**. That does everything in one step.

If the browser page says KinDesk is locked, go back to the tile and unlock it there. Always open KinDesk
from the tile rather than from a bookmark.

### Self-hosted

Open your KinDesk address in a browser and sign in with the household passphrase. The person who set up the
server chose both. Everyone in the household shares one passphrase and sees every family member.

You can use any computer, tablet or phone that can reach the server. The records stay on the server, so
there is nothing to pair or sync.

## Your first 10 minutes

1. **Look around with a made-up family (optional).** Open Settings (the gear) and click **Reset Demo Family**.
   When you are done, click **Clear Demo Data** in the same place.
2. **Add a family member.** Click **Add** at the top. Only the name is required. Switch between people with the
   names at the top; everything below them belongs to the person you picked.
3. **Add a report.** Open **Reports & Scans** and click **Add Lab PDF**. If the PDF has a password, KinDesk asks
   for it, uses it once and does not save it.
4. **Check the values.** If an AI server is connected, KinDesk reads the values. Compare each one
   with the page, then click it to correct or verify it. Checked values show **✓ Verified**. Items it adds to
   **Clinical Profile** say *Needs review* until you confirm them.
5. **Add medications and allergies.** Use **Clinical Profile**.

## What each page is for

| Page | Use it to |
| --- | --- |
| **Overview** | See the latest key results and reports, and questions to ask the doctor. **Edit profile** and **Save 1-Page Brief** are here. |
| **Timeline** | See reports, medications, conditions and vaccinations in date order, or only those for one condition. |
| **Reports & Scans** | Add, read, search and delete documents. Group the ones that belong together, such as a hospital stay, into an *episode*. |
| **Lab Trends** | See how one test result has changed over time. |
| **Clinical Profile** | Keep medications, allergies, conditions, vitals and vaccinations up to date. |
| **Ask KinDesk** | Ask questions about the selected person's records. Needs an AI server. |
| **Backups** (in Settings) | Set up encrypted backups and see warnings. Self-hosted only. |

These pictures show the made-up demo family.

**Overview**

![Overview page with key lab results for a made-up person](images/overview.png)

**Reports & Scans**

![Reports and Scans page with a made-up blood report open](images/reports.png)

**Lab Trends**

![Lab Trends page with a chart of one made-up test result over time](images/lab-trends.png)

## Common tasks

### Add scans and photos

In **Reports & Scans**, use **Add Medical Scan** for a photo or picture, and **Add DICOM Study** for the files a
hospital gives you on a disc or as a `.zip`.

### Prepare for a doctor's visit

On **Overview**, click **Save 1-Page Brief**, then **Print / Save PDF**. Check it against your records first.

### Update medications, allergies and conditions

Edit and delete them in **Clinical Profile**. You can also type new ones into the profile form. Changing an item in
that form adds a second entry, and removing one there leaves the entry in Clinical Profile. When someone stops taking a
medication, use **Mark stopped** instead of deleting it, so it stays in the history.

### Connect an AI server

KinDesk works without AI: you can still save, read and organise everything. To have it read values from
reports, or to use **Ask KinDesk**, connect a server that runs on this computer or your own network.

1. Open Settings and find **AI server**.
2. Enter its address and model. Tick **This model can read pictures** only if the model supports images.
3. Click **Test connection**, then **Save**.

Reports you added earlier say **Saved, not analysed**. Open **Reports & Scans** to analyse them. Without a fast
graphics card, one report can take ten minutes or more. See [LLM setup](llm-setup.md) for details.

AI answers and values can be wrong. Check them against the original document.

## Backups

This part is for self-hosted KinDesk only. The Basecamp edition has its own backup in the tile.

Backups are off until you set them up. Open **Settings** (the gear icon), then click **Open backups**:

1. **Create a recovery key.** Write it down or save it somewhere other than the KinDesk computer, then type the last 4 characters to confirm. Nobody can recover it if it is lost.
2. **Add a place.** Choose a folder or USB disk, another computer over SSH, S3-compatible storage, or rclone for services such as OneDrive. A USB disk must be plugged in and mounted before you add it.
3. **Choose a schedule.** The default is daily at 03:00. You can also set how many daily, weekly and monthly backups to keep.

The page shows the last backup, any warning, and the weekly check. It is a one-way backup, not sync. See [Backups and restore](deploy.md#5-backups-and-restore) for setup details.

To restore, open **Show backups** under a place on the **Backups** page and click **Restore** next to a backup. Enter your household passphrase and click **Check this backup**. Wait until it is ready, then click **Restart and restore**. KinDesk restarts and puts the old records in a `before-restore-...` folder. If KinDesk says it cannot restart itself, stop and start it yourself. Changes made after the backup was taken are not in the restored records. They stay in that old folder. Use **Delete old copy** when you no longer need the old records.

## Lock KinDesk

- **Basecamp:** click **Lock Vault** in the tile. It also locks itself after 15 minutes without use. Logging out or
  closing the browser page does not lock it.
- **Self-hosted:** click **Log out** (the arrow at the top right). Otherwise that browser can stay signed in for up to
  30 days, so always log out on a shared computer.

## Back up

- **Basecamp:** in the tile, click **Save Backup File** and copy the file to another computer or a USB drive.
  You need the 24-word recovery phrase to open it. Restoring replaces everything in KinDesk on that device.
  See [Back up and restore](../logos/basecamp/README.md#back-up-and-restore).
- **Self-hosted:** open **Settings**, then **Open backups**, to set up encrypted backups. See [Backups](#backups) and [Backups and restore](deploy.md#5-backups-and-restore). Don't just copy the database file while KinDesk is running.

## Use more than one computer

- **Basecamp:** each computer keeps its own copy, and they sync when both are unlocked on the same network. See
  [Add your second device](../logos/basecamp/README.md#add-your-second-device).
- **Self-hosted:** open the same address on each one.

The two kinds don't sync with each other yet.

## If something doesn't work

| What you see | What to do |
| --- | --- |
| "KinDesk is locked" in the browser | Unlock it in the Basecamp tile, then open it from there. |
| The browser page doesn't load | **Basecamp:** click **Unlock & Open** in the tile. If it is already unlocked, click **Start Engine**, then **Open KinDesk in Browser**. **Self-hosted:** ask whoever runs the server to check it. |
| "Too many failed login attempts" or "Locked out" | Wait 5 minutes, then try again. |
| **Saved, not analysed** | No AI server that can read this file was available. Photos and scanned pages need a model that can read pictures. The report is safe; analyse it later. |
| A change from another computer is missing | Check that both are unlocked and on the same network, then refresh the page. |
| You forgot the passphrase | **Self-hosted:** the person who runs the server can change it. **Basecamp:** it can't be reset. Your records are still on any other paired device, and in any backup, which you can open with the recovery phrase. |

More help for Basecamp is under [Troubleshooting](../logos/basecamp/README.md#troubleshooting). To report a problem,
[open an issue](https://github.com/chaitanyaprem/kindesk/issues) with made-up data only, and never include your
recovery phrase.
