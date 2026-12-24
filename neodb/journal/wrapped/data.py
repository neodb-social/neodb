"""Data for the annual summary deck.

``build_payload`` reads one member's year at one visibility level (0 public, 1 followers only,
2 only the member) and returns the dict the deck script renders from. Only pieces at or below
that level go in, so a public page never carries a followers-only comment or a private day.
Every query is batched: the number of queries does not grow with the number of titles.
"""

import datetime
import logging
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.signing import b62_decode
from django.db import connection
from django.db.models import (
    Count,
    F,
    Min,
    Q,
    Window,
)
from django.db.models.functions import Lower, RowNumber
from django.urls import reverse

from catalog.models import (
    Album,
    Edition,
    Game,
    Item,
    ItemCredit,
    Movie,
    Performance,
    PerformanceProduction,
    Podcast,
    PodcastEpisode,
    TVEpisode,
    TVSeason,
    TVShow,
    VerifiedCreator,
    item_content_types,
    user_owned_claims_q,
)
from common.models import SiteConfig
from common.models.lang import normalize_language
from takahe.models import Identity as TakaheIdentity
from takahe.models import Post as TakahePost
from takahe.utils import Takahe
from users.models import APIdentity

from journal.models import (
    Collection,
    CollectionMember,
    Comment,
    Like,
    Mark,
    Note,
    PiecePost,
    Rating,
    Review,
    ShelfLogEntry,
    ShelfType,
    TagMember,
)

from .base import (
    BULK_DAY,
    CATEGORIES,
    CREDIT_ROLES,
    _card_item,
    _category_of,
    _credit_rows,
    _credits,
    _ctype_categories,
    _grades,
    _hidden_people,
    _items_by_id,
    _member,
    _members,
    _release_year,
    data_cut,
    item_ref,
    plain_excerpt,
    year_range,
)
from .words import WORDS_KINDS, _words_item, _words_model, words_text
from .aggregates import (
    KINDRED_MIN_SHARED,
    _median,
    _percentile,
    instance_stats,
    kindred_matches,
)

logger = logging.getLogger(__name__)


FRIENDS_MAX = 200


COLLECTIONS_MAX = 30


COLLECTION_ITEMS_MAX = 10


# the Early card shows a place only up to this one (deck.js checks the same 10)
FIRST_RANK_MAX = 10


# the Most reacted card: a deleted post does not count
GONE_POST_STATES = ("deleted", "deleted_fanned_out")


# the Most reacted card reads the texts of its ranking this many at a time
REACTED_BATCH = 50


# the For next year and What you brought here cards draw at most this many covers
SAVED_ITEMS = 8
BROUGHT_ITEMS = 8
# the Your own work card lists at most this many titles
OWN_WORK_ITEMS = 3
# the Your list card draws at most this many covers, and needs this many titles to draw
LIST_ITEMS = 8
LIST_ITEMS_MIN = 3


# What you brought here counts the types a member puts on a shelf: not an episode, a work or a person,
# which a fetch creates beside the title it was asked for
BROUGHT_MODELS = (
    Edition,
    Movie,
    TVShow,
    TVSeason,
    Album,
    Game,
    Podcast,
    Performance,
    PerformanceProduction,
)


# What you brought here also counts the titles a member improved by hand. The audit log names the member on
# every change a fetch they started makes, so a field edit counts only when no such action of theirs on that
# title came just before it: these keys mark a refetch, a match of a new source, a merge and the like
EDIT_MARKERS = [
    "!refetch",
    "!match",
    "!unmatch",
    "!merged",
    "!merged_from",
    "!unmerged",
    "!split",
    "!recast",
]
# fields the site sets itself, not an editor
EDIT_SYSTEM_FIELDS = ["work", "merged_to_item"]
EDIT_AFTER_MARKER = datetime.timedelta(minutes=15)
EDIT_BEFORE_MARKER = datetime.timedelta(minutes=1)


# Old friends: a creator needs titles first finished in this many different years, and the card data
# keeps this many creators
OLD_FRIEND_YEARS = 3
OLD_FRIENDS_MAX = 3
# the credit roles of a creator, as the People card sorts them: every role it knows but the actors
OLD_FRIEND_ROLES = [r for r, kind in CREDIT_ROLES.items() if kind != "actor"]


# Languages on screen: the sources name the Chinese varieties unevenly ("zh" for a Cantonese film, "cn",
# "粤语", "汉语普通话"), so the card counts them as one language, never as two by mistake
_ZH_CODES = {"zh", "cmn", "yue", "cn", "nan", "wuu", "hak"}
_ZH_WORDS = (
    "汉语",
    "漢語",
    "普通话",
    "普通話",
    "国语",
    "國語",
    "粤语",
    "粵語",
    "广州话",
    "廣州話",
    "闽南",
    "閩南",
    "沪语",
    "滬語",
    "潮汕",
    "客家",
    "方言",
)
# a film without speech, or a value that says only that the language is not known
_NO_LANGUAGE = {"x", "xx", "zxx", "und", "mul", "mis"}


def _first_ranks(owner: APIdentity, ids: list[int]) -> dict[int, int]:
    """The member's place among the members who marked each title, for titles where it is
    FIRST_RANK_MAX or better. The count of earlier marks stops at FIRST_RANK_MAX rows, so a popular
    title costs no more than an obscure one."""
    if not ids:
        return {}
    sql = """
        SELECT a.item_id, (
            SELECT count(*) FROM (
                SELECT 1 FROM journal_shelfmember b
                WHERE b.item_id = a.item_id AND b.created_time < a.created_time
                LIMIT %s
            ) earlier
        )
        FROM journal_shelfmember a
        WHERE a.owner_id = %s AND a.item_id = ANY(%s)
    """
    with connection.cursor() as cur:
        cur.execute(sql, [FIRST_RANK_MAX, owner.pk, ids])
        rows = cur.fetchall()
    return {i: n + 1 for i, n in rows if n < FIRST_RANK_MAX}


def _done_before(
    owner: APIdentity,
    ids: list[int],
    when: dict[int, datetime.datetime],
    tz: ZoneInfo,
) -> dict[int, tuple[int, str]]:
    """Titles of the year that were also finished earlier, on another day: the number of those earlier days
    and the first of them. Each finish leaves a COMPLETE entry in the shelf log; a progress update leaves
    one too, with the progress in it, and that is not a finish. The entries take the visibility of the
    member's current mark, as the title does."""
    days: dict[int, set[datetime.date]] = defaultdict(set)
    for item_id, ts in (
        ShelfLogEntry.objects.filter(
            owner=owner, item_id__in=ids, shelf_type=ShelfType.COMPLETE
        )
        .exclude(metadata__has_key="progress_value")
        .values_list("item_id", "timestamp")
    ):
        days[item_id].add(ts.astimezone(tz).date())
    out = {}
    for item_id, ds in days.items():
        done = when[item_id].astimezone(tz).date()
        earlier = sorted(d for d in ds if d < done)
        if earlier:
            out[item_id] = (len(earlier), earlier[0].isoformat())
    return out


