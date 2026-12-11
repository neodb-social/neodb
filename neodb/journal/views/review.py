import mimetypes
from datetime import datetime, time

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.syndication.views import Feed
from django.core.exceptions import BadRequest, ObjectDoesNotExist, PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from catalog.models import *
from common.models.lang import translate
from common.sentry import record_activity
from common.utils import AuthedHttpRequest, get_uuid_or_404
from users.middlewares import activate_language_for_user
from users.models.apidentity import APIdentity

from ..forms import *
from ..models import *
from ..models.renderers import (
    convert_leading_space_in_md,
    has_spoiler,
    render_md,
    sanitize_md_images,
)
from .common import (
    conditional_get_for_anonymous,
    piece_handle_matches,
    post_quotes_count,
    render_list,
    require_piece_handle,
)


def _review_last_modified(request, review_uuid, user_name: str | None = None):
    # Visibility must be checked here: owner-level privacy toggles
    # (``anonymous_viewable``, ``restricted``) don't bump
    # ``Review.edited_time`` and would otherwise leave cached 200s
    # reachable via 304 after a flip.
    piece = Review.get_by_url(review_uuid)
    if piece is None or not piece.is_visible_to(request.user):
        return None
    # a handle that doesn't own the review renders 404, not a 304
    if not piece_handle_matches(piece, user_name):
        return None
    return piece.edited_time


@require_http_methods(["GET", "HEAD"])
@conditional_get_for_anonymous(_review_last_modified)
def review_retrieve(request, review_uuid, user_name: str | None = None):
    piece = Review.get_by_url(review_uuid)
    if piece is None:
        raise Http404(_("Content not found"))
    # checked before visibility so a mismatched handle cannot tell a
    # private review apart from a missing one
    require_piece_handle(piece, user_name)
    if not piece.is_visible_to(request.user):
        raise PermissionDenied(_("Insufficient permission"))
    if request.method == "HEAD":
        return HttpResponse()
    return render(
        request,
        "article.html",
        {"article": piece, "quotes_count": post_quotes_count(piece.latest_post)},
    )


@require_http_methods(["POST"])
@login_required
def review_translate(request, review_uuid: str):
    review = Review.get_by_url(review_uuid)
    if review is None:
        raise Http404(_("Content not found"))
    if not review.is_visible_to(request.user):
        raise PermissionDenied(_("Insufficient permission"))
    text = review.html_content
    if review.latest_post:
        lang = review.latest_post.language
    elif review.owner.local:
        lang = review.owner.user.language
    else:
        lang = None
    text = translate(text, request.user.language, lang)
    title = translate(review.title, request.user.language, lang)
    return HttpResponse(
        f'<span hx-swap-oob="true" id="review_{review.uuid}_title">{escape(title)}</span>{text}'
    )


@login_required
@require_http_methods(["GET", "POST"])
def review_edit(request: AuthedHttpRequest, item_uuid, review_uuid=None):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    review = (
        get_object_or_404(Review, uid=get_uuid_or_404(review_uuid))
        if review_uuid
        else None
    )
    if review:
        if not review.is_editable_by(request.user):
            raise PermissionDenied(_("Insufficient permission"))
        item = review.item
    # a new review never replaces an earlier one; the page says so
    other_reviews = (
        []
        if review
        else list(
            Review.objects.filter(owner=request.user.identity, item=item).order_by(
                "-created_time", "-pk"
            )
        )
    )
    if request.method == "GET":
        language = post_language_initial(request.user, review)
        form = (
            ReviewForm(instance=review, initial={"language": language})
            if review
            else ReviewForm(
                initial={
                    "item": item.pk,
                    "language": language,
                    "share_to_mastodon": request.user.preference.mastodon_default_repost,
                }
            )
        )
        return render(
            request,
            "review_edit.html",
            {
                "form": form,
                "item": item,
                "review": review,
                "other_reviews": other_reviews,
            },
        )
    else:
        form = (
            ReviewForm(request.POST, instance=review)
            if review
            else ReviewForm(request.POST)
        )
        if form.is_valid():
            mark_date = None
            if form.cleaned_data.get("mark_anotherday"):
                mark_date = datetime.combine(
                    form.cleaned_data["mark_date"],
                    time(20),
                    tzinfo=timezone.get_current_timezone(),
                )
            body = form.instance.body
            if form.cleaned_data.get("leading_space"):
                body = convert_leading_space_in_md(body)
            body = sanitize_md_images(body)
            if review:
                # the posted item must not move the review, nor its post
                review.item = item
            review = Review.update_item_review(
                item,
                request.user.identity,
                form.cleaned_data["title"],
                body,
                form.cleaned_data["visibility"],
                mark_date,
                form.cleaned_data["share_to_mastodon"],
                language=form.cleaned_data["language"],
                review=review,
                create=review is None,
            )
            if not review:
                raise BadRequest(_("Invalid parameter"))
            record_activity("review", "web")
            return redirect(reverse("journal:review_retrieve", args=[review.uuid]))
        else:
            return render(
                request,
                "review_edit.html",
                {
                    "form": form,
                    "item": item,
                    "review": review,
                    "other_reviews": other_reviews,
                },
                status=400,
            )


