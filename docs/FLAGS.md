# FanOps improvement-flag registry

Per-account differentiation ships **ON by default** — it is the system's purpose, not an opt-in.
Hashtag ticks remesure known sidecar names; they do not discover a persona corpus. Each flag keeps a
**legacy OFF code path** (an operator escape hatch) guarded by an env var and pinned by a **firewall
test** that proves the OFF behavior stays correct. This page is the single source of truth for what
each flag does, how to disable it, and which test guards its OFF contract.

> **Why this doc exists** (remediation-loop #15): the OFF paths are NOT parallel-code duplication — each flag
> gates *entry* to a feature with an early return, and each has a dedicated firewall test. There was no code to
> consolidate; the real gap was a registry so an operator/maintainer knows every escape hatch and why its
> firewall test exists. The flags' env-var leakage is also neutralized per-test by `tests/conftest.py`
> (`_LEAKY_ENV`) so a value in the operator's repo `.env` never silently flips a unit test.

## Default-ON flags (per-account differentiation)

| Flag | Env var (OFF) | Default | What ON does | What OFF restores |
|---|---|---|---|---|
| `account_casting` | `FANOPS_ACCOUNT_CASTING=0` | **ON** | crosspost mints a post **only** on the owning persona's surfaces — the gate is `casting.affinity_admits` reading `Moment.affinities` (stamped single-owner at pick, operator-overridable in the Studio) | legacy fan-to-all — every moment reaches every account; no per-account selection gate |

Disable semantics are uniform: the env var disables the flag **only** on the explicit off-words `0`/`false`/`no`/`off`;
unset, empty, or anything else → **ON**.

> **Removed 2026-07-16 — `creative_variation` is gone, not disabled.** This registry documented it as a
> live Default-ON flag long after the per-account render fork (`variant_hook`, per-handle hook maps) was
> **deleted**. `Config.creative_variation` does not exist — `tests/test_config.py`
> `test_no_creative_variation_property` asserts `not hasattr(...)`, and `tests/test_no_ghosts.py` lists
> `creative_variation`/`FANOPS_CREATIVE_VARIATION` among the names that must **never** reappear. Its entry
> here cited `config.py` `def creative_variation` — a definition that no longer exists — and
> two firewall tests (`test_cv_off_mints_no_renders`, `test_off_firewall_mints_no_render`) that no longer
> exist. **Setting `FANOPS_CREATIVE_VARIATION=0` does nothing; nothing reads it.** Today one owner-moment
> hook burns onto the clip at crosspost. The per-account **cut** (length/framing) survives — it is
> `Account.clip_profile`/`framing` → `Config.resolve_clip_profile`/`resolve_top_bias`, never this flag.

### `account_casting`
- **Code:** [config.py](../src/fanops/config.py) (`def account_casting`). Gate predicate: `affinity_admits` in [casting.py](../src/fanops/casting.py) — `if not cfg.account_casting: return True` (admit-all firewall).
- **OFF contract:** the affinity gate never discriminates — every (account, moment) is admitted (fan-to-all), and persisted `Moment.affinities` are IGNORED rather than honoured.
- **Firewall tests:** `test_gate_off_firewall_admits_all`, `test_the_casting_gate_admits_only_the_owner`, `test_gate_denies_missing_moment` ([test_casting_affinity_gate.py](../tests/test_casting_affinity_gate.py)); `test_off_firewall_lanes_still_render_readonly` ([test_review_lanes.py](../tests/test_review_lanes.py) — the lanes read-model is config-independent: it still renders, the gate is what flips).
- **Note:** the LLM casting stage is **gone** (P11 teardown, MOL-152) — `Moment.affinities`, stamped single-owner at pick and operator-overridable in the Studio, is the sole gate input. There is no casting request/ingest to cap.

## Notable default-OFF flags (opt-in; byte-identical when off)

These are observe-only or experimental; OFF is byte-identical to the pre-feature baseline. Enable only with the
explicit on-words `1`/`true`/`yes`/`on`.

| Flag | Env var (ON) | Default | Purpose |
|---|---|---|---|
| `hook_router` | `FANOPS_HOOK_ROUTER=1` | OFF | read-only Moment hook-strategy classifier (records an annotation, renders nothing) — [`config.py::Config.hook_router`](../src/fanops/config.py) |
| `variant_learning` | `FANOPS_VARIANT_LEARNING=1` | OFF | the A/B caption-bias learning loop (independent of `creative_variation`) — [config.py](../src/fanops/config.py) |
| `impact_cut` | `FANOPS_IMPACT_CUT=1` | OFF | M4 structural-hooks: the impact-cut PRODUCER (suggest + render operator-approved plans into stitch_draft clips). Needs `hook_router` on; off → no plans, no stitch renders (non-regression) — [`config.py::Config.impact_cut`](../src/fanops/config.py). Firewall: [test_impact_cut.py](../tests/test_impact_cut.py), [test_stitch_render.py](../tests/test_stitch_render.py) |
| `intro_tease` | `FANOPS_INTRO_TEASE=1` | OFF | M6 structural-hooks: the intro-tease PRODUCER (LLM-vision matcher pairs a clean clip with an intro asset, compose-prepends a "wait for it" tease). Needs `hook_router` on (gates are always answered by the LLM); off → no matcher gate, no renders (non-regression) — [`config.py::Config.intro_tease`](../src/fanops/config.py). Firewall: [test_router.py](../tests/test_router.py), [test_intro_match.py](../tests/test_intro_match.py) |

### Consequential actuators — default-OFF, and whether `learning_validated` ALSO freezes them

A distinct safety class: the actuator changes ledger state, or real caption text, on its own — so the flag is
default-OFF and OFF is byte-identical. A SUBSET is additionally VALIDATION-FROZEN: even with the kill switch
ON it stays inert until `learning_validated` opens (auto-stamped by the first real non-degraded live metric).
`variant_amplify` (re-mines a source) and `variant_transfer` (injects a cross-surface prior into real
captions) are both frozen — acting on a `lift_score` whose live field-shape is unconfirmed propagates noise.

Three rows are deliberately NOT frozen, for two different reasons. `variant_ucb` only swaps the caption-bias
SCORER on the safe read path, gated by `variant_learning` + the statistical trust gate (min-posts/min-gap).
`learn_amplify` and `learn_retire` are the learn pass's two unattended actuators — one MINTS work, the other
DESTROYS it — and for each the flag is the WHOLE gate on its own actuator: the `learning_validated` freeze was
removed from both chains because nothing in the tree ever writes `metrics_confirmed` False, so once the first
real metric auto-stamps it the freeze can never re-bind. A condition that cannot bind is theatre, not a gate.
With both learn flags OFF the pass is read-only — pull metrics, classify, log the counts, write nothing.

> **Investigation-2 B2:** `variant_transfer` previously gated ONLY on its flag — its config docstring promised
> "inert until `learning_validated`" but neither the caption injector nor the digest label enforced it (transfer
> fired on unproven lift). Now `caption._transferred_hooks` AND the digest "borrowing" label both check
> `learning_validated`. The pure scorer `variant_transfer.transferred_hooks` stays validation-agnostic (its
> algorithm tests don't stamp validation); the gate lives at the consumption/injection points, mirroring amplify.

| Flag | Env var (ON) | Default | Frozen-until-validated? | Notes |
|---|---|---|---|---|
| `learn_amplify` | `FANOPS_LEARN_AMPLIFY=1` | OFF | NO — the flag is the whole gate | the learn pass re-opens a moment request on the SOURCE of a metric winner someone saved or shared, minting new moments → clips → posts; gate at [cli.py `_learn_pass`](../src/fanops/cli.py), capped per source by `adjust.MAX_AMPLIFY_PER_SOURCE` ([adjust.py](../src/fanops/adjust.py)) — [config.py `learn_amplify`](../src/fanops/config.py). Firewall: `test_learn_pass_does_not_amplify_or_retire_by_default`, `test_learn_pass_amplifies_only_with_intent` ([test_cli_transactional.py](../tests/test_cli_transactional.py)) |
| `learn_retire` | `FANOPS_LEARN_RETIRE=1` | OFF | NO — the flag is the whole gate | the learn pass suppresses a metric loser's clip, its moment when no live sibling remains, and every unshipped post of that lineage; gate at [cli.py `_learn_pass`](../src/fanops/cli.py), actuator [adjust.py `retire`](../src/fanops/adjust.py) — [config.py `learn_retire`](../src/fanops/config.py). Firewall: `test_learn_pass_does_not_amplify_or_retire_by_default`, `test_learn_pass_retires_only_with_intent` ([test_cli_transactional.py](../tests/test_cli_transactional.py)) |
| `variant_amplify` | `FANOPS_VARIANT_AMPLIFY=1` | OFF | **YES** (enforced) | re-mines a source on a SUSTAINED variant win; gate at [variant_amplify.py `apply_variant_amplify`](../src/fanops/variant_amplify.py). Firewall: `test_apply_amplify_inert_until_learning_validated` ([test_variant_amplify.py](../tests/test_variant_amplify.py)) |
| `variant_ucb` | `FANOPS_VARIANT_UCB=1` | OFF | NO (scorer swap on the safe read path) | swaps the caption-bias scorer to a UCB1 bandit; gated by `variant_learning` + the statistical trust gate, not `learning_validated` — [config.py `variant_ucb`](../src/fanops/config.py) |
| `variant_transfer` | `FANOPS_VARIANT_TRANSFER=1` | OFF | **YES** (enforced, B2) | injects a cold-start cross-surface prior into real captions; gate at [caption.py `_transferred_hooks`](../src/fanops/caption.py) + the digest label. Firewall: `test_transfer_is_validation_frozen_until_learning_validated` ([test_variant_transfer.py](../tests/test_variant_transfer.py)) — [config.py `variant_transfer`](../src/fanops/config.py) |

(Other opt-in knobs — e.g. concurrent-source processing — follow the same explicit-on-word convention; the
`BoolEnv` and `BoolFlag` fields of `settings.py` are all of them.)

## Maintenance contract

- A new improvement flag MUST land with: a `config.py` property documenting its default + OFF/ON words, an OFF
  code path (early return — never a parallel implementation), a firewall test pinning the OFF contract, and a row
  in this table.
- A flag that can leak from a repo `.env` into a unit test and flip behavior is scrubbed by `_LEAKY_ENV` in
  `tests/conftest.py`. Declaring its `Settings` field `BoolEnv`/`BoolFlag` is what puts it there — that half of
  the list is derived from `settings.BOOL_ENV_FIELDS`. A flag with no `Settings` field goes in `_NON_FLAG_LEAKY`
  by hand.
