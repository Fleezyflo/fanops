"""How active a hashtag is on a platform (`recent_activity`). Each platform counts something else, so numbers compare
within one platform only. A tag without a number was not counted, which is no zero: 0.0 stands only where the
platform itself says so.

- Instagram: the most likes that a Reel with the tag got in the last 7 days (hashtags.json,
  `hashtag_refresh.measure_instagram`). Meta gives no plays for a tag's top media. A sample without a Reel proves
  nothing.
- YouTube: how many short videos with the tag came out in the last 7 days, as Google estimates it (Data API,
  `search.list`).
- TikTok: the views of the tag, of all time, by the anonymous request that TikTok's public tag page makes, one for
  each tag. 0.0 when TikTok says that there is no such tag. TikTok does not document this request, and its terms
  forbid automated collection.

The counts of TikTok and YouTube are in `00_control/tag_activity.json`, by platform and tag, and each is good for 7
days. A tag is due when it has none, and a day before its count expires (`is_due`). A tag whose own count fails is
marked and waits a day.

A platform is put on hold (`holds`) when it does not answer, refuses, or answers in an unknown shape, and when every
tag of a pass fails: for half an hour when it did not answer, twice as long after each retry that fails too, and for
twelve hours otherwise (`_hold_length`). The next count that works ends the hold. `sources` says when that was, and
whether the pass found a YouTube key."""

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
MAX_AGE = timedelta(days=7)  # what counts as recent, and how long a count is good
_RECOUNT_LEAD = timedelta(days=1)  # a good count is renewed this long before it expires
_FAILED_WAIT = timedelta(days=1)  # a tag whose own count failed is tried again this soon
LONG_HOLD = timedelta(hours=12)  # a platform that refuses is left alone this long
RETRY_HOLD = timedelta(minutes=30)  # a platform that did not answer is tried again this soon (`_hold_length`)
_PER_TICK = 4  # due tags on each platform in one pass, so that the pass stays short
_TIKTOK_PACE_S = (1.0, 3.0)  # seconds between two TikTok requests
type Counted = Literal["tiktok", "youtube"]  # counted here; `hashtag_refresh` counts for Instagram
_PLATFORMS: tuple[Counted, ...] = ("tiktok", "youtube")
NAMES: dict[Counted, str] = {"tiktok": "TikTok", "youtube": "YouTube"}
# What each platform's number counts, for display.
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
    value: float | None  # None: not counted
    reason: str | None  # why there is no value
    measured_at: str | None


class Unmeasured(Exception):
    """The platform stops. `reason` is quota_exhausted, rate_limited, refused, unreachable, blocked or shape, and
    `detail` its own word or status, never a key."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail[:60]


class TagUnmeasured(Unmeasured):
    """One tag's own failure (`refused`, `shape`). The pass goes on."""


def activity_path(cfg: Config) -> Path:
    """Where the counts are kept."""
    return cfg.control / ACTIVITY_NAME


def load_activity(cfg: Config) -> Store:
    """Read the store, {} when there is none yet. One that cannot be read raises ControlFileError: that is not the same
    as none."""
    p = activity_path(cfg)
    return read_json(p, Store) if p.exists() else {}


def _fresh(raw: str | None, now: datetime) -> bool:
    ts = aware_utc(raw)
    return ts is not None and now - ts < MAX_AGE


def _count(v: object) -> float | None:
    """One of TikTok's counts, which come as text. None for anything that is no count."""
    if isinstance(v, str):
        s = v.strip()
        return float(int(s)) if s.isdigit() else None
    return platform_number(v)


def counting_stop(store: Store, plat: str) -> Stop | None:
    """The platform's hold, or None. It stays beyond its end until a count works again."""
    held = store.get("holds", {}).get(plat)
    if held is None or not (until := aware_utc(held["until"])) or not (since := aware_utc(held["since"])):
        return None
    return Stop(until=until, reason=held["reason"], since=since, streak=held["streak"])


def counting_source(store: Store, plat: str) -> CountingSource:
    """What the last pass found out about the platform itself."""
    said = store.get("sources", {}).get(plat, {})
    return {"last_success_at": aware_utc(said.get("last_success_at")), "key_missing": said.get("key_missing", False)}


def _hold_length(why: str, streak: int) -> timedelta:
    """How long a hold lasts. `unreachable` may be the network's fault: `RETRY_HOLD`, twice as long after each retry
    that fails too, up to `LONG_HOLD`. Anything else is the platform's own answer: `LONG_HOLD`."""
    return min(LONG_HOLD, RETRY_HOLD * 2 ** (streak - 1)) if why == "unreachable" else LONG_HOLD


def lasting(stop: Stop | None, now: datetime) -> bool:
    """A hold that will not end by itself soon: an answer in a new shape (the code has to change), a refusal whose retry
    failed too, or no answer for a whole `LONG_HOLD`. The doctor's row fails for it, and every page of the Studio
    shows it."""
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
    if not _fresh(at, now):
        return Activity(None, "count_failed" if "failed" in rec else "stale", at)
    return Activity(rec["views"], None, at) if "views" in rec else Activity(None, "shape", at)


