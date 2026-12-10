# Contributing to KinDesk

Thanks for helping improve KinDesk. This project handles family health records, so the
contribution rules below are strict — please read them before opening an issue or PR.

> ## ⚠️ Synthetic data only
>
> - **Never commit, attach, paste, or screenshot real medical records, lab PDFs, prescriptions,
>   scan images, or any personal health information (PHI)** — not in code, tests, fixtures,
>   logs, issues, PRs, or bug reports.
> - **Never read or modify `data/`, `.env`, or any real vault** while working on KinDesk. Not
>   even to "check something". Use throwaway vaults (`tmp_path` in tests,
>   `KINDESK_DATA_DIR=$(mktemp -d)` for manual runs) populated with 100% synthetic data.
> - Never commit `.env`, vault files, personal filesystem paths, or private network addresses.

---

## Local development

**Prerequisites:** Linux, Python ≥ 3.12, Node.js ≥ 20, `pnpm` (`corepack enable`, or
`npx pnpm@9`).

```bash
# Backend (with test dependencies)
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

# Frontend
cd frontend && pnpm install
```

Configure a throwaway environment if you want to run the app locally:

```bash
cp .env.example .env && chmod 600 .env
# set a unique KINDESK_AUTH_PASSPHRASE (>= 8 chars) and a throwaway KINDESK_DATA_DIR
```

Build the SPA before running the server — `/` returns 404 until `frontend/dist` exists:

```bash
cd frontend && pnpm build
.venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 8770
```

## Verifying your change

```bash
.venv/bin/pytest -q                 # offline backend suite, synthetic data only
cd frontend && pnpm build           # tsc -b && vite build must stay green
```

Run only what your change touches while iterating; run both before opening a PR. The live E2E
smoke (`scripts/run_e2e_smoke.py`) must be pointed at a **throwaway** vault, never a real one.

## Where things live

- [`AGENTS.md`](AGENTS.md) — the canonical contributor & AI-agent guide: privacy/safety
  invariants, the SQLite migration rule, module map, and commands.
- [`docs/architecture.md`](docs/architecture.md) — system design, vault schema, router,
  ingestion pipeline, chat, and UI.
- [`docs/deploy.md`](docs/deploy.md), [`docs/llm-setup.md`](docs/llm-setup.md),
  [`docs/security.md`](docs/security.md) — deployment, model tiers, and security posture.

Non-negotiable invariants (member scoping, no `member_id` in LLM tool schemas, RAM-only PDF
passwords, strict CSP, verified-by-default extraction) are listed in `AGENTS.md`. A change
that weakens one of them will not be merged.

## Pull requests

- Use [conventional commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`,
  `refactor:`, `test:`, `chore:`).
- Keep changes focused; match the existing style (typed Python 3.12, small routers, zero new
  runtime dependencies without discussion).
- Describe *why* in the PR body, and say how you verified it.
- Fill in the PR checklist (`.github/PULL_REQUEST_TEMPLATE.md`).
- Security problems go through [`SECURITY.md`](SECURITY.md), **not** a public issue.

## Licensing

KinDesk is licensed under the **GNU AGPL-3.0** (see [`LICENSE`](LICENSE)). By contributing you
agree that your contributions are licensed under the same terms.
