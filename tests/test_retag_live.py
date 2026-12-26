# tests/test_retag_live.py — `fanops retag-live`: the right 3 tags on an account's live posts, where they stand.
# Instagram edits each caption through the account's own web session (its API can't edit a published caption);
# the new text becomes the post's sent_content, so a re-run skips it. A held post is never touched, the first
# session error stops the run, and TikTok (no edit for an old post) decides only.
import pytest

pytest.importorskip("flask")
from tag_line_fakes import TAGS, line, qualify

from fanops.config import Config
from fanops.ig_safari_shell import WebThrottled
from fanops.ig_web_scrape import media_pk_from_url
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio import actions_crosspost
from tests.conftest import run_cli

_CODES = {"p1": "BAAAAAAAAAA", "p2": "CAAAAAAAAAA"}


class _Session:
    def __init__(self, fail_at=None):
        self.edits, self.fail_at = [], fail_at

    def edit_caption(self, pk, caption):
        if self.fail_at is not None and len(self.edits) == self.fail_at:
            raise WebThrottled("feedback_required")
        self.edits.append((pk, caption))


def _seed(cfg, platform=Platform.instagram, *, tags=TAGS):
    """Two live posts of account a0, each on its own clip, every one with `tags` qualifying for it."""
    cdir = cfg.clips
    cdir.mkdir(parents=True, exist_ok=True)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/show.mp4", language="en"))
        for pid, code in _CODES.items():
            led.add_moment(Moment(id=f"m_{pid}", parent_id="s1", content_token=pid, start=0, end=7, reason="r"))
            (cdir / f"c_{pid}.mp4").write_bytes(b"V")
            led.add_clip(
                Clip(
                    id=f"c_{pid}",
                    parent_id=f"m_{pid}",
                    path=str(cdir / f"c_{pid}.mp4"),
                    state=ClipState.queued,
                )
            )
            led.add_post(
                Post(
                    id=pid,
                    parent_id=f"c_{pid}",
                    account="a0",
                    account_id="0",
                    platform=platform,
                    caption="#old #tags #here #more",
                    state=PostState.published,
                    scheduled_time="2026-06-01T00:00:00Z",
                    public_url=f"https://www.instagram.com/reel/{code}/",
                )
            )
    led = Ledger.load(cfg)
    for post in led.posts.values():
        qualify(cfg, led, post, tags)


def test_media_pk_reads_the_shortcode_as_base_64():
    assert media_pk_from_url("https://www.instagram.com/reel/BA/") == "64"
    assert media_pk_from_url("https://www.instagram.com/p/B_/") == "127"
    assert media_pk_from_url("https://www.instagram.com/reel/AAAAAAAAAAB-extra/") == "1"  # only 11 characters
    assert media_pk_from_url("https://www.tiktok.com/@a/video/1") is None


def test_retags_each_instagram_post_in_place_and_a_rerun_skips_it(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    s = _Session()
    r = actions_crosspost.retag_live_posts(cfg, "a0", open_session=lambda c, user: s)
    assert r.ok and r.detail["edited"] == ["p1", "p2"] and r.detail["stopped"] is None
    assert s.edits == [(media_pk_from_url(f"https://www.instagram.com/reel/{c}/"), line()) for c in _CODES.values()]
    led = Ledger.load(cfg)
    assert [led.posts[p].sent_content for p in _CODES] == [line(), line()]
    assert all(led.posts[p].state is PostState.published for p in _CODES)
    again = actions_crosspost.retag_live_posts(cfg, "a0", open_session=lambda c, user: s)
    assert again.ok and again.detail["already_retagged"] == 2 and again.detail["edited"] == [] and len(s.edits) == 2


def test_a_held_post_is_never_touched(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, tags=TAGS[:2])  # two qualifying tags: held
    s = _Session()
    r = actions_crosspost.retag_live_posts(cfg, "a0", open_session=lambda c, user: s)
    assert r.ok and r.detail["to_retag"] == 0 and r.detail["edited"] == [] and s.edits == []
    assert sum(r.detail["held"].values()) == 2 and all(k.startswith("tags_incomplete: 2/3") for k in r.detail["held"])
    assert all(p.sent_content is None for p in Ledger.load(cfg).posts.values())


def test_a_live_clip_that_waits_to_be_cut_is_still_retagged(tmp_path):
    """The hook hold stops a clip from SENDING; a live post's video is already out, so only its tags can hold a retag."""
    from fanops.caption_compose import send_hold

    cfg = Config(root=tmp_path)
    _seed(cfg)
    with Ledger.transaction(cfg) as led:
        led.moments["m_p1"] = led.moments["m_p1"].model_copy(update={"hook": "He said it first"})
        led.set_moment_state("m_p1", MomentState.decided)
    led = Ledger.load(cfg)
    assert send_hold(cfg, led, led.posts["p1"]).startswith("hook_unburned")
    s = _Session()
    r = actions_crosspost.retag_live_posts(cfg, "a0", open_session=lambda c, user: s)
    assert r.ok and r.detail["edited"] == ["p1", "p2"] and r.detail["held"] == {}


def test_the_first_session_error_stops_the_run(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    r = actions_crosspost.retag_live_posts(cfg, "a0", open_session=lambda c, user: _Session(fail_at=1))
    assert r.ok and r.detail["edited"] == ["p1"] and r.detail["stopped"]["post_id"] == "p2"
    assert r.detail["stopped"]["error"].startswith("WebThrottled: feedback_required")
    led = Ledger.load(cfg)
    assert led.posts["p1"].sent_content == line() and led.posts["p2"].sent_content is None
    stuck = actions_crosspost.retag_live_posts(cfg, "a0", open_session=lambda c, user: _Session(fail_at=0))
    assert not stuck.ok and "stopped before any edit" in stuck.error


def test_dry_run_and_limit_edit_nothing(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)

    def no_session(c, user):
        raise AssertionError("a dry run opens no session")

    r = actions_crosspost.retag_live_posts(cfg, "a0", dry_run=True, limit=1, open_session=no_session)
    assert r.ok and r.detail["to_retag"] == 2 and r.detail["would_retag"] == [{"post_id": "p1", "tags": list(TAGS)}]
    assert run_cli(cfg, "retag-live", "a0", "--dry-run") == 0 and run_cli(cfg, "retag-live", "nobody") == 2
    assert all(p.sent_content is None for p in Ledger.load(cfg).posts.values())
    assert not actions_crosspost.retag_live_posts(cfg, "a0", limit=0).ok


def test_tiktok_decides_only(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, Platform.tiktok)
    dry = actions_crosspost.retag_live_posts(cfg, "a0", dry_run=True)
    assert dry.ok and [w["tags"] for w in dry.detail["would_retag"]] == [list(TAGS), list(TAGS)]
    live = actions_crosspost.retag_live_posts(cfg, "a0", open_session=lambda c, user: _Session())
    assert not live.ok and "no in-place caption edit on tiktok" in live.error
