import json
from unittest.mock import MagicMock, patch

import pytest
from django.test import Client
from django.urls import reverse

from catalog.models import (
    Edition,
    Item,
    ItemCategory,
    Performance,
    Place,
    PlaceKind,
    PlaceType,
)
from catalog.sites.fedi import FediverseInstance
from journal.importers import CsvImporter, NdjsonImporter
from journal.models import (
    Mark,
    Rating,
    Review,
    Shelf,
    ShelfManager,
    ShelfMember,
    ShelfType,
)
from takahe.ap_handlers import _parse_items
from takahe.utils import Takahe
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import User


def _remote_post(identity_pk: int, post_id: int) -> MagicMock:
    post = MagicMock()
    post.local = False
    post.visibility = 0
    post.id = post_id
    post.author_id = identity_pk
    post.summary = None
    post.sensitive = False
    post.attachments.all.return_value = []
    return post


def _tags(type_data: dict) -> list[dict]:
    tag = type_data["object"]["tag"]
    return tag if isinstance(tag, list) else [tag]


class TestPlaceShelfLabels:
    def test_labels(self):
        cat = ItemCategory.Place
        labels = {k: str(v) for k, v in ShelfManager.get_labels_for_category(cat)}
        assert labels[ShelfType.WISHLIST] == "Places to go"
        assert labels[ShelfType.COMPLETE] == "Places been to"
        assert labels["reviewed"] == "Places reviewed"
        assert ShelfManager.get_action_label(ShelfType.WISHLIST, cat) == "want to go"
        assert ShelfManager.get_status_label(ShelfType.COMPLETE, cat) == "been there"
        assert ShelfManager.get_label(ShelfType.PROGRESS, cat) == ""
        assert ShelfManager.get_label(ShelfType.DROPPED, cat) == ""

    def test_accepts_shelf(self):
        place = ItemCategory.Place
        assert ShelfManager.accepts_shelf(ShelfType.WISHLIST, place)
        assert ShelfManager.accepts_shelf("complete", place)
        assert not ShelfManager.accepts_shelf(ShelfType.PROGRESS, place)
        assert not ShelfManager.accepts_shelf("dropped", place)
        # Performance hides its progress shelf but keeps accepting it
        performance = ItemCategory.Performance
        assert ShelfManager.get_label(ShelfType.PROGRESS, performance) == ""
        assert ShelfManager.accepts_shelf(ShelfType.PROGRESS, performance)
        assert ShelfManager.accepts_shelf(ShelfType.DROPPED, ItemCategory.Book)


