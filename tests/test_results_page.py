# tests/test_results_page.py: the Results page, /posted, shows the library, the hooks that did best and a legend of the metrics.
# /lift leads there. No hashtag is ranked by performance on it.
import pytest

pytest.importorskip("flask")
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, Platform, Post, PostState, Source


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _seed_published(
    cfg,
    *,
    pid,
    clip="clip_1",
    account="a",
    hook=None,
    state=PostState.published,
    when="2026-06-01T00:00:00Z",
):
    with Ledger.transaction(cfg) as led:
        if clip not in led.clips:
            mid = f"m_{clip}"
            if not led.moments.get(mid):
                led.add_source(Source(id="src_p", source_path="/s.mp4"))
                led.add_moment(
                    Moment(id=mid, parent_id="src_p", content_token="0-7", start=0, end=7, reason="r", hook=hook)
                )
            led.add_clip(Clip(id=clip, parent_id=mid, path=f"/c/{clip}.mp4", state=ClipState.queued))
        elif hook is not None:
            c = led.clips[clip]
            mom = led.moments.get(c.parent_id)
            if mom is not None and not (mom.hook or "").strip():
                led.moments[c.parent_id] = mom.model_copy(update={"hook": hook})
        led.add_post(
            Post(
                id=pid,
                parent_id=clip,
                account=account,
                account_id="ig_1",
                platform=Platform.instagram,
                caption="fire",
                state=state,
                scheduled_time=when,
                public_url=f"https://insta/{pid}",
            )
        )


def test_posted_renders_library_hooks_legend(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="p1", clip="clip_1", hook="H", state=PostState.analyzed)
    html = _client(cfg).get("/posted").data.decode()
    assert "posted-scan-list" in html  # the shipped library markers (unchanged)
    assert "posted-mode-banner" in html  # the banner that says whether publishing is on
    assert "Which hooks did best" in html and "Nothing to compare yet" in html
    assert "<details" in html  # the collapsible metrics legend element


# ── no hashtag is performance-ranked anywhere; the tag-exposure block still renders ─────────────────
def test_no_hashtag_performance_on_page(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_p", source_path="/s.mp4"))
        led.add_moment(Moment(id="m_c", parent_id="src_p", content_token="0-7", start=0, end=7, reason="r", hook="H"))
        led.add_clip(Clip(id="clip_1", parent_id="m_c", path="/c/clip_1.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="clip_1",
                account="a",
                account_id="ig_1",
                platform=Platform.instagram,
                caption="fire",
                state=PostState.analyzed,
                scheduled_time="2026-06-01T00:00:00Z",
                public_url="https://insta/p1",
                metrics={"reach": 500.0},
            )
        )
    html = _client(cfg).get("/posted").data.decode()
    assert "tag-exposure" in html  # the exposure <details> block is still present
    low = html.lower()
    # the page never ranks a hashtag BY performance (no reach/lift-per-tag ranking UI).
    assert "hashtag reach" not in low and "reach by tag" not in low and "tag reach" not in low
    assert "hashtag performance" not in low and "top hashtags" not in low
