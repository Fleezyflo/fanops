"""Studio schedule-tab mutations (no Flask)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fanops.audit import write_audit
from fanops.config import Config
from fanops.errors import LEDGER_ERRORS
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PostState
from fanops.schedule import give_slots, move
from fanops.studio.actions_common import ActionResult
from fanops.studio.actions_edit import _guard_editable_post
from fanops.timeutil import iso_z, parse_iso


def _normalize_z(new_time: str) -> str:
    """Parse an ISO time, COERCE naive -> UTC (iso_z would otherwise treat naive as LOCAL time),
    and re-emit the canonical ...Z aware form. Raises ValueError on unparseable input."""
    dt = parse_iso(new_time)  # raises ValueError on garbage
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)  # explicit UTC coercion (never local-tz guess)
    return iso_z(dt)


def reschedule_post(cfg: Config, post_id: str, new_time: str, *, now: datetime | None = None) -> ActionResult:
    """The operator's own time for one post, approved or not. It stays: no approval moves it."""
    now = now or cfg.host.now()
    try:
        z = _normalize_z(new_time)  # OUTSIDE the lock: reject bad input early
    except (ValueError, TypeError) as exc:
        return ActionResult(ok=False, error=f"bad time {new_time!r}: {str(exc)[:120]}")
    if parse_iso(z) <= now:
        return ActionResult(ok=False, error="scheduled time must be strictly in the future")
    with Ledger.transaction(cfg) as led:
        p, err = _guard_editable_post(led, post_id, now)
        if p is None:
            return ActionResult(ok=False, error=err)
        move(p, z)
    get_logger(cfg)("schedule", post_id, "moved", account=p.account, time=z)
    return ActionResult(ok=True, detail={"post_id": post_id, "scheduled_time": z})


def _seconds_away(scheduled_time: str | None, now: datetime, *, window_s: int = 60) -> bool:
    """M3: a tight protect-window for reschedule — TRUE only when the post fires in the next
    `window_s` seconds (default 60). PAST-DUE posts are NOT protected (the operator's complaint:
    'Reschedule all silently reschedules nothing' is exactly the bug where past-due was treated
    as imminent). Distinct from `schedule.imminent` (5 min, used for the EDIT-DISABLED UI guard — a
    different concern; editing a 4-min-out post races the publisher, but RESPREADING it doesn't)."""
    if not scheduled_time:
        return False  # missing time -> respread, never protect
    try:
        dt = parse_iso(scheduled_time)
    except (ValueError, TypeError):
        return False  # unparseable -> respread, never protect
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return now <= dt <= now + timedelta(seconds=window_s)


def reschedule_bucket(cfg: Config, *, now: datetime | None = None, handle: str | None = None) -> ActionResult:
    """Spread every queued post anew from `now` on, or those of one account (`handle`): the hand-set ones and the
    overdue ones too. Only a post seconds from going out stays (`_seconds_away`)."""
    now = now or cfg.host.now()
    due: list = []
    try:
        with Ledger.transaction(cfg) as led:
            due = [
                p
                for p in led.posts.values()
                if p.state is PostState.queued
                and not _seconds_away(p.scheduled_time, now)
                and (handle is None or p.account == handle)
            ]
            give_slots(cfg, led, due, now=now, by="respread")
    except (*LEDGER_ERRORS, ValueError) as exc:
        get_logger(cfg)("schedule", handle or "-", "reschedule_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"reschedule failed: {str(exc)[:160]}")
    # R3/D17: audit which posts moved + the handle scope (None = whole bucket).
    if due:
        write_audit(
            cfg,
            "reschedule_bucket",
            [p.id for p in due],
            reason="studio_reschedule_bucket",
            handle=handle,
            rescheduled=len(due),
        )
    return ActionResult(ok=True, detail={"rescheduled": len(due), "handle": handle})
