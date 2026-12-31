# KinDesk (Linux Edition)

A **100% local**, multi-device family medical companion for Linux. One FastAPI process
serves the API, the React 19 SPA, and a SQLite vault from a single port — no cloud APIs, no
external CDNs or web fonts, no telemetry. Lab extraction, scan walkthroughs, FHIR export, and
chat run against **your own** OpenAI-compatible model servers through a multi-tier router with
automatic failover.

> [!WARNING]
> **Early Alpha Software:** KinDesk is under active early development and may contain bugs,
> rough edges, or breaking changes between updates. Do **not** rely on it as the only copy
> of your medical records — always keep original reports separately and back up `data/`
> regularly (see [`docs/deploy.md`](docs/deploy.md)). Bug reports with synthetic data are
> very welcome!

> **Medical, privacy & model terms notice**
>
> - **Not a medical device.** KinDesk is an educational health *organizer*. It does **not**
>   diagnose, treat, triage, or provide emergency care, and it is provided **without warranty
>   of any kind** under the [GNU AGPL-3.0](LICENSE) license. Always consult a qualified
>   clinician for medical decisions.
> - **AI-extracted rows are unverified.** Every clinical row extracted by a model lands as
>   `verified = 0` ("Needs review"). Verify it against the original report before relying on it.
> - **The emergency pre-check is keyword-based.** The 0 ms pre-check that fires the emergency
>   banner is a deterministic keyword matcher, **not** a clinical triage tool. In an emergency,
>   call your local emergency services: India **112** / **108**, US & Canada **911**, UK **999**.
> - **Model terms.** KinDesk ships **zero model weights**. You obtain and run models yourself
>   (for example Google MedGemma 2 / Gemma) under Google's HAI-DEF / Gemma Terms of Use, and
>   you are responsible for complying with those terms.

