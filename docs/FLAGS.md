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

## The default-OFF flag that acts by itself

| Flag | Env var (ON) | Default | What it does |
|---|---|---|---|
| `learn_amplify` | `FANOPS_LEARN_AMPLIFY=1` | OFF | the learn pass re-opens a moment request on the SOURCE of a measured winner someone saved or shared, which makes new moments → clips → posts; the flag is the whole gate, in [cli_run.py `learn_pass`](../src/fanops/cli_run.py), and `adjust.MAX_AMPLIFY_PER_SOURCE` ([adjust.py](../src/fanops/adjust.py)) bounds it per source — [config.py `learn_amplify`](../src/fanops/config.py). Firewall: `test_learn_pass_does_not_amplify_by_default`, `test_learn_pass_amplifies_only_with_intent` ([test_cli_transactional.py](../tests/test_cli_transactional.py)) |

With it OFF the pass is read-only: pull the numbers, rank them, log how many won.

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
