import hashlib
import re
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from catalog.models import Place
from common.models import SiteConfig
from journal.models import Event, EventStatus, Review
from journal.models.atproto import (
    ADDRESS_NSID,
    EVENT_NSID,
    EVENT_URI_NSID,
    GEO_NSID,
    RSVP_NSID,
    build_answer_rkey,
    build_event_record,
)
from journal.models.event import (
    delete_answer_records,
    drop_records_of_account,
    sync_answer_record,
)
from mastodon.models import BlueskyAccount
from takahe.models import PostInteraction
from takahe.utils import Takahe
from journal.views.event import _shows_body
from tests.conftest import settle_posts
from users.models import User

NEW_YORK = ZoneInfo("America/New_York")
_TID = re.compile(r"^[234567abcdefghij][234567abcdefghijklmnopqrstuvwxyz]{12}$")
# RFC 3339 in UTC, as the indexers parse createdAt
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")

# community.lexicon.calendar.event, .rsvp and community.lexicon.location.*
# as read from the Lexicon Community repository on 2026-12-09
_EVENT_REQUIRED = {"name", "createdAt"}
_EVENT_PROPS = {
    "name": "string",
    "description": "string",
    "createdAt": "datetime",
    "startsAt": "datetime",
    "endsAt": "datetime",
    "mode": "string",
    "status": "string",
    "locations": "array",
    "uris": "array",
    "media": "array",
    "rsvpExpected": "boolean",
}
# written as atmo.rsvp writes it; the only field outside the lexicon
_EVENT_OFF_LEXICON = {"timezone"}
_MODES = {
    f"{EVENT_NSID}#hybrid",
    f"{EVENT_NSID}#inperson",
    f"{EVENT_NSID}#virtual",
}
_STATUSES = {
    f"{EVENT_NSID}#cancelled",
    f"{EVENT_NSID}#planned",
    f"{EVENT_NSID}#postponed",
    f"{EVENT_NSID}#rescheduled",
    f"{EVENT_NSID}#scheduled",
}
_LOCATION_UNION: dict[str, tuple[set[str], set[str]]] = {
    EVENT_URI_NSID: ({"uri"}, {"uri", "name"}),
    ADDRESS_NSID: (
        {"country"},
        {"country", "postalCode", "region", "locality", "street", "name"},
    ),
    GEO_NSID: (
        {"latitude", "longitude"},
        {"latitude", "longitude", "altitude", "name"},
    ),
}
_RSVP_STATUSES = {
    f"{RSVP_NSID}#interested",
    f"{RSVP_NSID}#going",
    f"{RSVP_NSID}#notgoing",
}


def _check_strings(obj: dict[str, Any], keys: set[str]) -> None:
    for key in keys & obj.keys():
        assert isinstance(obj[key], str), key


def check_event_record(record: dict[str, Any]) -> None:
    """Required fields, types, known values and union $types of the
    lexicon; no field outside it but timezone."""
    assert record["$type"] == EVENT_NSID
    assert _EVENT_REQUIRED <= record.keys()
    assert set(record) - {"$type"} <= set(_EVENT_PROPS) | _EVENT_OFF_LEXICON
    for key, kind in _EVENT_PROPS.items():
        if key not in record:
            continue
        value = record[key]
        if kind == "datetime":
            assert isinstance(value, str) and _DATETIME.match(value), key
        elif kind == "string":
            assert isinstance(value, str), key
        elif kind == "boolean":
            assert isinstance(value, bool), key
        else:
            assert isinstance(value, list), key
    assert isinstance(record.get("timezone", ""), str)
    if "mode" in record:
        assert record["mode"] in _MODES
    if "status" in record:
        assert record["status"] in _STATUSES
    for location in record.get("locations", []):
        required, allowed = _LOCATION_UNION[location["$type"]]
        fields = set(location) - {"$type"}
        assert required <= fields <= allowed, location
        _check_strings(location, allowed)
        if location["$type"] == ADDRESS_NSID:
            assert 2 <= len(location["country"]) <= 10
    for uri in record.get("uris", []):
        assert set(uri) <= {"uri", "name"} and isinstance(uri["uri"], str)
    for media in record.get("media", []):
        assert {"content", "role"} <= set(media)
        assert set(media) <= {"content", "role", "alt", "aspect_ratio"}
        assert media["content"]["$type"] == "blob"
        assert 1 <= len(media["role"]) <= 128
        ratio = media.get("aspect_ratio")
        if ratio:
            assert ratio["width"] >= 1 and ratio["height"] >= 1


def check_answer_record(record: dict[str, Any]) -> None:
    assert record["$type"] == RSVP_NSID
    # createdAt is not in the lexicon, but writers add it
    assert set(record) == {"$type", "subject", "status", "createdAt"}
    assert set(record["subject"]) == {"uri", "cid"}
    assert record["subject"]["uri"].startswith(f"at://did:plc:org/{EVENT_NSID}/")
    assert record["status"] in _RSVP_STATUSES
    assert _DATETIME.match(record["createdAt"])


class FakeRepos:
    """Stands for the PDS of every linked account, by DID."""

    def __init__(self) -> None:
        self.puts: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.deletes: list[tuple[str, str, str]] = []
        self.blobs: list[bytes] = []
        self.writes = 0
        self.delete_attempts = 0
        self.fail = False

    def install(self, monkeypatch) -> None:
        fake = self

        def put_record(account, collection, rkey, record):
            if fake.fail:
                raise RuntimeError("PDS down")
            fake.writes += 1
            fake.puts[(account.uid, collection, rkey)] = record
            return {
                "uri": f"at://{account.uid}/{collection}/{rkey}",
                "cid": f"cid{fake.writes}",
            }

        def delete_record(account, collection, rkey):
            fake.delete_attempts += 1
            if fake.fail:
                raise RuntimeError("PDS down")
            fake.deletes.append((account.uid, collection, rkey))
            fake.puts.pop((account.uid, collection, rkey), None)

        def upload_blob_dict(account, data):
            fake.blobs.append(data)
            return {"$type": "blob", "ref": {"$link": "bafy"}, "size": len(data)}

        monkeypatch.setattr(BlueskyAccount, "put_record", put_record)
        monkeypatch.setattr(BlueskyAccount, "delete_record", delete_record)
        monkeypatch.setattr(BlueskyAccount, "upload_blob_dict", upload_blob_dict)

    def records(self, did: str, collection: str) -> dict[str, dict[str, Any]]:
        return {
            rkey: record
            for (d, c, rkey), record in self.puts.items()
            if d == did and c == collection
        }


