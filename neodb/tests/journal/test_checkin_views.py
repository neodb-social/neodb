import re
from datetime import timedelta
from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.template.loader import get_template
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from catalog.models import Movie, Place
from journal.models import Attachment, Checkin, Mark, ShelfType
from users.models import User


def _upload(name: str = "photo.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


def _client(user: User) -> Client:
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return client


@pytest.mark.django_db(databases="__all__")
class TestCheckinViews:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Le Grand Rex"}]
        )
        self.user = User.register(email="checkinweb@test.com", username="checkinweb")
        self.other = User.register(email="otherweb@test.com", username="otherweb")
        self.identity = self.user.identity
        self.client = _client(self.user)
        self.url = reverse("journal:checkin", args=[self.place.uuid])

    def test_dialog(self):
        r = self.client.get(self.url)
        assert r.status_code == 200
        html = r.content.decode()
        assert 'name="visit_time"' in html
        assert 'name="photos"' in html
        assert 'enctype="multipart/form-data"' in html
        movie = Movie.objects.create(localized_title=[{"lang": "en", "text": "M"}])
        r = self.client.get(reverse("journal:checkin", args=[movie.uuid]))
        assert r.status_code == 400
        assert Client().get(self.url).status_code == 302

    def test_dialog_refuses_merged_or_deleted_place(self):
        merged = Place.objects.create(localized_title=[{"lang": "en", "text": "Old"}])
        merged.merge_to(self.place)
        url = reverse("journal:checkin", args=[merged.uuid])
        assert self.client.get(url).status_code == 404
        assert self.client.post(url, {"visibility": 0}).status_code == 404
        deleted = Place.objects.create(localized_title=[{"lang": "en", "text": "Gone"}])
        deleted.delete()
        url = reverse("journal:checkin", args=[deleted.uuid])
        assert self.client.post(url, {"visibility": 0}).status_code == 404
        assert not Checkin.objects.exists()

    def test_dialog_defaults_from_preference(self):
        preference = self.user.preference
        preference.default_visibility = 2
        preference.mastodon_default_repost = True
        preference.save()
        form = self.client.get(self.url).context["form"]
        assert form["visibility"].value() == 2
        assert form["share_to_mastodon"].value() is True
        checkin = Checkin.check_in(self.identity, self.place, visibility=1)
        url = reverse("journal:checkin", args=[self.place.uuid, checkin.uuid])
        form = self.client.get(url).context["form"]
        assert form["visibility"].value() == 1
        assert form["share_to_mastodon"].value() is False

    def test_create_and_edit(self):
        r = self.client.post(
            self.url,
            {
                "content": "Front row",
                "visit_time": "2025-03-01T20:30",
                "visibility": 1,
                "photos": [_upload()],
            },
            HTTP_REFERER=self.place.url,
        )
        assert r.status_code == 302
        checkin = Checkin.objects.get(owner=self.identity)
        assert checkin.content == "Front row"
        assert checkin.visibility == 1
        assert checkin.created_time.year == 2025
        photos = checkin.attachment_list
        assert len(photos) == 1
        assert Mark(self.identity, self.place).shelf_type == ShelfType.COMPLETE
        edit_url = reverse("journal:checkin", args=[self.place.uuid, checkin.uuid])
        assert self.client.get(edit_url).status_code == 200
        r = self.client.post(
            edit_url,
            {
                "content": "Back row",
                "visit_time": "2025-03-01T20:30",
                "visibility": 1,
                "remove_photos": [photos[0].uuid],
            },
        )
        assert r.status_code == 302
        checkin.refresh_from_db()
        assert checkin.content == "Back row"
        assert checkin.attachment_list == []
        assert Checkin.objects.filter(owner=self.identity).count() == 1
        # nobody else can edit it
        r = _client(self.other).get(edit_url)
        assert r.status_code == 404

    def test_edit_keeps_the_seconds(self):
        visit = timezone.now().replace(second=42, microsecond=123) - timedelta(days=1)
        checkin = Checkin.check_in(self.identity, self.place, created_time=visit)
        edit_url = reverse("journal:checkin", args=[self.place.uuid, checkin.uuid])
        html = self.client.get(edit_url).content.decode()
        shown = re.search(r'name="visit_time" value="([^"]+)"', html)
        assert shown
        data = {"content": "Edited", "visit_time": shown[1], "visibility": 0}
        assert self.client.post(edit_url, data).status_code == 302
        checkin.refresh_from_db()
        assert checkin.content == "Edited"
        assert checkin.created_time == visit
        # another minute is taken as given
        later = (visit + timedelta(minutes=1)).replace(second=0, microsecond=0)
        data["visit_time"] = timezone.localtime(later).strftime("%Y-%m-%dT%H:%M")
        assert self.client.post(edit_url, data).status_code == 302
        checkin.refresh_from_db()
        assert checkin.created_time == later

    def test_photo_limits(self):
        r = self.client.post(
            self.url,
            {"visibility": 0, "photos": [_upload(f"{n}.png") for n in range(5)]},
        )
        assert r.status_code == 400
        bad = SimpleUploadedFile("x.png", b"not an image", content_type="image/png")
        r = self.client.post(self.url, {"visibility": 0, "photos": [bad]})
        assert r.status_code == 400
        bad.seek(0)
        r = self.client.post(self.url, {"visibility": 0, "photos": [_upload(), bad]})
        assert r.status_code == 400
        assert not Checkin.objects.exists()
        # the valid photo of a refused form is not stored
        assert not Attachment.objects.filter(owner=self.identity).exists()

    def _menu(self, checkin: Checkin) -> str:
        post = checkin.latest_post
        assert post is not None
        post.__dict__["piece"] = checkin
        request = RequestFactory().get("/")
        request.user = self.user
        return get_template("_post_action_menu.html").render(
            {"request": request, "post": post, "piece": checkin}
        )

    def test_post_menu_edit(self):
        checkin = Checkin.check_in(self.identity, self.place, "here")
        edit_url = reverse("journal:checkin", args=[self.place.uuid, checkin.uuid])
        assert edit_url in self._menu(checkin)
        # the dialog refuses a check-in at an item that is no longer a place
        checkin.item = Movie.objects.create(
            localized_title=[{"lang": "en", "text": "M"}]
        )
        assert edit_url not in self._menu(checkin)
        assert reverse(
            "journal:checkin", args=[checkin.item.uuid, checkin.uuid]
        ) not in (self._menu(checkin))
        # a visit of a mark is changed in the mark
        movie = Movie.objects.create(localized_title=[{"lang": "en", "text": "N"}])
        Mark(self.identity, movie).update(
            ShelfType.COMPLETE, "", None, [], 0, place=self.place, place_private=True
        )
        linked = Checkin.objects.get(owner=self.identity, source__isnull=False)
        assert linked.latest_post_id is not None
        linked_url = reverse("journal:checkin", args=[self.place.uuid, linked.uuid])
        assert linked_url not in self._menu(linked)

    def test_page_and_visibility(self):
        public = Checkin.check_in(self.identity, self.place, "hello", visibility=0)
        private = Checkin.check_in(self.identity, self.place, "secret", visibility=2)
        page = reverse("journal:checkin_retrieve", args=[public.uuid])
        assert public.url == page
        r = Client().get(page)
        assert r.status_code == 200
        assert "hello" in r.content.decode()
        assert self.place.display_title in r.content.decode()
        page = reverse("journal:checkin_retrieve", args=[private.uuid])
        assert self.client.get(page).status_code == 200
        assert _client(self.other).get(page).status_code == 404
        assert Client().get(page).status_code == 404
        fragment = reverse("catalog:checkins", args=["place", self.place.uuid])
        html = _client(self.other).get(fragment).content.decode()
        assert "hello" in html and "secret" not in html
        html = self.client.get(fragment).content.decode()
        assert "hello" in html and "secret" in html

    def test_ap_object(self):
        checkin = Checkin.check_in(self.identity, self.place, "hello", visibility=0)
        r = Client().get(checkin.url, HTTP_ACCEPT="application/activity+json")
        assert r.status_code == 200
        data = r.json()
        assert data["type"] == "Checkin"
        assert data["withRegardTo"] == self.place.absolute_url

    def test_delete(self):
        checkin = Checkin.check_in(self.identity, self.place, "hello")
        url = reverse("journal:checkin_delete", args=[checkin.uuid])
        assert _client(self.other).post(url).status_code == 403
        r = self.client.post(url + f"?return_url={self.place.url}")
        assert r.status_code == 302
        assert not Checkin.objects.filter(pk=checkin.pk).exists()

    def test_post_page(self):
        checkin = Checkin.check_in(self.identity, self.place, "hello")
        post_url = reverse(
            "journal:post_view", args=[self.identity.handle, checkin.latest_post_id]
        )
        html = self.client.get(post_url).content.decode()
        assert self.place.url in html
        assert reverse("journal:checkin", args=[self.place.uuid, checkin.uuid]) in html
        assert reverse("journal:checkin_delete", args=[checkin.uuid]) in html
        html = _client(self.other).get(post_url).content.decode()
        assert self.place.url in html
        assert reverse("journal:checkin_delete", args=[checkin.uuid]) not in html

    def test_deleted_related_item_is_hidden(self):
        movie = Movie.objects.create(localized_title=[{"lang": "en", "text": "Gone"}])
        checkin = Checkin.check_in(
            self.identity, self.place, "hello", related_item=movie
        )
        assert movie.url in self.client.get(checkin.url).content.decode()
        movie.delete()
        html = self.client.get(checkin.url).content.decode()
        assert movie.url not in html
        assert "hello" in html

    def test_recast_place(self):
        checkin = Checkin.check_in(self.identity, self.place, "hello")
        self.place.recast_to(Movie)
        assert self.client.get(checkin.url).status_code == 200
        r = self.client.get(
            reverse("journal:checkin", args=[self.place.uuid, checkin.uuid])
        )
        assert r.status_code == 400
        url = reverse("journal:checkin_delete", args=[checkin.uuid])
        assert self.client.post(url).status_code == 302
        assert not Checkin.objects.filter(pk=checkin.pk).exists()

    def test_place_page(self):
        html = self.client.get(self.place.url).content.decode()
        assert reverse("catalog:checkins", args=["place", self.place.uuid]) in html
        assert self.url in html

    def test_fragment_queries(self):
        fragment = reverse("catalog:checkins", args=["place", self.place.uuid])

        def count() -> int:
            with (
                CaptureQueriesContext(connections["default"]) as journal,
                CaptureQueriesContext(connections["takahe"]) as federation,
            ):
                assert self.client.get(fragment).status_code == 200
            return len(journal.captured_queries) + len(federation.captured_queries)

        Checkin.check_in(self.identity, self.place, "mine")
        Checkin.check_in(self.other.identity, self.place, "theirs")
        count()
        before = count()
        for n in range(3):
            user = User.register(email=f"more{n}@test.com", username=f"more{n}")
            Checkin.check_in(user.identity, self.place, f"more {n}")
            Checkin.check_in(self.identity, self.place, f"mine {n}")
        assert count() == before
