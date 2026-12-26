# src/fanops/tag_activity.py
"""Per-platform recent activity for candidate hashtags.

`recent_activity(platform, tag, ...)` answers "does this tag show measured recent activity on THAT
platform?" with the platform's own number, or `value=None` plus a typed reason. None is UNMEASURED,
never zero activity: 0.0 appears only where the platform itself stated a zero.

  instagram  hashtags.json (`hashtag_refresh.measure_instagram`): the most likes of a Reel posted under the name in
             the last 7 days (`current_top_reel_like_max_7d`), counted only while
             `current_top_reel_like_max_7d_at` is under 7 days old. Likes, not plays: Meta serves no plays on a
             hashtag's top media. A Reel-less sample proves nothing (MOL-691), so Instagram never yields 0.0.
  youtube    YouTube Data API v3 `search.list` (type=video, videoDuration=short, publishedAfter=now-7d,
             q="#tag"): `pageInfo.totalResults`, which Google documents as an approximation capped at
             1,000,000. The key rides the `x-goog-api-key` header only, never a URL.
  tiktok     One call per tag: the anonymous challenge-detail request TikTok's public tag page makes, with the
             tag's name. TikTok answers the tag's views (`statsV2.viewCount`, an exact digit string; the legacy
             `stats` block zeroes videoCount), and that number is the value, counted while the reading is under
             7 days old. 0.0 when TikTok says the tag does not exist (statusCode 10205). Undocumented endpoint;
             TikTok's terms forbid automated collection.

TikTok and YouTube observations live in 00_control/tag_activity.json, keyed platform -> tag, beside `holds`
(each platform's stop) and `sources` (each platform's last successful count; whether the measuring process
found a YouTube key). A tag is due with no record or once its reading is within `_RECOUNT_LEAD` of
expiring, so a healthy tag is counted again before it reads stale (`is_due`). A tag TikTok refuses, or answers
in a shape that is not data, is marked `failed` and waits `_FAILED_WAIT` while the pass goes on. A platform-wide failure, or
a pass in which every tag tried failed, writes no reading, logs a typed reason, and holds that platform for
`_hold_length`: a platform that did not answer (`unreachable`) is tried again after `RETRY_HOLD`, twice as long
after each retry that fails too, up to `LONG_HOLD`; a refusal, a limit or a changed shape waits `LONG_HOLD`. The next
successful count clears the hold."""

from __future__ import annotations

import re
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict, Unpack
from urllib.parse import quote

import requests

from fanops.config import Config
from fanops.controlio import file_lock, read_json, write_json_atomic
from fanops.errors import ControlFileError, LockBusyError
from fanops.hashtags import (
    LIKES,
    LIKES_AT,
    Failure,
    Measurement,
    artist_tag_norms,
    dedupe_norm,
    norm_tag,
    platform_number,
)
from fanops.log import Logger, get_logger, state
from fanops.shapes import as_object, is_object, objects
from fanops.source_tags_sidecar import has_catalog, load_catalog
from fanops.timeutil import aware_utc, iso_z

ACTIVITY_NAME = "tag_activity.json"
MAX_AGE = timedelta(days=7)  # "recent", and the re-measure cadence (operator ruling 2026-12-16)
_RECOUNT_LEAD = timedelta(days=1)  # a fresh reading is counted again this long before it expires
_FAILED_WAIT = timedelta(days=1)  # a tag whose own count failed is tried again this soon
LONG_HOLD = timedelta(hours=12)  # a refusing platform is left alone this long (hashtag_refresh cadence)
RETRY_HOLD = timedelta(minutes=30)  # a platform that did not answer is tried again this soon (`_hold_length`)
_PER_TICK = 4  # due tags per platform per unattended tick (keeps a tick short)
_TIKTOK_PACE_S = (1.0, 3.0)  # seconds between two TikTok requests
type Counted = Literal["tiktok", "youtube"]  # measured here; instagram is hashtag_refresh's
_PLATFORMS: tuple[Counted, ...] = ("tiktok", "youtube")
NAMES: dict[Counted, str] = {"tiktok": "TikTok", "youtube": "YouTube"}  # for display
# The unit of each platform's `recent_activity` value (the readers below), for display beside the number.
UNITS = {"instagram": "top-Reel likes (7d)", "tiktok": "tag views", "youtube": "short videos (7d, approx.)"}
_TIMEOUT_S = 20
_TIKTOK = "https://www.tiktok.com"
_YOUTUBE_SEARCH = "https://www.googleapis.com/youtube/v3/search"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.0 Safari/605.1.15"
)


