"""How far the videos are and what they wait for, as Home, Make, the Library and `fanops status` say it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from fanops.agentstep import (
    ATTEMPT_CEILING,
    attempts,
    discard_gate,
    gate_source_id,
    latest_request_id,
    pending,
    request_path,
)
from fanops.artifacts import stage_files
from fanops.config import Config
from fanops.errors import reason
from fanops.ledger import Ledger
from fanops.log import state
from fanops.models import WORK_REMAINING_CLIP, Source, SourceErrorKind, SourceState
from fanops.responder import KINDS
from fanops.timeutil import parse_iso

_RECOVERABLE = (SourceState.error, SourceState.moments_empty)


def _gate_is_corrupt(cfg: Config, kind: str, key: str) -> bool:
    p = request_path(cfg, kind, key)
    return p.exists() and latest_request_id(cfg, kind, key) is None


Question = tuple[float | None, str, str]  # when it was asked, in epoch seconds, if its file says so; its kind; its key


def wait_for_gate(cfg: Config, *, kind: str, key: str) -> str:
    """A question as one line: `wait=<kind>:<key> (attempt n/3)`, or `wait=error:<kind>:<key>` when it was given up."""
    if _gate_is_corrupt(cfg, kind, key):
        return f"wait=error:{kind}:{key}"
    return f"wait={kind}:{key} (attempt {attempts(cfg, kind, key)}/{ATTEMPT_CEILING})"


def _gate_opened_epoch(cfg: Config, req: Path) -> float | None:
    """When a question was first asked. The file's own time would be that of its last writing."""
    try:
        opened = json.loads(req.read_text()).get("opened_at")
        return parse_iso(opened).timestamp() if opened else None
    except (OSError, ValueError, TypeError, AttributeError) as e:  # `state`: the Studio asks every few seconds
        state(cfg, "gates", req.name, "unreadable", level="warning", field="opened_at", err=reason(e))
        return None


def pending_gates(cfg: Config) -> list[Question]:
    """Every open question, the oldest first. One that does not say when it was asked comes before all others."""
    out: list[Question] = []
    for kind in KINDS:
        for key in pending(cfg, kind=kind):
            req = request_path(cfg, kind, key)
            out.append((_gate_opened_epoch(cfg, req), kind, key))
    out.sort(key=lambda t: (t[0] is not None, t[0] if t[0] is not None else 0.0, t[1], t[2]))
    return out


@dataclass(frozen=True)
class PendingIndex:
    """The open questions (`pending_gates`), and the same by their video. A page reads the folder once for all videos. A
    question that belongs to none stands only in `ordered`."""

    ordered: list[Question]
    by_source: dict[str, list[Question]]

    @classmethod
    def build(cls, cfg: Config, led: Ledger) -> PendingIndex:
        ordered = pending_gates(cfg)
        by_source: dict[str, list[Question]] = {}
        for opened, kind, key in ordered:
            sid = gate_source_id(led, kind, key)
            if sid is not None:
                by_source.setdefault(sid, []).append((opened, kind, key))
        return cls(ordered=ordered, by_source=by_source)


def top_wait_line(cfg: Config, gates: list[Question]) -> str | None:
    """The oldest of the open questions (`pending_gates`) as a wait= line, or None when there is none."""
    if not gates:
        return None
    _, kind, key = gates[0]
    return wait_for_gate(cfg, kind=kind, key=key)


def _source_has_pending_gate(led: Ledger, source_id: str, idx: PendingIndex) -> bool:
    return source_id in idx.by_source


def _source_has_open_clip(led: Ledger, source_id: str) -> bool:
    """Whether a clip of the video still has a step before it (`WORK_REMAINING_CLIP`). One that is out of use has none."""
    for c in led.clips.values():
        if c.state not in WORK_REMAINING_CLIP:
            continue
        mom = led.moments.get(c.parent_id)
        if mom is not None and mom.parent_id == source_id and not led.is_suppressed(c):
            return True
    return False


