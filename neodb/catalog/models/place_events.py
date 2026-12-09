"""What is held at a place: its exhibitions and shows, and the events of
members there, grouped by date."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any

from django.db.models import Exists, OuterRef, Q, QuerySet, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, NullIf
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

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

# a place has no time zone here, so an event counts as on while its dates hold
# today anywhere on Earth: from UTC-12 to UTC+14
_EARLIEST_ZONE = dt_timezone(timedelta(hours=-12))
_LATEST_ZONE = dt_timezone(timedelta(hours=14))


def today_bounds(now: datetime | None = None) -> tuple[date, date]:
    """The earliest and the latest date that is today somewhere on Earth."""
    now = now or timezone.now()
    return now.astimezone(_EARLIEST_ZONE).date(), now.astimezone(_LATEST_ZONE).date()


def _date_text(value: Any) -> str:
    if isinstance(value, date):
        return value.isoformat()
    return value.strip() if isinstance(value, str) else ""


# reads the events of members at the places of the given ids that the viewer
# may see, at a time; it lives in the journal app
MemberEventsLoader = Callable[[list[int], datetime], Iterable[Any]]


@dataclass
class PlaceEvent:
    item: Item | None
    start: date | None
    end: date | None
    venue: Place | None
    # the journal Event of a member, instead of an item
    piece: Any = None

    @property
    def _item(self) -> Item:
        assert self.item is not None
        return self.item

    @property
    def url(self) -> str:
        return self.piece.url if self.piece is not None else self._item.url

    @property
    def title(self) -> str:
        if self.piece is not None:
            return self.piece.title
        return self._item.display_title

    @property
    def organizer(self) -> Any:
        return self.piece.owner if self.piece is not None else None

    @property
    def start_ts(self) -> float:
        return self.piece.start_time.timestamp() if self.piece is not None else 0

    @property
    def kind(self) -> str:
        if self.piece is not None:
            return str(_("event"))
        if isinstance(self.item, Exhibition):
            return self.item.display_kind
        return str(_("performance"))

    @property
    def period(self) -> str:
        if self.piece is not None:
            return self.piece.when_text(timezone.get_current_timezone())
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
    def for_place(
        cls,
        place: Place,
        now: datetime | None = None,
        member_events: MemberEventsLoader | None = None,
    ) -> "PlaceEvents":
        """The events at a place and at the places within it.

        Each level of places within costs one query and each event type one
        more, so the count does not grow with the number of events. The
        events of members come from ``member_events``, by their exact times.
        """
        return cls.at_venues(area_venues(place), place.pk, now, member_events)

    @classmethod
    def at_venues(
        cls,
        venues: dict[int, Place],
        home_pk: int | None = None,
        now: datetime | None = None,
        member_events: MemberEventsLoader | None = None,
    ) -> "PlaceEvents":
        """The events at the places of ``venues``, by their ids; an event at
        the place of ``home_pk`` does not repeat its name."""
        now = now or timezone.now()
        earliest, latest = today_bounds(now)
        events = []
        for item in _read_events(list(venues)):
            venue_id = item.venue_id
            venue = venues.get(venue_id) if venue_id and venue_id != home_pk else None
            start, end = date_range(item.opening_date, item.closing_date)
            events.append(PlaceEvent(item, start, end, venue))
        r = cls()
        for e in events:
            # past once it has ended everywhere, upcoming until it has
            # started somewhere
            if e.end and e.end < earliest:
                r.past.append(e)
            elif e.start and e.start > latest:
                r.upcoming.append(e)
            elif e.start and e.end:
                r.on_now.append(e)
            else:
                r.also_here.append(e)
        for piece in member_events(list(venues), now) if member_events else []:
            venue_id = piece.place_id
            venue = venues.get(venue_id) if venue_id != home_pk else None
            e = PlaceEvent(None, piece.first_date, piece.last_date, venue, piece)
            if piece.is_over(now):
                r.past.append(e)
            elif piece.start_time > now:
                r.upcoming.append(e)
            else:
                r.on_now.append(e)
        r.on_now.sort(key=lambda e: (e.end, e.start_ts, e.title))
        r.upcoming.sort(key=lambda e: (e.start, e.start_ts, e.title))
        r.past.sort(key=lambda e: (e.end, e.start or e.end, e.start_ts), reverse=True)
        r.also_here.sort(key=lambda e: e.title)
        r.past_count, r.past = len(r.past), r.past[:PAST_EVENTS_SHOWN]
        r.also_here_count = len(r.also_here)
        r.also_here = r.also_here[:UNDATED_EVENTS_SHOWN]
        return r

    def __bool__(self) -> bool:
        return bool(self.on_now or self.upcoming or self.past or self.also_here)


def area_venues(place: Place) -> dict[int, Place]:
    """The place and the live places within it, a few levels down."""
    venues = {place.pk: place}
    level = [place.pk]
    for _depth in range(EVENT_AREA_DEPTH):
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