class Reading(TypedDict, total=False):
    """What TikTok or YouTube said about a name. After a try without an answer it has `failed`."""

    measured_at: str
    views: float  # TikTok: of all time
    videos: float
    absent: bool  # TikTok has no such name
    videos_7d: float  # YouTube
    failed: Failure


class Hold(TypedDict):
    """A platform is not asked before `until`."""

    until: str
    reason: str
    since: str
    streak: int


class Origin(TypedDict, total=False):
    last_success_at: str
    key_missing: bool


class Store(TypedDict, total=False):
    """`tag_activity.json`."""

    tiktok: dict[str, Reading]
    youtube: dict[str, Reading]
    holds: dict[str, Hold]
    sources: dict[str, Origin]


class Stop(TypedDict):
    """A `Hold` whose times were read."""

    until: datetime
    reason: str
    since: datetime
    streak: int


class CountingSource(TypedDict):
    last_success_at: datetime | None  # None before the first successful count
    key_missing: bool  # YouTube: its last pass found no YOUTUBE_API_KEY


class CountSummary(TypedDict):
    fresh: int  # a positive number
    zero: int  # the platform's own zero
    due: int  # the measuring pass counts it now (`is_due`): never counted, or expired
    failed: int  # its last count failed, and the pass waits `_FAILED_WAIT` before it tries again
    expires_at: datetime | None  # when the oldest fresh reading expires
    retry_at: datetime | None  # the first failed name's next try


class Pass(TypedDict):
    """What a pass did on one platform."""

    measured: int
    due: int
    stopped: str | None  # why it ended early


class Activity(NamedTuple):
    value: float | None  # the platform's own recent-activity number; None = unmeasured
    reason: str | None  # typed reason when value is None
    measured_at: str | None


class Unmeasured(Exception):
    """A platform-wide stop. `reason` is a typed token (quota_exhausted, rate_limited, refused, unreachable,
    blocked, shape); `detail` names the platform's own word or status. Neither ever carries a credential."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail[:60]


class TagUnmeasured(Unmeasured):
    """One tag's own failure (`refused`, `shape`): marked on that tag (`_record_failure`); the pass goes on."""


def activity_path(cfg: Config) -> Path:
    """Where the counts are kept."""
    return cfg.control / ACTIVITY_NAME


def load_activity(cfg: Config) -> Store:
    """Read the store. Missing file -> {}. One that is torn or of another shape raises ControlFileError: it is not the same
    as none (load_measurements' rule)."""
    p = activity_path(cfg)
    return read_json(p, Store) if p.exists() else {}


def _fresh(raw: str | None, now: datetime) -> bool:
    ts = aware_utc(raw)
    return ts is not None and now - ts < MAX_AGE


def _count(v: object) -> float | None:
    """One TikTok counter: statsV2 sends exact digit strings. Anything else that is not a count is None."""
    if isinstance(v, str):
        s = v.strip()
        return float(int(s)) if s.isdigit() else None
    return platform_number(v)


def counting_stop(store: Store, plat: str) -> Stop | None:
    """The platform's recorded stop, else None. `_hold` writes it and the next successful count deletes it (`_record`), so it
    outlives `until` until counting works again."""
    held = store.get("holds", {}).get(plat)
    if held is None or not (until := aware_utc(held["until"])) or not (since := aware_utc(held["since"])):
        return None
    return Stop(until=until, reason=held["reason"], since=since, streak=held["streak"])


