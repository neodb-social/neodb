from datetime import datetime
from functools import partial
from typing import Callable, Sequence
from urllib.request import parse_http_list

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import (
    Count,
    F,
    Q,
    QuerySet,
    Window,
    prefetch_related_objects,
)
from django.db.models.functions import RowNumber
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.http.request import MediaType
from django.shortcuts import get_object_or_404, redirect, render
from django.template import TemplateDoesNotExist
from django.template.loader import get_template, render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.cache import cache_page
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.http import require_http_methods
from django.views.decorators.vary import vary_on_headers

from common.activitypub import (
    ACTIVITY_JSON,
    CATALOG_CONTEXT,
    activitypub_media_type,
)
from common.neodb_context import ACTIVITYSTREAMS
from common.models import SiteConfig
from common.validators import get_safe_redirect_url
from common.utils import (
    CustomPaginator,
    PageLinksGenerator,
    get_uuid_or_404,
    user_identity_required,
)
from journal.models import (
    Checkin,
    Collection,
    Comment,
    Event,
    Mark,
    Note,
    Rating,
    Review,
    ShelfManager,
    ShelfMember,
    TagManager,
    q_piece_in_home_feed_of_user,
    q_piece_visible_to_user,
)
from journal.models.common import prefetch_latest_posts, prefetch_pieces_for_posts
from social.views import in_progress_context
from takahe.utils import Takahe
from users.models import APIdentity, User

from ..models import (
    CreditRole,
    ExternalResource,
    IdType,
    Item,
    ItemCategory,
    ItemCredit,
    Place,
    PlaceEvents,
    Podcast,
    TVEpisode,
    item_categories,
)
from ..models.people import People, credit_role_label
from ..models.place_map import PlaceMap
from ..recommendation import (
    can_show_reco,
    for_you,
    from_your_circles,
    similar_items,
    viewer_language_codes,
)
from .search import visible_categories
from ..sites import WikiData
from ..templatetags.discover import attach_primary_credit_names

NUM_COMMENTS_ON_ITEM_PAGE = 10
# personal rows on the discover page: how many cards to fetch, and the fewest
# worth showing as a row at all
RECO_ROW_SIZE = 12
MIN_RECO_ROW = 3
CIRCLES_PAGE_SIZE = 60
POSTS_ON_DISCOVER = 20
POSTS_PER_AUTHOR_ON_DISCOVER = 2
# the discover page rotates its shelves once per slot
DISCOVER_SLOT_SECONDS = 360


def retrieve_by_uuid(request, item_uid):
    item = get_object_or_404(Item, uid=item_uid)
    url = item.url
    if not url_has_allowed_host_and_scheme(
        url,
        allowed_hosts=set(settings.SITE_DOMAINS),
        require_https=settings.SSL_ONLY,
    ):
        raise Http404()
    return redirect(url)


def retrieve_redirect(request, item_path, item_uuid):
    # both parts are already constrained by the route regex; the check stops a
    # "//host" path from being read back as a protocol-relative URL
    return redirect(get_safe_redirect_url(f"/{item_path}/{item_uuid}"), permanent=True)


@require_http_methods(["GET", "HEAD"])
@xframe_options_exempt
def embed(request, item_path, item_uuid):
    item = Item.get_by_url(item_uuid)
    if item is None:
        raise Http404(_("Item not found"))
    if item.merged_to_item:
        return redirect(item.merged_to_item.url)
    if item.is_deleted:
        raise Http404(_("Item no longer exists"))
    focus_item = None
    if request.GET.get("focus"):
        focus_item = get_object_or_404(
            Item, uid=get_uuid_or_404(request.GET.get("focus"))
        )
    if request.method == "HEAD":
        return HttpResponse()
    try:
        template = get_template("embed_" + item.class_name + ".html")
    except TemplateDoesNotExist:
        raise Http404(_("Item not found"))
    return HttpResponse(
        template.render({"item": item, "focus_item": focus_item}, request)
    )


def _catalog_json_media_type(request: HttpRequest) -> str | None:
    accept = request.headers.get("Accept", "")
    if not any(
        media.main_type == "application"
        and (
            media.sub_type == "activity+json"
            or (
                media.sub_type == "ld+json"
                and media.params.get("profile") == ACTIVITYSTREAMS
            )
        )
        for media in map(MediaType, parse_http_list(accept))
    ):
        # Existing link scrapers and catalog importers rely on this choice.
        return ACTIVITY_JSON if accept.endswith("json") else None
    return activitypub_media_type(request)