@pytest.fixture
def repos(monkeypatch) -> FakeRepos:
    fake = FakeRepos()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def system_options(monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))
    return SiteConfig.system


def _link(user: User, did: str, publish: bool = True) -> BlueskyAccount:
    account = BlueskyAccount.objects.create(
        user=user, domain="-", uid=did, handle=f"{user.username}.example"
    )
    user.preference.bluesky_publish_records = publish
    user.preference.save(update_fields=["bluesky_publish_records"])
    return account


def _png(width: int = 3, height: int = 2) -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (width, height), "red").save(buf, format="PNG")
    return SimpleUploadedFile("c.png", buf.getvalue(), content_type="image/png")


def _event(owner, **kwargs) -> Event:
    start = kwargs.pop(
        "start_time", timezone.now().astimezone(NEW_YORK) + timedelta(days=3)
    )
    return Event.update_local_event(
        owner,
        title=kwargs.pop("title", "Book club"),
        start_time=start,
        timezone=kwargs.pop("timezone", "America/New_York"),
        **kwargs,
    )


def _sync(event: Event) -> Event:
    """Run the records job that saving the event queued."""
    event = Event.objects.get(pk=event.pk)
    event._sync_bluesky_records()
    return Event.objects.get(pk=event.pk)


def _jobs(fake_queue, name: str) -> list[tuple]:
    return [
        args
        for func, args, _kwargs in fake_queue.jobs
        if (func if isinstance(func, str) else getattr(func, "__name__", "")) == name
    ]


@pytest.mark.django_db(databases="__all__")
class TestEventRecordBuilder:
    @pytest.fixture(autouse=True)
    def setup_data(self, fake_queue):
        self.user = User.register(email="atev@test.com", username="atev")
        self.identity = self.user.identity
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Cafe Lalo"}],
            latitude=40.7834,
            longitude=-73.9783,
            address={
                "street": "201 W 83rd St",
                "locality": "New York",
                "region": "NY",
                "postal_code": "10024",
                "country": "US",
            },
        )

    def test_timed_event(self):
        event = _event(
            self.identity,
            body="We read *A book*. Bring <snacks> & tea.",
            start_time=datetime(2026, 12, 12, 19, 0, tzinfo=NEW_YORK),
            end_time=datetime(2026, 12, 12, 21, 30, tzinfo=NEW_YORK),
            place=self.place,
        )
        record = build_event_record(event)
        check_event_record(record)
        assert record["name"] == "Book club"
        assert record["description"] == "We read A book. Bring <snacks> & tea."
        assert record["startsAt"] == "2026-12-13T00:00:00.000Z"
        assert record["endsAt"] == "2026-12-13T02:30:00.000Z"
        assert record["createdAt"].endswith("Z")
        assert record["timezone"] == "America/New_York"
        assert record["status"] == f"{EVENT_NSID}#scheduled"
        assert record["mode"] == f"{EVENT_NSID}#inperson"
        assert record["locations"] == [
            {
                "$type": ADDRESS_NSID,
                "country": "US",
                "street": "201 W 83rd St",
                "locality": "New York",
                "region": "NY",
                "postalCode": "10024",
                "name": "Cafe Lalo",
            },
            {
                "$type": GEO_NSID,
                "latitude": "40.7834",
                "longitude": "-73.9783",
                "name": "Cafe Lalo",
            },
        ]
        assert record["uris"] == [
            {"uri": event.absolute_url, "name": SiteConfig.system.site_name}
        ]
        assert record["rsvpExpected"] is True
        assert "media" not in record

    def test_all_day_west_and_east_of_utc(self):
        west = _event(
            self.identity,
            start_time=datetime(2026, 12, 24, tzinfo=ZoneInfo("America/Los_Angeles")),
            end_time=datetime(2026, 12, 26, tzinfo=ZoneInfo("America/Los_Angeles")),
            timezone="America/Los_Angeles",
            all_day=True,
        )
        record = build_event_record(west)
        check_event_record(record)
        # midnight of the first day to midnight after the last day, there
        assert record["startsAt"] == "2026-12-24T08:00:00.000Z"
        assert record["endsAt"] == "2026-12-26T08:00:00.000Z"
        assert record["timezone"] == "America/Los_Angeles"
        east = _event(
            self.identity,
            start_time=datetime(2026, 12, 24, tzinfo=ZoneInfo("Asia/Tokyo")),
            end_time=datetime(2026, 12, 25, tzinfo=ZoneInfo("Asia/Tokyo")),
            timezone="Asia/Tokyo",
            all_day=True,
        )
        record = build_event_record(east)
        check_event_record(record)
        assert record["startsAt"] == "2026-12-23T15:00:00.000Z"
        assert record["endsAt"] == "2026-12-24T15:00:00.000Z"

    def test_all_day_over_a_daylight_saving_change(self):
        event = _event(
            self.identity,
            start_time=datetime(2026, 10, 31, tzinfo=NEW_YORK),
            end_time=datetime(2026, 11, 2, tzinfo=NEW_YORK),
            all_day=True,
        )
        record = build_event_record(event)
        # New York falls back on 1 November: the end is midnight local time
        assert record["startsAt"] == "2026-10-31T04:00:00.000Z"
        assert record["endsAt"] == "2026-11-02T05:00:00.000Z"

    def test_all_day_without_end(self):
        event = _event(
            self.identity,
            start_time=datetime(2026, 11, 1, tzinfo=NEW_YORK),
            all_day=True,
        )
        event.end_time = None
        record = build_event_record(event)
        check_event_record(record)
        # the next local midnight, 25 hours later on the day New York falls back
        assert record["startsAt"] == "2026-11-01T04:00:00.000Z"
        assert record["endsAt"] == "2026-11-02T05:00:00.000Z"

    def test_no_end(self):
        record = build_event_record(_event(self.identity))
        check_event_record(record)
        assert "endsAt" not in record
        assert "locations" not in record
        assert "description" not in record

    def test_cancelled_and_tentative(self):
        cancelled = build_event_record(
            _event(self.identity, status=EventStatus.CANCELLED)
        )
        check_event_record(cancelled)
        assert cancelled["status"] == f"{EVENT_NSID}#cancelled"
        tentative = build_event_record(
            _event(self.identity, status=EventStatus.TENTATIVE)
        )
        check_event_record(tentative)
        assert tentative["status"] == f"{EVENT_NSID}#planned"

    def test_online_only(self):
        record = build_event_record(
            _event(self.identity, online_url="https://meet.example.org/room")
        )
        check_event_record(record)
        assert record["mode"] == f"{EVENT_NSID}#virtual"
        assert record["locations"] == [
            {
                "$type": EVENT_URI_NSID,
                "uri": "https://meet.example.org/room",
                "name": "meet.example.org",
            }
        ]

    def test_hybrid(self):
        record = build_event_record(
            _event(
                self.identity,
                place=self.place,
                online_url="https://meet.example.org/room",
            )
        )
        check_event_record(record)
        assert record["mode"] == f"{EVENT_NSID}#hybrid"
        assert [loc["$type"] for loc in record["locations"]] == [
            ADDRESS_NSID,
            GEO_NSID,
            EVENT_URI_NSID,
        ]
        # a venue given as text has no country, so no address entry
        record = build_event_record(
            _event(
                self.identity,
                location_name="Back room",
                address="12 Main St",
                online_url="https://meet.example.org/room",
            )
        )
        check_event_record(record)
        assert record["mode"] == f"{EVENT_NSID}#hybrid"
        assert [loc["$type"] for loc in record["locations"]] == [EVENT_URI_NSID]

    def test_text_venue_only(self):
        record = build_event_record(
            _event(self.identity, location_name="Back room", address="12 Main St")
        )
        check_event_record(record)
        assert record["mode"] == f"{EVENT_NSID}#inperson"
        assert "locations" not in record

    def test_country_is_normalized_and_values_checked(self):
        event = _event(self.identity, place=self.place)
        place = event.shown_place
        assert place is not None
        place.address = {"country": "France", "street": 5, "locality": " Paris "}
        record = build_event_record(event)
        check_event_record(record)
        address = record["locations"][0]
        assert address == {
            "$type": ADDRESS_NSID,
            "country": "FR",
            "locality": "Paris",
            "name": "Cafe Lalo",
        }
        place.address = {"country": "Atlantis", "locality": "Deep"}
        record = build_event_record(event)
        check_event_record(record)
        assert [loc["$type"] for loc in record["locations"]] == [GEO_NSID]
        place.address = ["not", "a", "dict"]
        record = build_event_record(event)
        assert [loc["$type"] for loc in record["locations"]] == [GEO_NSID]

    def test_place_without_country(self):
        place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Park"}],
            latitude=-33.5,
            longitude=151.25,
            address={"locality": "Sydney"},
        )
        record = build_event_record(_event(self.identity, place=place))
        check_event_record(record)
        # never an invented country: the coordinates only, as strings
        assert record["locations"] == [
            {
                "$type": GEO_NSID,
                "latitude": "-33.5",
                "longitude": "151.25",
                "name": "Park",
            }
        ]
        bare = Place.objects.create(localized_title=[{"lang": "en", "text": "Hall"}])
        record = build_event_record(_event(self.identity, place=bare))
        check_event_record(record)
        assert "locations" not in record
        assert record["mode"] == f"{EVENT_NSID}#inperson"

    def test_rsvp_switch(self):
        record = build_event_record(_event(self.identity, rsvp_enabled=False))
        check_event_record(record)
        assert record["rsvpExpected"] is False

    def test_description_is_capped(self):
        record = build_event_record(_event(self.identity, body="word " * 1000))
        check_event_record(record)
        assert len(record["description"]) <= 2000

    def test_only_local_events_have_a_record(self):
        event = _event(self.identity)
        assert event.atproto_document_collections() == {EVENT_NSID}
        event.local = False
        assert event.atproto_document_collections() == set()
        assert event.to_atproto_document() is None


