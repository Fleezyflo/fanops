"""Cut-window math: EOF clamp and playable-duration helpers."""

from __future__ import annotations

from fanops.models import Clip

# Cut length is the picked moment. No talk/song/short floor or ceiling at render — fit_window
# defaults are EOF-clamp only. Callers pass hi=source duration (or inf if unprobed).
# Length is pick-owned (moment start/end). This module does not apply bands.TALK/SONG/SHORT.


def realized_clip_seconds(clip: Clip | None, moment) -> float | None:
    """Playable duration for platform-cap checks: rendered cut_seconds when set, else moment envelope."""
    if clip is None:
        return None
    if clip.cut_seconds is not None:
        return clip.cut_seconds
    if moment is not None:
        return moment.end - moment.start
    return None


def fit_window(
    start: float, end: float, duration: float, *, lo: float = 0.0, hi: float = float("inf")
) -> tuple[float, float]:
    """EOF-clamp a picked [start,end]. The pick is the cut — lo/hi are ignored (no pad, no band trim).
    Start floored at 0; end clamped to probed `duration` (duration<=0 -> unprobed, no EOF clamp)."""
    s = max(0.0, start)
    e = duration if duration and end > duration else end
    return (s, e) if s < e else (start, end)
