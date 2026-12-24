"""Measuring the names of unsent Instagram posts: the next post's names first, Meta for its 30 names a week, Safari for
the rest."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeHost
from instagram_fakes import GRAPH, TOKEN, USER_ID, Meta, Safari, answered, found, item
from tag_line_fakes import measure, name_tags

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.hashtag_refresh import measure_instagram
from fanops.hashtags import LIKES, LIKES_AT, load_measurements
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from fanops.tag_activity import recent_activity
from fanops.timeutil import iso_z

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
THIRTY_OTHERS = [f"#other{i:02d}" for i in range(30)]
LIMIT_REACHED = {"code": 18, "error_subcode": 2207034, "type": "OAuthException", "message": "quota"}


def _cfg(root, *, safari=None, meta=None, now=NOW):
    env = {**(meta.env if meta else {}), "FANOPS_IG_SCRAPE_USER": ",".join(safari.windows) if safari else ""}
    host = FakeHost(run={"osascript": safari} if safari else {}, http=meta.http if meta else {}, now=now)
    return Config(root, env=env, host=host)


def _reels(*names, likes=100):
    return {name: found(item(likes, NOW - timedelta(hours=1))) for name in names}


def _posts(cfg, *names, platform=Platform.instagram, start=NOW, state=PostState.queued):
    """One unsent post for each name, an hour apart in this order; its clip names that tag alone. Their ids run the other
    way and they are saved in the reverse order, so that only the slot says which comes first."""
    led = Ledger.load(cfg)
    led.add_source(Source(id="src", source_path="/s.mp4", language="en", state=SourceState.moments_decided))
    made = []
    for i, name in reversed(list(enumerate(names))):
        pid = f"{platform.value}{len(names) - i:02d}"
        led.add_moment(
            Moment(
                id=f"m_{pid}",
                parent_id="src",
                content_token=pid,
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
            )
        )
        led.add_clip(Clip(id=f"c_{pid}", parent_id=f"m_{pid}", path="/c.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id=pid,
                parent_id=f"c_{pid}",
                account="a",
                account_id="1",
                platform=platform,
                caption="x",
                state=state,
                scheduled_time=iso_z(start + timedelta(hours=i + 1)),
            )
        )
        made.append((led.posts[pid], name))
    led.save()
    for post, name in made:
        name_tags(cfg, led, post, [name])


def _numbers(cfg):
    return {name: rec.get(LIKES) for name, rec in load_measurements(cfg).items()}


def _lines(cfg, outcome):
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()] if cfg.log_path.exists() else []
    return [r for r in rows if r["stage"] == "tags" and r["outcome"] == outcome]


def _later(root, cfg, wait, **host):
    """The same installation, `wait` later."""
    return _cfg(root, now=cfg.host.now() + wait, **host)


def test_the_next_post_is_measured_first(tmp_path):
    names = [f"#n{i:02d}" for i in range(40)]
    meta = Meta(dict.fromkeys(names, 50), now=NOW)
    cfg = _cfg(tmp_path, meta=meta)
    _posts(cfg, *names)
    measure_instagram(cfg)
    assert _numbers(cfg) == dict.fromkeys(names[:30], 50.0)
    assert list(meta.counted) == names[:30]
    assert [a for a in meta.asked if a.startswith("h_")] == [f"h_{n[1:]}/top_media" for n in names[:30]]


def test_metas_limit_does_not_stop_safari(tmp_path):
    names = ["#a", "#b", "#c", "#d"]
    meta = Meta(dict.fromkeys(names, 50), now=NOW, counted=THIRTY_OTHERS)
    safari = Safari("one", "two", "three", answers=_reels(*names))
    cfg = _cfg(tmp_path, safari=safari, meta=meta)
    _posts(cfg, *names)
    measure_instagram(cfg)
    assert meta.asked == [f"{USER_ID}/recently_searched_hashtags"]
    assert safari.searched == [("one", "#a"), ("two", "#b"), ("three", "#c")]  # one search for each login in a tick
    assert _numbers(cfg) == {"#a": 100.0, "#b": 100.0, "#c": 100.0}
    assert [(r["unit_id"], r["number"], r["source"]) for r in _lines(cfg, "measured")] == [
        ("#a", "100", "safari"),
        ("#b", "100", "safari"),
        ("#c", "100", "safari"),
    ]
    measure_instagram(cfg)
    assert safari.searched[3:] == [("one", "#d")]


def test_metas_searches_serve_only_the_posted_names(tmp_path):
    """One whole tick over a video with twelve names of which one waiting post uses three."""
    from fanops.cli_run import cmd_run_pass

    now = datetime.now(UTC)  # the steps before this one still read the Mac's own clock
    posted, others = ["#a", "#b", "#c"], [f"#x{i}" for i in range(9)]
    meta = Meta(dict.fromkeys(posted + others, 50), now=now)
    cfg = _cfg(tmp_path, meta=meta, now=now)
    _posts(cfg, "#a", start=now + timedelta(days=1), state=PostState.awaiting_approval)
    led = Ledger.load(cfg)
    name_tags(cfg, led, led.posts["instagram01"], posted, catalog=others)
    for name in posted + others:
        measure(cfg, "tiktok", name, 1.0)
    cmd_run_pass(cfg, iso_z(now))
    assert _numbers(cfg) == dict.fromkeys(posted, 50.0)
    assert sorted(meta.counted) == posted
    assert len(meta.asked) == 7  # what counts now, then a search and the top posts for each name


def test_a_name_that_counts_already_is_measured_again(tmp_path):
    """Within seven days Meta answers again for a name without counting it, also when 30 names count."""
    meta = Meta({"#a": 70}, now=NOW, counted=["#a", *THIRTY_OTHERS[:29]])
    cfg = _cfg(tmp_path, meta=meta)
    _posts(cfg, "#a")
    measure(cfg, "instagram", "#a", 50.0, now=NOW - timedelta(days=6))
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 70.0}
    assert meta.asked == [f"{USER_ID}/recently_searched_hashtags", "h_a/top_media"]


def test_a_number_younger_than_six_days_asks_nobody(tmp_path):
    cfg = _cfg(tmp_path)  # any request or program would end the test
    _posts(cfg, "#a")
    measure(cfg, "instagram", "#a", 50.0, now=NOW - timedelta(days=5))
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 50.0}


def test_only_unsent_instagram_posts_ask(tmp_path):
    cfg = _cfg(tmp_path)
    _posts(cfg, "#a", platform=Platform.tiktok)
    _posts(cfg, "#b", state=PostState.rejected)
    measure_instagram(cfg)
    assert _numbers(cfg) == {}


SEARCH = [
    item(300, NOW - timedelta(days=2)),
    item(120, NOW - timedelta(days=6)),
    item(99999, NOW - timedelta(hours=1), hidden=True),
    item(9000, NOW - timedelta(days=10)),
    item(5000, NOW - timedelta(hours=1), kind="feed"),
    item(7000, NOW - timedelta(hours=1), kind="carousel_container"),
]


def test_the_number_is_the_most_liked_reel_of_the_last_seven_days(tmp_path):
    """Not an older Reel, no photo, and no Reel that hides its likes."""
    cfg = _cfg(tmp_path, safari=Safari("one", answers={"#a": found(*SEARCH)}))
    _posts(cfg, "#a")
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 300.0}


def test_metas_number_is_the_most_liked_reel_of_the_last_seven_days(tmp_path):
    def row(likes, age, kind="REELS"):
        shown = {} if likes is None else {"like_count": likes}  # Meta leaves hidden likes out
        at = (NOW - age).strftime("%Y-%m-%dT%H:%M:%S+0000")
        return {"media_product_type": kind, "timestamp": at, **shown}

    meta = Meta({"#a": 0}, now=NOW)
    http = meta.http
    http["GET", f"{GRAPH}/h_a/top_media"] = (
        200,
        {
            "data": [
                row(300, timedelta(days=2)),
                row(120, timedelta(days=6)),
                row(None, timedelta(hours=1)),
                row(9000, timedelta(days=10)),
                row(5000, timedelta(hours=1), "FEED"),
            ]
        },
    )
    cfg = Config(tmp_path, env=meta.env, host=FakeHost(http=http, now=NOW))
    _posts(cfg, "#a")
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 300.0}
    assert [(r["number"], r["source"]) for r in _lines(cfg, "measured")] == [("300", "graph")]


def test_metas_list_without_reels_says_nothing_about_a_name(tmp_path):
    """Until 16 February 2027 Meta lists photos and carousels alone. Safari takes every name in the same tick, and Meta
    is asked for one list, not for one per name."""
    names = ["#a", "#b", "#c"]
    meta = Meta(dict.fromkeys(names, 50), now=NOW, counted=[*names, *THIRTY_OTHERS[:27]], reels=False)
    safari = Safari("one", "two", answers=_reels(*names))
    cfg = _cfg(tmp_path, safari=safari, meta=meta)
    _posts(cfg, *names)
    measure_instagram(cfg)
    assert meta.asked == [f"{USER_ID}/recently_searched_hashtags", "h_a/top_media"]
    assert _numbers(cfg) == {"#a": 100.0, "#b": 100.0}
    assert {rec["source"] for rec in load_measurements(cfg).values()} == {"safari"}
    (line,) = _lines(cfg, "meta_stopped")
    assert line["level"] == "info" and line["reason"] == "GraphListsNoReels"


def test_meta_can_add_a_number_and_never_says_there_is_none(tmp_path):
    """Its list holds the most popular posts, so a recent Reel can be missing in it. Safari looks for one."""
    meta = Meta({"#b": 50}, now=NOW)
    http = meta.http
    old = {"media_product_type": "REELS", "like_count": 9000, "timestamp": "2026-12-01T00:00:00+0000"}
    http["GET", f"{GRAPH}/h_a/top_media"] = (200, {"data": [old]})
    http["GET", f"{GRAPH}/ig_hashtag_search"] = [
        (200, {"data": [{"id": "h_a"}]}),
        (200, {"data": [{"id": "h_b"}]}),
        (200, {"data": []}),
    ]
    safari = Safari("one", "two", answers=_reels("#a", "#nobody"))
    host = FakeHost(run={"osascript": safari}, http=http, now=NOW)
    cfg = Config(tmp_path, env={**meta.env, "FANOPS_IG_SCRAPE_USER": "one,two"}, host=host)
    _posts(cfg, "#a", "#b", "#nobody")
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 100.0, "#b": 50.0, "#nobody": 100.0}
    assert {name: rec["source"] for name, rec in load_measurements(cfg).items()} == {
        "#a": "safari",
        "#b": "graph",
        "#nobody": "safari",
    }


def test_a_week_without_a_reel_keeps_the_older_number_with_its_date(tmp_path):
    safari = Safari("one", answers={"#a": found(item(9000, NOW - timedelta(days=9))), "#b": found()})
    cfg = _cfg(tmp_path, safari=safari)
    _posts(cfg, "#a", "#b")
    measure(cfg, "instagram", "#a", 50.0, now=NOW - timedelta(days=8))
    before = load_measurements(cfg)["#a"][LIKES_AT]
    measure_instagram(cfg)
    measure_instagram(cfg)
    known, now = load_measurements(cfg), cfg.host.now()
    assert known["#a"][LIKES] == 50.0 and known["#a"][LIKES_AT] == before
    assert LIKES not in known["#b"]
    for name in ("#a", "#b"):
        assert recent_activity("instagram", name, store={}, measurements=known, now=now).reason == "no_recent_reel"
    measure_instagram(cfg)  # both have their answer
    assert len(safari.searched) == 2


def test_a_name_that_meta_refuses_goes_to_safari(tmp_path):
    meta = Meta({"#b": 50}, now=NOW)
    http = meta.http
    refused = {"error": {"code": 100, "error_subcode": 2207024, "type": "OAuthException", "message": "does not exist"}}
    answers = [(400, refused), (200, {"data": [{"id": "h_b"}]})]
    http["GET", f"{GRAPH}/ig_hashtag_search"] = answers
    safari = Safari("one", answers=_reels("#a"))
    host = FakeHost(run={"osascript": safari}, http=http, now=NOW)
    cfg = Config(tmp_path, env={**meta.env, "FANOPS_IG_SCRAPE_USER": "one"}, host=host)
    _posts(cfg, "#a", "#b")
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 100.0, "#b": 50.0}
    assert safari.searched == [("one", "#a")]


def test_a_refused_token_is_one_line_and_never_shown(tmp_path):
    meta = Meta({"#a": 50}, now=NOW)
    said = f"Error validating access token {TOKEN}: Session has expired on 20-Aug-26."
    meta.refusal = (400, {"error": {"code": 190, "error_subcode": 463, "type": "OAuthException", "message": said}})
    cfg = _cfg(tmp_path, safari=Safari("one", answers=_reels("#a")), meta=meta)
    _posts(cfg, "#a")
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 100.0}  # Safari took it
    (line,) = _lines(cfg, "meta_stopped")
    assert line["level"] == "error" and line["code"] == "190" and "Session has expired" in line["err"]
    assert len(meta.asked) == 1
    assert all(TOKEN not in f.read_text() for f in tmp_path.rglob("*") if f.suffix in (".json", ".log"))


@pytest.mark.parametrize(
    "said",
    [
        pytest.param((400, {"error": LIMIT_REACHED}), id="its_limit"),
        pytest.param((400, {"error": {"code": 4, "message": "rate"}}), id="a_throttle"),
        pytest.param((502, "<html>bad gateway</html>"), id="an_outage"),
    ],
)
def test_when_meta_stops_answering_safari_takes_the_rest(tmp_path, said):
    meta = Meta({"#a": 50, "#b": 50}, now=NOW)
    http = meta.http
    http["GET", f"{GRAPH}/h_b/top_media"] = said
    safari = Safari("one", answers=_reels("#b"))
    host = FakeHost(run={"osascript": safari}, http=http, now=NOW)
    cfg = Config(tmp_path, env={**meta.env, "FANOPS_IG_SCRAPE_USER": "one"}, host=host)
    _posts(cfg, "#a", "#b")
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 50.0, "#b": 100.0}
    assert len(_lines(cfg, "meta_stopped")) == 1


def test_a_refused_login_leaves_its_name_to_the_next_one(tmp_path):
    login = answered("<!DOCTYPE html>", url="https://www.instagram.com/accounts/login/?next=%2Fexplore%2F")
    answers = _reels("#a", "#b")
    safari = Safari("one", "two", answers={"#a": [login, answers["#a"]], "#b": answers["#b"]})
    cfg = _cfg(tmp_path, safari=safari)
    _posts(cfg, "#a", "#b")
    measure_instagram(cfg)
    assert safari.searched == [("one", "#a"), ("two", "#a")]
    assert _numbers(cfg) == {"#a": 100.0}
    (line,) = _lines(cfg, "login_stopped")
    assert (line["unit_id"], line["level"], line["reason"]) == ("one", "error", "LoginRequired")
    cfg = _later(tmp_path, cfg, timedelta(days=3), safari=safari)
    measure_instagram(cfg)
    assert safari.searched[2:] == [("two", "#b")]  # the refused login waits for `fanops hashtags scrape-login`


def test_a_name_without_an_answer_does_not_block_the_names_behind_it(tmp_path):
    """Instagram's page never answers for one name. Its next try is a day later, and the names behind it go on."""
    safari = Safari("one", answers={"#stuck": "", **_reels("#b")})
    cfg = _cfg(tmp_path, safari=safari)
    _posts(cfg, "#stuck", "#b")
    measure_instagram(cfg)
    read = recent_activity("instagram", "#stuck", store={}, measurements=load_measurements(cfg), now=NOW)
    assert read.value is None and read.reason == "count_failed"
    cfg = _later(tmp_path, cfg, timedelta(minutes=31), safari=safari)  # the login's own wait is over
    measure_instagram(cfg)
    assert safari.searched == [("one", "#stuck"), ("one", "#b")] and _numbers(cfg) == {"#stuck": None, "#b": 100.0}
    cfg = _later(tmp_path, cfg, timedelta(hours=1), safari=safari)
    measure_instagram(cfg)
    assert len(safari.searched) == 2
    safari.answers["#stuck"] = _reels("#stuck")["#stuck"]
    cfg = _later(tmp_path, cfg, timedelta(days=1), safari=safari)
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#b": 100.0, "#stuck": 100.0}