@require_http_methods(["GET", "HEAD"])
@vary_on_headers("Accept")
@user_identity_required
def retrieve(request, item_path, item_uuid):
    # item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    item = Item.get_by_url(item_uuid)
    if item is None:
        raise Http404(_("Item not found"))
    item_url = f"/{item_path}/{item_uuid}"
    if item.url != item_url:
        return redirect(item.url)
    skipcheck = request.GET.get("skipcheck", False) and request.user.is_authenticated
    if not skipcheck and item.merged_to_item:
        return redirect(item.merged_to_item.url)
    if not skipcheck and item.is_deleted:
        raise Http404(_("Item no longer exists"))
    if media_type := _catalog_json_media_type(request):
        return JsonResponse(
            {
                "@context": CATALOG_CONTEXT,
                "type": item.ap_object_type,
                **item.ap_object,
            },
            content_type=media_type,
        )
    if request.method == "HEAD":
        return HttpResponse()
    # Prefetch parent item, external resources, and credits to avoid N+1 in templates.
    # The detail page only reads url/site_name/site_label (derived from
    # id_type/id_value) via item.display_resources, so skip the large
    # metadata/other_lookup_ids JSON columns that made this prefetch a slow
    # query. Albums are the exception: album.html renders an
    # embed via Album.get_embed_link(), which reads res.metadata for Bandcamp
    # resources, so keep metadata for them to avoid a per-resource deferred load.
    prefetch_related_objects(
        [item],
        Item.external_resources_prefetch(with_metadata=item.class_name == "album"),
        Item.credits_prefetch(),
    )
    # Localize credit names for display (one bounded query, no heavy person
    # metadata load) so _credits.html follows the viewer's language.
    Item.attach_localized_credit_names([item])
    Item.prefetch_parent_items([item])
    # Public tags are shown on the item detail page; aggregate for this single
    # item only (list pages no longer attach tags).
    item.tags = TagManager.indexable_tags_for_item(item)
    focus_item = None
    if request.GET.get("focus"):
        focus_item = get_object_or_404(
            Item, uid=get_uuid_or_404(request.GET.get("focus"))
        )
    mark = None
    review = None
    my_collections = []
    collection_list = []
    child_item_comments = []
    following_mark_count = 0
    shelf_actions = ShelfManager.get_actions_for_category(item.category)
    shelf_statuses = ShelfManager.get_statuses_for_category(item.category)
    if request.user.is_authenticated:
        following = request.user.identity.following
        visible = q_piece_visible_to_user(request.user, following)
        mark = Mark(request.user.identity, item)
        # people pages have no comments header to show it on
        if following and not isinstance(item, People):
            # what the "marks from people you follow" link lists, less the
            # viewer's own mark, which that list also shows
            following_mark_count = ShelfMember._base_manager.filter(
                item=item, owner_id__in=following, visibility__lt=2
            ).count()
        child_item_comments = Comment.objects.filter(
            owner=request.user.identity, item__in=item.child_items.all()
        )
        review = mark.review
        my_collections = item.collections.all().filter(owner=request.user.identity)
        collection_list = (
            item.collections.all()
            .exclude(owner=request.user.identity)
            .filter(visible)
            .annotate(like_counts=Count("likes"))
            .order_by("-like_counts")
        )
    else:
        collection_list = (
            item.collections.all()
            .filter(visibility=0)
            .annotate(like_counts=Count("likes"))
            .order_by("-like_counts")
        )
    return render(
        request,
        item.class_name + ".html",
        {
            "item": item,
            "item_editable": item.is_editable_by(request.user),
            "focus_item": focus_item,
            "mark": mark,
            "review": review,
            "child_item_comments": child_item_comments,
            "following_mark_count": following_mark_count,
            "my_collections": my_collections,
            "collection_list": collection_list,
            "shelf_actions": shelf_actions,
            "shelf_statuses": shelf_statuses,
            "item_map": PlaceMap.of_place(item) if isinstance(item, Place) else None,
            "place_events": (
                PlaceEvents.for_place(
                    item,
                    member_events=partial(Event.visible_at, viewer=request.user),
                )
                if isinstance(item, Place)
                else None
            ),
        },
    )


@require_http_methods(["GET"])
def people_works(request, item_path, item_uuid, role):
    item = get_object_or_404(People, uid=get_uuid_or_404(item_uuid))
    if role not in CreditRole.values:
        raise Http404(_("Invalid role"))
    final = item.final_item
    if final.is_deleted:
        raise Http404(_("Item no longer exists"))
    if final is not item:
        return redirect(get_safe_redirect_url(f"{final.url}/works/{role}"))
    role_label = credit_role_label(role)

    # All roles this person has, for the role filter dropdown. Read from
    # ItemCredit (person side); distinct because ItemCredit has no
    # (item, person, role) unique constraint.
    all_roles = (
        ItemCredit.objects.filter(person=item).values_list("role", flat=True).distinct()
    )
    role_choices = [(r, credit_role_label(r)) for r in all_roles]

    # Filter by role
    qs = ItemCredit.objects.filter(person=item, role=role)
    item_ids = list(qs.values_list("item_id", flat=True).distinct())
    works_qs = Item.objects.filter(
        pk__in=item_ids, is_deleted=False, merged_to_item__isnull=True
    )

    # Filter by shelf status if user is authenticated
    status_filter = request.GET.get("status", "")
    if status_filter and request.user.is_authenticated:
        shelf_item_ids = ShelfMember.objects.filter(
            owner=request.user.identity,
            item_id__in=item_ids,
            parent__shelf_type=status_filter,
        ).values_list("item_id", flat=True)
        works_qs = works_qs.filter(pk__in=shelf_item_ids)

    # Hide child items (e.g. Edition, TVSeason, TVEpisode) when their parent
    # is also visible in this list, to avoid redundant entries. Compute over
    # the already-filtered ids so deleted/merged parents or items outside the
    # status filter do not mask their children.
    visible_ids = list(works_qs.values_list("pk", flat=True))
    hidden_ids = Item.descendant_ids_with_ancestor_in(visible_ids)
    if hidden_ids:
        works_qs = works_qs.exclude(pk__in=hidden_ids)

    # hidden_ids is a subset of visible_ids by construction, so derive the
    # total in-memory instead of issuing another COUNT query.
    total = len(visible_ids) - len(hidden_ids)
    # Order explicitly so pagination yields stable, consistent results.
    works_qs = works_qs.order_by("-pk")
    paginator = CustomPaginator(works_qs, request)
    page_number = request.GET.get("page", default=1)
    works_page = paginator.get_page(page_number)
    pagination = PageLinksGenerator(page_number, paginator.num_pages, request.GET)
    # Batch-prefetch per-item data used by _item_card_* partials to avoid N+1
    works_items = list(works_page.object_list)
    if works_items:
        # Card partials only read url/site_name/site_label (derived from
        # id_type/id_value), so skip the large metadata/other_lookup_ids JSON
        # columns that made this prefetch a slow query.
        prefetch_related_objects(
            works_items,
            Item.external_resources_prefetch(),
            Item.credits_prefetch(),
        )
        Item.prefetch_parent_items(works_items)
        Item.prefetch_latest_episodes(works_items)
        Rating.attach_to_items(works_items)
        if request.user.is_authenticated:
            Mark.attach_to_items(request.user.identity, works_items, request.user)
    return render(
        request,
        "people_works.html",
        {
            "item": item,
            "role_label": role_label,
            "current_role": role,
            "role_choices": role_choices,
            "current_status": status_filter,
            "works": works_page,
            "pagination": pagination,
            "total": total,
        },
    )