def user_review_list(request, user_name, item_category):
    return render_list(request, user_name, "review", item_category=item_category)


MAX_ITEM_PER_TYPE = 10


class ReviewFeed(Feed):
    def __call__(self, request, *args, **kwargs):
        # backward compatible with legacy url format
        try:
            linked_id = APIdentity.get_by_linked_handle(kwargs["username"])
            return redirect(linked_id.url + "feed/reviews/", permanent=True)
        except ObjectDoesNotExist:
            return super().__call__(request, *args, **kwargs)

    def get_object(self, request, *args, **kwargs):
        o = APIdentity.get_by_handle(kwargs["username"])
        if not o.local:
            raise ObjectDoesNotExist(_("User not local"))
        if not o.user or not o.user.is_active:
            raise ObjectDoesNotExist(_("User not found"))
        activate_language_for_user(o.user)
        return o

    def title(self, owner):
        return (
            _("Reviews by {0}").format(owner.display_name)
            if owner
            else _("Link invalid")
        )

    def link(self, owner: APIdentity):
        return owner.url if owner else settings.SITE_INFO["site_url"]

    def description(self, owner: APIdentity):
        if not owner:
            return _("Link invalid")
        elif not owner.anonymous_viewable:
            return _("Login required")
        else:
            return _("Reviews by {0}").format(owner.display_name)

    def items(self, owner: APIdentity):
        if owner is None or not owner.anonymous_viewable or owner.restricted:
            return []
        # without an order the database hands back an arbitrary ten reviews;
        # prefetch, as select_related would give base Item rows, not subclasses
        reviews = (
            Review.objects.filter(owner=owner, visibility=0)
            .order_by("-created_time")
            .prefetch_related("item")[:MAX_ITEM_PER_TYPE]
        )
        return reviews

    def item_title(self, item: Review):
        s = _("{review_title} - a review of {item_title}").format(
            review_title=item.title, item_title=item.item.title
        )
        if has_spoiler(item.body):
            s += " (" + _("May contain spoiler or triggering content") + ")"
        return s

    def item_description(self, item: Review):
        target_html = f'<p><a href="{escape(item.item.absolute_url)}">{escape(item.item.title)}</a></p>\n'
        html = render_md(item.body)
        return target_html + html

    # item_link is only needed if NewsItem has no get_absolute_url method.
    def item_link(self, item: Review):
        return str(item.absolute_url)

    def item_categories(self, item):
        return [item.item.category.label]

    def item_pubdate(self, item):
        return item.created_time

    def item_updateddate(self, item):
        return item.edited_time

    def item_enclosure_url(self, item):
        # django passes an enclosure url through as given, and a storage url
        # is a path on our own domains; None drops the enclosure altogether
        return item.item.cover_image_url

    def item_enclosure_mime_type(self, item):
        t, _ = mimetypes.guess_type(item.item.cover.url)
        return t

    # RSS asks for 0 when the size is unknown; reading the real size costs a
    # storage request for each entry
    item_enclosure_length = 0

    def item_comments(self, item):
        return item.absolute_url
