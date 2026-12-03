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
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.core.cache import cache
from django.db.models import Q, QuerySet
from django.utils import timezone

from common.models import BaseJob

from .index import Index

logger = logging.getLogger(__name__)

# (edited_time, pk) of the last row processed; a scan continues after it
Cursor = tuple[datetime, int]

# called with a label and the number of rows in each processed batch
Progress = Callable[[str, int], object]


class EditedScan:
    """Iterate rows in (edited_time, pk) order, in batches, from a cursor.

    Keyset paging keeps each batch query cheap with an index on
    edited_time, and it does not skip or repeat rows that share an
    edited_time across a batch boundary. Each batch is a list of
    ``(edited_time, pk, *fields)`` tuples. When the scan stops, ``cursor``
    is the last row processed, or None if the scan reached the end.
    """

    def __init__(
        self,
        qs: QuerySet,
        start: Cursor,
        fields: tuple[str, ...] = (),
        batch_size: int = 1000,
        max_rows: int | None = None,
    ):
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
                yield rows
                self.rows += len(rows)
                self.cursor = (rows[-1][0], rows[-1][1])
            if len(rows) < limit:
                self.cursor = None


@dataclass
class CatchupResult:
    counts: Counter[str] = field(default_factory=Counter)
    # per scanned model: where its scan stopped, or None if it reached the end
    cursors: dict[str, Cursor | None] = field(default_factory=dict)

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
    overlap a little. The cursors are saved only if the index was healthy
    before and after the run: writes during an outage fail without an
    error, so the next run covers that time again. A cursor older than
    MAX_LOOKBACK is moved up to it, with a warning to run idx-catchup.
    Each model gets at most MAX_ROWS rows per run, oldest first; a run that
    stops at that limit saves where it stopped, and the next run continues
    from there.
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
        return cls.INTERVAL

    @classmethod
    def cache_key(cls) -> str:
        return f"index_catchup:{cls.__name__}"

    def get_index(self) -> Index:
        raise NotImplementedError

    def catchup(self, cursors: Mapping[str, Cursor]) -> CatchupResult:
        raise NotImplementedError

    def start_cursors(self, now: datetime) -> dict[str, Cursor]:
        saved: dict[str, Cursor] = cache.get(self.cache_key()) or {}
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
        index = self.get_index()
        if not index_is_healthy(index):
            logger.warning(f"{name} skipped: index is not available")
            return
        now = timezone.now()
        result = self.catchup(self.start_cursors(now))
        if not index_is_healthy(index):
            logger.warning(f"{name}: index failed during the run, will retry")
            return
        cache.set(
            self.cache_key(),
            {k: v or (now, 0) for k, v in result.cursors.items()},
            timeout=None,
        )
        if result.complete:
            logger.info(f"{name} finished: {result.summary()}")
        else:
            behind = [k for k, v in result.cursors.items() if v]
            logger.warning(
                f"{name} stopped at {self.MAX_ROWS} rows for {', '.join(behind)}, "
                f"the next run continues: {result.summary()}"
            )
