# Security & threat model

KinDesk stores a family's health records. This document states what the system defends
against, what it deliberately does not, and how to deploy it safely.

---

## 1. What KinDesk assumes

- **You control the host.** KinDesk is a single-user-household appliance. It is not designed
  for multi-tenant hosting, shared servers, or public internet exposure.
- **The network is trusted only if you make it trusted.** Plain HTTP is fine on loopback or a
  trusted LAN/VPN. Anywhere else, terminate TLS in front of it.
- **Local model servers are part of your trust boundary.** Whatever you point a tier at sees
  the document text and page images you send it.

## 2. Network exposure

| Deployment | Posture |
| --- | --- |
| `127.0.0.1` only | Safest. Reach it via SSH tunnel or a local browser. |
| Trusted LAN / WireGuard / Tailscale | Acceptable with plain HTTP; the network is your perimeter. |
| HTTPS reverse proxy (Caddy, Tailscale Serve) | Recommended for anything beyond a trusted LAN. Set `KINDESK_COOKIE_SECURE=true`, keep `--proxy-headers`, and bind KinDesk to loopback. |
| Public internet | **Not supported.** Do not port-forward the vault. |

`KINDESK_AUTH_DISABLED=true` bypasses the login gate entirely. It exists for local
development; the app logs a warning when it is combined with a non-loopback host. Never enable
it on an exposed deployment.

**AI server address rule.** The in-app AI server setting only accepts `http`/`https` URLs whose
host resolves exclusively to loopback, RFC 1918 private ranges, IPv6 ULA (`fc00::/7`), or
Tailscale (`100.64.0.0/10`); IPv4-mapped IPv6 addresses are unwrapped first, and link-local,
unspecified, multicast, and public addresses are refused. The check is repeated before every use
of a setting-defined primary tier (`private_only`), so a hostname that later resolves elsewhere
is treated as an unreachable server. Environment-configured tiers are not checked.

## 3. Data at rest

- The vault is **plaintext SQLite** plus uploaded files under `KINDESK_DATA_DIR`.
- Permissions are the protection: `os.umask(0o077)` at startup, `UMask=0077` in the systemd
  unit, directories `0700`, database + WAL/SHM + uploaded files `0600`. The Settings modal and
  `GET /api/system/status` report the live modes.
- **Strongly recommend full-disk encryption** (LUKS, or an encrypted volume for
  `KINDESK_DATA_DIR`). File modes stop other *users*; they do not stop someone with the disk,
  a backup, or root.
- Built-in backups are encrypted by restic before leaving the machine. Manual backups contain the same data as the live vault, so keep them on encrypted media and treat them as PHI. See the next section.
- Deleting a member cascades DB rows, removes `data/files/<member_id>/`, and runs
  `PRAGMA wal_checkpoint(TRUNCATE)` so deleted pages do not linger in the WAL.

### Built-in backups and what leaves the machine

Built-in backups exist only in the self-hosted browser app. They are off until someone sets one up. The Basecamp edition has its own backup system.

- Nothing leaves the KinDesk machine for backups until a place is added. After setup, KinDesk sends backup data only to the places you add. It calls the optional heartbeat URL only after a successful pass.
- restic encrypts the backup before it leaves the machine. The destination can see sizes and times, but not file names or contents.
- The recovery key, the passwords and keys for each place, and the rclone sign-in are stored on the KinDesk machine in `<data>/backup/` with file mode `0600`. Anyone who can read that account can read them. Protect that account and its disk.
- Someone who controls the KinDesk machine can delete or change backups it can reach. If you need protection from that, also keep a copy it cannot reach, such as a USB disk you unplug.
- Deleting a record in KinDesk does not remove it from older backups. Deleted records stay in older backups until those backups expire or are removed.
- A restore prepared from the page is written to the vault machine as an unencrypted copy so it can be verified before the swap. It is kept for at most 24 hours, and is removed on cancel, on apply, or on start if it was not confirmed. Treat that time as exposing the same health data as the live vault.
- When a restore is applied, the old vault is kept in a `before-restore-<timestamp>/` folder. It stays in plaintext until someone deletes it with **Delete old copy** or removes it. Treat old copies as PHI.
- Restore prepare and delete-previous ask for the household passphrase again, except when `KINDESK_AUTH_DISABLED=true`. They use the same constant-time check and per-IP lockout as the login screen. A wrong passphrase returns 403, never 401.
- Manual backups made with `sqlite3` and `rsync` are not encrypted by KinDesk. Encrypt the destination volume or files yourself.

## 4. Authentication & sessions

- **Fail-closed startup.** `backend/main.py` refuses to boot when auth is enabled with the
  placeholder passphrase or anything shorter than 8 characters.
- **Constant-time comparison.** The passphrase is checked with `hmac.compare_digest`.
- **Per-IP login backoff.** Five failed logins from one IP inside a 5-minute window return
  `429` with a `Retry-After` header. This slows guessing; it is not a substitute for a strong
  passphrase.
- **Stateless signed session cookie.** `kindesk_session` is an `HttpOnly`, `SameSite=Lax`,
  signed (`itsdangerous`) token with a 30-day default lifetime
  (`KINDESK_SESSION_MAX_AGE_SECONDS`). `Secure` is added when
  `KINDESK_COOKIE_SECURE=true` — set it whenever you serve over HTTPS.
