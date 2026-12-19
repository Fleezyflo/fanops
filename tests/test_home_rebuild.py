# tests/test_home_rebuild.py — U3: Home accounts panel, sources gallery, week-ahead calendar.
import json
from datetime import datetime, timedelta, timezone
import pytest
pytest.importorskip("flask")
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (Source, Moment, MomentState, Clip, Post, Platform, PostState, ClipState)
from fanops.studio import views
from fanops.studio import views_home


def _live_clip(led, *, sid="s_lin", mid="m", cid="c1"):
    """A COMPLETE source -> moment -> clip. The awaiting badge is a WORKLIST number and (T2.5) asks
    `Ledger.can_promote`, which fails CLOSED on a missing ancestor — a clip hung off a moment row that was
    never written reads as dead lineage and badges 0. These fixtures always meant 'a live awaiting post',
    so they now write the moment they implied."""
    led.add_source(Source(id=sid, source_path="/v.mp4", language="en"))
    led.add_moment(Moment(id=mid, parent_id=sid, content_token=mid, start=0, end=7, reason="r",
                          state=MomentState.clipped))
    led.add_clip(Clip(id=cid, parent_id=mid, path="/c.mp4", state=ClipState.queued))


def _accounts(cfg, rows=None):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": rows or [
        {"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active",
         "integrations": {"instagram": "ig1"}, "ig_user_id": "12345"}]}))


def _client(cfg):
    from fanops.studio.app import create_app
    app = create_app(cfg); app.config.update(TESTING=True)
    return app.test_client()


def test_home_renders_three_panels_no_legacy_sections(tmp_path):
    cfg = Config(root=tmp_path); _accounts(cfg)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/footage/clip.mp4", origin_kind="native",
                              created_at="2026-06-01T10:00:00Z"))
    html = _client(cfg).get("/").data.decode()
    assert "Accounts" in html and "Sources" in html and "Week ahead" in html
    assert "ops-board" not in html and "home-start-here" not in html
    assert "home-batches" not in html and "<details" not in html


def test_home_accounts_panel_posted_total_and_badge(tmp_path):
    cfg = Config(root=tmp_path); _accounts(cfg)
    with Ledger.transaction(cfg) as led:
        _live_clip(led)
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.published, public_url="https://www.instagram.com/p/p1/"))
        led.add_post(Post(id="p2", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="y", state=PostState.analyzed, public_url="https://www.instagram.com/p/p2/"))
        led.add_post(Post(id="p3", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="z", state=PostState.awaiting_approval, public_url="https://www.instagram.com/p/p3/"))
        led.add_post(Post(id="p4", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="w", state=PostState.queued, public_url="https://www.instagram.com/p/p4/"))
    panel = views_home.home_accounts_panel(cfg)
    assert len(panel) == 1
    assert panel[0]["posted_total"] == 2
    assert panel[0]["awaiting"] == 1


def test_home_accounts_panel_followers_fail_open(tmp_path):
    cfg = Config(root=tmp_path); _accounts(cfg)
    cfg.account_stats_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.account_stats_path.write_text(json.dumps({"a": {"followers": 4200, "fetched_at": "2026-06-01T00:00:00Z"}}))
    assert views_home.home_accounts_panel(cfg)[0]["followers"] == 4200
    cfg.account_stats_path.unlink()
    assert views_home.home_accounts_panel(cfg)[0]["followers"] == "—"


def test_home_source_gallery_ordering_and_pagination(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        for i in range(15):
            led.add_source(Source(id=f"s{i}", source_path=f"/v{i}.mp4", origin_kind="native",
                                  created_at=f"2026-06-{i+1:02d}T00:00:00Z"))
    g1 = views_home.home_source_gallery(cfg, page=1, per_page=12)
    assert g1["total"] == 15 and g1["pages"] == 2 and len(g1["entries"]) == 12
    assert g1["entries"][0]["id"] == "s14"
    g2 = views_home.home_source_gallery(cfg, page=2, per_page=12)
    assert len(g2["entries"]) == 3
    assert g2["entries"][0]["thumb_url"] == "/thumb/source/s2"


def test_home_week_calendar_operator_tz_bucket(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_OPERATOR_TZ", "Asia/Dubai")
    cfg = Config(root=tmp_path)
    now = datetime.now(timezone.utc)
    # 23:30Z on day D -> next calendar day in Dubai (+04)
    ts = datetime(now.year, now.month, now.day, 23, 30, tzinfo=timezone.utc) + timedelta(days=1)
    st = ts.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    with Ledger.transaction(cfg) as led:
        led.add_clip(Clip(id="c1", parent_id="m", path="/c.mp4", state=ClipState.queued))
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.queued, scheduled_time=st, public_url="https://www.instagram.com/p/p1/"))
    cal = views_home.home_week_calendar(cfg)
    from fanops.timeutil import _operator_zone, parse_iso
    zone = _operator_zone(cfg)
    expected = parse_iso(st).astimezone(zone).date().isoformat()
    found = [d for d in cal["days"] if any(p["account"] == "a" for p in d["posts"])]
    assert len(found) == 1 and found[0]["date"] == expected