def visible_source_ids(led: Ledger, cfg: Config) -> list[str]:
    """The videos that still have something before them."""
    idx = PendingIndex.build(cfg, led)
    out: list[str] = []
    for sid, s in sorted(led.sources.items()):
        if s.state is SourceState.retired:
            continue
        if s.state is SourceState.moments_decided and not (
            _source_has_pending_gate(led, sid, idx) or _source_has_open_clip(led, sid)
        ):
            continue
        out.append(sid)
    return out


def source_wait_line(cfg: Config, led: Ledger, source_id: str, idx: PendingIndex | None = None) -> str | None:
    """The oldest open question of this video as one line, or None."""
    owned = (idx or PendingIndex.build(cfg, led)).by_source.get(source_id)
    if not owned:
        return None
    _, kind, key = owned[0]
    return wait_for_gate(cfg, kind=kind, key=key)


@dataclass(frozen=True)
class SourceBacklogRow:
    id: str
    state: str
    bucket: str  # actionable, blocked_on_gates, recoverable, inventory or held
    wait_line: str | None
    block_reason: str | None
    artifacts: str | None = None


@dataclass(frozen=True)
class SourceBacklog:
    actionable: int
    blocked_on_gates: int
    recoverable: int
    inventory: int
    held: int
    rows: list[SourceBacklogRow]


def _source_bucket(led: Ledger, source_id: str, s: Source, idx: PendingIndex) -> str:
    """What is to be done with a video."""
    if s.state is SourceState.pending:
        return "held"
    if s.state is SourceState.retired:
        return "inventory"
    if s.state in _RECOVERABLE:
        return "recoverable"
    if s.state is SourceState.moments_decided and not (
        _source_has_pending_gate(led, source_id, idx) or _source_has_open_clip(led, source_id)
    ):
        return "inventory"
    if _source_has_pending_gate(led, source_id, idx):
        return "blocked_on_gates"
    return "actionable"


def source_backlog(led: Ledger, cfg: Config, idx: PendingIndex | None = None) -> SourceBacklog:
    """The videos by what is to be done with them. Whoever counts videos counts these."""
    if idx is None:
        idx = PendingIndex.build(cfg, led)
    rows: list[SourceBacklogRow] = []
    counts = {"actionable": 0, "blocked_on_gates": 0, "recoverable": 0, "inventory": 0, "held": 0}
    for sid, s in sorted(led.sources.items()):
        bucket = _source_bucket(led, sid, s, idx)
        counts[bucket] += 1
        wl = source_wait_line(cfg, led, sid, idx)
        br = s.error_reason if s.state in _RECOVERABLE else None
        if bucket == "blocked_on_gates" and wl and wl.startswith("wait=error:"):
            br = wl.split("wait=error:", 1)[-1]
        art = "+".join(stage_files(cfg, s)) or None if bucket == "recoverable" else None
        rows.append(
            SourceBacklogRow(id=sid, state=s.state.value, bucket=bucket, wait_line=wl, block_reason=br, artifacts=art)
        )
    return SourceBacklog(
        actionable=counts["actionable"],
        blocked_on_gates=counts["blocked_on_gates"],
        recoverable=counts["recoverable"],
        inventory=counts["inventory"],
        held=counts["held"],
        rows=rows,
    )


def heal_corrupt_gates(led: Ledger, cfg: Config) -> None:
    """A question whose file is torn (the process died while it wrote it) can neither be answered nor given up. It goes, and
    its video stops: Try again in the Library asks anew."""
    for kind in KINDS:
        for key in pending(cfg, kind=kind):
            if not _gate_is_corrupt(cfg, kind, key):
                continue
            discard_gate(cfg, kind, key)
            sid = gate_source_id(led, kind, key)
            if sid in led.sources and led.sources[sid].state is not SourceState.error:
                led.stop_source(cfg, sid, SourceErrorKind.bad_file, f"corrupt gate request: {kind}/{key}")


def awaiting_moment_count(led: Ledger) -> int:
    """How many moments wait in Review: what Home and `fanops status` name, and the length of Review's own list. A moment
    goes to several accounts, so its posts would count it several times."""
    return led.attention_counts()["moments"]
