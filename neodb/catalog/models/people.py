from collections import OrderedDict
from functools import cached_property
from typing import TYPE_CHECKING, Any, Self

from django.db import models
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _
from ninja import Field, Schema

from common.models import get_current_locales, jsondata, uniq
from common.utils import json_ld_dumps

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

    from .item import ExternalResource

from .common import (
    LOCALIZED_DESCRIPTION_SCHEMA,
    LOCALIZED_LABEL_SCHEMA,
    IdType,
    LocalizedLabelSchema,
)
from .item import (
    CreditRole,
    Item,
    ItemCategory,
    ItemType,
    PrimaryLookupIdDescriptor,
)


class PeopleType(models.TextChoices):
    PERSON = "person", _("Person")
    ORGANIZATION = "organization", _("Organization")


class PeopleRole(models.TextChoices):
    # Person roles
    AUTHOR = "author", _("Author")
    TRANSLATOR = "translator", _("Translator")
    PERFORMER = "performer", _("Performer")
    ACTOR = "actor", _("Actor")
    DIRECTOR = "director", _("Director")
    COMPOSER = "composer", _("Composer")
    ARTIST = "artist", _("Artist")
    VOICE_ACTOR = "voice_actor", _("Voice Actor")
    HOST = "host", _("Host")
    PLAYWRIGHT = "playwright", _("Playwright")
    DESIGNER = "designer", _("Designer")
    CHOREOGRAPHER = "choreographer", _("Choreographer")
    ORIGINAL_CREATOR = "original_creator", _("Original Creator")
    PRODUCER = "producer", _("Producer")

    # Organization roles
    PUBLISHER = "publisher", _("Publisher")
    DISTRIBUTOR = "distributor", _("Distributor")
    PRODUCTION_COMPANY = "production_company", _("Production Company")
    RECORD_LABEL = "record_label", _("Record Label")
    DEVELOPER = "developer", _("Developer")
    STUDIO = "studio", _("Studio")
    PUBLISHING_HOUSE = "publishing_house", _("Publishing House")
    TROUPE = "troupe", _("Troupe")
    CREW = "crew", _("Crew")

    @classmethod
    def organization_roles(cls) -> set[str]:
        return {
            cls.PUBLISHER,
            cls.DISTRIBUTOR,
            cls.PRODUCTION_COMPANY,
            cls.RECORD_LABEL,
            cls.DEVELOPER,
            cls.STUDIO,
            cls.PUBLISHING_HOUSE,
            cls.TROUPE,
        }


def credit_role_label(role: str) -> "StrOrPromise":
    """Human label for an ``ItemCredit`` role value.

    ItemCredit uses the CreditRole vocabulary, which includes a few values
    (e.g. ``imprint``) that PeopleRole lacks. Prefer the PeopleRole label
    (capitalized, matching the historical people-page UI) and fall back to
    the CreditRole label, capitalized the same way, then the raw value, so no
    role ever raises here.
    """
    try:
        return PeopleRole(role).label
    except ValueError:
        pass
    try:
        return capfirst(CreditRole(role).label)
    except ValueError:
        return role


class PeopleInSchema(Schema):
    name: str = Field(alias="display_name")
    bio: str = Field(default="", alias="display_description")
    people_type: str
    localized_name: list[LocalizedLabelSchema] = []
    localized_bio: list[LocalizedLabelSchema] = []
    cover_image_url: str | None
    birth_date: str | None = None
    death_date: str | None = None
    official_site: str | None = None


class PeopleSchema(Schema):
    id: str = Field(alias="absolute_url")
    uuid: str
    url: str
    api_url: str
    people_type: str
    # display_name is deprecated, use name instead
    display_name: str = Field(deprecated=True)
    name: str = Field(alias="display_name")
    bio: str = Field(default="", alias="display_description")
    localized_name: list[LocalizedLabelSchema] = []
    localized_bio: list[LocalizedLabelSchema] = []
    cover_image_url: str | None
    birth_date: str | None = None
    death_date: str | None = None
    official_site: str | None = None
    imdb: str | None = None


