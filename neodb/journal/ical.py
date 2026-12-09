"""iCalendar (RFC 5545) for events, written by hand."""

import logging
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.text import Truncator

from .models import Event, EventStatus

logger = logging.getLogger(__name__)

ICAL_MEDIA_TYPE = "text/calendar; charset=utf-8"
_LINE_OCTETS = 75
# a calendar shows a part of a long description; the event page has all
_DESCRIPTION_CHARS = 2000
_STATUS = {
    EventStatus.CONFIRMED: "CONFIRMED",
    EventStatus.TENTATIVE: "TENTATIVE",
    EventStatus.CANCELLED: "CANCELLED",
}


# control characters that a TEXT value may not hold, of which a peer may send
# any; line breaks are escaped instead
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def escape_text(text: str) -> str:
    """A TEXT value: backslash, semicolon, comma and line breaks escaped,
    other control characters dropped."""
    text = _CONTROL.sub("", text)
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


def _date(value: date) -> str:
    # strftime does not pad a year before 1000 on every platform
    return f"{value.year:04d}{value.month:02d}{value.day:02d}"


def _utc(value: datetime) -> str:
    value = value.astimezone(UTC)
    return f"{_date(value)}T{value.hour:02d}{value.minute:02d}{value.second:02d}Z"


def _location(event: Event) -> str:
    parts = [event.venue_name, event.venue_address, event.online_url]
    return ", ".join(p for p in parts if p)


def _uri(value: str | None) -> str | None:
    """A URI that a content line can hold: http or https, with no space or
    control character, as a peer's link may have."""
    if not value or not value.startswith(("https://", "http://")):
        return None
    if _CONTROL.search(value) or any(c.isspace() for c in value):
        return None
    return value


def vevent(
    event: Event, stamp: datetime, uid: str | None = None, url: str | None = None
) -> list[str]:
    """The lines of one VEVENT; UID and SEQUENCE let a calendar update it.
    ``uid`` and ``url`` replace those of the event page, for a peer's event."""
    lines = [
        "BEGIN:VEVENT",
        f"UID:{escape_text(uid or f'{event.uuid}@{settings.SITE_DOMAIN}')}",
        f"SEQUENCE:{event.sequence}",
        f"DTSTAMP:{_utc(stamp)}",
        f"CREATED:{_utc(event.created_time)}",
        f"LAST-MODIFIED:{_utc(event.edited_time)}",
    ]
    if event.all_day:
        end = event.last_date + timedelta(days=1)
        lines.append(f"DTSTART;VALUE=DATE:{_date(event.first_date)}")
        lines.append(f"DTEND;VALUE=DATE:{_date(end)}")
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
    link = _uri(url) if uid else event.absolute_url
    if link:
        lines.append(f"URL:{link}")
    lines.append(f"STATUS:{_STATUS[EventStatus(event.status)]}")
    lines.append("END:VEVENT")
    return lines


def calendar(
    events: Iterable[Event | tuple[Event, str | None, str | None]], name: str = ""
) -> str:
    """A calendar of events, each an Event, or an Event with the UID and URL
    of a peer's event (see vevent)."""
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
    for entry in events:
        try:
            if isinstance(entry, tuple):
                lines += vevent(entry[0], stamp, entry[1], entry[2])
            else:
                lines += vevent(entry, stamp)
        except Exception:
            # one event that cannot be written leaves out only it
            event = entry[0] if isinstance(entry, tuple) else entry
            logger.exception(f"unable to write {event.uuid or event.title!r}")
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)
