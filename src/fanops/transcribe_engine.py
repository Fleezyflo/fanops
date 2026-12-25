# src/fanops/transcribe_engine.py
"""Local Whisper transcription (free, offline, EN/AR). Shells a bounded subprocess, parses its
JSON into [{start,end,text}] + detected language. Distinguishes 'ran, no speech' (transcript
[], meta.transcribed=True) from 'not run' (transcript None) so a failed run can recover.
Missing JSON -> error state, never a crash.

Speech-trust (L1–L3, always-on — no env toggle): each segment gets a stamped trust_tier (full /
degraded / rejected). Production gates (subs burn, moment pick, hook excerpt, framing classify)
consume only full-tier segments via trusted_segments / window_has_trusted_speech /
excerpt_for_window. degraded = legacy cache missing ASR quality keys → _adopt_cached_transcript
refuses adoption and the next pass re-transcribes. rejected = empty text, script flap, or failed
decoder-quality L1 (avg_logprob / compression_ratio). no_speech_prob is stored but never a veto —
it is a window-level speech-vs-music prior and false-rejects sung/rapped lyrics.

ENGINE: faster-whisper only (the [asr] extra, via the fanops._fwrun runner). The model is
`Config.asr_model_for`: large-v3, and a smaller one for a long video or after a pass that ran out of time. Absent [asr] is SourceState.error / ToolchainMissingError.
There is no whisper-CLI fallback."""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path

from fanops.config import Config
from fanops.errors import ToolchainMissingError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Source, SourceErrorKind, SourceState
from fanops.speech_trust import _cache_is_quality_complete, _finalize_segments, _transcript_schema
from fanops.stage_lock import stage_lock

_DEFAULT_DEMUCS_MODEL = "htdemucs"

# Hard floor for the whisper subprocess timeout. The slow whisper run no longer holds the LEDGER flock
# (M1: it runs inside the per-(stage,source) stage_lock instead, which serializes only the SAME source
# against itself — concurrent_workers parallelism survives, the daemon's flock is uncontended). So the
# old "tight cap to protect the flock" reason is gone; the only thing the timeout has to do is bound a
# WEDGED whisper (corrupt audio, model deadlocked) so the producer never hangs forever. 2700s is the
# floor; longer sources scale up by _PREWARM_TIMEOUT_FACTOR (1.5x realtime) so a 58-min source actually
# finishes — the wedge that left a long source frozen at `catalogued` is closed by construction.
_WHISPER_TIMEOUT = 2700.0
_PREWARM_TIMEOUT_FACTOR = 1.5


def _whisper_timeout(duration_seconds: float | None) -> float:
    """The whisper subprocess bound. Length-scaled so a long source finishes; floored at the
    _WHISPER_TIMEOUT baseline. One mode — the lock_held two-mode contract (M1-pre) is gone; whisper now
    runs inside the per-(stage,source) stage_lock and never inside the ledger flock, so the old
    "in-lock tight cap" branch is dead by architecture."""
    if not duration_seconds:
        return _WHISPER_TIMEOUT
    return max(_WHISPER_TIMEOUT, float(duration_seconds) * _PREWARM_TIMEOUT_FACTOR)


def fw_cmd(src: str, out_dir: str, model: str, language: str = "") -> list[str]:
    # `python -m fanops._fwrun`; --language "" lets it detect the language itself.
    return [
        sys.executable,
        "-m",
        "fanops._fwrun",
        "--model",
        model,
        "--language",
        language,
        "--output_dir",
        out_dir,
        src,
    ]


def _log_transcript_tiers(cfg: Config | None, source_id: str, segments: list[dict]) -> None:
    if not cfg:
        return
    full = degraded = rejected = 0
    for seg in segments or []:
        tier = seg.get("trust_tier", "rejected")
        if tier == "full":
            full += 1
        elif tier == "degraded":
            degraded += 1
        else:
            rejected += 1
    get_logger(cfg)("transcribe", source_id, "transcript_tiers", full=full, degraded=degraded, rejected=rejected)


