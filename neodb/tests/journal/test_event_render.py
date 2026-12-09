import json
import re
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from catalog.models import Exhibition, Place, PlaceKind
from journal.ical import calendar, escape_text, fold
from journal.models import Event, local_times
from journal.models.common import PiecePost
from takahe.models import Post
from users.models import User

NEW_YORK = ZoneInfo("America/New_York")
TOKYO = ZoneInfo("Asia/Tokyo")
TODAY = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)


def _event(owner, **kwargs) -> Event:
    with translation.override("en"):
        return Event.update_local_event(
            owner,
            title=kwargs.pop("title", "Book club"),
            start_time=kwargs.pop(
                "start_time", datetime(2026, 12, 12, 19, 0, tzinfo=NEW_YORK)
            ),
            timezone=kwargs.pop("timezone", "America/New_York"),
            **kwargs,
        )


def _render(post: Post, user=None) -> str:
    request = RequestFactory().get("/")
    request.user = user or AnonymousUser()
    with translation.override("en"):
        return render_to_string(
            "_event_post.html", {"post": post, "piece": post.piece, "request": request}
        )


@pytest.mark.django_db(databases="__all__")
class TestEventCard:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.user = User.register(email="evcard@test.com", username="evcard")
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Cafe Lalo"}]
        )

    def test_local_event_through_converted_details(self):
        event = _event(
            self.user.identity,
            end_time=datetime(2026, 12, 12, 21, 0, tzinfo=NEW_YORK),
            place=self.place,
            online_url="https://meet.example/room",
            body="Bring the book",
        )
        post = event.latest_post
        assert post is not None
        details = post.converted_details
        assert details is not None
        assert details["start"] == event.start_time
        assert details["start"].tzinfo == NEW_YORK
        assert details["zone_abbr"] == "EST"
        assert details["end_same_day"] is True
        assert details["venue"] == "Cafe Lalo"
        assert details["venue_url"] == self.place.absolute_url
        assert details["online_url"] == "https://meet.example/room"
        assert "status" not in details
        assert post.converted_text == "Bring the book"
        event.cancel()
        post = Post.objects.get(pk=post.pk)
        details = post.converted_details
        assert details is not None
        assert details["status"] == "EventCancelled"

    def test_all_day_and_open_end(self):
        start, end = local_times(
            date(2026, 12, 24), None, date(2026, 12, 25), None, NEW_YORK, True
        )
        event = _event(self.user.identity, start_time=start, end_time=end, all_day=True)
        post = event.latest_post
        assert post is not None
        details = post.converted_details
        assert details is not None
        assert details["all_day"] is True
        assert details["start_date"] == date(2026, 12, 24)
        assert details["end_date"] == date(2026, 12, 25)
        html = _render(post)
        assert "Dec. 24, 2026" in html and "Dec. 25, 2026" in html
        assert "(EST)" not in html
        post = _event(self.user.identity, title="Open").latest_post
        assert post is not None
        details = post.converted_details
        assert details is not None
        assert "end" not in details

    def test_mobilizon_status_and_zone(self):
        obj = {
            "id": "https://mobilizon.test/events/1",
            "type": "Event",
            "name": "Picnic",
            "startTime": "2026-12-12T09:00:00Z",
            "timezone": "Asia/Tokyo",
            "ical:status": "TENTATIVE",
            "location": [{"type": "VirtualLocation", "url": "https://v.test/r"}],
        }
        post = Post(type="Event", type_data={"object": obj})
        details = post.converted_details
        assert details is not None
        assert details["start"] == datetime(2026, 12, 12, 18, 0, tzinfo=TOKYO)
        assert details["zone_abbr"] == "JST"
        assert details["status"] == "EventTentative"
        assert details["online_url"] == "https://v.test/r"

    def test_timeline_shows_one_card(self):
        event = _event(self.user.identity, place=self.place, body="Bring the book")
        post = event.latest_post
        assert post is not None
        html = _render(post)
        # the title, the time and the place once each; the post content, which
        # tells them for Mastodon, is not shown
        assert html.count("Book club") == 1
        assert html.count("Dec. 12, 2026") == 1
        assert html.count("Cafe Lalo") == 1
        assert html.count("Bring the book") == 1
        assert "created an event" in html
        assert f'href="{event.url}"' in html

    def test_event_page_shows_viewer_and_event_zone(self):
        event = _event(self.user.identity, place=self.place)
        client = Client()
        client.force_login(self.user, backend="mastodon.auth.OAuth2Backend")
        session = client.session
        session["detected_tz"] = "Asia/Tokyo"
        session.save()
        with translation.override("en"):
            html = client.get(event.url).content.decode()
        assert "Sat, Dec. 12, 2026 · 7 p.m." in html
        assert "(EST)" in html
        assert "Your time: Sun, Dec. 13, 2026 · 9 a.m. (JST)" in html
        assert reverse("journal:event_ics", args=[event.uuid]) in html
        # with no zone from the browser, the default of the site is not shown
        # as the viewer's
        session = client.session
        del session["detected_tz"]
        session.save()
        with translation.override("en"):
            html = client.get(event.url).content.decode()
        assert "Sat, Dec. 12, 2026 · 7 p.m." in html
        assert "Your time" not in html

    def test_entities_are_decoded_once(self):
        event = _event(self.user.identity, place=self.place, body="Tom & <Jerry>")
        assert event.plain_content == "Tom & <Jerry>"
        html = Client().get(event.url).content.decode()
        assert 'content="Sat, Dec. 12' in html
        assert "Tom &amp; &lt;Jerry&gt;" in html and "&amp;amp;" not in html
        text = Client().get(reverse("journal:event_ics", args=[event.uuid]))
        assert "DESCRIPTION:Tom & <Jerry>" in text.content.decode()

    def test_page_time_without_a_post(self):
        event = _event(self.user.identity, place=self.place)
        PiecePost.objects.filter(piece=event).delete()
        with translation.override("en"):
            html = Client().get(event.url).content.decode()
            # the event zone, not the default zone of the site
            assert "Sat, Dec. 12, 2026 7 p.m." in html and "(EST)" in html
            assert "(CST)" not in html
            client = Client()
            session = client.session
            session["detected_tz"] = "Asia/Tokyo"
            session.save()
            html = client.get(event.url).content.decode()
            assert "Sun, Dec. 13, 2026 9 a.m." in html and "(JST)" in html

    def test_event_page_schema_org(self):
        event = _event(
            self.user.identity,
            place=self.place,
            body="Bring </script> & the book",
            online_url="https://meet.example/r",
        )
        html = Client().get(event.url).content.decode()
        start = html.index('<script type="application/ld+json">') + 35
        data = json.loads(html[start : html.index("</script>", start)])
        assert data["@type"] == "Event"
        assert data["name"] == event.title
        assert data["startDate"] == "2026-12-12T19:00:00-05:00"
        assert data["eventStatus"] == "https://schema.org/EventScheduled"
        assert data["eventAttendanceMode"] == (
            "https://schema.org/MixedEventAttendanceMode"
        )
        assert data["location"][0]["name"] == "Cafe Lalo"
        assert data["location"][1]["url"] == "https://meet.example/r"
        assert data["description"] == "Bring </script> & the book"
        # not for the mirror of a peer's event
        Event.objects.filter(pk=event.pk).update(local=False)
        assert "application/ld+json" not in Client().get(event.url).content.decode()
        Event.objects.filter(pk=event.pk).update(local=True)
        # only for a public event
        Event.objects.filter(pk=event.pk).update(visibility=1)
        client = Client()
        client.force_login(self.user, backend="mastodon.auth.OAuth2Backend")
        assert "application/ld+json" not in client.get(event.url).content.decode()


