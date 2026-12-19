> 🧊 **Frozen 2026-07-11 snapshot — historical, NOT current invariant state.** Invariants map, not auto-synced. When prose and code disagree, the code is right.
> **This file does not own the invariant verdict.** Current invariant state is carried by `tools/arch` (policy + `ARCH-GATE`), `.reports/architecture/INVARIANT_AUDIT.md`, and the tests — never by this snapshot. See `docs/ARCHITECTURAL_LAWS.md` and `docs/governance/EVIDENCE_RECONCILIATION.md` R8.
> **Superseded on the wipe/restore path (RC-4/RC-5).** The §Summary "all HOLD / none CRITICAL" verdict below was **false when frozen**: `restore_snapshot` took no ledger lock, so a live writer's commit could be silently discarded — a real CRITICAL data-loss defect on the very wipe-confirmation invariant this file recorded as holding. Found after the freeze; **fixed** by #653 (restore serializes on the ledger lock) + #654 (`fanops restore` exposed). Authority: `docs/ARCHITECTURAL_LAWS.md` `LAW-PERSIST-02` — "Residual: none (defect discharged)."
> **C1 re-verified against live source 2026-07-14** (4/6 entries were stale — see the C1 note); other clusters remain at the 2026-07-11 snapshot and likely carry similar rot until re-verified.

<!-- Generated: 2026-07-03 | Source: whole-tree trace cross-referenced against deterministic AST/call-graph analysis (.reports/) | Token estimate: ~1400 -->
# FanOps Anomaly Ledger

Every anomaly, dead-code lead, and silent-failure site found across the full whole-tree trace
(coverage is a snapshot, so a module added since generation was never swept).
Grouped by cluster, in file:line order. This is the flat, complete ledger — the index file
summarizes and ranks; this file is exhaustive.

None of the entries below are CRITICAL/blocking findings — the codebase's core safety invariants
(no-auto-publish, wipe-confirmation, dryrun/live boundary, ledger cascade protection, bias-scope
isolation) all independently HOLD, verified per-cluster. These are code-quality/legibility findings: dead code, unlogged swallows,
one wiring bug, one docs-staleness item.
**⚠ CORRECTION (2026-07-16) — the paragraph above was FALSE for `wipe-confirmation` when written.**
Recorded, not rewritten, per this repo's "correct the record, don't quietly patch" rule. The trace
checked that a wipe *asks* (snapshot + typed confirm) but never that its **restore** was safe under
concurrency: `restore_snapshot` took no ledger lock and `os.replace`d the DB, so a live writer's
committed transaction could be silently discarded — a CRITICAL data-loss defect on this very
invariant. It was invisible to a per-cluster read because the defect lives in the *interaction*
between two correct-looking units. Fixed by #653/#654. **Method lesson:** "the invariant HOLDS"
here meant "the guard exists," not "the guard is sufficient under concurrent access" — an
invariant is only as strong as the axis the trace thought to test. Current verdict authority:
`tools/arch` + `INVARIANT_AUDIT.md` + `LAW-PERSIST-02`, never this file. **Taxonomy note (added by W5e / trace-remediation,
MOL-254):** the invariants above measure *doesn't-publish-wrong / doesn't-crash / doesn't-cascade*;
they had **no axis for fail-silently-and-forever** (a gate that fails deterministically, logs, and
re-requests every tick with no operator-visible terminal). That class is now named below under C6.
`logging ≠ surfacing`.

## Re-verification 2026-09-12

