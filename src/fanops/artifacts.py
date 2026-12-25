# src/fanops/artifacts.py
"""What is on disk of the work on a video. Every step leaves a file of its own and takes that file the next time, so the
files say how far a video has come, and when."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from fanops.config import Config
from fanops.models import Source
from fanops.signals import _SIDECAR_V
from fanops.speech_trust import _cache_is_quality_complete, _finalize_segments


def transcript_sidecar_path(cfg: Config, source_path: str) -> Path:
    return cfg.agent_io / "transcripts" / f"{Path(source_path).stem}.json"


def stage_files(cfg: Config, src: Source) -> dict[str, Path]:
    """The file of every step that is done, in the order of the steps. The later ones do not count without a transcript that
    can be used: they would say that a video has come further than it has."""
    transcript = transcript_sidecar_path(cfg, src.source_path)
    if not _valid_transcript_json(transcript):
        return {}
    done = {"transcribe": transcript}
    if _valid_signals_sidecar(signals := cfg.agent_io / "signals" / f"{src.id}.json"):
        done["signals"] = signals
    if (framing := cfg.agent_io / "framing" / f"{src.id}.detect.json").exists():
        done["framing"] = framing
    if still := next((cfg.agent_io / "keyframes" / src.id).rglob("*.jpg"), None):
        done["keyframes"] = still
    return done


def written_at(files: dict[str, Path]) -> dict[str, str]:
    """When each of the files was written."""
    return {step: datetime.fromtimestamp(f.stat().st_mtime, UTC).isoformat() for step, f in files.items()}


def _valid_transcript_json(path: Path) -> bool:
    """True when the sidecar is adoptable. A segments list without ASR quality keys is not:
    _adopt_cached_transcript refuses it, so it must not count as a finished transcribe stage."""
    try:
        d = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(d, dict) or not isinstance(d.get("segments"), list):
        return False
    try:
        if not _cache_is_quality_complete(d):
            return False
        _finalize_segments(d.get("segments") or [], d.get("language"))
    except (AttributeError, KeyError, TypeError):
        return False
    return True


def _valid_signals_sidecar(path: Path) -> bool:
    try:
        d = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(d, dict) and d.get("v") == _SIDECAR_V and isinstance(d.get("peaks"), list)
