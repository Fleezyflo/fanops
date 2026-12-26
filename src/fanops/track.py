"""What the platforms count for each post, and how a post stands. `read_numbers` asks the providers, without the ledger's
lock; `pull_metrics` writes what came back into the post they belong to. A post is compared at one age, 72 hours, with the
other posts of its account on the same platform (`standings`): an older post has had longer to be seen, and a larger account
is seen by more people."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import cast

from fanops.accounts import load_accounts_safe
from fanops.config import Config
from fanops.errors import AuthError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.metrics_schedule import COMPARED_AT, due_offset
from fanops.models import MetricsRow, NumbersRow, Platform, Post, PostState, is_real_submission_id
from fanops.post.providers import get_provider
from fanops.timeutil import iso_z

# What a post's numbers are worth. A save or a share says that somebody wanted the clip, a like says little. Views say how
# far it went, and every platform counts them.
_WEIGHTS = {"saves": 4.0, "shares": 4.0, "likes": 0.05, "views": 0.001}


def _score(metrics: MetricsRow) -> float:
    return sum(weight * (metrics.get(name) or 0) for name, weight in _WEIGHTS.items())


def row_at(post: Post, age: str = COMPARED_AT) -> MetricsRow | None:
    """The post's numbers when it was that old. None when nobody read them then."""
    return next((row for row in post.metrics_series if row["offset"] == age), None)


def score_at(post: Post, age: str = COMPARED_AT) -> float | None:
    row = row_at(post, age)
    return None if row is None else _score(row)


def standings(led: Ledger) -> dict[str, int]:
    """How many percent of the other posts of its account on that platform each post beats, all of them 72 hours old. A post
    whose numbers nobody read at that age is not in it, and neither is one without another to compare it with."""
    pools: dict[tuple[str, Platform], dict[str, float]] = defaultdict(dict)
    for post in led.posts.values():
        if (score := score_at(post)) is not None:
            pools[post.account, post.platform][post.id] = score
    found: dict[str, int] = {}
    for pool in pools.values():
        ranked = sorted(pool.values())
        others = len(ranked) - 1
        if others:
            found |= {pid: round(100 * bisect_left(ranked, score) / others) for pid, score in pool.items()}
    return found


def _captured_offsets(post: Post) -> set[str]:
    return {row["offset"] for row in post.metrics_series}


def record_metrics(
    led: Ledger,
    post_id: str,
    metrics: Mapping[str, float | None],
    *,
    offset: str | None = None,
    captured_at: str | None = None,
) -> Ledger:
    """Write down what a platform counts for a post. The first numbers make a published post `analyzed`, and it stays so
    while more come. A count that did not come this time keeps its last value. With `offset`, an age of the cadence, the row
    is kept in `metrics_series` too, once for each. A post in any other state is left alone."""
    post = led.posts[post_id]
    if post.state not in (PostState.published, PostState.analyzed):
        return led
    post.metrics = {**post.metrics, **{name: n for name, n in metrics.items() if n is not None}}
    if offset is not None and offset not in _captured_offsets(post):
        row = {**post.metrics, "offset": offset, "captured_at": captured_at}
        post.metrics_series = [*post.metrics_series, cast("MetricsRow", row)]
    if post.state is PostState.published:
        led.set_post_state(post.id, PostState.analyzed)
    return led


def read_numbers(cfg: Config, posts: Iterable[Post]) -> tuple[list[NumbersRow], dict[str, AuthError]]:
    """What the providers count for these posts, one row per post, and the logins that were refused. Each provider of a
    channel (accounts.json `backends`) is asked on its own, so a refused key costs only the numbers behind it. A post on a
    channel that is not connected is not asked about, and none is while accounts.json cannot be read."""
    accounts, err = load_accounts_safe(cfg)
    if err:
        get_logger(cfg)("backend_route", "accounts", "load_failed", err=err)
    behind: dict[str, list[Post]] = {}
    for p in posts:
        if p.submission_id and (provider := accounts.effective_provider(p.account, p.platform)):
            behind.setdefault(provider, []).append(p)
    rows: list[NumbersRow] = []
    refused: dict[str, AuthError] = {}
    for provider, mine in behind.items():
        try:
            rows += get_provider(provider).numbers(cfg, mine)
        except AuthError as exc:
            refused[exc.login] = exc
    return rows, refused


def pull_metrics(led: Ledger, cfg: Config, rows: Iterable[NumbersRow], *, now: datetime | None = None) -> Ledger:
    """Write each row down at the post it belongs to, found by what the provider calls it. The numbers that a post has when
    an age of the cadence has just passed are kept for that age."""
    now = now or cfg.host.now()
    live = [p for p in led.posts.values() if p.state in (PostState.published, PostState.analyzed)]
    known = [p for p in live if is_real_submission_id(p.submission_id)]
    log = get_logger(cfg)
    if len(known) < len(live):  # sent by hand: nobody reports their numbers
        log("track", "-", "no_provider_id", posts=len(live) - len(known))
    by_sub: dict[str | None, Post] = {}
    for p in known:
        by_sub[p.submission_id] = p
        if p.media_id:
            by_sub.setdefault(p.media_id, p)  # a Zernio row may match by the platform's own id
    for row in rows:
        post = by_sub.get(row["postSubmissionId"])
        if post is not None:
            off = due_offset(post.published_at, _captured_offsets(post), now)
            record_metrics(
                led,
                post.id,
                row["metrics"],
                offset=off,
                captured_at=(iso_z(now) if off else None),
            )
    return led