class People(Item):
    """
    Model for people and organizations that can be linked to items with roles.
    Inherits from Item to share common functionality. Uses localized_name
    (not localized_title) for person/organization names.
    """

    schema = PeopleSchema
    category = ItemCategory.People
    url_path = "people"
    url_path_person = "person"
    url_path_organization = "organization"
    type = ItemType.People

    # People can have any role
    available_roles = list(PeopleRole)
    if TYPE_CHECKING:
        from .item import ItemCredit

        credited_items: models.QuerySet[ItemCredit]
    item_relations: models.QuerySet["ItemPeopleRelation"]

    people_type = models.CharField(
        _("type"), max_length=20, choices=PeopleType.choices, default=PeopleType.PERSON
    )

    localized_name = jsondata.JSONField(
        verbose_name=_("name"),
        null=False,
        blank=True,
        default=list,
        schema=LOCALIZED_LABEL_SCHEMA,
    )

    localized_bio = jsondata.JSONField(
        verbose_name=_("bio"),
        null=False,
        blank=True,
        default=list,
        schema=LOCALIZED_DESCRIPTION_SCHEMA,
    )

    # Metadata fields stored in JSONField via jsondata descriptors
    birth_date = jsondata.CharField(
        verbose_name=_("date of birth"), blank=True, default="", max_length=50
    )
    death_date = jsondata.CharField(
        verbose_name=_("date of death"), blank=True, default="", max_length=50
    )
    official_site = jsondata.URLField(
        verbose_name=_("website"), blank=True, default="", max_length=500
    )

    # External ID descriptors
    imdb = PrimaryLookupIdDescriptor(IdType.IMDB)
    tmdb_person = PrimaryLookupIdDescriptor(IdType.TMDB_Person)
    douban_personage = PrimaryLookupIdDescriptor(IdType.DoubanPersonage)

    METADATA_COPY_LIST = [
        "people_type",
        "localized_name",
        "localized_bio",
        "birth_date",
        "death_date",
        "official_site",
    ]
    METADATA_MERGE_LIST = [
        "localized_name",
        "localized_bio",
    ]

    @property
    def is_person(self) -> bool:
        return self.people_type == PeopleType.PERSON

    @property
    def is_organization(self) -> bool:
        return self.people_type == PeopleType.ORGANIZATION

    @property
    def url(self):
        if self.is_organization:
            return f"/{self.url_path_organization}/{self.uuid}"
        return f"/{self.url_path_person}/{self.uuid}"

    @property
    def api_url(self):
        return f"/api/people/{self.uuid}"

    def get_localized_name(self) -> str | None:
        if self.localized_name:
            locales = get_current_locales()
            for loc in locales:
                v = next(
                    filter(lambda t: t["lang"] == loc, self.localized_name), {}
                ).get("text")
                if v:
                    return v
        return None

    def get_localized_bio(self) -> str | None:
        if self.localized_bio:
            locales = get_current_locales()
            for loc in locales:
                v = next(
                    filter(lambda t: t["lang"] == loc, self.localized_bio), {}
                ).get("text")
                if v:
                    return v
        return None

    @cached_property
    def display_description(self) -> str:
        return self.get_localized_bio() or (
            self.localized_bio[0]["text"] if self.localized_bio else ""
        )

    @cached_property
    def display_name(self) -> str:
        return self.get_localized_name() or (
            self.localized_name[0]["text"] if self.localized_name else ""
        )

    @cached_property
    def display_title(self) -> str:
        return self.display_name

    @cached_property
    def additional_names(self) -> list[str]:
        name = self.display_name
        return uniq([t["text"] for t in self.localized_name if t["text"] != name])

    #: Number of related items rendered per role on the people page; the rest
    #: are reachable via the "people_works" link.
    RELATED_ITEMS_DISPLAY_LIMIT = 10

    @cached_property
    def related_items_by_role(
        self,
    ) -> "list[tuple[str, StrOrPromise, int, list]]":
        """Related items grouped by role as (role, role_label, count, items).

        ``count`` is the total live items in that role; ``items`` holds only the
        first ``RELATED_ITEMS_DISPLAY_LIMIT`` of them, downcast to their concrete
        subclass for rendering. The total count is derived from ids without
        polymorphic downcasting, so a prolific person no longer fetches and
        resolves hundreds of full item rows per page render.
        """
        from .item import Item

        limit = self.RELATED_ITEMS_DISPLAY_LIMIT
        # Read from ItemCredit (credited_items is the reverse FK of
        # ItemCredit.person); distinct because ItemCredit has no
        # (item, person, role) unique constraint, unlike the deprecated
        # ItemPeopleRelation.
        relations = (
            self.credited_items.order_by("role")
            .values_list("role", "item_id")
            .distinct()
        )
        role_item_ids: OrderedDict[str, list[int]] = OrderedDict()
        for role, item_id in relations:
            role_item_ids.setdefault(role, []).append(item_id)
        all_ids = [i for ids in role_item_ids.values() for i in ids]
        if not all_ids:
            return []
        # Cheap id-only pass (values_list skips polymorphic downcast) to drop
        # deleted/merged items before deciding what to count and render.
        live_ids = set(
            Item.objects.non_polymorphic()
            .filter(pk__in=all_ids, is_deleted=False, merged_to_item__isnull=True)
            .values_list("pk", flat=True)
        )
        role_live_ids: OrderedDict[str, list[int]] = OrderedDict()
        display_ids: list[int] = []
        for role, ids in role_item_ids.items():
            live = [i for i in ids if i in live_ids]
            if live:
                role_live_ids[role] = live
                display_ids.extend(live[:limit])
        # Downcast only the items actually shown.
        items_by_id = {
            item.pk: item for item in Item.objects.filter(pk__in=display_ids)
        }
        return [
            (
                role,
                credit_role_label(role),
                len(live),
                [items_by_id[i] for i in live[:limit] if i in items_by_id],
            )
            for role, live in role_live_ids.items()
        ]

    @classmethod
    def create_from_external_resource(cls, p: "ExternalResource") -> Self:
        item = super().create_from_external_resource(p)
        # Set people_type from metadata if present (e.g., "organization" from Wikidata)
        people_type = p.metadata.get("people_type")
        if people_type and people_type in PeopleType.values:
            item.people_type = people_type
            item.save(update_fields=["people_type"])
        # Credit linking is performed at fan-out completion in
        # SiteManager._link_requester_credits, scoped to the requester item.
        # Avoid an unscoped global name sweep here.
        return item

    def is_deletable(self):
        return (
            not self.is_deleted
            and not self.merged_to_item_id
            and not self.merged_from_items.exists()
            and not self.credited_items.exists()
        )

    def merge_credits(self, to_item):
        """Reparent ItemCredits from this person to the target person."""
        from .item import ItemCredit

        for credit in ItemCredit.objects.filter(person=self):
            credit.person = to_item
            credit.save(update_fields=["person"])

    def merge_to(self, to_item):
        super().merge_to(to_item)
        if not to_item:
            return
        self.merge_credits(to_item)
        # the target was indexed before its credit_count grew
        to_item.update_index()

    def update_index(self, later: bool = False):
        from catalog.search import PeopleIndex

        if later:
            PeopleIndex.enqueue_replace_people([self.pk])
        else:
            PeopleIndex.instance().replace_person(self)

    def delete_index(self):
        from catalog.search import PeopleIndex

        PeopleIndex.instance().delete_person(self)

    @classmethod
    def find_by_name(
        cls, name: str, exact: bool = True, limit: int = 0
    ) -> list["People"]:
        """Find People by localized_name match.

        Exact matches use a DB query against localized_name (used by merge and
        scraper flows that need deterministic lookups). Partial matches query
        the PeopleIndex Typesense collection.
        """
        qs = cls.objects.filter(is_deleted=False, merged_to_item__isnull=True)
        if exact:
            results = qs.filter(
                metadata__localized_name__contains=[{"text": name}]
            ).distinct()
            if limit:
                results = results[:limit]
            return list(results)

        from catalog.search import PeopleIndex, PeopleQueryParser

        page_size = limit if limit else 20
        parser = PeopleQueryParser(name, page=1, page_size=page_size)
        if not parser.q and not parser.filter_by:
            return []
        result = PeopleIndex.instance().search(parser)
        if result.error:
            raise RuntimeError(f"People index search failed: {result.error}")
        return result.items

    @classmethod
    def lookup_id_type_choices(cls):
        id_types = [
            IdType.WikiData,
            IdType.IMDB,
            IdType.TMDB_Person,
            IdType.TVDB_Person,
            IdType.DoubanPersonage,
            IdType.Goodreads_Author,
            IdType.Spotify_Artist,
            IdType.MusicBrainz_Artist,
            IdType.OpenLibrary_Author,
            IdType.IGDB_Company,
        ]
        return [(i.value, i.label) for i in id_types]

    @classmethod
    def lookup_id_cleanup(cls, lookup_id_type, lookup_id_value):
        if lookup_id_type == IdType.IMDB.value and lookup_id_value:
            v = lookup_id_value.strip()
            if not v.startswith("nm"):
                return None, None
            return lookup_id_type, v
        return super().lookup_id_cleanup(lookup_id_type, lookup_id_value)

    def to_schema_org(self):
        data: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Person" if self.is_person else "Organization",
            "name": self.display_name,
            "url": self.absolute_url,
        }

        if self.display_description:
            data["description"] = self.display_description

        if self.has_cover():
            data["image"] = self.cover_image_url

        if self.birth_date:
            data["birthDate"] = self.birth_date

        if self.death_date:
            data["deathDate"] = self.death_date

        return data

    def to_schema_org_json(self):
        return json_ld_dumps(self.to_schema_org())

    @property
    def ap_object_ref(self) -> dict[str, Any]:
        o = {
            "type": "Person" if self.is_person else "Organization",
            "href": self.absolute_url,
            "name": self.display_name,
        }
        if self.has_cover():
            o["image"] = self.cover_image_url or ""
        return o


