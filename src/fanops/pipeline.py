"""The stage DAG, extracted from the CLI (FIX F03/F91). advance() runs the deterministic
chain as far as it can and PAUSES at each agent gate (moments, captions). EVERY per-unit stage
call is wrapped so one bad source/moment/clip goes to `error` and is skipped — it never wedges
the whole pass (FIX F03). Returns counts + awaiting{moments,captions}."""
from __future__ import annotations
import copy
import hashlib
import json
from functools import partial
from pathlib import Path
from typing import Optional, TypedDict
from datetime import datetime, timezone
from fanops.config import Config
from fanops.errors import AuthError, StageBusyError
from fanops.ledger import Ledger
from fanops.models import (SourceState, MomentState, ClipState, PostState, Fmt, PLATFORM_ASPECT, on_screen_hook)
from fanops.accounts import Accounts
from fanops.ingest import stage_inbox_candidates, ingest_staged, _archive_staged
from fanops.transcribe_engine import transcribe_source, adopt_transcript_keep_state
from fanops.signals import detect_signals
from fanops.moments import request_moments, ingest_moments, request_moment_hooks, ingest_moment_hooks, source_needs_hook_pass
from fanops.hookscore import log_hook_quality
from fanops.router import route_moments
from fanops.stitch_render import (mine_suggestions, render_approved_stitches,
                                  approved_disabled_count)
from fanops.intro_match import request_intro_match, ingest_intro_match
from fanops.clip import _source_on_disk, render_aspects_for, render_moment
from fanops.caption import request_captions, ingest_captions, caption_request_stale
from fanops.caption_compose import _source_lock_completed, _source_lock_tags, _tags_off_lock, hook_hold
from fanops.controlio import write_json_atomic
from fanops.ids import child_id
from fanops.crosspost import crosspost_clips, owner_caption_surfaces
from fanops.post.run import publish_due
from fanops.reconcile import reconcile_due
from fanops.digest import write_digest
from fanops.log import get_logger
from fanops.agentstep import pending
from fanops.responder import _SCHEMA as _RESPONDER_SCHEMA   # the answerable-gate registry; GATE_KINDS derives from it
from fanops.timeutil import _aware_utc
from fanops import overlay, produce
from fanops.pipeline_run import note_stage
from fanops.reframe_apply import MigrationLockHeld
from fanops.source_tags_shortlist import shortlist_source_tags
from fanops.source_tags_walk import lock_ready_sources

def _aspects_for(accts: Accounts) -> set[Fmt]:
    return {PLATFORM_ASPECT.get(s.platform, Fmt.r9x16) for s in accts.surfaces()} or {Fmt.r9x16}

def _enabled_strategies(cfg: Config) -> set[str]:
    """The structural-hook formats turned ON this pass — the per-format gate the producers + render honor
    (a disabled format produces/renders nothing; its approved plans freeze). Empty set -> the whole block
    is skipped and behavior is byte-identical to pre-structural-hooks."""
    return {k for k, on in (("impact_cut", cfg.impact_cut), ("intro_tease", cfg.intro_tease)) if on}

def _parse(ts):
    # Parse an ISO-8601 scheduled_time into aware UTC, or None if absent/unparseable — never raises.
    return _aware_utc(ts)

# MOL-121: stage-aware recovery. `retry-source` used to blanket-reset an errored source to `catalogued`
# + force a re-transcribe — throwing away a proven transcript to redo a stage that never failed (the
# 13GB source died at SIGNALS, not transcription). resume_source is the SINGLE owner of the recovery
# transition, called by the CLI verb and the Studio Resume button (MOL-123) so there's no parallel
# implementation. AUTO keys on the actual transcript, not the meta flag: a real transcript (non-empty
# list) resumes at `transcribed` (re-enters at signals, transcript + flag preserved); anything else
# (None, [], or an explicit from_stage='catalogued') is the legacy full retry. Refuses a healthy source
# (only error / moments_empty are recoverable) so an in-flight source is never silently rewound.
# MOL-471: `--force --from-stage catalogued` is the explicit operator gate for a T0 reset on terminal
# sources (moments_decided, retired, …) — purge disk caches, discard gates, reconcile moments away.
_RESUMABLE = (SourceState.error, SourceState.moments_empty)
_FORCE_RESUMABLE = (SourceState.moments_decided, SourceState.retired, SourceState.picks_decided,
                    SourceState.moments_requested, SourceState.signalled, SourceState.transcribed,
                    SourceState.catalogued)
def _force_reset_to_catalogued(led: Ledger, cfg: Config, source_id: str, s) -> None:
    from fanops.agentstep import discard_gates_for
    from fanops.transcribe_engine import purge_source_artifacts
    clip_ids = [c.id for c in led.clips.values()
                if (mom := led.moments.get(c.parent_id)) and mom.parent_id == source_id]
    # MOL-814: preserve_vocals is stamped by transcribe at the failure site — never reconstructed
    # from Source.error_reason prose (the old "whisper timed out" / "whisper produced no json" substrings).
    preserve_vocals = bool(s.meta.get("preserve_vocals_on_retry"))
    purge_source_artifacts(cfg, source_id, s.source_path, clip_ids=clip_ids, preserve_vocals=preserve_vocals)
    discard_gates_for(cfg, "moments", source_id)
    discard_gates_for(cfg, "moment_hooks", f"{source_id}.")
    led.reconcile_moments(source_id, {})
    s.transcript = None; s.language = None
    s.meta["transcribed"] = False
    s.meta.pop("vocals_isolated", None)
    s.meta.pop("preserve_vocals_on_retry", None)
    led.set_source_state(source_id, SourceState.catalogued, error_reason=None)
