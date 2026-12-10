import datetime
import time
from typing import Any

import httpx
import pytest

from catalog.models import Place
from catalog.sites.osm import OpenStreetMap
from common.models import SiteConfig
from journal.importers import AnchorImporter
from journal.importers import anchor as anchor_import
from journal.importers import checkin as checkin_import
from journal.importers.anchor import (
    ReadBudget,
    get_json,
    list_records,
    parse_record,
    resolve_pds,
    slim_address,
    slim_checkin,
)
from journal.importers.checkin import IMPORT_REF_KEY, CheckinSourceError
from journal.models import Checkin
from mastodon.models.bluesky import BlueskyAccount
from tests.journal.checkin_import_data import (
    DID,
    OTHER_DID,
    anchor_address,
    anchor_legacy_record,
    anchor_record,
)
from users.models import Task, User

pytestmark = pytest.mark.django_db(databases="__all__")

PDS = "https://pds.example.com"
LAT, LON = 10.0, 20.0


class FakeRepo:
    """The listRecords of a PDS, in pages."""

    def __init__(self, collections: dict[str, list[dict]], page: int = 2):
        self.collections = collections
        self.page = page
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def __call__(
        self, url: str, params: dict[str, Any], budget: object = None
    ) -> dict[str, Any]:
        self.requests.append((url, dict(params)))
        assert url == f"{PDS}/xrpc/com.atproto.repo.listRecords"
        assert params["repo"] == DID
        records = self.collections.get(params["collection"], [])
        start = int(params.get("cursor") or 0)
        chunk = records[start : start + self.page]
        data: dict[str, Any] = {"records": chunk}
        if start + self.page < len(records):
            data["cursor"] = str(start + self.page)
        return data


@pytest.fixture(autouse=True)
def _isolated(isolated_cache, monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))
    monkeypatch.setattr(
        checkin_import.geocoder_limiter, "wait_for_slot", lambda *a, **k: True
    )
    monkeypatch.setattr(OpenStreetMap, "venue_search", staticmethod(lambda *a, **k: []))
    monkeypatch.setattr(anchor_import, "resolve_pds", lambda did, fallback=None: PDS)


def _repo(monkeypatch, collections: dict[str, list[dict]], page: int = 2) -> FakeRepo:
    repo = FakeRepo(collections, page)
    monkeypatch.setattr(anchor_import, "get_json", repo)
    return repo


@pytest.fixture
def user() -> User:
    user = User.register(email="anchor-import@example.com", username="anchorimport")
    account = BlueskyAccount(
        user=user, uid=DID, domain="-", handle="anchor.example.com"
    )
    account.base_url = PDS
    account.save()
    return User.objects.get(pk=user.pk)


@pytest.fixture
def place() -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": "Synthetic Bakery"}],
        latitude=LAT,
        longitude=LON,
    )


def _run(user, visibility: int = 2) -> Task:
    task = AnchorImporter.create(user, visibility=visibility, did=DID)
    AnchorImporter._execute(task.pk)
    task.refresh_from_db()
    return task


def test_paging(monkeypatch):
    records = [anchor_record(rkey=f"r{i}") for i in range(5)]
    repo = _repo(monkeypatch, {"app.dropanchor.checkin": records})
    assert list_records(PDS, DID, "app.dropanchor.checkin") == [
        slim_checkin(r) for r in records
    ]
    assert [p.get("cursor") for _u, p in repo.requests] == [None, "2", "4"]
    assert all(p["limit"] == anchor_import.PAGE_SIZE for _u, p in repo.requests)


def test_repository_without_the_collection(monkeypatch):
    _repo(monkeypatch, {})
    assert list_records(PDS, DID, "app.dropanchor.checkin") == []


def test_bound(monkeypatch):
    monkeypatch.setattr(anchor_import, "MAX_VISITS", 3)
    monkeypatch.setattr(anchor_import, "MAX_PAGES", 10)
    _repo(
        monkeypatch,
        {"app.dropanchor.checkin": [anchor_record(rkey=f"r{i}") for i in range(6)]},
    )
    with pytest.raises(CheckinSourceError, match="more than 3"):
        list_records(PDS, DID, "app.dropanchor.checkin")


def test_page_bound(monkeypatch):
    monkeypatch.setattr(anchor_import, "MAX_PAGES", 2)
    _repo(
        monkeypatch,
        {"app.dropanchor.checkin": [anchor_record(rkey=f"r{i}") for i in range(6)]},
    )
    with pytest.raises(CheckinSourceError):
        list_records(PDS, DID, "app.dropanchor.checkin")


