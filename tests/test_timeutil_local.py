"""Times are stored in UTC, and shown and typed in the operator's zone, which every helper is handed."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from fanops.timeutil import (
    local_input_to_utc_z,
    operator_local_day,
    to_local_display,
    to_local_display_hybrid,
    to_local_input,
)

NEW_YORK, UTC_ZONE = ZoneInfo("America/New_York"), ZoneInfo("UTC")
NOON = "2026-06-29T12:00:00Z"
NO_TIME = [None, "", "   ", "not-a-time", 123, "2026-13-99"]


def test_a_time_is_shown_in_the_operators_zone():
    assert to_local_display(NOON, NEW_YORK) == "2026-06-29 08:00 EDT"
    assert to_local_display(NOON, UTC_ZONE) == "2026-06-29 12:00 UTC"
    assert to_local_input(NOON, NEW_YORK) == "2026-06-29T08:00"  # an <input type=datetime-local> knows no zone
    assert to_local_input("2026-06-29T12:00:00", NEW_YORK) == "2026-06-29T08:00"  # stored without one, it is UTC


@pytest.mark.parametrize("bad", NO_TIME)
def test_a_text_that_is_no_time_shows_nothing(bad):
    assert to_local_display(bad, NEW_YORK) == to_local_input(bad, NEW_YORK) == ""
    assert to_local_display_hybrid(bad, NEW_YORK, now=datetime(2026, 6, 8, tzinfo=UTC)) == ""
    assert operator_local_day(bad, NEW_YORK) is None


def test_the_day_is_the_operators():
    assert operator_local_day("2026-01-02T03:30:00Z", NEW_YORK) == "2026-01-01"
    assert operator_local_day(datetime(2026, 1, 2, 3, 30, tzinfo=UTC), UTC_ZONE) == "2026-01-02"


def test_what_is_typed_is_in_the_operators_zone():
    assert local_input_to_utc_z("2026-07-01T09:00", NEW_YORK) == "2026-07-01T13:00:00Z"
    assert local_input_to_utc_z("2026-06-08T14:00:00Z", NEW_YORK) == "2026-06-08T14:00:00Z"  # it names its own
    assert local_input_to_utc_z("2026-06-08T16:00:00+02:00", NEW_YORK) == "2026-06-08T14:00:00Z"
    assert local_input_to_utc_z("not-a-time", NEW_YORK) == "not-a-time"  # the action refuses it
    assert local_input_to_utc_z("  ", NEW_YORK) == ""


@pytest.mark.parametrize("zone", [NEW_YORK, UTC_ZONE])
@pytest.mark.parametrize("z", ["2026-06-08T14:00:00Z", "2099-01-01T00:00:00Z", "2026-12-31T23:59:00Z"])
def test_there_and_back_is_the_same_time(z, zone):
    assert local_input_to_utc_z(to_local_input(z, zone), zone) == z


@pytest.mark.parametrize(
    ("when", "far"),
    [
        ("2026-06-08T15:00:00Z", "in 3h"),
        ("2026-06-06T12:00:00Z", "2d ago"),
        ("2026-06-08T12:00:30Z", "just now"),
        ("2026-06-08T11:59:30Z", "just now"),
    ],
)
def test_how_far_it_is_stands_behind_it(when, far):
    said = to_local_display_hybrid(when, NEW_YORK, now=datetime(2026, 6, 8, 12, tzinfo=UTC))
    assert said == f"{to_local_display(when, NEW_YORK)} ({far})"
