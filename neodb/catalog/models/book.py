"""
Models for Book

Series -> Work -> Edition

Series is not fully implemented at the moment

Goodreads
Famous works have many editions

Google Books:
only has Edition level ("volume") data

Douban:
old editions has only CUBN(Chinese Unified Book Number)
work data seems asymmetric (a book links to a work, but may not listed in that work as one of its editions)

"""

import ast
import logging
import re
from functools import cached_property
from typing import TYPE_CHECKING

from django.core.validators import RegexValidator
from django.db import models
from django.db.models.fields.json import KT
from django.utils.translation import gettext_lazy as _
from ninja import Field

from common.models import normalize_price, partial_date_to_int, uniq
from common.models.jsondata import JSONFieldDescriptor
from common.models.misc import int_
from common.models.partial_date import partial_date_from_parts

from .common import (
    LIST_OF_ONE_PLUS_STR_SCHEMA,
    LIST_OF_STR_SCHEMA,
    LOCALE_CHOICES_JSONFORM,
    LanguageListField,
    jsondata,
)
from .item import (
    BaseSchema,
    ExternalResource,
    IdType,
    Item,
    ItemCategory,
    ItemInSchema,
    ItemType,
    PrimaryLookupIdDescriptor,
)
from .people import PeopleRole
from .utils import *

logger = logging.getLogger(__name__)


def _coerce_legacy_string_list(value) -> list[str]:
    """Normalize a legacy single-string credit field into list[str].

    Handles: None/empty → [], plain str → [str], str that looks like a
    Python list repr (corruption from form round-trip, e.g. ``"['Foo']"``)
    → parsed list, list (incl. dict entries) → list of strings.
    """
    if not value:
        return []
    if isinstance(value, list):
        out: list[str] = []
        for v in value:
            if isinstance(v, dict):
                name = (v.get("name") or "").strip()
            else:
                name = str(v or "").strip()
            if name:
                out.append(name)
        return out
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = ast.literal_eval(s)
            except ValueError, SyntaxError:
                parsed = None
            if isinstance(parsed, list):
                return _coerce_legacy_string_list(parsed)
        return [s] if s else []
    return [str(value)]


# Shared by HTML pattern and server validation. A partial date accepts any
# month, while a supplied day must exist in the proleptic Gregorian calendar.
_PUBLICATION_YEAR = r"(?!0000)[0-2][0-9]{3}"
_MONTH = r"(?:0[1-9]|1[0-2])"
_DAY_1_TO_28 = r"(?:0[1-9]|1[0-9]|2[0-8])"
_DIVISIBLE_BY_FOUR = r"(?:0[48]|[2468][048]|[13579][26])"
_LEAP_YEAR = rf"(?=[0-2])(?:[0-9]{{2}}{_DIVISIBLE_BY_FOUR}|{_DIVISIBLE_BY_FOUR}00)"
PUBLICATION_DATE_PATTERN = (
    rf"(?:{_PUBLICATION_YEAR}(?:-{_MONTH}(?:-{_DAY_1_TO_28})?"
    r"|-(?:01|0[3-9]|1[0-2])-(?:29|30)"
    r"|-(?:01|03|05|07|08|10|12)-31)?"
    rf"|{_LEAP_YEAR}-02-29)"
)
_PUBLICATION_DATE_RE = re.compile(rf"\A{PUBLICATION_DATE_PATTERN}\Z")
validate_publication_date = RegexValidator(
    _PUBLICATION_DATE_RE,
    _("Invalid date, expecting YYYY, YYYY-MM or YYYY-MM-DD."),
)


def edition_publication_date(metadata: dict) -> str | None:
    value = metadata.get("release_date")
    if isinstance(value, str) and _PUBLICATION_DATE_RE.fullmatch(value):
        return value
    return partial_date_from_parts(metadata.get("pub_year"), metadata.get("pub_month"))


class PublicationDateDescriptor(JSONFieldDescriptor):
    # Once local editions are backfilled, the storage fallback can be retired.
    # Keep pub_year/pub_month in federation payloads and accept them in old backups.
    def __get__(self, instance, cls=None):
        if instance is None:
            return self
        return edition_publication_date(instance.metadata or {})

    def __set__(self, instance, value):
        if value is not None and value != "":
            validate_publication_date(value)
            value = str(value)
        super().__set__(instance, value or None)
        # A user clearing a legacy date must also clear its read fallback.
        instance.metadata.pop("pub_year", None)
        instance.metadata.pop("pub_month", None)


