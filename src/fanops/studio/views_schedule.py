"""What the Schedule page shows: the approved posts, what is on its way, whether a post can go out, and the calendar.
Pure (no HTTP/Flask)."""

from __future__ import annotations

import calendar as _cal
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fanops.accounts import Accounts
from fanops.caption_compose import send_caption, send_hold
from fanops.config import Config
from fanops.crosspost import REUSABLE_CLIP_STATES
from fanops.errors import ControlFileError, ErrorKind
from fanops.ledger import Ledger
from fanops.models import Post, PostState
from fanops.post.compress import media_path_for_post, publish_backend_for_post, upload_cap_bytes
from fanops.schedule import imminent
from fanops.studio.views_common import (
    RECENT_WINDOW_HOURS,
    account_color_hue,
    clip_source_of,
    hook_for_post,
    name_of_batch,
)
from fanops.studio.views_posted import EXPOSURE_STATES, classify_post_delivery, inflight_headline
from fanops.tag_line import Reads, load_reads
from fanops.timeutil import aware_utc, is_scheduled_due, iso_z, parse_iso

logger = logging.getLogger(__name__)


def tag_exposure(led: Ledger, cfg: Config) -> dict[str, list[tuple[str, int]]]:
    """How often each account's posts carry each tag: those that are out, and those that go out as things stand. A post
    that is held carries none."""
    reads, now = None, cfg.host.now()
    counts: dict[str, dict[str, int]] = {}
    for p in led.posts.values():
        if p.state not in EXPOSURE_STATES:
            continue
        bucket = counts.setdefault(p.account, {})
        if p.state in (PostState.awaiting_approval, PostState.queued):
            reads = reads if reads is not None else load_reads(cfg)
            if send_hold(cfg, led, p, reads=reads, now=now) is not None:
                continue
        _text, tags = send_caption(cfg, led, p, reads=reads, now=now)
        for t in tags:
            bucket[t] = bucket.get(t, 0) + 1
    return {h: sorted(tags.items(), key=lambda x: (-x[1], x[0])) for h, tags in counts.items()}


@dataclass
class ScheduleRow:
    post_id: str
    scheduled_time: str | None
    account: str
    platform: str
    clip_id: str
    state: str
    imminent: bool
    editable: bool
    integration_id: str = ""  # the provider's id of the channel that it goes to
    lane: str = ""  # due, upcoming, inflight or recent
    delivery: str = ""  # `classify_post_delivery`
    submission_id: str | None = None  # on its way: the provider's id of it
    error_reason: str | None = None  # why it failed, or what the last look at it said
    batch_id: str | None = None
    batch_title: str | None = None
    caption: str = ""
    variant_hook: str | None = None  # the hook on the picture
    # Whether it can go out as it is, and why not. Only for a post that can still be changed, and only for display.
    ready: bool | None = None
    ready_reason: str | None = None
    bad_schedule: bool = False  # its time cannot be read
    inflight_headline: str = ""  # on its way: what it waits for
    blocked_reason: str | None = None  # approved, but it will not go out: the account, a refused login, or `send_hold`


