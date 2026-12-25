"""The steps a pass is made of, but for the pump's own (`cli_run.STEPS`): send what is due, read back what is out, and
carry every video as far as it goes. A stage works video by video, moment by moment or clip by clip (`run_each`): one that
fails is marked `error` and skipped. A pass stops at each question to the model (`GATE_KINDS`), and the next one carries on
from its answer."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Iterable
from contextlib import ExitStack
from functools import partial
from typing import Any, TypedDict

from fanops import overlay, produce
from fanops.accounts import Accounts, settle_accounts
from fanops.agentstep import pending
from fanops.artifacts import transcript_sidecar_path
from fanops.caption import caption_request_stale, ingest_captions, request_captions
from fanops.caption_compose import hook_hold
from fanops.clip import _source_on_disk, clip_id, render_moment
from fanops.config import Config
from fanops.controlio import write_json_atomic
from fanops.crosspost import crosspost_clips, owner_caption_surfaces
from fanops.errors import RenderRefused, RunBusyError
from fanops.ingest import _archive_staged, ingest_staged, stage_inbox_candidates
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import (
    Clip,
    ClipState,
    MomentState,
    PostState,
    Source,
    SourceErrorKind,
    SourceState,
    on_screen_hook,
)
from fanops.moments import (
    ingest_moment_hooks,
    ingest_moments,
    request_moment_hooks,
    request_moments,
)
from fanops.pipeline_run import note_stage, run_lease
from fanops.post.run import publish_due
from fanops.reconcile import reconcile_due
from fanops.responder import KINDS
from fanops.runner import Step, run_each, run_steps
from fanops.timeutil import _aware_utc, schedule_utc


def _parse(ts):
    # Parse an ISO-8601 scheduled_time into aware UTC, or None if absent/unparseable — never raises.
    return _aware_utc(ts)


# Try again (`resume_source`) takes up a video that stopped, never one that is on its way. Starting one over (`--force`)
# is for any other.
_RESUMABLE = (SourceState.error, SourceState.moments_empty)
_FORCE_RESUMABLE = (
    SourceState.moments_decided,
    SourceState.retired,
    SourceState.picks_decided,
    SourceState.moments_requested,
    SourceState.signalled,
    SourceState.transcribed,
    SourceState.catalogued,
)


def _force_reset_to_catalogued(led: Ledger, cfg: Config, source_id: str, s) -> None:
    from fanops.agentstep import discard_gates_for
    from fanops.transcribe_engine import purge_source_artifacts

    clip_ids = [
        c.id for c in led.clips.values() if (mom := led.moments.get(c.parent_id)) and mom.parent_id == source_id
    ]
    # When only speech recognition failed, the voice it was given is still good.
    preserve_vocals = s.error_kind in (SourceErrorKind.timeout, SourceErrorKind.bad_file)
    purge_source_artifacts(cfg, source_id, s.source_path, clip_ids=clip_ids, preserve_vocals=preserve_vocals)
    discard_gates_for(cfg, "moments", source_id)
    discard_gates_for(cfg, "moment_hooks", f"{source_id}.")
    led.reconcile_moments(source_id, {})
    s.transcript = None
    s.language = None
    s.meta["transcribed"] = False
    s.attempts, s.vocals, s.model = 0, False, None
    led.set_source_state(source_id, SourceState.catalogued, error_reason=None)


def _goes_on_at(led: Ledger, s: Source) -> SourceState:
    """The step after the last one whose result the ledger has."""
    if any(m.parent_id == s.id for m in led.moments_in_state(MomentState.picked)):
        return SourceState.picks_decided
    if not s.transcript:
        return SourceState.catalogued
    return SourceState.transcribed if s.signal_peaks is None else SourceState.signalled


def resume_source(
    led: Ledger, source_id: str, *, from_stage: str = "auto", force: bool = False, cfg: Config | None = None
) -> bool:
    """Try again: a video in `error` or without picks goes on where it stopped, with all its tries. True when it does. The
    caller owns the ledger transaction. `from_stage` "catalogued" transcribes it anew, "transcribed" measures its sound
    again. With `force`, "catalogued" starts any video over: its files, questions and moments go."""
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
    at = _goes_on_at(led, s) if from_stage == "auto" else SourceState(from_stage)
    s.attempts = 0
    if at is SourceState.catalogued:
        s.meta["transcribed"] = False
        # Clearing the flag is not a re-transcribe: transcribe_source adopts {stem}.json when it exists.
        if from_stage == "catalogued" and cfg is not None and s.source_path:
            transcript_sidecar_path(cfg, s.source_path).unlink(missing_ok=True)
    led.set_source_state(source_id, at, error_reason=None)
    return True


def reconcile_source_progress(led: Ledger, cfg: Config) -> None:
    """A video that was busy or ran out of time goes on where it stopped (`Source.resumes`)."""
    for s in led.sources_in_state(SourceState.error):
        if s.resumes:
            at = _goes_on_at(led, s)
            led.set_source_state(s.id, at, error_reason=None)
            get_logger(cfg)("pipeline", s.id, "auto_resume", resume_at=at, attempt=s.attempts)


def _stage_ingest_answers(led: Ledger, cfg: Config, accts: Accounts) -> None:
    """Take in what the model answered: the picks of a video become its moments, and their hooks make them ready to be cut."""
    run_each(
        led.sources_in_state(SourceState.moments_requested),
        lambda s: ingest_moments(led, cfg, s.id),
        lambda s, e: led.source_failed(cfg, s.id, e),
    )
    run_each(
        led.sources_in_state(SourceState.picks_decided),
        lambda s: ingest_moment_hooks(led, cfg, s.id, accounts=accts),
        lambda s, e: led.source_failed(cfg, s.id, e),
    )


def _record(led: Ledger, made: produce.Made) -> None:
    """Write down what the producer made on its copy of the ledger. A video or a moment that somebody changed meanwhile keeps
    that change: what was made for it is on disk, and the next pass finds it there."""
    for sid, began in made.videos.items():
        now, then = led.sources.get(sid), made.led.sources[sid]
        if now is None or now.state is not began:
            continue
        for found_out in ("transcript", "language", "signal_peaks", "duration", "attempts", "vocals", "model"):
            setattr(now, found_out, getattr(then, found_out))
        now.meta["transcribed"] = then.meta.get("transcribed", False)
        led.set_source_state(sid, then.state, error_reason=then.error_reason, error_kind=then.error_kind)
    for mid in made.moments:
        m, then = led.moments.get(mid), made.led.moments[mid]
        if m is None or m.state is not MomentState.decided:
            continue
        led.moments[mid] = m.model_copy(update={"render_attempts": then.render_attempts})
        led.set_moment_state(mid, then.state, error_reason=then.error_reason)
        if then.state is MomentState.clipped:
            led.add_clip(made.led.clips[clip_id(mid)])


def _stage_ask(led: Ledger, cfg: Config, accts: Accounts) -> None:
    """Open the next question of each video that is ready for it: which moments to pick, and the hook of every pick."""
    run_each(
        led.sources_in_state(SourceState.signalled),
        lambda s: request_moments(led, cfg, s.id, accounts=accts),
        lambda s, e: led.source_failed(cfg, s.id, e),
    )
    run_each(
        led.sources_in_state(SourceState.picks_decided),
        lambda s: request_moment_hooks(led, cfg, s.id, accounts=accts),
        lambda s, e: led.source_failed(cfg, s.id, e),
    )


HOOK_RERENDER_NAME = "hook_rerender.json"  # {clip id: inputs digest of its last self-heal that did not heal}


def _hook_rerender_inputs(cfg: Config, src, hook: str) -> str:
    """What decides whether a re-render burns `hook`: the source bytes, the text-filter probe, the hook text
    and the font. A self-heal is tried once per value of this digest."""
    raw = json.dumps([src.sha256, overlay.ffmpeg_has_textfilter(cfg.host), hook, cfg.subtitle_font])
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


def _heal_hookless_clips(cfg: Config) -> None:
    """Re-render ONE clipped moment per tick whose live clip lacks the hook its renderer meant to burn
    (`hook_burn_failed`, `on_screen_hook`), so the posts `send_hold` holds can release. Only while the source
    file is on disk and ffmpeg can burn text; otherwise nothing runs and nothing is logged. One encode per
    tick, because it runs under the ledger lock: the clip whose earliest unsent post is due soonest, ties by
    clip id. A hooked render keeps the old row's captions, holds and state (not its upload cache: the file
    changed). A clip that another process is cutting, or for which a program is missing, is tried again next tick.
    Every other outcome is an attempt for these inputs: it keeps the old row (the old file is still at its path)
    and is not tried again until one of `_hook_rerender_inputs` changes. That covers a failed render and one that
    comes back without the hook."""
    log = get_logger(cfg)
    with run_lease(cfg), Ledger.transaction(cfg) as led:
        due = []
        for c in led.clips.values():
            if not c.hook_burn_failed or c.state in (ClipState.retired, ClipState.error):
                continue
            m = led.moments.get(c.parent_id)
            if m is None or m.state is not MomentState.clipped:
                continue
            hook, src = on_screen_hook(m.hook), led.sources.get(m.parent_id)
            if hook and _source_on_disk(src):
                due.append((c, src, hook))
        if not due or not overlay.ffmpeg_has_textfilter(cfg.host):
            return
        tried = _hook_rerenders(cfg, log)
        todo = [
            (c, inputs) for c, src, hook in due if tried.get(c.id) != (inputs := _hook_rerender_inputs(cfg, src, hook))
        ]
        if not todo:
            return  # every candidate already came back without the hook
        soonest: dict[str, str] = {}
        for p in led.posts.values():
            if p.state in (PostState.awaiting_approval, PostState.queued):
                soonest[p.parent_id] = min(soonest.get(p.parent_id, "~"), p.scheduled_time or "~")
        c, inputs = min(todo, key=lambda t: (soonest.get(t[0].id, "~"), t[0].id))
        before = dict(tried)
        try:
            _, rc = render_moment(led, cfg, c.parent_id)
        except RenderRefused as exc:
            if exc.kind != "failed":
                log("clip", c.id, "hook_rerender_deferred", level="warning", err=str(exc)[:160])
                return
            rc = None
            log("clip", c.id, "hook_rerender_failed", level="error", err=str(exc)[:160], stderr_tail=exc.stderr_tail)
        if rc is not None and not rc.hook_burn_failed:
            led.clips[c.id] = rc.model_copy(
                update={
                    "meta_captions": copy.deepcopy(c.meta_captions),
                    "held": c.held,
                    "held_reason": c.held_reason,
                }
            )
            led.set_clip_state(c.id, c.state)
            tried.pop(c.id, None)
            log("clip", c.id, "hook_rerendered")
        else:
            led.clips[c.id] = c  # the old file is still at its path, and so is its row
            tried[c.id] = inputs
            if rc is not None:
                log("clip", c.id, "hook_rerender_failed", level="warning", err="rendered without its hook")
        if tried != before:
            write_json_atomic(cfg.control / HOOK_RERENDER_NAME, tried)


def _stage_refresh_caption_requests(led: Ledger, cfg: Config, accts: Accounts, log) -> Ledger:
    """Open the caption gate for the casting-admitted surfaces a clip has no caption entry for (a rendered
    clip, or IG surfaces added after a TikTok-only ingest already advanced to queued/captioned), and
    re-open such a request whose on-disk copy is missing or stale. It asks ONLY for those surfaces: an
    existing entry holds the sentence Review showed for its surface's posts and the sentence they ship
    (`caption_compose._posted_sentence`), so a refresh never rewrites it. Hashtag picks are not a reason
    to ask: the posted tags are `tag_line`'s alone. Runs BEFORE ingest so incomplete caption coverage
    never silently blocks IG crosspost."""

    def one(c: Clip) -> None:
        if c.state not in (ClipState.rendered, ClipState.captions_requested, ClipState.captioned, ClipState.queued):
            return
        m = led.moments.get(c.parent_id)
        if m is None or m.state not in (MomentState.decided, MomentState.clipped):
            return
        if hook_hold(led, c) is not None:
            return  # rendered without its hook: never captioned
        have = set(c.meta_captions or {})
        ask = [(a, p) for a, p in owner_caption_surfaces(cfg, m, accts) if f"{a}/{p.value}" not in have]
        if not ask:
            return
        if c.state is ClipState.captions_requested and not caption_request_stale(cfg, c.id, ask):
            return
        request_captions(led, cfg, c.id, ask, accounts=accts)
        log("captions", c.id, "request_refreshed", surfaces=len(ask), missing=len(ask))

    run_each(
        list(led.clips.values()),
        one,
        lambda c, e: log("captions", c.id, "refresh_failed", level="error", err=str(e)[:120]),
    )
    return led


def _stage_ingest_captions(led: Ledger, cfg: Config, log) -> Ledger:
    """Ingest each captions_requested clip's landed captions (captions_requested -> captioned). A crash while one is read
    says nothing about the clip, which stays as it is for the next pass."""
    run_each(
        led.clips_in_state(ClipState.captions_requested),
        lambda c: ingest_captions(led, cfg, c.id),
        lambda c, e: log("captions", c.id, "ingest_failed", level="error", err=f"{type(e).__name__}: {e}"[:160]),
    )
    return led


def _stage_crosspost(led: Ledger, cfg: Config, accts: Accounts, log) -> Ledger:
    """Mint the captioned clips' posts. `crosspost_clips` isolates each clip, so one that fails costs neither the rest
    nor the pass's progress before the exit-save (AUDIT M2)."""
    return crosspost_clips(led, cfg, accts)


