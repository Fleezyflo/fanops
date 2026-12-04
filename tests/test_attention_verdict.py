"""Attention fields from the Zernio payload already returned.

Plays, average watch time, completion, and replays are recorded and shown on
Posted while saves and shares are zero. They do not enter lift_score. Amplify
waits for a save or a share.
"""
import re

import pytest

pytest.importorskip("flask")

from fanops.adjust import amplify
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (Clip, ClipState, LIFT_SCORE, Moment, MomentState, Platform, Post,
                           PostState, Source, SourceState)
from fanops.post.metrics import _map_zernio_analytics, _zernio_analytics_payload
from fanops.studio import views
from fanops.track import lift_score


def test_mapper_keeps_attention_fields_even_beside_a_platform_row():
    flat = _map_zernio_analytics({
        "views": 100, "igReelsAvgWatchTime": 4500, "completionRate": 0.37, "replays": 4,
        "igReelsVideoViewTotalTime": 99999,
    })
    assert flat["views"] == 100.0
    assert flat["igReelsAvgWatchTime"] == 4500.0
    assert flat["completionRate"] == 0.37
    assert flat["replays"] == 4.0
    assert "igReelsVideoViewTotalTime" not in flat
    assert _map_zernio_analytics({"playCount": 9000}) == {"views": 9000.0}
    assert _map_zernio_analytics({"igReelsVideoViewTotalTime": 99999, "replays": 3}) == {"replays": 3.0}
    assert _map_zernio_analytics({"completionRate": 0, "replays": 0, "igReelsAvgWatchTime": 0}) == {
        "completionRate": 0.0, "replays": 0.0, "igReelsAvgWatchTime": 0.0}

    hidden = {
        "analytics": {"igReelsAvgWatchTime": 3200, "completionRate": 0.5, "replays": 2,
                      "igReelsVideoViewTotalTime": 99999, "likes": 0, "views": 0},
        "platformAnalytics": [{"platform": "tiktok", "analytics": {"playCount": 8000, "likes": 10}}],
    }
    out = _map_zernio_analytics(_zernio_analytics_payload(hidden))
    assert out["views"] == 8000.0 and out["likes"] == 10.0
    assert out["igReelsAvgWatchTime"] == 3200.0
    assert out["completionRate"] == 0.5 and out["replays"] == 2.0
    assert "igReelsVideoViewTotalTime" not in out

    both = {
        "analytics": {"completionRate": 0.1, "replays": 9, "igReelsAvgWatchTime": 100},
        "platformAnalytics": [{"analytics": {
            "playCount": 5, "completionRate": 0.8, "replays": 1, "igReelsAvgWatchTime": 2000}}],
    }
    kept = _map_zernio_analytics(_zernio_analytics_payload(both))
    assert kept["views"] == 5.0
    assert kept["completionRate"] == 0.8 and kept["replays"] == 1.0
    assert kept["igReelsAvgWatchTime"] == 2000.0

    base = {"saves": 2}
    recorded = {**base, "views": 99999, "igReelsAvgWatchTime": 8000, "completionRate": 0.9, "replays": 40}
    assert lift_score(recorded) == lift_score(base)


def _post(cfg, pid, metrics, *, when):
    with Ledger.transaction(cfg) as led:
        led.add_post(Post(
            id=pid, parent_id=f"clip_{pid}", account="a", account_id="ig_1",
            platform=Platform.instagram, caption=pid, state=PostState.published,
            scheduled_time=when, public_url=f"https://insta/{pid}", metrics=metrics))


def _primary(html: str, pid: str) -> str:
    needle = f"/posts/repost/{pid}"
    i = html.find(needle)
    assert i != -1, pid
    start = html.rfind('<li class="posted-row', 0, i)
    assert start != -1
    m = re.search(r'<div class="posted-primary">(.*?)</div>', html[start:i], re.S)
    assert m, html[start:i][:400]
    return m.group(1)


