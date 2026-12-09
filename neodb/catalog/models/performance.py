from functools import cached_property
from typing import TYPE_CHECKING, Self

from django.db import models
from django.utils.translation import gettext_lazy as _
from ninja import Schema

from common.models.misc import datetime_

from .common import (
    LIST_OF_STR_SCHEMA,
    GenreListField,
    LanguageListField,
    jsondata,
)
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


class CrewMemberSchema(Schema):
    name: str
    role: str | None


class _PerformanceCreditResolverMixin(Schema):
    @staticmethod
    def resolve_director(obj: "Performance | PerformanceProduction") -> list[str]:
        return obj.credit_names_by_role("director")

    @staticmethod
    def resolve_playwright(obj: "Performance | PerformanceProduction") -> list[str]:
        return obj.credit_names_by_role("playwright")

    @staticmethod
    def resolve_orig_creator(obj: "Performance | PerformanceProduction") -> list[str]:
        return obj.credit_names_by_role("original_creator")

    @staticmethod
    def resolve_composer(obj: "Performance | PerformanceProduction") -> list[str]:
        return obj.credit_names_by_role("composer")

    @staticmethod
    def resolve_choreographer(obj: "Performance | PerformanceProduction") -> list[str]:
        return obj.credit_names_by_role("choreographer")

    @staticmethod
    def resolve_performer(obj: "Performance | PerformanceProduction") -> list[str]:
        return obj.credit_names_by_role("performer")

    @staticmethod
    def resolve_actor(
        obj: "Performance | PerformanceProduction",
    ) -> list[dict[str, str]]:
        return [
            {"name": c.name, "role": c.character_name or ""}
            for c in obj.role_credits.get("actor", [])
        ]

    @staticmethod
    def resolve_crew(
        obj: "Performance | PerformanceProduction",
    ) -> list[dict[str, str]]:
        return [
            {"name": c.name, "role": c.character_name or ""}
            for c in obj.role_credits.get("crew", [])
        ]

    @staticmethod
    def resolve_venue(obj: "Performance | PerformanceProduction") -> Place | None:
        return obj.live_venue


class PerformanceSchema(_PerformanceCreditResolverMixin, ItemSchema):
    orig_title: str | None = None
    genre: list[str]
    language: list[str]
    opening_date: str | None = None
    closing_date: str | None = None
    director: list[str]
    playwright: list[str]
    orig_creator: list[str]
    composer: list[str]
    choreographer: list[str]
    performer: list[str]
    actor: list[CrewMemberSchema]
    crew: list[CrewMemberSchema]
    official_site: str | None = None
    venue: VenueRefSchema | None = None


class PerformanceProductionSchema(_PerformanceCreditResolverMixin, ItemSchema):
    orig_title: str | None = None
    language: list[str]
    opening_date: str | None = None
    closing_date: str | None = None
    director: list[str]
    playwright: list[str]
    orig_creator: list[str]
    composer: list[str]
    choreographer: list[str]
    performer: list[str]
    actor: list[CrewMemberSchema]
    crew: list[CrewMemberSchema]
    official_site: str | None = None
    venue: VenueRefSchema | None = None


_CREW_SCHEMA = {
    "type": "list",
    "items": {
        "type": "dict",
        "keys": {
            "name": {"type": "string", "title": _("name")},
            "role": {"type": "string", "title": _("role")},
        },
        "required": ["role", "name"],
    },
    "uniqueItems": True,
}

_ACTOR_SCHEMA = {
    "type": "list",
    "items": {
        "type": "dict",
        "keys": {
            "name": {
                "type": "string",
                "title": _("name"),
                "placeholder": _("required"),
            },
            "role": {
                "type": "string",
                "title": _("role"),
                "placeholder": _("optional"),
            },
        },
        "required": ["name"],
    },
    "uniqueItems": True,
}


class _ShowVenueMixin(VenueMixin):
    """A show keeps its theater names as a list of text."""

    def _set_location_name(self, name: str) -> bool:
        if self.location:
            return False
        self.location = [name]
        return True