@pytest.mark.django_db(databases="__all__")
class TestPlacePageEvents:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.user = User.register(email="evplace@test.com", username="evplace")
        self.other = User.register(email="evplace2@test.com", username="evplace2")
        self.city = Place.objects.create(
            localized_title=[{"lang": "en", "text": "City"}], kind=PlaceKind.CITY
        )
        self.hall = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Hall"}], within=self.city
        )

    def _page(self, place: Place, client: Client | None = None) -> str:
        with patch("catalog.models.place_events.timezone.now", return_value=TODAY):
            r = (client or Client()).get(place.url)
        assert r.status_code == 200
        return r.content.decode()

    def _at(self, title: str, start: datetime, **kwargs) -> Event:
        return Event.update_local_event(
            kwargs.pop("owner", self.user.identity),
            title=title,
            start_time=start,
            timezone="UTC",
            place=kwargs.pop("place", self.hall),
            **kwargs,
        )

    def test_groups_kind_and_visibility(self):
        Exhibition.objects.create(
            localized_title=[{"lang": "en", "text": "Show"}],
            venue=self.hall,
            opening_date=date(2026, 9, 1),
        )
        self._at("Soon meetup", TODAY + timedelta(days=3))
        self._at(
            "Now meetup",
            TODAY - timedelta(hours=1),
            end_time=TODAY + timedelta(hours=1),
        )
        self._at("Old meetup", TODAY - timedelta(days=3))
        # with no end, it is on until the end of its day in its zone
        self._at("Started meetup", TODAY - timedelta(hours=2))
        self._at("Secret meetup", TODAY + timedelta(days=1), visibility=2)
        html = self._page(self.city)
        on_now = html.index("<h5>On now</h5>")
        upcoming = html.index("<h5>Upcoming</h5>")
        past = html.index("<h5>Past</h5>")
        assert on_now < html.index("Now meetup") < upcoming
        assert on_now < html.index("Started meetup") < upcoming
        assert upcoming < html.index("Soon meetup") < past
        assert upcoming < html.index(">Show</a>") < past
        assert past < html.index("Old meetup")
        assert re.search(r"Soon meetup</a>\s*<small>event</small>", html)
        assert f'<a href="{self.hall.url}">Hall</a></small>' in html
        assert "Secret meetup" not in html
        owner = Client()
        owner.force_login(self.user, backend="mastodon.auth.OAuth2Backend")
        assert "Secret meetup" in self._page(self.city, owner)
        guest = Client()
        guest.force_login(self.other, backend="mastodon.auth.OAuth2Backend")
        assert "Secret meetup" not in self._page(self.city, guest)

    def test_query_count_does_not_grow(self):
        def queries(n: int) -> int:
            city = Place.objects.create(
                localized_title=[{"lang": "en", "text": f"City {n}"}],
                kind=PlaceKind.CITY,
            )
            for i in range(n):
                hall = Place.objects.create(
                    localized_title=[{"lang": "en", "text": f"Hall {n}-{i}"}],
                    within=city,
                )
                owner = User.register(
                    email=f"o{n}{i}@test.com", username=f"owner{n}x{i}"
                ).identity
                self._at(
                    f"Up {n}-{i}",
                    TODAY + timedelta(days=i + 1),
                    place=hall,
                    owner=owner,
                )
                self._at(
                    f"Old {n}-{i}",
                    TODAY - timedelta(days=i + 1),
                    place=hall,
                    owner=owner,
                )
            with CaptureQueriesContext(connection) as ctx:
                html = self._page(city)
            assert html.count("<small>event</small>") == 2 * n
            return len(ctx.captured_queries)

        assert queries(2) == queries(5)


