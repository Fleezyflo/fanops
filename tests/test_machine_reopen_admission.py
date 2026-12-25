"""What the machine asks for by itself (`adjust.amplify`) waits on its video until the operator releases it."""

import json

import pytest

from fanops.adjust import amplify
from fanops.agentstep import pending, request_path
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from fanops.moments import ingest_moments, request_moments
from tests.conftest import run_cli
from tests.fixtures.speech_segments import talk_seg

SAID = talk_seg("they slept on me", start=14, end=18)
ASK = {"guidance": "AMPLIFY: more like that", "origin": "amplify"}


@pytest.fixture
def cfg(tmp_path):
    cfg = Config(tmp_path, env={})
    with Ledger.transaction(cfg) as led:
        video = {"source_path": "/s.mp4", "duration": 30.0, "transcript": [SAID], "meta": {"transcribed": True}}
        led.add_source(Source(id="s1", state=SourceState.moments_decided, **video))
    return cfg


def _asked(cfg):
    path = request_path(cfg, "moments", "s1")
    return json.loads(path.read_text())["guidance"] if path.exists() else None


def test_a_request_of_the_machine_waits(cfg):
    led = request_moments(Ledger.load(cfg), cfg, "s1", **ASK)
    assert _asked(cfg) is None and pending(cfg, kind="moments") == []
    assert led.sources["s1"].state is SourceState.moments_decided
    parked = led.sources["s1"].meta["pending_reopen"]
    assert (parked["origin"], parked["guidance"]) == ("amplify", "AMPLIFY: more like that")
    assert "reopen_parked" in cfg.log_path.read_text()
    led = request_moments(led, cfg, "s1", guidance="second", origin="amplify")  # one at a time: the newest stands
    assert led.sources["s1"].meta["pending_reopen"]["guidance"] == "second"


@pytest.mark.parametrize("ask", [{"guidance": "mine"}, {**ASK, "operator_release": True}], ids=["asked", "released"])
def test_a_request_of_the_operator_is_asked_at_once(cfg, ask):
    led = request_moments(Ledger.load(cfg), cfg, "s1", **ask)
    assert _asked(cfg) == ask["guidance"]
    assert led.sources["s1"].state is SourceState.moments_requested and "pending_reopen" not in led.sources["s1"].meta


def test_a_good_post_asks_for_more_and_makes_nothing(cfg):
    led = Ledger.load(cfg)
    window = {"content_token": "14-21", "start": 14, "end": 21, "reason": "punchline"}
    led.add_moment(Moment(id="m1", parent_id="s1", state=MomentState.clipped, **window))
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.queued))
    sent = {"account": "a", "account_id": "1", "platform": Platform.instagram, "caption": "x"}
    good = {"metrics": {"lift_score": 400.0, "saves": 1}, "public_url": "https://www.instagram.com/p/1/"}
    led.add_post(Post(id="p1", parent_id="c1", state=PostState.analyzed, **sent, **good))
    for _ in range(4):  # it waits as long as nobody presses Release, and waiting uses nothing up
        led = amplify(led, cfg, ["p1"])
        assert led.sources["s1"].meta["pending_reopen"]["origin"] == "amplify"
        assert "amplify_count" not in led.sources["s1"].meta
    assert _asked(cfg) is None
    assert list(ingest_moments(led, cfg, "s1").moments) == ["m1"]


def test_status_counts_what_waits(cfg, capsys):
    assert run_cli(cfg, "status") == 0 and "reopens_parked=0" in capsys.readouterr().out
    with Ledger.transaction(cfg) as led:
        request_moments(led, cfg, "s1", **ASK)
    assert run_cli(cfg, "status") == 0 and "reopens_parked=1" in capsys.readouterr().out
