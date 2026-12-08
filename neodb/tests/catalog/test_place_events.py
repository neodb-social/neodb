from datetime import date
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from catalog.models import (
    Exhibition,
    Performance,
    PerformanceProduction,
    Place,
    PlaceEvents,
    PlaceKind,
)
from catalog.models.place_events import PAST_EVENTS_SHOWN

TODAY = date(2026, 6, 15)


def _place(title: str, **kwargs) -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _exhibition(title: str, **kwargs) -> Exhibition:
    return Exhibition.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _show(title: str, **kwargs) -> Performance:
    return Performance.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _production(title: str, **kwargs) -> PerformanceProduction:
    return PerformanceProduction.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _titles(events: list) -> list[str]:
    return [e.item.display_title for e in events]


def _page(place: Place) -> str:
    with patch("catalog.models.place_events.timezone.localdate", return_value=TODAY):
        r = Client().get(place.url)
    assert r.status_code == 200
    return r.content.decode()


@pytest.mark.django_db(databases="__all__")
class TestPlaceEvents:
    def test_groups_and_order(self):
        venue = _place("Hall")
        _exhibition(
            "Ends soon",
            venue=venue,
            opening_date=date(2026, 1, 1),
            closing_date=date(2026, 6, 20),
        )
        _exhibition(
            "Ends later",
            venue=venue,
            opening_date=date(2026, 6, 1),
            closing_date=date(2026, 12, 1),
        )
        _exhibition("Next year", venue=venue, opening_date=date(2027, 2, 1))
        _exhibition(
            "Next month",
            venue=venue,
            opening_date=date(2026, 7, 1),
            closing_date=date(2026, 7, 9),
        )
        _exhibition(
            "Last year",
            venue=venue,
            opening_date=date(2025, 1, 1),
            closing_date=date(2025, 3, 1),
        )
        _exhibition("Closed in May", venue=venue, closing_date=date(2026, 5, 1))
        _exhibition("Opened long ago", venue=venue, opening_date=date(2020, 1, 1))
        _exhibition("No dates", venue=venue)
        # a free-text show date is read for its prefix
        _show("Open run", venue=venue, opening_date="2026-06")
        _show("Next season", venue=venue, opening_date="2026-09 (preview)")
        _show("Some time", venue=venue, opening_date="spring 2026")
        events = PlaceEvents.for_place(venue, TODAY)
        assert _titles(events.on_now) == ["Ends soon", "Ends later"]
        assert _titles(events.upcoming) == ["Next month", "Next season", "Next year"]
        assert _titles(events.past) == ["Closed in May", "Last year"]
        assert _titles(events.also_here) == [
            "No dates",
            "Open run",
            "Opened long ago",
            "Some time",
        ]
        assert not events.past_more

    def test_month_span(self):
        venue = _place("Hall")
        _production("June run", venue=venue, opening_date="2026-06")
        _production(
            "May run", venue=venue, opening_date="2026-05", closing_date="2026-05"
        )
        _production(
            "Running", venue=venue, opening_date="2026-05", closing_date="2026-06"
        )
        events = PlaceEvents.for_place(venue, TODAY)
        assert _titles(events.on_now) == ["♢ Running"]
        assert _titles(events.past) == ["♢ May run"]
        assert _titles(events.also_here) == ["♢ June run"]

    def test_skips_dead_items_and_listed_shows(self):
        venue = _place("Globe")
        _exhibition("Deleted", venue=venue, is_deleted=True)
        target = _exhibition("Target")
        _exhibition("Merged", venue=venue, merged_to_item=target)
        hamlet = _show("Hamlet", venue=venue)
        _production("2026", show=hamlet, venue=venue, opening_date="2026-01-01")
        _show("Macbeth", venue=venue)
        events = PlaceEvents.for_place(venue, TODAY)
        assert _titles(events.also_here) == ["Hamlet 2026", "Macbeth"]
        assert not (events.on_now or events.upcoming or events.past)

    def test_past_is_capped(self):
        venue = _place("Hall")
        for i in range(PAST_EVENTS_SHOWN + 2):
            _exhibition(
                f"Old {i:02d}",
                venue=venue,
                opening_date=date(2020, 1, 1),
                closing_date=date(2020, 1, i + 1),
            )
        events = PlaceEvents.for_place(venue, TODAY)
        assert events.past_count == PAST_EVENTS_SHOWN + 2
        assert len(events.past) == PAST_EVENTS_SHOWN
        assert events.past[0].item.display_title == f"Old {PAST_EVENTS_SHOWN + 1:02d}"
        html = _page(venue)
        assert f"Only the most recent {PAST_EVENTS_SHOWN} are shown." in html

    def test_area_reads_three_levels(self):
        country = _place("Country", kind=PlaceKind.COUNTRY)
        city = _place("City", kind=PlaceKind.CITY, within=country)
        district = _place("District", kind=PlaceKind.DISTRICT, within=city)
        venue = _place("Venue", within=district)
        room = _place("Room", within=venue)
        _exhibition("At the city", venue=city)
        _exhibition("At the venue", venue=venue)
        _exhibition("In the room", venue=room)
        events = PlaceEvents.for_place(city, TODAY)
        assert _titles(events.also_here) == [
            "At the city",
            "At the venue",
            "In the room",
        ]
        by_title = {e.item.display_title: e for e in events.also_here}
        assert by_title["At the city"].venue is None
        assert by_title["At the venue"].venue == venue
        events = PlaceEvents.for_place(country, TODAY)
        # the room is four levels down
        assert _titles(events.also_here) == ["At the city", "At the venue"]

    def test_area_skips_dead_places_and_stored_cycles(self):
        city = _place("City", kind=PlaceKind.CITY)
        gone = _place("Gone", within=city, is_deleted=True)
        _exhibition("At a deleted place", venue=gone)
        loop = _place("Loop", within=city)
        Place.objects.filter(pk=city.pk).update(within=loop)
        _exhibition("In the loop", venue=loop)
        events = PlaceEvents.for_place(Place.objects.get(pk=city.pk), TODAY)
        assert _titles(events.also_here) == ["In the loop"]


