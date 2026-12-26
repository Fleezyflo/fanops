"""Publishing is on or off by one switch: `Config.is_live` reads `FANOPS_LIVE` and nothing else. `is_live_backend`, the gate
of the reconcile and learning passes, also wants a channel that can publish."""

import logging

import pytest

from fanops.accounts import is_live_backend
from fanops.config import Config
from tests.conftest import on_zernio


@pytest.mark.parametrize("word", ["1", "true", "yes", "on", "TRUE", " 1 "])
def test_is_live_truthy_spellings(tmp_path, word):
    assert Config(tmp_path, env={"FANOPS_LIVE": word}).is_live is True


@pytest.mark.parametrize("env", [{}, {"FANOPS_LIVE": ""}, {"FANOPS_LIVE": "0"}, {"FANOPS_LIVE": "off"}])
def test_a_key_and_a_channel_do_not_turn_publishing_on(tmp_path, env):
    cfg = Config(tmp_path, env={"ZERNIO_API_KEY": "zk", **env})
    on_zernio(cfg, "a/instagram")
    assert cfg.is_live is False
    assert is_live_backend(cfg) is False


@pytest.mark.parametrize("word", ["ture", "maybe", "2"])
def test_is_live_unknown_value_is_not_live(tmp_path, caplog, word):
    with caplog.at_level(logging.WARNING):
        assert Config(tmp_path, env={"FANOPS_LIVE": word}).is_live is False
    assert any(word in r.getMessage() for r in caplog.records)  # said, never read as "not set"


def test_is_live_backend_requires_live_and_creds(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"})
    assert is_live_backend(cfg) is False  # no channel names Zernio
    on_zernio(cfg, "a/instagram")
    assert is_live_backend(cfg) is True
    del cfg.env["ZERNIO_API_KEY"]
    assert is_live_backend(cfg) is False
