import logging
from collections.abc import Mapping
from datetime import datetime
from functools import reduce
from operator import or_

from django.db.models import Q, QuerySet

from common.models import JobManager
from common.search.catchup import (
    CatchupResult,
    Checkpoint,
    Cursor,
    EditedScan,
    IndexCatchupJob,
    RETRY_LATER,
    Progress,
)
from journal.models import (
    Article,
    Collection,
    Comment,
    Note,
    Piece,
    Review,
    ShelfMember,
)
from journal.search import JournalIndex
from users.models import APIdentity

logger = logging.getLogger(__name__)

# Piece classes whose to_indexable_doc() may produce a doc of its own; the
# others (Rating, Tag, TagMember, Shelf, CollectionMember, FeaturedCollection,
# Debris) always return {} and are never indexed individually.
INDEXABLE_PIECE_CLASSES: list[type[Piece]] = [
    ShelfMember,
    Comment,
    Review,
    Collection,
    Note,
    Article,
]


def _replace_pieces(index: JournalIndex, piece_ids: list[int]) -> int:
    """Replace the docs of the pieces; returns the number of pieces that failed."""
    try:
        index.replace_pieces(piece_ids)
        return 0
    except RETRY_LATER:
        raise
    except Exception:
        # find the pieces that fail, so the rest of the batch is still written
        errors = 0
        for piece_id in piece_ids:
            try:
                index.replace_pieces([piece_id])
            except RETRY_LATER:
                raise
            except Exception as e:
                errors += 1
                logger.error(f"Error updating index for piece {piece_id}: {e}")
        return errors


def _inactive_owners(owner_ids: set[int]) -> set[int]:
    return set(
        APIdentity.objects.filter(pk__in=owner_ids)
        .exclude(APIdentity.active_q())
        .values_list("pk", flat=True)
    )


def _sibling_marks(pairs: set[tuple[int, int]]) -> list[int]:
    """Ids of the marks with these (owner_id, item_id) pairs."""
    if not pairs:
        return []
    # one condition per pair, so the (owner, item) unique index finds each
    # mark; two IN lists would match every owner and item combination
    match = reduce(or_, (Q(owner_id=o, item_id=i) for o, i in pairs))
    return list(QuerySet(ShelfMember).filter(match).values_list("pk", flat=True))


def catchup_journal_index(
    since: datetime,
    *,
    cursors: Mapping[str, Cursor] | None = None,
    batch_size: int = 1000,
    max_rows: int | None = None,
    progress: Progress | None = None,
    checkpoint: Checkpoint | None = None,
) -> CatchupResult:
    """Update the journal index for pieces edited since a time.

    replace_pieces() also drops the doc of a piece that no longer has one.
    A comment with a mark is indexed within the mark's doc, so the mark of
    an edited comment is refreshed too. Pieces of deactivated identities are
    skipped, as idx-sync purges their docs. Each class is scanned from
    ``cursors[class name]`` if given, else from ``since``. Posts without a
    piece are not covered; `journal idx-sync` adds those.
    """
    index = JournalIndex.instance()
    result = CatchupResult()
    for cls in INDEXABLE_PIECE_CLASSES:
        name = cls.__name__
        start = (cursors or {}).get(name) or (since, 0)
        fields = ("owner_id", "item_id") if cls is Comment else ("owner_id",)
        # a plain QuerySet: the ShelfMember manager adds subqueries and a join
        scan = EditedScan(
            QuerySet(cls), start, fields, batch_size=batch_size, max_rows=max_rows
        )

        def handle(rows: list[tuple], name: str = name) -> None:
            inactive = _inactive_owners({r[2] for r in rows})
            kept = [r for r in rows if r[2] not in inactive]
            piece_ids = [r[1] for r in kept]
            if name == "Comment":
                piece_ids += _sibling_marks({(r[2], r[3]) for r in kept})
            result.counts[name] += len(kept)
            if len(kept) < len(rows):
                result.counts["skipped (deactivated owner)"] += len(rows) - len(kept)
            if piece_ids:
                result.counts["errors"] += _replace_pieces(index, piece_ids)
            if progress:
                progress(name, len(rows))

        if not scan.process(name, handle, checkpoint, indexes=[index]):
            result.stopped = True
            return result
        result.cursors[name] = scan.cursor
    return result


@JobManager.register
class JournalIndexCatchup(IndexCatchupJob):
    """Re-index journal pieces edited since the last good run."""

    model_names = [cls.__name__ for cls in INDEXABLE_PIECE_CLASSES]

    def get_index(self) -> JournalIndex:
        return JournalIndex.instance()

    def catchup(
        self, cursors: Mapping[str, Cursor], checkpoint: Checkpoint
    ) -> CatchupResult:
        return catchup_journal_index(
            min(c[0] for c in cursors.values()),
            cursors=cursors,
            batch_size=self.BATCH_SIZE,
            max_rows=self.MAX_ROWS,
            checkpoint=checkpoint,
        )