@pytest.mark.django_db(databases="__all__")
class TestPlaceEventsPage:
    def test_venue_page(self):
        venue = _place("Hall")
        _exhibition(
            "Now",
            venue=venue,
            opening_date=date(2026, 6, 1),
            closing_date=date(2026, 6, 30),
        )
        _exhibition("Soon", venue=venue, opening_date=date(2026, 9, 1))
        _exhibition("Before", venue=venue, closing_date=date(2026, 1, 1))
        _show("Always", venue=venue)
        html = _page(venue)
        assert "<h5>On now</h5>" in html
        assert "<h5>Upcoming</h5>" in html
        assert "<h5>Past</h5>" in html
        assert "<h5>Also here</h5>" in html
        assert "2026-06-01 ~ 2026-06-30" in html
        assert "~ 2026-01-01" in html
        positions = [html.index(t) for t in ("On now", "Upcoming", "Past", "Also here")]
        assert positions == sorted(positions)

    def test_city_page_and_empty_sections(self):
        city = _place("City", kind=PlaceKind.CITY)
        venue = _place("Hall", within=city)
        _exhibition("Soon", venue=venue, opening_date=date(2026, 9, 1))
        html = _page(city)
        assert "<h5>Upcoming</h5>" in html
        assert f'<a href="{venue.url}">Hall</a></small>' in html
        for heading in ("On now", "Past", "Also here"):
            assert f"<h5>{heading}</h5>" not in html
        html = _page(_place("Empty"))
        assert "<h5>Upcoming</h5>" not in html

    def test_query_count_does_not_grow(self):
        def queries(n: int) -> int:
            city = _place(f"City {n}", kind=PlaceKind.CITY)
            for i in range(n):
                hall = _place(f"Hall {n}-{i}", within=city)
                room = _place(f"Room {n}-{i}", within=hall)
                _exhibition(
                    f"Exhibition {n}-{i}", venue=room, opening_date=date(2026, 9, 1)
                )
                show = _show(f"Show {n}-{i}", venue=hall)
                _production(
                    f"Run {n}-{i}", show=show, venue=hall, opening_date="2026-06"
                )
                _show(f"Other show {n}-{i}", venue=hall)
            with CaptureQueriesContext(connection) as ctx:
                html = _page(city)
            assert html.count("<li>") >= 3 * n
            return len(ctx.captured_queries)

        assert queries(2) == queries(6)
