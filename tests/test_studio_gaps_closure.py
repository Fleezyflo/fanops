# Gap-closure: preview media, review_nav, casting gates, retry rate-limit.
import json
import re
from pathlib import Path

import pytest

pytest.importorskip("flask")

from fanops.config import Config
from fanops.health import refresh_strip_metrics
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio import views_home
from fanops.studio.preview_media import media_path_for_post


def _accounts(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@a",
                        "account_id": "ig1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "integrations": {"instagram": "ig1"},
                    }
                ]
            }
        )
    )


def _seed_awaiting(cfg, hook="WAIT", source_path="/v.mp4"):
    cdir = cfg.clips
    cdir.mkdir(parents=True, exist_ok=True)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path=source_path, language="en"))
    led.add_moment(
        Moment(
            id="m1",
            parent_id="s1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            state=MomentState.clipped,
            hook=hook,
        )
    )
    (cdir / "c0.mp4").write_bytes(b"V" * 100)
    led.add_clip(Clip(id="c0", parent_id="m1", path=str(cdir / "c0.mp4"), state=ClipState.queued))
    led.add_post(
        Post(
            id="p0",
            parent_id="c0",
            account="a",
            account_id="ig1",
            platform=Platform.instagram,
            caption="c",
            state=PostState.awaiting_approval,
        )
    )
    led.save()


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def test_a_link_into_review_names_the_account(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg)
    assert views_home.review_nav_params(cfg, "a") == {"account": "a"}


def test_preview_media_returns_playable_path(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg, hook="HOOK")
    led = Ledger.load(cfg)
    path = media_path_for_post(cfg, led, "p0")
    assert path and Path(path).exists()


def test_the_next_step_leads_to_the_account_that_waits(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg)
    refresh_strip_metrics(cfg)  # the pump's own snapshot; without one the next step is to look at the pump
    html = _client(cfg).get("/run").data.decode()
    assert re.search(r'class="spine-next" href="([^"]+)"', html)[1] == "/review?account=a"


def test_zero_post_clips_surfaces_orphans(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    cdir = cfg.clips
    cdir.mkdir(parents=True, exist_ok=True)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path="/v.mp4", language="en"))
    led.add_moment(
        Moment(id="m1", parent_id="s1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
    )
    (cdir / "orph.mp4").write_bytes(b"V")
    led.add_clip(Clip(id="orph", parent_id="m1", path=str(cdir / "orph.mp4"), state=ClipState.queued))
    led.save()
    assert len(views_home.zero_post_clips(cfg)) == 1


def test_home_renders_zero_post_clip_warning(tmp_path):
    # home.html's {% if zero_post_clips %} block must actually receive the projection —
    # the view existed but the route never passed it, so the warning silently never rendered.
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    cdir = cfg.clips
    cdir.mkdir(parents=True, exist_ok=True)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path="/v.mp4", language="en"))
    led.add_moment(
        Moment(id="m1", parent_id="s1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
    )
    (cdir / "orph.mp4").write_bytes(b"V")
    led.add_clip(Clip(id="orph", parent_id="m1", path=str(cdir / "orph.mp4"), state=ClipState.queued))
    led.save()
    html = _client(cfg).get("/").data.decode()
    assert "birthed zero posts" in html and "zero-post-line" in html