def test_a_window_that_was_closed_finds_its_name_in_the_same_tick(tmp_path):
    """The page needs seconds to load. A search typed into it before that is never sent."""
    safari = Safari(answers=_reels("#a"))
    safari.slow = 12
    host = FakeHost(run={"osascript": safari}, now=NOW)
    cfg = Config(tmp_path, env={"FANOPS_IG_SCRAPE_USER": "one"}, host=host)
    _posts(cfg, "#a")
    measure_instagram(cfg)
    assert safari.done == [("opened", "one"), ("loaded", "one")] and safari.searched == [("one", "#a")]
    assert _numbers(cfg) == {"#a": 100.0} and _lines(cfg, "login_stopped") == []


def test_a_search_that_the_page_never_sent_is_not_the_names_fault(tmp_path):
    """Instagram changed its page, say: the login waits as after any stop, and the name goes to the next one."""
    safari = Safari("one", "two", answers=_reels("#a"))
    safari.deaf.add("one")
    cfg = _cfg(tmp_path, safari=safari)
    _posts(cfg, "#a")
    measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 100.0} and safari.searched == [("two", "#a")]
    (line,) = _lines(cfg, "login_stopped")
    assert (line["unit_id"], line["level"], line["reason"]) == ("one", "error", "NotSent")