# WS2 (audit x-f2/xc-3): the ONE canonical list of agent-gate kinds. Every surface that enumerates gates —
# the awaiting summary, the convergence check, the LOUD blocked-note, the run.log breadcrumb, `fanops status` —
# derives from THIS so a future gate cannot be silently omitted from any of them (the historic bug was a gate
# added to the awaiting dict but never to the operator-facing surfaces). Order = pipeline order.
# The kinds of question, in the order in which a video meets them.
GATE_KINDS = tuple(KINDS)


def pending_gate_count(cfg: Config) -> int:
    """How many agent gates are awaiting a responder answer RIGHT NOW — the need-aware signal for smart
    driving: the responder (claude) has work iff this is > 0, so a run/tick with 0 pending spends ZERO
    claude. Reuses the EXACT predicate the run loop + RunSummary.awaiting use ({pending(kind) for kind in
    GATE_KINDS}, pipeline.py 'awaiting') — NOT a parallel copy — so "is there AI work?" can never drift
    from what the loop actually acts on (the council Critic's non-negotiable: a cheaper reimplementation
    would eventually say 'idle' while a gate silently starves)."""
    return sum(len(pending(cfg, kind=k)) for k in GATE_KINDS)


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
    last_published_age_hours: float | None
    publish_paused: bool
    auth_refused: dict[str, str]
    undone: dict[str, str]
    holds: int
    hook_burn_failed: int
    errors: int
    awaiting: dict[str, int]  # how many questions of each kind are open


