import builtins
import logging
import math
import re
from collections.abc import Iterable
from functools import cached_property
from typing import TYPE_CHECKING, Any, Self

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import F, FloatField, Q, Value
from django.db.models.expressions import CombinedExpression
from django.db.models.fields.json import KT
from django.db.models.functions import (
    ASin,
    Coalesce,
    Cos,
    Least,
    Power,
    Radians,
    Sin,
    Sqrt,
)
from django.utils.translation import gettext_lazy as _
from ninja import Field, Schema

from common.models import (
    COUNTRY_CODES,
    country_display_name,
    jsondata,
    normalize_country,
)

from .common import IdType, ItemCategory
from .item import (
    ExternalResource,
    ExternalResourceSchema,
    Item,
    ItemSchema,
    ItemType,
)

if TYPE_CHECKING:
    from journal.models import Event

    from .exhibition import Exhibition
    from .performance import Performance, PerformanceProduction

    EventQuerySet = (
        models.QuerySet[Exhibition]
        | models.QuerySet[Performance]
        | models.QuerySet[PerformanceProduction]
    )

logger = logging.getLogger(__name__)

# deepest within chain walked; real hierarchies stop well before this
_MAX_WITHIN_DEPTH = 20
# entries of "Places here" shown on a place page
CONTAINED_PLACES_LIMIT = 50
# events moved by a merge of their venue whose search entries are refreshed;
# above this the merge only logs, so it stays quick
MERGED_EVENTS_REINDEX_LIMIT = 300

OSM_BASE_URL = "https://www.openstreetmap.org/"

# mean radius of the Earth, in metres
EARTH_RADIUS_M = 6_371_008.8
NEARBY_RADIUS_MAX_M = 50_000
NEARBY_LIMIT_MAX = 100


class PlaceKind(models.TextChoices):
    COUNTRY = "country", _("country")
    REGION = "region", _("region")
    CITY = "city", _("city")
    DISTRICT = "district", _("district")
    VENUE = "venue", _("venue")


# kinds of places that can be near a point: never a country or a region
NEARBY_KINDS = (PlaceKind.CITY, PlaceKind.DISTRICT, PlaceKind.VENUE)
# what the nearby pages and "Near me" list: places one goes to
POINT_KINDS = (PlaceKind.VENUE,)


class PlaceType(models.TextChoices):
    CINEMA = "cinema", _("cinema")
    THEATER = "theater", _("theater")
    MUSEUM = "museum", _("museum")
    GALLERY = "gallery", _("gallery")
    LIBRARY = "library", _("library")
    BOOKSTORE = "bookstore", _("bookstore")
    MUSIC_VENUE = "music_venue", _("music venue")
    CONVENTION_CENTER = "convention_center", _("convention center")
    CAFE = "cafe", _("cafe")
    RESTAURANT = "restaurant", _("restaurant")
    BAR = "bar", _("bar")
    PARK = "park", _("park")
    LANDMARK = "landmark", _("landmark")
    OTHER = "other", _("other")


ADDRESS_KEYS = ("street", "locality", "region", "postal_code", "country")

_ADDRESS_SCHEMA = {
    "type": "dict",
    "keys": {
        "street": {"type": "string", "title": _("street")},
        "locality": {"type": "string", "title": _("locality")},
        "region": {"type": "string", "title": _("region")},
        "postal_code": {"type": "string", "title": _("postal code")},
        "country": {
            "type": "string",
            "title": _("country"),
            "placeholder": _("ISO 3166-1 alpha-2 code, e.g. FR"),
        },
    },
}


def normalize_country_code(value: Any) -> str | None:
    """An ISO 3166-1 alpha-2 code in upper case, or None if unknown."""
    code = normalize_country(value) if isinstance(value, str) else None
    if code and len(code) == 2 and code.upper() in COUNTRY_CODES:
        return code.upper()
    return None