class PublicationDateField(jsondata.CharField):
    json_descriptor_class = PublicationDateDescriptor

    def formfield(self, **kwargs):
        field = super().formfield(strip=False, **kwargs)
        field.widget.attrs["pattern"] = PUBLICATION_DATE_PATTERN
        field.validators.append(validate_publication_date)
        return field


class EditionInSchema(ItemInSchema):
    subtitle: str | None = Field(default=None, alias="display_subtitle")
    orig_title: str | None = None
    author: list[str]
    translator: list[str]
    editor: list[str]
    reviewer: list[str]
    language: list[str]
    publisher: list[str]
    pub_house: str | None = Field(
        default=None,
        deprecated="Use `publisher` (list) instead.",
    )
    release_date: str | None = None
    pub_year: int | None = Field(None, deprecated="Use release_date instead.")
    pub_month: int | None = Field(None, deprecated="Use release_date instead.")
    format: str | None = None
    binding: str | None = Field(
        None, deprecated="Free text; use `format` (BookFormat) instead."
    )
    price: str | None = None
    pages: int | str | None = None
    series: str | None = None
    imprint: str | None = None
    contents: str | None = None

    @staticmethod
    def resolve_author(obj: "Edition") -> list[str]:
        return obj.credit_names_by_role("author")

    @staticmethod
    def resolve_translator(obj: "Edition") -> list[str]:
        return obj.credit_names_by_role("translator")

    @staticmethod
    def resolve_editor(obj: "Edition") -> list[str]:
        return obj.credit_names_by_role("editor")

    @staticmethod
    def resolve_reviewer(obj: "Edition") -> list[str]:
        return obj.credit_names_by_role("reviewer")

    @staticmethod
    def resolve_publisher(obj: "Edition") -> list[str]:
        return obj.credit_names_by_role("publisher")

    @staticmethod
    def resolve_pub_house(obj: "Edition") -> str | None:
        names = obj.credit_names_by_role("publisher")
        return "/".join(names) if names else None


class EditionSchema(EditionInSchema, BaseSchema):
    isbn: str | None = None
    pass


EDITION_LOCALIZED_LABEL_SCHEMA = {
    "type": "list",
    "items": {
        "type": "dict",
        "keys": {
            "lang": {
                "type": "string",
                "title": _("locale"),
                "choices": LOCALE_CHOICES_JSONFORM,
            },
            "text": {"type": "string", "title": _("text content")},
        },
        "required": ["lang", "text"],
    },
    "minItems": 1,
    "maxItems": 1,
    # "uniqueItems": True,
}

EDITION_LOCALIZED_SUBTITLE_SCHEMA = {
    "type": "list",
    "items": {
        "type": "dict",
        "keys": {
            "lang": {
                "type": "string",
                "title": _("locale"),
                "choices": LOCALE_CHOICES_JSONFORM,
            },
            "text": {"type": "string", "title": _("text content")},
        },
        "required": ["lang", "text"],
    },
    "minItems": 0,
    "maxItems": 1,
    # "uniqueItems": True,
}