def _started(
    owner: APIdentity,
    ids: list[int],
    when: dict[int, datetime.datetime],
    tz: ZoneInfo,
) -> dict[int, str]:
    """The day each title of the year was begun: its first PROGRESS entry in the shelf log before the
    finish. Many titles begun on one day are an import, as with finishes, and are left out: every title
    the member began that day counts, finished this year or not. The entries take the visibility of the
    member's current mark, as the title does."""
    first: dict[int, datetime.datetime] = {}
    for item_id, ts in ShelfLogEntry.objects.filter(
        owner=owner, item_id__in=ids, shelf_type=ShelfType.PROGRESS
    ).values_list("item_id", "timestamp"):
        if ts < when[item_id] and (item_id not in first or ts < first[item_id]):
            first[item_id] = ts
    if not first:
        return {}
    days = {i: ts.astimezone(tz).date() for i, ts in first.items()}
    begun: dict[datetime.date, set[int]] = defaultdict(set)
    margin = datetime.timedelta(days=1)
    for item_id, ts in ShelfLogEntry.objects.filter(
        owner=owner,
        shelf_type=ShelfType.PROGRESS,
        timestamp__gte=min(first.values()) - margin,
        timestamp__lte=max(first.values()) + margin,
    ).values_list("item_id", "timestamp"):
        begun[ts.astimezone(tz).date()].add(item_id)
    return {i: d.isoformat() for i, d in days.items() if len(begun[d]) <= BULK_DAY}


def _screen_language(item: Item) -> str | None:
    """The first language of a film or a series, as a base code, or None when it has none the card can
    name. Only films and series: a book's language is its edition's, a game lists every language it
    supports, and the other shelves carry none."""
    if str(item.category) not in ("movie", "tv"):
        return None
    langs = getattr(item, "language", None)
    if not isinstance(langs, list) or not langs:
        return None
    v = normalize_language(str(langs[0])) or ""
    code = v.split("-")[0]
    if code in _ZH_CODES or any(w in v for w in _ZH_WORDS):
        return "zh"
    if code in _NO_LANGUAGE or not re.fullmatch(r"[a-z]{2,3}", code):
        return None
    return code


def _size(item: Item) -> tuple[int | None, int | None]:
    """A title's pages (a book) and its running time in minutes (a film, or a season as its episodes times
    the length of one), where the catalog has them and they are plausible; the Shelves card sums them."""
    pages = minutes = None
    if isinstance(item, Edition):
        v = getattr(item, "pages", None)
        if isinstance(v, int) and 0 < v < 20000:
            pages = v
    elif isinstance(item, Movie):
        v = getattr(item, "length", None)
        if isinstance(v, int) and 0 < v <= 24 * 3600:
            minutes = round(v / 60)
    elif isinstance(item, TVSeason):
        n, v = item.episode_count, getattr(item, "single_episode_length", None)
        if n and isinstance(v, int) and 0 < v <= 6 * 3600 and n <= 1000:
            minutes = round(n * v / 60)
    return pages, minutes


def _mark_vis(owner: APIdentity, item_ids: set[int]) -> dict[int, int]:
    """Visibility of the member's current mark of each title; the shelf log has none of its own."""
    return dict(
        _members()
        .filter(owner=owner, item_id__in=item_ids)
        .values_list("item_id", "visibility")
    )


def _activity(
    owner: APIdentity,
    level: int,
    start: datetime.datetime,
    end: datetime.datetime,
    tz: ZoneInfo,
) -> list[dict[str, Any]]:
    """Days with progress, completions, drops, notes, episode comments and reviews, at this level.

    A shelf log entry takes the visibility of the member's current mark of that title; an entry
    whose title is no longer on a shelf counts as private.
    """
    log = list(
        ShelfLogEntry.objects.filter(
            owner=owner,
            timestamp__gte=start,
            timestamp__lt=end,
            shelf_type__in=[ShelfType.PROGRESS, ShelfType.COMPLETE, ShelfType.DROPPED],
        ).values_list("item_id", "shelf_type", "timestamp")
    )
    vis = _mark_vis(owner, {i for i, _, _ in log})
    out = []
    for item_id, st, ts in log:
        if vis.get(item_id, 2) <= level:
            out.append({"date": ts.astimezone(tz).date().isoformat(), "kind": str(st)})
    # notes, comments on episodes (a comment on a whole title is part of its mark) and reviews
    ep_types = [item_content_types()[TVEpisode], item_content_types()[PodcastEpisode]]
    for model, kind, extra in (
        (Note, "note", {}),
        (Comment, "comment", {"item__polymorphic_ctype_id__in": ep_types}),
        (Review, "review", {}),
    ):
        for ts in model.objects.filter(
            owner=owner,
            created_time__gte=start,
            created_time__lt=end,
            visibility__lte=level,
            **extra,
        ).values_list("created_time", flat=True):
            out.append({"date": ts.astimezone(tz).date().isoformat(), "kind": kind})
    out.sort(key=lambda a: a["date"])
    return out


def _earlier(
    owner: APIdentity, level: int, year: int, tz: ZoneInfo
) -> list[tuple[int, datetime.datetime, int]]:
    """Every title finished before the year at this level: its id, when, and its type."""
    return list(
        _members()
        .filter(
            owner=owner,
            parent__shelf_type=ShelfType.COMPLETE,
            visibility__lte=level,
            created_time__lt=datetime.datetime(year, 1, 1, tzinfo=tz),
        )
        .values_list("item_id", "created_time", "item__polymorphic_ctype_id")
    )


def _history(
    owner: APIdentity,
    level: int,
    year: int,
    tz: ZoneInfo,
    ctypes: dict[int, str],
    rows: list[tuple[int, datetime.datetime, int]],
    through: datetime.date,
) -> tuple[dict[str, Any] | None, dict[str, int], dict[str, int]]:
    """Per year and month: titles on ordinary days (m), on bulk days (b), by shelf (c), days with
    a finished title (d), and rated (r), five-star (f) and grade sum (g) by the completion date.
    Also last year's titles by shelf, in all and up to the day of ``through``, the last day the data takes in.
    ``rows``: the titles finished before the year, from ``_earlier``."""
    grades = _grades(owner, [r[0] for r in rows], level)
    per_day: dict[datetime.date, int] = defaultdict(int)
    local = []
    for item_id, ts, ct in rows:
        d = ts.astimezone(tz).date()
        per_day[d] += 1
        local.append((item_id, d, _category_of(ct, ctypes)))
    years: dict[int, dict[str, Any]] = {}
    last_year: dict[str, int] = defaultdict(int)
    last_year_to: dict[str, int] = defaultdict(int)
    # by month and day, so 29 February takes in all of last year's February
    cut = (through.month, through.day)
    seen_days: set[datetime.date] = set()

    def z() -> list[int]:
        return [0] * 12

    first = None
    for item_id, d, cat in local:
        first = d if first is None or d < first else first
        y = years.setdefault(
            d.year,
            {"m": z(), "b": z(), "c": {}, "d": z(), "r": z(), "f": z(), "g": z()},
        )
        mo = d.month - 1
        if d.year == year - 1 and cat:
            last_year[cat] += 1
            if (d.month, d.day) <= cut:
                last_year_to[cat] += 1
        # a bulk-import day counts toward nothing the cards compare, its ratings included
        if per_day[d] > BULK_DAY:
            y["b"][mo] += 1
            continue
        g = grades.get(item_id)
        if g:
            y["r"][mo] += 1
            y["g"][mo] += g
            if g == 10:
                y["f"][mo] += 1
        y["m"][mo] += 1
        if cat:
            y["c"].setdefault(cat, z())[mo] += 1
        if d not in seen_days:
            seen_days.add(d)
            y["d"][mo] += 1
    joined = owner.user.date_joined.astimezone(tz).date() if owner.user else None
    if first is None:
        return None, dict(last_year), dict(last_year_to)
    return (
        {
            "joined": (joined or first).isoformat(),
            "first": first.isoformat(),
            "years": {str(k): v for k, v in sorted(years.items())},
        },
        dict(last_year),
        dict(last_year_to),
    )


