import logging
import re
import uuid
from enum import Enum
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, Container, Iterable, NamedTuple, Self

from auditlog.context import disable_auditlog
from auditlog.models import LogEntry
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.indexes import GinIndex
from django.core.files.base import ContentFile
from django.core.signing import b62_decode, b62_encode
from django.db import IntegrityError, connection, models, transaction
from django.db.models import Q, QuerySet, prefetch_related_objects
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja import Field, Schema
from polymorphic.models import PolymorphicModel

from common.models import (
    get_current_locales,
    jsondata,
    normalize_album_types,
    normalize_countries,
    normalize_game_platforms,
    normalize_media_formats,
    parse_partial_date,
    uniq,
)
from common.models.genre import normalize_genres
from common.models.lang import (
    UNKNOWN_LANGUAGE_CODE,
    localized_label_text,
    normalize_languages,
)
from common.models.misc import MISSING_COVER, is_missing_cover
from common.sentry import count as sentry_count
from common.utils import (
    clean_json,
    get_default_cover_image_url,
    get_file_absolute_url,
    json_ld_dumps,
)

from .common import (
    LOCALIZED_DESCRIPTION_SCHEMA,
    LOCALIZED_LABEL_SCHEMA,
    IdealIdTypes,
    IdType,
    ItemCategory,
    ItemType,
    LocalizedLabelSchema,
    SiteName,
)
from .utils import (
    item_cover_path,
    normalize_legacy_text_metadata,
    resource_cover_path,
)

logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser
    from django_stubs_ext import StrOrPromise

    from journal.models import Collection, Mark
    from users.models import User

    from ..common import ResourceContent
    from .creator import VerifiedCreator
    from .people import ItemPeopleRelation, People, PeopleRole


class PrimaryLookupIdDescriptor(object):  # TODO make it mixin of Field
    def __init__(self, id_type: IdType):
        self.id_type = id_type

    def __get__(
        self, instance: "Item | None", cls: type[Any] | None = None
    ) -> str | Self | None:
        if instance is None:
            return self
        if self.id_type != instance.primary_lookup_id_type:
            return None
        return instance.primary_lookup_id_value

    def __set__(self, instance: "Item", id_value: str | None):
        if id_value:
            instance.primary_lookup_id_type = self.id_type
            instance.primary_lookup_id_value = id_value
        else:
            instance.primary_lookup_id_type = None
            instance.primary_lookup_id_value = None


_PEOPLE_URL_RE = re.compile(
    r"(?:^|/)(?:people|person|organization)/([A-Za-z0-9]{21,22})(?:/|$)"
)


def _extract_people_uid(value: str) -> "uuid.UUID | None":
    """Return the UUID referenced by a /people|person|organization/<uuid>
    path (or a full URL containing one), or None if the value does not look
    like such a reference."""
    if not value:
        return None
    m = _PEOPLE_URL_RE.search(value)
    if not m:
        return None
    try:
        return uuid.UUID(int=b62_decode(m.group(1)))
    except Exception:
        return None


class _CreditEntry(NamedTuple):
    """One raw credit value from jsondata, parsed but not yet resolved."""

    value: str | dict
    name: str  # stripped; may be a /person/<uuid> reference
    character: str


def _parse_credit_entries(values: Any) -> list[_CreditEntry]:
    if isinstance(values, str):
        values = [values]
    entries: list[_CreditEntry] = []
    for value in values or []:
        if isinstance(value, dict):
            name = (value.get("name") or "").strip()
            character = (value.get("role") or "").strip()
        else:
            name = str(value or "").strip()
            character = ""
        entries.append(_CreditEntry(value, name, character))
    return entries


def _resolve_credit_people(names: Iterable[str]) -> "dict[uuid.UUID, People]":
    """People referenced by URL across all entries, in one query."""
    from .people import People

    uuids = {uid for uid in map(_extract_people_uid, names) if uid is not None}
    if not uuids:
        return {}
    return {p.uid: p for p in People.objects.filter(uid__in=uuids)}


def _canonicalize_credit_entries(
    entries: list[_CreditEntry],
    people_by_uid: "dict[uuid.UUID, People]",
    existing: "list[ItemCredit]",
) -> "tuple[list[str | dict], list[tuple[str, str, People | None]]]":
    """Return the jsondata values to store and the credits they describe.

    A value resolves to a People by URL, or by name through the people already
    linked in this role: the stored credit name, or any of the person's
    localized names when that alias is unambiguous among them. Resolved
    values are rewritten to ``person.url``; others are stripped. Entries that
    collapse to one person or one name for the same character are dropped,
    e.g. a refetch merging "Name " into an already stripped "Name".
    """
    # Legacy rows may carry whitespace; compare stripped everywhere. Stored
    # credit names are authoritative; localized aliases of the people linked
    # here, existing or arriving by URL in this sync, only fill the gaps, and
    # an alias shared by two of them is skipped.
    linked_by_name: dict[str, People] = {}
    for c in existing:
        if c.person:
            linked_by_name.setdefault(c.name.strip(), c.person)
    people: dict[int, People] = {c.person.pk: c.person for c in existing if c.person}
    for entry in entries:
        uid = _extract_people_uid(entry.name)
        incoming = people_by_uid.get(uid) if uid else None
        if incoming is not None:
            people.setdefault(incoming.pk, incoming)
    aliases: dict[str, People] = {}
    ambiguous: set[str] = set()
    for person in people.values():
        for alias in person.localized_name or []:
            text = (alias.get("text") or "").strip() if isinstance(alias, dict) else ""
            if not text or text in linked_by_name:
                continue
            if aliases.setdefault(text, person).pk != person.pk:
                ambiguous.add(text)
    for text, person in aliases.items():
        if text not in ambiguous:
            linked_by_name[text] = person
    new_values: list[str | dict] = []
    desired: list[tuple[str, str, People | None]] = []
    seen: set[tuple[str | int, str]] = set()
    for entry in entries:
        if not entry.name:
            if entry.value is not None:
                new_values.append(entry.value)
            continue
        uid = _extract_people_uid(entry.name)
        person = people_by_uid.get(uid) if uid else None
        if person is None:
            person = linked_by_name.get(entry.name)
        key = (person.pk if person else entry.name, entry.character)
        if key in seen:
            continue
        seen.add(key)
        canonical = person.url if person else entry.name
        if isinstance(entry.value, dict):
            new_values.append({**entry.value, "name": canonical})
        else:
            new_values.append(canonical)
        display = (person.display_name or entry.name) if person else entry.name
        desired.append((display, entry.character, person))
    return new_values, desired


class LookupIdDescriptor(object):  # TODO make it mixin of Field
    def __init__(self, id_type: IdType):
        self.id_type = id_type

    def __get__(self, instance, cls=None):
        if instance is None:
            return self
        return instance.get_lookup_id(self.id_type)

    def __set__(self, instance, value):
        instance.set_lookup_id(self.id_type, value)


class CreditRole(models.TextChoices):
    # Person roles
    Author = "author", _("author")
    Translator = "translator", _("translator")
    Director = "director", _("director")
    Playwright = "playwright", _("playwright")
    Actor = "actor", _("actor")
    Producer = "producer", _("producer")
    Artist = "artist", _("artist")
    Designer = "designer", _("designer")
    Composer = "composer", _("composer")
    Choreographer = "choreographer", _("choreographer")
    Performer = "performer", _("performer")
    Host = "host", _("host")
    OriginalCreator = "original_creator", _("original creator")
    Crew = "crew", _("crew")
    Curator = "curator", _("curator")
    # Organization roles
    Publisher = "publisher", _("publisher")
    Developer = "developer", _("developer")
    ProductionCompany = "production_company", _("production company")
    RecordLabel = "record_label", _("record label")
    Distributor = "distributor", _("distributor")
    Studio = "studio", _("studio")
    Troupe = "troupe", _("troupe")
    # Roles retained from the deprecated ItemPeopleRelation/PeopleRole vocabulary
    # so ItemCredit can faithfully represent every historical relation role.
    VoiceActor = "voice_actor", _("voice actor")
    PublishingHouse = "publishing_house", _("publishing house")
    Imprint = "imprint", _("imprint")


CREDIT_NAME_MAX_LENGTH = 1000
CREDIT_CHARACTER_MAX_LENGTH = 500


