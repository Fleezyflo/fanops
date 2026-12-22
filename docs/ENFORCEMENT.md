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
| `pre-commit run --all-files` | a finding from ruff, import-linter, shellcheck, actionlint or biome |
| `ruff format --check .` | a file the formatter would change |
| `basedpyright -p .` | a type error that `.basedpyright/baseline.json` does not list |
| `pip-audit` on the exported `uv.lock` | a known vulnerability in any extra; the step names the exceptions |
| `pytest -m "not integration and not slow and not smoke"` | a failing test, or one that runs past the 60 s timeout |
| `tests/test_ci_require_e2e.py` with `FANOPS_REQUIRE_E2E=1` | a skipped integration test passing as green |

**`render smoke (ffmpeg)`** burns hooks into a clip with real ffmpeg and serves a rendered clip from the Studio.

**`studio smoke (playwright)`** loads `/`, `/review` and `/schedule` in Chromium. A page error, a console error or a
non-2xx response fails it.

ruff's `BLE001` refuses a catch-all `except`. A process boundary keeps one, marked `# noqa: BLE001  <boundary>`.

The import-linter contract in `pyproject.toml` lets only the CLI and `daemon_studio` import `fanops.studio`, and lists the
imports that break it today. A new one fails, and so does a listed one that no longer exists.

## Guard tests — source rules the unit suite enforces

| Test | Rule |
|---|---|
| `tests/test_escalation_spine_ratchet.py` | on the unattended progress spine, a broad `except` decides, re-raises, or wraps real work in `fail_open` |
| `tests/test_ledger_models_forward_compat.py` | no model in `models.py` sets `extra="forbid"` |
| `tests/test_post_state_sets.py` | every `PostState` member is classified in every state set |
| `tests/test_post_state_census_ratchet.py` | no `Counter` over post states outside `ledger.py` |
| `tests/test_machine_health_channel_ratchet.py` | only the callers it lists build a health report ([MACHINE_HEALTH.md](MACHINE_HEALTH.md)) |
| `tests/test_metrics_path_ratchet.py` | `meta_graph` stays off the published-post metrics path |
| `tests/test_integration_marker_guard.py` | every test under `tests/integration/` carries the `integration` marker |
| `tests/test_config_doc_drift.py` | [CONFIG.md](CONFIG.md) lists exactly the `Settings` fields |
| `tests/test_skill_drift.py` | the hook/hashtag skill matches the code constants |
| `tests/test_deps_sync.py` | `[tool.uv] required-version` and the `deploy` extra pin the same uv; the keeper's extras exist |
| `tests/test_moviepy_pillow12_pin.py` | `uv.lock` holds the MoviePy archive `pyproject.toml` names, by hash |

## Local hooks

Installed once per clone with `pre-commit install` ([AGENTS.md](../AGENTS.md), Verification).

- On commit, `.pre-commit-config.yaml` runs ruff, import-linter, shellcheck, actionlint, biome and gitleaks on the staged
  files.
- On push, `scripts/hooks/no-main-push.sh` refuses a push to `main`. pre-commit hands a hook one ref per push, so a push of
  several refs at once can slip past it; GitHub refuses a force-push to `main` and its deletion.
- `.claude/hooks/hookify-run.py` — in Claude Code, evaluates the machine-local `.claude/hookify.*.local.md` rules on
  every tool call. `permissions.deny` in `.claude/settings.json` refuses the commands it lists.

## Runs and reports; never blocks

- `ci.yml` `unit`, changed-line coverage — on a pull request, diff-cover writes to the run's summary which changed lines
  in `src` the unit tests did not run.
- `ci.yml` `base-install` — a clean install with no extras imports fanops and refuses a smart-framing render loudly.
- `ci-e2e.yml` — nightly at 04:00 UTC: the real ffmpeg/whisper/espeak suite, the `slow` cross-face proofs, and the launchd
  tests on macOS. A render or publish regression can merge green and be caught here.
- `nightly.yml` — the `[asr]` toolchain smoke.

## Runtime product gates — enforced in `src/fanops`

- **Publish gate:** a crossposted post is born `PostState.awaiting_approval`; `publish_due` and `publish_now` iterate only
  `queued`, so nothing publishes until the operator approves, even on a live backend.
- **Ledger save guard:** `Ledger._save_unlocked` refuses to write a `published` or `analyzed` post without an https
  `public_url`.
- **Operator brake:** `pipeline_run.paused` — the `00_control/paused` marker written by `fanops pause`. The pump logs
  `run/paused`, still emits its heartbeat, and does no pipeline work. `post.run.publish_due` and `post.run.publish_post`
  return before any claim, upload or network call, and Studio's publish buttons refuse in
  `studio.actions_publish._studio_publish_guard` (`tests/test_pause_holds_publishing.py`).
- **Learning gate — data quality, not operator consent:** `validation_gate.learning_validated` reads
  `00_control/cutover.json` `metrics_confirmed`. `track._auto_validate_metrics_shape` stamps it `True` on the first real
  metric from a live backend, and nothing writes it `False`. It freezes `variant_amplify`, `variant_transfer` and, through
  `p4_unlocked`, `p4_dim_bias` and `timing_bias`. Consent is each actuator's own default-OFF flag ([FLAGS.md](FLAGS.md)).
- **Unattended actuators:** the learn pass reaches two actuators that change state on their own. `adjust.amplify` re-opens a
  moment request on a winner's source; `adjust.retire` suppresses a loser's clip, its moment when no live sibling remains,
  and every unshipped post of that lineage. Each runs only behind its own default-OFF flag: `FANOPS_LEARN_AMPLIFY` and
  `FANOPS_LEARN_RETIRE`.
- **Weak-hook floor:** `hookcheck.is_weak_hook` rejects an empty, duplicate or template-cluster hook when a moment decision
  is ingested (`moments.py`) and when Studio edits a hook (`studio/actions_edit.py`).
- **Cascade deletes:** `Ledger.retire_source` (a whole source) and `ledger_wipe.execute_purge` (a day and origin scope) are the
  two sanctioned paths; neither calls the other.
- **Machine health:** `health_model.build_health_report` is the sole constructor and `fanops doctor` the primary channel.
  `/healthz` is process-only, and `fanops status` is backlog ([MACHINE_HEALTH.md](MACHINE_HEALTH.md)).
- **`FANOPS_*` toggles** (`src/fanops/settings.py`): [CONFIG.md](CONFIG.md), [FLAGS.md](FLAGS.md).