def _friends(
    owner: APIdentity,
    year: int,
    tz: ZoneInfo,
    my_items: dict[int, str],
    hidden: AbstractSet[int] = frozenset(),
) -> list[dict[str, Any]]:
    """Followed members with public completions this year: their totals and the shared titles.

    Only their public marks; titles that are not also in this member's year are counted but not
    sent. A followed member who hides their own pages from signed-out visitors is still listed:
    that setting covers their homepage and their own cards, not being named on someone else's.
    """
    start, end = year_range(year, tz)
    # the cap applies to members with completions, so followed accounts with none never take their places
    following = [f for f in owner.following if f not in hidden]
    if not following:
        return []
    people = dict(
        APIdentity.objects.filter(pk__in=following, deleted__isnull=True).values_list(
            "pk", "username"
        )
    )
    if not people:
        return []
    qs = _members().filter(
        owner_id__in=list(people),
        parent__shelf_type=ShelfType.COMPLETE,
        visibility=0,
        created_time__gte=start,
        created_time__lt=end,
    )
    totals = dict(
        qs.values("owner_id").annotate(n=Count("pk")).values_list("owner_id", "n")
    )
    shared: dict[int, list[dict[str, str]]] = defaultdict(list)
    for owner_id, item_id, ts in qs.filter(item_id__in=list(my_items)).values_list(
        "owner_id", "item_id", "created_time"
    ):
        shared[owner_id].append(
            {"u": my_items[item_id], "d": ts.astimezone(tz).date().isoformat()}
        )
    # names and handles from the takahe identities in one query, not one per member
    ids = sorted((pk for pk in people if totals.get(pk)), key=lambda pk: -totals[pk])[
        :FRIENDS_MAX
    ]
    names = {
        pk: (name or username, f"{username}@{domain}")
        for pk, name, username, domain in TakaheIdentity.objects.filter(
            pk__in=ids
        ).values_list("pk", "name", "username", "domain_id")
    }
    # "id" lets each page leave out the members its visitor must not see; the page never sends it
    return [
        {
            "id": pk,
            "handle": names[pk][1] if pk in names else people[pk],
            "name": names[pk][0] if pk in names else people[pk],
            "n": totals[pk],
            "items": shared.get(pk, []),
        }
        for pk in ids
    ]


def _collections(
    owner: APIdentity,
    level: int,
    viewer: Any,
    hidden: AbstractSet[int],
    refs: list[str] | None,
    picker: bool,
    store: bool = False,
) -> list[dict[str, Any]]:
    """Collections a saved card uses, however old, and for the owner's picker their latest own collections at
    this level and the latest they liked. Another member's collection is that member's own content, so it
    must pass the journal's rule for this visitor, as its own page would: public, its author not hidden
    from the visitor (``hidden``), and for a signed-out visitor an author who allows them. ``store``: for
    the deck's stored data, which serves every visitor, so the visitor's rules are left to each page and
    each collection keeps its id and author for that."""
    others = Collection.objects.filter(visibility=0).exclude(owner=owner)
    if hidden:
        others = others.exclude(owner_id__in=hidden)
    if not store and (not viewer or not viewer.is_authenticated):
        others = others.filter(owner__anonymous_viewable=True)
    own, liked = [], []
    if picker:
        own = list(
            Collection.objects.filter(owner=owner, visibility__lte=level)
            .order_by("-edited_time")
            .values_list("pk", flat=True)[:COLLECTIONS_MAX]
        )
        liked = list(
            Like.objects.filter(owner=owner, target__in=others)
            .order_by("-created_time")
            .values_list("target_id", flat=True)[:COLLECTIONS_MAX]
        )
    uids = []
    for r in refs or []:
        try:
            uids.append(uuid.UUID(int=b62_decode(r)))
        except ValueError, IndexError:  # IndexError: b62_decode("")
            continue
    if uids:
        own += [
            pk
            for pk in Collection.objects.filter(
                owner=owner, visibility__lte=level, uid__in=uids
            ).values_list("pk", flat=True)
            if pk not in own
        ]
        liked += [
            pk
            for pk in others.filter(uid__in=uids).values_list("pk", flat=True)
            if pk not in liked
        ]
    ids = own + [i for i in liked if i not in own]
    if not ids:
        return []
    # the rows are read again under the same rules, so a collection made private meanwhile is left out
    own_rows = Collection.objects.filter(owner=owner, visibility__lte=level, pk__in=own)
    liked_rows = others.filter(pk__in=[i for i in liked if i not in own])
    cols = {
        c.pk: c
        for rows in (own_rows, liked_rows)
        for c in rows.select_related("owner").annotate(total=Count("members"))
    }
    members = (
        CollectionMember.objects.filter(parent_id__in=ids)
        .annotate(
            rn=Window(
                RowNumber(),
                partition_by=[F("parent_id")],
                order_by=[F("position").asc(), F("pk").asc()],
            )
        )
        .filter(rn__lte=COLLECTION_ITEMS_MAX)
        .values_list("parent_id", "item_id")
    )
    rows = list(members)
    items = _items_by_id(list({r[1] for r in rows}))
    by_col: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for parent_id, item_id in rows:
        it = items.get(item_id)
        if it is None or it.is_deleted:
            continue
        by_col[parent_id].append(item_ref(it))
    out = []
    for pk in ids:
        c = cols.get(pk)
        if c is None:
            continue
        out.append(
            {
                "uuid": c.uuid,
                "title": c.title,
                "rel": "own" if pk in own else "liked",
                "owner": c.owner.full_handle,
                "total": getattr(c, "total", 0),
                "items": by_col.get(pk, []),
                **({"author_id": c.owner_id} if store else {}),
            }
        )
    return out


