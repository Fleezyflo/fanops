# tests/test_studio_golive.py — the Studio "Go Live" actions: connect Zernio, map accounts to their scheduler
# integrations, and flip dryrun<->live ENTIRELY in the UI (no env vars / CLI / JSON edit). The load-
# bearing properties under test: the DUAL-WRITE (.env durable + os.environ in-process) so the switch
# takes effect without a restart; the API key is NEVER echoed in a result; go_live is the ONLY
# FANOPS_LIVE=1 setter, gated on readiness + an explicit confirm; go_dryrun (safe) needs none.
# Env isolation: every test delenv's the three keys golive mutates so a live switch never leaks (the
# direct os.environ writes are undone because monkeypatch tracks the KEY, not the value-at-mutation).
import json
import os

import pytest

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.studio import golive
from tests.keyring_fake import install_mem_keyring

# os.environ baseline captured at import (before any test mutates it) so the autouse fixture below can
# undo golive's DIRECT os.environ writes. monkeypatch.delenv of an ALREADY-ABSENT key registers NO
# restoration (pytest only tracks a delitem when the key was present), so the production dual-write
# (os.environ[...]=...) would otherwise leak FANOPS_LIVE/ZERNIO_API_KEY into later tests — e.g. flipping
# test_studio_run's dryrun assertions to live. Restore-to-baseline after every test fixes it at the source.
_ENV_KEYS = ("FANOPS_LIVE", "FANOPS_POSTER", "ZERNIO_API_KEY", "FANOPS_CREATIVE_VARIATION", "FANOPS_ACCOUNT_CASTING")
_ENV_BASELINE = {k: os.environ.get(k) for k in _ENV_KEYS}


@pytest.fixture(autouse=True)
def _restore_golive_env():
    yield
    for k, v in _ENV_BASELINE.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


@pytest.fixture(autouse=True)
def _mem_keyring(monkeypatch):
    install_mem_keyring(monkeypatch)


def _clean(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)  # clean start + registers the key for teardown-restore
    return Config(root=tmp_path)


def _seed_accounts(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def _zernio_offline(monkeypatch):
    # "Save & test" and the Readiness rows ask Zernio (the auth read + the dep GET); stub both so no test reaches
    # the network.
    from fanops.health_types import DepHealth

    monkeypatch.setattr(golive.zernio, "zernio_check_auth", lambda c: True)
    monkeypatch.setattr("fanops.health_probes.zernio_dep_health", lambda c: DepHealth("zernio", True, "reachable"))


# ---- add_account: onboard a brand-new account in the UI (no JSON edit) ----
def test_add_account_appends_active(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    res = golive.add_account(cfg, "@new", ["instagram", "tiktok"], "hype edits")
    assert res.ok is True and res.detail["added"] == "new"
    raw = json.loads(cfg.accounts_path.read_text())
    new = next(x for x in raw["accounts"] if x["handle"] == "new")
    assert new["status"] == "active"
    assert new["platforms"] == ["instagram", "tiktok"] and new["persona"] == "hype edits"


def test_add_account_requires_handle(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    res = golive.add_account(cfg, "  ", ["instagram"])
    assert res.ok is False and "handle" in res.error.lower()


def test_add_account_requires_a_platform(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    res = golive.add_account(cfg, "@x", [])
    assert res.ok is False and "platform" in res.error.lower()


def test_add_account_duplicate_handle_clean_error(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    res = golive.add_account(cfg, "@a", ["tiktok"])
    assert res.ok is False and "duplicate" in res.error.lower()


# ---- map_account: per (handle, platform) -> its own scheduler integration id ----
def test_map_account_writes_per_platform_id(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "", "platforms": ["instagram", "tiktok"], "status": "active"}])
    assert golive.map_account(cfg, "a", "instagram", "ig_5").ok is True
    assert golive.map_account(cfg, "a", "tiktok", "tk_9").ok is True
    raw = json.loads(cfg.accounts_path.read_text())
    assert raw["accounts"][0]["integrations"] == {"instagram": "ig_5", "tiktok": "tk_9"}
    assert raw["accounts"][0]["account_id"] == ""  # per-platform write does NOT touch the shared id


@pytest.mark.parametrize(
    ("handle", "platform", "integration", "said"),
    [
        pytest.param("nope", "instagram", "x", "no such account", id="unknown_handle_clean_error"),
        pytest.param("a", "", "ig_1", "platform", id="blank_platform_rejected"),
    ],
)
def test_map_account_refuses_a_bad_target(tmp_path, monkeypatch, handle, platform, integration, said):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "", "platforms": ["instagram"], "status": "active"}])
    res = golive.map_account(cfg, handle, platform, integration)
    assert res.ok is False and said in res.error.lower()