def counting_source(store: Store, plat: str) -> CountingSource:
    """What the measuring process recorded about the platform itself."""
    said = store.get("sources", {}).get(plat, {})
    return {"last_success_at": aware_utc(said.get("last_success_at")), "key_missing": said.get("key_missing", False)}


def _hold_length(why: str, streak: int) -> timedelta:
    """How long a stop lasts. `unreachable` is no answer at all or a 5xx, the network's word and not the platform's,
    so it waits `RETRY_HOLD`, doubling with each retry that fails too, up to `LONG_HOLD`. A refusal, a limit or a changed
    shape is the platform's own answer and waits the whole `LONG_HOLD`."""
    return min(LONG_HOLD, RETRY_HOLD * 2 ** (streak - 1)) if why == "unreachable" else LONG_HOLD


def lasting(stop: Stop | None, now: datetime) -> bool:
    """A stop that will not clear on its own soon, so the doctor fails it and every Studio page shows it: an answer
    whose shape changed (a code fix), a refusal or limit whose retry failed too (streak 2 or more), or a platform that
    has not answered for a whole `LONG_HOLD`."""
    if stop is None:
        return False
    if stop["reason"] == "unreachable":
        return now - stop["since"] >= LONG_HOLD
    return stop["reason"] == "shape" or stop["streak"] >= 2


def _active_hold(store: Store, plat: str, now: datetime) -> str | None:
    stop = counting_stop(store, plat)
    return stop["reason"] if stop is not None and now < stop["until"] else None


def _instagram(rec: Measurement | None, now: datetime) -> Activity:
    if rec is None:
        return Activity(None, "never_measured", None)
    at = rec.get("measured_at")
    if not _fresh(at, now):
        return Activity(None, "count_failed" if "failed" in rec else "stale", at)
    if likes := rec.get(LIKES):
        if (likes_at := rec.get(LIKES_AT)) is None:
            return Activity(None, "undated", at)
        if _fresh(likes_at, now):
            return Activity(likes, None, likes_at)
    return Activity(None, "no_recent_reel", at)


def _youtube(rec: Reading | None, now: datetime) -> Activity:
    if rec is None:
        return Activity(None, "never_measured", None)
    at = rec.get("measured_at")
    if not _fresh(at, now):
        return Activity(None, "stale", at)
    return Activity(rec["videos_7d"], None, at) if "videos_7d" in rec else Activity(None, "shape", at)


def _tiktok(rec: Reading | None, now: datetime) -> Activity:
    """0.0 for a name of which TikTok says that it does not exist."""
    if rec is None:
        return Activity(None, "never_measured", None)
    at = rec.get("measured_at")
    if not _fresh(at, now):  # no fresh reading: its last count failed, or it expired
        return Activity(None, "count_failed" if "failed" in rec else "stale", at)
    return Activity(rec["views"], None, at) if "views" in rec else Activity(None, "shape", at)


def recent_activity(
    platform: str, tag: str, *, store: Store, measurements: dict[str, Measurement], now: datetime
) -> Activity:
    """THE per-platform recent-activity read. Pure: load `store` (load_activity) and `measurements`
    (hashtags.load_measurements) once per batch. Units differ per platform — compare within one platform.
    An unmeasured tag on a held platform reports the hold's reason."""
    name = norm_tag(tag)
    if platform == "instagram":
        return _instagram(measurements.get(name), now)
    if platform == "tiktok":
        out = _tiktok(store.get("tiktok", {}).get(name), now)
    elif platform == "youtube":
        out = _youtube(store.get("youtube", {}).get(name), now)
    else:
        return Activity(None, "unsupported_platform", None)
    hold = _active_hold(store, platform, now) if out.value is None else None
    return Activity(None, hold, out.measured_at) if hold else out


