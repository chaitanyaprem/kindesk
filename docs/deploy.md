# Deploying KinDesk on Linux

KinDesk runs as a single unprivileged process. This guide covers a from-scratch install, a
`systemd --user` service, HTTPS front-ends, and backups.

---

## 1. Prerequisites

- Linux with systemd (user units)
- Python **≥ 3.12**
- Node.js **≥ 20** and `pnpm` (`corepack enable`, or invoke `npx pnpm@9 …`)
- `sqlite3` CLI (for backups)
- At least one reachable OpenAI-compatible model server — see
  [`llm-setup.md`](llm-setup.md). KinDesk itself ships no model weights.

## 2. Install

```bash
cd /path/to/kindesk

# Backend
python3 -m venv .venv
.venv/bin/pip install -e .

# Frontend (must be built before the first run — `/` 404s until frontend/dist exists)
cd frontend && pnpm install && pnpm build && cd ..
```

Configure the environment:

```bash
cp .env.example .env && chmod 600 .env
```

Edit `.env` and set at least:

- `KINDESK_AUTH_PASSPHRASE` — a unique passphrase of **≥ 8 characters**. Startup refuses the
  placeholder; the server will not boot until you change it.
- `KINDESK_SESSION_SECRET` — a dedicated random secret (e.g. `openssl rand -hex 32`) so
  sessions can be revoked without changing the passphrase.
- `KINDESK_DATA_DIR` — where the vault lives. Point it at an encrypted volume if possible.

Smoke-test the install before wiring up the service:

```bash
mkdir -p data/tmp && chmod 700 data data/tmp
TMPDIR="$(pwd)/data/tmp" .venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 8770
curl -s http://127.0.0.1:8770/api/health     # -> {"status":"ok"}
```

## 3. systemd user service

`scripts/kindesk.service.template` ships a ready-to-edit **user** unit — no root required.

```bash
mkdir -p ~/.config/systemd/user
cp scripts/kindesk.service.template ~/.config/systemd/user/kindesk.service
```

Replace every `/path/to/kindesk` in the unit with your checkout path. The template sets:

| Directive | Why |
| --- | --- |
| `UMask=0077` | New files (DB, WAL/SHM, uploads) are created `0600`, dirs `0700` |
| `Environment=TMPDIR=/path/to/kindesk/data/tmp` | Multipart upload spills stay inside the `0700` vault instead of a shared system temp dir |
| `EnvironmentFile=/path/to/kindesk/.env` | Loads your `KINDESK_*` settings |
| `ExecStart=… --proxy-headers` | Honour `X-Forwarded-*` from a reverse proxy |
| `Restart=on-failure` / `RestartSec=3` | Survive transient model-host or network failures |

For a reverse-proxy or Tailscale deployment, change the `ExecStart` bind from
`--host 0.0.0.0` to `--host 127.0.0.1` so the port is not exposed on the LAN.

Enable and start:

```bash
systemctl --user daemon-reload
systemctl --user enable --now kindesk.service
loginctl enable-linger "$USER"     # start at boot without an interactive login
```

Operate:

```bash
systemctl --user status kindesk.service
journalctl --user -u kindesk.service -f
systemctl --user restart kindesk.service
```

## 4. Reverse proxy & HTTPS

KinDesk serves plain HTTP. On an untrusted network, terminate TLS in front of it and bind
KinDesk to loopback.

### Caddy

```caddyfile
kindesk.example.com {
    encode zstd gzip

    # Server-Sent Events (ingestion progress + chat tokens) must not be buffered.
    reverse_proxy 127.0.0.1:8770 {
        flush_interval -1
    }
}
```

### Tailscale Serve

```bash
tailscale serve --bg http://127.0.0.1:8770
tailscale serve status
```

Tailscale provisions a valid certificate on your tailnet, so phones and laptops reach KinDesk
over HTTPS without exposing anything publicly. **Do not** use `tailscale funnel` — that
publishes the vault to the internet.

### nginx

nginx replaces the `Host` header by default. Pass it on, or signing in and saving can fail with
"cross-origin mutation blocked":

```nginx
location / {
    proxy_pass http://127.0.0.1:8770;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;          # ingestion progress + chat tokens
    client_max_body_size 2g;      # DICOM zips
}
```

### Whichever you use

- Set `KINDESK_COOKIE_SECURE=true` so the session cookie carries the `Secure` flag.
- Keep `--proxy-headers` on `uvicorn` so client IPs (used by login backoff) and scheme
  detection are correct.