class ItemCredit(models.Model):
    """Links a person to an item with a role. Person FK is optional --
    when null, the credit is ad-hoc (name only, not linked to a People item)."""

    if TYPE_CHECKING:
        item_id: int
        person_id: int | None

    #: Per-request localized display name, set by
    #: ``ItemCredit.attach_localized_names``; not a DB field. Empty means
    #: "use the stored ``name`` snapshot" (see ``display_name``).
    _localized_name: str = ""

    item = models.ForeignKey("Item", on_delete=models.CASCADE, related_name="credits")
    person = models.ForeignKey(
        "People",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="credited_items",
    )
    role = models.CharField(_("role"), max_length=100, choices=CreditRole.choices)
    name = models.CharField(_("name"), max_length=CREDIT_NAME_MAX_LENGTH)
    character_name = models.CharField(
        _("character name"),
        blank=True,
        default="",
        max_length=CREDIT_CHARACTER_MAX_LENGTH,
    )
    order = models.IntegerField(default=0)

    class Meta:
        ordering = ["role", "order"]
        indexes = [
            models.Index(fields=["item", "role"]),
            models.Index(fields=["person"]),
            models.Index(fields=["name"]),
        ]

    @property
    def person_api_url(self) -> str | None:
        return self.person.api_url if self.person else None

    @property
    def display_name(self) -> str:
        """Request-localized name for display, else the stored snapshot.

        ``name`` is frozen at sync time, under the source's locale. The
        localized value is set by ``attach_localized_names``, which the item
        detail page and the item/credit API reads call; this never queries on
        its own, so card/list surfaces that skip it keep the snapshot.
        """
        return self._localized_name or self.name

    @staticmethod
    def attach_localized_names(credits: "Iterable[ItemCredit]") -> None:
        """Attach request-localized display names to ``credits``, in one query.

        The linked ``People``'s localized name lives in the heavy, deliberately
        deferred person ``metadata`` JSON, so fetch only that
        sub-key for all credited people at once instead of selecting it through
        ``Item.credits_prefetch``. Credits with no person keep their snapshot.
        """
        from .people import People

        by_person: dict[int, list[ItemCredit]] = {}
        for credit in credits:
            if credit.person_id:
                by_person.setdefault(credit.person_id, []).append(credit)
        if not by_person:
            return
        locales = get_current_locales()
        rows = People.objects.filter(pk__in=by_person).values_list(
            "pk", "metadata__localized_name"
        )
        for pk, localized in rows:
            name = localized_label_text(localized, locales)
            if name:
                for credit in by_person[pk]:
                    credit._localized_name = name

    def __str__(self):
        linked = f" -> {self.person}" if self.person else ""
        return f"{self.name} ({self.role}) on {self.item}{linked}"


class ExternalResourceSchema(Schema):
    url: str


class CreditSchema(Schema):
    role: str
    # Localized on API reads, which attach; ap_object and backups never
    # attach, so they keep the snapshot and stay locale-independent.
    name: str = Field(alias="display_name")
    character_name: str = ""
    person_url: str | None = Field(None, alias="person_api_url")


class BaseSchema(Schema):
    id: str = Field(alias="absolute_url")
    type: str = Field(alias="ap_object_type")
    uuid: str
    url: str
    api_url: str
    category: ItemCategory
    parent_uuid: str | None
    # display_title is deprecated, use title instead
    display_title: str = Field(deprecated=True)
    external_resources: list[ExternalResourceSchema] | None
    credits: list[CreditSchema] = Field([], alias="api_credits")


class ItemInSchema(Schema):
    type: str = Field(alias="get_type")
    title: str = Field(alias="display_title")
    description: str = Field(default="", alias="display_description")
    localized_title: list[LocalizedLabelSchema] = []
    localized_description: list[LocalizedLabelSchema] = []
    cover_image_url: str | None
    rating: float | None
    rating_count: int | None
    rating_distribution: list[int] | None
    tags: list[str] | None
    # brief is deprecated
    brief: str = Field(deprecated=True, alias="display_description")


class ItemSchema(BaseSchema, ItemInSchema):
    pass