def publish_readiness(led: Ledger, post: Post, cfg: Config | None = None) -> tuple[bool, str]:
    """Whether a post can go out as it is, and why not: its clip has to be ready and on disk, and not over the
    provider's limit. It decides nothing, the pass does. 'unverified' when something cannot be read."""
    try:
        clip = led.clips.get(post.parent_id) if post.parent_id else None
        if clip is None:
            return (False, "source clip missing")
        if clip.state not in REUSABLE_CLIP_STATES:
            return (False, f"clip not shippable ({clip.state.value})")
        if not (clip.path and Path(clip.path).exists()):
            return (False, "clip file missing from disk")
        if cfg is not None:
            backend = publish_backend_for_post(cfg, post)
            cap = upload_cap_bytes(cfg, post, backend)
            if cap is not None:
                mp = media_path_for_post(cfg, led, post)
                if mp is not None:
                    try:
                        sz = mp.stat().st_size
                    except OSError:
                        sz = 0
                    if sz > cap:
                        mb = max(1, sz // (1024 * 1024))
                        cap_mb = max(1, cap // (1024 * 1024))
                        return (False, f"too large ({mb} MB > {cap_mb} MB cap) — auto-shrink on ship")
        return (True, "ready")
    except (ControlFileError, OSError) as exc:
        logger.warning("publish readiness check failed (unverified): %s", exc)
        return (False, "unverified")


_IN_FLIGHT = (PostState.needs_reconcile, PostState.submitting, PostState.submitted)


def _on_schedule(p: Post, since: datetime) -> bool:
    """Whether the Schedule page lists this post: approved, on its way, or out since `since`. One that is out and whose
    time nobody can read stays listed."""
    if p.state in (PostState.queued, *_IN_FLIGHT):
        return True
    if p.state not in (PostState.published, PostState.analyzed):
        return False
    at = aware_utc(p.scheduled_time)
    return at is None or at >= since


def _why_it_waits(led: Ledger, cfg: Config, p: Post, accounts: Accounts, reads: Reads, now: datetime) -> str | None:
    """Why an approved post will not go out at its time, if it will not."""
    if accounts.non_active_row(p.account) is not None:
        return "account not active — activate in Go Live"
    if p.error_kind is ErrorKind.auth:
        return p.error_reason
    return send_hold(cfg, led, p, reads=reads, now=now)


def _row(led: Ledger, cfg: Config, p: Post, accounts: Accounts, reads: Reads, now: datetime) -> ScheduleRow:
    soon, lane = imminent(p.scheduled_time, now), _schedule_lane(p, now)
    row = ScheduleRow(
        post_id=p.id,
        scheduled_time=p.scheduled_time,
        account=p.account,
        platform=p.platform.value,
        clip_id=p.parent_id,
        state=p.state.value,
        imminent=soon,
        editable=p.state is PostState.queued and not soon,
        integration_id=p.account_id,
        lane=lane,
        delivery=classify_post_delivery(p),
        submission_id=p.submission_id,
        error_reason=(p.error_reason or "")[:120] or None,
        batch_id=p.batch_id,
        batch_title=name_of_batch(led, p.batch_id),
        caption=send_caption(cfg, led, p, reads=reads, now=now)[0],
        variant_hook=hook_for_post(led, p) or None,
        bad_schedule=bool((p.scheduled_time or "").strip()) and aware_utc(p.scheduled_time) is None,
        inflight_headline=inflight_headline(p) if lane == "inflight" else "",
    )
    if row.editable:
        row.ready, row.ready_reason = publish_readiness(led, p, cfg)
    if p.state is PostState.queued:
        row.blocked_reason = _why_it_waits(led, cfg, p, accounts, reads, now)
    return row


def _by_time(row: ScheduleRow) -> tuple[int, str]:
    """What is on its way first, then by time, then what has no readable time."""
    if row.lane == "inflight":
        return (0, row.post_id)
    at = aware_utc(row.scheduled_time)
    return (1, iso_z(at)) if at else (2, row.scheduled_time or "")


def schedule_rows(
    led: Ledger,
    cfg: Config,
    *,
    now: datetime,
    account: str | None = None,
    batch: str | None = None,
    source: str | None = None,
) -> list[ScheduleRow]:
    """The approved posts, those on their way (needs_reconcile, submitting, submitted) and those that went out lately, of
    one account, batch or video when the page is filtered."""
    since = now - timedelta(hours=RECENT_WINDOW_HOURS)
    accounts, reads = Accounts.load(cfg), load_reads(cfg)  # one read of the tag files for every row's send decision
    rows = [
        _row(led, cfg, p, accounts, reads, now)
        for p in led.posts.values()
        if _on_schedule(p, since)
        and account in (None, p.account)
        and batch in (None, p.batch_id)
        and (source is None or clip_source_of(led, p.parent_id) == source)
    ]
    return sorted(rows, key=_by_time)


def _schedule_lane(p: Post, now: datetime) -> str:
    """Which part of the page a post is in: due, upcoming, inflight or recent."""
    if p.state in _IN_FLIGHT:
        return "inflight"
    if p.state in (PostState.published, PostState.analyzed):
        return "recent"
    if p.state is PostState.queued:
        if is_scheduled_due(p.scheduled_time, now):
            return "due"
        return "upcoming"
    return "upcoming"


@dataclass
class ScheduleLanes:
    due: list[ScheduleRow]
    upcoming: list[ScheduleRow]
    inflight: list[ScheduleRow]


def schedule_lanes(rows: list[ScheduleRow]) -> ScheduleLanes:
    """The rows by their part of the page, without the recent ones."""
    return ScheduleLanes(
        due=[r for r in rows if r.lane == "due"],
        upcoming=[r for r in rows if r.lane == "upcoming"],
        inflight=[r for r in rows if r.lane == "inflight"],
    )


@dataclass
class ScheduleCockpit:
    """What an account has on the schedule."""

    handle: str
    due: int = 0
    upcoming: int = 0
    inflight: int = 0
    next_time: str | None = None
    next_times: list[str] = field(default_factory=list[str])


@dataclass
class InflightWatchRow:
    post_id: str
    account: str
    platform: str
    state: str
    submission_id: str | None = None
    error_reason: str | None = None
    age_minutes: int = 0
    since_iso: str | None = None
    # A record that the provider named when it refused the post as a double. It may be this post or not, and only the
    # operator can tell, so the page never shows it as the post's own `submission_id`.
    reconcile_candidate_id: str | None = None
    inflight_headline: str = ""


def schedule_cockpit(led: Ledger, cfg: Config, account: str, *, now: datetime | None = None) -> ScheduleCockpit:
    """What each account has on the schedule: how many in each part, and the next slots."""
    now = now or cfg.host.now()
    rows = schedule_rows(led, cfg, now=now, account=account)
    due = sum(1 for r in rows if r.lane == "due" and r.editable)
    upcoming = sum(1 for r in rows if r.lane == "upcoming" and r.editable)
    inflight = sum(1 for r in rows if r.lane == "inflight")
    times: list[str] = []
    for r in rows:
        if not r.editable or r.lane == "inflight" or not r.scheduled_time:
            continue
        times.append(r.scheduled_time)

    def _sort_key(t: str) -> datetime:
        try:
            return parse_iso(t)
        except (ValueError, TypeError):
            return now

    times.sort(key=_sort_key)
    return ScheduleCockpit(
        handle=account,
        due=due,
        upcoming=upcoming,
        inflight=inflight,
        next_time=times[0] if times else None,
        next_times=times[:5],
    )


def inflight_watch(
    led: Ledger, cfg: Config, *, account: str | None = None, now: datetime | None = None
) -> list[InflightWatchRow]:
    """The posts that wait for their link, and for how many minutes."""
    now = now or cfg.host.now()
    out: list[InflightWatchRow] = []
    for p in led.posts.values():
        if p.state not in (PostState.needs_reconcile, PostState.submitting, PostState.submitted):
            continue
        if account and p.account != account:
            continue
        ts = getattr(p, "published_at", None) or p.scheduled_time
        age, since = 0, None
        if ts and (dt := parse_iso(ts)).tzinfo is not None:
            age = max(0, int((now - dt).total_seconds() // 60))
            since = ts
        out.append(
            InflightWatchRow(
                post_id=p.id,
                account=p.account,
                platform=p.platform.value,
                state=p.state.value,
                submission_id=p.submission_id,
                error_reason=(p.error_reason or "")[:80] or None,
                age_minutes=age,
                since_iso=since,
                reconcile_candidate_id=getattr(p, "reconcile_candidate_id", None),
                inflight_headline=inflight_headline(p),
            )
        )
    out.sort(key=lambda r: (-r.age_minutes, r.post_id))
    return out


@dataclass
class ScheduleChip:
    post_id: str
    account: str
    clip_id: str
    platform: str
    caption: str
    variant_hook: str | None
    time_hm: str  # HH:MM where the operator is. A drag to another day keeps it
    hue: int
    editable: bool
    lane: str
    scheduled_time: str  # UTC, for the form


@dataclass
class DayCell:
    date: str  # YYYY-MM-DD where the operator is
    in_month: bool
    is_past: bool
    is_today: bool
    chips: list[ScheduleChip]


@dataclass
class CalendarMonth:
    year: int
    month: int
    label: str
    weeks: list[list[DayCell]]
    prev_ym: str  # YYYY-MM
    next_ym: str
    month_param: str
    # How many posts the page shows, and how many lie in other months, the first of them in `offscreen_ym`: a month
    # without any says where they are.
    shown: int = 0
    offscreen: int = 0
    offscreen_ym: str | None = None


def _schedule_chip(row: ScheduleRow, cfg: Config, *, zone: ZoneInfo) -> ScheduleChip | None:
    if not row.scheduled_time or (dt := parse_iso(row.scheduled_time)).tzinfo is None:
        return None
    local = dt.astimezone(zone)
    return ScheduleChip(
        post_id=row.post_id,
        account=row.account,
        clip_id=row.clip_id,
        platform=row.platform,
        caption=row.caption,
        variant_hook=row.variant_hook,
        time_hm=local.strftime("%H:%M"),
        hue=account_color_hue(row.account),
        editable=row.editable,
        lane=row.lane,
        scheduled_time=row.scheduled_time,
    )


def schedule_calendar_month(
    rows: list[ScheduleRow],
    cfg: Config,
    *,
    year: int,
    month: int,
    account: str | None = None,
    now: datetime | None = None,
) -> CalendarMonth:
    """A month of the calendar, by the days where the operator is. `account` leaves out the others' posts."""
    now = now or cfg.host.now()
    zone = cfg.settings.FANOPS_OPERATOR_TZ
    today = now.astimezone(zone).date()
    chips_by_day: dict[str, list[ScheduleChip]] = {}
    shown = 0
    offscreen = 0
    offscreen_first: datetime | None = None
    for r in rows:
        if account is not None and r.account != account:
            continue
        chip = _schedule_chip(r, cfg, zone=zone)
        if chip is None:
            continue
        local = parse_iso(chip.scheduled_time).astimezone(zone)
        if local.year != year or local.month != month:
            offscreen += 1
            if offscreen_first is None or local < offscreen_first:
                offscreen_first = local
            continue
        shown += 1
        chips_by_day.setdefault(local.date().isoformat(), []).append(chip)
    for day_chips in chips_by_day.values():
        day_chips.sort(key=lambda c: c.time_hm)
    weeks_raw = _cal.monthcalendar(year, month)
    weeks: list[list[DayCell]] = []
    for week in weeks_raw:
        row_cells: list[DayCell] = []
        for day in week:
            if day == 0:
                row_cells.append(DayCell(date="", in_month=False, is_past=False, is_today=False, chips=[]))
                continue
            d = datetime(year, month, day, tzinfo=zone).date()
            dkey = d.isoformat()
            row_cells.append(
                DayCell(
                    date=dkey, in_month=True, is_past=d < today, is_today=d == today, chips=chips_by_day.get(dkey, [])
                )
            )
        weeks.append(row_cells)
    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
    label = datetime(year, month, 1).strftime("%B %Y")
    off_ym = f"{offscreen_first.year:04d}-{offscreen_first.month:02d}" if offscreen_first is not None else None
    return CalendarMonth(
        year=year,
        month=month,
        label=label,
        weeks=weeks,
        prev_ym=f"{prev_y:04d}-{prev_m:02d}",
        next_ym=f"{next_y:04d}-{next_m:02d}",
        month_param=f"{year:04d}-{month:02d}",
        shown=shown,
        offscreen=offscreen,
        offscreen_ym=off_ym,
    )


def schedule_bucket_split(led: Ledger, rows: list[ScheduleRow]) -> dict[str, dict[str, list[ScheduleRow]]]:
    """The rows without a time and those with one, each by the video they come from."""
    out: dict[str, dict[str, list[ScheduleRow]]] = {"untimed": {}, "timed": {}}
    for r in rows:
        bucket = "untimed" if not (r.scheduled_time or "").strip() else "timed"
        sid = clip_source_of(led, r.clip_id) or ""
        out[bucket].setdefault(sid, []).append(r)
    for b in out.values():
        for sid in b:
            b[sid].sort(key=lambda x: (x.scheduled_time or "", x.post_id))
    return out
