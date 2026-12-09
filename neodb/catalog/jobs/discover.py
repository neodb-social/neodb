import logging
import time
from datetime import timedelta
from functools import cached_property
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Exists, F, OuterRef, Q
from django.db.models.query import prefetch_related_objects
from django.utils import timezone

from catalog.models import *
from catalog.sites.fedi import FediverseInstance
from common.models import SITE_PREFERRED_LOCALES, BaseJob, JobManager, SiteConfig
from journal.models import (
    Article,
    Collection,
    Comment,
    Review,
    ShelfMember,
    TagManager,
    q_item_in_category,
)
from takahe.models import Identity
from takahe.utils import Post, Takahe

logger = logging.getLogger(__name__)

MAX_ITEMS_PER_PERIOD = 12
MAX_DAYS_FOR_PERIOD = 96
MIN_DAYS_FOR_PERIOD = 6
# the fast moving lists behind /api/v1/trends/links and, with fediverse posts
# mixed in, /api/v1/trends/statuses; the spotlight has its own
# window, which the site configures
DAYS_FOR_TRENDS = 3
SPOTLIGHT_PER_CATEGORY = 2
MAX_SPOTLIGHT = 12
COLLECTION_COVERS = 4
# /api/v1/trends/statuses with fediverse posts mixed in: Mastodon's score,
# (likes + boosts - 1)^2 halved every TRENDS_HALFLIFE_HOURS, over the
# interactions this site has seen
TRENDS_HALFLIFE_HOURS = 6
TRENDS_MIN_INTERACTIONS = 2
TRENDS_MAX_CANDIDATES = 1000
MAX_TRENDS_STATUSES = 40


