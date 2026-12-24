import logging
import uuid
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, PermissionDenied
from django.core.signing import b62_decode
from django.http import Http404, HttpResponse, HttpResponseBase, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from catalog.models import *
from common.models.lang import translate
from common.sentry import record_activity
from common.utils import AuthedHttpRequest, get_uuid_or_404

from ..forms import CommentForm, MarkForm, post_language_initial
from ..models import Comment, Mark, Rating, ShelfManager, ShelfMember, ShelfType
from .common import render_list, render_relogin
from common.validators import get_safe_referer_url

logger = logging.getLogger(__name__)

PAGE_SIZE = 10

# the most covers one page may ask about; discover shows far fewer
COVER_MARKS_LIMIT = 500

_checkmark = "✔️".encode("utf-8")


def _redirect_back(request: AuthedHttpRequest) -> HttpResponseRedirect:
    referer = get_safe_referer_url(request)
    return HttpResponseRedirect(referer)


def _mark_saved_response(request: AuthedHttpRequest, item: Item) -> HttpResponseBase:
    """
    After the mark dialog saves or deletes: a plain form submit goes back to
    the referer as before. An htmx submit from an item page reloads it, while
    an inline one (timeline, list cards) closes the dialog and refreshes the
    bookmark icons of that item in place.
    """
    if not request.headers.get("HX-Request"):
        return _redirect_back(request)
    if not request.POST.get("inline"):
        response = HttpResponse(status=204)
        response["HX-Refresh"] = "true"
        return response
    response = HttpResponse(_mark_oob_content(request, item))
    response["HX-Trigger"] = "close_dialog"
    return response


def _mark_oob_content(request: AuthedHttpRequest, item: Item) -> bytes:
    """
    Out-of-band fragments that refresh every card of ``item`` on the page:
    the bookmark action, on list cards the viewer's mark details, and on
    discover covers the mark badge.
    """
    mark = Mark(request.user.identity, item)
    context = {"item": item, "mark": mark, "oob": True}
    badge = {
        "uuid": item.uuid,
        "shelf_type": mark.shelf_type,
        "label": mark.status_label,
        "grade": mark.rating_grade,
        "oob": True,
    }
    return (
        render(request, "action_mark_item.html", context).content
        + render(request, "_list_item_mark.html", context).content
        + render(request, "_cover_mark.html", badge).content
    )


@login_required
@require_http_methods(["POST"])
def cover_marks(request: AuthedHttpRequest) -> HttpResponse:
    """
    The viewer's mark badges for the covers of a page that every visitor
    shares, as out-of-band swaps. A cover the viewer has not shelved keeps
    the add-mark badge it was rendered with, so it is left out.
    """
    sent: dict[uuid.UUID, str] = {}
    items = request.POST.get("items", "").split(",", COVER_MARKS_LIMIT)
    for s in items[:COVER_MARKS_LIMIT]:
        # Item.uuid is always 22 characters; decode nothing longer
        if len(s) != 22:
            continue
        try:
            sent[uuid.UUID(int=b62_decode(s))] = s
        except ValueError:
            continue
    owner_id = request.user.identity.pk
    rows = list(
        ShelfMember._base_manager.filter(
            owner_id=owner_id, item__uid__in=sent
        ).values_list(
            "item_id", "item__uid", "item__polymorphic_ctype_id", "parent__shelf_type"
        )
    )
    grades = dict(
        Rating.objects.filter(
            owner_id=owner_id,
            item_id__in=[r[0] for r in rows],
            grade__isnull=False,
        ).values_list("item_id", "grade")
    )
    categories = {ct: cls.category for cls, ct in item_content_types().items()}
    badges = [
        {
            "uuid": sent[uid],
            "shelf_type": shelf_type,
            "label": ShelfManager.get_status_label(shelf_type, categories[ctype_id]),
            "grade": grades.get(item_id),
        }
        for item_id, uid, ctype_id, shelf_type in rows
    ]
    return render(request, "_cover_marks.html", {"badges": badges})


def _mark_error_response(
    request: AuthedHttpRequest,
    msg: str,
    secondary_msg: str = "",
    saved_item: Item | None = None,
) -> HttpResponse:
    """
    Show a message inside the open mark dialog, keeping it open. When the
    mark was saved anyway, also refresh the bookmark icons of that item.
    """
    response = render(
        request,
        "_mark_form_error.html",
        {"msg": msg, "secondary_msg": secondary_msg},
    )
    if saved_item:
        response.content += _mark_oob_content(request, saved_item)
    response["HX-Retarget"] = "#mark-form-error"
    response["HX-Reswap"] = "innerHTML"
    return response


def _form_error_text(form: MarkForm) -> str:
    parts = []
    for field, errors in form.errors.items():
        label = form.fields[field].label if field in form.fields else ""
        text = " ".join(str(e) for e in errors)
        parts.append(f"{label}: {text}" if label else text)
    return "; ".join(parts)


