# tests/test_run_lease_integration.py
"""Acceptance: concurrent drivers refuse cleanly; inner advance never re-acquires."""

import fcntl
import json
import os

import pytest
from claude_fakes import Claude
from fakes import FakeHost

from fanops.agentstep import write_request
from fanops.cli import main
from fanops.config import Config


@pytest.mark.parametrize(
    "verb",
    [
        pytest.param("run", id="run_gets_run_busy_error"),
        # M23: cmd_respond must acquire run_lease like a pass that makes clips — refuse when another driver holds it.
        pytest.param("respond", id="respond_gets_run_busy_error"),
    ],
)
def test_a_held_run_lease_refuses_another_driver(tmp_path, monkeypatch, capsys, verb):
    cfg = Config(root=tmp_path)
    monkeypatch.chdir(tmp_path)
    lp = cfg.control / ".run.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    holder_fd = os.open(str(lp), os.O_CREAT | os.O_RDWR)
    fcntl.flock(holder_fd, fcntl.LOCK_EX)
    try:
        rc = main([verb])
        assert rc == 1
        assert "run busy" in capsys.readouterr().err
    finally:
        fcntl.flock(holder_fd, fcntl.LOCK_UN)
        os.close(holder_fd)


def _write_run_accounts(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        '{"accounts": [{"handle": "@x", "account_id": "1", "platforms": ["instagram"], "status": "active"}]}'
    )


def test_run_prepare_completes_while_holding_lease(tmp_path, monkeypatch):
    """Idle ledger: real respond→advance under the lease; no deadlock, no fanops.pipeline.advance patch."""
    monkeypatch.chdir(tmp_path)
    from fanops.studio import actions_run

    cfg = Config(root=tmp_path)
    _write_run_accounts(cfg)
    res = actions_run.run_prepare(cfg)
    assert res.ok is True
    assert (res.detail or {}).get("errors", 0) == 0


def test_run_prepare_keeps_looping_while_moment_hooks_pending(tmp_path, monkeypatch):
    """D1: moments=0 captions=0 hooks>0 must NOT converge."""
    monkeypatch.chdir(tmp_path)
    from fanops.studio import actions_run

    cfg = Config(root=tmp_path)
    _write_run_accounts(cfg)
    n = {"advance": 0}
    left = {"errors": 0, "auth_refused": {}, "undone": {}}

    def fake_advance(_cfg, _refused):
        n["advance"] += 1
        if n["advance"] == 1:
            return {"awaiting": {"moments": 0, "moment_hooks": 2, "captions": 0}, **left}
        return {"awaiting": {"moments": 0, "moment_hooks": 0, "captions": 0}, **left}

    # run_prepare does `from fanops.pipeline import advance` at call time.
    monkeypatch.setattr("fanops.pipeline.advance", fake_advance)
    monkeypatch.setattr(
        "fanops.responder.get_responder",
        lambda _cfg: type("R", (), {"answer_pending": staticmethod(lambda *_a, **_k: 0)})(),
    )
    res = actions_run.run_prepare(cfg, confirmed=True)
    assert res.ok is True
    assert n["advance"] == 2


def test_run_prepare_competing_flock_is_busy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from fanops.studio import actions_run

    cfg = Config(root=tmp_path)
    _write_run_accounts(cfg)
    lp = cfg.control / ".run.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    holder_fd = os.open(str(lp), os.O_CREAT | os.O_RDWR)
    fcntl.flock(holder_fd, fcntl.LOCK_EX)
    try:
        res = actions_run.run_prepare(cfg)
        assert res.ok is False
        assert "busy" in (res.error or "").lower()
    finally:
        fcntl.flock(holder_fd, fcntl.LOCK_UN)
        os.close(holder_fd)


def test_run_prepare_errors_are_not_ok(tmp_path, monkeypatch):
    """errors>0 must not report ok=True — a source in error is not a green prepare."""
    monkeypatch.chdir(tmp_path)
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.studio import actions_run

    cfg = Config(root=tmp_path)
    _write_run_accounts(cfg)
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="src_1",
            source_path=str(tmp_path / "a.mp4"),
            state=SourceState.error,
            error_reason="toolchain missing: ffmpeg",
        )
    )
    led.save()
    res = actions_run.run_prepare(cfg)
    assert (res.detail or {}).get("errors", 0) > 0
    assert res.ok is False


def test_run_prepare_stops_at_a_round_that_failed(tmp_path):
    """A question is still open, but another round would fail the same way."""
    from fanops.studio import actions_run

    cfg = Config(tmp_path, env={}, host=FakeHost(run={"claude": Claude("not an answer")}))
    _write_run_accounts(cfg)
    write_request(cfg, kind="moments", key="src_1", payload={"source_id": "src_1", "duration": 9.0})
    cfg.inbox.parent.mkdir(parents=True, exist_ok=True)
    cfg.inbox.write_text("a file where the folder of new videos should be")
    res = actions_run.run_prepare(cfg)
    assert res.ok is False and res.error.startswith("prepare failed: make: FileExistsError: ")
    lines = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    assert [r["unit_id"] for r in lines if (r["stage"], r["outcome"]) == ("step", "failed")] == ["make"]