@pytest.mark.django_db(databases="__all__")
class TestPlaceMarks:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Le Grand Rex"}],
            place_type=PlaceType.CINEMA,
            latitude=48.8705334,
            longitude=2.3476486,
        )
        self.user = User.register(email="placemark@test.com", username="placemark")
        self.identity = self.user.identity

    def test_mark_dialog_skips_disabled_shelves(self):
        client = Client()
        client.force_login(self.user, backend="mastodon.auth.OAuth2Backend")
        r = client.get(reverse("journal:mark", args=[self.place.uuid]))
        assert r.status_code == 200
        html = r.content.decode()
        assert 'data-value="wishlist"' in html
        assert 'data-value="complete"' in html
        assert 'data-value="progress"' not in html
        assert 'data-value="dropped"' not in html

    def test_wishlist_mark_federates(self):
        Mark(self.identity, self.place).update(
            ShelfType.WISHLIST, "next trip", 8, visibility=0
        )
        mark = Mark(self.identity, self.place)
        assert mark.shelf_type == ShelfType.WISHLIST
        assert mark.rating_grade == 8
        assert mark.latest_post_id is not None
        post = Takahe.get_post(mark.latest_post_id)
        assert post is not None
        assert "wants to go to" in post.content
        assert post.type_data is not None
        tags = _tags(post.type_data)
        assert tags[0]["type"] == "Place"
        assert tags[0]["href"] == self.place.absolute_url
        related = post.type_data["object"]["relatedWith"]
        assert {r["type"] for r in related} == {"Status", "Comment", "Rating"}
        assert {r["withRegardTo"] for r in related} == {self.place.absolute_url}
        # what a receiver does with the same object
        assert _parse_items(post.type_data["object"]["tag"]) == tags
        assert Item.get_by_ap_object(tags[0]) == self.place

    def test_complete_mark_and_review(self):
        Mark(self.identity, self.place).update(ShelfType.COMPLETE, visibility=0)
        post_id = Mark(self.identity, self.place).latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        assert "has been to" in post.content
        review = Review.update_item_review(
            self.place, self.identity, "Worth a visit", "Huge screen.", visibility=0
        )
        assert review is not None and review.latest_post_id is not None
        post = Takahe.get_post(review.latest_post_id)
        assert post is not None and post.type_data is not None
        assert post.type == "Article"
        related = post.type_data["object"]["relatedWith"]
        assert related[0]["type"] == "Review"
        assert related[0]["withRegardTo"] == self.place.absolute_url
        assert _tags(post.type_data)[0]["type"] == "Place"

    def test_remote_pieces_round_trip(self):
        Mark(self.identity, self.place).update(
            ShelfType.COMPLETE, None, 6, visibility=0
        )
        member = ShelfMember.objects.get(owner=self.identity, item=self.place)
        rating = Rating.objects.get(owner=self.identity, item=self.place)
        member_obj, rating_obj = member.ap_object, rating.ap_object
        member.delete()
        rating.delete()
        result = ShelfMember.update_by_ap_object(
            self.identity, self.place, member_obj, _remote_post(self.identity.pk, 1)
        )
        assert result is not None
        assert result.parent.shelf_type == ShelfType.COMPLETE
        result = Rating.update_by_ap_object(
            self.identity, self.place, rating_obj, _remote_post(self.identity.pk, 2)
        )
        assert result is not None
        assert result.grade == 6


@pytest.mark.django_db(databases="__all__")
class TestPlaceFromPeer:
    def test_peer_place_payload(self):
        url = "https://peer.example/place/0abc"
        payload = {
            "id": url,
            "type": "Place",
            "category": "place",
            "title": "Le Grand Rex",
            "localized_title": [{"lang": "fr", "text": "Le Grand Rex"}],
            "localized_description": [],
            "kind": "venue",
            "place_type": "cinema",
            "latitude": 48.8705334,
            "longitude": 2.3476486,
            "address": {"street": None, "locality": "Paris", "country": "FR"},
            "within": {
                "id": "https://peer.example/place/0def",
                "uuid": "0def",
                "url": "/place/0def",
                "api_url": "/api/place/0def",
                "title": "Paris",
                "kind": "city",
            },
            "external_resources": [],
        }
        with patch.object(FediverseInstance, "get_json_from_url", return_value=payload):
            resource = FediverseInstance(url).get_resource_ready()
        assert resource is not None
        place = resource.item
        assert isinstance(place, Place)
        assert place.kind == PlaceKind.VENUE
        assert place.place_type == PlaceType.CINEMA
        assert (place.latitude, place.longitude) == (48.8705334, 2.3476486)
        assert place.address == {"locality": "Paris", "country": "FR"}
        # a peer's within points at its own catalog, so it is not copied
        assert place.within_id is None


