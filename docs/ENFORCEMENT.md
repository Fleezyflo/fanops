# ENFORCEMENT — the mechanisms that actually bite

A rule is listed here only if a mechanism enforces it. A new rule ships with its enforcer, or it does not ship.

## Merge gate

`main` has three required status checks, all in `.github/workflows/ci.yml`, and requires the branch to be up to date.
Nothing else blocks a merge.

**`unit (fast, no toolchain)`**, by step:

| Step | Refuses |
|---|---|
| `gitleaks git` over the PR's commits (`.gitleaks.toml`) | a secret in any commit of the PR |
| `uv lock --check` | a `pyproject.toml` dependency change without its updated `uv.lock` |
| `uv sync --frozen` | an artifact whose hash is not in `uv.lock` |
| `pre-commit run --all-files` | a finding from ruff, import-linter, shellcheck, actionlint or biome, and a ticket's mark in `src` |
| `ruff format --check .` | a file the formatter would change |
| `basedpyright -p .` | a type error in `src`, in strict mode; ruff's `ANN` refuses a parameter or a result without its type |
| `python -m scripts.system_map --check` | code without an entry in `scripts/system_map_assessments.json`, or changed since its entry was read; an entry whose verdict is not `Yes`; code that nothing but a test reaches; a call that the map cannot follow |
| `pip-audit` on the exported `uv.lock` | a known vulnerability in any extra; the step names the exceptions |
| `pytest -m "not integration and not smoke"` | a failing test, or one that runs past the 60 s timeout |
| `tests/test_ci_require_e2e.py` with `FANOPS_REQUIRE_E2E=1` | a skipped integration test passing as green |

**`render smoke (ffmpeg)`** burns hooks into a clip with real ffmpeg and serves a rendered clip from the Studio.

**`studio smoke (playwright)`** loads `/`, `/review` and `/schedule` in Chromium. A page error, a console error or a
non-2xx response fails it.

ruff's `BLE001` refuses a catch-all `except`. A process boundary keeps one, marked `# noqa: BLE001  <boundary>`. `S110`,
`S112` and the ban on `contextlib.suppress` refuse an error that is dropped without a word: what fails is logged, or it goes
on to a caller that logs it.

import-linter has two contracts in `pyproject.toml`. "Only the commands import the Studio" is one. "Layers, from the host up
to the surfaces" is the other: a module imports from its own layer and from those below, and a module that has no layer fails.
ruff's `PLC0415` refuses an import inside a function, so an import that breaks a contract cannot be delayed instead.

ruff's `C901` and `PLR0915` refuse a function with more than 15 branches or 60 statements, in `src`, `scripts`, `tests` and
`.claude/hooks` alike. A longer one is split along its steps, each part with a name that says what it does.

ruff's `ERA001` refuses code left in a comment. The hook `no-ticket-marks` refuses the mark of a ticket or a milestone in
`src/fanops` (`MOL-123`, `P4`, `Phase 2`): a comment says what the code does, and its history is in the pull requests.

## Guard tests — source rules the unit suite enforces

| Test | Rule |
|---|---|
| `tests/test_ledger_models_forward_compat.py` | no model in `models.py` sets `extra="forbid"` |
| `tests/test_post_state_sets.py` | every `PostState` member is classified in every state set |
| `tests/test_post_state_census_ratchet.py` | no `Counter` over post states outside `ledger.py` |
| `tests/test_health.py` | only `fanops doctor` and Go-Live build a health report (`test_one_report_for_the_doctor_and_go_live`) |
| `tests/test_metrics_path_ratchet.py` | `meta_graph` stays off the published-post metrics path |
| `tests/test_integration_marker_guard.py` | every test under `tests/integration/` carries the `integration` marker |
| `tests/test_settings.py` | a setting is declared once, in `Settings`: the code reads no other name, reads every one, and [CONFIG.md](CONFIG.md) holds their table |
| `tests/test_skill_drift.py` | the hook/hashtag skill matches the code constants |
| `tests/test_keeper.py` | only the `deploy` extra pins uv; the keeper's extras exist |
| `tests/test_docs.py` | every symbol, command and setting that a document names exists |

## Local hooks

Installed once per clone with `pre-commit install` ([AGENTS.md](../AGENTS.md), Verification).

- On commit, `.pre-commit-config.yaml` runs ruff, import-linter, shellcheck, actionlint, `no-ticket-marks`, biome and gitleaks
  on the staged files.
- On push, `system-map` runs the check of the map, the same as CI's `unit` job.
- On push, `scripts/hooks/no-main-push.sh` refuses a push to `main`. pre-commit hands a hook one ref per push, so a push of
  several refs at once can slip past it; GitHub refuses a force-push to `main` and its deletion.
- In Claude Code, `.claude/hooks/hookify-run.py` checks each command and each edit against the rules in `.claude/hookify.*.md`,
  in every checkout, and refuses it with the rule's text (`tests/test_hookify_rule_integrity.py`). `permissions.deny` in
  `.claude/settings.json` refuses the commands it lists.

## Runs and reports; never blocks

- `ci.yml` `unit`, changed-line coverage — on a pull request, diff-cover writes to the run's summary which changed lines
  in `src` the unit tests did not run.
- `ci-e2e.yml` — nightly at 04:00 UTC: the suite with real ffmpeg and espeak, and the speech smoke with the `[asr]`
  extra. A regression that only the real tools show can merge green and be caught here. A red night opens the issue
  "Nightly red", or adds a line to it.
- `launchd.yml` — nightly at 04:30 UTC: the launchd tests on macOS. GitHub does not always have a Mac to give.

## Runtime product gates — enforced in `src/fanops`

- **Publish gate:** a crossposted post is born `PostState.awaiting_approval`; `publish_due` and `publish_now` iterate only
  `queued`, so nothing publishes until the operator approves, even on a live backend.
- **Ledger save guard:** `Ledger._save_unlocked` refuses to write a `published` or `analyzed` post without an https
  `public_url`.
- **Operator brake:** `pipeline_run.paused` — the `00_control/paused` marker written by `fanops pause`. The pump logs
  `run/paused` once a day, still emits its heartbeat, and does no pipeline work. `post.run.publish_due` and `post.run.publish_post`
  return before any claim, upload or network call, and Studio's publish buttons refuse in
  `studio.actions_publish._studio_publish_guard` (`tests/test_pause_holds_publishing.py`).
- **Results act on nothing by themselves:** a pass says which videos have a clip that viewers saved or shared
  (`adjust.offers`) and changes nothing (`tests/test_amplify.py::test_a_shared_clip_makes_one_offer`). After the operator
  has pressed *Find more clips*, new clips join those there are (`test_more_clips_leave_the_others_in_use`).
- **Weak-hook floor:** `hookcheck.is_weak_hook` rejects an empty, duplicate or template-cluster hook when a moment decision
  is ingested (`moments.py`) and when Studio edits a hook (`studio/actions_edit.py`).
- **Cascade deletes:** `Ledger.retire_source` (a whole source) is the one sanctioned path. `fanops retire-source` copies the
  ledger first and reads the copy back (`ledger.snapshot_is_restorable`) before it changes anything.
- **Machine health:** `doctor.build_health_report` makes the one report, and `health.pump_state` is the one answer about the
  pump. `fanops status` counts work, not health.
- **Settings** (`src/fanops/settings.py`): [CONFIG.md](CONFIG.md).