@pytest.mark.django_db(databases="__all__")
class TestICalendar:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.user = User.register(email="evics@test.com", username="evics")
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Cafe; Lalo, NYC"}],
            latitude=40.7834,
            longitude=-73.9783,
        )

    def test_text_escaping_and_folding(self):
        assert escape_text("a;b,c\\d\ne") == "a\\;b\\,c\\\\d\\ne"
        line = "SUMMARY:" + "読書会" * 20
        folded = fold(line)
        parts = folded.split("\r\n")
        assert len(parts) > 1
        assert all(len(p.encode()) <= 75 for p in parts)
        assert all(p.startswith(" ") for p in parts[1:])
        assert "".join([parts[0]] + [p[1:] for p in parts[1:]]) == line
        assert fold("SHORT:x") == "SHORT:x"

    def test_single_event_download(self):
        title = (
            "Lecture de « Les Misérables » et discussion autour du livre, épisode deux"
        )
        event = _event(
            self.user.identity,
            title=title,
            end_time=datetime(2026, 12, 12, 21, 0, tzinfo=NEW_YORK),
            place=self.place,
            body="Line one\nLine two",
        )
        r = Client().get(reverse("journal:event_ics", args=[event.uuid]))
        assert r.status_code == 200
        assert r["Content-Type"] == "text/calendar; charset=utf-8"
        assert "attachment" in r["Content-Disposition"]
        text = r.content.decode()
        lines = text.split("\r\n")
        assert lines[0] == "BEGIN:VCALENDAR"
        assert lines[-1] == ""
        assert "\n" not in text.replace("\r\n", "")
        assert all(len(line.encode()) <= 75 for line in lines)
        unfolded = text.replace("\r\n ", "")
        props = dict(
            line.split(":", 1) for line in unfolded.split("\r\n") if ":" in line
        )
        assert props["UID"].startswith(event.uuid + "@")
        assert props["SEQUENCE"] == "0"
        assert props["DTSTART"] == "20261213T000000Z"
        assert props["DTEND"] == "20261213T020000Z"
        assert props["SUMMARY"] == escape_text(title)
        assert props["DESCRIPTION"] == "Line one Line two"
        assert props["LOCATION"] == "Cafe\\; Lalo\\, NYC"
        assert props["GEO"] == "40.783400;-73.978300"
        assert props["URL"] == event.absolute_url
        assert props["STATUS"] == "CONFIRMED"
        assert "DTSTAMP" in props
        event.cancel()
        text = Client().get(reverse("journal:event_ics", args=[event.uuid])).content
        assert b"STATUS:CANCELLED" in text
        assert b"SEQUENCE:1" in text

    def test_all_day_dates(self):
        start, end = local_times(
            date(2026, 12, 24), None, date(2026, 12, 25), None, NEW_YORK, True
        )
        event = _event(self.user.identity, start_time=start, end_time=end, all_day=True)
        text = calendar([event])
        assert "DTSTART;VALUE=DATE:20261224\r\n" in text
        assert "DTEND;VALUE=DATE:20261226\r\n" in text

    def test_private_event_and_feeds(self):
        private = _event(
            self.user.identity, title="Private", visibility=2, place=self.place
        )
        public = _event(self.user.identity, title="Public", place=self.place)
        old = _event(
            self.user.identity,
            title="Long ago",
            place=self.place,
            start_time=timezone.now() - timedelta(days=400),
        )
        assert (
            Client().get(reverse("journal:event_ics", args=[private.uuid])).status_code
            == 403
        )
        for url in (
            reverse("journal:place_events_ics", args=[self.place.uuid]),
            reverse("journal:user_events_ics", args=[self.user.username]),
        ):
            text = Client().get(url).content.decode()
            assert text.count("BEGIN:VEVENT") == 1
            assert f"UID:{public.uuid}@" in text
            assert private.uuid not in text and old.uuid not in text
        self.user.identity.anonymous_viewable = False
        self.user.identity.save()
        url = reverse("journal:user_events_ics", args=[self.user.username])
        assert Client().get(url).status_code == 404