def _build_summary(
    cfg: Config,
    before: set,
    *,
    publish_paused: bool = False,
    auth_refused: dict[str, str] | None = None,
    undone: dict[str, str] | None = None,
) -> RunSummary:
    """B5/E2 heartbeat + summary, built from a POST-publish READ-ONLY reload (the publish committed via its
    own finalize txns). published_in_run = the posts out now MINUS `before` (`published_ids`, read as the pass began —
    the THIS-RUN delta, incl. reconcile-driven publishes); last_published_age_hours is how long ago (hours, 2dp) the
    newest post went out, measured or not, or None when no post says. publish_paused is what
    this pass's publish_due reported: the operator pause held every send. auth_refused holds each login a provider
    refused in this pass, with how to repair it; undone each step that was not done, with the reason."""
    led = Ledger.load(cfg)  # post-publish snapshot, READ-ONLY (no save/lock)
    published, analyzed = led.posts_in_state(PostState.published), led.posts_in_state(PostState.analyzed)
    out = [*published, *analyzed]
    published_in_run = len([p for p in out if p.id not in before])
    newest = max((at for p in out if (at := schedule_utc(p.published_at))), default=None)
    last_published_age_hours = None if newest is None else round((cfg.host.now() - newest).total_seconds() / 3600, 2)
    summary: RunSummary = {
        "sources": len(led.sources),
        "moments": len(led.moments),
        "clips": len(led.clips),
        "posts": len(led.posts),
        # How many posts are in each state: one number per `PostState`.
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
        "published": len(published),
        "analyzed": len(analyzed),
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
        "auth_refused": auth_refused or {},
        "undone": undone or {},
        "holds": sum(1 for c in led.clips.values() if c.held),
        # V2 M1/F9: clips that rendered but silently lost their on-screen hook (couldn't burn) —
        # surfaced here so the unattended operator sees the drop, not only in run.log.
        "hook_burn_failed": sum(1 for c in led.clips.values() if c.hook_burn_failed),
        "errors": sum(1 for s in led.sources.values() if s.state is SourceState.error),
        # All three agent-gate kinds the responder answers (responder.KINDS): moments (pick) blocks the
        # hook gate, moment_hooks blocks the clip/caption stages, captions blocks crosspost — so `fanops
        # run` must see every one to know it has NOT converged.
        # WS2: built from GATE_KINDS (the single source) so every gate — and any future kind — is counted
        # without a per-call edit here.
        "awaiting": {k: len(pending(cfg, kind=k)) for k in GATE_KINDS},
    }
    return summary


