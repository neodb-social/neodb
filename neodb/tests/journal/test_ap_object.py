from unittest.mock import MagicMock

import pytest

from catalog.models import Edition
from journal.models import (
    Collection,
    Comment,
    Mark,
    Note,
    Piece,
    Rating,
    Review,
    ShelfMember,
    ShelfType,
)
from takahe.ap_handlers import post_created, post_edited
from takahe.utils import Takahe
from users.models import APIdentity, Preference, User


def _make_remote_post(identity_pk: int, post_id: int = 88888) -> MagicMock:
    """Return a mock representing an incoming remote (federated) Takahe post."""
    post = MagicMock()
    post.local = False
    post.visibility = 0  # public in Takahe numeric representation
    post.id = post_id
    post.author_id = identity_pk
    post.summary = None
    post.sensitive = False
    post.attachments.all.return_value = []
    return post


@pytest.mark.django_db(databases="__all__")
class TestApObjectStructure:
    """Verify ap_object properties return the correct structure for each model."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="Test Book")
        self.user = User.register(email="apobj@test.com", username="apobj_user")
        self.identity = self.user.identity

    def test_shelf_member_ap_object(self):
        Mark(self.identity, self.book).update(ShelfType.COMPLETE, visibility=0)
        member = ShelfMember.objects.get(owner=self.identity, item=self.book)
        obj = member.ap_object
        assert obj["type"] == "Status"
        assert obj["status"] == ShelfType.COMPLETE
        assert obj["id"] == member.absolute_url
        assert obj["href"] == member.absolute_url
        assert obj["attributedTo"] == self.identity.actor_uri
        assert obj["withRegardTo"] == self.book.absolute_url
        assert "published" in obj
        assert "updated" in obj

    def test_review_ap_object(self):
        review = Review.update_item_review(
            self.book, self.identity, "Great Book", "Really enjoyed it.", visibility=0
        )
        assert review is not None
        obj = review.ap_object
        assert obj["type"] == "Review"
        assert obj["name"] == "Great Book"
        assert obj["content"] == "Really enjoyed it."
        assert obj["mediaType"] == "text/markdown"
        assert obj["id"] == review.absolute_url
        assert obj["href"] == review.absolute_url
        assert obj["attributedTo"] == self.identity.actor_uri
        assert obj["withRegardTo"] == self.book.absolute_url
        assert "published" in obj
        assert "updated" in obj

    def test_note_ap_object_without_progress(self):
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            content="Some reading notes",
            visibility=0,
        )
        obj = note.ap_object
        assert obj["type"] == "Note"
        assert obj["content"] == "Some reading notes"
        assert obj["name"] is None
        assert obj["title"] is None
        assert obj["sensitive"] is False
        assert obj["id"] == note.absolute_url
        assert obj["href"] == note.absolute_url
        assert obj["attributedTo"] == self.identity.actor_uri
        assert obj["withRegardTo"] == self.book.absolute_url
        assert "progress" not in obj
        assert "published" in obj
        assert "updated" in obj

    def test_note_ap_object_with_progress(self):
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            content="At chapter 5",
            progress_type=Note.ProgressType.CHAPTER,
            progress_value="5",
            visibility=0,
        )
        obj = note.ap_object
        assert obj["type"] == "Note"
        assert "progress" in obj
        progress = obj["progress"]
        assert isinstance(progress, dict)
        assert progress["type"] == Note.ProgressType.CHAPTER
        assert progress["value"] == "5"

    def test_note_ap_object_with_title_and_sensitive(self):
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            title="Spoiler warning",
            content="The ending is ...",
            sensitive=True,
            visibility=0,
        )
        obj = note.ap_object
        # AS ``name`` is canonical; ``title`` stays for pre-name peers
        assert obj["name"] == "Spoiler warning"
        assert obj["title"] == "Spoiler warning"
        assert obj["sensitive"] is True

    def test_comment_ap_object_without_position(self):
        comment = Comment.comment_item(
            self.book, self.identity, "Nice read!", visibility=0
        )
        assert comment is not None
        obj = comment.ap_object
        assert obj["type"] == "Comment"
        assert obj["content"] == "Nice read!"
        assert obj["id"] == comment.absolute_url
        assert obj["href"] == comment.absolute_url
        assert obj["attributedTo"] == self.identity.actor_uri
        assert obj["withRegardTo"] == self.book.absolute_url
        assert "relatedWithItemPosition" not in obj
        assert "published" in obj
        assert "updated" in obj

    def test_comment_ap_object_with_position(self):
        comment = Comment.objects.create(
            item=self.book,
            owner=self.identity,
            text="Great scene here",
            metadata={"position": "1:23:45"},
            visibility=0,
        )
        obj = comment.ap_object
        assert obj["type"] == "Comment"
        assert obj["relatedWithItemPosition"] == "1:23:45"
        assert obj["relatedWithItemPositionType"] == "time"

    def test_rating_ap_object(self):
        Rating.update_item_rating(self.book, self.identity, 8, visibility=0)
        rating = Rating.objects.get(owner=self.identity, item=self.book)
        obj = rating.ap_object
        assert obj["type"] == "Rating"
        assert obj["value"] == 8
        assert obj["best"] == 10
        assert obj["worst"] == 1
        assert obj["id"] == rating.absolute_url
        assert obj["href"] == rating.absolute_url
        assert obj["attributedTo"] == self.identity.actor_uri
        assert obj["withRegardTo"] == self.book.absolute_url
        assert "published" in obj
        assert "updated" in obj

    def test_collection_ap_object(self):
        # Wire-type renamed to ``Shelf`` (and items moved out of the
        # envelope into the paginated items endpoint) — see PR #1491.
        collection = Collection.objects.create(
            owner=self.identity,
            title="My Collection",
            brief="A brief description",
            visibility=0,
        )
        obj = collection.ap_object
        assert obj["type"] == "Shelf"
        assert obj["name"] == "My Collection"
        assert obj["content"] == "A brief description"
        assert obj["mediaType"] == "text/markdown"
        assert obj["id"] == collection.absolute_url
        assert obj["href"] == collection.absolute_url
        assert obj["attributedTo"] == self.identity.actor_uri
        assert "withRegardTo" not in obj
        assert "orderedItems" not in obj
        assert obj["first"].endswith("/items?page=1")
        assert obj["last"].endswith("/items?page=1")
        assert "published" in obj
        assert "updated" in obj

    def test_collection_member_ap_object(self):
        collection = Collection.objects.create(
            owner=self.identity,
            title="My Collection",
            visibility=0,
        )
        member, _ = collection.append_item(self.book, note="A member note")
        assert member is not None
        obj = member.ap_object
        assert obj["type"] == "ShelfItem"
        assert obj["collection"] == collection.absolute_url
        # Wire field renamed from ``note`` to ``commentText`` to avoid
        # collision with the AS ``Note`` type.
        assert obj["commentText"] == "A member note"
        assert obj["id"] == member.absolute_url
        assert obj["href"] == member.absolute_url
        assert obj["attributedTo"] == self.identity.actor_uri
        assert obj["withRegardTo"] == self.book.absolute_url
        assert "published" in obj
        assert "updated" in obj


@pytest.mark.django_db(databases="__all__")
class TestGetApData:
    """Verify get_ap_data() wraps ap_object correctly for post creation."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="Test Book")
        self.user = User.register(email="getapdata@test.com", username="getapdata_user")
        self.identity = self.user.identity

    def test_shelf_member_get_ap_data_status_only(self):
        Mark(self.identity, self.book).update(ShelfType.WISHLIST, visibility=0)
        member = ShelfMember.objects.get(owner=self.identity, item=self.book)
        data = member.get_ap_data()
        assert "object" in data
        obj_data = data["object"]
        assert "tag" in obj_data
        assert "relatedWith" in obj_data
        related = obj_data["relatedWith"]
        assert len(related) == 1
        assert related[0]["type"] == "Status"
        assert related[0]["status"] == ShelfType.WISHLIST

    def test_shelf_member_get_ap_data_with_comment_and_rating(self):
        Mark(self.identity, self.book).update(
            ShelfType.COMPLETE, "Excellent book", 9, visibility=0
        )
        member = ShelfMember.objects.get(owner=self.identity, item=self.book)
        data = member.get_ap_data()
        related = data["object"]["relatedWith"]
        assert len(related) == 3
        types = {r["type"] for r in related}
        assert types == {"Status", "Comment", "Rating"}

    def test_shelf_member_get_ap_data_with_comment_no_rating(self):
        Mark(self.identity, self.book).update(
            ShelfType.PROGRESS, "Halfway through", visibility=0
        )
        member = ShelfMember.objects.get(owner=self.identity, item=self.book)
        data = member.get_ap_data()
        related = data["object"]["relatedWith"]
        assert len(related) == 2
        types = {r["type"] for r in related}
        assert types == {"Status", "Comment"}

    def test_review_get_ap_data(self):
        review = Review.update_item_review(
            self.book, self.identity, "My Title", "Body text", visibility=0
        )
        assert review is not None
        data = review.get_ap_data()
        obj_data = data["object"]
        assert "tag" in obj_data
        assert "relatedWith" in obj_data
        # relatedWith still carries type "Review" with markdown
        related = obj_data["relatedWith"]
        assert len(related) == 1
        assert related[0]["type"] == "Review"
        assert related[0]["name"] == "My Title"
        assert related[0]["content"] == "Body text"
        assert related[0]["mediaType"] == "text/markdown"
        # Article fields injected at the object level
        assert obj_data["name"] == "My Title"
        assert "<p>" in obj_data["content"]  # HTML
        assert obj_data["source"] == {
            "content": "Body text",
            "mediaType": "text/markdown",
        }
        # ``summary`` carries the auto-text "a review of <item>" so
        # Mastodon's converted-types renderer (title + summary + url)
        # has something useful to display.
        assert "summary" in obj_data
        assert "a review of" in obj_data["summary"]

    def test_note_get_ap_data(self):
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            content="Reading notes",
            visibility=0,
        )
        data = note.get_ap_data()
        obj_data = data["object"]
        assert "tag" in obj_data
        related = obj_data["relatedWith"]
        assert len(related) == 1
        assert related[0]["type"] == "Note"
        assert related[0]["content"] == "Reading notes"

    def test_collection_get_ap_data(self):
        collection = Collection.objects.create(
            owner=self.identity,
            title="Test Collection",
            visibility=0,
        )
        data = collection.get_ap_data()
        obj_data = data["object"]
        # Collection.get_ap_data does not include "tag"
        assert "relatedWith" in obj_data
        related = obj_data["relatedWith"]
        assert len(related) == 1
        # Wire-type renamed (see PR #1491).
        assert related[0]["type"] == "Shelf"
        assert related[0]["name"] == "Test Collection"