@login_required
@require_http_methods(["POST"])
def wish(request: AuthedHttpRequest, item_uuid):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    mark = Mark(request.user.identity, item)
    if not mark.shelf_type:
        mark.update(
            ShelfType.WISHLIST, application_id=getattr(request, "application_id", None)
        )
    record_activity("mark", "web")
    if request.GET.get("back"):
        return _redirect_back(request)
    return HttpResponse(_checkmark)


@login_required
@require_http_methods(["POST"])
def follow(request: AuthedHttpRequest, item_uuid):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    mark = Mark(request.user.identity, item)
    if mark.shelf_type == ShelfType.PROGRESS:
        mark.delete()
    else:
        mark.update(
            ShelfType.PROGRESS, application_id=getattr(request, "application_id", None)
        )
    record_activity("mark", "web")
    return HttpResponseRedirect(item.url)


@login_required
@require_http_methods(["POST"])
def book_progress(request: AuthedHttpRequest, item_uuid: str):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    mark = Mark(request.user.identity, item)
    if request.POST.get("clear"):
        progress_type = None
        progress_value = None
    else:
        progress_type = request.POST.get("progress_type") or None
        progress_value = request.POST.get("progress_value") or None
    try:
        mark.set_progress(progress_type, progress_value)
    except ValueError as error:
        raise BadRequest(str(error)) from error
    record_activity("progress", "web")
    return HttpResponseRedirect(item.url)


def _mark_event(mark: Mark, data: dict) -> tuple[datetime | None, bool, bool]:
    """
    What a submitted mark dialog does to the dates of the mark: the time of
    the event if one is set, whether it is one more finish, and whether the
    history already holds this status on that day. Without a time, a new
    status happens now and a saved one keeps its date.
    """
    when: datetime | None = data["mark_date_parsed"]
    saved = mark.created_time
    shelf_type = mark.shelf_type
    if not saved or not shelf_type or shelf_type != data["status"]:
        return when, False, False
    if data["again"] and shelf_type == ShelfType.COMPLETE:
        day = timezone.localdate(when) if when else timezone.localdate()
        return when, True, day in mark.status_days(shelf_type)
    if (
        not when
        or not mark.date_is_of_status
        or timezone.localdate(when) == timezone.localdate(saved)
    ):
        return None, False, False
    day = timezone.localdate(when)
    return when, False, day in mark.status_days(shelf_type, saved)


@login_required
@require_http_methods(["GET", "POST"])
def mark(request: AuthedHttpRequest, item_uuid):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    mark = Mark(request.user.identity, item)
    if request.method == "GET":
        tag_manager = request.user.identity.tag_manager
        tags = tag_manager.get_item_tags(item)
        recent_tags = tag_manager.get_recent_titles()
        popular_tags = tag_manager.get_cached_popular_titles()
        shelf_actions = ShelfManager.get_actions_for_category(item.category)
        shelf_statuses = ShelfManager.get_statuses_for_category(item.category)
        # a status asked for is only a default: a card rendered before the
        # item was shelved must not move it back to that status
        shelf_type = mark.shelf_type or request.GET.get("shelf_type")
        return render(
            request,
            "mark.html",
            {
                "item": item,
                "mark": mark,
                "inline": bool(request.GET.get("inline")),
                "form": MarkForm(
                    initial={
                        "text": mark.comment_text or "",
                        "visibility": mark.visibility,
                        "language": post_language_initial(
                            request.user, mark.shelfmember
                        ),
                        "share_to_mastodon": request.user.preference.mastodon_default_repost,
                    }
                ),
                "shelf_type": shelf_type,
                "tags": tags,
                "recent_tags": recent_tags,
                "popular_tags": popular_tags,
                "shelf_actions": shelf_actions,
                "shelf_statuses": shelf_statuses,
                "date_today": timezone.localdate().isoformat(),
                "date_yesterday": (
                    timezone.localdate() - timedelta(days=1)
                ).isoformat(),
                "time_zone": timezone.get_current_timezone_name(),
                "date_saved": timezone.localdate(mark.created_time).isoformat()
                if mark.created_time
                else "",
                # a mark may have the date of its last progress update,
                # which is not a date to correct
                "can_change_date": mark.date_is_of_status,
                "can_mark_again": mark.shelf_type == ShelfType.COMPLETE,
                "finish_count": mark.finish_count,
            },
        )
    else:
        if request.POST.get("delete", default=False):
            mark.delete()
            return _mark_saved_response(request, item)
        else:
            form = MarkForm(request.POST)
            if form.is_valid():
                data = form.cleaned_data
                when, again, taken = _mark_event(mark, data)
                if taken:
                    msg = _("This date is already in your mark history.")
                    if request.headers.get("HX-Request"):
                        return _mark_error_response(request, msg)
                    return render(request, "common/error.html", {"msg": msg})
                try:
                    mark.update(
                        data["status"],
                        data["text"],
                        data["rating_grade"],
                        data["tags_list"],
                        data["visibility"],
                        share_to_mastodon=data["share_to_mastodon"],
                        created_time=when,
                        application_id=getattr(request, "application_id", None),
                        language=data["language"],
                        again=again,
                    )
                except PermissionDenied:
                    logger.warning(f"post to mastodon error 401 {request.user}")
                    return render_relogin(request)
                except ValueError as e:
                    logger.warning(f"post to mastodon error {e} {request.user}")
                    err = (
                        _("Content too long for your Fediverse instance.")
                        if str(e) == "422"
                        else str(e)
                    )
                    msg = _("Data saved but unable to crosspost to Fediverse instance.")
                    if request.headers.get("HX-Request"):
                        return _mark_error_response(request, msg, err, item)
                    return render(
                        request,
                        "common/error.html",
                        {"msg": msg, "secondary_msg": err},
                    )
                record_activity("mark", "web")
                return _mark_saved_response(request, item)
            else:
                logger.warning(f"Mark form invalid: {form.errors}")
                if request.headers.get("HX-Request"):
                    return _mark_error_response(
                        request, _("Invalid input"), _form_error_text(form)
                    )
                raise BadRequest(_("Invalid input"))


