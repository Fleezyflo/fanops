# src/fanops/tag_activity.py
"""Per-platform recent activity for candidate hashtags.

`recent_activity(platform, tag, ...)` answers "does this tag show measured recent activity on THAT
platform?" with the platform's own number, or `value=None` plus a typed reason. None is UNMEASURED,
never zero activity: 0.0 appears only where the platform itself stated a zero.

  instagram  hashtags.json (Layer A remesure, `hashtag_refresh`, Meta Graph Hashtag Search `top_media` first):
             the max likes among Top-sample Reels dated inside 7 days (`current_top_reel_like_max_7d`),
             counted only while `current_top_reel_like_max_7d_at` is under 7 days old. Likes, not plays:
             Meta serves no plays on a hashtag's top media. A Reel-less sample proves nothing (MOL-691), so
             Instagram never yields 0.0.
  youtube    YouTube Data API v3 `search.list` (type=video, videoDuration=short, publishedAfter=now-7d,
             q="#tag"): `pageInfo.totalResults`, which Google documents as an approximation capped at
             1,000,000. The key rides the `x-goog-api-key` header only, never a URL.
  tiktok     No official per-hashtag source exists. The anonymous challenge-detail request TikTok's public
             tag page makes returns LIFETIME totals (`statsV2`, exact digit strings; the legacy `stats` block
             zeroes videoCount). Recent activity = net new videos per day between our last two observations,
             the later under 7 days old and the pair at most 14 days apart. 0.0 when TikTok says the tag does
             not exist (statusCode 10205). Undocumented endpoint; TikTok's terms forbid automated collection.

TikTok and YouTube observations live in 00_control/tag_activity.json, keyed platform -> tag, beside `holds`
(each platform's stop) and `sources` (each platform's last successful count; whether the measuring process
found a YouTube key). A tag is due with no record or once its reading is within `_RECOUNT_LEAD` of
expiring, so a healthy tag is counted again before it reads stale; a TikTok reading with no usable baseline
is due again once it is `_BOOTSTRAP_GAP` old (`_is_due`). A tag TikTok refuses, or answers in a shape that is
not data, is marked `failed` and waits `_BOOTSTRAP_GAP` while the pass goes on. A platform-wide failure, or
a pass in which every tag tried failed, writes no reading, logs a typed reason, and holds that platform for
`_hold_length`: a platform that did not answer (`unreachable`) is tried again after `_RETRY_HOLD`, twice as long
after each retry that fails too, up to `_HOLD`; a refusal, a limit or a changed shape waits `_HOLD`. The next
successful count clears the hold."""
from __future__ import annotations
import json
import os
import random
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import requests

from fanops.controlio import control_file_txn, write_json_atomic
from fanops.errors import ControlFileError, reason as _reason
from fanops.hashtags import _dedupe_norm, _num, artist_tag_norms, norm_tag
from fanops.log import get_logger
from fanops.source_tags_sidecar import _has_catalog, load_source_tag_locks
from fanops.timeutil import iso_z, parse_iso

ACTIVITY_NAME = "tag_activity.json"
MAX_AGE = timedelta(days=7)          # "recent", and the re-measure cadence (operator ruling 2026-12-16)
_RECOUNT_LEAD = timedelta(days=1)    # a fresh reading is counted again this long before it expires
_WINDOW_MAX = timedelta(days=14)     # TikTok: the widest observation pair still read as recent
_BOOTSTRAP_GAP = timedelta(days=1)   # TikTok: a reading with no usable baseline, or a failed tag, is read again this soon
_HOLD = timedelta(hours=12)          # a refusing platform is left alone this long (hashtag_refresh cadence)
_RETRY_HOLD = timedelta(minutes=30)  # a platform that did not answer is tried again this soon (`_hold_length`)
_PER_TICK = 4                        # due tags per platform per unattended tick (keeps a tick short)
_TIKTOK_PACE_S = (1.0, 3.0)          # seconds between TikTok requests (the instagrapi default delay_range)
_PLATFORMS = ("tiktok", "youtube")   # measured here; instagram is hashtag_refresh's
NAMES = {"tiktok": "TikTok", "youtube": "YouTube"}   # display names of the platforms measured here
# The unit of each platform's `recent_activity` value (the readers below), for display beside the number.
UNITS = {"instagram": "top-Reel likes (7d)", "tiktok": "new videos/day", "youtube": "short videos (7d, approx.)"}
_TIMEOUT_S = 20
_TIKTOK = "https://www.tiktok.com"
_YOUTUBE_SEARCH = "https://www.googleapis.com/youtube/v3/search"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
       "Version/18.0 Safari/605.1.15")
