import logging
from datetime import date
from typing import TYPE_CHECKING, Any, Self

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from common.models import full_date

from .common import LIST_OF_STR_SCHEMA, jsondata
from .item import (
    ExternalResource,
    IdType,
    Item,
    ItemCategory,
    ItemSchema,
    ItemType,
)
from .people import PeopleRole
from .place import Place, VenueMixin, VenueRefSchema

logger = logging.getLogger(__name__)


class ExhibitionKind(models.TextChoices):
    EXHIBITION = "exhibition", _("exhibition")
    CONVENTION = "convention", _("convention")
    FESTIVAL = "festival", _("festival")
    FAIR = "fair", _("fair")


class ExhibitionSchema(ItemSchema):
    # kind and both dates carry no default, so a place or a performance never
    # validates as an exhibition in the union of search results
    kind: str
    opening_date: date | None
    closing_date: date | None
    venue: VenueRefSchema | None = None
    location: str | None = None
    organizer: list[str] = []
    artist: list[str] = []
    curator: list[str] = []
    performer: list[str] = []
    official_site: str | None = None

    @staticmethod
    def resolve_venue(obj: "Exhibition") -> Place | None:
        return obj.live_venue

    @staticmethod
    def resolve_artist(obj: "Exhibition") -> list[str]:
        return obj.credit_names_by_role("artist")

    @staticmethod
    def resolve_curator(obj: "Exhibition") -> list[str]:
        return obj.credit_names_by_role("curator")

    @staticmethod
    def resolve_performer(obj: "Exhibition") -> list[str]:
        return obj.credit_names_by_role("performer")


class Exhibition(VenueMixin, Item):
    """An exhibition, convention, festival or fair, held at a place for a time."""

    if TYPE_CHECKING:
        venue_id: int | None
    schema = ExhibitionSchema
    type = ItemType.Exhibition
    category = ItemCategory.Exhibition
    url_path = "exhibition"

    available_roles = [
        PeopleRole.ARTIST,
        PeopleRole.CURATOR,
        PeopleRole.PERFORMER,
    ]
    CREDIT_FIELD_MAPPING = {
        "artist": "artist",
        "curator": "curator",
        "performer": "performer",
    }

    venue = models.ForeignKey(
        Place,
        verbose_name=_("venue"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="exhibitions",
    )
    opening_date = models.DateField(
        pgettext_lazy("exhibition", "opening date"), null=True, blank=True
    )
    closing_date = models.DateField(
        pgettext_lazy("exhibition", "closing date"), null=True, blank=True
    )
    kind = jsondata.CharField(
        _("type"),
        max_length=20,
        choices=ExhibitionKind.choices,
        default=ExhibitionKind.EXHIBITION,
    )
    location = jsondata.CharField(
        verbose_name=_("location"),
        max_length=500,
        null=True,
        blank=True,
        help_text=_("Where it is held, if that is not a place on this site yet"),
    )
    organizer = jsondata.JSONField(
        verbose_name=_("organizer"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    artist = jsondata.JSONField(
        verbose_name=_("artist"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    curator = jsondata.JSONField(
        verbose_name=_("curator"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    performer = jsondata.JSONField(
        verbose_name=_("performer"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    official_site = jsondata.CharField(
        verbose_name=_("website"), max_length=1000, null=True, blank=True
    )

    DATE_FIELDS = ("opening_date", "closing_date")
    METADATA_COPY_LIST = [
        "localized_title",
        "localized_description",
        "kind",
        "opening_date",
        "closing_date",
        "location",
        "organizer",
        "artist",
        "curator",
        "performer",
        "official_site",
    ]

    @classmethod
    def lookup_id_type_choices(cls):
        id_types = [IdType.WikiData]
        return [(i.value, i.label) for i in id_types]

    @property
    def display_kind(self) -> str:
        if self.kind in ExhibitionKind.values:
            return str(ExhibitionKind(self.kind).label)
        return ""

    def clean(self) -> None:
        super().clean()
        if (
            isinstance(self.opening_date, date)
            and isinstance(self.closing_date, date)
            and self.closing_date < self.opening_date
        ):
            raise ValidationError(
                {
                    "closing_date": _(
                        "The closing date cannot be before the opening date."
                    )
                }
            )

    def _normalize_exhibition_fields(self) -> bool:
        changed = False
        for key in self.DATE_FIELDS:
            value = getattr(self, key)
            # sources may only know the year or month, which a date column
            # cannot hold
            d = full_date(value)
            if d != value:
                setattr(self, key, d)
                changed = True
        if (
            self.opening_date
            and self.closing_date
            and self.closing_date < self.opening_date
        ):
            logger.warning(f"closing date of {self} before its opening, cleared")
            self.closing_date = None
            changed = True
        if self.kind not in ExhibitionKind.values:
            self.kind = ExhibitionKind.EXHIBITION
            changed = True
        return changed

    def normalize_metadata(
        self, override_resources: list[ExternalResource] | None = None
    ) -> bool:
        r = super().normalize_metadata(override_resources)
        r |= self._normalize_exhibition_fields()
        if self.venue_id is None:
            r |= self.adopt_venue(self._resources_for_normalize(override_resources))
        return r

    def _should_replace_metadata(
        self, key: str, incoming: Any, overwrite: bool = False
    ) -> bool:
        if key in self.DATE_FIELDS and full_date(incoming) is None:
            # a source that knows only the year or month must not erase a day
            return False
        return super()._should_replace_metadata(key, incoming, overwrite)

    def _merge_into(self, to_item: Self) -> None:
        if to_item._take_venue_of(self):
            to_item.save(update_fields=["venue"])
        super()._merge_into(to_item)

    def to_indexable_titles(self) -> list[str]:
        return list({t["text"] for t in self.localized_title if t["text"]})

    def to_indexable_doc(self) -> dict[str, str | int | list[str] | list[int]]:
        d = super().to_indexable_doc()
        dd = self.opening_date or self.closing_date
        d["date"] = [int(dd.strftime("%Y%m%d"))] if isinstance(dd, date) else []
        d["format"] = [self.kind] if self.kind else []
        venue = self.live_venue
        location = venue.display_title if venue else self.location
        if location:
            # so "Matisse MoMA" finds the show
            d["extra_title"] = [location]
        return d

    def to_schema_org(self) -> dict[str, Any]:
        data = super().to_schema_org()
        match self.kind:
            case ExhibitionKind.EXHIBITION:
                data["@type"] = "ExhibitionEvent"
            case ExhibitionKind.FESTIVAL:
                data["@type"] = "Festival"
            case _:
                data["@type"] = "Event"
        if isinstance(self.opening_date, date):
            data["startDate"] = self.opening_date.isoformat()
        if isinstance(self.closing_date, date):
            data["endDate"] = self.closing_date.isoformat()
        venue = self.venue_schema_org()
        if venue:
            data["location"] = venue
        elif self.location:
            data["location"] = {"@type": "Place", "name": self.location}
        if self.organizer:
            data["organizer"] = [
                {"@type": "Organization", "name": name} for name in self.organizer
            ]
        performers = self.credit_names_by_role("performer")
        if performers:
            data["performer"] = [
                {"@type": "Person", "name": name} for name in performers
            ]
        if self.official_site:
            data["sameAs"] = self.official_site
        return data