@login_required
@require_http_methods(["POST"])
def mark_log(request: AuthedHttpRequest, item_uuid, log_id):
    """
    Delete log of one item by log id.
    """
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    mark = Mark(request.user.identity, item)
    if request.GET.get("delete", default=False):
        if log_id:
            mark.delete_log(log_id)
        else:
            mark.delete_all_logs()
        return render(request, "_item_user_mark_history.html", {"mark": mark})
    else:
        raise BadRequest(_("Invalid parameter"))


@login_required
@require_http_methods(["GET", "POST"])
def comment(request: AuthedHttpRequest, item_uuid, comment_uuid=None):
    """Add a standalone comment on an item, or edit one by its uuid.

    The mark's own comment is edited in the mark dialog.
    """
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    owner = request.user.identity
    comment = None
    if comment_uuid:
        comment = get_object_or_404(
            Comment, owner=owner, item=item, uid=get_uuid_or_404(comment_uuid)
        )
        if comment.sibling_shelfmember:
            return redirect(reverse("journal:mark", args=[item.uuid]))
    if request.method == "GET":
        earlier = (
            []
            if comment
            else [
                c
                for c in Comment.objects.filter(owner=owner, item=item).order_by(
                    "-created_time", "-pk"
                )
                if not c.sibling_shelfmember
            ]
        )
        return render(
            request,
            "comment.html",
            {
                "item": item,
                "comment": comment,
                "earlier_comments": earlier,
                "is_episode": item.class_name in ("podcastepisode", "tvepisode"),
                "form": CommentForm(
                    initial={
                        "text": comment.text if comment else "",
                        "visibility": comment.visibility if comment else 0,
                        "language": post_language_initial(request.user, comment),
                        "share_to_mastodon": request.user.preference.mastodon_default_repost,
                    }
                ),
            },
        )
    else:
        if request.POST.get("delete", default=False):
            if not comment:
                raise Http404(_("Content not found"))
            comment.delete()
            referer = get_safe_referer_url(request)
            if request.headers.get("HX-Request"):
                response = HttpResponse(status=204)
                response["HX-Redirect"] = referer
                return response
            return HttpResponseRedirect(referer)
        form = CommentForm(request.POST)
        if not form.is_valid():
            logger.warning(f"Comment form invalid: {form.errors}")
            raise BadRequest(_("Invalid input"))
        visibility = form.cleaned_data["visibility"]
        text = form.cleaned_data["text"]
        if not text.strip():
            if not comment:
                raise BadRequest(_("Invalid input"))
            comment.delete()
            return HttpResponseRedirect(get_safe_referer_url(request))
        position = None
        if item.class_name == "podcastepisode":
            position = form.cleaned_data["position"] or "0:0:0"
            try:
                pos = datetime.strptime(position, "%H:%M:%S")
                position = pos.hour * 3600 + pos.minute * 60 + pos.second
            except Exception:
                if settings.DEBUG:
                    raise
                position = None
        if comment is None:
            comment = Comment(owner=owner, item=item)
        # a comment with no mark was standalone before the flag existed
        comment.standalone = True
        comment.text = text
        comment.visibility = visibility
        if position:
            comment.metadata = {**(comment.metadata or {}), "position": position}
        comment.crosspost_when_save = form.cleaned_data["share_to_mastodon"]
        comment.language_when_save = form.cleaned_data["language"]
        comment.save()
        referer = get_safe_referer_url(request)
        return HttpResponseRedirect(referer)


@require_http_methods(["POST"])
@login_required
def comment_translate(request, comment_uuid: str):
    comment = Comment.get_by_url(comment_uuid)
    if comment is None:
        raise Http404(_("Content not found"))
    if not comment.is_visible_to(request.user):
        raise PermissionDenied(_("Insufficient permission"))
    text = comment.html
    if comment.latest_post:
        lang = comment.latest_post.language
    elif comment.owner.local:
        lang = comment.owner.user.language
    else:
        lang = None
    text = translate(text, request.user.language, lang)
    return HttpResponse(text)


def user_mark_list(request: AuthedHttpRequest, user_name, shelf_type, item_category):
    return render_list(
        request, user_name, "mark", shelf_type=shelf_type, item_category=item_category
    )
