"""MOL-352: fanops run --loop outer sleep loop over advance()."""

import json
from types import SimpleNamespace

import pytest

from fanops import cli
from fanops.accounts import Accounts
from fanops.cli import main
from fanops.config import Config
from fanops.ledger import Ledger


def _setup_accounts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    monkeypatch.setenv("FANOPS_AUTO_ADOPT", "0")
    from fanops.config import Config

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]})
    )


def test_loop_rejects_sub_minute_interval(tmp_path, monkeypatch, capsys):
    """B11: bad --interval exits 2 like cmd_daemon, never a traceback."""
    _setup_accounts(tmp_path, monkeypatch)
    assert main(["run", "--loop", "--interval", "5x"]) == 2
    assert "interval" in capsys.readouterr().err.lower()


def test_loop_refreshes_snapshots_before_pass(tmp_path, monkeypatch):
    """D3: --loop writes FRESH snapshots before the pass, then after a non-None status."""
    _setup_accounts(tmp_path, monkeypatch)
    order = []
    monkeypatch.setattr("fanops.health.refresh_runtime_snapshots", lambda _cfg: order.append("refresh"))
    monkeypatch.setattr("fanops.cli._cmd_run_pass", lambda _cfg, _base: order.append("pass") or {"ok": True})
    monkeypatch.setattr("fanops.cli._heartbeat", lambda *_a, **_k: None)
    # The tick attests its code SHA first; the real snapshot runs `git rev-parse`, whose subprocess wait
    # calls the process-wide time.sleep this test turns into its loop exit.
    monkeypatch.setattr("fanops.cli._running_code_sha", lambda _cfg: "c0ffee" * 6 + "abcd")
    monkeypatch.setattr("fanops.cli.time.sleep", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        main(["run", "--loop", "--interval", "60s"])
    assert order == ["refresh", "pass", "refresh"]


def test_loop_attests_its_code_before_the_pass(tmp_path, monkeypatch):
    """The keeper judges the pump by the code SHA this process attests (daemon._pump_code). It must be
    readable under this pid before the pass starts: a first pass ran ~30 min on 2026-12-19, and a SHA
    that only lands when the pass completes left the keeper reading the previous process's heartbeat."""
    import os

    from fanops import daemon
    from fanops.config import Config

    _setup_accounts(tmp_path, monkeypatch)
    cfg = Config(root=tmp_path)
    sha = "c0ffee" * 6 + "abcd"
    seen = []
    monkeypatch.setattr("fanops.cli._running_code_sha", lambda _cfg: sha)
    monkeypatch.setattr("fanops.health.refresh_runtime_snapshots", lambda _cfg: None)
    monkeypatch.setattr(
        "fanops.cli._cmd_run_pass", lambda _cfg, _base: seen.append(daemon._pump_code(cfg, os.getpid()))
    )
    monkeypatch.setattr("fanops.cli.time.sleep", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        main(["run", "--loop", "--interval", "60s"])
    assert seen == [sha]


def test_oneshot_without_loop_unchanged(tmp_path, monkeypatch, capsys):
    _setup_accounts(tmp_path, monkeypatch)
    assert main(["run", "--base-time", "2026-06-02T18:00:00Z"]) == 0
    out = capsys.readouterr().out
    assert '"heartbeat"' in out


@pytest.mark.parametrize(("exc", "absorbed"), [(OSError("disk full"), True), (AttributeError("a bug"), False)])
def test_an_unexpected_error_leaves_its_site_and_stops_at_the_tick(tmp_path, monkeypatch, capsys, exc, absorbed):
    """`pipeline._publish_safe` absorbs what a publish pass raises. Anything else is a bug: it leaves the site, ends the
    pass at `cli._tick`, and the loop lives on to the next tick."""
    _setup_accounts(tmp_path, monkeypatch)
    cfg = Config(root=tmp_path)

    def boom(*_a, **_k):
        raise exc

    monkeypatch.setattr("fanops.pipeline.publish_due", boom)
    status = cli._tick(cfg, "2026-01-01T00:00:00Z")
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    halted = [r["err"] for r in rows if (r["stage"], r["outcome"]) == ("run", "halted")]
    assert ("publish", "error") in {(r["stage"], r["outcome"]) for r in rows} if absorbed else halted
    assert (status is not None, halted) == ((True, []) if absorbed else (False, ["AttributeError: a bug"]))
    assert ("run halted: AttributeError: a bug" in capsys.readouterr().err) is not absorbed


def test_one_clip_failing_to_crosspost_does_not_stop_the_rest(tmp_path, monkeypatch):
    from fanops import crosspost

    cfg = Config(root=tmp_path)
    done = []

    def mint(_led, _cfg, clip, _surfaces, **_kw):
        if clip.id == "bad":
            raise KeyError("lineage")
        done.append(clip.id)

    monkeypatch.setattr(crosspost, "_seed_clips", lambda _led: [SimpleNamespace(id=i) for i in ("a", "bad", "b")])
    monkeypatch.setattr(crosspost, "_crosspost_clip", mint)
    crosspost.crosspost_clips(Ledger(cfg), cfg, Accounts(cfg), base_time="2026-01-01T00:00:00Z")
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    assert done == ["a", "b"]
    assert [(r["unit_id"], r["level"], r["err"]) for r in rows] == [("bad", "error", "KeyError: 'lineage'")]
