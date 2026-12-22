# tests/test_studio_tag_consistency.py — U3b: Studio shows the three-tag wire truthfully.
"""Every post ships exactly three tags (`tag_line`): named by its clip, active on its platform; fewer holds
it. These pin what Studio shows about that wire: each chip is a tag the post sends with the number it was
ranked by, a held post says why wherever it is listed, a held post is not due work, every caption box says
typed hashtags are removed, and the lock-era surfaces (tag swap, off-lock badge, rotation health, Home's
due count) stay retired. The tag decision itself is tests/test_tag_line.py's."""

import json
from datetime import datetime, timezone

import pytest

pytest.importorskip("flask")

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Fmt, Moment, MomentState, Platform, Post, PostState, Source
from tag_line_fakes import TAGS, name_tags, qualify

FUTURE = "2099-01-01T00:00:00Z"
PAST = "2020-01-01T00:00:00Z"
NOTE = (
    "Tags are chosen automatically: 3 per post, named in this clip and active on its platform. "
    "Hashtags typed here are removed."
)
_ENV = ("FANOPS_LIVE", "FANOPS_POSTER", "ZERNIO_API_KEY")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    return Config(root=tmp_path)


def _seed(cfg, posts, *, accounts=None):
    """Account `a` is active on every platform. `posts` = [(post_id, clip_id, platform, state, when)]; each
    clip hangs off its own moment of one source, so each clip's tag line is its own."""
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": accounts
                or [
                    {
                        "handle": "a",
                        "account_id": "1",
                        "platforms": ["instagram", "tiktok", "youtube"],
                        "status": "active",
                    }
                ]
            }
        )
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    for pid, cid, platform, state, when in posts:
        if cid not in led.clips:
            led.add_moment(
                Moment(
                    id=f"m_{cid}",
                    parent_id="src_1",
                    content_token=cid,
                    start=0,
                    end=7,
                    reason="r",
                    state=MomentState.clipped,
                    hook="HOOK",
                )
            )
            path = cfg.clips / f"{cid}.mp4"
            path.write_bytes(b"\x00\x00\x00\x18ftypmp42CLIP")
            led.add_clip(
                Clip(id=cid, parent_id=f"m_{cid}", path=str(path), aspect=Fmt.r9x16, state=ClipState.captioned)
            )
        led.add_post(
            Post(
                id=pid,
                parent_id=cid,
                account="a",
                account_id="1",
                platform=platform,
                caption="The pocket stays.",
                state=state,
                scheduled_time=when,
            )
        )
    led.save()
    return led


def _lock(cfg, lock, *, measurements=None):
    """A completed lock-era source lock; `qualify` later adds the catalog to the same row."""
    from fanops.source_tags_sidecar import source_tag_locks_path

    row = {"pile": list(lock), "lock": list(lock), "researched_at": "2026-08-17T00:00:00Z"}
    if measurements is not None:
        row["measurements"] = measurements
    path = source_tag_locks_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"src_1": row}))


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _now():
    return datetime.now(timezone.utc)


def test_review_chips_show_the_number_each_tag_was_ranked_by_in_its_platform_unit(cfg):
    """Each chip carries the post's own platform's recent-activity number (300/200/100 here), labelled with
    exactly what that platform's reader measures, in that platform's column — not the lock row's lock-era
    play counts (10 and 1 here)."""
    units = {
        "instagram": "top-Reel likes (7d)",  # current_top_reel_like_max_7d
        "tiktok": "tag views",  # statsV2.viewCount from one tag-detail call
        "youtube": "short videos (7d, approx.)",
    }  # search.list totalResults, videoDuration=short
    plats = (Platform.instagram, Platform.tiktok, Platform.youtube)
    led = _seed(cfg, [(f"p_{p.value}", "c1", p, PostState.awaiting_approval, FUTURE) for p in plats])
    _lock(cfg, list(TAGS), measurements={t: {"play_count": 10.0, "current_top_reel_play_max_7d": 1.0} for t in TAGS})
    for p in plats:
        qualify(cfg, led, led.posts[f"p_{p.value}"])
    html = _client(cfg).get("/review?account=all").data.decode()
    for plat, unit in units.items():
        label = f'aria-label="a {plat} review column"'
        at = html.index(label) + len(label)
        end = html.find('review column"', at)
        column = html[at : end if end >= 0 else len(html)]
        for value in (300, 200, 100):
            assert f" · {value} {unit}</span>" in column, (plat, value)
        assert not any(other in column for other in units.values() if other != unit), plat


