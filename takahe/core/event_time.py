"""The times of an ActivityStreams Event, read the same way by Takahē and
NeoDB (neodb/common/event_time.py links to this file)."""

import datetime
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, available_timezones

# a prune counts an event as over at most this long after its start
LONGEST_EVENT = datetime.timedelta(days=31)
# without a usable start, an event post counts as over this long after it was
# made; a start further than this after the post is not usable either
NO_START_KEPT = datetime.timedelta(days=365)
# room for the arithmetic above on any time that is read
_MARGIN = datetime.timedelta(days=800)
_EARLIEST = datetime.datetime.min.replace(tzinfo=datetime.UTC) + _MARGIN
_LATEST = datetime.datetime.max.replace(tzinfo=datetime.UTC) - _MARGIN


def first_str(value: Any) -> str | None:
    value = value[0] if isinstance(value, list) and value else value
    return value if isinstance(value, str) else None


@lru_cache(maxsize=1)
def _zone_names() -> frozenset[str]:
    return frozenset(available_timezones())


def event_zone(value: Any) -> ZoneInfo | None:
    """The zone of an IANA name, else None."""
    name = first_str(value)
    return ZoneInfo(name) if name and name in _zone_names() else None


def parse_time(value: Any) -> datetime.datetime | None:
    """A time of an AS object, or the first of a list; one with no offset is
    UTC. None when it does not parse or lies too near the ends of the
    calendar to compute with."""
    text = first_str(value)
    if not text:
        return None
    try:
        when = datetime.datetime.fromisoformat(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.UTC)
        utc = when.astimezone(datetime.UTC)
    except ValueError, OverflowError:
        return None
    return when if _EARLIEST <= utc <= _LATEST else None


@dataclass(frozen=True)
class EventTimes:
    # in the zone of the event when it names one, else in its own offset
    start: datetime.datetime
    # after the start; None when there is none, or it is not after the start
    end: datetime.datetime | None
    zone: ZoneInfo | None
    all_day: bool
    # FEP-8a8e: false when the end is only there because one is required
    end_shown: bool

    @property
    def over_at(self) -> datetime.datetime:
        """When the event is over, as NeoDB keeps it (Event.ends_at): at its
        shown end, else at the end of its start day; an all-day event at the
        midnight after its last day as written. Days are those of the event
        zone, or of UTC when it names none, as NeoDB stores such an event."""
        zone = self.zone or datetime.UTC
        if self.all_day:
            last = (self.end or self.start).date()
            return datetime.datetime.combine(
                last + datetime.timedelta(days=1), datetime.time(0), zone
            )
        if self.end is not None and self.end_shown:
            return self.end
        day = self.start.astimezone(zone).date()
        return datetime.datetime.combine(day, datetime.time(23, 59, 59), zone)


def read_event_times(obj: dict[str, Any]) -> EventTimes | None:
    """The times of an AS Event; None without a start that can be read."""
    start = parse_time(obj.get("startTime"))
    if start is None:
        return None
    zone = event_zone(obj.get("timezone"))
    if zone is not None:
        start = start.astimezone(zone)
    end = parse_time(obj.get("endTime"))
    if end is not None:
        # one offset label covers the whole range
        end = end.astimezone(start.tzinfo)
        if end <= start:
            end = None
    return EventTimes(
        start=start,
        end=end,
        zone=zone,
        all_day=obj.get("isAllDayEvent") is True,
        end_shown=obj.get("displayEndTime") is not False,
    )


def event_over_at(
    obj: dict[str, Any], created: datetime.datetime | None
) -> datetime.datetime | None:
    """When the event of a post counts as over, for keeping it from a prune:
    as it is shown, but at most LONGEST_EVENT after its start. Without a
    usable start, NO_START_KEPT after ``created``; None when that is unknown
    too."""
    times = read_event_times(obj)
    if times is not None and (
        created is None or times.start <= created + NO_START_KEPT
    ):
        return min(times.over_at, times.start + LONGEST_EVENT)
    return created + NO_START_KEPT if created is not None else None
