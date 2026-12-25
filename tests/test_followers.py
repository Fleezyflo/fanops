"""How many followers an account has: counted once a day, kept for good, and drawn on the Results page."""

import json
from datetime import timedelta

import pytest

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.fanops_account_stats import refresh_account_stats_if_due
from fanops.ledger import Ledger
from fanops.studio.views_posted import follower_curves
from tests.conftest import on_zernio, post_waits
from tests.fakes import FakeHost

ACCOUNTS = ("GET", "https://api.zernio.com/v2/accounts")


def _said(**followers):
    rows = [{"id": i, "platform": "instagram", "followersCount": n} for i, n in followers.items()]
    return 200, {"data": rows, "pagination": {"nextCursor": None, "hasMore": False}}


def _cfg(tmp_path, *answers):
    cfg = Config(tmp_path, env={"ZERNIO_API_KEY": "zk"}, host=FakeHost(http={ACCOUNTS: list(answers)}))
    on_zernio(cfg, "a/instagram", account_id="ig1")
    return cfg


def _lines(cfg):
    return [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["stage"] == "followers"]


def test_two_days_are_two_rows(tmp_path):
    cfg = _cfg(tmp_path, _said(ig1=100, elsewhere=7), _said(ig1=104))
    refresh_account_stats_if_due(cfg)
    cfg.host.clock += timedelta(days=1)
    refresh_account_stats_if_due(cfg)
    assert Ledger.followers(cfg) == {"a": {"2026-01-05": 100, "2026-01-06": 104}}
    assert [(r["outcome"], r["accounts"], r["total"]) for r in _lines(cfg)] == [
        ("recorded", "1", "100"),
        ("recorded", "1", "104"),
    ]


def test_the_same_day_is_one_row(tmp_path):
    cfg = _cfg(tmp_path, _said(ig1=100))
    refresh_account_stats_if_due(cfg)
    refresh_account_stats_if_due(cfg)
    assert Ledger.followers(cfg) == {"a": {"2026-01-05": 100}} and len(cfg.host.http.sent) == 1


def test_an_account_is_the_sum_of_its_channels(tmp_path):
    cfg = _cfg(tmp_path, _said(ig1=100, tk1=20))
    raw = json.loads(cfg.accounts_path.read_text())
    raw["accounts"][0]["integrations"]["tiktok"] = "tk1"
    cfg.accounts_path.write_text(json.dumps(raw))
    assert Accounts.load(cfg).active()[0].integrations == {"instagram": "ig1", "tiktok": "tk1"}
    refresh_account_stats_if_due(cfg)
    assert Ledger.followers(cfg) == {"a": {"2026-01-05": 120}}


def test_a_day_that_zernio_did_not_answer_is_asked_again(tmp_path):
    cfg = _cfg(tmp_path, (400, {"error": "no"}), _said(ig1=100))
    refresh_account_stats_if_due(cfg)
    assert Ledger.followers(cfg) == {} and [r["outcome"] for r in _lines(cfg)] == ["not_counted"]
    refresh_account_stats_if_due(cfg)
    assert Ledger.followers(cfg) == {"a": {"2026-01-05": 100}}


@pytest.mark.parametrize(
    ("counts", "change", "line"), [([100, 104], 4, "0.0,56.0 320.0,0.0"), ([90, 90], 0, "0.0,0.0 320.0,0.0")]
)
def test_the_curve_and_the_posts_of_its_days(tmp_path, counts, change, line):
    cfg = Config(tmp_path)
    for day, count in zip(("2026-01-05", "2026-01-08"), counts, strict=True):
        Ledger.record_followers(cfg, day, {"a": count, "b": 3})
    link = {"state": "published", "public_url": "https://www.instagram.com/p/1/"}
    post_waits(cfg, "p1", published_at="2026-01-06T10:00:00Z", **link)
    (curve,) = follower_curves(Ledger.load(cfg), cfg, account="a")
    assert (curve.count, curve.change, curve.since, curve.line) == (counts[1], change, "2026-01-05", line)
    assert [d.said for d in curve.days] == [
        f"2026-01-05: {counts[0]} followers, 0 posts",
        "2026-01-06: not counted, 1 post",
        "2026-01-07: not counted, 0 posts",
        f"2026-01-08: {counts[1]} followers, 0 posts",
    ]


def test_the_page_shows_the_curves(tmp_path):
    from fanops.studio.app import create_app

    cfg = Config(tmp_path)
    Ledger.record_followers(cfg, "2026-01-05", {"a": 1204})
    page = create_app(cfg).test_client()
    assert "so the line starts tomorrow" in page.get("/posted").get_data(as_text=True)
    Ledger.record_followers(cfg, "2026-01-06", {"a": 1210})
    shown = page.get("/posted").get_data(as_text=True)
    assert "+6 since 2026-01-05" in shown and "<polyline" in shown and "2026-01-06: 1,210 followers, 0 posts" in shown
