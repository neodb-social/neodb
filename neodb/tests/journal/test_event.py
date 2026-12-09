import os
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import translation

from PIL import Image

from catalog.models import Edition, Item, Movie, Place
from journal.models import (
    Event,
    EventStatus,
    local_times,
    update_journal_for_merged_item,
)
from journal.models.event import kept_online_url
from journal.models.utils import journal_exists_for_item
from takahe.models import Post
from users.models import User

NEW_YORK = ZoneInfo("America/New_York")
TOKYO = ZoneInfo("Asia/Tokyo")


def _client(user: User) -> Client:
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return client


def _png_upload() -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (2, 2), "red").save(buf, format="PNG")
    return SimpleUploadedFile("c.png", buf.getvalue(), content_type="image/png")


def _event(owner, **kwargs) -> Event:
    start = kwargs.pop("start_time", datetime(2026, 12, 12, 19, 0, tzinfo=NEW_YORK))
    return Event.update_local_event(
        owner,
        title=kwargs.pop("title", "Book club"),
        start_time=start,
        timezone=kwargs.pop("timezone", "America/New_York"),
        **kwargs,
    )


def test_local_times_new_york_seen_from_tokyo():
    start, end = local_times(
        date(2026, 12, 12), time(19, 0), None, time(21, 30), NEW_YORK, False
    )
    assert start == datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
    assert end == datetime(2026, 12, 13, 2, 30, tzinfo=UTC)
    # Saturday evening in New York is Sunday morning in Tokyo
    assert start.astimezone(TOKYO) == datetime(2026, 12, 13, 9, 0, tzinfo=TOKYO)


def test_local_times_daylight_saving_boundary():
    # New York falls back at 02:00 on 1 November 2026: 00:00 to 03:00 local
    # is four hours long
    start, end = local_times(
        date(2026, 11, 1), time(0, 0), None, time(3, 0), NEW_YORK, False
    )
    assert end is not None and end - start == timedelta(hours=4)
    # 02:30 on 8 March 2026 does not exist; it is read with the offset before
    start, _end = local_times(
        date(2026, 3, 8), time(2, 30), None, None, NEW_YORK, False
    )
    assert start == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)


def test_local_times_all_day():
    start, end = local_times(
        date(2026, 12, 24), None, date(2026, 12, 26), None, NEW_YORK, True
    )
    assert start == datetime(2026, 12, 24, 0, 0, tzinfo=NEW_YORK)
    # exclusive end, as DTEND of iCalendar
    assert end == datetime(2026, 12, 27, 0, 0, tzinfo=NEW_YORK)
    start, end = local_times(date(2026, 12, 24), None, None, None, NEW_YORK, True)
    assert end is not None and end - start == timedelta(days=1)


def test_local_times_needs_clock_times():
    with pytest.raises(ValidationError):
        local_times(date(2026, 12, 12), None, None, None, NEW_YORK, False)
    with pytest.raises(ValidationError):
        local_times(
            date(2026, 12, 12), time(19), date(2026, 12, 13), None, NEW_YORK, False
        )


