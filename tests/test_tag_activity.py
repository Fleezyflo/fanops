# tests/test_tag_activity.py — per-platform recent activity (Unit: tag-activity-per-platform).
"""A tag's recent activity is the platform's own number, measured per platform. A failure leaves the tag
UNMEASURED (value None + a typed reason), never zero. No network: every request goes through `_Session`,
whose payloads copy the shapes TikTok returned on 2026-12-16 (tag page shell, challenge-detail for
#hiphop, statusCode 10205 for a name that does not exist)."""
from __future__ import annotations
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

import fanops.tag_activity as ta
from fanops.config import Config
from fanops.tag_activity import (Activity, candidate_tags, load_activity, measure_activity_if_due,
                                 recent_activity)
from fanops.timeutil import iso_z

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
KEY = "test-youtube-key-not-real"


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch):
    monkeypatch.setattr(ta, "_sleep", lambda s: None)


class _Resp:
    def __init__(self, status=200, body=None, raw=None):
        self.status_code = status
        self._body = body
        self._raw = raw

    def json(self):
        if self._raw is not None:
            return json.loads(self._raw)            # "" -> ValueError, like an empty requests body
        return self._body


class _Session:
    """The network boundary. Routes by URL and records every call; `tiktok` / `youtube` map a tag name to a
    _Resp or an exception to raise."""
    def __init__(self, *, tiktok=None, youtube=None, page=None):
        self.calls: list[dict] = []
        self.tiktok = tiktok or (lambda name: _tt_ok())
        self.youtube = youtube or (lambda q: _yt_ok(12))
        self.page = page or (lambda: _Resp(200, raw="<html></html>"))

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
        if "/api/challenge/detail/" in url:
            out = self.tiktok(params["challengeName"])
        elif "googleapis.com" in url:
            out = self.youtube(params["q"])
        elif "/tag/" in url:
            out = self.page()
        else:
            raise AssertionError(f"unexpected url {url}")
        if isinstance(out, BaseException):
            raise out
        return out

    def hosts(self, needle):
        return [c for c in self.calls if needle in c["url"]]


def _tt_ok(videos="16072948", views="230666496005"):
    """Observed #hiphop shape: the legacy `stats` block zeroes videoCount; `statsV2` carries exact strings."""
    legacy = {"videoCount": 0, "viewCount": 230700000000}
    return _Resp(200, {"challengeInfo": {"challenge": {"id": "5231", "title": "hiphop", "stats": legacy},
                                         "challengeAnnouncement": {"body": "", "title": ""},
                                         "stats": legacy, "statsV2": {"videoCount": videos, "viewCount": views}},
                       "extra": {"fatal_item_ids": []}, "statusCode": 0, "status_code": 0, "status_msg": ""})


_TT_ABSENT = _Resp(200, {"extra": {"fatal_item_ids": []}, "statusCode": 10205, "status_code": 0, "status_msg": ""})


def _yt_ok(n):
    return _Resp(200, {"kind": "youtube#searchListResponse", "pageInfo": {"totalResults": n, "resultsPerPage": 1},
                       "items": []})


def _yt_err(status, word):
    return _Resp(status, {"error": {"code": status, "message": "x", "errors": [{"reason": word, "domain": "youtube"}]}})


def _sidecar(cfg, rows: dict):
    p = cfg.control / "source_tag_locks.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rows))


def _catalog(names):
    return {"pile": list(names), "lock": [], "catalog": list(names), "catalog_at": "2026-12-01T00:00:00Z"}


def _logs(cfg):
    return [json.loads(ln) for ln in cfg.log_path.read_text().splitlines()] if cfg.log_path.exists() else []


# ── Instagram (the carried-max negative control lives in test_fanops_hashtags.py) ─────────────────────────
def test_instagram_unmeasured_reasons_are_typed():
    fresh, old = iso_z(T0 - timedelta(days=1)), iso_z(T0 - timedelta(days=8))
    ms = {"#stale": {"graph_id": "1", "measured_at": old, "current_top_reel_like_max_7d": 5.0,
                     "current_top_reel_like_max_7d_at": old},
          "#undated": {"graph_id": "2", "measured_at": fresh, "current_top_reel_like_max_7d": 5.0},
          "#noreel": {"graph_id": "3", "measured_at": fresh, "play_count": 40.0}}
    def read(t):
        return recent_activity("instagram", t, store={}, measurements=ms, now=T0)
    assert read("#never") == Activity(None, "never_measured", None)
    assert read("#stale").reason == "stale"
    assert read("#undated").reason == "undated"
    assert read("#noreel").reason == "no_recent_reel"                    # Instagram never yields 0.0


