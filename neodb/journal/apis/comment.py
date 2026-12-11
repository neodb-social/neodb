from datetime import datetime
from typing import Any

from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from ninja import Field, Schema
from ninja.pagination import paginate

from catalog.models import ItemSchema
from common.api import (
    NOT_FOUND,
    OK,
    PageNumberPagination,
    RedirectedResult,
    Result,
    api,
    resolve_item_for_read,
    resolve_item_for_write,
)
from common.sentry import record_activity
from takahe.utils import Takahe
from users.apis import UserIdentitySchema

from ..models import Comment, Mark, ShelfType


class CommentSchema(Schema):
    uuid: str
    api_url: str
    post_id: int | None = Field(alias="latest_post_id")
    item: ItemSchema
    owner: UserIdentitySchema
    content: str = Field(alias="text")
    visibility: int = Field(ge=0, le=2)
    created_time: datetime
    # False for the comment of the mark, which the mark's post carries and
    # `comment_text` of the mark returns; True for one with its own post
    standalone: bool
    # playback position in seconds, on a podcast episode
    position: int | None = None

    @staticmethod
    def resolve_api_url(obj: Comment) -> str:
        return f"/api/me/comment/{obj.uuid}"

    @staticmethod
    def resolve_standalone(obj: Comment) -> bool:
        return not obj.sibling_shelfmember

    @staticmethod
    def resolve_position(obj: Comment) -> int | None:
        return (obj.metadata or {}).get("position") or None


class CommentInSchema(Schema):
    content: str = Field(min_length=1)
    visibility: int = Field(ge=0, le=2)
    position: int | None = Field(None, ge=0)
    post_to_fediverse: bool = False


class CommentPageNumberPagination(PageNumberPagination):
    """Pagination that batch-loads takahe identities after slicing."""

    def paginate_queryset(
        self,
        queryset: QuerySet,
        pagination: PageNumberPagination.Input,
        request: HttpRequest,
        **params: Any,
    ):
        val = super().paginate_queryset(queryset, pagination, request, **params)
        data = val.get("data")
        if data:
            Takahe.prefetch_takahe_identities([c.owner for c in data])
        return val


def _save_standalone(request, comment: Comment, c_in: CommentInSchema) -> Comment:
    comment.standalone = True
    comment.text = c_in.content
    comment.visibility = c_in.visibility
    if c_in.position is not None:
        comment.metadata = {**(comment.metadata or {}), "position": c_in.position}
    comment.crosspost_when_save = c_in.post_to_fediverse
    comment.application_id_when_save = getattr(request, "application_id", None)
    comment.save()
    record_activity("comment", "api")
    return comment


@api.get(
    "/me/comment/item/{item_uuid}/",
    response={
        200: list[CommentSchema],
        302: RedirectedResult,
        401: Result,
        403: Result,
        404: Result,
    },
    tags=["comment"],
)
@paginate(CommentPageNumberPagination)
def list_comments_for_item(request, item_uuid: str, response: HttpResponse):
    """
    List comments by current user for an item, newest first

    The comment of the mark is included, with `standalone` false.

    If the item was merged into another one, HTTP 302 is returned.
    """
    item, redirect = resolve_item_for_read(
        item_uuid, "/api/me/comment/item/{uuid}/", response
    )
    if not item:
        return redirect
    return (
        Comment.objects.filter(owner=request.user.identity, item=item)
        .order_by("-created_time", "-pk")
        .select_related("owner")
        .prefetch_related("item")
    )


@api.post(
    "/me/comment/item/{item_uuid}/",
    response={
        200: CommentSchema,
        307: RedirectedResult,
        401: Result,
        403: Result,
        404: Result,
    },
    tags=["comment"],
)
def add_comment_for_item(
    request, item_uuid: str, c_in: CommentInSchema, response: HttpResponse
):
    """
    Add a comment on an item, with its own post

    The comment of the mark does not change; set that one with
    `comment_text` of `POST /me/shelf/item/{item_uuid}`.

    If the item was merged into another one, HTTP 307 is returned; repeat the
    request against the returned url.
    """
    item, redirect = resolve_item_for_write(
        item_uuid, "/api/me/comment/item/{uuid}/", response
    )
    if not item:
        return redirect
    return _save_standalone(
        request, Comment(owner=request.user.identity, item=item), c_in
    )


@api.put(
    "/me/comment/{comment_uuid}",
    response={200: CommentSchema, 401: Result, 403: Result, 404: Result},
    tags=["comment"],
)
def update_comment(request, comment_uuid: str, c_in: CommentInSchema):
    """
    Update a comment.

    The comment of the mark keeps the visibility of the mark, so
    `visibility` only applies to a standalone comment.
    """
    comment = Comment.get_by_url_and_owner(comment_uuid, request.user.identity.pk)
    if not comment:
        return NOT_FOUND
    sm = comment.sibling_shelfmember
    if not sm:
        return _save_standalone(request, comment, c_in)
    Mark(comment.owner, comment.item).update(
        ShelfType(sm.shelf_type),
        comment_text=c_in.content,
        share_to_mastodon=c_in.post_to_fediverse,
        application_id=getattr(request, "application_id", None),
    )
    record_activity("comment", "api")
    comment.refresh_from_db()
    return comment


@api.delete(
    "/me/comment/{comment_uuid}",
    response={200: Result, 401: Result, 403: Result, 404: Result},
    tags=["comment"],
)
def delete_comment(request, comment_uuid: str):
    """
    Delete a comment.

    A standalone comment is deleted with its post. The comment of the mark
    is cleared from the mark, whose post stays.
    """
    comment = Comment.get_by_url_and_owner(comment_uuid, request.user.identity.pk)
    if not comment:
        return NOT_FOUND
    sm = comment.sibling_shelfmember
    if sm:
        Mark(comment.owner, comment.item).update(
            ShelfType(sm.shelf_type),
            comment_text="",
            application_id=getattr(request, "application_id", None),
        )
    else:
        comment.delete()
    return OK
