"""CLI write verbs persist under Ledger.transaction; network stays outside the flock.

Iron law: call cli.main / named cmd_*; mock only requests. No fanops.* setattr.
"""

import json

import pytest

from fanops.cli import main
from fanops.cli_run import learn_pass
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Clip,
    ClipState,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
    SourceState,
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


def _save_empty(tmp_path):
    cfg = Config(root=tmp_path)
    Ledger.load(cfg).save()
    return cfg


def _analyzed(led, pid, *, lift, sid="src_1"):
    if sid not in led.sources:
        led.add_source(
            Source(
                id=sid,
                source_path="/s.mp4",
                state=SourceState.moments_decided,
                duration=30.0,
                transcript=[{"start": 14, "end": 18, "text": "they slept on me"}],
                signal_peaks=[],
                meta={"transcribed": True},
            )
        )
    mid, cid = f"m_{pid}", f"c_{pid}"
    led.add_moment(
        Moment(
            id=mid,
            parent_id=sid,
            content_token="14-21",
            start=14,
            end=21,
            reason="punchline",
            transcript_excerpt="they slept on me",
            state=MomentState.clipped,
        )
    )
    led.add_clip(Clip(id=cid, parent_id=mid, path="/c.mp4", state=ClipState.analyzed))
    led.add_post(
        Post(
            id=pid,
            parent_id=cid,
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": lift, "saves": 1},
            public_url=f"https://example.test/{pid}",
        )
    )


def test_cmd_ingest_empty_inbox_exits_0(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _save_empty(tmp_path)
    assert main(["ingest"]) == 0
    out = capsys.readouterr().out.lower()
    assert "ingested" in out
    assert Ledger.load(Config(root=tmp_path)).sources == {}


@pytest.mark.parametrize(
    ("verb", "said"),
    [
        pytest.param("track", "tracked", id="track_empty_ledger_exits_0"),
        pytest.param("map-media", "media mapped", id="map_media_uses_a_transaction"),
    ],
)
def test_a_verb_on_an_empty_ledger_exits_0(tmp_path, monkeypatch, capsys, verb, said):
    monkeypatch.chdir(tmp_path)
    _save_empty(tmp_path)
    assert main([verb]) == 0
    assert said in capsys.readouterr().out.lower()


def test_cmd_track_network_runs_outside_the_lock(tmp_path, monkeypatch):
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
        seen["url"] = url
        return _Resp([])

    monkeypatch.setattr("requests.get", fake_get)
    assert run_cli(cfg, "track") == 0
    assert seen.get("lock_free") is True
    assert (seen.get("url") or "").endswith("/metrics/posts")


def test_learn_pass_fetch_runs_outside_the_lock(tmp_path, monkeypatch):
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

    monkeypatch.setattr("requests.get", fake_get)
    learn_pass(cfg)
    assert seen.get("lock_free") is True


def test_learn_pass_does_not_amplify_by_default(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_QUEUE_GATE": "1"})
    with Ledger.transaction(cfg) as led:
        _analyzed(led, "p1", lift=400.0)
        _analyzed(led, "p2", lift=1.0)
    learn_pass(cfg)
    assert Ledger.load(cfg).sources["src_1"].meta == {"transcribed": True}
    (line,) = [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["stage"] == "learn"]
    assert (line["outcome"], line["winners"]) == ("amplify_skipped", "1")


def test_learn_pass_amplifies_only_with_intent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FANOPS_QUEUE_GATE", "1")
    monkeypatch.delenv("FANOPS_LEARN_AMPLIFY", raising=False)
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        _analyzed(led, "p1", lift=400.0)
    learn_pass(cfg)
    assert "pending_reopen" not in Ledger.load(cfg).sources["src_1"].meta
    monkeypatch.setenv("FANOPS_LEARN_AMPLIFY", "1")
    learn_pass(Config(root=tmp_path))
    parked = Ledger.load(cfg).sources["src_1"].meta.get("pending_reopen") or {}
    assert parked.get("origin") == "amplify"


def test_cmd_map_media_network_runs_outside_the_lock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("META_GRAPH_TOKEN", "tok")
    monkeypatch.setenv("META_IG_USER_ID", "ig1")
    cfg = Config(root=tmp_path)
    Ledger.load(cfg).save()
    seen = {}

    def fake_get(url, **kw):
        seen["lock_free"] = _ledger_lock_is_free(cfg)
        return _Resp({"data": []})

    monkeypatch.setattr("requests.get", fake_get)
    assert main(["map-media"]) == 0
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