- Keep `KINDESK_ENABLE_API_DOCS=false`.
- Optional: set `KINDESK_ALLOWED_HOSTS` to the names you open KinDesk with, so requests for any
  other name are refused.

## 5. Backups and restore

KinDesk has built-in encrypted backups. They are the main way to back up a self-hosted vault. They are off until you set them up in the **Backups** page. This is a one-way backup, not sync. Deleting a record in KinDesk does not remove it from older backups. The Basecamp edition does not use this feature. Basecamp has its own backups in the Basecamp tile.

Before setup, nothing is sent anywhere. Once a place is added, KinDesk encrypts the backup with restic before it leaves the machine. The place can see sizes and times, but not the contents. See [Security](security.md#3-data-at-rest) for the full data handling notes.

### Install the tools

Install restic 0.16 or newer:

```bash
sudo apt install restic
restic version
```

Optionally install rclone for OneDrive and similar services. Get it from [rclone.org/downloads](https://rclone.org/downloads/), then check that it is version 1.67 or newer:

```bash
rclone version
```

Older versions can list files on OneDrive but cannot download them, so backups and restores fail. Debian 13 has such a version (1.60). An up-to-date Ubuntu 24.04 also shows 1.60, but Ubuntu added the fix, so it works.

The program paths can be changed with `KINDESK_RESTIC_PATH`, `KINDESK_RCLONE_PATH`, and `KINDESK_RCLONE_CONFIG`. They are read from the environment only. The web API cannot set them.

### Recovery key and where to keep it

Open **Settings**, then **Open backups**. On the first visit, click **Create a key**. KinDesk shows the recovery key once. Write it down or save it in a password manager, somewhere other than the KinDesk computer. Type the last 4 characters to confirm it. The same key is the restic password for every place you add.

Nobody can recover the key if it is lost, and backups cannot be opened without it. On a new machine, click **I already have a key** and paste the saved key. If places already exist and the key file is lost, KinDesk will not make a new key. Enter the saved key to continue.

### Kinds of places

Add one or more places in **Backups**. Each place needs a name.

- **Folder or USB disk.** Give an absolute folder path outside the KinDesk vault. For a USB disk, plug it in and mount it before adding the place. If it is unplugged later, the backup fails and a warning appears. KinDesk will not create a new backup folder in its place.
- **Another computer over SSH.** KinDesk uses SFTP. Give the host, optional user and port, and an absolute folder path on the other computer. The user that runs KinDesk needs an SSH key without a passphrase for that account. Run `ssh` once from a terminal as the user that runs KinDesk to accept the other computer's host key before adding the place.
- **S3-compatible storage.** Give the endpoint (`https://...`, and `http://...` is allowed), bucket, optional prefix and region, and the access key and secret key. The keys are write-only in the page.
- **Other cloud with rclone.** Configure rclone in a terminal with the same config file KinDesk uses:

  ```bash
  rclone config --config <data>/backup/rclone.conf
  ```

  Here `<data>` is your `KINDESK_DATA_DIR` (for example `/path/to/kindesk/data`). rclone config can name commands to run, so paste it in a terminal and not in the web page. To sign in to OneDrive or a similar service on a server without a browser, run `rclone authorize "onedrive"` on a computer with a browser, then paste the result into `rclone config` on the server. After the remote exists, add its name and a folder path in **Backups**.

### Schedule, retention, checks and warnings

The default schedule is daily at 03:00 local time with 7 daily, 4 weekly and 6 monthly backups kept. You can choose every 6 hours, daily or weekly, set the time and weekday, and choose how many daily, weekly and monthly backups to keep. A newly added place gets its first backup right away. A pass with no changes skips the backup and records the check.

A weekly check tests the backup place and reads back the database. It also reads part of the files each time, over 12 checks, so all files are tested regularly. A failed backup retries after 15 minutes, then 30 minutes, then every hour. A check that cannot reach the place, or finds it locked, tries again after 6 hours without raising a warning. A damaged backup raises a warning and asks you to make a new backup in another place.

If nothing succeeds for more than the alert days, the place becomes overdue and the app shows **Backups need attention**. Changing the schedule takes effect without a restart. Keeping daily, weekly and monthly counts set to 0 is not allowed.

### Heartbeat URL

A place can have an optional heartbeat URL (http or https, up to 500 characters). KinDesk sends a GET request to it after each successful pass, including a pass with no changes. It does not call the URL after a failure. The request has a 10 second timeout and does not follow redirects. Failures are ignored. This works with services such as Uptime Kuma or Healthchecks. The URL is write-only and is never shown again.

### Restore from the page

On the **Backups** page, click **Show backups** under a place, then **Restore** next to the backup you want. Enter your household passphrase again. This uses the same check and lockout as the login screen. When `KINDESK_AUTH_DISABLED=true`, the passphrase is not asked.

Click **Check this backup**. KinDesk keeps running while it downloads and verifies the backup into a private folder in the vault. You can cancel while it prepares. The prepared folder is an unencrypted copy of the records on this machine. KinDesk deletes it when you cancel, when you apply, on the next start if it was not confirmed, and after 24 hours. Do not leave a prepared copy on a shared machine.

When the page says the backup is ready, click **Restart and restore**. KinDesk records that the restore is confirmed and then restarts itself to finish. When it can restart, the process keeps the same PID, environment and working directory. If it cannot restart safely (for example when run under a process manager with multiple workers or a reloader), the page says so and you must stop and start KinDesk yourself. The restore runs on the next start.

Changes made after the backup was taken are not in the restored data. They stay in the `<data>/before-restore-<timestamp>/` folder. The old data is kept there until you delete it with **Delete old copy** or remove it yourself. Deleting previous copies asks for the passphrase again. It removes only real `before-restore-*` folders directly in the vault. It does not run while a restore swap is in progress or while a backup or restore is using the vault.

If a restore cannot start, cannot verify the prepared copy, or fails while swapping, KinDesk puts the old data back, records a failed last result, and starts normally with the old data. If the machine stops in the middle of a swap, the next start recovers the vault from the swap journal. On disk there are only three restore states: `ready`, `confirmed` and `swapping`. Preparing and the last preparation error live in memory. Old files with `preparing` or `none` are treated as nothing pending.

If the old data cannot be found safely, KinDesk refuses to start. It never creates an empty database in that case. The message gives the vault folder and the old data folder. It also gives two ways out:

1. Restore from a backup in a terminal. The message shows the exact command, for example `.venv/bin/python -m backend.backup_cli restore --destination <name> --yes`.
2. By hand. Move `kindesk.db`, `kindesk.db-wal`, `kindesk.db-shm` and `files` from the old data folder back into the vault folder. Then delete `<data>/backup/restore.json`. Start KinDesk again.

The terminal restore works even when `backup/restore.json` is damaged or a `swapping` journal cannot be recovered. It downloads and verifies the new backup first. Then it moves whatever is in the vault now into a new `before-restore-*` folder. It never touches existing `before-restore-*` folders. Then it replaces the marker and swaps in the verified backup.

If another KinDesk process is using the vault, a second start waits for it. A restore runs with the shared lock busy, so the second start keeps waiting up to 30 minutes and then retries. A backup command holds `run.lock`; the start waits up to 60 seconds. After that a `confirmed` restore stays pending and KinDesk starts with the current data. A `swapping` marker refuses to start. If the exclusive lock is busy while another server holds the shared lock, a `confirmed` or `ready` restore is left alone and the second start runs with the current data. A `swapping` marker refuses to start.

### Restore in a terminal when KinDesk does not start

The command line still works. Stop KinDesk first for an in-place restore. Run commands from the KinDesk folder:

```bash
.venv/bin/python -m backend.backup_cli list --destination <name>
.venv/bin/python -m backend.backup_cli restore --destination <name>
.venv/bin/python -m backend.backup_cli restore --destination <name> --snapshot <id>
```

`restore` asks for confirmation unless you add `--yes`. It restores the newest backup by default, or the one named with `--snapshot <id>`. It verifies every file and the database before moving anything. The current database and `files/` are moved to `<data>/before-restore-<timestamp>/`. The old folder holds old records and should be deleted when no longer needed. Use `--target /path/to/new-folder` to extract and verify a backup into a new folder without touching the live vault. The target folder must not exist.

If a terminal restore is interrupted, starting KinDesk recovers the interrupted swap. Running the terminal restore again also works, including when the marker is damaged or the old `swapping` journal cannot be recovered. A restore in place needs the exclusive vault lock and refuses to run while the server runs. If a page restore is pending but KinDesk does not start, the terminal restore replaces that pending marker and goes on.

### Restore on a new machine

Install KinDesk and restic, then start KinDesk. For a place that uses rclone, also install rclone 1.67 or newer from [rclone.org/downloads](https://rclone.org/downloads/) and set up the same remote. You can now do the whole restore in the page:

1. Open **Backups** and click **I already have a key**. Paste the saved recovery key.
2. Add the same place. KinDesk joins the existing backups in that place.
3. Click **Show backups**. Choose the backup from your old machine. If the new empty vault was backed up too, the list shows more than one KinDesk install. Pick the older backup from the old vault. If you use the terminal, run `list --destination <name>` and pass the ID with `--snapshot <id>`.
4. Click **Restore**, then **Check this backup**, then **Restart and restore**. If KinDesk cannot restart itself, stop and start it yourself.

The new empty vault is kept in `<data>/before-restore-<timestamp>/` and can be deleted after you check the restored records. The terminal steps (`list`, then `restore --destination <name> --snapshot <id>`) remain the fallback when KinDesk does not start.

### Turn backups off

Open **Backups** and turn the schedule off to stop automatic backups. Remove a place to stop using it. Removing a place does not delete the backups already there, but KinDesk stops cleaning up old ones. To remove all backup settings from the KinDesk machine, stop KinDesk and delete `<data>/backup/`. Keep your recovery key if you may want to open old backups later.

### Manual backup alternative

You can still back up by hand. This is not automatic and is not encrypted unless the destination is encrypted. The vault is a SQLite database in WAL mode plus a file tree. Never copy `kindesk.db` with `cp` while the service is running, because the `-wal` sidecar holds committed pages.

```bash
# Consistent online snapshot of the database
sqlite3 /path/to/kindesk/data/kindesk.db ".backup '/backup/kindesk-$(date +%F).db'"

# Then copy the uploaded and rendered files
rsync -a --delete /path/to/kindesk/data/files/ "/backup/kindesk-$(date +%F)-files/"
```

`sqlite3 ... ".backup"` is safe against a live writer. Add `VACUUM INTO '/backup/x.db'` instead if you also want a compacted copy. Store manual backups on an encrypted volume. They contain the same health data as the live vault.

Restore manually:

```bash
systemctl --user stop kindesk.service
cp /backup/kindesk-YYYY-MM-DD.db /path/to/kindesk/data/kindesk.db
rm -f /path/to/kindesk/data/kindesk.db-wal /path/to/kindesk/data/kindesk.db-shm
rsync -a --delete "/backup/kindesk-YYYY-MM-DD-files/" /path/to/kindesk/data/files/
chmod 600 /path/to/kindesk/data/kindesk.db
systemctl --user start kindesk.service
```

Always restore both the database and `files/` together. Document rows point at files by relative path, and a mismatched pair produces broken documents.

## 6. Upgrades & migrations

```bash
systemctl --user stop kindesk.service
sqlite3 data/kindesk.db ".backup '/backup/pre-upgrade.db'"   # always back up first
git pull
.venv/bin/pip install -e .            # pick up dependency changes
cd frontend && pnpm install && pnpm build && cd ..
systemctl --user start kindesk.service
```

Stop the old KinDesk version before running an in-place restore command. A running old version can keep or create a database journal (`kindesk.db-wal` or `kindesk.db-shm`) in the vault while the restore moves files.

Schema changes are applied automatically at startup by `backend/db.py:init_db()`. Migrations
are additive `ALTER TABLE` statements executed **before** `conn.executescript(_SCHEMA)`, and
the startup backfills (dates, SHA-256, FTS5 index, legacy clinical lists) are idempotent — an
old vault upgrades in place, and restarting twice is harmless.

If you maintain a fork: any new column that an index in `_SCHEMA` references must be added by
a `PRAGMA table_info(...)` + `ALTER TABLE` migration before the schema script runs, otherwise
startup fails on vaults created before that column existed. See [`AGENTS.md`](../AGENTS.md).

## 7. Health checks

| Endpoint | Auth | Use |
| --- | --- | --- |
| `GET /api/health` | none | Liveness probe → `{"status":"ok"}` |
| `GET /api/auth/status` | none | Whether a session is active / auth disabled |
| `GET /api/system/status` | session | Vault paths & modes, member/document counts, live LLM tier health, last failover |

A healthy deployment shows `dir_mode`/`db_mode` of `700`/`600` and at least one LLM tier
`online`.
