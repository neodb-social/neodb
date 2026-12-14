from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _

from catalog.models import *
from catalog.models.place import normalize_address, normalize_country_code
from common.forms import PreviewImageInput
from common.models import (
    SITE_DEFAULT_LANGUAGE,
    detect_language,
    normalize_album_types,
    normalize_countries,
    normalize_media_formats,
    normalize_price,
    parse_partial_date,
    uniq,
)
from common.models.genre import normalize_genres
from common.models.lang import normalize_languages

CatalogForms: dict[str, type[forms.ModelForm]] = {}


def _EditForm(item_model):
    item_fields = (
        ["id"]
        + list(item_model.METADATA_COPY_LIST)
        + ["cover"]
        + ["primary_lookup_id_type", "primary_lookup_id_value"]
    )

    class EditForm(forms.ModelForm):
        id = forms.IntegerField(required=False, widget=forms.HiddenInput())
        primary_lookup_id_type = forms.ChoiceField(
            required=False,
            choices=item_model.lookup_id_type_choices(),
            label=_("Primary ID Type"),
            help_text="automatically detected, usually no change necessary",
        )
        primary_lookup_id_value = forms.CharField(
            required=False,
            label=_("Primary ID Value"),
            help_text="automatically detected, usually no change necessary, left empty if unsure",
        )

        class Meta:
            model = item_model
            fields = item_fields
            widgets = {
                "cover": PreviewImageInput(),
            }

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.migrate_initial()
            self.canonicalize_credit_initials()

        def migrate_initial(self):
            if self.initial and self.instance and self.instance.pk:
                if (
                    "localized_title" in self.Meta.fields
                    and not self.initial["localized_title"]
                ):
                    titles = []
                    if self.instance.title:
                        titles.append(
                            {
                                "lang": detect_language(self.instance.title),
                                "text": self.instance.title,
                            }
                        )
                    if (
                        hasattr(self.instance, "orig_title")
                        and self.instance.orig_title
                    ):
                        titles.append(
                            {
                                "lang": detect_language(self.instance.orig_title),
                                "text": self.instance.orig_title,
                            }
                        )
                    if (
                        hasattr(self.instance, "other_title")
                        and self.instance.other_title
                    ):
                        for t in self.instance.other_title:
                            titles.append({"lang": detect_language(t), "text": t})
                    if not titles:
                        titles = [{"lang": SITE_DEFAULT_LANGUAGE, "text": "<no title>"}]
                    self.initial["localized_title"] = uniq(titles)
                if (
                    "localized_description" in self.Meta.fields
                    and not self.initial["localized_description"]
                ):
                    if self.instance.brief:
                        d = {
                            "lang": detect_language(self.instance.brief),
                            "text": self.instance.brief,
                        }
                    else:
                        d = {
                            "lang": self.initial["localized_title"][0]["lang"],
                            "text": "",
                        }
                    self.initial["localized_description"] = [d]

        def canonicalize_credit_initials(self):
            """Display-only: replace credit names with /person|organization/<uuid>
            in initial form values when an ItemCredit already links them to a
            People. Does not mutate the instance or the database; a later save
            persists whatever the user submits back.
            """
            instance = self.instance
            if not instance or not instance.pk:
                return
            mapping = getattr(type(instance), "CREDIT_FIELD_MAPPING", {}) or {}
            if not mapping:
                return
            roles_in_form = {r for r in mapping.values()}
            if not roles_in_form:
                return
            credits = instance.credits.filter(
                role__in=roles_in_form, person__isnull=False
            ).select_related("person")
            # Credit names are stored stripped; raw jsondata values may not be.
            linked: dict[tuple[str, str], str] = {}
            for c in credits:
                if c.person:
                    linked[(c.role, c.name.strip())] = c.person.url
            if not linked:
                return
            for field_name, role in mapping.items():
                if field_name not in self.fields:
                    continue
                values = self.initial.get(field_name)
                if not values:
                    continue
                scalar_field = isinstance(values, str)
                iter_values = [values] if scalar_field else values
                new_values: list[str | dict] = []
                for v in iter_values:
                    if isinstance(v, dict):
                        name = (v.get("name") or "").strip()
                        canonical = linked.get((role, name))
                        new_values.append({**v, "name": canonical} if canonical else v)
                    else:
                        name = str(v or "").strip()
                        canonical = linked.get((role, name))
                        new_values.append(canonical if canonical else v)
                if scalar_field:
                    self.initial[field_name] = new_values[0] if new_values else ""
                else:
                    self.initial[field_name] = new_values

        def clean(self):
            data = super().clean() or {}
            t, v = self.Meta.model.lookup_id_cleanup(
                data.get("primary_lookup_id_type"), data.get("primary_lookup_id_value")
            )
            data["primary_lookup_id_type"] = t
            data["primary_lookup_id_value"] = v
            if "language" in data:
                data["language"] = normalize_languages(data["language"])
            if "genre" in data:
                data["genre"] = normalize_genres(data["genre"])
            if "origin_country" in data:
                data["origin_country"] = normalize_countries(data["origin_country"])
            if "album_type" in data:
                data["album_type"] = normalize_album_types(data["album_type"])
            if "media_format" in data:
                data["media_format"] = normalize_media_formats(data["media_format"])
            if data.get("price"):
                data["price"] = normalize_price(data["price"])
            if data.get("release_date"):
                release_date = parse_partial_date(data["release_date"])
                if not release_date:
                    self.add_error(
                        "release_date",
                        _("Invalid date, expecting YYYY, YYYY-MM or YYYY-MM-DD."),
                    )
                else:
                    data["release_date"] = release_date
            return data

    return EditForm


