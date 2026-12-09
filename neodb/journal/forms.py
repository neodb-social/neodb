from django import forms
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from typing import Any

import re

from catalog.models import Item, Place
from common.forms import PreviewImageInput
from common.models.lang import LOCALE_CHOICES
from takahe.utils import Takahe
from users.models import APIdentity, User

from .models import *
from .models.event import INVITEE_LIMIT


COMMENT_TIPS = _(
    "Tips: use >!text!< for spoilers; some instances may not be able to show posts longer than 360 characters."
)


def _post_language_choices() -> list[tuple[str, Any]]:
    # LOCALE_CHOICES is rebuilt in place on a SiteConfig change; a list given to
    # the field directly would be copied at import time
    return LOCALE_CHOICES


class PostLanguageField(forms.ChoiceField):
    """Language of the post a piece publishes.

    A form without this field in its POST cleans to None, which keeps the
    language of the existing post; "x" (unknown) cleans to "".
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(
            choices=_post_language_choices,
            required=False,
            label=_("Language"),
            widget=forms.Select(attrs={"aria-label": _("Language")}),
            **kwargs,
        )

    def clean(self, value: Any) -> str | None:
        value = super().clean(value)
        if not value:
            return None
        return "" if value == "x" else value


def post_language_initial(user: User, piece: Piece | None = None) -> str:
    post = piece.latest_post if piece else None
    return (post.language if post else user.macrolanguage) or "x"


VISIBILITY_WIDGET_ATTRS = {"aria-label": _("Visibility")}


class SingleLineTitleField(forms.CharField):
    """Normalize textarea line endings before applying the length validator."""

    def to_python(self, value):
        text = super().to_python(value)
        return " ".join(text.splitlines()) if text else text


class ReviewForm(forms.ModelForm):
    class Meta:
        model = Review
        fields = ["id", "item", "title", "body", "visibility"]
        widgets = {
            "item": forms.TextInput(attrs={"hidden": ""}),
        }

    # Labels are pinned for screen-reader / form-error association; the visible
    # UI surfaces them as ``placeholder`` + ``aria-label`` instead.
    title = SingleLineTitleField(
        label=_("Title"),
        max_length=500,
        widget=forms.Textarea(
            attrs={"placeholder": _("Title"), "aria-label": _("Title"), "rows": 2}
        ),
    )
    body = forms.CharField(
        label=_("Content (Markdown)"),
        strip=False,
        widget=forms.Textarea(
            attrs={
                "class": "easymde-editor",
                "placeholder": _("Content (Markdown)"),
                "aria-label": _("Content (Markdown)"),
            }
        ),
    )
    share_to_mastodon = forms.BooleanField(
        label=_("Crosspost"),
        help_text=_("Crosspost to your connected social networks"),
        initial=False,
        required=False,
    )
    leading_space = forms.BooleanField(
        label=_("Keep leading spaces"),
        help_text=_("When saving, replace leading spaces with full-width spaces"),
        required=False,
        initial=False,
    )
    id = forms.IntegerField(required=False, widget=forms.HiddenInput())
    visibility = forms.TypedChoiceField(
        label=_("Visibility"),
        initial=0,
        coerce=int,
        choices=VisibilityType.choices,
        widget=forms.Select(attrs=VISIBILITY_WIDGET_ATTRS),
    )
    language = PostLanguageField()
    mark_anotherday = forms.BooleanField(label=_("Change review date"), required=False)
    mark_date = forms.DateField(
        label=_("Review date"),
        required=False,
        widget=forms.DateInput(
            format="%Y-%m-%d", attrs={"type": "date", "min": "1900-01-01"}
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone.localdate()
        self.fields["mark_date"].widget.attrs["max"] = today.isoformat()
        self.fields["mark_date"].initial = (
            timezone.localtime(self.instance.created_time).date()
            if self.instance.pk
            else today
        )
        if self.is_bound and not self.fields[
            "mark_anotherday"
        ].widget.value_from_datadict(
            self.data, self.files, self.add_prefix("mark_anotherday")
        ):
            # Ignore an unselected date before validation, but keep the widget
            # usable after an unrelated error, including without JavaScript.
            self.data = (
                self.data.copy()
                if isinstance(self.data, MultiValueDict)
                else dict(self.data)
            )
            self.data[self.add_prefix("mark_date")] = ""

    def clean(self):
        data = super().clean() or {}
        if data.get("mark_anotherday") and "mark_date" not in self.errors:
            value = data.get("mark_date")
            if value is None:
                self.add_error("mark_date", _("Please choose a review date."))
            elif value.year < 1900 or value > timezone.localdate():
                self.add_error("mark_date", _("Choose a date between 1900 and today."))
        return data


class ArticleForm(forms.ModelForm):
    class Meta:
        model = Article
        fields = ["id", "title", "cover", "body", "summary", "sensitive", "visibility"]
        widgets = {"cover": PreviewImageInput()}
        labels = {"cover": _("Featured image (optional)")}

    # Labels are pinned for screen-reader / form-error association; the visible
    # UI surfaces them as ``placeholder`` + ``aria-label`` instead.
    title = SingleLineTitleField(
        label=_("Title"),
        max_length=500,
        widget=forms.Textarea(
            attrs={"placeholder": _("Title"), "aria-label": _("Title"), "rows": 2}
        ),
    )
    summary = forms.CharField(
        label=_("Summary (optional)"),
        required=False,
        max_length=500,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": _("Summary (optional)"),
                "aria-label": _("Summary (optional)"),
            }
        ),
    )
    body = forms.CharField(
        label=_("Content (Markdown)"),
        strip=False,
        widget=forms.Textarea(
            attrs={
                "class": "easymde-editor",
                "placeholder": _("Content (Markdown)"),
                "aria-label": _("Content (Markdown)"),
            }
        ),
    )
    tags = forms.CharField(
        label=_("Tags (comma separated)"),
        required=False,
        max_length=2000,
        widget=forms.TextInput(
            attrs={
                "placeholder": _("Tags (comma separated)"),
                "aria-label": _("Tags (comma separated)"),
            }
        ),
    )
    sensitive = forms.BooleanField(
        label=_("Mark as sensitive"), required=False, initial=False
    )
    share_to_mastodon = forms.BooleanField(
        label=_("Crosspost"),
        help_text=_("Crosspost to your connected social networks"),
        initial=False,
        required=False,
    )
    leading_space = forms.BooleanField(
        label=_("Keep leading spaces"),
        help_text=_("When saving, replace leading spaces with full-width spaces"),
        required=False,
        initial=False,
    )
    id = forms.IntegerField(required=False, widget=forms.HiddenInput())
    visibility = forms.TypedChoiceField(
        label=_("Visibility"),
        initial=0,
        coerce=int,
        choices=VisibilityType.choices,
        widget=forms.Select(attrs=VISIBILITY_WIDGET_ATTRS),
    )
    language = PostLanguageField()


def _time_zone_choices() -> list[tuple[str, str]]:
    return [(z, z) for z in sorted(time_zone_names())]


_HANDLE = re.compile(r"@?[\w.-]+(@[\w.-]+\.[A-Za-z0-9-]+)?")


class EventForm(forms.Form):
    """An event, with its times entered as dates and clock times in the zone
    of the organizer."""

    title = SingleLineTitleField(
        label=_("Title"),
        max_length=500,
        widget=forms.TextInput(attrs={"placeholder": _("Title")}),
    )
    start_date = forms.DateField(
        label=_("Start date"), widget=forms.DateInput(attrs={"type": "date"})
    )
    start_clock = forms.TimeField(
        label=_("Start time"),
        required=False,
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
    )
    end_date = forms.DateField(
        label=_("End date"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    end_clock = forms.TimeField(
        label=_("End time"),
        required=False,
        widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
    )
    all_day = forms.BooleanField(label=_("All day"), required=False)
    timezone = forms.ChoiceField(label=_("Time zone"), choices=_time_zone_choices)
    status = forms.ChoiceField(
        label=_("Status"), choices=EventStatus.choices, initial=EventStatus.CONFIRMED
    )
    location_name = forms.CharField(
        label=_("Venue"),
        required=False,
        max_length=500,
        help_text=_("For a venue that is not in the catalog"),
    )
    address = forms.CharField(label=_("Address"), required=False, max_length=1000)
    online_url = forms.URLField(
        label=_("Online link"), required=False, max_length=1000, assume_scheme="https"
    )
    related_item = forms.CharField(
        label=_("About an item"),
        required=False,
        max_length=1000,
        help_text=_("Link to an item in the catalog, such as the book to discuss"),
    )
    body = forms.CharField(
        label=_("Description (Markdown)"),
        required=False,
        strip=False,
        widget=forms.Textarea(attrs={"class": "easymde-editor"}),
    )
    cover = forms.ImageField(
        label=_("Cover image (optional)"), required=False, widget=PreviewImageInput()
    )
    remove_cover = forms.BooleanField(label=_("Remove cover image"), required=False)
    tags = forms.CharField(
        label=_("Tags (comma separated)"), required=False, max_length=2000
    )
    visibility = forms.TypedChoiceField(
        label=_("Visibility"),
        initial=0,
        coerce=int,
        choices=VisibilityType.choices,
        widget=forms.Select(attrs=VISIBILITY_WIDGET_ATTRS),
    )
    language = PostLanguageField()
    rsvp_enabled = forms.BooleanField(
        label=_("Allow people to RSVP"),
        help_text=_("Members here and on other servers can say they are going"),
        initial=True,
        required=False,
    )
    invitees = forms.CharField(
        label=_("Invite people"),
        required=False,
        max_length=4000,
        widget=forms.Textarea(
            attrs={"rows": 2, "placeholder": "@name @name@example.org"}
        ),
        help_text=_(
            "The event is sent to them and they are notified, unless the event is private. Anyone who gets the event can see who is invited."
        ),
    )
    share_to_mastodon = forms.BooleanField(
        label=_("Crosspost"),
        help_text=_("Crosspost to your connected social networks"),
        initial=False,
        required=False,
    )

    def __init__(
        self,
        *args: Any,
        owner: APIdentity | None = None,
        invited: list[APIdentity] | None = None,
        **kwargs: Any,
    ) -> None:
        """``invited`` are the people the event invites now, whose handles
        are taken again without a lookup."""
        super().__init__(*args, **kwargs)
        self.owner = owner
        self.invited = invited or []

    def _handle_key(self, handle: str) -> tuple[str, str]:
        """The name as typed and the site of a handle, in lowercase."""
        username, _, domain = handle.lstrip("@").partition("@")
        owner_domain = (self.owner.domain_name if self.owner else "") or ""
        return username, (domain or owner_domain).lower()

    def _invited_as(self, key: tuple[str, str]) -> APIdentity | None:
        """The person invited now whom a handle names: the one of that name
        in any case when only one is, else the one of the exact name, as a
        peer may serve Alice and alice as two people."""
        username, domain = key
        same = [
            i
            for i in self.invited
            if (i.domain_name or "").lower() == domain
            and (i.username or "").lower() == username.lower()
        ]
        if len(same) == 1:
            return same[0]
        return next((i for i in same if i.username == username), None)

    def clean_invitees(self) -> list[APIdentity] | None:
        """The people a handle names, @name here or @name@host elsewhere, as
        a mention names them; None when the form has no such field. Those
        invited already are matched by name and site with no lookup; only
        new handles are looked up, a peer's over the network."""
        if "invitees" not in self.data or self.owner is None:
            return None
        handles: dict[tuple[str, str], str] = {}
        for handle in re.split(r"[\s,;]+", self.cleaned_data.get("invitees") or ""):
            handle = handle.strip()
            if not handle:
                continue
            if not _HANDLE.fullmatch(handle):
                raise forms.ValidationError(
                    _("Not a handle: %(handle)s"), params={"handle": handle}
                )
            handles.setdefault(self._handle_key(handle), handle)
            if len(handles) > INVITEE_LIMIT:
                break
        if len(handles) > INVITEE_LIMIT:
            raise forms.ValidationError(
                ngettext(
                    "You can invite at most %(limit)d person.",
                    "You can invite at most %(limit)d people.",
                    INVITEE_LIMIT,
                ),
                params={"limit": INVITEE_LIMIT},
            )
        kept: list[APIdentity] = []
        new: list[str] = []
        for key, handle in handles.items():
            if person := self._invited_as(key):
                kept.append(person)
            else:
                new.append(handle)
        identities, unknown = (
            Takahe.resolve_handles(new, self.owner.pk) if new else ([], [])
        )
        if unknown:
            raise forms.ValidationError(
                _("No one found for %(handles)s"),
                params={"handles": ", ".join(unknown)},
            )
        people: dict[int, APIdentity] = {}
        for person in kept + [
            Takahe.get_or_create_remote_apidentity(i) for i in identities
        ]:
            people.setdefault(person.pk, person)
        return list(people.values())

    def clean_related_item(self) -> Item | None:
        value = self.cleaned_data.get("related_item", "").strip()
        if not value:
            return None
        item = Item.get_by_url(value, resolve_merge=True)
        if item is None or item.is_deleted:
            raise forms.ValidationError(_("No item found at this link."))
        if isinstance(item, Place):
            raise forms.ValidationError(_("Give a place as the place of the event."))
        return item

    def clean_place(self) -> Place | None:
        value = (self.data.get("place") or "").strip()
        if not value:
            return None
        place = Item.get_by_url(value, resolve_merge=True)
        if not isinstance(place, Place) or place.is_deleted:
            raise forms.ValidationError(_("Invalid parameter"))
        return place

    def clean(self) -> dict[str, Any]:
        super().clean()
        data = self.cleaned_data
        try:
            data["place"] = self.clean_place()
        except forms.ValidationError as e:
            self.add_error(None, e)
            return data
        zone = zone_of(data.get("timezone"))
        start_date = data.get("start_date")
        if zone is None or start_date is None:
            return data
        try:
            start, end = local_times(
                start_date,
                data.get("start_clock"),
                data.get("end_date"),
                data.get("end_clock"),
                zone,
                bool(data.get("all_day")),
            )
            Event.check_fields(
                data.get("title") or "",
                start,
                end,
                data["timezone"],
                data.get("related_item"),
                data.get("online_url") or "",
            )
        except forms.ValidationError as e:
            self.add_error(None, e)
            return data
        data["start_time"], data["end_time"] = start, end
        return data


