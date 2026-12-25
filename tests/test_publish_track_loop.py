"""AUDIT C4 — the money loop must close: publish -> track -> analyzed.

No current test spans publish -> track, so the gap between what a poster produces (a `published`
post) and what `pull_metrics` requires to bind a metrics row (a non-null `submission_id`) was
invisible: the green suite hid a dead learning loop. This test drives the REAL `publish_due` on a
LIVE backend (Zernio on a port of this Mac), then runs `pull_metrics` with an injected metrics row keyed on the post's
submission_id, and asserts the post reaches `analyzed`."""

from __future__ import annotations

from datetime import UTC, datetime

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.post.run import publish_due
from fanops.timeutil import iso_z
from fanops.track import pull_metrics
from tests.conftest import on_zernio


def test_live_published_post_reaches_analyzed(tmp_path, zernio):
    cfg = Config(tmp_path, env=zernio.env)
    zernio.publishes("https://www.instagram.com/reel/AAA/")
    on_zernio(cfg, "a/instagram", account_id="42")
    led = Ledger.load(cfg)
    # A due (past-scheduled) queued post whose clip is uploaded already, so publish_due needs no ffmpeg/upload
    # — it exercises exactly the publish->state path under test.
    led.add_moment(Moment(id="m1", parent_id="src1", start=0.0, end=7.0, reason="r", state=MomentState.clipped))
    uploaded = "https://media.zernio.com/m/v.mp4"
    led.add_clip(
        Clip(id="c1", parent_id="m1", path=str(tmp_path / "c1.mp4"), media_url=uploaded, state=ClipState.rendered)
    )
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="42",
            platform=Platform.instagram,
            caption="hello",
            created_at=iso_z(datetime.now(UTC)),
            scheduled_time=iso_z(datetime.now(UTC)),
            state=PostState.queued,
        )
    )
    led.save()  # persist for the self-loading publish_due

    # publish live (past schedule => due now): queued -> submitting -> submitted -> published
    from tag_line_fakes import qualify_all

    qualify_all(cfg)  # U3: the post carries a complete tag line
    publish_due(cfg)
    led = Ledger.load(cfg)
    p = led.posts["p1"]
    assert p.state is PostState.published
    assert p.submission_id == "z1", "published post must carry a trackable submission_id"

    # track: a metrics row keyed on the submission_id binds and advances published -> analyzed
    rows = [{"postSubmissionId": "z1", "metrics": {"saves": 30, "shares": 25, "retention": 0.8, "reach": 1000}}]
    led = pull_metrics(led, cfg, rows)
    p = led.posts["p1"]
    assert p.state is PostState.analyzed, "C4: the money loop must reach analyzed"
    assert p.metrics["saves"] == 30 and "lift_score" in p.metrics