@pytest.mark.django_db(databases="__all__")
class TestEventRecordSync:
    @pytest.fixture(autouse=True)
    def setup_data(self, fake_queue, repos):
        self.queue = fake_queue
        self.repos = repos
        self.user = User.register(email="atsync@test.com", username="atsync")
        self.account = _link(self.user, "did:plc:org")
        self.identity = self.user.identity

    def test_write_update_cancel_and_delete(self):
        event = _event(self.identity)
        assert _jobs(self.queue, "_sync_bluesky_records")
        event = _sync(event)
        records = self.repos.records("did:plc:org", EVENT_NSID)
        assert len(records) == 1
        rkey = next(iter(records))
        assert _TID.match(rkey)
        check_event_record(records[rkey])
        assert event.metadata["atproto_document_rkey"] == rkey
        assert event.metadata["atproto_document_did"] == "did:plc:org"
        assert event.metadata["atproto_document_cid"] == "cid1"
        assert event.atproto_record_ref == {
            "uri": f"at://did:plc:org/{EVENT_NSID}/{rkey}",
            "cid": "cid1",
        }
        # an edit writes it again in place, and the cid follows
        event = _event(self.identity, title="Book club, moved", event=event)
        event = _sync(event)
        assert list(self.repos.records("did:plc:org", EVENT_NSID)) == [rkey]
        assert self.repos.puts[("did:plc:org", EVENT_NSID, rkey)]["name"] == (
            "Book club, moved"
        )
        assert event.metadata["atproto_document_cid"] == "cid2"
        event.cancel()
        event = _sync(event)
        assert self.repos.puts[("did:plc:org", EVENT_NSID, rkey)]["status"] == (
            f"{EVENT_NSID}#cancelled"
        )
        # a delete has the record deleted by the job of the piece
        self.queue.jobs.clear()
        event.delete()
        (args,) = _jobs(self.queue, "_delete_crossposts")
        assert args[0] == self.user.pk
        assert [EVENT_NSID, rkey] in args[2]

    def test_visibility_change_deletes_the_record(self):
        event = _sync(_event(self.identity))
        rkey = event.metadata["atproto_document_rkey"]
        event = _event(self.identity, event=event, visibility=1)
        event = _sync(event)
        assert ("did:plc:org", EVENT_NSID, rkey) in self.repos.deletes
        assert self.repos.records("did:plc:org", EVENT_NSID) == {}
        assert "atproto_document_cid" not in event.metadata
        assert event.atproto_record_ref is None
        # public again: written again under the same key, so the at:// uri
        # that answer records point at does not change
        event = _sync(_event(self.identity, event=event, visibility=0))
        assert list(self.repos.records("did:plc:org", EVENT_NSID)) == [rkey]
        ref = event.atproto_record_ref
        assert ref and ref["uri"] == f"at://did:plc:org/{EVENT_NSID}/{rkey}"

    def test_make_private_deletes_the_record(self):
        event = _sync(_event(self.identity))
        rkey = event.metadata["atproto_document_rkey"]
        settle_posts(self.identity.pk)
        self.queue.jobs.clear()
        changed, _narrowed = event.make_private()
        assert changed
        assert _jobs(self.queue, "_sync_bluesky_records")
        event = _sync(event)
        assert ("did:plc:org", EVENT_NSID, rkey) in self.repos.deletes

    def test_preference_off_writes_nothing(self):
        self.user.preference.bluesky_publish_records = False
        self.user.preference.save(update_fields=["bluesky_publish_records"])
        _event(self.identity)
        assert not _jobs(self.queue, "_sync_bluesky_records")

    def test_preference_off_keeps_an_existing_record_up_to_date(self):
        event = _sync(_event(self.identity))
        rkey = event.metadata["atproto_document_rkey"]
        self.user.preference.bluesky_publish_records = False
        self.user.preference.save(update_fields=["bluesky_publish_records"])
        self.queue.jobs.clear()
        event = Event.objects.get(pk=event.pk)
        event = _event(self.identity, event=event, title="Moved")
        assert _jobs(self.queue, "_sync_bluesky_records")
        event = _sync(event)
        record = self.repos.puts[("did:plc:org", EVENT_NSID, rkey)]
        assert record["name"] == "Moved"
        event.cancel()
        event = _sync(event)
        record = self.repos.puts[("did:plc:org", EVENT_NSID, rkey)]
        assert record["status"] == f"{EVENT_NSID}#cancelled"
        # once deleted, no first record is written with the preference off
        event = _sync(_event(self.identity, event=event, visibility=1))
        assert self.repos.records("did:plc:org", EVENT_NSID) == {}
        self.queue.jobs.clear()
        event = _event(self.identity, event=event, visibility=0)
        assert not _jobs(self.queue, "_sync_bluesky_records")
        event._sync_bluesky_records()
        assert self.repos.records("did:plc:org", EVENT_NSID) == {}

    def test_preference_off_leaves_reviews_as_they_were(self):
        """Only an event keeps its record up to date with the preference
        off; other pieces keep the rule they had."""
        review = Review(owner=self.identity, title="T", body="b", visibility=0)
        assert review.atproto_keeps_records() is False
        event = _sync(_event(self.identity))
        assert event.atproto_keeps_records() is True
        BlueskyAccount.objects.filter(pk=self.account.pk).update(uid="did:plc:new")
        assert Event.objects.get(pk=event.pk).atproto_keeps_records() is False

    def test_cover_as_header_media(self):
        event = _sync(_event(self.identity, cover=_png(3, 2)))
        (record,) = self.repos.records("did:plc:org", EVENT_NSID).values()
        check_event_record(record)
        (media,) = record["media"]
        assert media["role"] == "header"
        assert media["content"]["size"] == len(self.repos.blobs[0])
        assert media["aspect_ratio"] == {"width": 3, "height": 2}
        assert "coverImage" not in record
        assert event.atproto_record_ref is not None

    def test_crosspost_keeps_the_event_link(self, monkeypatch):
        """An event is no site.standard.document: its crosspost links the
        event page and carries no associated refs."""
        event = _sync(_event(self.identity))
        assert event.atproto_publication_uri is None
        assert event.atproto_document_url is None
        assert event._atproto_embed_refs(self.account) is None
        posted: list[dict[str, Any]] = []

        def post(account, **params):
            posted.append(params)
            return {"id": "at://did:plc:org/app.bsky.feed.post/3abc", "cid": "pc"}

        monkeypatch.setattr(BlueskyAccount, "post", post)
        event.sync_to_bluesky(event.get_crosspost_params(), 0)
        (params,) = posted
        assert "associated_refs" not in params
        assert params["obj"] is event
        assert getattr(params["obj"], "atproto_document_url") is None
        assert self.repos.records("did:plc:org", EVENT_NSID)

    def test_crosspost_writes_the_record_with_the_preference_off(self, monkeypatch):
        """As for marks and reviews: a crosspost writes the records too."""
        self.user.preference.bluesky_publish_records = False
        self.user.preference.save(update_fields=["bluesky_publish_records"])
        monkeypatch.setattr(
            BlueskyAccount,
            "post",
            lambda account, **params: {"id": "at://did:plc:org/p/3abc", "cid": "pc"},
        )
        event = _event(self.identity)
        event.sync_to_bluesky(event.get_crosspost_params(), 0)
        assert self.repos.records("did:plc:org", EVENT_NSID)

    def test_record_of_a_replaced_account_is_not_referenced(self):
        event = _sync(_event(self.identity))
        assert event.atproto_record_ref is not None
        BlueskyAccount.objects.filter(pk=self.account.pk).update(uid="did:plc:new")
        event = Event.objects.get(pk=event.pk)
        assert event.atproto_record_ref is None