def _cursor_datetime(request) -> datetime | None:
    # a crawler may re-encode or truncate the cursor, and parse_datetime
    # raises on a well-formed impossible date such as 2026-02-30
    try:
        return parse_datetime(request.GET.get("last", ""))
    except ValueError:
        return None


def episode_data(request, item_uuid):
    item = get_object_or_404(Podcast, uid=get_uuid_or_404(item_uuid))
    qs = item.episodes.all().order_by("-pub_date")
    last = _cursor_datetime(request)
    if last:
        qs = qs.filter(pub_date__lt=last)
    return render(
        request, "podcast_episode_data.html", {"item": item, "episodes": qs[:5]}
    )


@login_required
def mark_list(request, item_path, item_uuid, following_only=False):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    queryset = ShelfMember.objects.filter(item=item).order_by("-created_time")
    if following_only:
        queryset = queryset.filter(q_piece_in_home_feed_of_user(request.user))
    else:
        queryset = queryset.filter(q_piece_visible_to_user(request.user))
    queryset = queryset.select_related("owner", "parent")
    paginator = CustomPaginator(queryset, request)
    page_number = request.GET.get("page", default=1)
    marks = paginator.get_page(page_number)
    pagination = PageLinksGenerator(page_number, paginator.num_pages, request.GET)
    marks_list = list(marks)
    for m in marks_list:
        m.item = item
    _prefetch_mark_list(marks_list, request.user)
    return render(
        request,
        "item_mark_list.html",
        {
            "marks": marks,
            "item": item,
            "followeing_only": following_only,
            "pagination": pagination,
        },
    )


def review_list(request, item_path, item_uuid):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    queryset = Review.objects.filter(item=item).order_by("-created_time")
    queryset = queryset.filter(q_piece_visible_to_user(request.user))
    paginator = CustomPaginator(queryset, request)
    page_number = request.GET.get("page", default=1)
    reviews = paginator.get_page(page_number)
    pagination = PageLinksGenerator(page_number, paginator.num_pages, request.GET)
    return render(
        request,
        "item_review_list.html",
        {
            "reviews": reviews,
            "item": item,
            "pagination": pagination,
        },
    )


def _prefetch_mark_list(members: list["ShelfMember"], user) -> None:
    """Batch-prefetch latest_post, comments, and interaction flags for mark_list."""
    if not members:
        return
    from journal.models import Checkin, Comment, Mark, Rating
    from journal.models.common import prefetch_latest_posts

    # Prefetch latest_post for ShelfMembers
    prefetch_latest_posts(members)
    Checkin.attach_shown(members, user)
    # Batch-fetch Comments for all (owner, item) pairs
    pairs = [(m.owner_id, m.item_id) for m in members]

    q = Q()
    for owner_id, item_id in pairs:
        q |= Q(owner_id=owner_id, item_id=item_id)
    comments_by_key: dict[tuple[int, int], Comment] = {}
    ratings_by_key: dict[tuple[int, int], Rating | None] = {}
    owner_map = {m.owner_id: m.owner for m in members}
    item_map = {m.item_id: m.item for m in members}
    if q:
        for c in Comment.objects.filter(q):
            c.owner = owner_map[c.owner_id]
            c.item = item_map[c.item_id]
            comments_by_key[(c.owner_id, c.item_id)] = c
        for r in Rating.objects.filter(q):
            r.owner = owner_map[r.owner_id]
            r.item = item_map[r.item_id]
            ratings_by_key[(r.owner_id, r.item_id)] = r
    # Prefetch latest_post for Comments
    comment_list = list(comments_by_key.values())
    if comment_list:
        prefetch_latest_posts(comment_list)
    # Build pre-populated Mark objects on each ShelfMember
    for m in members:
        key = (m.owner_id, m.item_id)
        mark = Mark(m.owner, m.item)
        mark.shelfmember = m
        mark.__dict__["comment"] = comments_by_key.get(key)
        mark.__dict__["rating"] = ratings_by_key.get(key)
        m.__dict__["mark"] = mark
    # Prefetch interaction flags for all posts
    if user.is_authenticated:
        posts = []
        for m in members:
            mark = m.__dict__["mark"]
            if mark.shelfmember and mark.shelfmember.__dict__.get("latest_post"):
                posts.append(mark.shelfmember.__dict__["latest_post"])
            comment = mark.__dict__.get("comment")
            if comment and comment.__dict__.get("latest_post"):
                posts.append(comment.__dict__["latest_post"])
        if posts:
            Takahe.prefetch_interaction_flags(posts, user.identity.pk)


