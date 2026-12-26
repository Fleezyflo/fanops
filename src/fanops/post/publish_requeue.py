"""Daemon prep: re-queue failed transient and rate-limited posts before publish_due. A re-armed row takes its slot
from `fanops.schedule` in the re-arm's own transaction, so it keeps the account's gap and daily limit and is never due on
the tick that re-armed it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from fanops.config import Config
from fanops.errors import LEDGER_ERRORS, ErrorKind
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Post, PostState, is_real_submission_id
from fanops.post.publish_errors import is_transient_failure
from fanops.schedule import give_slots
from fanops.timeutil import aware_utc

_DAEMON_TRANSIENT_MAX = 3  # MOL-125: daemon re-queue cycles for failed-but-transient (no submission_id)
# A `failed` rate_limit row is a 429 whose create was refused. The daemon waits an hour from the claim that
# took it before re-queueing, so the pass that took it never sends it again.
_RATE_LIMIT_COOL_OFF = timedelta(hours=1)


def _rearm(cfg: Config, posts: list[Post], may_go: Callable[[Ledger, Post], bool], now: datetime) -> list[str]:
    """Queue these failed posts again, each on a new slot. Each is looked at once more under the lock."""
    rearmed: list[str] = []
    with Ledger.transaction(cfg) as led:
        for p in posts:
            cur = led.posts.get(p.id)
            if cur is None or cur.state is not PostState.failed or not may_go(led, cur):
                continue
            cur.submission_id = None
            led.set_post_state(cur.id, PostState.queued, error_kind=None, error_reason=None)
            rearmed.append(cur.id)
        give_slots(cfg, led, [led.posts[pid] for pid in rearmed], now=now, by="retry")
    return rearmed


def _passes_by_itself(_led: Ledger, post: Post) -> bool:
    return (
        not is_real_submission_id(post.submission_id)
        and is_transient_failure(post)
        and post.send_generation < _DAEMON_TRANSIENT_MAX
    )


def _requeue_transient_failed_for_daemon(cfg: Config) -> int:
    """Queue the failed posts again whose cause passes by itself. Two writes make these rows. A create that never reached
    Zernio (`connect_timeout`) used no key, so its re-send is the same create, as often as it takes: a vendor that is down
    is no verdict on the post. A create whose key is burnt (the vendor confirmed it failed, or Zernio answered 422
    idempotency_key_reused) bumped Post.send_generation, so its re-send is a new create under a new key that
    reaches the platform again: a row with _DAEMON_TRANSIENT_MAX burnt keys stays `failed` for the operator."""
    led, log = Ledger.load(cfg), get_logger(cfg)
    candidates = [p for p in led.posts_in_state(PostState.failed) if _passes_by_itself(led, p)]
    if not candidates:
        return 0
    try:
        rearmed = _rearm(cfg, candidates, _passes_by_itself, cfg.host.now())
    except LEDGER_ERRORS as exc:  # it must not sink the publish pass
        log("publish", "-", "requeue_transient_failed", err=str(exc)[:120])
        return 0
    for pid in rearmed:
        log("publish", pid, "requeued", kind="transient")
    return len(rearmed)


def _cooling_off(p: Post, now: datetime, cool_off: timedelta | None) -> bool:
    """True while the claim that took the 429 (`submission_started_at`, re-stamped by every claim) is younger
    than cool_off. No stamp means the attempt predates MOL-709, so there is nothing left to wait out."""
    if cool_off is None:
        return False
    started = aware_utc(p.submission_started_at)
    return started is not None and now - started < cool_off


def _requeue_rate_limited_for_daemon(cfg: Config, *, cool_off: timedelta | None = None) -> int:
    """Re-queue failed 429 rows (no real id), at most one per account_id per pass, each on a new slot.
    The daemon prep passes `_RATE_LIMIT_COOL_OFF`; the operator's Studio retry passes none and re-queues at once.
    There is no retry cap: a limit says nothing about the post, and YouTube's quota lasts all day."""
    now, log = cfg.host.now(), get_logger(cfg)

    def limit_has_passed(led: Ledger, post: Post) -> bool:
        return (
            not is_real_submission_id(post.submission_id)
            and post.error_kind is ErrorKind.rate_limit
            and not _cooling_off(post, now, cool_off)
            and led.can_promote(post)
        )

    led = Ledger.load(cfg)
    first: dict[str, Post] = {}  # account id -> its earliest post
    for p in sorted(led.posts_in_state(PostState.failed), key=lambda p: p.scheduled_time or ""):
        if limit_has_passed(led, p):
            first.setdefault((p.account_id or p.account or "").strip() or "_", p)
    if not first:
        return 0
    try:
        rearmed = _rearm(cfg, list(first.values()), limit_has_passed, now)
    except LEDGER_ERRORS as exc:
        log("publish", "-", "requeue_rate_limited_failed", err=str(exc)[:120])
        return 0
    for pid in rearmed:
        log("publish", pid, "requeued", kind="rate_limit")
    return len(rearmed)


def requeue_failed_posts(cfg: Config) -> None:
    """Daemon prep before publish_due: re-queue transient failures (capped) and rate-limited ones (after their hour)."""
    _requeue_transient_failed_for_daemon(cfg)
    _requeue_rate_limited_for_daemon(cfg, cool_off=_RATE_LIMIT_COOL_OFF)
