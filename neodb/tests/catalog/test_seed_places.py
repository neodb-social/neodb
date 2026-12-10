import re
from collections.abc import Iterator
from io import BytesIO, StringIO
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import requests
from auditlog.context import set_actor
from auditlog.models import LogEntry
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from PIL import Image

from catalog.common import SiteManager
from catalog.common.downloaders import (
    RESPONSE_INVALID_CONTENT,
    RESPONSE_NETWORK_ERROR,
    RESPONSE_QUOTA_EXCEEDED,
    BasicDownloader,
    DownloadError,
    set_mock_mode,
)
from catalog.management.commands import seed_places
from catalog.management.commands.seed_places import (
    CURATED,
    CURATED_CITIES,
    CURATED_VENUES,
    CURATED_WITHIN,
    ENTITY_ACCEPT,
    HARD_CAPS,
    LOCATED_IN,
    PICTURE_ACCEPT,
    SeedEntry,
    SparqlError,
    cities_query,
    countries_query,
    download_picture,
    parse_bindings,
    put_within,
    run_query,
    venue_classes,
    venues_query,
)
from catalog.models import ExternalResource, IdType, Place, PlaceKind
from catalog.sites.wikidata import WikiData, WikidataTypes
from users.models import User

# QIDs the place feature was designed around
MOMA = "Q188740"
LA_MAMA = "Q118287657"
JAVITS = "Q564793"


@pytest.fixture(autouse=True)
def _no_real_queue(fake_queue):
    """Every test: a job queued here would go to the redis of the dev
    cluster, where its worker runs it against the dev database."""
    return fake_queue


def _bulk_headers(accept: str) -> dict[str, str]:
    return {
        "User-Agent": settings.NEODB_USER_AGENT,
        "Accept": accept,
        "Accept-Encoding": "gzip, deflate",
    }


class TestCuratedList:
    def test_shape(self):
        assert len(CURATED_CITIES) == 16
        assert len(CURATED_VENUES) == 47
        assert CURATED == CURATED_CITIES + [(n, q) for n, q, _c in CURATED_VENUES]
        for name, qid in CURATED:
            assert name.strip() == name and name, qid
            assert re.fullmatch(r"Q[1-9]\d*", qid), name

    def test_no_duplicates(self):
        qids = [qid for _name, qid in CURATED]
        assert len(qids) == len(set(qids))
        names = [name for name, _qid in CURATED]
        assert len(names) == len(set(names))

    def test_venues_name_a_curated_city(self):
        cities = {qid for _name, qid in CURATED_CITIES}
        assert len(CURATED_WITHIN) == 28
        assert set(CURATED_WITHIN.values()) <= cities
        assert set(CURATED_WITHIN) <= {qid for _name, qid, _city in CURATED_VENUES}
        assert CURATED_WITHIN[MOMA] == CURATED_WITHIN[LA_MAMA] == "Q60"
        assert CURATED_WITHIN["Q19675"] == "Q90"
        # in Madrid, which is not in the list
        assert "Q160112" not in CURATED_WITHIN

    def test_feature_venues_are_in(self):
        qids = {qid for _name, qid, _city in CURATED_VENUES}
        assert {MOMA, LA_MAMA, JAVITS} <= qids

    def test_urls_resolve_to_wikidata(self):
        for name, qid in CURATED:
            site = SiteManager.get_site_by_url(
                WikiData.id_to_url(qid), detect_redirection=False
            )
            assert isinstance(site, WikiData), name
            assert site.id_value == qid


def test_place_classes_are_grouped_by_kind():
    """The first place class of an entity decides its kind, and a query
    leaves out the classes before the first one of its kind; both need the
    classes grouped by kind, the larger kind first."""
    order = list(PlaceKind)
    kinds = [kind for kind, _type in WikiData.PLACE_CLASSES.values()]
    assert kinds == sorted(kinds, key=order.index)


def _bindings(*rows: Any) -> dict:
    return {
        "head": {"vars": ["item", "label", "rank"]},
        "results": {"bindings": list(rows)},
    }


def _row(qid: str, label: str | None = None, rank: str | None = None) -> dict:
    row: dict[str, Any] = {
        "item": {"type": "uri", "value": f"http://www.wikidata.org/entity/{qid}"}
    }
    if label is not None:
        row["label"] = {"type": "literal", "value": label, "xml:lang": "en"}
    if rank is not None:
        row["rank"] = {"type": "literal", "value": rank}
    return row


def _excluded(query: str) -> list[str]:
    m = re.search(r"VALUES \?other \{([^}]*)\}", query)
    assert m is not None
    return m[1].split()


def _venue_class(query: str) -> str:
    m = re.search(r"\?item wdt:P31 wd:(Q\d+) ;", query)
    assert m is not None
    return m[1]


def _selected(query: str) -> list[str]:
    m = re.search(r"VALUES \?class \{([^}]*)\}", query)
    assert m is not None
    return m[1].split()


