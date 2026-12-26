"""Publishing is on or off by one switch: FANOPS_LIVE, and nothing else. `is_live_backend`, the gate
of the reconcile and learning passes, also wants a channel that can publish."""

import pytest

from fanops.accounts import is_live_backend
from fanops.config import Config
from tests.conftest import on_zernio


@pytest.mark.parametrize("env", [{}, {"FANOPS_LIVE": ""}, {"FANOPS_LIVE": "0"}, {"FANOPS_LIVE": "off"}])
def test_a_key_and_a_channel_do_not_turn_publishing_on(tmp_path, env):
    cfg = Config(tmp_path, env={"ZERNIO_API_KEY": "zk", **env})
    on_zernio(cfg, "a/instagram")
    assert cfg.settings.FANOPS_LIVE is False
    assert is_live_backend(cfg) is False


def test_is_live_backend_requires_live_and_creds(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"})
    assert is_live_backend(cfg) is False  # no channel names Zernio
    on_zernio(cfg, "a/instagram")
    assert is_live_backend(cfg) is True
    del cfg.env["ZERNIO_API_KEY"]
    assert is_live_backend(cfg) is False
