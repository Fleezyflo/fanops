"""The Review page: which posts it shows, what a card says, and what an approval with changes does.
tests/smoke/test_review.py presses the same buttons in a browser."""

import re

import pytest

pytest.importorskip("flask")

from fanops.clip import clip_id
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import ClipState, MomentState, PostState
from fanops.studio.actions_approve import approve_posts, approve_with_edits
from fanops.studio.app import create_app
from fanops.studio.views_review import cards
from tests.conftest import on_zernio, post_waits
from tests.fakes import FakeHost, video_tools


@pytest.fixture
def cfg(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0"}, host=FakeHost(run=video_tools()))
    on_zernio(cfg, "a/instagram", "b/tiktok")
    return cfg


def _get(cfg, path):
    answer = create_app(cfg).test_client().get(path)
    assert answer.status_code == 200
    return answer.text


def _shown(html):
    return re.findall(r'name="ids" value="([^"]+)"', html)


def _card(cfg, pid):
    led = Ledger.load(cfg)
    return cards(cfg, led, [led.posts[pid]], now=cfg.host.now())[0]


def test_with_several_accounts_the_page_asks_which(cfg):
    post_waits(cfg, "p1")
    post_waits(cfg, "p2")
    post_waits(cfg, "p3", account="b", platform="tiktok")
    html = _get(cfg, "/review")
    assert _shown(html) == [] and "Pick an account" in html
    assert re.findall(r'\?account=(\w)">\w <span class="cta-badge">(\d)<', html) == [("a", "2"), ("b", "1")]
    assert _shown(_get(cfg, "/review?account=a")) == ["p1", "p2"]


def test_the_only_account_with_work_opens_by_itself(cfg):
    post_waits(cfg, "p1")
    assert _shown(_get(cfg, "/review")) == ["p1"]


def test_nothing_to_decide_is_said(cfg):
    assert "Nothing waits for a decision" in _get(cfg, "/review")
    post_waits(cfg, "p1")
    assert "Nothing waits for b" in _get(cfg, "/review?account=b")


def test_the_posts_of_a_resting_account_can_be_reached(cfg):
    post_waits(cfg, "p1")
    cfg.accounts_path.write_text(cfg.accounts_path.read_text().replace('"active"', '"planned"', 1))
    html = _get(cfg, "/review?account=a")
    assert _shown(html) == ["p1"] and '<span class="muted">planned</span>' in html


def test_a_post_whose_moment_is_out_of_use_is_not_shown(cfg):
    post_waits(cfg, "p1")
    post_waits(cfg, "p2")
    with Ledger.transaction(cfg) as led:
        led.set_moment_state("m_p1", MomentState.retired)
    assert _shown(_get(cfg, "/review?account=a")) == ["p2"]


def test_the_newest_day_comes_first_and_a_videos_clips_stay_together(cfg):
    post_waits(cfg, "old", created_at="2026-01-02T10:00:00Z")
    post_waits(cfg, "late", source="src_2", start=50)
    post_waits(cfg, "other", source="src_1")
    post_waits(cfg, "early", source="src_2", start=10)
    assert _shown(_get(cfg, "/review?account=a")) == ["other", "early", "late", "old"]


def test_twelve_cards_at_a_time_and_the_next_ones_on_scrolling(cfg):
    for i in range(14):
        post_waits(cfg, f"p{i:02}", start=i)
    html = _get(cfg, "/review?account=a")
    assert _shown(html) == [f"p{i:02}" for i in range(12)]
    more = _get(cfg, re.search(r'id="feed-sentinel"[^>]*hx-get="([^"]+)"', html)[1].replace("&amp;", "&"))
    assert _shown(more) == ["p12", "p13"] and "feed-sentinel" not in more


@pytest.mark.parametrize("only", ["source=src_2", "batch=b2"])
def test_a_link_to_one_video_or_batch_shows_and_counts_only_its_posts(cfg, only):
    post_waits(cfg, "p1", batch_id="b1")
    post_waits(cfg, "p2", source="src_2", batch_id="b2")
    html = _get(cfg, f"/review?account=a&{only}")
    assert _shown(html) == ["p2"] and 'data-waits="1"' in html
    assert re.search(r'id="review-live"[^>]*hx-get="([^"]+)"', html)[1] == f"/review/live?account=a&amp;{only}"
    assert "<strong>1</strong> to decide" in _get(cfg, f"/review/live?account=a&{only}&shown=1")
    assert all(only in url for url in re.findall(r'hx-post="([^"]+)"', html) if "/posts/" in url)


def test_the_strip_offers_what_came_since_the_page_was_drawn(cfg):
    post_waits(cfg, "p1")
    post_waits(cfg, "p2")
    assert "1 new: load them" in _get(cfg, "/review/live?account=a&shown=1")
    assert "load them" not in _get(cfg, "/review/live?account=a&shown=2")
    assert "2 new: load them" in _get(cfg, "/review/live?account=a&shown=nonsense")


def test_the_slot_on_the_card_is_the_slot_an_approval_gives(cfg):
    post_waits(cfg, "p1")
    post_waits(cfg, "by_hand", scheduled_time="2026-01-09T18:30:00Z")
    said = {pid: _card(cfg, pid).slot for pid in ("p1", "by_hand")}
    assert said["by_hand"] == "2026-01-09T18:30:00Z"
    for pid, slot in said.items():
        assert approve_posts(cfg, [pid]).ok
        assert Ledger.load(cfg).posts[pid].scheduled_time == slot


def test_the_length_is_the_clips_and_the_posts_where_the_clip_has_none(cfg):
    post_waits(cfg, "cut_again", clip={"cut_seconds": 9.5})
    post_waits(cfg, "old_clip", clip={"cut_seconds": None}, cut_seconds=15.0)
    assert _card(cfg, "cut_again").seconds == 9.5
    assert _card(cfg, "old_clip").seconds == 15.0
    assert '<span class="feed-seconds">9.5 s</span>' in _get(cfg, "/review?account=a")


def test_a_hook_the_file_does_not_carry_is_drawn_over_the_player(cfg):
    post_waits(cfg, "bare", clip={"hook_burn_failed": True})
    post_waits(cfg, "burned")
    assert re.findall(r'<p class="hook-preburn" aria-hidden="true">([^<]+)<', _get(cfg, "/review?account=a")) == [
        "HOOK bare"
    ]


def test_a_clip_on_hold_waits_in_its_accounts_feed_until_it_is_let_go(cfg):
    post_waits(cfg, "p1", clip={"held": True, "held_reason": "off-brand: 'sorry'", "state": ClipState.held})
    post_waits(cfg, "p2", clip={"held": True, "held_reason": "caption_given_up: 3 tries", "state": ClipState.held})
    post_waits(cfg, "p3", account="b", clip={"held": True, "held_reason": "not a's"})
    html = _get(cfg, "/review?account=a")
    assert "off-brand: &#39;sorry&#39;" in html and "not a&#39;s" not in html
    assert re.findall(r'hx-post="/unhold/[^"]+"[^>]*>([^<]+)<', html) == ["Release", "Ask again"]
    held = clip_id("m_p1")
    html = create_app(cfg).test_client().post(f"/unhold/{held}?account=a").text
    assert f'id="held-{held}"' not in html and f'id="held-{clip_id("m_p2")}"' in html
    clip = Ledger.load(cfg).clips[held]
    assert (clip.held, clip.state) == (False, ClipState.captioned)


def test_an_approval_with_changes_saves_both_boxes(cfg):
    post_waits(cfg, "p1")
    boxes = {"caption": "A better line. #typed", "hook": "A NEW HOOK"}
    html = create_app(cfg).test_client().post("/posts/approve-with-edits/p1?account=a", data=boxes).text
    led = Ledger.load(cfg)
    assert (led.posts["p1"].state, led.posts["p1"].caption) == (PostState.queued, "A better line.")
    assert led.posts["p1"].edited_at and led.moments["m_p1"].hook == "A NEW HOOK"
    assert "A NEW HOOK" in (cfg.clips / f"{clip_id('m_p1')}.ass").read_text()  # what ffmpeg burned into the clip
    assert "Approved 1" in html


@pytest.mark.parametrize("hook", ["HOOK p1", None])  # None: a page from before the hook had its box
def test_an_approval_without_changes_edits_nothing(cfg, hook):
    post_waits(cfg, "p1")
    assert approve_with_edits(cfg, "p1", caption="Caption p1.", hook=hook).ok
    led = Ledger.load(cfg)
    assert (led.posts["p1"].state, led.posts["p1"].edited_at) == (PostState.queued, None)
    assert led.moments["m_p1"].hook == "HOOK p1"


def test_a_caption_the_brand_check_refuses_leaves_the_post_waiting(cfg):
    post_waits(cfg, "p1")
    result = approve_with_edits(cfg, "p1", caption="stream now — link in bio", hook="A NEW HOOK")
    led = Ledger.load(cfg)
    assert not result.ok and "caption rejected" in (result.error or "")
    assert led.posts["p1"].state is PostState.awaiting_approval and led.moments["m_p1"].hook == "HOOK p1"


def test_a_hook_that_cannot_be_cut_leaves_the_post_waiting(cfg):
    post_waits(cfg, "p1")
    (cfg.sources / "src_1.mp4").unlink()
    cfg.host = FakeHost(run={**video_tools(), "ffmpeg": 1})
    result = approve_with_edits(cfg, "p1", caption="Caption p1.", hook="A NEW HOOK")
    led = Ledger.load(cfg)
    assert not result.ok and "re-burn render failed" in (result.error or "")
    assert led.posts["p1"].state is PostState.awaiting_approval and led.moments["m_p1"].hook == "HOOK p1"
