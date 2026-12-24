# tests/test_casting_affinity_gate.py — MOL-152 (P11): the v9 casting teardown.
# The LLM casting stage + durable AccountSelection gate are gone; the crosspost gate is a SINGLE-OWNER
# Moment.affinities predicate that KEEPS the missing-selection DENY branch (no silent fan-to-all regression).
import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from fanops.config import Config
from fanops.crosspost import affinity_admits

_SRC = Path(__file__).resolve().parent.parent / "src" / "fanops"


def _mom(affinities=None):
    return SimpleNamespace(id="m0", parent_id="src_1", affinities=list(affinities or []))


# ---- Step 1: the single-owner gate WITH the DENY branch (the RF1/MOM-2 guard carried forward) ----
@pytest.mark.parametrize(
    ("account", "admitted"),
    [
        # THE regression guard: a moment attributed to @a (non-empty affinities) DENIES @b — never a silent fan-
        # to-all.
        pytest.param("b", False, id="denies_unattributed_account_on_attributed_source"),
        pytest.param("a", True, id="admits_owner"),
    ],
)
def test_the_casting_gate_admits_only_the_owner(tmp_path, account, admitted):
    cfg = Config(root=tmp_path)
    assert affinity_admits(cfg, _mom(affinities=["a"]), account) is admitted


def test_gate_fans_persona_blind_empty(tmp_path):
    # affinities==[] is a persona-blind (unattributed) moment -> legitimately fans to all.
    cfg = Config(root=tmp_path)
    assert affinity_admits(cfg, _mom(affinities=[]), "z") is True


def test_gate_denies_missing_moment(tmp_path):
    # moment is None -> DENY (scrutiny), NEVER the old admit-all that affinity_admits used to do.
    cfg = Config(root=tmp_path)
    assert affinity_admits(cfg, None, "a") is False


def test_gate_off_firewall_admits_all(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_ACCOUNT_CASTING": "0"})
    assert affinity_admits(cfg, _mom(affinities=["a"]), "b") is True  # A2 firewall: OFF ignores affinities


# ---- Step 2: the casting stage + moment_casting responder gate are gone ----
def test_casting_stage_gone():
    import fanops.pipeline as pipeline
    import fanops.responder as responder

    assert not hasattr(pipeline, "_stage_casting")
    assert "moment_casting" not in responder._SCHEMA
    assert "moment_casting" not in responder._PROMPT
    assert "moment_casting" not in responder._VISION_GATES
    assert "moment_casting" not in pipeline.GATE_KINDS
    assert "moment_casting" not in getattr(pipeline.AwaitingCounts, "__annotations__", {})


# ---- Step 5: casting_bias is fully removed ----
def test_casting_bias_removed(tmp_path):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("fanops.casting_bias")
    cfg = Config(root=tmp_path)
    assert not hasattr(cfg, "casting_bias")
    import fanops.models as m

    assert "MomentCastingRequest" not in dir(m) and "MomentCastingDecision" not in dir(m)


# ---- Closed-loop tail unaffected: reconcile + post read ZERO casting/AccountSelection/affinities ----
def test_reconcile_tail_unaffected():
    from fanops.post.run import publish_due
    from fanops.reconcile import reconcile_due

    forbidden = (
        "account_selection",
        "AccountSelection",
        "scoped_caption",
        "affinities",
        "request_moment_casting",
        "ingest_moment_casting",
    )
    for rel in ("reconcile.py", "post/run.py"):
        text = (_SRC / rel).read_text()
        for tok in forbidden:
            assert tok not in text, f"{rel} unexpectedly references {tok}"
    assert callable(publish_due) and callable(reconcile_due)  # importable -> the publish tail is intact
