KinDesk keeps a household's medical records on your own computers, inside Logos Basecamp. This is an early prototype for testing.

> **Made-up data only.** Do not add real people or real medical records. KinDesk has not had an independent security review, and it is not a medical device.

## New in v0.4.0
- **Pair a device with a short code**, then check that both screens show the same 6 digits.
- **Automatic sync** between your devices. A device that was locked or away catches up when it returns.
- **Sync over your home network**, with no server in between.
- **Backups are easy to find:** every paired device knows where the latest encrypted backup is, so restoring needs only your recovery phrase.
- **Safer restore:** a failed restore no longer touches the vault you already have.

## Install
Follow the [install guide](https://github.com/chaitanyaprem/kindesk/blob/kindesk-basecamp-v0.4.0/logos/basecamp/README.md). You need Logos Basecamp 0.4 on an Apple Silicon Mac or on Linux (x86_64 or ARM64).

## Known limits
- Devices sync when they are on the same network. Syncing across different networks needs the Logos Delivery module on both devices, and we have not tested it for this release.
- Pairing codes are typed. There is no QR code yet.
- If you lose every paired device, the recovery phrase alone is not enough: you also need the backup IDs from **Copy Latest Backup CIDs**, and the backup must still be available on Logos Storage.
- Restoring downloads the backup from the device that made it, so keep that device open.

## Included Loam modules
`loam_core` and `lan_mesh` come from [Loam](https://github.com/vpavlin/loam-basecamp) by Václav Pavlín, licensed under MIT or Apache-2.0 (license files attached). They are built from [this fork](https://github.com/chaitanyaprem/loam-basecamp) while [the local-network change](https://github.com/vpavlin/loam-basecamp/pull/11) is under review, so these are not official Loam builds.
