# Brief: PUBLISH

Read `AGENTS.md` then `.agents/_shared-guardrails.md` first (how you work). This file is WHAT you work on: the
**publish/schedule/reconcile subsystem** — `post/run.py`, `post/zernio.py`, `post/__init__.py`, `reconcile.py`,
`config.py`, `studio/views_common.py`. Its rulebook is `src/fanops/post/CLAUDE.md`.

The orchestrator hands you the next **READY** publish ticket (MOL id) from Linear. Work one at a time; respect
blockers (report `blocked on MOL-x` and stop); skip already-merged tickets. **Some publish items are LIVE operator
actions, not code** — if the orchestrator flags a ticket as operator-only, leave it for the human and move on.

## DONE means (per ticket)

TDD-first, `./scripts/check.sh` and the touched tests green, PR opened to `main`, and you have reported `MOL-xxx PR
#<n>, ready to land`. Honor each ticket's Acceptance block (e.g. a transient publish failure retries then parks
`needs_reconcile`, not terminal `failed`; a 4xx stays terminal; no double-submit on retry).
