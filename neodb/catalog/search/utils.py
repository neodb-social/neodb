import hashlib

import django_rq
import logging
from auditlog.context import set_actor
from django.conf import settings
from django.core.cache import cache
from django.db.models import prefetch_related_objects
from rq import get_current_job
from rq.job import Job

from catalog.common import (
    RESPONSE_CENSORSHIP,
    DownloadError,
    SiteManager,
)
from common.models import SiteConfig
from common.sentry import count as sentry_count
from common.sentry import url_domain
from takahe.search import search_by_ap_url
from users.models import User

from ..models import Edition, Item, TVSeason
from .index import CatalogIndex, CatalogQueryParser

logger = logging.getLogger(__name__)


def guest_page_limit(user) -> int:
    """Last result page an anonymous visitor may open, 0 when uncapped.

    Deep pagination is expensive to serve, so crawlers are held to the
    configured page while signed-in users keep the full result set.
    """
    if user.is_authenticated:
        return 0
    return SiteConfig.system.guest_search_max_pages


def query_index(
    keywords,
    categories=None,
    page=1,
    prepare_external=True,
    exclude_categories=None,
    per_page: int = 0,
):
    if (
        page < 1
        or page > 99
        or (isinstance(keywords, str) and len(keywords) < 2)
        or len(keywords) > 100
    ):
        return [], 0, 0, {}, keywords, None
    args = {}
    if categories:
        args["filter_categories"] = categories
    if exclude_categories:
        args["exclude_categories"] = exclude_categories
    if per_page:
        args["page_size"] = per_page
    q = CatalogQueryParser(keywords, page, **args)
    if not q:
        return [], 0, 0, {}, keywords, None
    index = CatalogIndex.instance()
    r = index.search(q)
    keys = {}
    items = []
    urls = []
    search_items = r.items
    # Result cards only read url/site_name/site_label, so skip the large
    # metadata/other_lookup_ids JSON columns that made this a slow query
    prefetch_related_objects(search_items, Item.external_resources_prefetch())
    editions = [item for item in search_items if isinstance(item, Edition)]
    if editions:
        prefetch_related_objects(editions, "works")
    # hide duplicated items by work_id/isbn/imdb
    for i in search_items:
        key = getattr(i, "isbn", getattr(i, "imdb_code", getattr(i, "barcode", None)))
        my_key = {key: i} if key else {}
        if isinstance(i, Edition):
            # Iterate the prefetched cache rather than .first(), which would
            # ignore it and emit a per-edition `ORDER BY pk LIMIT 1` query.
            works = list(i.works.all())
            if works:
                my_key[works[0].pk] = i
        if my_key:
            dup_by = None
            for k in my_key:
                if k in keys:
                    dup_by = keys[k]
                    break
            if dup_by:
                for k in my_key:
                    keys[k] = dup_by
                setattr(dup_by, "dupe_to", getattr(dup_by, "dupe_to", []) + [i])
            else:
                keys.update(my_key)
                items.append(i)
        else:
            items.append(i)
        for res in i.external_resources.all():
            urls.append(res.url)
    # hide show if its season exists. Match via show_id so we never fire a
    # per-season FK lookup on TVShow.
    items_by_pk = {}
    seasons = []
    for i in items:
        items_by_pk[i.pk] = i
        if i.__class__ == TVSeason:
            seasons.append(i)
    shows_attached: set[int] = set()
    for season in seasons:
        show = items_by_pk.get(season.show_id)
        if show is not None and show.pk not in shows_attached:
            setattr(season, "dupe_to", getattr(season, "dupe_to", []) + [show])
            shows_attached.add(show.pk)
    if shows_attached:
        items = [i for i in items if i.pk not in shows_attached]

    if prepare_external:
        # store site url to avoid dups in external search
        cache_key = f"search_{','.join(categories or [])}_{keywords}"
        urls = list(set(cache.get(cache_key, []) + urls))
        cache.set(cache_key, urls, timeout=300)

    return items, r.pages, r.total, r.facet_by_category, q.q, r.error


# Hold a url briefly when its fetch is enqueued, then extend to the long TTL
# once the fetch actually lands. A fetch that fails is therefore retryable in
# minutes rather than hours.
FETCH_URL_LOCK_TTL = 300
FETCH_URL_LOCK_TTL_DONE = 7200


def get_actor_fetch_lock(user):
    """Claim the per-actor fetch slot.

    An authenticated user gets a key of their own; every anonymous caller
    shares one key, so unauthenticated traffic cannot outpace signed-in
    traffic in aggregate. Every path that makes NeoDB issue an outbound
    request on a user's behalf goes through here.
    """
    if user and user.is_authenticated:
        _fetch_lock_key = f"_fetch_lock:{user.id}"
        _fetch_lock_ttl = 1 if settings.DEBUG else 3
    else:
        _fetch_lock_key = "_fetch_lock"
        _fetch_lock_ttl = 1 if settings.DEBUG else 15
    if cache.get(_fetch_lock_key):
        return False
    cache.set(_fetch_lock_key, 1, timeout=_fetch_lock_ttl)
    return True