@pytest.mark.django_db(databases="__all__")
class TestPostTypeData:
    """Verify that syncing to timeline stores correct type_data in the Takahe post."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="Test Book")
        self.user = User.register(email="posttd@test.com", username="posttd_user")
        self.identity = self.user.identity

    def test_shelf_member_post_type_data(self):
        Mark(self.identity, self.book).update(ShelfType.PROGRESS, visibility=0)
        mark = Mark(self.identity, self.book)
        post_id = mark.latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        assert post.type_data is not None
        related = post.type_data["object"]["relatedWith"]
        assert len(related) == 1
        assert related[0]["type"] == "Status"
        assert related[0]["status"] == ShelfType.PROGRESS

    def test_shelf_member_with_comment_rating_post_type_data(self):
        Mark(self.identity, self.book).update(
            ShelfType.COMPLETE, "My comment", 7, visibility=0
        )
        mark = Mark(self.identity, self.book)
        post_id = mark.latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        assert post.type_data is not None
        related = post.type_data["object"]["relatedWith"]
        assert len(related) == 3
        types = {r["type"] for r in related}
        assert types == {"Status", "Comment", "Rating"}
        rating_obj = next(r for r in related if r["type"] == "Rating")
        assert rating_obj["value"] == 7
        assert rating_obj["best"] == 10
        assert rating_obj["worst"] == 1
        comment_obj = next(r for r in related if r["type"] == "Comment")
        assert comment_obj["content"] == "My comment"

    def test_review_post_type_data(self):
        review = Review.update_item_review(
            self.book, self.identity, "Test Review", "Review body", visibility=0
        )
        assert review is not None
        post_id = review.latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        assert post.type_data is not None
        # Post type must be Article
        assert post.type == "Article"
        # relatedWith carries the NeoDB Review object unchanged
        related = post.type_data["object"]["relatedWith"]
        assert len(related) == 1
        assert related[0]["type"] == "Review"
        assert related[0]["name"] == "Test Review"
        assert related[0]["content"] == "Review body"
        assert related[0]["mediaType"] == "text/markdown"
        # Article fields are present in type_data["object"]
        assert post.type_data["object"]["name"] == "Test Review"
        assert "<p>" in post.type_data["object"]["content"]
        assert post.type_data["object"]["source"] == {
            "content": "Review body",
            "mediaType": "text/markdown",
        }
        # ``summary`` carries the auto-text "a review of <item>"; see the
        # corresponding ``test_review_get_ap_data`` for rationale.
        assert "summary" in post.type_data["object"]
        assert "a review of" in post.type_data["object"]["summary"]

    def test_note_post_type_data_without_progress(self):
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            content="Notes without progress",
            visibility=0,
        )
        post_id = note.latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        assert post.type_data is not None
        related = post.type_data["object"]["relatedWith"]
        assert len(related) == 1
        assert related[0]["type"] == "Note"
        assert related[0]["content"] == "Notes without progress"
        assert "progress" not in related[0]

    def test_note_title_does_not_make_post_sensitive(self):
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            title="Chapter one",
            content="Plain note",
            visibility=0,
        )
        assert note.latest_post_id is not None
        post = Takahe.get_post(note.latest_post_id)
        assert post is not None
        assert post.summary == "Chapter one"
        assert post.sensitive is False

        note.sensitive = True
        note.save()
        assert note.latest_post_id is not None
        post = Takahe.get_post(note.latest_post_id)
        assert post is not None
        assert post.sensitive is True

        note.sensitive = False
        note.save()
        assert note.latest_post_id is not None
        post = Takahe.get_post(note.latest_post_id)
        assert post is not None
        assert post.summary == "Chapter one"
        assert post.sensitive is False

    def test_note_post_type_data_with_progress(self):
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            content="Reading at page 42",
            progress_type=Note.ProgressType.PAGE,
            progress_value="42",
            visibility=0,
        )
        post_id = note.latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        assert post.type_data is not None
        related = post.type_data["object"]["relatedWith"]
        assert len(related) == 1
        note_obj = related[0]
        assert note_obj["type"] == "Note"
        assert note_obj["progress"]["type"] == Note.ProgressType.PAGE
        assert note_obj["progress"]["value"] == "42"

    def test_collection_post_type_data(self):
        collection = Collection.objects.create(
            owner=self.identity,
            title="My Test Collection",
            brief="Brief description",
            visibility=0,
        )
        post_id = collection.latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        assert post.type_data is not None
        related = post.type_data["object"]["relatedWith"]
        assert len(related) == 1
        # Wire-type renamed (see PR #1491).
        assert related[0]["type"] == "Shelf"
        assert related[0]["name"] == "My Test Collection"
        assert related[0]["content"] == "Brief description"


@pytest.mark.django_db(databases="__all__")
class TestUpdateByApObject:
    """Verify update_by_ap_object correctly parses ap_objects (round-trip)."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="Test Book")
        self.user = User.register(email="updbap@test.com", username="updbap_user")
        self.identity = self.user.identity

    def test_get_by_post_id_scoped_to_class(self):
        # a mark post links ShelfMember and Comment pieces; class-scoped
        # lookups must not return a sibling of another class
        Mark(self.identity, self.book).update(
            ShelfType.COMPLETE, "nice one", visibility=0
        )
        member = ShelfMember.objects.get(owner=self.identity, item=self.book)
        comment = Comment.objects.get(owner=self.identity, item=self.book)
        assert member.latest_post_id is not None
        comment.link_post_id(member.latest_post_id)
        assert ShelfMember.get_by_post_id(member.latest_post_id) == member
        assert Comment.get_by_post_id(member.latest_post_id) == comment
        assert Note.get_by_post_id(member.latest_post_id) is None
        # unscoped lookup keeps returning the first linked piece
        assert Piece.get_by_post_id(member.latest_post_id) == member

    def test_remote_mark_unknown_status_ignored(self):
        post = _make_remote_post(self.identity.pk)
        obj = {
            "status": "invalid-status",
            "published": "2024-01-01T00:00:00+00:00",
            "updated": "2024-01-01T00:00:00+00:00",
        }
        result = ShelfMember.update_by_ap_object(self.identity, self.book, obj, post)
        assert result is None

    def test_shelf_member_round_trip(self):
        Mark(self.identity, self.book).update(ShelfType.COMPLETE, visibility=0)
        member = ShelfMember.objects.get(owner=self.identity, item=self.book)
        ap_obj = member.ap_object
        member.delete()
        assert not ShelfMember.objects.filter(
            owner=self.identity, item=self.book
        ).exists()

        post = _make_remote_post(self.identity.pk)
        result = ShelfMember.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.parent.shelf_type == ShelfType.COMPLETE
        assert result.local is False

    def test_review_round_trip(self):
        review = Review.update_item_review(
            self.book, self.identity, "My Review", "Review content", visibility=0
        )
        assert review is not None
        ap_obj = review.ap_object
        review.delete()

        post = _make_remote_post(self.identity.pk)
        result = Review.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.title == "My Review"
        assert result.body == "Review content"
        assert result.local is False

    def test_review_round_trip_markdown(self):
        """Verify markdown content is preserved when mediaType is text/markdown."""
        review = Review.update_item_review(
            self.book,
            self.identity,
            "Review",
            "**Bold** and _italic_",
            visibility=0,
        )
        assert review is not None
        ap_obj = review.ap_object
        assert ap_obj["mediaType"] == "text/markdown"
        review.delete()

        post = _make_remote_post(self.identity.pk)
        result = Review.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.body == "**Bold** and _italic_"

    def test_rating_round_trip(self):
        Rating.update_item_rating(self.book, self.identity, 8, visibility=0)
        rating = Rating.objects.get(owner=self.identity, item=self.book)
        ap_obj = rating.ap_object
        rating.delete()

        post = _make_remote_post(self.identity.pk)
        result = Rating.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.grade == 8
        assert result.local is False

    def test_rating_normalized_from_different_scale(self):
        """Ratings on a 1-5 scale are normalized to 1-10."""
        ap_obj = {
            "id": "https://example.com/rating/99",
            "type": "Rating",
            "best": 5,
            "worst": 1,
            "value": 4,  # 4/5 → round(9*(4-1)/(5-1)) + 1 = round(6.75) + 1 = 8
            "published": "2021-01-01T00:00:00+00:00",
            "updated": "2021-01-01T00:00:00+00:00",
            "attributedTo": self.identity.actor_uri,
            "withRegardTo": self.book.absolute_url,
            "href": "https://example.com/rating/99",
        }
        post = _make_remote_post(self.identity.pk)
        result = Rating.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.grade == 8

    def test_comment_round_trip(self):
        comment = Comment.comment_item(
            self.book, self.identity, "Original text", visibility=0
        )
        assert comment is not None
        ap_obj = comment.ap_object
        comment.delete()

        post = _make_remote_post(self.identity.pk)
        result = Comment.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.text == "Original text"
        assert result.local is False

    def test_comment_round_trip_with_position(self):
        """Timestamp position is preserved through ap_object round-trip."""
        comment = Comment.objects.create(
            item=self.book,
            owner=self.identity,
            text="At this timestamp",
            metadata={"position": "0:30:00"},
            visibility=0,
        )
        ap_obj = comment.ap_object
        assert ap_obj["relatedWithItemPosition"] == "0:30:00"
        comment.delete()

        post = _make_remote_post(self.identity.pk)
        result = Comment.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.metadata.get("position") == "0:30:00"

    def test_note_params_from_ap_object_remote(self):
        """Note.params_from_ap_object extracts all fields correctly for a remote post."""
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            title="Note Title",
            content="Note content",
            progress_type=Note.ProgressType.PAGE,
            progress_value="100",
            visibility=0,
        )
        ap_obj = note.ap_object
        post = _make_remote_post(self.identity.pk)

        params = Note.params_from_ap_object(post, ap_obj, None)
        assert params["title"] == "Note Title"
        assert params["content"] == "Note content"
        assert params["progress_value"] == "100"
        assert params["progress_type"] == Note.ProgressType.PAGE
        assert params["sensitive"] is False

    def test_note_params_from_ap_object_no_progress(self):
        """Note without progress returns None for progress fields."""
        ap_obj = {
            "id": "https://example.com/note/1",
            "type": "Note",
            "title": None,
            "content": "Simple note",
            "sensitive": False,
            "published": "2021-01-01T00:00:00+00:00",
            "updated": "2021-01-01T00:00:00+00:00",
            "attributedTo": self.identity.actor_uri,
            "withRegardTo": self.book.absolute_url,
            "href": "https://example.com/note/1",
        }
        post = _make_remote_post(self.identity.pk)
        params = Note.params_from_ap_object(post, ap_obj, None)
        assert params["content"] == "Simple note"
        assert params["progress_value"] is None
        assert params["progress_type"] is None

    def test_note_title_from_ap_object(self):
        """``name`` is canonical, ``title`` is the pre-name spelling, and the
        post summary is the fallback when a peer sends neither."""
        post = _make_remote_post(self.identity.pk)
        post.summary = "from summary"
        base = {"type": "Note", "content": "x"}
        both = Note.params_from_ap_object(
            post, {**base, "name": "new", "title": "old"}, None
        )
        assert both["title"] == "new"
        legacy = Note.params_from_ap_object(post, {**base, "title": "old"}, None)
        assert legacy["title"] == "old"
        # an explicit empty name is a real value, not a missing one
        empty = Note.params_from_ap_object(post, {**base, "name": None}, None)
        assert empty["title"] is None
        neither = Note.params_from_ap_object(post, base, None)
        assert neither["title"] == "from summary"

    def test_note_round_trip(self):
        """Full round-trip: create Note, export ap_object, re-import via update_by_ap_object."""
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            title="Round trip note",
            content="Content for round trip",
            progress_type=Note.ProgressType.CHAPTER,
            progress_value="3",
            visibility=0,
        )
        ap_obj = note.ap_object
        note.delete()
        assert not Note.objects.filter(owner=self.identity, item=self.book).exists()

        post = _make_remote_post(self.identity.pk, post_id=77777)
        result = Note.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.title == "Round trip note"
        assert result.content == "Content for round trip"
        assert result.progress_type == Note.ProgressType.CHAPTER
        assert result.progress_value == "3"
        assert result.local is False