- **Revoking all sessions.** The signing key is derived from `KINDESK_SESSION_SECRET`, or from
  the passphrase when that is empty. Rotate the secret (or the passphrase) and restart: every
  existing cookie immediately becomes invalid.
- **Cross-site requests are refused.** A change request that the browser marks as coming from another
  site gets a `403`. If the browser sends no such mark, its `Origin` must match `Host`.
- **Host check (optional).** `KINDESK_ALLOWED_HOSTS` limits the names KinDesk answers to, which
  blocks DNS rebinding. It is off by default when self-hosting and always on in Basecamp.
- **API docs off by default.** `/docs`, `/redoc`, and `/openapi.json` are absent unless
  `KINDESK_ENABLE_API_DOCS=true`; keep it `false` in production.

## 5. Member scoping & authorization

- Every `/api/members/{member_id}/...` route sits behind `require_auth` (router-level
  dependency) and scopes **all** SQL by `member_id`.
- Linked IDs — `document_id`, `scenario_id`, `condition_id` — are ownership-checked before
  use. A cross-member ID returns **404**, never 403, so the API never confirms that another
  member's record exists.
- Downloads resolve paths with a `relative_to()` guard against the member's directory, so a
  crafted filename cannot escape the vault.
- **No `member_id` in LLM tool schemas.** All five chat tools bind the member server-side, so
  a prompt-injected model cannot ask for another member's data. A test asserts the string
  never appears in the serialized schemas.

## 6. Secrets & files in flight

- **RAM-only PDF unlock.** Encrypted PDFs are opened from an in-memory stream and
  authenticated in RAM. The password is never written to SQLite, `ingestion_jobs`, disk, or
  logs — the E2E smoke test verifies this with a byte-level vault scan.
- **Private temp directory.** Multipart uploads spill to `TMPDIR`; set it to
  `<vault>/tmp` (the bundled systemd unit does) so upload fragments never land in a
  world-readable system temp directory.
- **Uploads are magic-byte gated** — the real file type is sniffed from content, never taken
  from the filename — and stored under UUID names with mode `0600` via atomic writes.
- **No telemetry.** KinDesk makes no outbound requests except to the model endpoints you
  configure, to backup places you add, and to the optional heartbeat URL after a successful backup.

## 7. Prompt injection & model output

Document text is untrusted input, and models are not security boundaries.

- Extracted text is wrapped in `<untrusted_document>` markers with explicit system-prompt
  rules treating it strictly as data, never instructions.
- Chat tools are **read-only** and server-bound: they query the vault, run deterministic
  calculators, and search local guidelines. Nothing a model emits can write to the database,
  reach another member, or execute code.
- AI-extracted clinical rows land as `verified = 0` ("Needs review") and must be verified
  against the original report. Re-extraction deletes only unverified rows, so verified data is
  never overwritten by a model.
- Normalization never trusts model-invented LOINC codes; only the curated local catalog is used.
- The emergency banner is a keyword matcher, not triage. Never rely on it for clinical
  decisions.

## 8. Browser surface

- **Strict CSP** on every response:
  `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self';
  img-src 'self' blob: data:; font-src 'self'; object-src 'none'; frame-ancestors 'none';
  base-uri 'self'` — plus `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
  and `X-Frame-Options: DENY`.
- **Zero external assets**: no CDNs, no web fonts, no `dangerouslySetInnerHTML`. Search
  snippets are rendered with safe `<mark>` elements, never raw HTML.
- **Nothing from `/api/*` is stored by the browser** (`Cache-Control: no-store`).
- The SPA fallback resolves static files inside `frontend/dist` only, with a traversal guard.

## 9. Logos Basecamp edition

This applies only when KinDesk runs inside Logos Basecamp. Details: [`basecamp.md`](basecamp.md).

- Sync messages, file transfers and backups are encrypted before they leave the device. The
  records on each device are still plaintext, as in section 3.
- Every paired device holds a full copy. Removing a device stops future updates; it can't erase
  what that device already has.
- The 24-word recovery phrase opens every backup, and nobody can replace it if it is lost.
- Compare the 6-digit number when pairing. It protects you if someone else has seen the code.
- Once a vault has been used with Logos, its database also keeps a history of changes, with earlier
  values. Deleting a member or document removes their history too.
- Other people on the network can see that devices are talking and how much, but not what.

## 10. Residual risks (honest list)

- Anyone with the household passphrase has full access to every member's records — by design,
  for a single-household appliance.
- Plaintext at rest means disk/backup compromise is data compromise unless the volume is
  encrypted.
- A model tier on another host receives document text and images; see
  [`llm-setup.md`](llm-setup.md) for transport guidance.
- Models hallucinate. Unverified extraction is the main correctness risk, which is why
  `verified = 0` is the default and why the UI says so.
- Session cookies are bearer tokens: steal one and you are logged in until it expires or the
  signing secret rotates.

## 11. Reporting a vulnerability

See [`SECURITY.md`](../SECURITY.md). **Never** attach real medical reports, lab PDFs,
screenshots of patient data, or any personal health information to a report.
