"""A key typed into the Studio goes into the keychain and never into `.env`."""

import json

from fanops.config import Config
from fanops.studio import golive
from tests.fakes import FakeHost


def _cfg(tmp_path, env_file=""):
    (tmp_path / ".env").write_text(env_file)
    cfg = Config(tmp_path, host=FakeHost(http={("GET", "https://api.zernio.com/v2/accounts"): (200, {"data": []})}))
    cfg.read_env_file()
    return cfg


def test_a_key_moves_from_the_file_to_the_keychain(tmp_path):
    cfg = _cfg(tmp_path, "FANOPS_ARTIST_NAME=x\nZERNIO_API_KEY=legacy-plain\n")
    res = golive.set_zernio_config(cfg, "sk_SECRETKEY")
    assert res.ok and "sk_SECRETKEY" not in json.dumps(res.detail)
    assert (tmp_path / ".env").read_text() == "FANOPS_ARTIST_NAME=x\n"
    assert cfg.host.secrets == {"ZERNIO_API_KEY": "sk_SECRETKEY"} and cfg.settings.ZERNIO_API_KEY == "sk_SECRETKEY"
    (asked,) = cfg.host.http.sent
    assert asked.headers["Authorization"] == "Bearer sk_SECRETKEY"


def test_a_switch_goes_into_the_file(tmp_path):
    cfg = _cfg(tmp_path)
    assert golive._dual_write(cfg, "FANOPS_LIVE", "1") is None
    assert (tmp_path / ".env").read_text() == "FANOPS_LIVE=1\n"
    assert cfg.settings.FANOPS_LIVE and cfg.host.secrets == {}


def test_a_key_that_could_not_be_kept_stays_in_the_file(tmp_path):
    cfg = _cfg(tmp_path, "ZERNIO_API_KEY=still-here\n")

    def refuses(name, value):
        raise OSError("wrote it, but it is not there")

    cfg.host.set_secret = refuses
    assert golive._dual_write(cfg, "ZERNIO_API_KEY", "lost") is not None
    assert (
        tmp_path / ".env"
    ).read_text() == "ZERNIO_API_KEY=still-here\n" and cfg.settings.ZERNIO_API_KEY == "still-here"