def purge_source_artifacts(
    cfg: Config, source_id: str, source_path: str, *, clip_ids: list[str] | None = None, preserve_vocals: bool = False
) -> None:
    """MOL-471: delete on-disk transcribe/signals caches for a source so a force-retry cannot adopt stale
    JSON. Idempotent — missing paths are fine. Demucs vocal stem dirs live under transcripts/vocals/.
    Also clears framing, keyframes, manifests, and optional clip render fingerprints.
    MOL-482: when preserve_vocals=True, keep the demucs stem mp3 + htdemucs dir (whisper-only retry)."""
    import shutil

    stem = Path(source_path).stem
    out_dir = cfg.agent_io / "transcripts"
    for p in (
        out_dir / f"{stem}.json",
        cfg.agent_io / "signals" / f"{source_id}.json",
        cfg.agent_io / "manifests" / f"{source_id}.json",
        cfg.agent_io / "framing" / f"{source_id}.detect.json",
    ):
        with contextlib.suppress(FileNotFoundError):
            p.unlink()
    if not preserve_vocals:
        with contextlib.suppress(FileNotFoundError):
            (out_dir / f"{stem}.mp3").unlink()
        demucs_stem = out_dir / "vocals" / _DEFAULT_DEMUCS_MODEL / stem
        if demucs_stem.exists():
            shutil.rmtree(demucs_stem, ignore_errors=True)
    kf = cfg.agent_io / "keyframes" / source_id
    if kf.exists():
        shutil.rmtree(kf, ignore_errors=True)
    for cid in clip_ids or ():
        with contextlib.suppress(FileNotFoundError):
            (cfg.clips / f"{cid}.render.json").unlink()


