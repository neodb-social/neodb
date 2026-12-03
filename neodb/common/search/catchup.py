"""Re-index rows by edited_time, so the search indexes heal by themselves.

Index writes run inline or in RQ jobs, and Index.replace_docs() and
delete_docs() log Typesense errors and continue. A write lost while
Typesense is down, or an RQ job that is dropped, leaves the index behind
the database, and nothing retries it. The catch-up jobs scan the rows
edited since their last good run and write them to the index again.

A catch-up does not see rows that are hard-deleted, or rows that were
never written with a new edited_time; `journal idx-sync` repairs those.
"""

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import InterfaceError, OperationalError
from django.db.models import Q, QuerySet
from django.utils import timezone
from rq.timeouts import JobTimeoutException

from common.models import BaseJob

from .index import Index

logger = logging.getLogger(__name__)

# Errors that the per-row handlers pass on: the job timeout, and a lost
# database connection, which says nothing about the rows. Other errors in a
# row are logged and the row is skipped, since a retry would fail the same
# way and stop every later row from being indexed.
RETRY_LATER = (JobTimeoutException, OperationalError, InterfaceError)

# (edited_time, pk) of the last row processed; a scan continues after it
Cursor = tuple[datetime, int]

# called with a label and the number of rows in each processed batch
Progress = Callable[[str, int], object]

# called with a model name and its cursor after each batch, and with None
# when its scan reached the end; returns False to stop the catch-up
Checkpoint = Callable[[str, Cursor | None], bool]


class EditedScan:
    """Iterate rows in (edited_time, pk) order, in batches, from a cursor.

    Keyset paging keeps each batch query cheap with an index on
    edited_time, and it does not skip or repeat rows that share an
    edited_time across a batch boundary. Each batch is a list of
    ``(edited_time, pk, *fields)`` tuples. While a batch is processed,
    ``cursor`` is its last row. When the scan stops, ``cursor`` is the last
    row processed, or None if the scan reached the end.
    """

    def __init__(
        self,
        qs: QuerySet,
        start: Cursor,
        fields: tuple[str, ...] = (),
        batch_size: int = 1000,
        max_rows: int | None = None,
    ):
        if batch_size < 1:
            raise ValueError(f"batch size must be positive, not {batch_size}")
        self.qs = qs
        self.cursor: Cursor | None = start
        self.fields = fields
        self.batch_size = batch_size
        self.max_rows = max_rows
        self.rows = 0

    def __iter__(self) -> Iterator[list[tuple[Any, ...]]]:
        while self.cursor is not None:
            limit = self.batch_size
            if self.max_rows is not None:
                limit = min(limit, self.max_rows - self.rows)
                if limit <= 0:
                    return
            ts, pk = self.cursor
            rows = list(
                self.qs.filter(edited_time__gte=ts)
                .filter(Q(edited_time__gt=ts) | Q(pk__gt=pk))
                .order_by("edited_time", "pk")
                .values_list("edited_time", "pk", *self.fields)[:limit]
            )
            if rows:
                self.rows += len(rows)
                self.cursor = (rows[-1][0], rows[-1][1])
                yield rows
            if len(rows) < limit:
                self.cursor = None

    def process(
        self,
        name: str,
        handle: Callable[[list[tuple[Any, ...]]], object],
        checkpoint: Checkpoint | None = None,
        indexes: Iterable[Index] = (),
    ) -> bool:
        """Call handle() with each batch, and checkpoint() after it.

        With a checkpoint, a batch in which a write to one of the indexes
        failed stops the scan before its checkpoint, so it is not recorded
        as done. Returns False if the scan stopped this way.
        """
        indexes = list(indexes)
        for rows in self:
            failures = sum(i.write_failures for i in indexes)
            handle(rows)
            if not checkpoint:
                continue
            if sum(i.write_failures for i in indexes) > failures:
                logger.warning(f"{name}: index writes failed, stopping")
                return False
            if not checkpoint(name, self.cursor):
                return False
        return not checkpoint or checkpoint(name, self.cursor)