def resume_source(led: Ledger, source_id: str, *, from_stage: str = "auto", force: bool = False,
                  cfg: Config | None = None) -> bool:
    """Transition an errored/empty source back into the pipeline. Returns True iff a transition was
    applied. Caller owns the ledger transaction. `from_stage`: 'auto' (default) preserves a good
    transcript; 'catalogued' forces a full re-transcribe and drops the transcript sidecar so the
    next pass cannot adopt it; 'transcribed' forces resume-at-signals.
    `force` + `from_stage='catalogued'` is the T0 reset recipe (purge caches, discard gates, rewind)."""
    s = led.sources.get(source_id)
    if s is None:
        return False
    if force and from_stage == "catalogued":
        if cfg is None or s.state not in _FORCE_RESUMABLE + _RESUMABLE:
            return False
        _force_reset_to_catalogued(led, cfg, source_id, s)
        return True
    if s.state not in _RESUMABLE:
        return False
    has_transcript = bool(s.transcript)                     # None or [] -> nothing to preserve
    resume_at_signals = from_stage == "transcribed" or (from_stage == "auto" and has_transcript)
    if resume_at_signals:
        # re-enter at signals; keep transcript + meta.transcribed
        led.set_source_state(source_id, SourceState.transcribed, error_reason=None)
    else:
        s.meta["transcribed"] = False
        # Clearing the flag is not a re-transcribe: transcribe_source adopts {stem}.json when it exists.
        if from_stage == "catalogued" and cfg is not None and s.source_path:
            sidecar = cfg.agent_io / "transcripts" / f"{Path(s.source_path).stem}.json"
            try:
                sidecar.unlink()
            except FileNotFoundError:
                pass
        led.set_source_state(source_id, SourceState.catalogued, error_reason=None)  # full retry: re-transcribe from the top
    return True

def reconcile_source_progress(led: Ledger, cfg: Config, log) -> Ledger:
    """At advance txn entry: adopt warm artifacts + auto-resume transient error/moments_empty sources."""
    from fanops.artifacts import adopt_warm_artifacts, infer_resume_stage, is_transient_error
    for sid, s in list(led.sources.items()):
        if s.origin_kind == "third_party":
            continue
        was_resumable = s.state in _RESUMABLE
        err_reason = s.error_reason
        led = adopt_warm_artifacts(led, cfg, sid)
        if not was_resumable:
            continue
        s = led.sources[sid]
        if s.state is SourceState.error and not is_transient_error(err_reason):
            continue
        stage = infer_resume_stage(cfg, led, sid)
        if stage:
            led.set_source_state(sid, SourceState(stage), error_reason=None)
            log("pipeline", sid, "auto_resume", resume_at=stage)
        elif resume_source(led, sid):
            log("pipeline", sid, "auto_resume", resume_at=led.sources[sid].state.value)
    return led

def promote_source(led: Ledger, source_id: str) -> bool:
    """Promote a discovered orphan to catalogued (starts the normal pipeline). Returns True iff applied."""
    s = led.sources.get(source_id)
    if s is None or s.state is not SourceState.discovered:
        return False
    led.set_source_state(source_id, SourceState.catalogued)
    return True

# M3 — _prewarm + _prewarm_sequential + _prewarm_concurrent + _produce_source + the
# in-pipeline SourceResult dataclass are deleted. Their replacement is fanops.produce.run_all,
# imported at the top — one entry point, one module owning lock-free side-effect-only artifact
# warming. The reducer (_stage_source_to_moments etc., below) keeps its existing shape: it
# re-runs the slow stages in-lock and they ADOPT-OR-DEFER on the now-warm artifacts (M1 +
# transcript JSON via in_lock=True, M2 + detect sidecar via in_lock=True, render fingerprint).
# A cold cache DEFERS (one tick of latency) rather than shelling whisper/ffmpeg under the flock;
# the lock-free producer pass warms it, the next reduce adopts.

def _quarantine(led: Ledger, eid, error_state, stage, exc, log) -> None:
    """The per-unit failure stamp shared by the source/moment/clip stage loops (FIX F03): flip the entity
    to its error state, record the typed reason, and log — so one bad unit is skipped, never wedging the
    whole pass. Routes through Ledger.set_*_state (MOL-779) so a future frozen model cannot raise INSIDE
    this except handler and wedge the whole pass — the precise failure F03 added quarantine to prevent."""
    reason = f"{type(exc).__name__}: {exc}"
    if isinstance(error_state, SourceState):
        led.set_source_state(eid, error_state, error_reason=reason)
    elif isinstance(error_state, MomentState):
        led.set_moment_state(eid, error_state, error_reason=reason)
    else:
        led.set_clip_state(eid, error_state, error_reason=reason)
    log(stage, eid, "error", err=str(exc)[:120])