def test_repeated_cursor_stops(monkeypatch):
    calls: list[dict] = []

    def get_json(url, params, budget=None):
        calls.append(params)
        return {"records": [anchor_record(rkey=f"r{len(calls)}")], "cursor": "same"}

    monkeypatch.setattr(anchor_import, "get_json", get_json)
    assert len(list_records(PDS, DID, "app.dropanchor.checkin")) == 2
    assert len(calls) == 2


def test_empty_page_stops(monkeypatch):
    calls: list[dict] = []

    def get_json(url, params, budget=None):
        calls.append(params)
        return {"records": [], "cursor": "more"}

    monkeypatch.setattr(anchor_import, "get_json", get_json)
    assert list_records(PDS, DID, "app.dropanchor.checkin") == []
    assert len(calls) == 1


_CLIENT = httpx.Client


def _serve(monkeypatch, handler) -> None:
    monkeypatch.setattr(
        anchor_import.httpx,
        "Client",
        lambda **kw: _CLIENT(transport=httpx.MockTransport(handler), **kw),
    )


def test_get_json(monkeypatch):
    _serve(monkeypatch, lambda request: httpx.Response(200, json={"records": []}))
    assert get_json(PDS + "/xrpc/x", {"repo": DID}) == {"records": []}


def test_get_json_refuses_a_large_page(monkeypatch):
    monkeypatch.setattr(anchor_import, "PAGE_BYTES", 100)
    big = b'{"records": [' + b" " * 200 + b"]}"
    _serve(monkeypatch, lambda request: httpx.Response(200, content=big))
    with pytest.raises(ValueError, match="too large"):
        get_json(PDS, {})
    # also when its size is not told first
    _serve(monkeypatch, lambda request: httpx.Response(200, content=iter([big])))
    with pytest.raises(ValueError, match="too large"):
        get_json(PDS, {})


def test_get_json_has_a_time_limit(monkeypatch):
    monkeypatch.setattr(anchor_import, "REQUEST_SECONDS", -1)
    _serve(monkeypatch, lambda request: httpx.Response(200, json={"records": []}))
    with pytest.raises(TimeoutError):
        get_json(PDS, {})


def test_get_json_follows_no_redirect(monkeypatch):
    requests: list[str] = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://10.0.0.1/"})

    _serve(monkeypatch, handler)
    with pytest.raises(httpx.HTTPStatusError):
        get_json(PDS, {})
    assert len(requests) == 1


def test_unexpected_answer(monkeypatch):
    monkeypatch.setattr(
        anchor_import, "get_json", lambda url, params, budget=None: {"records": "x"}
    )
    with pytest.raises(ValueError):
        list_records(PDS, DID, "app.dropanchor.checkin")


def test_parse_current_record():
    visit = parse_record(
        anchor_record(text="Fresh <i>bread</i> @baker", fsq_id="4b01"), DID, {}
    )
    assert visit.ref == f"at://{DID}/app.dropanchor.checkin/3kabc0000001"
    assert visit.time == datetime.datetime(2025, 3, 2, 10, 30, tzinfo=datetime.UTC)
    assert visit.text == "Fresh <i>bread</i> ＠baker"
    # the name and point of the venue, not its id at Foursquare
    assert visit.venue.key == "anchor:syntheticbakery|10.0001,20.0001"
    assert visit.venue.cache_key == visit.venue.key
    # the point of the venue: matched closer, and sent to Photon to 100 m
    assert (visit.venue.catalog_radius_m, visit.venue.search_radius_m) == (75, 150)
    assert visit.venue.decimals == 3
    assert visit.venue.name == "Synthetic Bakery"
    assert (visit.venue.latitude, visit.venue.longitude) == (10.0001, 20.0001)
    assert visit.visibility == 0


def _record(value: dict, rkey: str = "x") -> dict:
    return {
        "uri": f"at://{DID}/app.dropanchor.checkin/{rkey}",
        "value": {"createdAt": "2024-01-02T03:04:05Z", **value},
    }


def test_parse_record_with_locations():
    visit = parse_record(
        _record(
            {
                "locations": [
                    {
                        "$type": "community.lexicon.location.geo",
                        "latitude": "10.0001",
                        "longitude": "20.0001",
                    },
                    {
                        "$type": "community.lexicon.location.address",
                        "name": "Synthetic Bakery",
                        "locality": "Testville",
                    },
                    {"$type": "community.lexicon.location.hthree", "value": "8a"},
                ]
            }
        ),
        DID,
        {},
    )
    assert visit.venue.name == "Synthetic Bakery"
    assert (visit.venue.latitude, visit.venue.longitude) == (10.0001, 20.0001)
    assert visit.text == ""


