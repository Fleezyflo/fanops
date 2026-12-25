# src/fanops/transcribe_engine.py
"""Local Whisper transcription (free, offline, EN/AR). Shells a bounded subprocess, parses its
JSON into [{start,end,text}] + detected language. Distinguishes 'ran, no speech' (transcript
[], meta.transcribed=True) from 'not run' (transcript None) so a failed run can recover.
Missing JSON -> error state, never a crash.

Speech-trust (L1–L3, always-on — no env toggle): each segment gets a stamped trust_tier (full /
degraded / rejected). Production gates (subs burn, moment pick, hook excerpt, framing classify)
consume only full-tier segments via trusted_segments / window_has_trusted_speech /
excerpt_for_window. degraded = legacy cache missing ASR quality keys → _adopt_cached_transcript
refuses adoption and the video is transcribed again. rejected = empty text, script flap, or failed
decoder-quality L1 (avg_logprob / compression_ratio). no_speech_prob is stored but never a veto —
it is a window-level speech-vs-music prior and false-rejects sung/rapped lyrics.

ENGINE: faster-whisper only (the [asr] extra, via the fanops._fwrun runner). The model is
`Config.asr_model_for`: large-v3, and a smaller one for a long video or after a pass that ran out of time. Absent [asr] is SourceState.error / ToolchainMissingError.
There is no whisper-CLI fallback."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fanops.config import Config
from fanops.errors import ToolchainMissingError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Source, SourceErrorKind, SourceState
from fanops.pipeline_run import note_stage
from fanops.speech_trust import _cache_is_quality_complete, _finalize_segments
from fanops.stage_lock import stage_lock

_DEFAULT_DEMUCS_MODEL = "htdemucs"

# Hard floor for the whisper subprocess timeout. The slow whisper run no longer holds the LEDGER flock
# (M1: it runs inside the per-(stage,source) stage_lock instead, which serializes only the SAME source
# against itself). So the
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
    Also clears framing, keyframes and optional clip render fingerprints.
    MOL-482: when preserve_vocals=True, keep the demucs stem mp3 + htdemucs dir (whisper-only retry)."""
    import shutil

    stem = Path(source_path).stem
    out_dir = cfg.agent_io / "transcripts"
    for p in (
        out_dir / f"{stem}.json",
        cfg.agent_io / "signals" / f"{source_id}.json",
        cfg.agent_io / "framing" / f"{source_id}.detect.json",
    ):
        p.unlink(missing_ok=True)
    if not preserve_vocals:
        (out_dir / f"{stem}.mp3").unlink(missing_ok=True)
        demucs_stem = out_dir / "vocals" / _DEFAULT_DEMUCS_MODEL / stem
        if demucs_stem.exists():
            shutil.rmtree(demucs_stem)
    kf = cfg.agent_io / "keyframes" / source_id
    if kf.exists():
        shutil.rmtree(kf)
    for cid in clip_ids or ():
        (cfg.clips / f"{cid}.render.json").unlink(missing_ok=True)


def _adopt_cached_transcript(led: Ledger, source_id: str, cached: Path, *, cfg: Config) -> bool:
    """Take the transcript on disk. False when it cannot be read, or lacks what whisper says about its own certainty
    (`_cache_is_quality_complete`): then the video is transcribed again, which writes the file anew."""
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
        src.attempts = 0
        led.set_source_state(source_id, SourceState.transcribed)
        _log_transcript_tiers(cfg, source_id, src.transcript or [])
        return True
    except (KeyError, TypeError, AttributeError):
        return False


def asr_retry_marker(cfg: Config, source_path: str) -> Path:
    """One-shot marker: isolate+ASR already retried for a later-stage hook pass."""
    return cfg.agent_io / "transcripts" / f"{Path(source_path).stem}.asr_retry"


