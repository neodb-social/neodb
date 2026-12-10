import re
from collections.abc import Iterator
from io import StringIO
from typing import Any

import httpx
import pytest
from auditlog.models import LogEntry
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError

from catalog.common import SiteManager
from catalog.common.downloaders import (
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
    HARD_CAPS,
    SeedEntry,
    SparqlError,
    cities_query,
    countries_query,
    parse_bindings,
    run_query,
    venue_classes,
    venues_query,
)
from catalog.models import ExternalResource, IdType, Place, PlaceKind
from catalog.sites.wikidata import WikiData, WikidataTypes

# QIDs the place feature was designed around
MOMA = "Q188740"
LA_MAMA = "Q118287657"
JAVITS = "Q564793"


class TestCuratedList:
    def test_shape(self):
        assert len(CURATED_CITIES) == 16
        assert len(CURATED_VENUES) == 47
        assert CURATED == CURATED_CITIES + CURATED_VENUES
        for name, qid in CURATED:
            assert name.strip() == name and name, qid
            assert re.fullmatch(r"Q[1-9]\d*", qid), name

    def test_no_duplicates(self):
        qids = [qid for _name, qid in CURATED]
        assert len(qids) == len(set(qids))
        names = [name for name, _qid in CURATED]
        assert len(names) == len(set(names))

    def test_feature_venues_are_in(self):
        qids = {qid for _name, qid in CURATED_VENUES}
        assert {MOMA, LA_MAMA, JAVITS} <= qids

    def test_urls_resolve_to_wikidata(self):
        for name, qid in CURATED:
            site = SiteManager.get_site_by_url(
                WikiData.id_to_url(qid), detect_redirection=False
            )
            assert isinstance(site, WikiData), name
            assert site.id_value == qid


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


class TestQueries:
    def test_countries(self):
        q = countries_query(10)
        assert f"wdt:P31 wd:{WikidataTypes.SOVEREIGN_STATE}" in q
        assert "wdt:P576" in q
        assert q.endswith("LIMIT 10")
        # nothing comes before the country classes, so no place class is left out
        excluded = re.search(r"VALUES \?other \{([^}]*)\}", q)
        assert excluded is not None
        assert "wd:Q515" not in excluded[1]
        assert f"wd:{WikidataTypes.HUMAN}" in excluded[1]

    def test_cities(self):
        q = cities_query(1_000_000, 300)
        assert "FILTER(?population >= 1000000)" in q
        for class_id, (kind, _type) in WikiData.PLACE_CLASSES.items():
            assert (f"wd:{class_id} " in q.split("?item wdt:P31 ?class")[0]) == (
                kind == PlaceKind.CITY
            ), class_id
        excluded = re.search(r"VALUES \?other \{([^}]*)\}", q)
        assert excluded is not None
        # a city that is also a sovereign state is a country
        assert f"wd:{WikidataTypes.SOVEREIGN_STATE}" in excluded[1]
        assert f"wd:{WikidataTypes.MUSEUM}" not in excluded[1]
        assert q.endswith("LIMIT 300")

    def test_venues(self):
        classes = venue_classes()
        assert WikidataTypes.MUSEUM in classes
        assert WikidataTypes.CITY not in classes
        assert WikidataTypes.SOVEREIGN_STATE not in classes
        q = venues_query(classes, 40, 500)
        assert q.startswith("SELECT DISTINCT ?item ?label ?rank")
        assert f"VALUES ?class {{ {' '.join(f'wd:{c}' for c in classes)} }}" in q
        q = venues_query([WikidataTypes.MUSEUM], 40, 500)
        assert f"VALUES ?class {{ wd:{WikidataTypes.MUSEUM} }}" in q
        assert "wdt:P625 []" in q
        assert "FILTER(?rank >= 40)" in q
        excluded = re.search(r"VALUES \?other \{([^}]*)\}", q)
        assert excluded is not None
        for class_id in (WikidataTypes.CITY, WikidataTypes.COUNTRY):
            assert f"wd:{class_id} " in excluded[1] + " "
        assert f"wd:{WikidataTypes.BUSINESS_ENTERPRISE} " in excluded[1] + " "
        assert q.endswith("LIMIT 500")

    def test_limits_are_capped(self):
        assert countries_query(10_000).endswith(f"LIMIT {HARD_CAPS['countries']}")
        assert cities_query(1, 10_000).endswith(f"LIMIT {HARD_CAPS['cities']}")
        assert venues_query([WikidataTypes.MUSEUM], 0, 10_000).endswith(
            f"LIMIT {HARD_CAPS['venues']}"
        )
        assert countries_query(0).endswith("LIMIT 1")
        assert "?population >= 0)" in cities_query(-5, 1)
        assert "?rank >= 0)" in venues_query([WikidataTypes.MUSEUM], -5, 1)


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
        "response,message,timed_out",
        [
            (httpx.ReadTimeout("slow"), "no answer within 60 seconds", True),
            (httpx.ConnectError("down"), "the request failed: ConnectError", False),
            (httpx.Response(500, text="oops"), "HTTP 500", False),
            (
                httpx.Response(
                    500, text="java.util.concurrent.TimeoutException at ..."
                ),
                "ran out of time on the server",
                True,
            ),
            (
                httpx.Response(429, headers={"Retry-After": "30"}),
                "try again in 30 seconds",
                False,
            ),
            (httpx.Response(502, text="Bad Gateway"), "HTTP 502", False),
            (
                httpx.Response(503, headers={"Retry-After": "120"}),
                "the service is unavailable, try again in 120 seconds",
                False,
            ),
            (httpx.Response(200, text="<html>"), "not JSON", False),
            (httpx.Response(200, json={"boolean": True}), "no results", False),
        ],
    )
    def test_failure(self, monkeypatch, response, message, timed_out):
        self._patch(monkeypatch, response)
        with pytest.raises(SparqlError, match=message) as e:
            run_query("SELECT 1", 5)
        assert e.value.timed_out == timed_out
        assert e.value.refused == any(c in str(response) for c in ("429", "503"))


