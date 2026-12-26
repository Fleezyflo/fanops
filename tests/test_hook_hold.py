"""A post waits while its clip does not show the hook of its moment (`caption_compose.hook_hold`). A new decision, or a clip that
was cut without its hook until December 2026, leaves the moment `decided`: until the clip is cut, the file at its path is the
earlier one. `send_hold` says so to every publish path and every page."""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from tag_line_fakes import qualify

from fanops import doctor
from fanops.accounts import Accounts
from fanops.caption_compose import send_hold
from fanops.clip import clip_id
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import ClipState, MomentState, PostState, SourceState
from fanops.pipeline import _stage_refresh_caption_requests, make_clips
from fanops.post.publish_errors import is_transient_failure
from fanops.post.publish_requeue import _requeue_rate_limited_for_daemon, _requeue_transient_failed_for_daemon
from fanops.post.run import _publish_one, publish_due
from fanops.reconcile import reconcile_due
from fanops.studio import golive
from fanops.studio.actions_publish import publish_now
from fanops.studio.views_posted import classify_post_delivery, posted_library
from fanops.studio.views_review import cards
from fanops.studio.views_run import publish_queue
from fanops.studio.views_schedule import inflight_watch, schedule_rows, tag_exposure
from fanops.timeutil import iso_z
from tests.conftest import on_zernio, post_waits
from tests.fakes import FakeHost, video_tools
from tests.fixtures.ffmpeg_stderr import logged

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
CID = clip_id("m_p1")
HELD = f"hook_unburned: {CID} (not cut yet)"
BLOB = '{"hook": null, "hook_frames_unread": true, "request_id": null}'  # an answer that was stored as the hook


def _held(tmp_path, zernio, *, hook="wait for the beat switch", when=None, clock=NOW) -> Config:
    """One approved Instagram post that is due, with three tags that qualify, whose moment waits to be cut. The pages, the doctor
    and `publish_now` ask the real clock: for them `clock` is None."""
    env = zernio.env | {"FANOPS_SMART_FRAMING": "0"}
    cfg = Config(tmp_path, env=env, host=FakeHost(run=video_tools(), now=NOW))
    on_zernio(cfg, "a/instagram", account_id="ig_1")
    due = iso_z(when or NOW - timedelta(seconds=60))
    post_waits(cfg, "p1", state=PostState.queued, scheduled_time=due, post_type="post", caption="He said it first.")
    with Ledger.transaction(cfg) as led:
        led.moments["m_p1"] = led.moments["m_p1"].model_copy(
            update={"hook": hook, "transcript_excerpt": "He said it first."}
        )
        led.set_moment_state("m_p1", MomentState.decided)
        led.set_source_state("src_1", SourceState.moments_decided)
    led = Ledger.load(cfg)
    qualify(cfg, led, led.posts["p1"], now=clock)
    return cfg


def _post(cfg):
    return Ledger.load(cfg).posts["p1"]


def test_a_post_waits_until_its_clip_is_cut(tmp_path, zernio):
    cfg = _held(tmp_path, zernio)
    summary = publish_due(cfg, now=iso_z(NOW))
    assert (summary["published"], summary["hook_unburned"], summary["tags_incomplete"]) == (0, 1, 0)
    post = _post(cfg)
    assert (post.state, post.error_reason, post.error_kind) == (PostState.queued, HELD, None)
    assert len(logged(cfg, "hook_unburned")) == 1 and zernio.created == []
    make_clips(cfg, set())
    summary = publish_due(cfg, now=iso_z(NOW + timedelta(seconds=30)))
    assert summary["hook_unburned"] == 0 and len(zernio.created) == 1
    assert _post(cfg).state is not PostState.queued


def test_the_claim_and_the_button_ask_the_same(tmp_path, zernio):
    cfg = _held(tmp_path, zernio, clock=None)
    tally = Counter()
    assert (
        _publish_one(cfg, "p1", "zernio", accounts=Accounts.load(cfg), account_id="ig_1", tally=tally, due_cutoff=NOW)
        is None
    )
    assert tally == {"hook_unburned": 1}
    pressed = publish_now(cfg, "p1", confirmed=True)
    assert not pressed.ok and pressed.error == f"post p1 is held — {HELD}"
    assert zernio.created == [] and _post(cfg).state is PostState.queued


def test_every_page_shows_that_the_post_is_held(tmp_path, zernio):
    """It is held, sends no tags, and is neither due nor late."""
    now = datetime.now(UTC)
    cfg = _held(tmp_path, zernio, when=now - timedelta(hours=6), clock=None)
    led = Ledger.load(cfg)
    [row] = [r for r in schedule_rows(led, cfg, now=now) if r.post_id == "p1"]
    assert row.blocked_reason == HELD and tag_exposure(led, cfg) == {"a": []}
    [waits] = [r for r in publish_queue(cfg, now=now) if r["post_id"] == "p1"]
    assert waits["held"] == HELD and cards(cfg, led, [led.posts["p1"]], now=now)[0].held == HELD
    assert doctor._due_posts_check(cfg, led, Accounts.load(cfg))["ok"] is True
    asked = golive.go_live(cfg, confirmed=False, now=now)
    assert not asked.ok and "past-due" not in asked.error and "confirm it" in asked.error


def test_a_held_post_is_never_read_as_a_failure(tmp_path, zernio):
    """The reason stands in `error_reason` of a queued post. Nothing may count it as an error, try it again or ask for it."""
    cfg = _held(tmp_path, zernio)
    publish_due(cfg, now=iso_z(NOW))
    led, held = Ledger.load(cfg), _post(cfg)
    assert held.error_reason == HELD and not is_transient_failure(held)
    assert classify_post_delivery(held) == "queued" and inflight_watch(led, cfg, now=NOW) == []
    assert posted_library(led, cfg, delivery="failed") == [] and posted_library(led, cfg, delivery="all") == []
    assert _requeue_transient_failed_for_daemon(cfg) == 0 and _requeue_rate_limited_for_daemon(cfg) == 0
    zernio.asked.clear()
    reconcile_due(cfg)
    assert zernio.asked == [] and _post(cfg) == held


@pytest.mark.parametrize("hook", [BLOB, "", None])
def test_a_moment_without_a_hook_holds_nothing(tmp_path, zernio, hook):
    """An answer that was stored in the hook's place is no text for the screen (`on_screen_hook`)."""
    cfg = _held(tmp_path, zernio, hook=hook)
    led = Ledger.load(cfg)
    assert send_hold(cfg, led, led.posts["p1"], now=NOW) is None


def test_no_captions_are_asked_for_the_earlier_clip(tmp_path, zernio):
    cfg = _held(tmp_path, zernio)
    with Ledger.transaction(cfg) as led:
        led.set_clip_state(CID, ClipState.rendered)
        _stage_refresh_caption_requests(led, cfg, Accounts.load(cfg), get_logger(cfg))
    assert not list(cfg.agent_io.rglob("captions/*")) and Ledger.load(cfg).clips[CID].state is ClipState.rendered
    assert json.dumps(Ledger.load(cfg).clips[CID].meta_captions) == "{}"
