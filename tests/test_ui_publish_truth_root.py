"""Every surface that says how the system publishes names the providers that do: `accounts.effective_publish_mode`."""

from __future__ import annotations

import pytest

from fanops.accounts import effective_publish_mode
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
    assert effective_publish_mode(cfg) == "zernio"


def test_config_effective_publish_mode_says_off_when_not_live(tmp_path):
    assert effective_publish_mode(Config(tmp_path, env={})) == "off"


def test_cli_status_speaks_per_channel_truth(cfg, capsys):
    run_cli(cfg, "status")
    assert "backend=zernio" in capsys.readouterr().out


def test_studio_pipeline_status_speaks_per_channel_truth(cfg, tmp_path):
    assert views_run.pipeline_status(cfg)["backend"] == "zernio"
    assert views_run.pipeline_status(Config(tmp_path, env={}))["backend"] == "off"


def test_publish_now_live_refusal_names_per_channel_mode(cfg):
    """The operator can't agree to a confirm they can't read."""
    res = publish_now(cfg, "nope", confirmed=False)
    assert not res.ok and "LIVE backend (zernio)" in res.error