def _reviews(
    owner: APIdentity,
    level: int,
    start: datetime.datetime,
    end: datetime.datetime,
    tz: ZoneInfo,
) -> list[dict[str, Any]]:
    out = []
    rows = list(
        Review.objects.filter(
            owner=owner,
            created_time__gte=start,
            created_time__lt=end,
            visibility__lte=level,
        ).values_list("item_id", "title", "body", "created_time", "uid")
    )
    items = _items_by_id(list({r[0] for r in rows}))
    for item_id, title, body, ts, uid in rows:
        it = items.get(item_id)
        out.append(
            {
                "u": it.absolute_url if it else None,
                # the Most reacted card compares it with its own text
                "ref": str(uid),
                "title": title,
                "date": ts.astimezone(tz).date().isoformat(),
                "words": len((body or "").split()),
                "chars": len(body or ""),
                "excerpt": plain_excerpt(body),
            }
        )
    return out


def _reacted(
    owner: APIdentity,
    levels: Sequence[int],
    start: datetime.datetime,
    end: datetime.datetime,
    tz: ZoneInfo,
) -> dict[int, dict[str, Any] | None]:
    """For each level, the member's comment, note or review of the year whose post got the most likes and
    boosts there. The texts and their posts are read once for all the levels.

    A text counts with its latest post and the counts that post keeps; who reacted is never read. A deleted
    post does not count, and a text counts at a level only when both it and its post are visible there. On a
    tie the earlier text wins. None for a level where no text has a like or a boost. A note marked sensitive
    stays out, as the card would show it without its warning."""
    out: dict[int, dict[str, Any] | None] = dict.fromkeys(levels)
    pieces = [
        (kind, pk, ts, item_id, vis)
        for kind in WORDS_KINDS
        for pk, ts, item_id, vis in _words_model(kind)
        .objects.filter(
            owner=owner,
            created_time__gte=start,
            created_time__lt=end,
            visibility__lte=max(levels),
            **({"sensitive": False} if kind == "note" else {}),
        )
        .values_list("pk", "created_time", "item_id", "visibility")
    ]
    if not pieces:
        return out
    # a mark posted again later links its comment to each new post; its page shows the latest
    latest = dict(
        PiecePost.objects.filter(piece_id__in=[p[1] for p in pieces])
        .order_by("pk")
        .values_list("piece_id", "post_id")
    )
    posts = {
        pk: (Takahe.visibility_t2n(vis), s or {})
        for pk, vis, s in TakahePost.objects.filter(pk__in=set(latest.values()))
        .exclude(state__in=GONE_POST_STATES)
        .values_list("pk", "visibility", "stats")
    }
    ranked = []
    for kind, pk, ts, item_id, vis in pieces:
        post = posts.get(latest.get(pk, 0))
        if post is None:
            continue
        s = post[1]
        likes, boosts = int(s.get("likes") or 0), int(s.get("boosts") or 0)
        if likes + boosts:
            # the score, then the time and the id for ties; the narrower of the text and its post
            ranked.append(
                (
                    -likes - boosts,
                    ts,
                    pk,
                    max(vis, post[0]),
                    kind,
                    item_id,
                    likes,
                    boosts,
                )
            )
    # titles that are gone, or on no shelf the deck draws, leave the ranking before it is cut
    ctypes = _ctype_categories()
    live = {
        pk
        for pk, ct in Item.objects.filter(
            pk__in={r[5] for r in ranked}, is_deleted=False
        ).values_list("pk", "polymorphic_ctype_id")
        if _category_of(ct, ctypes)
    }
    ranked = sorted(r for r in ranked if r[5] in live)
    # texts are read a stretch of the ranking at a time, one query per kind
    texts: dict[int, Any] = {}

    def load(rows: list[tuple]) -> None:
        want: dict[str, list[int]] = defaultdict(list)
        for r in rows:
            if r[2] not in texts:
                want[r[4]].append(r[2])
        for kind, pks in want.items():
            texts.update(dict.fromkeys(pks))
            texts.update(
                {p.pk: p for p in _words_model(kind).objects.filter(pk__in=pks)}
            )

    # a text that wins at several levels is read once; the card draws no stars, so it is the same at each
    cards: dict[int, dict[str, Any] | None] = {}

    def card(row: tuple) -> dict[str, Any] | None:
        pk, kind, item_id, likes, boosts = row[2], row[4], row[5], row[6], row[7]
        if pk in cards:
            return cards[pk]
        cards[pk] = None
        piece = texts.get(pk)
        # the rules it was ranked by, checked on the row the text comes from, so a text made private or
        # sensitive meanwhile stays out
        if (
            piece is None
            or piece.visibility > row[3]
            or getattr(piece, "sensitive", False)
        ):
            return None
        words = words_text(kind, piece)
        # a text that is all spoiler has nothing left to quote
        if not words["text"]:
            return None
        it = _items_by_id([item_id]).get(item_id)
        if not it or it.is_deleted or str(it.category) not in CATEGORIES:
            return None
        post_id = latest[pk]
        cards[pk] = {
            "kind": kind,
            "ref": str(piece.uid),
            **words,
            "date": piece.created_time.astimezone(tz).date().isoformat(),
            "likes": likes,
            "boosts": boosts,
            "replies": int(posts[post_id][1].get("replies") or 0),
            "url": settings.SITE_INFO["site_url"].rstrip("/")
            + reverse("journal:post_view", args=(owner.handle, post_id)),
            "item": _words_item(it, None, _credits([it.pk])),
        }
        return cards[pk]

    for level in levels:
        # down the ranking until a text can be shown; the next stretch is read only when none of one can
        rows = [r for r in ranked if r[3] <= level]
        for i in range(0, len(rows), REACTED_BATCH):
            stretch = rows[i : i + REACTED_BATCH]
            load(stretch)
            out[level] = next(filter(None, (card(r) for r in stretch)), None)
            if out[level]:
                break
    return out