def _prefetch_comments(comments_list: list["Comment"]):
    """Batch-fetch marks, ratings, and latest posts for a list of comments to avoid N+1."""
    if not comments_list:
        return
    from journal.models import Rating
    from journal.models.common import PiecePost

    # Batch-fetch ShelfMembers for all (owner, item) pairs.
    # select_related("parent") eagerly loads the owning Shelf, so mark.action_label
    # (which reads shelfmember.parent.shelf_type) does not trigger a Piece->Shelf
    # polymorphic downcast per comment.
    pairs = {(c.owner_id, c.item_id) for c in comments_list}
    shelfmembers: dict[tuple[int, int], ShelfMember] = {}
    ratings: dict[tuple[int, int], int | None] = {}
    if pairs:
        from django.db.models import Q

        q = Q()
        for owner_id, item_id in pairs:
            q |= Q(owner_id=owner_id, item_id=item_id)
        for sm in ShelfMember.objects.filter(q).select_related("parent"):
            shelfmembers[(sm.owner_id, sm.item_id)] = sm
        for r in Rating.objects.filter(q):
            ratings[(r.owner_id, r.item_id)] = r.grade

    # Batch-fetch Takahe identities so comment.owner.display_name (which reads
    # APIdentity.takahe_identity.name) does not trigger a per-comment lookup.
    Takahe.prefetch_takahe_identities([c.owner for c in comments_list if c.owner_id])

    # Batch-fetch latest post IDs for all comments
    piece_ids = [c.pk for c in comments_list]
    piece_to_post_ids: dict[int, list[int]] = {}
    for piece_id, post_id in PiecePost.objects.filter(
        piece_id__in=piece_ids
    ).values_list("piece_id", "post_id"):
        piece_to_post_ids.setdefault(piece_id, []).append(post_id)
    piece_to_latest: dict[int, int] = {
        pid: max(pids) for pid, pids in piece_to_post_ids.items()
    }
    # Batch-fetch Post objects with authors
    all_post_ids = list(piece_to_latest.values())
    posts_by_id = (
        {p.pk: p for p in Takahe.get_posts(all_post_ids)} if all_post_ids else {}
    )

    # Pre-set mark, rating_grade, and latest_post on each comment
    for c in comments_list:
        key = (c.owner_id, c.item_id)
        m = Mark(c.owner, c.item)
        m.comment = c
        m.shelfmember = shelfmembers.get(key)
        c.__dict__["mark"] = m
        c.__dict__["rating_grade"] = ratings.get(key)
        post_id = piece_to_latest.get(c.pk)
        c.__dict__["latest_post_id"] = post_id
        c.__dict__["latest_post"] = posts_by_id.get(post_id) if post_id else None


def _prefetch_reviews(reviews_list: list["Review"]):
    """Batch-fetch ratings and latest posts for a list of reviews to avoid N+1."""
    if not reviews_list:
        return
    from journal.models.common import prefetch_latest_posts

    # Batch-fetch reviewer's own rating on the reviewed item
    pairs = {(r.owner_id, r.item_id) for r in reviews_list}
    ratings: dict[tuple[int, int], int | None] = {}
    if pairs:
        from django.db.models import Q

        q = Q()
        for owner_id, item_id in pairs:
            q |= Q(owner_id=owner_id, item_id=item_id)
        for rg in Rating.objects.filter(q):
            ratings[(rg.owner_id, rg.item_id)] = rg.grade

    prefetch_latest_posts(reviews_list)
    Takahe.prefetch_takahe_identities([r.owner for r in reviews_list if r.owner_id])
    for r in reviews_list:
        r.__dict__["rating_grade"] = ratings.get((r.owner_id, r.item_id))


def comments(request, item_path, item_uuid):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    if item.class_name == "tvseason":
        ids = [item.pk]
    else:
        ids = item.child_item_ids + [item.pk] + item.sibling_item_ids
    queryset = (
        Comment.objects.filter(item_id__in=ids)
        .order_by("-created_time")
        .select_related("owner")
        .prefetch_related("item")
    )
    queryset = queryset.filter(q_piece_visible_to_user(request.user))
    before_time = _cursor_datetime(request)
    if before_time:
        queryset = queryset.filter(created_time__lte=before_time)
    comments_list = list(queryset[: NUM_COMMENTS_ON_ITEM_PAGE + 1])
    _prefetch_comments(comments_list)
    return render(
        request,
        "_item_comments.html",
        {
            "item": item,
            "comments": comments_list,
        },
    )


def comments_by_episode(request, item_path, item_uuid):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    episode_uuid = request.GET.get("episode_uuid")
    if episode_uuid:
        episode = TVEpisode.get_by_url(episode_uuid)
        ids = [episode.pk] if episode else []
    else:
        ids = item.child_item_ids
    queryset = Comment.objects.filter(item_id__in=ids).order_by("-created_time")
    queryset = queryset.filter(q_piece_visible_to_user(request.user))
    before_time = _cursor_datetime(request)
    if before_time:
        queryset = queryset.filter(created_time__lte=before_time)
    return render(
        request,
        "_item_comments_by_episode.html",
        {
            "item": item,
            "episode_uuid": episode_uuid,
            "comments": queryset[: NUM_COMMENTS_ON_ITEM_PAGE + 1],
        },
    )


def reviews(request, item_path, item_uuid):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    ids = item.child_item_ids + [item.pk] + item.sibling_item_ids
    queryset = (
        Review.objects.filter(item_id__in=ids)
        .order_by("-created_time")
        .select_related("owner", "owner__user")
        .prefetch_related("item")
    )
    queryset = queryset.filter(q_piece_visible_to_user(request.user))
    before_time = _cursor_datetime(request)
    if before_time:
        queryset = queryset.filter(created_time__lte=before_time)
    reviews_list = list(queryset[: NUM_COMMENTS_ON_ITEM_PAGE + 1])
    _prefetch_reviews(reviews_list)
    return render(
        request,
        "_item_reviews.html",
        {
            "item": item,
            "reviews": reviews_list,
        },
    )


def similar(request, item_path, item_uuid):
    """HTMX partial: items similar to the given one.

    Returns an empty fragment if the surface is disabled (site or user pref)
    or there are no similar items. The block is hidden visually whenever the
    fragment is empty.
    """
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    items: list = []
    if can_show_reco(request.user, "similar_items"):
        items = similar_items(item, request.user, limit=10)
    if items:
        Item.prefetch_parent_items(items)
        Item.prefetch_edition_works(items)
        # Card partials only read url/site_name/site_label (derived from
        # id_type/id_value), so skip the large metadata/other_lookup_ids JSON
        # columns that made this prefetch a slow query.
        prefetch_related_objects(items, Item.external_resources_prefetch())
    return render(
        request,
        "_item_similar.html",
        {"item": item, "items": items},
    )