def get_fetch_lock(user, url):
    if not get_actor_fetch_lock(user):
        return False
    # do not fetch the same url twice while one is in flight; a successful
    # fetch extends this via mark_fetch_completed()
    _fetch_lock_key = f"_fetch_lock:{url}"
    _fetch_lock_ttl = 1 if settings.DEBUG else FETCH_URL_LOCK_TTL
    if cache.get(_fetch_lock_key):
        return False
    cache.set(_fetch_lock_key, 1, timeout=_fetch_lock_ttl)
    return True


def mark_fetch_completed(url):
    """Hold the url lock for the long TTL now that the fetch has landed, so
    the same url is not fetched again for hours."""
    cache.set(
        f"_fetch_lock:{url}",
        1,
        timeout=1 if settings.DEBUG else FETCH_URL_LOCK_TTL_DONE,
    )


def release_fetch_lock(url: str) -> None:
    """Let the url be fetched again after a fetch that failed."""
    cache.delete(f"_fetch_lock:{url}")


def fetch_job_id(url: str) -> str:
    """The id of the queued fetch job for this url, so a caller can follow its state."""
    return "fetch_" + hashlib.md5(url.encode()).hexdigest()


def fetch_job(url: str) -> Job | None:
    """The queued, running or recently finished fetch job for this url, if rq still has it."""
    try:
        return Job.fetch(
            id=fetch_job_id(url), connection=django_rq.get_connection("fetch")
        )
    except Exception:
        return None


def enqueue_fetch(url, is_refetch, user=None):
    # SSRF gate. ``_fetch_task`` will eventually issue HTTP to ``url`` via
    # ``SiteManager``; reject malformed, non-HTTP(S), and private/loopback
    # destinations here so they cannot be queued by inbound AP payloads,
    # URL paste, or any other entry point.
    from common.validators import is_valid_url

    if not is_valid_url(url):
        logger.warning(f"enqueue_fetch: refusing unsafe URL {url!r}")
        return None
    job_id = fetch_job_id(url)
    job = fetch_job(url)
    try:
        in_progress = bool(job) and job.get_status() in ["queued", "started"]
    except Exception:
        in_progress = False
    if not in_progress:
        u = user.pk if user and user.is_authenticated else None
        django_rq.get_queue("fetch").enqueue(
            _fetch_task, url, is_refetch, u, job_id=job_id
        )
    return job_id


def _record_fetch_failure(url: str) -> None:
    sentry_count(
        "catalog.fetch.failure",
        attributes={"domain": url_domain(url)},
    )


def _mark_fetch_failed() -> None:
    """Note on the running job that a site was found but reading it failed (a timeout, say), so a caller
    may try again; the job still returns "-", which is all that older callers read."""
    job = get_current_job()
    if job:
        job.meta["fetch_failed"] = True
        job.save_meta()


def record_search_failure(site: str, reason: str) -> None:
    sentry_count(
        "catalog.search.failure",
        attributes={"site": site, "reason": reason},
    )


def _fetch_task(url: str, is_refetch: bool, user_pk: int | None):
    user = User.objects.get(pk=user_pk) if user_pk else None
    with set_actor(user):
        try:
            site = SiteManager.get_site_by_url(url)
            if not site:
                fetcher = user.identity if user and user.is_authenticated else None
                item_url = search_by_ap_url(url, fetcher)
                if item_url:
                    logger.info(f"fetched {url} {item_url}")
                    if not is_refetch:
                        mark_fetch_completed(url)
                    return item_url
                logger.warning(f"Site not found for {url}")
                _record_fetch_failure(url)
                return "-"
            res = site.get_resource_ready(ignore_existing_content=is_refetch)
            item = res.item if res else None
            if item:
                logger.info(f"fetched {url} {item.url} {item}")
                # A refetch deliberately does not extend the lock: an editor
                # correcting bad metadata should not be locked out for hours.
                if not is_refetch:
                    mark_fetch_completed(url)
                return item.url
            else:
                logger.error(f"fetch {url} failed")
                _record_fetch_failure(url)
                _mark_fetch_failed()
        except DownloadError as e:
            # Expected external failure -> warn, not a Sentry error. Censored
            # responses are already skipped.
            if e.response_type != RESPONSE_CENSORSHIP:
                logger.warning(f"fetch {url} error", extra={"exception": e})
            _record_fetch_failure(url)
            _mark_fetch_failed()
        except Exception as e:
            logger.error(f"parse {url} error {e}", extra={"exception": e})
            _record_fetch_failure(url)
            _mark_fetch_failed()
        return "-"
