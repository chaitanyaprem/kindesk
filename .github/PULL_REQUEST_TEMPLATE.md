## What & why

<!-- Describe the change and the motivation behind it. -->

## How it was verified

<!-- Commands you ran and their results (e.g. pytest, frontend build, manual run on a throwaway vault). -->

## Checklist

- [ ] **Synthetic data only** — no real medical records, personal health information, or vault contents anywhere in this PR (code, tests, fixtures, screenshots, logs, commit messages).
- [ ] `.venv/bin/pytest -q` passes.
- [ ] `cd frontend && pnpm build` (`tsc -b && vite build`) passes, if the frontend changed.
- [ ] No personal filesystem paths, private network addresses, secrets, `.env`, or `data/` files are committed.
- [ ] SQLite schema changes follow the migration rule in `AGENTS.md` — new columns referenced by an index are added via `PRAGMA table_info(...)` + `ALTER TABLE` before `conn.executescript(_SCHEMA)`, and startup backfills stay idempotent.
- [ ] Privacy & safety invariants in `AGENTS.md` are preserved: strict member scoping (`404`, never `403`), no `member_id` in LLM tool schemas, RAM-only PDF passwords, strict CSP, AI extraction lands as `verified = 0`.
- [ ] Documentation updated if behavior, configuration, or deployment changed.
- [ ] Security-sensitive? Reported privately first — see `SECURITY.md`.