def test_instagram_activity_is_the_reel_like_max_not_the_play_max():
    """NEGATIVE CONTROL. Instagram's posted-line activity is the 7-day top-Reel LIKE max, the number Meta Graph
    serves. A record carrying only the old play max (history) reads no_recent_reel; read as plays it was 900."""
    fresh = iso_z(T0 - timedelta(days=1))
    ms = {"#plays": {"graph_id": "1", "measured_at": fresh, "like_count": 50.0,
                     "current_top_reel_play_max_7d": 900.0, "current_top_reel_play_max_7d_at": fresh},
          "#likes": {"graph_id": "2", "measured_at": fresh, "like_count": 50.0,
                     "current_top_reel_play_max_7d": 900.0, "current_top_reel_play_max_7d_at": fresh,
                     "current_top_reel_like_max_7d": 300.0, "current_top_reel_like_max_7d_at": fresh}}
    def read(t):
        return recent_activity("instagram", t, store={}, measurements=ms, now=T0)
    assert read("#plays") == Activity(None, "no_recent_reel", fresh)
    assert read("#likes") == Activity(300.0, None, fresh)
    assert ta.UNITS["instagram"] == "top-Reel likes (7d)"


# ── TikTok ────────────────────────────────────────────────────────────────────────────────────────────────
def test_tiktok_reads_statsv2_never_the_zeroed_legacy_stats():
    assert ta._tiktok_observe(_Session(), "#hiphop") == {"videos": 16072948.0, "views": 230666496005.0}


def test_tiktok_unknown_tag_is_a_measured_absence(tmp_path):
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#qzxvkplmwtrhjn"])})
    measure_activity_if_due(cfg, session=_Session(tiktok=lambda n: _TT_ABSENT), now=T0)
    store = load_activity(cfg)
    assert store["tiktok"]["#qzxvkplmwtrhjn"]["absent"] is True
    assert recent_activity("tiktok", "#qzxvkplmwtrhjn", store=store, measurements={}, now=T0) == \
        Activity(0.0, None, iso_z(T0))


def test_absent_reading_is_never_a_baseline(tmp_path):
    """NEGATIVE CONTROL. A 10205 answer is a stated absence, never a baseline. Rotated into `prev` as 0 videos,
    a transient or false 10205 made the next real reading report the tag's whole lifetime count (16072948) as
    recent activity — the top of any ranking."""
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#hiphop"])})
    t8, t16 = T0 + timedelta(days=8), T0 + timedelta(days=16)
    measure_activity_if_due(cfg, session=_Session(tiktok=lambda n: _TT_ABSENT), now=T0)
    measure_activity_if_due(cfg, session=_Session(tiktok=lambda n: _tt_ok(videos="16072948")), now=t8)
    assert recent_activity("tiktok", "#hiphop", store=load_activity(cfg), measurements={}, now=t8) == \
        Activity(None, "no_baseline", iso_z(t8))
    measure_activity_if_due(cfg, session=_Session(tiktok=lambda n: _tt_ok(videos="16073000")), now=t16)
    assert recent_activity("tiktok", "#hiphop", store=load_activity(cfg), measurements={}, now=t16) == \
        Activity(6.5, None, iso_z(t16))                                   # 52 new videos in 8 days


def test_tiktok_activity_is_net_new_videos_per_day_between_two_observations():
    def at(d):
        return iso_z(T0 - timedelta(days=d))
    store = {"tiktok": {
        "#one": {"measured_at": at(1), "videos": 100.0, "views": 1.0},
        "#grew": {"measured_at": at(1), "videos": 170.0, "views": 9.0,
                  "prev": {"measured_at": at(8), "videos": 100.0, "views": 1.0}},
        "#wide": {"measured_at": at(1), "videos": 130.0, "views": 9.0,
                  "prev": {"measured_at": at(16), "videos": 100.0, "views": 1.0}},
        "#shrank": {"measured_at": at(1), "videos": 90.0, "views": 9.0,
                    "prev": {"measured_at": at(8), "videos": 100.0, "views": 1.0}},
        "#old": {"measured_at": at(8), "videos": 130.0, "views": 9.0,
                 "prev": {"measured_at": at(15), "videos": 100.0, "views": 1.0}}}}
    def read(t):
        return recent_activity("tiktok", t, store=store, measurements={}, now=T0)
    assert read("#one").reason == "no_baseline"
    assert read("#grew") == Activity(10.0, None, at(1))                  # 70 new videos in 7 days
    assert read("#wide").reason == "no_baseline"                         # pair more than 14 days apart
    assert read("#shrank") == Activity(0.0, None, at(1))                 # no net growth is TikTok's own count
    assert read("#old").reason == "stale"


