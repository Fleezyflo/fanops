"""What the Results page shows: the posts that went out, are on their way or failed, why they failed, how each stands
among its account's posts, and each account's followers. Pure (no HTTP/Flask)."""

from __future__ import annotations

import json
import statistics
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, timedelta, tzinfo
from typing import TypedDict

from fanops.caption_compose import caption_shown
from fanops.config import Config
from fanops.errors import ErrorKind
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Post, PostState, is_real_submission_id, kept_by
from fanops.shapes import as_object
from fanops.studio.views_common import clip_source_of, hook_for_post, name_of_batch
from fanops.text import safe_public_url
from fanops.timeutil import operator_local_day, parse_iso
from fanops.track import row_at, standings

EXPOSURE_STATES = frozenset(
    {
        PostState.awaiting_approval,
        PostState.queued,
        PostState.published,
        PostState.analyzed,
        PostState.needs_reconcile,
        PostState.submitting,
        PostState.submitted,
    }
)


@dataclass
class PostedRow:
    post_id: str
    clip_id: str
    account: str
    platform: str
    caption: str
    public_url: str | None
    scheduled_time: str | None
    standing: int | None  # how many percent of its account's other posts it beats (`track.standings`)
    published_at: str | None = None  # content-lifecycle Phase 3: the TRUE publish time; group_posted_by_day
    # keys on this (falls back to scheduled_time for pre-v3/in-flight rows).
    saves: float | None = None  # what the platform counts for it now; None where it does not say
    shares: float | None = None
    reach: float | None = None
    batch_id: str | None = None  # Face 5: denormalized Post.batch_id (None == ungrouped)
    batch_title: str | None = None  # Batch.name via led.get_batch (None when unbatched/dangling)
    variant_hook: str | None = None  # the on-screen hook
    sibling_count: int | None = None  # how many rows show the same clip (`lineage_stats`)
    rank: int | None = None  # and its place among them: 1 for the one that stands highest, ties share it
    # How the post stands (classify_post_delivery): 'live' for one that is out, else 'inflight' or 'failed'. From the
    # row's own state, never from whether publishing is on right now.
    posted_via: str = ""
    submission_id: str | None = None  # inflight rows: backend id awaiting permalink
    error_reason: str | None = None  # inflight/failed: last reconcile error (truncated in UI)
    raw_state: str | None = None  # ledger PostState.value for detail rows
    failure_kind: str | None = None  # failed rows: one of _FAILURE_KINDS
    is_archived: bool = False  # R2: row from 06_published/ supplement (read-only, no repost/crosspost)
    inflight_headline: str = ""
    kept: str = ""  # `2 shares, 1 save` (`models.kept_by`); while it is empty the row leads with the three below
    views: float | None = None
    avg_watch_ms: float | None = None
    completion_pct: float | None = None


_FAILURE_KINDS = ("rate_limit", "oversize", "bad_payload", "transient", "auth", "unknown")
# auth is deliberately NOT retryable: a dead channel credential re-fails every attempt until the
# operator reconnects the account, so retry skipping it is the honest affordance.
RETRYABLE_FAILURES = frozenset({"rate_limit", "oversize", "bad_payload", "transient", "unknown"})


_FAILURE_LABELS = {
    "rate_limit": "Rate limited",
    "oversize": "Too large",
    "bad_payload": "Bad upload",
    "transient": "Network blip",
    "auth": "Reconnect account",
    "unknown": "Failed",
}


def failure_label(kind: str | None) -> str:
    return _FAILURE_LABELS.get(kind or "", "Failed")


def operator_error(msg: str | None, *, kind: str | None = None) -> str:
    """Plain-language error for Studio surfaces — no backend names, ids, or status dumps.

    Failure bucketing is NOT done here (MOL-781): pass `kind=` from Post.error_kind / classify_failure.
    Without kind, this is display-only cleanup of raw prose (strip backend tags, truncate)."""
    if kind:
        return failure_label(kind)
    if not msg:
        return ""
    clean = msg.strip()
    low = clean.lower()
    if low.startswith("zernio "):
        rest = clean.split(None, 1)[-1] if " " in clean else ""
        if rest[:3].isdigit():
            tail = rest.split(None, 1)[-1] if " " in rest else ""
            return operator_error(tail) if tail else "Platform error."
        return operator_error(rest) if rest else "Platform error."
    return (clean[:97] + "…") if len(clean) > 100 else clean


