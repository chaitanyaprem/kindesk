# KinDesk in Logos Basecamp: how it works

This page describes how the Basecamp edition works, for contributors. To install and use
it, see [`logos/basecamp/README.md`](../logos/basecamp/README.md).

Self-hosted KinDesk needs none of this. The Logos parts start only under `KINDESK_LOGOS_MODE`,
which the Basecamp module sets.

## 1. Parts

| Part | Where | Job |
| --- | --- | --- |
| `kindesk_ui` | `logos/basecamp/kindesk_ui/` | The KinDesk screen in Basecamp (QML) and its small backend. Holds no keys |
| `kindesk_core` | `logos/basecamp/kindesk_core/` | The Basecamp module: connects the library below to Basecamp's other modules |
| Core library | `logos/kindesk_core/` | C++20: household keys, pairing, sync, backups, starting and stopping the engine. Tested without Basecamp |
| Engine | `backend/` | The same FastAPI app and SQLite vault that self-hosters run |
| `loam_core`, `lan_mesh` | [Loam](https://github.com/vpavlin/loam-basecamp) | Carry sealed messages between devices |

The records open in a normal browser. Basecamp shows only the vault, sync and backup controls.

## 2. Engine and control socket

`kindesk_core` starts `python -m backend.launcher`, which runs two servers on one engine:

- **The browser app**, on `127.0.0.1` only.
- **The control app** (`backend/control.py`), on a `0600` unix socket behind a random token. It
  covers health, shutdown, sign-in links, snapshots, sync events and file pieces. `/control` and
  `/sync` return 404 on the browser port.

The core never opens `kindesk.db`; it asks the engine over the socket. It opens the browser with a
single-use sign-in link, so the passphrase never appears in a URL. After 15 minutes without use the
household locks and the engine stops.

## 3. Recording and merging changes

- Every synced row has a permanent `sync_uid`. Local row ids never leave the device.
- `backend/sync_fold.py` records each change in `sync_events`, **only once the vault has been used
  with Logos** (`sync_in_use()`). From then on it stays on, even if the vault is opened without
  Logos, because a missed change would never reach the other devices. At each
  start in Logos mode, `record_existing_rows()` adds the rows that have no history yet.
- Medications, allergies and conditions typed into the member form become rows when it is saved. Lists
  saved by v0.4.3 or earlier become rows at the next start, on every device. Either way they get the
  same id everywhere, so the devices share one copy.
- Devices replay each other's events. For each field the newest change wins. A value that a person
  verified never becomes unverified again.
- Deleting a member or document also removes its earlier events from the log. Other devices do
  the same when the deletion reaches them.
- Demo data, chat history, AI server settings and processing jobs stay on the device.

## 4. Between devices

- **Transport:** Loam, over the local network through `lan_mesh` (UDP 7393 to find devices, TCP
  7394 for data). Logos Delivery is the route between networks; that is untested.
- **Files** (`backend/file_sync.py`) go over the local network in checked pieces and resume after an
  interruption. Studies over 200 MB wait until someone asks for them.
- **Pairing** uses a one-time code that expires after 5 minutes, and a 6-digit number to compare on
  both screens. The number is what stops someone who has seen the code.

## 5. Keys

- The household root key exists only as the 24-word recovery phrase. It is never stored.
- Each device keeps random epoch keys, encrypted with a key derived from its own passphrase
  (PBKDF2-HMAC-SHA256, 210,000 rounds, then HKDF).
- Data for other devices or for backups is sealed with AES-256-GCM. Sync messages are also signed
  with the device's Ed25519 key.
- Removing a device creates a new epoch key that it doesn't get. It keeps what it already had.

## 6. Backups

A `.kindesk-backup` file holds an encrypted snapshot of the database and files, and opens with the
24 words. Logos Storage is a second place to keep one. A restore replaces the vault in one step, or
leaves it unchanged if anything fails.

## 7. Rules

Comments in the code refer to these by number.

1. Only sealed bytes leave the device through sync or backup.
2. Topics, object names and content ids are never derived from names, dates or titles.
3. KinDesk works fully without Logos. If sync fails, the app keeps working; if sign-in fails, it
   stays closed.
4. Under Logos the browser server binds `127.0.0.1` only, and the control endpoints are never on it.
5. No health data on the core's Logos interface.
6. The local database is the source of truth. Logos networks can be reset at any time.
7. Sync never turns `verified = 1` back into 0.
8. Only the engine opens `kindesk.db`.
9. `/api/*` responses are `Cache-Control: no-store`.
10. Deleted health data also leaves the log.

Section numbers such as "§3.4" in comments refer to the original design documents, kept in the
[`kindesk-basecamp-v0.4.2` tag](https://github.com/chaitanyaprem/kindesk/tree/kindesk-basecamp-v0.4.2/docs/logos).

## 8. Tests and releases

```bash
.venv/bin/pytest -q tests/test_logos_*.py
cmake -S logos/kindesk_core -B build/core -DCMAKE_BUILD_TYPE=Release
cmake --build build/core -j && ctest --test-dir build/core -j4 --output-on-failure
```

Some C++ tests start the real engine from `.venv`. Pushing a `kindesk-basecamp-v*` tag builds the
packages for macOS and Linux and publishes them as a pre-release
(`.github/workflows/basecamp-packages.yml`).

## 9. Run from source

The released `kindesk_core` package carries the whole app. To run your own copy instead, you need Python 3.12 or
newer, Node 20 or newer, `pnpm` (or `npx pnpm@9`) and Nix. In WSL, keep the checkout on the Linux filesystem, not
under `/mnt/c`.

```bash
git clone https://github.com/chaitanyaprem/kindesk.git && cd kindesk
python3 -m venv .venv && .venv/bin/pip install -e .
(cd frontend && pnpm install && pnpm build)
logos/basecamp/install.sh
```

Open Basecamp once and quit it before the last step. `install.sh` builds the packages with Nix, without the
app inside, and installs them. It also writes a private `host-paths.txt` in your user config folder, which tells
KinDesk to run the app from this checkout, so keep the checkout where it is. Set `KINDESK_LGX_DIR=<dir>` to install
packages you already have. A package with the app inside always uses its own copy; set both `KINDESK_PYTHON_BIN` and
`KINDESK_REPO_ROOT` to override that.

To build the packages as released, with the app inside, run
`logos/basecamp/build-packages.sh <system> <out-dir>` after building the web page. `<system>` is `x86_64-linux`,
`aarch64-linux` or `aarch64-darwin`. This needs Python 3.12 exactly, with pip; set `HOST_PYTHON` if it isn't called
`python3.12`.
