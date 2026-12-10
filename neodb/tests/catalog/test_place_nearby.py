import math

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from catalog.models import Place
from catalog.models.place import EARTH_RADIUS_M, NEARBY_LIMIT_MAX, nearby_box

pytestmark = pytest.mark.django_db(databases="__all__")


def _place(title: str, lat: float | None, lon: float | None, **kwargs) -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": title}],
        latitude=lat,
        longitude=lon,
        **kwargs,
    )


def great_circle_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


def _titles(places: list[Place]) -> list[str]:
    return [p.display_title for p in places]


class TestNearbyBox:
    def test_plain(self):
        min_lat, max_lat, ranges = nearby_box(48.8, 2.3, 1000)
        assert min_lat < 48.8 < max_lat
        assert ranges is not None and len(ranges) == 1
        west, east = ranges[0]
        assert west < 2.3 < east
        # a degree of longitude is shorter than one of latitude away from
        # the equator
        assert (east - west) > (max_lat - min_lat)

    def test_antimeridian(self):
        _, _, ranges = nearby_box(0, 179.995, 5000)
        assert ranges is not None and len(ranges) == 2
        assert ranges[0][1] == 180.0 and ranges[1][0] == -180.0
        assert -180 < ranges[1][1] < -179.9
        _, _, ranges = nearby_box(0, -179.995, 5000)
        assert ranges is not None and len(ranges) == 2
        assert 179.9 < ranges[0][0] < 180

    def test_pole(self):
        min_lat, max_lat, ranges = nearby_box(89.99, 10, 5000)
        assert ranges is None
        assert max_lat == 90.0 and min_lat < 89.99
        min_lat, max_lat, ranges = nearby_box(-89.99, 10, 5000)
        assert ranges is None and min_lat == -90.0


class TestPlaceNearby:
    def test_order_distance_and_radius(self):
        _place("far", 48.8700, 2.3500)  # about 1.4 km north
        _place("near", 48.8590, 2.3500)
        _place("mid", 48.8650, 2.3500)
        _place("out", 48.9500, 2.3500)  # about 10 km
        places = Place.nearby(48.8574, 2.3500, 2000, 10)
        assert _titles(places) == ["near", "mid", "far"]
        assert 170 < places[0].distance < 180
        assert places[0].distance == pytest.approx(
            great_circle_m(48.8574, 2.35, 48.859, 2.35), rel=1e-6
        )
        assert _titles(Place.nearby(48.8574, 2.3500, 500, 10)) == ["near"]
        assert _titles(Place.nearby(48.8574, 2.3500, 20000, 2)) == ["near", "mid"]

    def test_radius_cap(self):
        # about 60 km north, beyond the cap of 50 km
        _place("away", 49.3974, 2.35)
        _place("inside", 49.2, 2.35)
        assert _titles(Place.nearby(48.8574, 2.35, 100_000, 10)) == ["inside"]

    def test_limit_cap(self):
        for i in range(NEARBY_LIMIT_MAX + 2):
            _place(f"p{i}", 10 + i * 0.0001, 10)
        assert len(Place.nearby(10, 10, 50_000, 500)) == NEARBY_LIMIT_MAX
        assert Place.nearby(10, 10, 50_000, 0) == []

    def test_bad_input(self):
        _place("p", 10, 10)
        assert Place.nearby(91, 10, 1000) == []
        assert Place.nearby(10, 181, 1000) == []
        assert Place.nearby(math.nan, 10, 1000) == []
        assert Place.nearby(10, 10, math.nan) == []
        assert Place.nearby(10, 10, math.inf) == []
        assert Place.nearby(10, 10, -1) == []

    def test_antimeridian(self):
        _place("east", -17.0, 179.995)
        _place("west", -17.0, -179.995)
        _place("other side", -17.0, 0)
        places = Place.nearby(-17.0, 179.999, 5000, 10)
        assert _titles(places) == ["east", "west"]
        assert places[1].distance < 1000
        assert _titles(Place.nearby(-17.0, -179.999, 5000, 10)) == ["west", "east"]

    def test_poles(self):
        _place("north a", 89.999, 0)
        _place("north b", 89.999, 180)
        _place("north c", 89.999, -90)
        _place("south", -89.999, 0)
        places = Place.nearby(89.9995, 45, 1000, 10)
        assert sorted(_titles(places)) == ["north a", "north b", "north c"]
        assert _titles(Place.nearby(-90, 0, 1000, 10)) == ["south"]

    def test_left_out(self):
        _place("no coordinates", None, None)
        deleted = _place("deleted", 1.0, 1.0)
        deleted.is_deleted = True
        deleted.save()
        merged = _place("merged", 1.0, 1.0)
        target = _place("target", 1.001, 1.0)
        merged.merge_to(target)
        here = _place("here", 1.0, 1.0)
        assert _titles(Place.nearby(1.0, 1.0, 2000, 10)) == ["here", "target"]
        assert _titles(Place.nearby(1.0, 1.0, 2000, 10, exclude_pk=here.pk)) == [
            "target"
        ]

    def test_query_count(self):
        for i in range(5):
            _place(f"p{i}", 20 + i * 0.001, 20)
        with CaptureQueriesContext(connection) as ctx:
            places = Place.nearby(20, 20, 2000, 10)
            assert [p.distance for p in places] == sorted(p.distance for p in places)
            _titles(places)
        assert len(ctx.captured_queries) == 1