_sleep = time.sleep                  # indirection so tests stub the pacing (meta_graph idiom)


class Activity(NamedTuple):
    value: float | None              # the platform's own recent-activity number; None = unmeasured
    reason: str | None               # typed reason when value is None
    measured_at: str | None


class Unmeasured(Exception):
    """A platform-wide stop. `reason` is a typed token (quota_exhausted, rate_limited, refused, unreachable,
    blocked, shape); `detail` names the platform's own word or status. Neither ever carries a credential."""
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail[:60]


class TagUnmeasured(Unmeasured):
    """One tag's own failure (`refused`, `shape`): marked on that tag (`_record_failure`); the pass goes on."""


def activity_path(cfg) -> Path:
    """Store path. Not a Config field (config.py is a publish-lane hot file); mirrors source_tag_locks_path."""
    return cfg.control / ACTIVITY_NAME


def load_activity(cfg) -> dict:
    """Read the store. Missing file -> {}. Torn JSON or a non-object raises ControlFileError: missing and
    torn are not the same silent {} (load_measurements' rule)."""
    p = activity_path(cfg)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError, TypeError) as e:
        raise ControlFileError(f"{p.name} invalid: {_reason(e)}") from e
    if not isinstance(raw, dict):
        raise ControlFileError(f"{p.name} invalid: top-level must be an object, got {type(raw).__name__}")
    return raw


def _ts(raw) -> datetime | None:
    """An aware datetime from an ISO stamp; None when absent or unparseable (unknown age is never fresh)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        ts = parse_iso(raw.strip())
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _fresh(raw, now: datetime) -> bool:
    ts = _ts(raw)
    return ts is not None and now - ts < MAX_AGE


def _count(v) -> float | None:
    """One TikTok counter: statsV2 sends exact digit strings. Anything else that is not a count is None."""
    if isinstance(v, str):
        s = v.strip()
        return float(int(s)) if s.isdigit() else None
    return _num(v)


def counting_stop(store, plat: str) -> dict | None:
    """The platform's recorded stop, {until, reason, since, streak} with aware datetimes, else None. `_hold` writes
    it and the next successful count deletes it (`_record`), so it outlives `until` until counting works again. A
    record written before `since`/`streak` existed reads as streak 1 since `until - _HOLD`."""
    holds = store.get("holds") if isinstance(store, dict) else None
    h = holds.get(plat) if isinstance(holds, dict) else None
    if not isinstance(h, dict):
        return None
    until, why, streak = _ts(h.get("until")), h.get("reason"), h.get("streak")
    if until is None or not isinstance(why, str) or not why:
        return None
    return {"until": until, "reason": why, "since": _ts(h.get("since")) or until - _HOLD,
            "streak": streak if isinstance(streak, int) and streak > 0 else 1}


def counting_source(store, plat: str) -> dict:
    """What the measuring process recorded about the platform itself: {last_success_at (an aware datetime, or None
    before the first successful count), key_missing (YouTube: its last pass found no YOUTUBE_API_KEY)}."""
    sources = store.get("sources") if isinstance(store, dict) else None
    src = sources.get(plat) if isinstance(sources, dict) else None
    src = src if isinstance(src, dict) else {}
    return {"last_success_at": _ts(src.get("last_success_at")), "key_missing": src.get("key_missing") is True}


def _hold_length(why: str, streak: int) -> timedelta:
    """How long a stop lasts. `unreachable` is no answer at all or a 5xx, the network's word and not the platform's,
    so it waits `_RETRY_HOLD`, doubling with each retry that fails too, up to `_HOLD`. A refusal, a limit or a changed
    shape is the platform's own answer and waits the whole `_HOLD`."""
    return min(_HOLD, _RETRY_HOLD * 2 ** (streak - 1)) if why == "unreachable" else _HOLD


