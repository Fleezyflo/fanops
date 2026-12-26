"""What is said in a video: its lines with their times, and its language. faster-whisper hears it on this Mac, in a
program of its own (`_fwrun`), with a model chosen by the video's length (`Config.asr_model_for`).

A video in which nobody speaks has an empty transcript and `meta.transcribed`. One that was not heard yet has none
(None). A run that fails stops the video, and the next pass or Try again takes it up. Each line says how far it can
be trusted (`speech_trust.trust_tier`)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

from fanops import vocals
from fanops.config import Config, asr_timeout
from fanops.controlio import read_json
from fanops.errors import ControlFileError, ToolchainMissingError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Segment, Source, SourceErrorKind, SourceState, Transcript
from fanops.pipeline_run import note_stage
from fanops.speech_trust import finalize_segments, usable_transcript
from fanops.stage_lock import stage_lock


def fw_cmd(src: str, out_dir: str, model: str, language: str = "") -> list[str]:
    # Without a language it finds out by itself.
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


def _take(led: Ledger, cfg: Config, src: Source, said: Transcript) -> list[Segment]:
    """Give the video this transcript, and say how far its lines can be trusted."""
    src.language = said["language"]
    src.transcript = lines = finalize_segments(said["segments"], src.language)
    src.meta["transcribed"] = True
    src.attempts = 0
    led.set_source_state(src.id, SourceState.transcribed, error_reason=None)
    tiers = Counter(line.get("trust_tier") for line in lines)
    full, degraded, rejected = (tiers[tier] for tier in ("full", "degraded", "rejected"))
    get_logger(cfg)("transcribe", src.id, "transcript_tiers", full=full, degraded=degraded, rejected=rejected)
    return lines


def purge_source_artifacts(
    cfg: Config, source_id: str, source_path: str, *, clip_ids: list[str] | None = None, preserve_vocals: bool = False
) -> None:
    """Delete what the steps found out about a video, so that one taken up from the start does not adopt it again: its
    transcript, signals, framing and pictures, and the render stamps of `clip_ids`. With `preserve_vocals` its separated
    voice stays, for a retry of the speech recognition alone."""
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
    kf = cfg.agent_io / "keyframes" / source_id
    if kf.exists():
        shutil.rmtree(kf)
    for cid in clip_ids or ():
        (cfg.clips / f"{cid}.render.json").unlink(missing_ok=True)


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
        if not force and (said := usable_transcript(cached)):
            _take(led, cfg, src, said)
        else:
            _produce_transcript(led, cfg, source_id, src, out_dir)
    return led


def _produce_transcript(led: Ledger, cfg: Config, source_id: str, src: Source, out_dir: Path) -> None:
    """The slow side of transcribe_source, inside its stage lock: separate the voice from its music, run speech
    recognition on it and read the transcript. What it finds out about the video goes onto `src`: `vocals` and `model`."""
    # Whisper reads the lyrics, not the instrumental. A voice that cannot be separated is an error: the mix is never
    # decoded in its place. The separated voice lies next to the transcript under the video's own stem, so the transcript
    # has one name either way.
    audio = src.source_path
    if cfg.settings.FANOPS_ISOLATE_VOCALS:
        stem_mp3 = out_dir / f"{Path(src.source_path).stem}.mp3"
        if not stem_mp3.exists():
            note_stage(cfg, "transcribe:demucs", source_id)
            try:
                voice = Path(vocals.isolate_vocals(cfg, src.source_path, str(out_dir / "vocals")))
                voice.replace(stem_mp3)
                shutil.rmtree(voice.parent)  # the music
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
    cmd = fw_cmd(audio, str(out_dir), src.model, cfg.settings.FANOPS_ASR_LANGUAGE)
    timeout_s = asr_timeout(src.duration)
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
        lines = _take(led, cfg, src, read_json(js, Transcript))
    except ControlFileError as e:
        # Killed while it wrote (a full disk, no memory), or a transcript of another shape.
        led.stop_source(cfg, source_id, SourceErrorKind.bad_file, f"whisper JSON malformed: {str(e)[:200]}")
        return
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
        segments=len(lines),
    )
