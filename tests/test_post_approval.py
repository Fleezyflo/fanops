# tests/test_post_approval.py — Post approval gate (checkpoint 1 of the post-approval-lifecycle plan).
# Posts are born `awaiting_approval`; NOTHING publishes until the operator promotes them to `queued`.
# These tests pin the gate's safety contract: publish_due never fires an unapproved post, and the
# ledger transitions are in-lock guarded (a wrong-state call is a clean no-op).
from datetime import UTC, datetime

import pytest

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.timeutil import iso_z
from tests.conftest import on_zernio

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_PAST = "2020-01-01T00:00:00Z"
_FUTURE = "2099-01-01T00:00:00Z"


def _post(pid="p1", state=PostState.awaiting_approval, when=_PAST):
    return Post(
        id=pid,
        parent_id="c1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="fire",
        state=state,
        scheduled_time=when,
        public_url="https://www.instagram.com/p/c1/",
    )


# ---- Task 1: enum members ----
def test_poststate_has_awaiting_approval_and_rejected():
    assert PostState.awaiting_approval.value == "awaiting_approval"
    assert PostState.rejected.value == "rejected"


# ---- Task 3: ledger transitions ----
def test_approve_post_promotes_awaiting_to_queued(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(_post(when=_FUTURE))
        led.approve_post("p1")
    p = Ledger.load(cfg).posts["p1"]
    assert (p.state, p.scheduled_time) == (PostState.queued, _FUTURE)


def test_approve_post_refuses_a_post_without_a_time(tmp_path):
    # A queued post without a time never goes out, and nobody would notice.
    led = Ledger(Config(root=tmp_path))
    led.add_post(_post(when=None))
    with pytest.raises(ValueError, match="p1 has no time"):
        led.approve_post("p1")
    assert led.posts["p1"].state is PostState.awaiting_approval


def test_approve_post_wrong_state_is_noop(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(_post(state=PostState.published, when=_FUTURE))
        led.approve_post("p1")
    assert Ledger.load(cfg).posts["p1"].state is PostState.published


def test_reject_post_marks_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(_post())
        led.reject_post("p1")
    assert Ledger.load(cfg).posts["p1"].state is PostState.rejected


def test_reject_post_only_from_awaiting(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(_post(state=PostState.queued))
        led.reject_post("p1")
    assert Ledger.load(cfg).posts["p1"].state is PostState.queued  # not awaiting -> no-op


def test_unapprove_post_returns_queued_to_awaiting(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(_post(state=PostState.queued, when=_FUTURE))
        led.unapprove_post("p1")
    assert Ledger.load(cfg).posts["p1"].state is PostState.awaiting_approval


def test_unapprove_post_only_from_queued(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_post(_post(state=PostState.published, when=_FUTURE))
        led.unapprove_post("p1")
    assert Ledger.load(cfg).posts["p1"].state is PostState.published  # terminal -> no-op


# ---- Task 4: the publish gate ----
def test_publish_due_ignores_awaiting_approval(tmp_path, zernio):
    # The whole point: a due-by-schedule but UNAPPROVED post must never be submitted, with everything else in place.
    from fanops.post.run import publish_due

    cfg = Config(tmp_path, env=zernio.env)
    on_zernio(cfg, "a/instagram")
    with Ledger.transaction(cfg) as led:
        # Materialize `m1`: the clip named it but the row was never added. Harmless while the publish guard
        # failed OPEN on a missing ancestor; publish_due now asks Ledger.can_promote, which fails CLOSED, and
        # this test is about the APPROVAL gate — the lineage must not be what refuses the post.
        led.add_moment(
            Moment(id="m1", parent_id="src_1", start=0.0, end=7.0, reason="worth posting", state=MomentState.clipped)
        )
        led.add_clip(Clip(id="c1", parent_id="m1", path=str(cfg.clips / "c1.mp4"), state=ClipState.queued))
        led.add_post(_post(when=_PAST))  # past schedule, awaiting approval
    assert publish_due(cfg, now=iso_z(_NOW))["due"] == 0
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.awaiting_approval  # untouched
    assert zernio.asked == []


def test_publish_due_fires_approved_queued(tmp_path, mocker):
    # Control: once approved (queued) and due, the same post DOES publish.
    from fanops.post.run import publish_due

    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"})
    on_zernio(cfg, "a/instagram")
    with Ledger.transaction(cfg) as led:
        # Materialize `m1`: the clip named it but the row was never added. Harmless while the publish guard
        # failed OPEN on a missing ancestor; publish_due now asks Ledger.can_promote, which fails CLOSED, and
        # this test is about the APPROVAL gate — the lineage must not be what refuses the post.
        led.add_moment(
            Moment(id="m1", parent_id="src_1", start=0.0, end=7.0, reason="worth posting", state=MomentState.clipped)
        )
        clip = str(cfg.clips / "c1.mp4")
        led.add_clip(
            Clip(
                id="c1", parent_id="m1", path=clip, state=ClipState.queued, media_url="https://media.zernio.com/m/v.mp4"
            )
        )
        led.add_post(_post(state=PostState.queued, when=iso_z(_NOW)))
    import fanops.post.run as run

    class _OkPoster:
        def __init__(self, cfg):
            pass

        def publish(self, led_, post_id):
            led_.posts[post_id] = led_.posts[post_id].model_copy(update={"state": PostState.submitted})
            led_.posts[post_id].submission_id = "s"
            led_.posts[
                post_id
            ].public_url = "https://www.instagram.com/reel/AAA/"  # real permalink -> promotes to published
            return led_

    mocker.patch.object(run, "get_poster", return_value=_OkPoster(cfg))
    from tag_line_fakes import qualify_all

    qualify_all(cfg, now=_NOW)  # U3: a complete tag line, measured on this test's clock
    publish_due(cfg, now=iso_z(_NOW))
    assert Ledger.load(cfg).posts["p1"].state is PostState.published
