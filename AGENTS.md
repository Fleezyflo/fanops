# FanOps — agent context

An intelligent clip + cross-post engine for fan accounts: ingest long-form video → pick moments → cut per-account clips → caption → cross-post (Instagram and TikTok via Zernio, YouTube via the YouTube Data API), driven from a local web cockpit.

Operator docs live in [README.md](README.md) — install, quickstart, the `fanops` command table, and the docs map. This file is the **execution protocol**: what an agent must obey while changing this repo. It does not restate the README.

## Guardrails

**Guardrail #1 — never push to `main`, never force-push to `main`.** Enforced by the pre-push hook `scripts/hooks/no-main-push.sh`. Work lands through a PR.

**One ticket, one worktree, its own venv.** `git worktree add`, then `make sync`. Worktrees do not share a venv or an index; they do share the git hooks, installed once per clone (see Verification). Never write in `.worktrees/live-origin-main`: production runs from it.

**Drift is normal — re-sync, never reset.** Commit → `git fetch origin` → `git merge origin/main` → resolve keeping both sides → re-check → push. Never `git reset --hard`, never `git checkout -B … origin/main`, never abandon a worktree mid-ticket, never force-push. Unreconcilable conflict → stop and report.

**Never wipe or reset the ledger.** Ledger state is production data; destructive ledger operations are not a repair path.

**Cite the symbol, not the line.** A `file:line` is a hint that rots on the next edit — trust the symbol and re-find the line (`STD-DOC-01` in [docs/ENGINEERING_STANDARDS.md](docs/ENGINEERING_STANDARDS.md)). A number copied into prose is a defect.

## Verification

| Situation | Command |
|-----------|---------|
| Every commit | The hooks in `.pre-commit-config.yaml` run on the staged files: ruff, import-linter, shellcheck, actionlint, `no-ticket-marks`, biome, gitleaks |
| Before every push | `make test` — the unit tests affected since its last run |
| When you change types in `src/` | `make types` — a new error fails CI |
| When the push hook `system-map` names an id | Read the code again, then write or correct its entry in `scripts/system_map_assessments.json`; `uv run python -m scripts.system_map --restamp <id>` marks it as read |

The first `make test` in a checkout runs the whole unit selection once, serially, to build its data. It follows Python code only: after changing a template, a doc or a workflow, also run the tests that read it with `uv run pytest -q -n 0 <files>`.

Install the hooks once per clone, from the main checkout with its venv active:

```bash
git config --unset core.hooksPath          # only an older clone has it set
pre-commit install --hook-type pre-commit --hook-type pre-push
```

`pre-commit install` refuses while the machine's global git config sets `core.hooksPath`. Then install around it and point
this clone at its own hooks:

```bash
GIT_CONFIG_GLOBAL=/dev/null pre-commit install --hook-type pre-commit --hook-type pre-push
git config core.hooksPath "$(git rev-parse --path-format=absolute --git-common-dir)/hooks"
```

CI runs every test on the PR. The real-tooling E2E suite runs on the 04:00 UTC schedule (`ci-e2e.yml`); do not dispatch workflows to verify a ticket.

## Landing

Push the branch, open the PR, then run `make land` once from its worktree. GitHub merges the PR when the required checks go green. If `main` moves first, merge `origin/main` into the branch, push, and run `make land` again for the new head. No poll loops. Never `--admin`.

A merge is a deploy: the keeper fast-forwards production to `main` within minutes.

## Repository map

| Path | Contents |
|------|----------|
| `src/` | The `fanops` package — all product code |
| `tests/` | Test suite (executed in CI) |
| `scripts/` | The push guard, the system map with its entries, operator utilities |
| `docs/` | Operator and reference docs; `ENFORCEMENT.md` is the enforcement index, `design/` holds records |
| `.agents/` | Agent briefs and their shared rules |
| `.claude/`, `.cursor/` | Per-platform harness: skills, hooks, settings; `.claude/hookify.*.md` are the calls that Claude Code refuses |
| `.pre-commit-config.yaml` | The git hooks; CI runs them on every file |
| `.github/` | CI workflows |
| `Makefile` | The development commands: `sync`, `fmt`, `lint`, `types`, `test`, `land` |
| `uv.lock` | The one dependency lock. Change a dependency in `pyproject.toml`, run `uv lock`, commit both |

## Entry points

| Task | Start at |
|------|----------|
| CLI surface | `fanops.cli:main` (`src/fanops/cli.py`) |
| One pipeline pass | `fanops run` |
| Web cockpit | `fanops studio` → `src/fanops/studio/` |
| Publishing path | `src/fanops/post/` |
| Ledger / state | `src/fanops/ledger.py` |
| What enforces a rule | [docs/ENFORCEMENT.md](docs/ENFORCEMENT.md) |
| Env vars and defaults | [docs/CONFIG.md](docs/CONFIG.md) |

## Skills and scoped rulebooks

| Context | When to load |
|---------|--------------|
| [.claude/skills/fanops-hook-hashtag/SKILL.md](.claude/skills/fanops-hook-hashtag/SKILL.md) | Writing or reviewing on-screen hooks and hashtags |
| `src/fanops/post/CLAUDE.md` | Publish path; vendor wire (`Post.sent_content`, not `Post.caption`; Zernio `content` / `mediaItems`) |
| `src/fanops/CLAUDE.md`, `studio/`, `tests/` | Edit-time rulebooks, scoped to that directory |

## Governance

A rule ships with the mechanism that enforces it, or it does not ship; [docs/ENFORCEMENT.md](docs/ENFORCEMENT.md) lists them. Decision rationale lives in the PR that lands the change.

## When to update this file

| Trigger | Action |
|---------|--------|
| A guardrail's enforcing mechanism changes | Update the guardrail and name the new mechanism |
| A new top-level directory appears | Add a repository-map row |
| A skill is added or removed | Update the skills table |
| An agent repeatedly gets something wrong despite this file | Move the detail into a scoped skill and link it |
| This file grows past a quick read | Split detail out; root context stays small |