class TestQueries:
    def test_countries(self):
        q = countries_query(10)
        assert f"?item wdt:P31 wd:{WikidataTypes.SOVEREIGN_STATE} ;" in q
        assert "FILTER NOT EXISTS { ?item wdt:P576 [] }" in q
        assert q.endswith("LIMIT 10")
        excluded = _excluded(q)
        # nothing comes before the country classes, so no place class is left out
        assert not set(WikiData.PLACE_CLASSES) & {c[3:] for c in excluded}
        assert f"wd:{WikidataTypes.HUMAN}" in excluded
        assert len(excluded) == len(WikiData.TYPE_TO_MODEL_MAP)

    def test_cities(self):
        q = cities_query(1_000_000, 300)
        assert "FILTER(?population >= 1000000)" in q
        assert _selected(q) == [
            f"wd:{c}"
            for c, (kind, _type) in WikiData.PLACE_CLASSES.items()
            if kind == PlaceKind.CITY
        ]
        excluded = _excluded(q)
        # a city that is also a sovereign state is a country
        assert f"wd:{WikidataTypes.SOVEREIGN_STATE}" in excluded
        assert f"wd:{WikidataTypes.MUSEUM}" not in excluded
        assert "GROUP BY ?item ?label" in q
        assert q.endswith("LIMIT 300")

    def test_venues(self):
        classes = venue_classes()
        assert WikidataTypes.MUSEUM in classes
        assert WikidataTypes.CONVENTION_CENTER in classes
        assert WikidataTypes.CITY not in classes
        assert WikidataTypes.SOVEREIGN_STATE not in classes
        q = venues_query(WikidataTypes.MUSEUM, 40, 500)
        assert q.startswith("SELECT DISTINCT ?item ?label ?rank")
        assert _venue_class(q) == WikidataTypes.MUSEUM
        assert "VALUES ?class" not in q
        assert "wdt:P625 []" in q
        assert "FILTER(?rank >= 40)" in q
        excluded = _excluded(q)
        for class_id in (
            WikidataTypes.CITY,
            WikidataTypes.BIG_CITY,
            WikidataTypes.COUNTRY,
            WikidataTypes.BUSINESS_ENTERPRISE,
        ):
            assert f"wd:{class_id}" in excluded
        assert f"wd:{WikidataTypes.MUSEUM}" not in excluded
        assert q.endswith("LIMIT 500")

    def test_limits_are_capped(self):
        assert countries_query(10_000).endswith(f"LIMIT {HARD_CAPS['countries']}")
        assert cities_query(1, 10_000).endswith(f"LIMIT {HARD_CAPS['cities']}")
        assert venues_query(WikidataTypes.MUSEUM, 0, 10_000).endswith(
            f"LIMIT {HARD_CAPS['venues']}"
        )
        assert countries_query(0).endswith("LIMIT 1")
        assert "?population >= 0)" in cities_query(-5, 1)
        assert "?rank >= 0)" in venues_query(WikidataTypes.MUSEUM, -5, 1)


class TestParse:
    def test_rows(self):
        data = _bindings(
            _row("Q90", "Paris", "2145906"),
            _row("Q60", rank="8804190"),
            _row("Q90", "Paris again"),
            {"item": {"type": "uri", "value": "http://www.wikidata.org/entity/P31"}},
            {"item": {"type": "uri", "value": "https://example.org/entity/Q1"}},
            {"item": {"type": "literal", "value": "Q2"}},
            {"label": {"value": "no item"}},
            "not a row",
            _row("Q64", "  ", "not a number"),
        )
        assert parse_bindings(data, 10) == [
            SeedEntry("Q90", "Paris", 2145906),
            SeedEntry("Q60", "Q60", 8804190),
            SeedEntry("Q64", "Q64", 0),
        ]

    def test_cap(self):
        data = _bindings(*[_row(f"Q{n}") for n in range(1, 20)])
        assert [e.qid for e in parse_bindings(data, 3)] == ["Q1", "Q2", "Q3"]

    @pytest.mark.parametrize(
        "data", [None, [], {}, {"results": {}}, {"results": {"bindings": "x"}}]
    )
    def test_bad_answer(self, data):
        with pytest.raises(SparqlError):
            parse_bindings(data, 10)


class TestRunQuery:
    def _patch(
        self, monkeypatch, response: httpx.Response | Exception
    ) -> list[httpx.Request]:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr(seed_places, "_transport", httpx.MockTransport(handler))
        return requests

    def test_ok(self, monkeypatch):
        requests = self._patch(
            monkeypatch, httpx.Response(200, json=_bindings(_row("Q142", "France")))
        )
        assert run_query("SELECT 1", 5) == [SeedEntry("Q142", "France", 0)]
        [request] = requests
        assert str(request.url) == "https://query.wikidata.org/sparql?query=SELECT+1"
        assert request.headers["User-Agent"] == settings.NEODB_USER_AGENT
        assert request.headers["Accept"] == "application/sparql-results+json"
        assert request.extensions["timeout"]["read"] == 60

    def test_slow_answer_is_cut(self, monkeypatch):
        clock = [0.0]

        def chunks() -> Iterator[bytes]:
            for _ in range(5):
                clock[0] += 20
                yield b" "

        monkeypatch.setattr(seed_places, "_now", lambda: clock[0])
        self._patch(monkeypatch, httpx.Response(200, content=chunks()))
        with pytest.raises(SparqlError, match="no answer within 60 seconds") as e:
            run_query("SELECT 1", 5)
        assert e.value.timed_out
        assert clock[0] == 80

    def test_large_answer_is_refused(self, monkeypatch):
        monkeypatch.setattr(seed_places, "SPARQL_MAX_BYTES", 10)
        self._patch(monkeypatch, httpx.Response(200, json=_bindings(_row("Q1"))))
        with pytest.raises(SparqlError, match="too large"):
            run_query("SELECT 1", 5)

    @pytest.mark.parametrize(
        "response,message,timed_out,refused,retry_after",
        [
            (httpx.ReadTimeout("slow"), "no answer within 60 seconds", 1, 0, None),
            (
                httpx.ConnectError("down"),
                "the request failed: ConnectError",
                0,
                0,
                None,
            ),
            (httpx.Response(500, text="oops"), "HTTP 500", 0, 0, None),
            (
                httpx.Response(
                    500, text="java.util.concurrent.TimeoutException at ..."
                ),
                "ran out of time on the server",
                1,
                0,
                None,
            ),
            # an answer cut off by the deadline of the server
            (
                httpx.Response(200, text='{"results": {"bindings": [ TimeoutException'),
                "ran out of time on the server",
                1,
                0,
                None,
            ),
            (
                httpx.Response(429, headers={"Retry-After": "30"}),
                r"too many requests \(HTTP 429\), try again in 30 seconds",
                0,
                1,
                30,
            ),
            (
                httpx.Response(403, text="banned"),
                r"refused the request \(HTTP 403\)$",
                0,
                1,
                None,
            ),
            (
                httpx.Response(
                    503, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}
                ),
                r"the service is unavailable \(HTTP 503\)$",
                0,
                1,
                None,
            ),
            (httpx.Response(502, text="Bad Gateway"), "HTTP 502", 0, 0, None),
            (httpx.Response(200, text="<html>"), "not JSON", 0, 0, None),
            (httpx.Response(200, json={"boolean": True}), "no results", 0, 0, None),
        ],
    )
    def test_failure(
        self, monkeypatch, response, message, timed_out, refused, retry_after
    ):
        self._patch(monkeypatch, response)
        with pytest.raises(SparqlError, match=message) as e:
            run_query("SELECT 1", 5)
        assert e.value.timed_out == bool(timed_out)
        assert e.value.refused == bool(refused)
        assert e.value.retry_after == retry_after