class Performance(_ShowVenueMixin, Item):
    if TYPE_CHECKING:
        productions: models.QuerySet["PerformanceProduction"]
        venue_id: int | None
    schema = PerformanceSchema
    type = ItemType.Performance
    child_class = "PerformanceProduction"
    category = ItemCategory.Performance
    url_path = "performance"

    available_roles = [
        PeopleRole.DIRECTOR,
        PeopleRole.PLAYWRIGHT,
        PeopleRole.ORIGINAL_CREATOR,
        PeopleRole.COMPOSER,
        PeopleRole.CHOREOGRAPHER,
        PeopleRole.ACTOR,
        PeopleRole.PERFORMER,
        PeopleRole.TROUPE,
        PeopleRole.CREW,
        PeopleRole.PRODUCER,
    ]
    CREDIT_FIELD_MAPPING = {
        "director": "director",
        "playwright": "playwright",
        "orig_creator": "original_creator",
        "composer": "composer",
        "choreographer": "choreographer",
        "actor": "actor",
        "performer": "performer",
        "crew": "crew",
        "troupe": "troupe",
    }
    venue = models.ForeignKey(
        Place,
        verbose_name=_("venue"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="performances",
    )
    orig_title = jsondata.CharField(
        verbose_name=_("original name"), blank=True, max_length=500
    )
    genre = GenreListField(ItemCategory.Performance)
    language = LanguageListField()
    director = jsondata.JSONField(
        verbose_name=_("director"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    playwright = jsondata.JSONField(
        verbose_name=_("playwright"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    orig_creator = jsondata.JSONField(
        verbose_name=_("original creator"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    composer = jsondata.JSONField(
        verbose_name=_("composer"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    choreographer = jsondata.JSONField(
        verbose_name=_("choreographer"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    actor = jsondata.JSONField(
        verbose_name=_("actor"),
        null=False,
        blank=True,
        default=list,
        schema=_ACTOR_SCHEMA,
    )
    performer = jsondata.JSONField(
        verbose_name=_("performer"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    troupe = jsondata.JSONField(
        verbose_name=_("troupe"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    crew = jsondata.JSONField(
        verbose_name=_("crew"),
        null=False,
        blank=True,
        default=list,
        schema=_CREW_SCHEMA,
    )
    location = jsondata.JSONField(
        verbose_name=_("theater"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    opening_date = jsondata.CharField(
        verbose_name=_("opening date"), max_length=100, null=True, blank=True
    )
    closing_date = jsondata.CharField(
        verbose_name=_("closing date"), max_length=100, null=True, blank=True
    )
    official_site = jsondata.CharField(
        verbose_name=_("website"), max_length=1000, null=True, blank=True
    )
    METADATA_COPY_LIST = [
        "localized_title",
        "localized_description",
        "orig_title",
        "genre",
        "language",
        "opening_date",
        "closing_date",
        "troupe",
        "location",
        "director",
        "playwright",
        "orig_creator",
        "composer",
        "choreographer",
        "actor",
        "performer",
        "crew",
        "official_site",
    ]

    @classmethod
    def lookup_id_type_choices(cls):
        id_types = [
            IdType.DoubanDrama,
            IdType.Bangumi,
        ]
        return [(i.value, i.label) for i in id_types]

    def normalize_metadata(
        self, override_resources: list[ExternalResource] | None = None
    ) -> bool:
        r = super().normalize_metadata(override_resources)
        if self.venue_id is None:
            r |= self.adopt_venue(self._resources_for_normalize(override_resources))
        return r

    def _merge_into(self, to_item: Self) -> None:
        if to_item._take_venue_of(self):
            to_item.save(update_fields=["venue"])
        super()._merge_into(to_item)

    @cached_property
    def all_productions(self):
        return (
            self.productions.all()
            .order_by("metadata__opening_date", "title")
            .filter(is_deleted=False, merged_to_item=None)
            .prefetch_related(Item.credits_prefetch())
        )

    @property
    def child_items(self):
        return self.all_productions

    def to_indexable_titles(self) -> list[str]:
        titles = [t["text"] for t in self.localized_title if t["text"]]
        titles += [self.orig_title] if self.orig_title else []
        return list(set(titles))

    def to_indexable_doc(self):
        d = super().to_indexable_doc()
        dt = self.opening_date or self.closing_date or ""
        dd = datetime_(dt)
        d["date"] = [int(dd.strftime("%Y%m%d"))] if dd else []
        d["genre"] = self.genre or []
        return d

    def to_schema_org(self):
        data = super().to_schema_org()
        data["@type"] = "Play"

        if self.orig_title and self.orig_title != self.display_title:
            data["alternateName"] = self.orig_title

        if self.genre:
            data["genre"] = self.genre

        if self.language:
            data["inLanguage"] = self.language[0]

        playwrights = self.credit_names_by_role("playwright")
        if playwrights:
            data["author"] = [
                {"@type": "Person", "name": person} for person in playwrights
            ]

        creators = self.credit_names_by_role("original_creator")
        if creators:
            data["creator"] = [
                {"@type": "Person", "name": person} for person in creators
            ]

        composers = self.credit_names_by_role("composer")
        if composers:
            data["composer"] = [
                {"@type": "Person", "name": person} for person in composers
            ]

        if self.official_site:
            data["sameAs"] = self.official_site

        return data


class PerformanceProduction(_ShowVenueMixin, Item):
    if TYPE_CHECKING:
        venue_id: int | None
    schema = PerformanceProductionSchema
    category = ItemCategory.Performance
    type = ItemType.PerformanceProduction
    url_path = "performance/production"

    available_roles = [
        PeopleRole.DIRECTOR,
        PeopleRole.PLAYWRIGHT,
        PeopleRole.ORIGINAL_CREATOR,
        PeopleRole.COMPOSER,
        PeopleRole.CHOREOGRAPHER,
        PeopleRole.ACTOR,
        PeopleRole.PERFORMER,
        PeopleRole.TROUPE,
        PeopleRole.CREW,
        PeopleRole.PRODUCER,
    ]
    CREDIT_FIELD_MAPPING = {
        "director": "director",
        "playwright": "playwright",
        "orig_creator": "original_creator",
        "composer": "composer",
        "choreographer": "choreographer",
        "actor": "actor",
        "performer": "performer",
        "crew": "crew",
        "troupe": "troupe",
    }
    show = models.ForeignKey(
        Performance, null=True, on_delete=models.SET_NULL, related_name="productions"
    )
    venue = models.ForeignKey(
        Place,
        verbose_name=_("venue"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="productions",
    )
    orig_title = jsondata.CharField(
        verbose_name=_("original title"), blank=True, default="", max_length=500
    )
    language = LanguageListField()
    director = jsondata.JSONField(
        verbose_name=_("director"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    playwright = jsondata.JSONField(
        verbose_name=_("playwright"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    orig_creator = jsondata.JSONField(
        verbose_name=_("original creator"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    composer = jsondata.JSONField(
        verbose_name=_("composer"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    choreographer = jsondata.JSONField(
        verbose_name=_("choreographer"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    actor = jsondata.JSONField(
        verbose_name=_("actor"),
        null=False,
        blank=True,
        default=list,
        schema=_ACTOR_SCHEMA,
    )
    performer = jsondata.JSONField(
        verbose_name=_("performer"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    troupe = jsondata.JSONField(
        verbose_name=_("troupe"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    crew = jsondata.JSONField(
        verbose_name=_("crew"),
        null=False,
        blank=True,
        default=list,
        schema=_CREW_SCHEMA,
    )
    location = jsondata.JSONField(
        verbose_name=_("theater"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    opening_date = jsondata.CharField(
        verbose_name=_("opening date"), max_length=100, null=True, blank=False
    )
    closing_date = jsondata.CharField(
        verbose_name=_("closing date"), max_length=100, null=True, blank=True
    )
    official_site = jsondata.CharField(
        verbose_name=_("website"), max_length=1000, null=True, blank=True
    )
    METADATA_COPY_LIST = [
        "localized_title",
        "localized_description",
        "orig_title",
        "language",
        "opening_date",
        "closing_date",
        "troupe",
        "location",
        "director",
        "playwright",
        "orig_creator",
        "composer",
        "choreographer",
        "actor",
        "performer",
        "crew",
        "official_site",
    ]

    @property
    def parent_item(self) -> Performance | None:
        return self.show

    def set_parent_item(self, value: Performance | None):  # type:ignore
        self.show = value

    @classmethod
    def lookup_id_type_choices(cls):
        id_types = [
            IdType.DoubanDramaVersion,
        ]
        return [(i.value, i.label) for i in id_types]

    # Keep titles live when parent metadata changes on this instance.
    @property
    def display_title(self) -> str:
        return (
            f"{self.show.display_title if self.show else '♢'} {super().display_title}"
        )

    @property
    def cover_image_url(self) -> str | None:
        return super().cover_image_url or (
            self.show.cover_image_url if self.show else None
        )

    def normalize_metadata(
        self, override_resources: list[ExternalResource] | None = None
    ) -> bool:
        r = super().normalize_metadata(override_resources)
        if self.venue_id is None:
            r |= self.adopt_venue(self._resources_for_normalize(override_resources))
        return r

    def _merge_into(self, to_item: Self) -> None:
        if to_item._take_venue_of(self):
            to_item.save(update_fields=["venue"])
        super()._merge_into(to_item)

    def process_fetched_item(self, fetched, link_type):
        if (
            link_type == ExternalResource.LinkType.PARENT
            and isinstance(fetched, Performance)
            and self.show != fetched
        ):
            self.show = fetched
            return True
        return False

    def to_indexable_titles(self) -> list[str]:
        titles = [t["text"] for t in self.localized_title if t["text"]]
        titles += [self.orig_title] if self.orig_title else []
        return list(set(titles))

    def to_indexable_doc(self):
        d = super().to_indexable_doc()
        dt = self.opening_date or self.closing_date or ""
        dd = datetime_(dt)
        d["date"] = [int(dd.strftime("%Y%m%d"))] if dd else []
        return d

    def to_schema_org(self):
        data = super().to_schema_org()
        data["@type"] = "TheaterEvent"

        if self.orig_title and self.orig_title != self.display_title:
            data["alternateName"] = self.orig_title

        if self.opening_date:
            data["startDate"] = self.opening_date

        if self.closing_date:
            data["endDate"] = self.closing_date

        venue = self.venue_schema_org("PerformingArtsTheater")
        if venue:
            data["location"] = venue
        elif self.location and len(self.location) > 0:
            data["location"] = {
                "@type": "PerformingArtsTheater",
                "name": self.location[0],
            }

        if self.language:
            data["inLanguage"] = self.language[0]

        troupes = self.credit_names_by_role("troupe")
        if troupes:
            data["performer"] = {"@type": "TheaterGroup", "name": troupes[0]}

        directors = self.credit_names_by_role("director")
        if directors:
            data["director"] = [
                {"@type": "Person", "name": person} for person in directors
            ]

        actors = self.credit_names_by_role("actor")
        if actors:
            data["actor"] = [
                {
                    "@type": "Person",
                    "name": person,
                }
                for person in actors
            ]

        if self.official_site:
            data["sameAs"] = self.official_site

        return data