COLLABORATIVE_CHOICES = [
    (0, _("Owner only")),
    (1, _("Owner and their local mutuals")),
]


class CollectionForm(forms.ModelForm):
    # id = forms.IntegerField(required=False, widget=forms.HiddenInput())
    title = forms.CharField(label=_("Title"))
    brief = forms.CharField(
        label=_("Content (Markdown)"),
        strip=False,
        required=False,
        widget=forms.Textarea(attrs={"class": "easymde-editor"}),
    )
    # share_to_mastodon = forms.BooleanField(label=_("Crosspost"), initial=True, required=False)
    visibility = forms.TypedChoiceField(
        label=_("Visibility"),
        initial=0,
        coerce=int,
        choices=VisibilityType.choices,
        widget=forms.RadioSelect,
    )
    collaborative = forms.TypedChoiceField(
        label=_("Collaborative editing"),
        initial=0,
        coerce=int,
        choices=COLLABORATIVE_CHOICES,
        widget=forms.RadioSelect,
    )

    class Meta:
        model = Collection
        fields = [
            "title",
            "cover",
            "visibility",
            "collaborative",
            "brief",
        ]

        widgets = {
            "cover": PreviewImageInput(),
        }


class CollaboratorCollectionForm(CollectionForm):
    """Collection form for non-owner editors: owner-only settings
    (visibility, collaborative) are removed so collaborators can edit
    content but not privacy or collaboration policy."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        del self.fields["visibility"]
        del self.fields["collaborative"]


class MarkForm(forms.Form):
    status = forms.ChoiceField(
        choices=ShelfType.choices, required=False, label=_("Status")
    )
    text = forms.CharField(
        required=False,
        strip=False,
        label=_("Comment"),
        widget=forms.Textarea(
            attrs={"rows": 5, "autofocus": True, "placeholder": COMMENT_TIPS}
        ),
    )
    rating_grade = forms.IntegerField(
        required=False, min_value=0, max_value=10, label=_("Rating")
    )
    tags = forms.CharField(required=False, label=_("Tags"))
    visibility = forms.TypedChoiceField(
        label=_("Visibility"),
        initial=0,
        coerce=int,
        choices=VisibilityType.choices,
        widget=forms.Select(attrs=VISIBILITY_WIDGET_ATTRS),
    )
    language = PostLanguageField()
    share_to_mastodon = forms.BooleanField(
        label=_("Crosspost"),
        help_text=_("Crosspost to your connected social networks"),
        widget=forms.CheckboxInput(attrs={"role": "switch"}),
        initial=False,
        required=False,
    )
    # "date" takes mark_date; anything else means now for a new event and
    # no change for a saved one. mark_anotherday is the switch of older pages.
    mark_when = forms.CharField(required=False)
    mark_anotherday = forms.BooleanField(required=False)
    mark_date = forms.CharField(required=False)
    again = forms.BooleanField(required=False)

    def clean(self):
        cleaned_data = super().clean() or {}
        status_str = cleaned_data.get("status")
        try:
            status = ShelfType(status_str) if status_str else ShelfType.WISHLIST
        except ValueError:
            status = ShelfType.WISHLIST
        cleaned_data["status"] = status

        tags_str = cleaned_data.get("tags")
        cleaned_data["tags_list"] = (
            [t.strip() for t in tags_str.split(",") if t.strip()] if tags_str else []
        )

        mark_date = None
        if cleaned_data.get("mark_when") == "date" or cleaned_data.get(
            "mark_anotherday"
        ):
            # a past day has no time of day; these keep the statuses of one
            # day in their logical order
            shelf_time_offset = {
                ShelfType.WISHLIST: " 20:00:00",
                ShelfType.PROGRESS: " 21:00:00",
                ShelfType.DROPPED: " 21:30:00",
                ShelfType.COMPLETE: " 22:00:00",
            }

            dt_str = cleaned_data.get("mark_date", "")
            offset = shelf_time_offset.get(status, "")
            try:
                dt = parse_datetime(dt_str + offset)
            except ValueError:
                dt = None
            mark_date = (
                dt.replace(tzinfo=timezone.get_current_timezone()) if dt else None
            )
            # today, like a date in the future, means now
            if mark_date and mark_date.date() >= timezone.localdate():
                mark_date = timezone.now()
        cleaned_data["mark_date_parsed"] = mark_date
        return cleaned_data


class CommentForm(forms.Form):
    # strip=False keeps the raw textarea value, as the pre-form view did
    text = forms.CharField(
        required=False,
        strip=False,
        label=_("Comment"),
        widget=forms.Textarea(
            attrs={"cols": 40, "rows": 10, "placeholder": COMMENT_TIPS}
        ),
    )
    visibility = forms.TypedChoiceField(
        label=_("Visibility"),
        initial=0,
        coerce=int,
        choices=VisibilityType.choices,
        widget=forms.Select(attrs=VISIBILITY_WIDGET_ATTRS),
    )
    language = PostLanguageField()
    share_to_mastodon = forms.BooleanField(
        label=_("Crosspost"),
        help_text=_("Crosspost to your connected social networks"),
        widget=forms.CheckboxInput(attrs={"role": "switch"}),
        initial=False,
        required=False,
    )
    # raw "hh:mm:ss" playback position; only meaningful for podcast episodes,
    # so the view parses it against the item type
    position = forms.CharField(required=False)