@pytest.mark.django_db(databases="__all__")
class TestPlaceDisabledShelves:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Le Grand Rex"}]
        )
        self.user = User.register(email="placeshelf@test.com", username="placeshelf")
        self.identity = self.user.identity

    def _api_mark(self, item: Item, shelf_type: str):
        app = Takahe.get_or_create_app(
            "Place shelf tests",
            "https://example.org",
            "https://example.org/callback",
            owner_pk=self.identity.pk,
        )
        token = Takahe.refresh_token(app, self.identity.pk, self.user.pk)
        return Client().post(
            f"/api/me/shelf/item/{item.uuid}",
            data=json.dumps({"shelf_type": shelf_type, "visibility": 0}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def test_api(self):
        for shelf_type in ("progress", "dropped"):
            r = self._api_mark(self.place, shelf_type)
            assert r.status_code == 400
            assert r.json()["message"] == (
                f"shelf_type {shelf_type} is not available for place"
            )
        assert Mark(self.identity, self.place).shelf_type is None
        assert self._api_mark(self.place, "complete").status_code == 200
        assert Mark(self.identity, self.place).shelf_type == ShelfType.COMPLETE
        show = Performance.objects.create(
            localized_title=[{"lang": "en", "text": "A show"}]
        )
        assert self._api_mark(show, "progress").status_code == 200

    def test_web(self):
        client = Client()
        client.force_login(self.user, backend="mastodon.auth.OAuth2Backend")
        data = {"status": "progress", "visibility": 0, "rating_grade": 0}
        r = client.post(reverse("journal:mark", args=[self.place.uuid]), data)
        assert r.status_code == 400
        r = client.post(reverse("journal:follow", args=[self.place.uuid]))
        assert r.status_code == 400
        assert Mark(self.identity, self.place).shelf_type is None
        # the same form with an enabled shelf is valid and saves
        data["status"] = "complete"
        r = client.post(reverse("journal:mark", args=[self.place.uuid]), data)
        assert r.status_code < 400
        assert Mark(self.identity, self.place).shelf_type == ShelfType.COMPLETE

    def test_csv_import(self):
        importer = CsvImporter.create(user=self.user, file="x.zip", visibility=0)
        row = {"title": "Le Grand Rex", "links": self.place.absolute_url}
        assert importer.import_mark({**row, "status": "progress"}) == "skipped"
        assert importer.import_mark({**row, "status": "dropped"}) == "skipped"
        assert Mark(self.identity, self.place).shelf_type is None
        assert importer.import_mark({**row, "status": "wishlist"}) == "imported"
        assert Mark(self.identity, self.place).shelf_type == ShelfType.WISHLIST

    def test_ndjson_import(self):
        importer = NdjsonImporter.create(user=self.user, file="x.zip", visibility=0)
        importer.items = {self.place.absolute_url: self.place}

        def member(status: str) -> dict:
            return {
                "visibility": 0,
                "content": {
                    "status": status,
                    "withRegardTo": self.place.absolute_url,
                    "published": "2024-01-01T00:00:00+00:00",
                    "updated": "2024-01-01T00:00:00+00:00",
                },
            }

        assert importer.import_shelf_member(member("progress")) == "skipped"
        assert Mark(self.identity, self.place).shelf_type is None
        assert importer.import_shelf_member(member("complete")) == "imported"
        assert Mark(self.identity, self.place).shelf_type == ShelfType.COMPLETE

    def test_inbound_status(self):
        remote = _make_remote_identity("placeremote")
        obj = {
            "status": "progress",
            "published": "2024-01-01T00:00:00+00:00",
            "updated": "2024-01-01T00:00:00+00:00",
        }
        post = _remote_post(remote.pk, 3)
        assert ShelfMember.update_by_ap_object(remote, self.place, obj, post) is None
        assert not ShelfMember.objects.filter(owner=remote, item=self.place).exists()
        obj["status"] = "complete"
        result = ShelfMember.update_by_ap_object(remote, self.place, obj, post)
        assert result is not None
        assert result.parent.shelf_type == ShelfType.COMPLETE

    def test_inbound_shelf_mirror(self):
        remote = _make_remote_identity("placemirror")
        book = Edition.objects.create(title="A book")
        shelf = Shelf(
            owner=remote,
            shelf_type=ShelfType.PROGRESS.value,
            local=False,
            remote_id="https://remote.example/users/placemirror/shelf/progress",
            visibility=0,
        )
        shelf.save(post_when_save=False, index_when_save=False)
        entries = [
            {"type": "ShelfItem", "withRegardTo": self.place.absolute_url},
            {"type": "ShelfItem", "withRegardTo": book.absolute_url},
        ]
        assert Shelf._sync_members_from_ap(shelf, entries) == 0
        assert [m.item_id for m in shelf.members.all()] == [book.pk]