def lasting(stop: dict | None, now: datetime) -> bool:
    """A stop that will not clear on its own soon, so the doctor fails it and every Studio page shows it: an answer
    whose shape changed (a code fix), a refusal or limit whose retry failed too (streak 2 or more), or a platform that
    has not answered for a whole `_HOLD`."""
    if stop is None:
        return False
    if stop["reason"] == "unreachable":
        return now - stop["since"] >= _HOLD
    return stop["reason"] == "shape" or stop["streak"] >= 2


def _active_hold(store, plat: str, now: datetime) -> str | None:
    stop = counting_stop(store, plat)
    return stop["reason"] if stop is not None and now < stop["until"] else None


def _instagram(rec, now: datetime) -> Activity:
    if not isinstance(rec, dict):
        return Activity(None, "never_measured", None)
    at = rec.get("measured_at") if isinstance(rec.get("measured_at"), str) else None
    if not _fresh(at, now):
        return Activity(None, "stale", at)
    v = _num(rec.get("current_top_reel_like_max_7d"))
    v_at = rec.get("current_top_reel_like_max_7d_at")
    if v is not None and v > 0:
        if not isinstance(v_at, str) or not v_at:
            return Activity(None, "undated", at)
        if _fresh(v_at, now):
            return Activity(v, None, v_at)
    return Activity(None, "no_recent_reel", at)


def _youtube(rec, now: datetime) -> Activity:
    if not isinstance(rec, dict):
        return Activity(None, "never_measured", None)
    at = rec.get("measured_at") if isinstance(rec.get("measured_at"), str) else None
    if not _fresh(at, now):
        return Activity(None, "stale", at)
    v = _num(rec.get("videos_7d"))
    return Activity(v, None, at) if v is not None else Activity(None, "shape", at)


def _tiktok(rec, now: datetime) -> Activity:
    if not isinstance(rec, dict):
        return Activity(None, "never_measured", None)
    at = rec.get("measured_at") if isinstance(rec.get("measured_at"), str) else None
    if not _fresh(at, now):                              # no fresh reading: its last count failed, or it expired
        return Activity(None, "count_failed" if isinstance(rec.get("failed"), dict) else "stale", at)
    if rec.get("absent") is True:
        return Activity(0.0, None, at)                   # TikTok said: no such hashtag
    prev = rec.get("prev") if isinstance(rec.get("prev"), dict) else {}
    t1, t2 = _ts(prev.get("measured_at")), _ts(at)
    v1, v2 = _count(prev.get("videos")), _count(rec.get("videos"))
    if t1 is None or t2 is None or v1 is None or v2 is None or not timedelta(0) < t2 - t1 <= _WINDOW_MAX:
        return Activity(None, "no_baseline", at)
    days = (t2 - t1) / timedelta(days=1)                 # a rate, so pairs of any gap compare
    return Activity(max(v2 - v1, 0.0) / days, None, at)  # net new videos per day; deletions can offset posts


def recent_activity(platform, tag, *, store: dict, measurements: dict, now: datetime) -> Activity:
    """THE per-platform recent-activity read. Pure: load `store` (load_activity) and `measurements`
    (hashtags.load_measurements) once per batch. Units differ per platform — compare within one platform.
    An unmeasured tag on a held platform reports the hold's reason."""
    plat = str(getattr(platform, "value", platform))
    t = norm_tag(tag) if isinstance(tag, str) else ""
    if plat == "instagram":
        return _instagram(measurements.get(t) if isinstance(measurements, dict) else None, now)
    if plat not in _PLATFORMS:
        return Activity(None, "unsupported_platform", None)
    recs = store.get(plat) if isinstance(store, dict) else None
    rec = recs.get(t) if isinstance(recs, dict) else None
    out = _tiktok(rec, now) if plat == "tiktok" else _youtube(rec, now)
    hold = _active_hold(store, plat, now) if out.value is None else None
    return Activity(None, hold, out.measured_at) if hold else out


def candidate_tags(cfg) -> list[str]:
    """Clip-named candidates: the `catalog` of every sidecar row that has `catalog_at` (the nominator's
    output), artist-name tags removed, first-seen order. Legacy slogan piles carry no catalog_at."""
    table = load_source_tag_locks(cfg)
    banned = artist_tag_norms(cfg.artist_name)
    out: list[str] = []
    seen: set[str] = set()
    for sid in sorted(k for k in table if isinstance(k, str)):
        row = table[sid]
        if not _has_catalog(row):
            continue
        for t in _dedupe_norm(row["catalog"]):
            if t not in banned and t not in seen:
                seen.add(t)
                out.append(t)
    return out