@pytest.mark.django_db(databases="__all__")
class TestUpdateByApObjectDuplicateRows:
    """Duplicate (owner, item) rows must not crash update_by_ap_object.

    Comment and Review have no unique constraint on (owner, item), so
    concurrent fetch workers can race duplicate rows in; a later update
    then crashed update_or_create with MultipleObjectsReturned. The update
    must target the newest row and delete older duplicates only when their
    content matches it.
    """

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="Test Book")
        self.user = User.register(email="dupap@test.com", username="dupap_user")
        self.identity = self.user.identity

    def _comment_ap_obj(self, content: str, updated: str) -> dict:
        return {
            "id": "https://example.com/comment/1",
            "type": "Comment",
            "content": content,
            "published": "2021-01-01T00:00:00+00:00",
            "updated": updated,
            "attributedTo": self.identity.actor_uri,
            "withRegardTo": self.book.absolute_url,
            "href": "https://example.com/comment/1",
        }

    def _make_duplicate_comments(
        self, older_text: str = "duplicate text", newer_text: str = "duplicate text"
    ) -> tuple[Comment, Comment]:
        older = Comment.objects.create(
            item=self.book,
            owner=self.identity,
            text=older_text,
            local=False,
            remote_id="https://example.com/comment/1",
            visibility=0,
        )
        newer = Comment.objects.create(
            item=self.book,
            owner=self.identity,
            text=newer_text,
            local=False,
            remote_id="https://example.com/comment/1",
            visibility=0,
        )
        # edited_time is auto_now; backdate via update() to control ordering
        Comment.objects.filter(pk=older.pk).update(
            edited_time="2021-06-01T00:00:00+00:00"
        )
        Comment.objects.filter(pk=newer.pk).update(
            edited_time="2022-06-01T00:00:00+00:00"
        )
        return older, newer

    def test_comment_update_consolidates_duplicates(self):
        older, newer = self._make_duplicate_comments()
        post = _make_remote_post(self.identity.pk, post_id=66661)
        result = Comment.update_by_ap_object(
            self.identity,
            self.book,
            self._comment_ap_obj("final text", "2023-01-01T00:00:00+00:00"),
            post,
        )
        assert result is not None
        assert result.pk == newer.pk
        assert result.text == "final text"
        remaining = Comment.objects.filter(owner=self.identity, item=self.book)
        assert remaining.count() == 1
        assert not Comment.objects.filter(pk=older.pk).exists()

    def test_comment_stale_update_still_dedupes(self):
        older, newer = self._make_duplicate_comments()
        post = _make_remote_post(self.identity.pk, post_id=66662)
        result = Comment.update_by_ap_object(
            self.identity,
            self.book,
            self._comment_ap_obj("stale text", "2022-01-01T00:00:00+00:00"),
            post,
        )
        assert result is not None
        assert result.pk == newer.pk
        assert result.text == "duplicate text"
        remaining = Comment.objects.filter(owner=self.identity, item=self.book)
        assert remaining.count() == 1
        assert not Comment.objects.filter(pk=older.pk).exists()

    def test_comment_with_another_ap_id_is_kept(self):
        """Rows are duplicates only when they share an AP id; a comment with
        another id is another comment, and stays."""
        older, newer = self._make_duplicate_comments(older_text="different text")
        Comment.objects.filter(pk=older.pk).update(
            remote_id="https://example.com/comment/2"
        )
        post = _make_remote_post(self.identity.pk, post_id=66664)
        result = Comment.update_by_ap_object(
            self.identity,
            self.book,
            self._comment_ap_obj("final text", "2023-01-01T00:00:00+00:00"),
            post,
        )
        assert result is not None
        assert result.pk == newer.pk
        assert result.text == "final text"
        remaining = Comment.objects.filter(owner=self.identity, item=self.book)
        assert remaining.count() == 2
        assert Comment.objects.get(pk=older.pk).text == "different text"

    def test_review_update_consolidates_duplicates(self):
        reviews = []
        for edited in [
            "2021-06-01T00:00:00+00:00",
            "2022-06-01T00:00:00+00:00",
        ]:
            review = Review.objects.create(
                item=self.book,
                owner=self.identity,
                title="duplicate title",
                body="body",
                local=False,
                remote_id="https://example.com/review/1",
                visibility=0,
            )
            # edited_time is auto_now; backdate via update() so the incoming
            # object below is newer than both rows
            Review.objects.filter(pk=review.pk).update(edited_time=edited)
            reviews.append(review)
        post = _make_remote_post(self.identity.pk, post_id=66663)
        ap_obj = {
            "id": "https://example.com/review/1",
            "type": "Review",
            "name": "final title",
            "content": "final body",
            "mediaType": "text/markdown",
            "published": "2021-01-01T00:00:00+00:00",
            "updated": "2023-01-01T00:00:00+00:00",
            "attributedTo": self.identity.actor_uri,
            "withRegardTo": self.book.absolute_url,
            "href": "https://example.com/review/1",
        }
        result = Review.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.pk == reviews[1].pk
        assert result.title == "final title"
        assert result.body == "final body"
        remaining = Review.objects.filter(owner=self.identity, item=self.book)
        assert remaining.count() == 1

    def _review_obj(self, n: int, name: str, updated: str) -> dict:
        return {
            "id": f"https://example.com/review/{n}",
            "type": "Review",
            "name": name,
            "content": f"body of {name}",
            "mediaType": "text/markdown",
            "published": "2021-01-01T00:00:00+00:00",
            "updated": updated,
            "attributedTo": self.identity.actor_uri,
            "withRegardTo": self.book.absolute_url,
            "href": f"https://example.com/review/{n}",
        }

    def test_review_duplicates_linked_to_one_post_are_consolidated(self):
        # two fetch workers raced on one post: each made a row and linked it
        rows = []
        for edited in ["2021-06-01T00:00:00+00:00", "2021-06-02T00:00:00+00:00"]:
            row = Review.objects.create(
                item=self.book,
                owner=self.identity,
                title="raced",
                body="raced",
                local=False,
                remote_id="https://example.com/review/1",
                visibility=0,
            )
            row.link_post_id(66681)
            Review.objects.filter(pk=row.pk).update(edited_time=edited)
            rows.append(row)
        result = Review.update_by_ap_object(
            self.identity,
            self.book,
            self._review_obj(1, "final", "2023-01-01T00:00:00+00:00"),
            _make_remote_post(self.identity.pk, post_id=66681),
        )
        assert result is not None
        remaining = list(Review.objects.filter(owner=self.identity, item=self.book))
        assert [r.pk for r in remaining] == [result.pk]
        assert remaining[0].title == "final"
        assert remaining[0].latest_post_id == 66681

    def test_reviews_of_one_item_do_not_overwrite_each_other(self):
        first = Review.update_by_ap_object(
            self.identity,
            self.book,
            self._review_obj(1, "first", "2021-01-01T00:00:00+00:00"),
            _make_remote_post(self.identity.pk, post_id=66671),
        )
        second = Review.update_by_ap_object(
            self.identity,
            self.book,
            self._review_obj(2, "second", "2021-01-01T00:00:00+00:00"),
            _make_remote_post(self.identity.pk, post_id=66672),
        )
        assert first is not None and second is not None
        assert first.pk != second.pk
        # an edit arrives on a refetched post, so only the AP id can match
        edited = Review.update_by_ap_object(
            self.identity,
            self.book,
            self._review_obj(1, "first, edited", "2022-01-01T00:00:00+00:00"),
            _make_remote_post(self.identity.pk, post_id=66673),
        )
        assert edited is not None and edited.pk == first.pk
        titles = Review.objects.filter(owner=self.identity, item=self.book)
        assert {r.title for r in titles} == {"first, edited", "second"}

    def test_review_stored_without_remote_id_is_adopted(self):
        legacy = Review.objects.create(
            item=self.book,
            owner=self.identity,
            title="old",
            body="old",
            local=False,
            visibility=0,
        )
        Review.objects.filter(pk=legacy.pk).update(
            edited_time="2020-01-01T00:00:00+00:00"
        )
        result = Review.update_by_ap_object(
            self.identity,
            self.book,
            self._review_obj(1, "new", "2022-01-01T00:00:00+00:00"),
            _make_remote_post(self.identity.pk, post_id=66674),
        )
        assert result is not None and result.pk == legacy.pk
        assert result.remote_id == "https://example.com/review/1"
        assert Review.objects.filter(owner=self.identity, item=self.book).count() == 1

    def test_stale_update_still_adopts_a_review_stored_without_remote_id(self):
        legacy = Review.objects.create(
            item=self.book,
            owner=self.identity,
            title="old",
            body="old",
            local=False,
            visibility=0,
        )
        stale = "2020-01-01T00:00:00+00:00"
        first = Review.update_by_ap_object(
            self.identity,
            self.book,
            self._review_obj(1, "one", stale),
            _make_remote_post(self.identity.pk, post_id=66675),
        )
        assert first is not None and first.pk == legacy.pk
        legacy.refresh_from_db()
        assert (legacy.title, legacy.remote_id) == (
            "old",
            "https://example.com/review/1",
        )
        # another review of the item no longer matches the adopted row
        second = Review.update_by_ap_object(
            self.identity,
            self.book,
            self._review_obj(2, "two", stale),
            _make_remote_post(self.identity.pk, post_id=66676),
        )
        assert second is not None and second.pk != legacy.pk


