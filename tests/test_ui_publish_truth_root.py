"""Every surface that says how the system publishes names the providers that do: `Config.effective_publish_mode`."""

from __future__ import annotations

import pytest

from fanops import autopilot
from fanops.config import Config
from fanops.studio import views_run
from fanops.studio.actions_publish import publish_now
from tests.conftest import on_zernio, run_cli


@pytest.fixture
def cfg(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"})
    on_zernio(cfg, "ig/instagram", "tk/tiktok")
    return cfg


def test_config_effective_publish_mode_names_per_channel_providers(cfg):
    assert cfg.effective_publish_mode() == "zernio"


def test_config_effective_publish_mode_says_off_when_not_live(tmp_path):
    assert Config(tmp_path, env={}).effective_publish_mode() == "off"


def test_cli_status_speaks_per_channel_truth(cfg, capsys):
    run_cli(cfg, "status")
    assert "backend=zernio" in capsys.readouterr().out


def test_autopilot_summary_speaks_per_channel_truth(cfg):
    assert autopilot.autopilot(cfg, interval=15, install_daemon=False)["backend"] == "zernio"


def test_studio_pipeline_status_speaks_per_channel_truth(cfg, tmp_path):
    assert views_run.pipeline_status(cfg)["backend"] == "zernio"
    assert views_run.pipeline_status(Config(tmp_path, env={}))["backend"] == "off"


def test_publish_now_live_refusal_names_per_channel_mode(cfg):
    """The operator can't agree to a confirm they can't read."""
    res = publish_now(cfg, "nope", confirmed=False)
    assert not res.ok and "LIVE backend (zernio)" in res.error


def test_auth_key_name_for_returns_per_backend_env_var(tmp_path):
    """The line that says a key is missing names the backend's own."""
    cfg = Config(root=tmp_path)
    assert cfg.auth_key_name_for("zernio") == "ZERNIO_API_KEY"
    assert cfg.auth_key_name_for("youtube") == "YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET"