def test_tiktok_remeasure_inside_a_day_keeps_the_baseline(tmp_path):
    """`_record` re-checks with `_is_due`: a reading with no baseline is taken again at a day, one with a
    baseline at 7 days."""
    cfg = Config(root=tmp_path)
    assert ta._record(cfg, "tiktok", "#t", {"videos": 100.0, "views": 1.0}, T0) is True
    assert ta._record(cfg, "tiktok", "#t", {"videos": 101.0, "views": 2.0}, T0 + timedelta(hours=1)) is False
    assert load_activity(cfg)["tiktok"]["#t"] == {"measured_at": iso_z(T0), "videos": 100.0, "views": 1.0}
    day1 = T0 + timedelta(days=1)
    assert ta._record(cfg, "tiktok", "#t", {"videos": 140.0, "views": 9.0}, day1) is True
    rec = load_activity(cfg)["tiktok"]["#t"]
    assert rec["prev"] == {"measured_at": iso_z(T0), "videos": 100.0, "views": 1.0}
    assert recent_activity("tiktok", "#t", store=load_activity(cfg), measurements={}, now=day1).value == 40.0
    assert ta._record(cfg, "tiktok", "#t", {"videos": 150.0, "views": 9.0}, day1 + timedelta(days=2)) is False


def test_a_first_tiktok_reading_is_read_again_a_day_later_and_its_post_ships(tmp_path):
    """NEGATIVE CONTROL. A TikTok tag's first reading has no baseline, and nothing read it again until it was 7
    days old: every post of a new video, and every TikTok post once the daemon resumed, held at least a week. A
    reading with no usable baseline is due again at a day old, and the pair reads as new videos per day."""
    from fanops.caption_compose import send_hold
    from fanops.ledger import Ledger
    from fanops.models import Clip, Moment, Platform, Post, Source
    from tag_line_fakes import name_tags
    cfg = Config(root=tmp_path)
    tags = ["#one", "#two", "#three"]
    _sidecar(cfg, {"src_1": _catalog(tags)})
    for t in tags:
        assert ta._record(cfg, "tiktok", t, {"videos": 1000.0, "views": 1.0}, T0 - timedelta(hours=25)) is True
    sess = _Session(tiktok=lambda n: _tt_ok(videos="1050"))
    assert measure_activity_if_due(cfg, session=sess, now=T0)["tiktok"] == {"measured": 3, "due": 3, "stopped": None}
    store = load_activity(cfg)
    for t in tags:                                                      # 50 new videos in 25 hours
        assert recent_activity("tiktok", t, store=store, measurements={}, now=T0).value == pytest.approx(48.0)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4"))
    led.add_moment(Moment(id="m_1", parent_id="src_1", start=0, end=7, reason="r"))
    led.add_clip(Clip(id="c_1", parent_id="m_1", path="/c_1.mp4"))
    led.add_post(Post(id="p_1", parent_id="c_1", account="a", account_id="1", platform=Platform.tiktok, caption="x"))
    name_tags(cfg, led, led.posts["p_1"], tags)
    assert send_hold(cfg, led, led.posts["p_1"], now=T0) is None


_NOT_DUE = {                                                             # (age of the reading, the reading)
    "no_baseline_23h": (timedelta(hours=23), {"videos": 100.0, "views": 1.0}),
    "baseline_2d": (timedelta(days=2), {"videos": 120.0, "views": 9.0,
                                        "prev": {"measured_at": iso_z(T0 - timedelta(days=3)), "videos": 100.0}}),
    "absent_2d": (timedelta(days=2), {"videos": 0.0, "views": 0.0, "absent": True}),
}


@pytest.mark.parametrize("age,rec", list(_NOT_DUE.values()), ids=list(_NOT_DUE))
def test_a_tiktok_reading_that_is_not_due_is_not_read(tmp_path, age, rec):
    """A reading with no usable baseline waits a day. One with a baseline, or a stated absence, keeps the 7-day
    cadence: at most one extra read per new tag, never a daily re-read."""
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#t"])})
    ta.activity_path(cfg).write_text(json.dumps({"tiktok": {"#t": {"measured_at": iso_z(T0 - age), **rec}}}))
    sess = _Session()
    assert measure_activity_if_due(cfg, session=sess, now=T0)["tiktok"] == {"measured": 0, "due": 0, "stopped": None}
    assert sess.hosts("tiktok.com") == []


def test_unattended_tick_measures_at_most_per_tick_due_tags(tmp_path):
    cfg = Config(root=tmp_path)
    names = [f"#tag{i}" for i in range(6)]
    _sidecar(cfg, {"src_1": _catalog(names)})
    sess = _Session()
    out = measure_activity_if_due(cfg, session=sess, now=T0)
    assert out["tiktok"] == {"measured": ta._PER_TICK, "due": 6, "stopped": None}
    assert len(sess.hosts("/tag/")) == 1                                 # one anonymous cookie bootstrap
    assert set(load_activity(cfg)["tiktok"]) == set(names[:ta._PER_TICK])


