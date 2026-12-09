from typing import Callable

import pytest
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext

from catalog.models import Movie, Place
from journal.models import Checkin, Mark, Piece, ShelfType
from journal.search import JournalIndex
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")


def _count(save: Callable[[], None]) -> tuple[int, int]:
    """All queries over both connections, and those that read check-ins."""
    with (
        CaptureQueriesContext(connection) as q,
        CaptureQueriesContext(connections["takahe"]) as t,
    ):
        save()
    checkin = [x for x in q.captured_queries if "journal_checkin" in x["sql"]]
    return len(q) + len(t), len(checkin)


def test_mark_save_without_a_place_query_count():
    """Before check-ins, these saves took 85, 68 and 74 queries (measured on
    the base commit of the branch). A mark with no place now pays one read
    of its visits in update_for_source, and one when a comment save indexes
    the mark through an instance of its own; the post and the index of the
    mark read the visit cached by update_for_source."""
    user = User.register(email="mark-count@example.com", username="markcount")
    movies = [
        Movie.objects.create(localized_title=[{"lang": "en", "text": f"M{i}"}])
        for i in range(3)
    ]
    # warm up the caches of the first save
    Mark(user.identity, movies[0]).update(ShelfType.COMPLETE, "c", 8, [], 0)
    new = _count(
        lambda: Mark(user.identity, movies[1]).update(ShelfType.COMPLETE, "c", 8, [], 0)
    )
    edit = _count(
        lambda: Mark(user.identity, movies[1]).update(
            ShelfType.COMPLETE, "c2", 7, [], 0
        )
    )
    wish = _count(
        lambda: Mark(user.identity, movies[2]).update(
            ShelfType.WISHLIST, "w", None, [], 0
        )
    )
    print(f"mark save queries (all, check-in): new {new}, edit {edit}, wish {wish}")
    assert (new[1], edit[1], wish[1]) == (2, 2, 1)


def _marks_at_a_place(tag: str, n: int) -> tuple[list[Movie], Place]:
    user = User.register(email=f"{tag}@example.com", username=tag)
    place = Place.objects.create(localized_title=[{"lang": "en", "text": "Rex"}])
    movies = [
        Movie.objects.create(localized_title=[{"lang": "en", "text": f"M{i}"}])
        for i in range(n)
    ]
    for movie in movies:
        Mark(user.identity, movie).update(
            ShelfType.COMPLETE, "", None, [], 0, place=place
        )
    return movies, place


def _pieces(movies: list[Movie]) -> list[Piece]:
    return list(Piece.objects.filter(shelfmember__item__in=movies))


def test_reindex_reads_the_visits_at_once():
    few = _marks_at_a_place("markidxa", 3)
    many = _marks_at_a_place("markidxb", 6)
    Checkin.prefetch_embedded(_pieces(few[0]))  # warm up the content types
    counts = []
    for movies, place in (few, many):
        pieces = _pieces(movies)
        with CaptureQueriesContext(connection) as q:
            Checkin.prefetch_embedded(pieces)
        counts.append(len(q))
        with CaptureQueriesContext(connection) as q:
            visits = [p.embedded_checkin for p in pieces]  # type: ignore
        assert len(q) == 0
        assert len(visits) == len(movies)
        assert all(c and c.item == place for c in visits)
        # the reindex of the marks reads the visits once
        with CaptureQueriesContext(connection) as q:
            docs = JournalIndex.pieces_to_docs(_pieces(movies))
        checkin = [x for x in q.captured_queries if "journal_checkin" in x["sql"]]
        assert len(checkin) == 1
        assert all("Checkin" in d["piece_class"] for d in docs)
    assert counts[0] == counts[1]