def notes(request, item_path, item_uuid):
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    ids = item.child_item_ids + [item.pk] + item.sibling_item_ids
    # attachment_records feeds Note.attachment_list in the template; without
    # the prefetch each card costs an extra query
    queryset = (
        Note.objects.filter(item_id__in=ids)
        .prefetch_related("attachment_records")
        .order_by("-created_time")
    )
    queryset = queryset.filter(q_piece_visible_to_user(request.user))
    from_note = request.GET.get("from", "")
    if from_note:
        note = get_object_or_404(Note, uid=get_uuid_or_404(from_note))
        queryset = queryset.filter(owner=note.owner)
        queryset = queryset.exclude(pk=note.pk)
    else:
        queryset = queryset.annotate(
            row_number=Window(
                expression=RowNumber(),
                partition_by=[F("owner_id")],
                order_by=F("created_time").desc(),
            ),
            rows=Window(
                expression=Count("owner_id"),
                partition_by=[F("owner_id")],
            ),
        ).filter(row_number=1)
    before_time = _cursor_datetime(request)
    if before_time:
        queryset = queryset.filter(created_time__lte=before_time)
    return render(
        request,
        "_item_notes.html",
        {
            "item": item,
            "from_note": from_note,
            "notes": queryset[: NUM_COMMENTS_ON_ITEM_PAGE + 1],
        },
    )


CHECKINS_OWN_LIMIT = 20
CHECKINS_OTHERS_LIMIT = 10


def checkins(request: HttpRequest, item_path: str, item_uuid: str) -> HttpResponse:
    """The viewer's own check-ins at a place, then recent visible ones."""
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    if not isinstance(item, Place):
        raise Http404
    base = (
        Checkin.objects.filter(item=item)
        .select_related("owner")
        .prefetch_related("attachment_records", "related_item")
        .order_by("-created_time")
    )
    user = request.user
    identity = user.identity if isinstance(user, User) else None
    own: list[Checkin] = []
    others = base.filter(
        q_piece_visible_to_user(user)  # pyrefly: ignore[bad-argument-type]
    )
    if identity:
        own = list(base.filter(owner=identity)[:CHECKINS_OWN_LIMIT])
        others = others.exclude(owner=identity)
    # the latest visit of each member, so one member cannot fill the list
    others = others.annotate(
        row_number=Window(
            expression=RowNumber(),
            partition_by=[F("owner_id")],
            order_by=F("created_time").desc(),
        )
    ).filter(row_number=1)
    other_list = list(others[:CHECKINS_OTHERS_LIMIT])
    pieces = own + other_list
    Takahe.prefetch_takahe_identities([c.owner for c in pieces])
    prefetch_latest_posts(pieces)
    if identity:
        Takahe.prefetch_interaction_flags(
            [c.latest_post for c in pieces if c.latest_post], identity.pk
        )
    return render(
        request,
        "_item_checkins.html",
        {"item": item, "own_checkins": own, "checkins": other_list},
    )


@cache_page(3600 * 24)
@require_http_methods(["GET", "HEAD"])
def wikipedia_pages(request, item_path, item_uuid, wikidata_id):
    """HTMX endpoint to display Wikipedia pages for a WikiData entity"""
    wikidata = get_object_or_404(
        ExternalResource, id_value=wikidata_id, id_type=IdType.WikiData
    )
    site = WikiData(id_value=wikidata.id_value)
    wiki_pages = sorted(
        site.get_wikipedia_pages(),
        key=lambda p: (
            p["lang"].split("-")[0] not in SiteConfig.system.preferred_languages
        ),
    )
    return render(
        request,
        "_wikipedia_pages.html",
        {
            "item": wikidata.item,
            "wikidata_url": wikidata.url,
            "wikipedia_pages": wiki_pages,
        },
    )


def _rotate(items: list, rot: int) -> list:
    """Shift a cached list so the first card changes every six minutes."""
    if not items:
        return items
    i = rot * len(items) // 10
    return items[i:] + items[:i]


def _group_original_episodes(episodes: list) -> list[dict]:
    """Group the cached verified-podcast episodes by show, newest first."""
    shows: dict[int, dict] = {}
    for episode in episodes:
        entry = shows.get(episode.program_id)
        if entry is None:
            entry = shows[episode.program_id] = {
                "program": episode.program,
                "episodes": [],
            }
        entry["episodes"].append(episode)
    return list(shows.values())


def _visible_category_values(request) -> set[str]:
    """Category values the viewer may see; the session cache holds plain strings."""
    return {getattr(c, "value", c) for c in visible_categories(request)}


def _in_visible_categories(items: list[Item], visible: set[str]) -> list[Item]:
    return [i for i in items if i.category.value in visible]


def _in_languages(items: list[Item], codes: list[str]) -> list[Item]:
    if not codes:
        return items
    wanted = set(codes)
    return [i for i in items if i.in_languages(wanted)]


def prepare_list_items(request, items: list[Item]) -> None:
    """Batch what _list_item.html reads, as search results do."""
    if not items:
        return
    Item.prefetch_parent_items(items)
    prefetch_related_objects(
        items,
        Item.external_resources_prefetch(),
        Item.credits_prefetch(),
    )
    Item.prefetch_latest_episodes(items)
    Rating.attach_to_items(items)
    if request.user.is_authenticated:
        Mark.attach_to_items(request.user.identity, items, request.user)


def _discover_sidebar_context(request) -> dict:
    """Members get the feed sidebar, guests the site intro and announcements."""
    if request.user.is_authenticated:
        return in_progress_context(request.user.identity)
    return {"all_announcements": Takahe.get_announcements()}