def _adopt_produce_errors(led: Ledger, results) -> None:
    """Stamp producer-reported failures onto catalogued sources. Producers mutate a throwaway
    ledger; without this, a whisper miss stays catalogued forever. Mock-safe: ignore a non-sequence
    (patched `run_all` returning MagicMock)."""
    if not isinstance(results, (list, tuple)):
        return
    for row in results:
        sid = getattr(row, "source_id", None)
        reason = getattr(row, "error_reason", None)
        if not sid or not reason:
            continue
        s = led.sources.get(sid)
        if s is None or s.state is not SourceState.catalogued:
            continue
        led.set_source_state(sid, SourceState.error, error_reason=str(reason)[:300])


def _stage_source_to_moments(led: Ledger, cfg: Config, accts: Accounts, log) -> Ledger:
    """transcribe -> signals -> request moments, per source, each quarantined. A third-party asset is
    INERT to clip-production (M1)."""
    for s in list(led.sources.values()):
        if s.origin_kind == "third_party": continue   # M1: third-party assets are INERT to clip-production
        try:
            if s.state is SourceState.catalogued:
                led = transcribe_source(led, cfg, s.id, in_lock=True)   # H10: adopt-or-defer; never shell whisper under the flock
            if led.sources[s.id].state is SourceState.transcribed:
                led = detect_signals(led, cfg, s.id, in_lock=True)   # MOL-122: adopt-or-defer; never shell slow ffmpeg under the flock
            if led.sources[s.id].state is SourceState.signalled:
                led = request_moments(led, cfg, s.id, accounts=accts)   # P4(c): proven-hook STYLE block
        except Exception as e:
            _quarantine(led, s.id, SourceState.error, "source", e, log)
    return led


def _stage_ingest_moments(led: Ledger, cfg: Config, log) -> Ledger:
    """Ingest each source's DECIDED moments (moments_requested -> moments_decided), per-source quarantine."""
    for s in list(led.sources.values()):
        if s.state is SourceState.moments_requested:
            try:
                led = ingest_moments(led, cfg, s.id)
            except Exception as e:
                _quarantine(led, s.id, SourceState.error, "moments", e, log)
    return led


def _stage_moment_hooks(led: Ledger, cfg: Config, accts: Accounts, log) -> Ledger:
    """M1b PASS 2 (frame-seeing hook): for each source that still owes a hook (picks_decided, or
    decided moments left hookless by the old no-speech skip), open a per-pick moment_hooks gate
    (request, write-once) seeing THAT window's frames, then ingest any landed hooks (promote
    picked->decided; source->moments_decided once every pick's hook lands). Per-source quarantine,
    mirroring the pick gate. The responder answers between passes — the SAME multi-gate
    convergence as moments->captions (one extra cycle)."""
    for s in list(led.sources.values()):
        if source_needs_hook_pass(led, cfg, s.id):
            try:
                adopt_transcript_keep_state(led, cfg, s.id)   # pick up a produce-forced isolate+ASR retry
                led = request_moment_hooks(led, cfg, s.id, accounts=accts)   # personas + learned hook styles ride here
                led = ingest_moment_hooks(led, cfg, s.id, accounts=accts)   # AGENT-5: intersect author-echoed handle keys with real accounts
            except Exception as e:
                _quarantine(led, s.id, SourceState.error, "moment_hooks", e, log)
    return led


HOOK_RERENDER_NAME = "hook_rerender.json"   # {clip id: inputs digest of its last self-heal that did not heal}


def _hook_rerender_inputs(cfg: Config, src, hook: str) -> str:
    """What decides whether a re-render burns `hook`: the source bytes, the text-filter probe, the hook text
    and the font. A self-heal is tried once per value of this digest."""
    raw = json.dumps([src.sha256, overlay.ffmpeg_has_textfilter(), hook, cfg.subtitle_font])
    return hashlib.sha256(raw.encode()).hexdigest()


def _hook_rerenders(cfg: Config, log) -> dict:
    """The self-heals that did not heal, {clip id: inputs digest}. A file that will not parse reads as none
    (each clip gets one more attempt, then the file is rewritten) and says so in run.log."""
    path = cfg.control / HOOK_RERENDER_NAME
    try:
        raw = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError) as exc:
        log("clip", "-", "hook_rerender_unreadable", level="warning", err=str(exc)[:120])
        return {}
    return raw if isinstance(raw, dict) else {}


