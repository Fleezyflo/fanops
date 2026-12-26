"""What a pass does before it sends: approve the failed posts again whose cause has passed. Each takes a new slot
(`fanops.schedule`), so the account's gap and daily limit hold, and none goes out in the same pass."""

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

_DAEMON_TRANSIENT_MAX = 3  # so many tries that reached Zernio, and the post waits for the operator
# How long after the refused claim a post waits that met a limit.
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
    """Approve the failed posts again whose cause passes by itself. A create that never reached Zernio
    (`connect_timeout`) is sent again as often as it takes: a provider that is down says nothing about the post. One
    that did reach it and failed goes out under a new key (`Post.send_generation`), so after _DAEMON_TRANSIENT_MAX of
    those the post stays `failed` for the operator."""
    led, log = Ledger.load(cfg), get_logger(cfg)
    candidates = [p for p in led.posts_in_state(PostState.failed) if _passes_by_itself(led, p)]
    if not candidates:
        return 0
    try:
        rearmed = _rearm(cfg, candidates, _passes_by_itself, cfg.host.now())
    except LEDGER_ERRORS as exc:
        log("publish", "-", "requeue_transient_failed", err=str(exc)[:120])
        return 0
    for pid in rearmed:
        log("publish", pid, "requeued", kind="transient")
    return len(rearmed)


def _cooling_off(p: Post, now: datetime, cool_off: timedelta | None) -> bool:
    """Whether the claim that met the limit (`submission_started_at`) is younger than `cool_off`."""
    if cool_off is None:
        return False
    started = aware_utc(p.submission_started_at)
    return started is not None and now - started < cool_off


def _requeue_rate_limited_for_daemon(cfg: Config, *, cool_off: timedelta | None = None) -> int:
    """Approve the posts again that met a limit, one for each channel in a pass. A pass waits `_RATE_LIMIT_COOL_OFF`
    first, and the operator's retry does not. It may happen any number of times: a limit says nothing about the post,
    and YouTube's lasts all day."""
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
    """Approve the failed posts again whose cause has passed."""
    _requeue_transient_failed_for_daemon(cfg)
    _requeue_rate_limited_for_daemon(cfg, cool_off=_RATE_LIMIT_COOL_OFF)