def _liked_list(
    owner: APIdentity,
    levels: Sequence[int],
    start: datetime.datetime,
    end: datetime.datetime,
) -> dict[int, dict[str, Any] | None]:
    """For each level, the collection the member made in the year whose post got the most likes and boosts
    there, with the first of its titles. The collections and their posts are read once for all the levels.

    As for Most reacted: a collection counts with its latest post and the counts that post keeps, who
    reacted is never read, a deleted post does not count, and a collection counts at a level only when both
    it and its post are visible there. Who features a collection on their profile is not read at all. A
    collection with fewer than LIST_ITEMS_MIN titles to draw (one built from a search has none) gives way
    to the next. None for a level where no collection has a like or a boost."""
    out: dict[int, dict[str, Any] | None] = dict.fromkeys(levels)
    made = list(
        Collection.objects.filter(
            owner=owner,
            created_time__gte=start,
            created_time__lt=end,
            visibility__lte=max(levels),
        ).values_list("pk", "created_time", "visibility")
    )
    if not made:
        return out
    latest = dict(
        PiecePost.objects.filter(piece_id__in=[c[0] for c in made])
        .order_by("pk")
        .values_list("piece_id", "post_id")
    )
    posts = {
        pk: (Takahe.visibility_t2n(vis), s or {})
        for pk, vis, s in TakahePost.objects.filter(pk__in=set(latest.values()))
        .exclude(state__in=GONE_POST_STATES)
        .values_list("pk", "visibility", "stats")
    }
    ranked = []
    for pk, ts, vis in made:
        post = posts.get(latest.get(pk, 0))
        if post is None:
            continue
        likes, boosts = int(post[1].get("likes") or 0), int(post[1].get("boosts") or 0)
        if likes + boosts:
            replies = int(post[1].get("replies") or 0)
            ranked.append(
                (-likes - boosts, ts, pk, max(vis, post[0]), likes, boosts, replies)
            )
    if not ranked:
        return out
    ranked.sort()
    pks = [r[2] for r in ranked]
    # the rows are read again under the same rule, so a collection made private meanwhile is left out
    cols = {
        c.pk: c
        for c in Collection.objects.filter(
            owner=owner, pk__in=pks, visibility__lte=max(levels)
        ).annotate(total=Count("members"))
    }
    rows = list(
        CollectionMember.objects.filter(parent_id__in=pks)
        .annotate(
            rn=Window(
                RowNumber(),
                partition_by=[F("parent_id")],
                order_by=[F("position").asc(), F("pk").asc()],
            )
        )
        .filter(rn__lte=LIST_ITEMS)
        .values_list("parent_id", "item_id")
    )
    items = _items_by_id(list({r[1] for r in rows}))
    covers: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for parent_id, item_id in rows:
        it = items.get(item_id)
        if it is not None and not it.is_deleted and str(it.category) in CATEGORIES:
            covers[parent_id].append(_card_item(it))
    for level in levels:
        for _score, _ts, pk, vis, likes, boosts, replies in ranked:
            c = cols.get(pk)
            if (
                c is None
                or max(vis, c.visibility) > level
                or len(covers[pk]) < LIST_ITEMS_MIN
            ):
                continue
            out[level] = {
                "title": c.title,
                "url": c.absolute_url,
                "total": getattr(c, "total", 0),
                "likes": likes,
                "boosts": boosts,
                "replies": replies,
                "items": covers[pk],
            }
            break
    return out


def _waiting(
    owner: APIdentity, level: int, end: datetime.datetime, tz: ZoneInfo
) -> dict[str, Any] | None:
    """The title that has waited longest on the wishlist."""
    first = (
        _members()
        .filter(
            owner=owner,
            parent__shelf_type=ShelfType.WISHLIST,
            visibility__lte=level,
            created_time__lt=end,
            item__is_deleted=False,
        )
        .order_by("created_time")
        .values_list("item_id", "created_time")
        .first()
    )
    it = Item.objects.filter(pk=first[0]).first() if first else None
    if it is None or first is None:
        return None
    upto = min(end, datetime.datetime.now(tz=tz))
    return {
        **_card_item(it),
        "days": (upto - first[1]).days,
        "since": first[1].astimezone(tz).date().isoformat(),
    }


def _saved(
    owner: APIdentity,
    level: int,
    start: datetime.datetime,
    end: datetime.datetime,
) -> dict[str, Any]:
    """Titles put on the wishlist in the year and still there: how many, and the latest of them."""
    ids = list(
        _members()
        .filter(
            owner=owner,
            parent__shelf_type=ShelfType.WISHLIST,
            visibility__lte=level,
            created_time__gte=start,
            created_time__lt=end,
            item__is_deleted=False,
        )
        .order_by("-created_time")
        .values_list("item_id", flat=True)
    )
    items = _items_by_id(ids[:SAVED_ITEMS])
    return {
        "n": len(ids),
        "items": [_card_item(items[i]) for i in ids[:SAVED_ITEMS] if i in items],
    }


def _catalog_acts(
    owner: APIdentity, start: datetime.datetime, end: datetime.datetime
) -> tuple[set[int], dict[int, datetime.datetime]]:
    """What the audit log names the member for in the year: the titles they added (by a link, by hand, or
    by an import, which runs under their name: those titles are on the site because of them too), and the
    titles they improved by hand, each with the time of its last such edit. A title added this year is
    not also improved; one the member added in an earlier year and edits now is. The same for every
    audience, so the stored deck reads it once."""
    if not owner.user_id:
        return set(), {}
    types = item_content_types()
    sql = """
        SELECT object_id, timestamp,
               CASE WHEN action = 0 THEN 'c' WHEN changes ?| %s THEN 'm' ELSE 'f' END
        FROM auditlog_logentry
        WHERE actor_id = %s AND action IN (0, 1) AND content_type_id = ANY(%s)
          AND timestamp >= %s AND timestamp < %s AND object_id IS NOT NULL
          AND (action = 0 OR changes ?| %s OR CASE WHEN jsonb_typeof(changes) = 'object' THEN EXISTS (
                SELECT 1 FROM jsonb_object_keys(changes) k
                WHERE left(k, 1) <> '!' AND k <> ALL(%s)) ELSE false END)
        ORDER BY object_id, timestamp
    """
    with connection.cursor() as cur:
        cur.execute(
            sql,
            [
                EDIT_MARKERS,
                owner.user_id,
                [types[m] for m in BROUGHT_MODELS if m in types],
                # a marker just before the year still explains an edit just inside it
                start - EDIT_AFTER_MARKER,
                end,
                EDIT_MARKERS,
                EDIT_SYSTEM_FIELDS,
            ],
        )
        rows = cur.fetchall()
    acts: dict[int, list[tuple[datetime.datetime, str]]] = defaultdict(list)
    for object_id, ts, kind in rows:
        acts[object_id].append((ts, kind))
    created = {
        object_id
        for object_id, entries in acts.items()
        if any(kind == "c" and ts >= start for ts, kind in entries)
    }
    improved: dict[int, datetime.datetime] = {}
    for object_id, entries in acts.items():
        if object_id in created:
            continue
        markers = [ts for ts, kind in entries if kind == "m"]
        by_hand = [
            ts
            for ts, kind in entries
            if kind == "f"
            and ts >= start
            and not any(
                m - EDIT_BEFORE_MARKER <= ts <= m + EDIT_AFTER_MARKER for m in markers
            )
        ]
        if by_hand:
            improved[object_id] = max(by_hand)
    return created, improved


