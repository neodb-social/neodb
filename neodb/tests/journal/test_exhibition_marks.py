import json
from datetime import date
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse

from catalog.models import (
    Exhibition,
    ExternalResource,
    IdType,
    Item,
    ItemCategory,
    Place,
)
from catalog.sites.fedi import FediverseInstance
from journal.importers import CsvImporter, NdjsonImporter
from journal.models import Mark, ShelfManager, ShelfMember, ShelfType
from takahe.ap_handlers import _parse_items
from takahe.utils import Takahe
from tests.journal.test_place_marks import _remote_post, _tags
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import User


def _exhibition(title: str, **kwargs) -> Exhibition:
    return Exhibition.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _venue(title: str, osm_id: str | None = None) -> Place:
    place = Place.objects.create(localized_title=[{"lang": "en", "text": title}])
    if osm_id:
        ExternalResource.objects.create(
            item=place,
            id_type=IdType.OpenStreetMap,
            id_value=osm_id,
            url=f"https://www.openstreetmap.org/{osm_id}",
        )
    return place


class TestExhibitionShelfLabels:
    def test_labels(self):
        cat = ItemCategory.Exhibition
        labels = {k: str(v) for k, v in ShelfManager.get_labels_for_category(cat)}
        assert labels[ShelfType.WISHLIST] == "Exhibitions to see"
        assert labels[ShelfType.COMPLETE] == "Exhibitions seen"
        assert labels["reviewed"] == "Exhibitions reviewed"
        assert ShelfManager.get_action_label(ShelfType.WISHLIST, cat) == "want to see"
        assert ShelfManager.get_status_label(ShelfType.WISHLIST, cat) == "to see"
        assert ShelfManager.get_status_label(ShelfType.COMPLETE, cat) == "seen"
        assert ShelfManager.get_label(ShelfType.PROGRESS, cat) == ""
        assert ShelfManager.get_label(ShelfType.DROPPED, cat) == ""

    def test_accepts_shelf(self):
        cat = ItemCategory.Exhibition
        assert ShelfManager.accepts_shelf(ShelfType.WISHLIST, cat)
        assert ShelfManager.accepts_shelf("complete", cat)
        assert not ShelfManager.accepts_shelf(ShelfType.PROGRESS, cat)
        assert not ShelfManager.accepts_shelf("dropped", cat)


@pytest.mark.django_db(databases="__all__")
class TestExhibitionMarks:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.exhibition = _exhibition("Matisse", opening_date=date(2024, 5, 1))
        self.user = User.register(email="exhmark@test.com", username="exhmark")
        self.identity = self.user.identity

    def test_mark_dialog_skips_disabled_shelves(self):
        client = Client()
        client.force_login(self.user, backend="mastodon.auth.OAuth2Backend")
        r = client.get(reverse("journal:mark", args=[self.exhibition.uuid]))
        assert r.status_code == 200
        html = r.content.decode()
        assert 'data-value="wishlist"' in html
        assert 'data-value="complete"' in html
        assert 'data-value="progress"' not in html
        assert 'data-value="dropped"' not in html

    def test_marks_federate(self):
        Mark(self.identity, self.exhibition).update(
            ShelfType.WISHLIST, "next week", 8, visibility=0
        )
        post_id = Mark(self.identity, self.exhibition).latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None and post.type_data is not None
        assert "wants to see" in post.content
        tags = _tags(post.type_data)
        assert tags[0]["type"] == "Exhibition"
        assert tags[0]["href"] == self.exhibition.absolute_url
        # what a receiver does with the same object
        assert _parse_items(post.type_data["object"]["tag"]) == tags
        assert Item.get_by_ap_object(tags[0]) == self.exhibition

        Mark(self.identity, self.exhibition).update(ShelfType.COMPLETE, visibility=0)
        post_id = Mark(self.identity, self.exhibition).latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        assert "saw" in post.content

    def test_remote_piece_round_trip(self):
        Mark(self.identity, self.exhibition).update(ShelfType.COMPLETE, visibility=0)
        member = ShelfMember.objects.get(owner=self.identity, item=self.exhibition)
        obj = member.ap_object
        member.delete()
        post = _remote_post(self.identity.pk, 1)
        result = ShelfMember.update_by_ap_object(
            self.identity, self.exhibition, obj, post
        )
        assert result is not None
        assert result.parent.shelf_type == ShelfType.COMPLETE


