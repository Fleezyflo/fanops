# Gap-closure: preview media, review_nav, casting gates, retry rate-limit.
import json
from pathlib import Path

import pytest

pytest.importorskip("flask")
from datetime import UTC

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, ErrorKind, Fmt, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio import actions, actions_recover, views_home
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
    led.add_clip(Clip(id="c0", parent_id="m1", path=str(cdir / "c0.mp4"), aspect=Fmt.r9x16, state=ClipState.queued))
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


def test_review_nav_params_includes_focus(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg)
    p = views_home.review_nav_params(cfg, "a")
    assert p["view"] == "account" and p["focus"] == 1 and p["account"] == "a"


def test_focus_uses_media_preview_url(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg, hook="HOOK")
    html = _client(cfg).get("/review?account=@a&view=account&focus=1&fi=0").data.decode()
    assert "/media/p0" in html


def test_preview_media_returns_playable_path(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg, hook="HOOK")
    led = Ledger.load(cfg)
    path = media_path_for_post(cfg, led, "p0")
    assert path and Path(path).exists()


@pytest.mark.parametrize("refusals", [0, 9])
def test_retry_rate_limited_failures(tmp_path, refusals):
    # The operator's retry skips the daemon's one-hour rate-limit cool-off: a 429 taken this second re-queues at once,
    # however often the platform has refused the post before.
    from datetime import datetime

    from fanops.timeutil import iso_z

    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg, hook=None)
    led = Ledger.load(cfg)
    p = led.posts["p0"].model_copy(
        update={
            "state": PostState.failed,
            "error_reason": "zernio 429",
            "error_kind": ErrorKind.rate_limit,
            "submission_started_at": iso_z(datetime.now(UTC)),
            "daemon_transient_retry": refusals,
        }
    )
    led.posts["p0"] = p
    led.save()
    res = actions_recover.retry_rate_limited_failures(cfg)
    assert res.ok and res.detail["retried"] == 1
    assert Ledger.load(cfg).posts["p0"].state is PostState.queued


def test_spine_next_links_focus_review(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg)
    html = _client(cfg).get("/run").data.decode()
    assert "focus=1" in html and "view=account" in html


def test_restore_persona_hook_render_fail_leaves_stripped(tmp_path):
    # Real restore_persona_hook (no render_moment patch). Missing source makes the reburn fail.
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg, hook=None, source_path=str(tmp_path / "missing.mp4"))
    led = Ledger.load(cfg)
    led.moments["m1"] = led.moments["m1"].model_copy(update={"hook_removed": "STRIPPED"})
    led.save()
    res = actions.restore_persona_hook(cfg, "p0")
    assert not res.ok
    led2 = Ledger.load(cfg)
    assert led2.moments["m1"].hook is None
    assert led2.moments["m1"].hook_removed == "STRIPPED"


def test_retry_rate_limit_one_per_account_not_a_blast(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg, hook=None)
    led = Ledger.load(cfg)
    for pid in ("p0", "p1"):
        if pid not in led.posts:
            led.add_post(
                Post(
                    id=pid,
                    parent_id="c0",
                    account="a",
                    account_id="ig1",
                    platform=Platform.instagram,
                    caption="c",
                    state=PostState.failed,
                    error_reason="zernio 429",
                    error_kind=ErrorKind.rate_limit,
                )
            )
        else:
            led.posts[pid] = led.posts[pid].model_copy(
                update={"state": PostState.failed, "error_reason": "zernio 429", "error_kind": ErrorKind.rate_limit}
            )
    led.save()
    res = actions_recover.retry_rate_limited_failures(cfg)
    assert res.ok and res.detail["retried"] == 1
    after = Ledger.load(cfg).posts
    queued = [pid for pid in ("p0", "p1") if after[pid].state is PostState.queued]
    failed = [pid for pid in ("p0", "p1") if after[pid].state is PostState.failed]
    assert len(queued) == 1 and len(failed) == 1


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
    led.add_clip(Clip(id="orph", parent_id="m1", path=str(cdir / "orph.mp4"), aspect=Fmt.r9x16, state=ClipState.queued))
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
    led.add_clip(Clip(id="orph", parent_id="m1", path=str(cdir / "orph.mp4"), aspect=Fmt.r9x16, state=ClipState.queued))
    led.save()
    html = _client(cfg).get("/").data.decode()
    assert "birthed zero posts" in html and "zero-post-line" in html


def test_account_work_counts_includes_review_batch(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    _seed_awaiting(cfg)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c0",
            account="a",
            account_id="ig1",
            platform=Platform.instagram,
            caption="c",
            state=PostState.awaiting_approval,
        )
    )
    led.save()
    with Ledger.transaction(cfg) as led:
        for p in led.posts.values():
            p.batch_id = "b1"
    wc = views_home.account_work_counts(cfg)
    assert wc["a"].get("review_batch") == "b1"
