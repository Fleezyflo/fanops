# tests/test_gate_observability.py — WS2 (audit x-f2 / xc-3): the awaiting dict carries every gate kind
# (moments, moment_hooks, captions — pipeline.AwaitingCounts) but the operator-facing surfaces hardcoded
# the original moments/captions pair, so a stuck moment_hooks gate was INVISIBLE: no LOUD
# `gates_blocked_note` alert, no `fanops status` count, no run.log breadcrumb — even though the
# convergence check correctly kept spinning. The fix derives every surface from the awaiting dict / the
# single GATE_KINDS tuple, so a future gate can never be silently omitted. (P11/MOL-152: the moment_casting
# gate was torn down with the v9 casting schema, so GATE_KINDS is now the three surviving kinds.)
import fanops.pipeline as pipeline
from fanops.cli_run import gates_blocked_note
from fanops.config import Config
from tests.conftest import run_cli


def test_gate_kinds_is_the_single_source_of_all_three():
    from fanops.responder import _SCHEMA

    assert tuple(_SCHEMA) == pipeline.GATE_KINDS


def test_blocked_note_flags_a_stuck_moment_hooks_gate():
    note = gates_blocked_note({"awaiting": {"moments": 0, "moment_hooks": 3, "captions": 0}})
    assert note is not None and "moment_hooks=3" in note  # the exact silent-stall the finding describes


def test_blocked_note_quiet_when_every_gate_clear():
    assert gates_blocked_note({"awaiting": {"moments": 0, "moment_hooks": 0, "captions": 0}}) is None
    assert gates_blocked_note(None) is None


def test_status_includes_run_idle_and_wait(tmp_path, capsys):
    cfg = Config(root=tmp_path)
    run_cli(cfg, "status")
    out = capsys.readouterr().out
    assert "run=idle" in out


def test_status_surfaces_awaiting_moment_hooks(tmp_path, capsys):
    cfg = Config(root=tmp_path)
    run_cli(cfg, "status")
    out = capsys.readouterr().out
    assert "awaiting_moment_hooks=" in out  # every gate count is on `fanops status`
    assert "awaiting_captions=" in out


def test_status_wait_line_for_pending_gate(tmp_path, capsys):
    from fanops.agentstep import write_request
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", state=SourceState.catalogued))
    led.save()
    write_request(cfg, kind="moments", key="src_1.acct_a", payload={"source_id": "src_1", "duration": 10})
    run_cli(cfg, "status")
    out = capsys.readouterr().out
    assert "wait=" in out