def _is_due(plat: str, rec, now: datetime) -> bool:
    """THE re-measure predicate: `_due` selects with it; `_record` and `_record_failure` re-check with it under
    the lock. Due with no record, or once its reading is within `_RECOUNT_LEAD` of expiring, so a healthy tag is
    counted again while its reading still counts and never reads stale. A TikTok reading `_tiktok` finds no usable
    baseline for (no reading before it, an absent one before it, or a pair outside the window) is due again once it
    is a day old, so a tag's first value can come a day after its first reading instead of a week. A tag whose
    last count failed waits a day (`failed.at`), so one bad tag is never retried first on every pass."""
    if not isinstance(rec, dict):
        return True
    failed = _ts(rec["failed"].get("at")) if isinstance(rec.get("failed"), dict) else None
    if failed is not None and now - failed < _BOOTSTRAP_GAP:
        return False
    at = _ts(rec.get("measured_at"))
    if at is None or now - at >= MAX_AGE - _RECOUNT_LEAD:
        return True
    return plat == "tiktok" and _tiktok(rec, now).reason == "no_baseline" and now - at >= _BOOTSTRAP_GAP


def count_summary(plat: str, names, *, store: dict, now: datetime) -> dict:
    """Where the counts of `names` on `plat` stand, each tag on its own reading (the platform's stop set aside):
    fresh (a positive number), zero (the platform's own zero), waiting (a first reading whose second count is not
    due yet), due (never counted, expired, failed, or a second count now due); `second_count_at`, the earliest
    second count of a waiting tag; `expires_at`, when the oldest fresh reading among them expires."""
    recs = store.get(plat) if isinstance(store, dict) and isinstance(store.get(plat), dict) else {}
    out = {"fresh": 0, "zero": 0, "waiting": 0, "due": 0, "second_count_at": None, "expires_at": None}
    for t in names:
        rec = recs.get(norm_tag(t))
        read = recent_activity(plat, t, store={plat: recs}, measurements={}, now=now)
        at = _ts(rec.get("measured_at")) if isinstance(rec, dict) else None
        if read.value is not None:
            out["fresh" if read.value > 0 else "zero"] += 1
        elif read.reason == "no_baseline" and not _is_due(plat, rec, now):
            out["waiting"] += 1
            out["second_count_at"] = min(x for x in (out["second_count_at"], at + _BOOTSTRAP_GAP) if x is not None)
        else:
            out["due"] += 1
        if at is not None and now - at < MAX_AGE:
            out["expires_at"] = min(x for x in (out["expires_at"], at + MAX_AGE) if x is not None)
    return out


def _due(store: dict, plat: str, tags: list[str], now: datetime) -> list[str]:
    """The tags `_is_due` names: never-measured first (candidate order), then oldest measurement first."""
    recs = store.get(plat) if isinstance(store.get(plat), dict) else {}
    due = [t for t in tags if _is_due(plat, recs.get(t), now)]
    never = [t for t in due if not isinstance(recs.get(t), dict)]
    measured = [t for t in due if isinstance(recs.get(t), dict)]
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    measured.sort(key=lambda t: (_ts(recs[t].get("measured_at")) or oldest, t))
    return never + measured


@contextmanager
def _edit(cfg):
    """Read-modify-write the store under its flock; the dict yielded is written back on clean exit."""
    with control_file_txn(cfg.control / (ACTIVITY_NAME + ".lock"), mkdir_parent=True):
        store = load_activity(cfg)
        yield store
        write_json_atomic(activity_path(cfg), store)


def _record(cfg, plat: str, tag: str, obs: dict, now: datetime) -> bool:
    """Persist one observation. Re-checks dueness under the lock with `_is_due`, the predicate that selected
    the tag, so an overlapping pass can never rotate a TikTok baseline into a seconds-old one (a pair seconds
    apart reads as zero growth or a spike). An absent (10205) reading is a stated absence, never a baseline:
    as 0 videos, a false 10205 would turn the next real reading's lifetime count into "recent activity".
    A written reading is the platform's latest success: the same transaction stamps `sources[plat]` with
    `last_success_at` and deletes `holds[plat]`, so the first success clears a stop with no race. True when
    written."""
    with _edit(cfg) as store:
        recs = dict(store.get(plat)) if isinstance(store.get(plat), dict) else {}
        prev = recs.get(tag)
        if not _is_due(plat, prev, now):
            return False
        rec = {"measured_at": iso_z(now), **obs}
        if (plat == "tiktok" and isinstance(prev, dict) and prev.get("absent") is not True
                and _ts(prev.get("measured_at")) and _count(prev.get("videos")) is not None):
            rec["prev"] = {k: prev[k] for k in ("measured_at", "videos", "views") if k in prev}
        recs[tag] = rec
        store[plat] = recs
        _set_source(store, plat, last_success_at=iso_z(now))
        if isinstance(store.get("holds"), dict) and plat in store["holds"]:
            store["holds"] = {p: h for p, h in store["holds"].items() if p != plat}
    return True


