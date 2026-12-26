"""Library pipeline-map read-models (UI-only): compact list strip + per-source detail map.
Composes artifacts, pipeline_status, agentstep, and lineage primitives — no pipeline writers."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict

from fanops.agentstep import gate_source_id, pending
from fanops.artifacts import stage_files, transcript_sidecar_path, written_at
from fanops.config import Config
from fanops.controlio import read_json
from fanops.errors import ControlFileError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import MomentState, PostState, Segment, Source, SourceState, Transcript
from fanops.pipeline_status import source_backlog
from fanops.responder import KINDS
from fanops.speech_trust import trust_tier
from fanops.studio.views import led_for_request
from fanops.studio.views_common import Lineage, lineage_maps
from fanops.studio.views_run import Asset, Backlog, asset_catalog

_log = logging.getLogger("fanops.studio.views_library")
_TRANSCRIPT_PAGE = 200
_STATE_RANK = {
    SourceState.catalogued: 0,
    SourceState.transcribed: 1,
    SourceState.signalled: 2,
    SourceState.moments_requested: 3,
    SourceState.picks_decided: 4,
    SourceState.moments_decided: 5,
    SourceState.moments_empty: 5,
    SourceState.error: -1,
    SourceState.retired: 99,
}

STAGES = (
    {"key": "catalogue", "label": "Catalogue"},
    {"key": "transcribe", "label": "Transcribe"},
    {"key": "signals", "label": "Signals"},
    {"key": "framing", "label": "Framing"},
    {"key": "keyframes", "label": "Keyframes"},
    {"key": "moments", "label": "Moments"},
    {"key": "hooks", "label": "Hooks"},
    {"key": "clip", "label": "Clip"},
    {"key": "captions", "label": "Captions"},
    {"key": "crosspost", "label": "Crosspost"},
    {"key": "published", "label": "Published"},
)


def _gates_for_source(led: Ledger, source_id: str, *, pend: dict[str, set[str]]) -> dict[str, list[str]]:
    """The open questions about one video, by kind."""
    return {kind: sorted(k for k in keys if gate_source_id(led, kind, k) == source_id) for kind, keys in pend.items()}


@dataclass
class TranscriptPage:
    segments: list[Segment]
    offset: int
    total: int
    next_offset: int | None
    source: str  # "sidecar" | "ledger" | "none"
    word_count: int


class Stats(TypedDict):
    moments: int
    clips: int
    posts: int
    published: int
    picked: int
    decided: int


class StageCell(TypedDict):
    key: str
    label: str
    status: str
    at: NotRequired[str]  # when the step's file was written


class Listed(Asset):
    stage_strip: list[StageCell]


class Library(TypedDict):
    sources: list[Listed]
    backlog: Backlog
    run_active: bool


class Keyframe(TypedDict):
    name: str
    whash: str
    url: str


class SourceDetail(TypedDict):
    source_id: str
    name: str
    state: str
    stats: Stats
    model: str | None
    vocals: bool | None
    stage_strip: list[StageCell]
    transcript: TranscriptPage
    keyframes: list[Keyframe]
    media_url: str | None
    wait_line: str | None
    artifacts: str | None


def _source_stats(source_id: str, made: Lineage) -> Stats:
    moments = made.moments.get(source_id, [])
    clips = [c for m in moments for c in made.clips.get(m.id, [])]
    posts = [p for c in clips for p in made.posts.get(c.id, [])]
    return {
        "moments": len(moments),
        "clips": len(clips),
        "posts": len(posts),
        "published": sum(1 for p in posts if p.state in (PostState.published, PostState.analyzed)),
        "picked": sum(1 for m in moments if m.state == MomentState.picked),
        "decided": sum(1 for m in moments if m.state == MomentState.decided),
    }


def _stage_status(
    src: Source,
    *,
    disk: dict[str, Path],
    gates: dict[str, list[str]],
    stats: Stats,
    include_at: bool = False,
) -> list[StageCell]:
    """Build the 11-cell strip from the ledger and the steps' files; the detail page also says when a file was written."""
    if src.state is SourceState.retired:
        return [{"key": s["key"], "label": s["label"], "status": "inert"} for s in STAGES]
    at = written_at(disk) if include_at else {}
    st = src.state
    rank = _STATE_RANK.get(st, 0)
    err = st is SourceState.error

    def _cell(key: str, label: str, status: str, *, at_key: str | None = None) -> StageCell:
        row: StageCell = {"key": key, "label": label, "status": status}
        if include_at and at_key and at_key in at:
            row["at"] = at[at_key]
        return row

    transcribed = bool(src.meta.get("transcribed")) or disk.get("transcribe") or rank >= 1
    signalled = rank >= 2 or disk.get("signals")
    framed = disk.get("framing")
    keyed = disk.get("keyframes")
    has_clips = stats["clips"] > 0
    has_posts = stats["posts"] > 0
    has_pub = stats["published"] > 0
    return [
        _cell("catalogue", "Catalogue", "done" if rank > 0 or transcribed else ("blocked" if err else "active")),
        _cell(
            "transcribe", "Transcribe", "done" if transcribed else ("blocked" if err else "active"), at_key="transcribe"
        ),
        _cell(
            "signals", "Signals", "done" if signalled else ("todo" if not transcribed else "active"), at_key="signals"
        ),
        _cell("framing", "Framing", "done" if framed else ("todo" if not signalled else "active"), at_key="framing"),
        _cell(
            "keyframes", "Keyframes", "done" if keyed else ("todo" if not signalled else "active"), at_key="keyframes"
        ),
        _cell(
            "moments",
            "Moments",
            "pending" if gates["moments"] else ("done" if rank >= 5 or stats["moments"] else "active"),
            at_key="moments",
        ),
        _cell(
            "hooks",
            "Hooks",
            "pending"
            if gates["moment_hooks"]
            else ("done" if rank >= 5 else ("active" if st is SourceState.picks_decided else "todo")),
            at_key="moment_hooks",
        ),
        _cell("clip", "Clip", "done" if has_clips else ("active" if rank >= 5 else "todo"), at_key="clip"),
        _cell(
            "captions",
            "Captions",
            "pending" if gates["captions"] else ("done" if has_posts else ("active" if has_clips else "todo")),
            at_key="captions",
        ),
        _cell("crosspost", "Crosspost", "done" if has_posts else ("active" if has_clips else "todo")),
        _cell("published", "Published", "done" if has_pub else "todo"),
    ]


