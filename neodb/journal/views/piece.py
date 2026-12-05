from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from django.views.decorators.vary import vary_on_headers

from common.activitypub import activitypub_media_type, journal_ap_response
from common.utils import get_uuid_or_404
from journal.models import CollectionMember, Comment, Note, Piece, Rating, ShelfMember
from takahe.auth import resolve_signed_viewer


@require_safe
@never_cache
@vary_on_headers("Accept")
def piece_retrieve(request, piece_uuid):
    media_type = activitypub_media_type(request)
    viewer = None
    if media_type:
        viewer, error = resolve_signed_viewer(request)
        if error is not None:
            return error

    piece = get_object_or_404(Piece, uid=get_uuid_or_404(piece_uuid), local=True)
    if not isinstance(piece, (CollectionMember, Comment, Note, Rating, ShelfMember)):
        raise Http404
    if not piece.owner.local:
        raise Http404

    # A visibility-only edit to a mark can leave the sibling rating and
    # comment rows untouched. Collection membership also inherits privacy
    # from its parent, even if the member was added while it was public.
    objects: list[Piece] = [piece]
    source = piece
    if isinstance(piece, (Comment, Rating)) and (mark := piece.sibling_shelfmember):
        source = mark
        objects.append(mark)
    if isinstance(source, (CollectionMember, ShelfMember)):
        objects.append(source.parent)

    if media_type:
        if not all(obj.is_visible_to_identity(viewer) for obj in objects):
            raise Http404
        if isinstance(piece, Note):
            # A reading note has the ActivityStreams type Note, so served
            # here another server would import it as a second post.
            post = piece.latest_post
            if post is None or not post.object_uri:
                raise Http404
            return redirect(post.object_uri)
        return journal_ap_response(piece.ap_object, media_type)

    if not all(obj.is_visible_to(request.user) for obj in objects):
        raise Http404
    if isinstance(piece, CollectionMember):
        return redirect(piece.parent.url)
    post = source.latest_post
    if post is not None:
        return redirect("journal:post_view", handle=piece.owner.handle, post_pk=post.pk)
    return redirect(piece.item.url)
