# src/fanops/responder_policy.py
"""Gate-termination policy for LlmResponder escalation ceiling (MOL-235 / Wave 7)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from fanops.agentstep import discard_gates_for, latest_request_id, write_response
from fanops.config import Config
from fanops.errors import LEDGER_ERRORS
from fanops.escalation import ATTEMPT_CEILING as _GATE_DETERMINISTIC_MAX
from fanops.gate_keys import gate_source_id as _gate_source_id
from fanops.log import get_logger
from fanops.models import SourceState


class _GateResponse(Protocol):
    def model_dump_json(self, *, indent: int = ...) -> str: ...


def failopen_clean_degraded_reason(kind: str, reason: str) -> str:
    """Wave 7: enrichment-gate ceiling stamps a visible fail-open degraded_reason."""
    return f"agent gate {kind} fail-open clean: {reason}"[:200]


def terminate_enrichment_gate_failopen(
    cfg: Config,
    kind: str,
    key: str,
    reason: str,
    *,
    empty_response_factory: Callable[[str], _GateResponse],
    mark_degraded: Callable[[Config, str, str, str], None],
    screen_model_text: Callable[[object], object],
    log: Callable[..., None],
) -> None:
    """Enrichment gates (moment_hooks, captions) synthesize a clean fail-open response at ceiling."""
    rid = latest_request_id(cfg, kind, key)
    if rid is None:
        return
    mark_degraded(cfg, kind, key, failopen_clean_degraded_reason(kind, reason))
    obj = screen_model_text(empty_response_factory(rid))
    write_response(cfg, kind, key, obj.model_dump_json(indent=2))
    log("responder", f"{kind}:{key}", "gate_failopen_clean")


def terminate_moments_gate_failclosed(cfg: Config, kind: str, key: str, reason: str) -> None:
    """Moments gate ceiling -> SourceState.error (fail-closed). On the flip, discard EVERY moments gate of
    that source (one per targeted account): a sibling left pending would keep calling the LLM for an errored
    source, its attempt counter reset at each ceiling. Its moment_hooks and captions gates stay: they belong
    to moments already picked."""
    from fanops.ledger import Ledger

    flipped = None
    try:
        with Ledger.transaction(cfg) as led:
            sid = _gate_source_id(led, kind, key)
            if sid and (src := led.sources.get(sid)) is not None and src.state != SourceState.error:
                led.set_source_state(
                    sid,
                    SourceState.error,
                    error_reason=(
                        f"agent gate {kind} failed (deterministic ceiling "
                        f"{_GATE_DETERMINISTIC_MAX}/{_GATE_DETERMINISTIC_MAX}): {reason}"[:200]
                    ),
                )
                flipped = sid
    except LEDGER_ERRORS as exc:  # the gate stays pending, so the next tick comes back to it
        err = f"{type(exc).__name__}: {exc}"
        get_logger(cfg)("responder", f"{kind}:{key}", "terminate_not_saved", level="warning", err=err[:160])
    if flipped:
        discard_gates_for(cfg, "moments", flipped)  # H07: no moments gate of the flipped source lingers pending
