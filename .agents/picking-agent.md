# Brief: PICKING

Read `AGENTS.md` then `.agents/_shared-guardrails.md` first (how you work). This file is WHAT you work on: the
**clip/moment/casting generation core** — `models.py`, `crosspost.py`, `ledger.py`, `casting.py`, `clip.py`,
`moments.py`, `prompts.py`.

The orchestrator hands you the next **READY** picking ticket (MOL id) from Linear. Work exactly one at a time.
**Respect blockers**: never start a ticket whose blocker isn't yet merged to `origin/main` — report `blocked on
MOL-x` and stop. Skip any ticket already merged.

## DONE means (per ticket)

TDD-first (write the ticket's named tests RED, then GREEN), `./scripts/check.sh` and the touched tests green, PR
opened to `main`, and you have reported `MOL-xxx PR #<n>, ready to land`. A capstone/closed-loop ticket is done only
when its named proof (e.g. crosspost→approve→publish[dryrun]→reconcile→Meta-Graph insight→lift back on the Post) is
green with output.