def test_refresh_account_stats_throttle(tmp_path, monkeypatch):
    """Follower counts come from Zernio for every connected channel (one GET /accounts), matched to a handle by
    its channels' integration ids; a handle Zernio does not hold is left alone. At most once per max_age_s."""
    from fanops.fanops_account_stats import refresh_account_stats_if_due
    cfg = Config(root=tmp_path)
    _accounts(cfg, [{"handle": "a", "platforms": ["instagram"], "status": "active", "integrations": {"instagram": "ig1"}},
                    {"handle": "b", "platforms": ["youtube"], "status": "active", "integrations": {"youtube": "yt9"}}])
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    calls = []
    class _Resp:
        status_code = 200
        def json(self): return {"accounts": [{"_id": "ig1", "platform": "instagram", "followersCount": 100},
                                             {"_id": "other", "platform": "tiktok", "followersCount": 7}]}
    def _get(url, **_kw):
        calls.append(url)
        return _Resp()
    monkeypatch.setattr("requests.get", _get)
    assert refresh_account_stats_if_due(cfg)["refreshed"] is True
    assert len(calls) == 1 and calls[0].endswith("/accounts")
    stats = json.loads(cfg.account_stats_path.read_text())
    assert stats["a"]["followers"] == 100 and "b" not in stats
    assert refresh_account_stats_if_due(cfg, max_age_s=43200)["refreshed"] is False
    assert len(calls) == 1


def test_home_no_contradictory_postiz_wording(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path); _accounts(cfg)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    monkeypatch.setenv("POSTIZ_URL", "http://127.0.0.1:5000")
    monkeypatch.setenv("POSTIZ_API_KEY", "pk")
    with Ledger.transaction(cfg) as led:
        _live_clip(led)
        led.add_post(Post(id="due_p1", parent_id="c1", account="a", account_id="1",
                          platform=Platform.instagram, caption="x", state=PostState.queued,
                          scheduled_time="2020-01-01T12:00:00Z", public_url="dryrun://p1"))
    from tag_line_fakes import qualify
    led = Ledger.load(cfg)
    qualify(cfg, led, led.posts["due_p1"])         # U3: a post held for tags is not a stall; this one sends
    cfg.control.mkdir(parents=True, exist_ok=True)
    from fanops.timeutil import iso_z
    cfg.deps_health_path.write_text(json.dumps({
        "checked_at": iso_z(datetime.now(timezone.utc)),
        "deps": [
            {"name": "docker", "ok": True, "detail": "up", "status_code": None},
            {"name": "postiz", "ok": False, "detail": "down", "status_code": 502},
            {"name": "zernio", "ok": True, "detail": "skipped", "status_code": None},
        ],
    }))
    html = _client(cfg).get("/").data.decode().lower()
    strip = views.build_system_strip(cfg)
    hint = ((strip.get("postiz_down") or {}).get("hint") or "").lower()
    assert "stalled" in hint
    assert "stalled" in html
    assert "cannot ship" not in html
    assert "starts on publish" not in html


def test_gallery_htmx_pagination(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        for i in range(14):
            led.add_source(Source(id=f"s{i}", source_path=f"/v{i}.mp4", origin_kind="native",
                                  created_at=f"2026-06-{i+1:02d}T00:00:00Z"))
    r = _client(cfg).get("/home/gallery?page=2")
    assert r.status_code == 200 and "Page 2 / 2" in r.data.decode()


def test_home_tile_badge_links_review(tmp_path):
    cfg = Config(root=tmp_path); _accounts(cfg)
    with Ledger.transaction(cfg) as led:
        _live_clip(led)
        led.add_post(Post(id="p1", parent_id="c1", account="a", account_id="1", platform=Platform.instagram,
                          caption="x", state=PostState.awaiting_approval, public_url="https://www.instagram.com/p/p1/"))
    html = _client(cfg).get("/").data.decode()
    assert 'class="home-acct-badge">1</span>' in html
    assert '/review?account=a' in html
