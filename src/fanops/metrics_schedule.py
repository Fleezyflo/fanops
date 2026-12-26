"""At which ages a post's numbers are kept, in `Post.metrics_series`. `due_offset` says which age the numbers of a pull
belong to. Posts are compared by the row of one age, `COMPARED_AT` (`track.standings`)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from fanops.timeutil import parse_iso

# Hours at first, then weeks up to a month, then every four weeks up to a year.
CADENCE_OFFSETS = (
    "4h",
    "12h",
    "24h",
    "72h",
    "1w",
    "2w",
    "3w",
    "4w",
    "8w",
    "12w",
    "16w",
    "20w",
    "24w",
    "28w",
    "32w",
    "36w",
    "40w",
    "44w",
    "48w",
    "52w",
)

COMPARED_AT = "72h"  # after three days a short clip has had most of its views

_UNIT_SECONDS = {"h": 3600, "w": 604800}


def offset_seconds(offset: str) -> int:
    """'4h' -> 14400, '1w' -> 604800."""
    return int(offset[:-1]) * _UNIT_SECONDS[offset[-1]]


def _parse_pub(published_at: int | str | None) -> datetime | None:
    # Without a zone nobody knows when that was.
    if not published_at or not isinstance(published_at, str):
        return None
    try:
        dt = parse_iso(published_at)
    except (ValueError, TypeError, AttributeError):
        return None
    return dt if dt.tzinfo is not None else None


def due_offset(published_at: int | str | None, captured: Iterable[str], now: datetime) -> str | None:
    """The age whose numbers are to be kept now: the latest one that has passed, None when it is in `captured` already.
    One that was missed is not made up for, because the numbers of today say nothing about that age."""
    pub = _parse_pub(published_at)
    if pub is None:
        return None
    elapsed = (now - pub).total_seconds()
    captured = set(captured)
    due = None
    for off in CADENCE_OFFSETS:
        if offset_seconds(off) <= elapsed:
            due = off
        else:
            break
    if due is None or due in captured:
        return None
    return due