@pytest.mark.django_db(databases="__all__")
class TestUpdateByApObjectMissingUpdated:
    """Verify update_by_ap_object handles AP objects that omit the 'updated' field.

    The ActivityPub spec recommends but does not mandate 'updated'.  A remote
    server that omits it must not cause a KeyError; the implementation should
    fall back to 'published' as the edited timestamp.
    """

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="Test Book")
        self.user = User.register(email="noupd@test.com", username="noupd_user")
        self.identity = self.user.identity

    def _ap_obj_without_updated(self, base: dict) -> dict:
        obj = dict(base)
        obj.pop("updated", None)
        return obj

    def test_shelf_member_missing_updated(self):
        """ShelfMember is created successfully when 'updated' is absent."""
        Mark(self.identity, self.book).update(ShelfType.WISHLIST, visibility=0)
        member = ShelfMember.objects.get(owner=self.identity, item=self.book)
        ap_obj = self._ap_obj_without_updated(member.ap_object)
        member.delete()

        post = _make_remote_post(self.identity.pk, post_id=55551)
        result = ShelfMember.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.parent.shelf_type == ShelfType.WISHLIST
        assert result.local is False

    def test_review_missing_updated(self):
        """Review is created successfully when 'updated' is absent."""
        review = Review.update_item_review(
            self.book, self.identity, "Title", "Body", visibility=0
        )
        assert review is not None
        ap_obj = self._ap_obj_without_updated(review.ap_object)
        review.delete()

        post = _make_remote_post(self.identity.pk, post_id=55552)
        result = Review.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.title == "Title"
        assert result.body == "Body"
        assert result.local is False

    def test_rating_missing_updated(self):
        """Rating is created successfully when 'updated' is absent."""
        Rating.update_item_rating(self.book, self.identity, 7, visibility=0)
        rating = Rating.objects.get(owner=self.identity, item=self.book)
        ap_obj = self._ap_obj_without_updated(rating.ap_object)
        rating.delete()

        post = _make_remote_post(self.identity.pk, post_id=55553)
        result = Rating.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.grade == 7
        assert result.local is False

    def test_comment_missing_updated(self):
        """Comment is created successfully when 'updated' is absent."""
        comment = Comment.comment_item(self.book, self.identity, "text", visibility=0)
        assert comment is not None
        ap_obj = self._ap_obj_without_updated(comment.ap_object)
        comment.delete()

        post = _make_remote_post(self.identity.pk, post_id=55554)
        result = Comment.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.text == "text"
        assert result.local is False

    def test_note_missing_updated(self):
        """Note is created successfully when 'updated' is absent."""
        note = Note.objects.create(
            item=self.book,
            owner=self.identity,
            content="no-updated note",
            visibility=0,
        )
        ap_obj = self._ap_obj_without_updated(note.ap_object)
        note.delete()

        post = _make_remote_post(self.identity.pk, post_id=55555)
        result = Note.update_by_ap_object(self.identity, self.book, ap_obj, post)
        assert result is not None
        assert result.content == "no-updated note"
        assert result.local is False

    def test_staleness_check_without_updated_uses_published(self):
        """Staleness guard falls back to 'published' and rejects truly stale objects."""
        Mark(self.identity, self.book).update(ShelfType.COMPLETE, visibility=0)
        member = ShelfMember.objects.get(owner=self.identity, item=self.book)
        # Build an ap_object whose published time is older than the member's edited_time
        old_ap = {
            "id": member.absolute_url,
            "type": "Status",
            "status": "complete",
            "published": "2000-01-01T00:00:00+00:00",  # clearly older
            "attributedTo": self.identity.actor_uri,
            "withRegardTo": self.book.absolute_url,
            "href": member.absolute_url,
            # no "updated" field
        }
        post = _make_remote_post(self.identity.pk, post_id=55556)
        # Should be skipped because published < member.edited_time
        result = ShelfMember.update_by_ap_object(self.identity, self.book, old_ap, post)
        # Stale object — existing member returned unchanged
        assert result is not None
        assert result.pk == member.pk


