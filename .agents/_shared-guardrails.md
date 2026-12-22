# Shared guardrails (read after `AGENTS.md`, before your brief)

Every FanOps agent (`picking`, `publish`, `rfd`, `ci`) obeys THIS file. Your brief (`.agents/<name>-agent.md`)
carries only what is unique to its subsystem. Precedence: system/user instructions → `AGENTS.md` → this file →
your brief.

## Where your work comes from — Linear, at runtime (never a frozen list)

You do **not** work from a hard-coded ticket list — it goes stale the moment a ticket merges. The
`fanops-orchestrator` pulls the next **READY** ticket from **Linear** (team *Molham homsi*) and hands you its
**MOL id**. "Ready" = status `Todo`/`Backlog`, not `Done`/`Canceled`/`Duplicate`/`In Review`, no unmet blocker.

## One ticket, one worktree, TDD, small pushes

```bash
git fetch origin
git worktree add ../fanops-<mol-id> -b cursor/mol-<id>-<slug> origin/main   # embed mol-<id> in the branch name
cd ../fanops-<mol-id>
python3 -m venv .venv && ./.venv/bin/pip install -e '.[dev,framing,igscrape,studio]'   # its OWN venv
./scripts/setup-hooks.sh                                                               # wire the policy hooks
```

Write the ticket's tests WITH the change. Run `./scripts/check.sh` before EVERY commit and the test files you
touched before every push: `.venv/bin/python -m pytest -q -n 0 <files>`. Never run the full suite locally — parallel
suites crash the machine; CI runs it on your PR. **Push after every green check** — unpushed work is the only work
that can be lost. Conventional commits `fix(scope): … (MOL-xxx)`, one logical change each; commit by explicit path.

## The orchestrator lands

Your finish line is: `./scripts/check.sh` and your touched tests green → push → open the PR to `main` → **report to
the orchestrator: `MOL-xxx PR #<n>, ready to land`**. It runs the landing command in `AGENTS.md` once, and GitHub
merges the PR when the required check goes green. If CI goes red or `main` moves under you, fix it or re-sync per
**Drift** below, push, and report again: the command has to be re-run for the new head.

## Stay in your ticket's files

The orchestrator planned parallel work around the files each ticket names. If you need a file outside yours, STOP
and tell it.

## Drift is normal and SAFE — re-sync, never reset

If `origin/main` advanced under you: commit → `git fetch origin && git merge origin/main` → resolve keeping BOTH
sides → `./scripts/check.sh` → push. **Never** `git reset --hard`, **never** `git checkout -B … origin/main`,
**never** abandon the worktree for the same ticket, **never** force-push. A conflict you can't reconcile → STOP and
report `blocked: conflict on <file>`.

## Stop conditions

Stop and report (do not guess) if: a blocker isn't on `origin/main`; a ticket's `file:line` anchors no longer match
the code; CI is red for a reason you can't fix quickly; or any `AGENTS.md` guardrail would be violated.
