"""What the Home page shows: the account tiles and the week ahead. And what stands above the workflow pages: how much
waits at each step and the one next thing to do, the counts of the chosen account, and where Review is best entered."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TypedDict

from fanops.config import Config
from fanops.errors import CONTROL_FILE_ERRORS, ControlFileError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import ClipState, Post, PostState
from fanops.personas import Personas
from fanops.studio.views import led_for_request
from fanops.studio.views_golive import GoLiveAccount, golive_accounts
from fanops.timeutil import parse_iso


@dataclass
class HomeStatus:
    """How much waits at each step, and the accounts."""

    counts: dict[str, int]
    accounts: list[GoLiveAccount]


def _queued_has_future_schedule(p: Post, now: datetime) -> bool:
    """True when a queued post has a strictly-future scheduled_time (not timeless / past-due)."""
    if not p.scheduled_time:
        return False
    try:
        return parse_iso(p.scheduled_time) > now
    except (ValueError, TypeError):
        return False


class Work(TypedDict):
    """How many posts of an account wait at each step."""

    awaiting: int
    scheduled: int
    failed: int
    inflight: int


class Handoff(TypedDict, total=False):
    """The account whose Review has most to decide. Empty when nothing waits."""

    account: str
    awaiting: int
    batch: str


def review_handoff(cfg: Config) -> Handoff:
    """Account with the most awaiting posts — Make → Review entry."""
    waiting = {handle: work["awaiting"] for handle, work in account_work_counts(cfg).items()}
    best_h = max(waiting, key=waiting.__getitem__, default=None)
    if best_h is None or not waiting[best_h]:
        return {}
    out: Handoff = {"account": best_h, "awaiting": waiting[best_h]}
    if batch := _fullest_batch(led_for_request(cfg), best_h):
        out["batch"] = batch
    return out


def _fullest_batch(led: Ledger, handle: str) -> str | None:
    """The batch holding most of the account's waiting posts. Counted off the worklist Review shows (`review_posts`):
    off a raw tally of states it could be a batch of retired clips, and the page it leads to would be empty."""
    waiting = Counter(p.batch_id for p in led.review_posts() if p.account == handle and p.batch_id)
    return waiting.most_common(1)[0][0] if waiting else None


class LostClip(TypedDict):
    clip_id: str
    moment_id: str
    window: str


def zero_post_clips(cfg: Config) -> list[LostClip]:
    """Captioned/queued clips with no Post born — the silent crosspost drop surfaced for Home."""
    led = led_for_request(cfg)
    posted = {p.parent_id for p in led.posts.values()}
    out: list[LostClip] = []
    for clip in led.clips.values():
        if clip.state not in (ClipState.queued, ClipState.captioned):
            continue
        if clip.id in posted:
            continue
        mom = led.moments.get(clip.parent_id)
        out.append(
            {
                "clip_id": clip.id,
                "moment_id": clip.parent_id,
                "window": f"{int(mom.start)}–{int(mom.end)}" if mom else "—",
            }
        )
    return out[:5]


def metrics_stale_hint(cfg: Config) -> bool:
    """True when posts are out and no numbers have come back for most of them."""
    if not cfg.settings.FANOPS_LIVE:
        return False
    led = led_for_request(cfg)
    live = led.posts_in_state(PostState.published) + led.posts_in_state(PostState.analyzed)
    if len(live) < 2:
        return False
    thin = sum(1 for p in live if not p.metrics)
    return thin >= max(1, len(live) // 2)


def review_nav_params(cfg: Config, account: str | None = None) -> dict[str, str]:
    """Where a link into Review leads: the account, and the batch with most of its waiting posts."""
    out: dict[str, str] = {}
    h, batch = account, None
    if not h:
        handoff = review_handoff(cfg)
        h = handoff.get("account")
        batch = handoff.get("batch")
    if h:
        out["account"] = h
        if batch is None:
            batch = _fullest_batch(led_for_request(cfg), h)
    if batch:
        out["batch"] = batch
    return out


def account_work_counts(cfg: Config) -> dict[str, Work]:
    """Per-handle work queue counts for Home rows and the account session bar."""
    out: defaultdict[str, Work] = defaultdict(lambda: Work(awaiting=0, scheduled=0, failed=0, inflight=0))
    try:
        led = led_for_request(cfg)
        now = cfg.host.now()
        # awaiting stays the owned worklist predicate (can_promote); scheduled is a time predicate on
        # queued rows — neither is a pure PostState census. inflight/failed read Ledger.state_histogram.
        for p in led.posts.values():
            h = p.account
            if p.state is PostState.awaiting_approval and led.can_promote(p):
                out[h]["awaiting"] += 1
            elif p.state is PostState.queued and _queued_has_future_schedule(p, now):
                out[h]["scheduled"] += 1
        for h in {p.account for p in led.posts.values()}:
            hist = led.state_histogram(account=h)
            inflight = hist[PostState.needs_reconcile] + hist[PostState.submitting] + hist[PostState.submitted]
            failed = hist[PostState.failed] + hist[PostState.error]
            if inflight:
                out[h]["inflight"] = inflight
            if failed:
                out[h]["failed"] = failed
    except ControlFileError as exc:  # the frame of the page that says so also asks for these counts
        get_logger(cfg)("home", "-", "work_counts_unreadable", level="warning", err=str(exc)[:160])
    return dict(out)


def home_status(cfg: Config) -> HomeStatus:
    """The numbers of the workflow bar, counted by the ledger's file (`Ledger.counts`), and the accounts."""
    n = Ledger.counts(cfg)
    posted = n.posts[PostState.published] + n.posts[PostState.analyzed]
    counts = {
        "sources": n.videos,
        "awaiting": len({post.clip for post in n.waiting}),
        "scheduled": n.posts[PostState.queued],
        "inflight": n.posts[PostState.needs_reconcile] + n.posts[PostState.submitting] + n.posts[PostState.submitted],
        "live_trackable": posted,
        "failed": n.posts[PostState.failed],
        "posted": posted,
    }
    return HomeStatus(counts=counts, accounts=golive_accounts(cfg))


