"""What the Schedule page changes, without Flask: the time of one post, and new times for many."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fanops.config import Config
from fanops.errors import LEDGER_ERRORS
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PostState
from fanops.schedule import give_slots, move
from fanops.studio.actions_common import ActionResult
from fanops.studio.actions_edit import guard_editable_post
from fanops.timeutil import iso_z, parse_iso


def _normalize_z(new_time: str) -> str:
    """A time as it is stored. One without a zone is UTC. A text that is no time raises ValueError."""
    dt = parse_iso(new_time)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return iso_z(dt)


def reschedule_post(cfg: Config, post_id: str, new_time: str, *, now: datetime | None = None) -> ActionResult:
    """The operator's own time for one post, approved or not. It stays: no approval moves it."""
    now = now or cfg.host.now()
    try:
        z = _normalize_z(new_time)  # refuses a text that is no time before the ledger is locked
    except (ValueError, TypeError) as exc:
        return ActionResult(ok=False, error=f"bad time {new_time!r}: {str(exc)[:120]}")
    if parse_iso(z) <= now:
        return ActionResult(ok=False, error="scheduled time must be strictly in the future")
    with Ledger.transaction(cfg) as led:
        p, err = guard_editable_post(led, post_id, now)
        if p is None:
            return ActionResult(ok=False, error=err)
        move(p, z)
    get_logger(cfg)("schedule", post_id, "moved", account=p.account, time=z)
    return ActionResult(ok=True, ids=(post_id,), detail={"post_id": post_id, "scheduled_time": z})


def _seconds_away(scheduled_time: str | None, now: datetime, *, window_s: int = 60) -> bool:
    """Whether the post goes out within `window_s` seconds. One that is overdue does not: it needs a new time most of
    all. `schedule.imminent` is the longer limit, for editing a post."""
    if not scheduled_time:
        return False
    try:
        dt = parse_iso(scheduled_time)
    except (ValueError, TypeError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return now <= dt <= now + timedelta(seconds=window_s)


def reschedule_bucket(cfg: Config, *, now: datetime | None = None, handle: str | None = None) -> ActionResult:
    """Spread every queued post anew from `now` on, or those of one account (`handle`): the hand-set ones and the
    overdue ones too. Only a post seconds from going out stays (`_seconds_away`)."""
    now = now or cfg.host.now()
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
    return ActionResult(ok=True, ids=tuple(p.id for p in due), detail={"rescheduled": len(due), "handle": handle})
