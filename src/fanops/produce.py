# src/fanops/produce.py
"""The slow work of a pass, done while nobody waits for the ledger: cut the clips that are due, transcribe a new video,
measure its sound and its cuts, and take the stills that its questions show. One after the other, on a copy of the ledger
that `pipeline.make_clips` gets back and writes down in one short transaction. Every step keeps its result in a file and
takes that file the next time, so work that was done and not written down is not done twice."""

from __future__ import annotations

from typing import NamedTuple

from fanops.clip import _source_on_disk, clip_id, render_moment
from fanops.config import Config
from fanops.errors import RenderRefused
from fanops.ledger import Ledger
from fanops.log import get_logger, state
from fanops.models import Moment, MomentState, SourceState
from fanops.moments import moment_frames, source_frames, source_needs_asr_retry
from fanops.pipeline_run import note_stage
from fanops.runner import run_each
from fanops.signals import detect_signals
from fanops.transcribe_engine import asr_retry_marker, transcribe_source

RENDER_TRIES = 3


class Made(NamedTuple):
    """The copy of the ledger that the work was done on, and what it was done for: each video with the state it had, and
    each moment whose clip was tried."""

    led: Ledger
    videos: dict[str, SourceState]
    moments: list[str]


def run_all(cfg: Config, refused: set[str]) -> Made:
    """Do the slow work that is left. `refused` holds the moments whose clip could not be cut in this pass: they are not
    tried again in it, and those of this round join them. A video that fails is stopped, and the next has its turn."""
    led = Ledger.load(cfg)
    tried = _cut_clips(led, cfg, refused)
    videos = {sid: led.sources[sid].state for sid in produce_source_ids(led)}
    run_each(videos, lambda sid: _produce_one(led, cfg, sid), lambda sid, e: led.source_failed(cfg, sid, e))
    return Made(led, videos, tried)


def produce_source_ids(led: Ledger) -> list[str]:
    """The videos that have slow work left before their next question, the newest first."""
    states = (SourceState.catalogued, SourceState.transcribed, SourceState.signalled, SourceState.picks_decided)
    todo = [s for s in led.sources.values() if s.state in states]
    return [s.id for s in sorted(todo, key=lambda s: (s.created_at or "", s.id), reverse=True)]


def _produce_one(led: Ledger, cfg: Config, source_id: str) -> None:
    """Take one video to its next question, with the stills that it shows."""
    note_stage(cfg, "produce", source_id)
    if led.sources[source_id].state is SourceState.catalogued:
        transcribe_source(led, cfg, source_id)
    if led.sources[source_id].state is SourceState.transcribed:
        detect_signals(led, cfg, source_id)
    if led.sources[source_id].state is SourceState.signalled:
        source_frames(cfg, led.sources[source_id])
    if led.sources[source_id].state is not SourceState.picks_decided:
        return
    if source_needs_asr_retry(led, cfg, source_id):
        _hear_again(led, cfg, source_id)
    for m in led.moments_in_state(MomentState.picked):
        if m.parent_id == source_id:
            moment_frames(cfg, led.sources[source_id], m)


def _hear_again(led: Ledger, cfg: Config, source_id: str) -> None:
    """Transcribe a video once more, its voice separated from the music this time. It stays where it is; when it fails, the
    old transcript stands, and it is not tried again."""
    before = led.sources[source_id].model_copy(deep=True)
    get_logger(cfg)("produce", source_id, "asr_retry_for_hooks")
    transcribe_source(led, cfg, source_id, force=True)
    if led.sources[source_id].state is SourceState.error:
        led.sources[source_id] = before
    led.set_source_state(source_id, before.state)
    marker = asr_retry_marker(cfg, before.source_path)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1")


def note_refusal(led: Ledger, cfg: Config, moment_id: str, e: Exception) -> str:
    """Say why the moment's clip was not cut, and count it when the cut itself failed. Returns the reason."""
    if not isinstance(e, RenderRefused):  # a mistake in the code: it must not try for ever either
        e = RenderRefused("failed", f"{type(e).__name__}: {e}")
    log, cid, why = get_logger(cfg), clip_id(moment_id), str(e)[:200]
    if e.kind != "failed":
        log("clip", cid, "render_deferred", level="warning", kind=e.kind, reason=why)
        return why
    m = led.moments[moment_id]
    tries = m.render_attempts + 1
    led.moments[moment_id] = m.model_copy(update={"render_attempts": tries})
    log("clip", cid, "render_failed", level="error", attempt=tries, reason=why, stderr_tail=e.stderr_tail)
    return why


def _cut_clips(led: Ledger, cfg: Config, refused: set[str]) -> list[str]:
    """Cut the clip of every `decided` moment. A moment whose video is not on disk waits for the file, and one warning per
    video says how many do. A clip that was refused is due again in the next pass. A cut that failed counts, and after the
    third in a row the moment is `error` until somebody tries again in the Library."""
    log = get_logger(cfg)
    waiting: dict[str, int] = {}
    tried: list[str] = []

    def cut(m: Moment) -> None:
        src = led.sources[m.parent_id]
        if not _source_on_disk(src):
            waiting[src.id] = waiting.get(src.id, 0) + 1
            return
        tried.append(m.id)
        moment_frames(cfg, src, m)  # for the caption question
        note_stage(cfg, "render", clip_id(m.id))
        began = cfg.host.monotonic()
        _, clip = render_moment(led, cfg, m.id)
        log("produce", clip.id, "clip", seconds=round(cfg.host.monotonic() - began, 1))

    def not_cut(m: Moment, e: Exception) -> None:
        refused.add(m.id)
        why = note_refusal(led, cfg, m.id, e)
        if led.moments[m.id].render_attempts >= RENDER_TRIES:
            led.set_moment_state(m.id, MomentState.error, error_reason=why)
            log("clip", clip_id(m.id), "render_given_up", level="error", reason=why)

    run_each([m for m in led.moments_in_state(MomentState.decided) if m.id not in refused], cut, not_cut)
    for sid, n in sorted(waiting.items()):
        state(cfg, "clip", sid, "render_skipped", level="warning", reason="source_missing", moments=n)
    return tried