@pytest.mark.django_db(databases="__all__")
class TestAnswerRecord:
    @pytest.fixture(autouse=True)
    def setup_data(self, fake_queue, repos, django_capture_on_commit_callbacks):
        self.queue = fake_queue
        self.repos = repos
        self.capture = django_capture_on_commit_callbacks
        self.organizer = User.register(email="atorg@test.com", username="atorg")
        _link(self.organizer, "did:plc:org")
        self.member = User.register(email="atmem@test.com", username="atmem")
        self.member_account = _link(self.member, "did:plc:mem")
        self.event = _sync(_event(self.organizer.identity))
        self.queue.jobs.clear()

    @property
    def post_id(self) -> int:
        post_id = self.event.latest_post_id
        assert post_id
        return post_id

    def _answer(self, answer: str | None, user: User | None = None) -> None:
        user = user or self.member
        with self.capture(using="takahe", execute=True):
            Takahe.set_rsvp(self.post_id, user.identity.pk, answer)

    def _run_jobs(self) -> None:
        jobs = list(self.queue.jobs)
        self.queue.jobs.clear()
        for func, args, _kwargs in jobs:
            if func == "journal.models.event.sync_answer_record":
                sync_answer_record(*args)
            elif func is delete_answer_records:
                delete_answer_records(*args)

    def _dropped(self) -> list[tuple[int, int, str, str, int]]:
        return [
            ref
            for (refs,) in _jobs(self.queue, "delete_answer_records")
            for ref in refs
        ]

    def _row(self, user: User | None = None) -> PostInteraction:
        user = user or self.member
        return (
            PostInteraction.objects.filter(
                type="rsvp", identity_id=user.identity.pk, post_id=self.post_id
            )
            .order_by("-pk")
            .get()
        )

    def _records(self) -> dict[str, dict[str, Any]]:
        return self.repos.records("did:plc:mem", RSVP_NSID)

    def test_going_maybe_declined_in_place_and_take_back(self):
        rkey = build_answer_rkey(self.event, self.member.identity.pk)
        assert _TID.match(rkey)
        self._answer("going")
        assert _jobs(self.queue, "journal.models.event.sync_answer_record") == [
            (self.post_id, self.member.identity.pk)
        ]
        self._run_jobs()
        records = self._records()
        assert list(records) == [rkey]
        record = records[rkey]
        check_answer_record(record)
        assert record["status"] == f"{RSVP_NSID}#going"
        assert record["subject"] == self.event.atproto_record_ref
        assert (self._row().metadata or {})[Takahe.ANSWER_RECORD_KEY] == {
            "rkey": rkey,
            "did": "did:plc:mem",
        }
        self._answer("maybe")
        self._run_jobs()
        assert list(self._records()) == [rkey]
        assert self._records()[rkey]["status"] == f"{RSVP_NSID}#interested"
        self._answer("declined")
        self._run_jobs()
        assert self._records()[rkey]["status"] == f"{RSVP_NSID}#notgoing"
        check_answer_record(self._records()[rkey])
        # the same answer again changes nothing
        self._answer("declined")
        assert self.queue.jobs == []
        self._answer(None)
        self._run_jobs()
        assert self._records() == {}
        assert ("did:plc:mem", RSVP_NSID, rkey) in self.repos.deletes
        assert Takahe.ANSWER_RECORD_KEY not in (self._row().metadata or {})

    def test_subject_keeps_the_cid_known_at_the_answer(self):
        self._answer("going")
        self._run_jobs()
        ref = self.event.atproto_record_ref
        assert ref
        cid = ref["cid"]
        event = _sync(_event(self.organizer.identity, event=self.event, title="New"))
        assert event.metadata["atproto_document_cid"] != cid
        (record,) = self._records().values()
        assert record["subject"]["cid"] == cid

    def test_event_made_not_public_drops_answer_records(self):
        self._answer("going")
        self._run_jobs()
        (rkey,) = self._records()
        row_pk = self._row().pk
        _event(self.organizer.identity, event=self.event, visibility=1)
        assert (
            row_pk,
            self.member.identity.pk,
            rkey,
            "did:plc:mem",
            self.event.pk,
        ) in self._dropped()
        self._run_jobs()
        assert self._records() == {}
        # the key goes with the record, on every post of the event
        assert not PostInteraction.objects.filter(
            type="rsvp",
            identity_id=self.member.identity.pk,
            metadata__has_key=Takahe.ANSWER_RECORD_KEY,
        ).exists()

    def test_failed_drop_keeps_the_key_for_a_later_try(self):
        self._answer("going")
        self._run_jobs()
        (rkey,) = self._records()
        row_pk = self._row().pk
        event = _event(self.organizer.identity, event=self.event, visibility=1)
        self.repos.fail = True
        self._run_jobs()
        row = PostInteraction.objects.get(pk=row_pk)
        assert (row.metadata or {})[Takahe.ANSWER_RECORD_KEY]["rkey"] == rkey
        # a later drop, such as the delete of the event, finds it again
        self.repos.fail = False
        Event.objects.get(pk=event.pk).drop_answer_records()
        self._run_jobs()
        assert self._records() == {}
        row = PostInteraction.objects.get(pk=row_pk)
        assert Takahe.ANSWER_RECORD_KEY not in (row.metadata or {})

    def test_late_drop_keeps_a_record_given_anew(self):
        self._answer("going")
        self._run_jobs()
        (rkey,) = self._records()
        event = _sync(_event(self.organizer.identity, event=self.event, visibility=1))
        stale = [job for job in self.queue.jobs if job[0] is delete_answer_records]
        assert stale
        self.queue.jobs.clear()
        # public again, and answered again, before the delete job runs
        self.event = _sync(_event(self.organizer.identity, event=event, visibility=0))
        self.queue.jobs.clear()
        self._answer("maybe")
        self._run_jobs()
        assert list(self._records()) == [rkey]
        for _func, args, _kwargs in stale:
            delete_answer_records(*args)
        assert self._records()[rkey]["status"] == f"{RSVP_NSID}#interested"
        assert (self._row().metadata or {})[Takahe.ANSWER_RECORD_KEY]["rkey"] == rkey

    def test_drop_between_key_and_write(self, monkeypatch):
        """The drop sees the key stored before the write, and the job sees
        after the write that the event is not public any more."""
        self._answer("going")
        put = BlueskyAccount.put_record
        event_pk = self.event.pk

        def drop_then_put(account, collection, rkey, record):
            if collection == RSVP_NSID and not self.queue.jobs:
                _event(
                    self.organizer.identity,
                    event=Event.objects.get(pk=event_pk),
                    visibility=1,
                )
            return put(account, collection, rkey, record)

        jobs = list(self.queue.jobs)
        self.queue.jobs.clear()
        monkeypatch.setattr(BlueskyAccount, "put_record", drop_then_put)
        for _func, args, _kwargs in jobs:
            sync_answer_record(*args)
        assert self._dropped()
        self._run_jobs()
        assert self._records() == {}
        assert not PostInteraction.objects.filter(
            type="rsvp",
            identity_id=self.member.identity.pk,
            metadata__has_key=Takahe.ANSWER_RECORD_KEY,
        ).exists()

    def test_delete_job_stops_for_a_failing_repository(self):
        self._answer("going")
        self._run_jobs()
        (rkey,) = self._records()
        row_pk = self._row().pk
        refs = [
            (row_pk, self.member.identity.pk, rkey, "did:plc:mem", self.event.pk),
            (row_pk, self.member.identity.pk, "3other", "did:plc:mem", self.event.pk),
        ]
        Event.objects.filter(pk=self.event.pk).update(visibility=2)
        self.repos.fail = True
        delete_answer_records(refs)
        assert self.repos.delete_attempts == 1
        # both are tried again later, with a growing delay, three tries in all
        ((func, args, kwargs),) = self.queue.jobs
        assert func is delete_answer_records
        assert args == (refs, 1)
        assert kwargs["delay"] == timedelta(minutes=5)
        self.queue.jobs.clear()
        delete_answer_records(*args)
        ((func, args, kwargs),) = self.queue.jobs
        assert args == (refs, 2)
        assert kwargs["delay"] == timedelta(minutes=15)
        self.queue.jobs.clear()
        delete_answer_records(*args)
        assert self.queue.jobs == []
        assert self.repos.delete_attempts == 3
        # the keys stay for an unlink
        assert Takahe.ANSWER_RECORD_KEY in (self._row().metadata or {})
        self.repos.fail = False
        delete_answer_records(refs)
        assert self._records() == {}
        assert Takahe.ANSWER_RECORD_KEY not in (self._row().metadata or {})

    def test_queue_failure_does_not_fail_the_change_of_the_event(self, monkeypatch):
        self._answer("going")
        self._run_jobs()

        def broken(name="default"):
            raise ConnectionError("redis down")

        monkeypatch.setattr("journal.models.event.django_rq.get_queue", broken)
        Event.objects.get(pk=self.event.pk).drop_answer_records()
        # the key stays, so that the record can still be found
        assert Takahe.ANSWER_RECORD_KEY in (self._row().metadata or {})

    def test_make_private_drops_answer_records(self):
        self._answer("maybe")
        self._run_jobs()
        (rkey,) = self._records()
        settle_posts(self.organizer.identity.pk)
        event = Event.objects.get(pk=self.event.pk)
        changed, _narrowed = event.make_private()
        assert changed
        assert rkey in [ref[2] for ref in self._dropped()]

    def test_make_private_with_withdrawal_drops_once(self):
        self._answer("maybe")
        self._run_jobs()
        settle_posts(self.organizer.identity.pk)
        event = Event.objects.get(pk=self.event.pk)
        changed, _narrowed = event.make_private(withdraw_crossposts=True)
        assert changed
        assert len(_jobs(self.queue, "delete_answer_records")) == 1

    def test_take_back_during_the_write(self, monkeypatch):
        """A take-back whose job runs while the write is on its way clears
        the key before the record is there; the writing job deletes it."""
        self._answer("going")
        jobs = list(self.queue.jobs)
        self.queue.jobs.clear()
        put = BlueskyAccount.put_record
        taken_back = []

        def put_while_taken_back(account, collection, rkey, record):
            if collection == RSVP_NSID and not taken_back:
                taken_back.append(rkey)
                Takahe.set_rsvp(self.post_id, self.member.identity.pk, None)
                sync_answer_record(self.post_id, self.member.identity.pk)
            return put(account, collection, rkey, record)

        monkeypatch.setattr(BlueskyAccount, "put_record", put_while_taken_back)
        for _func, args, _kwargs in jobs:
            sync_answer_record(*args)
        assert taken_back
        assert self._records() == {}
        assert Takahe.ANSWER_RECORD_KEY not in (self._row().metadata or {})

    def test_event_deleted_drops_answer_records(self):
        self._answer("going")
        self._run_jobs()
        (rkey,) = self._records()
        Event.objects.get(pk=self.event.pk).delete()
        assert rkey in [ref[2] for ref in self._dropped()]
        self._run_jobs()
        assert self._records() == {}

    def test_answer_changed_during_the_write_is_written_last(self, monkeypatch):
        self._answer("going")
        put = BlueskyAccount.put_record
        changed = []

        def put_then_change(account, collection, rkey, record):
            result = put(account, collection, rkey, record)
            if not changed:
                changed.append(rkey)
                Takahe.set_rsvp(self.post_id, self.member.identity.pk, "maybe")
            return result

        monkeypatch.setattr(BlueskyAccount, "put_record", put_then_change)
        self._run_jobs()
        (record,) = self._records().values()
        assert record["status"] == f"{RSVP_NSID}#interested"

    def test_event_not_public_after_the_write_deletes_it(self, monkeypatch):
        self._answer("going")
        put = BlueskyAccount.put_record
        event_pk = self.event.pk

        def put_then_hide(account, collection, rkey, record):
            result = put(account, collection, rkey, record)
            if collection == RSVP_NSID:
                Event.objects.filter(pk=event_pk).update(visibility=2)
            return result

        monkeypatch.setattr(BlueskyAccount, "put_record", put_then_hide)
        self._run_jobs()
        assert self._records() == {}
        assert self.repos.deletes
        assert Takahe.ANSWER_RECORD_KEY not in (self._row().metadata or {})

    def test_failed_take_back_keeps_the_key(self):
        self._answer("going")
        self._run_jobs()
        (rkey,) = self._records()
        self.repos.fail = True
        self._answer(None)
        self._run_jobs()
        assert (self._row().metadata or {})[Takahe.ANSWER_RECORD_KEY]["rkey"] == rkey
        # taking it back again is queued, as the answer still has a record
        self.repos.fail = False
        self._answer(None)
        self._run_jobs()
        assert self._records() == {}
        assert Takahe.ANSWER_RECORD_KEY not in (self._row().metadata or {})

    def test_member_without_account_writes_nothing(self):
        other = User.register(email="atnoacc@test.com", username="atnoacc")
        other.preference.bluesky_publish_records = True
        other.preference.save(update_fields=["bluesky_publish_records"])
        self._answer("going", other)
        assert self.queue.jobs == []
        sync_answer_record(self.post_id, other.identity.pk)
        assert not [key for key in self.repos.puts if key[1] == RSVP_NSID]

    def test_preference_off_writes_nothing(self):
        self.member.preference.bluesky_publish_records = False
        self.member.preference.save(update_fields=["bluesky_publish_records"])
        self._answer("going")
        assert self.queue.jobs == []
        sync_answer_record(self.post_id, self.member.identity.pk)
        assert self._records() == {}

    def test_preference_turned_off_deletes_on_change(self):
        self._answer("going")
        self._run_jobs()
        (rkey,) = self._records()
        self.member.preference.bluesky_publish_records = False
        self.member.preference.save(update_fields=["bluesky_publish_records"])
        # the answer had a record, so the change is queued to delete it
        self._answer("maybe")
        self._run_jobs()
        assert self._records() == {}
        assert ("did:plc:mem", RSVP_NSID, rkey) in self.repos.deletes

    def test_event_without_record_writes_nothing(self):
        organizer = User.register(email="atnorec@test.com", username="atnorec")
        event = _event(organizer.identity)
        post_id = event.latest_post_id
        assert post_id
        with self.capture(using="takahe", execute=True):
            Takahe.set_rsvp(post_id, self.member.identity.pk, "going")
        self._run_jobs()
        assert self._records() == {}

    def test_remote_event_writes_nothing(self, monkeypatch):
        with self.capture(using="takahe", execute=True) as callbacks:
            Takahe._answer_changed(
                SimpleNamespace(local=False, pk=1),  # pyrefly: ignore[bad-argument-type]
                self.member.identity.pk,
                False,
            )
        assert callbacks == []
        assert self.queue.jobs == []
        remote = Event.objects.get(pk=self.event.pk)
        remote.local = False
        monkeypatch.setattr(Event, "get_by_post_id", classmethod(lambda c, p: remote))
        self._answer("going")
        self._run_jobs()
        assert self._records() == {}

    def test_set_rsvp_does_not_fail_when_queue_or_pds_fails(self, monkeypatch):
        def broken(name="default"):
            raise ConnectionError("redis down")

        monkeypatch.setattr("django_rq.get_queue", broken)
        self._answer("going")
        assert self._row().value == "going"
        monkeypatch.setattr("django_rq.get_queue", lambda name="default": self.queue)
        self.repos.fail = True
        sync_answer_record(self.post_id, self.member.identity.pk)
        assert self._row().value == "going"
        assert self._records() == {}
        # the key is kept before the write, so that a delete can find it
        assert Takahe.ANSWER_RECORD_KEY in (self._row().metadata or {})

    def test_not_public_event_gets_no_answer_record(self):
        event = _event(self.organizer.identity, event=self.event, visibility=1)
        self.event = _sync(event)
        self.queue.jobs.clear()
        self._answer("going")
        self._run_jobs()
        assert self._row().value == "going"
        assert self._records() == {}

    def test_unlink_deletes_event_and_answer_records(self):
        self._answer("going")
        self._run_jobs()
        (answer_rkey,) = self._records()
        other = User.register(email="atoth@test.com", username="atoth")
        _link(other, "did:plc:oth")
        organizer_event = self.event
        # the member's own event, answered by another member
        mine = _sync(_event(self.member.identity, title="Mine"))
        event_rkey = mine.metadata["atproto_document_rkey"]
        mine_post = mine.latest_post_id
        assert mine_post
        with self.capture(using="takahe", execute=True):
            Takahe.set_rsvp(mine_post, other.identity.pk, "going")
        self._run_jobs()
        assert self.repos.records("did:plc:oth", RSVP_NSID)
        self.queue.jobs.clear()
        # a re-authorization of the same repository deletes nothing
        drop_records_of_account(self.member_account)
        assert self.repos.deletes == []
        self.member_account.delete()
        self.member_account.on_disconnect()
        assert ("did:plc:mem", EVENT_NSID, event_rkey) in self.repos.deletes
        assert ("did:plc:mem", RSVP_NSID, answer_rkey) in self.repos.deletes
        mine = Event.objects.get(pk=mine.pk)
        assert "atproto_document_rkey" not in mine.metadata
        assert Takahe.ANSWER_RECORD_KEY not in (self._row().metadata or {})
        # the answer of the other member to the member's event goes too
        (other_rkey,) = self.repos.records("did:plc:oth", RSVP_NSID)
        assert other_rkey in [ref[2] for ref in self._dropped()]
        self._run_jobs()
        assert self.repos.records("did:plc:oth", RSVP_NSID) == {}
        # the organizer's event record stays
        assert self.repos.records("did:plc:org", EVENT_NSID)
        assert organizer_event.atproto_record_ref is not None

    def test_unlink_stops_at_the_first_failure_and_at_the_limit(self, monkeypatch):
        for title in ("One", "Two", "Three"):
            _sync(_event(self.member.identity, title=title))
        monkeypatch.setattr("journal.models.event.UNLINK_RECORD_LIMIT", 2)
        self.member_account.delete()
        self.repos.fail = True
        drop_records_of_account(self.member_account)
        # one try only, then the request goes on
        assert self.repos.delete_attempts == 1
        self.repos.fail = False
        drop_records_of_account(self.member_account)
        assert len([d for d in self.repos.deletes if d[1] == EVENT_NSID]) == 2

    def test_user_cleared(self):
        self._answer("going")
        self._run_jobs()
        (answer_rkey,) = self._records()
        mine = _sync(_event(self.member.identity, title="Mine"))
        event_rkey = mine.metadata["atproto_document_rkey"]
        self.member.clear()
        assert ("did:plc:mem", EVENT_NSID, event_rkey) in self.repos.deletes
        assert ("did:plc:mem", RSVP_NSID, answer_rkey) in self.repos.deletes

    def test_drop_is_bounded(self, monkeypatch):
        other = User.register(email="atbnd@test.com", username="atbnd")
        _link(other, "did:plc:bnd")
        self._answer("going")
        self._answer("maybe", other)
        self._run_jobs()
        monkeypatch.setattr("journal.models.event.ANSWER_RECORD_CLEANUP_LIMIT", 1)
        Event.objects.get(pk=self.event.pk).drop_answer_records()
        # the newest only
        assert [ref[1] for ref in self._dropped()] == [other.identity.pk]

    def test_account_replaced_by_another_repository(self):
        self._answer("going")
        self._run_jobs()
        (answer_rkey,) = self._records()
        new = BlueskyAccount(domain="-", uid="did:plc:new", handle="new.example")
        self.member.reconnect_account(new)
        assert ("did:plc:mem", RSVP_NSID, answer_rkey) in self.repos.deletes
        assert Takahe.ANSWER_RECORD_KEY not in (self._row().metadata or {})


