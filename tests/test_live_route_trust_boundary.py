"""Half live: publishing is on, but no channel can publish, so every post waits in `queued`. The strip, the Go-Live panel and
the doctor say so, and none of them shows the plain LIVE banner."""

import json

from fanops.config import Config
from fanops.studio import views, views_golive


def _seed(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def test_live_route_exists_true_for_genuine_live_channel(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "sk"})
    _seed(
        cfg,
        [
            {
                "handle": "@tk",
                "account_id": "a",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "tk_1"},
                "backends": {"tiktok": "zernio"},
            }
        ],
    )
    assert cfg.live_route_exists is True


def test_live_route_exists_false_for_a_channel_without_a_backend(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    assert cfg.is_live is True  # the flag is set...
    assert cfg.live_route_exists is False  # ...but nothing actually routes live


def test_half_live_config_renders_warning_not_live_banner(tmp_path):
    # The core D15 assertion: publishing is on, no channel can publish -> the mode surface is the HALF-LIVE
    # WARNING state, NOT the plain LIVE banner.
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    strip = views.build_system_strip(cfg)
    assert strip.get("half_live") is True  # the distinct warning state
    assert "no channel can publish" in strip.get("half_live_hint", "")


def test_genuine_live_config_is_not_half_live(tmp_path):
    # A genuinely-live config renders LIVE byte-identically to today: is_live True, half_live absent/False.
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "sk"})
    _seed(
        cfg,
        [
            {
                "handle": "@tk",
                "account_id": "a",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "tk_1"},
                "backends": {"tiktok": "zernio"},
            }
        ],
    )
    strip = views.build_system_strip(cfg)
    assert strip["is_live"] is True
    assert strip.get("half_live") is False


def test_publishing_switched_off_is_not_half_live(tmp_path):
    # Not-live is never half-live (half-live is strictly is_live AND no live route).
    cfg = Config(tmp_path, env={})
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    strip = views.build_system_strip(cfg)
    assert strip["is_live"] is False
    assert strip.get("half_live") is False


def test_doctor_flags_half_live_config(tmp_path):
    from fanops.doctor import doctor_report

    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    rep = doctor_report(cfg)
    labels = [c["label"] for c in rep["checks"]]
    # a coherence check exists and FAILS (ok False) for the half-live config
    coh = [c for c in rep["checks"] if "live" in c["label"].lower() and "route" in c["label"].lower()]
    assert coh, f"expected a live-route coherence check; got {labels}"
    assert coh[0]["ok"] is False
    assert coh[0]["hint"]  # names the fix


def test_golive_panel_half_live_shows_warning_not_live_banner(tmp_path):
    # MOL-297: the go-live panel must use the same half_live truth as the system strip — never solid-green LIVE.
    from fanops.studio.app import create_app

    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    app = create_app(cfg)
    app.config.update(TESTING=True)
    r = app.test_client().get("/golive")
    assert r.status_code == 200
    html = r.data.decode()
    assert "banner half-live" in html or 'class="banner half-live"' in html
    assert "no channel can publish" in html
    assert 'class="banner live"' not in html  # the pulsing solid-green LIVE banner must NOT appear


def test_golive_status_half_live_matches_system_strip(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    strip = views.build_system_strip(cfg)
    status = views_golive.golive_status(cfg)
    assert status.half_live is True and strip["half_live"] is True
    assert status.half_live_hint == strip["half_live_hint"]


def test_doctor_does_not_flag_genuine_live(tmp_path):
    from fanops.doctor import doctor_report

    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "sk"})
    _seed(
        cfg,
        [
            {
                "handle": "@tk",
                "account_id": "a",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "tk_1"},
                "backends": {"tiktok": "zernio"},
            }
        ],
    )
    rep = doctor_report(cfg)
    coh = [c for c in rep["checks"] if "live" in c["label"].lower() and "route" in c["label"].lower()]
    assert coh and coh[0]["ok"] is True  # genuine live passes the coherence check