def read_accounts(cfg: Config) -> None:
    """accounts.json can be read. Accounts that no persona tells apart get a warning."""
    for p in Accounts.load(cfg).validate():
        if "persona" in p:
            get_logger(cfg)("accounts", "-", "differentiation_warn", err=p[:160])


def published_ids(cfg: Config) -> set[str]:
    """The ledger opens. The posts that are out already are not this pass's."""
    led = Ledger.load(cfg)
    return {p.id for state in (PostState.published, PostState.analyzed) for p in led.posts_in_state(state)}


def publish(cfg: Config) -> dict[str, Any]:
    """Send what is due (`publish_due`, whose uploads run without the ledger lock). The run lease, when nobody has it, keeps
    the keeper from restarting the pump during an upload. When somebody has it the posts go out all the same: each is
    claimed on its own, so clips being made hold no send up."""
    with ExitStack() as own:
        try:
            own.enter_context(run_lease(cfg))
        except RunBusyError as e:
            get_logger(cfg)("publish", "-", "without_lease", err=str(e))
        note_stage(cfg, "publish", "-")
        return publish_due(cfg)


def reconcile(cfg: Config) -> dict[str, Any]:
    """Read back what became of the posts that are out (`reconcile_due`, whose reads run without the ledger lock), while a
    channel can publish. It follows the sends, so a post sent in this pass can get its link in it. `fanops resolve` is the
    way by hand."""
    if not cfg.is_live_backend:
        return {}
    note_stage(cfg, "reconcile", "-")
    return reconcile_due(cfg)


