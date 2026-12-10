# T1 — Re-extraction must keep verified biomarkers

**Repo:** `/home/prem/gnosis/kindesk-logos` (worktree, branch `logos/integration`). Read `AGENTS.md` first.
- Never read or open `data/` or `.env`.
- Synthetic data only, in pytest `tmp_path` fixtures.
- Don't commit or push.
- Use this worktree's own `.venv`.

## Bug

`backend/ingestion.py` (~line 1495, re-extraction path) runs:

```python
conn.execute("DELETE FROM biomarkers WHERE document_id = ?", (doc_id,))
```

This deletes biomarkers the household already **verified** (`verified = 1`). The comment right below it says
"Re-extraction replaces AI drafts only: anything the household has explicitly confirmed (verified = 1) survives
untouched". The loop that follows deletes from medications/allergies/conditions/vitals/immunizations with
`AND member_id = ? AND verified = 0`.

## Steps

1. Make the biomarkers delete match: `... WHERE document_id = ? AND member_id = ? AND verified = 0`, with
   `(doc_id, member_id)`. Confirm that `member_id` is in scope there. Keep the change surgical.
2. Check what happens after the delete. If re-inserting extracted biomarkers can create duplicates next to a
   surviving verified row (same document + same parameter), **report it**. Don't add dedupe logic unless an
   existing pattern for the other tables can be mirrored.
3. Add a regression test next to `test_reextract_endpoint_clears_and_repopulates`
   (`tests/test_m2_llm_router_ingestion.py` ~line 1850), reusing its fixtures and mocks:
   - create one verified + one unverified biomarker;
   - re-extract;
   - assert the verified row survives unchanged (same id, value, `verified=1`);
   - assert the unverified one is replaced or removed per existing behaviour.
4. Run `.venv/bin/pytest -q tests/test_m2_llm_router_ingestion.py`, then the full `.venv/bin/pytest -q`
   (baseline on 2026-12-10: 356 passed, 12 skipped).

## Report back

The diff summary (files and line ranges), the new test name, pass/fail counts, and the duplicate-risk finding.

**Note:** the same bug exists on `main` in `/home/prem/gnosis/kindesk`. Port it there only when the owner asks.
