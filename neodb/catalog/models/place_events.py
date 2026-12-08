"""What is held at a place: its exhibitions and shows, grouped by date."""

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from django.db.models import Exists, OuterRef, Q, QuerySet, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, NullIf
from django.utils import timezone

from common.models import date_range

from .exhibition import Exhibition
from .item import Item
from .performance import Performance, PerformanceProduction
from .place import Place

# levels of places within a place whose events its page also lists
EVENT_AREA_DEPTH = 3
# places within an area whose events are read, at most
EVENT_AREA_VENUE_LIMIT = 500
# events read per type, those that end or open last first
EVENT_READ_LIMIT = 200
PAST_EVENTS_SHOWN = 10
UNDATED_EVENTS_SHOWN = 50

_LIVE = Q(is_deleted=False, merged_to_item__isnull=True)


def _date_text(value: Any) -> str:
    if isinstance(value, date):
        return value.isoformat()
    return value.strip() if isinstance(value, str) else ""


@dataclass
class PlaceEvent:
    item: Item
    start: date | None
    end: date | None
    venue: Place | None

    @property
    def period(self) -> str:
        opening = _date_text(getattr(self.item, "opening_date", None))
        closing = _date_text(getattr(self.item, "closing_date", None))
        if opening and closing:
            return f"{opening} ~ {closing}"
        return opening or (f"~ {closing}" if closing else "")


@dataclass
class PlaceEvents:
    on_now: list[PlaceEvent] = field(default_factory=list)
    upcoming: list[PlaceEvent] = field(default_factory=list)
    past: list[PlaceEvent] = field(default_factory=list)
    also_here: list[PlaceEvent] = field(default_factory=list)
    past_count: int = 0
    also_here_count: int = 0

    @property
    def past_shown(self) -> int:
        return len(self.past)

    @property
    def also_here_shown(self) -> int:
        return len(self.also_here)

    @property
    def past_more(self) -> bool:
        return self.past_count > len(self.past)

    @property
    def also_here_more(self) -> bool:
        return self.also_here_count > len(self.also_here)

    @classmethod
    def for_place(cls, place: Place, today: date | None = None) -> "PlaceEvents":
        """The events at a place and at the places within it.

        Each level of places within costs one query and each event type one
        more, so the count does not grow with the number of events.
        """
        today = today or timezone.localdate()
        venues = _venues(place)
        events = []
        for item in _read_events(list(venues)):
            # an event at the place itself does not repeat its name
            venue_id = item.venue_id
            venue = venues.get(venue_id) if venue_id and venue_id != place.pk else None
            start, end = date_range(item.opening_date, item.closing_date)
            events.append(PlaceEvent(item, start, end, venue))
        r = cls()
        for e in events:
            if e.start and e.end:
                if e.end < today:
                    r.past.append(e)
                elif e.start > today:
                    r.upcoming.append(e)
                else:
                    r.on_now.append(e)
            elif e.start and e.start > today:
                r.upcoming.append(e)
            elif e.end and e.end < today:
                r.past.append(e)
            else:
                r.also_here.append(e)
        r.on_now.sort(key=lambda e: (e.end, e.item.display_title))
        r.upcoming.sort(key=lambda e: (e.start, e.item.display_title))
        r.past.sort(key=lambda e: (e.end, e.start or e.end), reverse=True)
        r.also_here.sort(key=lambda e: e.item.display_title)
        r.past_count, r.past = len(r.past), r.past[:PAST_EVENTS_SHOWN]
        r.also_here_count = len(r.also_here)
        r.also_here = r.also_here[:UNDATED_EVENTS_SHOWN]
        return r

    def __bool__(self) -> bool:
        return bool(self.on_now or self.upcoming or self.past or self.also_here)


def _venues(place: Place) -> dict[int, Place]:
    """The place and the live places within it, a few levels down."""
    venues = {place.pk: place}
    level = [place.pk]
    for _ in range(EVENT_AREA_DEPTH):
        room = EVENT_AREA_VENUE_LIMIT - len(venues) + 1
        if not level or room <= 0:
            break
        children = list(
            Place.objects.filter(_LIVE, within_id__in=level)
            .exclude(pk__in=list(venues))
            .order_by("pk")[:room]
        )
        venues.update({p.pk: p for p in children})
        level = [p.pk for p in children]
    return venues


def _text_date(key: str) -> NullIf:
    return NullIf(KT(f"metadata__{key}"), Value(""))


def _read_events(
    venue_ids: list[int],
) -> list[Exhibition | Performance | PerformanceProduction]:
    exhibitions: QuerySet[Exhibition] = Exhibition.objects.filter(
        _LIVE, venue_id__in=venue_ids
    ).order_by(Coalesce("closing_date", "opening_date").desc(nulls_last=True), "-pk")
    shows_last = Coalesce(_text_date("closing_date"), _text_date("opening_date"))
    productions: QuerySet[PerformanceProduction] = (
        PerformanceProduction.objects.filter(_LIVE, venue_id__in=venue_ids)
        .select_related("show")
        .order_by(shows_last.desc(nulls_last=True), "-pk")
    )
    # a show is listed by its productions here, when it has any
    listed_run = PerformanceProduction.objects.filter(
        _LIVE, show_id=OuterRef("pk"), venue_id__in=venue_ids
    )
    performances: QuerySet[Performance] = (
        Performance.objects.filter(_LIVE, venue_id__in=venue_ids)
        .exclude(Exists(listed_run))
        .order_by(shows_last.desc(nulls_last=True), "-pk")
    )
    return [
        *exhibitions[:EVENT_READ_LIMIT],
        *productions[:EVENT_READ_LIMIT],
        *performances[:EVENT_READ_LIMIT],
    ]