def _discover_list_page(
    request,
    items: Sequence | QuerySet,
    title: str,
    subtitle: str = "",
    to_items: Callable[..., list[Item]] = list,
    **extra,
):
    """One page of ``items`` as search-style rows, for the see-all links.

    ``to_items`` turns the page's slice into items, so a queryset of ids
    loads only the page it shows.
    """
    paginator = CustomPaginator(items, request)
    page_number = request.GET.get("page", default=1)
    page = paginator.get_page(page_number)
    page_items = to_items(page.object_list)
    prepare_list_items(request, page_items)
    return render(
        request,
        "discover_list.html",
        {
            "items": page_items,
            "pagination": PageLinksGenerator(
                page_number, paginator.num_pages, request.GET
            ),
            "total": paginator.count,
            "title": title,
            "subtitle": subtitle,
            **_discover_sidebar_context(request),
            **extra,
        },
    )


def _prepare_reco_cards(items: list[Item]) -> None:
    if not items:
        return
    Item.prefetch_parent_items(items)
    Item.prefetch_edition_works(items)
    # Discover cards skip the metadata JSON; ratings
    # and credits are batched so these cards match the cached shelves.
    prefetch_related_objects(
        items,
        Item.external_resources_prefetch(),
        Item.credits_prefetch(),
    )
    Rating.attach_to_items(items)
    attach_primary_credit_names(items)


#: template, its context, the items whose credit names it shows, and how
#: many entries it lists
DiscoverSection = tuple[str, dict, list[Item], int]


def _shelf_section(gallery: dict, rot: int, codes: list[str]) -> DiscoverSection:
    items = _rotate(_in_languages(cache.get(gallery["name"], []), codes), rot)
    return (
        "_discover_shelf.html",
        {"gallery": {**gallery, "items": items}},
        items,
        len(items),
    )


def _spotlight_section(
    template: str, rot: int, categories: set[str], codes: list[str]
) -> DiscoverSection:
    spotlight = _in_visible_categories(
        _rotate(_in_languages(cache.get("discover_spotlight", []), codes), rot),
        categories,
    )
    return template, {"spotlight": spotlight}, spotlight, len(spotlight)


def _originals_section(rot: int) -> DiscoverSection:
    # group before rotating, so every show keeps its newest episode in front
    # and the rotation only changes the order of the shows
    shows = _rotate(_group_original_episodes(cache.get("original_episodes", [])), rot)
    return "_discover_originals.html", {"original_shows": shows}, [], len(shows)


def _featured_collections(collection_ids: list[int]) -> list[Collection]:
    # cards read cover_previews, member_count and owner_name from the
    # instance; the job cached them so no members query runs per page view
    if not collection_ids:
        return []
    meta = cache.get("discover_collection_meta", {})
    by_id = {c.pk: c for c in Collection.objects.filter(pk__in=collection_ids)}
    collections: list[Collection] = []
    for cid in collection_ids:
        c = by_id.get(cid)
        if c is None:
            continue
        m = meta.get(cid, {})
        c.cover_previews = m.get("covers", [])
        c.member_count = m.get("count") or 0
        c.owner_name = m.get("owner", "")
        collections.append(c)
    return collections


def _collections_section(rot: int) -> DiscoverSection:
    featured_collections = _featured_collections(
        _rotate(list(cache.get("featured_collections", [])), rot)
    )
    return (
        "_discover_collections.html",
        {"featured_collections": featured_collections},
        [],
        len(featured_collections),
    )


def _tags_section() -> DiscoverSection:
    tags = cache.get("popular_tags", [])
    return "_discover_tags.html", {"popular_tags": tags}, [], len(tags)


def _discover_fragments(
    builders: dict[str, Callable[[], DiscoverSection]], key_prefix: str
) -> dict[str, dict]:
    """Rendered discover sections that every viewer can share.

    A section holds nothing about the viewer: it is rendered without the
    request, the comment link on episodes is switched on in the browser, and
    the page hides the categories a member hid. Only the sections missing
    from the cache are built, with their credit names localized in one query.
    Each fragment is ``{"html": ..., "n": number of entries}``.
    """
    keys = {name: f"{key_prefix}:{name}" for name in builders}
    found = cache.get_many(list(keys.values()))
    fragments: dict[str, dict] = {}
    missing: list[tuple[str, DiscoverSection]] = []
    for name, build in builders.items():
        fragment = found.get(keys[name])
        if fragment is None:
            missing.append((name, build()))
        else:
            fragments[name] = fragment
    if missing:
        attach_primary_credit_names(
            item for _name, section in missing for item in section[2]
        )
        rendered: dict[str, dict] = {}
        for name, (template, context, _items, count) in missing:
            fragment = {"html": render_to_string(template, context), "n": count}
            fragments[name] = rendered[keys[name]] = fragment
        # a fragment never outlives the rotation slot it was rendered for
        now = timezone.now()
        ttl = DISCOVER_SLOT_SECONDS - (now.minute % 6) * 60 - now.second
        cache.set_many(rendered, max(ttl, 1))
    for fragment in fragments.values():
        fragment["html"] = mark_safe(fragment["html"])
    return fragments