def recent_activity(
    platform: str, tag: str, *, store: Store, measurements: dict[str, Measurement], now: datetime
) -> Activity:
    """The tag's number on a platform, or None with the reason. From `store` (`load_activity`) and `measurements`
    (`hashtags.load_measurements`), so that a batch reads each file once. A tag without a number on a platform that
    is on hold has the hold's reason."""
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
    """The tags that a post may carry: what the videos' `catalog` names, without the artist's own names, each once."""
    banned = artist_tag_norms(cfg.settings.FANOPS_ARTIST_NAME)
    videos = load_catalog(cfg)
    named = [tag for sid in sorted(videos) if has_catalog(row := videos[sid]) for tag in row["catalog"]]
    return [tag for tag in dedupe_norm(named) if tag not in banned]


def is_due(rec: Measurement | Reading | None, now: datetime) -> bool:
    """Whether a tag is to be counted: it has no count, or one that expires within `_RECOUNT_LEAD`, so that a good tag
    never runs out. One whose last count failed waits `_FAILED_WAIT`, so that it does not stand first in every pass.

    Whoever writes a count asks again under the lock, because another pass may have been there."""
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
    """How many of `names` are counted, due or failed on `plat`, whatever its hold."""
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
    """The tags that are due: those that were never counted, then the oldest counts."""
    recs = store.get(plat, {})
    due = [t for t in tags if is_due(recs.get(t), now)]
    never = [t for t in due if t not in recs]
    oldest = datetime.min.replace(tzinfo=UTC)
    measured = sorted(set(due) - set(never), key=lambda t: (aware_utc(recs[t].get("measured_at")) or oldest, t))
    return never + measured


@contextmanager
def _edit(cfg: Config) -> Generator[Store]:
    """Change the store under its lock. It is written when the block ends without an error."""
    with file_lock(cfg, cfg.control / (ACTIVITY_NAME + ".lock")):
        store = load_activity(cfg)
        yield store
        write_json_atomic(activity_path(cfg), store)


def _record(cfg: Config, plat: Counted, tag: str, obs: Reading, now: datetime) -> bool:
    """Write down a count, unless another pass has done it since. It is the platform's latest success, so it ends the
    hold. True when it was written."""
    with _edit(cfg) as store:
        recs = store.setdefault(plat, {})
        if not is_due(recs.get(tag), now):
            return False
        recs[tag] = {"measured_at": iso_z(now), **obs}
        _set_source(store, plat, last_success_at=iso_z(now))
        store.get("holds", {}).pop(plat, None)
    return True


def _record_failure(cfg: Config, plat: Counted, tag: str, reason: str, now: datetime) -> None:
    """Write down that a tag's own count failed. The tag keeps the count it has, and waits `_FAILED_WAIT`. Nothing when
    another pass has counted it since."""
    with _edit(cfg) as store:
        recs = store.setdefault(plat, {})
        if is_due(recs.get(tag), now):
            recs[tag] = {**recs.get(tag, {}), "failed": {"reason": reason, "at": iso_z(now)}}


def _hold(cfg: Config, plat: Counted, why: str, now: datetime) -> datetime:
    """Put the platform on hold for `_hold_length`, and return when that ends. A hold that is still running is another
    pass's and is left alone.

    `streak` counts the retries that failed too, with `since` from the first hold. This is such a retry when the hold
    before it ran out not long ago: within `LONG_HOLD` and `_FAILED_WAIT`, because tags that each failed on their own
    wait that much longer."""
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
    """Write down whether this pass found a YouTube key, when that changed. The doctor runs in another environment than
    the pass and cannot tell."""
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
    """Open a public tag page, so that TikTok sets its anonymous cookies, which the client keeps. No login, no account."""
    _tiktok_get(
        cfg,
        f"{_TIKTOK}/tag/{quote(tag.lstrip('#'))}",
        headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
    )


def _tiktok_observe(cfg: Config, tag: str) -> Reading:
    """Ask TikTok about one tag: its videos and views, or `absent`. They are read from `statsV2`, because the older
    `stats` beside it says 0 videos for tags that have millions.

    A refusal of this tag, or an answer without a count, is the tag's own failure (TagUnmeasured). No answer, an
    empty one, or an HTTP refusal is the platform's (Unmeasured)."""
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
    if videos is None or views is None:  # 0 videos with 24 views is an answer too
        raise TagUnmeasured("shape", "statsV2")
    return {"videos": videos, "views": views}


def _google_reason(body: object) -> str:
    """Google's word for the error, letters only."""
    err = as_object(as_object(body).get("error"))
    first = as_object(next(iter(objects(err.get("errors"))), None))
    return re.sub(r"[^A-Za-z_]", "", str(first.get("reason") or err.get("status") or ""))[:40]


def _youtube_count(cfg: Config, tag: str, key: str, now: datetime) -> float:
    """How many short videos with the tag came out in the 7 days before `now`. The key goes in a header: in the address
    it would show up in errors and in the log."""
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
    """Count a platform's due tags until done, or until the platform stops. A tag that fails alone is marked and the
    pass goes on. Two or more that all fail put the platform on hold."""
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
    """The step of a pass: count up to `limit` due tags on each platform, or all of them. A file that cannot be read is
    logged and comes back as {"error": …}."""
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
    """The holds that every page of the Studio shows: the `lasting` ones. A store that cannot be read shows none here:
    the pass and the doctor tell it."""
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