def candidate_tags(cfg: Config) -> list[str]:
    """Clip-named candidates: the `catalog` of every video that has `catalog_at` (the nominator's
    output), artist-name tags removed, first-seen order."""
    banned = artist_tag_norms(cfg.settings.FANOPS_ARTIST_NAME)
    videos = load_catalog(cfg)
    named = [tag for sid in sorted(videos) if has_catalog(row := videos[sid]) for tag in row["catalog"]]
    return [tag for tag in dedupe_norm(named) if tag not in banned]


def is_due(rec: Measurement | Reading | None, now: datetime) -> bool:
    """THE re-measure predicate, on every platform: `_due` and `hashtag_refresh` select with it; `_record` and
    `_record_failure` re-check with it under the lock. Due with no record, or once its reading is within `_RECOUNT_LEAD` of expiring, so a healthy tag is
    counted again while its reading still counts and never reads stale. A tag whose last count failed waits
    `_FAILED_WAIT` (`failed.at`), so one bad tag is never retried first on every pass."""
    if rec is None:
        return True
    failed_at = _failed_at(rec)
    if failed_at is not None and now - failed_at < _FAILED_WAIT:
        return False
    at = aware_utc(rec.get("measured_at"))
    return at is None or now - at >= MAX_AGE - _RECOUNT_LEAD


def _failed_at(rec: Measurement | Reading) -> datetime | None:
    return aware_utc(rec["failed"]["at"]) if "failed" in rec else None


def count_summary(plat: Counted, names: Iterable[str], *, store: Store, now: datetime) -> CountSummary:
    """Where the counts of `names` on `plat` stand, each tag on its own reading (the platform's stop set aside)."""
    recs = store.get(plat, {})
    out = CountSummary(fresh=0, zero=0, due=0, failed=0, expires_at=None, retry_at=None)
    alone: Store = {"tiktok": store.get("tiktok", {}), "youtube": store.get("youtube", {})}
    for t in names:
        rec = recs.get(norm_tag(t))
        read = recent_activity(plat, t, store=alone, measurements={}, now=now)
        at = aware_utc(rec.get("measured_at")) if rec else None
        if read.value is not None:
            out["fresh" if read.value > 0 else "zero"] += 1
        elif is_due(rec, now):
            out["due"] += 1
        else:
            out["failed"] += 1
            if rec and (failed_at := _failed_at(rec)):
                again = failed_at + _FAILED_WAIT
                out["retry_at"] = min(out["retry_at"] or again, again)
        if at is not None and now - at < MAX_AGE:
            out["expires_at"] = min(out["expires_at"] or at + MAX_AGE, at + MAX_AGE)
    return out


def _due(store: Store, plat: Counted, tags: list[str], now: datetime) -> list[str]:
    """The tags `is_due` names: never-measured first (candidate order), then oldest measurement first."""
    recs = store.get(plat, {})
    due = [t for t in tags if is_due(recs.get(t), now)]
    never = [t for t in due if t not in recs]
    oldest = datetime.min.replace(tzinfo=UTC)
    measured = sorted(set(due) - set(never), key=lambda t: (aware_utc(recs[t].get("measured_at")) or oldest, t))
    return never + measured


@contextmanager
def _edit(cfg: Config) -> Generator[Store]:
    """Read-modify-write the store under its flock; the dict yielded is written back on clean exit."""
    with file_lock(cfg, cfg.control / (ACTIVITY_NAME + ".lock")):
        store = load_activity(cfg)
        yield store
        write_json_atomic(activity_path(cfg), store)


def _record(cfg: Config, plat: Counted, tag: str, obs: Reading, now: datetime) -> bool:
    """Persist one observation. Re-checks dueness under the lock with `is_due`, the predicate that selected
    the tag, so an overlapping pass never counts a tag twice. A written reading is the platform's latest success: the same transaction stamps `sources[plat]` with
    `last_success_at` and deletes `holds[plat]`, so the first success clears a stop with no race. True when
    written."""
    with _edit(cfg) as store:
        recs = store.setdefault(plat, {})
        if not is_due(recs.get(tag), now):
            return False
        recs[tag] = {"measured_at": iso_z(now), **obs}
        _set_source(store, plat, last_success_at=iso_z(now))
        store.get("holds", {}).pop(plat, None)
    return True


