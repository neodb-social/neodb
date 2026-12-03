import logging
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import OperationalError
from django.db.models import QuerySet
from django.test import override_settings
from django.utils import timezone

from catalog.jobs.index_catchup import CatalogIndexCatchup, _replace_items
from catalog.models import CreditRole, Item, ItemCredit, Movie, People, PeopleType
from catalog.search import CatalogIndex, PeopleIndex
from common.models import JobManager
from common.search.catchup import EditedScan


def _replaced_ids(mock_replace_docs: MagicMock) -> set[int]:
    return {int(d["id"]) for c in mock_replace_docs.call_args_list for d in c.args[0]}


def _deleted_ids(mock_delete_docs: MagicMock) -> set[int]:
    ids: set[int] = set()
    for c in mock_delete_docs.call_args_list:
        v = c.args[1]
        ids |= {int(x) for x in v} if isinstance(v, (set, list)) else {int(v)}
    return ids


def _age(hours: float, *items: Item) -> None:
    Item.objects.filter(pk__in=[i.pk for i in items]).update(
        edited_time=timezone.now() - timedelta(hours=hours)
    )


def test_jobs_are_registered():
    assert JobManager.get("CatalogIndexCatchup") is CatalogIndexCatchup
    assert JobManager.get("JournalIndexCatchup").get_interval() == timedelta(hours=1)


def test_jobs_are_off_without_search_backend():
    with override_settings(SEARCH_BACKEND=None):
        assert CatalogIndexCatchup.get_interval() == timedelta(0)


def test_import_errors_that_may_pass_later_count_as_write_failures():
    index = CatalogIndex.instance()
    before = index.write_failures
    index._record_import_failures(
        "replace",
        [
            {"success": True},
            {"success": False, "error": "bad field", "code": 400},
            {"success": False, "error": "not ready", "code": 503},
            {"success": False, "error": "too many requests", "code": 429},
        ],
    )
    assert index.write_failures == before + 2


def test_lost_database_connection_is_not_skipped_as_a_bad_row():
    index = MagicMock()
    index.replace_items.side_effect = OperationalError("connection lost")
    with pytest.raises(OperationalError):
        _replace_items(index, [1, 2])
    index.replace_items.assert_called_once_with([1, 2])


def test_bad_row_is_skipped_and_counted():
    index = MagicMock()
    index.replace_items.side_effect = [ValueError("bad"), None, ValueError("bad")]
    assert _replace_items(index, [1, 2]) == 1


@pytest.mark.django_db(databases="__all__")
class TestEditedScan:
    def test_keyset_does_not_skip_or_repeat_equal_times(self):
        movies = [Movie.objects.create(title=f"M{i}") for i in range(5)]
        same = timezone.now() - timedelta(minutes=5)
        Item.objects.filter(pk__in=[m.pk for m in movies]).update(edited_time=same)
        start = (same - timedelta(seconds=1), 0)

        scan = EditedScan(QuerySet(Item), start, batch_size=2)
        seen = [pk for rows in scan for _, pk in rows]

        assert seen == sorted(m.pk for m in movies)
        assert scan.cursor is None

    def test_batch_size_must_be_positive(self):
        with pytest.raises(ValueError):
            EditedScan(QuerySet(Item), (timezone.now(), 0), batch_size=0)

    def test_max_rows_stops_with_cursor_and_resumes(self):
        movies = [Movie.objects.create(title=f"M{i}") for i in range(5)]
        same = timezone.now() - timedelta(minutes=5)
        Item.objects.filter(pk__in=[m.pk for m in movies]).update(edited_time=same)
        pks = sorted(m.pk for m in movies)
        start = (same - timedelta(seconds=1), 0)

        first = EditedScan(QuerySet(Item), start, batch_size=2, max_rows=3)
        seen = [pk for rows in first for _, pk in rows]
        assert seen == pks[:3]
        assert first.cursor == (same, pks[2])

        assert first.cursor is not None
        rest = EditedScan(QuerySet(Item), first.cursor, batch_size=2)
        assert [pk for rows in rest for _, pk in rows] == pks[3:]


