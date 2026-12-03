import logging
from collections.abc import Mapping
from datetime import datetime
from itertools import batched

from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet
from rq.timeouts import JobTimeoutException

from catalog.models import Item, ItemCredit, People
from catalog.search import CatalogIndex, PeopleIndex
from common.models import JobManager
from common.search.catchup import (
    CatchupResult,
    Checkpoint,
    Cursor,
    EditedScan,
    IndexCatchupJob,
    Progress,
)

logger = logging.getLogger(__name__)


def _replace_items(index: CatalogIndex, item_ids: list[int]) -> int:
    """Replace the docs of the items; returns the number of items that failed."""
    try:
        index.replace_items(item_ids)
        return 0
    except JobTimeoutException:
        raise
    except Exception:
        # find the items that fail, so the rest of the batch is still written
        errors = 0
        for item_id in item_ids:
            try:
                index.replace_items([item_id])
            except JobTimeoutException:
                raise
            except Exception as e:
                errors += 1
                logger.error(f"Error updating index for item {item_id}: {e}")
        return errors


def catchup_catalog_index(
    since: datetime,
    *,
    cursors: Mapping[str, Cursor] | None = None,
    batch_size: int = 1000,
    max_rows: int | None = None,
    progress: Progress | None = None,
    checkpoint: Checkpoint | None = None,
) -> CatchupResult:
    """Update the catalog and people indexes for items edited since a time.

    Deleted and merged items are included: soft delete and merge both save,
    and the replace drops their docs. The credit_count in a people doc
    changes when credits are linked or moved, which saves neither the person
    nor any timestamped row, so people credited on the edited items, and
    people that took over credits from a merged person, are refreshed too.

    The scan starts at ``cursors["Item"]`` if given, else at ``since``.
    """
    index = CatalogIndex.instance()
    people_index = PeopleIndex.instance()
    people_ct_id = ContentType.objects.get_for_model(People).pk
    result = CatchupResult()
    start = (cursors or {}).get("Item") or (since, 0)
    scan = EditedScan(
        QuerySet(Item),
        start,
        ("polymorphic_ctype_id", "is_deleted", "merged_to_item_id"),
        batch_size=batch_size,
        max_rows=max_rows,
    )

    def handle(rows: list[tuple]) -> None:
        item_ids: list[int] = []
        people_ids: list[int] = []
        merge_targets: set[int] = set()
        for _, pk, ctype_id, is_deleted, merged_to in rows:
            if ctype_id == people_ct_id:
                people_ids.append(pk)
                if merged_to:
                    merge_targets.add(merged_to)
            else:
                item_ids.append(pk)
            result.counts["removed" if is_deleted or merged_to else "indexed"] += 1
        if item_ids:
            result.counts["errors"] += _replace_items(index, item_ids)
        credited = set(
            ItemCredit.objects.filter(
                item_id__in=item_ids, person__isnull=False
            ).values_list("person_id", flat=True)
        )
        refresh = sorted((credited | merge_targets) - set(people_ids))
        result.counts["people refreshed"] += len(refresh)
        for chunk in batched(people_ids + refresh, batch_size):
            try:
                people_index.replace_people(list(chunk))
            except JobTimeoutException:
                raise
            except Exception as e:
                result.counts["errors"] += len(chunk)
                logger.error(f"Error updating people index: {e}")
        if progress:
            progress("items", len(rows))

    result.stopped = not scan.process(
        "Item", handle, checkpoint, indexes=[index, people_index]
    )
    result.cursors["Item"] = scan.cursor
    return result


@JobManager.register
class CatalogIndexCatchup(IndexCatchupJob):
    """Re-index catalog items and people edited since the last good run."""

    model_names = ["Item"]

    def get_index(self) -> CatalogIndex:
        return CatalogIndex.instance()

    def catchup(
        self, cursors: Mapping[str, Cursor], checkpoint: Checkpoint
    ) -> CatchupResult:
        return catchup_catalog_index(
            cursors["Item"][0],
            cursors=cursors,
            batch_size=self.BATCH_SIZE,
            max_rows=self.MAX_ROWS,
            checkpoint=checkpoint,
        )
