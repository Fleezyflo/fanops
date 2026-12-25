# src/fanops/keyframes.py
"""The few stills of a video that a question to the model shows. It is asked before its clip is cut, so they come from the
video itself. They are kept under `04_agent_io/keyframes/<video>/<hash>/`, where the hash names video, window and number, and
a lock per window lets two processes that want the same one run ffmpeg once. Without ffmpeg there are no stills, and the
question goes without."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from fanops.config import Config
from fanops.errors import reason
from fanops.log import get_logger
from fanops.stage_lock import stage_lock

_KF_TIMEOUT = 30.0  # one bounded ffmpeg per frame; a hung extract is reaped, never wedges the pass


def extract_keyframes(
    cfg: Config, source_id: str, video_path: str, start: float, end: float, *, count: int, width: int = 480
) -> list[str]:
    """Up to `count` stills, evenly spread inside (start, end). They are kept under the hash of video, window and count, so
    ffmpeg reads a window once; a picture it could not take is left out. When there is none at all, the next call tries
    again."""
    if not (end > start):
        return []
    whash = _window_cache_key(source_id=source_id, start=start, end=end, width=width, count=count)
    kept = _cache_dir_for(cfg, source_id=source_id, window_hash=whash)
    with stage_lock(cfg, stage="keyframes", key=whash):
        if not (kept / ".complete").exists():
            kept.mkdir(parents=True, exist_ok=True)
            for i in range(count):
                at = start + (end - start) * (i + 1) / (count + 1)  # inside the window, never on its edge
                picture = ["-frames:v", "1", "-vf", f"scale={width}:-1", str(kept / f"kf_{i}.jpg")]
                try:
                    cfg.host.run(["ffmpeg", "-y", "-ss", f"{at:.3f}", "-i", video_path, *picture], timeout=_KF_TIMEOUT)
                except (OSError, subprocess.TimeoutExpired) as e:
                    get_logger(cfg)("source", source_id, "stills_failed", level="warning", err=reason(e)[:160])
                    return []
        stills = [str(p) for p in sorted(kept.glob("kf_*.jpg"))]
        if stills:
            (kept / ".complete").write_text("1")
        return stills


def _window_cache_key(*, source_id: str, start: float, end: float, width: int, count: int) -> str:
    """The name of a window's stills: the hash of what decides them."""
    payload = {"src": source_id, "s": round(start, 3), "e": round(end, 3), "w": width, "count": count}
    blob = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _cache_dir_for(cfg: Config, *, source_id: str, window_hash: str) -> Path:
    """Where the stills of one window are kept."""
    return cfg.agent_io / "keyframes" / source_id / window_hash
