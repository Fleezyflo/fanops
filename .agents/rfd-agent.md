# Brief: root fixes (RF-D)

Read `AGENTS.md` then `.agents/_shared-guardrails.md` first (how you work). This file is WHAT you work on:
**cross-cutting correctness fixes** — responder text-screen chokepoint, caption platform-authoritative,
`Account.handle` canonical at the write boundary, overlap single-home. They touch `moments.py` and `prompts.py`,
which picking tickets also touch, so the orchestrator runs the two one after the other.

The orchestrator hands you the next **READY** RF-D ticket (MOL id) from Linear. One at a time; respect blockers
(report `blocked on MOL-x` and stop); skip already-merged tickets.

## DONE means (per ticket)

TDD-first, `./scripts/check.sh` and the touched tests green, PR opened to `main`, and you have reported `MOL-xxx PR
#<n>, ready to land`.