@pytest.mark.django_db(databases="__all__")
class TestExhibitionFromPeer:
    """The document one NeoDB server serves, as another one reads it."""

    def _peer_document(self, exhibition: Exhibition) -> dict:
        r = Client().get(
            exhibition.url, headers={"Accept": "application/activity+json"}
        )
        assert r.status_code == 200
        doc = r.json()
        assert doc["type"] == "Exhibition"
        # the same document, as served by a peer
        doc["id"] = f"https://peer.example/exhibition/{exhibition.uuid}"
        if doc.get("venue"):
            doc["venue"]["id"] = f"https://peer.example/place/{doc['venue']['uuid']}"
        return doc

    def _receive(self, doc: dict) -> Exhibition:
        with patch.object(FediverseInstance, "get_json_from_url", return_value=doc):
            resource = FediverseInstance(doc["id"]).get_resource_ready()
        assert resource is not None
        item = resource.item
        assert isinstance(item, Exhibition)
        return item

    def test_venue_linked_by_hard_id(self):
        moma = _venue("MoMA", "way/11")
        origin = _exhibition(
            "Matisse",
            venue=moma,
            opening_date=date(2024, 5, 1),
            closing_date=date(2024, 9, 1),
            organizer=["MoMA"],
            artist=["Henri Matisse"],
        )
        origin.sync_credits_from_metadata()
        doc = self._peer_document(origin)
        assert doc["venue"]["external_resources"] == [
            {"url": "https://www.openstreetmap.org/way/11"}
        ]
        copy = self._receive(doc)
        assert copy.pk != origin.pk
        assert copy.venue_id == moma.pk
        assert not copy.location
        assert copy.opening_date == date(2024, 5, 1)
        assert copy.closing_date == date(2024, 9, 1)
        assert copy.artist == ["Henri Matisse"]

    def test_unknown_venue_goes_to_location(self):
        hall = _venue("Javits Center")
        origin = _exhibition("Comic Con", kind="convention", venue=hall)
        doc = self._peer_document(origin)
        assert doc["venue"]["external_resources"] == []
        # the peer's own place URL is not a hard id here, and is not fetched
        copy = self._receive(doc)
        assert copy.venue_id is None
        assert copy.location == "Javits Center"
        assert copy.kind == "convention"


@pytest.mark.django_db(databases="__all__")
class TestExhibitionDisabledShelves:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.exhibition = _exhibition("Matisse")
        self.user = User.register(email="exhshelf@test.com", username="exhshelf")
        self.identity = self.user.identity

    def _api_mark(self, shelf_type: str):
        app = Takahe.get_or_create_app(
            "Exhibition shelf tests",
            "https://example.org",
            "https://example.org/callback",
            owner_pk=self.identity.pk,
        )
        token = Takahe.refresh_token(app, self.identity.pk, self.user.pk)
        return Client().post(
            f"/api/me/shelf/item/{self.exhibition.uuid}",
            data=json.dumps({"shelf_type": shelf_type, "visibility": 0}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def test_api(self):
        for shelf_type in ("progress", "dropped"):
            r = self._api_mark(shelf_type)
            assert r.status_code == 400
            assert r.json()["message"] == (
                f"shelf_type {shelf_type} is not available for exhibition"
            )
        assert Mark(self.identity, self.exhibition).shelf_type is None
        assert self._api_mark("complete").status_code == 200
        assert Mark(self.identity, self.exhibition).shelf_type == ShelfType.COMPLETE

    def test_web(self):
        client = Client()
        client.force_login(self.user, backend="mastodon.auth.OAuth2Backend")
        url = reverse("journal:mark", args=[self.exhibition.uuid])
        data = {"status": "dropped", "visibility": 0, "rating_grade": 0}
        assert client.post(url, data).status_code == 400
        assert Mark(self.identity, self.exhibition).shelf_type is None
        data["status"] = "wishlist"
        assert client.post(url, data).status_code < 400
        assert Mark(self.identity, self.exhibition).shelf_type == ShelfType.WISHLIST

    def test_csv_import(self):
        importer = CsvImporter.create(user=self.user, file="x.zip", visibility=0)
        row = {"title": "Matisse", "links": self.exhibition.absolute_url}
        assert importer.import_mark({**row, "status": "progress"}) == "skipped"
        assert Mark(self.identity, self.exhibition).shelf_type is None
        assert importer.import_mark({**row, "status": "complete"}) == "imported"
        assert Mark(self.identity, self.exhibition).shelf_type == ShelfType.COMPLETE

    def test_ndjson_import(self):
        importer = NdjsonImporter.create(user=self.user, file="x.zip", visibility=0)
        importer.items = {self.exhibition.absolute_url: self.exhibition}

        def member(status: str) -> dict:
            return {
                "visibility": 0,
                "content": {
                    "status": status,
                    "withRegardTo": self.exhibition.absolute_url,
                    "published": "2024-01-01T00:00:00+00:00",
                    "updated": "2024-01-01T00:00:00+00:00",
                },
            }

        assert importer.import_shelf_member(member("dropped")) == "skipped"
        assert Mark(self.identity, self.exhibition).shelf_type is None
        assert importer.import_shelf_member(member("wishlist")) == "imported"
        assert Mark(self.identity, self.exhibition).shelf_type == ShelfType.WISHLIST

    def test_inbound_status(self):
        remote = _make_remote_identity("exhremote")
        obj = {
            "status": "progress",
            "published": "2024-01-01T00:00:00+00:00",
            "updated": "2024-01-01T00:00:00+00:00",
        }
        post = _remote_post(remote.pk, 3)
        item = self.exhibition
        assert ShelfMember.update_by_ap_object(remote, item, obj, post) is None
        assert not ShelfMember.objects.filter(owner=remote, item=item).exists()
        obj["status"] = "complete"
        result = ShelfMember.update_by_ap_object(remote, item, obj, post)
        assert result is not None
        assert result.parent.shelf_type == ShelfType.COMPLETE