def make_clips(cfg: Config, refused: set[str]) -> None:
    """Take in new videos and carry every one as far as it goes without an answer from the model. Its caller holds the run
    lease, and hands the same `refused` to every round of a pass: the moments whose clip could not be cut in it.

    The slow work runs between two short transactions, while anybody else can write the ledger. An error that leaves one of
    them (a stage keeps the error of one video, moment or clip to itself) saves nothing of it, on purpose: half a round is
    never stored. It costs little, because the next pass finds what was made on disk."""
    from fanops.pipeline_status import heal_corrupt_gates

    log = get_logger(cfg)
    accts = Accounts.load(cfg)
    note_stage(cfg, "ingest", "-")
    staged = stage_inbox_candidates(cfg)
    with Ledger.transaction(cfg) as led:
        ingest_staged(led, cfg, staged)
        heal_corrupt_gates(led, cfg)
        reconcile_source_progress(led, cfg)
        _stage_ingest_answers(led, cfg, accts)
    _archive_staged(cfg, staged)
    made = produce.run_all(cfg, refused)
    note_stage(cfg, "pipeline", "-")
    with Ledger.transaction(cfg) as led:
        _record(led, made)
        _stage_ask(led, cfg, accts)
        led = _stage_refresh_caption_requests(led, cfg, accts, log)
        led = _stage_ingest_captions(led, cfg, log)
        _stage_crosspost(led, cfg, accts, log)


# How every pass begins. Sends come first: nothing that is made after them can hold them up.
FIRST_STEPS = (
    Step("accounts", read_accounts),
    Step("ledger", published_ids),
    Step("settle_accounts", settle_accounts, needs=("accounts", "ledger")),
    Step("publish", publish, needs=("accounts", "ledger", "settle_accounts")),
    Step("reconcile", reconcile, needs=("accounts", "ledger")),
)


def run_pass(cfg: Config, steps: Iterable[Step]) -> dict[str, Any]:
    """Run a pass's steps and sum up what they left. `undone` says why a step was not done, by its name."""
    done, undone = run_steps(cfg, steps)
    if "ledger" in undone:
        return {"awaiting": {}, "auth_refused": {}, "undone": undone}  # there is nothing to count
    refused: dict[str, str] = {}
    for name in ("publish", "reconcile", "numbers"):
        refused |= (done.get(name) or {}).get("auth_refused", {})
    paused = (done.get("publish") or {}).get("paused", False)
    return dict(_build_summary(cfg, done["ledger"], publish_paused=paused, auth_refused=refused, undone=undone))


def advance(cfg: Config, refused: set[str] | None = None) -> dict[str, Any]:
    """One pass without the model. Its caller holds the run lease, and answers the open questions between two passes. One
    that makes several in a row hands them the same `refused` (`make_clips`)."""
    make = partial(make_clips, refused=set() if refused is None else refused)
    return run_pass(cfg, (*FIRST_STEPS, Step("make", make, needs=("accounts", "ledger"))))
