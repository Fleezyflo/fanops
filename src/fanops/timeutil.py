"""Times. They are stored as ISO texts in UTC, and shown and typed in the operator's time zone (FANOPS_OPERATOR_TZ), which
the caller hands over; nothing here asks the Mac for its own."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, tzinfo

_log = logging.getLogger("fanops.timeutil")


def parse_iso(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp (with an optional trailing 'Z') into a datetime."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def iso_z(dt: datetime) -> str:
    """Serialize an aware datetime as UTC ISO-8601 with a trailing 'Z' (the inverse of
    parse_iso). Normalizes to UTC first, then swaps the '+00:00' offset for 'Z'."""
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def operator_local_day(ts: str | datetime | None, zone: tzinfo) -> str | None:
    """The day, as YYYY-MM-DD, that it is in `zone` at this time. The schedule, the archive and the pages all ask here, so
    they agree on the day a post belongs to. None for a text that is no time."""
    at = ts if isinstance(ts, datetime) else _aware_utc(ts)
    if at is None:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(zone).date().isoformat()


def is_due_or_past(scheduled_time, now: datetime) -> bool:
    """'Ready to fire on the next publish_due tick' — past OR exactly now. Mirrors publish_due's
    `<=` gate. Unparseable -> True (treat-as-stale — the safe direction for the go_live readiness
    check: a torn time blocks the flip, never silently passes)."""
    if not scheduled_time:
        return False
    try:
        dt = parse_iso(scheduled_time)
    except (ValueError, TypeError):
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt <= now


# --- local-time RENDERING (storage stays canonical UTC; these localize at the Studio's web boundary) ---
def _aware_utc(ts) -> datetime | None:
    """Parse a stored timestamp into an aware UTC datetime, or None on absent/garbage. A stored NAIVE time
    is canonical-UTC by storage convention (mirrors actions._normalize_z), so it's stamped UTC, never guessed."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def schedule_utc(ts) -> datetime | None:
    """Parse a post's scheduled_time into aware UTC, or None on absent/garbage. Naive values are canonical UTC."""
    return _aware_utc(ts)


def is_scheduled_due(post, cutoff: datetime) -> bool:
    """Pure schedule gate: True when post.scheduled_time parses and is <= cutoff. No ledger writes."""
    if not (getattr(post, "scheduled_time", None) or "").strip():
        return False
    dt = schedule_utc(post.scheduled_time)
    if dt is None:
        return False
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=UTC)
    return dt <= cutoff


def to_local_display(ts: str | None, zone: tzinfo) -> str:
    """A stored time as a page shows it: `2026-06-08 16:00 CEST`. "" for a text that is no time; the page shows a dash."""
    at = _aware_utc(ts)
    return at.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z") if at else ""


def _relative_fragment(delta) -> str:
    """A stdlib-only relative bucket for a (now - ts) timedelta: 'just now' within +/-60s, else the coarsest
    non-zero of minutes/hours/days with an 'in N' (future) or 'N ago' (past) frame. Pure math, no dependency."""
    secs = delta.total_seconds()
    if abs(secs) < 60:
        return "just now"
    ago = secs >= 0  # now is AFTER ts -> ts is in the past
    m = int(abs(secs) // 60)
    if m < 60:
        n, unit = m, "m"
    elif m < 1440:
        n, unit = m // 60, "h"
    else:
        n, unit = m // 1440, "d"
    return f"{n}{unit} ago" if ago else f"in {n}{unit}"


def to_local_display_hybrid(ts: str | None, zone: tzinfo, *, now: datetime) -> str:
    """`to_local_display`, and how far it is from now: `2026-06-08 16:00 CEST (in 3h)`."""
    at = _aware_utc(ts)
    return f"{to_local_display(ts, zone)} ({_relative_fragment(now - at)})" if at else ""


def to_local_input(ts: str | None, zone: tzinfo) -> str:
    """A stored time as an <input type=datetime-local> takes it, which knows no zone. "" for a text that is no time."""
    at = _aware_utc(ts)
    return at.astimezone(zone).strftime("%Y-%m-%dT%H:%M") if at else ""


def local_input_to_utc_z(typed: str, zone: tzinfo) -> str:
    """What was typed into such an input, as it is stored. A time that names its own zone keeps its meaning, and a text that
    is no time comes back as it is, for the action to refuse. Of the hour that the end of summer time repeats, it is the
    first."""
    typed = typed.strip()
    try:
        at = datetime.fromisoformat(typed.replace("Z", "+00:00"))
    except ValueError:
        return typed
    return iso_z(at if at.tzinfo else at.replace(tzinfo=zone))
