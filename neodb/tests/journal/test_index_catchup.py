from datetime import timedelta
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.db.models import QuerySet
from django.utils import timezone

from catalog.models import Edition
from journal.jobs.index_catchup import INDEXABLE_PIECE_CLASSES, JournalIndexCatchup
from journal.models import Comment, Mark, ShelfMember, ShelfType
from journal.search import JournalIndex
from users.models import User


@pytest.mark.django_db(databases="__all__")
class TestJournalIndexCatchup:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        cache.delete(JournalIndexCatchup.cache_key())
        self.index = JournalIndex.instance()
        self.index.delete_all()
        self.book = Edition.objects.create(title="Hyperion")
        self.old_book = Edition.objects.create(title="Andymion")
        self.user = User.register(email="x@y.com", username="userx")
        self.identity = self.user.identity
        Mark(self.identity, self.book).update(
            ShelfType.WISHLIST, "a gentle comment", 9, ["Sci-Fi"], 0
        )
        Mark(self.identity, self.old_book).update(
            ShelfType.COMPLETE, "an old comment", 8, [], 0
        )
        old = Mark(self.identity, self.old_book).shelfmember
        assert old is not None
        QuerySet(ShelfMember).filter(pk=old.pk).update(
            edited_time=timezone.now() - timedelta(hours=48)
        )
        self.old_doc_id = str(old.latest_post_id)
        yield
        cache.delete(JournalIndexCatchup.cache_key())

    def doc_ids(self) -> set[str]:
        ids = self.index.get_doc_ids_by_owner(self.identity.pk)
        assert ids is not None
        return ids

    def test_job_restores_lost_docs_of_recent_edits(self):
        before = self.doc_ids()
        assert self.old_doc_id in before
        self.index.delete_by_owner([self.identity.pk])
        assert self.doc_ids() == set()

        JournalIndexCatchup().run()

        assert self.doc_ids() == before - {self.old_doc_id}
        saved = cache.get(JournalIndexCatchup.cache_key())
        assert set(saved) == {cls.__name__ for cls in INDEXABLE_PIECE_CLASSES}

    def test_job_drops_doc_of_piece_without_one(self):
        # a comment with a mark is indexed within the mark's doc
        comment = Comment.objects.get(owner=self.identity, item=self.book)
        stale = {
            "id": f"p{comment.pk}",
            "piece_id": [comment.pk],
            "piece_class": ["Comment"],
            "content": ["stale comment doc"],
            "created": 1700000000,
            "owner_id": self.identity.pk,
            "visibility": 0,
        }
        before = self.doc_ids()
        assert self.index.insert_docs([stale]) == 1

        JournalIndexCatchup().run()

        assert self.doc_ids() == before

    def test_command_restores_lost_docs(self):
        before = self.doc_ids()
        self.index.delete_by_owner([self.identity.pk])
        out = StringIO()

        call_command("journal", "idx-catchup", "--hour", "1", stdout=out)

        assert self.doc_ids() == before - {self.old_doc_id}
        assert "1 ShelfMember" in out.getvalue()