_HOME_CAL_COLORS = ("#4a9e8e", "#c85a7a", "#5888dd", "#e6a23c", "#6c8ebf", "#d74a4a", "#8bc34a", "#f90")


class AccountTile(TypedDict):
    handle: str
    channels: list[str]
    persona: str
    followers: int | str  # "—" until they were counted
    posted_total: int
    awaiting: int


def home_accounts_panel(cfg: Config) -> list[AccountTile]:
    """Compact account tiles for Home: handle, platforms, persona, followers, posted total, awaiting badge."""
    accounts = golive_accounts(cfg)
    wc = account_work_counts(cfg)
    personas = None
    try:
        personas = Personas.load(cfg)
    except CONTROL_FILE_ERRORS as exc:
        get_logger(cfg)("home", "-", "personas_load_error", err=str(exc)[:120])
    posted_by: dict[str, int] = {}
    counted: dict[str, dict[str, int]] = {}
    try:
        counted = Ledger.followers(cfg)
        for p in led_for_request(cfg).posts.values():
            if p.state in (PostState.published, PostState.analyzed):
                posted_by[p.account] = posted_by.get(p.account, 0) + 1
    except ControlFileError as exc:
        get_logger(cfg)("home", "-", "posted_total_error", err=str(exc)[:120])
    out: list[AccountTile] = []
    for a in accounts:
        persona_name = "no persona"
        if personas and a.persona_id:
            pr = personas.get(a.persona_id)
            if pr and pr.name:
                persona_name = pr.name
        elif a.persona:
            persona_name = a.persona
        out.append(
            {
                "handle": a.handle,
                "channels": [ch.platform for ch in a.channels],
                "persona": persona_name,
                "followers": next(reversed(counted.get(a.handle, {}).values()), "—"),
                "posted_total": posted_by.get(a.handle, 0),
                "awaiting": wc[a.handle]["awaiting"] if a.handle in wc else 0,
            }
        )
    return out


class CalendarPost(TypedDict):
    time: str
    account: str
    platform: str
    color: str
    title: str


class CalendarDay(TypedDict):
    date: str
    posts: list[CalendarPost]


def home_week_calendar(cfg: Config) -> dict[str, list[CalendarDay]]:
    """Rolling 7-day columns of future-scheduled queued posts in the operator's time zone."""
    zone = cfg.settings.FANOPS_OPERATOR_TZ
    now = cfg.host.now()
    today = cfg.host.now().astimezone(zone).date()
    day_keys = [(today + timedelta(days=i)).isoformat() for i in range(7)]
    buckets: dict[str, list[CalendarPost]] = {d: [] for d in day_keys}
    try:
        for p in led_for_request(cfg).posts.values():
            if p.state is not PostState.queued or not p.scheduled_time:
                continue
            dt = parse_iso(p.scheduled_time)
            if dt.tzinfo is None or dt <= now:
                continue
            local = dt.astimezone(zone)
            dkey = local.date().isoformat()
            if dkey not in buckets:
                continue
            plat = p.platform.value
            color = _HOME_CAL_COLORS[hash(p.account) % len(_HOME_CAL_COLORS)]
            buckets[dkey].append(
                {
                    "time": local.strftime("%H:%M"),
                    "account": p.account,
                    "platform": plat,
                    "color": color,
                    "title": f"{local.strftime('%H:%M')} · {p.account} · {plat}",
                }
            )
        for posts in buckets.values():
            posts.sort(key=lambda x: x["time"])
    except ControlFileError as exc:
        get_logger(cfg)("home", "-", "week_calendar_error", err=str(exc)[:120])
    return {"days": [{"date": d, "posts": buckets[d]} for d in day_keys]}


