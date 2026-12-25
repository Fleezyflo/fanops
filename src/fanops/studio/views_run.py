"""Read-models of the Make, Library and Manual publish pages: pipeline status, asset catalog, manual queue. No Flask.
Lazy-imports led_for_request and _publish_mode_label from the views facade to avoid circular imports."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fanops.accounts import Accounts
from fanops.caption_compose import send_caption, send_hold
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PostState, SourceState
from fanops.studio.views_review import awaiting_moment_count
from fanops.tag_line import load_reads
from fanops.timeutil import parse_iso

# States the manual Publish tab surfaces — the by-hand-postable subset of actions._POSTABLE
# (queued is the norm; failed/error/needs_reconcile are recoverable posts the operator posts by hand).
# submitting/submitted are in-flight on a live backend, not a manual worklist item.
_MANUAL_QUEUE = {PostState.queued, PostState.needs_reconcile, PostState.failed, PostState.error}


def publish_queue(cfg: Config, *, now: datetime | None = None, account: str | None = None) -> list[dict]:
    """Track B (manual / zero-dependency publishing): the worklist of `queued` posts the operator
    posts BY HAND. Each row carries the surface, caption, and the post id (Studio serves the clip at
    /media/<post_id>, marks it posted at /publish/posted/<post_id>). `due` = scheduled_time has
    passed. `held` = why a queued post is held (`send_hold`), else None.
    Due-first, then by schedule. Lock-free read; mutation is actions.mark_published. P5: an
    optional `account` filters the dict rows after the due-first sort (None default unchanged)."""
    now = now or datetime.now(UTC)
    led = Ledger.load(cfg)
    reads = None
    rows = []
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


def pipeline_status(cfg: Config) -> dict:
    """What the Make page shows: how far the videos are, what waits for Make clips, and whether publishing is on."""
    from collections import Counter

    from fanops.pipeline_run import run_stage_snapshot
    from fanops.pipeline_status import PendingIndex, source_backlog, status_control_lines
    from fanops.studio import views as _views

    led = _views.led_for_request(cfg)
    idx = PendingIndex.build(cfg, led)
    run_line, wait_line = status_control_lines(cfg, led, idx)
    bl = source_backlog(led, cfg, idx)
    snap = run_stage_snapshot(cfg)
    by_kind = Counter(kind for _, kind, _ in idx.ordered)
    run_chip = f"{snap['stage']}:{snap['unit']}" if snap else None
    pending_unbound, held_pending = [], 0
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
    # What `moments.request_moments` parked for the operator.
    pending_reopens = []
    for sid, s in sorted(led.sources.items()):
        parked = s.meta.get("pending_reopen")
        if isinstance(parked, dict):
            pending_reopens.append(
                {"id": sid, "origin": parked.get("origin") or "", "requested_at": parked.get("requested_at") or ""}
            )
    backlog_rows = []
    for r in bl.rows:
        row = {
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
        "sources": bl.actionable,  # in-progress pipeline work (NOT raw inventory — see source_backlog)
        "sources_blocked": bl.blocked_on_gates,
        "sources_recoverable": bl.recoverable,
        "sources_inventory": bl.inventory,
        "sources_held": bl.held,
        "sources_total": bl.actionable + bl.blocked_on_gates + bl.recoverable + bl.inventory + bl.held,
        "pending_unbound": pending_unbound,
        "pending_unbound_count": len(pending_unbound),
        "held_pending": held_pending,
        "pending_reopens": pending_reopens,
        "backlog_rows": backlog_rows,
        "run_chip": run_chip,
        "clips": len(led.clips),
        "posts": len(led.posts),
        "awaiting": awaiting_moment_count(led),  # S3: ACTIONABLE — MOMENTS (== Home/Review worklist), not raw posts
        "published": len(led.posts_in_state(PostState.published)),
        "holds": sum(1 for c in led.clips.values() if c.held),
        "pending_moments": by_kind.get("moments", 0),
        "pending_moment_hooks": by_kind.get("moment_hooks", 0),
        "pending_captions": by_kind.get("captions", 0),
        "run_line": run_line,
        "wait_line": wait_line,
        # The providers actually publishing (e.g. 'zernio'), or 'off': the same source as every other status surface.
        "backend": _views._publish_mode_label(cfg),
        "accounts": [a.handle for a in Accounts.load(cfg).active()],  # Account-First: Run-form batch-target options
        "upload_max_mb": cfg.upload_max_bytes // (1024 * 1024),
        "errored": errored_sources(led),  # MOL-123: recoverable sources (error / moments_empty) for the Run-tab list
    }


_RECOVERABLE_SOURCE_STATES = (SourceState.error, SourceState.moments_empty)


def errored_sources(led: Ledger) -> list[dict]:
    """MOL-123: the recoverable-source rows for the Run tab — every source in error / moments_empty, with the
    FULL error_reason (the operator needs the exact failure, not a truncation) + filename + batch. Pure read."""
    out: list[dict] = []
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


def run_next_step(status: dict) -> dict:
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


def asset_catalog(cfg: Config) -> dict:
    """Lock-free read-model for the Library tab (M1): every remembered Source, with
    just-enough metadata to recognize it. Fail-open — a torn/absent ledger yields empty lists, never a
    500 (the Studio invariant)."""
    try:  # whole body guarded: a torn row must not 500 either
        led = Ledger.load(cfg)
        from fanops.pipeline_status import source_backlog

        bl = source_backlog(led, cfg)
        from fanops.pipeline_run import run_stage_snapshot

        run_active = run_stage_snapshot(cfg) is not None
        by_id = {r.id: r for r in bl.rows}
        from fanops.models import MomentState

        uncut: dict[str, list[str]] = {}  # why the clips that were given up could not be cut, by video
        for m in led.moments_in_state(MomentState.error):
            uncut.setdefault(m.parent_id, []).append(m.error_reason or "")
        rows = [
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
                "degraded_reason": s.degraded_reason,
                "uncut": uncut.get(s.id, []),
            }
            for s in led.sources.values()
        ]  # RF1: the VISIBLE-degradation channel (probe_failed) -> a Library marker, else a 0×0 source silently renders a mangled clip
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