def classify_failure(post: Post) -> str:
    """Bucket a failed/error post from its typed error_kind (MOL-781). Untyped rows → unknown."""
    kind = getattr(post, "error_kind", None)
    if kind is None:
        return "unknown"
    val = kind.value if isinstance(kind, ErrorKind) else str(kind)
    return val if val in _FAILURE_KINDS else "unknown"


class FailureRollup(TypedDict):
    total: int
    buckets: dict[str, int]


class BatchRollup(TypedDict):
    posted: int
    standing: int | None


def failure_rollup(
    led: Ledger, *, account: str | None = None, batch: str | None = None, source: str | None = None
) -> FailureRollup:
    """Read-only counts of failed/error posts by classify_failure bucket.

    T2.7: the scope kwargs mirror `posted_library`'s account/batch/source filters EXACTLY (same fields, same
    comparisons) so the Posted page's failure chips count the SAME rows the library beside them lists — the
    rollup was whole-ledger next to a filtered list, an unlabelled global posing as the page's total. All three
    default None -> whole-ledger, so a kwarg-less call is byte-identical (home status, delivery_audit)."""
    buckets: dict[str, int] = dict.fromkeys(_FAILURE_KINDS, 0)
    for p in led.posts.values():
        if p.state not in (PostState.failed, PostState.error):
            continue
        if account is not None and p.account != account:
            continue
        if batch is not None and p.batch_id != batch:
            continue
        if source is not None and clip_source_of(led, p.parent_id) != source:
            continue
        buckets[classify_failure(p)] += 1
    return {"total": sum(buckets.values()), "buckets": buckets}


def classify_post_delivery(post: Post) -> str:
    """Unified delivery label for Schedule, Posted, Home, spine: live | inflight | failed | queued | awaiting, or the
    state's own name. A published row always has its link (`Post._enforce_published_url_invariant`)."""
    st = post.state
    if st is PostState.awaiting_approval:
        return "awaiting"
    if st in (PostState.failed, PostState.error):
        return "failed"
    if st in (PostState.needs_reconcile, PostState.submitting, PostState.submitted):
        return "inflight"
    if st in (PostState.published, PostState.analyzed):
        return "live"
    return st.value


def inflight_headline(post: Post) -> str:
    if is_real_submission_id(getattr(post, "submission_id", None)):
        return "Waiting for link"
    return "No backend id — cannot fetch a link"


def posted_library(
    led: Ledger,
    cfg: Config,
    *,
    account: str | None = None,
    batch: str | None = None,
    delivery: str | None = None,
    failure_kind: str | None = None,
    source: str | None = None,
) -> list[PostedRow]:
    """The Posted library: shipped + in-flight + failed rows, filterable by delivery class (live /
    inflight / failed). Default (delivery=None) shows terminal shipped rows only — inflight and
    failed are opt-in via the tab filters. Lock-free read."""
    if delivery == "inflight":
        posts = [
            p
            for p in led.posts.values()
            if p.state in (PostState.needs_reconcile, PostState.submitting, PostState.submitted)
        ]
    elif delivery == "failed":
        posts = [p for p in led.posts.values() if p.state in (PostState.failed, PostState.error)]
    elif delivery == "all":
        posts = [
            p
            for p in led.posts.values()
            if p.state
            in (
                PostState.published,
                PostState.analyzed,
                PostState.needs_reconcile,
                PostState.submitting,
                PostState.submitted,
                PostState.failed,
                PostState.error,
            )
        ]
    else:
        posts = [p for p in led.posts.values() if p.state in (PostState.published, PostState.analyzed)]
    if account is not None:
        posts = [p for p in posts if p.account == account]
    if batch is not None:  # Face 5: per-batch filter
        posts = [p for p in posts if p.batch_id == batch]
    if failure_kind:
        posts = [p for p in posts if classify_failure(p) == failure_kind]
    if source is not None:
        posts = [p for p in posts if clip_source_of(led, p.parent_id) == source]

    def _key(p: Post) -> tuple[int, str]:
        at = p.published_at or p.scheduled_time  # as `group_posted_by_day`
        dt = parse_iso(at) if at else None
        return (1, dt.isoformat()) if dt is not None and dt.tzinfo is not None else (0, "")

    posts.sort(key=_key, reverse=True)  # reverse: latest aware time first; unscheduled (key[0]=0) last
    standing = standings(led)
    return [
        PostedRow(
            post_id=p.id,
            clip_id=p.parent_id,
            account=p.account,
            platform=p.platform.value,
            caption=caption_shown(cfg, led, p),
            public_url=p.public_url,
            scheduled_time=p.scheduled_time,
            standing=standing.get(p.id),
            published_at=p.published_at,
            saves=p.metrics.get("saves"),
            shares=p.metrics.get("shares"),
            reach=p.metrics.get("reach"),
            batch_id=p.batch_id,
            batch_title=name_of_batch(led, p.batch_id),
            variant_hook=hook_for_post(led, p) or None,
            posted_via=classify_post_delivery(p),
            submission_id=p.submission_id,
            error_reason=(p.error_reason or "")[:120] or None,
            raw_state=p.state.value,
            failure_kind=classify_failure(p) if p.state in (PostState.failed, PostState.error) else None,
            inflight_headline=inflight_headline(p),
            kept=kept_by(p.metrics),
            views=p.metrics.get("views"),
            avg_watch_ms=p.metrics.get("averageWatchTime"),
            completion_pct=p.metrics.get("completionRate"),
        )
        for p in posts
    ]


