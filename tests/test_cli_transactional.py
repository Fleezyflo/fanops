"""CLI write verbs persist under Ledger.transaction; network stays outside the flock.

Iron law: call cli.main / named cmd_*; mock only requests. No fanops.* setattr.
"""

import json

from fanops.cli_run import learn_pass
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Platform,
    Post,
    PostState,
)
from tests.conftest import ledger_lock_is_free as _ledger_lock_is_free
from tests.conftest import on_zernio, run_cli

LIVE = {"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "k"}


class _Resp:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if not isinstance(payload, str) else payload

    def json(self):
        return self._payload


def test_learn_pass_fetch_runs_outside_the_lock(tmp_path):
    cfg = Config(tmp_path, env=LIVE)
    on_zernio(cfg, "a/instagram")
    with Ledger.transaction(cfg) as led:
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.published,
                submission_id="zsub_1",
                public_url="https://example.test/p",
            )
        )
    seen = {}

    def fake_get(url, **kw):
        seen["lock_free"] = _ledger_lock_is_free(cfg)
        return _Resp([])

    cfg.host.http.get = fake_get
    learn_pass(cfg)
    assert seen.get("lock_free") is True


def _open_post(cfg, *, account, platform):
    """A post Zernio took and has not confirmed yet."""
    with Ledger.transaction(cfg) as led:
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account=account,
                account_id="1",
                platform=platform,
                caption="x",
                state=PostState.needs_reconcile,
                submission_id="zreal_1",
            )
        )


def test_cmd_reconcile_poll_runs_outside_the_lock(tmp_path, zernio):
    cfg = Config(tmp_path, env=zernio.env)
    on_zernio(cfg, "tt/tiktok")
    _open_post(cfg, account="tt", platform=Platform.tiktok)
    free = []

    def still_on_its_way():
        free.append(_ledger_lock_is_free(cfg))
        return 200, {"id": "zreal_1", "status": "publishing"}

    zernio.answers["GET /posts/zreal_1"] = still_on_its_way
    assert run_cli(cfg, "reconcile") == 0
    assert free == [True]


def test_cmd_reconcile_still_promotes_published(tmp_path, zernio):
    cfg = Config(tmp_path, env=zernio.env)
    on_zernio(cfg, "a/instagram")
    _open_post(cfg, account="a", platform=Platform.instagram)
    link = "https://www.instagram.com/reel/AAA/"
    leg = {"platform": "instagram", "status": "published", "platformPostUrl": link}
    zernio.answers["GET /posts/zreal_1"] = 200, {"id": "zreal_1", "status": "published", "platforms": [leg]}
    assert run_cli(cfg, "reconcile") == 0
    after = Ledger.load(cfg).posts["p"]
    assert (after.state, after.public_url) == (PostState.published, link)


def test_cmd_reconcile_zernio_without_key_skips_cleanly(tmp_path, capsys):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    Ledger.load(cfg).save()
    assert run_cli(cfg, "reconcile") == 0
    assert "reconciled" in capsys.readouterr().out