def _brought(
    owner: APIdentity,
    level: int,
    created: set[int],
    improved: dict[int, datetime.datetime],
) -> dict[str, Any]:
    """Titles the member added to the catalog in the year (``created``) and keeps on a shelf at this
    level, with the marks other people gave them since, and the titles the member improved by hand
    (``improved``), the latest first. A title nobody is named for, or one the member added and never
    marked, does not count."""
    out: dict[str, Any] = {
        "n": 0,
        "others": 0,
        "items": [],
        "improved": 0,
        "improved_items": [],
    }
    if improved:
        alive = set(
            Item.objects.filter(
                pk__in=improved, is_deleted=False, merged_to_item__isnull=True
            ).values_list("pk", flat=True)
        )
        latest = sorted(alive, key=lambda i: improved[i], reverse=True)
        shown = _items_by_id(latest[:BROUGHT_ITEMS])
        out["improved"] = len(alive)
        out["improved_items"] = [
            _card_item(shown[i]) for i in latest[:BROUGHT_ITEMS] if i in shown
        ]
    if not created:
        return out
    kept = list(
        _members()
        .filter(owner=owner, item_id__in=created, visibility__lte=level)
        .values_list("item_id", flat=True)
    )
    live = [
        it
        for it in _items_by_id(kept).values()
        if not it.is_deleted
        and it.merged_to_item_id is None
        and str(it.category) in CATEGORIES
    ]
    # a show and its season from one fetch are one title: the season, which is what the member marked
    shows = {it.show_id for it in live if isinstance(it, TVSeason)}
    live = [it for it in live if it.pk not in shows]
    counts = Mark.get_mark_count_for_items(live)
    # the count holds the member's own mark
    others = {it.pk: max(0, counts.get(it.pk, 0) - 1) for it in live}
    live.sort(key=lambda it: (-others[it.pk], it.pk))
    out["n"] = len(live)
    out["others"] = sum(others.values())
    out["items"] = [
        {**_card_item(it), "marks": others[it.pk]} for it in live[:BROUGHT_ITEMS]
    ]
    return out


def _own_work(
    owner: APIdentity, start: datetime.datetime, end: datetime.datetime
) -> dict[str, Any]:
    """The titles the member is the verified creator of, as the profile lists them: how many people marked
    each, all time, and for a podcast the episodes it published in the year. A claim is the member's when
    its owner is their identity here or their linked Mastodon account. The same for every audience."""
    out: dict[str, Any] = {"n": 0, "marks": 0, "items": []}
    claims = VerifiedCreator.objects.filter(state=VerifiedCreator.State.VERIFIED)
    claims = (
        claims.filter(user_owned_claims_q(owner.user))
        if owner.user
        else claims.filter(owner=owner)
    )
    works = [
        it
        for it in _items_by_id(
            list(set(claims.values_list("item_id", flat=True)))
        ).values()
        if not it.is_deleted
        and it.merged_to_item_id is None
        and str(it.category) in CATEGORIES
    ]
    if not works:
        return out
    ids = [it.pk for it in works]
    counts = Mark.get_mark_count_for_items(works)
    # the count holds the member's own mark of their work, when they made one
    own = set(
        _members()
        .filter(owner=owner, item_id__in=ids)
        .values_list("item_id", flat=True)
    )
    # the count of a podcast or a season takes in the people who marked an episode, by the same rules
    marked = _members().filter(owner=owner).values("item_id")
    own |= set(
        PodcastEpisode.objects.filter(
            program_id__in=ids,
            pk__in=marked,
            is_deleted=False,
            merged_to_item__isnull=True,
        ).values_list("program_id", flat=True)
    )
    own |= set(
        TVEpisode.objects.filter(season_id__in=ids, pk__in=marked).values_list(
            "season_id", flat=True
        )
    )
    people = {i: max(0, counts.get(i, 0) - (1 if i in own else 0)) for i in ids}
    episodes = dict(
        PodcastEpisode.objects.filter(
            program_id__in=ids,
            pub_date__gte=start,
            pub_date__lt=end,
            is_deleted=False,
            merged_to_item__isnull=True,
        )
        .values("program_id")
        .annotate(n=Count("pk"))
        .values_list("program_id", "n")
    )
    works.sort(key=lambda it: (-people[it.pk], it.pk))
    return {
        "n": len(works),
        "marks": sum(people.values()),
        "items": [
            {
                **_card_item(it),
                "marks": people[it.pk],
                "episodes": episodes.get(it.pk, 0),
            }
            for it in works[:OWN_WORK_ITEMS]
        ],
    }


def _old_friends(
    owner: APIdentity,
    year: int,
    tz: ZoneInfo,
    ids: list[int],
    items: dict[int, Item],
    when: dict[int, datetime.datetime],
    credit_rows: list[ItemCredit],
    earlier: list[tuple[int, datetime.datetime, int]],
    again: dict[int, tuple[int, str]],
) -> list[dict[str, Any]]:
    """Creators of this year's titles the member has returned to over the years: those with a title new
    to the member this year and titles first finished in OLD_FRIEND_YEARS or more different years.

    A person is their People entry when a credit links to one, else the lower-case stored name; an
    earlier title matches by either, so a credit stored in another language (a Douban credit is in
    Chinese) still finds its person, and the card names them in the page language. Every season of a
    show is one work, so a show followed for years is one year, not many. A title counts in the year of its first finish: its
    shelf row holds only the latest one, so the shelf log gives the first (``again``, from
    ``_done_before``, for this year's titles). A bulk day is an import whose dates say nothing, in this
    year as in the earlier ones."""

    def work(it: Item) -> int:
        return it.show_id if isinstance(it, TVSeason) and it.show_id else it.pk

    days = {item_id: ts.astimezone(tz).date() for item_id, ts, _ in earlier}
    per_day = Counter(days.values())

    def bulk(day: datetime.date) -> bool:
        """Whether a first finish read from the shelf log falls on a bulk day: the title's shelf row has
        moved to its later finish, so the day counts one more than its rows."""
        return per_day[day] + 1 > BULK_DAY

    today = {i: when[i].astimezone(tz).date() for i in ids}
    per_today = Counter(today.values())
    # each credit's person: "p:<People id>" when linked, else "n:<lower-case name>"; the stored names of
    # the linked ones point to their People entry, so an unlinked credit of the same name is that person
    by_item: dict[int, list[ItemCredit]] = defaultdict(list)
    alias: dict[str, str] = {}
    for c in credit_rows:
        r = CREDIT_ROLES.get(c.role)
        if not r or r == "actor" or not c.display_name:
            continue
        by_item[c.item_id].append(c)
        if c.person_id:
            alias[c.name.lower()] = f"p:{c.person_id}"
    for cs in by_item.values():
        for c in cs:
            if not c.person_id:
                alias.setdefault(c.name.lower(), f"n:{c.name.lower()}")
    mine: dict[str, dict[str, Any]] = {}
    for i in ids:
        if per_today[today[i]] > BULK_DAY:
            continue
        first_done = (
            datetime.date.fromisoformat(again[i][1]) if i in again else today[i]
        )
        # first finished in an import: not new this year, and its year says nothing
        if first_done.year < year and bulk(first_done):
            continue
        for c in by_item.get(i, []):
            key = f"p:{c.person_id}" if c.person_id else alias[c.name.lower()]
            p = mine.setdefault(
                key,
                {
                    "name": c.display_name,
                    "role": CREDIT_ROLES[c.role],
                    "now": {},
                    "past": {},
                },
            )
            w = work(items[i])
            if first_done.year < year:
                # the earliest of a show's seasons, whichever comes first in this year's order
                p["past"][w] = min(p["past"].get(w, (first_done, i)), (first_done, i))
            else:
                p["now"].setdefault(w, i)
    if not mine:
        return []
    past = {i: d for i, d in days.items() if per_day[d] <= BULK_DAY}
    by_key: dict[str, set[int]] = defaultdict(set)
    people = [int(k[2:]) for k in mine if k.startswith("p:")]
    names = [n for n, k in alias.items() if k in mine]
    for item_id, person_id, name in (
        ItemCredit.objects.annotate(key=Lower("name"))
        .filter(item_id__in=list(past), role__in=OLD_FRIEND_ROLES)
        .filter(Q(person_id__in=people) | Q(key__in=names))
        .values_list("item_id", "person_id", "key")
    ):
        key = f"p:{person_id}" if f"p:{person_id}" in mine else alias.get(name)
        if key in mine:
            by_key[key].add(item_id)
    matched = {i for found in by_key.values() for i in found}
    # a title finished again later has the later date on its shelf row: the log keeps the first finish
    for item_id, ts in (
        ShelfLogEntry.objects.filter(
            owner=owner, item_id__in=matched, shelf_type=ShelfType.COMPLETE
        )
        .exclude(metadata__has_key="progress_value")
        .values_list("item_id", "timestamp")
    ):
        day = ts.astimezone(tz).date()
        if day < past[item_id] and not bulk(day):
            past[item_id] = day
    show_of = dict(TVSeason.objects.filter(pk__in=matched).values_list("pk", "show_id"))
    # (years, number of works, this year's title, the first finish of all: its day and its title)
    found: list[tuple[list[int], int, int, tuple[datetime.date, int], str]] = []
    for key, person in mine.items():
        # each earlier work at its first finish
        first: dict[int, tuple[datetime.date, int]] = dict(person["past"])
        for item_id in by_key.get(key, ()):
            w = show_of.get(item_id) or item_id
            if w not in first or (past[item_id], item_id) < first[w]:
                first[w] = (past[item_id], item_id)
        new = [i for w, i in person["now"].items() if w not in first]
        years = sorted({d.year for d, _ in first.values()} | {year})
        if new and len(years) >= OLD_FRIEND_YEARS:
            found.append(
                (years, len(first) + len(new), new[0], min(first.values()), key)
            )
    found.sort(key=lambda f: (-len(f[0]), -f[1], mine[f[4]]["name"].lower()))
    found = found[:OLD_FRIENDS_MAX]
    firsts = _items_by_id([f[3][1] for f in found])
    return [
        {
            "name": mine[key]["name"],
            "role": mine[key]["role"],
            "years": years,
            "works": works,
            "now": items[now].absolute_url,
            "first": {**_card_item(firsts[first_id]), "year": day.year}
            if first_id in firsts
            else None,
        }
        for years, works, now, (day, first_id), key in found
    ]


