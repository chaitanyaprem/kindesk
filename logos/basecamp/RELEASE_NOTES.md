KinDesk keeps a household's medical records on your own computers, inside Logos Basecamp. This is an early prototype for testing.

> **Made-up data only.** Do not add real people or real medical records. KinDesk has not had an independent security review, and it is not a medical device.

## New in v0.4.1
- **Reports and scans sync between your devices.** In v0.4.0 only their details did. Files go directly over your home network, encrypted.
- **Save a backup file.** One encrypted file that, with your recovery phrase, restores everything on a new computer.
- **Works without an AI server.** Reports are saved and readable, and can be analysed later.
- **Locking the vault clears an open browser tab.**
- **Pairing is more reliable.** A new device now gets everything added before it was paired. In v0.4.0 it could miss those records until Basecamp was restarted. Pairing also no longer gets stuck when the new device answers first.
- **Edits made after a restore sync again.** In v0.4.0 the first edits after a restore could stay on that device without any warning.
- The Basecamp panel shows a newer backup from another device straight away, and hides a pairing code once it has been used.

## Upgrade or install
Follow the [install guide](https://github.com/chaitanyaprem/kindesk/blob/kindesk-basecamp-v0.4.1/logos/basecamp/README.md). To upgrade, update your checkout, rebuild the app, and run the installer again. Upgrade all your devices: files only sync between devices on v0.4.1. You need Logos Basecamp 0.4 on an Apple Silicon Mac or on Linux (x86_64 or ARM64).

## Known limits
- Devices sync when they are on the same network and unlocked. Syncing across different networks needs the Logos Delivery module on both devices. We have not tested that, and files don't travel that way.
- Every paired device keeps a full copy of all files.
- Restoring a Logos Storage backup on a different device is slow, and can fail when it contains reports or scans. Use a backup file instead.
- Restoring a backup changes only that device. Changes made since the backup don't come back from your other devices, so the devices can show different records.
- Pairing codes are typed. There is no QR code yet.
- There is no way to recover a lost recovery phrase.

## Included Loam modules
`loam_core` and `lan_mesh` come from [Loam](https://github.com/vpavlin/loam-basecamp) by Václav Pavlín, licensed under MIT or Apache-2.0 (license files attached). They are built from [this fork](https://github.com/chaitanyaprem/loam-basecamp) while [the local-network change](https://github.com/vpavlin/loam-basecamp/pull/11) is under review, so these are not official Loam builds.
