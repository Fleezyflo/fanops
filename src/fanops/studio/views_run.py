"""Read-models of the Make, Library and Manual publish pages: pipeline status, asset catalog, manual queue."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import NotRequired, TypedDict

from fanops.accounts import Accounts, effective_publish_mode
from fanops.adjust import offers
from fanops.agentstep import failed_questions
from fanops.caption_compose import send_caption, send_hold
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import MomentState, PostState, SourceState, kept_by
from fanops.pipeline_run import run_stage_snapshot, run_status_line
from fanops.pipeline_status import (
    PendingIndex,
    Question,
    awaiting_moment_count,
    pending_gates,
    source_backlog,
    top_wait_line,
)
from fanops.studio.views import led_for_request
from fanops.tag_line import load_reads
from fanops.timeutil import parse_iso

# States the manual Publish tab surfaces — the by-hand-postable subset of actions._POSTABLE
# (queued is the norm; failed/error/needs_reconcile are recoverable posts the operator posts by hand).
# submitting/submitted are in-flight on a live backend, not a manual worklist item.
_MANUAL_QUEUE = {PostState.queued, PostState.needs_reconcile, PostState.failed, PostState.error}


class QueueRow(TypedDict):
    """A post to send by hand."""

    post_id: str
    clip_id: str
    account: str
    platform: str
    caption: str
    state: str
    scheduled_time: str | None
    due: bool
    held: str | None  # why it cannot go out by itself


class RunStatus(TypedDict):
    clips: int
    published: int
    backend: str
    run_chip: str | None
    run_line: str | None
    wait_line: str | None
    questions: int


class NewVideo(TypedDict):
    id: str
    name: str
    duration: float | None


class Offered(TypedDict):
    """A video of which viewers wanted more, and by which clips one sees it."""

    id: str
    name: str
    why: list[str]


class Unfinished(TypedDict):
    """A video in work."""

    id: str
    state: str
    bucket: str
    wait_line: str | None
    block_reason: str | None
    artifacts: str | None
    active_stage: NotRequired[str]
    stage_age: NotRequired[int]


class ErroredSource(TypedDict):
    id: str
    state: str
    error_reason: str
    batch_id: str | None
    created_at: str | None
    name: str


class PipelineStatus(RunStatus):
    sources: int  # in work, not all that are there
    sources_blocked: int
    sources_recoverable: int
    sources_inventory: int
    sources_held: int
    sources_total: int
    pending_unbound: list[NewVideo]
    pending_unbound_count: int
    held_pending: int
    more_offered: list[Offered]
    backlog_rows: list[Unfinished]
    posts: int
    awaiting: int  # moments to decide on, as Home and Review count them
    holds: int
    accounts: list[str]
    upload_max_mb: int
    errored: list[ErroredSource]


class NextStep(TypedDict):
    key: str
    label: str
    hint: str


class Asset(TypedDict):
    """A video, as the Library lists it."""

    id: str
    state: str
    bucket: str
    wait_line: str | None
    block_reason: str | None
    artifacts: str | None
    name: str
    duration: float | None
    width: int | None
    height: int | None
    degraded_reason: str | None
    uncut: list[str]


class Backlog(TypedDict):
    actionable: int
    blocked_on_gates: int
    recoverable: int
    inventory: int


class Catalog(TypedDict):
    sources: list[Asset]
    backlog: Backlog
    run_active: bool


def publish_queue(cfg: Config, *, now: datetime | None = None, account: str | None = None) -> list[QueueRow]:
    """Track B (manual / zero-dependency publishing): the worklist of `queued` posts the operator
    posts BY HAND. Each row carries the surface, caption, and the post id (Studio serves the clip at
    /media/<post_id>, marks it posted at /publish/posted/<post_id>). `due` = scheduled_time has
    passed. `held` = why a queued post is held (`send_hold`), else None.
    Due-first, then by schedule. Lock-free read; mutation is actions.mark_published. P5: an
    optional `account` filters the dict rows after the due-first sort (None default unchanged)."""
    now = now or cfg.host.now()
    led = led_for_request(cfg)
    reads = None
    rows: list[QueueRow] = []
    for p in led.posts.values():
        if p.state not in _MANUAL_QUEUE:  # every state mark_published accepts by hand
            continue
        reads = reads if reads is not None else load_reads(cfg)  # one read of the tag files for every row
        due = False
        try:
            due = bool(p.scheduled_time) and parse_iso(p.scheduled_time) <= now
        except (ValueError, TypeError) as exc:  # no time, or one without a zone
            get_logger(cfg)("schedule", p.id, "time_unreadable", level="warning", err=str(exc)[:160])
        held = send_hold(cfg, led, p, reads=reads, now=now) if p.state is PostState.queued else None
        rows.append(
            {
                "post_id": p.id,
                "clip_id": p.parent_id,
                "account": p.account,
                "platform": p.platform.value,
                "caption": send_caption(cfg, led, p, reads=reads, now=now)[0],
                "state": p.state.value,
                "scheduled_time": p.scheduled_time,
                "due": due,
                "held": held,
            }
        )
    # due-first; within a bucket by schedule. "9999" sentinel (not "") so a None/unscheduled post
    # sorts LAST, not as if it were the most urgent (ecc:python-review).
    rows.sort(key=lambda r: (not r["due"], r["scheduled_time"] or "9999"))
    if account is not None:  # P5: per-account filter on the dict rows
        rows = [r for r in rows if r["account"] == account]
    return rows


def run_status(cfg: Config, asked: list[Question] | None = None) -> RunStatus:
    """What the Make page asks for every five seconds: two counts, the step that runs, and the open questions (`asked`, when
    the caller has them). It loads no ledger."""
    counts, step = Ledger.counts(cfg), run_stage_snapshot(cfg)
    asked = pending_gates(cfg) if asked is None else asked
    return {
        "clips": counts.clips,
        "published": counts.posts[PostState.published],
        "backend": effective_publish_mode(cfg),
        "run_chip": f"{step['stage']}:{step['unit']}" if step else None,
        "run_line": run_status_line(cfg),
        "wait_line": top_wait_line(cfg, asked),
        "questions": len(asked),
    }


def pipeline_status(cfg: Config) -> PipelineStatus:
    """What the Make page shows: how far the videos are, what waits for Make clips, and whether publishing is on."""
    led, accounts = led_for_request(cfg), Accounts.load(cfg)
    idx = PendingIndex.build(cfg, led)
    bl = source_backlog(led, cfg, idx)
    snap = run_stage_snapshot(cfg)
    pending_unbound: list[NewVideo] = []
    held_pending = 0
    for sid, s in sorted(led.sources.items()):
        if s.state is not SourceState.pending:
            continue
        if s.batch_id:
            held_pending += 1
        else:
            pending_unbound.append(
                {
                    "id": sid,
                    "name": Path(s.source_path).name if s.source_path else sid,
                    "duration": s.duration,
                }
            )
    more_offered: list[Offered] = [
        {
            "id": video,
            "name": led.sources[video].title or Path(led.sources[video].source_path).name,
            "why": [
                f"{kept_by(post.metrics)}, better than {standing}% of the posts of {post.account} on {post.platform.value}"
                for post, _, standing in wanted
            ],
        }
        for video, wanted in offers(led, accounts).items()
    ]
    backlog_rows: list[Unfinished] = []
    for r in bl.rows:
        row: Unfinished = {
            "id": r.id,
            "state": r.state,
            "bucket": r.bucket,
            "wait_line": r.wait_line,
            "block_reason": r.block_reason,
            "artifacts": r.artifacts,
        }
        if snap and snap.get("unit") == r.id:
            row["active_stage"] = snap["stage"]
            row["stage_age"] = snap["stage_age"]
        backlog_rows.append(row)
    return {
        **run_status(cfg, idx.ordered),
        "sources": bl.actionable,  # in-progress pipeline work (NOT raw inventory — see source_backlog)
        "sources_blocked": bl.blocked_on_gates,
        "sources_recoverable": bl.recoverable,
        "sources_inventory": bl.inventory,
        "sources_held": bl.held,
        "sources_total": bl.actionable + bl.blocked_on_gates + bl.recoverable + bl.inventory + bl.held,
        "pending_unbound": pending_unbound,
        "pending_unbound_count": len(pending_unbound),
        "held_pending": held_pending,
        "more_offered": more_offered,
        "backlog_rows": backlog_rows,
        "posts": len(led.posts),
        "awaiting": awaiting_moment_count(led),  # S3: ACTIONABLE — MOMENTS (== Home/Review worklist), not raw posts
        "holds": sum(1 for c in led.clips.values() if c.held),
        "accounts": [a.handle for a in accounts.active()],  # Account-First: Run-form batch-target options
        "upload_max_mb": cfg.settings.FANOPS_UPLOAD_MAX_MB,
        "errored": errored_sources(led),  # MOL-123: recoverable sources (error / moments_empty) for the Run-tab list
    }


_RECOVERABLE_SOURCE_STATES = (SourceState.error, SourceState.moments_empty)


def errored_sources(led: Ledger) -> list[ErroredSource]:
    """MOL-123: the recoverable-source rows for the Run tab — every source in error / moments_empty, with the
    FULL error_reason (the operator needs the exact failure, not a truncation) + filename + batch. Pure read."""
    out: list[ErroredSource] = []
    for s in led.sources.values():
        if s.state not in _RECOVERABLE_SOURCE_STATES:
            continue
        out.append(
            {
                "id": s.id,
                "state": s.state.value,
                "error_reason": s.error_reason or "",
                "batch_id": s.batch_id,
                "created_at": s.created_at,
                "name": Path(s.source_path).name if s.source_path else s.id,
            }
        )
    return out


def run_next_step(status: PipelineStatus) -> NextStep:
    """The Make page's one "do this next", from the counts of `pipeline_status`: {key, label, hint}."""
    if not status["sources_total"]:
        return {
            "key": "add",
            "label": "Add a video to begin",
            "hint": "Choose a file above, or paste a link under More — then tick accounts and Make clips.",
        }
    if n := status["sources_recoverable"]:
        return {
            "key": "recover",
            "label": f"{n} source{'s' if n != 1 else ''} need attention",
            "hint": "Open the source in Library to read the failure and resume or reset from there.",
        }
    if n := status["pending_unbound_count"]:
        return {
            "key": "queue",
            "label": f"Make clips for {n} pending file(s)",
            "hint": "Tick the accounts you want, then Make clips.",
        }
    if n := status["held_pending"]:
        return {
            "key": "make",
            "label": f"Make clips for {n} queued file(s)",
            "hint": "Make clips releases the queued file(s) and cuts until Review.",
        }
    if status["sources"]:
        return {
            "key": "prepare",
            "label": "Run a pass",
            "hint": "Cut clips and write captions for every released source — they'll land in Review.",
        }
    return {"key": "add", "label": "Add more footage", "hint": "Upload or drop another file when you're ready."}