def _png() -> bytes:
    out = BytesIO()
    Image.new("RGB", (2, 2), "red").save(out, "PNG")
    return out.getvalue()


class TestDownloadPicture:
    URL = "https://commons.wikimedia.org/wiki/Special:FilePath/X.png?width=1000"

    def _patch(self, monkeypatch, outcome: Any) -> list[dict[str, str]]:
        headers: list[dict[str, str]] = []

        def download(self):
            headers.append(dict(self.headers))
            if isinstance(outcome, int):
                self.response_type = outcome
                raise DownloadError(self)
            self.extention = "png"
            return SimpleNamespace(content=outcome)

        monkeypatch.setattr(seed_places._PictureDownloader, "download", download)
        # no name is looked up
        monkeypatch.setattr(seed_places, "is_valid_url", lambda url: True)
        return headers

    def test_ok(self, monkeypatch):
        headers = self._patch(monkeypatch, b"bytes")
        assert download_picture(self.URL) == (b"bytes", "png")
        # only these: no browser headers, no Referer
        assert headers == [_bulk_headers(PICTURE_ACCEPT)]

    def test_refusal_raises(self, monkeypatch):
        headers = self._patch(monkeypatch, RESPONSE_QUOTA_EXCEEDED)
        with pytest.raises(DownloadError):
            download_picture(self.URL)
        assert len(headers) == 1

    @pytest.mark.parametrize("code", [RESPONSE_INVALID_CONTENT, RESPONSE_NETWORK_ERROR])
    def test_other_failure_is_none(self, monkeypatch, code):
        headers = self._patch(monkeypatch, code)
        assert download_picture(self.URL) is None
        assert len(headers) == 1

    @pytest.mark.parametrize("status", [403, 429, 503])
    def test_refusals_are_told_apart(self, status):
        response = requests.Response()
        response.status_code = status
        # an error response is falsy, which the image downloader tests
        assert not response
        downloader = seed_places._PictureDownloader(self.URL)
        assert downloader.validate_response(response) == RESPONSE_QUOTA_EXCEEDED

    @pytest.mark.parametrize("status", [404, 500])
    def test_other_statuses_are_no_refusal(self, status):
        response = requests.Response()
        response.status_code = status
        downloader = seed_places._PictureDownloader(self.URL)
        assert downloader.validate_response(response) != RESPONSE_QUOTA_EXCEEDED

    def test_private_address_is_not_asked(self, monkeypatch):
        asked: list[str] = []
        monkeypatch.setattr(
            seed_places._PictureDownloader,
            "download",
            lambda self: asked.append(self.url),
        )
        # the real check, which needs no name lookup for an address
        assert download_picture("http://127.0.0.1/x.png") is None
        assert asked == []


@pytest.fixture
def mock_mode() -> Iterator[None]:
    set_mock_mode(True)
    try:
        yield
    finally:
        set_mock_mode(False)


@pytest.fixture
def requests_made(monkeypatch, mock_mode) -> list[tuple[str, dict]]:
    """Each request the downloaders send, with its headers; in mock mode, so
    none leaves the test."""
    made: list[tuple[str, dict]] = []
    original = BasicDownloader._download

    def record(self, url):
        made.append((url, dict(self.headers)))
        return original(self, url)

    monkeypatch.setattr(BasicDownloader, "_download", record)
    return made