def posted_archive_rows(cfg: Config, *, ledger_ids: set[str] | None = None) -> list[PostedRow]:
    """Read-only supplement: day-bucketed 06_published/*.json records not already in the ledger. FAIL-OPEN. A record
    without a link is no post that went out (`Post._enforce_published_url_invariant` refuses such a row): not shown."""
    skip = ledger_ids or set()
    out: list[PostedRow] = []
    root = cfg.published
    try:
        if not root.is_dir():
            return []
        paths = sorted(root.rglob("*.json"))
    except OSError as exc:
        get_logger(cfg)("posted_archive", "-", "glob_error", err=str(exc)[:160])
        return []
    for ap in paths:
        try:
            rec = json.loads(ap.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            get_logger(cfg)("posted_archive", "-", "parse_error", path=str(ap)[-80:], err=str(exc)[:120])
            continue
        pid = rec.get("post_id") or ap.stem
        url = safe_public_url(rec.get("public_url"))
        if pid in skip or url is None:
            continue
        out.append(
            PostedRow(
                post_id=pid,
                clip_id=rec.get("clip_id") or "",
                account=rec.get("account") or "",
                platform=rec.get("platform") or "",
                caption=rec.get("caption") or "",
                public_url=url,
                scheduled_time=rec.get("scheduled_time"),
                standing=None,
                published_at=rec.get("published_at"),
                posted_via="live",
                is_archived=True,
            )
        )
    return out


def posted_batch_rollup(rows: list[PostedRow]) -> BatchRollup | None:
    """How a batch did: how many of its posts are out, and how they stand on average, each in its own account."""
    if not rows:
        return None
    standing = [r.standing for r in rows if r.standing is not None]
    return {"posted": len(rows), "standing": round(statistics.mean(standing)) if standing else None}


def lineage_stats[Row: (PostedRow, LiftRow)](rows: list[Row]) -> list[Row]:
    """The rows, each with how many of them show the same clip and its place among those. A post that is not compared yet
    counts as one of them and has no place."""
    clips: dict[str, list[Row]] = {}
    for r in rows:
        clips.setdefault(r.clip_id, []).append(r)

    def placed(r: Row) -> Row:
        same = clips[r.clip_id]
        ahead = [o for o in same if r.standing is not None and o.standing is not None and o.standing > r.standing]
        return replace(r, sibling_count=len(same), rank=None if r.standing is None else 1 + len(ahead))

    return [placed(r) if r.clip_id else r for r in rows]


def metric_peaks(rows: list[PostedRow] | list[LiftRow]) -> dict[str, float | None]:
    """The largest number in each column, which the bars beside the numbers are drawn against."""
    columns = ("saves", "shares", "likes", "views", "reach")
    return {k: max((v for r in rows if (v := getattr(r, k, None)) is not None), default=None) for k in columns}


def bar_pct(value: float | str | None, peak: float | None) -> int:
    """S6 — a 0..100 bar width for `value` against the column `peak` (from metric_peaks). 0 when either is
    missing or peak<=0; clamped to [0,100]. Fail-safe — never raises into a template."""
    try:
        if value is None or peak is None or peak <= 0:
            return 0
        return max(0, min(100, round(float(value) / float(peak) * 100)))
    except (TypeError, ValueError):
        return 0


def group_posted_by_day(rows: list[PostedRow], zone: tzinfo) -> list[tuple[str, list[PostedRow]]]:
    """The rows by the day in `zone` on which each went out (its scheduled day while it is on its way), the newest day
    first, those without one last as "undated". Within a day they keep their order."""

    def _day(r: PostedRow) -> str:
        ts = r.published_at or r.scheduled_time
        at = parse_iso(ts) if ts else None
        return at.astimezone(zone).date().isoformat() if at and at.tzinfo else "undated"

    by_day: dict[str, list[PostedRow]] = {}
    for r in rows:
        by_day.setdefault(_day(r), []).append(r)
    days = sorted((d for d in by_day if d != "undated"), reverse=True)
    if "undated" in by_day:
        days.append("undated")
    return [(d, by_day[d]) for d in days]


@dataclass
class LiftRow:
    """A post with a hook, and its numbers when it was 72 hours old."""

    variant_hook: str
    account: str
    platform: str
    standing: int
    at: str | None
    saves: float | None
    shares: float | None
    likes: float | None
    views: float | None
    clip_id: str
    sibling_count: int | None = None  # as in `PostedRow`
    rank: int | None = None


def lift_rows(led: Ledger, *, account: str | None = None) -> list[LiftRow]:
    """The posts with a hook that can be compared, the one that stands highest in its account first."""
    rows: list[LiftRow] = []
    for pid, standing in standings(led).items():
        post = led.posts[pid]
        hook, then = hook_for_post(led, post), as_object(row_at(post))
        if hook and account in (None, post.account):
            rows.append(
                LiftRow(
                    hook,
                    post.account,
                    post.platform.value,
                    standing,
                    post.published_at or post.scheduled_time,
                    saves=then.get("saves"),
                    shares=then.get("shares"),
                    likes=then.get("likes"),
                    views=then.get("views"),
                    clip_id=post.parent_id,
                )
            )
    return sorted(rows, key=lambda r: (-r.standing, -(r.views or 0)))


CURVE_WIDTH, CURVE_HEIGHT = 320, 56


@dataclass(frozen=True)
class CurveDay:
    x: float
    said: str  # `2026-12-26: 1,204 followers, 2 posts`
    posts: int


@dataclass(frozen=True)
class FollowerCurve:
    """An account's followers since they were first counted, drawn `CURVE_WIDTH` wide and `CURVE_HEIGHT` high."""

    account: str
    count: int
    change: int
    since: str
    line: str  # the points of the SVG line
    days: list[CurveDay]


def follower_curves(led: Ledger, cfg: Config, *, account: str | None = None) -> list[FollowerCurve]:
    """One curve for each account, with every day since the first count and how many posts went out on it."""
    out = Counter(
        (p.account, operator_local_day(p.published_at, cfg.settings.FANOPS_OPERATOR_TZ))
        for p in led.posts.values()
        if p.published_at is not None
    )
    curves: list[FollowerCurve] = []
    for handle, counts in Ledger.followers(cfg).items():
        if account not in (None, handle):
            continue
        first, last = (date.fromisoformat(day) for day in (min(counts), max(counts)))
        low, high = min(counts.values()), max(counts.values())
        step = CURVE_WIDTH / max((last - first).days, 1)
        line: list[str] = []
        days: list[CurveDay] = []
        for n in range((last - first).days + 1):
            day = (first + timedelta(days=n)).isoformat()
            posts, said = out[handle, day], "not counted"
            if day in counts:
                said = f"{counts[day]:,} followers"
                line.append(f"{n * step:.1f},{CURVE_HEIGHT * (high - counts[day]) / max(high - low, 1):.1f}")
            days.append(CurveDay(n * step, f"{day}: {said}, {posts} post{'' if posts == 1 else 's'}", posts))
        now, before = counts[last.isoformat()], counts[first.isoformat()]
        curves.append(FollowerCurve(handle, now, now - before, first.isoformat(), " ".join(line), days))
    return curves