def _record_failure(cfg: Config, plat: Counted, tag: str, reason: str, now: datetime) -> None:
    """Mark one tag's failed count, `failed: {reason, at}`, keeping any reading it has: the tag waits
    `_FAILED_WAIT` (`is_due`) and reads `count_failed` once no fresh reading is left (`_tiktok`). Re-checks
    dueness under the lock, as `_record` does: a concurrent pass may have counted it already."""
    with _edit(cfg) as store:
        recs = store.setdefault(plat, {})
        if is_due(recs.get(tag), now):
            recs[tag] = {**recs.get(tag, {}), "failed": {"reason": reason, "at": iso_z(now)}}


def _hold(cfg: Config, plat: Counted, why: str, now: datetime) -> datetime:
    """Stop the platform for `_hold_length`, as {until, reason, since, streak}, and return when the stop ends. The
    streak counts retries that failed again: it grows only when this pass is the retry after the previous hold ran
    out, within one more `LONG_HOLD` plus `_FAILED_WAIT` (tags that each failed on their own wait `_FAILED_WAIT`, so
    their retry lands that long after the failure, past a window of one `LONG_HOLD`), keeping `since`. A hold still
    running is a concurrent pass's and is left alone; an older record that no success cleared starts a new streak.
    The next successful count deletes it (`_record`)."""
    with _edit(cfg) as store:
        prev = counting_stop(store, plat)
        if prev is not None and now < prev["until"]:
            return prev["until"]
        since, streak = now, 1
        if prev is not None and now < prev["until"] + LONG_HOLD + _FAILED_WAIT:
            since, streak = prev["since"], prev["streak"] + 1
        until = now + _hold_length(why, streak)
        holds = store.setdefault("holds", {})
        holds[plat] = {"until": iso_z(until), "reason": why, "since": iso_z(since), "streak": streak}
    return until


def _set_source(store: Store, plat: Counted, **said: Unpack[Origin]) -> None:
    sources = store.setdefault("sources", {})
    sources[plat] = {**sources.get(plat, {}), **said}


def _note_key_missing(cfg: Config, store: Store, missing: bool) -> None:
    """Record whether this pass found a YouTube key, only when that changed since `store` was read: the doctor and
    the hold text read the measuring process's environment, never their own."""
    if counting_source(store, "youtube")["key_missing"] is not missing:
        with _edit(cfg) as fresh:
            _set_source(fresh, "youtube", key_missing=missing)


def _tiktok_get(
    cfg: Config, url: str, *, headers: dict[str, str], params: dict[str, str] | None = None
) -> requests.Response:
    try:
        r = cfg.host.http.get(url, timeout=_TIMEOUT_S, headers=headers, params=params)
    except requests.RequestException as exc:
        raise Unmeasured("unreachable", type(exc).__name__) from None
    if r.status_code >= 500:
        raise Unmeasured("unreachable", f"http_{r.status_code}")
    if r.status_code != 200:
        raise Unmeasured("blocked", f"http_{r.status_code}")
    return r


def _tiktok_bootstrap(cfg: Config, tag: str) -> None:
    """GET one public tag page so that TikTok sets its anonymous cookies, which the client keeps — the sequence
    proven 2026-12-16 (page, then detail with those cookies). No login, no account."""
    _tiktok_get(
        cfg,
        f"{_TIKTOK}/tag/{quote(tag.lstrip('#'))}",
        headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
    )


