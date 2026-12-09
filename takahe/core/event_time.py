"""The times, status and join mode of an ActivityStreams Event, read the same
way by Takahē and NeoDB (neodb/common/event_time.py links to this file)."""

import datetime
import json
import re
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


_EVENT_STATUSES = {
    "EventScheduled",
    "EventTentative",
    "EventCancelled",
    "EventMovedOnline",
    "EventPostponed",
    "EventRescheduled",
}
_ICAL_EVENT_STATUSES = {
    "CONFIRMED": "EventScheduled",
    "TENTATIVE": "EventTentative",
    "CANCELLED": "EventCancelled",
}


def ap_event_status(obj: dict[str, Any]) -> str:
    """The FEP-8a8e status of an AS Event, from eventStatus or from the
    iCalendar status that Mobilizon sends; "" when it tells none."""
    value = obj.get("eventStatus")
    value = (value[0] if value else None) if isinstance(value, list) else value
    if isinstance(value, dict):
        value = value.get("id")
    if isinstance(value, str):
        name = re.split(r"[/#:]", value)[-1]
        if name in _EVENT_STATUSES:
            return name
    for key in ("ical:status", "status"):
        value = obj.get(key)
        if isinstance(value, str) and value.upper() in _ICAL_EVENT_STATUSES:
            return _ICAL_EVENT_STATUSES[value.upper()]
    return ""


# joinMode as a sender's own context names it, which is how an inbox keeps
# it, and as it comes out of a relayed event read with the terms of Takahē,
# which give it the Mobilizon IRI
_JOIN_MODE_KEYS = (
    "joinMode",
    "mz:joinMode",
    "https://joinmobilizon.org/ns#joinMode",
    "https://mobilizon.org/ns#joinMode",
    "https://w3id.org/fep/8a8e/joinMode",
)
JOIN_MODES = frozenset({"free", "restricted", "invite", "external", "none"})
# the two ways peers answer an event
RSVP_JOIN = "join"
RSVP_ACCEPT = "accept"


def join_mode(obj: dict[str, Any]) -> str | None:
    """The FEP-8a8e joinMode of an event, lowercased: None when the event
    tells none, "" when it tells one that is not of FEP-8a8e."""
    for key in _JOIN_MODE_KEYS:
        if key not in obj:
            continue
        value = obj[key]
        value = (value[0] if value else None) if isinstance(value, list) else value
        if isinstance(value, dict):
            value = value.get("@value", value.get("@id", value.get("id")))
        if not isinstance(value, str):
            return ""
        name = re.split(r"[/#:]", value.strip())[-1].lower()
        return name if name in JOIN_MODES else ""
    return None


def rsvp_dialect(obj: dict[str, Any]) -> str | None:
    """How an event takes an answer: RSVP_JOIN (Join and Leave, as Mobilizon
    and Bonfire) for joinMode free, restricted or invite; RSVP_ACCEPT
    (Accept, TentativeAccept, Reject and Undo, as Friendica and Hubzilla)
    when it tells no joinMode; None when it takes none here: external, none
    or a mode that is not of FEP-8a8e, and for no event at all."""
    if not obj:
        return None
    mode = join_mode(obj)
    if mode is None:
        return RSVP_ACCEPT
    if mode in ("free", "restricted", "invite"):
        return RSVP_JOIN
    return None


def needs_approval(obj: dict[str, Any]) -> bool:
    """Whether the organizer accepts or declines each Join."""
    return join_mode(obj) in ("restricted", "invite")


def online_link(obj: dict[str, Any]) -> str | None:
    """The online link of an event: the url of a VirtualLocation, else the
    Link that Mobilizon and NeoDB name Website; None without one."""
    locations = obj.get("location")
    links = [
        loc.get("url")
        for loc in (locations if isinstance(locations, list) else [locations])
        if isinstance(loc, dict) and loc.get("type") == "VirtualLocation"
    ]
    attachments = obj.get("attachment")
    links += [
        a.get("href") or a.get("url")
        for a in (attachments if isinstance(attachments, list) else [attachments])
        if isinstance(a, dict)
        and a.get("type") == "Link"
        and a.get("name") == "Website"
    ]
    for link in links:
        link = first_str(link)
        if link and link.startswith(("https://", "http://")):
            return link
    return None


# how many places of an event are compared
_COMPARED_PLACES = 5


def _places(obj: dict[str, Any]) -> list[str]:
    """What tells the places of an event apart: the id or url, the name and
    the address of each, as JSON text."""
    locations = obj.get("location")
    places = []
    for loc in (locations if isinstance(locations, list) else [locations])[
        :_COMPARED_PLACES
    ]:
        if isinstance(loc, str):
            places.append(json.dumps([loc]))
        elif isinstance(loc, dict) and loc.get("type") != "VirtualLocation":
            ref = first_str(loc.get("id")) or first_str(loc.get("url")) or ""
            places.append(
                json.dumps(
                    [ref, loc.get("name"), loc.get("address")],
                    sort_keys=True,
                    default=str,
                )
            )
    return places


def _times(obj: dict[str, Any]) -> tuple[Any, ...] | None:
    times = read_event_times(obj)
    if times is None:
        return None
    return (
        times.start,
        times.end if times.end_shown or times.all_day else None,
        times.all_day,
    )


# what event_changes tells, in the order it tells it
EVENT_CHANGES = ("cancelled", "uncancelled", "time", "place", "online")


def merge_event_changes(old: Any, new: list[str]) -> list[str]:
    """The changes that one notification not seen yet tells, with those of a
    later version of the event added; of "cancelled" and "uncancelled", only
    the later one."""
    kept = [c for c in old if c in EVENT_CHANGES] if isinstance(old, list) else []
    if {"cancelled", "uncancelled"} & set(new):
        kept = [c for c in kept if c not in ("cancelled", "uncancelled")]
    merged = set(kept) | {c for c in new if c in EVENT_CHANGES}
    return [c for c in EVENT_CHANGES if c in merged]


def event_changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """What changed between two versions of an AS Event that those going to
    it need to know: "cancelled" or "uncancelled", "time" (start, shown end
    or all day), "place" (id, url, name or address of a place) and "online"
    (the online link). Times compare as instants, so another offset of the
    same time is no change; a change of the text alone gives none."""
    changes = []
    was = ap_event_status(old) == "EventCancelled"
    now = ap_event_status(new) == "EventCancelled"
    if was != now:
        changes.append("cancelled" if now else "uncancelled")
    if _times(old) != _times(new):
        changes.append("time")
    if _places(old) != _places(new):
        changes.append("place")
    if online_link(old) != online_link(new):
        changes.append("online")
    return changes


def takes_attendees(obj: dict[str, Any], now: datetime.datetime) -> bool:
    """Whether an event takes a new "going" or "maybe": not cancelled, and
    not over as NeoDB reads it (EventTimes.over_at)."""
    if ap_event_status(obj) == "EventCancelled":
        return False
    times = read_event_times(obj)
    return times is None or times.over_at > now