def transcribe_source(led: Ledger, cfg: Config, source_id: str, *, force: bool = False) -> Ledger:
    """Give the video its transcript: the one on disk, or a new one. It can take an hour, so it runs on the producer's copy
    of the ledger, before the real one is locked. Two processes that want the same transcript make it once."""
    src = led.sources[source_id]
    if not force and src.meta.get("transcribed") is True:  # idempotent only when it actually ran
        return led
    out_dir = cfg.agent_io / "transcripts"
    out_dir.mkdir(parents=True, exist_ok=True)
    # Named after the video, whether its voice was separated or not.
    cached = out_dir / f"{Path(src.source_path).stem}.json"
    with stage_lock(cfg, stage="transcribe", key=source_id):
        if force or not (cached.exists() and _adopt_cached_transcript(led, source_id, cached, cfg=cfg)):
            _produce_transcript(led, cfg, source_id, src, out_dir)
    return led


def _produce_transcript(led: Ledger, cfg: Config, source_id: str, src: Source, out_dir: Path) -> None:
    """The slow side of transcribe_source, inside its stage lock: separate the voice from its music, run speech
    recognition on it and read the transcript. What it finds out about the video goes onto `src`: `vocals` and `model`."""
    from fanops import vocals

    # Whisper reads the lyrics, not the instrumental. A voice that cannot be separated is an error: the mix is never
    # decoded in its place. The separated voice lies next to the transcript under the video's own stem, so the transcript
    # has one name either way.
    audio = src.source_path
    if cfg.isolate_vocals:
        stem_mp3 = out_dir / f"{Path(src.source_path).stem}.mp3"
        if not stem_mp3.exists():
            note_stage(cfg, "transcribe:demucs", source_id)
            try:
                Path(vocals.isolate_vocals(cfg, src.source_path, str(out_dir / "vocals"))).replace(stem_mp3)
            except (ToolchainMissingError, OSError) as e:
                led.stop_source(cfg, source_id, SourceErrorKind.toolchain, f"vocals isolation failed: {e}")
                return
        audio = str(stem_mp3)
        src.vocals = True
    if cfg.host.package("faster_whisper") is None:
        reason = "faster-whisper not installed — pip install -e '.[asr]'"
        led.stop_source(cfg, source_id, SourceErrorKind.toolchain, reason)
        return
    src.model = cfg.asr_model_for(src.duration, timeout_attempts=src.attempts)
    cmd = fw_cmd(audio, str(out_dir), src.model, cfg.asr_language)
    timeout_s = _whisper_timeout(src.duration)
    t0 = cfg.host.monotonic()
    try:
        r = cfg.host.run(cmd, timeout=timeout_s)
    except (FileNotFoundError, OSError) as e:
        reason = f"toolchain missing: {cmd[0]} ({type(e).__name__})"
        led.stop_source(cfg, source_id, SourceErrorKind.toolchain, reason)
        return
    except subprocess.TimeoutExpired:
        # It hung or was too slow and was stopped. The next pass tries a smaller model (`Source.attempts`).
        reason = f"whisper ({src.model}) timed out after {timeout_s:.0f}s"
        led.stop_source(cfg, source_id, SourceErrorKind.timeout, reason)
        return
    js = out_dir / f"{Path(audio).stem}.json"  # whisper names its json by the INPUT stem
    if not js.exists():
        reason = f"whisper produced no JSON (rc={r.returncode}): {(r.stderr or '')[:200]}"
        led.stop_source(cfg, source_id, SourceErrorKind.bad_file, reason)
        return
    try:
        data = json.loads(js.read_text())
        src.transcript = _finalize_segments(data.get("segments", []), data.get("language"))
        _log_transcript_tiers(cfg, source_id, src.transcript or [])
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
        # Killed while it wrote (a full disk, no memory), or a transcript of another shape.
        reason = f"whisper JSON malformed ({js.name}): {type(e).__name__}: {str(e)[:160]}"
        led.stop_source(cfg, source_id, SourceErrorKind.bad_file, reason)
        return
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
