# ENFORCEMENT — the mechanisms that actually bite

A rule is listed here only if a mechanism enforces it. A new rule ships with its enforcer, or it does not ship.

## Merge gate

`main` has one required status check, **`unit (fast, no toolchain)`** (`.github/workflows/ci.yml`), and requires the
branch to be up to date. Nothing else blocks a merge. Its steps:

| Step | Refuses |
|---|---|
| `scripts/scan-secrets.sh diff-base` | a secret in the lines the PR adds; no bypass |
| `uv lock --check` | a `pyproject.toml` dependency change without its updated `uv.lock` |
| `uv sync --frozen` | an artifact whose hash is not in `uv.lock` |
| `ruff check .` | `E` and `F` findings |
| `pytest -m "not integration and not slow"` | a failing test, or one that runs past the 60 s timeout |
| `tests/test_ci_require_e2e.py` with `FANOPS_REQUIRE_E2E=1` | a skipped integration test passing as green |

## Guard tests — source rules the unit suite enforces

| Test | Rule |
|---|---|
| `tests/test_swallow_ratchet.py` | no new silent `except Exception` |
| `tests/test_escalation_spine_ratchet.py` | on the unattended progress spine, a broad `except` decides, re-raises, or wraps real work in `fail_open` |
| `tests/test_internal_prints_routed.py` | the internal modules it lists log through `get_logger`, never `print()` |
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

Wired once per clone by `./scripts/setup-hooks.sh`.

- `.githooks/pre-commit` — secret scan on the staged diff, ruff on staged `.py`, and `scripts/check.sh` when `src/` or
  `tests/` Python is staged.
- `.githooks/pre-push` — refuses a push to `main`.
- `.claude/hooks/hookify-run.py` — in Claude Code, evaluates the machine-local `.claude/hookify.*.local.md` rules on
  every tool call. `permissions.deny` in `.claude/settings.json` refuses the commands it lists.

## Runs and reports; never blocks

- `ci.yml` `base-install` — a clean install with no extras imports fanops and refuses a smart-framing render loudly.
- `ci-e2e.yml` — nightly at 04:00 UTC: the real ffmpeg/whisper/espeak suite, the `slow` cross-face proofs, and the launchd
  tests on macOS. A render or publish regression can merge green and be caught here.
- `nightly.yml` — pip-audit, and the `[asr]` toolchain smoke.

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
