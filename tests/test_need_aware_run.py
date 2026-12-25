"""Smart, need-aware driving (council: Path B). The pipeline is ALREADY need-aware for claude —
`answer_pending` only spawns `claude` for genuinely pending gates. This pins two things that make that
truth LEGIBLE (the operator's real "haphazard" complaint) and idle cheap:
  1. pipeline.pending_gate_count reuses the SAME awaiting predicate the run loop uses (GATE_KINDS +
     agentstep.pending) — no drift, so "is there AI work?" can't lie.
  2. the Home daemon banner surfaces AI on/off + the pending-gate count."""

from __future__ import annotations

from fanops import pipeline
from fanops.agentstep import write_request
from fanops.config import Config
from fanops.responder import KINDS


def test_every_kind_that_is_answered_is_counted():
    assert pipeline.GATE_KINDS == tuple(KINDS) == tuple(pipeline.AwaitingCounts.__annotations__)


def test_pending_gate_count_zero_on_empty(tmp_path):
    assert pipeline.pending_gate_count(Config(root=tmp_path)) == 0


def test_pending_gate_count_reuses_real_predicate(tmp_path):
    cfg = Config(root=tmp_path)
    write_request(cfg, kind="moments", key="k1", payload={"source_id": "s1"})
    write_request(cfg, kind="moments", key="k2", payload={"source_id": "s2"})
    assert pipeline.pending_gate_count(cfg) == 2


def test_the_pump_banner_counts_the_open_questions(tmp_path):
    from fanops.studio import views

    cfg = Config(root=tmp_path)
    for i in range(3):
        write_request(cfg, kind="moments", key=f"k{i}", payload={"source_id": f"s{i}"})
    assert views.pump_banner(cfg)["questions"] == 3
