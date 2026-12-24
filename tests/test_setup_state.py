"""MOL-302: SetupState derived on read — boundaries, no cache, next matches doctor hints."""

import json

from fanops.config import Config
from fanops.doctor import SetupState, _brief_ok, setup_next_action, setup_state


def _cfg(tmp_path, monkeypatch, **env):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "MohFlow-FanOps" / "00_control").mkdir(parents=True)
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Config(root=tmp_path)


def test_not_configured_without_brief(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    assert setup_state(cfg) == SetupState.NOT_CONFIGURED
    assert "context.md" in setup_next_action(cfg)


def test_configured_with_brief_and_accounts(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg.context_path.write_text("brand brief")
    (cfg.accounts_path).write_text(
        '{"accounts":[{"handle":"a","platforms":["instagram"],"status":"active","account_id":"1"}]}'
    )
    assert setup_state(cfg) == SetupState.CONFIGURED
    assert "Connect Zernio" in setup_next_action(cfg)


def test_connected_with_zernio_key(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch, ZERNIO_API_KEY="k")
    cfg.context_path.write_text("brand brief")
    (cfg.accounts_path).write_text(
        '{"accounts":[{"handle":"a","platforms":["instagram"],"status":"active","account_id":"1"}]}'
    )
    assert setup_state(cfg) == SetupState.CONNECTED


def test_setup_state_recomputed_not_cached(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    assert setup_state(cfg) == SetupState.NOT_CONFIGURED
    cfg.context_path.write_text("now authored")
    assert setup_state(cfg) == SetupState.CONFIGURED  # brief ok, empty accounts.json passes validate
    (cfg.accounts_path).write_text(
        '{"accounts":[{"handle":"a","platforms":["instagram"],"status":"active","account_id":"1"}]}'
    )
    assert setup_state(cfg) == SetupState.CONFIGURED  # still no zernio key


def test_brief_ok_reads_live(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    assert _brief_ok(cfg) is False
    cfg.context_path.write_text("x")
    assert _brief_ok(cfg) is True


def test_a_channel_that_can_send_makes_it_ready_and_going_live_makes_it_live(tmp_path):
    # Nothing has been measured yet, and nothing has to be.
    account = {
        "handle": "a",
        "platforms": ["tiktok"],
        "status": "active",
        "integrations": {"tiktok": "z1"},
        "backends": {"tiktok": "zernio"},
    }
    said = []
    for live in ("0", "1"):
        cfg = Config(tmp_path, env={"ZERNIO_API_KEY": "k", "FANOPS_LIVE": live})
        cfg.control.mkdir(parents=True, exist_ok=True)
        cfg.context_path.write_text("brand brief")
        cfg.accounts_path.write_text(json.dumps({"accounts": [account]}))
        said.append((setup_state(cfg), setup_next_action(cfg).split(" ")[0]))
    assert said == [(SetupState.READY, "go"), (SetupState.LIVE, "operating")]
