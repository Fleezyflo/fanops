"""Lock in the consolidated ISO helpers (audit (i)). These guard the exact behaviors the
callers (crosspost / tagging / post.run / pipeline) relied on before the dedup."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from fanops.timeutil import iso_z, parse_iso


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("2026-06-04T12:30:00Z", id="trailing_z"),
        pytest.param("2026-06-04T12:30:00+00:00", id="explicit_offset"),
    ],
)
def test_parse_iso_accepts_both_utc_spellings(text):
    dt = parse_iso(text)
    assert dt == datetime(2026, 6, 4, 12, 30, tzinfo=UTC)


def test_parse_iso_is_strict_on_garbage():
    # The three strict call sites fed it a known-present scheduled_time and expect a raise on junk
    # (only pipeline wraps it in a None/except guard). Keep that contract.
    with pytest.raises(ValueError):
        parse_iso("not-a-timestamp")


def test_iso_z_round_trips_and_uses_z_suffix():
    dt = datetime(2026, 6, 4, 12, 30, tzinfo=UTC)
    s = iso_z(dt)
    assert s == "2026-06-04T12:30:00Z"
    assert s.endswith("Z") and "+00:00" not in s
    assert parse_iso(s) == dt


def test_iso_z_normalizes_a_non_utc_offset_to_utc():
    # iso_z must convert to UTC first (the crosspost surface_time path depended on .astimezone).
    dt = datetime(2026, 6, 4, 14, 30, tzinfo=timezone(timedelta(hours=2)))
    assert iso_z(dt) == "2026-06-04T12:30:00Z"