def _record_failure(cfg, plat: str, tag: str, reason: str, now: datetime) -> None:
    """Mark one tag's failed count, `failed: {reason, at}`, keeping any reading it has: the tag waits
    `_BOOTSTRAP_GAP` (`_is_due`) and reads `count_failed` once no fresh reading is left (`_tiktok`). Re-checks
    dueness under the lock, as `_record` does: a concurrent pass may have counted it already."""
    with _edit(cfg) as store:
        recs = dict(store.get(plat)) if isinstance(store.get(plat), dict) else {}
        prev = recs.get(tag)
        if _is_due(plat, prev, now):
            recs[tag] = {**(prev if isinstance(prev, dict) else {}), "failed": {"reason": reason, "at": iso_z(now)}}
            store[plat] = recs


def _hold(cfg, plat: str, why: str, now: datetime) -> datetime:
    """Stop the platform for `_hold_length`, as {until, reason, since, streak}, and return when the stop ends. The
    streak counts retries that failed again: it grows only when this pass is the retry after the previous hold ran
    out, within one more `_HOLD` plus `_BOOTSTRAP_GAP` (tags that each failed on their own wait `_BOOTSTRAP_GAP`, so
    their retry lands that long after the failure, past a window of one `_HOLD`), keeping `since`. A hold still
    running is a concurrent pass's and is left alone; an older record that no success cleared starts a new streak.
    The next successful count deletes it (`_record`)."""
    with _edit(cfg) as store:
        prev = counting_stop(store, plat)
        if prev is not None and now < prev["until"]:
            return prev["until"]
        retry = prev is not None and now < prev["until"] + _HOLD + _BOOTSTRAP_GAP
        streak = prev["streak"] + 1 if retry else 1
        until = now + _hold_length(why, streak)
        holds = dict(store.get("holds")) if isinstance(store.get("holds"), dict) else {}
        holds[plat] = {"until": iso_z(until), "reason": why, "since": iso_z(prev["since"] if retry else now),
                       "streak": streak}
        store["holds"] = holds
    return until


def _set_source(store: dict, plat: str, **fields) -> None:
    sources = dict(store.get("sources")) if isinstance(store.get("sources"), dict) else {}
    src = sources.get(plat)
    sources[plat] = {**(src if isinstance(src, dict) else {}), **fields}
    store["sources"] = sources


def _note_key_missing(cfg, store: dict, missing: bool) -> None:
    """Record whether this pass found a YouTube key, only when that changed since `store` was read: the doctor and
    the hold text read the measuring process's environment, never their own."""
    if counting_source(store, "youtube")["key_missing"] is not missing:
        with _edit(cfg) as fresh:
            _set_source(fresh, "youtube", key_missing=missing)


def _new_session() -> requests.Session:
    """One Session per pass: TikTok's anonymous cookies must carry from the tag page to the detail read."""
    return requests.Session()


def _tiktok_get(session, url: str, **kw):
    try:
        r = session.get(url, timeout=_TIMEOUT_S, **kw)
    except requests.RequestException as exc:
        raise Unmeasured("unreachable", type(exc).__name__) from None
    code = getattr(r, "status_code", None)
    if not isinstance(code, int) or code >= 500:
        raise Unmeasured("unreachable", f"http_{code}")
    if code != 200:
        raise Unmeasured("blocked", f"http_{code}")
    return r