@pytest.mark.parametrize(
    "value,text",
    [(48.0, "48"), (30 / 7, "4.3"), (118.5, "118.5"), (5730.5, "5730.5"), (0.142857, "0.14"), (0.04, "0.04")],
)
def test_a_chip_number_is_readable_and_a_positive_one_never_reads_zero(value, text):
    """NEGATIVE CONTROL. TikTok's number is a per-day rate, and a chip printed up to 10 decimal places: 30 new
    videos in 7 days read "4.2857142857". One decimal place at 1 or more, two significant digits under 1, so a
    tag counted active never reads "0"."""
    from fanops.studio.views_review import TagMetric

    assert TagMetric("#t", value, "tag views").value_text == text


def test_every_measured_platform_has_a_unit():
    from fanops import tag_activity

    assert set(tag_activity.UNITS) == {"instagram", *tag_activity._PLATFORMS}


def test_review_names_why_a_post_is_held(cfg):
    _seed(cfg, [("p1", "c1", Platform.instagram, PostState.awaiting_approval, FUTURE)])
    client = _client(cfg)
    for url in ("/review?account=all", "/review?account=a"):
        assert "tags_incomplete: 0/3" in client.get(url).data.decode(), url


def test_review_shows_no_off_lock_badge_for_a_post_that_qualifies(cfg):
    """The badge compared the send against the lock; the send is `tag_line`'s three, off the lock or not."""
    led = _seed(cfg, [("p1", "c1", Platform.instagram, PostState.awaiting_approval, FUTURE)])
    _lock(cfg, ["#keep"])
    qualify(cfg, led, led.posts["p1"])
    html = _client(cfg).get("/review?account=all").data.decode()
    assert 'id="card-c1"' in html
    assert "off-lock" not in html


def test_tag_swap_is_retired(cfg):
    """`tag_line` decides the line, so a swapped tag could never ship: the route, control and action are gone."""
    from fanops.studio import actions

    led = _seed(cfg, [("p1", "c1", Platform.instagram, PostState.awaiting_approval, FUTURE)])
    qualify(cfg, led, led.posts["p1"])
    client = _client(cfg)
    swap = client.post("/swap-tag/p1", data={"old_tag": TAGS[0], "new_tag": "#other", "swap": "card"})
    assert swap.status_code == 404
    html = client.get("/review?account=all").data.decode()
    assert 'name="new_tag"' not in html and "/swap-tag/" not in html
    assert not hasattr(actions, "swap_shipped_tag")


def test_caption_boxes_say_tags_are_chosen_automatically(cfg):
    """Hashtags typed into a caption never ship (`tag_line` decides the three), so every caption box says
    so beside it, inside its own form: the Review editor, the feed card, and the captions gate."""
    from fanops.agentstep import write_request

    _seed(cfg, [("p1", "c1", Platform.instagram, PostState.awaiting_approval, FUTURE)])
    write_request(
        cfg,
        kind="captions",
        key="c9",
        payload={
            "clip_id": "c9",
            "transcript_excerpt": "yo",
            "language": "en",
            "guidance": "",
            "surfaces": [{"surface": "a|instagram", "platform": "instagram"}],
        },
    )
    client = _client(cfg)
    for url, box in (
        ("/review?account=all", 'name="caption"'),
        ("/review?account=a", 'name="caption"'),
        ("/gates", 'name="caption__'),
    ):
        html = client.get(url).data.decode()
        at = html.find(box)
        assert at >= 0, url
        assert at < html.find(NOTE, at) < html.find("</form>", at), url


def test_publish_queue_names_why_a_queued_post_is_held(cfg):
    from fanops.studio.views_run import publish_queue

    led = _seed(
        cfg,
        [
            ("p_held", "c1", Platform.instagram, PostState.queued, PAST),
            ("p_ok", "c2", Platform.instagram, PostState.queued, PAST),
        ],
    )
    qualify(cfg, led, led.posts["p_ok"])
    rows = {r["post_id"]: r for r in publish_queue(cfg, now=_now())}
    assert (rows["p_held"].get("held") or "").startswith("tags_incomplete: 0/3")
    assert rows["p_ok"].get("held") is None
    assert "tags_incomplete: 0/3" in _client(cfg).get("/publish").data.decode()


def test_dryrun_preview_records_why_a_post_is_held(cfg):
    from fanops.post.dryrun import write_preview

    led = _seed(
        cfg,
        [
            ("p_held", "c1", Platform.instagram, PostState.queued, PAST),
            ("p_ok", "c2", Platform.instagram, PostState.queued, PAST),
        ],
    )
    qualify(cfg, led, led.posts["p_ok"])
    for pid in ("p_held", "p_ok"):
        write_preview(cfg, led.posts[pid], led)
    held = json.loads((cfg.scheduled / "p_held.json").read_text())
    sends = json.loads((cfg.scheduled / "p_ok.json").read_text())
    assert held.get("held", "").startswith("tags_incomplete: 0/3")
    assert "held" not in sends