def test_parse_record_name_and_point_from_fsq_or_geo():
    visit = parse_record(
        _record(
            {
                "fsq": {
                    "fsqPlaceId": "x",
                    "name": "Fsq Name",
                    "latitude": 10.5,
                    "longitude": 20.5,
                }
            }
        ),
        DID,
        {},
    )
    assert visit.venue.name == "Fsq Name"
    assert (visit.venue.latitude, visit.venue.longitude) == (10.5, 20.5)
    visit = parse_record(
        _record({"geo": {"latitude": "1", "longitude": "2", "name": "Geo Name"}}),
        DID,
        {},
    )
    assert visit.venue.name == "Geo Name"
    assert (visit.venue.latitude, visit.venue.longitude) == (1.0, 2.0)


def test_parse_record_with_keys_missing():
    visit = parse_record(_record({}), DID, {})
    assert visit.venue.name == "" and visit.venue.latitude is None
    assert visit.venue.cache_key is None
    visit = parse_record(_record({"geo": "x", "address": [], "text": None}), DID, {})
    assert visit.venue.name == "" and visit.text == ""


def test_parse_legacy_record_with_address_ref():
    addresses = {anchor_address()["uri"]: anchor_address()["value"]}
    visit = parse_record(anchor_legacy_record(), DID, addresses)
    assert visit.venue.name == "Synthetic Bakery"
    assert visit.venue.latitude == 10.0001
    assert visit.time.year == 2024


def test_address_ref_into_another_repository_is_not_followed():
    other = anchor_address(did=OTHER_DID)
    visit = parse_record(
        anchor_legacy_record(address_did=OTHER_DID), DID, {other["uri"]: other["value"]}
    )
    assert visit.venue.name == ""


@pytest.mark.parametrize(
    "record",
    [
        anchor_record(did=OTHER_DID),
        {"uri": f"at://{DID}/app.dropanchor.checkin/x", "value": "nope"},
        {"value": {}},
        anchor_record(created="not a time"),
        anchor_record(rkey="a b"),
        anchor_record(rkey="x\x00"),
        anchor_record(rkey="x\ud800"),
        anchor_record(rkey=""),
    ],
)
def test_bad_records(record):
    with pytest.raises(ValueError):
        parse_record(record, DID, {})


def test_import(user, place, monkeypatch):
    legacy = anchor_legacy_record(rkey="old", created="2024-07-01T08:00:00.000Z")
    records = [
        anchor_record(rkey="new", text="Hello", created="2025-03-02T10:30:00+09:00"),
        legacy,
        anchor_record(rkey="lost", name="Lost Diner", lat="11.0", lon="20.0"),
        {"uri": f"at://{DID}/app.dropanchor.checkin/bad", "value": {"text": "x"}},
    ]
    repo = _repo(
        monkeypatch,
        {
            "app.dropanchor.checkin": records,
            "community.lexicon.location.address": [anchor_address()],
        },
    )
    task = _run(user, visibility=1)
    assert task.state == Task.States.complete
    m = task.metadata
    assert (m["imported"], m["unresolved"], m["failed"], m["total"]) == (2, 1, 1, 4)
    checkins = list(
        Checkin.objects.filter(owner=user.identity).order_by("created_time")
    )
    assert [c.item for c in checkins] == [place, place]
    assert checkins[1].content == "Hello"
    assert checkins[1].created_time == datetime.datetime(
        2025, 3, 2, 1, 30, tzinfo=datetime.UTC
    )
    assert (
        checkins[1].metadata[IMPORT_REF_KEY] == f"at://{DID}/app.dropanchor.checkin/new"
    )
    assert {c.visibility for c in checkins} == {1}
    assert m["unresolved_items"] == ["Lost Diner | 2025-03-02 | place not found"]
    # every request went to the PDS of the linked account, for its DID
    assert {p["repo"] for _u, p in repo.requests} == {DID}
    # again: nothing new
    task = _run(user)
    assert task.metadata["skipped"] == 2
    assert Checkin.objects.filter(owner=user.identity).count() == 2


def test_addresses_read_only_when_needed(user, place, monkeypatch):
    repo = _repo(monkeypatch, {"app.dropanchor.checkin": [anchor_record()]})
    _run(user)
    assert {p["collection"] for _u, p in repo.requests} == {"app.dropanchor.checkin"}


def test_repository_without_checkins(user, monkeypatch):
    _repo(monkeypatch, {})
    task = _run(user)
    assert task.state == Task.States.complete
    assert task.metadata["total"] == 0
    assert "No check-ins of Anchor were found" in task.message


def test_no_linked_account(monkeypatch):
    user = User.register(email="nolink@example.com", username="nolink")
    repo = _repo(monkeypatch, {"app.dropanchor.checkin": [anchor_record()]})
    task = _run(user)
    assert task.state == Task.States.failed
    assert "no longer linked" in task.message
    assert repo.requests == []


