from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from catalog.models import Edition, IdType, Place
from common.event_time import read_event_times
from common.models import SiteConfig
from journal.models import Event, EventStatus, local_times
from takahe.ap_handlers import post_deleted, post_fetched
from takahe.models import Follow, Post
from tests.journal.test_shelf_federation import _make_remote_identity
from tests.social.test_converted_details import GANCIO_EVENT
from users.models import User

START = "2026-12-12T19:00:00-05:00"


@pytest.mark.django_db(databases="__all__")
class TestEventInbound:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Cafe Lalo"}],
            primary_lookup_id_type=IdType.OpenStreetMap,
            primary_lookup_id_value="node/1",
        )
        self.book = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "A book"}]
        )
        self.identity = _make_remote_identity("organizer")
        self.count = 0

    def _obj(self, **extra: Any) -> dict[str, Any]:
        self.count += 1
        return {
            "id": f"https://remote.example/events/{self.count}",
            "type": "Event",
            "attributedTo": self.identity.actor_uri,
            "name": "Book club",
            "content": "<p>Bring <em>the book</em></p>",
            "published": "2026-11-01T10:00:00Z",
            "startTime": START,
            "endTime": "2026-12-12T21:00:00-05:00",
            "timezone": "America/New_York",
            **extra,
        }

    def _fetch(self, obj: dict[str, Any], post: Post | None = None) -> Post:
        if post is None:
            post = Post.objects.create(
                author_id=self.identity.pk,
                local=False,
                object_uri=obj["id"],
                content=obj["content"],
                type="Event",
                type_data={"object": obj},
                visibility=Post.Visibilities.public,
                state="fanned_out",
            )
        else:
            post.type_data = {"object": obj}
            post.save()
        post_fetched(post.pk, obj)
        return post

    def test_event_at_a_place_of_this_site(self):
        obj = self._obj(
            location={
                "type": "Place",
                "id": self.place.absolute_url,
                "name": "Somewhere else",
            },
            tag=[{"type": "Hashtag", "name": "#books"}],
            relatedItem=self.book.absolute_url,
            isAllDayEvent=False,
        )
        post = self._fetch(obj)
        event = Event.objects.get(owner=self.identity)
        assert not event.local
        assert event.remote_id == obj["id"]
        assert event.place == self.place
        assert event.related_item == self.book
        assert event.title == "Book club"
        assert event.body == "Bring *the book*"
        assert event.start_time == datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
        assert event.end_time == datetime(2026, 12, 13, 2, 0, tzinfo=UTC)
        assert event.timezone == "America/New_York"
        assert event.normalized_tags == ["books"]
        assert event.latest_post_id == post.pk
        assert event.created_time == datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
        # the place page lists it to members, as other pieces of peers
        viewer = Client()
        viewer.force_login(
            User.register(email="evin@test.com", username="evin"),
            backend="mastodon.auth.OAuth2Backend",
        )
        with patch(
            "catalog.models.place_events.timezone.now",
            return_value=datetime(2026, 12, 1, tzinfo=UTC),
        ):
            html = viewer.get(self.place.url).content.decode()
        assert "<h5>Upcoming</h5>" in html
        assert "Book club" in html
        # an update cancels it
        obj = {
            **obj,
            "eventStatus": "EventCancelled",
            "updated": "2026-11-02T10:00:00Z",
        }
        self._fetch(obj, post)
        event.refresh_from_db()
        assert event.status == EventStatus.CANCELLED
        # an older update is not applied
        obj = {**obj, "name": "Old", "updated": "2026-11-01T12:00:00Z"}
        self._fetch(obj, post)
        event.refresh_from_db()
        assert event.title == "Book club"
        # the peer deletes it
        post_deleted(post.pk, False, obj)
        assert not Event.objects.filter(pk=event.pk).exists()

    def test_osm_url_of_a_place(self):
        # an OpenStreetMap URL counts in id or url only
        aka = self._obj(
            location={
                "type": "Place",
                "id": "https://unknown.example/address/3f2a",
                "name": "Cafe",
                "alsoKnownAs": ["https://www.openstreetmap.org/node/1"],
            }
        )
        self._fetch(aka)
        assert not Event.objects.exists()
        obj = self._obj(
            location={
                "type": "Place",
                "id": "https://unknown.example/address/3f2a",
                "url": "https://www.openstreetmap.org/node/1",
                "name": "Cafe",
            },
            # the online link of an event at a place, as Mobilizon sends it
            attachment=[
                {
                    "type": "Link",
                    "href": "https://meet.example/room",
                    "mediaType": "text/html",
                    "name": "Website",
                }
            ],
            **{"ical:status": "TENTATIVE"},
            isAllDayEvent=True,
            startTime="2026-12-24T00:00:00-05:00",
            endTime="2026-12-25T23:59:59-05:00",
        )
        self._fetch(obj)
        event = Event.objects.get(owner=self.identity)
        assert event.place == self.place
        assert event.online_url == "https://meet.example/room"
        assert event.status == EventStatus.TENTATIVE
        assert event.all_day
        assert event.end_time == datetime(2026, 12, 26, 5, 0, tzinfo=UTC)

    def test_gancio_event_does_not_attach_to_a_place(self):
        # the shape of a Gancio event: its place id and url are its own pages
        obj = self._obj(
            id="https://agenda.example/federation/m/7",
            location=[
                {"type": "VirtualLocation", "url": "https://tickets.example/7"},
                {
                    "id": "https://agenda.example/federation/p/3",
                    "type": "Place",
                    "name": "Hall 9",
                    "address": "9 Quay Road\n 10115, Berlin",
                    "url": "https://agenda.example/place/3/Hall%209",
                },
            ],
            attachment=[
                {
                    "type": "Link",
                    "mediaType": "text/html",
                    "name": "https://tickets.example/7",
                    "href": "https://tickets.example/7",
                }
            ],
            eventStatus="EventScheduled",
            displayEndTime=True,
            published="2026-11-01T10:00:00.124Z",
        )
        with patch("catalog.models.Item.get_by_ap_object") as fetch:
            post = self._fetch(obj)
        fetch.assert_not_called()
        assert not Event.objects.exists()
        details = post.converted_details
        assert details is not None
        assert details["venue"] == "Hall 9"
        assert details["online_url"] == "https://tickets.example/7"

    def test_no_mirror_without_a_known_place(self):
        with patch("catalog.models.Item.get_by_ap_object") as fetch:
            self._fetch(dict(GANCIO_EVENT, attributedTo=self.identity.actor_uri))
            # neither by name nor by coordinates
            self._fetch(
                self._obj(
                    location={
                        "type": "Place",
                        "name": "Cafe Lalo",
                        "latitude": 40.78,
                        "longitude": -73.97,
                    }
                )
            )
            self._fetch(
                self._obj(location={"type": "VirtualLocation", "url": "https://v.test"})
            )
        # an unknown URL is not fetched
        fetch.assert_not_called()
        assert not Event.objects.exists()

    def test_moved_away_and_no_start(self):
        obj = self._obj(location={"type": "Place", "id": self.place.absolute_url})
        post = self._fetch(obj)
        assert Event.objects.count() == 1
        self._fetch({**obj, "location": {"type": "Place", "name": "Elsewhere"}}, post)
        assert not Event.objects.exists()
        self._fetch(
            self._obj(
                location={"type": "Place", "id": self.place.absolute_url},
                startTime="soon",
            )
        )
        assert not Event.objects.exists()

    def test_open_end_and_bad_end(self):
        self._fetch(
            self._obj(
                location={"type": "Place", "id": self.place.absolute_url},
                displayEndTime=False,
            )
        )
        self._fetch(
            self._obj(
                location={"type": "Place", "id": self.place.absolute_url},
                endTime=(datetime(2026, 12, 12) - timedelta(days=1)).isoformat(),
            )
        )
        assert [e.end_time for e in Event.objects.all()] == [None, None]

    def test_document_of_a_neodb_peer(self):
        local = Event.update_local_event(
            User.register(email="evpeer@test.com", username="evpeer").identity,
            title="Peer meetup",
            start_time=datetime(2026, 12, 12, 19, 0, tzinfo=UTC),
            timezone="Europe/Paris",
            place=self.place,
            online_url="https://meet.example/room",
            related_item=self.book,
        )
        obj = dict(
            local.ap_object,
            id="https://remote.example/event/9",
            attributedTo=self.identity.actor_uri,
        )
        self._fetch(obj)
        event = Event.objects.get(owner=self.identity)
        assert event.place == self.place
        assert event.related_item == self.book
        assert event.start_time == local.start_time
        assert event.end_time is None
        assert event.timezone == "Europe/Paris"
        assert event.online_url == "https://meet.example/room"

    def test_which_place_urls_are_fetched(self):
        peer = "peer.example"
        n = uuid4().int % 10**9
        urls = {
            # an OpenStreetMap element not yet in the catalog
            f"https://www.openstreetmap.org/node/{n}": True,
            f"https://places.pub/way/{n}": True,
            # a place page of a NeoDB peer
            f"https://{peer}/place/{n:022d}": True,
            # another page of a peer, or any other site
            f"https://{peer}/book/{n:022d}": False,
            f"https://other.example/place/{n:022d}": False,
            "https://mobilizon.example/address/3f2a": False,
        }
        with (
            patch("catalog.models.Item.get_by_ap_object", return_value=None) as fetch,
            patch("takahe.utils.Takahe.get_neodb_peers", return_value=[peer]),
        ):
            for url, fetched in urls.items():
                location = {"type": "Place", "id": url}
                fetch.reset_mock()
                assert Event.place_from_ap_location(location) is None
                assert not fetch.called, url
                assert Event.place_from_ap_location(location, True) is None
                assert fetch.called == fetched, url
                # a URL that failed lately is not fetched again, nor the same
                # place with a query or a fragment
                fetch.reset_mock()
                Event.place_from_ap_location(location, True)
                for variant in (f"{url}?x=1", f"{url}#map", f"{url}/?a=b#c"):
                    Event.place_from_ap_location({"type": "Place", "id": variant}, True)
                assert not fetch.called, url

    def test_peer_place_url_with_a_query_is_fetched_as_the_place(self):
        n = uuid4().int % 10**9
        with patch("catalog.models.Item.get_by_ap_object", return_value=None) as fetch:
            location = {
                "type": "Place",
                "id": f"https://www.openstreetmap.org/node/{n}?layers=N#map=17",
            }
            Event.place_from_ap_location(location, True)
        assert fetch.call_args.args[0]["href"] == (
            f"https://www.openstreetmap.org/node/{n}"
        )

    def _follow(self) -> None:
        local = User.register(email="evfollow@test.com", username="evfollow")
        Follow.objects.create(
            source_id=local.identity.pk, target_id=self.identity.pk, state="accepted"
        )

    def test_unknown_author_makes_no_request(self):
        n = uuid4().int % 10**9
        osm = f"https://www.openstreetmap.org/node/{n}"
        obj = self._obj(
            location={"type": "Place", "id": osm, "name": "Cafe"},
            relatedItem="https://books.example/book/1",
        )
        places = Place.objects.count()
        with patch("catalog.models.Item.get_by_ap_object") as fetch:
            self._fetch(obj)
        fetch.assert_not_called()
        assert Place.objects.count() == places
        assert not Event.objects.exists()

    def test_followed_author_fetches_a_new_place_once(self):
        self._follow()
        n = uuid4().int % 10**9
        osm = f"https://www.openstreetmap.org/node/{n}"
        fetched = Place.objects.create(
            localized_title=[{"lang": "en", "text": "New cafe"}]
        )
        obj = self._obj(location={"type": "Place", "id": osm, "name": "Cafe"})
        with patch(
            "catalog.models.Item.get_by_ap_object", return_value=fetched
        ) as fetch:
            post = self._fetch(obj)
            assert Event.objects.get(owner=self.identity).place == fetched
            # an update in the next hour does not fetch it again
            self._fetch({**obj, "name": "Book club 2"}, post)
        assert fetch.call_count == 1
        assert Event.objects.get(owner=self.identity).title == "Book club 2"

    def test_unknown_related_item_is_fetched_once(self):
        self._follow()
        n = uuid4().int % 10**9
        obj = self._obj(
            location={"type": "Place", "id": self.place.absolute_url},
            relatedItem=f"https://books.example/book/{n}",
        )
        with patch("catalog.models.Item.get_by_ap_object", return_value=None) as fetch:
            post = self._fetch(obj)
            self._fetch({**obj, "name": "Book club 2"}, post)
        assert fetch.call_count == 1
        event = Event.objects.get(owner=self.identity)
        assert event.title == "Book club 2" and event.related_item is None

    def test_unreadable_times_make_no_request(self):
        self._follow()
        with patch("catalog.models.Item.get_by_ap_object") as fetch:
            for start in ("0001-01-01T00:00:00+05:00", "9999-12-31T23:00:00-05:00"):
                self._fetch(
                    self._obj(
                        location={
                            "type": "Place",
                            "id": "https://www.openstreetmap.org/node/5",
                            "name": "Cafe",
                        },
                        startTime=start,
                    )
                )
            # a far end is dropped, the event kept
            self._fetch(
                self._obj(
                    location={"type": "Place", "id": self.place.absolute_url},
                    endTime="9999-12-31T23:59:59+14:00",
                )
            )
        fetch.assert_not_called()
        assert [e.end_time for e in Event.objects.all()] == [None]

    def test_update_without_updated_is_applied(self):
        obj = self._obj(location={"type": "Place", "id": self.place.absolute_url})
        post = self._fetch(obj)
        event = Event.objects.get(owner=self.identity)
        assert event.sequence == 0
        # a cancel from a peer that sends no updated
        self._fetch({**obj, "eventStatus": "EventCancelled"}, post)
        event.refresh_from_db()
        assert event.status == EventStatus.CANCELLED
        # each change of the peer reaches calendar clients
        assert event.sequence == 1
        edited = event.edited_time
        # a redelivery that changes nothing keeps the row as it is
        self._fetch({**obj, "eventStatus": "EventCancelled"}, post)
        event.refresh_from_db()
        assert event.sequence == 1 and event.edited_time == edited

    def test_bad_online_link_is_dropped(self):
        self._fetch(
            self._obj(
                location=[{"type": "VirtualLocation", "url": "https://x"}],
                attachment=[
                    {"type": "Link", "href": "javascript:alert(1)", "name": "Website"}
                ],
            )
        )
        obj = self._obj(
            location={"type": "Place", "id": self.place.absolute_url},
            attachment=[
                {"type": "Link", "href": "javascript:alert(1)", "name": "Website"}
            ],
        )
        self._fetch(obj)
        assert Event.objects.get(owner=self.identity).online_url == ""

    def test_card_and_mirror_read_times_alike(self):
        # the first of a list, and an end not after the start, which is none
        obj = self._obj(
            location={"type": "Place", "id": self.place.absolute_url},
            startTime=["2026-12-12T19:00:00-05:00"],
            endTime="2026-12-12T18:00:00-05:00",
        )
        post = self._fetch(obj)
        event = Event.objects.get(owner=self.identity)
        details = post.converted_details
        assert details is not None
        assert details["start"] == event.start_time
        assert event.end_time is None and "end" not in details
        # over at the end of its start day in its zone, for both
        day_end = datetime(2026, 12, 12, 23, 59, 59, tzinfo=ZoneInfo(event.timezone))
        assert event.ends_at == day_end

    def test_card_mirror_and_prune_agree_when_an_event_is_over(self):
        here = {"type": "Place", "id": self.place.absolute_url}
        cases: list[dict[str, Any]] = [
            {},
            {"endTime": None},
            {"endTime": None, "timezone": None},
            {"endTime": "2026-12-20T00:00:00-05:00", "displayEndTime": False},
            {
                "startTime": "2026-12-12T00:00:00-05:00",
                "endTime": "2026-12-13T23:59:59-05:00",
                "isAllDayEvent": True,
            },
            {
                "startTime": "2026-12-12T00:00:00+09:00",
                "endTime": "2026-12-13T23:59:59+09:00",
                "isAllDayEvent": True,
                "timezone": None,
            },
            {
                "startTime": "2026-12-12T00:00:00+09:00",
                "endTime": None,
                "isAllDayEvent": True,
                "timezone": None,
            },
        ]
        for case in cases:
            obj = {
                k: v
                for k, v in self._obj(location=here, **case).items()
                if v is not None
            }
            post = self._fetch(obj)
            event = Event.get_by_post_id(post.pk)
            assert event is not None, case
            times = read_event_times(obj)
            assert times is not None
            assert event.ends_at == times.over_at, case

    def test_all_day_event_of_a_peer_keeps_its_days(self):
        for zone in ("America/New_York", "Asia/Tokyo"):
            start, end = local_times(
                date(2026, 12, 24), None, date(2026, 12, 25), None, ZoneInfo(zone), True
            )
            local = Event.update_local_event(
                User.register(
                    email=f"ad{zone[-3:]}@test.com", username=f"ad{zone[-3:]}"
                ).identity,
                title="Fair",
                start_time=start,
                end_time=end,
                all_day=True,
                timezone=zone,
                place=self.place,
            )
            post = local.latest_post
            assert post is not None
            fields = Event.fields_from_ap_event(post, local.ap_object)
            assert fields is not None
            assert fields["all_day"] and fields["timezone"] == zone
            assert fields["start_time"] == local.start_time
            assert fields["end_time"] == local.end_time

    def test_prune_keeps_events_until_over_and_removes_mirrors(self, settings):
        over_obj = self._obj(
            location={"type": "Place", "id": self.place.absolute_url},
            startTime="2025-01-10T19:00:00Z",
            endTime="2025-01-10T21:00:00Z",
        )
        soon = timezone.now() + timedelta(days=3)
        running_obj = self._obj(
            location={"type": "Place", "id": self.place.absolute_url},
            startTime=soon.isoformat(),
        )
        over = self._fetch(over_obj)
        running = self._fetch(running_obj)
        Post.objects.filter(pk__in=[over.pk, running.pk]).update(
            created=timezone.now() - timedelta(days=200)
        )
        assert Event.objects.count() == 2
        with pytest.raises(SystemExit):
            call_command("prune", number=1)
        assert list(Post.objects.filter(pk__in=[over.pk, running.pk])) == [running]
        assert [e.latest_post_id for e in Event.objects.all()] == [running.pk]

    def test_prune_uses_one_cutoff(self):
        horizon = SiteConfig.system.remote_prune_horizon
        soon = timezone.now() + timedelta(days=3)
        running = self._fetch(
            self._obj(
                location={"type": "Place", "id": self.place.absolute_url},
                startTime=soon.isoformat(),
            )
        )
        real_now = timezone.now()
        # just inside the horizon when the run starts
        Post.objects.filter(pk=running.pk).update(
            created=real_now - timedelta(days=horizon) + timedelta(minutes=30)
        )
        # each reading of the clock is an hour later, as in a long run
        clock = (real_now + timedelta(hours=h) for h in range(1000))
        with (
            patch("django.utils.timezone.now", side_effect=lambda: next(clock)),
            pytest.raises(SystemExit),
        ):
            call_command("prune", number=10)
        assert Post.objects.filter(pk=running.pk).exists()
