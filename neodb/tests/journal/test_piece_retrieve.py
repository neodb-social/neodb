import pytest

from catalog.models import Edition
from common.activitypub import ACTIVITY_JSON, LD_JSON, activitypub_media_type
from journal.models import Collection, FeaturedCollection, Mark, Note, Rating, ShelfType
from users.models import User


@pytest.mark.parametrize(
    ("accept", "piece"),
    [
        ("*/*", None),
        ("application/*", None),
        ("text/json", None),
        ("application/json", None),
        ("application/ld+json", LD_JSON),
        (LD_JSON, LD_JSON),
        (ACTIVITY_JSON + ", text/html", ACTIVITY_JSON),
        ("text/html, " + ACTIVITY_JSON + ";q=0.2", None),
        (ACTIVITY_JSON + ";q=0, */*", None),
        ("text/html;q=0, */*, " + ACTIVITY_JSON + ";q=0.5", ACTIVITY_JSON),
        ("", None),
    ],
)
def test_content_negotiation(rf, accept, piece):
    request = rf.get("/", HTTP_ACCEPT=accept)
    assert activitypub_media_type(request) == piece


@pytest.mark.django_db(databases="__all__")
class TestPieceRetrieve:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.book = Edition.objects.create(title="A Book")
        self.owner = User.register(
            email="reader@example.org", username="reader"
        ).identity

    def test_note_redirects_to_post(self, client):
        note = Note.objects.create(owner=self.owner, item=self.book, content="Notes")
        post = note.latest_post
        assert post is not None
        for method in (client.get, client.head):
            response = method(note.url, HTTP_ACCEPT=LD_JSON)
            assert response.status_code == 302
            assert response["Location"] == post.object_uri
            assert "Accept" in response["Vary"]
        assert (
            client.get(note.url)["Location"] == f"/@reader/posts/{note.latest_post_id}/"
        )
        assert client.post(note.url).status_code == 405

    def test_note_follows_visibility_and_needs_a_post(self, client):
        private = Note.objects.create(
            owner=self.owner, item=self.book, content="Mine", visibility=2
        )
        assert client.get(private.url, HTTP_ACCEPT=LD_JSON).status_code == 404
        note = Note.objects.create(owner=self.owner, item=self.book, content="Notes")
        note.post_relations.all().delete()
        assert client.get(note.url, HTTP_ACCEPT=LD_JSON).status_code == 404

    def test_piece_representations(self, client):
        mark = Mark(self.owner, self.book)
        mark.update(ShelfType.COMPLETE, visibility=0)
        status = mark.shelfmember
        assert status is not None
        response = client.get(status.url, HTTP_ACCEPT=LD_JSON)
        assert response.status_code == 200
        assert response["Content-Type"] == LD_JSON
        assert "Accept" in response["Vary"]
        obj = response.json()
        assert obj["id"] == status.absolute_url
        assert obj["type"] == "Status"
        assert "@context" in obj
        head = client.head(status.url, HTTP_ACCEPT=LD_JSON)
        assert head["Content-Type"] == LD_JSON
        assert head.content == b""

    def test_rating_without_post(self, client):
        rating = Rating.objects.create(owner=self.owner, item=self.book, grade=8)
        assert client.get(rating.url, HTTP_ACCEPT=ACTIVITY_JSON).json()["value"] == 8
        assert client.get(rating.url)["Location"] == self.book.url
        rating.visibility = 1
        rating.save()
        assert client.get(rating.url, HTTP_ACCEPT=ACTIVITY_JSON).status_code == 404
        rating.visibility = 0
        rating.local = False
        rating.save()
        assert client.get(rating.url, HTTP_ACCEPT=ACTIVITY_JSON).status_code == 404

    def test_mark_pieces_follow_mark_visibility(self, client):
        mark = Mark(self.owner, self.book)
        mark.update(
            ShelfType.COMPLETE, comment_text="Great read", rating_grade=8, visibility=0
        )
        assert mark.shelfmember and mark.comment and mark.rating
        pieces = (mark.shelfmember, mark.comment, mark.rating)
        for piece in pieces:
            response = client.get(piece.url, HTTP_ACCEPT=ACTIVITY_JSON)
            assert response.json()["id"] == piece.absolute_url
            assert (
                client.get(piece.url)["Location"]
                == f"/@reader/posts/{mark.latest_post_id}/"
            )
        mark.update(ShelfType.COMPLETE, visibility=2)
        for piece in pieces:
            assert client.get(piece.url, HTTP_ACCEPT=ACTIVITY_JSON).status_code == 404

    def test_collection_member_respects_parent(self, client):
        collection = Collection.objects.create(owner=self.owner, title="Reading list")
        member, _ = collection.append_item(self.book, note="Read this next")
        assert client.get(member.url)["Location"] == collection.url
        response = client.get(member.url, HTTP_ACCEPT=ACTIVITY_JSON)
        assert response.json()["commentText"] == "Read this next"
        collection.visibility = 2
        collection.save()
        assert client.get(member.url, HTTP_ACCEPT=ACTIVITY_JSON).status_code == 404
        assert client.get(member.url).status_code == 404
        for path in (member.url, "/p/" + "0" * 22):
            response = client.get(
                path, HTTP_ACCEPT=ACTIVITY_JSON, HTTP_SIGNATURE="invalid"
            )
            assert response.status_code == 401
            assert response.content == b"Bad signature"
        featured = FeaturedCollection.objects.create(
            owner=self.owner, target=collection
        )
        assert client.get(featured.url, HTTP_ACCEPT=ACTIVITY_JSON).status_code == 404