@pytest.mark.django_db(databases="__all__")
class TestAtmosphereCount:
    @pytest.fixture(autouse=True)
    def setup_data(
        self, fake_queue, repos, isolated_cache, system_options, monkeypatch
    ):
        self.queue = fake_queue
        self.options = system_options
        self.organizer = User.register(email="atcnt@test.com", username="atcnt")
        _link(self.organizer, "did:plc:org")
        self.event = _sync(_event(self.organizer.identity))
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.response: Any = {"total": 5}
        calls = self.calls

        def get(url, **kwargs):
            calls.append((url, kwargs))
            if isinstance(self.response, Exception):
                raise self.response
            return httpx.Response(
                200, json=self.response, request=httpx.Request("GET", url)
            )

        monkeypatch.setattr(httpx, "get", get)

    def _count(self, event: Event | None = None) -> str:
        event = event or self.event
        response = Client().get(reverse("journal:event_atmosphere", args=[event.uuid]))
        assert response.status_code == 200
        return response.content.decode().strip()

    def test_success(self):
        html = self._count()
        assert "5 answers on the Atmosphere" in html
        ref = self.event.atproto_record_ref
        assert ref
        rkey = ref["uri"].rsplit("/", 1)[-1]
        assert f'href="https://atmo.rsvp/p/did:plc:org/e/{rkey}"' in html
        ((url, kwargs),) = self.calls
        assert url == (
            "https://constellation.microcosm.blue"
            "/xrpc/blue.microcosm.links.getBacklinksCount"
        )
        assert kwargs["params"] == {
            "subject": ref["uri"],
            "source": f"{RSVP_NSID}:subject.uri",
        }
        timeout = kwargs["timeout"]
        assert timeout.connect + timeout.read + timeout.write + timeout.pool <= 5
        assert kwargs["headers"]["User-Agent"] == settings.NEODB_USER_AGENT

    def test_cache_hit(self):
        self._count()
        assert "5 answers" in self._count()
        assert len(self.calls) == 1

    def test_one_answer(self):
        self.response = {"count": 1}
        assert "1 answer on the Atmosphere" in self._count()

    def test_no_answer_is_cached_too(self):
        self.response = {"total": 0}
        assert self._count() == ""
        assert self._count() == ""
        assert len(self.calls) == 1

    def test_guest_without_the_text_sees_neither(self):
        identity = self.organizer.identity
        identity.anonymous_viewable = False
        identity.save(update_fields=["anonymous_viewable"])
        # a guest is not shown the event at all, nor its line
        assert Client().get(self.event.url).status_code == 403
        url = reverse("journal:event_atmosphere", args=[self.event.uuid])
        assert Client().get(url).status_code == 403
        assert self.calls == []
        member = User.register(email="atcntm@test.com", username="atcntm")
        client = Client()
        client.force_login(member, backend="mastodon.auth.OAuth2Backend")
        page = client.get(self.event.url).content.decode()
        assert "atmo.rsvp" in page
        assert 'rel="noopener noreferrer"' in page

    def test_shows_body(self):
        event = Event.objects.select_related("owner").get(pk=self.event.pk)
        assert _shows_body(event, self.organizer)
        assert _shows_body(event, None)
        event.owner.anonymous_viewable = False
        assert not _shows_body(event, None)
        assert _shows_body(event, self.organizer)

    def test_one_view_asks_at_a_time(self):
        ref = self.event.atproto_record_ref
        assert ref
        key = "event_atmosphere:" + hashlib.sha256(ref["uri"].encode()).hexdigest()
        cache.add(key + ":lock", 1, 10)
        assert self._count() == ""
        assert self.calls == []
        cache.delete(key + ":lock")
        assert "5 answers" in self._count()
        assert len(self.calls) == 1
        # the lock is gone after the call
        assert cache.get(key + ":lock") is None

    def test_timeout_shows_nothing(self):
        self.response = httpx.TimeoutException("slow")
        assert self._count() == ""
        # the failure is kept for a while
        assert self._count() == ""
        assert len(self.calls) == 1

    def test_bad_answer_shows_nothing(self):
        self.response = {"total": "many"}
        assert self._count() == ""

    def test_disabled_setting(self):
        self.options.constellation_url = ""
        assert self._count() == ""
        assert self.calls == []
        page = Client().get(self.event.url).content.decode()
        assert reverse("journal:event_atmosphere", args=[self.event.uuid]) not in page

    def test_no_record(self):
        organizer = User.register(email="atcnt2@test.com", username="atcnt2")
        event = _event(organizer.identity)
        assert self._count(event) == ""
        assert self.calls == []
        page = Client().get(event.url).content.decode()
        assert reverse("journal:event_atmosphere", args=[event.uuid]) not in page
        assert "atmo.rsvp" not in page

    def test_event_page_loads_the_line_later(self):
        page = Client().get(self.event.url).content.decode()
        assert reverse("journal:event_atmosphere", args=[self.event.uuid]) in page
        # never in the main request
        assert self.calls == []
        ref = self.event.atproto_record_ref
        assert ref
        url = Event.atmo_rsvp_url(ref)
        assert url and url in page
        assert "atmo.rsvp</a>" in page

    def test_not_visible(self):
        event = _event(self.organizer.identity, event=self.event, visibility=2)
        response = Client().get(reverse("journal:event_atmosphere", args=[event.uuid]))
        assert response.status_code == 403
        assert self.calls == []