@pytest.mark.django_db(databases="__all__")
class TestEvent:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.user = User.register(email="event@test.com", username="eventer")
        self.other = User.register(email="guest@test.com", username="guest")
        self.identity = self.user.identity
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Cafe Lalo"}],
            latitude=40.7834,
            longitude=-73.9783,
            address={"street": "201 W 83rd St", "locality": "New York"},
        )
        self.book = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "A book"}]
        )

    def test_create_posts_an_event(self):
        event = _event(
            self.identity,
            body="We read *A book*.",
            end_time=datetime(2026, 12, 12, 21, 0, tzinfo=NEW_YORK),
            place=self.place,
            related_item=self.book,
            tags=["books", "books", "club"],
        )
        assert event.sequence == 0
        assert event.normalized_tags == ["books", "club"]
        post = event.latest_post
        assert post is not None
        assert post.type == "Event"
        assert "Book club" in post.content
        assert "Cafe Lalo" in post.content
        assert event.absolute_url in post.content
        assert post.type_data is not None
        obj = post.type_data["object"]
        assert obj["type"] == "Event"
        assert obj["name"] == "Book club"
        assert obj["startTime"] == "2026-12-12T19:00:00-05:00"
        assert obj["endTime"] == "2026-12-12T21:00:00-05:00"
        assert obj["location"]["url"] == self.place.absolute_url
        assert "id" not in obj

    def test_rules(self):
        start = datetime(2026, 12, 12, 19, 0, tzinfo=NEW_YORK)
        with pytest.raises(ValidationError):
            _event(self.identity, title=" ")
        with pytest.raises(ValidationError):
            _event(self.identity, end_time=start)
        with pytest.raises(ValidationError):
            _event(self.identity, timezone="Mars/Olympus")
        with pytest.raises(ValidationError):
            _event(self.identity, related_item=self.place)
        with pytest.raises(ValidationError):
            _event(self.identity, status="postponed")
        assert not Event.objects.exists()

    def test_when_text_in_zones(self):
        event = _event(
            self.identity, end_time=datetime(2026, 12, 12, 21, 0, tzinfo=NEW_YORK)
        )
        with translation.override("en"):
            assert event.when_text() == "Sat, Dec. 12, 2026 7 p.m. – 9 p.m. (EST)"
            assert event.when_text(TOKYO) == "Sun, Dec. 13, 2026 9 a.m. – 11 a.m. (JST)"
        assert event.shows_other_zone(TOKYO)
        assert not event.shows_other_zone(NEW_YORK)

    def test_all_day(self):
        start, end = local_times(
            date(2026, 12, 24), None, date(2026, 12, 25), None, NEW_YORK, True
        )
        event = _event(self.identity, start_time=start, end_time=end, all_day=True)
        event.refresh_from_db()
        assert event.first_date == date(2026, 12, 24)
        assert event.last_date == date(2026, 12, 25)
        # the dates of the event zone, whatever zone looks at it
        with translation.override("en"):
            assert event.when_text(TOKYO) == "Thu, Dec. 24, 2026 – Fri, Dec. 25, 2026"
        assert not event.shows_other_zone(TOKYO)
        assert event.is_over(datetime(2026, 12, 26, 5, 0, tzinfo=UTC))
        assert not event.is_over(datetime(2026, 12, 26, 4, 59, tzinfo=UTC))

    def test_edit_counts_sequence_and_cancel_keeps_data(self):
        event = _event(self.identity, place=self.place, body="Bring the book")
        post_pk = event.latest_post_id
        event = _event(self.identity, event=event, place=self.place, body="Changed")
        assert event.sequence == 1
        assert event.latest_post_id == post_pk
        event.cancel()
        event.refresh_from_db()
        assert event.status == EventStatus.CANCELLED
        assert event.sequence == 2
        assert event.body == "Changed"
        assert event.place == self.place
        post = Post.objects.get(pk=post_pk)
        assert post.content.startswith("<p>Book club</p><p>Cancelled: ")

    def test_text_venue(self):
        event = _event(self.identity, location_name="Back room", address="12 Main St")
        assert event.venue_name == "Back room"
        assert event.ap_object["location"] == {
            "type": "Place",
            "name": "Back room",
            "address": "12 Main St",
        }
        # a place replaces the text venue
        event = _event(
            self.identity,
            event=event,
            place=self.place,
            location_name="Back room",
            address="12 Main St",
        )
        assert event.location_name == ""
        assert event.venue_name == "Cafe Lalo"

    def test_place_merge_and_recast(self):
        event = _event(self.identity, place=self.place, related_item=self.book)
        other = Place.objects.create(localized_title=[{"lang": "en", "text": "Lalo"}])
        self.place.merge_to(other)
        update_journal_for_merged_item(self.place.uuid)
        event.refresh_from_db()
        assert event.place == other
        book2 = Edition.objects.create(localized_title=[{"lang": "en", "text": "B"}])
        self.book.merge_to(book2)
        update_journal_for_merged_item(self.book.uuid)
        event.refresh_from_db()
        assert event.related_item == book2
        other.recast_to(Movie)
        event.refresh_from_db()
        assert event.place is None
        assert event.location_name == "Lalo"

    def test_place_of_an_event_is_in_use(self):
        place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Hall"}],
            address={"street": "1 Main St", "locality": "Springfield"},
        )
        assert not journal_exists_for_item(place)
        event = _event(self.identity, place=place, related_item=self.book)
        # so it is not deleted, nor merged without care
        assert journal_exists_for_item(place)
        # what an event is about is a soft link, as for a check-in
        assert not journal_exists_for_item(self.book)
        # merged into an item of another kind (merge_to refuses that, but a
        # target recast later is one), the venue stays as text
        movie = Movie.objects.create(localized_title=[{"lang": "en", "text": "M"}])
        Item.objects.filter(pk=place.pk).update(merged_to_item=movie)
        update_journal_for_merged_item(place.uuid)
        event.refresh_from_db()
        assert event.place is None
        assert event.location_name == "Hall"
        assert event.address == place.display_address
        assert event.address

    def test_online_link_must_be_http(self):
        for bad in ("javascript:alert(1)", "ftp://files.example/x", "https://"):
            with pytest.raises(ValidationError):
                _event(self.identity, online_url=bad)
        assert _event(self.identity, online_url="http://meet.example/r").online_url
        # an archive with a bad link imports without it
        assert kept_online_url("javascript:alert(1)") == ""
        assert kept_online_url("https://meet.example/r") == "https://meet.example/r"
        # a stored link loads whatever it is
        event = _event(self.identity)
        Event.objects.filter(pk=event.pk).update(online_url="ftp://old.example")
        event.refresh_from_db()
        assert event.online_url == "ftp://old.example"


