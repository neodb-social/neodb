import json
from datetime import UTC, date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.utils import translation

import mastodon.models.mastodon as mastodon_module
from catalog.models import Edition, Place
from journal.models import Event, local_times
from journal.models.utils import cleanup_deleted_post, remove_data_by_identity
from mastodon.models import BlueskyAccount, MastodonAccount, ThreadsAccount
from takahe.models import Post
from users.models import User

NEW_YORK = ZoneInfo("America/New_York")


def _post(event: Event) -> Post:
    return Post.objects.get(pk=event.latest_post_id)


def _obj(post: Post) -> dict:
    assert post.type_data is not None
    return post.type_data["object"]


@pytest.mark.django_db(databases="__all__")
class TestEventFederation:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.user = User.register(email="evfed@test.com", username="evfed")
        self.identity = self.user.identity
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Cafe Lalo"}],
            latitude=40.7834,
            longitude=-73.9783,
            address={
                "street": "201 W 83rd St",
                "locality": "New York",
                "country": "US",
            },
            primary_lookup_id_type="osm",
            primary_lookup_id_value="node/1",
        )
        self.book = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "A book"}]
        )

    def _event(self, **kwargs) -> Event:
        with translation.override("en"):
            return Event.update_local_event(
                self.identity,
                title=kwargs.pop("title", "Book club"),
                start_time=kwargs.pop(
                    "start_time", datetime(2026, 12, 12, 19, 0, tzinfo=NEW_YORK)
                ),
                timezone="America/New_York",
                **kwargs,
            )

    def test_place_event(self):
        event = self._event(
            body="We read *A book*.",
            end_time=datetime(2026, 12, 12, 21, 0, tzinfo=NEW_YORK),
            place=self.place,
            related_item=self.book,
            language="en",
            tags=["books"],
        )
        post = _post(event)
        assert post.type == "Event"
        obj = _obj(post)
        assert obj["startTime"] == "2026-12-12T19:00:00-05:00"
        assert obj["endTime"] == "2026-12-12T21:00:00-05:00"
        assert obj["timezone"] == "America/New_York"
        assert obj["eventStatus"] == "EventScheduled"
        assert obj["ical:status"] == "CONFIRMED"
        # peers answer with Join (Mobilizon) or Accept (Friendica)
        assert obj["joinMode"] == "free"
        assert "externalParticipationUrl" not in obj
        assert obj["published"].endswith("Z") and obj["updated"].endswith("Z")
        assert "displayEndTime" not in obj
        assert "isAllDayEvent" not in obj
        assert obj["location"] == {
            "id": self.place.absolute_url,
            "type": "Place",
            "name": "Cafe Lalo",
            "url": self.place.absolute_url,
            "latitude": 40.7834,
            "longitude": -73.9783,
            "address": {
                "type": "PostalAddress",
                "streetAddress": "201 W 83rd St",
                "addressLocality": "New York",
                "addressCountry": "US",
            },
            "alsoKnownAs": ["https://www.openstreetmap.org/node/1"],
        }
        # Gancio drops an Event with a tag other than a Mention or Hashtag
        assert obj["tag"] == [{"type": "Hashtag", "name": "#books"}]
        assert obj["relatedItem"] == self.book.absolute_url
        assert "attachment" not in obj and "isOnline" not in obj
        assert obj["content"].strip() == "<p>We read <em>A book</em>.</p>"
        assert obj["contentMap"] == {"en": obj["content"]}
        # what Mastodon shows of an Event: the name, the summary, the link
        assert obj["summary"] == (
            "Sat, Dec. 12, 2026 7 p.m. – 9 p.m. (EST) · Cafe Lalo, "
            "201 W 83rd St, New York, United States"
        )
        assert "id" not in obj
        # the post content tells when and where before the description
        assert post.content.index("7 p.m.") < post.content.index("A book")
        assert event.absolute_url in post.content
        assert post.summary is None

    def test_text_venue_and_online(self):
        event = self._event(
            location_name="Back room",
            address="12 Main St",
            online_url="https://meet.example/room",
        )
        website = {
            "type": "Link",
            "href": "https://meet.example/room",
            "mediaType": "text/html",
            "name": "Website",
        }
        obj = _obj(_post(event))
        # at a place and online: the place, and the link as Mobilizon sends it
        assert obj["location"] == {
            "type": "Place",
            "name": "Back room",
            "address": "12 Main St",
        }
        assert obj["attachment"] == [website]
        assert "isOnline" not in obj
        only_address = _obj(_post(self._event(address="12 Main St")))
        assert only_address["location"]["name"] == "12 Main St"
        online = _obj(_post(self._event(online_url="https://meet.example/room")))
        # Mobilizon reads a VirtualLocation from a list only
        assert online["location"] == [
            {
                "type": "VirtualLocation",
                "name": "meet.example",
                "url": "https://meet.example/room",
            }
        ]
        assert online["isOnline"] is True
        assert online["attachment"] == [website]

    def test_no_end_and_all_day(self):
        obj = _obj(_post(self._event()))
        assert obj["endTime"] == "2026-12-12T23:59:59-05:00"
        assert obj["displayEndTime"] is False
        start, end = local_times(
            date(2026, 12, 24), None, date(2026, 12, 25), None, NEW_YORK, True
        )
        event = self._event(start_time=start, end_time=end, all_day=True)
        obj = _obj(_post(event))
        assert obj["isAllDayEvent"] is True
        assert obj["startTime"] == "2026-12-24T00:00:00-05:00"
        assert obj["endTime"] == "2026-12-25T23:59:59-05:00"
        assert "displayEndTime" not in obj

    def test_edit_cancel_and_delete(self):
        event = self._event(place=self.place)
        post = _post(event)
        Post.objects.filter(pk=post.pk).update(state="fanned_out")
        event = self._event(
            event=event,
            place=self.place,
            start_time=datetime(2026, 12, 13, 18, 0, tzinfo=NEW_YORK),
        )
        post = _post(event)
        assert post.state == "edited"
        assert _obj(post)["startTime"] == "2026-12-13T18:00:00-05:00"
        Post.objects.filter(pk=post.pk).update(state="fanned_out")
        with translation.override("en"):
            event.cancel()
        post = _post(event)
        assert post.state == "edited"
        obj = _obj(post)
        assert obj["eventStatus"] == "EventCancelled"
        assert obj["ical:status"] == "CANCELLED"
        assert obj["summary"].startswith("Cancelled: ")
        event.delete()
        assert Post.objects.get(pk=post.pk).state == "deleted"

    def test_deleting_the_post_deletes_the_event(self):
        event = self._event()
        assert event.latest_post_id is not None
        cleanup_deleted_post(event.latest_post_id)
        assert not Event.objects.filter(pk=event.pk).exists()

    def test_crosspost(self, monkeypatch):
        self.user.preference.mastodon_repost_mode = 1
        self.user.preference.save(update_fields=["mastodon_repost_mode"])
        MastodonAccount.objects.create(
            handle="evfed@mast.social", user=self.user, domain="mast.social", uid="1"
        )
        ThreadsAccount.objects.create(
            handle="evfed", user=self.user, domain="threads.net", uid="2"
        )
        BlueskyAccount.objects.create(
            handle="evfed.bsky.social", user=self.user, domain="bsky.social", uid="3"
        )
        toots: list[str] = []
        calls: dict[str, dict] = {}

        def toot(domain, token, content, *args, **kwargs):
            toots.append(content)
            return SimpleNamespace(
                status_code=200, json=lambda: {"id": "9", "url": "u"}
            )

        def recorder(platform: str):
            def post(account, **kwargs):
                calls[platform] = kwargs
                return {"id": platform}

            return post

        monkeypatch.setattr(mastodon_module, "post_toot2", toot)
        monkeypatch.setattr(ThreadsAccount, "post", recorder("threads"))
        monkeypatch.setattr(BlueskyAccount, "post", recorder("bluesky"))
        event = self._event(place=self.place)
        with translation.override("en"):
            event._sync_to_social_accounts(0)
        assert toots[0].startswith("Book club\nSat, Dec. 12, 2026 7 p.m. (EST)")
        assert "Cafe Lalo" in toots[0]
        assert event.absolute_url in toots[0]
        for platform in ("threads", "bluesky"):
            assert calls[platform]["content"].startswith("##obj##\nSat, Dec. 12")
            assert calls[platform]["obj"] == event

    def test_webhook_change(self):
        event = self._event(place=self.place, related_item=self.book)
        change = event.to_webhook_change("create")
        assert change["type"] == "event"
        obj = change["object"]
        assert obj["uuid"] == event.uuid
        assert obj["timezone"] == "America/New_York"
        assert obj["place"]["uuid"] == self.place.uuid
        assert obj["related_item"]["uuid"] == self.book.uuid
        # the answers are no change of the event, and depend on who asks
        assert obj["rsvp_enabled"] is True
        assert not {"going_count", "maybe_count", "my_rsvp"} & set(obj)
        assert event.to_webhook_change("delete")["object"] == {"uuid": event.uuid}

    def test_schema_org_and_post_page(self):
        event = self._event(place=self.place)
        post = _post(event)
        data = post.to_schema_org()
        assert data["@type"] == "Event"
        assert data["name"] == "Book club"
        assert data["startDate"] == "2026-12-12T19:00:00-05:00"
        assert data["location"] == {
            "@type": "Place",
            "name": "Cafe Lalo",
            "address": "201 W 83rd St, New York, US",
        }
        assert data["eventStatus"] == "https://schema.org/EventScheduled"
        json.dumps(data)
        r = Client().get(f"/@{self.identity.handle}/posts/{post.pk}/")
        assert r.status_code == 302
        assert r["Location"] == event.url

    def test_index_doc_and_account_removal(self):
        event = self._event(place=self.place, related_item=self.book)
        doc = event.to_indexable_doc()
        assert doc["item_id"] == [self.place.pk, self.book.pk]
        assert "Book club" in doc["content"]
        remove_data_by_identity(self.identity)
        assert not Event.objects.filter(pk=event.pk).exists()


def test_start_in_utc_is_stored_as_an_instant():
    start = datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
    event = Event(start_time=start, timezone="America/New_York")
    assert event.local_start == datetime(2026, 12, 12, 19, 0, tzinfo=NEW_YORK)
