"""Zernio is up when it answers an authenticated GET /accounts?limit=1 (v2's bare base answers 404). Without a key it is not
asked."""

import pytest
import requests

from fanops.config import Config
from fanops.health_probes import zernio_dep_health
from tests.fakes import FakeHost

ACCOUNTS = ("GET", "http://zernio.test/v2/accounts")
ENV = {"ZERNIO_API_KEY": "sk_test", "ZERNIO_API_URL": "http://zernio.test/v2"}


def test_without_a_key_zernio_is_not_asked(tmp_path):
    row = zernio_dep_health(Config(tmp_path, env={}, host=FakeHost()))
    assert row.name == "zernio" and row.ok is True and row.detail == "skipped (not configured)"


@pytest.mark.parametrize(
    ("answer", "ok", "detail"),
    [
        ((200, {"data": []}), True, "reachable"),
        ((401, ""), False, "HTTP 401 — check ZERNIO_API_KEY"),
        ((404, ""), False, "HTTP 404"),
        ((500, ""), False, "HTTP 500"),
        (requests.exceptions.ConnectionError("refused"), False, "unreachable"),
    ],
    ids=["200", "401", "404", "500", "refused"],
)
def test_zernio_is_up_when_it_answers_the_key(tmp_path, answer, ok, detail):
    cfg = Config(tmp_path, env=ENV, host=FakeHost(http={ACCOUNTS: answer}))
    row = zernio_dep_health(cfg)
    assert row.name == "zernio" and row.ok is ok and row.detail == detail
    (sent,) = cfg.host.http.sent
    assert sent.url == ACCOUNTS[1] + "?limit=1" and sent.headers["Authorization"] == "Bearer sk_test"