def test_auto_note_on_reply_defaults_true_without_user():
    """An identity without a local user (e.g. a service actor) falls back to
    the default (enabled) preference rather than raising."""
    assert APIdentity(user=None).preference.auto_note_on_reply is True


@pytest.mark.django_db(databases="__all__")
class TestAutoNoteOnReply:
    """A self-reply to one's own catalog item post becomes a Note only when
    the ``auto_note_on_reply`` preference is enabled (issue #1649)."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="Auto Note Book")
        self.user = User.register(email="autonote@test.com", username="autonote")
        self.identity = self.user.identity
        Mark(self.identity, self.book).update(ShelfType.PROGRESS, visibility=0)
        mark_post_id = Mark(self.identity, self.book).latest_post_id
        assert mark_post_id is not None
        self.mark_post_id = mark_post_id

    def _self_reply(self, content: str):
        # NEODB_MQ.enqueue defers post_created in tests, so trigger it
        # explicitly to exercise the handler as a worker would.
        reply = Takahe.reply_post(
            self.mark_post_id, self.identity.pk, content, Takahe.Visibilities.public
        )
        assert reply is not None
        post_created(reply.pk, {"raw_content": content})
        return reply

    def test_reply_becomes_note_when_enabled(self):
        assert self.user.preference.auto_note_on_reply is True
        reply = self._self_reply("loved this chapter")
        note = Note.get_by_post_id(reply.pk)
        assert note is not None
        assert note.item_id == self.book.pk
        assert "loved this chapter" in note.content

    def test_backdated_reply_stays_plain(self):
        reply = Takahe.reply_post(
            self.mark_post_id, self.identity.pk, "imported", Takahe.Visibilities.public
        )
        assert reply is not None
        post_created(reply.pk, {"raw_content": "imported", "backdated": True})
        assert Note.get_by_post_id(reply.pk) is None
        assert not Note.objects.filter(owner=self.identity, item=self.book).exists()

    def test_reply_stays_plain_when_disabled(self):
        Preference.objects.filter(user=self.user).update(auto_note_on_reply=False)
        reply = self._self_reply("just a social reply")
        assert Note.get_by_post_id(reply.pk) is None
        assert not Note.objects.filter(owner=self.identity, item=self.book).exists()

    def test_edit_mark_post_makes_note_without_touching_mark(self):
        # editing the mark post itself from a Mastodon client flows through
        # post_edited; the Note lookup must not grab the linked ShelfMember
        # (that crashed the handler and killed the note)
        post_edited(self.mark_post_id, {"raw_content": "edited into a note"})
        assert ShelfMember.objects.filter(owner=self.identity, item=self.book).exists()
        note = Note.objects.filter(owner=self.identity, item=self.book).first()
        assert note is not None
        assert "edited into a note" in note.content
