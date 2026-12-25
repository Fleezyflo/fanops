"""MOL-352: fanops run --loop outer sleep loop over advance()."""

import json
from types import SimpleNamespace

import pytest

from fanops import cli, cli_run
from fanops.accounts import Accounts
from fanops.config import Config
from fanops.ledger import Ledger
from tests.conftest import on_zernio, run_cli


def _setup_accounts(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_AUTO_ADOPT": "0"})
    on_zernio(cfg, "x/instagram", account_id="1")
    return cfg


def test_loop_rejects_sub_minute_interval(tmp_path, monkeypatch, capsys):
    """B11: bad --interval exits 2 like cmd_daemon, never a traceback."""
    cfg = _setup_accounts(tmp_path)
    assert run_cli(cfg, "run", "--loop", "--interval", "5x") == 2
    assert "interval" in capsys.readouterr().err.lower()


def test_loop_refreshes_snapshots_before_pass(tmp_path, monkeypatch):
    """D3: --loop writes FRESH snapshots before the pass, then after it."""
    cfg = _setup_accounts(tmp_path)
    order = []
    monkeypatch.setattr("fanops.health.refresh_runtime_snapshots", lambda _cfg: order.append("refresh"))
    whole = {"awaiting": {}, "auth_refused": {}, "undone": {}}
    monkeypatch.setattr(cli_run, "cmd_run_pass", lambda _cfg: order.append("pass") or whole)
    # The tick attests its code SHA first; the real snapshot runs `git rev-parse`, whose subprocess wait
    # calls the process-wide time.sleep this test turns into its loop exit.
    monkeypatch.setattr(cli_run, "running_code_sha", lambda _cfg: "c0ffee" * 6 + "abcd")
    monkeypatch.setattr("fanops.cli.time.sleep", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        run_cli(cfg, "run", "--loop", "--interval", "60s")
    assert order == ["refresh", "pass", "refresh"]


def test_loop_attests_its_code_before_the_pass(tmp_path, monkeypatch):
    """The keeper judges the pump by the code SHA this process attests (daemon._pump_code). It must be
    readable under this pid before the pass starts: a first pass ran ~30 min on 2026-12-19, and a SHA
    that only lands when the pass completes left the keeper reading the previous process's heartbeat."""
    import os

    from fanops import daemon

    cfg = _setup_accounts(tmp_path)
    sha = "c0ffee" * 6 + "abcd"
    seen = []
    monkeypatch.setattr(cli_run, "running_code_sha", lambda _cfg: sha)
    monkeypatch.setattr("fanops.health.refresh_runtime_snapshots", lambda _cfg: None)
    monkeypatch.setattr(cli_run, "cmd_run_pass", lambda _cfg: seen.append(daemon._pump_code(cfg, os.getpid())))
    monkeypatch.setattr("fanops.cli.time.sleep", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        run_cli(cfg, "run", "--loop", "--interval", "60s")
    assert seen == [sha]


def test_oneshot_without_loop_unchanged(tmp_path, monkeypatch, capsys):
    cfg = _setup_accounts(tmp_path)
    assert run_cli(cfg, "run") == 0
    out = capsys.readouterr().out
    assert '"heartbeat"' in out


@pytest.mark.parametrize("exc", [OSError("disk full"), AttributeError("a bug")])
def test_an_unexpected_error_leaves_its_site_and_stops_at_its_step(tmp_path, monkeypatch, capsys, exc):
    """Neither the rest of the pass nor the loop ends with it."""
    cfg = _setup_accounts(tmp_path)

    def boom(*_a, **_k):
        raise exc

    monkeypatch.setattr("fanops.pipeline.publish_due", boom)
    cli._tick(cfg)
    rows = [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["stage"] == "step"]
    (failed,) = [r for r in rows if r["outcome"] != "ok"]
    assert (failed["unit_id"], failed["outcome"]) == ("publish", "failed")
    assert failed["err"] == f"{type(exc).__name__}: {exc}" and failed["at"].endswith("boom")
    assert rows[-1]["unit_id"] == "snapshots_after"
    assert failed["err"] in capsys.readouterr().err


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
    crosspost.crosspost_clips(Ledger(cfg), cfg, Accounts(cfg))
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    assert done == ["a", "b"]
    assert [(r["unit_id"], r["level"], r["err"]) for r in rows] == [("bad", "error", "KeyError: 'lineage'")]