def _heal_hookless_clips(led: Ledger, cfg: Config, log) -> Ledger:
    """Re-render ONE clipped moment per tick whose live bare clip lacks the hook its renderer meant to burn
    (`hook_burn_failed`, `on_screen_hook`), so the posts `send_hold` holds can release. Only while the source
    file is on disk and ffmpeg can burn text; otherwise nothing runs and nothing is logged. One encode per
    tick, because it runs under the ledger lock: the clip whose earliest unsent post is due soonest, ties by
    clip id. A hooked render keeps the old row's captions, holds and state (not its upload cache: the file
    changed). Every other outcome is an attempt for these inputs: it keeps the old row (the old file is still
    at its path) and is not tried again until one of `_hook_rerender_inputs` changes. That covers a render
    that comes back without the hook, a failed render, and any raise except the two refusals made before
    ffmpeg starts: `MigrationLockHeld` (`_refuse_if_migrating`) and `StageBusyError` (the render stage
    lock). Those two record nothing, and the clip is tried again next tick."""
    due = []
    for c in led.clips.values():
        if not c.hook_burn_failed or c.state in (ClipState.retired, ClipState.error):
            continue
        m = led.moments.get(c.parent_id)
        if m is None or m.state is not MomentState.clipped or c.id != child_id("clip", m.id, c.aspect.value):
            continue                                   # render_moment re-renders the moment's bare clip only
        hook, src = on_screen_hook(m.hook), led.sources.get(m.parent_id)
        if hook and _source_on_disk(src):
            due.append((c, src, hook))
    if not due or not overlay.ffmpeg_has_textfilter():
        return led
    tried = _hook_rerenders(cfg, log)
    todo = [(c, inputs) for c, src, hook in due
            if tried.get(c.id) != (inputs := _hook_rerender_inputs(cfg, src, hook))]
    if not todo:
        return led                                     # every candidate already came back without the hook
    soonest: dict[str, str] = {}
    for p in led.posts.values():
        if p.state in (PostState.awaiting_approval, PostState.queued):
            soonest[p.parent_id] = min(soonest.get(p.parent_id, "~"), p.scheduled_time or "~")
    c, inputs = min(todo, key=lambda t: (soonest.get(t[0].id, "~"), t[0].id))
    before = dict(tried)
    try:
        led, rc = render_moment(led, cfg, c.parent_id, aspect=c.aspect)
    except (MigrationLockHeld, StageBusyError) as exc:   # refused before ffmpeg starts: next tick tries again
        led.clips[c.id] = c
        log("clip", c.id, "hook_rerender_deferred", level="warning", err=type(exc).__name__)
        return led
    except Exception as exc:                           # may follow the encode, so it counts as the attempt
        rc = None
        log("clip", c.id, "hook_rerender_failed", level="error", err=f"{type(exc).__name__}: {str(exc)[:120]}")
    if rc is not None and rc.state is not ClipState.error and not rc.hook_burn_failed:
        led.clips[c.id] = rc.model_copy(update={"meta_captions": copy.deepcopy(c.meta_captions), "held": c.held,
                                                "held_reason": c.held_reason, "tagged_artist": c.tagged_artist})
        led.set_clip_state(c.id, c.state)
        tried.pop(c.id, None)
        log("clip", c.id, "hook_rerendered")
    else:
        led.clips[c.id] = c                            # the old file is still at its path, and so is its row
        tried[c.id] = inputs
        if rc is not None:
            log("clip", c.id, "hook_rerender_failed", level="warning",
                err=rc.error_reason or "rendered without its hook")
    if tried != before:
        write_json_atomic(cfg.control / HOOK_RERENDER_NAME, tried)
    return led


def _stage_render_and_caption(led: Ledger, cfg: Config, accts: Accounts, aspects: set[Fmt], log) -> Ledger:
    """For each DECIDED moment: render its aspects, then request captions for each rendered clip, scoped to
    the owner's affinity-admitted surfaces (P10). A failed-aspect clip (ClipState.error) is NOT laundered into
    a phantom captioned post with a dangling mp4, and a render without the hook it was meant to burn
    (`hook_hold`) is never captioned, so it mints no posts. Per-moment quarantine. A moment whose source file
    is not on disk (`_source_on_disk`) is not rendered at all, so ffmpeg never spawns for it: one warning per
    source per tick says how many moments wait, and they stay `decided`, so a restored file renders on the
    next tick. Then the clipped moments whose clip lacks its hook re-render (`_heal_hookless_clips`)."""
    waiting: dict[str, int] = {}
    for m in list(led.moments.values()):
        if m.state is MomentState.decided:
            src = led.sources.get(m.parent_id)
            if src is not None and not _source_on_disk(src):
                waiting[src.id] = waiting.get(src.id, 0) + 1
                continue
            try:
                led, clips = render_aspects_for(led, cfg, m.id, aspects=aspects)
                for clip in clips:
                    if clip.state is not ClipState.rendered: continue   # a failed-aspect clip (ClipState.error) must not be laundered into a phantom captioned post with a dangling mp4
                    if hook_hold(led, clip) is not None: continue        # rendered without its hook: never captioned
                    # P10: scope the caption request to the moment OWNER's surfaces (affinity_admits — the SAME
                    # gate crosspost enforces). Casting OFF / an uncast moment -> all surfaces (byte-identical).
                    # Within a decision cycle this is a SUPERSET of the crosspost survivors (which narrow further
                    # by batch target), so every minted post has a caption; a post-captioning RE-DECISION swap is
                    # caught by crosspost's cap-is-None skip. Crosspost stays the SOLE casting-intent gate.
                    led = request_captions(led, cfg, clip.id,
                                           owner_caption_surfaces(cfg, m, accts),
                                           accounts=accts)
            except Exception as e:
                _quarantine(led, m.id, MomentState.error, "clip", e, log)
    for sid, n in sorted(waiting.items()):
        log("clip", sid, "render_skipped", level="warning", reason="source_missing", moments=n)
    return _heal_hookless_clips(led, cfg, log)