def _kindred(
    owner: APIdentity,
    year: int,
    matches: dict[int, list[list[float]]] | None,
    tz: ZoneInfo,
    my_items: dict[int, str],
    hidden: AbstractSet[int] = frozenset(),
) -> dict[str, Any] | None:
    """The kindred member for this deck: the best cached match the owner may be shown now, with the titles
    both finished this year in public. The batch skipped bulk days and used the site's time zone, so the
    shared titles are counted again here; a match now under the minimum gives way to the next.
    ``matches`` is the cached batch (None on a miss), read once by the caller so ``warming`` agrees."""
    candidates = [int(m[0]) for m in (matches or {}).get(owner.pk, [])]
    if not candidates or not my_items:
        return None
    # the whole following list
    skip = set(owner.following) | set(owner.ignoring) | set(hidden)
    candidates = [b for b in candidates if b not in skip]
    if not candidates:
        return None
    allowed = set(
        TakaheIdentity.objects.filter(pk__in=candidates, discoverable=True).values_list(
            "pk", flat=True
        )
    )
    excluded = SiteConfig.system.discover_exclude_posts_from
    if excluded and allowed:
        allowed -= Takahe.get_identity_ids_by_handles(excluded)
    people = {
        p.pk: p
        for p in APIdentity.objects.filter(pk__in=list(allowed), deleted__isnull=True)
    }
    start, end = year_range(year, tz)
    for b in candidates:
        person = people.get(b)
        if person is None:
            continue
        shared: dict[int, datetime.datetime] = {}
        for item_id, ts in (
            _members()
            .filter(
                owner_id=b,
                parent__shelf_type=ShelfType.COMPLETE,
                visibility=0,
                created_time__gte=start,
                created_time__lt=end,
                item_id__in=list(my_items),
            )
            .order_by("created_time")
            .values_list("item_id", "created_time")
        ):
            shared.setdefault(item_id, ts)
        if len(shared) < KINDRED_MIN_SHARED:
            continue
        return {
            "id": person.pk,
            "handle": person.full_handle,
            "name": person.display_name,
            "url": person.url,
            "n": len(shared),
            "items": [
                {"u": my_items[i], "d": ts.astimezone(tz).date().isoformat()}
                for i, ts in shared.items()
            ],
        }
    return None


def _year_titles(
    owner: APIdentity, level: int, start: datetime.datetime, end: datetime.datetime
) -> tuple[list[int], dict[int, Item], dict[int, datetime.datetime]]:
    """The titles finished in the year at this level, in order: their ids, the items, and when each was finished."""
    marks = list(
        _members()
        .filter(
            owner=owner,
            parent__shelf_type=ShelfType.COMPLETE,
            visibility__lte=level,
            created_time__gte=start,
            created_time__lt=end,
        )
        .order_by("created_time")
        .values_list("item_id", "created_time")
    )
    ids = [m[0] for m in marks]
    items = _items_by_id(ids)
    ids = [
        i
        for i in ids
        if i in items
        and not items[i].is_deleted
        and str(items[i].category) in CATEGORIES
    ]
    return ids, items, dict(marks)


def live_year(owner: APIdentity, year: int, level: int, tz: ZoneInfo) -> dict[str, Any]:
    """The year's finished titles and active days at this level, read at each view: the owner's year page
    (the counts and the month piles) stays current, while the cards show what the last update stored."""
    start, end = year_range(year, tz)
    through, complete = data_cut(year, tz, datetime.datetime.now(tz=tz))
    ids, items, when = _year_titles(owner, level, start, end)
    rating = _grades(owner, ids, level)
    return {
        "data_through": through.isoformat(),
        "year_complete": complete,
        "items": [
            {
                "uuid": items[i].uuid,
                "title": items[i].display_title,
                "category": str(items[i].category),
                "cover": items[i].display_cover_image_url,
                "url": items[i].absolute_url,
                "rating": rating.get(i),
                "date": when[i].astimezone(tz).date().isoformat(),
            }
            for i in ids
        ],
        "activity": _activity(owner, level, start, end, tz),
    }


