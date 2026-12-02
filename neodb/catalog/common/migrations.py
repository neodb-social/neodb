import copy
import importlib
import logging
import re
import time
import traceback
from collections.abc import Callable
from datetime import timedelta
from time import sleep

import django_rq
from django.db import connection, models
from django.db.models.functions import Trim
from django.utils import timezone
from rq.job import Job
from tqdm import tqdm

from common.models.site_config import SiteConfig
from common.sentry import count as sentry_count
from common.utils import discord_webhook_post

logger = logging.getLogger(__name__)

_CHAIN_KEY = "neodb:migration_enqueue:last_job_id"
_CHAIN_TTL = 7 * 24 * 3600
_DATE_SUFFIX_RE = re.compile(r"_\d{8}$")
_NOTIFY_CHANNEL = "system"
_DEFAULT_HEAD_DELAY = timedelta(seconds=5)
_NO_DELAY = object()
_DEFAULT_FUNC_MODULE = "catalog.common.migrations"


def _normalize_func_ref(func: "str | Callable") -> tuple[str, str]:
    """Return (func_path, short_name) for a callable or dotted-path string.

    A bare name resolves from the default migrations module so callers can
    enqueue by short name for functions living in `catalog.common.migrations`.
    """
    if not isinstance(func, str):
        name = getattr(func, "__name__", None) or repr(func)
        module = getattr(func, "__module__", _DEFAULT_FUNC_MODULE)
        return f"{module}:{name}", name
    if ":" in func:
        return func, func.rsplit(":", 1)[1]
    return f"{_DEFAULT_FUNC_MODULE}:{func}", func


def _resolve_func(func_or_path):
    """Resolve a callable, a dotted path, or a bare function name."""
    if callable(func_or_path):
        return func_or_path
    path = str(func_or_path)
    module_name, _, func_name = path.rpartition(":")
    if not module_name:
        module_name = _DEFAULT_FUNC_MODULE
        func_name = path
    return getattr(importlib.import_module(module_name), func_name)


def _make_migration_notifier(skip_key: str):
    """Return a notify(content) callable that posts all messages for one
    migration into the same Discord thread. The first call creates the
    thread via thread_name; subsequent calls reuse the captured thread id.
    The configured `system` (or `default`) webhook MUST target a Discord
    forum or media channel -- regular text channels reject thread_name and
    all notifications for the run will fail. Errors are logged and swallowed
    so notifications never break a run.
    """
    dw = SiteConfig.system.discord_webhooks.get(
        _NOTIFY_CHANNEL
    ) or SiteConfig.system.discord_webhooks.get("default")
    state: dict = {"thread_id": None}

    def notify(content: str) -> None:
        if not dw:
            return
        try:
            if state["thread_id"] is None:
                msg = discord_webhook_post(
                    dw, content[:1989], wait=True, thread_name=skip_key[:99]
                )
                state["thread_id"] = msg["channel_id"] if msg else None
            else:
                discord_webhook_post(dw, content[:1989], thread_id=state["thread_id"])
        except Exception as e:
            logger.warning(f"[migration] {skip_key}: discord notify failed: {e}")

    return notify


def _run_migration_job(func_ref, skip_key, args, kwargs):
    SiteConfig.ensure_loaded()
    notify = _make_migration_notifier(skip_key)
    if skip_key in (SiteConfig.system.skip_migrations or []):
        logger.warning(f"[migration] {skip_key}: skipped (skip_migrations)")
        notify(f"[migration] {skip_key}: skipped")
        return None
    try:
        func = _resolve_func(func_ref)
    except (ImportError, AttributeError) as e:
        msg = f"[migration] {skip_key}: could not resolve {func_ref!r}: {e}"
        logger.error(msg)
        notify(msg)
        raise
    notify(f"[migration] {skip_key}: started")
    t0 = time.monotonic()
    try:
        result = func(*args, **(kwargs or {}))
    except Exception:
        dt = time.monotonic() - t0
        tb = traceback.format_exc()
        notify(
            f"[migration] {skip_key}: FAILED after {dt:.0f}s\n```\n{tb[-1500:]}\n```"
        )
        raise
    dt = time.monotonic() - t0
    notify(f"[migration] {skip_key}: finished in {dt:.0f}s")
    return result


def enqueue_migration_job(
    func: "str | Callable",
    *,
    skip_key: str | None = None,
    queue: str = "cron",
    delay=_NO_DELAY,
    args: tuple = (),
    kwargs: dict | None = None,
):
    """Enqueue a post-migration background job, chained after any previously
    enqueued migration job so they run sequentially even on multi-worker queues.
    The worker-side wrapper posts begin/end/failure to the Discord 'system'
    channel, and honours SiteConfig.system.skip_migrations at dequeue time so
    the skip list can be toggled from the Admin > Advanced UI without a
    restart. When this is the first job in a chain, a default 5-second delay
    lets the enclosing migrate transaction commit before the worker picks up.

    ``func`` may be a callable or a dotted-path string (``"module:func"``, or
    just ``"func"`` to resolve from ``catalog.common.migrations``). A string
    is preferred: it is resolved on the worker at execution time, so a queued
    job survives an unrelated rename/refactor between enqueue and dequeue.
    """
    func_path, short_name = _normalize_func_ref(func)
    key = skip_key or _DATE_SUFFIX_RE.sub("", short_name)

    # Migrations run inside an atomic block; django_rq's default
    # commit_mode='on_db_commit' would defer enqueue to transaction.on_commit
    # and return None, breaking the chain. Force 'auto' so we get the Job back.
    q = django_rq.get_queue(queue, commit_mode="auto")
    conn = q.connection
    depends_on = None

    last_id = conn.get(_CHAIN_KEY)
    if last_id is not None:
        if isinstance(last_id, bytes):
            last_id = last_id.decode()
        if isinstance(last_id, str):
            try:
                prev = Job.fetch(last_id, connection=conn)
                if prev.get_status() in ("queued", "scheduled", "deferred", "started"):
                    depends_on = prev
            except Exception:
                depends_on = None

    job_args = (func_path, key, tuple(args), dict(kwargs or {}))
    enqueue_kwargs: dict = {"args": job_args}
    if depends_on is not None:
        enqueue_kwargs["depends_on"] = depends_on

    if delay is _NO_DELAY:
        effective_delay = _DEFAULT_HEAD_DELAY if depends_on is None else None
    else:
        effective_delay = delay

    enqueue_kwargs["description"] = key
    if depends_on is None and isinstance(effective_delay, timedelta):
        job = q.enqueue_in(effective_delay, _run_migration_job, **enqueue_kwargs)
    else:
        job = q.enqueue(_run_migration_job, **enqueue_kwargs)

    conn.set(_CHAIN_KEY, job.id, ex=_CHAIN_TTL)
    print(f"(Queued {key})", end="")
    return job