# ── YouTube ───────────────────────────────────────────────────────────────────────────────────────────────
def test_youtube_key_rides_the_header_only(tmp_path, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#torylanez"])})
    sess = _Session()
    measure_activity_if_due(cfg, session=sess, now=T0)
    (call,) = sess.hosts("googleapis.com")
    assert call["headers"]["x-goog-api-key"] == KEY
    assert KEY not in call["url"] and KEY not in json.dumps(call["params"])
    assert call["params"] == {"part": "snippet", "type": "video", "videoDuration": "short", "maxResults": "1",
                              "publishedAfter": "2026-11-24T12:00:00Z", "q": "#torylanez"}
    assert recent_activity("youtube", "#torylanez", store=load_activity(cfg), measurements={}, now=T0) == \
        Activity(12.0, None, iso_z(T0))


def test_youtube_zero_results_is_a_measured_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#quiet"])})
    measure_activity_if_due(cfg, session=_Session(youtube=lambda q: _yt_ok(0)), now=T0)
    assert recent_activity("youtube", "#quiet", store=load_activity(cfg), measurements={}, now=T0).value == 0.0


def test_missing_key_makes_no_youtube_call(tmp_path):
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#torylanez"])})
    sess = _Session()
    out = measure_activity_if_due(cfg, session=sess, now=T0)
    assert out["youtube"] == {"measured": 0, "due": 1, "stopped": "key_missing"}
    assert sess.hosts("googleapis.com") == []
    assert any(r["outcome"] == "unmeasured" and r.get("reason") == "key_missing" for r in _logs(cfg))
    assert recent_activity("youtube", "#torylanez", store=load_activity(cfg), measurements={}, now=T0).value is None


def test_quota_exhausted_mid_pass_keeps_what_was_measured(tmp_path, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#a", "#b", "#c"])})
    replies = iter([_yt_ok(5), _yt_err(403, "quotaExceeded")])
    out = measure_activity_if_due(cfg, session=_Session(youtube=lambda q: next(replies)), now=T0)
    assert out["youtube"] == {"measured": 1, "due": 3, "stopped": "quota_exhausted"}
    store = load_activity(cfg)
    assert set(store["youtube"]) == {"#a"}
    for t in ("#b", "#c"):
        assert recent_activity("youtube", t, store=store, measurements={}, now=T0) == \
            Activity(None, "quota_exhausted", None)


_FAILS = [                                                                  # platform-wide stops
    ("tiktok", {"tiktok": lambda n: _Resp(200, raw="")}, "blocked"),          # TikTok's refusal: an empty 200
    ("tiktok", {"tiktok": lambda n: _Resp(403, raw="")}, "blocked"),
    ("tiktok", {"page": lambda: _Resp(403, raw="")}, "blocked"),
    ("tiktok", {"tiktok": lambda n: _Resp(503, raw="")}, "unreachable"),
    ("tiktok", {"tiktok": lambda n: requests.ConnectionError("reset")}, "unreachable"),
    ("youtube", {"youtube": lambda q: _yt_err(403, "quotaExceeded")}, "quota_exhausted"),
    ("youtube", {"youtube": lambda q: _yt_err(403, "rateLimitExceeded")}, "rate_limited"),
    ("youtube", {"youtube": lambda q: _yt_err(400, "keyInvalid")}, "refused"),
    ("youtube", {"youtube": lambda q: _Resp(500, raw="")}, "unreachable"),
    ("youtube", {"youtube": lambda q: requests.Timeout("slow")}, "unreachable"),
    ("youtube", {"youtube": lambda q: _Resp(200, {"items": []})}, "shape"),
]


@pytest.mark.parametrize("plat,fakes,why", _FAILS)
def test_every_failure_leaves_the_tag_unmeasured_and_holds_the_platform(tmp_path, monkeypatch, plat, fakes, why):
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#torylanez"])})
    sess = _Session(**fakes)
    out = measure_activity_if_due(cfg, session=sess, now=T0)
    assert out[plat]["stopped"] == why
    store = load_activity(cfg)
    assert "#torylanez" not in store.get(plat, {})                       # nothing written: never a zero
    hold = timedelta(minutes=30) if why == "unreachable" else timedelta(hours=12)
    assert store["holds"][plat] == {"until": iso_z(T0 + hold), "reason": why, "since": iso_z(T0), "streak": 1}
    assert recent_activity(plat, "#torylanez", store=store, measurements={}, now=T0) == Activity(None, why, None)
    assert any(r["outcome"] == "unmeasured" and r.get("reason") == why and r["level"] == "error"
               and r.get("until") == iso_z(T0 + hold) for r in _logs(cfg))
    host = "tiktok.com" if plat == "tiktok" else "googleapis.com"
    before = len(sess.hosts(host))
    measure_activity_if_due(cfg, session=sess, now=T0 + hold - timedelta(minutes=1))
    assert len(sess.hosts(host)) == before                               # held: no request until the stop ends
    assert any(r["outcome"] == "held" and r.get("reason") == why for r in _logs(cfg))


# ── One tag's failure, a platform's stop, its streak, the last success (Unit: tag-source-health) ──────────────
_TAG_FAILS = [                                                           # one tag's own failure
    ("refused", lambda: _Resp(200, {"statusCode": 10101})),
    ("shape", lambda: _Resp(200, {"statusCode": 0, "challengeInfo": {}})),
    ("shape", lambda: _tt_ok(videos="0", views="5")),                    # the zeroed-counter pattern
]


@pytest.mark.parametrize("why,bad", _TAG_FAILS, ids=["refused", "shape_empty", "shape_zeroed"])
def test_one_tags_failure_is_recorded_on_it_and_the_pass_goes_on(tmp_path, why, bad):
    """NEGATIVE CONTROL. One tag TikTok refused, or answered in a shape that is not data, held the whole platform for
    12 hours, and `_due` tried that never-counted tag first again on every retry: TikTok counting stopped for good.
    The failure is marked on that tag, the other tags are counted, and the platform is not held."""
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#bad", "#good1", "#good2"])})
    out = measure_activity_if_due(cfg, session=_Session(tiktok=lambda n: bad() if n == "bad" else _tt_ok()), now=T0)
    assert out["tiktok"] == {"measured": 2, "due": 3, "stopped": None}
    store = load_activity(cfg)
    assert store["tiktok"]["#bad"] == {"failed": {"reason": why, "at": iso_z(T0)}}
    assert {"#good1", "#good2"} <= set(store["tiktok"]) and "tiktok" not in store.get("holds", {})
    assert recent_activity("tiktok", "#bad", store=store, measurements={}, now=T0) == \
        Activity(None, "count_failed", None)
    assert any(r["unit_id"] == "#bad" and r["outcome"] == "unmeasured" and r.get("reason") == why for r in _logs(cfg))


def test_a_pass_in_which_every_tag_fails_holds_the_platform(tmp_path):
    """Two or more tags tried and every one failed: TikTok is refusing everything, so the platform backs off for 12
    hours instead of being asked again every tick. One tag tried and failed is that tag's own failure: no hold."""
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#a", "#b"])})
    refuse = _Session(tiktok=lambda n: _Resp(200, {"statusCode": 10101}))
    assert measure_activity_if_due(cfg, session=refuse, now=T0)["tiktok"] == {"measured": 0, "due": 2,
                                                                              "stopped": "refused"}
    store = load_activity(cfg)
    assert store["holds"]["tiktok"] == {"until": iso_z(T0 + timedelta(hours=12)), "reason": "refused",
                                       "since": iso_z(T0), "streak": 1}
    assert {t: r["failed"]["reason"] for t, r in store["tiktok"].items()} == {"#a": "refused", "#b": "refused"}
    one = Config(root=tmp_path / "one")
    _sidecar(one, {"src_1": _catalog(["#a"])})
    assert measure_activity_if_due(one, session=refuse, now=T0)["tiktok"]["stopped"] is None
    assert "holds" not in load_activity(one)


def test_a_failed_tag_waits_a_day_before_it_is_tried_again(tmp_path):
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#bad", "#good"])})
    measure_activity_if_due(cfg, session=_Session(tiktok=lambda n: _Resp(200, {"statusCode": 10101})
                                                  if n == "bad" else _tt_ok()), now=T0)
    later = _Session()
    assert measure_activity_if_due(cfg, session=later, now=T0 + timedelta(hours=23))["tiktok"]["due"] == 0
    assert later.hosts("/api/challenge/detail/") == []
    out = measure_activity_if_due(cfg, session=later, now=T0 + timedelta(days=1))
    assert out["tiktok"] == {"measured": 2, "due": 2, "stopped": None}
    assert "failed" not in load_activity(cfg)["tiktok"]["#bad"]           # a count landed: the mark is gone


def test_a_failed_count_reads_count_failed_once_no_fresh_reading_is_left():
    failed = {"reason": "shape", "at": iso_z(T0 - timedelta(hours=1))}

    def at(d):
        return iso_z(T0 - timedelta(days=d))
    store = {"tiktok": {
        "#never": {"failed": failed},
        "#expired": {"measured_at": at(8), "videos": 100.0, "views": 1.0, "failed": failed},
        "#fresh": {"measured_at": at(2), "videos": 120.0, "views": 9.0, "failed": failed,
                   "prev": {"measured_at": at(3), "videos": 100.0}},
        "#old": {"measured_at": at(8), "videos": 100.0, "views": 1.0}}}

    def read(t):
        return recent_activity("tiktok", t, store=store, measurements={}, now=T0)
    assert read("#never") == Activity(None, "count_failed", None)
    assert read("#expired") == Activity(None, "count_failed", at(8))
    assert read("#fresh") == Activity(20.0, None, at(2))                  # a fresh reading still counts
    assert read("#old").reason == "stale"


def test_a_fresh_count_is_counted_again_from_day_six(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. A tag was counted again only once its reading had expired at 7 days, so every tag read
    stale between expiring and its next count, and its posts were held with nothing wrong. A reading is counted
    again from day 6, while it still counts."""
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#t"])})
    measure_activity_if_due(cfg, session=_Session(youtube=lambda q: _yt_ok(5)), now=T0)
    sess, d6 = _Session(youtube=lambda q: _yt_ok(9)), T0 + timedelta(days=6)
    assert measure_activity_if_due(cfg, session=sess, now=d6 - timedelta(minutes=1))["youtube"]["due"] == 0
    assert recent_activity("youtube", "#t", store=load_activity(cfg), measurements={}, now=d6).value == 5.0
    assert measure_activity_if_due(cfg, session=sess, now=d6)["youtube"] == {"measured": 1, "due": 1, "stopped": None}
    assert recent_activity("youtube", "#t", store=load_activity(cfg), measurements={}, now=d6).value == 9.0


def test_the_streak_grows_only_on_a_retry_after_the_hold(tmp_path):
    """A stop counts the retries that failed again. A pass while the hold still runs is a concurrent pass's: the record
    is left alone. The retry after the hold ran out adds one and keeps `since`."""
    cfg = Config(root=tmp_path)

    def stop():
        return load_activity(cfg)["holds"]["tiktok"]
    ta._hold(cfg, "tiktok", "blocked", T0)
    assert stop() == {"until": iso_z(T0 + timedelta(hours=12)), "reason": "blocked", "since": iso_z(T0), "streak": 1}
    ta._hold(cfg, "tiktok", "unreachable", T0 + timedelta(hours=1))         # concurrent: the hold still runs
    assert stop()["streak"] == 1 and stop()["reason"] == "blocked"
    t12 = T0 + timedelta(hours=12)
    ta._hold(cfg, "tiktok", "blocked", t12)                                 # the retry once it ran out
    assert stop() == {"until": iso_z(t12 + timedelta(hours=12)), "reason": "blocked", "since": iso_z(T0),
                      "streak": 2}


def test_tags_refused_again_after_their_wait_escalate_the_stop(tmp_path):
    """NEGATIVE CONTROL. When every due tag failed on its own, each waits `_BOOTSTRAP_GAP`, so the next try lands a day
    after the failure, outside a retry window of one `_HOLD`: the streak never reached 2 and the strip alert never
    fired. The window takes that wait in."""
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#a", "#b"])})
    refuse = _Session(tiktok=lambda n: _Resp(200, {"statusCode": 10101}))
    assert measure_activity_if_due(cfg, session=refuse, now=T0)["tiktok"]["stopped"] == "refused"
    assert load_activity(cfg)["holds"]["tiktok"]["streak"] == 1
    again = T0 + timedelta(hours=24, minutes=1)
    assert measure_activity_if_due(cfg, session=refuse, now=again)["tiktok"]["stopped"] == "refused"
    assert load_activity(cfg)["holds"]["tiktok"] == {"until": iso_z(again + timedelta(hours=12)), "reason": "refused",
                                                    "since": iso_z(T0), "streak": 2}
    assert ta.counting_stopped_signal(cfg) == [{"platform": "tiktok", "name": "TikTok", "reason": "refused",
                                                "since": iso_z(T0)}]


def test_a_failure_after_the_retry_window_starts_a_new_streak(tmp_path):
    """A stop no success cleared that fails again later than one more `_HOLD` plus `_BOOTSTRAP_GAP` after it ran out is
    a new stop: one blip weeks later is not a platform failing for weeks. A minute inside that window, it is the retry."""
    edge = T0 + ta._HOLD + ta._HOLD + ta._BOOTSTRAP_GAP                      # until + _HOLD + _BOOTSTRAP_GAP
    for at, since, streak in ((edge - timedelta(minutes=1), T0, 2), (edge + timedelta(minutes=1), None, 1)):
        cfg = Config(root=tmp_path / str(streak))
        ta._hold(cfg, "tiktok", "blocked", T0)
        ta._hold(cfg, "tiktok", "blocked", at)
        assert load_activity(cfg)["holds"]["tiktok"] == {"until": iso_z(at + ta._HOLD), "reason": "blocked",
                                                        "since": iso_z(since or at), "streak": streak}


def test_an_unreachable_platform_is_retried_soon_backing_off_to_the_full_hold(tmp_path):
    """NEGATIVE CONTROL. One TikTok ReadTimeout held counting for the whole 12-hour `_HOLD` (Dec 19: 41 queued posts
    held on the only channel still sending). No answer is the network's word, not the platform's: it is retried after
    30 minutes, twice as long after each retry that fails too, never longer than `_HOLD`. A refusal still waits it."""
    cfg = Config(root=tmp_path)
    at, waits = T0, []
    for _ in range(7):
        until = ta._hold(cfg, "tiktok", "unreachable", at)
        waits.append(until - at)
        at = until                                                       # the retry, once the stop ran out
    assert waits == [timedelta(minutes=m) for m in (30, 60, 120, 240, 480)] + [timedelta(hours=12)] * 2
    assert load_activity(cfg)["holds"]["tiktok"]["streak"] == 7
    assert ta._hold(cfg, "tiktok", "unreachable", at - timedelta(hours=1)) == at  # concurrent: the running stop's end
    refused = Config(root=tmp_path / "refused")
    assert ta._hold(refused, "tiktok", "blocked", T0) == T0 + timedelta(hours=12)


def test_an_unreachable_stop_is_lasting_only_once_unanswered_for_a_whole_hold():
    """Short retries put an unreachable stop at streak 2 within the hour, so the streak no longer says it will not
    clear on its own: it is lasting (doctor FAIL, every Studio page) once the platform has not answered for `_HOLD`.
    A refusal or limit is lasting on its failed retry, a changed shape at once."""
    stop = {"until": T0, "reason": "unreachable", "since": T0 - timedelta(hours=2), "streak": 3}
    assert ta.lasting(stop, T0) is False
    assert ta.lasting({**stop, "since": T0 - timedelta(hours=12)}, T0) is True
    assert ta.lasting({**stop, "reason": "blocked", "streak": 2}, T0) is True
    assert ta.lasting({**stop, "reason": "blocked", "streak": 1}, T0) is False
    assert ta.lasting({**stop, "reason": "shape", "streak": 1}, T0) is True
    assert ta.lasting(None, T0) is False


def test_a_hold_written_before_streaks_reads_as_streak_one():
    store = {"holds": {"tiktok": {"until": iso_z(T0), "reason": "blocked"}}}
    assert ta.counting_stop(store, "tiktok") == {"until": T0, "reason": "blocked",
                                                 "since": T0 - timedelta(hours=12), "streak": 1}
    assert ta.counting_stop(store, "youtube") is None


def test_a_success_clears_the_stop_and_stamps_the_last_success_in_one_transaction(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path)
    ta._hold(cfg, "tiktok", "blocked", T0 - timedelta(hours=13))
    ta._hold(cfg, "youtube", "quota_exhausted", T0 - timedelta(hours=1))
    edits, real = [], ta._edit
    monkeypatch.setattr(ta, "_edit", lambda c: (edits.append(c), real(c))[1])
    assert ta._record(cfg, "tiktok", "#t", {"videos": 5.0, "views": 1.0}, T0) is True
    assert len(edits) == 1                                                  # the reading, the stamp, the clear: one lock
    store = load_activity(cfg)
    assert store["tiktok"]["#t"]["measured_at"] == iso_z(T0)
    assert store["sources"]["tiktok"] == {"last_success_at": iso_z(T0)}
    assert "tiktok" not in store["holds"] and store["holds"]["youtube"]["reason"] == "quota_exhausted"


def test_a_missing_youtube_key_is_recorded_once_and_cleared(tmp_path, monkeypatch):
    """The measuring process records the key it found, so the doctor and the hold text read its environment, never
    their own. Written only when it changes."""
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#t"])})
    measure_activity_if_due(cfg, session=_Session(), now=T0)
    assert load_activity(cfg)["sources"]["youtube"] == {"key_missing": True}
    edits, real = [], ta._edit
    monkeypatch.setattr(ta, "_edit", lambda c: (edits.append(c), real(c))[1])
    measure_activity_if_due(cfg, session=_Session(), now=T0 + timedelta(hours=1))
    assert edits == []                                                      # unchanged: nothing written
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    t2 = T0 + timedelta(hours=2)
    measure_activity_if_due(cfg, session=_Session(), now=t2)
    assert load_activity(cfg)["sources"]["youtube"] == {"key_missing": False, "last_success_at": iso_z(t2)}


def test_a_tiktok_block_shows_on_every_surface_and_one_success_clears_them(tmp_path, monkeypatch):
    """END-TO-END NEGATIVE CONTROL. TikTok refused two passes 12 hours apart, and a queued TikTok post waits on names
    never counted. Fails on aed59d98: its chip read like the normal wait, the doctor had no TikTok row and the strip
    nothing. Now the chip names the stop, the doctor's TikTok row is a FAIL and every page carries the alert; the next
    successful count clears all three."""
    from fanops import doctor
    from fanops.caption_compose import send_hold
    from fanops.ledger import Ledger
    from fanops.models import Clip, Moment, Platform, Post, PostState, Source
    from fanops.studio import views
    from tag_line_fakes import name_tags
    monkeypatch.chdir(tmp_path)
    cfg = Config(root=tmp_path)
    tags = ["#one", "#two", "#three"]
    _sidecar(cfg, {"src_1": _catalog(tags)})
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4"))
    led.add_moment(Moment(id="m_1", parent_id="src_1", start=0, end=7, reason="r"))
    led.add_clip(Clip(id="c_1", parent_id="m_1", path="/c_1.mp4"))
    led.add_post(Post(id="p_1", parent_id="c_1", account="a", account_id="1", platform=Platform.tiktok, caption="x",
                      state=PostState.queued, scheduled_time="2026-12-01T12:00:00Z"))
    led.save()
    name_tags(cfg, led, led.posts["p_1"], tags)
    now = datetime.now(timezone.utc)
    blocked = _Session(tiktok=lambda n: _Resp(200, raw=""))
    for at in (now - timedelta(hours=25), now - timedelta(hours=13)):
        assert measure_activity_if_due(cfg, session=blocked, now=at)["tiktok"]["stopped"] == "blocked"

    def surfaces():
        held = Ledger.load(cfg)
        chip = send_hold(cfg, held, held.posts["p_1"], now=now)
        row = next(c for c in doctor._operational_sensor_checks(cfg) if c["label"].startswith("TikTok tag counting"))
        return chip, row, views.build_system_strip(cfg)["counting_stopped"]
    chip, row, alerts = surfaces()
    assert chip == "tags_incomplete: 0/3 (active on tiktok; 3 name this clip; tiktok counting stopped: blocked)"
    assert row["severity"] == "fail" and "TikTok is refusing" in row["hint"]
    assert alerts == [{"platform": "tiktok", "name": "TikTok", "reason": "blocked",
                       "since": iso_z(now - timedelta(hours=25))}]
    assert measure_activity_if_due(cfg, session=_Session(), now=now - timedelta(minutes=30))["tiktok"]["measured"] == 3
    chip, row, alerts = surfaces()
    assert chip == "tags_incomplete: 0/3 (active on tiktok; 3 name this clip; waiting for a second count)"
    assert row["severity"] == "info" and alerts == []


def test_api_key_never_reaches_the_log_or_the_store(tmp_path, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", KEY)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#torylanez"])})
    leak = requests.ConnectionError(f"Max retries exceeded with url: /youtube/v3/search?key={KEY}")
    measure_activity_if_due(cfg, session=_Session(youtube=lambda q: leak), now=T0)
    assert KEY not in cfg.log_path.read_text()
    assert KEY not in ta.activity_path(cfg).read_text()


# ── Universe, wiring, verb ────────────────────────────────────────────────────────────────────────────────
def test_candidates_are_catalog_names_without_artist_tags(tmp_path):
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_b": _catalog(["#torylanez", "#mohflow", "#hiphop"]),
                   "src_a": _catalog(["#hiphop", "#arabicrap"]),
                   "src_c": {"pile": ["#thecurtainisfacing"], "lock": ["#thecurtainisfacing"],
                             "researched_at": "2026-08-18T21:37:07Z"}})       # legacy slogan lock: no catalog_at
    assert candidate_tags(cfg) == ["#hiphop", "#arabicrap", "#torylanez"]


def test_torn_store_is_logged_and_never_overwritten(tmp_path):
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#torylanez"])})
    ta.activity_path(cfg).write_text("{torn")
    out = measure_activity_if_due(cfg, session=_Session(), now=T0)
    assert out == {"error": "ControlFileError"}
    assert ta.activity_path(cfg).read_text() == "{torn"
    assert any(r["outcome"] == "error" and r.get("err") == "ControlFileError" for r in _logs(cfg))


def test_run_pass_measures_tag_activity(tmp_path, monkeypatch):
    from fanops.cli import _cmd_run_pass
    monkeypatch.chdir(tmp_path)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, {"src_1": _catalog(["#torylanez"])})
    sess = _Session()
    monkeypatch.setattr(ta, "_new_session", lambda: sess)
    _cmd_run_pass(cfg, "2026-12-01T12:00:00Z")
    assert "#torylanez" in load_activity(cfg)["tiktok"]
    assert any(r["stage"] == "tag_activity" and r.get("reason") == "key_missing" for r in _logs(cfg))


def test_activity_verb_measures_every_due_tag(tmp_path, monkeypatch):
    from fanops.cli import main
    monkeypatch.setenv("FANOPS_ROOT", str(tmp_path))
    cfg = Config(root=tmp_path)
    names = [f"#tag{i}" for i in range(ta._PER_TICK + 2)]
    _sidecar(cfg, {"src_1": _catalog(names)})
    monkeypatch.setattr(ta, "_new_session", lambda: _Session())
    assert main(["hashtags", "activity"]) == 0
    assert set(load_activity(cfg)["tiktok"]) == set(names)