class PlaceRefField(forms.Field):
    """A place on this site, entered as its URL."""

    def prepare_value(self, value: Any) -> Any:
        if isinstance(value, Place):
            return value.absolute_url
        if isinstance(value, int):
            place = Place.objects.filter(pk=value).first()
            return place.absolute_url if place else ""
        return value

    def to_python(self, value: Any) -> Place | None:
        if isinstance(value, Place):
            return value
        value = str(value).strip() if value else ""
        if not value:
            return None
        place = Place.get_by_url(value, resolve_merge=True)
        if not place or place.is_deleted:
            raise ValidationError(_("Enter the URL of a place on this site."))
        return place


def _PlaceEditForm() -> type[forms.ModelForm]:
    base = _EditForm(Place)

    class PlaceEditForm(base):
        within = PlaceRefField(
            required=False,
            label=capfirst(_("within")),
            help_text=_("URL of the place this one is in, e.g. its city"),
        )

        class Meta(base.Meta):
            fields = base.Meta.fields + ["within"]

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            # a deleted or merged parent is not offered back, so saving
            # clears or repoints a stale link instead of failing on it
            within = self.instance.live_within if self.instance.pk else None
            self.initial["within"] = within.absolute_url if within else None

        def clean(self) -> dict[str, Any]:
            data = super().clean()
            address = data.get("address")
            if isinstance(address, dict):
                if address.get("country") and not normalize_country_code(
                    address["country"]
                ):
                    self.add_error("address", _("Unknown country code."))
                else:
                    data["address"] = normalize_address(address)
            return data

    return PlaceEditForm


def _VenueEditForm(item_model: type[Item]) -> type[forms.ModelForm]:
    base = _EditForm(item_model)
    # a real date column gets a date picker; free-text dates stay text
    date_fields = [
        f.name
        for f in item_model._meta.get_fields()
        if isinstance(f, models.DateField) and f.name in base.Meta.fields
    ]

    venue_fields = list(base.Meta.fields)
    # the venue goes just before the free-text location it can replace
    at = venue_fields.index("location") if "location" in venue_fields else None
    venue_fields.insert(len(venue_fields) if at is None else at, "venue")

    class VenueEditForm(base):
        venue = PlaceRefField(
            required=False,
            label=capfirst(_("venue")),
            help_text=_("URL of the place on this site where it is held"),
        )

        class Meta(base.Meta):
            fields = venue_fields

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            for name in date_fields:
                self.fields[name].widget = forms.DateInput(
                    attrs={"type": "date"}, format="%Y-%m-%d"
                )
            # a deleted or merged venue is not offered back, as for within
            venue = self.instance.live_venue if self.instance.pk else None
            self.initial["venue"] = venue.absolute_url if venue else None

    return VenueEditForm


def init_forms():
    for cls in Item.__subclasses__():
        CatalogForms[cls.__name__] = _EditForm(cls)
    CatalogForms[Place.__name__] = _PlaceEditForm()
    for cls in (Exhibition, Performance, PerformanceProduction):
        CatalogForms[cls.__name__] = _VenueEditForm(cls)


init_forms()