class Item(PolymorphicModel):
    if TYPE_CHECKING:
        external_resources: QuerySet["ExternalResource"]
        collections: QuerySet["Collection"]
        merged_from_items: QuerySet["Item"]
        merged_to_item_id: int
        mark: "Mark"
        people_relations: QuerySet["ItemPeopleRelation"]
        credits: QuerySet["ItemCredit"]
        verified_creators: QuerySet["VerifiedCreator"]
        release_date: str | None
    schema: ClassVar[type[Schema]] = ItemSchema
    category: ItemCategory  # subclass must specify this
    type: ItemType  # subclass must specify this
    url_path = "item"  # subclass must specify this
    child_class = None  # subclass may specify this to allow link to parent item
    parent_class = None  # subclass may specify this to allow create child item
    # Public tags (cross-user, cleaned, top-20) are NOT computed on read. They
    # are attached explicitly only where shown -- the item detail view/API and
    # search results (from the precomputed index). Left None on list/feed/
    # discover surfaces so they neither render nor trigger the per-item tag
    # aggregation that was a slow query.
    tags: list[str] | None = None
    #: Shelf marks in the window the site sets for the spotlight, filled in by
    #: ``DiscoverGenerator`` on the cached discover items so cards can show it;
    #: not a DB field. None means unknown.
    recent_marks: int | None = None
    # the shelf owner's own grade, set by the profile views for cover cards
    owner_rating_grade: int | None = None
    #: The viewer's marked items a For you recommendation was found through,
    #: strongest first, set by ``for_you``; not a DB field.
    reco_seed_items: list["Item"] | None = None
    #: Values ``to_indexable_doc`` would otherwise query per item, filled in by
    #: ``prepare_indexable_batch``; not DB fields. None means "not batched".
    _indexable_tags: list[str] | None = None
    _indexable_mark_count: int | None = None
    uid = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)
    title = models.CharField(_("title"), max_length=1000, default="")
    brief = models.TextField(_("description"), blank=True, default="")
    primary_lookup_id_type = models.CharField(
        _("Primary ID Type"), blank=False, null=True, max_length=50
    )
    primary_lookup_id_value = models.CharField(
        _("Primary ID Value"),
        blank=False,
        null=True,
        max_length=1000,
        help_text="automatically detected, usually no change necessary, left empty if unsure",
    )
    metadata = models.JSONField(_("metadata"), blank=True, null=True, default=dict)
    cover = models.ImageField(
        _("cover"),
        upload_to=item_cover_path,
        default=MISSING_COVER,
        blank=True,
    )
    created_time = models.DateTimeField(auto_now_add=True)
    edited_time = models.DateTimeField(auto_now=True)
    is_protected = models.BooleanField(null=True)
    is_deleted = models.BooleanField(default=False, db_index=True)
    merged_to_item = models.ForeignKey(
        "Item",
        null=True,
        on_delete=models.SET_NULL,
        default=None,
        related_name="merged_from_items",
    )

    localized_title = jsondata.JSONField(
        verbose_name=_("title"),
        null=False,
        blank=True,
        default=list,
        schema=LOCALIZED_LABEL_SCHEMA,
    )

    localized_description = jsondata.JSONField(
        verbose_name=_("description"),
        null=False,
        blank=True,
        default=list,
        schema=LOCALIZED_DESCRIPTION_SCHEMA,
    )

    class Meta:
        indexes = [
            models.Index(fields=["primary_lookup_id_type", "primary_lookup_id_value"]),
            models.Index(fields=["edited_time"], name="item_edited_time_idx"),
        ]

    def is_deletable(self):
        return (
            not self.is_deleted
            and not self.merged_to_item_id
            and not self.merged_from_items.exists()
            and not self.child_items.exists()
        )

    def delete(
        self,
        using: Any = None,
        keep_parents: bool = False,
        soft: bool = True,
    ) -> tuple[int, dict[str, int]]:
        if soft:
            self.clear()
            self.is_deleted = True
            self.save(using=using)
            return 0, {}
        else:
            return super().delete(using=using, keep_parents=keep_parents)

    @cached_property
    def history(self):
        # can't use AuditlogHistoryField bc it will only return history with current content type
        return LogEntry.objects.filter(
            object_id=self.pk, content_type_id__in=list(item_content_types().values())
        )

    @cached_property
    def last_editor(self) -> "User | None":
        last_edit = self.history.order_by("-timestamp").first()
        return last_edit.actor if last_edit else None

    def clear(self):
        self.set_parent_item(None)
        self.primary_lookup_id_value = None
        self.primary_lookup_id_type = None
        for res in self.external_resources.all():
            res.item = None
            res.save()

    def __str__(self):
        return f"{self.__class__.__name__}|{self.pk}|{self.uuid} {self.primary_lookup_id_type}:{self.primary_lookup_id_value if self.primary_lookup_id_value else ''} ({self.display_title})"

    @classmethod
    def lookup_id_type_choices(cls):
        return IdType.choices

    @classmethod
    def lookup_id_cleanup(
        cls, lookup_id_type: str | IdType, lookup_id_value: str
    ) -> tuple[str | IdType, str] | tuple[None, None]:
        if not lookup_id_type or not lookup_id_value or not lookup_id_value.strip():
            return None, None
        return lookup_id_type, lookup_id_value.strip()

    @property
    def parent_item(self) -> "Item | None":
        return None

    @property
    def child_items(self) -> "QuerySet[Item]":
        return Item.objects.none()

    @property
    def child_item_ids(self) -> list[int]:
        return list(self.child_items.values_list("id", flat=True))

    def set_parent_item(self, value: Self | None):
        # raise ValueError("cannot set parent item")
        pass

    @property
    def parent_uuid(self) -> str | None:
        return self.parent_item.uuid if self.parent_item else None

    @property
    def sibling_items(self) -> "QuerySet[Item]":
        return Item.objects.none()

    @property
    def title_deco(self) -> str:
        return ""

    @property
    def sibling_item_ids(self) -> list[int]:
        return list(self.sibling_items.values_list("id", flat=True))

    @classmethod
    def get_ap_object_type(cls) -> str:
        return cls.__name__

    @property
    def ap_object_type(self) -> str:
        return self.get_ap_object_type()

    @property
    def ap_object(self):
        return self.schema.from_orm(self).model_dump()

    @property
    def ap_object_ref(self) -> dict[str, Any]:
        o = {
            "type": self.get_ap_object_type(),
            "href": self.absolute_url,
            "name": self.display_title,
        }
        if self.has_cover():
            o["image"] = self.cover_image_url or ""
        return o

    def log_action(self, changes: dict[str, Any]):
        LogEntry.objects.log_create(
            self, action=LogEntry.Action.UPDATE, changes=changes
        )

    def merge_to(self, to_item: Self | None):
        if to_item is None:
            if self.merged_to_item is not None:
                self.merged_to_item = None
                self.save()
            return
        if to_item.pk == self.pk:
            raise ValueError("cannot merge to self")
        if to_item.merged_to_item is not None:
            raise ValueError("cannot merge to item which is merged to another item")
        if to_item.is_deleted and not self.is_deleted:
            raise ValueError("cannot merge to item which is deleted")
        if not isinstance(to_item, self.__class__):
            raise ValueError("cannot merge to item in a different model")
        logger.debug(f"merging {self} to {to_item}")
        with transaction.atomic():
            self._merge_into(to_item)

    def _merge_into(self, to_item: Self) -> None:
        self.log_action({"!merged": [str(self.merged_to_item), str(to_item)]})
        # heal pre-migration metadata on both sides so legacy-only values
        # (e.g. year without release_date) survive the key-based copy below
        if isinstance(self.metadata, dict):
            type(self).normalize_legacy_metadata(self.metadata)
        updated = False
        if isinstance(to_item.metadata, dict):
            before = dict(to_item.metadata)
            type(to_item).normalize_legacy_metadata(to_item.metadata)
            updated |= to_item.metadata != before
        self.merged_to_item = to_item
        self.save()
        for res in self.external_resources.all():
            res.item = to_item
            res.save()
        for k in to_item.METADATA_COPY_LIST:
            v = getattr(self, k)
            if v:
                if to_item._should_replace_metadata(k, v):
                    setattr(to_item, k, v)
                    updated = True
                elif k in self.METADATA_MERGE_LIST:
                    setattr(to_item, k, uniq(getattr(to_item, k, []) + (v or [])))
                    updated = True
        if self.has_cover() and not to_item.has_cover():
            to_item.cover = self.cover
            updated = True
        updated |= to_item.normalize_metadata()
        # Reparent ItemCredits to the target item
        for credit in self.credits.all():
            existing = to_item.credits.filter(
                role=credit.role, name=credit.name
            ).first()
            if existing:
                if credit.character_name and not existing.character_name:
                    existing.character_name = credit.character_name
                    existing.save(update_fields=["character_name"])
                if credit.person and not existing.person:
                    existing.person = credit.person
                    existing.save(update_fields=["person"])
                credit.delete()
            else:
                credit.item = to_item
                credit.save()
                updated = True
        # Creator verifications do not transfer on merge: they prove ownership
        # of the source feed, not the target. Creators re-verify the target.
        for claim in self.verified_creators.all():
            self.log_action({"!creator_unverified": ["merged", str(claim.owner)]})
            claim.delete()
        to_item.log_action({"!merged_from": [str(self), str(to_item)]})
        if updated:
            to_item.save()

    @property
    def final_item(self) -> "Item":
        # iterative with a bound so a long or circular merge chain in the DB
        # cannot exhaust the stack in request hot paths
        item = self
        depth = 0
        while item.merged_to_item is not None:
            if depth >= 20:
                logger.error(f"merge chain too deep or circular for {self}")
                break
            item = item.merged_to_item
            depth += 1
        return item

    def recast_to(self, model: "type[Item]") -> "Item":
        logger.warning(f"recast item {self} to {model}")
        if isinstance(self, model):
            return self
        if not issubclass(model, Item):
            raise ValueError("invalid model to recast to")
        ct = ContentType.objects.get_for_model(model)
        old_ct = self.polymorphic_ctype
        if not old_ct:
            raise ValueError("cannot recast item without polymorphic_ctype")
        tbl = self.__class__._meta.db_table
        # atomic, or a failure between the insert and the delete leaves a base
        # row whose ctype points at a missing child row
        with transaction.atomic(), disable_auditlog():
            # disable audit as serialization won't work here
            obj = model(item_ptr_id=self.pk, polymorphic_ctype=ct)
            obj.save_base(raw=True)
            # not obj.save(): it would index this still blank instance
            Item.objects.filter(pk=self.pk).update(polymorphic_ctype=ct)
            with connection.cursor() as cursor:
                cursor.execute(f"DELETE FROM {tbl} WHERE item_ptr_id = %s", [self.pk])
        obj = model.objects.get(pk=obj.pk)
        obj.update_index()
        obj.log_action({"!recast": [old_ct.model, ct.model]})
        return obj

    @property
    def uuid(self):
        return b62_encode(self.uid.int).zfill(22)

    @property
    def url(self):
        return f"/{self.url_path}/{self.uuid}"

    @property
    def absolute_url(self):
        return f"{settings.SITE_INFO['site_url']}{self.url}"

    @property
    def api_url(self):
        return f"/api{self.url}"

    def get_type(self) -> str:
        return self.__class__.__name__

    @property
    def class_name(self) -> str:
        return self.__class__.__name__.lower()

    def get_localized_title(self) -> str | None:
        return localized_label_text(self.localized_title)

    def get_localized_description(self) -> str | None:
        return localized_label_text(self.localized_description)

    @cached_property
    def display_resources(self) -> "list[ExternalResource]":
        resources = list(self.external_resources.all())
        types = {res.id_type for res in resources}
        if IdType.WikiData in types or not self.parent_item:
            return resources
        wd = self.parent_item.external_resources.filter(id_type=IdType.WikiData).first()
        if wd:
            resources.append(wd)
        return resources

    @cached_property
    def display_title(self) -> str:
        # return title in current locale if possible, otherwise any title
        return (self.get_localized_title() or self.title) or (
            self.localized_title[0]["text"] if self.localized_title else ""
        )

    @cached_property
    def additional_title(self) -> list[str]:
        title = self.display_title
        return uniq([t["text"] for t in self.localized_title if t["text"] != title])

    @cached_property
    def display_description(self) -> str:
        return (
            self.get_localized_description()
            or self.brief
            or (
                self.localized_description[0]["text"]
                if self.localized_description
                else ""
            )
        )

    @property
    def brief_description(self):
        return (str(self.display_description) or "")[:155]

    @staticmethod
    def languages_fit(language: Any, titles: Any, codes: Container[str]) -> bool:
        """Whether an item with this ``language`` and these localized ``titles``
        suits someone who reads ``codes``.

        An item without a known language suits everyone. Otherwise its own
        language or one of its non-empty localized titles must be in ``codes``.
        """
        if not language:
            languages = []
        elif isinstance(language, list):
            languages = language
        else:  # legacy scalar, read as ArrayField.from_json reads it
            languages = [language]
        if not languages or UNKNOWN_LANGUAGE_CODE in languages:
            return True
        return any(code in codes for code in languages) or any(
            isinstance(t, dict)
            and t.get("text")
            and (lang := t.get("lang")) is not None
            and lang in codes
            for t in titles or []
        )

    def in_languages(self, codes: Container[str]) -> bool:
        meta = self.metadata or {}
        return Item.languages_fit(
            meta.get("language"), meta.get("localized_title"), codes
        )

    @staticmethod
    def ids_in_languages(ids: Iterable[int], codes: Container[str]) -> set[int]:
        """Those of ``ids`` whose items are ``in_languages(codes)``, reading only
        the two metadata keys the rule needs."""
        rows = Item.objects.filter(pk__in=ids).values_list(
            "pk", "metadata__language", "metadata__localized_title"
        )
        return {
            pk
            for pk, language, titles in rows
            if Item.languages_fit(language, titles, codes)
        }

    def to_indexable_titles(self) -> list[str]:
        titles = [t["text"] for t in self.localized_title if t["text"]]
        if self.parent_item:
            titles += self.parent_item.to_indexable_titles()
        return list(set(titles))

    def to_indexable_doc(self) -> dict[str, str | int | list[str] | list[int]]:
        from journal.models import TagManager

        from .people import PeopleRole

        org_roles = PeopleRole.organization_roles()
        people: list[str] = []
        company: list[str] = []
        for role, credits in self.role_credits.items():
            names = [c.name for c in credits]
            if role in org_roles:
                company.extend(names)
            else:
                people.extend(names)
        tags = self._indexable_tags
        if tags is None:
            tags = TagManager.indexable_tags_for_item(self)
        mark_count = self._indexable_mark_count
        if mark_count is None:
            mark_count = self.mark_count
        doc = {
            "id": str(self.pk),
            "item_id": [self.pk],
            "item_class": self.__class__.__name__,
            "title": self.to_indexable_titles(),
            # Aggregate public tags here (at index time, async) rather than on
            # every page render; read paths reuse this indexed value.
            "tag": tags,
            "mark_count": mark_count,
            "language": getattr(self, "language", None) or [],
            "people": people,
            "company": company,
        }
        return doc

    def update_index(self, later: bool = False):
        from catalog.search import CatalogIndex

        if later:
            CatalogIndex.enqueue_replace_items([self.pk])
        else:
            index = CatalogIndex.instance()
            index.replace_item(self)

    @staticmethod
    def enqueue_index_update(item_ids: list[int]) -> None:
        from catalog.search import CatalogIndex

        CatalogIndex.enqueue_replace_items(item_ids)

    def delete_index(self):
        from catalog.search import CatalogIndex

        CatalogIndex.instance().delete_item(self)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.update_index()

    @classmethod
    def get_by_url(cls, url_or_b62: str, resolve_merge=False) -> Self | None:
        b62 = url_or_b62.strip().split("/")[-1]
        if len(b62) not in [21, 22]:
            r = re.search(r"[A-Za-z0-9]{21,22}", url_or_b62)
            if r:
                b62 = r[0]
        try:
            item = cls.objects.get(uid=uuid.UUID(int=b62_decode(b62)))
            if resolve_merge:
                resolve_cnt = 5
                while item.merged_to_item and resolve_cnt > 0:
                    target = item.merged_to_item
                    assert isinstance(target, cls)
                    item = target
                    resolve_cnt -= 1
                if resolve_cnt == 0:
                    logger.error(
                        "resolve merge loop error for item", extra={"item": item}
                    )
                    item = None
        except Exception:
            item = None
        if item is not None and item.__class__ is Item:
            # polymorphic falls back to the base row when the child row is gone
            logger.error("item has no subclass row", extra={"item": item})
            item = None
        return item

    @classmethod
    def get_by_ap_object(cls, ap_obj: dict) -> "Item | None":
        """Resolve an inbound ActivityPub item descriptor to a local ``Item``.

        Looks like ``{"type": "Edition", "href": "https://..."}``. Local URLs
        are resolved directly; remote URLs are dispatched through
        ``SiteManager`` to fetch and cache the catalog metadata. Returns
        ``None`` for unsupported types (currently TVEpisode / PodcastEpisode)
        or unmatchable URLs.
        """
        from catalog.common import SiteManager
        from catalog.sites.fedi import FediverseInstance
        from common.validators import is_valid_url

        url = ap_obj.get("href")
        if not url:
            return None
        typ = ap_obj.get("type") or ""
        if FediverseInstance.is_local_item_url(url):
            item = cls.get_by_url(url, True)
            if not item:
                logger.warning(f"Item not found for {url}")
            return item
        if typ in ("TVEpisode", "PodcastEpisode"):
            # TODO: resolve parent first, then locate the episode.
            logger.debug(f"{typ}:{url} not supported yet")
            return None
        # SSRF gate for the remote-fetch path. ``site.get_resource_ready`` will
        # issue outbound HTTP; reject unsafe URLs (private/loopback, non-HTTPS,
        # malformed) here so a malicious AP payload cannot use a Note's
        # ``tag[].href`` or a Collection's ``orderedItems[].withRegardTo`` to
        # probe internal infrastructure.
        if not is_valid_url(url):
            logger.warning(f"Item.get_by_ap_object: refusing unsafe URL {url!r}")
            return None
        site = SiteManager.get_site_by_url(url)
        if not site:
            logger.warning(f"Site not found for {url}")
            return None
        if isinstance(site, FediverseInstance):
            existing = site.get_local_item_from_external_resources()
            if existing:
                return existing
        try:
            site.get_resource_ready()
        except Exception:
            site.clear_cache()
        item = site.get_item()
        if not item:
            logger.error(f"Item not fetched for {url}")
        return item

    @classmethod
    def get_by_remote_url(cls, url: str) -> "Item | None":
        url_ = url.replace("/~neodb~/", "/")
        if url_.startswith(settings.SITE_INFO["site_url"]):
            return cls.get_by_url(url_, True)
        r = ExternalResource.objects.filter(url=url_).first()
        return r.item if r else None

    @classmethod
    def get_by_remote_urls(cls, urls: Iterable[str]) -> "dict[str, Item]":
        """Batch ``get_by_remote_url``, keyed by the given urls; misses are omitted."""
        found: dict[str, Item] = {}
        remote: dict[str, list[str]] = {}
        for url in urls:
            url_ = url.replace("/~neodb~/", "/")
            if url_.startswith(settings.SITE_INFO["site_url"]):
                item = cls.get_by_url(url_, True)
                if item:
                    found[url] = item
            else:
                remote.setdefault(url_, []).append(url)
        remote_urls = list(remote)
        for start in range(0, len(remote_urls), 1000):
            item_ids = dict(
                ExternalResource.objects.filter(
                    url__in=remote_urls[start : start + 1000], item__isnull=False
                ).values_list("url", "item_id")
            )
            items = {
                i.pk: i for i in Item.objects.filter(pk__in=set(item_ids.values()))
            }
            for url_, item_id in item_ids.items():
                if item_id in items:
                    for url in remote[url_]:
                        found[url] = items[item_id]
        return found

    @classmethod
    def get_by_ids(cls, ids: list[int]):
        if not ids:
            return cls.objects.none()
        select = {f"id_{i}": f"id={i}" for i in ids}
        order = [f"-id_{i}" for i in ids]
        # Result cards only read url/site_name/site_label, so skip the large
        # metadata/other_lookup_ids JSON columns.
        items = (
            cls.objects.filter(pk__in=ids, is_deleted=False)
            .prefetch_related(cls.external_resources_prefetch())
            .extra(select=select, order_by=order)
        )
        return items

    @classmethod
    def get_final_items(cls, items: Iterable["Item"]) -> list["Item"]:
        return [j for j in [i.final_item for i in items] if not j.is_deleted]

    @staticmethod
    def prefetch_parent_items(items: "Iterable[Item]") -> None:
        """Batch-prefetch parent item relationships to avoid N+1 queries.

        Call this on a list of polymorphic Item instances before rendering
        templates that access item.parent_item (e.g. _item_card_metadata_base).
        Note: Edition is excluded because the template short-circuits
        parent_item access for editions (type.value == 'edition'). Callers
        that serialize through ItemSchema (which reads parent_uuid
        unconditionally) should additionally call ``Item.prefetch_edition_works``.
        """
        from .exhibition import Exhibition
        from .performance import Performance, PerformanceProduction
        from .place import Place
        from .podcast import PodcastEpisode
        from .tv import TVEpisode, TVSeason

        tvseasons: list[TVSeason] = []
        tvepisodes: list[TVEpisode] = []
        podcastepisodes: list[PodcastEpisode] = []
        performanceproductions: list[PerformanceProduction] = []
        places: list[Place] = []
        events: list[Exhibition | Performance | PerformanceProduction] = []

        for i in items:
            if isinstance(i, TVSeason):
                tvseasons.append(i)
            elif isinstance(i, TVEpisode):
                tvepisodes.append(i)
            elif isinstance(i, PodcastEpisode):
                podcastepisodes.append(i)
            elif isinstance(i, PerformanceProduction):
                performanceproductions.append(i)
                events.append(i)
            elif isinstance(i, Place):
                places.append(i)
            elif isinstance(i, (Exhibition, Performance)):
                events.append(i)

        if tvseasons:
            prefetch_related_objects(tvseasons, "show")
        if tvepisodes:
            prefetch_related_objects(tvepisodes, "season")
        if podcastepisodes:
            prefetch_related_objects(podcastepisodes, "program")
        if performanceproductions:
            prefetch_related_objects(performanceproductions, "show")
        if places:
            # PlaceSchema reads the direct parent
            prefetch_related_objects(places, "within")
        # one prefetch per model: prefetch_related_objects reads the
        # relation from the first instance only
        for cls in (Exhibition, Performance, PerformanceProduction):
            held = [i for i in events if type(i) is cls]
            if held:
                Item._prefetch_venues(held)

    @staticmethod
    def _prefetch_venues(items: "list[Any]") -> None:
        """The venue of each item, with the URLs its reference carries."""
        prefetch_related_objects(
            items,
            "venue",
            Item.external_resources_prefetch(lookup="venue__external_resources"),
        )

    @staticmethod
    def prefetch_latest_episodes(items: "Iterable[Item]") -> None:
        """Batch-attach each podcast's newest episode for item cards.

        ``_item_card_metadata_podcast.html`` renders a play button for
        ``Podcast.latest_episode``; without this every podcast card fires its
        own ORDER BY pub_date LIMIT 1 query. This is the mixed-list form of
        what ``profile_shelf_items`` does with an all-podcast list: it picks
        the shows out of a page of polymorphic items and shares the single
        ``latest_by_program`` query behind them.
        """
        from .podcast import Podcast, PodcastEpisode

        podcasts = {i.pk: i for i in items if isinstance(i, Podcast)}
        if not podcasts:
            return
        episodes = PodcastEpisode.latest_by_program(list(podcasts))
        for pk, podcast in podcasts.items():
            episode = episodes.get(pk)
            if episode:
                # the show is already loaded here, so reuse that instance
                # rather than the one select_related built; the card reads the
                # episode cover through it
                episode.program = podcast
            podcast.latest_episode = episode

    @staticmethod
    def prepare_indexable_batch(items: "list[Item]") -> None:
        """Load everything ``to_indexable_doc`` needs for a batch of items.

        Without this each item costs one query for its credits, one for its
        public tags, one for its mark count, and for a TVSeason one more for
        the parent title.
        """
        from journal.models import Mark, TagManager

        if not items:
            return
        prefetch_related_objects(items, Item.credits_prefetch())
        Item.prefetch_parent_items(items)
        tags = TagManager.indexable_tags_for_items([i.pk for i in items])
        mark_counts = Mark.get_mark_count_for_items(items)
        for i in items:
            i._indexable_tags = tags.get(i.pk, [])
            i._indexable_mark_count = mark_counts.get(i.pk, 0)

    @staticmethod
    def credits_prefetch() -> models.Prefetch:
        """Optimized ``Prefetch`` for ``item.credits`` used by templates/APIs.

        ``_credits.html`` and the API ``CreditSchema`` only read
        ``credit.display_name``/``role`` and ``credit.person.url`` (which needs
        the person's ``uid``/``people_type``). Restrict the ``select_related``
        join to those columns so the batch prefetch no longer pulls the large
        ``metadata`` JSON on each credited person, which made it a slow DB
        query.

        This intentionally does NOT load ``localized_name`` (which lives in the
        deferred ``metadata`` JSON): to localize credit names for display, call
        ``attach_localized_credit_names`` instead, which fetches only that JSON
        sub-key in one bounded query.
        """
        return models.Prefetch(
            "credits",
            queryset=ItemCredit.objects.select_related("person").only(
                "item_id",
                "person_id",
                "role",
                "name",
                "character_name",
                "order",
                "person__uid",
                "person__people_type",
            ),
        )

    @staticmethod
    def attach_localized_credit_names(items: "Iterable[Item]") -> None:
        """Attach request-localized display names to each item's credits.

        Collects every item's credits into one ``ItemCredit.attach_localized_names``
        call. For display surfaces -- the item detail page and API -- after
        credits are loaded; canonical outputs (ap_object, backups, import
        matching) never call it and keep the snapshot.
        """
        credits: list[ItemCredit] = []
        for it in items:
            if it is None:
                continue
            for group in it.role_credits.values():
                credits.extend(group)
        ItemCredit.attach_localized_names(credits)

    @staticmethod
    def external_resources_prefetch(
        *, lookup: str = "external_resources", with_metadata: bool = False
    ) -> models.Prefetch:
        """``Prefetch`` for external_resources that drops the large metadata /
        other_lookup_ids JSON; cards and the API only
        read url/site_name/site_label. Pass ``with_metadata=True`` for embed
        surfaces (item detail, feed cards) where ``Album.get_embed_link`` reads
        ``res.metadata``; ``lookup`` sets the relation path for nested prefetch.
        """
        fields = ["id", "item_id", "id_type", "id_value", "url"]
        if with_metadata:
            fields.append("metadata")
        return models.Prefetch(lookup, queryset=ExternalResource.objects.only(*fields))

    @staticmethod
    def prefetch_credits(items: "Iterable[Item]") -> None:
        """Batch-prefetch credits (with person) for templates that render
        ``item.role_credits`` per card. Without this, each card fires a
        ``catalog_itemcredit`` join query.
        """
        item_list = [i for i in items if i is not None]
        if not item_list:
            return
        prefetch_related_objects(item_list, Item.credits_prefetch())

    @staticmethod
    def prefetch_edition_works(items: "Iterable[Item]") -> None:
        """Batch-prefetch Edition.works for ItemSchema/parent_uuid serialization.

        Edition.parent_item calls Edition.get_work() -> self.works.all()[0],
        which would fire one ORDER-BY-pk-LIMIT-1 query per edition when the
        schema reads parent_uuid. Templates that short-circuit parent_item for
        editions don't need this.
        """
        from .book import Edition

        editions = [i for i in items if isinstance(i, Edition)]
        if editions:
            prefetch_related_objects(editions, "works")

    @staticmethod
    def descendant_ids_with_ancestor_in(item_ids: "Iterable[int]") -> set[int]:
        """IDs within item_ids whose parent (or grandparent, for TVEpisode)
        is also in item_ids.

        Used to hide redundant child entries when both the parent and child
        appear in a list (e.g. Work + its Edition, TVShow + its TVSeason).
        Runs a bounded set of indexed id-only lookups; no item rows are
        fetched.
        """
        from .book import Work
        from .performance import PerformanceProduction
        from .podcast import PodcastEpisode
        from .tv import TVEpisode, TVSeason

        ids = list(item_ids)
        hidden: set[int] = set()
        if not ids:
            return hidden

        # Edition -> Work via Work.editions M2M
        hidden.update(
            Work.editions.through.objects.filter(
                edition_id__in=ids, work_id__in=ids
            ).values_list("edition_id", flat=True)
        )
        # TVSeason -> TVShow
        hidden.update(
            TVSeason.objects.filter(pk__in=ids, show_id__in=ids).values_list(
                "pk", flat=True
            )
        )
        # TVEpisode -> TVSeason or TVShow (grandparent)
        hidden.update(
            TVEpisode.objects.filter(pk__in=ids)
            .filter(Q(season_id__in=ids) | Q(season__show_id__in=ids))
            .values_list("pk", flat=True)
        )
        # PodcastEpisode -> Podcast
        hidden.update(
            PodcastEpisode.objects.filter(pk__in=ids, program_id__in=ids).values_list(
                "pk", flat=True
            )
        )
        # PerformanceProduction -> Performance
        hidden.update(
            PerformanceProduction.objects.filter(
                pk__in=ids, show_id__in=ids
            ).values_list("pk", flat=True)
        )
        return hidden

    METADATA_COPY_LIST = [
        # "title",
        # "brief",
        "localized_title",
        "localized_description",
    ]  # list of metadata keys to copy from resource to item
    METADATA_MERGE_LIST = [
        "localized_title",
        "localized_description",
    ]

    @classmethod
    def normalize_legacy_metadata(cls, metadata: dict[str, Any]) -> None:
        """Translate older metadata key/value shapes from federated peers,
        backups, or pre-migration local DB into the current schema.

        Mutates ``metadata`` in place. Subclasses extend for their own
        legacy fields; call ``super()`` to chain.
        """
        normalize_legacy_text_metadata(metadata)

    @classmethod
    def copy_metadata(cls, metadata: dict[str, Any]) -> dict[str, Any]:
        d = {
            k: v
            for k, v in metadata.items()
            if k in cls.METADATA_COPY_LIST and v is not None
        }
        d = {k: uniq(v) if k in cls.METADATA_MERGE_LIST else v for k, v in d.items()}
        return d

    def has_cover(self) -> bool:
        return not is_missing_cover(self.cover)

    @property
    def cover_image_url(self) -> str | None:
        return get_file_absolute_url(self.cover)

    @property
    def default_cover_image_url(self) -> str:
        category = getattr(self, "category", None)
        return get_default_cover_image_url(
            str(category) if category in ItemCategory.values else None
        )

    @property
    def display_cover_image_url(self) -> str:
        return self.cover_image_url or self.default_cover_image_url

    # Mapping from jsondata field name to CreditRole value for auto-sync
    CREDIT_FIELD_MAPPING: dict[str, str] = {}

    @classmethod
    def credit_role_choices(cls):
        """CreditRole choices relevant to this item class.

        Derived from the class's `available_roles` (PeopleRole values share
        string values with CreditRole) plus any role in CREDIT_FIELD_MAPPING.
        Falls back to all CreditRole choices if neither is set.
        """
        allowed: set[str] = {str(r) for r in getattr(cls, "available_roles", [])}
        allowed.update(cls.CREDIT_FIELD_MAPPING.values())
        allowed &= set(CreditRole.values)
        if not allowed:
            return list(CreditRole.choices)
        return [(v, label) for v, label in CreditRole.choices if v in allowed]

    @classmethod
    def create_from_external_resource(cls, p: "ExternalResource") -> Self:
        logger.debug(f"creating new item from {p}")
        cls.normalize_legacy_metadata(p.metadata)
        obj = cls.copy_metadata(p.metadata)
        item = cls(**obj)
        if p.has_cover():
            item.cover = p.cover
        item.normalize_metadata([p])
        # the schema reads relations, so it can only validate a saved row;
        # roll back on failure, or every retry leaves an unlinked item behind
        try:
            with transaction.atomic():
                item.save()
                item.ap_object  # validate schema
        except Exception:
            if item.pk:
                try:
                    item.delete_index()
                except Exception as e:
                    logger.warning(f"index cleanup failed for {item.pk}: {e}")
            raise
        item.sync_credits_from_metadata()
        return item

    @staticmethod
    def _lookup_id_candidates(
        resources: "list[ExternalResource]",
    ) -> list[tuple[str, str]]:
        """Every (id_type, id_value) known to these resources, best first.

        Resources are walked in display order, so the ordering does not depend
        on the queryset's row order; within a resource its own id comes before
        the ids it merely references. The first occurrence of a type wins.
        """
        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for res in ExternalResource.sort_for_display(resources):
            ids = [(res.id_type, res.id_value)] + sorted(
                (res.other_lookup_ids or {}).items()
            )
            for t, v in ids:
                if not t or not v or t in seen:
                    continue
                seen.add(t)
                candidates.append((t, v))
        return candidates

    def _update_primary_lookup_id(self, override_resources=None) -> bool:
        """
        Update primary_lookup_id from external resources
        """
        resources = self._resources_for_normalize(override_resources)
        candidates = self._lookup_id_candidates(resources)
        lookup_ids = dict(candidates)
        if not lookup_ids:
            logger.warning(f"Item {self}: no available lookup_ids")
            return False
        pid = (None, None)
        for t in IdealIdTypes:
            if t in lookup_ids and lookup_ids[t]:
                pid = (t, lookup_ids[t])
                break
        if pid == (None, None):
            # a peer instance's own url identifies the peer, not the work, so
            # it only wins when nothing else is known
            pid = next(
                ((t, v) for t, v in candidates if t != IdType.Fediverse),
                candidates[0],
            )
        if (
            self.primary_lookup_id_type,
            self.primary_lookup_id_value,
        ) != pid and pid != (None, None):
            self.primary_lookup_id_type = pid[0]
            self.primary_lookup_id_value = pid[1]
            logger.debug(f"Updated primary_lookup_id for {self} to {pid}")
            return True
        return False

    def _demote_wikidata_descriptions(self, override_resources=None) -> bool:
        """Move Wikidata-sourced entries to the end of ``localized_description``.

        Wikidata descriptions are short disambiguators, not synopses, and must
        not outrank a richer source that merged later (#1806). Matching on the
        stored resource metadata keeps this independent of fetch order.
        """
        if not self.localized_description:
            return False
        resources = self._resources_for_normalize(override_resources)
        wikidata = {
            (d.get("lang"), d.get("text"))
            for res in resources
            if res.id_type == IdType.WikiData
            for d in (res.metadata or {}).get("localized_description") or []
        }
        if not wikidata:
            return False
        kept = []
        demoted = []
        for d in self.localized_description:
            target = demoted if (d.get("lang"), d.get("text")) in wikidata else kept
            target.append(d)
        reordered = kept + demoted
        if reordered == self.localized_description:
            return False
        self.localized_description = reordered
        return True

    def _normalize_languages(self):
        changed = False
        if hasattr(self, "language"):  # normalize language list
            language = normalize_languages(self.language)
            if self.language != language:
                self.language = language
                changed = True
        return changed

    def _normalize_genres(self) -> bool:
        changed = False
        if hasattr(self, "genre"):
            genre = normalize_genres(self.genre)
            if self.genre != genre:
                self.genre = genre
                changed = True
        return changed

    def _normalize_countries(self) -> bool:
        changed = False
        if hasattr(self, "origin_country") and self.origin_country:
            countries = normalize_countries(self.origin_country)
            if self.origin_country != countries:
                self.origin_country = countries
                changed = True
        return changed

    def _normalize_music_formats(self) -> bool:
        changed = False
        if hasattr(self, "album_type") and self.album_type:
            album_type = normalize_album_types(self.album_type)
            if self.album_type != album_type:
                self.album_type = album_type
                changed = True
        if hasattr(self, "media_format") and self.media_format:
            media_format = normalize_media_formats(self.media_format)
            if self.media_format != media_format:
                self.media_format = media_format
                changed = True
        return changed

    def _normalize_platforms(self) -> bool:
        changed = False
        if hasattr(self, "platform") and self.platform:
            platform = normalize_game_platforms(self.platform)
            if self.platform != platform:
                self.platform = platform
                changed = True
        return changed

    def _normalize_release_date(self) -> bool:
        rd = getattr(self, "release_date", None)
        if isinstance(rd, str) and rd:
            p = parse_partial_date(rd)
            if p and p != rd:
                setattr(self, "release_date", p)
                return True
        return False

    def _resources_for_normalize(
        self, override_resources: "list[ExternalResource] | None"
    ) -> "list[ExternalResource]":
        if override_resources is None:
            return list(self.external_resources.all())
        return override_resources

    def normalize_metadata(self, override_resources=None) -> bool:
        # resolve the resource list once; several normalizers consume it
        resources = self._resources_for_normalize(override_resources)
        r = self._update_primary_lookup_id(resources)
        r |= self._normalize_languages()
        r |= self._normalize_genres()
        r |= self._normalize_countries()
        r |= self._normalize_music_formats()
        r |= self._normalize_platforms()
        r |= self._normalize_release_date()
        r |= self._demote_wikidata_descriptions(resources)
        return r

    def _should_replace_metadata(self, key, incoming, overwrite=False) -> bool:
        return overwrite or not getattr(self, key)

    def merge_data_from_external_resource(
        self, p: "ExternalResource", ignore_existing_content: bool = False
    ):
        logger.debug(f"merging data from {p} to {self}")
        type(self).normalize_legacy_metadata(p.metadata)
        for k in self.METADATA_COPY_LIST:
            v = p.metadata.get(k)
            if v:
                if self._should_replace_metadata(k, v, ignore_existing_content):
                    setattr(self, k, v)
                elif k in self.METADATA_MERGE_LIST:
                    setattr(self, k, uniq(getattr(self, k, []) + (v or [])))
        if p.cover and (not self.has_cover() or ignore_existing_content):
            self.cover = p.cover
        self.normalize_metadata()
        self.save()
        self.ap_object  # validate schema
        self.sync_credits_from_metadata()

    def sync_credits_from_metadata(self, prune: bool = True):
        """Sync ItemCredit rows from jsondata credit fields.

        For each role mapped in CREDIT_FIELD_MAPPING, rebuild ItemCredit rows
        from the jsondata list: create/update matching rows, link to a People
        when the raw value is a /people|person|organization/<uuid> reference
        or when an existing ItemCredit for the same name is already linked.
        When a People is resolved, the jsondata entry is rewritten to the
        canonical ``person.url`` form so subsequent edits show a link; other
        entries are stripped of surrounding whitespace, and duplicates by
        name or person are dropped. When ``prune`` is true, ItemCredit rows
        no longer present are deleted.
        """
        if not self.CREDIT_FIELD_MAPPING:
            return

        managed_roles = set(self.CREDIT_FIELD_MAPPING.values())
        existing_by_role: dict[str, list[ItemCredit]] = {}
        for c in self.credits.select_related("person").filter(role__in=managed_roles):
            existing_by_role.setdefault(c.role, []).append(c)

        entries_by_field = {
            f: _parse_credit_entries(getattr(self, f, None))
            for f in self.CREDIT_FIELD_MAPPING
        }
        people_by_uid = _resolve_credit_people(
            e.name for entries in entries_by_field.values() for e in entries
        )

        metadata_changed = False
        for field_name, role in self.CREDIT_FIELD_MAPPING.items():
            existing = existing_by_role.get(role, [])
            new_values, desired = _canonicalize_credit_entries(
                entries_by_field[field_name], people_by_uid, existing
            )
            if new_values != (getattr(self, field_name, None) or []):
                setattr(self, field_name, new_values)
                metadata_changed = True
            self._reconcile_credits(role, desired, existing, prune)

        if metadata_changed:
            self.save(update_fields=["metadata"])
        # Invalidate cached credits so subsequent reads reflect the new data
        self.__dict__.pop("role_credits", None)
        self.__dict__.pop("api_credits", None)

    def _reconcile_credits(
        self,
        role: str,
        desired: "list[tuple[str, str, People | None]]",
        existing: "list[ItemCredit]",
        prune: bool,
    ) -> None:
        """Make the ItemCredit rows of ``role`` match ``desired`` in order.

        A linked row is reused by person, so its stored name snapshot survives
        a sync under another locale; an unlinked row is reused by stripped name.
        """

        def _key(name: str, person_id: int | None) -> tuple[str, int | None]:
            return ("", person_id) if person_id else (name.strip(), None)

        existing_by_key: dict[tuple[str, int | None], list[ItemCredit]] = {}
        for c in existing:
            existing_by_key.setdefault(_key(c.name, c.person_id), []).append(c)

        used_pks: set[int] = set()
        for order, (name, character, person) in enumerate(desired):
            # jsondata keeps the full text; the row holds only what fits, e.g.
            # one actor credited with dozens of roles in a revue
            name = name[:CREDIT_NAME_MAX_LENGTH]
            character = character[:CREDIT_CHARACTER_MAX_LENGTH]
            candidates = existing_by_key.get(_key(name, person.pk if person else None))
            if candidates:
                # Prefer the row already carrying this character, so one person
                # credited under two characters keeps both rows intact.
                idx = next(
                    (
                        i
                        for i, c in enumerate(candidates)
                        if (c.character_name or "") == character
                    ),
                    0,
                )
                credit = candidates.pop(idx)
                used_pks.add(credit.pk)
                update_fields = []
                # unlinked rows matched by stripped name: store the stripped
                # form, which the exact-name link-back needs; linked rows keep
                # their name snapshot
                if person is None and credit.name != name:
                    credit.name = name
                    update_fields.append("name")
                if credit.order != order:
                    credit.order = order
                    update_fields.append("order")
                if (credit.character_name or "") != character:
                    credit.character_name = character
                    update_fields.append("character_name")
                if update_fields:
                    credit.save(update_fields=update_fields)
            else:
                ItemCredit.objects.create(
                    item=self,
                    role=role,
                    name=name,
                    character_name=character,
                    person=person,
                    order=order,
                )

        if prune:
            stale = [c.pk for c in existing if c.pk not in used_pks]
            if stale:
                ItemCredit.objects.filter(pk__in=stale).delete()

    def process_fetched_item(
        self, fetched: Self, link_type: "ExternalResource.LinkType"
    ) -> bool:
        """Subclass may override this"""
        return False

    def is_editable(self):
        return not self.is_deleted and self.merged_to_item is None

    @cached_property
    def verified_creator_list(self) -> "list[VerifiedCreator]":
        from .creator import VerifiedCreator

        return list(
            self.verified_creators.filter(
                state=VerifiedCreator.State.VERIFIED
            ).select_related("owner")
        )

    def is_editable_by(self, user: "User | AnonymousUser | None") -> bool:
        """Whether the user may change metadata of this item.

        Staff lock (is_protected) trumps creator verification. Child items
        (e.g. podcast episodes) inherit the parent's creator lock.
        """
        if not user or not user.is_authenticated:
            return False
        if user.is_staff:
            return True
        if self.is_protected or not self.is_editable():
            return False
        creators = list(self.verified_creator_list)
        parent = self.parent_item
        if parent:
            creators += parent.verified_creator_list
        if creators:
            from .creator import user_controls_owner

            # a claim may be attributed to the user's linked Mastodon identity,
            # not their local one, but they still control it
            if not any(user_controls_owner(user, c.owner) for c in creators):
                return False
        return True

    def get_people_by_role(self, role: "PeopleRole"):
        from .people import People

        return People.objects.filter(
            credited_items__item=self, credited_items__role=role
        ).distinct()

    def get_credits_by_role(self, role: str) -> "QuerySet[ItemCredit]":
        return self.credits.filter(role=role).select_related("person")

    def _credits_with_person(self) -> list["ItemCredit"]:
        # Use the prefetch cache when callers have prefetched
        # `credits` (ideally with `credits__person`). Applying
        # `.select_related("person")` here would bypass that cache
        # and re-query once per item.
        if "credits" in getattr(self, "_prefetched_objects_cache", {}):
            return list(self.credits.all())
        return list(self.credits.select_related("person").all())

    @cached_property
    def api_credits(self) -> list["ItemCredit"]:
        """Credits for API serialization.

        Flattens ``role_credits`` (same ordering: credits are stored by
        ``role``, ``order``) rather than re-reading the relation, so both hold
        the same objects and ``attach_localized_credit_names``, which walks
        ``role_credits``, reaches what the API serializes.
        """
        return [c for group in self.role_credits.values() for c in group]

    def credit_names_by_role(self, role: str) -> list[str]:
        """Return credit names as list[str] from the credits table.

        Follows ``display_name``, so the per-role schema fields and the
        schema.org markup match the localized ``credits`` beside them wherever
        the request attached. Callers that never attach -- ``ap_object``,
        catalog backups, StoryGraph import matching -- keep the snapshot.
        """
        return [c.display_name for c in self.role_credits.get(role, [])]

    @cached_property
    def role_credits(self) -> dict[str, list["ItemCredit"]]:
        """All credits grouped by role, for template access."""
        result: dict[str, list[ItemCredit]] = {}
        for credit in self._credits_with_person():
            result.setdefault(credit.role, []).append(credit)
        return result

    @property
    def mark_count(self):
        from journal.models import Mark

        return Mark.get_mark_count_for_item(self)

    @cached_property
    def rating_info(self):
        from journal.models import Rating

        return Rating.get_info_for_item(self)

    @property
    def rating(self):
        return self.rating_info.get("average")

    @cached_property
    def rating_count(self):
        return self.rating_info.get("count")

    @cached_property
    def rating_distribution(self):
        return self.rating_info.get("distribution")

    def journal_exists(self):
        from journal.models import journal_exists_for_item

        return journal_exists_for_item(self)

    def to_schema_org(self):
        data: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Thing",
            "name": self.display_title,
            "url": self.absolute_url,
        }

        if self.display_description:
            data["description"] = self.display_description

        if self.has_cover():
            data["image"] = self.cover_image_url

        if self.rating:
            data["aggregateRating"] = {
                "@type": "AggregateRating",
                "ratingValue": self.rating,
                "reviewCount": self.rating_count,
                "worstRating": 1,
                "bestRating": 10,
            }

        return data

    def to_schema_org_json(self):
        return json_ld_dumps(self.to_schema_org())


