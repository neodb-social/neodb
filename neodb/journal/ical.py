"""iCalendar (RFC 5545) for events, written by hand."""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.text import Truncator

from .models import Event, EventStatus

ICAL_MEDIA_TYPE = "text/calendar; charset=utf-8"
_LINE_OCTETS = 75
# a calendar shows a part of a long description; the event page has all
_DESCRIPTION_CHARS = 2000
_STATUS = {
    EventStatus.CONFIRMED: "CONFIRMED",
    EventStatus.TENTATIVE: "TENTATIVE",
    EventStatus.CANCELLED: "CANCELLED",
}


def escape_text(text: str) -> str:
    """A TEXT value: backslash, semicolon, comma and line breaks escaped."""
    text = text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return text.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")


def fold(line: str) -> str:
    """Split a content line after 75 octets, never within a character; each
    continuation starts with a space, which counts in its 75 octets."""
    data = line.encode()
    parts: list[bytes] = []
    limit = _LINE_OCTETS
    while len(data) > limit:
        cut = limit
        # a UTF-8 continuation byte is 10xxxxxx
        while data[cut] & 0xC0 == 0x80:
            cut -= 1
        parts.append(data[:cut])
        data = data[cut:]
        limit = _LINE_OCTETS - 1
    parts.append(data)
    return "\r\n ".join(p.decode() for p in parts)


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _location(event: Event) -> str:
    parts = [event.venue_name, event.venue_address, event.online_url]
    return ", ".join(p for p in parts if p)


def vevent(event: Event, stamp: datetime) -> list[str]:
    """The lines of one VEVENT; UID and SEQUENCE let a calendar update it."""
    lines = [
        "BEGIN:VEVENT",
        f"UID:{event.uuid}@{settings.SITE_DOMAIN}",
        f"SEQUENCE:{event.sequence}",
        f"DTSTAMP:{_utc(stamp)}",
        f"CREATED:{_utc(event.created_time)}",
        f"LAST-MODIFIED:{_utc(event.edited_time)}",
    ]
    if event.all_day:
        end = event.last_date + timedelta(days=1)
        lines.append(f"DTSTART;VALUE=DATE:{event.first_date:%Y%m%d}")
        lines.append(f"DTEND;VALUE=DATE:{end:%Y%m%d}")
    else:
        lines.append(f"DTSTART:{_utc(event.start_time)}")
        if event.end_time:
            lines.append(f"DTEND:{_utc(event.end_time)}")
    lines.append(f"SUMMARY:{escape_text(event.title)}")
    description = Truncator(event.plain_content).chars(_DESCRIPTION_CHARS)
    if description:
        lines.append(f"DESCRIPTION:{escape_text(description)}")
    location = _location(event)
    if location:
        lines.append(f"LOCATION:{escape_text(location)}")
    place = event.shown_place
    if place is not None and place.has_coordinates:
        # RFC 5545 asks for at most six decimals
        lines.append(f"GEO:{place.latitude:.6f};{place.longitude:.6f}")
    lines.append(f"URL:{event.absolute_url}")
    lines.append(f"STATUS:{_STATUS[EventStatus(event.status)]}")
    lines.append("END:VEVENT")
    return lines


def calendar(events: Iterable[Event], name: str = "") -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:-//NeoDB//{settings.SITE_DOMAIN}//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    if name:
        lines.append(f"X-WR-CALNAME:{escape_text(name)}")
    stamp = timezone.now()
    for event in events:
        lines += vevent(event, stamp)
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)