def discover(request):
    gallery_list = cache.get("public_gallery", [])
    if not SiteConfig.system.discover_show_verified_podcasts:
        gallery_list = [g for g in gallery_list if g["name"] != "original_episodes"]
    # categories the site hides stay off the page for anonymous visitors, and
    # the ones a member hid in preferences are hidden in the browser, like
    # they stay out of search
    visible = _visible_category_values(request)
    excluded = (
        set()
        if request.user.is_authenticated
        else set(SiteConfig.system.hidden_categories)
    )
    shown = {c.value for c in item_categories()} - excluded
    hidden_categories = sorted(shown - visible)
    gallery_list = [
        g
        for g in gallery_list
        if getattr(g.get("category"), "value", ItemCategory.Podcast.value) in shown
    ]

    codes = viewer_language_codes(request.user)
    # rotate every 6 minutes
    rot = timezone.now().minute // 6
    builders: dict[str, Callable[[], DiscoverSection]] = {
        "spotlight": partial(
            _spotlight_section, "_discover_spotlight.html", rot, shown, codes
        )
    }
    shelves: list[dict] = []
    # episode dates render in the member's detected timezone
    originals = f"originals:{timezone.get_current_timezone_name()}"
    for gallery in gallery_list:
        if gallery["name"] == "original_episodes":
            builders[originals] = partial(_originals_section, rot)
        else:
            shelves.append(gallery)
            builders[gallery["name"]] = partial(_shelf_section, gallery, rot, codes)
    builders["collections"] = partial(_collections_section, rot)
    if SiteConfig.system.discover_show_popular_tags:
        builders["tags"] = _tags_section

    load_personal_rows = False
    is_new_member = False
    if request.user.is_authenticated:
        layout = request.user.preference.discover_layout
        identity = request.user.identity
        announcements = []
        # the page loads the personal rows afterwards, so their queries and
        # cards do not hold up the shared sections
        load_personal_rows = bool(_personal_row_kinds(request.user))
        # a member with nothing on any shelf and nobody followed gets the
        # onboarding module in place of empty personal rows
        is_new_member = (
            not ShelfMember.objects.filter(owner=identity).exists()
            and not identity.following
        )
        if is_new_member:
            builders["onboarding"] = partial(
                _spotlight_section, "_discover_spotlight_cards.html", rot, shown, codes
            )
    else:
        identity = None
        layout = []
        announcements = Takahe.get_announcements()

    updated = cache.get("trends_updated")
    stamp = int(updated.timestamp()) if updated else 0
    frag = _discover_fragments(
        builders,
        f"discover_frag:{stamp}:{get_language()}:{rot}:{','.join(sorted(excluded))}"
        f":{','.join(sorted(codes))}",
    )
    for gallery in shelves:
        gallery.update(frag[gallery["name"]])
    if originals in frag:
        frag["originals"] = frag.pop(originals)

    # members always get a posts section (the public timeline when the site
    # has no curated list); anonymous visitors only the curated one
    show_posts = (
        SiteConfig.system.discover_show_popular_posts or request.user.is_authenticated
    )
    if request.user.is_authenticated:
        catalog_stats = []
        instance_stats = {}
    else:
        catalog_stats = [s for s in cache.get("catalog_stats") or [] if s.get("count")]
        instance_stats = cache.get("instance_info_stats") or {}

    return render(
        request,
        "discover.html",
        {
            "identity": identity,
            "all_announcements": announcements,
            "frag": frag,
            "shelves": shelves,
            "hidden_categories": hidden_categories,
            "load_personal_rows": load_personal_rows,
            "is_new_member": is_new_member,
            "show_posts": show_posts,
            "catalog_stats": catalog_stats,
            "instance_stats": instance_stats,
            "layout": layout,
            "updated": updated or timezone.now(),
        },
    )


def _personal_row_kinds(user) -> list[str]:
    """The personal discover rows a member gets: "for_you", "from_circles"."""
    pref = user.preference
    # before the split, one "recommendations" section sat in the layout
    # editor; a member who hid it keeps both personal rows hidden
    if any(
        e.get("id") == "recommendations" and not e.get("visibility", True)
        for e in pref.discover_layout
    ):
        return []
    return [k for k in ("for_you", "from_circles") if pref.show_recommendations(k)]


def discover_personal(request):
    """The personal rows of the discover page, which loads them after itself."""
    # not login_required: htmx would put the login page into the section of
    # a page whose session ran out; empty, the page hides the section
    if not request.user.is_authenticated:
        return HttpResponse()
    kinds = _personal_row_kinds(request.user)
    visible = _visible_category_values(request)
    for_you_items: list[Item] = []
    circles_items: list[Item] = []
    if "for_you" in kinds:
        for_you_items = _in_visible_categories(
            for_you(request.user, limit=RECO_ROW_SIZE, seeds=False), visible
        )
        if len(for_you_items) < MIN_RECO_ROW:
            for_you_items = []
    if "from_circles" in kinds:
        circles_items = _in_visible_categories(
            from_your_circles(request.user, limit=RECO_ROW_SIZE), visible
        )
        if len(circles_items) < MIN_RECO_ROW:
            circles_items = []
    _prepare_reco_cards(for_you_items + circles_items)
    return render(
        request,
        "_discover_personal.html",
        {"for_you_items": for_you_items, "circles_items": circles_items},
    )


def _trending_tabs(request, current: ItemCategory) -> list[dict]:
    """A chip per trending shelf the viewer may see, plus the current one.

    Categories hidden by the site or in the member's preferences stay out,
    as they do on the discover page.
    """
    visible = _visible_category_values(request)
    shelved = [
        g["category"]
        for g in cache.get("public_gallery", [])
        if g["name"] != "original_episodes"
    ]
    if current not in shelved:
        shelved.append(current)
    return [
        {
            "label": c.label,
            "url": reverse("catalog:discover_category", args=[c.value]),
            "active": c == current,
        }
        for c in shelved
        if c == current or c.value in visible
    ]


def _reco_tabs(kind: str) -> list[dict]:
    return [
        {
            "label": _("For you"),
            "url": reverse("catalog:discover_for_you"),
            "active": kind == "for_you",
        },
        {
            "label": _("From people you follow"),
            "url": reverse("catalog:discover_from_circles"),
            "active": kind == "from_circles",
        },
    ]


def discover_category(request, category: str):
    """Every item on one trending shelf, in the job's order."""
    try:
        cat = ItemCategory(category)
    except ValueError:
        raise Http404(_("Category not found")) from None
    return _discover_list_page(
        request,
        _in_languages(
            cache.get("trending_" + cat.value, []), viewer_language_codes(request.user)
        ),
        _("Trending in %(category)s") % {"category": cat.label},
        _("Most marked across the Fediverse recently. Refreshed every hour."),
        tabs=_trending_tabs(request, cat),
    )