def test_other_account_linked_since(user, monkeypatch):
    repo = _repo(monkeypatch, {"app.dropanchor.checkin": [anchor_record()]})
    task = AnchorImporter.create(user, visibility=2, did=OTHER_DID)
    AnchorImporter._execute(task.pk)
    task.refresh_from_db()
    assert task.state == Task.States.failed
    assert repo.requests == []


def test_network_failure(user, monkeypatch):
    def get_json(url, params, budget=None):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(anchor_import, "get_json", get_json)
    task = _run(user)
    assert task.state == Task.States.failed
    assert "Unable to read your ATProto repository" in task.message


def test_resolve_pds(monkeypatch):
    class Doc:
        def get_pds_endpoint(self):
            return "https://pds.example.net/"

    class Resolver:
        def __init__(self, *a, **k):
            pass

        def resolve(self, did):
            return Doc()

    monkeypatch.setattr(anchor_import, "DidResolver", Resolver)
    monkeypatch.setattr(anchor_import, "is_valid_url", lambda url: True)
    assert resolve_pds(DID) == "https://pds.example.net"
    monkeypatch.setattr(anchor_import, "is_valid_url", lambda url: False)
    with pytest.raises(CheckinSourceError):
        resolve_pds(DID)


def test_resolve_pds_falls_back_to_the_stored_one(monkeypatch):
    class Resolver:
        def __init__(self, *a, **k):
            pass

        def resolve(self, did):
            raise httpx.ConnectError("down")

    monkeypatch.setattr(anchor_import, "DidResolver", Resolver)
    monkeypatch.setattr(anchor_import, "is_valid_url", lambda url: True)
    assert resolve_pds(DID, PDS + "/") == PDS


def _pages(records: list[dict], page: int = 2):
    """A PDS that serves ``records`` in pages, for get_json."""

    def handler(request):
        start = int(request.url.params.get("cursor") or 0)
        data: dict[str, Any] = {"records": records[start : start + page]}
        if start + page < len(records):
            data["cursor"] = str(start + page)
        return httpx.Response(200, json=data)

    return handler


def test_read_budget_bytes_for_all_pages(monkeypatch):
    records = [anchor_record(rkey=f"r{i}") for i in range(6)]
    _serve(monkeypatch, _pages(records))
    one_page = len(httpx.Response(200, json={"records": records[:2]}).content)
    budget = ReadBudget(bytes_left=one_page * 2)
    with pytest.raises(CheckinSourceError, match="more than 64 MB"):
        list_records(PDS, DID, "app.dropanchor.checkin", budget)


def test_read_budget_time_for_all_pages(monkeypatch):
    _serve(monkeypatch, _pages([anchor_record()]))
    budget = ReadBudget(deadline=time.monotonic() - 1)
    with pytest.raises(CheckinSourceError, match="more than 10 minutes"):
        list_records(PDS, DID, "app.dropanchor.checkin", budget)


def test_import_reads_addresses_within_the_same_budget(user, place, monkeypatch):
    legacy = anchor_legacy_record()
    big_address = anchor_address()
    big_address["value"]["note"] = "x" * 5000
    served = {
        "app.dropanchor.checkin": [legacy],
        "community.lexicon.location.address": [big_address],
    }

    def handler(request):
        collection = request.url.params["collection"]
        return httpx.Response(200, json={"records": served[collection]})

    _serve(monkeypatch, handler)
    checkins = len(httpx.Response(200, json={"records": [legacy]}).content)
    monkeypatch.setattr(anchor_import, "READ_BYTES", checkins + 1000)
    task = _run(user)
    assert task.state == Task.States.failed
    assert "records to read" in task.message
    assert not Checkin.objects.filter(owner=user.identity).exists()


def test_records_keep_only_what_is_read():
    record = anchor_record(text="t" * 10_000)
    record["value"]["image"] = {"ref": {"$link": "bafy"}, "size": 123}
    record["value"]["extra"] = "x" * 5000
    record["value"]["geo"]["note"] = "y" * 5000
    slim = slim_checkin(record)
    assert slim is not None
    assert set(slim["value"]) == {"createdAt", "text", "geo", "address"}
    assert set(slim["value"]["geo"]) == {"latitude", "longitude"}
    assert len(slim["value"]["text"]) == 5000
    # what is kept still makes the same visit
    assert parse_record(slim, DID, {}).venue == parse_record(record, DID, {}).venue
    address = slim_address(anchor_address())
    assert address == {
        "uri": anchor_address()["uri"],
        "value": {"name": "Synthetic Bakery"},
    }
    assert slim_address({"uri": "x", "value": "nope"}) is None