def _stage_strip(cfg: Config, led: Ledger, src: Source, *, made: Lineage, pend: dict[str, set[str]]) -> list[StageCell]:
    disk, gates = stage_files(cfg, src), _gates_for_source(led, src.id, pend=pend)
    return _stage_status(src, disk=disk, gates=gates, stats=_source_stats(src.id, made))


def library_catalog(cfg: Config) -> Library:
    """`asset_catalog`, and how far each video has come. A ledger that cannot be read raises ControlFileError."""
    try:
        cat, led = asset_catalog(cfg), led_for_request(cfg)
        made, pend = lineage_maps(led), {k: set(pending(cfg, kind=k)) for k in KINDS}
        rows: list[Listed] = [
            {**r, "stage_strip": _stage_strip(cfg, led, led.sources[r["id"]], made=made, pend=pend)}
            for r in cat["sources"]
        ]
        return {"sources": rows, "backlog": cat["backlog"], "run_active": cat["run_active"]}
    except (OSError, ValueError) as exc:
        get_logger(cfg)("library_catalog", "-", "error", err=str(exc)[:160])
        empty: Backlog = {"actionable": 0, "blocked_on_gates": 0, "recoverable": 0, "inventory": 0}
        return {"sources": [], "backlog": empty, "run_active": False}


def _transcript_page(cfg: Config, src: Source, offset: int) -> TranscriptPage:
    """200 lines of the transcript, off its file or, without one, off the ledger. Each says how far its words are trusted."""
    segs: list[Segment] = []
    source, side = "none", transcript_sidecar_path(cfg, src.source_path)
    if side.exists():
        try:
            segs, source = read_json(side, Transcript)["segments"], "sidecar"
        except ControlFileError as exc:
            _log.warning("transcript sidecar unreadable (fail-open)", exc_info=exc)
    if not segs and src.transcript:
        segs, source = src.transcript, "ledger"
    off = max(0, min(offset, len(segs)))
    end = off + _TRANSCRIPT_PAGE
    page: list[Segment] = [{**seg, "trust_tier": trust_tier(seg, src_lang=src.language)} for seg in segs[off:end]]
    return TranscriptPage(
        segments=page,
        offset=off,
        total=len(segs),
        next_offset=end if end < len(segs) else None,
        source=source,
        word_count=sum(len(seg.get("words", [])) for seg in page),
    )


def source_pipeline_map(cfg: Config, source_id: str, *, offset: int = 0) -> SourceDetail | None:
    """Detail map for /library/<source_id>; None when unknown."""
    led = led_for_request(cfg)
    src = led.sources.get(source_id)
    if src is None:
        return None
    pend = {k: set(pending(cfg, kind=k)) for k in KINDS}
    gates = _gates_for_source(led, source_id, pend=pend)
    stats = _source_stats(source_id, lineage_maps(led))
    disk = stage_files(cfg, src)
    strip = _stage_status(src, disk=disk, gates=gates, stats=stats, include_at=True)
    tx = _transcript_page(cfg, src, offset)
    kf_dir = cfg.agent_io / "keyframes" / source_id
    keyframes: list[Keyframe] = []
    if kf_dir.exists():
        for p in sorted(kf_dir.rglob("*.jpg"))[:24]:
            rel = p.relative_to(kf_dir)
            whash = rel.parts[0] if len(rel.parts) > 1 else ""
            name = rel.name
            keyframes.append(
                {
                    "name": name,
                    "whash": whash if len(whash) == 64 else "",
                    "url": f"/keyframe/{source_id}/{whash}/{name}"
                    if len(whash) == 64
                    else f"/keyframe/{source_id}/{name}",
                }
            )
    media_url = f"/source-media/{source_id}" if src.source_path else None
    bl = source_backlog(led, cfg)
    by_id = {r.id: r for r in bl.rows}
    brow = by_id.get(source_id)
    return {
        "source_id": source_id,
        "name": Path(src.source_path).name if src.source_path else source_id,
        "state": src.state.value,
        "stats": stats,
        "model": src.model,
        "vocals": src.vocals,
        "stage_strip": strip,
        "transcript": tx,
        "keyframes": keyframes,
        "media_url": media_url,
        "wait_line": brow.wait_line if brow else None,
        "artifacts": brow.artifacts if brow else None,
    }