class ItemPeopleRelation(models.Model):
    """DEPRECATED (2026-07-19): through model linking Items to People with roles.

    Superseded by :class:`~catalog.models.item.ItemCredit`, which is now the
    single source of truth for item<->people links. As of 2026-07-19 this model
    is no longer read or written by application code; existing rows were
    backfilled into ItemCredit (see
    ``catalog.common.migrations.backfill_credits_from_relations_20260719``).

    The table is intentionally retained (not dropped) so the backfill can be
    verified and rolled back if needed; a follow-up change will remove it. Do
    not add new reads or writes here -- use ItemCredit instead.
    """

    item = models.ForeignKey(
        Item, on_delete=models.CASCADE, related_name="people_relations"
    )
    people = models.ForeignKey(
        People, on_delete=models.CASCADE, related_name="item_relations"
    )
    role = models.CharField(_("role"), max_length=50, choices=PeopleRole.choices)
    character = jsondata.CharField(
        _("character"),
        max_length=1000,
        null=True,
        blank=True,
        help_text=_("Character name for actor roles"),
    )
    metadata = models.JSONField(_("metadata"), blank=True, null=True, default=dict)
    created_time = models.DateTimeField(auto_now_add=True)
    edited_time = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [["item", "people", "role"]]
        indexes = [
            models.Index(fields=["item", "role"]),
        ]

    def __str__(self):
        return f"{self.pk}|{self.people_id}|{self.item_id}|{self.role}"