def normalize_address(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    address: dict[str, str] = {}
    for key in ADDRESS_KEYS:
        v = value.get(key)
        if key == "country":
            v = normalize_country_code(v)
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            v = str(v)
        if isinstance(v, str) and v.strip():
            address[key] = v.strip()
    return address


def coerce_coordinates(latitude: Any, longitude: Any) -> tuple[float, float] | None:
    """A valid (latitude, longitude) pair, or None if either is missing or bad."""
    try:
        lat = float(latitude)
        lon = float(longitude)
    except TypeError, ValueError:
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def _format_coordinate(value: float) -> str:
    return f"{value:.7f}".rstrip("0").rstrip(".")


def nearby_box(
    latitude: float, longitude: float, radius_m: float
) -> tuple[float, float, list[tuple[float, float]] | None]:
    """The latitude range and the longitude ranges, in degrees, of a box
    that holds every point within ``radius_m`` of the centre.

    The longitude ranges are None when the box reaches a pole, where every
    longitude is near; a box across the antimeridian has two ranges.
    """
    angle = radius_m / EARTH_RADIUS_M
    lat = math.radians(latitude)
    min_lat, max_lat = lat - angle, lat + angle
    if min_lat <= -math.pi / 2 or max_lat >= math.pi / 2 or angle >= math.pi / 2:
        return max(-90.0, math.degrees(min_lat)), min(90.0, math.degrees(max_lat)), None
    span = math.degrees(math.asin(math.sin(angle) / math.cos(lat)))
    west, east = longitude - span, longitude + span
    if west < -180:
        ranges = [(west + 360, 180.0), (-180.0, east)]
    elif east > 180:
        ranges = [(west, 180.0), (-180.0, east - 360)]
    else:
        ranges = [(west, east)]
    return math.degrees(min_lat), math.degrees(max_lat), ranges


def distance_expression(latitude: float, longitude: float) -> CombinedExpression:
    """The great-circle distance in metres from a point to the coordinates of
    a place, by the haversine formula, as SQL."""
    lat = math.radians(latitude)
    lon = math.radians(longitude)

    def const(v: float) -> Value:
        return Value(v, output_field=FloatField())

    place_lat = Radians(F("latitude"))
    half_lat = Sin((place_lat - const(lat)) / const(2))
    half_lon = Sin((Radians(F("longitude")) - const(lon)) / const(2))
    h = Power(half_lat, 2) + const(math.cos(lat)) * Cos(place_lat) * Power(half_lon, 2)
    # rounding may push h a hair above 1, out of the domain of asin
    return const(2 * EARTH_RADIUS_M) * ASin(Sqrt(Least(h, const(1.0))))


def parse_nearby(
    latitude: str | None,
    longitude: str | None,
    radius: str | None,
    limit: str | None,
    default_radius: float,
    default_limit: int,
) -> tuple[float, float, float, int]:
    """The point, radius in metres and limit of a nearby query, from the
    text of a request; a radius or limit above its cap is capped.

    Raises ValueError for a missing or bad value.
    """
    if not latitude or not longitude:
        raise ValueError("position missing")
    pair = coerce_coordinates(latitude.strip(), longitude.strip())
    if pair is None:
        raise ValueError("bad position")
    r = float(radius) if radius else float(default_radius)
    if not math.isfinite(r) or r <= 0:
        raise ValueError("bad radius")
    n = int(limit) if limit else default_limit
    if n < 1:
        raise ValueError("bad limit")
    return pair[0], pair[1], min(r, NEARBY_RADIUS_MAX_M), min(n, NEARBY_LIMIT_MAX)


class PlaceAddressSchema(Schema):
    street: str | None = None
    locality: str | None = None
    region: str | None = None
    postal_code: str | None = None
    country: str | None = None


class PlaceRefSchema(Schema):
    id: str = Field(alias="absolute_url")
    uuid: str
    url: str
    api_url: str
    title: str = Field(alias="display_title")
    kind: str


class VenueRefSchema(PlaceRefSchema):
    """The place an event is held at, with the ids a peer can match it on."""

    external_resources: list[ExternalResourceSchema] = []


class PlaceSchema(ItemSchema):
    # kind, latitude and longitude carry no default, so items of other types
    # never validate as a place in the union of search results
    kind: str
    place_type: str | None = None
    latitude: float | None
    longitude: float | None
    address: PlaceAddressSchema | None = None
    within: PlaceRefSchema | None = None
    official_site: str | None = None
    opening_hours: str | None = None

    @staticmethod
    def resolve_address(obj: "Place") -> dict[str, str] | None:
        return obj.address or None

    @staticmethod
    def resolve_within(obj: "Place") -> "Place | None":
        return obj.live_within


class Place(Item):
    if TYPE_CHECKING:
        contained_places: models.QuerySet["Place"]
        exhibitions: models.QuerySet["Exhibition"]
        journal_events: models.QuerySet["Event"]
        performances: models.QuerySet["Performance"]
        productions: models.QuerySet["PerformanceProduction"]
        within_id: int | None
        # set by nearby(), in metres
        distance: float
    schema = PlaceSchema
    type = ItemType.Place
    category = ItemCategory.Place
    url_path = "place"

    latitude = models.FloatField(
        _("latitude"),
        null=True,
        blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)],
    )
    longitude = models.FloatField(
        _("longitude"),
        null=True,
        blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)],
    )
    within = models.ForeignKey(
        "self",
        verbose_name=_("within"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="contained_places",
    )
    kind = jsondata.CharField(
        _("kind"),
        max_length=20,
        choices=PlaceKind.choices,
        default=PlaceKind.VENUE,
    )
    place_type = jsondata.CharField(
        _("place type"),
        max_length=30,
        choices=PlaceType.choices,
        blank=True,
        default="",
    )
    address = jsondata.JSONField(
        verbose_name=_("address"),
        null=False,
        blank=True,
        default=dict,
        schema=_ADDRESS_SCHEMA,
    )
    official_site = jsondata.CharField(
        verbose_name=_("website"), max_length=1000, null=True, blank=True
    )
    opening_hours = jsondata.CharField(
        verbose_name=_("opening hours"),
        max_length=1000,
        null=True,
        blank=True,
        help_text=_("OpenStreetMap opening_hours syntax, e.g. Mo-Fr 10:00-18:00"),
    )

    class Meta:
        indexes = [
            models.Index(
                fields=["latitude", "longitude"], name="catalog_place_lat_lon_idx"
            )
        ]

    COORDINATE_FIELDS = ("latitude", "longitude")
    METADATA_COPY_LIST = [
        "localized_title",
        "localized_description",
        "kind",
        "place_type",
        "latitude",
        "longitude",
        "address",
        "official_site",
        "opening_hours",
    ]

    @classmethod
    def lookup_id_type_choices(cls):
        id_types = [IdType.OpenStreetMap, IdType.WikiData]
        return [(i.value, i.label) for i in id_types]

    def _ancestor_ids(self, start_id: int | None) -> list[int]:
        """Ids along the within chain from start_id up, as stored."""
        ids: list[int] = []
        node_id = start_id
        while node_id is not None and len(ids) < _MAX_WITHIN_DEPTH:
            if node_id in ids:
                break
            ids.append(node_id)
            node_id = (
                Place.objects.filter(pk=node_id)
                .values_list("within_id", flat=True)
                .first()
            )
        return ids

    def within_creates_cycle(self, candidate_id: int | None) -> bool:
        if candidate_id is None or self.pk is None:
            return False
        return self.pk in self._ancestor_ids(candidate_id)

    def clean(self) -> None:
        super().clean()
        if self.within_id is not None and self.within_creates_cycle(self.within_id):
            raise ValidationError(
                {"within": _("A place cannot be inside itself or its own sub-places.")}
            )
        if (self.latitude is None) != (self.longitude is None):
            raise ValidationError(
                _("Latitude and longitude must be given together, or both left empty.")
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.within_id is not None and self.within_creates_cycle(self.within_id):
            # clean() refuses a new cycle; one already stored must not make
            # every later save fail, so it is broken here
            logger.warning(f"within of {self} formed a cycle, cleared")
            self.within = None
            update_fields = kwargs.get("update_fields")
            if update_fields is not None and "within" not in update_fields:
                kwargs["update_fields"] = [*update_fields, "within"]
        super().save(*args, **kwargs)

    def is_deletable(self) -> bool:
        # deleting a place would leave its sub-places inside nothing, and what
        # is held here without its venue
        return (
            super().is_deletable()
            and not self.contained_places_qs().exists()
            and not any(
                events.filter(is_deleted=False, merged_to_item__isnull=True).exists()
                for events in self._event_querysets()
            )
        )

    def recast_to(self, model: "builtins.type[Item]") -> "Item":
        if isinstance(self, model):
            return self
        with transaction.atomic():
            # the place row goes away, and its sub-places with a link to it;
            # move them up to its own parent
            children = self.contained_places.exclude(pk=self.pk)
            parent_id = self.within_id
            if parent_id is not None and children.filter(pk=parent_id).exists():
                parent_id = None
            children.update(within_id=parent_id)
            # the row is deleted without on_delete, so unlink what is held
            # here, and keep the venue name as text where there is none
            name = self.display_title
            for events in self._event_querysets():
                for event in events:
                    if event._set_location_name(name):
                        Item.objects.filter(pk=event.pk).update(metadata=event.metadata)
                events.update(venue=None)
            # and the events of members keep the place as text
            address = self.display_address
            for event in self.journal_events.all():
                event.place = None
                event.location_name = event.location_name or name[:500]
                event.address = event.address or address[:1000]
                event.save(
                    update_fields=["place", "location_name", "address"],
                    post_when_save=False,
                )
            return super().recast_to(model)

    def _event_querysets(self) -> "list[EventQuerySet]":
        """Items held at this place, deleted and merged ones included."""
        return [
            self.exhibitions.all(),
            self.performances.all(),
            self.productions.all(),
        ]

    @property
    def live_within(self) -> "Place | None":
        """The place this one is directly within, following a merge.

        None when that place is deleted.
        """
        parent = self.within if self.within_id is not None else None
        final = parent.final_item if parent is not None else None
        if not isinstance(final, Place) or final.is_deleted or final.pk == self.pk:
            return None
        return final

    @cached_property
    def ancestors(self) -> list["Place"]:
        """Places this one is within, nearest first.

        The chain stops at a deleted place, a repeat, or a bounded depth, so
        bad data cannot loop.
        """
        chain: list[Place] = []
        seen = {self.pk}
        node = self.live_within
        while node is not None and node.pk not in seen:
            if len(chain) >= _MAX_WITHIN_DEPTH:
                break
            seen.add(node.pk)
            chain.append(node)
            node = node.live_within
        return chain

    def contained_places_qs(self) -> "models.QuerySet[Place]":
        return self.contained_places.filter(
            is_deleted=False, merged_to_item__isnull=True
        )

    @classmethod
    def nearby_queryset(
        cls,
        latitude: float,
        longitude: float,
        radius_m: float,
        kinds: "Iterable[str]" = NEARBY_KINDS,
        exclude_pk: int | None = None,
    ) -> "models.QuerySet[Place] | None":
        """Live places of ``kinds`` within ``radius_m`` of a point, the nearest
        first, each with its ``distance`` in metres; None for a bad point or
        radius.

        The radius is capped at NEARBY_RADIUS_MAX_M. A box on the indexed
        coordinates picks the rows whose distance is computed. Countries and
        regions are never near.
        """
        if coerce_coordinates(latitude, longitude) is None:
            return None
        if not math.isfinite(radius_m) or radius_m < 0:
            return None
        kinds = [k for k in kinds if k in NEARBY_KINDS]
        if not kinds:
            return None
        radius_m = min(float(radius_m), NEARBY_RADIUS_MAX_M)
        min_lat, max_lat, lon_ranges = nearby_box(latitude, longitude, radius_m)
        qs = cls.objects.filter(
            is_deleted=False,
            merged_to_item__isnull=True,
            latitude__gte=min_lat,
            latitude__lte=max_lat,
            longitude__isnull=False,
        )
        if lon_ranges is not None:
            in_box = Q()
            for west, east in lon_ranges:
                in_box |= Q(longitude__gte=west, longitude__lte=east)
            qs = qs.filter(in_box)
        # a place with no kind, or one not known, is saved as a venue
        qs = qs.annotate(
            _kind=Coalesce(
                KT("metadata__kind"), Value(""), output_field=models.TextField()
            )
        )
        if PlaceKind.VENUE in kinds:
            qs = qs.exclude(_kind__in=[k for k in PlaceKind.values if k not in kinds])
        else:
            qs = qs.filter(_kind__in=kinds)
        if exclude_pk is not None:
            qs = qs.exclude(pk=exclude_pk)
        return (
            qs.annotate(distance=distance_expression(latitude, longitude))
            .filter(distance__lte=radius_m)
            .order_by("distance", "pk")
        )

    @classmethod
    def nearby(
        cls,
        latitude: float,
        longitude: float,
        radius_m: float = 2000,
        limit: int = 8,
        exclude_pk: int | None = None,
        kinds: "Iterable[str]" = NEARBY_KINDS,
    ) -> list["Place"]:
        """The first ``limit`` places of nearby_queryset, at most
        NEARBY_LIMIT_MAX, in one query."""
        if limit < 1:
            return []
        qs = cls.nearby_queryset(latitude, longitude, radius_m, kinds, exclude_pk)
        return list(qs[: min(int(limit), NEARBY_LIMIT_MAX)]) if qs is not None else []

    @cached_property
    def contained_place_count(self) -> int:
        return self.contained_places_qs().count()

    @cached_property
    def contained_place_list(self) -> list["Place"]:
        return list(self.contained_places_qs().order_by("pk")[:CONTAINED_PLACES_LIMIT])

    @property
    def has_coordinates(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    @property
    def geo_uri(self) -> str | None:
        if self.latitude is None or self.longitude is None:
            return None
        return f"geo:{_format_coordinate(self.latitude)},{_format_coordinate(self.longitude)}"

    @property
    def osm_id(self) -> str | None:
        if self.primary_lookup_id_type == IdType.OpenStreetMap:
            return self.primary_lookup_id_value
        for res in self.external_resources.all():
            if res.id_type == IdType.OpenStreetMap:
                return res.id_value
        return None

    @property
    def osm_url(self) -> str | None:
        osm_id = self.osm_id
        return OSM_BASE_URL + osm_id if osm_id else None

    @property
    def has_osm_data(self) -> bool:
        return any(
            res.id_type == IdType.OpenStreetMap for res in self.external_resources.all()
        )

    @property
    def country_name(self) -> str:
        code = (self.address or {}).get("country")
        return country_display_name(code) if code else ""

    @property
    def display_address(self) -> str:
        address = self.address or {}
        parts = [
            address.get("street"),
            address.get("locality"),
            address.get("region"),
            address.get("postal_code"),
            self.country_name,
        ]
        return ", ".join(p for p in parts if p)

    @property
    def display_kind(self) -> str:
        if self.place_type in PlaceType.values:
            return str(PlaceType(self.place_type).label)
        if self.kind in PlaceKind.values:
            return str(PlaceKind(self.kind).label)
        return ""

    def _normalize_place_fields(self) -> bool:
        changed = False
        pair = coerce_coordinates(self.latitude, self.longitude)
        lat, lon = pair if pair else (None, None)
        if (self.latitude, self.longitude) != (lat, lon):
            self.latitude, self.longitude = lat, lon
            changed = True
        address = normalize_address(self.address)
        if address != (self.address or {}):
            self.address = address
            changed = True
        if self.kind not in PlaceKind.values:
            self.kind = PlaceKind.VENUE
            changed = True
        if self.place_type and self.place_type not in PlaceType.values:
            self.place_type = PlaceType.OTHER
            changed = True
        return changed

    def normalize_metadata(
        self, override_resources: list[ExternalResource] | None = None
    ) -> bool:
        r = super().normalize_metadata(override_resources)
        r |= self._normalize_place_fields()
        return r

    def _should_replace_metadata(
        self, key: str, incoming: Any, overwrite: bool = False
    ) -> bool:
        if key in self.COORDINATE_FIELDS:
            # set as a pair by _adopt_coordinates, which keeps a 0.0 value
            return False
        return super()._should_replace_metadata(key, incoming, overwrite)

    def _adopt_coordinates(
        self, latitude: Any, longitude: Any, overwrite: bool
    ) -> bool:
        pair = coerce_coordinates(latitude, longitude)
        if pair is None or (self.has_coordinates and not overwrite):
            return False
        if (self.latitude, self.longitude) == pair:
            return False
        self.latitude, self.longitude = pair
        return True

    def merge_data_from_external_resource(
        self, p: ExternalResource, ignore_existing_content: bool = False
    ) -> None:
        type(self).normalize_legacy_metadata(p.metadata)
        self._adopt_coordinates(
            p.metadata.get("latitude"),
            p.metadata.get("longitude"),
            ignore_existing_content,
        )
        super().merge_data_from_external_resource(p, ignore_existing_content)

    def _merge_into(self, to_item: Self) -> None:
        if to_item._adopt_coordinates(self.latitude, self.longitude, False):
            to_item.save(update_fields=["latitude", "longitude"])
        super()._merge_into(to_item)
        within_id = to_item.within_id
        if within_id == self.pk:
            # the target sat inside the place merged into it
            within_id = None
        if within_id is None and self.within_id not in (None, to_item.pk):
            if not to_item.within_creates_cycle(self.within_id):
                within_id = self.within_id
        if within_id != to_item.within_id:
            to_item.within_id = within_id
            to_item.save(update_fields=["within"])
        # a place above the target cannot also sit inside it
        above_target = set(to_item._ancestor_ids(to_item.within_id))
        Place.objects.filter(within_id=self.pk).exclude(pk=to_item.pk).exclude(
            pk__in=above_target
        ).update(within_id=to_item.pk)
        # their search entries name the venue, so they are refreshed
        moved: list[int] = []
        for events in self._event_querysets():
            moved += events.filter(
                is_deleted=False, merged_to_item__isnull=True
            ).values_list("pk", flat=True)[: MERGED_EVENTS_REINDEX_LIMIT + 1]
            events.update(venue=to_item)
        if len(moved) > MERGED_EVENTS_REINDEX_LIMIT:
            logger.warning(
                f"over {MERGED_EVENTS_REINDEX_LIMIT} events moved from {self} to {to_item}, search index not refreshed"
            )
        elif moved:
            transaction.on_commit(lambda: Item.enqueue_index_update(moved))

    def to_indexable_titles(self) -> list[str]:
        return list({t["text"] for t in self.localized_title if t["text"]})

    def to_indexable_doc(self) -> dict[str, str | int | list[str] | list[int]]:
        d = super().to_indexable_doc()
        d["format"] = [v for v in (self.kind, self.place_type) if v]
        locality = (self.address or {}).get("locality")
        if locality:
            # so "Grand Rex Paris" finds the cinema
            d["extra_title"] = [locality]
        return d

    def to_schema_org(self) -> dict[str, Any]:
        data = super().to_schema_org()
        data["@type"] = "Place"
        address = self.address or {}
        if address:
            postal: dict[str, str] = {"@type": "PostalAddress"}
            for key, prop in (
                ("street", "streetAddress"),
                ("locality", "addressLocality"),
                ("region", "addressRegion"),
                ("postal_code", "postalCode"),
                ("country", "addressCountry"),
            ):
                if address.get(key):
                    postal[prop] = address[key]
            data["address"] = postal
        if self.has_coordinates:
            data["geo"] = {
                "@type": "GeoCoordinates",
                "latitude": self.latitude,
                "longitude": self.longitude,
            }
        parent = self.live_within
        if parent:
            data["containedInPlace"] = {
                "@type": "Place",
                "name": parent.display_title,
                "url": parent.absolute_url,
            }
        if self.official_site:
            data["sameAs"] = self.official_site
        return data


# a place comes from these two sources; their URLs give its lookup ids
_PLACE_ID_URLS = [
    (
        IdType.WikiData,
        re.compile(r"^https?://www\.wikidata\.org/(?:wiki|entity)/(Q\d+)$"),
    ),
    (
        IdType.OpenStreetMap,
        re.compile(r"^https?://www\.openstreetmap\.org/((?:node|way|relation)/\d+)$"),
    ),
]
# URLs of one venue reference that are looked up, at most
_VENUE_REF_URL_LIMIT = 10


def _live_place(item: Item | None) -> Place | None:
    final = item.final_item if item else None
    if isinstance(final, Place) and not final.is_deleted:
        return final
    return None


def _place_by_lookup_id(url: str) -> Place | None:
    """The place that holds the id of a Wikidata or OpenStreetMap URL.

    A place from OpenStreetMap keeps its Wikidata id only as a lookup id of
    its resource, and the other way round, so the URL alone does not find it.
    """
    for id_type, pattern in _PLACE_ID_URLS:
        m = pattern.match(url)
        if not m:
            continue
        id_value = m[1]
        item_ids = list(
            ExternalResource.objects.filter(
                Q(id_type=id_type, id_value=id_value)
                | Q(other_lookup_ids__contains={id_type: id_value}),
                item__isnull=False,
            ).values_list("item_id", flat=True)[:5]
        )
        places = Place.objects.filter(
            Q(pk__in=item_ids)
            | Q(primary_lookup_id_type=id_type, primary_lookup_id_value=id_value)
        ).order_by("pk")
        for place in places:
            if live := _live_place(place):
                return live
    return None


def place_from_ref(ref: Any) -> Place | None:
    """The live place here that a venue reference names, if any.

    The reference matches on its own URL or on a URL of its external
    resources, as a local item or a resource already known here, then on the
    Wikidata or OpenStreetMap id in such a URL; nothing is fetched, so an
    unknown place stays unlinked.
    """
    if not isinstance(ref, dict):
        return None
    urls = [ref.get("id")] + [
        r.get("url") for r in ref.get("external_resources") or [] if isinstance(r, dict)
    ]
    urls = [
        u for u in urls if isinstance(u, str) and u.startswith(("https://", "http://"))
    ][:_VENUE_REF_URL_LIMIT]
    for url in urls:
        if live := _live_place(Item.get_by_remote_url(url)):
            return live
    for url in urls:
        if live := _place_by_lookup_id(url):
            return live
    return None


class VenueMixin:
    """An item held at a place, linked through its venue column."""

    if TYPE_CHECKING:
        venue: Place | None
        venue_id: int | None
        location: Any
        metadata: Any

    @property
    def live_venue(self) -> Place | None:
        """The venue, following a merge; None when it is deleted."""
        venue = self.venue if self.venue_id is not None else None
        final = venue.final_item if venue is not None else None
        if not isinstance(final, Place) or final.is_deleted:
            return None
        return final

    def _set_location_name(self, name: str) -> bool:
        if self.location:
            return False
        self.location = name
        return True

    def _take_venue_of(self, source: "VenueMixin") -> bool:
        """Take the venue of an item merged into this one, if this has none."""
        venue = source.live_venue
        if self.venue_id is not None or venue is None:
            return False
        self.venue = venue
        return True

    def venue_schema_org(self, schema_type: str = "Place") -> dict[str, Any] | None:
        venue = self.live_venue
        if not venue:
            return None
        data: dict[str, Any] = {
            "@type": schema_type,
            "name": venue.display_title,
            "url": venue.absolute_url,
        }
        if venue.display_address:
            data["address"] = venue.display_address
        return data

    def adopt_venue(self, resources: list[ExternalResource]) -> bool:
        """Link the venue a resource names, if that place is known here.

        For an unknown place its name goes to the location text, so it is
        not lost. A venue already set is kept.
        """
        if self.venue_id is not None:
            return False
        for res in resources:
            ref = (res.metadata or {}).get("venue")
            place = place_from_ref(ref)
            if place:
                self.venue = place
                return True
        for res in resources:
            ref = (res.metadata or {}).get("venue")
            name = ref.get("title") if isinstance(ref, dict) else None
            if isinstance(name, str) and name.strip():
                return self._set_location_name(name.strip())
        return False
