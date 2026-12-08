from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.views.decorators.vary import vary_on_headers

from catalog.models import Item, Place
from common.activitypub import activitypub_media_type, journal_ap_response
from common.sentry import record_activity
from common.utils import AuthedHttpRequest, get_uuid_or_404
from common.validators import get_safe_referer_url
from takahe.auth import resolve_signed_viewer

from ..forms import VISIBILITY_WIDGET_ATTRS, PostLanguageField, post_language_initial
from ..models import MAX_CHECKIN_PHOTOS, Attachment, Checkin
from ..models.common import VisibilityType


class CheckinForm(forms.Form):
    content = forms.CharField(
        required=False,
        widget=forms.Textarea(
            attrs={"placeholder": gettext_lazy("How was it? (optional)")}
        ),
    )
    visit_time = forms.DateTimeField(
        label=gettext_lazy("Visit time"),
        required=False,
        widget=forms.DateTimeInput(
            format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}
        ),
    )
    visibility = forms.TypedChoiceField(
        label=gettext_lazy("Visibility"),
        initial=0,
        coerce=int,
        choices=VisibilityType.choices,
        widget=forms.Select(attrs=VISIBILITY_WIDGET_ATTRS),
    )
    language = PostLanguageField()
    share_to_mastodon = forms.BooleanField(
        label=gettext_lazy("Crosspost"),
        help_text=gettext_lazy("Crosspost to your connected social networks"),
        initial=False,
        required=False,
    )
    remove_photos = forms.MultipleChoiceField(
        required=False, widget=forms.CheckboxSelectMultiple
    )

    def __init__(self, *args, photos: list[Attachment], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["remove_photos"].choices = [(p.uuid, p.uuid) for p in photos]  # type: ignore


@login_required
@require_http_methods(["GET", "POST"])
def checkin_edit(
    request: AuthedHttpRequest, item_uuid: str, checkin_uuid: str = ""
) -> HttpResponse:
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    if not isinstance(item, Place):
        raise BadRequest(_("Only a place can have check-ins."))
    owner = request.user.identity
    checkin = None
    if checkin_uuid:
        checkin = get_object_or_404(
            Checkin, owner=owner, item=item, uid=get_uuid_or_404(checkin_uuid)
        )
        if checkin.source_id:
            raise BadRequest(_("Change this place in its mark or review."))
    photos = checkin.attachment_list if checkin else []
    initial = {
        "content": checkin.content if checkin else "",
        "visit_time": checkin.created_time if checkin else timezone.now(),
        "visibility": checkin.visibility if checkin else 0,
        "language": post_language_initial(request.user, checkin),
        "share_to_mastodon": False,
    }
    form = CheckinForm(request.POST or None, initial=initial, photos=photos)
    context = {
        "item": item,
        "checkin": checkin,
        "form": form,
        "photos": photos,
        "max_photos": MAX_CHECKIN_PHOTOS,
    }
    if request.method == "GET":
        return render(request, "checkin_edit.html", context)
    if not form.is_valid():
        return render(request, "checkin_edit.html", context, status=400)
    removed = set(form.cleaned_data["remove_photos"])
    kept = [p for p in photos if p.uuid not in removed]
    files = request.FILES.getlist("photos")
    if len(kept) + len(files) > MAX_CHECKIN_PHOTOS:
        form.add_error(
            None,
            _("A check-in can have up to {count} photos.").format(
                count=MAX_CHECKIN_PHOTOS
            ),
        )
        return render(request, "checkin_edit.html", context, status=400)
    added = []
    for f in files:
        try:
            added.append(Attachment.register_image(owner, f))
        except ValueError:
            form.add_error(None, _("{name} is not a usable image.").format(name=f.name))
    if form.errors:
        return render(request, "checkin_edit.html", context, status=400)
    data = form.cleaned_data
    if checkin:
        checkin.edit(
            data["content"],
            data["visibility"],
            created_time=data["visit_time"],
            related_item=checkin.related_item,
            attachments=kept + added if removed or added else None,
            share_to_mastodon=data["share_to_mastodon"],
            language=data["language"],
        )
    else:
        Checkin.check_in(
            owner,
            item,
            data["content"],
            visibility=data["visibility"],
            created_time=data["visit_time"],
            attachments=added,
            share_to_mastodon=data["share_to_mastodon"],
            language=data["language"],
        )
    record_activity("checkin", "web")
    return HttpResponseRedirect(get_safe_referer_url(request))


@require_http_methods(["GET", "HEAD"])
@never_cache
@vary_on_headers("Accept")
def checkin_retrieve(request, checkin_uuid: str) -> HttpResponse:
    media_type = activitypub_media_type(request)
    checkin = Checkin.get_by_url(checkin_uuid)
    if checkin is None:
        raise Http404(_("Content not found"))
    if media_type:
        viewer, error = resolve_signed_viewer(request)
        if error is not None:
            return error
        if not checkin.local or not checkin.is_visible_to_identity(viewer):
            raise Http404
        return journal_ap_response(checkin.ap_object, media_type)
    if not checkin.is_visible_to(request.user):
        raise Http404(_("Content not found"))
    if request.method == "HEAD":
        return HttpResponse()
    return render(request, "checkin.html", {"checkin": checkin, "item": checkin.item})