@pytest.fixture
def mock_mode() -> Iterator[None]:
    set_mock_mode(True)
    try:
        yield
    finally:
        set_mock_mode(False)


@pytest.fixture
def no_sleep(monkeypatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(seed_places, "_sleep", sleeps.append)
    return sleeps


@pytest.fixture
def curated(monkeypatch):
    def set_list(*entries: tuple[str, str]) -> None:
        monkeypatch.setattr(seed_places, "CURATED", list(entries))

    return set_list


def _run(*args: str) -> str:
    out = StringIO()
    call_command("seed_places", *args, stdout=out)
    return out.getvalue()


def _place_with_qid(qid: str, title: str) -> Place:
    place = Place.objects.create(localized_title=[{"lang": "en", "text": title}])
    ExternalResource.objects.create(
        item=place,
        id_type=IdType.WikiData,
        id_value=qid,
        url=WikiData.id_to_url(qid),
    )
    return place


def _crawl_jobs(queue: Any) -> list[tuple]:
    return [
        args
        for func, args, _kwargs in queue.jobs
        if func == SiteManager.fetch_related_resources_task
    ]


def _no_entity_requests(monkeypatch) -> None:
    def refuse(self, entity_id):
        raise AssertionError(f"fetched {entity_id}")

    monkeypatch.setattr(WikiData, "_fetch_entity_by_id", refuse)


@pytest.mark.django_db(databases="__all__")
class TestSeedCommand:
    def test_dry_run_fetches_nothing(self, monkeypatch, fake_queue, no_sleep, curated):
        _no_entity_requests(monkeypatch)
        curated(("Louvre", "Q19675"), ("Le Grand Rex", "Q1809902"))
        _place_with_qid("Q19675", "Louvre")
        out = _run("--dry-run")
        assert "would fetch Q1809902 Le Grand Rex" in out
        assert "Q19675" not in out.split("Summary")[0]
        assert "curated: 1 would fetch, 1 already present, 0 failed" in out
        assert not ExternalResource.objects.filter(id_value="Q1809902").exists()
        assert _crawl_jobs(fake_queue) == []

    def test_dry_run_of_a_query_tier_fetches_no_entity(
        self, monkeypatch, fake_queue, no_sleep
    ):
        _no_entity_requests(monkeypatch)
        queries: list[str] = []

        def fake_query(query: str, cap: int) -> list[SeedEntry]:
            queries.append(query)
            return [SeedEntry("Q142", "France", 300)]

        monkeypatch.setattr(seed_places, "run_query", fake_query)
        out = _run("--tier", "countries", "--dry-run")
        assert len(queries) == 1
        assert "would fetch Q142 France" in out
        assert not ExternalResource.objects.exists()

    def test_present_entity_makes_no_request(
        self, monkeypatch, fake_queue, no_sleep, curated
    ):
        _no_entity_requests(monkeypatch)
        curated(("Louvre", "Q19675"))
        _place_with_qid("Q19675", "Louvre")
        out = _run()
        assert "curated: 0 fetched, 1 already present, 0 failed" in out
        assert no_sleep == []

    def test_fetch_and_run_again(self, fake_queue, mock_mode, no_sleep, curated):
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
        # the OpenStreetMap element of the place is fetched on the crawl queue
        assert _crawl_jobs(fake_queue) == [(resource.pk,)]
        # a place added here names no member as its editor
        entries = LogEntry.objects.get_for_object(place)
        assert entries.exists()
        assert not entries.exclude(actor=None).exists()
        out = _run()
        assert "curated: 0 fetched, 1 already present, 0 failed" in out
        assert Place.objects.count() == 1

    def test_failure_does_not_stop_the_run(
        self, monkeypatch, fake_queue, mock_mode, no_sleep, curated
    ):
        fetch = WikiData._fetch_entity_by_id

        def flaky(self, entity_id):
            if entity_id == "Q1":
                downloader = BasicDownloader("https://www.wikidata.org/x")
                downloader.response_type = RESPONSE_NETWORK_ERROR
                raise DownloadError(downloader)
            return fetch(self, entity_id)

        monkeypatch.setattr(WikiData, "_fetch_entity_by_id", flaky)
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

    def test_paced(self, monkeypatch, fake_queue, mock_mode, no_sleep, curated):
        clock = [1000.0]
        monkeypatch.setattr(seed_places, "_now", lambda: clock[0])
        curated(("Le Grand Rex", "Q1809902"), ("Louvre", "Q19675"))
        _run()
        # the second fetch waits out the second since the first began
        assert no_sleep == [1.0]

    def test_rate_limited_twice_stops(self, monkeypatch, fake_queue, no_sleep, curated):
        calls: list[str] = []

        def limited(self, entity_id):
            calls.append(entity_id)
            downloader = BasicDownloader("https://www.wikidata.org/x")
            downloader.response_type = RESPONSE_QUOTA_EXCEEDED
            raise DownloadError(downloader)

        monkeypatch.setattr(WikiData, "_fetch_entity_by_id", limited)
        curated(("A", "Q1"), ("B", "Q2"))
        out = _run("--tier", "curated", "--tier", "venues")
        assert calls == ["Q1", "Q1"]
        assert seed_places.RATE_LIMITED_WAIT in no_sleep
        assert "Wikidata refused requests (HTTP 429); stopped" in out
        assert "Run the command again later" in out
        # the run stops before the next tier sends its query
        assert "venues:" not in out

    def test_rate_limited_once_slows_down(
        self, monkeypatch, fake_queue, mock_mode, no_sleep, curated
    ):
        fetch = WikiData._fetch_entity_by_id
        refused = []

        def once(self, entity_id):
            if not refused:
                refused.append(entity_id)
                downloader = BasicDownloader("https://www.wikidata.org/x")
                downloader.response_type = RESPONSE_QUOTA_EXCEEDED
                raise DownloadError(downloader)
            return fetch(self, entity_id)

        monkeypatch.setattr(WikiData, "_fetch_entity_by_id", once)
        clock = [1000.0]
        monkeypatch.setattr(seed_places, "_now", lambda: clock[0])
        curated(("Le Grand Rex", "Q1809902"), ("Louvre", "Q19675"))
        out = _run()
        assert "curated: 2 fetched, 0 already present, 0 failed" in out
        # a minute's wait, then the pace is one fetch in two seconds
        assert no_sleep == [seed_places.RATE_LIMITED_WAIT, 1.0, 2.0]

    def test_query_failure_is_reported(self, monkeypatch, fake_queue, no_sleep):
        def failing(query: str, cap: int) -> list[SeedEntry]:
            raise SparqlError("no answer within 60 seconds")

        monkeypatch.setattr(seed_places, "run_query", failing)
        out = _run("--tier", "cities", "--tier", "countries")
        assert (
            "countries: 0 fetched, 0 already present, 0 failed; query failed: no answer within 60 seconds"
            in out
        )
        assert "cities: 0 fetched" in out

    def test_no_query_after_a_refusal(self, monkeypatch, fake_queue, no_sleep, curated):
        queries: list[str] = []

        def refused(query: str, cap: int) -> list[SeedEntry]:
            queries.append(query)
            raise SparqlError(
                "too many requests, try again in 1000 seconds", refused=True
            )

        monkeypatch.setattr(seed_places, "run_query", refused)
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
        assert len(queries) == 1
        assert (
            "countries: 0 would fetch, 0 already present, 0 failed; query failed: too many requests"
            in out
        )
        for tier in ("cities", "venues"):
            assert (
                f"{tier}: 0 would fetch, 0 already present, 0 failed; no query sent"
                in out
            )
        # the curated list needs no query
        assert "curated: 1 would fetch" in out

    def test_limits(self, monkeypatch, fake_queue, no_sleep, curated):
        caps: list[int] = []

        def fake_query(query: str, cap: int) -> list[SeedEntry]:
            caps.append(cap)
            return []

        monkeypatch.setattr(seed_places, "run_query", fake_query)
        _run("--tier", "countries", "--tier", "cities", "--dry-run")
        assert caps == [250, 300]
        # the second query waits out the minute since the first
        assert len(no_sleep) == 1 and 59 < no_sleep[0] <= 60
        caps.clear()
        _run("--tier", "cities", "--limit", "100000", "--dry-run")
        assert caps == [2000]
        caps.clear()
        _run("--tier", "venues", "--limit", "7", "--dry-run")
        assert caps == [7]
        curated(("A", "Q1"), ("B", "Q2"), ("C", "Q3"))
        out = _run("--limit", "2", "--dry-run")
        assert "curated: 2 would fetch" in out

    def test_venues_split_by_class_on_timeout(self, monkeypatch, fake_queue, no_sleep):
        answers = {
            WikidataTypes.MUSEUM: [SeedEntry("Q1", "a", 50), SeedEntry("Q2", "b", 45)],
            WikidataTypes.ART_MUSEUM: [
                SeedEntry("Q2", "b", 45),
                SeedEntry("Q3", "c", 90),
            ],
        }

        queries: list[list[str]] = []

        def fake_query(query: str, cap: int) -> list[SeedEntry]:
            values = re.search(r"VALUES \?class \{([^}]*)\}", query)
            assert values is not None
            classes = re.findall(r"wd:(Q\d+)", values[1])
            queries.append(classes)
            if len(classes) > 1:
                raise SparqlError("the query ran out of time on the server", True)
            if classes[0] == WikidataTypes.LIBRARY:
                raise SparqlError("HTTP 502")
            return answers.get(classes[0], [])

        monkeypatch.setattr(seed_places, "run_query", fake_query)
        out = _run("--tier", "venues", "--limit", "2", "--dry-run")
        assert queries == [venue_classes()] + [[c] for c in venue_classes()]
        assert "one query a class" in out
        # merged, each once, the most linked first
        listed = re.findall(r"would fetch (Q\d+)", out)
        assert listed == ["Q3", "Q1"]
        # a minute between two queries
        assert len(no_sleep) == len(venue_classes())
        # a class whose query fails is left out, and asked again next run
        assert f"query of class {WikidataTypes.LIBRARY} failed: HTTP 502" in out
        assert (
            f"venues: 2 would fetch, 0 already present, 0 failed; "
            f"query failed for class {WikidataTypes.LIBRARY}"
        ) in out

    def test_venues_stop_splitting_when_refused(
        self, monkeypatch, fake_queue, no_sleep
    ):
        queries: list[str] = []

        def fake_query(query: str, cap: int) -> list[SeedEntry]:
            queries.append(query)
            if len(queries) == 1:
                raise SparqlError("the query ran out of time on the server", True)
            raise SparqlError(
                "too many requests, try again in 60 seconds", refused=True
            )

        monkeypatch.setattr(seed_places, "run_query", fake_query)
        out = _run("--tier", "venues", "--dry-run")
        assert len(queries) == 2
        assert "query failed: too many requests, try again in 60 seconds" in out

    def test_venues_do_not_split_on_other_errors(
        self, monkeypatch, fake_queue, no_sleep
    ):
        queries: list[str] = []

        def fake_query(query: str, cap: int) -> list[SeedEntry]:
            queries.append(query)
            raise SparqlError("too many requests, try again in 1000 seconds")

        monkeypatch.setattr(seed_places, "run_query", fake_query)
        out = _run("--tier", "venues", "--dry-run")
        assert len(queries) == 1
        assert "query failed: too many requests, try again in 1000 seconds" in out

    def test_bad_options(self):
        with pytest.raises(CommandError):
            _run("--limit", "0")
        with pytest.raises(CommandError):
            _run("--city-population", "-1")


@pytest.mark.django_db(databases="__all__")
class TestNoDuplicateWithOpenStreetMap:
    """A place of OpenStreetMap and one of Wikidata with its QID are one."""

    def test_wikidata_after_openstreetmap(
        self, fake_queue, mock_mode, no_sleep, curated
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

    def test_openstreetmap_after_wikidata(
        self, fake_queue, mock_mode, no_sleep, curated
    ):
        curated(("Louvre", "Q19675"))
        _run()
        place = ExternalResource.objects.get(
            id_type=IdType.WikiData, id_value="Q19675"
        ).item
        assert isinstance(place, Place)
        # the crawl job the fetch queued fetches the OpenStreetMap element
        [args] = _crawl_jobs(fake_queue)
        SiteManager.fetch_related_resources_task(*args)
        osm = ExternalResource.objects.get(
            id_type=IdType.OpenStreetMap, id_value="relation/7515426"
        )
        assert osm.item_id == place.pk
        # and so does a member who picks it from the search later
        site = SiteManager.get_site_by_url(
            "https://www.openstreetmap.org/relation/7515426"
        )
        assert site is not None
        resource = site.get_resource_ready(ignore_existing_content=True)
        assert resource is not None
        assert resource.item_id == place.pk
        assert Place.objects.count() == 1