@dataclass
class CatchupResult:
    counts: Counter[str] = field(default_factory=Counter)
    # per scanned model: where its scan stopped, or None if it reached the end
    cursors: dict[str, Cursor | None] = field(default_factory=dict)
    # a checkpoint stopped the catch-up before the end
    stopped: bool = False

    @property
    def complete(self) -> bool:
        return all(c is None for c in self.cursors.values())

    def summary(self) -> str:
        # errors last
        counts = sorted(self.counts.items(), key=lambda kv: kv[0] == "errors")
        return ", ".join(f"{v} {k}" for k, v in counts) or "nothing"


def index_is_healthy(index: Index) -> bool:
    try:
        index.check()
        return True
    except Exception as e:
        logger.warning(f"{index.name} index is not available: {e}")
        return False


class IndexCatchupJob(BaseJob):
    """Re-index rows edited since the last good run.

    For each model, a cursor in the cache records how far the last run got.
    A run starts at the cursor, or LOOKBACK ago if that is earlier, so runs
    overlap a little. A cursor older than MAX_LOOKBACK is moved up to it,
    with a warning to run idx-catchup.

    Writes during an outage fail without an error, so the run checks the
    index before it starts and after each batch. It saves the cursor only
    after a good check, and stops at the first bad one; the next run covers
    the rest again. Saving after each batch also keeps the progress of a
    run that the job timeout stops. Each model gets at most MAX_ROWS rows
    per run, oldest first, and the next run continues from where it
    stopped.
    """

    INTERVAL = timedelta(hours=1)
    LOOKBACK = timedelta(hours=2)
    MAX_LOOKBACK = timedelta(days=7)
    BATCH_SIZE = 1000
    MAX_ROWS = 50_000

    # names of the scanned models, the keys of CatchupResult.cursors
    model_names: list[str] = []

    @classmethod
    def get_interval(cls) -> timedelta:
        if not settings.SEARCH_BACKEND:
            return timedelta(0)
        return cls.INTERVAL

    @classmethod
    def cache_key(cls) -> str:
        return f"index_catchup:{cls.__name__}"

    def get_index(self) -> Index:
        raise NotImplementedError

    def catchup(
        self, cursors: Mapping[str, Cursor], checkpoint: Checkpoint
    ) -> CatchupResult:
        raise NotImplementedError

    def start_cursors(
        self, now: datetime, saved: Mapping[str, Cursor]
    ) -> dict[str, Cursor]:
        floor = now - self.LOOKBACK
        oldest = now - self.MAX_LOOKBACK
        cursors: dict[str, Cursor] = {}
        for name in self.model_names:
            cursor = saved.get(name)
            if cursor is None or cursor[0] > floor:
                cursor = (floor, 0)
            elif cursor[0] < oldest:
                logger.warning(
                    f"{self.__class__.__name__}: {name} last indexed up to "
                    f"{cursor[0]}, which is more than {self.MAX_LOOKBACK} ago; "
                    "run idx-catchup to cover the time before "
                    f"{oldest}"
                )
                cursor = (oldest, 0)
            cursors[name] = cursor
        return cursors

    def run(self) -> None:
        name = self.__class__.__name__
        now = timezone.now()
        saved: dict[str, Cursor] = cache.get(self.cache_key()) or {}
        cursors = self.start_cursors(now, saved)
        missing = {k: v for k, v in cursors.items() if k not in saved}
        if missing:
            # record where a first run starts even if it cannot run now, so
            # an outage from the start is covered when the index is back
            cache.set(self.cache_key(), {**saved, **missing}, timeout=None)
        index = self.get_index()
        if not index_is_healthy(index):
            logger.warning(f"{name} skipped: index is not available")
            return
        saved = dict(cursors)

        def checkpoint(model: str, cursor: Cursor | None) -> bool:
            if not index_is_healthy(index):
                return False
            saved[model] = cursor or (now, 0)
            cache.set(self.cache_key(), saved, timeout=None)
            return True

        result = self.catchup(cursors, checkpoint)
        if result.stopped:
            logger.warning(
                f"{name} stopped: index writes failed, the next run "
                f"continues after the last good batch: {result.summary()}"
            )
        elif result.complete:
            logger.info(f"{name} finished: {result.summary()}")
        else:
            behind = [k for k, v in result.cursors.items() if v]
            logger.warning(
                f"{name} stopped at {self.MAX_ROWS} rows for {', '.join(behind)}, "
                f"the next run continues: {result.summary()}"
            )