def test_posted_primary_shows_attention_while_saves_and_shares_are_zero(tmp_path):
    cfg = Config(root=tmp_path)
    _post(cfg, "zero", {
        LIFT_SCORE: 99.999, "saves": 0, "shares": 0, "views": 9000,
        "igReelsAvgWatchTime": 4500, "completionRate": 0.37, "replays": 2,
    }, when="2026-06-03T00:00:00Z")
    _post(cfg, "bare", {LIFT_SCORE: 3.0}, when="2026-06-02T00:00:00Z")
    _post(cfg, "kept", {LIFT_SCORE: 4.25, "saves": 4, "shares": 0, "views": 100},
          when="2026-06-01T00:00:00Z")
    _post(cfg, "shared", {LIFT_SCORE: 1.5, "saves": 0, "shares": 2}, when="2026-05-01T00:00:00Z")

    rows = {r.post_id: r for r in views.posted_library(Ledger.load(cfg), cfg)}
    zero = rows["zero"]
    assert zero.views == 9000 and zero.avg_watch_ms == 4500
    assert zero.completion_rate == 0.37 and zero.replays == 2
    assert zero.show_lift is False and rows["bare"].show_lift is False
    assert rows["kept"].show_lift is True and rows["shared"].show_lift is True

    from fanops.studio.app import create_app
    html = create_app(cfg).test_client().get("/posted").data.decode()
    zero_primary = _primary(html, "zero")
    assert "Lift" not in zero_primary and "99.999" not in zero_primary
    assert "9,000 plays" in zero_primary
    assert "4.5 seconds avg watch" in zero_primary
    assert "37% completion" in zero_primary and "2 replays" in zero_primary
    bare_primary = _primary(html, "bare")
    assert "Lift" not in bare_primary
    assert "— plays" in bare_primary and "— avg watch" in bare_primary
    assert "— completion" in bare_primary and "— replays" in bare_primary
    kept_primary = _primary(html, "kept")
    assert "Lift" in kept_primary and "4.250" in kept_primary and "plays" not in kept_primary
    shared_primary = _primary(html, "shared")
    assert "Lift" in shared_primary and "1.500" in shared_primary


def _winner(led, pid, metrics):
    sid, mid, cid = f"s_{pid}", f"m_{pid}", f"c_{pid}"
    led.add_source(Source(
        id=sid, source_path="/s.mp4", state=SourceState.moments_decided, duration=30.0,
        transcript=[{"start": 14, "end": 18, "text": "they slept on me"}], signal_peaks=[]))
    led.add_moment(Moment(
        id=mid, parent_id=sid, content_token="14-21", start=14, end=21, reason="punchline",
        transcript_excerpt="they slept on me", state=MomentState.clipped))
    led.add_clip(Clip(id=cid, parent_id=mid, path="/c.mp4", state=ClipState.analyzed))
    led.add_post(Post(
        id=pid, parent_id=cid, account="a", account_id="1", platform=Platform.instagram,
        caption="x", state=PostState.analyzed, metrics=metrics,
        public_url=f"https://www.instagram.com/p/{pid}/"))
    return sid


def test_amplify_skips_until_a_save_or_a_share(tmp_path, monkeypatch):
    calls = []

    def fake(led, cfg, source_id, *args, **kwargs):
        calls.append(source_id)
        return led

    monkeypatch.setattr("fanops.adjust.request_moments", fake)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _winner(led, "zero", {"lift_score": 10.0, "saves": 0, "shares": 0, "views": 9000})
    _winner(led, "bare", {"lift_score": 10.0})
    _winner(led, "kept", {"lift_score": 10.0, "saves": 1, "shares": 0})
    _winner(led, "shared", {"lift_score": 10.0, "saves": 0, "shares": 2})
    amplify(led, cfg, ["zero", "bare"])
    assert calls == []
    amplify(led, cfg, ["kept"])
    assert calls == ["s_kept"]
    amplify(led, cfg, ["shared"])
    assert calls == ["s_kept", "s_shared"]