def test_map_account_blank_id_rejected(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "", "platforms": ["instagram"], "status": "active"}])
    res = golive.map_account(cfg, "a", "instagram", "")
    assert res.ok is False


# ---- go_live: the ONLY FANOPS_LIVE=1 setter (global switch, NOT a backend pick); gated on a
# provider-bearing channel + explicit confirm. A channel needs an explicit provider OR the legacy
# FANOPS_POSTER bridge to count as ready. ----
def test_go_live_blocked_no_ready_channel(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)  # no accounts, no provider, no creds
    res = golive.go_live(cfg, confirmed=True)
    assert res.ok is False and "provider" in res.error.lower()
    assert cfg.is_live is False  # NOT switched


def test_go_live_blocked_active_account_missing_id(tmp_path, monkeypatch):
    # validate() fires before readiness: an active account with an empty id is named, even with a provider.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    _seed_accounts(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "",
                "platforms": ["instagram"],
                "status": "active",
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    res = golive.go_live(cfg, confirmed=True)
    assert res.ok is False and "a" in res.error
    assert cfg.is_live is False


def test_go_live_needs_confirm(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    # R2: validate() requires integrations[p] AND backends[p] paired — pair them.
    _seed_accounts(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    res = golive.go_live(cfg, confirmed=False)
    assert res.ok is False and "confirm" in res.error.lower()
    assert cfg.is_live is False  # ready, but not shipped without confirm


def test_go_live_success_writes_fanops_live_dual_write(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    # R2: validate() requires integrations[p] AND backends[p] paired — pair them.
    _seed_accounts(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    res = golive.go_live(cfg, confirmed=True)
    assert res.ok is True and res.detail["live"] is True
    assert os.environ["FANOPS_LIVE"] == "1"  # in-process
    assert "FANOPS_LIVE=1" in (tmp_path / ".env").read_text()  # durable
    assert "FANOPS_POSTER" not in (tmp_path / ".env").read_text()  # provider is per-channel, not global
    assert cfg.is_live is True


# ---- go_dryrun: always allowed (safe direction), no confirm; writes FANOPS_LIVE=0 ----
def test_go_dryrun_flips_back(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    res = golive.go_dryrun(cfg)
    assert res.ok is True and res.detail["live"] is False
    assert cfg.is_live is False
    assert "FANOPS_LIVE=0" in (tmp_path / ".env").read_text()


# ---- golive_status read-model (views.golive_status): mode, config-set bools, active accounts to map,
# doctor readiness. Lock-free; key exposed as a BOOL only; malformed accounts.json must not 500. ----
def test_golive_status_default_dryrun(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    from fanops.studio import views_golive

    st = views_golive.golive_status(cfg)
    assert st.mode == "dryrun" and st.is_live is False
    assert st.zernio_key_set is False


def test_golive_status_reflects_config_and_per_platform_channels(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    _seed_accounts(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "",
                "platforms": ["instagram", "tiktok"],
                "status": "active",
                "integrations": {"instagram": "ig_1", "tiktok": "tk_9"},
            },
            {"handle": "@soon", "account_id": "", "platforms": ["instagram"], "status": "planned"},
        ],
    )
    from fanops.studio import views_golive as views_golive_mod

    st = views_golive_mod.golive_status(cfg)
    assert st.mode == "zernio" and st.is_live is True
    assert st.zernio_key_set is True
    assert [a.handle for a in st.accounts] == ["a"]  # active only; @soon (planned) excluded
    chans = {c.platform: c.integration_id for c in st.accounts[0].channels}
    assert chans == {"instagram": "ig_1", "tiktok": "tk_9"}  # each channel shows its OWN integration id


def test_golive_status_channel_falls_back_to_shared_account_id(tmp_path, monkeypatch):
    # a legacy account (shared account_id, no integrations) shows that id as each channel's effective id.
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(
        cfg, [{"handle": "@a", "account_id": "shared", "platforms": ["instagram", "tiktok"], "status": "active"}]
    )
    from fanops.studio import views_golive as views_golive_mod

    st = views_golive_mod.golive_status(cfg)
    assert all(c.integration_id == "shared" for c in st.accounts[0].channels)


def test_golive_status_tolerates_malformed_accounts(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text("{ not json")
    from fanops.studio import views_golive as views_golive_mod

    st = views_golive_mod.golive_status(cfg)  # must not raise
    assert st.accounts == [] and st.mode == "dryrun"
    body = _client(cfg).get("/golive/readiness").get_data(as_text=True)
    assert "✗ accounts.json valid" in body


def test_readiness_says_so_when_the_health_report_fails(tmp_path, monkeypatch):
    # invariant: the Go-Live tab must never 500, and a report that failed must not read as "nothing is wrong"
    cfg = _clean(monkeypatch, tmp_path)
    import fanops.health_model as hm

    monkeypatch.setattr(
        hm, "build_health_report", lambda *a, **k: (_ for _ in ()).throw(ControlFileError("doctor broke"))
    )
    r = _client(cfg).get("/golive/readiness")
    assert r.status_code == 200
    assert "readiness check unavailable" in r.get_data(as_text=True)


def test_golive_opens_without_asking_any_service(tmp_path, monkeypatch):
    # Zernio, Meta and the claude CLI may take 15 to 30 seconds to answer or time out. Neither opening the page nor
    # clicking one of its buttons waits for them: the Readiness rows load themselves once the page is open.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")

    def asked(*a, **k):
        raise AssertionError("Go-Live asked an outside service before it opened")

    monkeypatch.setattr("requests.sessions.Session.request", asked)
    monkeypatch.setattr("fanops.llm.claude_login_status", asked)
    monkeypatch.setattr("shutil.which", lambda name: f"/bin/{name}")  # claude is installed, so its login is asked for
    c = _client(cfg)
    for r in (c.get("/golive"), c.post("/golive/casting", data={"on": "1"})):
        assert r.status_code == 200
        assert 'hx-get="/golive/readiness"' in r.get_data(as_text=True)


def test_golive_shows_a_hand_edited_env_without_a_restart(tmp_path, monkeypatch):
    # The operator pastes keys into .env (README, Connecting YouTube) and opens Go-Live to see the channel connected.
    c = _client(_clean(monkeypatch, tmp_path))
    assert "✓ Zernio" not in c.get("/golive").get_data(as_text=True)
    (tmp_path / ".env").write_text("ZERNIO_API_KEY=zk\n")
    assert "✓ Zernio" in c.get("/golive").get_data(as_text=True)


def test_readiness_downloads_no_analytics(tmp_path, monkeypatch):
    # The learning field-shape samples 30 days of Zernio analytics. Go-Live never shows it.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    _zernio_offline(monkeypatch)

    def download(*a, **k):
        raise AssertionError("Go-Live downloaded analytics it never shows")

    monkeypatch.setattr("fanops.field_shape.field_shape_report", download)
    body = _client(cfg).get("/golive/readiness").get_data(as_text=True)
    assert "✓ Zernio backend auth ok" in body and "poster backend:" in body


def test_golive_status_never_exposes_key(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "TOPSECRET")
    from fanops.studio import views_golive as views_golive_mod

    st = views_golive_mod.golive_status(cfg)
    assert "TOPSECRET" not in repr(st) and st.zernio_key_set is True


def test_golive_status_typo_backend_is_not_false_live(tmp_path, monkeypatch):
    # W4 / PRD metric: a typo'd FANOPS_POSTER resolves to dryrun, so the banner can't falsely show LIVE.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_POSTER", "zernoi")  # typo of "zernio"
    from fanops.studio import views_golive as views_golive_mod

    st = views_golive_mod.golive_status(cfg)
    assert st.is_live is False and st.mode == "dryrun"


# ---- .env write failure must surface as a clean ActionResult, never a 500 (the tab's invariant) ----
def test_go_dryrun_disk_error_is_clean(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setattr(golive, "set_env_var", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    res = golive.go_dryrun(cfg)
    assert res.ok is False and ".env" in res.error


# ---- Flask wiring (create_app + test_client), mirroring test_studio_publish_now's route tests ----
def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def test_get_golive_renders_banner_without_key(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "TOPSECRET")
    _zernio_offline(monkeypatch)
    c = _client(cfg)
    r = c.get("/golive")
    assert r.status_code == 200
    assert b"Go Live" in r.data and b"DRYRUN" in r.data
    assert b"TOPSECRET" not in r.data + c.get("/golive/readiness").data  # the key VALUE never appears in the HTML


def test_golive_is_a_guided_wizard_not_a_wall(tmp_path, monkeypatch):
    # Clarity: every step is present, but the page reads as a guided flow — the optional steps are flagged
    # and collapsed, the advanced step-3 blocks tuck behind sub-disclosures, and the live flip is the gate.
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "", "platforms": ["instagram"], "status": "active"}])
    body = _client(cfg).get("/golive").get_data(as_text=True)
    for heading in [
        "1 · Connect Zernio",
        "2 · Add an account",
        "3 · Map channels",
        "4 · Readiness",
        "5 · Go live",
        "6 · Learning validation",
        "7 · Advanced learning",
    ]:
        assert heading in body  # no step was lost in the restructure
    assert "step-opt" in body  # the optional steps (validate, advanced) are flagged
    assert "golive-flip" in body  # the live flip reads as the decision gate
    assert 'class="golive-sub' in body  # the advanced step-3 blocks collapse behind sub-disclosures


def test_golive_connect_step_collapses_once_connected(tmp_path, monkeypatch):
    # The connect step is OPEN + "not connected" when fresh, then collapses to a check once a scheduler is
    # wired — the wizard surfaces the ACTIVE next step instead of holding every step open at once.
    cfg = _clean(monkeypatch, tmp_path)
    fresh = _client(cfg).get("/golive").get_data(as_text=True)
    assert "step-pending" in fresh  # step 1 flagged pending (and rendered open)
    _zernio_offline(monkeypatch)
    _client(cfg).post("/golive/zernio-config", data={"key": "K"})
    done = _client(cfg).get("/golive").get_data(as_text=True)
    assert "step-done" in done and "step-pending" not in done  # connected -> done marker, pending gone


def test_get_golive_has_nav_tab(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    r = _client(cfg).get("/review")  # the nav tab is on every page
    assert r.status_code == 200 and b"/golive" in r.data


def test_post_golive_map_route_maps_only_picked_channel(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(
        cfg,
        [
            {"handle": "@a", "account_id": "", "platforms": ["instagram", "tiktok"], "status": "active"},
            {"handle": "@b", "account_id": "", "platforms": ["tiktok"], "status": "active"},
        ],
    )
    # map only @a/instagram; leave @a/tiktok and @b/tiktok blank
    r = _client(cfg).post(
        "/golive/map", data={"map__@a__instagram": "ig_9", "map__@a__tiktok": "", "map__@b__tiktok": ""}
    )
    assert r.status_code == 200
    by = {a["handle"]: a.get("integrations", {}) for a in json.loads(cfg.accounts_path.read_text())["accounts"]}
    assert by["a"] == {"instagram": "ig_9"}  # only the picked channel mapped
    assert by["b"] == {}  # @b untouched


def test_post_golive_account_add_route_appends(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    r = _client(cfg).post(
        "/golive/account/add", data={"handle": "@fresh", "platform": ["instagram", "tiktok"], "persona": "raw"}
    )
    assert r.status_code == 200
    accts = json.loads(cfg.accounts_path.read_text())["accounts"]
    fresh = next(a for a in accts if a["handle"] == "fresh")
    assert fresh["status"] == "active" and fresh["platforms"] == ["instagram", "tiktok"]
    assert b"fresh" in r.data  # the new account shows in the refreshed panel


def test_post_golive_account_add_route_rejects_no_platform(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    r = _client(cfg).post("/golive/account/add", data={"handle": "@x"})  # no platform checkboxes
    assert r.status_code == 200 and b"platform" in r.data
    assert not cfg.accounts_path.exists() or json.loads(cfg.accounts_path.read_text())["accounts"] == []


def test_post_golive_dryrun_route_sets_dryrun(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("FANOPS_LIVE", "1")
    r = _client(cfg).post("/golive/dryrun")
    assert r.status_code == 200 and cfg.is_live is False


def test_post_golive_live_route_blocked_unconfigured(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    r = _client(cfg).post("/golive/live", data={"confirm": "1"})
    assert r.status_code == 200
    assert cfg.is_live is False  # still dryrun — blocked by readiness
    assert b"provider" in r.data  # the panel shows the failing reason


def test_post_golive_live_route_success_flips_and_shows_live(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    # R2: validate() requires integrations[p] AND backends[p] paired — pair them.
    _seed_accounts(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    r = _client(cfg).post("/golive/live", data={"confirm": "1"})
    assert r.status_code == 200 and cfg.is_live is True
    assert b"LIVE" in r.data


def test_post_golive_live_confirm_requires_exactly_one(tmp_path, monkeypatch):
    # ONLY confirm="1" (the checkbox value) arms live — a crafted confirm="false" must not.
    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    _seed_accounts(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
                "backends": {"instagram": "zernio"},
            }
        ],
    )
    c = _client(cfg)
    c.post("/golive/live", data={"confirm": "false"})
    assert cfg.is_live is False
    assert os.environ.get("FANOPS_LIVE") != "1"
    c.post("/golive/live", data={"confirm": "1"})
    assert cfg.is_live is True
    assert os.environ.get("FANOPS_LIVE") == "1"


# ---- finalization: remove / demote account (the CRUD the UI was missing) ----
def test_remove_account_action_drops_it(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(
        cfg,
        [
            {"handle": "@TBD-1", "account_id": "dryrun", "platforms": ["instagram"], "status": "active"},
            {"handle": "@keep", "account_id": "1", "platforms": ["tiktok"], "status": "active"},
        ],
    )
    res = golive.remove_account(cfg, "@TBD-1")
    assert res.ok is True and res.detail["removed"] == "@TBD-1"
    assert [x["handle"] for x in json.loads(cfg.accounts_path.read_text())["accounts"]] == ["keep"]


def test_remove_account_unknown_clean_error(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    res = golive.remove_account(cfg, "@nope")
    assert res.ok is False and "no such account" in res.error.lower()


def test_demote_account_action_sets_planned(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    res = golive.demote_account(cfg, "a")
    assert res.ok is True and res.detail["demoted"] == "a"
    from fanops.accounts import Accounts

    assert Accounts.load(cfg).active() == []  # demoted -> leaves the active publishing fan-out


def test_post_golive_account_remove_route(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(
        cfg,
        [
            {"handle": "@TBD-1", "account_id": "dryrun", "platforms": ["instagram"], "status": "active"},
            {"handle": "@keep", "account_id": "1", "platforms": ["instagram"], "status": "active"},
        ],
    )
    r = _client(cfg).post("/golive/account/remove", data={"handle": "@TBD-1"})
    assert r.status_code == 200 and b"@TBD-1" not in r.data and b"keep" in r.data  # re-rendered panel, placeholder gone


def test_post_golive_account_demote_route(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    r = _client(cfg).post("/golive/account/demote", data={"handle": "@a"})
    assert r.status_code == 200
    from fanops.accounts import Accounts

    assert Accounts.load(cfg).active() == []  # @a left the active fan-out after the demote


def test_golive_panel_renders_remove_and_demote_controls(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    r = _client(cfg).get("/golive")
    assert r.status_code == 200 and b"/golive/account/remove" in r.data and b"/golive/account/demote" in r.data


# ---- persona differentiation: per-account casting toggle ----


def test_set_account_casting_dual_writes_both_directions(tmp_path, monkeypatch):
    # C2: the Go-Live casting toggle dual-writes FANOPS_ACCOUNT_CASTING (.env + os.environ), mirroring hooks.
    cfg = _clean(monkeypatch, tmp_path)
    assert golive.set_account_casting(cfg, True).ok is True
    assert "FANOPS_ACCOUNT_CASTING=1" in (tmp_path / ".env").read_text()  # durable
    assert cfg.account_casting is True  # in-process (reads os.environ live)
    assert golive.set_account_casting(cfg, False).ok is True
    assert cfg.account_casting is False  # flipped back off


def test_golive_status_reflects_account_casting(tmp_path, monkeypatch):
    from fanops.studio import views_golive as views_golive_mod

    cfg = _clean(monkeypatch, tmp_path)
    assert views_golive_mod.golive_status(cfg).account_casting is True  # default ON (per-account selection)
    golive.set_account_casting(cfg, False)
    assert views_golive_mod.golive_status(cfg).account_casting is False  # mirrors the flag after a toggle


# ---- Phase 2: casting (clip length is the picked window; no Go-Live band control) ----


def test_golive_status_carries_casting_levers(tmp_path, monkeypatch):
    from fanops.studio import views_golive as views_golive_mod

    cfg = _clean(monkeypatch, tmp_path)
    s = views_golive_mod.golive_status(cfg)
    assert s.account_casting is True


def test_post_golive_clip_profile_route_gone(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    c = _client(cfg)
    assert c.post("/golive/clip-profile", data={"profile": "song"}).status_code == 404


def test_golive_panel_renders_routing_casting_controls(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    golive.set_account_casting(cfg, True)  # casting ON
    h = _client(cfg).get("/golive").data.decode()
    assert "Routing / casting" in h
    assert "its OWN LLM-selected moments" in h
    assert "/golive/clip-profile" not in h


def test_run_and_review_show_readonly_cast_state(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    golive.set_account_casting(cfg, True)
    run_html = _client(cfg).get("/run").data.decode()
    assert "cast-state" in run_html
    assert "each account gets its own selected moments" in run_html.lower()
    assert "clip length is the picked window" in run_html.lower()
    assert "clip profile" not in run_html.lower()
    assert "moments per account" not in run_html.lower()
    review_html = _client(cfg).get("/review").data.decode()
    assert "clip length is the picked window" in review_html.lower()
    assert "clip talk" not in review_html.lower()


# ---- Phase 3: persona edit + account promote/demote lifecycle ----


def _persona_of(cfg, handle):
    from fanops.accounts import Accounts

    return next(a for a in Accounts.load(cfg).accounts if a.handle == handle).persona


def test_set_persona_persists_and_clears(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    assert golive.set_persona(cfg, "@a", "  blunt underground zine voice  ").ok is True
    assert _persona_of(cfg, "a") == "blunt underground zine voice"  # trimmed + persisted
    assert golive.set_persona(cfg, "@a", "").ok is True
    assert (_persona_of(cfg, "a") or "") == ""  # blank clears


def test_set_persona_unknown_handle_clean_error(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    r = golive.set_persona(cfg, "@nope", "x")
    assert r.ok is False and "no such account" in r.error.lower()


def test_golive_demoted_includes_warming(tmp_path, monkeypatch):
    from fanops.studio import views_golive as views_golive_mod

    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@w", "account_id": "1", "platforms": ["instagram"], "status": "warming"}])
    s = views_golive_mod.golive_status(cfg)
    assert all(x.handle != "w" for x in s.accounts)
    assert any(x.handle == "w" for x in s.demoted)


def test_promote_account_planned_to_active_and_demoted_in_status(tmp_path, monkeypatch):
    from fanops.studio import views_golive as views_golive_mod

    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "planned"}])
    s = views_golive_mod.golive_status(cfg)
    assert all(x.handle != "a" for x in s.accounts)  # demoted -> not active
    assert any(x.handle == "a" for x in s.demoted)  # ...but listed as demoted
    assert golive.promote_account(cfg, "a").ok is True
    s = views_golive_mod.golive_status(cfg)
    assert any(x.handle == "a" for x in s.accounts)  # promoted -> active again


def test_golive_panel_renders_persona_editor_and_promote(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(
        cfg,
        [
            {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
            {"handle": "@b", "account_id": "2", "platforms": ["instagram"], "status": "planned"},
        ],
    )
    h = _client(cfg).get("/golive").data.decode()
    assert "/golive/account/persona" in h  # persona editor wired (active @a)
    assert "/golive/account/promote" in h and "b" in h  # demoted @b shown with a Promote path


def test_post_golive_casting_route_swaps_panel(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    r = _client(cfg).post("/golive/casting", data={"on": "1"})
    assert r.status_code == 200 and cfg.account_casting is True  # route dual-wrote + re-rendered


def test_post_golive_hooks_route_returns_404(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    r = _client(cfg).post("/golive/hooks", data={"on": "1"})
    assert r.status_code == 404


# ---- S8: make toggle EFFECTS legible (engine-sourced, not hardcoded) + account→persona link badge ----
def test_golive_has_no_clip_length_band_control(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    html = _client(cfg).get("/golive").get_data(as_text=True)
    for band in ("8-15s cuts", "16-26s cuts", "28-45s cuts", "12-22s cuts", "18-35s cuts"):
        assert band not in html


def test_golive_casting_effect_line_is_honest_no_false_cap(tmp_path, monkeypatch):
    # casting ON: the effect line states each account gets its OWN LLM-selected moments — it must NOT advertise
    # a per-account count cap the wired LLM path ignores (the removed cast_pick_budget knob).
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    monkeypatch.setenv("FANOPS_ACCOUNT_CASTING", "1")
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "its OWN LLM-selected moments" in html and "distinct moment" not in html


def test_golive_persona_link_badge_linked_vs_none(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(
        cfg,
        [
            {
                "handle": "@linked",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "persona_id": "curator",
            },
            {"handle": "@bare", "account_id": "2", "platforms": ["instagram"], "status": "active"},
        ],
    )
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "persona-linked" in html and "curator" in html  # the linked account names its persona


def test_golive_demoted_account_also_shows_persona_link(tmp_path, monkeypatch):
    # S8 audit LOW: golive_demoted_accounts populates persona_id, so the DEMOTED section must render the badge
    # too (an operator deciding whether to promote it should see what persona it was linked to).
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(
        cfg,
        [
            {
                "handle": "@active",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
            },  # gates the section
            {
                "handle": "@sleeper",
                "account_id": "2",
                "platforms": ["instagram"],
                "status": "planned",
                "persona_id": "curator",
            },
        ],
    )
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "sleeper" in html and "demoted" in html  # it shows in the demoted bucket
    assert "persona-linked" in html and "curator" in html  # AND names its persona link
    assert "no-persona" in html  # the bare account is flagged unlinked


def test_golive_accounts_read_model_carries_persona_id(tmp_path, monkeypatch):
    from fanops.studio import views_golive as views_golive_mod

    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(
        cfg,
        [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active", "persona_id": "curator"}],
    )
    accts = views_golive_mod.golive_status(cfg).accounts
    assert accts[0].persona_id == "curator"  # additive default-None field populated from Account.persona_id


def test_golive_off_renders_casting_toggle_control(tmp_path, monkeypatch):
    # OFF-firewall sanity: casting defaults ON, so set it explicitly to 0 to see the OFF affordance.
    cfg = _clean(monkeypatch, tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    assert golive.set_account_casting(cfg, False).ok is True
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "Turn on (per-account casting)" in html


# ---- Hands-off processing (Slice 2): daemon control, entirely in Studio (the AI on/off switch was retired) ----


def test_install_daemon_action_non_darwin_is_clean(tmp_path, monkeypatch):
    from fanops import daemon

    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setattr(daemon.sys, "platform", "linux")
    res = golive.install_daemon(cfg)
    assert res.ok is False and "macos" in res.error.lower()  # clean ActionResult, never a trace


def test_install_and_uninstall_daemon_action_darwin(tmp_path, monkeypatch):
    import subprocess as _sp

    from fanops import daemon

    cfg = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.sys, "platform", "darwin")

    def _fake(cmd, *a, **k):
        verb = cmd[1] if len(cmd) > 1 else ""
        rc = (
            0 if verb in ("bootstrap", "bootout", "print") else 1
        )  # print confirms load; list rc!=0 after bootout => stopped
        return _sp.CompletedProcess(cmd, rc, stdout="", stderr="")

    monkeypatch.setattr(daemon.subprocess, "run", _fake)
    ri = golive.install_daemon(cfg, "10m")
    assert ri.ok and ri.detail["interval"] == 600 and ri.detail["loaded"] is True
    ru = golive.uninstall_daemon(cfg)
    assert ru.ok and ru.detail["stopped"] is True


def test_golive_status_carries_cli_and_daemon(tmp_path, monkeypatch):
    from fanops.studio import views_golive as views_golive_mod

    cfg = _clean(monkeypatch, tmp_path)
    st = views_golive_mod.golive_status(cfg)
    assert st.llm_cli_binary == "claude"
    assert st.daemon is None or isinstance(st.daemon, dict)  # dict on darwin, None off-darwin — never raises


def test_golive_has_no_transport_switch(tmp_path, monkeypatch):
    from fanops.studio import views

    cfg = _clean(monkeypatch, tmp_path)
    # Stub the snapshot — neighboring golive daemon tests mock launchctl; do not talk to live launchd.
    monkeypatch.setattr(
        views,
        "daemon_health",
        lambda _cfg: {
            "loaded": True,
            "verdict": "alive",
            "heartbeat_age_s": 5,
            "interval": 600,
        },
    )
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "Switch to Claude" not in html
    assert 'name="transport"' not in html
    assert "captions only; moments/hooks stay on Claude" not in html
    assert "Hands-off processing" in html and "LLM transport" in html
    assert "gates are answered by <code>claude</code>" in html
    assert "Each tick invokes <code>claude</code> to answer pending gates." in html
    assert "grok" not in html


def test_golive_panel_shows_hands_off_section(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert "Hands-off processing" in html and "LLM transport" in html
    # The AI on/off toggle was retired: gates are always answered by the LLM, Review still gates publish.
    assert "AI responder" not in html
    assert "Review" in html
    assert "Switch to Claude" not in html
    assert 'name="transport"' not in html


def test_golive_panel_renders_the_pause_control(tmp_path, monkeypatch):
    cfg = _clean(monkeypatch, tmp_path)
    html = _client(cfg).get("/golive").get_data(as_text=True)
    assert 'id="pipeline-pause"' in html
    assert "stop the unattended pump" in html
    assert ">Pause</button>" in html  # no marker → Pause affordance, not Resume


def test_golive_pause_route_writes_and_clears_the_marker(tmp_path, monkeypatch):
    from fanops.pipeline_run import paused

    cfg = _clean(monkeypatch, tmp_path)
    c = _client(cfg)
    r_on = c.post("/golive/pause", data={"on": "1"})
    assert r_on.status_code == 200 and paused(cfg) is True
    assert "● PAUSED" in r_on.get_data(as_text=True)
    r_off = c.post("/golive/pause", data={"on": ""})
    assert r_off.status_code == 200 and paused(cfg) is False
    assert "○ running" in r_off.get_data(as_text=True)


def test_readiness_shows_each_row_by_its_severity_with_its_hint(tmp_path, monkeypatch):
    """Go Live readiness reads each row's severity and hint, the doctor's row contract. It read `warn`/`warn_hint`,
    keys no row carries, so every WARN rendered as a green ✓ and its hint never showed (Unit: tag-source-health)."""
    from fanops import doctor

    cfg = _clean(monkeypatch, tmp_path)
    rows = [
        doctor._check(f"{sev} row", hint=f"{sev} hint", severity=sev)
        for sev in ("warn", "fail", "unknown", "info", "ok")
    ]
    monkeypatch.setattr(doctor, "_operational_sensor_checks", lambda c: rows)
    body = _client(cfg).get("/golive/readiness").get_data(as_text=True)
    assert '⚠ warn row — <span class="muted">warn hint</span>' in body
    assert '✗ fail row — <span class="muted">fail hint</span>' in body
    assert '✗ unknown row — <span class="muted">unknown hint</span>' in body
    assert '✓ info row — <span class="muted">info hint</span>' in body
    assert "✓ ok row</li>" in body