@dataclass
class SpineStage:
    """One page on the way of a clip, as the strip on top of the pages shows it."""

    key: str  # 'make' | 'review' | 'schedule' | 'posted'
    label: str
    endpoint: str  # the rail endpoint this stage links to
    count: int  # the stage's headline number (sources/awaiting/scheduled/posted)
    state: str  # 'active' (you-are-here) | 'done' | 'todo'
    severity: str | None = None  # warn | info | danger — stage badge emphasis


@dataclass
class WorkflowSpine:
    """The way of a clip through the pages, and what to do next."""

    stages: list[SpineStage]  # always Make→Review→Schedule→Posted
    next_label: str | None  # the one next-action sentence ("Review 4 clips")
    next_endpoint: str | None  # where it points; None == "caught up", no CTA
    here: str | None  # the current stage key (from the active tab), else None
    inflight: int = 0  # needs_reconcile + submitting (Schedule severity)
    blocked_gates: int = 0  # the questions to the model that wait
    next_params: dict[str, str] = field(default_factory=dict[str, str])  # extra url_for kwargs for the next CTA


_SPINE_ORDER = (
    ("make", "Make", "run_panel"),
    ("review", "Review", "review"),
    ("schedule", "Schedule", "schedule"),
    ("posted", "Posted", "posted"),
)


def build_spine(
    *,
    counts: Mapping[str, int],
    has_accounts: bool,
    here: str | None,
    inflight: int = 0,
    blocked_gates: int = 0,
    next_params: dict[str, str] | None = None,
) -> WorkflowSpine:
    """Pure: turn the Home counts into the Make→Review→Schedule→Posted stepper. Stage badges carry
    severity when blocked (Make), awaiting>20 (Review), or inflight>0 (Schedule)."""
    src = counts.get("sources", 0)
    awaiting = counts.get("awaiting", 0)
    queued = counts.get("scheduled", 0)
    posted = counts.get("posted", 0)
    failed = counts.get("failed", 0)
    live_trackable = counts.get("live_trackable", 0)
    done = {
        "make": src > 0,
        "review": awaiting == 0 and (queued > 0 or posted > 0),
        "schedule": posted > 0,
        "posted": live_trackable > 0,
    }
    sched_count = queued + inflight
    nums = {"make": src, "review": awaiting, "schedule": sched_count, "posted": live_trackable}
    sev = {
        "make": "danger" if blocked_gates else None,
        "review": "warn" if awaiting > 20 else None,
        "schedule": "info" if inflight else None,
        "posted": "danger" if failed else None,
    }
    stages = [
        SpineStage(
            key=k,
            label=lbl,
            endpoint=ep,
            count=nums[k],
            state=("active" if k == here else ("done" if done[k] else "todo")),
            severity=sev[k],
        )
        for k, lbl, ep in _SPINE_ORDER
    ]
    if not has_accounts:
        n = ("Connect an account to begin", "golive_view")
    elif src == 0:
        n = ("Add footage to get started", "run_panel")
    elif blocked_gates:
        n = (f"{blocked_gates} question{'s' if blocked_gates != 1 else ''} to the model waiting", "library")
    elif awaiting > 0:
        n = (f"Review {awaiting} clip{'s' if awaiting != 1 else ''}", "review")
    elif queued > 0 or inflight:
        n = (
            f"Schedule {queued} post{'s' if queued != 1 else ''}" + (f" · {inflight} in flight" if inflight else ""),
            "schedule",
        )
    elif failed > 0:
        n = (f"{failed} post{'s' if failed != 1 else ''} failed — open recovery", "posted")
    elif live_trackable > 0:
        n = ("You're all caught up", None)
    else:
        n = ("Run a pass in Make", "run_panel")
    return WorkflowSpine(
        stages=stages,
        next_label=n[0],
        next_endpoint=n[1],
        here=here,
        inflight=inflight,
        blocked_gates=blocked_gates,
        next_params=next_params or {},
    )
