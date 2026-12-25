"""The ranges of the video that a clip shows, and how long it is."""

from __future__ import annotations

from fanops.models import Clip, Moment


def realized_clip_seconds(clip: Clip | None, moment: Moment | None) -> float | None:
    """How long the clip plays: as it was cut, or as its moment says."""
    if clip is None:
        return None
    if clip.cut_seconds is not None:
        return clip.cut_seconds
    return None if moment is None else moment.end - moment.start


def fit_window(start: float, end: float, duration: float | None) -> tuple[float, float]:
    """The picked window, cut off at the end of the video. The pick is the cut: nothing pads or trims it.
    `duration` None or 0 means that nobody measured the video."""
    s = max(0.0, start)
    e = duration if duration and end > duration else end
    return (s, e) if s < e else (start, end)


def ranges_of(moment: Moment, duration: float | None) -> list[tuple[float, float]]:
    """The ranges of the video that the moment's clip shows, in their order: its one window, or those it is joined from."""
    return list(moment.segments) or [fit_window(moment.start, moment.end, duration)]