def _tiktok_observe(cfg: Config, tag: str) -> Reading:
    """One anonymous challenge-detail read -> lifetime {videos, views}; a 10205 answer is {absent}. Never reads
    the legacy `stats` block: it reported videoCount 0 for a tag with 16,072,948 videos. A refusal of this tag
    (another statusCode) or an answer for it that is not data (`shape`) is this tag's own failure, `TagUnmeasured`;
    an HTTP refusal, an empty or non-JSON body, or no answer stops the platform (`Unmeasured`)."""
    name = tag.lstrip("#")
    r = _tiktok_get(
        cfg,
        f"{_TIKTOK}/api/challenge/detail/",
        params={"aid": "1988", "challengeName": name},
        headers={
            "User-Agent": _UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"{_TIKTOK}/tag/{quote(name)}",
        },
    )
    try:
        body: object = r.json()
    except ValueError:
        raise Unmeasured("blocked", "empty_or_non_json") from None  # TikTok's refusal is an empty 200
    if not is_object(body):
        raise Unmeasured("blocked", "non_object")
    code, info = body.get("statusCode"), as_object(body.get("challengeInfo"))
    if code == 10205 and not info:
        return {"videos": 0.0, "views": 0.0, "absent": True}
    if code != 0:
        raise TagUnmeasured("refused", f"statusCode_{code}")
    counts = as_object(info.get("statsV2"))
    videos, views = _count(counts.get("videoCount")), _count(counts.get("viewCount"))
    if videos is None or views is None:  # "0 videos, 24 views" is an answer: the value
        raise TagUnmeasured("shape", "statsV2")  # is the views (#smollettcase, 21 Dec 2026)
    return {"videos": videos, "views": views}


def _google_reason(body: object) -> str:
    """Google's own error reason word (`error.errors[0].reason`, else `error.status`), letters only."""
    err = as_object(as_object(body).get("error"))
    first = as_object(next(iter(objects(err.get("errors"))), None))
    return re.sub(r"[^A-Za-z_]", "", str(first.get("reason") or err.get("status") or ""))[:40]


def _youtube_count(cfg: Config, tag: str, key: str, now: datetime) -> float:
    """search.list -> pageInfo.totalResults: short videos matching `tag` published in the 7 days before now.
    The key rides `x-goog-api-key` (Google's documented primary method); a `key=` URL leaks into
    exception text and logs."""
    params = {
        "part": "snippet",
        "type": "video",
        "videoDuration": "short",
        "maxResults": "1",
        "publishedAfter": iso_z((now - MAX_AGE).replace(microsecond=0)),
        "q": tag,
    }
    try:
        r = cfg.host.http.get(
            _YOUTUBE_SEARCH,
            params=params,
            timeout=_TIMEOUT_S,
            headers={"x-goog-api-key": key, "Accept": "application/json"},
        )
    except requests.RequestException as exc:
        raise Unmeasured("unreachable", type(exc).__name__) from None
    try:
        body: object = r.json()
    except ValueError:
        body = None
    code = r.status_code
    if code == 200:
        n = platform_number(as_object(as_object(body).get("pageInfo")).get("totalResults"))
        if n is None:
            raise Unmeasured("shape", "pageInfo.totalResults")
        return n
    if code >= 500:
        raise Unmeasured("unreachable", f"http_{code}")
    word = _google_reason(body)
    if word == "quotaExceeded":
        raise Unmeasured("quota_exhausted", word)
    if word == "rateLimitExceeded":
        raise Unmeasured("rate_limited", word)
    raise Unmeasured("refused", word or f"http_{code}")