def _stage_structural_hooks(led: Ledger, cfg: Config, log) -> Ledger:
    """M4/M5/M6 structural-hooks: after the bare clips render, run the per-format producers + render the
    operator-approved plans. intro_tease first OPENS its LLM-vision matcher gate (request) + applies any
    landed pairings (ingest) so mine_suggestions can pair them. Ledger-only mutation here (safe in-lock);
    the heavy approved-plan RENDER is lock-free in the prewarm pass. Per-format opt-in + fail-open. Both
    formats OFF -> byte-identical to pre-structural-hooks. A forward-only kill-switch logs (never silently
    freezes) any approved plan of a now-disabled format."""
    strategies = _enabled_strategies(cfg)
    if strategies:
        try:
            if cfg.intro_tease:                          # M6: the matcher gate (fail-open; no answer -> no plan)
                led = request_intro_match(led, cfg)
                led = ingest_intro_match(led, cfg)
            led = mine_suggestions(led, cfg, log, strategies=strategies)   # ranked, top-N-capped, multi-strategy
            led = render_approved_stitches(led, cfg, strategies=strategies)  # adopts prewarmed mp4s
        except Exception as e:
            get_logger(cfg)("structural_hooks", "-", "error", err=str(e)[:120])
    n = approved_disabled_count(led, enabled=strategies)
    if n:
        log("structural_hooks", "-", "warn",
            err=f"{n} approved plans for disabled formats (feature OFF) — will render when re-enabled")
    return led


def _stage_refresh_caption_requests(led: Ledger, cfg: Config, accts: Accounts, log) -> Ledger:
    """Re-open caption gates whose on-disk request is missing/stale OR whose clip is missing captions
    for casting-admitted surfaces (a TikTok-only ingest that already advanced to queued/captioned).
    Runs BEFORE ingest so incomplete caption coverage never silently blocks IG crosspost."""
    for c in list(led.clips.values()):
        if c.state not in (ClipState.rendered, ClipState.captions_requested, ClipState.captioned, ClipState.queued):
            continue
        m = led.moments.get(c.parent_id)
        if m is None or m.state not in (MomentState.decided, MomentState.clipped):
            continue
        if hook_hold(led, c) is not None:
            continue                                   # rendered without its hook: never captioned
        want = owner_caption_surfaces(cfg, m, accts)
        need = {f"{a}/{p.value}" for a, p in want}
        have = set(c.meta_captions or {})
        if not need:
            continue
        if c.state is ClipState.captions_requested and not caption_request_stale(cfg, c.id, want):
            continue
        src = led.sources.get(m.parent_id)
        off_lock = _source_lock_completed(cfg, src) and any(
            _tags_off_lock(cfg, src, (c.meta_captions or {}).get(s, {}).get("hashtags") or [])
            for s in need if isinstance((c.meta_captions or {}).get(s), dict)
        )
        lock_now = _source_lock_tags(cfg, src) if _source_lock_completed(cfg, src) else []
        stored_empty = True
        for s in need:
            rec = (c.meta_captions or {}).get(s)
            tags = rec.get("hashtags") if isinstance(rec, dict) else None
            if tags:
                stored_empty = False
                break
        if c.state in (ClipState.captioned, ClipState.queued) and need <= have and not off_lock:
            if not (lock_now and stored_empty):
                continue
        # else fall through to request_captions
        try:
            led = request_captions(led, cfg, c.id, want, accounts=accts)
            log("captions", c.id, "request_refreshed", surfaces=len(want), missing=len(need - have))
        except Exception as e:
            get_logger(cfg)("captions", c.id, "refresh_failed", err=str(e)[:120])
    return led


def _stage_ingest_captions(led: Ledger, cfg: Config, log) -> Ledger:
    """Ingest each captions_requested clip's landed captions (captions_requested -> captioned), per-clip
    quarantine."""
    for c in list(led.clips.values()):
        if c.state is ClipState.captions_requested:
            try:
                led = ingest_captions(led, cfg, c.id)
            except Exception as e:
                _quarantine(led, c.id, ClipState.error, "caption", e, log)
    return led


def _stage_crosspost(led: Ledger, cfg: Config, accts: Accounts, base_time: str, log) -> Ledger:
    """AUDIT M2: the volatile crosspost stage runs inside the transaction, wrapped so a raise does NOT
    abandon the whole pass's in-memory progress before the exit-save. The ONE exception we deliberately let
    escape is a FATAL AuthError (F52): a bad key fails every post, so halting + rolling back the pass is
    intended (handled by the CLI run guard). crosspost has no direct backend call today, but if one is ever added
    a bad key must halt, not be logged-and-continued."""
    try:
        return crosspost_clips(led, cfg, accts, base_time=base_time)
    except AuthError:
        raise
    except Exception as e:
        get_logger(cfg)("crosspost", "-", "error", err=str(e)[:120])
        return led