`views.zero_post_clips` is wired. `app_routes_home.index` passes it into `home.html`.
The 2026-07-11 dead-on-arrival sentence for that function is stale.
`ingest.stage_inbox_candidates` skips a child `.pull` and still catalogues a scan whose inbox is that stage.
`moments._hook_script_mismatch` keeps a Latin hook when the source language is outside English and Arabic.
An unknown source language still nulls the hook.
`clip_ffmpeg._finish_publish` does not publish an empty rc-0 temp over the previous mp4.
`actions_wipe.confirm_wipe` refuses a missing or stale preview token.
`doctor._deploy_code_check` fails when a loaded pump is missing a SHA.
`source_tags_scrape.ensure_source_lock` writes a pass that is only exact misses.
`ledger_wipe.snapshot_is_restorable` logs outcome `snapshot_unrestorable`.
`hashtags.ship_from_lock` is picks intersect the lock, with no floors and no backfill.
`health_probes.zernio_dep_health` treats a non-2xx response as down.

## C1 — Core data model & persistence

> **Re-verified against live source 2026-07-14.** 4 of the 6 original entries were stale: 1 docstring genuinely fixed (`ledger.py` module docstring), 1 flatly false (`RenderState` is live at `studio/views_schedule.py::_SHIPPABLE_RENDER`), 1 anchor moved + only PARTIALLY fixed (`ledger_wipe` — silent→logged but mis-surfaced / wrong-level / over-broad catch; see its entry), 2 unchanged-and-correct. Re-verification judged not just whether a swallow now logs, but whether it logs to the SURFACED channel (`get_logger`→`run.log`, not stdlib logging), at a level alerting sees, catching only the real failure — **"it logs now" ≠ "fixed the least-defective way."** Corrections + evidence inline.

- `log.py::get_logger` — `except OSError: pass` around best-effort file-creation/chmod. Intentional fail-open, inconsequential. *(Re-verified 2026-07-14: unchanged, still correct.)*
- `ledger.py::Ledger._save_unlocked` — `except OSError: pass` around `os.chmod(tmp, 0o600)`. Intentional; atomic replace unaffected. *(Re-verified 2026-07-14: unchanged, still correct.)*
- `ledger_wipe.py::snapshot_is_restorable` — **PARTIALLY fixed, not least-defective.** The `except Exception` in it now logs before `return False`, so it is no longer *silent* — but the fix is weak on the system's most safety-critical path (the pre-wipe restorability gate that guards against irreversible loss), for three reasons: **(1) mis-surfaced** — it logs via stdlib `logging.getLogger(__name__)` (`ledger_wipe.py::logger`), NOT the house `get_logger` that writes the surfaced `07_reports/run.log`+stderr stream; per this file's own `logging ≠ surfacing` note, a run-tooling-invisible breadcrumb on the wipe path is a weak breadcrumb. `cfg` is one frame up in the sole caller `execute_wipe(cfg, …)` (`ledger_wipe.py::execute_wipe`), so threading it to emit a structured `("wipe","-","snapshot_unrestorable",level="error",err=…)` record is ~2 lines. **(2) level too low** — `warning` understates "your rollback point failed to verify"; the degradation-honesty standard is `error` for a production-halting/refusing condition so alerting keys on it. **(3) over-broad catch** — the real failures are `sqlite3.Error` (corrupt/non-SQLite image) + `OSError` (unreadable path); bare `Exception` launders an unexpected programming error into "unrestorable" and silently refuses the wipe for the wrong reason. Narrow to `(sqlite3.Error, OSError)` and let the unexpected propagate. (Sibling manifest-write swallow in `ledger_wipe.py::execute_wipe` shares residual issues 1–2 but is lower-stakes — the wipe proceeds regardless.)
- ~~`ledger.py` — stale module docstring ("SQLite WAL ledger") — schema now has 10+ maps.~~ **FIXED.** The docstring now reads "Persists 8 id->unit (model) maps … plus 2 non-unit scalar/plain-dict maps" — accurate to the current schema. No drift remains.
- `models.py::RenderState` — `RenderState` members — **original "no writer, dead-by-design" is FALSE for 3 of 4.** `RenderState.queued`/`published`/`analyzed` ARE read: `studio/views_schedule.py::_SHIPPABLE_RENDER` `_SHIPPABLE_RENDER = (RenderState.rendered, RenderState.queued, RenderState.published, RenderState.analyzed)`. Only `RenderState.retired` remains writerless (genuinely reserved). Correction: not dead — consumed by the render-shippability gate.
- `models.py::BatchState` — `BatchState.closed`/`BatchState.error` — reserved, no writer found. *(Re-verified 2026-07-14: still writerless — accurate. Reserved-by-design surface per `src/fanops/CLAUDE.md` "'zero callers' is a LEAD"; do NOT delete without checking for old serialized ledger rows in these states.)*

