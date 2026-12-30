KinDesk keeps a household's medical records on your own computers, inside Logos Basecamp. This is an early prototype for testing.

> **Made-up data only.** Do not add real people or real medical records. KinDesk has not had an independent security review, and it is not a medical device.

## New in v0.5.0
- **Install KinDesk from Basecamp's Package Manager.** The package now contains the whole app, so you no longer need a terminal, Python, Node or a copy of the source. It is a bigger download: about 270 MB, because one package covers macOS and both kinds of Linux.
- **A scan added on one device shows up properly on the others.** It stayed on "processing" there, with no pages, title or date. Scans that are already stuck are not repaired: delete them and add them again. Upgrade all your devices to get this.
- **Choosing a `.zip` scan under Lab PDF opens the scan tab** instead of only refusing the file.

## Fixed in v0.4.4
- **Medications, allergies and conditions typed into the member form show up in Clinical Profile as soon as you save.** Before, they appeared only after a restart, and not at all if the member already had another item of that kind. Items an earlier version left out are not added by the upgrade: add those in Clinical Profile.
- **An item you both typed into the form and added in Clinical Profile stays deleted.** It came back once after a restart. Upgrade all your devices to get this.

## Fixed in v0.4.3
- **Medications, allergies and conditions typed into the member form now sync.** Each device kept its own copy, so an edit or a delete on one device never reached the others. Upgrade all your devices to get this.
- **Deleted items stay deleted.** The last medication, allergy or condition typed into the member form came back after a restart.
- **Analysing a report again no longer adds a copy** of a value you already verified.
- **You can reach every family member when the row at the top is full.** On a wide window the first ones were cut off.

## New in v0.4.2
- **Choose your AI server in Settings.** KinDesk in Basecamp could only use an AI server on the same computer. It can now use one on another computer on your own network, with the model you choose. Public internet addresses are refused. The choice stays on that device.
- **Analyse saved reports later.** Reports added without an AI server wait on **Reports & Scans**. When a server is available, analyse one or all of them. Nothing starts by itself. The results sync to your other devices.
- **Photos and scanned pages only go to a model that can read pictures.** Before, a text-only model could be asked about a picture it never received, and could make up values. Check any values that v0.4.1 or earlier read from a photo or scanned page.
- **The browser shows the new version straight after an upgrade.** It could keep showing the old one until you refreshed the page.

## Upgrade or install
Follow the [install guide](https://github.com/chaitanyaprem/kindesk/blob/kindesk-basecamp-v0.5.0/logos/basecamp/README.md#install). Upgrading from v0.4.x works the same way: add the repository, then click **Upgrade** next to KinDesk. Your household is kept, and KinDesk no longer uses your old source folder. Upgrade all your devices. You need Logos Basecamp 0.4 on an Apple Silicon Mac or on Linux (x86_64 or ARM64).

The large optional packages in the install window are not needed to sync on your home network, so you can untick them.

## Known limits
- Devices sync when they are on the same network and unlocked. Syncing across different networks needs the Logos Delivery module on both devices. We have not tested that, and files don't travel that way.
- Every paired device keeps a full copy of all files.
- Restoring a Logos Storage backup on a different device is slow, and can fail when it contains reports or scans. Use a backup file instead.
- Restoring a backup changes only that device. Changes made since the backup don't come back from your other devices, so the devices can show different records.
- Pairing codes are typed. There is no QR code yet.
- AI servers that need an API key are not supported. An `http://` connection to another computer is not encrypted, so use it only on a network you trust.
- There is no way to recover a lost recovery phrase.

## Included Loam modules
`loam_core` and `lan_mesh` come from [Loam](https://github.com/vpavlin/loam-basecamp) by Václav Pavlín, licensed under MIT or Apache-2.0 (license files attached). They are built from [this fork](https://github.com/chaitanyaprem/loam-basecamp) while [the local-network change](https://github.com/vpavlin/loam-basecamp/pull/11) is under review, so these are not official Loam builds.
