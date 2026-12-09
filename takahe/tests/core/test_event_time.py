import datetime
from zoneinfo import ZoneInfo

import pytest

from core.event_time import (
    LONGEST_EVENT,
    NO_START_KEPT,
    event_over_at,
    parse_time,
    read_event_times,
)

UTC = datetime.UTC


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-12T19:00:00-05:00", datetime.datetime(2026, 12, 13, 0, tzinfo=UTC)),
        ("2026-12-12T19:00:00", datetime.datetime(2026, 12, 12, 19, tzinfo=UTC)),
        (
            "2026-12-12T19:00:00.123Z",
            datetime.datetime(2026, 12, 12, 19, 0, 0, 123000, tzinfo=UTC),
        ),
        (
            ["2026-12-12T19:00:00Z", "2027-01-01T00:00:00Z"],
            datetime.datetime(2026, 12, 12, 19, tzinfo=UTC),
        ),
        ("next saturday", None),
        (42, None),
        (None, None),
        ([], None),
        # too near the ends of the calendar to compute with
        ("0001-01-01T00:00:00+05:00", None),
        ("9999-12-31T23:00:00-05:00", None),
    ],
)
def test_parse_time(value, expected):
    assert parse_time(value) == expected


def test_read_event_times():
    times = read_event_times(
        {
            "startTime": "2026-12-12T19:00:00-05:00",
            "endTime": "2026-12-13T02:00:00Z",
            "timezone": "Asia/Tokyo",
        }
    )
    assert times is not None
    tokyo = ZoneInfo("Asia/Tokyo")
    assert times.start == datetime.datetime(2026, 12, 13, 9, tzinfo=tokyo)
    assert times.start.tzinfo == tokyo
    assert times.end == datetime.datetime(2026, 12, 13, 11, tzinfo=tokyo)
    assert times.end_shown and not times.all_day
    # an end not after the start is none; an unknown zone keeps the offset
    times = read_event_times(
        {
            "startTime": "2026-12-12T19:00:00-05:00",
            "endTime": "2026-12-12T18:00:00-05:00",
            "timezone": "Nowhere/City",
        }
    )
    assert times is not None
    assert times.end is None and times.zone is None
    assert times.start.utcoffset() == datetime.timedelta(hours=-5)
    # without a zone, the day of UTC, as NeoDB stores the event
    assert times.over_at == datetime.datetime(2026, 12, 13, 23, 59, 59, tzinfo=UTC)
    assert read_event_times({"startTime": "soon"}) is None


def test_over_at_all_day_and_hidden_end():
    tokyo = ZoneInfo("Asia/Tokyo")
    # all day: the midnight after the last day as written
    times = read_event_times(
        {
            "startTime": "2026-12-12T00:00:00+09:00",
            "endTime": "2026-12-13T23:59:59+09:00",
            "isAllDayEvent": True,
        }
    )
    assert times is not None
    assert times.over_at == datetime.datetime(2026, 12, 14, tzinfo=UTC)
    times = read_event_times(
        {
            "startTime": "2026-12-12T00:00:00+09:00",
            "isAllDayEvent": True,
            "timezone": "Asia/Tokyo",
        }
    )
    assert times is not None
    assert times.over_at == datetime.datetime(2026, 12, 13, tzinfo=tokyo)
    # an end that is not shown counts as none
    times = read_event_times(
        {
            "startTime": "2026-12-12T19:00:00+09:00",
            "endTime": "2026-12-20T00:00:00+09:00",
            "displayEndTime": False,
            "timezone": "Asia/Tokyo",
        }
    )
    assert times is not None
    assert times.over_at == datetime.datetime(2026, 12, 12, 23, 59, 59, tzinfo=tokyo)


def test_event_over_at_caps():
    created = datetime.datetime(2026, 1, 1, tzinfo=UTC)
    start = datetime.datetime(2026, 2, 1, tzinfo=UTC)
    far = {"startTime": start.isoformat(), "endTime": "8000-01-01T00:00:00Z"}
    # shown as it is, kept from a prune only for LONGEST_EVENT
    times = read_event_times(far)
    assert times is not None and times.over_at.year == 8000
    assert event_over_at(far, created) == start + LONGEST_EVENT
    assert event_over_at({}, created) == created + NO_START_KEPT
    assert event_over_at({}, None) is None
    later = {"startTime": "2030-01-01T00:00:00Z"}
    assert event_over_at(later, created) == created + NO_START_KEPT
