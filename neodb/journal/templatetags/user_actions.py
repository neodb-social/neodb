import re

from django import template
from django.contrib.auth.models import AnonymousUser

from journal.models.mark import Mark
from takahe.utils import Takahe
from users.models.user import User

register = template.Library()


@register.filter
def translatable_for(language: str | None, user: User | AnonymousUser) -> bool:
    """Whether to offer translation of a post in ``language`` to ``user``.

    Only the primary subtag is compared, since remote posts store no more than
    that; a post of unknown language still offers it.
    """
    if not isinstance(user, User):
        return False
    if not language:
        return True
    return re.split("[-_]", language)[0].lower() != user.macrolanguage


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
    user = context["request"].user
    return (
        user
        and user.is_authenticated
        and post.interactions.filter(
            identity_id=user.identity.pk, type="pin", state__in=["new", "fanned_out"]
        ).exists()
    )


@register.simple_tag(takes_context=True)
def post_vote_info(context, post):
    if not post or post.type != "Question":
        return {}
    user = context["request"].user
    identity_pk = user.identity.pk if user and user.is_authenticated else None
    return Takahe.get_poll_info(post, identity_pk)
