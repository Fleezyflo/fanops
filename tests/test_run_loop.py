"""`fanops run --loop`: one pass after the other, whatever happens in one."""

import json
import os

import pytest

from fanops import crosspost
from fanops.accounts import Accounts
from fanops.commands.run import _tick
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Source, SourceState
from tests.conftest import on_zernio, run_cli
from tests.fakes import FakeHost

_SHA = "c0ffee" * 6 + "abcd"


def _setup_accounts(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_AUTO_ADOPT": "0"})
    on_zernio(cfg, "x/instagram", account_id="1")
    return cfg


def test_loop_rejects_sub_minute_interval(tmp_path, capsys):
    """As `fanops daemon install` does, and never with a traceback."""
    cfg = _setup_accounts(tmp_path)
    assert run_cli(cfg, "run", "--loop", "--interval", "5x") == 2
    assert "interval" in capsys.readouterr().err.lower()


def _one_turn(cfg) -> list[dict]:
    """The log of the loop's first turn, up to its pause."""

    def stop(_seconds):
        raise RuntimeError("stop")

    cfg.host = FakeHost(run={"git": _SHA})
    cfg.host.sleep = stop
    with pytest.raises(RuntimeError, match="stop"):
        run_cli(cfg, "run", "--loop", "--interval", "60s")
    return [json.loads(line) for line in cfg.log_path.read_text().splitlines()]


def test_loop_refreshes_snapshots_before_and_after_the_pass(tmp_path):
    """D3: --loop writes FRESH snapshots before the pass, then after it."""
    cfg = _setup_accounts(tmp_path)
    done = [r["unit_id"] for r in _one_turn(cfg) if r["stage"] == "step"]
    assert done[:2] == ["keeper", "snapshots_before"] and done[-2:] == ["pass", "snapshots_after"]
    assert cfg.deps_health_path.exists()


def test_the_loop_prints_nothing(tmp_path, capsys):
    """launchd throws its output away. What a pass did is in run.log."""
    assert "heartbeat" in [r["stage"] for r in _one_turn(_setup_accounts(tmp_path))]
    assert capsys.readouterr().out == ""


def test_loop_attests_its_code_before_the_pass(tmp_path):
    """The keeper judges the pump by the code SHA this process attests (daemon.pump_lines). It must be
    readable under this pid before the pass starts: a first pass ran ~30 min on 2026-12-19, and a SHA
    that only lands when the pass completes left the keeper reading the previous process's heartbeat."""
    rows = _one_turn(_setup_accounts(tmp_path))
    stages = [r["stage"] for r in rows]
    tick = rows[stages.index("run")]
    assert (tick["outcome"], tick["pid"], tick["code"]) == ("tick", str(os.getpid()), _SHA)
    assert stages.index("run") < stages.index("step")


@pytest.mark.parametrize("exc", [OSError("disk full"), AttributeError("a bug")])
def test_an_unexpected_error_leaves_its_site_and_stops_at_its_step(tmp_path, capsys, exc):
    """Neither the rest of the pass nor the loop ends with it."""
    cfg = _setup_accounts(tmp_path)
    cfg.inbox.mkdir(parents=True)
    (cfg.inbox / "v.mp4").write_bytes(b"V")

    def boom(*_a, **_k):
        raise exc

    cfg.host = FakeHost(run={"lsof": boom})
    _tick(cfg)
    rows = [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["stage"] == "step"]
    (failed,) = [r for r in rows if r["unit_id"] == "make"]
    assert failed["outcome"] == "failed"
    assert failed["err"] == f"{type(exc).__name__}: {exc}" and failed["at"].endswith("boom")
    assert rows[-1]["unit_id"] == "snapshots_after"
    assert failed["err"] in capsys.readouterr().err


def test_one_clip_failing_to_crosspost_does_not_stop_the_rest(tmp_path):
    cfg = _setup_accounts(tmp_path)
    led = Ledger(cfg)
    led.add_source(Source(id="s", source_path="/s.mp4", state=SourceState.moments_decided))
    for cid, caption in (("a", {"caption": "said"}), ("bad", {"caption": "said"}), ("b", {"caption": "said"})):
        led.add_moment(Moment(id=f"m_{cid}", parent_id="s", start=0, end=7, reason="r", state=MomentState.clipped))
        captions = {"x/instagram": caption}
        led.add_clip(
            Clip(id=cid, parent_id=f"m_{cid}", path="/c.mp4", state=ClipState.captioned, meta_captions=captions)
        )
    del led.clips["bad"].meta_captions["x/instagram"]["caption"]
    crosspost.crosspost_clips(led, cfg, Accounts.load(cfg))
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    assert {p.parent_id for p in led.posts.values()} == {"a", "b"}
    assert [(r["unit_id"], r["err"]) for r in rows if r["level"] == "error"] == [("bad", "KeyError: 'caption'")]