def _measure(
    cfg: Config, plat: Counted, store: Store, tags: list[str], *, now: datetime, limit: int | None, log: Logger
) -> Pass:
    """Measure one platform's due tags, in order, until done or the first platform-wide stop. A tag's own failure
    (`TagUnmeasured`) is marked on that tag and the pass goes on; a pass in which every tag tried, two or more,
    failed holds the platform as a platform-wide stop does."""
    due = _due(store, plat, tags, now)
    if not due:
        return {"measured": 0, "due": 0, "stopped": None}
    hold = _active_hold(store, plat, now)
    if hold:
        state(cfg, "tag_activity", plat, "held", reason=hold, due=len(due))
        return {"measured": 0, "due": len(due), "stopped": hold}
    key = ""
    if plat == "youtube":
        key = cfg.settings.YOUTUBE_API_KEY
        _note_key_missing(cfg, store, not key)
        if not key:
            state(cfg, "tag_activity", plat, "unmeasured", reason="key_missing", due=len(due))
            return {"measured": 0, "due": len(due), "stopped": "key_missing"}
    todo = due if limit is None else due[:limit]
    measured = 0
    failed: list[str] = []
    try:
        for i, tag in enumerate(todo):
            obs: Reading
            if plat == "tiktok":
                if i == 0:
                    _tiktok_bootstrap(cfg, tag)
                else:
                    cfg.host.sleep(cfg.host.jitter(*_TIKTOK_PACE_S))
                try:
                    obs = _tiktok_observe(cfg, tag)
                except TagUnmeasured as miss:
                    failed.append(miss.reason)
                    _record_failure(cfg, plat, tag, miss.reason, now)
                    log(
                        "tag_activity",
                        tag,
                        "unmeasured",
                        level="warning",
                        platform=plat,
                        reason=miss.reason,
                        detail=miss.detail,
                    )
                    continue
            else:
                obs = {"videos_7d": _youtube_count(cfg, tag, key, now)}
            if _record(cfg, plat, tag, obs, now):
                measured += 1
                log("tag_activity", tag, "measured", level="info", platform=plat, **obs)
        if len(failed) >= 2 and len(failed) == len(todo):
            raise Unmeasured(failed[-1], "every_tag_failed")
    except Unmeasured as stop:
        until = _hold(cfg, plat, stop.reason, now)
        log(
            "tag_activity",
            plat,
            "unmeasured",
            level="error",
            reason=stop.reason,
            detail=stop.detail,
            due=len(due) - measured,
            until=iso_z(until),
        )
        return {"measured": measured, "due": len(due), "stopped": stop.reason}
    return {"measured": measured, "due": len(due), "stopped": None}


def measure_activity_if_due(
    cfg: Config, *, now: datetime | None = None, limit: int | None = _PER_TICK
) -> dict[str, Pass] | dict[str, str]:
    """The run-loop hook: measure up to `limit` due candidate tags per platform (None = all, the verb).
    A torn control file or an answer of another shape is logged and returned as {"error": <class>}."""
    log = get_logger(cfg)
    try:
        now = now or cfg.host.now()
        tags = candidate_tags(cfg)
        if not tags:
            return {}
        store = load_activity(cfg)
        out: dict[str, Pass] = {
            plat: _measure(cfg, plat, store, tags, now=now, limit=limit, log=log) for plat in _PLATFORMS
        }
        if any(r["due"] for r in out.values()):
            done = {f"{p}_{k}": v for p, r in out.items() for k, v in r.items()}
            log("tag_activity", "-", "pass", level="info", **done)
        return out
    except (ControlFileError, LockBusyError, OSError, ValueError, TypeError, LookupError, AttributeError) as exc:
        log("tag_activity", "-", "error", level="error", err=type(exc).__name__, detail=str(exc)[:160])
        return {"error": type(exc).__name__}


def counting_stopped_signal(cfg: Config) -> list[dict[str, str]]:
    """The stops every Studio page must show, as [{platform, name, reason, since}]: the `lasting` ones. Reads
    tag_activity.json only. A torn store is logged and raises no alert (fail-open, as
    `meta_graph.insights_blocked_signal`); the measuring pass and the doctor's counting rows report it."""
    try:
        store = load_activity(cfg)
    except ControlFileError as e:
        get_logger(cfg)("tag_activity", "signal", "read_failed", err=str(e)[:120])
        return []
    now = cfg.host.now()
    out: list[dict[str, str]] = []
    for plat in _PLATFORMS:
        stop = counting_stop(store, plat)
        if stop and lasting(stop, now):
            out.append({"platform": plat, "name": NAMES[plat], "reason": stop["reason"], "since": iso_z(stop["since"])})
    return out