@pytest.mark.django_db(databases="__all__")
class TestCatalogIndexCatchup:
    @pytest.fixture(autouse=True)
    def mock_index(self, isolated_cache):
        with (
            patch.object(CatalogIndex, "replace_docs") as self.replace_docs,
            patch.object(CatalogIndex, "delete_docs") as self.delete_docs,
            patch.object(PeopleIndex, "replace_docs") as self.people_replace_docs,
            patch.object(PeopleIndex, "delete_docs") as self.people_delete_docs,
            patch(
                "common.search.catchup.index_is_healthy", return_value=True
            ) as self.healthy,
        ):
            yield

    def _run(self) -> None:
        for m in (
            self.replace_docs,
            self.delete_docs,
            self.people_replace_docs,
            self.people_delete_docs,
        ):
            m.reset_mock()
        CatalogIndexCatchup().run()

    def _saved(self):
        return cache.get(CatalogIndexCatchup.cache_key())

    def test_indexes_recent_edits_and_saves_cursor(self):
        recent = Movie.objects.create(title="Recent")
        gone = Movie.objects.create(title="Gone")
        gone.delete()
        old = Movie.objects.create(title="Old")
        _age(48, old)
        before = timezone.now()

        self._run()

        assert recent.pk in _replaced_ids(self.replace_docs)
        assert gone.pk in _deleted_ids(self.delete_docs)
        assert old.pk not in _replaced_ids(self.replace_docs)
        saved = self._saved()
        assert saved["Item"][0] >= before

    def test_refreshes_credited_people(self):
        person = People.objects.create(
            metadata={"localized_name": [{"lang": "en", "text": "Credited"}]},
            people_type=PeopleType.PERSON,
        )
        movie = Movie.objects.create(title="Edited")
        ItemCredit.objects.create(
            item=movie, person=person, role=CreditRole.Director, name="Credited"
        )
        _age(48, person)

        self._run()

        assert _replaced_ids(self.people_replace_docs) == {person.pk}
        assert person.pk not in _replaced_ids(self.replace_docs)

    def test_unhealthy_first_run_records_where_to_start(self):
        Movie.objects.create(title="Recent")
        self.healthy.return_value = False
        before = timezone.now()

        self._run()

        self.replace_docs.assert_not_called()
        ts, pk = self._saved()["Item"]
        assert pk == 0
        assert before - timedelta(hours=2, minutes=1) < ts < before

        # the next run starts there, not two hours before itself
        self._run()
        assert self._saved()["Item"] == (ts, 0)

    def test_index_failing_during_run_keeps_cursor(self):
        recent = Movie.objects.create(title="Recent")
        start = (timezone.now() - timedelta(hours=6), 0)
        cache.set(CatalogIndexCatchup.cache_key(), {"Item": start})
        self.healthy.side_effect = [True, False]

        self._run()

        assert recent.pk in _replaced_ids(self.replace_docs)
        assert self._saved() == {"Item": start}

    def test_failed_write_is_not_checkpointed(self, monkeypatch):
        monkeypatch.setattr(CatalogIndexCatchup, "BATCH_SIZE", 1)
        movies = sorted(
            (Movie.objects.create(title=f"M{i}") for i in range(3)),
            key=lambda m: m.pk,
        )
        _age(5, *movies)
        movies[0].refresh_from_db()
        cache.set(
            CatalogIndexCatchup.cache_key(),
            {"Item": (timezone.now() - timedelta(hours=6), 0)},
        )
        index = CatalogIndex.instance()
        calls = []

        def replace_docs(docs):
            calls.append(docs)
            if len(calls) == 2:
                # what replace_docs() records when Typesense refuses a write
                index.write_failures += 1
            return len(docs)

        self.replace_docs.side_effect = replace_docs

        self._run()

        assert self._saved()["Item"] == (movies[0].edited_time, movies[0].pk)

    def test_progress_is_saved_after_each_good_batch(self, monkeypatch):
        monkeypatch.setattr(CatalogIndexCatchup, "BATCH_SIZE", 1)
        movies = [Movie.objects.create(title=f"M{i}") for i in range(3)]
        _age(5, *movies)
        first = min(movies, key=lambda m: m.pk)
        first.refresh_from_db()
        cache.set(
            CatalogIndexCatchup.cache_key(),
            {"Item": (timezone.now() - timedelta(hours=6), 0)},
        )
        # good before the run and after the first batch, then gone
        self.healthy.side_effect = [True, True, False]

        self._run()

        assert self._saved()["Item"] == (first.edited_time, first.pk)

        self.healthy.side_effect = None
        self._run()
        assert {m.pk for m in movies} - {first.pk} <= _replaced_ids(self.replace_docs)
        assert self._saved()["Item"][0] > timezone.now() - timedelta(minutes=1)

    def test_resumes_from_cursor_older_than_lookback(self):
        missed = Movie.objects.create(title="Missed during an outage")
        _age(5, missed)

        self._run()
        assert missed.pk not in _replaced_ids(self.replace_docs)

        cache.set(
            CatalogIndexCatchup.cache_key(),
            {"Item": (timezone.now() - timedelta(hours=10), 0)},
        )
        self._run()
        assert missed.pk in _replaced_ids(self.replace_docs)

    def test_cursor_is_clamped_to_max_lookback(self, caplog):
        too_old = Movie.objects.create(title="Too old")
        _age(24 * 10, too_old)
        recent_enough = Movie.objects.create(title="Recent enough")
        _age(24 * 3, recent_enough)
        cache.set(
            CatalogIndexCatchup.cache_key(),
            {"Item": (timezone.now() - timedelta(days=30), 0)},
        )

        with caplog.at_level(logging.WARNING):
            self._run()

        replaced = _replaced_ids(self.replace_docs)
        assert recent_enough.pk in replaced
        assert too_old.pk not in replaced
        assert "run idx-catchup" in caplog.text

    def test_row_cap_saves_progress_for_next_run(self, monkeypatch):
        monkeypatch.setattr(CatalogIndexCatchup, "MAX_ROWS", 2)
        monkeypatch.setattr(CatalogIndexCatchup, "BATCH_SIZE", 1)
        movies = [Movie.objects.create(title=f"M{i}") for i in range(3)]
        # older than the lookback, so the second run reaches the third movie
        # only by continuing from the saved cursor
        _age(5, *movies)
        cache.set(
            CatalogIndexCatchup.cache_key(),
            {"Item": (timezone.now() - timedelta(hours=6), 0)},
        )

        self._run()
        first = _replaced_ids(self.replace_docs)
        saved = self._saved()["Item"]
        assert saved[1] in first
        assert saved[0] < timezone.now() - timedelta(hours=4)

        self._run()
        second = _replaced_ids(self.replace_docs)
        assert {m.pk for m in movies} <= first | second
        assert self._saved()["Item"][0] > timezone.now() - timedelta(minutes=1)