@login_required
def discover_reco(request, kind: str):
    """Every item one of the personal discover rows draws from."""
    items = []
    if kind == "for_you":
        title, subtitle = _("For you"), _("Because of what is on your shelf.")
        if request.user.preference.show_recommendations(kind):
            items = for_you(request.user, limit=SiteConfig.system.reco_user_top_n)
    else:
        title = _("From people you follow")
        subtitle = _("Marked recently by people you follow.")
        if request.user.preference.show_recommendations(kind):
            items = from_your_circles(request.user, limit=CIRCLES_PAGE_SIZE)
    items = _in_visible_categories(items, _visible_category_values(request))
    return _discover_list_page(
        request, items, title, subtitle, reco_dismiss=True, tabs=_reco_tabs(kind)
    )


def discover_original_podcasts(request):
    """Paginated list of podcasts that have a verified creator.

    These are the shows behind the discover page's "original episodes"
    shelf; clicking the shelf heading lands here.
    """
    queryset = Podcast.verified_originals()
    paginator = CustomPaginator(queryset, request)
    page_number = request.GET.get("page", default=1)
    podcasts = paginator.get_page(page_number)
    pagination = PageLinksGenerator(page_number, paginator.num_pages, request.GET)
    podcast_items = list(podcasts.object_list)
    if podcast_items:
        prefetch_related_objects(
            podcast_items,
            Item.external_resources_prefetch(),
            Item.credits_prefetch(),
        )
        Item.prefetch_latest_episodes(podcast_items)
        Rating.attach_to_items(podcast_items)
        if request.user.is_authenticated:
            Mark.attach_to_items(request.user.identity, podcast_items, request.user)
    return render(
        request,
        "discover_original_podcasts.html",
        {
            "podcasts": podcasts,
            "pagination": pagination,
            "total": paginator.count,
            **_discover_sidebar_context(request),
        },
    )


def discover_collections(request):
    """Every collection on the discover shelf, in the job's order."""
    paginator = CustomPaginator(list(cache.get("featured_collections", [])), request)
    page_number = request.GET.get("page", default=1)
    page = paginator.get_page(page_number)
    return render(
        request,
        "discover_collections.html",
        {
            "featured_collections": _featured_collections(list(page.object_list)),
            "pagination": PageLinksGenerator(
                page_number, paginator.num_pages, request.GET
            ),
            "total": paginator.count,
            **_discover_sidebar_context(request),
        },
    )


def _hidden_from_guests(identity_ids: set[int]) -> set[int]:
    """Local members among ``identity_ids`` whose posts guests may not see."""
    if not identity_ids:
        return set()
    return set(
        APIdentity.objects.filter(pk__in=identity_ids, local=True)
        .filter(Q(anonymous_viewable=False) | Q(deleted__isnull=False))
        .values_list("pk", flat=True)
    )


@require_http_methods(["GET"])
def discover_popular_posts(request):
    """Posts for the discover page, for members and anonymous visitors alike.

    Anonymous visitors only get fully public posts, and the fragment is served
    with ``X-Robots-Tag: noindex`` (robots.txt disallows the path as well), so
    posts stay out of search engines while the page itself is indexed.
    """
    viewer = request.user.identity if request.user.is_authenticated else None
    if SiteConfig.system.discover_show_popular_posts:
        post_ids = cache.get("popular_posts", [])
        popular_posts = Takahe.get_posts(post_ids).order_by("-published")
    elif viewer:
        # no curated list on this site: fall back to the public timeline,
        # still capped per author so one person cannot fill it
        popular_posts = Takahe.get_public_posts(
            SiteConfig.system.discover_show_local_only
        )
    else:
        popular_posts = None
    posts = []
    hidden_authors: set[int] = set()
    if popular_posts is not None:
        popular_posts = Takahe.exclude_authors(
            popular_posts, SiteConfig.system.discover_exclude_posts_from
        )
        if viewer:
            popular_posts = popular_posts.not_blocked_by(viewer.takahe_identity)
        else:
            # same rule as a single post page: public posts only, and none
            # from local members who keep their profile behind a login; only
            # the authors of the curated posts are checked, as the whole list
            # of such members slows the posts query down
            hidden_authors = _hidden_from_guests(
                set(popular_posts.values_list("author_id", flat=True))
            )
            popular_posts = popular_posts.filter(visibility=0).exclude(
                author_id__in=hidden_authors
            )
        # a blocked (restricted) identity is only visible to itself
        popular_posts = (
            popular_posts.exclude(author__restriction=2)
            .prefetch_related("author__domain")
            .annotate(
                author_row=Window(
                    expression=RowNumber(),
                    partition_by="author_id",
                    order_by="-published",
                )
            )
            .filter(author_row__lte=POSTS_PER_AUTHOR_ON_DISCOVER)
        )
        posts = list(popular_posts[:POSTS_ON_DISCOVER])
        if viewer:
            Takahe.prefetch_interaction_flags(posts, viewer.pk)
        else:
            Takahe.prefetch_rsvp(posts, None)
            # a quoted post gets the same checks as the post itself; the
            # template falls back to the quote link when it is dropped
            hidden_authors |= _hidden_from_guests(
                {p.quoted_post_.author_id for p in posts if p.quoted_post_}
            )
            for post in posts:
                quoted = post.quoted_post_
                if quoted and (
                    quoted.visibility != 0
                    or quoted.state in ("deleted", "deleted_fanned_out")
                    or quoted.author_id in hidden_authors
                    or quoted.author.restriction == 2
                ):
                    post.__dict__["quoted_post_"] = None
        prefetch_pieces_for_posts(posts, viewer)
        # posts about a hidden category go too; a post without an item stays
        visible = _visible_category_values(request)
        posts = [
            p
            for p in posts
            if getattr(p, "item", None) is None or p.item.category.value in visible
        ]
    response = render(
        request,
        "_discover_popular_posts.html",
        {"popular_posts": posts},
    )
    response["X-Robots-Tag"] = "noindex"
    return response