## C2 — Ingest & source acquisition

- `vocals.py::_demucs_env` — `except Exception: pass` around an `import certifi`. Swallows any exception, not just `ImportError`; low-risk but should be narrowed.
- `discover.py::candidate_meta` — `except Exception as e: logger.debug(...)`. Intentionally broad per module docstring ("fail-soft — list it anyway"), but logs only at debug level — a real bug could go unnoticed in production logs.
- `discover.py:discover`/`intake` — zero-caller per call graph; likely a CLI-dispatch-table blind spot, not genuine dead code.
- `transcribe.py:real_transcript_signal` — zero-caller; documented test-support helper.

## C3 — Clip production & framing

- No genuinely dead functions found — every zero-caller flag in this cluster (`compose.py:_moviepy_prepend_render`, `_moviepy_render`, `_probe`) is a default-parameter-value false positive, confirmed real via the call sites that pass them as `render=`/`probe_duration=` defaults.
- No unlogged silent swallow found — all ~15 `except Exception` fail-open sites across `clip.py`, `framing.py`, `stitch_render.py`, `compose.py`, `produce.py` log before continuing (contrast with C2's `vocals.py` and C4's `persona_directives.py`, which don't).
- Grid extract for one `(source, window)` is one ffmpeg pass. `detect_window`, `_compute_track`, and `motion_saliency` share `framing._FRAMING_GRID_FPS` (`_ASD_FPS`, 9.0) at `_KF_WIDTH`. `tests/test_framing_grid_fusion.py`.

## C4 — Moments, casting & personas

- `accounts.py::set_backend` — **NOT dead (corrected on validation).** Called via an aliased import (`set_backend as _accounts_set_backend`) at `studio/golive.py::set_account_backend` and `studio/golive.py::adopt_channels`. The name-based call graph could not resolve the alias.
- ~~`accounts.py` `set_channel_routing`~~ — **RESOLVED (removed)**; routing drift gated by `Accounts.validate`.
- `accounts.py::ensure_channel` — **NOT dead (corrected on validation).** Called via `ensure_channel as _accounts_ensure_channel` at `studio/golive.py::adopt_channels` (the discover→adopt flow it was built for).
- `accounts.py::set_status` — **NOT dead (corrected on validation).** Called via `set_status as _accounts_set_status` at `studio/golive.py::demote_account` and `studio/golive.py::promote_account` (planned/active handle transitions).
- ~~`accounts.py` `set_framing`~~ — **RESOLVED (removed)**; sibling `set_clip_profile` remains wired via Studio go-live routes.
- `accounts.py::set_ig_user_id` — **NOT dead (corrected on validation).** Called via `set_ig_user_id as _accounts_set_ig_user_id` at `studio/golive.py` `set_meta_creds` (since removed).
- `persona_levers.py` `is_exempt` (since removed) — dead code, zero callers (confirmed by sweep).
- `persona_levers.py` `channels` (since removed) — dead code, zero callers; own docstring claim ("the M4 manifest reads it") is inaccurate — `manifest` actually calls `channels_of`.
- `casting.py` `_record_fact` (since removed) — `except Exception: pass`. Deliberate best-effort audit-trail write ("must never lose the casting"), documented.
- `persona_directives.persona_facts` returns `persona_terms` (`niche` bodies) and does not catch. `length_band` is `""`, `lead_tags` is `[]`, `framing` comes from `resolved_cut_spec`. The 2026-07-11 note of `except Exception: store = None` does not match this tree. Caption hashtags are `hashtags.ship_from_lock`.
- `persona_research.py` `discover_corpus` (since removed) — `except Exception: cands = []`. Documented fail-open.
- `accounts.py::_hydrate_from_personas` — `except Exception: return`. Documented fail-open, leaves inline values untouched.
- Retired-field documentation trap: `persona_directives.py`/`persona_levers.py` still reference 6 fields deliberately removed from `Persona`/`Account` in M3/M3e (`tag_lean`, per-persona `clip_profile`/`framing` pins, 3 freeform directive overrides). A reader grepping "casting_directive" alone could conflate the retired field override with the live compiler function.

## C5 — Caption, hooks & hashtags

- `caption.py` `normalize_variation_axis` / `coherent_variation` — **REMOVED** (no longer in `src/`); do not re-list as present dead code. `VARIATION_AXES` remains as an unused constant only.
- `llm.py::claude_json` — flagged zero-caller by the call graph; **false positive**, actually called via `studio/actions_edit.py::regenerate_caption` (`from fanops.llm import claude_json; model = claude_json`), a name-alias the graph missed.
- `prompts.py::moment_pick_prompt`, `prompts.py::moment_hook_prompt`, `prompts_caption.py::caption_prompt` — all flagged zero-caller; false positives, invoked via `responder.py`'s `_PROMPT[kind](payload)` dict-dispatch. (`moment_casting_prompt` removed P11.)
- `hashtags.py` `vet_hashtags` (since removed) reserved-floor logic evaluates against `kept[:max_tags]` (the cap window) rather than the full `kept` list — deliberate per inline comment, but subtle enough that a naive re-implementation could silently break the floor guarantee. Design note, not a bug.
- 9 `except Exception` sites across `caption.py`, `fanops_hashtags.py`, `llm.py` — all either log, return a documented fail-open sentinel, or re-raise a typed error. None silent.

## C6 — Crosspost, publish & post

- `post/compress.py::persist_post_shrink` — **NOT dead (corrected on validation).** Called via a lazy in-function import at `studio/actions_publish.py::publish_now` (`from fanops.post.compress import persist_post_shrink; persist_post_shrink(cfg, led, post_id)`). The name-based call graph cannot see lazy imports — the first pass wrongly labeled this genuinely dead.
- False-positive zero-caller flags (all real, reachable via lazy-import dict-of-lambdas the AST tool can't trace): `post/providers.py:_postiz_poster`, `_zernio_poster`, `_dryrun_poster`, `_postiz_uploader`, `_zernio_uploader`; `post/postiz.py:postiz_upload_media`; `post/zernio.py:zernio_upload_media`; `post/run.py:reset_publish_throttle` (own docstring: "test-only").
- `crosspost.py::_STEP_MIN` — the `_JITTER_MAX < _STEP_MIN` monotonicity invariant is enforced **only by a code comment, not a runtime assertion**. A future edit to either constant without re-reading the comment would silently break monotonic scheduling. Low risk today (hardcoded literals); a module-level `assert` would make it self-enforcing.
- `post/dryrun.py:DryRunPoster.publish` — effectively dead in the current call graph but intentionally retained as the `Poster`-protocol fallback; post-M1, `publish_due`/`publish_post` call `write_preview` directly and never construct a `DryRunPoster`.
- `post/postiz.py` `_postiz_permalink` (since removed with Postiz) — **always returns `None` by design**. The `submitted → published` promotion in `_publish_one` can therefore never fire for a fresh Postiz publish inside `_publish_one` alone — it necessarily waits for `reconcile.py` to backfill the URL later. A real, intentional two-phase-commit-style dependency, flagged for visibility, not a bug.
- `post/run.py:_publish_throttle_last` — a plain module-level dict, the one piece of true global mutable state in this cluster. In-process-only by design; would need revisiting if `fanops` ever ran as multiple concurrent processes.
- No bare `except:` and no untraced `except Exception: pass` anywhere in the 17 files — every broad except logs, sets a typed reason, or is a documented best-effort decoration.
- `responder.py::LlmResponder._answer_one` — **SILENT INFINITE-PENDING GATE (new class, was mis-blessed).** The `ValidationError` and generic-`Exception` branches log and leave the gate pending — no `degraded_reason`, no source mark, no ceiling. A DETERMINISTIC gate failure (prose-not-JSON picker answer) is therefore re-requested forever, invisible in status/digest/Studio (the reducer stages' `_quarantine` terminal path does NOT reach the responder gate path). Distinct from an 'unlogged swallow' (this LOGS) — the taxonomy blind spot was conflating logged with surfaced. Parked `src_90d3c565022f` at `moments_requested`. Fixed by W1–W3; guarded by `test_responder.py` (W5b) + `test_llm.py` (W5a/W5c/W5d). See MOL-221 (parent) / MOL-254 (this entry).

## C7 — Metrics, reconcile & learning

- `learn_doctor.py` `load_verdict` — **REMOVED** (no longer in `src/`); `_persist_verdict` still writes the sidecar for M4.
- `timing_bias.py` `timing_prior_hour` — **REMOVED** (no longer in `src/`); live path is `timing_bias_hour_for` → `crosspost._mint_surface_post`.
- `variant_amplify.py::apply_variant_amplify`, `p4_dim_bias.py::apply_p4_dim_bias`, `moment_hook_learning.py::proven_hook_styles` — broad outer-guard excepts in every bias actuator; all deliberately broad ("fail-safe, not fail-silent"), all log before swallowing.
- `meta_graph.py` `_read_queries` (since removed) — `except (OSError, JSONDecodeError, ValueError, TypeError): return None` with **no logging**, unlike sibling `insights_blocked_signal` which does log. A corrupt hashtag-budget file is undetectable from the log stream (fail-closed direction is safe, but silent).
- No bias-scope violations found; no TODO/FIXME/XXX anywhere in the cluster.

## C8 — Ops, CLI & daemon

- `timeutil.py` `is_past_due` — **REMOVED** (no longer in `src/`); live sibling is `is_due_or_past`.
- `timeutil.py::to_local_display`, `timeutil.py::to_local_input` `to_local_display`/`to_local_input` — flagged zero-caller; likely Jinja-filter registration blind spots (not verified dead).
- `cli_parser.py::_http_url` — flagged zero-caller; registered as an argparse `type=` callback, confirmed NOT dead.
- `audit.py::write_audit` — entire body wrapped in a top-level `except Exception: pass`, the broadest swallow in the cluster, but explicitly contracted: "the action must complete even if the audit write fails (audit is observability, never a blocker)."
- `audit.py::read_audit_tail` — same "never raises" contract.
- `cutover.py` `_load_state` (since removed) — "corrupt scratch file → start clean, never crash."
- `daemon.py::installed_interval` — "a corrupt plist must never crash `daemon status`."
- `doctor.py::doctor_report` — **the one place in `doctor.py` where a real config error could silently under-report a genuinely half-live/broken state**, since the fallback is "everything's fine" (`half_live = False`) rather than "flag it." Noted as low risk since the accounts-validity check above would likely already have caught the underlying corruption.
- No TODO/FIXME/XXX anywhere. No bare `except:` anywhere. No HIGH-severity live/destructive CLI verb found without a confirmation gate (`cutover post` is triple-gated; `gc` refuses `--keep-days < 1`).

## C9 — Studio backend (Flask app layer)

- `app_routes_live.py::register_live_routes` route `do_wipe_confirm` — **no server-side check that `do_wipe_preview` ran first**; "preview before confirm" is enforced only by the template hiding the confirm form, not by the server. Does not bypass the typed-word/snapshot/restorability code gates, but means "operator sees preview before confirming" is a UI convention, not a server-enforced invariant.
- `golive.py::discover_channels` — an unsupported platform is silently downgraded to a note rather than surfaced as an error. Documented fail-soft, produces a silently-smaller `channels` list with only a best-effort textual note as the trail.
- `preview_media.py::preview_media_path` — **two bare `except Exception: pass` blocks with zero logging** in the WYSIWYG preview resolution ladder — the one place in the cluster where an exception is swallowed with zero logging at all. Low severity (read-only), but a silently-failing `render_account_file` call here means Review could keep showing a stale/wrong preview with no trail to debug why.
- `studio/app_request.py::_account_arg` — `except Exception: pass` around handle resolution. Intentional/low-risk, but same unlogged-swallow pattern as `preview_media.py` — this cluster logs its swallows in the mutation layer but not consistently in the read-helper layer.
- `golive.py::go_live` — CLAUDE.md's claim that `FANOPS_POSTER=postiz` is set through the Go-Live path is stale relative to current code (`go_live` explicitly never writes `FANOPS_POSTER`, per its own comment "D12: go_live NEVER writes FANOPS_POSTER"). The real live-routing setter is `set_account_backend`. Documentation/reality drift, not a code defect — the underlying safety property still holds under the current per-channel design.
- No TODO/FIXME found. No dead/unreachable functions found — every public function in this cluster has at least one route caller.

## C10 — Studio views

- `views.run_next_step` and `views.metrics_stale_hint` — zero-caller flags; likely template-only, not separately confirmed. `views.zero_post_clips` is wired: `app_routes_home.index` passes `zero_post_clips=views.zero_post_clips(cfg)` to `render_template` for `home.html`.
- `views_common.py::accounts_in`, `views_common.py::term_def` — zero-caller flags; `term_def` explicitly documented as a Jinja-macro-only consumer.
- `studio/views_posted.py::operator_error`, `studio/views_posted.py::bar_pct` — zero-caller flags; plausibly template-only (`bar_pct` almost certainly is), `operator_error` possibly superseded by `failure_label`.
- `views_review.py` `provenance_chips`, `group_review_by_batch` — zero-caller AST flags; both are live Jinja consumers (`app.jinja_env.globals` / `.filters`). `group_review_by_account_surface` — **REMOVED** (no longer in `src/`).
- `call_graph.json` lists `fanops.compose._moviepy_render` as a caller of `views_review._card` — almost certainly a name-collision false positive (no plausible reason `compose.py` would call a Studio Review-card builder).
- **`views.py:build_system_strip`** — runs on every page load; 4 of its 5 internal try/except blocks are silent (no `get_logger` call): `pipeline_status` failure → `blocked=0`; posts-scan failure → `failed=0`; `insights_blocked` failure → `False`; `half_live` computation failure → `False,""`. Sibling read-models earlier in the same file (`asset_catalog`, `golive_accounts`, `home_status`) all log on failure. **The one real legibility gap in C10** — a persistent bug in any of the 5 sub-computations would degrade the nav strip's warning badges invisibly, with no log breadcrumb. (The 5th, `postiz_down`, is silent too but is an acceptable double-guard since `postiz_health_for_banner` is already internally fail-open.)
- `studio/views_home.py::review_handoff`, `studio/views_home.py::account_work_counts` — undocumented-as-logged `except Exception: pass`, each with a sensible partial-result fallback.
- ~~`views_posted.py` `lineage_stats` in-place mutation~~ — **CLOSED (MOL-70 parity).** `lineage_stats` and `account_median_deltas` now return new annotated lists via `dataclasses.replace`; fail-open paths log via `logger.warning` and return the input rows unchanged.

## Summary counts

Counts reflect the post-validation corrections (5 functions moved from "dead" to "false positive"
after an alias-and-lazy-import sweep — see the note below the table).

| Category | Count |
|---|---|
| Confirmed dead code (real, re-verified by source sweep) | 10 |
| Confirmed false-positive dead-code flags (dispatch-table / default-param / Jinja-filter / **aliased-or-lazy-import** blind spots) | 16 |
| Plausible-but-unconfirmed (likely template-only) | 10 |
| Unlogged silent exception swallows | 9 |
| Real logic/wiring bugs | 0 (`app_routes_home.index` passes `views.zero_post_clips(cfg)`) |
| Documentation staleness items | 1 (Go-Live `FANOPS_POSTER` claim in CLAUDE.md) |
| Design notes flagged for visibility (not bugs) | 3 (hashtag cap-window floor logic, `_JITTER_MAX` comment-only invariant, `_postiz_permalink` two-phase-commit dependency) |
| Safety-critical invariants checked | 10 — **"all HOLD" as of 2026-07-11; SUPERSEDED** — wipe-confirmation did *not* hold (RC-4/RC-5 restore race, fixed #653/#654). See the correction above; current verdict lives in `tools/arch` + `INVARIANT_AUDIT.md` |

**C1 re-verification deltas (2026-07-14), not yet propagated into the whole-doc totals above (C2–C10 unverified):** the "Unlogged silent exception swallows: 9" total counted `ledger_wipe.py::snapshot_is_restorable` — it now logs (`ledger_wipe.py::snapshot_is_restorable`), but via **stdlib `logging`, not the surfaced `get_logger`/`run.log` stream**, so by this file's own `logging ≠ surfacing` axis it is not truly "0" — reclassify as **logged-but-mis-surfaced**, not resolved. The "dead code" and "documentation staleness" rows each counted a C1 entry that is now false/fixed (`RenderState.queued/published/analyzed` are live at `studio/views_schedule.py::_SHIPPABLE_RENDER`; `ledger.py` docstring is accurate). Treat the table as a 2026-07-11 snapshot; only C1 has been re-verified.

**Cross-cluster fix-QUALITY spot-check (2026-07-14) — separate from staleness: does a "now logs" fix log the LEAST-DEFECTIVE way?** Four previously-flagged silent sites were re-read against a 3-part bar (surfaced channel? catch only the real failure? level alerting sees?). Result is uneven, and inversely to risk: **`build_system_strip` (C10 `views.py::build_system_strip`) — well-fixed** (all 5 sub-reads log via `get_logger`, documented MOL-123). **`meta_graph._read_queries` (C7, since removed) — best** (surfaced + NARROW catch `(OSError, JSONDecodeError, ValueError, TypeError)`). **`persona_directives.persona_facts` — the catch is gone** (returns `persona_terms`, does not catch). **`ledger_wipe.snapshot_is_restorable` (C1, `ledger_wipe.py::snapshot_is_restorable`) — WEAKEST, on the most dangerous path** (stdlib not surfaced; bare `except Exception`; `warning` on a wipe-guard). The pattern: cosmetic paths got the cleanest fixes, the destructive-wipe path got the sloppiest. C2/C3/C5/C6/C8/C9 fix-quality NOT yet audited.

**Validation correction (2026-07-03):** the deterministic call graph is name-based and cannot
resolve aliased imports (`from x import f as _y` then `_y(...)`) or lazy in-function imports. The
first-pass trace trusted `called_by=[]` for these cases and wrongly labeled 5 LIVE functions as
genuinely dead: `persist_post_shrink` (lazy import at `studio/actions_publish.py::publish_now`) and `set_backend` /
`ensure_channel` / `set_status` / `set_ig_user_id` (aliased `_accounts_*` imports in
`studio/golive.py`). All are corrected above. The remaining 10 dead-code entries were re-verified
by grepping for both the bare name and every `<name> as <alias>` binding across the tree.
