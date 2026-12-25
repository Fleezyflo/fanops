# tests/test_home_rebuild.py — U3: Home accounts panel, sources gallery, week-ahead calendar.
import json
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("flask")
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio import views_home


def _live_clip(led, *, sid="s_lin", mid="m", cid="c1"):
    """A COMPLETE source -> moment -> clip. The awaiting badge is a WORKLIST number and (T2.5) asks
    `Ledger.can_promote`, which fails CLOSED on a missing ancestor — a clip hung off a moment row that was
    never written reads as dead lineage and badges 0. These fixtures always meant 'a live awaiting post',
    so they now write the moment they implied."""
    led.add_source(Source(id=sid, source_path="/v.mp4", language="en"))
    led.add_moment(
        Moment(id=mid, parent_id=sid, content_token=mid, start=0, end=7, reason="r", state=MomentState.clipped)
    )
    led.add_clip(Clip(id=cid, parent_id=mid, path="/c.mp4", state=ClipState.queued))


def _accounts(cfg, rows=None):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": rows
                or [
                    {
                        "handle": "a",
                        "account_id": "1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "integrations": {"instagram": "ig1"},
                        "ig_user_id": "12345",
                    }
                ]
            }
        )
    )


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def test_home_accounts_panel_posted_total_and_badge(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    with Ledger.transaction(cfg) as led:
        _live_clip(led)
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.published,
                public_url="https://www.instagram.com/p/p1/",
            )
        )
        led.add_post(
            Post(
                id="p2",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="y",
                state=PostState.analyzed,
                public_url="https://www.instagram.com/p/p2/",
            )
        )
        led.add_post(
            Post(
                id="p3",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="z",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p3/",
            )
        )
        led.add_post(
            Post(
                id="p4",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="w",
                state=PostState.queued,
                public_url="https://www.instagram.com/p/p4/",
            )
        )
    panel = views_home.home_accounts_panel(cfg)
    assert len(panel) == 1
    assert panel[0]["posted_total"] == 2
    assert panel[0]["awaiting"] == 1


def test_a_tile_shows_the_last_count_of_followers(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    assert views_home.home_accounts_panel(cfg)[0]["followers"] == "—"
    Ledger.record_followers(cfg, "2026-06-01", {"a": 4100})
    Ledger.record_followers(cfg, "2026-06-02", {"a": 4200})
    assert views_home.home_accounts_panel(cfg)[0]["followers"] == 4200


def test_home_week_calendar_operator_tz_bucket(tmp_path):
    cfg = Config(root=tmp_path, env={"FANOPS_OPERATOR_TZ": "Asia/Dubai"})
    now = datetime.now(UTC)
    # 23:30Z on day D -> next calendar day in Dubai (+04)
    ts = datetime(now.year, now.month, now.day, 23, 30, tzinfo=UTC) + timedelta(days=1)
    st = ts.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    with Ledger.transaction(cfg) as led:
        led.add_clip(Clip(id="c1", parent_id="m", path="/c.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.queued,
                scheduled_time=st,
                public_url="https://www.instagram.com/p/p1/",
            )
        )
    cal = views_home.home_week_calendar(cfg)
    from fanops.timeutil import _operator_zone, parse_iso

    zone = _operator_zone(cfg)
    expected = parse_iso(st).astimezone(zone).date().isoformat()
    found = [d for d in cal["days"] if any(p["account"] == "a" for p in d["posts"])]
    assert len(found) == 1 and found[0]["date"] == expected


def test_home_tile_badge_links_review(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    with Ledger.transaction(cfg) as led:
        _live_clip(led)
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p1/",
            )
        )
    html = _client(cfg).get("/").data.decode()
    assert 'class="home-acct-badge">1</span>' in html
    assert "/review?account=a" in html
