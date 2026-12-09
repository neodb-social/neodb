from typing import Any

from django import template
from django.template import Context
from django.utils.html import format_html
from django.utils.safestring import SafeString
from django.utils.translation import gettext as _

from journal.models import Checkin, Piece, rsvp_info
from journal.models.mark import Mark
from takahe.models import Post
from takahe.utils import Takahe

register = template.Library()


@register.simple_tag(takes_context=True)
def get_mark_for_item(context, item):
    user = context["request"].user
    if not (user and user.is_authenticated and item):
        return None
    cached = getattr(item, "mark", None)
    if cached is not None and cached.owner.pk == user.identity.pk:
        return cached
    return Mark(user.identity, item)


@register.simple_tag(takes_context=True)
def liked_piece(context, piece):
    user = context["request"].user
    return user and user.is_authenticated and piece.is_liked_by(user.identity)


@register.simple_tag(takes_context=True)
def liked_post(context, post):
    if post.liked_by_current_user is not None:
        return post.liked_by_current_user
    user = context["request"].user
    return (
        user
        and user.is_authenticated
        and post.interactions.filter(
            identity_id=user.identity.pk, type="like", state__in=["new", "fanned_out"]
        ).exists()
    )


@register.simple_tag(takes_context=True)
def boosted_post(context, post):
    if post.boosted_by_current_user is not None:
        return post.boosted_by_current_user
    user = context["request"].user
    return (
        user
        and user.is_authenticated
        and post.interactions.filter(
            identity_id=user.identity.pk, type="boost", state__in=["new", "fanned_out"]
        ).exists()
    )


@register.simple_tag(takes_context=True)
def pinned_post(context, post):
    if post.pinned_by_current_user is not None:
        return post.pinned_by_current_user
    user = context["request"].user
    return (
        user
        and user.is_authenticated
        and post.interactions.filter(
            identity_id=user.identity.pk, type="pin", state__in=["new", "fanned_out"]
        ).exists()
    )


@register.simple_tag(takes_context=True)
def event_rsvp(context: Context, post: Post) -> dict[str, Any] | None:
    user = context["request"].user
    identity_pk = user.identity.pk if user and user.is_authenticated else None
    return rsvp_info(post, identity_pk)


@register.simple_tag(takes_context=True)
def post_vote_info(context, post):
    if not post or post.type != "Question":
        return {}
    user = context["request"].user
    identity_pk = user.identity.pk if user and user.is_authenticated else None
    return Takahe.get_poll_info(post, identity_pk)


@register.simple_tag(takes_context=True)
def shown_place(context, source: Piece | None) -> Checkin | None:
    """The visit of a mark or review, if the viewer may see it."""
    request = context.get("request")
    return Checkin.shown_for(source, request.user if request else None)


@register.simple_tag
def place_phrase(checkin: Checkin) -> SafeString:
    """ "at <place>", with a link to the place."""
    link = format_html(
        '<a href="{}">{}</a>', checkin.item.url, checkin.item.display_title
    )
    return format_html(
        '<span class="mark-place">{}</span>', format_html(_("at {place}"), place=link)
    )
