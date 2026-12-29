# Deploying KinDesk on Linux

KinDesk runs as a single unprivileged process. This guide covers a from-scratch install, a
`systemd --user` service, HTTPS front-ends, and WAL-safe backups.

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

## 5. Backup & restore (WAL-safe)

The vault is a SQLite database in WAL mode plus a file tree. **Never** copy `kindesk.db` with
`cp` while the service is running — the `-wal` sidecar holds committed pages.

Backup:

```bash
# Consistent online snapshot of the database
sqlite3 /path/to/kindesk/data/kindesk.db ".backup '/backup/kindesk-$(date +%F).db'"

# Then copy the uploaded/rendered files (originals, page PNGs, DICOM pixels)
rsync -a --delete /path/to/kindesk/data/files/ "/backup/kindesk-$(date +%F)-files/"
```

`sqlite3 … ".backup"` is safe against a live writer; add `VACUUM INTO '/backup/x.db'` instead
if you also want a compacted copy. Store backups on an encrypted volume — they contain the
same health data as the live vault.

Restore:

```bash
systemctl --user stop kindesk.service
cp /backup/kindesk-YYYY-MM-DD.db /path/to/kindesk/data/kindesk.db
rm -f /path/to/kindesk/data/kindesk.db-wal /path/to/kindesk/data/kindesk.db-shm
rsync -a --delete "/backup/kindesk-YYYY-MM-DD-files/" /path/to/kindesk/data/files/
chmod 600 /path/to/kindesk/data/kindesk.db
systemctl --user start kindesk.service
```

Always restore **both** the database and `files/` together: document rows point at files by
relative path, and a mismatched pair produces broken documents.

## 6. Upgrades & migrations

```bash
systemctl --user stop kindesk.service
sqlite3 data/kindesk.db ".backup '/backup/pre-upgrade.db'"   # always back up first
git pull
.venv/bin/pip install -e .            # pick up dependency changes
cd frontend && pnpm install && pnpm build && cd ..
systemctl --user start kindesk.service
```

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