def test_due_publish_plan_counts_only_posts_that_send(cfg):
    """Schedule's "Publish due (N)" and its confirm text both read this count."""
    from fanops.studio.views_schedule import due_publish_plan

    led = _seed(
        cfg,
        [
            ("p_ok", "c1", Platform.instagram, PostState.queued, PAST),
            ("p_held", "c2", Platform.instagram, PostState.queued, PAST),
        ],
    )
    qualify(cfg, led, led.posts["p_ok"])
    assert due_publish_plan(cfg, now=_now()).due == 1


def test_go_live_does_not_count_a_post_held_for_tags(cfg, monkeypatch):
    """The past-due gate counts what a live tick would drain; a post short of three tags is held, not fired."""
    from fanops.studio import golive

    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    live_ready = [
        {
            "handle": "@a",
            "account_id": "1",
            "platforms": ["instagram"],
            "status": "active",
            "integrations": {"instagram": "ig_1"},
            "backends": {"instagram": "zernio"},
        }
    ]
    led = _seed(cfg, [("p1", "c1", Platform.instagram, PostState.queued, PAST)], accounts=live_ready)
    held = golive.go_live(cfg, confirmed=False, now=_now())
    assert held.ok is False and "tick the confirm box" in (held.error or "")
    qualify(cfg, led, led.posts["p1"])
    drains = golive.go_live(cfg, confirmed=False, now=_now())
    assert drains.ok is False and "past-due" in (drains.error or "")
    assert cfg.is_live is False


def test_exposure_counts_only_what_will_send(cfg):
    """A held post's partial line does not ship while it is held, so it is no exposure."""
    from fanops.studio.views_schedule import tag_exposure

    led = _seed(
        cfg,
        [
            ("p_ok", "c1", Platform.instagram, PostState.queued, FUTURE),
            ("p_held", "c2", Platform.instagram, PostState.queued, FUTURE),
        ],
    )
    qualify(cfg, led, led.posts["p_ok"])
    name_tags(cfg, led, led.posts["p_held"], TAGS[:2])  # its clip names two of the three: held 2/3
    assert dict(tag_exposure(Ledger.load(cfg), cfg)["a"]) == {t: 1 for t in TAGS}


def test_views_read_the_tag_files_once_per_view(cfg, monkeypatch):
    """One read of the tag files per view, shared by every post's decision on it, not one per post."""
    import fanops.tag_line as tl
    from fanops.accounts import Accounts
    from fanops.studio.views_run import publish_queue
    from fanops.studio.views_review import review_buckets
    from fanops.studio.views_schedule import tag_exposure

    posts = [(f"p{i}", f"c{i}", Platform.instagram, PostState.awaiting_approval, FUTURE) for i in range(3)]
    posts += [(f"q{i}", f"d{i}", Platform.instagram, PostState.queued, FUTURE) for i in range(3)]
    _seed(cfg, posts)
    calls = []
    real = tl.load_relevance
    monkeypatch.setattr(tl, "load_relevance", lambda c: calls.append(c) or real(c))

    def reads(view) -> int:
        calls.clear()
        view()
        return len(calls)

    assert reads(lambda: tag_exposure(Ledger.load(cfg), cfg)) == 1
    assert reads(lambda: publish_queue(cfg, now=_now())) == 1
    assert reads(lambda: review_buckets(Ledger.load(cfg), Accounts.load(cfg), cfg, now=_now())) == 1


def test_home_counts_carry_no_due_count(cfg):
    """Home's `due_soon` counted every due queued post, held or not, and no template showed it."""
    from fanops.studio.views_home import home_status

    _seed(cfg, [("p1", "c1", Platform.instagram, PostState.queued, PAST)])
    assert "due_soon" not in home_status(cfg).counts


def test_hashtags_page_has_no_rotation_health(cfg):
    """Rotation health warned on identical consecutive lines; one clip and one set of measurements give one
    line by design, so the warning is retired."""
    assert "Rotation health" not in _client(cfg).get("/hashtags").data.decode()


def test_tag_copy_names_the_three_tag_wire(cfg):
    client = _client(cfg)
    hashtags = client.get("/hashtags").data.decode()
    assert "cap 4" not in hashtags and "pick only from that list" not in hashtags
    personas = client.get("/personas").data.decode()
    assert "come from the source lock" not in personas
    assert "3 named in its clip and active on its platform" in personas
