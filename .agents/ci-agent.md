# Brief: CI / infra

Read `AGENTS.md` then `.agents/_shared-guardrails.md` first (how you work). This file is WHAT you work on: CI,
packaging and dev tooling — `.github/**`, `scripts/**`, `pyproject.toml`, `requirements/`, `tests/conftest.py`. If a
task needs a file under `src/fanops`, STOP and tell the orchestrator.

Take the READY ticket the orchestrator assigns, one at a time, respecting blockers and skipping already-merged
tickets.

## DONE means (per ticket)

Change matches the ticket's Acceptance block; `./scripts/check.sh` and the touched tests green; PR opened to `main`;
reported `MOL-xxx PR #<n>, ready to land`.
