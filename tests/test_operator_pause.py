# tests/test_operator_pause.py — T1.3/MOL-751: the first-class operator brake.
#
# Before this, the only ways to stop the unattended pump were unloading launchd or flipping the AI
# responder to manual — a stop mislabelled as an AI toggle, neither of which is operator-visible or
# restart-surviving. `00_control/paused` is a control FILE: visible on disk, survives restarts, no
# go-live coupling. These tests pin the three things that are easy to regress:
#   1. the marker is honored BEFORE the run lease (so a paused pump never contends for the flock),
#   2. a paused tick STILL heartbeats (a monitor has to tell a paused pump from a dead one).
# `health.pump_state` says "paused" (tests/test_pump_state.py).
from __future__ import annotations

import json

from fanops import cli_run
from fanops.commands.run import _heartbeat
from fanops.config import Config
from fanops.pipeline_run import _paused_path, paused, set_paused
from tests.conftest import run_cli


def _records(cfg, stage: str) -> list[dict]:
    """Every run.log record for `stage`. NB get_logger stringifies EVERY field (log.py `_san`), so a
    log-record value is always str — the same reason the pre-existing shape carries published_in_run="0"."""
    if not cfg.log_path.exists():
        return []
    out = []
    for line in cfg.log_path.read_text().splitlines():
        if line.strip():
            rec = json.loads(line)
            if rec.get("stage") == stage:
                out.append(rec)
    return out


# ── the predicate + its writer ───────────────────────────────────────────────────────────────


def test_set_paused_roundtrip_is_idempotent(tmp_path):
    cfg = Config(root=tmp_path)
    assert paused(cfg) is False  # 00_control does not even exist yet
    set_paused(cfg, True)
    set_paused(cfg, True)  # twice: proves the mkdir + overwrite path
    assert paused(cfg) is True and _paused_path(cfg).exists()
    set_paused(cfg, False)
    set_paused(cfg, False)  # twice: proves missing_ok=True, no exception
    assert paused(cfg) is False and not _paused_path(cfg).exists()


# ── the firewall: honored BEFORE the lease ───────────────────────────────────────────────────


def test_run_pass_returns_early_when_paused(tmp_path):
    # THE firewall. A paused tick must do NO work: not one of its steps, so it does not even take the run flock,
    # and `fanops advance` by hand stays unblocked while paused.
    from fanops.pipeline_run import run_held

    cfg = Config(root=tmp_path)
    set_paused(cfg, True)

    s = cli_run.cmd_run_pass(cfg)

    assert s == {"paused": True, "awaiting": {}, "auth_refused": {}, "undone": {}}
    assert not run_held(cfg)
    assert [r["outcome"] for r in _records(cfg, "run")] == ["paused"]


def test_run_pass_runs_normally_when_not_paused(tmp_path):
    cfg = Config(root=tmp_path)
    s = cli_run.cmd_run_pass(cfg)
    assert not s.get("paused")
    assert "sources" in s


def test_paused_return_keeps_the_blocked_gates_note_quiet(tmp_path):
    # `awaiting: {}` is load-bearing: gates_blocked_note must stay silent on a paused tick, or every
    # pause would emit the LOUD "gates STILL BLOCKED" alarm the operator deliberately caused.
    assert cli_run.gates_blocked_note({"paused": True, "awaiting": {}}) is None


# ── a paused tick still heartbeats ───────────────────────────────────────────────────────────


def test_paused_tick_still_emits_a_loop_heartbeat(tmp_path, capsys):
    # WHY the paused return is a dict and not None: the --loop path only heartbeats on a non-None
    # return. (The keeper's running SHA is the tick record the loop writes before the pass, paused or
    # not — tests/test_run_loop.py.)
    cfg = Config(root=tmp_path)
    _heartbeat(cfg, {"paused": True}, origin="loop")

    hb = json.loads(capsys.readouterr().out.strip())
    assert hb["paused"] is True and hb["code"]  # stdout carries REAL JSON booleans
    rec = _records(cfg, "heartbeat")[-1]
    assert rec["origin"] == "loop" and rec["code"]
    assert rec["paused"] == "True"  # run.log values are strings (get_logger._san)


def test_heartbeat_carries_paused_false_when_running(tmp_path, capsys):
    # UNCONDITIONAL key, unlike `origin`: a monitor telling "paused" from "dead" needs it on EVERY
    # line — present only when true would make absence ambiguous between "not paused" and "old code".
    # NB the run.log value is the STRING "False", which is TRUTHY in Python: asserting `not rec["paused"]`
    # here would pass vacuously and prove nothing, so both surfaces are pinned by exact equality.
    cfg = Config(root=tmp_path)
    _heartbeat(cfg, {"published_in_run": 0}, origin="loop")

    hb = json.loads(capsys.readouterr().out.strip())
    assert "paused" in hb and hb["paused"] is False
    rec = _records(cfg, "heartbeat")[-1]
    assert rec["paused"] == "False"


# ── the operator verbs ───────────────────────────────────────────────────────────────────────


def test_cmd_pause_and_resume_toggle_the_marker(tmp_path, capsys):
    cfg = Config(root=tmp_path)

    assert run_cli(cfg, "pause") == 0
    assert _paused_path(cfg).exists()
    assert run_cli(cfg, "resume") == 0
    assert not _paused_path(cfg).exists()

    # The confirmation goes to run.log and stderr, not stdout.
    assert [r["outcome"] for r in _records(cfg, "pause")] == ["paused", "resumed"]
    assert "paused" not in capsys.readouterr().out


def test_status_reports_paused_state(tmp_path, capsys):
    cfg = Config(root=tmp_path)
    run_cli(cfg, "status")
    assert "paused=false" in capsys.readouterr().out
    set_paused(cfg, True)
    run_cli(cfg, "status")
    assert "paused=true" in capsys.readouterr().out