@JobManager.register
class DiscoverGenerator(BaseJob):
    @classmethod
    def get_interval(cls) -> timedelta:
        return timedelta(minutes=SiteConfig.system.discover_update_interval)

    @property
    def min_marks(self) -> int:
        return SiteConfig.system.min_marks_for_discover

    @property
    def spotlight_days(self) -> int:
        return SiteConfig.system.discover_spotlight_days

    @cached_property
    def excluded_identities(self) -> set[int]:
        """Accounts on ``discover_exclude_posts_from``; their marks do not count."""
        return Takahe.get_identity_ids_by_handles(
            SiteConfig.system.discover_exclude_posts_from
        )

    def get_no_discover_identities(self) -> list:
        return list(
            set(
                Identity.objects.filter(discoverable=False).values_list("pk", flat=True)
            )
            | self.excluded_identities
        )

    def get_popular_posts(
        self,
        days: int = 30,
        min_interaction: int = 1,
        local_only: bool = False,
    ):
        since = timezone.now() - timedelta(days=days)
        domains = FediverseInstance.get_peers_for_search() + [settings.SITE_DOMAIN]
        qs = (
            Post.objects.exclude(state__in=["deleted", "deleted_fanned_out"])
            .filter(author__restriction=0)
            .exclude(author__discoverable=False)
            .filter(
                author__domain__in=domains,
                visibility__in=[0, 1, 4],
                published__gte=since,
            )
            .annotate(num_interactions=Count("interactions"))
            .filter(num_interactions__gte=min_interaction)
            .order_by("-num_interactions", "-published")
        )
        if local_only:
            qs = qs.filter(local=True)
        qs = Takahe.exclude_authors(qs, SiteConfig.system.discover_exclude_posts_from)
        if (
            SiteConfig.system.discover_filter_language
            and SiteConfig.system.preferred_languages
        ):
            q = None
            for lang in SiteConfig.system.preferred_languages:
                if q:
                    q = q | Q(language__istartswith=lang)
                else:
                    q = Q(language__istartswith=lang)
            if q:
                qs = qs.filter(q)
        return qs

    def _top_post_ids(self, qs, limit: int, max_per_author: int = 2) -> list:
        rows = qs.values_list("pk", "author_id")[: limit * 10]
        return self._cap_per_author(rows, limit, max_per_author)

    @staticmethod
    def _cap_per_author(rows, limit: int, max_per_author: int = 2) -> list:
        pks = []
        author_count: dict[int, int] = {}
        for pk, author_id in rows:
            if author_count.get(author_id, 0) >= max_per_author:
                continue
            pks.append(pk)
            author_count[author_id] = author_count.get(author_id, 0) + 1
            if len(pks) >= limit:
                break
        return pks

    def get_trending_fedi_posts(self):
        """Public posts from any server, eligible for trends as in Mastodon."""
        since = timezone.now() - timedelta(days=DAYS_FOR_TRENDS)
        qs = (
            Post.objects.exclude(state__in=["deleted", "deleted_fanned_out"])
            .filter(
                visibility=0,
                published__gte=since,
                in_reply_to__isnull=True,
                sensitive=False,
                author__restriction=0,
                author__discoverable=True,
            )
            .filter(Q(summary__isnull=True) | Q(summary=""))
            .exclude(author__domain__blocked=True)
        )
        return Takahe.exclude_authors(qs, SiteConfig.system.discover_exclude_posts_from)

    def get_trends_statuses(self, curated_ids) -> list[int]:
        """Rank curated and fediverse posts together by a decaying score."""
        num = Count(
            "interactions",
            filter=Q(
                interactions__type__in=["like", "boost"],
                interactions__state__in=["new", "fanned_out"],
            ),
        )
        fields = ("pk", "author_id", "published", "num")
        # keyed by pk: a post in both queries may have gained an interaction
        # between them
        rows = {
            row[0]: row
            for row in self.get_trending_fedi_posts()
            .annotate(num=num)
            .filter(num__gte=TRENDS_MIN_INTERACTIONS)
            .order_by("-num")
            .values_list(*fields)[:TRENDS_MAX_CANDIDATES]
        }
        if curated_ids:
            rows.update(
                (row[0], row)
                for row in Post.objects.filter(pk__in=curated_ids)
                .annotate(num=num)
                .values_list(*fields)
            )
        now = timezone.now()

        def score(row) -> tuple[float, Any]:
            _, _, published, n = row
            age = (now - published).total_seconds() / 3600
            return (
                max(n - 1, 0) ** 2 * 0.5 ** (age / TRENDS_HALFLIFE_HOURS),
                published,
            )

        ranked = sorted(rows.values(), key=score, reverse=True)
        return self._cap_per_author(
            [(pk, author_id) for pk, author_id, _, _ in ranked], MAX_TRENDS_STATUSES
        )

    def get_popular_marked_item_ids(self, category, days, exisiting_ids):
        qs = (
            ShelfMember.objects.filter(q_item_in_category(category))
            .filter(created_time__gt=timezone.now() - timedelta(days=days))
            .exclude(item_id__in=exisiting_ids)
        )
        if self.excluded_identities:
            qs = qs.exclude(owner_id__in=self.excluded_identities)
        if SiteConfig.system.discover_show_local_only:
            qs = qs.filter(local=True)
        if SiteConfig.system.discover_filter_language:
            q = None
            for loc in SITE_PREFERRED_LOCALES:
                if q:
                    q = q | Q(item__metadata__localized_title__contains=[{"lang": loc}])
                else:
                    q = Q(item__metadata__localized_title__contains=[{"lang": loc}])
            if q:
                qs = qs.filter(q)
        item_ids = [
            m["item_id"]
            for m in qs.values("item_id")
            .annotate(num=Count("item_id"))
            .filter(num__gte=self.min_marks)
            .order_by("-num")[:MAX_ITEMS_PER_PERIOD]
        ]
        return item_ids

    def get_popular_commented_podcast_ids(self, days, exisiting_ids):
        qs = Comment.objects.filter(q_item_in_category(ItemCategory.Podcast)).filter(
            created_time__gt=timezone.now() - timedelta(days=days)
        )
        if self.excluded_identities:
            qs = qs.exclude(owner_id__in=self.excluded_identities)
        if SiteConfig.system.discover_show_local_only:
            qs = qs.filter(local=True)
        return list(
            qs.annotate(p=F("item__podcastepisode__program"))
            .filter(p__isnull=False)
            .exclude(p__in=exisiting_ids)
            .values("p")
            .annotate(num=Count("p"))
            .filter(num__gte=self.min_marks)
            .order_by("-num")
            .values_list("p", flat=True)[:MAX_ITEMS_PER_PERIOD]
        )

    def get_top_marked_ids(self, category, days: int) -> list:
        """The few most marked items of a category in the last ``days``."""
        ids = self.get_popular_marked_item_ids(category, days, [])[:5]
        if category == ItemCategory.Podcast:
            ids += self.get_popular_commented_podcast_ids(days, ids)[:3]
        return ids

    def load_visible_items(self, item_ids) -> list[Item]:
        return [
            i
            for i in Item.objects.filter(pk__in=set(item_ids))
            if not i.is_deleted and not i.merged_to_item_id
        ]

    def cleanup_shows(self, items):
        seasons = [i for i in items if i.__class__ == TVSeason]
        for season in seasons:
            if season.show:
                items.remove(season)
                if season.show not in items:
                    items.append(season.show)
        return items

    def attach_recent_marks(self, items: list[Item], days: int) -> None:
        """Set ``recent_marks`` on each item: shelf marks in the last ``days``.

        One aggregate query per call; discover cards and the spotlight read
        the attribute from the cached items instead of counting per request.
        """
        if not items:
            return
        # marks land on seasons, and ``cleanup_shows`` puts the show on the
        # shelf instead, so a show counts its own marks plus its seasons'
        ids_by_item: dict[int, set[int]] = {i.pk: {i.pk} for i in items}
        show_ids = [i.pk for i in items if isinstance(i, TVShow)]
        if show_ids:
            for season_id, show_id in TVSeason.objects.filter(
                show_id__in=show_ids
            ).values_list("pk", "show_id"):
                ids_by_item[show_id].add(season_id)
        qs = ShelfMember.objects.filter(
            item_id__in=set().union(*ids_by_item.values()),
            created_time__gt=timezone.now() - timedelta(days=days),
        )
        if self.excluded_identities:
            qs = qs.exclude(owner_id__in=self.excluded_identities)
        if SiteConfig.system.discover_show_local_only:
            qs = qs.filter(local=True)
        counts = dict(
            qs.values_list("item_id")
            .annotate(n=Count("id"))
            .values_list("item_id", "n")
        )
        for i in items:
            i.recent_marks = sum(counts.get(pk, 0) for pk in ids_by_item[i.pk])

    def get_collection_meta(
        self, collection_ids: list[int]
    ) -> dict[int, dict[str, Any]]:
        """Cover URLs, size and owner name for each featured collection.

        Cached so the discover page renders a cover mosaic per collection
        without a members query per card.
        """
        collections = list(
            Collection.objects.filter(pk__in=collection_ids).select_related("owner")
        )
        Collection.attach_cover_previews(collections, COLLECTION_COVERS)
        return {
            c.pk: {
                "covers": c.cover_previews,
                "count": c.member_count,
                "owner": c.owner.display_name,
            }
            for c in collections
        }

    def get_original_episodes(
        self, max_items: int = 100, max_per_program: int = 10
    ) -> list:
        """Recent episodes of podcasts with a verified creator.

        Episodes are interleaved round-robin across podcasts so every podcast
        gets equal exposure: the newest episode of each podcast comes first,
        then the second newest of each, and so on. Within each round newer
        episodes are listed first. Capped at `max_per_program` per podcast and
        `max_items` overall.
        """
        # verified_originals() is the single source of truth for which shows
        # count as "originals": it is deduped and already drops shows whose
        # verified creator is a restricted identity.
        verified_item_ids = Podcast.verified_originals().values_list("pk", flat=True)
        base = PodcastEpisode.objects.filter(
            is_deleted=False,
            merged_to_item__isnull=True,
            program__is_deleted=False,
            program__merged_to_item__isnull=True,
        ).select_related("program")
        per_program = []
        for program_id in verified_item_ids:
            eps = list(
                base.filter(program_id=program_id).order_by("-pub_date")[
                    :max_per_program
                ]
            )
            if eps:
                per_program.append(eps)
        episodes = []
        for rank in range(max_per_program):
            row = [eps[rank] for eps in per_program if len(eps) > rank]
            row.sort(key=lambda e: e.pub_date, reverse=True)
            episodes.extend(row)
            if len(episodes) >= max_items:
                break
        episodes = episodes[:max_items]
        for e in episodes:
            e.rating
            e.rating_count
            e.rating_distribution
        prefetch_related_objects(episodes, Item.external_resources_prefetch())
        # Episode cards render ``item.program.host_names``; batch the per-program
        # credits join to avoid one catalog_itemcredit query per episode
        Item.prefetch_credits([e.program for e in episodes])
        return episodes

    def run(self):
        logger.info("Discover data update start.")
        local = SiteConfig.system.discover_show_local_only
        gallery_categories = [
            ItemCategory.Book,
            ItemCategory.Movie,
            ItemCategory.TV,
            ItemCategory.Game,
            ItemCategory.Music,
            ItemCategory.Podcast,
            ItemCategory.Performance,
            ItemCategory.Exhibition,
            ItemCategory.Place,
        ]
        gallery_list = []
        trends: list[dict[str, Any]] = []
        spotlight: list[Item] = []
        for category in gallery_categories:
            days = MAX_DAYS_FOR_PERIOD
            item_ids = []
            while days >= MIN_DAYS_FOR_PERIOD:
                ids = self.get_popular_marked_item_ids(category, days, item_ids)
                logger.info(f"Most marked {category} in last {days} days: {len(ids)}")
                item_ids = ids + item_ids
                days //= 2
            if category == ItemCategory.Podcast:
                days = MAX_DAYS_FOR_PERIOD // 4
                extra_ids = self.get_popular_commented_podcast_ids(days, item_ids)
                logger.info(
                    f"Most commented podcast in last {days} days: {len(extra_ids)}"
                )
                item_ids = extra_ids + item_ids
            items = [Item.objects.get(pk=i) for i in item_ids]
            items = [i for i in items if not i.is_deleted and not i.merged_to_item_id]
            if category == ItemCategory.TV:
                items = self.cleanup_shows(items)
            key = "trending_" + category.value
            gallery_list.append(
                {
                    "name": key,
                    "category": category,
                }
            )
            for i in items:
                i.rating
                i.rating_count
                i.rating_distribution
            # Cache credits + slim external_resources so the trending API skips
            # the per-item credits join and metadata.
            prefetch_related_objects(
                items,
                Item.external_resources_prefetch(),
                Item.credits_prefetch(),
            )
            editions = [i for i in items if isinstance(i, Edition)]
            if editions:
                prefetch_related_objects(editions, "works")
            self.attach_recent_marks(items, self.spotlight_days)
            cache.set(key, items, timeout=None)

            # the spotlight picks and ranks over the window the site sets, so
            # the number on a card is the one that put the item there
            candidates = self.load_visible_items(
                self.get_top_marked_ids(category, self.spotlight_days)
            )
            self.attach_recent_marks(candidates, self.spotlight_days)
            candidates.sort(key=lambda x: x.recent_marks or 0, reverse=True)
            spotlight.extend(candidates[:SPOTLIGHT_PER_CATEGORY])

            # trends keep their own short window, so trending links turn over
            # from day to day whatever the spotlight is set to
            trending = self.load_visible_items(
                self.get_top_marked_ids(category, DAYS_FOR_TRENDS)
            )
            self.attach_recent_marks(trending, DAYS_FOR_TRENDS)
            for i in trending:
                cnt = i.recent_marks or 0
                trends.append(
                    {
                        "title": i.display_title,
                        "description": i.display_description,
                        "url": i.absolute_url,
                        "image": i.cover_image_url or "",
                        "provider_name": str(i.category.label),
                        "history": [
                            {
                                "day": str(
                                    int(time.time() / 86400 - DAYS_FOR_TRENDS) * 86400
                                ),
                                "accounts": str(cnt),
                                "uses": str(cnt),
                            }
                        ],
                    }
                )

        original_episodes = self.get_original_episodes()
        cache.set("original_episodes", original_episodes, timeout=None)
        if original_episodes:
            # show right after the recommendations shelf (first in the gallery loop)
            gallery_list.insert(
                0, {"name": "original_episodes", "category": ItemCategory.Podcast}
            )

        trends.sort(key=lambda x: int(x["history"][0]["accounts"]), reverse=True)

        # The spotlight strip: the items marked most in the configured window,
        # a couple per category, with ratings and credits cached like the
        # shelves.
        spotlight.sort(key=lambda x: x.recent_marks or 0, reverse=True)
        spotlight = spotlight[:MAX_SPOTLIGHT]
        for i in spotlight:
            i.rating
            i.rating_count
            i.rating_distribution
        prefetch_related_objects(
            spotlight,
            Item.external_resources_prefetch(),
            Item.credits_prefetch(),
        )
        Item.prefetch_edition_works(spotlight)
        cache.set("discover_spotlight", spotlight, timeout=None)

        excluding_identities = self.get_no_discover_identities()
        collections = (
            Collection.objects.filter(visibility=0)
            .exclude(owner_id__in=excluding_identities)
            .annotate(num=Count("interactions"))
            .filter(num__gte=self.min_marks)
            .order_by("-edited_time")
        )
        if local:
            collections = collections.filter(local=True)
        collection_ids = list(collections.values_list("pk", flat=True)[:40])

        tags = TagManager.popular_tags(days=14, local_only=local)[:40]

        if SiteConfig.system.discover_show_popular_posts:
            reviews = (
                Review.objects.filter(visibility=0)
                .exclude(owner_id__in=excluding_identities)
                .order_by("-created_time")
            )
            articles = (
                Article.objects.filter(visibility=0)
                .exclude(owner_id__in=excluding_identities)
                .order_by("-created_time")
            )
            if local:
                reviews = reviews.filter(local=True)
                articles = articles.filter(local=True)
            post_ids = (
                set(
                    self._top_post_ids(
                        self.get_popular_posts(28, self.min_marks, local), 5
                    )
                )
                | set(
                    self._top_post_ids(
                        self.get_popular_posts(14, self.min_marks, local), 5
                    )
                )
                | set(
                    self._top_post_ids(
                        self.get_popular_posts(7, self.min_marks, local), 10
                    )
                )
                | set(self._top_post_ids(self.get_popular_posts(1, 0, local), 3))
                | set(reviews.values_list("posts", flat=True)[:5])
                | set(articles.values_list("posts", flat=True)[:5])
            )
            # ``posts`` is a M2M, so values_list() yields None for any piece
            # without an associated post; drop it before querying or caching.
            post_ids.discard(None)
            # An article must not trend if its author has no items on a shelf,
            # regardless of which path above surfaced its post.
            if post_ids:
                post_ids -= set(
                    Article.objects.filter(posts__in=post_ids)
                    .filter(
                        ~Exists(
                            ShelfMember.objects.filter(owner_id=OuterRef("owner_id"))
                        )
                    )
                    .values_list("posts", flat=True)
                )
            # reviews and articles above are picked without the post query
            if post_ids and SiteConfig.system.discover_exclude_posts_from:
                post_ids = set(
                    Takahe.exclude_authors(
                        Post.objects.filter(pk__in=post_ids),
                        SiteConfig.system.discover_exclude_posts_from,
                    ).values_list("pk", flat=True)
                )
        else:
            post_ids = []
        if SiteConfig.system.trend_include_fedi_posts:
            trends_statuses = self.get_trends_statuses(post_ids)
        else:
            trends_statuses = list(
                Post.objects.filter(pk__in=post_ids)
                .order_by("-published")
                .values_list("pk", flat=True)
            )
        cache.set("public_gallery", gallery_list, timeout=None)
        cache.set("trends_links", trends, timeout=None)
        cache.set("featured_collections", collection_ids, timeout=None)
        cache.set(
            "discover_collection_meta",
            self.get_collection_meta(collection_ids),
            timeout=None,
        )
        cache.set("popular_tags", list(tags), timeout=None)
        cache.set("popular_posts", list(post_ids), timeout=None)
        cache.set("trends_statuses", trends_statuses, timeout=None)
        cache.set("trends_updated", timezone.now(), timeout=None)
        logger.info(
            f"Discover data updated, excluded: {len(excluding_identities)}, trends: {len(trends)}, spotlight: {len(spotlight)}, collections: {len(collection_ids)}, tags: {len(tags)}, posts: {len(post_ids)}, trends statuses: {len(trends_statuses)}."
        )
