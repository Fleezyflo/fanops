"""Daemon prep: re-queue failed transient and rate-limited posts before publish_due. A re-armed row takes its slot
from the cadence owner (`_slot_rearmed`) in the re-arm's own transaction, so it keeps the account's gap and daily cap
and is never due on the tick that re-armed it."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import ErrorKind, Post, PostState, is_real_submission_id
from fanops.timeutil import schedule_utc
from fanops.log import get_logger

_DAEMON_TRANSIENT_MAX = 3    # MOL-125: daemon re-queue cycles for failed-but-transient (no submission_id)
# A `failed` rate_limit row is a 429 whose create was refused. The daemon waits an hour from the claim that
# took it before re-queueing, so the pass that took it never sends it again.
_RATE_LIMIT_COOL_OFF = timedelta(hours=1)


def _slot_rearmed(cfg: Config, led: Ledger, pids: list[str], *, now: datetime) -> dict[str, str]:
    """Write each re-armed row's slot from the cadence owner, in the caller's transaction: `suggest_times_for_batch`
    holds the gap and the daily cap against the account's claims and its other queued slots. A re-arm that wrote its
    own time (now, the old time, now plus a stagger) sent outside both: the 21 Dec 2026 burst by a side door."""
    from fanops.studio.views_common import suggest_times_for_batch
    sched = suggest_times_for_batch(cfg, [led.posts[pid] for pid in pids], now=now, led=led)
    for pid, stamp in sched.items():
        led.posts[pid].scheduled_time = stamp
    return sched


def _requeue_transient_failed_for_daemon(cfg: Config) -> int:
    """MOL-125: before publish_due, re-queue failed transient posts (no real submission_id) for another
    daemon attempt. Two writes make these rows. A create that never reached Zernio (`connect_timeout`) used no
    key, so its re-send is the same create, with no retry cap: never-sent vendor-down is not a terminal failed
    budget. A create whose key is burnt (the vendor confirmed it failed, or Zernio answered 422
    idempotency_key_reused) bumped Post.send_generation, so its re-send is a new create under a new key that
    reaches the platform again: a row with _DAEMON_TRANSIENT_MAX burnt keys stays `failed` for the operator."""
    from fanops.studio.views_common import is_transient_failure
    led = Ledger.load(cfg)
    candidates = [p for p in led.posts_in_state(PostState.failed)
                  if not is_real_submission_id(p.submission_id)
                  and is_transient_failure(p)
                  and p.send_generation < _DAEMON_TRANSIENT_MAX]
    if not candidates:
        return 0
    now = datetime.now(timezone.utc)
    rearmed: list[str] = []
    try:
        with Ledger.transaction(cfg) as lg:
            for p in candidates:
                cur = lg.posts.get(p.id)
                if cur is None or cur.state is not PostState.failed:
                    continue
                if is_real_submission_id(cur.submission_id):
                    continue
                if not is_transient_failure(cur):
                    continue
                if cur.send_generation >= _DAEMON_TRANSIENT_MAX:
                    continue
                cur.submission_id = None
                lg.set_post_state(cur.id, PostState.queued, error_kind=None, error_reason=None)
                rearmed.append(cur.id)
            sched = _slot_rearmed(cfg, lg, rearmed, now=now)
    except Exception as exc:                             # a re-queue txn hiccup must not sink the publish pass (fail-open)
        get_logger(cfg)("publish", "-", "requeue_transient_failed", err=str(exc)[:120], requeued=len(rearmed))
        return len(rearmed)
    log = get_logger(cfg)
    for pid, stamp in sched.items():
        log("publish", pid, "requeued", kind="transient", scheduled_time=stamp)
    return len(rearmed)


def _cooling_off(p: Post, now: datetime, cool_off: timedelta | None) -> bool:
    """True while the claim that took the 429 (`submission_started_at`, re-stamped by every claim) is younger
    than cool_off. No stamp means the attempt predates MOL-709, so there is nothing left to wait out."""
    if cool_off is None:
        return False
    started = schedule_utc(p.submission_started_at)
    return started is not None and now - started < cool_off


def _requeue_rate_limited_for_daemon(cfg: Config, *, cool_off: timedelta | None = None) -> int:
    """Re-queue failed 429 rows (no real id), at most one per account_id per pass, each on the cadence owner's slot.
    The daemon prep passes `_RATE_LIMIT_COOL_OFF`; the operator's Studio retry passes none and re-queues at once."""
    now = datetime.now(timezone.utc)
    led = Ledger.load(cfg)
    by_acct: dict[str, Post] = {}
    for p in led.posts_in_state(PostState.failed):
        if is_real_submission_id(p.submission_id):
            continue
        if getattr(p, "error_kind", None) is not ErrorKind.rate_limit:
            continue
        if _cooling_off(p, now, cool_off):
            continue
        if int(getattr(p, "daemon_transient_retry", 0) or 0) >= _DAEMON_TRANSIENT_MAX:
            continue
        if not led.can_promote(p):
            continue
        aid = (p.account_id or p.account or "").strip() or "_"
        prev = by_acct.get(aid)
        if prev is None or (p.scheduled_time or "") < (prev.scheduled_time or ""):
            by_acct[aid] = p
    if not by_acct:
        return 0
    rearmed: list[str] = []
    try:
        with Ledger.transaction(cfg) as lg:
            for p in by_acct.values():
                cur = lg.posts.get(p.id)
                if cur is None or cur.state is not PostState.failed:
                    continue
                if is_real_submission_id(cur.submission_id):
                    continue
                if getattr(cur, "error_kind", None) is not ErrorKind.rate_limit:
                    continue
                if _cooling_off(cur, now, cool_off):
                    continue
                if not lg.can_promote(cur):
                    continue
                n = int(getattr(cur, "daemon_transient_retry", 0) or 0) + 1
                if n > _DAEMON_TRANSIENT_MAX:
                    continue
                cur.submission_id = None
                lg.set_post_state(cur.id, PostState.queued, error_kind=None, error_reason=None,
                                  daemon_transient_retry=n)
                rearmed.append(cur.id)
            sched = _slot_rearmed(cfg, lg, rearmed, now=now)
    except Exception as exc:
        get_logger(cfg)("publish", "-", "requeue_rate_limited_failed", err=str(exc)[:120], requeued=len(rearmed))
        return len(rearmed)
    log = get_logger(cfg)
    for pid, stamp in sched.items():
        log("publish", pid, "requeued", kind="rate_limit", scheduled_time=stamp)
    return len(rearmed)


def _requeue_failed_posts(cfg: Config) -> None:
    """Daemon prep before publish_due: bounded re-queue for transient and rate-limited failures."""
    _requeue_transient_failed_for_daemon(cfg)
    _requeue_rate_limited_for_daemon(cfg, cool_off=_RATE_LIMIT_COOL_OFF)
