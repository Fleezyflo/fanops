"""The window of a clip, and how long a clip is."""

from __future__ import annotations

from fanops.models import Clip


def realized_clip_seconds(clip: Clip | None, moment) -> float | None:
    """Playable duration for platform-cap checks: rendered cut_seconds when set, else moment envelope."""
    if clip is None:
        return None
    if clip.cut_seconds is not None:
        return clip.cut_seconds
    if moment is not None:
        return moment.end - moment.start
    return None


def fit_window(start: float, end: float, duration: float | None) -> tuple[float, float]:
    """The picked window, cut off at the end of the video. The pick is the cut: nothing pads or trims it.
    `duration` None or 0 means that nobody measured the video."""
    s = max(0.0, start)
    e = duration if duration and end > duration else end
    return (s, e) if s < e else (start, end)