def _tiktok_bootstrap(session, tag: str) -> None:
    """GET one public tag page so TikTok sets its anonymous cookies on `session` — the sequence proven
    2026-12-16 (page, then detail with those cookies). No login, no account."""
    _tiktok_get(session, f"{_TIKTOK}/tag/{quote(tag.lstrip('#'))}",
                headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"})


def _tiktok_observe(session, tag: str) -> dict:
    """One anonymous challenge-detail read -> lifetime {videos, views}; a 10205 answer is {absent}. Never reads
    the legacy `stats` block: it reported videoCount 0 for a tag with 16,072,948 videos. A refusal of this tag
    (another statusCode) or an answer for it that is not data (`shape`) is this tag's own failure, `TagUnmeasured`;
    an HTTP refusal, an empty or non-JSON body, or no answer stops the platform (`Unmeasured`)."""
    name = tag.lstrip("#")
    r = _tiktok_get(session, f"{_TIKTOK}/api/challenge/detail/",
                    params={"aid": "1988", "challengeName": name},
                    headers={"User-Agent": _UA, "Accept": "application/json, text/plain, */*",
                             "Accept-Language": "en-US,en;q=0.9", "Referer": f"{_TIKTOK}/tag/{quote(name)}"})
    try:
        body = r.json()
    except ValueError:
        raise Unmeasured("blocked", "empty_or_non_json") from None   # TikTok's refusal is an empty 200
    if not isinstance(body, dict):
        raise Unmeasured("blocked", "non_object")
    code = body.get("statusCode")
    if code == 10205 and not body.get("challengeInfo"):
        return {"videos": 0.0, "views": 0.0, "absent": True}
    if code != 0:
        raise TagUnmeasured("refused", f"statusCode_{code}")
    info = body.get("challengeInfo")
    s2 = info.get("statsV2") if isinstance(info, dict) else None
    videos = _count(s2.get("videoCount")) if isinstance(s2, dict) else None
    views = _count(s2.get("viewCount")) if isinstance(s2, dict) else None
    if videos is None or views is None or (videos == 0 and views > 0):
        raise TagUnmeasured("shape", "statsV2")                     # the zeroed-counter pattern is not data
    return {"videos": videos, "views": views}


def _google_reason(body) -> str:
    """Google's own error reason word (`error.errors[0].reason`, else `error.status`), letters only."""
    err = body.get("error") if isinstance(body, dict) else None
    errs = err.get("errors") if isinstance(err, dict) else None
    first = errs[0] if isinstance(errs, list) and errs and isinstance(errs[0], dict) else {}
    word = first.get("reason") or (err.get("status") if isinstance(err, dict) else None)
    return re.sub(r"[^A-Za-z_]", "", word)[:40] if isinstance(word, str) else ""


def _youtube_count(session, tag: str, key: str, now: datetime) -> float:
    """search.list -> pageInfo.totalResults: short videos matching `tag` published in the 7 days before now.
    The key rides `x-goog-api-key` (Google's documented primary method); a `key=` URL leaks into
    exception text and logs."""
    params = {"part": "snippet", "type": "video", "videoDuration": "short", "maxResults": "1",
              "publishedAfter": iso_z((now - MAX_AGE).replace(microsecond=0)), "q": tag}
    try:
        r = session.get(_YOUTUBE_SEARCH, params=params, timeout=_TIMEOUT_S,
                        headers={"x-goog-api-key": key, "Accept": "application/json"})
    except requests.RequestException as exc:
        raise Unmeasured("unreachable", type(exc).__name__) from None
    try:
        body = r.json()
    except ValueError:
        body = None
    code = getattr(r, "status_code", None)
    if code == 200:
        page = body.get("pageInfo") if isinstance(body, dict) else None
        n = _num(page.get("totalResults")) if isinstance(page, dict) else None
        if n is None:
            raise Unmeasured("shape", "pageInfo.totalResults")
        return n
    if not isinstance(code, int) or code >= 500:
        raise Unmeasured("unreachable", f"http_{code}")
    word = _google_reason(body)
    if word == "quotaExceeded":
        raise Unmeasured("quota_exhausted", word)
    if word == "rateLimitExceeded":
        raise Unmeasured("rate_limited", word)
    raise Unmeasured("refused", word or f"http_{code}")


def _measure(cfg, plat: str, store: dict, tags: list[str], *, now, session, limit, log) -> dict:
    """Measure one platform's due tags, in order, until done or the first platform-wide stop. A tag's own failure
    (`TagUnmeasured`) is marked on that tag and the pass goes on; a pass in which every tag tried, two or more,
    failed holds the platform as a platform-wide stop does."""
    due = _due(store, plat, tags, now)
    if not due:
        return {"measured": 0, "due": 0, "stopped": None}
    hold = _active_hold(store, plat, now)
    if hold:
        log("tag_activity", plat, "held", reason=hold, due=len(due))
        return {"measured": 0, "due": len(due), "stopped": hold}
    key = ""
    if plat == "youtube":
        key = (os.getenv("YOUTUBE_API_KEY") or "").strip()
        _note_key_missing(cfg, store, not key)
        if not key:
            log("tag_activity", plat, "unmeasured", reason="key_missing", due=len(due))
            return {"measured": 0, "due": len(due), "stopped": "key_missing"}
    todo = due if limit is None else due[:limit]
    measured, failed = 0, []
    try:
        for i, tag in enumerate(todo):
            if plat == "tiktok":
                if i == 0:
                    _tiktok_bootstrap(session, tag)
                else:
                    _sleep(random.uniform(*_TIKTOK_PACE_S))
                try:
                    obs = _tiktok_observe(session, tag)
                except TagUnmeasured as miss:
                    failed.append(miss.reason)
                    _record_failure(cfg, plat, tag, miss.reason, now)
                    log("tag_activity", tag, "unmeasured", level="warning", platform=plat, reason=miss.reason,
                        detail=miss.detail)
                    continue
            else:
                obs = {"videos_7d": _youtube_count(session, tag, key, now)}
            if _record(cfg, plat, tag, obs, now):
                measured += 1
                log("tag_activity", tag, "measured", platform=plat, **obs)
        if len(failed) >= 2 and len(failed) == len(todo):
            raise Unmeasured(failed[-1], "every_tag_failed")
    except Unmeasured as stop:
        until = _hold(cfg, plat, stop.reason, now)
        log("tag_activity", plat, "unmeasured", level="error", reason=stop.reason, detail=stop.detail,
            due=len(due) - measured, until=iso_z(until))
        return {"measured": measured, "due": len(due), "stopped": stop.reason}
    return {"measured": measured, "due": len(due), "stopped": None}


def measure_activity_if_due(cfg, *, now=None, session=None, limit: int | None = _PER_TICK) -> dict:
    """The run-loop hook: measure up to `limit` due candidate tags per platform (None = all, the verb).
    Never raises — a torn control file or a bug is logged and returned as {"error": <class>}."""
    log = get_logger(cfg)
    try:
        now = now or datetime.now(timezone.utc)
        tags = candidate_tags(cfg)
        if not tags:
            return {}
        store = load_activity(cfg)
        sess = session if session is not None else _new_session()
        out = {plat: _measure(cfg, plat, store, tags, now=now, session=sess, limit=limit, log=log)
               for plat in _PLATFORMS}
        if any(r["due"] for r in out.values()):
            log("tag_activity", "-", "pass", **{f"{p}_{k}": v for p, r in out.items() for k, v in r.items()})
        return out
    except Exception as exc:                                   # noqa: BLE001 — the tick must never die here
        log("tag_activity", "-", "error", level="error", err=type(exc).__name__, detail=str(exc)[:160])
        return {"error": type(exc).__name__}


def counting_stopped_signal(cfg) -> list[dict]:
    """The stops every Studio page must show, as [{platform, name, reason, since}]: the `lasting` ones. Reads
    tag_activity.json only. A torn store is logged and raises no alert (fail-open, as
    `meta_graph.insights_blocked_signal`); the measuring pass and the doctor's counting rows report it."""
    try:
        store = load_activity(cfg)
    except ControlFileError as e:
        get_logger(cfg)("tag_activity", "signal", "read_failed", err=str(e)[:120])
        return []
    now, out = datetime.now(timezone.utc), []
    for plat in _PLATFORMS:
        stop = counting_stop(store, plat)
        if lasting(stop, now):
            out.append({"platform": plat, "name": NAMES[plat], "reason": stop["reason"], "since": iso_z(stop["since"])})
    return out


def cmd_hashtags_activity(cfg) -> int:
    """`fanops hashtags activity` — measure every due candidate tag now, on TikTok and YouTube. Each tag's
    outcome and every typed unmeasured reason go to run.log. Exit 2 when the pass could not run."""
    return 2 if "error" in measure_activity_if_due(cfg, limit=None) else 0