@pytest.fixture
def no_sleep(monkeypatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(seed_places, "_sleep", sleeps.append)
    return sleeps


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(seed_places, "_now", lambda: now[0])
    return now


@pytest.fixture
def curated(monkeypatch):
    def set_list(*entries: tuple[str, str], within: dict | None = None) -> None:
        monkeypatch.setattr(seed_places, "CURATED", list(entries))
        monkeypatch.setattr(seed_places, "CURATED_WITHIN", within or {})

    return set_list


@pytest.fixture
def no_query(monkeypatch) -> None:
    def refuse(query: str, cap: int) -> list[SeedEntry]:
        raise AssertionError("a query was sent")

    monkeypatch.setattr(seed_places, "run_query", refuse)


def _answer(monkeypatch, *answers: list[SeedEntry] | Exception) -> list[str]:
    """Answer the queries in turn; the queries sent."""
    queries: list[str] = []
    pending = list(answers)

    def fake_query(query: str, cap: int) -> list[SeedEntry]:
        queries.append(query)
        answer = pending.pop(0) if len(pending) > 1 else pending[0]
        if isinstance(answer, Exception):
            raise answer
        return answer[:cap]

    monkeypatch.setattr(seed_places, "run_query", fake_query)
    return queries


def _run(*args: str) -> str:
    out = StringIO()
    call_command("seed_places", *args, stdout=out)
    return out.getvalue()


def _place_with_qid(
    qid: str,
    title: str,
    metadata: dict | None = None,
    kind: str = PlaceKind.VENUE,
) -> Place:
    place = Place.objects.create(
        localized_title=[{"lang": "en", "text": title}], kind=kind
    )
    ExternalResource.objects.create(
        item=place,
        id_type=IdType.WikiData,
        id_value=qid,
        url=WikiData.id_to_url(qid),
        metadata=metadata or {},
    )
    return place


def _crawl_jobs(queue: Any) -> list[tuple]:
    return [
        args
        for func, args, _kwargs in queue.jobs
        if func == SiteManager.fetch_related_resources_task
    ]


ENTITY_URL = "https://www.wikidata.org/w/rest.php/wikibase/v1/entities/items/"


def _entity_requests(made: list[tuple[str, dict]]) -> list[str]:
    return [
        url.removeprefix(ENTITY_URL) for url, _h in made if url.startswith(ENTITY_URL)
    ]


def _picture_requests(made: list[tuple[str, dict]]) -> list[str]:
    return [url for url, _h in made if "Special:FilePath" in url]


def _failing(monkeypatch, *qids: str, code: int = RESPONSE_NETWORK_ERROR) -> list[str]:
    """Make the entity requests of ``qids`` fail; the entities asked for."""
    asked: list[str] = []
    fetch = WikiData._fetch_entity_by_id

    def flaky(self, entity_id):
        asked.append(entity_id)
        if entity_id in qids:
            downloader = BasicDownloader("https://www.wikidata.org/x")
            downloader.response_type = code
            raise DownloadError(downloader)
        return fetch(self, entity_id)

    monkeypatch.setattr(WikiData, "_fetch_entity_by_id", flaky)
    return asked


@pytest.mark.django_db(databases="__all__")
class TestSeedCommand:
    def test_dry_run_fetches_nothing(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        curated(("Louvre", "Q19675"), ("Le Grand Rex", "Q1809902"))
        _place_with_qid("Q19675", "Louvre")
        out = _run("--dry-run")
        assert requests_made == []
        assert "would fetch Q1809902 Le Grand Rex" in out
        assert "Q19675" not in out.split("Summary")[0]
        assert "curated: 1 would fetch, 1 already present, 0 failed" in out
        assert not ExternalResource.objects.filter(id_value="Q1809902").exists()
        assert _crawl_jobs(fake_queue) == []

    def test_dry_run_of_a_query_tier_fetches_no_entity(
        self, monkeypatch, fake_queue, requests_made, no_sleep
    ):
        queries = _answer(monkeypatch, [SeedEntry("Q142", "France", 300)])
        out = _run("--tier", "countries", "--dry-run")
        assert len(queries) == 1
        assert requests_made == []
        assert "would fetch Q142 France" in out
        assert not ExternalResource.objects.exists()

    def test_an_entity_of_two_tiers_counts_once(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated
    ):
        _answer(monkeypatch, [SeedEntry("Q1490", "Tokyo", 1), SeedEntry("Q2", "B", 1)])
        curated(("Tokyo", "Q1490"))
        out = _run("--tier", "cities", "--tier", "curated", "--dry-run")
        assert out.count("would fetch Q1490") == 1
        assert "cities: 2 would fetch, 0 already present, 0 failed" in out
        assert (
            "curated: 0 would fetch, 0 already present, 0 failed, 1 in an earlier tier"
        ) in out

    def test_a_failed_entity_is_not_asked_again_in_a_later_tier(
        self, monkeypatch, fake_queue, requests_made, no_sleep, clock, curated
    ):
        asked = _failing(monkeypatch, "Q1")
        curated(("Broken", "Q1"))
        _answer(monkeypatch, [SeedEntry("Q1", "Broken", 50)])
        out = _run("--tier", "curated", "--tier", "venues")
        assert asked == ["Q1"]
        assert (
            "venues: 0 fetched, 0 already present, 0 failed, 1 in an earlier tier"
            in out
        )

    def test_complete_place_gets_no_request(
        self, fake_queue, requests_made, no_sleep, no_query, curated
    ):
        curated(("Louvre", "Q19675"), ("Libreria Acqua Alta", "Q139964350"))
        # one with its cover, one that Wikidata has no picture of
        louvre = _place_with_qid(
            "Q19675", "Louvre", {"cover_image_url": "https://example.org/l.jpg"}
        )
        louvre.cover = "item/louvre.jpg"
        louvre.save()
        _place_with_qid("Q139964350", "Libreria Acqua Alta")
        out = _run()
        assert "curated: 0 fetched, 2 already present, 0 failed" in out
        assert requests_made == []
        assert no_sleep == []

    def test_fetch_and_run_again(self, fake_queue, requests_made, no_sleep, curated):
        curated(("Le Grand Rex", "Q1809902"))
        out = _run()
        assert "curated: 1 fetched, 0 already present, 0 failed" in out
        resource = ExternalResource.objects.get(
            id_type=IdType.WikiData, id_value="Q1809902"
        )
        place = resource.item
        assert isinstance(place, Place)
        assert place.kind == PlaceKind.VENUE
        assert place.place_type == "cinema"
        assert place.has_coordinates
        # every request names the site
        assert _entity_requests(requests_made) == ["Q1809902"]
        assert len(_picture_requests(requests_made)) == 1
        for url, headers in requests_made:
            accept = PICTURE_ACCEPT if "Special:FilePath" in url else ENTITY_ACCEPT
            assert headers == _bulk_headers(accept), url
        # the place keeps where it is, for a later run to link it
        assert resource.metadata[LOCATED_IN] == ["Q209549", "Q142"]
        # the OpenStreetMap element of the place is fetched on the crawl queue
        assert _crawl_jobs(fake_queue) == [(resource.pk,)]
        requests_made.clear()
        out = _run()
        assert "curated: 0 fetched, 1 already present, 0 failed" in out
        assert _entity_requests(requests_made) == []
        assert Place.objects.count() == 1

    def test_no_member_is_named_as_editor(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        user = User.register(email="seeder@example.com", username="seeder")
        curated(("Le Grand Rex", "Q1809902"))
        with set_actor(user):
            _run()
        place = ExternalResource.objects.get(id_value="Q1809902").item
        assert place is not None
        entries = LogEntry.objects.get_for_object(place)
        assert entries.exists()
        assert not entries.exclude(actor=None).exists()

    def test_cover_is_added_by_a_later_run(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated
    ):
        curated(("Le Grand Rex", "Q1809902"))
        # the picture is not among the local responses, so it fails
        out = _run()
        assert (
            "curated: 1 fetched, 0 already present, 0 failed, 1 without a cover" in out
        )
        assert (
            "curated: Q1809902 Le Grand Rex: the picture could not be downloaded"
        ) in out
        place = ExternalResource.objects.get(id_value="Q1809902").item
        assert place is not None and not place.has_cover()
        pictures: list[str] = []

        def picture(url: str) -> tuple[bytes, str]:
            pictures.append(url)
            return _png(), "png"

        monkeypatch.setattr(seed_places, "download_picture", picture)
        requests_made.clear()
        out = _run()
        assert "curated: 0 fetched, 1 already present, 0 failed, 1 covers added" in out
        assert len(pictures) == 1
        assert _entity_requests(requests_made) == []
        place.refresh_from_db()
        assert place.has_cover()
        out = _run()
        assert "curated: 0 fetched, 1 already present, 0 failed\n" in out
        assert len(pictures) == 1

    def test_failure_does_not_stop_the_run(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated
    ):
        _failing(monkeypatch, "Q1")
        curated(
            ("Broken", "Q1"),
            ("Douglas Adams", "Q42"),
            ("Le Grand Rex", "Q1809902"),
        )
        out = _run()
        assert "curated: 1 fetched, 0 already present, 2 failed" in out
        assert "Q1 Broken: download failed" in out
        assert "Q42 Douglas Adams: not a place but People" in out
        # nothing is saved for an entity that is not a place
        assert not ExternalResource.objects.filter(id_value="Q42").exists()
        assert Place.objects.count() == 1

    def test_failures_in_a_row_stop_the_run(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated
    ):
        qids = [f"Q{n}" for n in range(1, 13)]
        asked = _failing(monkeypatch, *qids)
        curated(*[(f"Broken {q}", q) for q in qids])
        out = _run()
        assert asked == qids[:10]
        assert "10 places in a row failed; stopped" in out
        assert "curated: 0 fetched, 0 already present, 10 failed" in out
        assert "Failed for 10:" in out
        assert "Run the command again later" in out

    def test_a_success_resets_the_failures_in_a_row(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated
    ):
        monkeypatch.setattr(seed_places, "MAX_FAILURES_IN_A_ROW", 2)
        _failing(monkeypatch, "Q1", "Q2", "Q3")
        curated(("A", "Q1"), ("Rex", "Q1809902"), ("B", "Q2"), ("C", "Q3"))
        out = _run()
        assert "curated: 1 fetched, 0 already present, 3 failed" in out
        assert "2 places in a row failed; stopped" in out

    def test_paced(self, fake_queue, requests_made, no_sleep, clock, curated):
        curated(("Le Grand Rex", "Q1809902"), ("Louvre", "Q19675"))
        _run()
        # entity, picture, entity, picture: each waits out the second since
        # the previous one began
        assert len(requests_made) == 4
        assert no_sleep == [1.0, 1.0, 1.0]

    def test_entity_with_no_place_class_takes_one_request(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated
    ):
        asked: list[str] = []

        def fake(self, entity_id):
            asked.append(entity_id)
            return {
                "id": entity_id,
                "type": "item",
                "labels": {"en": "Something"},
                "descriptions": {},
                "statements": {
                    "P31": [
                        {"rank": "normal", "value": {"type": "value", "content": "Q9"}}
                    ]
                },
            }

        monkeypatch.setattr(WikiData, "_fetch_entity_by_id", fake)
        curated(("Something", "Q5000"))
        out = _run()
        # the class Q9 is not fetched to walk up from it
        assert asked == ["Q5000"]
        assert "Q5000 Something: not a place: no direct class" in out
        assert not ExternalResource.objects.filter(id_value="Q5000").exists()

    def test_picture_refusal_slows_down(
        self, monkeypatch, fake_queue, requests_made, no_sleep, clock, curated
    ):
        refusals = [403]

        def picture(url: str) -> tuple[bytes, str] | None:
            if refusals:
                downloader = BasicDownloader(url)
                downloader.response_type = RESPONSE_QUOTA_EXCEEDED
                refusals.pop()
                raise DownloadError(downloader)
            return _png(), "png"

        monkeypatch.setattr(seed_places, "download_picture", picture)
        curated(("Le Grand Rex", "Q1809902"))
        out = _run()
        assert "Wikimedia refused a request; waiting 60s" in out
        assert seed_places.RATE_LIMITED_WAIT in no_sleep
        assert "curated: 1 fetched, 0 already present, 0 failed" in out
        place = ExternalResource.objects.get(id_value="Q1809902").item
        assert place is not None and place.has_cover()

    def test_pictures_stop_after_failures_in_a_row(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated
    ):
        monkeypatch.setattr(seed_places, "MAX_PICTURE_FAILURES_IN_A_ROW", 1)
        curated(("Le Grand Rex", "Q1809902"), ("Louvre", "Q19675"))
        # the picture of Le Grand Rex is not among the local responses
        out = _run()
        assert "curated: 2 fetched, 0 already present, 0 failed" in out
        assert "1 pictures in a row failed; no more pictures in this run" in out
        # the Louvre is fetched, but its picture is not asked
        assert len(_picture_requests(requests_made)) == 1
        assert "Q19675 Louvre: pictures were skipped in this run" in out
        assert "Pictures were skipped after 1 failed in a row" in out

    def test_cover_repair_saves_only_the_cover(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated
    ):
        place = _place_with_qid(
            "Q19675", "Louvre", {"cover_image_url": "https://example.org/l.png"}
        )

        def picture(url: str) -> tuple[bytes, str]:
            # an editor saves the place while the picture downloads
            row = Place.objects.get(pk=place.pk)
            row.localized_title = [{"lang": "en", "text": "Louvre (edited)"}]
            row.save()
            return _png(), "png"

        monkeypatch.setattr(seed_places, "download_picture", picture)
        curated(("Louvre", "Q19675"))
        out = _run()
        assert "1 covers added" in out
        # a fresh copy: the title is cached on an instance
        fresh = Place.objects.get(pk=place.pk)
        assert fresh.has_cover()
        assert fresh.display_title == "Louvre (edited)"

    @pytest.mark.parametrize("state", ["deleted", "merged"])
    def test_cover_repair_skips_a_gone_place(
        self, monkeypatch, fake_queue, requests_made, no_sleep, curated, state
    ):
        place = _place_with_qid(
            "Q19675", "Louvre", {"cover_image_url": "https://example.org/l.png"}
        )
        if state == "deleted":
            place.is_deleted = True
        else:
            place.merged_to_item = Place.objects.create(
                localized_title=[{"lang": "en", "text": "Other"}]
            )
        place.save()
        pictures: list[str] = []
        monkeypatch.setattr(
            seed_places, "download_picture", lambda url: pictures.append(url)
        )
        curated(("Louvre", "Q19675"))
        out = _run()
        assert pictures == []
        assert "covers added" not in out
        place.refresh_from_db()
        assert not place.has_cover()

    def test_rate_limited_twice_stops(
        self, monkeypatch, fake_queue, requests_made, no_sleep, no_query, curated
    ):
        asked = _failing(monkeypatch, "Q1", "Q2", code=RESPONSE_QUOTA_EXCEEDED)
        curated(("A", "Q1"), ("B", "Q2"))
        out = _run("--tier", "curated", "--tier", "venues")
        assert asked == ["Q1", "Q1"]
        assert seed_places.RATE_LIMITED_WAIT in no_sleep
        assert "Wikimedia refused requests twice; stopped" in out
        assert "Run the command again later" in out
        # the run stops before the next tier sends its query
        assert "venues:" not in out

    def test_rate_limited_once_slows_down(
        self, monkeypatch, fake_queue, requests_made, no_sleep, clock, curated
    ):
        fetch = WikiData._fetch_entity_by_id
        refused: list[str] = []

        def once(self, entity_id):
            if not refused:
                refused.append(entity_id)
                downloader = BasicDownloader("https://www.wikidata.org/x")
                downloader.response_type = RESPONSE_QUOTA_EXCEEDED
                raise DownloadError(downloader)
            return fetch(self, entity_id)

        monkeypatch.setattr(WikiData, "_fetch_entity_by_id", once)
        curated(("Le Grand Rex", "Q1809902"), ("Louvre", "Q19675"))
        out = _run()
        assert "curated: 2 fetched, 0 already present, 0 failed" in out
        # a minute's wait, then one request in two seconds
        assert no_sleep == [seed_places.RATE_LIMITED_WAIT, 1.0, 2.0, 2.0, 2.0]

    def test_resource_left_without_an_item_takes_the_fresh_content(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        ExternalResource.objects.create(
            id_type=IdType.WikiData,
            id_value="Q1809902",
            url=WikiData.id_to_url("Q1809902"),
            metadata={"title": "Old", "preferred_model": "People"},
            scraped_time=timezone.now(),
        )
        curated(("Le Grand Rex", "Q1809902"))
        out = _run()
        assert "curated: 1 fetched, 0 already present, 0 failed" in out
        place = ExternalResource.objects.get(id_value="Q1809902").item
        assert isinstance(place, Place)

    def test_query_failure_is_reported(self, monkeypatch, fake_queue, no_sleep, clock):
        _answer(monkeypatch, SparqlError("no answer within 60 seconds", True))
        out = _run("--tier", "cities", "--tier", "countries")
        assert (
            "countries: 0 fetched, 0 already present, 0 failed; "
            "query failed: no answer within 60 seconds"
        ) in out
        assert "cities: 0 fetched" in out

    def test_no_query_after_a_refusal(
        self, monkeypatch, fake_queue, no_sleep, clock, curated
    ):
        queries = _answer(
            monkeypatch,
            SparqlError(
                "too many requests (HTTP 429), try again in 1000 seconds",
                refused=True,
                retry_after=1000,
            ),
        )
        curated(("A", "Q1"))
        out = _run(
            "--tier",
            "countries",
            "--tier",
            "cities",
            "--tier",
            "curated",
            "--tier",
            "venues",
            "--dry-run",
        )
        # too long a pause to wait out
        assert len(queries) == 1
        assert seed_places.MAX_QUERY_RETRY_AFTER < 1000
        assert no_sleep == []
        assert (
            "countries: 0 would fetch, 0 already present, 0 failed; "
            "query failed: too many requests"
        ) in out
        for tier in ("cities", "venues"):
            assert (
                f"{tier}: 0 would fetch, 0 already present, 0 failed; no query sent"
            ) in out
        # the curated list needs no query
        assert "curated: 1 would fetch" in out
        assert "The Query Service refused a query" in out
        assert "run the command again" in out

    def test_a_short_refusal_is_waited_out_once(
        self, monkeypatch, fake_queue, no_sleep, clock
    ):
        refusal = SparqlError("too many requests", refused=True, retry_after=30)
        queries = _answer(monkeypatch, refusal, [SeedEntry("Q142", "France", 1)])
        out = _run("--tier", "countries", "--dry-run")
        assert len(queries) == 2
        assert 30 in no_sleep
        assert "would fetch Q142 France" in out
        queries = _answer(monkeypatch, refusal)
        no_sleep.clear()
        out = _run("--tier", "countries", "--tier", "cities", "--dry-run")
        # asked again once only, and the next tier sends nothing
        assert len(queries) == 2
        assert (
            "cities: 0 would fetch, 0 already present, 0 failed; no query sent" in out
        )

    def test_limits(self, monkeypatch, fake_queue, no_sleep, clock, curated):
        caps: list[int] = []

        def fake_query(query: str, cap: int) -> list[SeedEntry]:
            caps.append(cap)
            return []

        monkeypatch.setattr(seed_places, "run_query", fake_query)
        _run("--tier", "countries", "--tier", "cities", "--dry-run")
        assert caps == [250, 300]
        # the second query waits a minute after the first ended
        assert no_sleep == [seed_places.QUERY_INTERVAL]
        caps.clear()
        _run("--tier", "cities", "--limit", "100000", "--dry-run")
        assert caps == [2000]
        caps.clear()
        _run("--tier", "venues", "--limit", "7", "--dry-run")
        assert caps == [7] * len(venue_classes())
        curated(("A", "Q1"), ("B", "Q2"), ("C", "Q3"))
        out = _run("--limit", "2", "--dry-run")
        assert "curated: 2 would fetch" in out

    def test_query_waits_a_minute_after_the_previous_one_ended(
        self, monkeypatch, fake_queue, no_sleep, clock
    ):
        def slow_query(query: str, cap: int) -> list[SeedEntry]:
            clock[0] += 60
            return []

        monkeypatch.setattr(seed_places, "run_query", slow_query)
        _run("--tier", "countries", "--tier", "cities", "--dry-run")
        assert no_sleep == [seed_places.QUERY_INTERVAL]

    def test_venues_one_query_a_class(self, monkeypatch, fake_queue, no_sleep, clock):
        answers = {
            WikidataTypes.MUSEUM: [SeedEntry("Q1", "a", 50), SeedEntry("Q2", "b", 45)],
            WikidataTypes.ART_MUSEUM: [
                SeedEntry("Q2", "b", 45),
                SeedEntry("Q3", "c", 90),
            ],
        }
        queries: list[str] = []

        def fake_query(query: str, cap: int) -> list[SeedEntry]:
            class_id = _venue_class(query)
            queries.append(class_id)
            if class_id == WikidataTypes.LIBRARY:
                raise SparqlError("HTTP 502")
            return answers.get(class_id, [])

        monkeypatch.setattr(seed_places, "run_query", fake_query)
        out = _run("--tier", "venues", "--limit", "2", "--dry-run")
        assert queries == venue_classes()
        # merged, each once, the most linked first
        listed = re.findall(r"would fetch (Q\d+)", out)
        assert listed == ["Q3", "Q1"]
        # a minute between two queries
        assert no_sleep == [seed_places.QUERY_INTERVAL] * (len(venue_classes()) - 1)
        # a class whose query fails is left out, and asked again next run
        assert f"query of class {WikidataTypes.LIBRARY} failed: HTTP 502" in out
        assert (
            f"venues: 2 would fetch, 0 already present, 0 failed; "
            f"query failed for class {WikidataTypes.LIBRARY}"
        ) in out

    def test_venues_stop_when_refused(self, monkeypatch, fake_queue, no_sleep, clock):
        queries = _answer(
            monkeypatch,
            [SeedEntry("Q1", "a", 50)],
            SparqlError("the service refused the request (HTTP 403)", refused=True),
        )
        out = _run("--tier", "venues", "--dry-run")
        # no class is asked after the refusal
        assert len(queries) == 2
        assert "query failed: the service refused the request (HTTP 403)" in out
        assert "would fetch Q" not in out

    def test_bad_options(self):
        with pytest.raises(CommandError):
            _run("--limit", "0")
        with pytest.raises(CommandError):
            _run("--city-population", "-1")


REX = "Q1809902"
# Le Grand Rex in the local response: P131 2nd arrondissement, P17 France
SECOND_ARRONDISSEMENT = "Q209549"
FRANCE = "Q142"
PARIS = "Q90"


def _within(qid: str) -> Place | None:
    place = ExternalResource.objects.get(id_type=IdType.WikiData, id_value=qid).item
    assert isinstance(place, Place)
    place.refresh_from_db()
    return place.within


@pytest.mark.django_db(databases="__all__")
class TestWithin:
    """A place is put in the first place it names that the catalog has."""

    def test_curated_city_first(self, fake_queue, requests_made, no_sleep, curated):
        paris = _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        _place_with_qid(SECOND_ARRONDISSEMENT, "2e", kind=PlaceKind.DISTRICT)
        curated(("Le Grand Rex", REX), within={REX: PARIS})
        out = _run()
        assert _within(REX) == paris
        assert "Le Grand Rex is now in Paris" in out
        assert "1 put in the place they are in" in out
        # nothing is fetched to link
        assert _entity_requests(requests_made) == [REX]

    def test_located_in_before_country(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        district = _place_with_qid(SECOND_ARRONDISSEMENT, "2e", kind=PlaceKind.DISTRICT)
        curated(("Le Grand Rex", REX))
        _run()
        assert _within(REX) == district

    def test_country_last(self, fake_queue, requests_made, no_sleep, curated):
        france = _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        curated(("Le Grand Rex", REX), within={REX: PARIS})
        _run()
        assert _within(REX) == france
        assert _entity_requests(requests_made) == [REX]

    def test_no_candidate_in_the_catalog(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        curated(("Le Grand Rex", REX), within={REX: PARIS})
        out = _run()
        assert _within(REX) is None
        assert "put in the place" not in out
        assert _entity_requests(requests_made) == [REX]

    def test_a_place_of_a_kind_not_broader_is_skipped(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        france = _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        # a venue cannot hold a venue
        _place_with_qid(SECOND_ARRONDISSEMENT, "odd venue")
        curated(("Le Grand Rex", REX))
        _run()
        assert _within(REX) == france

    def test_present_place_gets_its_curated_city_without_a_request(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        paris = _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        louvre = _place_with_qid("Q19675", "Louvre")
        _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        rex = _place_with_qid(REX, "Le Grand Rex")
        curated(
            ("Paris", PARIS),
            ("Louvre", "Q19675"),
            ("Le Grand Rex", REX),
            within={"Q19675": PARIS},
        )
        out = _run()
        assert requests_made == []
        louvre.refresh_from_db()
        assert louvre.within == paris
        # its stored metadata holds no claims, and the list names no city
        rex.refresh_from_db()
        assert rex.within is None
        paris.refresh_from_db()
        assert paris.within is None
        assert "curated: 0 fetched, 3 already present, 0 failed, 1 put in" in out

    def test_a_later_run_links_with_the_kept_claims(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        curated(("Le Grand Rex", REX))
        _run()
        assert _within(REX) is None
        france = _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        requests_made.clear()
        out = _run()
        # the picture is asked again, the entity is not
        assert _entity_requests(requests_made) == []
        assert _within(REX) == france
        assert "curated: 0 fetched, 1 already present, 0 failed, 1 put in" in out

    def test_order_of_runs_does_not_matter(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        france = _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        curated(("Le Grand Rex", REX), within={REX: PARIS})
        _run()
        # Paris was not in the catalog yet
        assert _within(REX) == france
        paris = _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        paris.within = france
        paris.save()
        requests_made.clear()
        out = _run()
        assert _entity_requests(requests_made) == []
        assert _within(REX) == paris
        assert "Le Grand Rex is now in Paris" in out

    def test_a_candidate_not_inside_the_current_one_changes_nothing(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        france = _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        curated(("Le Grand Rex", REX), within={REX: PARIS})
        _run()
        # a Paris that is in no country
        _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        _run()
        assert _within(REX) == france

    def test_within_an_editor_set_is_kept(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        france = _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        curated(("Le Grand Rex", REX), within={REX: PARIS})
        _run()
        rex = ExternalResource.objects.get(id_value=REX).item
        assert isinstance(rex, Place)
        # an editor puts it in a place that is no candidate
        district = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Grands Boulevards"}],
            kind=PlaceKind.DISTRICT,
        )
        district.within = france
        district.save()
        rex.within = district
        rex.save()
        paris = _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        paris.within = france
        paris.save()
        _run()
        assert _within(REX) == district

    def test_dry_run_links_nothing(self, fake_queue, requests_made, no_sleep, curated):
        _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        louvre = _place_with_qid("Q19675", "Louvre")
        curated(("Louvre", "Q19675"), within={"Q19675": PARIS})
        _run("--dry-run")
        louvre.refresh_from_db()
        assert louvre.within is None

    def test_within_set_already_is_kept(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        paris = _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        elsewhere = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Elsewhere"}], kind="city"
        )
        louvre = _place_with_qid("Q19675", "Louvre")
        louvre.within = elsewhere
        louvre.save()
        # the place of Le Grand Rex from OpenStreetMap, put in a city by hand
        site = SiteManager.get_site_by_url(
            "https://www.openstreetmap.org/node/690982176"
        )
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        rex = resource.item
        assert isinstance(rex, Place)
        rex.within = elsewhere
        rex.save()
        curated(
            ("Louvre", "Q19675"),
            ("Le Grand Rex", REX),
            within={"Q19675": PARIS, REX: PARIS},
        )
        out = _run()
        assert "curated: 1 fetched, 1 already present" in out
        louvre.refresh_from_db()
        rex.refresh_from_db()
        assert louvre.within == elsewhere
        assert rex.within == elsewhere
        assert paris.contained_places_qs().count() == 0


@pytest.mark.django_db(databases="__all__")
class TestPutWithin:
    def test_a_within_set_since_is_seen(self):
        # the caller's copy is older than the row
        paris = _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        venue = _place_with_qid("Q19675", "Louvre")
        elsewhere = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Elsewhere"}], kind="city"
        )
        Place.objects.filter(pk=venue.pk).update(within=elsewhere)
        assert venue.within_id is None
        assert put_within(venue, [PARIS]) is None
        venue.refresh_from_db()
        assert venue.within == elsewhere
        assert paris.contained_places_qs().count() == 0

    def test_never_in_itself(self):
        france = _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        assert put_within(france, [FRANCE]) is None
        france.refresh_from_db()
        assert france.within is None

    def test_never_a_cycle(self):
        # a city put by hand inside a venue that is to go in that city
        venue = _place_with_qid("Q19675", "Louvre")
        city = _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        city.within = venue
        city.save()
        france = _place_with_qid(FRANCE, "France", kind=PlaceKind.COUNTRY)
        assert put_within(venue, [PARIS, FRANCE]) == france
        venue.refresh_from_db()
        assert venue.within == france

    def test_follows_a_merge(self):
        paris = _place_with_qid(PARIS, "Paris", kind=PlaceKind.CITY)
        old = _place_with_qid("Q999999", "Paris again", kind=PlaceKind.CITY)
        old.merged_to_item = paris
        old.save()
        venue = Place.objects.create(localized_title=[{"lang": "en", "text": "V"}])
        assert put_within(venue, ["Q999999"]) == paris

    def test_openstreetmap_place_with_the_qid(self, mock_mode):
        site = SiteManager.get_site_by_url(
            "https://www.openstreetmap.org/node/690982176"
        )
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        area = resource.item
        assert isinstance(area, Place)
        # it holds the QID only as a lookup id; made an area to take a venue
        assert not ExternalResource.objects.filter(id_type=IdType.WikiData).exists()
        area.kind = PlaceKind.DISTRICT
        area.save()
        venue = Place.objects.create(localized_title=[{"lang": "en", "text": "V"}])
        assert put_within(venue, [REX]) == area
        area.kind = PlaceKind.VENUE
        area.save()
        other = Place.objects.create(localized_title=[{"lang": "en", "text": "W"}])
        # a venue is not taken as the place a venue is in
        assert put_within(other, [REX]) is None


@pytest.mark.django_db(databases="__all__")
class TestNoDuplicateWithOpenStreetMap:
    """A place of OpenStreetMap and one of Wikidata with its QID are one."""

    def test_wikidata_after_openstreetmap(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        site = SiteManager.get_site_by_url(
            "https://www.openstreetmap.org/node/690982176"
        )
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        osm_place = resource.item
        assert isinstance(osm_place, Place)
        curated(("Le Grand Rex", "Q1809902"))
        out = _run()
        assert "curated: 1 fetched" in out
        wikidata = ExternalResource.objects.get(
            id_type=IdType.WikiData, id_value="Q1809902"
        )
        assert wikidata.item_id == osm_place.pk
        assert Place.objects.count() == 1

    def test_openstreetmap_by_the_crawl_job(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        curated(("Louvre", "Q19675"))
        _run()
        place = ExternalResource.objects.get(
            id_type=IdType.WikiData, id_value="Q19675"
        ).item
        assert isinstance(place, Place)
        [args] = _crawl_jobs(fake_queue)
        SiteManager.fetch_related_resources_task(*args)
        osm = ExternalResource.objects.get(
            id_type=IdType.OpenStreetMap, id_value="relation/7515426"
        )
        assert osm.item_id == place.pk
        assert Place.objects.count() == 1

    def test_openstreetmap_picked_before_the_crawl_job(
        self, fake_queue, requests_made, no_sleep, curated
    ):
        curated(("Louvre", "Q19675"))
        _run()
        place = ExternalResource.objects.get(
            id_type=IdType.WikiData, id_value="Q19675"
        ).item
        assert isinstance(place, Place)
        assert not ExternalResource.objects.filter(
            id_type=IdType.OpenStreetMap
        ).exists()
        # a member picks the same place from the search, the crawl job not run
        site = SiteManager.get_site_by_url(
            "https://www.openstreetmap.org/relation/7515426"
        )
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        assert resource.item_id == place.pk
        assert Place.objects.count() == 1


@pytest.mark.django_db(databases="__all__")
def test_member_fetch_keeps_the_downloader_user_agent(requests_made):
    """Only the seed command names the site; a pasted link sends what it did."""
    site = WikiData(url="https://www.wikidata.org/wiki/Q1809902")
    site.scrape()
    assert [(url, h["User-Agent"]) for url, h in requests_made] == [
        (
            "https://www.wikidata.org/w/rest.php/wikibase/v1/entities/items/Q1809902",
            BasicDownloader.headers["User-Agent"],
        )
    ]
    assert BasicDownloader.headers["User-Agent"] != settings.NEODB_USER_AGENT