**Prefer an app window to a server?** KinDesk also runs inside
[Logos Basecamp](https://github.com/logos-co/logos-basecamp) on macOS (Apple Silicon) and Linux,
with encrypted sync between your devices and backup files. It is an early prototype: use made-up
data only. See the [Basecamp install guide](logos/basecamp/README.md). The rest of this page is
about running KinDesk yourself.

---

## Key features

![KinDesk Overview page showing key lab results for the made-up demo family](docs/images/overview.png)

**Household vault**

- Multi-member local vault with per-member scoping on every route.
- **Overview** — hero insight, key-marker range bars with sparklines, recent reports,
  auto-prepped questions for the doctor.
- **Unified Timeline** with a **Condition Lens** that narrows the rail to one long-term
  condition's history.
- **Reports & Scans Studio** — page viewer, inline click-to-verify biomarkers, visual
  walkthroughs for scans, raw FHIR bundle viewer.
- **Lab Trends** — parameter directory and chronological series with zero-dependency
  responsive SVG charts.
- **Clinical Profile** — medications, allergies, conditions, vitals, and vaccinations.
- **Clinical Scenarios** — episodes that group documents, medications, and conditions.
- **Ask KinDesk** — agentic chat with server-bound tools and transparent math traces.
- **1-Page Print Brief** — a clean, printable summary for a clinic visit.

**Ingestion & data**

- PDFs up to **50 MB / 60 pages**, including **RAM-only unlock** of encrypted PDFs (the
  password is never written to SQLite, disk, or logs).
- Images: PNG, JPEG, WebP, HEIC, and **multi-page TIFF** (EXIF-transposed, clamped to 1536 px).
- **DICOM studies**: a single `.dcm` up to **250 MB**, or a `.zip` up to **2 GB**, with a
  built-in viewport for series and instances.
- **108-biomarker** LOINC/UCUM normalizer with unit conversion and sex-aware reference ranges.
- **HL7 FHIR R4** bundle export per document.
- **SHA-256** per-member duplicate detection and **SQLite FTS5** full-text document search.
- **Encrypted built-in backups** to a folder, USB disk, SSH, S3-compatible storage or rclone, off until you set them up (self-hosted only).

**India-first, globally usable.** Emergency numbers 112/108 alongside 911/999, Indian lab
abbreviations and drug-brand aliases, and IAP / UIP pediatric schedules alongside adult
booster guidance — with nothing that prevents use elsewhere.

---

## Quick start (fresh clone)

**Prerequisites:** Linux, Python ≥ 3.12, Node.js ≥ 20, and `pnpm`
(`corepack enable`, or use `npx pnpm@9`).

**1 — Install the backend**

```bash
python3 -m venv .venv
.venv/bin/pip install -e .          # add '.[dev]' if you want to run the tests
```

**2 — Build the SPA *before* the first run**

```bash
cd frontend && pnpm install && pnpm build
```

The backend serves the built SPA from `frontend/dist`. Until that directory exists, `/` and
every client route return `404` — only `/api/*` works.

**3 — Configure `.env`**

```bash
cp .env.example .env && chmod 600 .env
```

Set a **unique `KINDESK_AUTH_PASSPHRASE`** of at least 8 characters — startup **refuses** the
placeholder passphrase. Optionally set `KINDESK_SESSION_SECRET` so sessions are signed with a
secret independent of the passphrase.

**4 — Run**

```bash
mkdir -p data/tmp && chmod 700 data data/tmp
TMPDIR="$(pwd)/data/tmp" .venv/bin/uvicorn backend.main:app \
  --host 127.0.0.1 --port 8770 --proxy-headers
```

Open <http://127.0.0.1:8770> and log in with your passphrase. New here? See the
[user guide](docs/user-guide.md). `TMPDIR` keeps multipart upload
spills inside the `0700` vault instead of a world-readable system temp directory.

Use `--host 0.0.0.0` **only** on a trusted LAN/VPN, or put a TLS reverse proxy in front — see
[`docs/deploy.md`](docs/deploy.md). `KINDESK_HOST` / `KINDESK_PORT` are informational when you
pass explicit `--host` / `--port` flags to `uvicorn`.

---

## Configuration

Every setting is read from the environment (or `.env`) with the `KINDESK_` prefix.

| Variable | Default | Purpose |
| --- | --- | --- |
| `KINDESK_HOST` | `0.0.0.0` | Informational bind address (pass `--host` to `uvicorn` to control the real bind) |
| `KINDESK_PORT` | `8770` | Informational port (pass `--port` to `uvicorn`) |
| `KINDESK_ALLOWED_HOSTS` | *(empty — no check)* | Comma-separated host names you open KinDesk with, e.g. `kindesk.example.com,127.0.0.1`. Requests for any other name are refused, which blocks DNS rebinding |
| `KINDESK_DATA_DIR` | `./data` | Vault root: SQLite DB + uploaded/rendered files (dirs `0700`, files `0600`) |
| `KINDESK_AUTH_PASSPHRASE` | *placeholder* | Household login passphrase — **must be changed** (≥ 8 chars) or startup fails |
| `KINDESK_AUTH_DISABLED` | `false` | Dev/demo login bypass — never enable on an exposed host |
| `KINDESK_COOKIE_SECURE` | `false` | Set `true` when serving over HTTPS so the session cookie is `Secure` |
| `KINDESK_ENABLE_API_DOCS` | `false` | Expose `/docs`, `/redoc`, `/openapi.json` (keep `false` in production) |
| `KINDESK_SESSION_SECRET` | *(empty → passphrase)* | Dedicated session-signing secret — **rotate it to revoke every session** |
| `KINDESK_SESSION_MAX_AGE_SECONDS` | `2592000` | Session cookie lifetime (30 days) |
| `KINDESK_PRIMARY_LLM_URL` / `_MODEL` | `http://127.0.0.1:8010/v1` / `medgemma-2-26B-A4B-it` | **Tier 1** — primary model server (vision + reasoning + tools) |
| `KINDESK_PRIMARY_CONNECT_TIMEOUT` | `8.0` | Tier 1 connect timeout (seconds) |
| `KINDESK_SECONDARY_LLM_URL` / `_MODEL` | `http://127.0.0.1:8103/v1` / `medgemma-2-26b-a4b` | **Tier 2** — secondary local server (vision + reasoning + tools) |
| `KINDESK_SECONDARY_CONNECT_TIMEOUT` | `4.0` | Tier 2 connect timeout (seconds) |
| `KINDESK_CHAT_FALLBACK_LLM_URL` / `_MODEL` | *(empty — disabled)* / `medpsy-4b` | **Tier 2b** — optional **chat-only** fallback; empty URL disables the tier |
| `KINDESK_CHAT_FALLBACK_CONNECT_TIMEOUT` | `5.0` | Tier 2b connect timeout (seconds) |
| `KINDESK_FALLBACK_LLM_URL` / `_MODEL` | `http://127.0.0.1:11434/v1` / `gemma4:e4b` | **Tier 3** — local Ollama fallback (text-only) |
| `KINDESK_FALLBACK_CONNECT_TIMEOUT` | `5.0` | Tier 3 connect timeout (seconds) |

---

## Multi-tier LLM router

Requests flow **Tier 1 → Tier 2 → Tier 2b → Tier 3** and fail over automatically on connect
timeout, connection error, read timeout before the first token, or HTTP 5xx.

1. **Tier 1 — Primary** (`KINDESK_PRIMARY_LLM_*`): vision + reasoning + tools. Point this at a
   GPU host (vLLM, llama.cpp, …).
2. **Tier 2 — Secondary** (`KINDESK_SECONDARY_LLM_*`): a second local server with the same
   capabilities; optional.
3. **Tier 2b — Chat fallback** (`KINDESK_CHAT_FALLBACK_LLM_*`): an optional **chat-only**
   tier used for Ask KinDesk when the vision tiers are unreachable. Leave the URL empty to
   disable it.
4. **Tier 3 — Ollama fallback** (`KINDESK_FALLBACK_LLM_*`): a text-only local model; images
   degrade gracefully to the extracted text.

Live tier health (online/offline, latency, model counts, last failover reason) is in the
Settings modal and at `GET /api/system/status`.

You can also choose the Tier 1 server in **Settings → AI server** instead of `.env`. The choice is
saved on that KinDesk and replaces `KINDESK_PRIMARY_LLM_*`.
Setup, VRAM sizing, and startup commands: [`docs/llm-setup.md`](docs/llm-setup.md).

---

## Tests & safe E2E smoke

Offline suite (vault/auth/members, router/ingestion/FHIR, safety/calculators/chat, SPA
serving, and every feature module) — 100% synthetic data, no network:

```bash
.venv/bin/pytest -q
```

Live end-to-end smoke against a **running** server: synthetic lab PDF, RAM-unlocked encrypted
PDF, synthetic teaching CXR, SSE chat, FHIR export, and member cleanup. Run it against a
**throwaway vault** — never against a real household `data/kindesk.db`:

```bash
# start the server with a throwaway vault
KINDESK_DATA_DIR="$(mktemp -d)" .venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 8770

# then, in another shell
.venv/bin/python scripts/run_e2e_smoke.py --base-url http://127.0.0.1:8770
```

The passphrase is read from `--passphrase`, `$KINDESK_AUTH_PASSPHRASE`, or `.env` and is never
printed. Exit code `0` means every check passed.

---

## Documentation & community

| Document | What it covers |
| --- | --- |
| [`docs/user-guide.md`](docs/user-guide.md) | **Start here to use KinDesk:** first steps, what each page is for, common tasks |
| [`docs/architecture.md`](docs/architecture.md) | System design, vault schema, router, ingestion, chat, UI |
| [`docs/deploy.md`](docs/deploy.md) | systemd user unit, reverse proxy + HTTPS, built-in encrypted backups and restore |
| [`docs/llm-setup.md`](docs/llm-setup.md) | Tier setup (vLLM / llama.cpp / Ollama), VRAM sizing, health checks |
| [`docs/security.md`](docs/security.md) | Threat model, at-rest posture, sessions, prompt-injection boundaries |
| [`docs/basecamp.md`](docs/basecamp.md) | How the Logos Basecamp edition works: sync, keys, backups |
| [`AGENTS.md`](AGENTS.md) | Contributor & AI coding-agent guide (invariants, migrations, module map) |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | How to contribute — synthetic data only |
| [`SECURITY.md`](SECURITY.md) | Private vulnerability reporting |
| [`LICENSE`](LICENSE) | GNU AGPL-3.0 |

---

## Acknowledgments

KinDesk was built on the blueprint in the
[Local Family Medical Companion guide](https://ashutoshai.com/showcase/guides/local-family-medical-companion)
by **Ashutosh Shrivastava** ([ashutoshai.com](https://ashutoshai.com)). Thank you for sharing
such a thoughtful design, architecture, and clinical-safety model for running a private,
local family health companion — this project would not exist without it.
