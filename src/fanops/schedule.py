# src/fanops/schedule.py
"""When a post goes out. An approval, a new spread, a retry and an overdue post all take their slot here, so the gap
between two posts of an account and its daily limit hold however a post came into the queue. The only other time is one
the operator sets by hand (`studio.actions_schedule.reschedule_post`)."""

from __future__ import annotations

import hashlib
import random
from collections import Counter
from collections.abc import Collection
from datetime import datetime, timedelta, tzinfo

from fanops.accounts import account_window
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Post, PostState
from fanops.timeutil import iso_z, parse_iso, schedule_utc

_GAP_MIN = 120  # between two posts of one account, at least
_JITTER_MIN = 60  # and up to this much more, so that the rhythm is no machine's
_IMMINENT = timedelta(minutes=5)


def imminent(scheduled_time: str | None, now: datetime) -> bool:
    """True when it is too late to change a queued post: its time has come or is minutes away. A time that is missing,
    unreadable or without a zone reads as such too."""
    if not scheduled_time:
        return True
    try:
        at = parse_iso(scheduled_time)
    except (ValueError, TypeError):
        return True
    return at.tzinfo is None or at <= now + _IMMINENT


def give_slots(cfg: Config, led: Ledger, posts: Collection[Post], *, now: datetime, by: str) -> None:
    """Write a slot on each of `posts`, in the caller's transaction, and note it in the log. `by` says why it got one:
    approve, respread, retry or overdue."""
    log = get_logger(cfg)
    for pid, at in slots_for(cfg, posts, now=now, led=led).items():
        move(led.posts[pid], at)
        log("schedule", pid, "slot", account=led.posts[pid].account, time=at, by=by)


def move(post: Post, at: str) -> None:
    """Give a post another time. Why it did not go out at the old one is over with it."""
    post.scheduled_time = at
    post.error_reason = post.error_kind = None


def own_time(post: Post, now: datetime) -> str | None:
    """The time the operator set on a waiting post, while it lies ahead. An approval keeps it; any other post gets a
    slot."""
    at = schedule_utc(post.scheduled_time)
    return post.scheduled_time if at is not None and at > now else None


def slot_on_approval(cfg: Config, led: Ledger, post: Post, *, now: datetime) -> str:
    """When a waiting post goes out if it is approved now. Writes nothing."""
    return own_time(post, now) or slots_for(cfg, [post], now=now, led=led)[post.id]


def slots_for(cfg: Config, posts: Collection[Post], *, now: datetime, led: Ledger) -> dict[str, str]:
    """{post id: time}, a slot for each of `posts`, all after `now` and no two the same.

    Each account walks on from `now`, two to three hours at a time, inside its daily window and with at most
    `max_posts_per_account_per_day` posts on one day of the operator's clock. It keeps the same distance and the same
    limit to everything else the account has sent or queued (`_taken`): a walk blind to that laid each tick's few posts
    on the same hour, 14 a day on an account with a limit of 2 (21 December 2026). The same posts get the same slots."""
    zone, limit = cfg.settings.FANOPS_OPERATOR_TZ, cfg.settings.FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY
    batch = {p.id for p in posts}
    slots: dict[str, str] = {}
    for handle in sorted({p.account for p in posts}):
        window, taken = account_window(cfg, handle), _taken(led, handle, besides=batch, now=now)
        on_day = Counter(at.astimezone(zone).date() for at in taken)
        seed = hashlib.sha1(f"{handle}|{now.date().isoformat()}".encode(), usedforsecurity=False).hexdigest()
        rng = random.Random(int(seed[:8], 16))
        minutes = own_minute = rng.randint(0, _GAP_MIN - 1)  # its own, so that two accounts do not post in step
        for post in sorted((p for p in posts if p.account == handle), key=lambda p: p.id):
            at = _into_window(now + (timedelta(minutes=minutes) or timedelta(seconds=1)), window, zone)
            while True:  # every move goes forward, and what is taken comes to an end
                if limit and on_day[at.astimezone(zone).date()] >= limit:
                    at = _next_day(at, window, zone, minute=own_minute)
                elif near := [t for t in taken if abs(at - t) < timedelta(minutes=_GAP_MIN)]:
                    step = timedelta(minutes=_GAP_MIN + rng.randint(0, _JITTER_MIN - 1))
                    at = _into_window(max(near) + step, window, zone)
                elif iso_z(at) in slots.values():  # another account's
                    at += timedelta(minutes=1)
                else:
                    break
            slots[post.id] = iso_z(at)
            taken.append(at)
            on_day[at.astimezone(zone).date()] += 1
            minutes = max(minutes, int((at - now).total_seconds() // 60)) + _GAP_MIN + rng.randint(0, _JITTER_MIN - 1)
    return slots


def _taken(led: Ledger, handle: str, *, besides: set[str], now: datetime) -> list[datetime]:
    """When the account posts anyway: each claim it made in the last day (`submission_started_at`, or `published_at` for a
    post published by hand) and each queued slot outside the batch. A slot that has just come counts, its post goes out
    with the next tick; one that passed longer ago than a gap does not, its post is held."""
    mine = [p for p in led.posts.values() if p.account == handle]
    claims = [schedule_utc(p.submission_started_at or p.published_at) for p in mine]
    queued = [schedule_utc(p.scheduled_time) for p in mine if p.state is PostState.queued and p.id not in besides]
    a_day_ago, a_gap_ago = now - timedelta(days=1), now - timedelta(minutes=_GAP_MIN)
    return [at for at in claims if at and at >= a_day_ago] + [at for at in queued if at and at >= a_gap_ago]


def _into_window(at: datetime, window: tuple[int, int] | None, zone: tzinfo) -> datetime:
    """`at`, or the account's next opening when it lies outside its daily window (opening and closing hour on the
    operator's clock). The minute stays, so that accounts with the same window do not open in step."""
    if window is None:
        return at
    opens, closes = window
    local = at.astimezone(zone)
    if opens <= local.hour < closes if opens <= closes else not closes <= local.hour < opens:
        return at
    opening = local.replace(hour=opens, microsecond=0)
    return (opening + timedelta(days=opens <= closes <= local.hour)).astimezone(at.tzinfo)


def _next_day(at: datetime, window: tuple[int, int] | None, zone: tzinfo, *, minute: int) -> datetime:
    """The account's first moment on the operator's next day: its opening, or midnight, and its own minute."""
    morning = (at.astimezone(zone) + timedelta(days=1)).replace(
        hour=window[0] if window else 0, minute=minute % 60, second=0, microsecond=0
    )
    return morning.astimezone(at.tzinfo)
