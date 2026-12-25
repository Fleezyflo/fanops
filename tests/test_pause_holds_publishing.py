"""The operator pause holds every send, by every path (`fanops pause`, the 00_control/paused marker).

`publish_due` and `publish_post` own the hold: while the marker exists they make no claim, no media upload
and no network call. Stepping still works — `fanops advance` and Studio Run move the pipeline and say the
publish was held — and both Studio publish buttons refuse with a reason naming the marker. Every paused test
fails on a tree without the hold: the positive control shows this same root, unpaused, ships its post."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from tag_line_fakes import qualify_all

import fanops.pipeline as pipeline
import fanops.post.run as run
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.pipeline_run import _paused_path, set_paused
from fanops.timeutil import iso_z
from tests.conftest import on_zernio
from tests.fakes import FakeHost

_LIVE_URL = "https://www.instagram.com/reel/AAA/"


def _live_root(tmp_path, zernio) -> Config:
    """Publishing is on, and one approved post is due now and has its three tags."""
    cfg = Config(tmp_path, env=zernio.env, host=FakeHost(now=datetime.now(UTC)))
    on_zernio(cfg, "a/instagram", account_id="98432")
    f = cfg.clips / "c1.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_moment(
            Moment(id="mom_1", parent_id="src_1", start=0.0, end=7.0, reason="worth posting", state=MomentState.clipped)
        )
        led.add_clip(Clip(id="c1", parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="98432",
                platform=Platform.instagram,
                caption="ship it",
                created_at=iso_z(cfg.host.now()),
                scheduled_time=iso_z(cfg.host.now()),
                state=PostState.queued,
            )
        )
    qualify_all(cfg)
    zernio.publishes(_LIVE_URL)
    return cfg


def _nothing_sent(cfg, zernio) -> None:
    """Zernio was asked for nothing, and the post was not claimed (a claim makes it submitting)."""
    assert zernio.asked == []
    assert Ledger.load(cfg).posts["p1"].state is PostState.queued


def _steps(cfg) -> list[str]:
    """The steps that a pass has done, in their order."""
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    return [r["unit_id"] for r in rows if (r["stage"], r["outcome"]) == ("step", "ok")]


def _paused_lines(cfg) -> list[dict]:
    """run.log's `publish paused` records."""
    if not cfg.log_path.exists():
        return []
    recs = (json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip())
    return [r for r in recs if r.get("stage") == "publish" and r.get("outcome") == "paused"]


def test_publish_due_holds_every_send_while_paused(tmp_path, zernio):
    cfg = _live_root(tmp_path, zernio)
    set_paused(cfg, True)
    assert run.publish_due(cfg) == {"paused": True}
    _nothing_sent(cfg, zernio)
    [line] = _paused_lines(cfg)  # one `publish paused` line, naming the marker
    assert line["unit_id"] == "-" and line["marker"] == str(_paused_path(cfg))


def test_publish_post_refuses_while_paused(tmp_path, zernio):
    cfg = _live_root(tmp_path, zernio)
    set_paused(cfg, True)
    assert run.publish_post(cfg, "p1") is None
    _nothing_sent(cfg, zernio)
    [line] = _paused_lines(cfg)
    assert line["unit_id"] == "p1" and line["marker"] == str(_paused_path(cfg))


def test_a_pass_steps_but_sends_nothing_while_paused(tmp_path, zernio):
    cfg = _live_root(tmp_path, zernio)
    set_paused(cfg, True)
    summary = pipeline.advance(cfg)
    _nothing_sent(cfg, zernio)
    assert _steps(cfg)[-2:] == ["reconcile", "make"]  # the pass ran on past the held publish
    assert summary["publish_paused"] is True  # the summary says the pause held it


def test_make_clips_runs_a_pass_that_sends_nothing_while_paused(tmp_path, zernio):
    from fanops.studio.app import create_app

    cfg = _live_root(tmp_path, zernio)
    set_paused(cfg, True)
    app = create_app(cfg)
    app.config.update(TESTING=True)
    r = app.test_client().post("/run/prepare", data={"confirm": "1"})  # a live pass needs the confirm box
    assert r.status_code == 200
    assert "Publishing is paused" in r.get_data(as_text=True)  # the Run panel says the pause held it
    _nothing_sent(cfg, zernio)


def test_studio_publish_now_refuses_with_the_pause_reason(tmp_path, zernio):
    from fanops.studio import actions_publish

    cfg = _live_root(tmp_path, zernio)
    set_paused(cfg, True)
    res = actions_publish.publish_now(cfg, "p1", confirmed=True)
    assert res.ok is False and "paused" in res.error and str(_paused_path(cfg)) in res.error
    _nothing_sent(cfg, zernio)


def test_advance_publishes_as_before_without_the_pause(tmp_path, zernio):
    # The positive control: the same root, unpaused, ships its post — so each test above fails on a tree
    # without the hold because the hold is missing, not because the post could never send.
    cfg = _live_root(tmp_path, zernio)
    summary = pipeline.advance(cfg)
    assert zernio.asked.count("POST /posts") == 1 and summary["publish_paused"] is False
    assert Ledger.load(cfg).posts["p1"].state is PostState.published