def build_payload(
    owner: APIdentity,
    year: int,
    level: int,
    tz: ZoneInfo,
    include_friends: bool = True,
    include_kindred: bool = False,
    viewer: Any = None,
    collection_refs: list[str] | None = None,
    picker: bool = True,
    hidden: AbstractSet[int] | None = None,
    instance: tuple[Any, Any] | None = None,
    reacted: dict[int, dict[str, Any] | None] | None = None,
    catalog_acts: tuple[set[int], dict[int, datetime.datetime]] | None = None,
    own_work: dict[str, Any] | None = None,
    liked_list: dict[int, dict[str, Any] | None] | None = None,
    at: datetime.datetime | None = None,
) -> dict[str, Any]:
    """``hidden``: the members to leave out of the social cards; by default those ``viewer`` must not see.
    The stored data passes none, as it serves every visitor and each page applies its own visitor.
    ``instance``: the year's instance totals and kindred matches, when the caller already read them.
    ``reacted``: the Most reacted text of each level, when the caller already read them.
    ``catalog_acts``: the titles the member added to the catalog or improved in the year, when the caller already read them.
    ``own_work``: the titles the member is the verified creator of, when the caller already read them.
    ``liked_list``: the most liked collection of each level, when the caller already read them.
    ``at``: the time the data is said to reach, by default now."""
    start, end = year_range(year, tz)
    through, complete = data_cut(year, tz, at or datetime.datetime.now(tz=tz))
    ctypes = _ctype_categories()
    ids, items, when = _year_titles(owner, level, start, end)
    rating = _grades(owner, ids, level)
    # plain text with spoilers taken out, as the cards draw comments verbatim
    comment = {
        item_id: plain_excerpt(text, 2000)
        for item_id, text in Comment.objects.filter(
            owner=owner, item_id__in=ids, visibility__lte=level, standalone=False
        ).values_list("item_id", "text")
    }
    tags: dict[int, list[str]] = defaultdict(list)
    for item_id, title in TagMember.objects.filter(
        owner=owner,
        item_id__in=ids,
        visibility__lte=level,
        parent__visibility__lte=level,
    ).values_list("item_id", "parent__title"):
        tags[item_id].append(title)
    wished = dict(
        ShelfLogEntry.objects.filter(
            owner=owner, item_id__in=ids, shelf_type=ShelfType.WISHLIST
        )
        .values("item_id")
        .annotate(t=Min("timestamp"))
        .values_list("item_id", "t")
    )
    item_list = [items[i] for i in ids]
    info = Rating.get_info_for_items(item_list)
    counts = Mark.get_mark_count_for_items(item_list)
    credit_rows = _credit_rows(ids)
    credits = _credits(ids, credit_rows)
    ranks = _first_ranks(owner, ids)
    again = _done_before(owner, ids, when, tz)
    started = _started(owner, ids, when, tz)
    # the episodes each podcast of the year published in the year, for the Shelves card
    aired = dict(
        PodcastEpisode.objects.filter(
            program_id__in=[i for i in ids if isinstance(items[i], Podcast)],
            pub_date__gte=start,
            pub_date__lt=end,
            is_deleted=False,
            merged_to_item__isnull=True,
        )
        .values("program_id")
        .annotate(n=Count("pk"))
        .values_list("program_id", "n")
    )
    out_items = []
    paths: dict[int, str] = {}
    for n, i in enumerate(ids):
        it = items[i]
        ts = when[i].astimezone(tz)
        w = wished.get(i)
        pages, minutes = _size(it)
        paths[i] = it.url
        out_items.append(
            {
                "uuid": it.uuid,
                "title": it.display_title,
                "category": str(it.category),
                "cover": it.display_cover_image_url,
                "url": it.absolute_url,
                "rating": rating.get(i),
                "date": ts.date().isoformat(),
                "comment": comment.get(i),
                "site_rating": info.get(i, {}).get("average"),
                "dist": info.get(i, {}).get("distribution"),
                "raters": info.get(i, {}).get("count") or 0,
                "marks": counts.get(i, 0),
                "year": _release_year(it),
                "credits": credits.get(i, []),
                "wishlisted": w.astimezone(tz).date().isoformat()
                if w and w < when[i]
                else None,
                "first_rank": ranks.get(i),
                "tags": tags.get(i, []),
                # finished before, on other days: how many times, and the first of them
                "done_before": again[i][0] if i in again else 0,
                "first_done": again[i][1] if i in again else None,
                # the day of the first progress entry, for Long company
                "started": started.get(i),
                # the first language of a film or a series, for Languages on screen
                "lang": _screen_language(it),
                # what the Shelves card sums: pages, minutes, and a podcast's episodes of the year
                "pages": pages,
                "minutes": minutes,
                "episodes": aired.get(i, 0) if isinstance(it, Podcast) else None,
            }
        )
    earlier = _earlier(owner, level, year, tz)
    history, last_year, last_year_to = _history(
        owner, level, year, tz, ctypes, earlier, through
    )
    waiting = _waiting(owner, level, end, tz)
    stats, matches = instance or (instance_stats(year), None)
    if not include_kindred:
        matches = None
    elif instance is None:
        matches = kindred_matches(year)
    # other members appear on the cards only as this visitor may see them
    if hidden is None:
        hidden = _hidden_people(viewer)
    payload: dict[str, Any] = {
        "year": year,
        "member": _member(owner),
        "items": out_items,
        "activity": _activity(owner, level, start, end, tz),
        "history": history,
        "data_through": through.isoformat(),
        "year_complete": complete,
        "last_year": last_year or None,
        # while the year runs, Versus last year compares with last year up to the same day
        "last_year_to": last_year_to if last_year else None,
        "waiting": waiting,
        "saved": _saved(owner, level, start, end),
        "brought": _brought(
            owner, level, *(catalog_acts or _catalog_acts(owner, start, end))
        ),
        "own_work": _own_work(owner, start, end) if own_work is None else own_work,
        "liked_list": (
            _liked_list(owner, [level], start, end)
            if liked_list is None
            else liked_list
        ).get(level),
        "old_friends": _old_friends(
            owner, year, tz, ids, items, when, credit_rows, earlier, again
        ),
        "collections": _collections(
            owner, level, viewer, hidden, collection_refs, picker
        ),
        "reviews": _reviews(owner, level, start, end, tz),
        "reacted": (
            reacted if reacted is not None else _reacted(owner, [level], start, end, tz)
        ).get(level),
        "friends": _friends(owner, year, tz, paths, hidden) if include_friends else [],
        "kindred": _kindred(owner, year, matches, tz, paths, hidden)
        if include_kindred
        else None,
        "instance_top": stats["top"] if stats else None,
        "percentile": _percentile(stats["counts"][level], len(ids)) if stats else None,
        "median": _median(stats["counts"][level]) if stats else None,
        # a job's result is not cached yet: the cards that need it are missing for now, so the owner's
        # page must not save that list as the one visitors see
        "warming": stats is None or (include_kindred and matches is None),
    }
    return payload