def asset_catalog(cfg: Config) -> Catalog:
    """Lock-free read-model for the Library tab (M1): every remembered Source, with
    just-enough metadata to recognize it. Fail-open — a torn/absent ledger yields empty lists, never a
    500 (the Studio invariant)."""
    try:  # whole body guarded: a torn row must not 500 either
        led = led_for_request(cfg)
        bl = source_backlog(led, cfg)
        run_active = run_stage_snapshot(cfg) is not None
        by_id = {r.id: r for r in bl.rows}
        uncut: dict[str, list[str]] = {}  # why the clips that were given up could not be cut, by video
        for m in led.moments_in_state(MomentState.error):
            uncut.setdefault(m.parent_id, []).append(m.error_reason or "")
        troubles = failed_questions(led, cfg)
        rows: list[Asset] = [
            {
                "id": s.id,
                "state": s.state.value,
                "bucket": by_id[s.id].bucket if s.id in by_id else "inventory",
                "wait_line": by_id[s.id].wait_line if s.id in by_id else None,
                "block_reason": by_id[s.id].block_reason if s.id in by_id else None,
                "artifacts": by_id[s.id].artifacts if s.id in by_id else None,
                "name": Path(s.source_path).name if s.source_path else s.id,  # P6: human filename, not the opaque id
                "duration": s.duration,
                "width": s.width,
                "height": s.height,
                "degraded_reason": s.degraded_reason or troubles.get(s.id),
                "uncut": uncut.get(s.id, []),
            }
            for s in led.sources.values()
        ]
        return {
            "sources": rows,
            "backlog": {
                "actionable": bl.actionable,
                "blocked_on_gates": bl.blocked_on_gates,
                "recoverable": bl.recoverable,
                "inventory": bl.inventory,
            },
            "run_active": run_active,
        }
    except (ControlFileError, OSError, ValueError) as exc:  # invariant: the Library tab must never 500 — but
        get_logger(cfg)("library", "-", "error", err=str(exc)[:160])
        return {
            "sources": [],
            "backlog": {"actionable": 0, "blocked_on_gates": 0, "recoverable": 0, "inventory": 0},
            "run_active": False,
        }