def _reconcile_safe(cfg: Config, log) -> None:
    """Reconcile stranded / in-flight posts AFTER the main txn commits (AUDIT H4 + M1 reconcile-out-of-lock).
    Runs AFTER publish in advance() so a post shipped this tick can land its permalink in the SAME pass
    (not only on the next daemon tick). reconcile_due pre-polls each backend status with NO lock held,
    then applies the cached results in its OWN tight transaction (N status GETs never hold the ledger
    flock). Gated on is_live_backend (per-channel readiness); resolves each post's provider via
    effective_provider and skips dryrun/provider-less posts. A FATAL AuthError halts (symmetry with
    publish); any other hiccup must not wedge the pass. `fanops resolve` stays the manual escape hatch."""
    if cfg.is_live_backend:
        try:
            reconcile_due(cfg)
        except AuthError:
            raise                                        # bad key: every poll fails -> halt
        except Exception as e:                           # status API hiccup must not wedge the pass
            get_logger(cfg)("reconcile", "-", "error", err=str(e)[:120])


def _publish_safe(cfg: Config, log) -> bool:
    """publish-out-of-lock: publishing runs AFTER the main transaction COMMITS — its network I/O (media
    upload + poster.publish) must NOT hold the ledger flock (it would starve a concurrent Studio/daemon
    writer up to the 30s lock timeout). publish_due owns its locking: per-post claim->network->finalize,
    network lock-free. publish cutoff = real now (base_time anchors the crosspost SCHEDULE; publishing uses
    actual now). A FATAL AuthError halts the run (F52). Returns True when the operator pause held the
    publish (publish_due sent nothing), so the summary can say so."""
    try:
        return publish_due(cfg, now=None).get("paused", False)
    except AuthError:
        raise                                            # F52: halt the run on a bad key
    except Exception as e:
        get_logger(cfg)("publish", "-", "error", err=str(e)[:120])
        return False


# WS2 (audit x-f2/xc-3): the ONE canonical list of agent-gate kinds. Every surface that enumerates gates —
# the awaiting summary, the convergence check, the LOUD blocked-note, the run.log breadcrumb, `fanops status` —
# derives from THIS so a future gate cannot be silently omitted from any of them (the historic bug was a gate
# added to the awaiting dict but never to the operator-facing surfaces). Order = pipeline order.
# gate-kinds-drift-risk (high): GATE_KINDS itself was the LAST hand-copy — a new gate added to responder._SCHEMA
# (the answerable-gate registry) but forgotten here would be silently starved (pending_gate_count / convergence
# iterate GATE_KINDS). Derive it FROM _SCHEMA so the two are ONE source and cannot drift. dict insertion order ==
# pipeline order (_SCHEMA is declared in pipeline order), so this is byte-identical to the old literal today.
GATE_KINDS = tuple(_RESPONDER_SCHEMA)


def pending_gate_count(cfg: Config) -> int:
    """How many agent gates are awaiting a responder answer RIGHT NOW — the need-aware signal for smart
    driving: the responder (claude) has work iff this is > 0, so a run/tick with 0 pending spends ZERO
    claude. Reuses the EXACT predicate the run loop + RunSummary.awaiting use ({pending(kind) for kind in
    GATE_KINDS}, pipeline.py 'awaiting') — NOT a parallel copy — so "is there AI work?" can never drift
    from what the loop actually acts on (the council Critic's non-negotiable: a cheaper reimplementation
    would eventually say 'idle' while a gate silently starves)."""
    return sum(len(pending(cfg, kind=k)) for k in GATE_KINDS)


class AwaitingCounts(TypedDict):
    """The per-kind count of agent gates still awaiting a responder answer (the run loop converges only
    when all are 0). Keys mirror GATE_KINDS / responder._SCHEMA / agentstep.pending kinds."""
    moments: int
    moment_hooks: int
    captions: int


# MOL-444: explicit opt-out for PostState members omitted from RunSummary post-state tallies. Empty =
# count all 11 — every lifecycle state is visible in the advance() heartbeat (retired/rejected included;
# they are low-volume but actionable and not noise at operator scale).
_DIGEST_EXCLUDED_STATES: frozenset[PostState] = frozenset()
# RunSummary keys that are NOT per-PostState counts (entity totals, deltas, derived splits, gates).
_RUNSUMMARY_NON_STATE_KEYS = frozenset({
    "sources", "moments", "clips", "posts",
    "published_in_run", "last_published_age_hours", "publish_paused",
    "holds", "hook_burn_failed", "frames_unread", "errors", "awaiting",
    "awaiting_actionable",      # T2.5: the DERIVED worklist beside the raw awaiting_approval census, not a state
})


class RunSummary(TypedDict):
    """advance()'s return: the post-run heartbeat/summary. A TypedDict (NOT a dataclass) on purpose — the
    value is `print()`ed as a dict for operators, flows to the Studio as an ActionResult.detail payload, and
    is key-accessed by the CLI/run loop, so the runtime shape MUST stay a plain dict; this only documents the
    keys + lets a checker catch a mistyped key. last_published_age_hours is None when nothing has published."""
    sources: int
    moments: int
    clips: int
    posts: int
    awaiting_approval: int
    awaiting_actionable: int
    queued: int
    submitting: int
    submitted: int
    published: int
    analyzed: int
    failed: int
    error: int
    rejected: int
    needs_reconcile: int
    retired: int
    published_in_run: int
    last_published_age_hours: Optional[float]
    publish_paused: bool
    holds: int
    hook_burn_failed: int
    frames_unread: int
    errors: int
    awaiting: AwaitingCounts