def test_a_closed_safari_names_its_reason(tmp_path):
    safari = Safari("one", answers={})
    safari.refuses = (
        "execution error: You must enable “Allow JavaScript from Apple Events” in the Developer section. (8)"
    )
    cfg = _cfg(tmp_path, safari=safari)
    _posts(cfg, "#a")
    measure_instagram(cfg)
    (line,) = _lines(cfg, "login_stopped")
    assert line["level"] == "warning" and "Developer > Allow JavaScript from Apple Events" in line["err"]
    assert _numbers(cfg) == {}


def test_a_torn_store_is_left_as_it_is(tmp_path):
    cfg = _cfg(tmp_path)
    _posts(cfg, "#a")
    cfg.hashtags_path.write_text('{"#a": {"measured_at"')
    with pytest.raises(ControlFileError, match="hashtags"):
        measure_instagram(cfg)
    assert cfg.hashtags_path.read_text() == '{"#a": {"measured_at"'


def test_each_answer_is_kept_at_once(tmp_path):
    """A stop in the middle loses nothing that was measured before it."""
    meta = Meta({"#a": 50, "#b": 60}, now=NOW)
    http = meta.http
    http["GET", f"{GRAPH}/h_b/top_media"] = KeyboardInterrupt()
    cfg = Config(tmp_path, env=meta.env, host=FakeHost(http=http, now=NOW))
    _posts(cfg, "#a", "#b")
    with pytest.raises(KeyboardInterrupt):
        measure_instagram(cfg)
    assert _numbers(cfg) == {"#a": 50.0}


def test_the_tick_counts_the_posts_that_wait_for_a_tag(tmp_path):
    from fanops.tag_line import log_waiting

    cfg = _cfg(tmp_path)
    _posts(cfg, "#a", "#b")
    _posts(cfg, "#a", platform=Platform.tiktok)
    _posts(cfg, "#c", platform=Platform.youtube, start=NOW + timedelta(days=8))
    log_waiting(cfg)
    (line,) = _lines(cfg, "waiting")
    assert (line["instagram"], line["instagram_due"]) == ("2", "2")
    assert (line["tiktok"], line["tiktok_due"]) == ("1", "1")
    assert "youtube" not in line and "youtube_due" not in line  # due later than the coming week
    led = Ledger.load(cfg)
    three = ["#x", "#y", "#z"]
    name_tags(cfg, led, led.posts["instagram01"], three)
    for name in three:
        measure(cfg, "instagram", name, 5.0, now=NOW)
    log_waiting(cfg)
    assert _lines(cfg, "waiting")[1]["instagram"] == "1"
