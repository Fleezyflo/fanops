# tests/test_live_route_trust_boundary.py — Plan R5 (defects D12, D15): be HONEST about external state.
# D12: go_live's success ActionResult explains FANOPS_POSTER is a legacy bridge (per-channel accounts.json
#      routing is the source of truth) so the operator who reads .env doesn't panic at FANOPS_POSTER=dryrun.
# D15 (Task 6): FANOPS_LIVE=1 with a typo'd FANOPS_POSTER and no live per-channel backend is SILENTLY
#      accepted today — is_live shows LIVE while every publish halts in queued. Render a HALF-LIVE warning
#      (never the plain LIVE banner) + a doctor finding; a genuinely-live config is byte-identical to today.
# No HTTP is reached; env via monkeypatch (raising=False); accounts via tmp_path.
import json
import os
import pytest
from fanops.config import Config
from fanops.studio import golive
from fanops.studio import views
from fanops.studio import views_golive


# os.environ-leak guard: go_live DIRECT-writes FANOPS_LIVE; restore the baseline so a flip never leaks
# into a later test (delenv of an already-absent key registers no restoration — the documented gotcha).
_KEYS = ("FANOPS_LIVE", "FANOPS_POSTER", "ZERNIO_API_KEY")
_BASELINE = {k: os.environ.get(k) for k in _KEYS}


@pytest.fixture(autouse=True)
def _restore_env():
    yield
    for k, v in _BASELINE.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _clean(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for k in _KEYS:
        monkeypatch.delenv(k, raising=False)
    return Config(root=tmp_path)


def _seed(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


# ------------------------------------------------------------------ D12: routing_source detail ----
def test_go_live_success_detail_includes_legacy_poster_note(tmp_path, monkeypatch):
    # A live channel via the legacy FANOPS_POSTER bridge; go_live succeeds and its success detail must
    # name FANOPS_POSTER as a legacy bridge and point at accounts.json as the routing source of truth.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    res = golive.go_live(cfg, confirmed=True)
    assert res.ok is True
    rs = res.detail.get("routing_source")
    assert rs and "FANOPS_POSTER" in rs and "legacy" in rs.lower()
    assert "accounts.json" in rs  # names the real source of truth


# ------------------------------------------------------------------ D15 (Task 6): half-live coherence ----
def test_live_route_exists_true_for_genuine_live_channel(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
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


def test_live_route_exists_false_for_typod_poster_and_no_backend(tmp_path, monkeypatch):
    # FANOPS_LIVE=1 + a typo'd FANOPS_POSTER (resolves to dryrun via W4) + no live per-channel backend.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")  # typo -> dryrun
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    assert cfg.is_live is True  # the flag is set...
    assert cfg.live_route_exists is False  # ...but nothing actually routes live


def test_half_live_config_renders_warning_not_live_banner(tmp_path, monkeypatch):
    # The core D15 assertion: FANOPS_LIVE=1, typo'd FANOPS_POSTER, no live backend -> the mode surface is
    # the HALF-LIVE WARNING state, NOT the plain LIVE banner.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")  # typo -> dryrun
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    strip = views.build_system_strip(cfg)
    assert strip.get("half_live") is True  # the distinct warning state
    hint = strip.get("half_live_hint", "")
    assert "zernoi" in hint  # names the raw ignored value
    assert "nothing routes live" in hint.lower()


def test_genuine_live_config_is_not_half_live(tmp_path, monkeypatch):
    # A genuinely-live config renders LIVE byte-identically to today: is_live True, half_live absent/False.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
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


def test_dryrun_config_is_not_half_live(tmp_path, monkeypatch):
    # Not-live is never half-live (half-live is strictly is_live AND no live route).
    cfg = _clean(monkeypatch, tmp_path)
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    strip = views.build_system_strip(cfg)
    assert strip["is_live"] is False
    assert strip.get("half_live") is False


def test_doctor_flags_half_live_config(tmp_path, monkeypatch):
    from fanops.doctor import doctor_report

    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")  # typo -> dryrun
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    rep = doctor_report(cfg)
    labels = [c["label"] for c in rep["checks"]]
    # a coherence check exists and FAILS (ok False) for the half-live config
    coh = [c for c in rep["checks"] if "live" in c["label"].lower() and "route" in c["label"].lower()]
    assert coh, f"expected a live-route coherence check; got {labels}"
    assert coh[0]["ok"] is False
    assert coh[0]["hint"]  # names the fix


def test_golive_panel_half_live_shows_warning_not_live_banner(tmp_path, monkeypatch):
    # MOL-297: the go-live panel must use the same half_live truth as the system strip — never solid-green LIVE.
    from fanops.studio.app import create_app

    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")  # typo -> dryrun
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    app = create_app(cfg)
    app.config.update(TESTING=True)
    r = app.test_client().get("/golive")
    assert r.status_code == 200
    html = r.data.decode()
    assert "banner half-live" in html or 'class="banner half-live"' in html
    assert "nothing routes" in html.lower()
    assert "zernoi" in html
    assert 'class="banner live"' not in html  # the pulsing solid-green LIVE banner must NOT appear


def test_golive_status_half_live_matches_system_strip(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")
    _seed(cfg, [{"handle": "@ig", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    strip = views.build_system_strip(cfg)
    status = views_golive.golive_status(cfg)
    assert status.half_live is True and strip["half_live"] is True
    assert status.half_live_hint == strip["half_live_hint"]


def test_doctor_does_not_flag_genuine_live(tmp_path, monkeypatch):
    from fanops.doctor import doctor_report

    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk")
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