def fix_20250208():
    logger.warning("Fixing soft-deleted editions...")
    with connection.cursor() as cursor:
        cursor.execute("""
            UPDATE catalog_item
            SET is_deleted = true
            WHERE id NOT IN ( SELECT item_ptr_id FROM catalog_edition ) AND polymorphic_ctype_id = (SELECT id FROM django_content_type WHERE app_label='catalog' AND model='edition');
            INSERT INTO catalog_edition (item_ptr_id)
            SELECT id FROM catalog_item
            WHERE id NOT IN ( SELECT item_ptr_id FROM catalog_edition ) AND polymorphic_ctype_id = (SELECT id FROM django_content_type WHERE app_label='catalog' AND model='edition');
        """)
    logger.warning("Fix complete.")


def merge_works_20250301():
    from catalog.models import Edition, Work

    logger.warning("Start merging works...")
    editions = Edition.objects.annotate(n=models.Count("works")).filter(n__gt=1)
    primary_work = []
    merge_map = {}
    for edition in tqdm(editions):
        w = Work.objects.filter(
            editions=edition, is_deleted=False, merged_to_item__isnull=True
        ).first()
        if w is None:
            logger.error(f"No active work found for {edition}")
            continue
        merge_to_id = w.pk
        if merge_to_id in merge_map:
            merge_to_id = merge_map[merge_to_id]
        elif merge_to_id not in primary_work:
            primary_work.append(merge_to_id)
        for work in Work.objects.filter(editions=edition).exclude(pk=w.pk):
            if work.pk in merge_map:
                if merge_map[work.pk] != merge_to_id:
                    logger.error(
                        f"{Work.objects.get(pk=merge_to_id)} and {Work.objects.get(pk=merge_map[work.pk])} might need to be merged manually."
                    )
            elif work.pk in primary_work:
                logger.error(
                    f"{Work.objects.get(pk=merge_to_id)} and {work} might need to be merged manually."
                )
            else:
                merge_map[work.pk] = merge_to_id

    logger.warning(
        f"{len(primary_work)} primay work total, and {len(merge_map)} merges will be processed."
    )
    for k, v in tqdm(merge_map.items()):
        from_work = Work.objects.get(pk=k)
        to_work = Work.objects.get(pk=v)
        # print(from_work, '->', to_work)
        from_work.merge_to(to_work)
        for edition in from_work.editions.all():
            # doing this as work.merge_to() may miss edition belonging to both from and to
            from_work.editions.remove(edition)
            to_work.editions.add(edition)

    logger.warning("Applying unique index...")
    with connection.cursor() as cursor:
        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS catalog_work_editions_work_id_uniq ON catalog_work_editions (edition_id);
            """)

    logger.warning("Merging works completed.")


def fix_bangumi_20250420():
    from catalog.models import Item

    logger.warning("Scaning catalog for issues.")
    fixed = 0
    for i in Item.objects.all().iterator():
        changed = False
        for a in ["location", "director", "language"]:
            v = getattr(i, a, None)
            if isinstance(v, str):
                setattr(i, a, v.split("、"))
                changed = True
        v = getattr(i, "pub_house", None)
        if isinstance(v, list):
            setattr(i, "pub_house", "/".join(v))
            changed = True
        if changed:
            i.save(update_fields=["metadata"])
            fixed += 1
    logger.warning(f"{fixed} items fixed.")


def reindex_20250424():
    from django.core.paginator import Paginator

    from catalog.models import Item
    from catalog.search import CatalogIndex

    logger.warning("Checking index status.")
    index = CatalogIndex.instance()
    s = index.initialize_collection(max_wait=30)
    if not s:
        logger.error("Index is not ready, reindexing aborted.")
        return
    logger.warning("Reindexing started.")
    items = Item.objects.filter(
        is_deleted=False, merged_to_item_id__isnull=True
    ).order_by("id")
    c = 0
    t = 0
    pg = Paginator(items, 1000)
    for p in tqdm(pg.page_range):
        docs = index.items_to_docs(pg.get_page(p).object_list)
        r = index.replace_docs(docs)
        t += len(docs)
        c += r
    logger.warning(f"Reindexing complete: updated {c} of {t} docs.")


def normalize_language_20250524():
    from catalog.models import Item
    from common.models.lang import normalize_languages

    logger.warning("normalize_language start")
    c = Item.objects.all().count()
    u = 0
    for i in tqdm(Item.objects.all().iterator(), total=c):
        lang = getattr(i, "language", None)
        if lang:
            lang2 = normalize_languages(lang)
            if lang2 != lang:
                setattr(i, "language", lang2)
                i.save(update_fields=["metadata"])
                u += 1
    logger.warning(f"normalize_language finished. {u} of {c} items updated.")


def normalize_genre_20260412(start_pk=0, batch_size=500):
    """Normalize stored genre lists on items whose metadata contains a genre key.

    Restart-safe: normalize_genres is idempotent, and the queryset is pk-ordered
    with a start_pk parameter so interrupted runs can resume. Changes are
    flushed per batch via bulk_update, which skips post_save signals
    (reindex, federation, edited_time bump) that dominated the previous
    implementation's cost and collapses writes to one UPDATE per batch.
    """
    from catalog.models import Item
    from common.models.genre import normalize_genres

    logger.warning(f"normalize_genre start (from pk {start_pk})")
    qs = Item.objects.filter(
        is_deleted=False,
        merged_to_item__isnull=True,
        metadata__has_key="genre",
        pk__gte=start_pk,
    ).order_by("pk")
    total = qs.count()
    logger.warning(f"normalize_genre scanning {total} items")
    updated = 0
    last_pk = start_pk
    pending: list[Item] = []

    def flush() -> None:
        if pending:
            Item.objects.bulk_update(pending, ["metadata"])
            pending.clear()

    with tqdm(total=total, desc="normalize_genre") as pbar:
        for pk, metadata in qs.values_list("pk", "metadata").iterator(
            chunk_size=batch_size
        ):
            last_pk = pk
            pbar.update(1)
            genre = metadata.get("genre") if metadata else None
            if not genre:
                continue
            if isinstance(genre, str):
                genre = [genre]
            genre2 = normalize_genres(genre)
            if genre2 != genre:
                metadata["genre"] = genre2
                pending.append(Item(pk=pk, metadata=metadata))
                updated += 1
            if len(pending) >= batch_size:
                flush()
                pbar.set_postfix(updated=updated, pk=last_pk)
        flush()

    logger.warning(
        f"normalize_genre finished. {updated} items updated, last pk: {last_pk}."
    )


def link_tmdb_wikidata_20250815(limit=None):
    """
    Scan all TMDB Movie and TVShow resources, refetch them, and link to WikiData resources if available.

    This function:
    1. Finds all ExternalResources with TMDB Movie and TVShow ID types
    2. Refetches each TMDB resource to ensure we have the latest data
    3. If the TMDB resource has a WikiData ID, fetches the corresponding WikiData resource
    4. Links both resources to the same Item
    """
    from catalog.common import SiteManager
    from catalog.models import ExternalResource, IdType
    from catalog.sites.wikidata import WikiData

    logger.warning("Starting TMDB-WikiData linking process")
    tmdb_resources = ExternalResource.objects.filter(
        id_type__in=[IdType.TMDB_Movie, IdType.TMDB_TV]
    )
    if limit:
        tmdb_resources = tmdb_resources[:limit]
    count_total = tmdb_resources.count()
    count_with_wikidata = 0
    count_errors = 0
    count_success = 0
    logger.warning(f"Found {count_total} TMDB resources to process")
    for resource in tqdm(tmdb_resources, total=count_total):
        try:
            site_cls = SiteManager.get_site_cls_by_id_type(resource.id_type)
            if not site_cls:
                logger.error(f"Could not find site class for {resource.id_type}")
                count_errors += 1
                continue
            site = site_cls(resource.url)
            try:
                resource_content = site.scrape()
            except Exception as e:
                logger.error(f"Failed to scrape {resource.url}: {e}")
                count_errors += 1
                continue
            wikidata_id = resource_content.lookup_ids.get(IdType.WikiData)
            if not wikidata_id:
                continue
            resource.update_content(resource_content)
            count_with_wikidata += 1
            wiki_site = WikiData(id_value=wikidata_id)
            try:
                wiki_site.get_resource_ready()
                count_success += 1
            except Exception as e:
                logger.error(
                    f"Failed to process WikiData {e}", extra={"qid": wikidata_id}
                )
                count_errors += 1
            sleep(0.5)
        except Exception as e:
            logger.error(f"Error processing resource {resource}: {e}")
            count_errors += 1
    logger.warning("TMDB-WikiData linking process completed:")
    logger.warning(f"  Total TMDB resources processed: {count_total}")
    logger.warning(f"  TMDB resources with WikiData IDs: {count_with_wikidata}")
    logger.warning(f"  Errors encountered: {count_errors}")
    return {
        "total": count_total,
        "with_wikidata": count_with_wikidata,
        "errors": count_errors,
        "success": count_success,
    }


def fix_missing_cover_20250821(days=0):
    from catalog.models import Item, PodcastEpisode, item_content_types

    updated = 0
    ct = item_content_types()[PodcastEpisode]
    items = Item.objects.filter(cover="item/default.svg").exclude(
        polymorphic_ctype_id=ct
    )
    if days:
        time_threshold = timezone.now() - timedelta(days=days)
        items = items.filter(edited_time__gt=time_threshold)
    for i in tqdm(items):
        p = (
            i.external_resources.exclude(cover="item/default.svg")
            .exclude(cover__isnull=True)
            .first()
        )
        if p and p.has_cover():
            i.cover = p.cover
            i.save()
            updated += 1
    logger.info(f"{updated} items with missing covers has been fixed.")


def populate_credits_20260412(start_pk=0, batch_size=1000):
    """Populate ItemCredit rows from jsondata credit fields on all items.

    Restart-safe: skips items that already have credits. Shows last processed
    pk in the progress bar so you can resume with --start <pk>.
    """
    from django.db.models import Exists, OuterRef

    from catalog.models import Item, ItemCredit

    has_credits = ItemCredit.objects.filter(item_id=OuterRef("pk"))
    qs = (
        Item.objects.filter(
            is_deleted=False, merged_to_item__isnull=True, pk__gte=start_pk
        )
        .exclude(Exists(has_credits))
        .order_by("pk")
    )
    total = qs.count()
    logger.info(f"Items to process: {total} (starting after pk {start_pk})")
    created = 0
    last_pk = start_pk
    pending: list[ItemCredit] = []

    with tqdm(total=total, desc="Populating credits") as pbar:
        for item in qs.iterator():
            for field_name, credit_role in item.CREDIT_FIELD_MAPPING.items():
                values = getattr(item, field_name, None)
                if not values:
                    continue
                if isinstance(values, str):
                    values = [values]
                for i, value in enumerate(values):
                    if isinstance(value, dict):
                        name = value.get("name", "")
                        character = value.get("role") or ""
                    else:
                        name = str(value)
                        character = ""
                    if not name:
                        continue
                    pending.append(
                        ItemCredit(
                            item=item,
                            role=credit_role,
                            name=name,
                            character_name=character,
                            order=i,
                        )
                    )
            last_pk = item.pk
            pbar.update(1)
            pbar.set_postfix(pk=last_pk, created=created + len(pending))
            if len(pending) >= batch_size:
                ItemCredit.objects.bulk_create(pending)
                created += len(pending)
                pending = []

    if pending:
        ItemCredit.objects.bulk_create(pending)
        created += len(pending)

    logger.info(f"Credits: {created} created, last pk: {last_pk}")


def populate_credits_extra_20260415(batch_size=1000):
    """Populate ItemCredit rows for models that were missing CREDIT_FIELD_MAPPING.

    Covers TVShow, TVSeason, Podcast (new mappings) and Game artist (was missing).
    Unlike populate_credits_20260412 which skips items with any existing credits,
    this checks per-role so it won't duplicate credits that already exist.
    """
    from django.core.paginator import Paginator

    from catalog.models import (
        Game,
        Item,
        ItemCredit,
        PerformanceProduction,
        Podcast,
        TVSeason,
        TVShow,
    )

    new_mappings: list[tuple[type[Item], dict[str, str]]] = [
        (
            TVShow,
            {"director": "director", "playwright": "playwright", "actor": "actor"},
        ),
        (
            TVSeason,
            {"director": "director", "playwright": "playwright", "actor": "actor"},
        ),
        (Podcast, {"host": "host"}),
        (Game, {"artist": "artist"}),
        (
            PerformanceProduction,
            {
                "director": "director",
                "playwright": "playwright",
                "orig_creator": "original_creator",
                "composer": "composer",
                "choreographer": "choreographer",
                "actor": "actor",
                "performer": "performer",
                "crew": "crew",
                "troupe": "troupe",
            },
        ),
    ]
    total_created = 0
    for model_cls, field_mapping in new_mappings:
        qs = model_cls.objects.filter(
            is_deleted=False, merged_to_item__isnull=True
        ).order_by("pk")
        total = qs.count()
        logger.info(f"Processing {model_cls.__name__}: {total} items...")
        created = 0
        pending: list[ItemCredit] = []
        pg = Paginator(qs, batch_size)

        for page_num in tqdm(pg.page_range, desc=model_cls.__name__):
            for item in pg.get_page(page_num).object_list:
                existing_roles = {c.role for c in item.credits.all()}
                for field_name, credit_role in field_mapping.items():
                    if credit_role in existing_roles:
                        continue
                    values = getattr(item, field_name, None)
                    if not values:
                        continue
                    if isinstance(values, str):
                        values = [values]
                    for i, value in enumerate(values):
                        if isinstance(value, dict):
                            name = value.get("name", "")
                            character = value.get("role") or ""
                        else:
                            name = str(value)
                            character = ""
                        if not name:
                            continue
                        pending.append(
                            ItemCredit(
                                item=item,
                                role=credit_role,
                                name=name,
                                character_name=character,
                                order=i,
                            )
                        )
            if len(pending) >= batch_size:
                ItemCredit.objects.bulk_create(pending)
                created += len(pending)
                pending = []

        if pending:
            ItemCredit.objects.bulk_create(pending)
            created += len(pending)

        logger.info(f"{model_cls.__name__}: {created} credits created")
        total_created += created

    logger.info(f"Total credits created: {total_created}")


def backfill_credits_from_relations_20260719(start_pk=0, batch_size=1000):
    """Backfill ItemCredit from the deprecated ItemPeopleRelation table.

    For each live relation ``(item, person, role)``: if a matching
    ``ItemCredit(item, person, role)`` already exists, skip it; otherwise create
    one using the person's display name and the relation's ``character``. This
    guarantees ItemCredit is a superset of every person<->item link the old
    table held, so reads that moved from ItemPeopleRelation to ItemCredit lose
    nothing.

    Only relations whose item and person are both live (not deleted, not merged)
    are copied -- links on dead rows are invisible everywhere and the raw
    ItemPeopleRelation table is retained, so they remain recoverable.

    Idempotent: safe to rerun; already-represented relations are skipped.
    """
    from django.core.paginator import Paginator

    from catalog.models import ItemCredit
    from catalog.models.people import ItemPeopleRelation

    qs = (
        ItemPeopleRelation.objects.filter(
            pk__gte=start_pk,
            item__is_deleted=False,
            item__merged_to_item__isnull=True,
            people__is_deleted=False,
            people__merged_to_item__isnull=True,
        )
        .select_related("people")
        .order_by("pk")
    )
    total = qs.count()
    logger.info(f"Backfilling ItemCredit from {total} ItemPeopleRelation rows...")
    sentry_count(
        "migration",
        attributes={"name": "catalog.backfill_credits_from_relations.start"},
    )
    created = 0
    skipped = 0
    no_name = 0
    pending: list[ItemCredit] = []
    pg = Paginator(qs, batch_size)

    def flush():
        nonlocal created
        if pending:
            ItemCredit.objects.bulk_create(pending)
            created += len(pending)
            pending.clear()

    for page_num in tqdm(pg.page_range, desc="Relations"):
        for relation in pg.get_page(page_num).object_list:
            if ItemCredit.objects.filter(
                item_id=relation.item_id,
                person_id=relation.people_id,
                role=relation.role,
            ).exists():
                skipped += 1
                continue
            name = relation.people.display_name if relation.people else ""
            if not name:
                no_name += 1
                continue
            pending.append(
                ItemCredit(
                    item_id=relation.item_id,
                    person_id=relation.people_id,
                    role=relation.role,
                    name=name,
                    character_name=relation.character or "",
                    order=0,
                )
            )
        if len(pending) >= batch_size:
            flush()
    flush()
    sentry_count(
        "migration",
        created,
        attributes={"name": "catalog.backfill_credits_from_relations"},
    )
    sentry_count(
        "migration",
        attributes={"name": "catalog.backfill_credits_from_relations.end"},
    )
    logger.info(
        f"Backfill complete: {created} created, {skipped} already present, "
        f"{no_name} skipped (person has no name); {total} relations scanned."
    )


def link_credits_20260412():
    """Link unlinked ItemCredits to matching People items."""
    from catalog.models import ItemCredit, People

    people_by_name: dict[str, list] = {}
    for p in People.objects.filter(
        is_deleted=False, merged_to_item__isnull=True
    ).iterator():
        for entry in p.localized_name or []:
            name = entry.get("text", "")
            if name:
                people_by_name.setdefault(name, []).append(p)

    unlinked = ItemCredit.objects.filter(person__isnull=True)
    total = unlinked.count()
    linked = 0
    ambiguous = 0
    for credit in tqdm(unlinked.iterator(), total=total, desc="Linking credits"):
        matches = people_by_name.get(credit.name, [])
        if len(matches) == 1:
            credit.person = matches[0]
            credit.save(update_fields=["person"])
            linked += 1
        elif len(matches) > 1:
            ambiguous += 1
    logger.info(f"Linked: {linked}, ambiguous: {ambiguous}, total: {total}")


def reindex_people_20260417():
    """Initialize the people Typesense collection, purge any legacy People docs
    from the catalog collection, and populate the people collection from the DB.

    Safe to run repeatedly. Before this migration existed, People were indexed
    alongside every other Item in the `catalog` collection but with an empty
    `title` (People use `localized_name`), so they could not be found there.
    """
    from django.core.paginator import Paginator
    from django.db.models import Count

    from catalog.models import People
    from catalog.search import CatalogIndex, PeopleIndex

    catalog_index = CatalogIndex.instance()
    if not catalog_index.initialize_collection(max_wait=30):
        logger.error("Catalog index is not ready, people reindex aborted.")
        return
    people_index = PeopleIndex.instance()
    if not people_index.initialize_collection(max_wait=30):
        logger.error("People index is not ready, people reindex aborted.")
        return

    purged = catalog_index.delete_docs("item_class", "People")
    if purged:
        logger.warning(f"Purged {purged} legacy People docs from catalog index.")

    people_qs = (
        People.objects.filter(is_deleted=False, merged_to_item_id__isnull=True)
        .annotate(credit_count=Count("credited_items"))
        .prefetch_related("external_resources")
        .order_by("id")
    )
    pg = Paginator(people_qs, 1000)
    indexed = 0
    seen = 0
    for p in tqdm(pg.page_range, desc="People reindex"):
        docs = people_index.people_to_docs(pg.get_page(p).object_list)
        indexed += people_index.replace_docs(docs)
        seen += len(docs)
    logger.info(f"People reindex complete: {indexed} of {seen} docs indexed.")


def edition_normalize_publisher_imprint_20260428(batch_size: int = 1000) -> None:
    """Normalize Edition publisher/imprint metadata and clean up imprint
    credits.

    Migrates editions to the current shape and repairs any corruption from
    the prior form round-trip bug:

    - ``pub_house`` (legacy scalar/list) -> ``publisher`` (list[str])
    - ``imprint`` (list / ``"['Foo']"`` literal corruption) -> scalar str
    - Backfill missing ``imprint`` scalars from any ``ItemCredit`` rows with
      ``role="imprint"`` previously created by
      ``populate_credits_extra_20260415`` before resyncing publisher
      credits.
    - Delete those orphan ``role="imprint"`` ``ItemCredit`` rows; imprint
      is no longer in ``Edition.CREDIT_FIELD_MAPPING``.

    Idempotent: rows already in the target shape are skipped. Iterates
    via keyset pagination so cost stays linear on large catalogs, and
    only flags a row dirty when there is something to write.
    """
    from catalog.models import Edition, ItemCredit
    from catalog.models.book import _coerce_legacy_string_list

    imprint_credits_by_item: dict[int, list[str]] = {}
    for item_id, name in (
        ItemCredit.objects.filter(role="imprint")
        .order_by("item_id", "order")
        .values_list("item_id", "name")
    ):
        imprint_credits_by_item.setdefault(item_id, []).append(name)

    base_qs = Edition.objects.filter(
        is_deleted=False, merged_to_item__isnull=True
    ).order_by("pk")
    total = base_qs.count()
    logger.info(
        f"Editions to scan: {total}; imprint credit rows to consume: "
        f"{sum(len(v) for v in imprint_credits_by_item.values())}"
    )
    converted = 0
    pending: list[Edition] = []
    publisher_touched: list[int] = []

    def flush() -> None:
        nonlocal converted
        if pending:
            Edition.objects.bulk_update(pending, ["metadata"])
            converted += len(pending)
            pending.clear()

    last_pk = 0
    with tqdm(total=total, desc="Edition publisher/imprint") as pbar:
        while True:
            batch = list(base_qs.filter(pk__gt=last_pk)[:batch_size])
            if not batch:
                break
            for item in batch:
                last_pk = item.pk
                metadata = item.metadata or {}
                changed = False

                pub_house = metadata.pop("pub_house", None)
                publisher = metadata.get("publisher")
                if pub_house is not None or (
                    publisher is not None and not isinstance(publisher, list)
                ):
                    new_publisher = _coerce_legacy_string_list(
                        publisher if publisher else pub_house
                    )
                    if new_publisher != publisher:
                        if new_publisher:
                            metadata["publisher"] = new_publisher
                        else:
                            metadata.pop("publisher", None)
                        changed = True
                        publisher_touched.append(item.pk)
                    elif pub_house is not None:
                        # pub_house key dropped; commit that.
                        changed = True

                imprint = metadata.get("imprint")
                if imprint is not None and not isinstance(imprint, str):
                    coerced = _coerce_legacy_string_list(imprint)
                    if coerced:
                        metadata["imprint"] = "/".join(coerced)
                    else:
                        metadata.pop("imprint", None)
                    changed = True
                elif isinstance(imprint, str):
                    # Repair the ``"['Foo']"`` literal-corruption that
                    # survived the original scalar field.
                    coerced = _coerce_legacy_string_list(imprint)
                    if coerced and coerced != [imprint]:
                        metadata["imprint"] = "/".join(coerced)
                        changed = True

                if not metadata.get("imprint"):
                    backfill = imprint_credits_by_item.get(item.pk)
                    if backfill:
                        metadata["imprint"] = "/".join(backfill)
                        changed = True

                if changed:
                    item.metadata = metadata
                    pending.append(item)
                pbar.update(1)
            if len(pending) >= batch_size:
                flush()
    flush()

    logger.info(f"Resyncing publisher credits for {len(publisher_touched)} editions")
    with tqdm(total=len(publisher_touched), desc="Edition credit resync") as pbar:
        for i in range(0, len(publisher_touched), batch_size):
            chunk = publisher_touched[i : i + batch_size]
            for edition in Edition.objects.filter(pk__in=chunk):
                edition.sync_credits_from_metadata()
                pbar.update(1)

    deleted, _ = ItemCredit.objects.filter(role="imprint").delete()
    logger.info(
        f"Edition publisher/imprint normalization: {converted} updated, "
        f"{deleted} orphan imprint credits deleted"
    )


def unify_metadata_20260715(
    start_pk: int = 0, batch_size: int = 500, dry_run: bool = False
) -> None:
    """One-time conversion for the metadata unification release.

    Applies each class's normalize_legacy_metadata to stored Item.metadata:
    - Movie/TVShow/TVSeason: duration and single_episode_length free text
      or minutes -> seconds; area -> origin_country (ISO 3166-1 alpha-2);
      showtime/year -> release_date (partial ISO, earliest entry)
    - Album: duration ms -> seconds; media -> media_format slug list;
      album_type -> slug list; release_date canonicalized
    - Game: release_year -> release_date; localized release_date text -> ISO
    - Edition: price -> "<ISO4217> <amount>" where unambiguous
      (suffixed 元 is assumed CNY)

    Restart-safe: one pk-ordered pass over all items (resume with --start),
    and idempotent because legacy keys are removed on first conversion (the
    duration minutes-inference only fires when legacy keys are present).
    bulk_update skips post_save signals, so each flushed batch is reindexed
    immediately after it is written.
    """
    import copy

    from catalog.models import (
        Album,
        Edition,
        Game,
        Item,
        Movie,
        TVSeason,
        TVShow,
        item_content_types,
    )
    from catalog.search import CatalogIndex

    classes = [Movie, TVShow, TVSeason, Album, Game, Edition]
    ctype_map = {
        ct_id: cls for cls, ct_id in item_content_types().items() if cls in classes
    }
    index = None
    if not dry_run:
        index = CatalogIndex.instance()
        if not index.initialize_collection(max_wait=30):
            logger.error("Index is not ready, migration aborted.")
            return

    qs = (
        Item.objects.non_polymorphic()
        .filter(
            is_deleted=False,
            merged_to_item__isnull=True,
            polymorphic_ctype_id__in=list(ctype_map),
            pk__gte=start_pk,
        )
        .order_by("pk")
    )
    total = qs.count()
    logger.warning(f"unify_metadata scanning {total} items (from pk {start_pk})")
    updated = 0
    reindexed = 0
    last_pk = start_pk
    pending: list = []

    def flush() -> None:
        nonlocal reindexed
        if not pending:
            return
        if not dry_run:
            Item.objects.bulk_update(pending, ["metadata"])
            # bulk_update bypasses save()->update_index(); reindex the
            # batch now (re-fetch polymorphic for to_indexable_doc)
            if index:
                items = Item.objects.filter(pk__in=[i.pk for i in pending])
                reindexed += index.replace_docs(index.items_to_docs(items))
            sentry_count(
                "migration", len(pending), attributes={"name": "catalog.unify_metadata"}
            )
        pending.clear()

    if not dry_run:
        sentry_count("migration", attributes={"name": "catalog.unify_metadata.start"})
    with tqdm(total=total, desc="unify_metadata") as pbar:
        for pk, ctype_id, metadata in qs.values_list(
            "pk", "polymorphic_ctype_id", "metadata"
        ).iterator(chunk_size=batch_size):
            last_pk = pk
            pbar.update(1)
            cls = ctype_map.get(ctype_id)
            if cls is None or not isinstance(metadata, dict) or not metadata:
                continue
            new_metadata = copy.deepcopy(metadata)
            try:
                cls.normalize_legacy_metadata(new_metadata)
            except Exception as e:
                logger.error(f"unify_metadata error on {cls.__name__} {pk}: {e}")
                continue
            if new_metadata != metadata:
                if dry_run and updated < 20:
                    changed_keys = {
                        k
                        for k in set(metadata) | set(new_metadata)
                        if metadata.get(k) != new_metadata.get(k)
                    }
                    diff = {
                        k: (metadata.get(k), new_metadata.get(k)) for k in changed_keys
                    }
                    logger.info(f"dry run {cls.__name__} {pk}: {diff}")
                pending.append(Item(pk=pk, metadata=new_metadata))
                updated += 1
            if len(pending) >= batch_size:
                flush()
                pbar.set_postfix(updated=updated, pk=last_pk)
        flush()

    if dry_run:
        logger.warning(
            f"unify_metadata dry run complete; {updated} of {total} items would be updated."
        )
    else:
        sentry_count("migration", attributes={"name": "catalog.unify_metadata.end"})
        logger.warning(
            f"unify_metadata complete: {updated} of {total} items updated, "
            f"{reindexed} docs reindexed, last pk {last_pk}."
        )


def dedupe_credits_20260907(batch_size: int = 500, dry_run: bool = False) -> None:
    """Delete duplicate ItemCredit rows.

    For one item and role, duplicates are: a People linked twice (credited
    under two localized names, or a stored stripped name merged with a
    refetched unstripped copy), one plain name twice up to whitespace, or an
    unlinked copy of a linked credit. Rows differing in character are
    distinct. The first row by order is kept.

    Metadata entries naming a deleted linked row are rewritten to the person
    URL, so the link survives the deletion of the row that carried that name;
    a name shared by two people in one role is left alone. Nothing else in
    metadata changes, and the next sync (edit save, refetch or merge)
    collapses the entries and reuses the surviving row. Running the sync
    here would repurpose or prune rows that have no metadata counterpart,
    such as those from backfill_credits_from_relations_20260719.
    """
    from catalog.models import Item, ItemCredit
    from catalog.search import CatalogIndex

    def _canonicalize(item: Item, credits: list[ItemCredit], stale: list[int]) -> bool:
        people: dict[tuple[str, str], set[str]] = {}
        for c in credits:
            if c.person:
                people.setdefault((c.role, c.name.strip()), set()).add(c.person.url)
        urls = {
            (c.role, c.name.strip()): next(iter(people[(c.role, c.name.strip())]))
            for c in credits
            if c.pk in stale and c.person and len(people[(c.role, c.name.strip())]) == 1
        }
        if not urls:
            return False
        changed = False
        for field, role in item.CREDIT_FIELD_MAPPING.items():
            values = getattr(item, field, None) or []
            if isinstance(values, str):
                values = [values]
            new_values: list = []
            for v in values:
                name = (v.get("name") if isinstance(v, dict) else str(v or "")) or ""
                url = urls.get((role, name.strip()))
                if not url:
                    new_values.append(v)
                elif isinstance(v, dict):
                    new_values.append({**v, "name": url})
                else:
                    new_values.append(url)
            if new_values != values:
                setattr(item, field, new_values)
                changed = True
        return changed

    def _duplicate_pks(credits: list[ItemCredit]) -> list[int]:
        linked_names = {
            (c.role, c.name.strip(), c.character_name or "")
            for c in credits
            if c.person_id
        }
        seen: set[tuple[str, int | str, str]] = set()
        stale: list[int] = []
        for c in credits:
            character = c.character_name or ""
            name = c.name.strip()
            if not c.person_id and (c.role, name, character) in linked_names:
                stale.append(c.pk)
                continue
            key = (c.role, c.person_id or name, character)
            if key in seen:
                stale.append(c.pk)
            else:
                seen.add(key)
        return stale

    dup_person = (
        ItemCredit.objects.filter(person__isnull=False)
        .values("item_id", "role", "person_id")
        .annotate(n=models.Count("pk"))
        .filter(n__gt=1)
    )
    # Legacy rows may carry whitespace; group by the stripped name.
    dup_name = (
        ItemCredit.objects.annotate(stripped=Trim("name"))
        .values("item_id", "role", "stripped")
        .annotate(n=models.Count("pk"))
        .filter(n__gt=1)
    )
    item_ids: set[int] = set()
    # TRIM only removes spaces, while the Python check strips all whitespace;
    # items with any such row form a superset for that check.
    whitespace = (
        ItemCredit.objects.filter(name__regex=r"(^\s|\s$)")
        .values_list("item_id", flat=True)
        .distinct()
    )
    for row in dup_person.iterator():
        item_ids.add(row["item_id"])
    for row in dup_name.iterator():
        item_ids.add(row["item_id"])
    item_ids.update(whitespace.iterator())
    ordered = sorted(item_ids)
    logger.warning(f"dedupe_credits: {len(ordered)} items with candidate duplicates")
    if dry_run:
        return
    index = CatalogIndex.instance()
    if not index.initialize_collection(max_wait=30):
        logger.error("Index is not ready, migration aborted.")
        return
    sentry_count("migration", attributes={"name": "catalog.dedupe_credits.start"})
    removed = 0
    with tqdm(total=len(ordered), desc="dedupe_credits") as pbar:
        for i in range(0, len(ordered), batch_size):
            chunk = ordered[i : i + batch_size]
            by_item: dict[int, list[ItemCredit]] = {}
            for c in (
                ItemCredit.objects.filter(item_id__in=chunk)
                .select_related("person")
                .order_by("item_id", "role", "order", "pk")
            ):
                by_item.setdefault(c.item_id, []).append(c)
            stale_by_item = {
                item_id: pks
                for item_id, credits in by_item.items()
                if (pks := _duplicate_pks(credits))
            }
            if stale_by_item:
                # deleted or merged items lose their duplicate rows too, but
                # their metadata and search documents stay untouched
                live = Item.objects.filter(
                    pk__in=list(stale_by_item),
                    is_deleted=False,
                    merged_to_item__isnull=True,
                )
                live_ids = list(live.values_list("pk", flat=True))
                for item in live:
                    if _canonicalize(item, by_item[item.pk], stale_by_item[item.pk]):
                        item.save(update_fields=["metadata"])
                stale = [pk for pks in stale_by_item.values() for pk in pks]
                ItemCredit.objects.filter(pk__in=stale).delete()
                removed += len(stale)
                # search docs carry credit names; rebuild them from fresh rows
                if live_ids:
                    fresh = Item.objects.filter(pk__in=live_ids)
                    index.replace_docs(index.items_to_docs(fresh))
            pbar.update(len(chunk))
            sentry_count(
                "migration", len(chunk), attributes={"name": "catalog.dedupe_credits"}
            )
    sentry_count("migration", attributes={"name": "catalog.dedupe_credits.end"})
    logger.warning(
        f"dedupe_credits complete: {len(ordered)} items checked, "
        f"{removed} duplicate credits removed."
    )


def normalize_primary_id_20260915(
    start_pk: int = 0, batch_size: int = 500, dry_run: bool = False
) -> None:
    """Recompute primary_lookup_id for items that may hold a stale one.

    Two changes landed together: IdType.MusicBrainz_Release became an ideal id,
    and the non-ideal fallback now prefers any known site id over a peer
    instance's own url. Scope is therefore items whose primary id is a
    Fediverse url, plus items carrying a MusicBrainz release id anywhere.

    Restart-safe: the queryset is pk-ordered with a start_pk parameter, and
    _update_primary_lookup_id is idempotent. bulk_update skips post_save
    signals, so each flushed batch is reindexed immediately after it is
    written: a PrimaryLookupIdDescriptor field can reach the search document
    (Album.barcode feeds lookup_id), and two resources may disagree on the
    same ideal type, so even a primary id that keeps its type can change value.
    """
    from catalog.models import IdType, Item
    from catalog.search import CatalogIndex

    index = None
    if not dry_run:
        index = CatalogIndex.instance()
        if not index.initialize_collection(max_wait=30):
            logger.error("Index is not ready, migration aborted.")
            return

    logger.warning(f"normalize_primary_id start (from pk {start_pk})")
    qs = (
        Item.objects.filter(
            models.Q(primary_lookup_id_type=IdType.Fediverse)
            | models.Q(
                external_resources__id_type=IdType.MusicBrainz_Release,
            )
            | models.Q(
                external_resources__other_lookup_ids__has_key=IdType.MusicBrainz_Release
            ),
            is_deleted=False,
            merged_to_item__isnull=True,
            pk__gte=start_pk,
        )
        .distinct()
        .order_by("pk")
        .prefetch_related("external_resources")
    )
    total = qs.count()
    logger.warning(f"normalize_primary_id scanning {total} items")
    updated = 0
    reindexed = 0
    last_pk = start_pk
    pending: list[Item] = []

    def flush() -> None:
        nonlocal reindexed
        if pending and not dry_run:
            Item.objects.bulk_update(
                pending, ["primary_lookup_id_type", "primary_lookup_id_value"]
            )
            # bulk_update bypasses save()->update_index(); reindex the
            # batch now (re-fetch polymorphic for to_indexable_doc)
            if index:
                items = Item.objects.filter(pk__in=[i.pk for i in pending])
                reindexed += index.replace_docs(index.items_to_docs(items))
        pending.clear()

    with tqdm(total=total, desc="normalize_primary_id") as pbar:
        for item in qs.iterator(chunk_size=batch_size):
            last_pk = item.pk
            pbar.update(1)
            if item._update_primary_lookup_id():
                pending.append(item)
                updated += 1
            if len(pending) >= batch_size:
                flush()
                pbar.set_postfix(updated=updated, pk=last_pk)
        flush()

    logger.warning(
        f"normalize_primary_id finished. {updated} items "
        f"{'would be ' if dry_run else ''}updated, {reindexed} docs reindexed, "
        f"last pk: {last_pk}."
    )


# a localized label whose text is missing or not a string
_BAD_LABEL_JSONPATH = '$.{key}[*] ? (!exists(@.text ? (@.type() == "string")))'
_REPR_TEXT_LIKE = "{%'plainText'%"


def _legacy_text_condition(table: str, with_scalars: bool) -> models.expressions.RawSQL:
    col = f'"{table}"."metadata"'
    sql = [
        f"jsonb_path_exists({col}, %s)",
        f"jsonb_path_exists({col}, %s)",
    ]
    params: list[str] = [
        _BAD_LABEL_JSONPATH.format(key="localized_title"),
        _BAD_LABEL_JSONPATH.format(key="localized_description"),
    ]
    if with_scalars:
        for key in ("title", "brief"):
            sql.append(f"jsonb_typeof({col}->'{key}') NOT IN ('string', 'null')")
            sql.append(f"{col}->>'{key}' LIKE %s")
            params.append(_REPR_TEXT_LIKE)
    return models.expressions.RawSQL(
        "(" + " OR ".join(sql) + ")", params, output_field=models.BooleanField()
    )


def fix_legacy_brief_20260926(
    start_pk: int = 0,
    batch_size: int = 500,
    dry_run: bool = False,
    delete_orphans: bool = False,
) -> None:
    """Repair legacy rich-text values in title/brief and localized labels.

    IMDB scrapes from 2024-07-13 to 2024-07-18 stored the GraphQL Markdown
    object as brief and as localized_description text, and earlier ones as
    brief; items created from them saved its repr in the brief column. Such a
    resource fails schema validation when an item is created from it, and
    each failure used to leave an item with no external resource behind.

    Three passes, each pk-ordered and idempotent:
    - ExternalResource.metadata, via normalize_legacy_text_metadata
    - Item.brief (repr string) and Item.metadata labels of live items;
      reindexed per batch
    - items left by the failed creates (repr brief, no external resource, no
      journal activity) are listed, and soft-deleted with delete_orphans;
      they are never repaired, so a later run still finds them
    """
    from catalog.models import ExternalResource, Item
    from catalog.models.utils import legacy_text, normalize_legacy_text_metadata
    from catalog.search import CatalogIndex

    index = None
    if not dry_run:
        index = CatalogIndex.instance()
        if not index.initialize_collection(max_wait=30):
            logger.error("Index is not ready, migration aborted.")
            return

    res_qs = (
        ExternalResource.objects.filter(pk__gte=start_pk)
        .filter(_legacy_text_condition(ExternalResource._meta.db_table, True))
        .order_by("pk")
    )
    res_updated = 0
    res_pending: list[ExternalResource] = []

    def flush_resources() -> None:
        if res_pending and not dry_run:
            ExternalResource.objects.bulk_update(res_pending, ["metadata"])
        res_pending.clear()

    for pk, metadata in tqdm(
        res_qs.values_list("pk", "metadata").iterator(chunk_size=batch_size),
        desc="fix_legacy_brief resources",
    ):
        if not isinstance(metadata, dict):
            continue
        new_metadata = copy.deepcopy(metadata)
        normalize_legacy_text_metadata(new_metadata)
        if new_metadata == metadata:
            continue
        if dry_run and res_updated < 20:
            logger.info(f"dry run resource {pk}: {metadata} -> {new_metadata}")
        res_pending.append(ExternalResource(pk=pk, metadata=new_metadata))
        res_updated += 1
        if len(res_pending) >= batch_size:
            flush_resources()
    flush_resources()

    item_qs = (
        Item.objects.non_polymorphic()
        .filter(is_deleted=False, merged_to_item__isnull=True, pk__gte=start_pk)
        .filter(
            models.Q(brief__startswith="{", brief__contains="'plainText'")
            | models.Q(_legacy_text_condition(Item._meta.db_table, False))
        )
        .order_by("pk")
    )
    item_updated = 0
    reindexed = 0
    orphans: list[Item] = []
    item_pending: list[Item] = []

    def as_orphan(pk: int) -> Item | None:
        item = Item.objects.filter(pk=pk).first()
        if item is None or (
            item.external_resources.exists()
            or item.merged_from_items.exists()
            or item.child_items.exists()
            or item.journal_exists()
        ):
            return None
        return item

    def flush_items() -> None:
        nonlocal reindexed
        if item_pending and not dry_run:
            Item.objects.bulk_update(item_pending, ["brief", "metadata"])
            # bulk_update bypasses save()->update_index()
            if index:
                items = Item.objects.filter(pk__in=[i.pk for i in item_pending])
                reindexed += index.replace_docs(index.items_to_docs(items))
        item_pending.clear()

    for pk, brief, metadata in tqdm(
        item_qs.values_list("pk", "brief", "metadata").iterator(chunk_size=batch_size),
        desc="fix_legacy_brief items",
    ):
        new_brief = legacy_text(brief) or ""
        new_metadata = copy.deepcopy(metadata)
        if isinstance(new_metadata, dict):
            normalize_legacy_text_metadata(new_metadata)
        if new_brief != brief:
            orphan = as_orphan(pk)
            if orphan:
                orphans.append(orphan)
                continue
        if new_brief == brief and new_metadata == metadata:
            continue
        if dry_run and item_updated < 20:
            logger.info(f"dry run item {pk}: brief {brief!r} -> {new_brief!r}")
        item_pending.append(Item(pk=pk, brief=new_brief, metadata=new_metadata))
        item_updated += 1
        if len(item_pending) >= batch_size:
            flush_items()
    flush_items()

    if delete_orphans and not dry_run:
        for item in orphans:
            item.delete()
    if orphans:
        logger.warning(
            "fix_legacy_brief orphans (no resource, no journal): "
            + ", ".join(f"{i.pk}:{i.uuid}" for i in orphans[:50])
            + (" ..." if len(orphans) > 50 else "")
        )

    verb = "would be updated" if dry_run else "updated"
    orphan_verb = (
        "soft-deleted" if delete_orphans and not dry_run else "found (use --yes)"
    )
    logger.warning(
        f"fix_legacy_brief finished. {res_updated} resources and {item_updated} "
        f"items {verb}, {reindexed} docs reindexed, {len(orphans)} orphans "
        f"{orphan_verb}."
    )


def backfill_edition_dates_20261201(batch_size: int = 500) -> None:
    """Convert only Edition date keys, locking one batch of item rows at a time."""
    from typing import cast

    from django.db import transaction

    from catalog.models import Edition, Item
    from catalog.models.book import edition_publication_date
    from catalog.search import CatalogIndex

    rows = cast(models.QuerySet[Item], Item.objects.non_polymorphic()).filter(
        pk__in=Edition.objects.values("pk"),
        metadata__has_any_keys=["pub_year", "pub_month"],
    )
    last_pk = 0
    unresolved = 0
    while True:
        with transaction.atomic():
            batch = list(
                rows.filter(pk__gt=last_pk)
                .only("pk", "metadata")
                .order_by("pk")
                .select_for_update()[:batch_size]
            )
            if not batch:
                break
            changed = []
            for item in batch:
                md = item.metadata
                assert isinstance(md, dict)  # selected by metadata__has_any_keys
                date = edition_publication_date(md)
                if date:
                    md["release_date"] = date
                elif md.get("pub_year") is not None or md.get("pub_month") is not None:
                    # Keep unrepresentable source data available for review.
                    unresolved += 1
                    continue
                md.pop("pub_year", None)
                md.pop("pub_month", None)
                changed.append(item)
            if changed:
                Item.objects.bulk_update(changed, ["metadata"])
                CatalogIndex.enqueue_replace_items([item.pk for item in changed])
            last_pk = batch[-1].pk
    if unresolved:
        logger.warning(
            "Retained legacy publication dates on %d editions with no valid year",
            unresolved,
        )