class ItemLookupId(models.Model):
    item = models.ForeignKey(
        Item, null=True, on_delete=models.SET_NULL, related_name="lookup_ids"
    )
    id_type = models.CharField(
        _("source site"), blank=True, choices=IdType.choices, max_length=50
    )
    id_value = models.CharField(_("ID on source site"), blank=True, max_length=1000)
    raw_url = models.CharField(
        _("source url"), blank=True, max_length=1000, unique=True
    )

    class Meta:
        unique_together = [["id_type", "id_value"]]


class ExternalResource(models.Model):
    if TYPE_CHECKING:
        required_resources: list[dict[str, str]]
        related_resources: list[dict[str, str]]
        prematched_resources: list[dict[str, str]]
    item = models.ForeignKey(
        Item, null=True, on_delete=models.SET_NULL, related_name="external_resources"
    )
    id_type = models.CharField(
        _("IdType of the source site"),
        blank=False,
        choices=IdType.choices,
        max_length=50,
    )
    id_value = models.CharField(
        _("Primary Id on the source site"), blank=False, max_length=1000
    )
    url = models.CharField(
        _("url to the resource"), blank=False, max_length=1000, unique=True
    )
    cover = models.ImageField(
        upload_to=resource_cover_path, default=MISSING_COVER, blank=True
    )
    other_lookup_ids = models.JSONField(default=dict)
    metadata = models.JSONField(default=dict)
    scraped_time = models.DateTimeField(null=True)
    created_time = models.DateTimeField(auto_now_add=True)
    edited_time = models.DateTimeField(auto_now=True)

    class LinkType(Enum):
        PREMATCHED = "prematch"
        CHILD = "child"
        PARENT = "parent"

    required_resources = jsondata.ArrayField(
        models.CharField(), null=False, blank=False, default=list
    )
    """ links required to generate Item from this resource, e.g. parent TVShow of TVSeason """

    related_resources = jsondata.ArrayField(
        models.CharField(), null=False, blank=False, default=list
    )
    """links related to this resource which may be fetched later, e.g. sub TVSeason of TVShow"""

    prematched_resources = jsondata.ArrayField(
        models.CharField(), null=False, blank=False, default=list
    )
    """links to help match an existing Item from this resource, *to be deprecated* """

    class Meta:
        unique_together = [["id_type", "id_value"]]
        indexes = [
            GinIndex(fields=["other_lookup_ids"], name="catalog_extres_lookup_ids_gin")
        ]

    def __str__(self):
        return f"{self.pk}:{self.id_type}:{self.id_value or ''} ({self.url})"

    # label order: these sites first, Fediverse last, others keep creation order
    DISPLAY_PRIORITY: dict[SiteName, int] = {
        SiteName.WikiData: 0,
        SiteName.IMDB: 1,
        SiteName.TMDB: 2,
        SiteName.IGDB: 3,
        SiteName.MusicBrainz: 4,
        SiteName.GoogleBooks: 5,
        SiteName.Fediverse: 99,
    }

    @classmethod
    def sort_for_display(
        cls, resources: "Iterable[ExternalResource]"
    ) -> "list[ExternalResource]":
        return sorted(
            resources,
            key=lambda r: (cls.DISPLAY_PRIORITY.get(r.site_name, 10), r.pk or 0),
        )

    def has_cover(self) -> bool:
        return not is_missing_cover(self.cover)

    def _match_existing_item(self, model: type[Item]) -> Item | None:
        """
        try match an existing Item in the following order:
        - id_type/id_value matches item's primary type/value (should be deprecated)
        - any other_lookup_ids matches item's primary type/value (should be deprecated)
        - id_type/id_value matches item's resources's any other_lookup_ids
        - any other_lookup_ids matches item's resources's type/value
        - any other_lookup_ids matches item's resources's any other_lookup_ids
        """
        ct = item_content_types().get(model)
        if not ct:
            logger.error(f"Unknown item model {model}")
            return None
        items = model.objects.filter(is_deleted=False, merged_to_item__isnull=True)
        resources = ExternalResource.objects.filter(
            item_id__isnull=False,
            item__polymorphic_ctype_id=ct,
            item__is_deleted=False,
            item__merged_to_item__isnull=True,
        )

        item = items.filter(
            primary_lookup_id_type=self.id_type, primary_lookup_id_value=self.id_value
        ).first()
        if item:
            return item

        if self.other_lookup_ids:
            query = Q()
            for t, v in self.other_lookup_ids.items():
                if not v:
                    continue
                query |= Q(primary_lookup_id_type=t, primary_lookup_id_value=v)
            if query != Q():
                item = items.filter(query).first()
                if item:
                    return item

        res = resources.filter(
            other_lookup_ids__contains={self.id_type: self.id_value}
        ).first()
        if res:
            return res.item

        if self.other_lookup_ids:
            query = Q()
            for t, v in self.other_lookup_ids.items():
                if not v:
                    continue
                query |= Q(id_type=t, id_value=v)
            if query != Q():
                res = resources.filter(query).first()
                if res:
                    return res.item

            query = Q()
            for t, v in self.other_lookup_ids.items():
                if not v:
                    continue
                query |= Q(other_lookup_ids__contains={t: v})
            if query != Q():
                res = resources.filter(query).first()
                if res:
                    return res.item

    _IMDB_CHECKED_TYPES = (IdType.TMDB_Movie, IdType.TMDB_TV, IdType.TMDB_TVSeason)

    def _conflict_rule(self, item: Item) -> str | None:
        """
        name the rule if the item clearly holds a different work than this resource:
        - another season of the same TMDB show (season 0 included)
        - another TMDB entry of the same type naming a different IMDb id;
          TMDB lists some works twice, so entries sharing an IMDb id, or
          without one, still go together
        """
        others = [r for r in item.external_resources.all() if r.pk != self.pk]
        if self.id_type == IdType.TMDB_TVSeason:
            show, _, season = self.id_value.partition("-")
            for r in others:
                if r.id_type == IdType.TMDB_TVSeason:
                    other_show, _, other_season = r.id_value.partition("-")
                    if other_show == show and other_season != season:
                        return "tmdb_season"
        imdb = (self.other_lookup_ids or {}).get(IdType.IMDB)
        if self.id_type in self._IMDB_CHECKED_TYPES and imdb:
            for r in others:
                if r.id_type != self.id_type or r.id_value == self.id_value:
                    continue
                other_imdb = (r.other_lookup_ids or {}).get(IdType.IMDB)
                if other_imdb and other_imdb != imdb:
                    return "tmdb_imdb"
        return None

    def match_and_link_item(
        self,
        default_model: type[Item] | None,
        ignore_existing_content: bool,
        preferred_item: Item | None = None,
    ) -> bool:
        """find an existing Item for this resource or create a new one, then link to it

        Serialised per id: two jobs fetching one url could otherwise both find
        the resource without an item, and each create one. ``preferred_item``
        is linked instead of matching when the resource has no other item and
        the item is live and of the right model.
        """
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    [f"extres:{self.id_type}:{self.id_value}"],
                )
            if self.pk:
                # another job may have linked an item since this one loaded it
                self.refresh_from_db(fields=["item"])
            return self._match_and_link_item(
                default_model, ignore_existing_content, preferred_item
            )

    def _match_and_link_item(
        self,
        default_model: type[Item] | None,
        ignore_existing_content: bool,
        preferred_item: Item | None,
    ) -> bool:
        created = False
        try:
            previous_item: Item | None = self.item
        except Item.DoesNotExist:
            logger.error(f"PolymorphicModel Item {self.item_id} error fk from {self}")
            previous_item = None
        model = self.get_item_model(default_model)
        if not (
            isinstance(preferred_item, model)
            and (previous_item is None or previous_item.pk == preferred_item.pk)
            and not preferred_item.is_deleted
            and preferred_item.merged_to_item_id is None
        ):
            preferred_item = None
        matched = None if preferred_item else self._match_existing_item(model=model)
        if matched and matched != previous_item:
            rule = self._conflict_rule(matched)
            if rule:
                # stay on the previous item, or start a new one
                logger.warning(
                    "resource conflicts with matched item",
                    extra={
                        "resource": str(self),
                        "candidate": matched.pk,
                        "rule": rule,
                    },
                )
                sentry_count("catalog.match.conflict", attributes={"rule": rule})
                matched = None
        self.item = preferred_item or matched or previous_item
        if self.item is None:  # matching to a new item
            self.item = model.create_from_external_resource(self)
            self.save(update_fields=["item"])
            created = True
        elif previous_item != self.item:  # matching to another item
            self.save(update_fields=["item"])
            self.item.merge_data_from_external_resource(self, ignore_existing_content)
        elif ignore_existing_content:  # matching to same item but overwriting requested
            self.item.merge_data_from_external_resource(self, ignore_existing_content)
        if previous_item != self.item:
            if previous_item:
                previous_item.log_action({"!unmatch": [str(self), ""]})
                if not previous_item.is_deleted and not previous_item.merged_to_item_id:
                    # a resource moving between two live items marks duplicates
                    sentry_count(
                        "catalog.resource.rematch_moved",
                        attributes={"site": str(self.id_type)},
                    )
            self.item.log_action({"!match": ["", str(self)]})
        return created

    def unlink_from_item(self):
        if not self.item:
            return
        self.item.log_action({"!unlink": [str(self), None]})
        self.item = None
        self.save()

    def get_site(self):
        from ..common import SiteManager

        return SiteManager.get_site_cls_by_id_type(self.id_type)

    @property
    def site_name(self) -> SiteName:
        try:
            site = self.get_site()
            return site.SITE_NAME if site else SiteName.Unknown
        except Exception:
            logger.warning(f"Unknown site for {self}")
            return SiteName.Unknown

    @property
    def site_label(self) -> "StrOrPromise":
        if self.id_type == IdType.Fediverse:
            from takahe.utils import Takahe

            domain = self.id_value.split("://")[1].split("/")[0]
            n = Takahe.get_node_name_for_domain(domain)
            return n or domain
        return self.site_name.label

    def update_content(self, resource_content: "ResourceContent"):
        self.other_lookup_ids = clean_json(resource_content.lookup_ids)
        self.metadata = clean_json(resource_content.metadata)
        if (
            resource_content.metadata.get("cover_image_url")
            and not resource_content.cover_image
        ):
            from ..common import BasicImageDownloader

            (
                resource_content.cover_image,
                resource_content.cover_image_extention,
            ) = BasicImageDownloader.download_image(
                resource_content.metadata.get("cover_image_url"), self.url
            )
        if resource_content.cover_image and resource_content.cover_image_extention:
            self.cover = ContentFile(
                resource_content.cover_image,
                name="temp." + resource_content.cover_image_extention,
            )
        elif resource_content.metadata.get("cover_image_path"):
            self.cover = resource_content.metadata.get("cover_image_path")
        self.scraped_time = timezone.now()
        try:
            with transaction.atomic():
                self.save()
        except IntegrityError:
            if not self._state.adding:
                raise
            # Another worker created an ExternalResource for the same url
            # or (id_type, id_value) between get_resource() and now.
            # Adopt its pk and persist our freshly-scraped content onto it.
            existing = (
                type(self).objects.filter(url=self.url).first()
                or type(self)
                .objects.filter(id_type=self.id_type, id_value=self.id_value)
                .first()
            )
            if existing is None:
                raise
            self.pk = existing.pk
            self._state.adding = False
            self.save()

    @property
    def ready(self):
        return bool(self.metadata and self.scraped_time)

    def get_all_lookup_ids(self) -> dict[str, str]:
        d = self.other_lookup_ids.copy()
        d[self.id_type] = self.id_value
        d = {k: v for k, v in d.items() if bool(v)}
        return d

    def get_item_model(self, default_model: type[Item] | None) -> type[Item]:
        model = self.metadata.get("preferred_model")
        if model:
            m = ContentType.objects.filter(
                app_label="catalog", model=model.lower()
            ).first()
            if m:
                mc: type[Item] | None = m.model_class()  # type: ignore
                if not mc:
                    raise ValueError(
                        f"preferred model {model} does not exist in ContentType"
                    )
                return mc
            else:
                raise ValueError(f"preferred model {model} does not exist")
        if not default_model:
            raise ValueError("no default preferred model specified")
        return default_model

    def process_fetched_resource(self, fetched: Self, link_type: LinkType):
        if self.item and fetched.item:
            return self.item.process_fetched_item(fetched.item, link_type)
        else:
            return False


_CONTENT_TYPE_LIST = None


def item_content_types() -> dict[type[Item], int]:
    global _CONTENT_TYPE_LIST
    if _CONTENT_TYPE_LIST is None:
        # populate a local dict first: assigning the global before it is
        # fully filled lets concurrent threads see a partial mapping
        d: dict[type[Item], int] = {}
        for cls in Item.__subclasses__():
            d[cls] = ContentType.objects.get(
                app_label="catalog", model=cls.__name__.lower()
            ).id
        _CONTENT_TYPE_LIST = d
    return _CONTENT_TYPE_LIST


_CATEGORY_LIST: dict[ItemCategory, list[type[Item]]] | None = None


def item_categories() -> dict[ItemCategory, list[type[Item]]]:
    global _CATEGORY_LIST
    if _CATEGORY_LIST is None:
        # same as above: never expose a partially-populated mapping
        d: dict[ItemCategory, list[type[Item]]] = {}
        for cls in Item.__subclasses__():
            c = getattr(cls, "category", None)
            if c is None:
                continue
            if c not in d:
                d[c] = [cls]
            else:
                d[c].append(cls)
        _CATEGORY_LIST = d
    return _CATEGORY_LIST
