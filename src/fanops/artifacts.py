# src/fanops/artifacts.py
"""What is on disk of the work on a video. Every step leaves a file of its own and takes that file the next time, so the
files say how far a video has come, and when."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.models import Source
from fanops.signals import read_sidecar
from fanops.speech_trust import usable_transcript


def transcript_sidecar_path(cfg: Config, source_path: str) -> Path:
    return cfg.agent_io / "transcripts" / f"{Path(source_path).stem}.json"


def stage_files(cfg: Config, src: Source) -> dict[str, Path]:
    """The file of every step that is done, in the order of the steps. The later ones do not count without a transcript that
    can be used: they would say that a video has come further than it has."""
    transcript = transcript_sidecar_path(cfg, src.source_path)
    if usable_transcript(transcript) is None:
        return {}
    done = {"transcribe": transcript}
    if (signals := cfg.agent_io / "signals" / f"{src.id}.json").exists() and _has_peaks(signals):
        done["signals"] = signals
    if (framing := cfg.agent_io / "framing" / f"{src.id}.detect.json").exists():
        done["framing"] = framing
    if still := next((cfg.agent_io / "keyframes" / src.id).rglob("*.jpg"), None):
        done["keyframes"] = still
    return done


def written_at(files: dict[str, Path]) -> dict[str, str]:
    """When each of the files was written."""
    return {step: datetime.fromtimestamp(f.stat().st_mtime, UTC).isoformat() for step, f in files.items()}


def _has_peaks(sidecar: Path) -> bool:
    try:
        return read_sidecar(sidecar) is not None
    except ControlFileError:
        return False