def _build_summary(cfg: Config, before: set, *, publish_paused: bool = False) -> RunSummary:
    """B5/E2 heartbeat + summary, built from a POST-publish READ-ONLY reload (the publish committed via its
    own finalize txns). published_in_run = published ids now MINUS `before` (snapshotted at main-txn ENTRY —
    the THIS-RUN delta, incl. reconcile-driven publishes); last_published_age_hours is the age (hours, 2dp)
    of the newest published post's scheduled_time vs now, or None when none parses. publish_paused is what
    this pass's publish_due reported: the operator pause held every send. Also writes the
    read-only digest from the same snapshot, OUTSIDE the lock."""
    led = Ledger.load(cfg)                               # post-publish snapshot, READ-ONLY (no save/lock)
    after = led.posts_in_state(PostState.published)
    published_in_run = len([p for p in after if p.id not in before])
    newest = max((dt for dt in (_parse(p.scheduled_time) for p in after if p.scheduled_time) if dt is not None), default=None)
    last_published_age_hours = (None if newest is None
                                else round((datetime.now(timezone.utc) - newest).total_seconds() / 3600, 2))
    summary: RunSummary = {
        "sources": len(led.sources), "moments": len(led.moments),
        "clips": len(led.clips), "posts": len(led.posts),
        # MOL-443: per-PostState tallies — all 11 members unless listed in _DIGEST_EXCLUDED_STATES.
        "awaiting_approval": len(led.posts_in_state(PostState.awaiting_approval)),
        # T2.5: the DERIVED companion to the raw tally above, labelled so a diagnostic surface can show BOTH.
        # `awaiting_approval` answers "how many rows sit in this state"; this answers "how much of it is the
        # operator's queue" (`Ledger.review_posts` = awaiting_approval AND a live lineage). They differ by posts
        # stranded under a retired moment — the live 761-vs-493 split. Sized in POSTS, matching the census it
        # sits beside; a HELD clip's post counts here (releasing the hold is the operator's call), which is why
        # the clip-sized view (`attention_counts()["moments"]`) is a different number and is not this one.
        "awaiting_actionable": led.attention_counts()["posts"],
        "queued": len(led.posts_in_state(PostState.queued)),
        "submitting": len(led.posts_in_state(PostState.submitting)),
        "submitted": len(led.posts_in_state(PostState.submitted)),
        "published": len(after),
        "analyzed": len(led.posts_in_state(PostState.analyzed)),
        "failed": len(led.posts_in_state(PostState.failed)),
        "error": len(led.posts_in_state(PostState.error)),
        "rejected": len(led.posts_in_state(PostState.rejected)),
        # MOL-440's `gave_up` split is GONE with the mechanism it counted: reconcile no longer labels a
        # post given-up, so needs_reconcile is once again the whole column — every post whose publication
        # the backend has not settled, none of them declared lost by an age.
        "needs_reconcile": len(led.posts_in_state(PostState.needs_reconcile)),
        "retired": len(led.posts_in_state(PostState.retired)),
        # B5/E2: this-run published delta + newest published age, for the heartbeat monitor.
        "published_in_run": published_in_run,
        "last_published_age_hours": last_published_age_hours,
        # The operator pause held this pass's sends. Not `paused`: the heartbeat reads that as "did no work".
        "publish_paused": publish_paused,
        "holds": sum(1 for c in led.clips.values() if c.held),
        # V2 M1/F9: clips that rendered but silently lost their on-screen hook (couldn't burn) —
        # surfaced here so the unattended operator sees the drop, not only in run.log.
        "hook_burn_failed": sum(1 for c in led.clips.values() if c.hook_burn_failed),
        # AGENT-9: hooks authored with frames ATTACHED but UNREAD (text-grounded, not frame-grounded) —
        # surfaced like hook_burn_failed so the operator sees the degraded grounding, not only run.log.
        "frames_unread": sum(1 for m in led.moments.values() if m.hook_frames_unread),
        "errors": sum(1 for s in led.sources.values() if s.state is SourceState.error),
        # All three agent-gate kinds the responder answers (responder._SCHEMA): moments (pick) blocks the
        # hook gate, moment_hooks blocks the clip/caption stages, captions blocks crosspost — so `fanops
        # run` must see every one to know it has NOT converged.
        # WS2: built from GATE_KINDS (the single source) so every gate — and any future kind — is counted
        # without a per-call edit here.
        "awaiting": {k: len(pending(cfg, kind=k)) for k in GATE_KINDS},
    }
    write_digest(led, cfg)                               # read-only reporting, same snapshot, OUTSIDE the lock
    return summary


