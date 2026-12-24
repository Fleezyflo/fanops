# tests/test_results_page.py: the Results page, /posted, shows the library, the Lift table and a legend of the metrics.
# /lift leads there. No hashtag is ranked by performance on it.
import pytest

pytest.importorskip("flask")
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import LIFT_SCORE, Clip, ClipState, Moment, Platform, Post, PostState, Source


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
    lift=None,
    account="a",
    hook=None,
    state=PostState.published,
    metrics_extra=None,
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
            led.add_clip(Clip(id=clip, parent_id=mid, path=f"/c/{clip}.mp4", state=ClipState.published))
        elif hook is not None:
            c = led.clips[clip]
            mom = led.moments.get(c.parent_id)
            if mom is not None and not (mom.hook or "").strip():
                led.moments[c.parent_id] = mom.model_copy(update={"hook": hook})
        metrics = {} if lift is None else {LIFT_SCORE: lift}
        metrics.update(metrics_extra or {})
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
                metrics=metrics,
            )
        )


def test_posted_renders_library_lift_legend(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_published(cfg, pid="p1", clip="clip_1", lift=0.5, hook="H", state=PostState.analyzed)
    html = _client(cfg).get("/posted").data.decode()
    assert "posted-scan-list" in html  # the shipped library markers (unchanged)
    assert "posted-mode-banner" in html  # the banner that says whether publishing is on
    assert "Lift by variant" in html  # the folded-in Lift lens heading
    assert "<details" in html  # the collapsible metrics legend element


# ── /lift 301-redirects to /posted, preserving the account query verbatim ───────────────────────────
def test_lift_redirects_to_posted_preserving_account(tmp_path):
    cfg = Config(root=tmp_path)
    r = _client(cfg).get("/lift?account=@a")
    assert r.status_code == 301
    assert (r.headers.get("Location") or "").endswith("/posted?account=@a")


# MOL-50 degraded-lift lens on /posted is owned by
# test_studio_posted_results.py::test_lift_all_degraded_emits_table_note_and_quiet_marker
# (a byte-identical port lived here and was removed).


# ── no hashtag is performance-ranked anywhere; the tag-exposure block still renders ─────────────────
def test_no_hashtag_performance_on_page(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_p", source_path="/s.mp4"))
        led.add_moment(Moment(id="m_c", parent_id="src_p", content_token="0-7", start=0, end=7, reason="r", hook="H"))
        led.add_clip(Clip(id="clip_1", parent_id="m_c", path="/c/clip_1.mp4", state=ClipState.published))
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
                hashtags=["#fyp", "#viral"],
                metrics={LIFT_SCORE: 0.4, "reach": 500.0},
            )
        )
    html = _client(cfg).get("/posted").data.decode()
    assert "tag-exposure" in html  # the exposure <details> block is still present
    low = html.lower()
    # the page never ranks a hashtag BY performance (no reach/lift-per-tag ranking UI).
    assert "hashtag reach" not in low and "reach by tag" not in low and "tag reach" not in low
    assert "hashtag performance" not in low and "top hashtags" not in low