class Edition(Item):
    if TYPE_CHECKING:
        work: None  # this is to prevent accidental use of work property since it's not the work this edition belongs to
        works: models.QuerySet["Work"]  # reverse M2M from Work.editions

    class BookFormat(models.TextChoices):
        PAPERBACK = "paperback", _("Paperback")
        HARDCOVER = "hardcover", _("Hardcover")
        EBOOK = "ebook", _("eBook")
        AUDIOBOOK = "audiobook", _("Audiobook")
        # GRAPHICNOVEL = "graphicnovel", _("GraphicNovel")
        WEB = "web", _("Web Fiction")
        OTHER = "other", _("Other")

    schema = EditionSchema
    category = ItemCategory.Book
    type = ItemType.Edition
    url_path = "book"

    @classmethod
    def normalize_legacy_metadata(cls, metadata: dict) -> None:
        super().normalize_legacy_metadata(metadata)
        # Sources: federated peers running older code, ndjson restores, and
        # local DB rows that predate the field type change.
        # - `pub_house` (str/list) -> `publisher` (list[str])
        # - `imprint` list/`"['Foo']"` corruption -> scalar str
        date = edition_publication_date(metadata)
        if date:
            metadata.pop("pub_year", None)
            metadata.pop("pub_month", None)
            metadata["release_date"] = date
        else:
            metadata.pop("release_date", None)
        pub_house = metadata.pop("pub_house", None)
        if pub_house and not metadata.get("publisher"):
            metadata["publisher"] = _coerce_legacy_string_list(pub_house)
        if "imprint" in metadata:
            imprint = metadata["imprint"]
            coerced = _coerce_legacy_string_list(imprint)
            if coerced:
                metadata["imprint"] = "/".join(coerced)
            else:
                metadata.pop("imprint", None)
        # normalize price to "<ISO4217> <amount>" where unambiguous;
        # legacy 元 prices are overwhelmingly douban-sourced, so assume CNY
        # (¥/￥ and bare numbers stay as-is without a source hint)
        price = metadata.get("price")
        if isinstance(price, str) and price:
            hint = "CNY" if price.strip().endswith("元") else None
            metadata["price"] = normalize_price(price, hint)

    available_roles = [
        PeopleRole.AUTHOR,
        PeopleRole.TRANSLATOR,
        PeopleRole.PUBLISHER,
        PeopleRole.PUBLISHING_HOUSE,
    ]

    CREDIT_FIELD_MAPPING = {
        "author": "author",
        "translator": "translator",
        "editor": "editor",
        "reviewer": "reviewer",
        "publisher": "publisher",
    }

    isbn = PrimaryLookupIdDescriptor(IdType.ISBN)
    asin = PrimaryLookupIdDescriptor(IdType.ASIN)
    cubn = PrimaryLookupIdDescriptor(IdType.CUBN)
    # douban_book = LookupIdDescriptor(IdType.DoubanBook)
    # goodreads = LookupIdDescriptor(IdType.Goodreads)

    METADATA_COPY_LIST = [
        "localized_title",
        "localized_subtitle",
        # "title",
        # "subtitle",
        "author",
        "format",
        "publisher",
        "release_date",
        "language",
        "orig_title",
        "other_title",
        "translator",
        "editor",
        "reviewer",
        "series",
        "imprint",
        "binding",
        "pages",
        "price",
        # "brief",
        "localized_description",
        "contents",
    ]
    # force Edition to have only one title
    LOCALIZED_LABEL_SCHEMA = EDITION_LOCALIZED_LABEL_SCHEMA
    localized_subtitle = jsondata.JSONField(
        verbose_name=_("subtitle"),
        null=False,
        blank=True,
        default=list,
        schema=EDITION_LOCALIZED_SUBTITLE_SCHEMA,
    )
    # subtitle = jsondata.CharField(
    #     _("subtitle"), null=True, blank=True, default=None, max_length=500
    # )
    orig_title = jsondata.CharField(
        _("original title"), null=True, blank=True, max_length=500
    )
    other_title = jsondata.ArrayField(
        base_field=models.CharField(blank=True, default="", max_length=500),
        verbose_name=_("other title"),
        null=True,
        blank=True,
        default=list,
    )
    author = jsondata.JSONField(
        verbose_name=_("author"),
        null=False,
        blank=False,
        default=list,
        schema=LIST_OF_ONE_PLUS_STR_SCHEMA,
    )
    translator = jsondata.ArrayField(
        verbose_name=_("translator"),
        base_field=models.CharField(max_length=500),
        null=True,
        blank=True,
        default=list,
    )
    editor = jsondata.ArrayField(
        verbose_name=_("editor"),
        base_field=models.CharField(max_length=500),
        null=True,
        blank=True,
        default=list,
    )
    reviewer = jsondata.ArrayField(
        verbose_name=_("reviewer"),
        base_field=models.CharField(max_length=500),
        null=True,
        blank=True,
        default=list,
    )
    format = jsondata.CharField(
        _("book format"),
        blank=True,
        max_length=100,
        choices=BookFormat.choices,
    )
    language = LanguageListField(script=True)
    publisher = jsondata.JSONField(
        verbose_name=_("publisher"),
        null=False,
        blank=True,
        default=list,
        schema=LIST_OF_STR_SCHEMA,
    )
    release_date = PublicationDateField(
        _("publication date"),
        null=True,
        blank=True,
        max_length=10,
        help_text=_("YYYY, YYYY-MM or YYYY-MM-DD"),
        validators=[validate_publication_date],
    )

    binding = jsondata.CharField(_("binding"), null=True, blank=True, max_length=500)
    pages = jsondata.IntegerField(_("pages"), blank=True, default=None)
    series = jsondata.CharField(_("series"), null=True, blank=True, max_length=500)
    contents = jsondata.TextField(_("contents"), null=True, blank=True)
    price = jsondata.CharField(_("price"), null=True, blank=True, max_length=500)
    imprint = jsondata.CharField(_("imprint"), null=True, blank=True, max_length=500)

    @property
    def pub_year(self) -> int | None:
        value = self.release_date
        return int(value[:4]) if value else None

    @property
    def pub_month(self) -> int | None:
        value = self.release_date
        return int(value[5:7]) if value and len(value) >= 7 else None

    def _should_replace_metadata(self, key, incoming, overwrite=False) -> bool:
        if key == "release_date" and self.release_date:
            if self.release_date.startswith(incoming + "-"):
                # Old peers echo a known day back at month or year precision.
                return False
            if incoming.startswith(self.release_date + "-"):
                return True
        return super()._should_replace_metadata(key, incoming, overwrite)

    def get_localized_subtitle(self) -> str | None:
        return self.localized_subtitle[0]["text"] if self.localized_subtitle else None

    @property
    def display_subtitle(self) -> str | None:
        return self.get_localized_subtitle()

    def to_indexable_titles(self) -> list[str]:
        titles = [t["text"] for t in self.localized_title if t["text"]]
        titles += [t["text"] for t in self.localized_subtitle if t["text"]]
        titles += [self.orig_title] if self.orig_title else []
        titles += [t for t in self.other_title if t]
        return list(set(titles))

    def to_indexable_doc(self):
        d = super().to_indexable_doc()
        ids = [str(self.isbn)] if self.isbn else []
        if self.asin:
            ids.append(str(self.asin))
        if ids:
            d["lookup_id"] = ids
        if self.series:
            d["extra_title"] = [self.series]
        if self.format:
            d["format"] = [self.format]
        dt = partial_date_to_int(self.release_date)
        d["date"] = [dt] if dt else []
        return d

    @property
    def isbn10(self):
        return isbn_13_to_10(self.isbn)

    @isbn10.setter
    def isbn10(self, value):
        self.isbn = isbn_10_to_13(value)

    @classmethod
    def lookup_id_type_choices(cls):
        id_types = [
            IdType.ISBN,
            IdType.ASIN,
            IdType.CUBN,
            IdType.OCLC,
            IdType.DoubanBook,
            IdType.Goodreads,
            IdType.GoogleBooks,
            IdType.OpenLibrary,
            IdType.BnF,
            IdType.Qidian,
            IdType.JJWXC,
        ]
        return [(i.value, i.label) for i in id_types]

    @classmethod
    def lookup_id_cleanup(cls, lookup_id_type: str | IdType, lookup_id_value: str):
        if lookup_id_type in [IdType.ASIN.value, IdType.ISBN.value]:
            return detect_isbn_asin(lookup_id_value)
        return super().lookup_id_cleanup(lookup_id_type, lookup_id_value)

    def get_work(self) -> "Work | None":
        try:
            return self.works.all()[0]
        except IndexError:
            return None

    def set_work(self, work: "Work | None"):
        w = self.get_work()
        if w == work:
            return
        self.log_action({"work": [str(w), str(work)]})
        if w:
            w.editions.remove(self)
        if work:
            work.editions.add(self)

    def merge_to(self, to_item):
        super().merge_to(to_item)
        if not to_item:
            return
        if self.merge_title():
            self.save()
        to_work = to_item.get_work()
        if to_work:
            self.set_work(to_work)
            # for edition in work.editions.all():
            #     edition.set_work(to_work)
        else:
            work = self.get_work()
            if work:
                to_item.set_work(work)

    def delete(self, *args, **kwargs):
        if kwargs.get("soft", True):
            self.set_work(None)
        return super().delete(*args, **kwargs)

    def process_fetched_item(self, fetched, link_type):
        if link_type == ExternalResource.LinkType.PARENT and isinstance(fetched, Work):
            w = self.get_work()
            if w:
                if w == fetched:
                    return False
                w.log_action({"!merge_on_fetch": [str(self), str(fetched)]})
                logger.info(f"Merging {fetched} to {w} when fetched {self}.")
                fetched.merge_to(w)
            else:
                self.set_work(fetched)
            return True
        return False

    def normalize_metadata(self, override_resources=None):
        r = super().normalize_metadata(override_resources)
        r |= self.merge_title()
        return r

    def merge_title(self) -> bool:
        # Edition should have only one title, so extra titles will be merged to other_title, return True if updated
        if len(self.localized_title) <= 1:
            return False
        titles = self.localized_title
        self.localized_title = []
        for t in titles:
            if isinstance(t, dict) and t.get("text"):
                if len(self.localized_title) == 0:
                    self.localized_title = [t]
                elif t["text"] not in self.other_title:
                    self.other_title += [t["text"]]
        return True

    @property
    def sibling_items(self):
        work = self.get_work()
        if not work:
            return Edition.objects.none()
        return (
            work.editions.exclude(pk=self.pk)
            .exclude(is_deleted=True)
            .exclude(merged_to_item__isnull=False)
            .prefetch_related(Item.credits_prefetch())
            .order_by(KT("metadata__release_date").desc(nulls_last=True), "pk")
        )

    @property
    def parent_item(self) -> "Work | None":
        """Get the parent Work item of this Edition."""
        return self.get_work()

    def set_parent_item(self, value):
        if value and not isinstance(value, Work):
            raise TypeError(f"Expected Work instance, got {type(value).__name__}")
        self.set_work(value)

    @cached_property
    def additional_title(self) -> list[str]:
        title = self.display_title
        return [
            t["text"] for t in self.localized_title if t["text"] != title
        ] + self.other_title

    @property
    def publisher_name(self) -> str:
        names = self.credit_names_by_role("publisher")
        return names[0] if names else ""

    @property
    def title_deco(self):
        a = [value for value in (self.publisher_name, self.release_date) if value]
        return f"({' '.join(a)})" if a else ""

    def to_schema_org(self):
        data = super().to_schema_org()
        data["@type"] = "Book"

        if self.orig_title and self.orig_title != self.display_title:
            data["alternateName"] = self.orig_title

        authors = self.credit_names_by_role("author")
        if authors:
            data["author"] = [{"@type": "Person", "name": person} for person in authors]

        if self.isbn:
            data["isbn"] = str(self.isbn)

        publishers = self.credit_names_by_role("publisher")
        if publishers:
            data["publisher"] = {"@type": "Organization", "name": publishers[0]}

        if self.release_date:
            data["datePublished"] = self.release_date

        if self.language:
            data["inLanguage"] = self.language[0]

        if self.pages:
            data["numberOfPages"] = int_(self.pages)

        return data

    def link_to_related_book(self, target: "Edition") -> bool:
        if target == self or target.is_deleted or target.merged_to_item:
            return False
        to_work = target.get_work()
        if to_work:
            self.set_work(to_work)
            to_work.localized_title = uniq(
                to_work.localized_title + self.localized_title
            )
            to_work.save()
        else:
            work = self.get_work()
            if not work:
                titles = uniq(self.localized_title + target.localized_title)
                work = Work.objects.create(localized_title=titles)
                self.set_work(work)
            target.set_work(work)
        return True