def advance(cfg: Config, *, base_time: str) -> RunSummary:
    accts = Accounts.load(cfg)
    log = get_logger(cfg)
    for p in accts.validate():
        if "persona" in p:
            log("accounts", "-", "differentiation_warn", err=p[:160])
    aspects = _aspects_for(accts)

    # Phase D: ingest in a SHORT transaction FIRST so a brand-new drop is catalogued and VISIBLE to the
    # lock-free pre-warm below — otherwise its transcribe would run inside the main lock. M05: hash+copy+probe
    # run lock-free (stage_inbox_candidates); only the Source mint runs in-lock; archive AFTER commit.
    note_stage(cfg, "ingest", "-")
    staged = stage_inbox_candidates(cfg)
    with Ledger.transaction(cfg) as led:
        led, _ = ingest_staged(led, cfg, staged)
    _archive_staged(cfg, staged)
    # M3: lock-free producer pass — warms transcript JSON, signals sidecar, render mp4 +
    # fingerprint, stitch mp4 for every catalogued/decided unit. The reduce transaction below
    # re-runs the slow stages and they short-circuit on the warm artifacts (M1 + M2 caches).
    # Lock-free; saves nothing; fail-open per source. Results carry missing-transcript errors
    # the reduce transaction stamps onto the real ledger.
    produce_results = produce.run_all(cfg, aspects, log)
    lock_ready_sources(cfg, research_fn=partial(shortlist_source_tags, cfg=cfg))   # cfg: the root's LLM breaker

    # AUDIT B4: the load-mutate-save COMMIT runs inside ONE ledger transaction — the lock is acquired
    # BEFORE load and the single save happens on clean exit. This closes the lost-update window the
    # save()-only lock left open (two overlapping cron passes both loaded a stale snapshot; last save()
    # won; the other's updates — a published post, a submitting flip — vanished silently). A second live
    # pass is excluded (typed LockBusyError, bounded by timeout), not silently overwritten. (Phase D: the
    # SLOW subprocesses already ran lock-free above; this transaction only flips state + does the cheap
    # gate/crosspost/publish work, so the lock-held window is short.)
    # WHOLE-PASS ROLLBACK on a late UNCAUGHT raise is DELIBERATE (audit x-f5): Ledger.transaction saves
    # ONLY on a clean exit, so an exception escaping any stage below discards EVERY in-memory transition this
    # pass made and leaves the last committed snapshot on disk — a half-applied pass is never persisted
    # (correctness). The volatile stages whose raise must NOT cost the pass (crosspost/publish) wrap their own
    # work (AUDIT M2); anything still uncaught rolls the pass back BY DESIGN. This is SAFE despite the expense
    # because the heavy artifacts (transcripts/renders/composites) were warmed OUT OF LOCK by _prewarm above,
    # so a rolled-back pass loses only cheap in-memory state-flips: the next pass re-runs the stages, which
    # fingerprint-SKIP on the warm artifacts and recover the work instead of redoing it (pinned by
    # test_advance_rollback_recovers_warm_artifacts).
    with Ledger.transaction(cfg) as led:
        # Self-healing: corrupt gate requests quarantine their owning source to error (recoverable).
        from fanops.pipeline_status import heal_corrupt_gates
        note_stage(cfg, "pipeline", "-")
        heal_corrupt_gates(led, cfg)
        # No lineage heal here (T3.5): suppression is DERIVED on every read by `Ledger.is_suppressed`, so a
        # stored label is never healed. `heal_corrupt_gates` above stays — filesystem corruption is a different class.
        led = reconcile_source_progress(led, cfg, log)
        _adopt_produce_errors(led, produce_results)
        # B5/E2: snapshot the already-published post ids at transaction ENTRY so the summary's
        # published_in_run is a THIS-RUN delta — a post already published when the pass opened is in
        # `before` and is NOT counted (set difference against the exit state). Ingest already ran (above)
        # and never publishes, so the snapshot here is the correct baseline.
        before = {p.id for p in led.posts_in_state(PostState.published)}
        note_stage(cfg, "pipeline", "-")
        led = _stage_source_to_moments(led, cfg, accts, log)
        note_stage(cfg, "moments", "-")
        led = _stage_ingest_moments(led, cfg, log)
        note_stage(cfg, "moment_hooks", "-")
        led = _stage_moment_hooks(led, cfg, accts, log)
        # Task 9 scoreboard: one read-only digest line of hook quality on EVERY pass — independent of any
        # subsystem flag, so the operator's hook-quality visibility stays on by default. Read-only + fail-open.
        try: log_hook_quality(led, cfg)
        except Exception as e: get_logger(cfg)("hookscore", "-", "error", err=str(e)[:120])
        # M2 structural-hooks router (opt-in, observe-only): classify each decided hook into a hook_strategy
        # reason BEFORE the render loop. Renders nothing; fail-open. Default OFF -> byte-identical to today.
        if cfg.hook_router:
            try:
                led = route_moments(led, cfg)
            except Exception as e:
                get_logger(cfg)("router", "-", "error", err=str(e)[:120])
        note_stage(cfg, "render", "-")
        led = _stage_render_and_caption(led, cfg, accts, aspects, log)
        note_stage(cfg, "structural_hooks", "-")
        led = _stage_structural_hooks(led, cfg, log)
        note_stage(cfg, "captions", "-")
        led = _stage_refresh_caption_requests(led, cfg, accts, log)
        note_stage(cfg, "captions", "-")
        led = _stage_ingest_captions(led, cfg, log)
        note_stage(cfg, "crosspost", "-")
        led = _stage_crosspost(led, cfg, accts, base_time, log)
    note_stage(cfg, "publish", "-")
    publish_paused = _publish_safe(cfg, log)             # publish-out-of-lock (own per-post locking)
    note_stage(cfg, "reconcile", "-")
    _reconcile_safe(cfg, log)                            # reconcile AFTER publish: same-tick permalink back-fill
    return _build_summary(cfg, before, publish_paused=publish_paused)   # post-publish read-only snapshot + digest
