# src/fanops/produce.py
"""M3 — the single producer module. Lock-free, side-effect-only.

Replaces the prior `pipeline._prewarm` + `_produce_source` shape. The old shape loaded a
PRIVATE THROWAWAY Ledger.load(cfg) per worker, mutated it in memory, then discarded it —
its only valuable output was the on-disk artifacts (transcript JSON, signals sidecar,
detect sidecar, render mp4 + fingerprint, stitch mp4). Readers reasonably wondered why
the throwaway mutation existed at all; the answer was historical (the in-lock reducer
re-derived state from the artifacts). M3 names the contract straight: **producers OWN
artifact writes; the reducer (in `pipeline._stage_*`) OWNS ledger state, derived from
the artifacts on disk**.

Per-stage exclusion is enforced by `stage_lock` (M1/M2 primitive). Two concurrent
producers for the same `(stage, source_id)` are mutexed by the kernel flock; the second
short-circuits on the artifact the first wrote. Concurrent sources run in a bounded
ThreadPoolExecutor exactly as `_prewarm_concurrent` did — the parallelism story is
unchanged.

`run_all(cfg, aspects, log)` is the single entry point `pipeline.advance()` calls."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from fanops.artifacts import infer_resume_stage
from fanops.clip import _source_on_disk, render_aspects_for
from fanops.config import Config
from fanops.errors import RENDER_ERRORS, ControlFileError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Fmt, MomentState, SourceState
from fanops.signals import detect_signals
from fanops.stitch_render import prewarm_approved_stitches
from fanops.transcribe_engine import transcribe_source


@dataclass(frozen=True)
class SourceResult:
    """The PURE result of one source's producer pass: the source id and an optional error
    reason. A producer NEVER mutates a shared ledger / saves / opens a transaction; it
    runs the slow chain side-effect-only and returns one of these. Mirrors the prior
    `pipeline.SourceResult` byte-for-byte so any test importing it still works."""

    source_id: str
    error_reason: str | None = None


def _enabled_strategies(cfg: Config) -> set[str]:
    """The structural-hook formats turned ON this pass — duplicates pipeline._enabled_strategies
    here so produce stays self-contained (a cycle into pipeline.py would land via the import
    side-effect of bringing transcribe/signals/clip back in)."""
    return {k for k, on in (("impact_cut", cfg.impact_cut), ("intro_tease", cfg.intro_tease)) if on}


def _prewarm_hook_keyframes(cfg: Config, led: Ledger, source_id: str, *, log) -> None:
    """Out-of-lock: warm hook-window keyframes for picks_decided sources before moment_hooks."""
    from fanops.moments import _window_frames

    s = led.sources.get(source_id)
    if s is None or s.state is not SourceState.picks_decided:
        return
    for m in list(led.moments.values()):
        if m.parent_id != source_id or m.state is not MomentState.picked:
            continue
        try:
            segs = list(m.segments) if m.segments else None
            _window_frames(cfg, s, m.start, m.end, segments=segs)
        except RENDER_ERRORS as e:
            log("produce", source_id, "warn", err=str(e)[:120])


def _warm_transcribe(s, resume_at: str | None) -> bool:
    return s.state is SourceState.catalogued or resume_at in ("transcribed", "signalled")


def _warm_signals(s, resume_at: str | None) -> bool:
    return s.state is SourceState.transcribed or resume_at in ("transcribed", "signalled")


def _produce_one(cfg: Config, source_id: str, aspects: set[Fmt], *, log) -> SourceResult:
    """Body for ONE source's producer pass. Loads a PRIVATE in-memory ledger (NOT the same as
    saving — the reducer pass is the only writer of the on-disk ledger), runs the slow chain
    (transcribe -> detect_signals -> render_aspects_for) to populate the on-disk artifacts that
    the reducer then adopts. The in-memory ledger here is discarded at return; ONLY the
    artifacts survive.

    Per-stage exclusion: transcribe acquires `stage_lock("transcribe", source_id)` (M1);
    framing.detect_window acquires `stage_lock("framing", source_id)` (M2); keyframes.extract_
    frames_grid acquires `stage_lock("keyframes", window_hash)` (M2). So two producers for the
    same `(stage, source)` cannot both shell out — the second short-circuits on the artifact
    the first wrote.

    NEVER raises (mirrors `_prewarm`'s per-unit fail-open contract): a per-unit error is logged
    and stamped on the returned SourceResult; the next pass's reducer fingerprint-skips warm
    artifacts and re-tries the missing pieces."""
    from fanops.pipeline_run import note_stage

    note_stage(cfg, "produce", source_id)
    err: str | None = None
    try:
        led = Ledger.load(cfg)
    except ControlFileError as e:
        log(
            "produce", source_id, "error", err=str(e)[:120]
        )  # #9: a ledger-load failure HALTS this source's production -> error, not warn (alerting keys on error)
        return SourceResult(source_id, str(e)[:120])
    s = led.sources.get(source_id)
    if s is None or s.origin_kind == "third_party":
        return SourceResult(source_id, None)  # gone / inert — nothing to produce
    resume_at: str | None = None
    if s.state in (SourceState.error, SourceState.moments_empty):
        resume_at = infer_resume_stage(cfg, led, source_id)
        if resume_at:
            log("produce", source_id, "warm_resume", resume_at=resume_at)
    try:
        if _warm_transcribe(s, resume_at):
            led = transcribe_source(led, cfg, source_id)
            after = led.sources[source_id]
            if after.state is SourceState.error and after.error_reason:
                err = after.error_reason
                get_logger(cfg)("produce", source_id, "error", err=str(err)[:160])
            elif after.state is SourceState.catalogued:
                js = cfg.agent_io / "transcripts" / f"{Path(s.source_path).stem}.json"
                if not js.exists():
                    err = "whisper produced no transcript JSON"
                    get_logger(cfg)("produce", source_id, "error", err=err)
            sig_src = led.sources[source_id]
        else:
            from fanops.moments import source_needs_asr_retry
            from fanops.transcribe_engine import asr_retry_marker

            if source_needs_asr_retry(led, cfg, source_id):
                log("produce", source_id, "asr_retry_for_hooks")
                led = transcribe_source(led, cfg, source_id, force=True)
                marker = asr_retry_marker(cfg, s.source_path)
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text("1")
            sig_src = s
        if _warm_signals(sig_src, resume_at):
            led = detect_signals(led, cfg, source_id)
    except Exception as e:  # noqa: BLE001  one source failing must not stop the rest
        get_logger(cfg)("produce", source_id, "warn", err=str(e)[:120])
        err = f"{type(e).__name__}: {e}"
    on_disk = _source_on_disk(s)  # a missing source file renders nothing; the render stage logs it
    for m in list(led.moments.values()):
        if m.parent_id != source_id:
            continue  # only THIS source's moments (disjoint paths)
        if m.state is MomentState.decided and on_disk:
            try:
                led, _ = render_aspects_for(led, cfg, m.id, aspects=aspects)
            except Exception as e:  # noqa: BLE001  one moment failing must not stop the rest
                get_logger(cfg)("produce", m.id, "warn", err=str(e)[:120])
    _prewarm_hook_keyframes(cfg, led, source_id, log=log)
    return SourceResult(source_id, err)


_PRODUCE_STATES = frozenset(
    {
        SourceState.catalogued,
        SourceState.transcribed,
        SourceState.signalled,
        SourceState.moments_requested,
        SourceState.picks_decided,
        SourceState.error,
        SourceState.moments_empty,
    }
)


def produce_source_ids(led: Ledger) -> list[str]:
    """Native sources the producer may warm: still in a work-remaining state, newest first.
    `moments_decided` inventory is skipped — fingerprint-skipping 1500 clipped moments is not work."""
    rows = [
        (s.created_at or "", s.id)
        for s in led.sources.values()
        if s.origin_kind != "third_party" and s.state in _PRODUCE_STATES
    ]
    rows.sort(reverse=True)
    return [sid for _, sid in rows]


def run_all(cfg: Config, aspects: set[Fmt], log) -> list[SourceResult]:
    """The single lock-free producer entry point pipeline.advance() calls between the short
    ingest transaction and the main reduce transaction. Warms every catalogued / transcribed /
    decided unit's on-disk artifacts so the reducer's in-lock transcribe / signals / render
    calls short-circuit (M1 + M2 cache hits) in microseconds — the multi-minute transcodes
    never run inside the ledger flock.

    Concurrency: cfg.concurrent_sources gates a ThreadPoolExecutor (max_workers =
    cfg.concurrent_workers). Default OFF -> sequential per source, byte-identical to the prior
    `_prewarm_sequential` ordering. Either path leaves the SAME on-disk artifacts warm.
    NEVER raises (each producer fail-opens; any thread-level crash is logged and continues).
    Returns per-source results so the reducer can stamp a missing-transcript error onto the
    real ledger — producers themselves still save nothing."""
    results: list[SourceResult] = []
    try:
        led = Ledger.load(cfg)
    except ControlFileError as e:
        log(
            "produce", "-", "error", err=str(e)[:120]
        )  # #9: a ledger-load failure HALTS the whole producer pass -> error, not warn (the SECOND load site; both must bump or the fix half-fixes)
        return []
    ids = produce_source_ids(led)
    if ids:
        if cfg.concurrent_sources:
            with ThreadPoolExecutor(max_workers=cfg.concurrent_workers) as ex:
                futs = [ex.submit(_produce_one, cfg, sid, aspects, log=log) for sid in ids]
                for fut in as_completed(futs):
                    try:
                        results.append(fut.result())  # each producer already fail-opens
                    except Exception as e:  # noqa: BLE001  one source failing must not stop the rest
                        get_logger(cfg)("produce", "-", "warn", err=f"worker crash: {type(e).__name__}: {str(e)[:120]}")
        else:
            results.extend(_produce_one(cfg, sid, aspects, log=log) for sid in ids)
    # M4/M6 structural-hooks stitch prewarm: warms operator-approved stitch renders lock-free,
    # serial (independent of the per-source map). Both formats OFF -> the call is a no-op.
    strategies = _enabled_strategies(cfg)
    if strategies:
        try:
            prewarm_approved_stitches(led, cfg, log, strategies=strategies)
        except RENDER_ERRORS as e:
            get_logger(cfg)("produce", "-", "warn", err=str(e)[:120])
    return results