class Work(Item):
    category = ItemCategory.Book
    type = ItemType.Work
    url_path = "book/work"

    available_roles = [
        PeopleRole.AUTHOR,
        PeopleRole.TRANSLATOR,
    ]
    douban_work = PrimaryLookupIdDescriptor(IdType.DoubanBook_Work)
    goodreads_work = PrimaryLookupIdDescriptor(IdType.Goodreads_Work)
    # TODO change related_name to '+' in future release
    editions = models.ManyToManyField(Edition, related_name="works")
    language = LanguageListField(script=True)
    author = jsondata.ArrayField(
        verbose_name=_("author"),
        base_field=models.CharField(max_length=500),
        null=True,
        blank=True,
        default=list,
    )
    METADATA_COPY_LIST = [
        "localized_title",
        "author",
        "language",
        "localized_description",
    ]

    @classmethod
    def lookup_id_type_choices(cls):
        id_types = [
            IdType.WikiData,
            IdType.DoubanBook_Work,
            IdType.Goodreads_Work,
        ]
        return [(i.value, i.label) for i in id_types]

    def merge_to(self, to_item):
        super().merge_to(to_item)
        if not to_item:
            return
        for edition in self.editions.all():
            edition.set_work(to_item)
        to_item.language = uniq(to_item.language + self.language)
        to_item.localized_title = uniq(to_item.localized_title + self.localized_title)
        to_item.save()

    def delete(self, *args, **kwargs):
        if kwargs.get("soft", True):
            for edition in self.editions.all():
                edition.set_work(None)
        return super().delete(*args, **kwargs)

    @property
    def cover_image_url(self):
        url = super().cover_image_url
        if url:
            return url
        e = next(filter(lambda e: e.cover_image_url, self.editions.all()), None)
        return e.cover_image_url if e else None

    def to_indexable_doc(self):
        return {}  # no index for Work, for now

    def to_schema_org(self):
        data = super().to_schema_org()
        data["@type"] = "CreativeWork"
        return data


class Series(Item):
    category = ItemCategory.Book
    url_path = "book/series"
    # douban_serie = LookupIdDescriptor(IdType.DoubanBook_Serie)
    # goodreads_serie = LookupIdDescriptor(IdType.Goodreads_Serie)

    class Meta:
        proxy = True