@pytest.mark.django_db(databases="__all__")
def test_feed_lists_events_to_come_first(monkeypatch):
    user = User.register(email="evfeed@test.com", username="evfeed")
    place = Place.objects.create(localized_title=[{"lang": "en", "text": "Hall"}])
    monkeypatch.setattr("journal.views.event.FEED_LIMIT", 2)
    monkeypatch.setattr("journal.views.event.FEED_PAST_LIMIT", 1)
    now = timezone.now()
    for days in (-30, -20, -10, -5):
        Event.update_local_event(
            user.identity,
            title=f"Past {days}",
            start_time=now + timedelta(days=days),
            timezone="UTC",
            place=place,
        )
    for days in (5, 10, 20):
        Event.update_local_event(
            user.identity,
            title=f"Soon {days}",
            body="x" * 5000,
            start_time=now + timedelta(days=days),
            timezone="UTC",
            place=place,
        )
    response = Client().get(reverse("journal:place_events_ics", args=[place.uuid]))
    # calendar clients poll it, and it is the same for all
    assert "public" in response["Cache-Control"]
    assert "max-age=900" in response["Cache-Control"]
    text = response.content.decode().replace("\r\n ", "")
    titles = [line[8:] for line in text.split("\r\n") if line.startswith("SUMMARY:")]
    assert titles == ["Soon 5", "Soon 10", "Past -5"]
    descriptions = [
        line for line in text.split("\r\n") if line.startswith("DESCRIPTION:")
    ]
    assert all(len(line) <= len("DESCRIPTION:") + 2000 for line in descriptions)