def _adopt_cached_transcript(
    led: Ledger, source_id: str, cached: Path, *, cfg: Config | None = None, keep_state: bool = False
) -> bool:
    """Adopt the on-disk whisper JSON into the in-memory Source row. Returns True iff adoption
    succeeded (the cache existed AND parsed AND had the expected shape). A corrupt/truncated cache
    or incomplete quality metadata returns False so the caller can fall through to a real run that
    overwrites it.

    Pulled out as a free function (instead of a closure inside transcribe_source) because the
    stage-lock re-check needs to call exactly the same adoption logic — DRY across the
    'before-lock fast path' and 'after-lock idempotent re-check'.
    keep_state=True refreshes transcript text without rewinding SourceState (a later-stage
    re-transcribe must not demote picks_decided back to transcribed)."""
    try:
        data = json.loads(cached.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not _cache_is_quality_complete(data):
        return False
    try:
        src = led.sources[source_id]
        lang = data.get("language")
        src.transcript = _finalize_segments(data.get("segments", []), lang)
        src.language = lang
        src.meta["transcribed"] = True
        if not keep_state:
            led.set_source_state(source_id, SourceState.transcribed)
        _log_transcript_tiers(cfg, source_id, src.transcript or [])
        return True
    except (KeyError, TypeError, AttributeError):
        return False


def asr_retry_marker(cfg: Config, source_path: str) -> Path:
    """One-shot marker: isolate+ASR already retried for a later-stage hook pass."""
    return cfg.agent_io / "transcripts" / f"{Path(source_path).stem}.asr_retry"


def adopt_transcript_keep_state(led: Ledger, cfg: Config, source_id: str) -> bool:
    """Refresh Source.transcript from the sidecar JSON without changing SourceState."""
    src = led.sources.get(source_id)
    if src is None or not src.source_path:
        return False
    cached = cfg.agent_io / "transcripts" / f"{Path(src.source_path).stem}.json"
    if not cached.exists():
        return False
    return _adopt_cached_transcript(led, source_id, cached, cfg=cfg, keep_state=True)


def transcribe_source(
    led: Ledger, cfg: Config, source_id: str, *, in_lock: bool = False, force: bool = False
) -> Ledger:
    src = led.sources[source_id]
    if not force and src.meta.get("transcribed") is True:  # idempotent only when it actually ran
        return led
    out_dir = cfg.agent_io / "transcripts"
    # M1 fast path: the whisper JSON is named by the source stem and is DETERMINISTIC per source.
    # If a previous producer already wrote it, adopt and short-circuit — no lock acquisition needed
    # for this happy path. A corrupt/truncated cache returns False here so we fall into the locked
    # produce path which will overwrite it. The stem is the SOURCE stem in both engines (isolation
    # moves vocals to "{source_stem}.mp3"), so the lookup is stable.
    cached = out_dir / f"{Path(src.source_path).stem}.json"
    if not force and cached.exists() and _adopt_cached_transcript(led, source_id, cached, cfg=cfg):
        try:
            from fanops.artifacts import stamp_stage

            rel = str(cached.relative_to(cfg.agent_io))
            stamp_stage(
                cfg,
                source_id,
                "transcribe",
                artifact=rel,
                schema=_transcript_schema(src.transcript or []),
                sha256=src.sha256,
            )
        except (OSError, ValueError):
            pass
        return led
    # MOL-122 / H10: the reducer calls this INSIDE the ledger flock only to ADOPT the producer's warm
    # JSON. On a cold cache (producer failed or hasn't run), running whisper here would hold the flock
    # for up to the duration-scaled timeout — DEFER to the lock-free producer pass. A genuinely-absent
    # toolchain fails in microseconds and must still quarantine — probe PATH cheaply first.
    if in_lock:
        if cfg.host.package("faster_whisper") is None:
            raise ToolchainMissingError("faster-whisper not found — pip install -e '.[asr]' (in-lock probe)")
        get_logger(cfg)("transcribe", source_id, "defer", reason="cold cache in-lock; deferring whisper to producer")
        return led
    out_dir.mkdir(parents=True, exist_ok=True)
    # M1 produce critical section: per-(stage,source) lock — only ONE producer for this source at a
    # time. A second producer for the SAME source blocks here, the first finishes and atomically
    # writes JSON, the second enters, _adopt_cached_transcript succeeds, returns. The "two whisper
    # subprocesses on one audio" race is now unconstructable by design. Concurrent sources do NOT
    # serialize (the lock is keyed on source_id).
    with stage_lock(cfg, stage="transcribe", key=source_id):
        # Re-check INSIDE the lock — this is the short-circuit that closes the race. The first
        # producer wrote the JSON; the second producer reaches this line and adopts. Crucially the
        # subprocess.run below NEVER executes in the second producer.
        if not force and cached.exists() and _adopt_cached_transcript(led, source_id, cached, cfg=cfg):
            return led
        return _produce_transcript(led, cfg, source_id, src, out_dir)


_MAX_TIMEOUTS = 3  # the third attempt that runs out of time is the last


def _failed(led: Ledger, cfg: Config, source_id: str, kind: SourceErrorKind, reason: str, **said) -> Ledger:
    """The step failed for this video: say so in the log and on the video, which a later pass or the operator takes up."""
    attempt = led.sources[source_id].attempts
    get_logger(cfg)(
        "transcribe", source_id, "failed", level="error", kind=kind, attempt=attempt, err=reason[:200], **said
    )
    led.set_source_state(source_id, SourceState.error, error_reason=reason, error_kind=kind)
    return led


def _produce_transcript(led: Ledger, cfg: Config, source_id: str, src: Source, out_dir: Path) -> Ledger:
    """The slow side of transcribe_source, inside its stage lock: separate the voice from its music, run speech
    recognition on it and read the transcript. What it finds out about the video goes onto `src`: `vocals`, `model`, and
    `attempts` while it runs out of time."""
    from fanops import vocals

    # Whisper reads the lyrics, not the instrumental. A voice that cannot be separated is an error: the mix is never
    # decoded in its place. The separated voice lies next to the transcript under the video's own stem, so the transcript
    # has one name either way.
    audio = src.source_path
    if cfg.isolate_vocals:
        stem_mp3 = out_dir / f"{Path(src.source_path).stem}.mp3"
        if stem_mp3.exists() and src.sha256:
            from fanops.artifacts import _load_manifest

            m = _load_manifest(cfg, source_id)
            if not m.get("sha256") or m["sha256"] == src.sha256:
                audio = str(stem_mp3)
        if audio == src.source_path:
            from fanops.pipeline_run import note_stage

            note_stage(cfg, "transcribe:demucs", source_id)
            try:
                Path(vocals.isolate_vocals(cfg, src.source_path, str(out_dir / "vocals"))).replace(stem_mp3)
            except (ToolchainMissingError, OSError) as e:
                return _failed(led, cfg, source_id, SourceErrorKind.toolchain, f"vocals isolation failed: {e}")
            audio = str(stem_mp3)
        src.vocals = True
    if cfg.host.package("faster_whisper") is None:
        reason = "faster-whisper not installed — pip install -e '.[asr]'"
        return _failed(led, cfg, source_id, SourceErrorKind.toolchain, reason)
    src.model = cfg.asr_model_for(src.duration, timeout_attempts=src.attempts)
    cmd = fw_cmd(audio, str(out_dir), src.model, cfg.asr_language)
    timeout_s = _whisper_timeout(src.duration)
    t0 = cfg.host.monotonic()
    try:
        r = cfg.host.run(cmd, timeout=timeout_s)
    except (FileNotFoundError, OSError) as e:
        reason = f"toolchain missing: {cmd[0]} ({type(e).__name__})"
        return _failed(led, cfg, source_id, SourceErrorKind.toolchain, reason)
    except subprocess.TimeoutExpired:
        # It hung or was too slow and was stopped. `transcribed` stays unset, so the next pass tries a smaller model.
        src.attempts += 1
        last = f" (attempt {_MAX_TIMEOUTS}/{_MAX_TIMEOUTS})" if src.attempts >= _MAX_TIMEOUTS else ""
        return _failed(
            led,
            cfg,
            source_id,
            SourceErrorKind.timeout,
            f"whisper timed out after {timeout_s:.0f}s{last}",
            model=src.model,
            duration=src.duration or "",
        )
    js = out_dir / f"{Path(audio).stem}.json"  # whisper names its json by the INPUT stem
    if not js.exists():
        reason = f"whisper produced no JSON (rc={r.returncode}): {(r.stderr or '')[:200]}"
        return _failed(led, cfg, source_id, SourceErrorKind.bad_file, reason)
    try:
        data = json.loads(js.read_text())
        src.transcript = _finalize_segments(data.get("segments", []), data.get("language"))
        _log_transcript_tiers(cfg, source_id, src.transcript or [])
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
        # Killed while it wrote (a full disk, no memory), or a transcript of another shape.
        reason = f"whisper JSON malformed ({js.name}): {type(e).__name__}: {str(e)[:160]}"
        return _failed(led, cfg, source_id, SourceErrorKind.bad_file, reason)
    src.language = data.get("language")
    src.meta["transcribed"] = True
    src.attempts = 0
    led.set_source_state(source_id, SourceState.transcribed, error_reason=None)
    # Which model wrote this transcript, and how long it took: wall_s against duration is the real speed on this Mac,
    # the measurement behind `config._ASR_MODEL_RTF`.
    engine, wall_s = "faster-whisper", round(cfg.host.monotonic() - t0, 1)
    get_logger(cfg)(
        "transcribe",
        source_id,
        "transcribed",
        engine=engine,
        model=src.model,
        wall_s=wall_s,
        duration=src.duration or "",
        language=src.language or "",
        segments=len(src.transcript or []),
    )
    try:
        from fanops.artifacts import stamp_stage

        rel = str(js.relative_to(cfg.agent_io))
        stamp_stage(
            cfg,
            source_id,
            "transcribe",
            artifact=rel,
            schema=_transcript_schema(src.transcript or []),
            sha256=src.sha256,
            extra={"engine": engine, "model": src.model, "wall_s": wall_s},
        )
    except (OSError, ValueError):
        pass
    return led
