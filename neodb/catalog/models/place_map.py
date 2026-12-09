"""What a map of places shows: points of public catalog data, as GeoJSON.

The page holds the points; the map library, the style and the tiles load in
the browser only when the visitor asks for the map.
"""

import math
from dataclasses import dataclass
from typing import Any

from django.db.models import Avg, Count
from django.db.models.functions import Cos, Radians, Sin
from django.utils.translation import gettext as _

from common.models import SiteConfig

from .place import Place, PlaceKind, distance_expression

# points on the map of an area, at most
AREA_MAP_LIMIT = 200
AREA_KINDS = (
    PlaceKind.COUNTRY,
    PlaceKind.REGION,
    PlaceKind.CITY,
    PlaceKind.DISTRICT,
)
# a page in the dark theme uses the dark style of the same free service
_OPENFREEMAP_STYLES = "https://tiles.openfreemap.org/styles/"
_OPENFREEMAP_DARK_STYLES = ("dark", "fiord")
# the UMD build makes its worker from a blob of the page, so the worker
# keeps working when the library comes through the site's own CDN proxy
MAPLIBRE_VERSION = "5.24.1"


def map_style_url() -> str:
    return (SiteConfig.system.map_style_url or "").strip()


def dark_style_url(style: str) -> str:
    if not style.startswith(_OPENFREEMAP_STYLES):
        return ""
    if style.rstrip("/").rsplit("/", 1)[-1] in _OPENFREEMAP_DARK_STYLES:
        return ""
    return _OPENFREEMAP_STYLES + "dark"


def maplibre_urls(cdn_url: str) -> tuple[str, str]:
    base = f"{cdn_url}/npm/maplibre-gl@{MAPLIBRE_VERSION}/dist/maplibre-gl"
    return f"{base}.js", f"{base}.css"


def place_feature(place: Place, link: bool = True) -> dict[str, Any]:
    return {
        "type": "Feature",
        "geometry": {
            "type": "Point",
            "coordinates": [place.longitude, place.latitude],
        },
        "properties": {
            "title": place.display_title,
            "url": place.url if link else "",
            "kind": place.display_kind,
        },
    }


@dataclass
class PlaceMap:
    features: list[dict[str, Any]]
    # places with coordinates before the cap
    total: int
    label: str

    @property
    def shown(self) -> int:
        return len(self.features)

    @property
    def capped(self) -> bool:
        return self.total > len(self.features)

    @property
    def geojson(self) -> dict[str, Any]:
        return {"type": "FeatureCollection", "features": self.features}

    @classmethod
    def of_places(
        cls, places: list[Place], label: str, link: bool = True
    ) -> "PlaceMap | None":
        """A point for each place with coordinates; None with none, or with
        maps turned off."""
        if not map_style_url():
            return None
        features = [place_feature(p, link) for p in places if p.has_coordinates]
        return cls(features, len(features), label) if features else None

    @classmethod
    def of_linked_place(cls, place: Place | None) -> "PlaceMap | None":
        """The map of a page that tells of a place, as an event or a
        check-in: its point, linked to its page."""
        if place is None or place.is_deleted or place.merged_to_item_id:
            return None
        label = _("Map of {name}").format(name=place.display_title)
        return cls.of_places([place], label)

    @classmethod
    def of_place(cls, place: Place) -> "PlaceMap | None":
        """The map of a place page: the places directly within an area that
        have coordinates, else the place itself."""
        if not map_style_url():
            return None
        label = _("Map of {name}").format(name=place.display_title)
        if place.kind in AREA_KINDS:
            area = cls._of_area(place, label)
            if area:
                return area
        return cls.of_places([place], label, link=False)

    @classmethod
    def _of_area(cls, place: Place, label: str) -> "PlaceMap | None":
        children = place.contained_places_qs().filter(
            latitude__isnull=False, longitude__isnull=False
        )
        stats = children.aggregate(
            n=Count("pk"),
            lat=Avg("latitude"),
            sin=Avg(Sin(Radians("longitude"))),
            cos=Avg(Cos(Radians("longitude"))),
        )
        total = stats["n"] or 0
        if not total:
            return None
        if total > AREA_MAP_LIMIT:
            # the nearest to the centre of the area, which is its own point
            # or the mean of the points within, on the circle for longitude
            if place.has_coordinates:
                lat, lon = place.latitude, place.longitude
            else:
                lat = stats["lat"]
                lon = math.degrees(math.atan2(stats["sin"], stats["cos"]))
            assert lat is not None and lon is not None
            children = children.annotate(
                distance=distance_expression(lat, lon)
            ).order_by("distance", "pk")
        else:
            children = children.order_by("pk")
        features = [place_feature(p) for p in children[:AREA_MAP_LIMIT]]
        return cls(features, total, label)
