"""S04 — Go-Live channel readiness matrix: channel_readiness truth table, go_live agreement,
template smoke (matrix ✗/✓, YouTube checklist, persona link). Pattern from test_studio_golive.py."""

import json
import os
from datetime import UTC

import pytest

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.studio import golive, views_golive

_ENV_KEYS = ("FANOPS_LIVE", "FANOPS_POSTER", "ZERNIO_API_KEY", "FANOPS_ACCOUNT_CASTING")
_ENV_BASELINE = {k: os.environ.get(k) for k in _ENV_KEYS}


@pytest.fixture(autouse=True)
def _restore_env():
    yield
    for k, v in _ENV_BASELINE.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _clean(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    return Config(root=tmp_path)


def _seed(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _ch(st, handle, platform):
    return next(c for c in st.channels if c.handle == handle and c.platform == platform)


def _zernio_offline(monkeypatch):
    # A ZERNIO_API_KEY arms the doctor's live Zernio probes (the auth read + the dep GET) on every Go-Live
    # read; stub both so no test reaches the network.
    from fanops.health_types import DepHealth

    monkeypatch.setattr(golive.zernio, "zernio_check_auth", lambda c: True)
    monkeypatch.setattr("fanops.health_probes.zernio_dep_health", lambda c: DepHealth("zernio", True, "reachable"))


# ---- channel_readiness truth table ----
def test_readiness_fresh_workspace_no_accounts(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    st = views_golive.golive_status(cfg)
    assert st.channels == []
    assert st.next_blocker == "connect Zernio first"


def test_readiness_no_scheduler_keys_blocks_first(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [{"handle": "ig", "account_id": "", "platforms": ["instagram"], "status": "active"}])
    st = views_golive.golive_status(cfg)
    ch = _ch(st, "ig", "instagram")
    assert ch.mapped is False and ch.ready is False
    assert ch.first_blocker == "connect Zernio first"
    assert st.next_blocker == "connect Zernio first"


def test_readiness_unmapped_after_scheduler_connected(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    _zernio_offline(monkeypatch)
    _seed(cfg, [{"handle": "ig", "account_id": "", "platforms": ["instagram"], "status": "active"}])
    st = views_golive.golive_status(cfg)
    ch = _ch(st, "ig", "instagram")
    assert ch.mapped is False and ch.first_blocker == "map an integration id"


def test_readiness_integration_without_backend(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    _zernio_offline(monkeypatch)
    _seed(
        cfg,
        [
            {
                "handle": "ig",
                "account_id": "",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
            }
        ],
    )
    st = views_golive.golive_status(cfg)
    ch = _ch(st, "ig", "instagram")
    assert ch.mapped is True and ch.backend == "" and ch.ready is False
    assert ch.first_blocker == "route to a scheduler backend"


def test_readiness_missing_creds_for_backend(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)  # no ZERNIO key
    _seed(
        cfg,
        [
            {
                "handle": "ig",
                "account_id": "",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    st = views_golive.golive_status(cfg)
    ch = _ch(st, "ig", "instagram")
    assert ch.first_blocker == "connect Zernio first"  # global key absent -> #1 first


def test_readiness_retired_postiz_route_when_zernio_connected(tmp_path, monkeypatch):
    # A channel accounts.json still routes to the retired Postiz backend publishes nowhere, Zernio connected or
    # not: the fleet row reads not-ready and names the adopt-to-Zernio fix.
    from fanops.accounts import retired_route_note

    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    _zernio_offline(monkeypatch)
    _seed(
        cfg,
        [
            {
                "handle": "ig",
                "account_id": "",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
                "backends": {"instagram": "postiz"},
            }
        ],
    )
    st = views_golive.golive_status(cfg)
    ch = _ch(st, "ig", "instagram")
    assert ch.ready is False and ch.first_blocker == retired_route_note("ig", "instagram")


def test_readiness_persona_required_when_casting_on(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    _zernio_offline(monkeypatch)
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "1")
    _seed(
        cfg,
        [
            {
                "handle": "ig",
                "account_id": "",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    st = views_golive.golive_status(cfg)
    ch = _ch(st, "ig", "instagram")
    assert ch.creds is True and ch.persona is False and ch.ready is False
    assert ch.first_blocker == "link a persona"


def test_readiness_live_ready_row_all_green(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    _seed(
        cfg,
        [
            {
                "handle": "tk",
                "account_id": "",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "tk_1"},
                "backends": {"tiktok": "zernio"},
                "persona": "voice",
            }
        ],
    )
    st = views_golive.golive_status(cfg)
    ch = _ch(st, "tk", "tiktok")
    assert ch.mapped and ch.creds and ch.persona and ch.window
    assert ch.backend == "zernio" and ch.ready is True and ch.first_blocker == ""
    assert st.next_blocker == ""


def test_readiness_window_always_true(tmp_path, monkeypatch):
    """ChannelReadiness.window binds Config.account_window / daily_window — not a hardcoded True."""
    from datetime import datetime

    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_OPERATOR_TZ", "UTC")
    hour = datetime.now(UTC).hour
    open_h, close_h = (hour + 1, hour + 2) if hour <= 21 else (0, 1)
    _seed(
        cfg,
        [
            {
                "handle": "ig",
                "account_id": "",
                "platforms": ["instagram"],
                "status": "active",
                "daily_window": [open_h, close_h],
            },
            {"handle": "open24", "account_id": "", "platforms": ["instagram"], "status": "active"},
        ],
    )
    assert cfg.account_window("ig") == (open_h, close_h)
    assert cfg.account_window("open24") is None
    st = views_golive.golive_status(cfg)
    assert _ch(st, "ig", "instagram").window is False
    assert _ch(st, "open24", "instagram").window is True
    r = _client(cfg).get("/golive")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    ig_card = html.split('data-handle="ig"', 1)[1].split("</article>", 1)[0]
    open_card = html.split('data-handle="open24"', 1)[1].split("</article>", 1)[0]
    assert "✗ window" in ig_card
    assert "✓ window" in open_card


def test_readiness_mapped_falls_back_to_account_id(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    _zernio_offline(monkeypatch)
    _seed(
        cfg,
        [
            {
                "handle": "ig",
                "account_id": "shared",
                "platforms": ["instagram"],
                "status": "active",
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    ch = _ch(views_golive.golive_status(cfg), "ig", "instagram")
    assert ch.mapped is True


# ---- go_live agreement ----
def test_ready_agrees_with_live_ready_channels_and_validate(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    _seed(
        cfg,
        [
            {
                "handle": "tk",
                "account_id": "",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "tk_1"},
                "backends": {"tiktok": "zernio"},
                "persona": "v",
            },
            {
                "handle": "ig",
                "account_id": "",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
            },  # R2 drift — not ready
        ],
    )
    accts = Accounts.load(cfg)
    live_ready = set(accts.live_ready_channels())
    st = views_golive.golive_status(cfg)
    for ch in st.channels:
        h, p, prov = ch.handle, ch.platform, ch.backend
        in_live = (h, p, prov) in live_ready if prov else False
        a = next(x for x in accts.active() if x.handle == h)
        has_backend = bool(a.backends.get(p))
        r2_bad = (bool(a.integrations.get(p)) and not has_backend) or (has_backend and not bool(a.integrations.get(p)))
        persona_ok = bool((a.persona_id or "").strip() or (a.persona or "").strip())
        casting_block = cfg.account_casting and not persona_ok
        expect = in_live and not r2_bad and not casting_block
        assert ch.ready == expect, (h, p, ch.ready, expect)
    assert _ch(st, "tk", "tiktok").ready is True
    assert _ch(st, "ig", "instagram").ready is False
    assert golive.go_live(cfg, confirmed=True).ok is False  # validate catches R2 on ig


def test_go_live_succeeds_when_all_channels_ready(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "0")  # casting-off avoids validate cut-spec gate
    _seed(
        cfg,
        [
            {
                "handle": "tk",
                "account_id": "",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "tk_1"},
                "backends": {"tiktok": "zernio"},
                "persona": "v",
            }
        ],
    )
    st = views_golive.golive_status(cfg)
    assert all(c.ready for c in st.channels) and st.next_blocker == ""
    assert golive.go_live(cfg, confirmed=True).ok is True


# ---- template smoke ----
def test_panel_shows_next_blocker_banner(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "Next:" in html and "connect Zernio first" in html


def test_panel_onboarding_card_fresh_all_x(tmp_path, monkeypatch):
    # U12: the per-channel truth moved from the fleet readiness-matrix into each account's card ladder — a
    # fresh (nothing-mapped) channel shows every ladder rung failing (✗). Same truth, re-grouped by account.
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [{"handle": "ig", "account_id": "", "platforms": ["instagram"], "status": "active"}])
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "onboarding-card" in html and "onboarding-ladder" in html
    assert html.count("✗") >= 5  # mapped/creds/persona etc all fail in the ladder


def test_panel_onboarding_card_live_ready_all_check(tmp_path, monkeypatch):
    # U12: a live-ready channel's card ladder shows the rungs passing (✓) and the card reads ready.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
    _seed(
        cfg,
        [
            {
                "handle": "tk",
                "account_id": "",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "tk_1"},
                "backends": {"tiktok": "zernio"},
                "persona": "v",
            }
        ],
    )
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "onboarding-card" in html and "onboarding-ladder" in html
    assert "✓" in html


def test_panel_shows_each_youtube_channels_connection_and_its_command(tmp_path, monkeypatch):
    from youtube_fakes import grant

    cfg = _clean(monkeypatch, tmp_path)  # no Zernio key: YouTube does not wait for one
    grant(monkeypatch, "UC1")
    on = {"integrations": {"youtube": "UC1"}, "backends": {"youtube": "youtube"}, "persona": "v"}
    row = {"account_id": "", "platforms": ["youtube"], "status": "active"}
    _seed(cfg, [{"handle": "on", **row, **on}, {"handle": "off", **row}])
    html = " ".join(_client(cfg).get("/golive").get_data(as_text=True).split())
    assert "✓ on connected" in html
    assert "○ off not connected — <code>fanops youtube connect off</code>" in html
    ready = {c.handle: (c.ready, c.first_blocker) for c in views_golive.golive_status(cfg).channels}
    assert ready["on"] == (True, "")
    assert ready["off"][0] is False and "`fanops youtube connect off`" in ready["off"][1]


def test_discover_never_offers_a_youtube_channel_zernio_holds(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    held = [("ig_1", "Mark", "instagram"), ("yt_1", "Moh", "youtube")]
    monkeypatch.setattr(
        golive.zernio,
        "zernio_list_accounts",
        lambda c: [type("R", (), {"id": i, "name": n, "platform": p})() for i, n, p in held],
    )
    found = golive.discover_channels(cfg).detail
    assert [c.platform for c in found["channels"]] == ["instagram"]
    assert "fanops youtube connect" in found["notes"][0]


def test_panel_persona_tab_link_when_unlinked(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [{"handle": "bare", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "Link a first-class persona" in html and "/personas" in html