@pytest.mark.django_db(databases="__all__")
class TestEventViews:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.user = User.register(email="eventweb@test.com", username="eventweb")
        self.other = User.register(email="otherev@test.com", username="otherev")
        self.identity = self.user.identity
        self.client = _client(self.user)
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Cafe Lalo"}]
        )
        self.book = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "A book"}]
        )

    def _form(self, **kwargs) -> dict:
        data = {
            "title": "Film night",
            "start_date": "2026-12-12",
            "start_clock": "19:00",
            "end_date": "",
            "end_clock": "21:00",
            "timezone": "America/New_York",
            "status": "confirmed",
            "visibility": "0",
            "language": "en",
            "place": self.place.uuid,
            "body": "Popcorn",
        }
        data.update(kwargs)
        return data

    def test_compose_prefills_place_and_item(self):
        url = reverse("journal:event_compose")
        r = self.client.get(url, {"place": self.place.uuid, "item": self.book.uuid})
        assert r.status_code == 200
        html = r.content.decode()
        assert f'value="{self.place.uuid}"' in html
        assert self.book.absolute_url in html
        assert Client().get(url).status_code == 302

    def test_create_edit_cancel_delete(self):
        r = self.client.post(reverse("journal:event_compose"), self._form())
        assert r.status_code == 302
        event = Event.objects.get(owner=self.identity)
        assert r["Location"] == event.url
        assert event.place == self.place
        assert event.start_time == datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
        assert event.end_time == datetime(2026, 12, 13, 2, 0, tzinfo=UTC)
        page = self.client.get(event.url)
        assert page.status_code == 200
        assert "Cafe Lalo" in page.content.decode()
        r = self.client.post(
            event.edit_url, self._form(title="Film night 2", related_item=self.book.url)
        )
        assert r.status_code == 302
        event.refresh_from_db()
        assert event.title == "Film night 2"
        assert event.related_item == self.book
        assert event.sequence == 1
        r = self.client.post(event.cancel_url)
        assert r.status_code == 302
        event.refresh_from_db()
        assert event.is_cancelled
        assert "Cancelled" in self.client.get(event.url).content.decode()
        r = self.client.post(event.delete_url)
        assert r.status_code == 302
        assert not Event.objects.filter(pk=event.pk).exists()

    def test_cover_replace_and_remove(self, tmp_path):
        with override_settings(MEDIA_ROOT=str(tmp_path)):
            r = self.client.post(
                reverse("journal:event_compose"), self._form(cover=_png_upload())
            )
            assert r.status_code == 302
            event = Event.objects.get(owner=self.identity)
            first = event.cover.path
            assert os.path.exists(first)
            assert (
                "Remove cover image" in self.client.get(event.edit_url).content.decode()
            )
            # a new image replaces the old file
            r = self.client.post(event.edit_url, self._form(cover=_png_upload()))
            event.refresh_from_db()
            second = event.cover.path
            assert second != first and os.path.exists(second)
            assert not os.path.exists(first)
            # an edit without an image keeps it
            self.client.post(event.edit_url, self._form(title="Film night 2"))
            event.refresh_from_db()
            assert event.cover.path == second
            r = self.client.post(event.edit_url, self._form(remove_cover="on"))
            assert r.status_code == 302
            event.refresh_from_db()
            assert event.cover_image_url is None
            assert not os.path.exists(second)
            assert event.sequence == 3

    def test_form_errors(self):
        url = reverse("journal:event_compose")
        r = self.client.post(url, self._form(end_clock="18:00"))
        assert r.status_code == 400
        assert "The end must be after the start." in r.content.decode()
        r = self.client.post(url, self._form(related_item=self.place.url))
        assert r.status_code == 400
        r = self.client.post(url, self._form(start_clock=""))
        assert r.status_code == 400
        r = self.client.post(url, self._form(timezone="Nowhere/City"))
        assert r.status_code == 400
        assert not Event.objects.exists()

    def test_all_day_form(self):
        r = self.client.post(
            reverse("journal:event_compose"),
            self._form(
                all_day="on", start_clock="", end_clock="", end_date="2026-12-13"
            ),
        )
        assert r.status_code == 302
        event = Event.objects.get(owner=self.identity)
        assert event.all_day
        assert event.local_start == datetime(2026, 12, 12, 0, 0, tzinfo=NEW_YORK)
        assert event.local_end == datetime(2026, 12, 14, 0, 0, tzinfo=NEW_YORK)
        r = self.client.get(event.edit_url)
        assert 'value="2026-12-13"' in r.content.decode()

    def test_only_owner_edits(self):
        event = _event(self.identity)
        other = _client(self.other)
        assert other.get(event.edit_url).status_code == 403
        assert other.post(event.edit_url, self._form()).status_code == 403
        assert other.post(event.cancel_url).status_code == 403
        assert other.post(event.delete_url).status_code == 403
        event.refresh_from_db()
        assert event.status == EventStatus.CONFIRMED

    def test_visibility(self):
        event = _event(self.identity, visibility=2)
        assert self.client.get(event.url).status_code == 200
        assert _client(self.other).get(event.url).status_code == 403
        assert Client().get(event.url).status_code == 403
        event.visibility = 0
        event.save(post_when_save=False)
        assert Client().get(event.url).status_code == 200

    def test_viewer_zone_on_page(self):
        event = _event(self.identity)
        session = self.client.session
        session["detected_tz"] = "Asia/Tokyo"
        session.save()
        with translation.override("en"):
            html = self.client.get(event.url).content.decode()
        assert "(JST)" in html
        assert "(EST)" in html
