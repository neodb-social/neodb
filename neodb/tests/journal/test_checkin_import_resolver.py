import httpx
import pytest

from catalog.common import ResourceContent
from catalog.models import Place, PlaceKind
from catalog.sites.osm import OpenStreetMap, PhotonPlace
from common.models import SiteConfig
from journal.importers import checkin as checkin_import
from journal.importers.checkin import (
    MAX_FAILURES_IN_A_ROW,
    Found,
    Pacer,
    PlaceResolver,
    Venue,
    distance_m,
    name_keys,
    names_match,
)
from journal.models import Checkin
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")

# a venue in made-up surroundings: 0.001 degrees of latitude is about 111 m
LAT, LON = 10.0, 20.0


@pytest.fixture(autouse=True)
def _isolated(isolated_cache, monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))


@pytest.fixture
def limiter(monkeypatch) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(
        checkin_import.nominatim_limiter, "acquire", lambda *a, **k: calls.append(1)
    )
    return calls


@pytest.fixture
def photon(monkeypatch, limiter) -> dict:
    state: dict = {"answer": [], "calls": []}

    def search(name, latitude, longitude, size=10):
        state["calls"].append((name, latitude, longitude))
        answer = state["answer"]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(OpenStreetMap, "venue_search", staticmethod(search))
    return state


@pytest.fixture
def nominatim(monkeypatch) -> list[str]:
    fetched: list[str] = []

    def scrape(self):
        fetched.append(self.url)
        return ResourceContent(
            metadata={
                "title": "Café Synthétique",
                "localized_title": [{"lang": "fr", "text": "Café Synthétique"}],
                "kind": "venue",
                "place_type": "cafe",
                "latitude": LAT + 0.0005,
                "longitude": LON,
                "address": {},
            }
        )

    monkeypatch.setattr(OpenStreetMap, "scrape", scrape)
    return fetched


@pytest.fixture
def owner():
    return User.register(email="resolver@example.com", username="resolver").identity


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _resolver(owner, **kwargs) -> PlaceResolver:
    fake = FakeClock()
    return PlaceResolver(
        owner, pacer=Pacer(clock=fake.clock, sleep=fake.sleep), **kwargs
    )


def _place(name: str, lat: float | None = LAT, lon: float | None = LON, **kw) -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": name}],
        latitude=lat,
        longitude=lon,
        **kw,
    )


def _visit(owner, place: Place) -> None:
    Checkin(owner=owner, item=place).save(post_when_save=False, index_when_save=False)


def _candidate(
    name: str = "Café Synthétique",
    lat: float = LAT + 0.0005,
    lon: float = LON,
    osm: str = "node/123",
    kind: PlaceKind = PlaceKind.VENUE,
) -> PhotonPlace:
    return PhotonPlace(f"https://www.openstreetmap.org/{osm}", name, lat, lon, kind)


def _venue(
    name: str = "Café Synthétique", key: str = "v1", point: bool = True
) -> Venue:
    return Venue(key, name, LAT if point else None, LON if point else None)


@pytest.mark.parametrize(
    "a,b",
    [
        ("Café Synthétique", "cafe synthetique"),
        ("The Blue Door", "Blue-Door"),
        ("Barnes & Noble", "Barnes and Noble"),
        ("Acme Coffee Co.", "ACME COFFEE"),
        ("Tokyo Station (東京駅)", "東京駅"),
        ("Tokyo Station (東京駅)", "Tokyo Station"),
        ("Starbucks (Terminal 2)", "Starbucks"),
        ("ｃａｆé", "CAFE"),
    ],
)
def test_names_match(a, b):
    assert names_match(a, [b])


@pytest.mark.parametrize(
    "a,b",
    [
        ("Café Synthétique", "Café Synthétique Two"),
        ("Starbucks", "Starbucks Reserve"),
        ("ガラス", "カラス"),
        ("A", "A"),
        ("", ""),
        ("Park", "Park Hyatt"),
        ("Starbucks (Terminal 2)", "Terminal 2"),
        ("星巴克 (国贸店)", "国贸店"),
    ],
)
def test_names_differ(a, b):
    assert not names_match(a, [b])


def test_name_keys_rule():
    assert name_keys("The Café (Ünïcode) Ltd.") == {"cafeunicode", "cafe"}
    assert name_keys("スターバックス (Starbucks)") == {
        "スターバックスstarbucks",
        "スターバックス",
        "starbucks",
    }
    assert name_keys(None) == set()


def test_distance():
    assert 110 < distance_m(LAT, LON, LAT + 0.001, LON) < 112


def test_existing_place_within_range(owner, photon):
    place = _place("Café Synthétique", LAT + 0.0005, LON)
    _place("Café Synthétique", LAT + 0.01, LON)
    r = _resolver(owner).resolve(_venue())
    assert r.found == Found.PLACE and r.place == place
    assert photon["calls"] == []


def test_existing_place_out_of_range_or_other_name(owner, photon):
    _place("Café Synthétique", LAT + 0.001, LON)
    _place("Other Café", LAT, LON)
    _place("Café Synthétique", LAT, LON, kind=PlaceKind.CITY)
    r = _resolver(owner).resolve(_venue())
    assert r.found == Found.NOT_FOUND
    assert len(photon["calls"]) == 1


def test_photon_hit_accepted(owner, photon, nominatim):
    photon["answer"] = [
        _candidate(lat=LAT + 0.0005, osm="node/123"),
        _candidate(lat=LAT + 0.0001, osm="node/9", name="Other"),
    ]
    resolver = _resolver(owner)
    r = resolver.resolve(_venue())
    assert r.found == Found.PLACE and isinstance(r.place, Place)
    assert r.place.osm_id == "node/123"
    assert nominatim == ["https://www.openstreetmap.org/node/123"]
    name, lat, lon = photon["calls"][0]
    assert (name, lat, lon) == ("Café Synthétique", LAT, LON)
    # an OSM place already in the catalog is not read again
    r2 = _resolver(owner).resolve(_venue(key="v2", name="Café Synthetique"))
    assert r2.place == r.place
    assert len(nominatim) == 1


@pytest.mark.parametrize(
    "candidate",
    [
        _candidate(lat=LAT + 0.0014),  # about 156 m
        _candidate(name="Café Synthétique Annex"),
        _candidate(kind=PlaceKind.DISTRICT),
    ],
    ids=["too-far", "other-name", "not-a-venue"],
)
def test_photon_hit_refused(owner, photon, nominatim, candidate):
    photon["answer"] = [candidate]
    r = _resolver(owner).resolve(_venue())
    assert r.found == Found.NOT_FOUND
    assert nominatim == []
    assert not Place.objects.exists()


def test_photon_off(owner, photon):
    SiteConfig.system.photon_url = ""
    resolver = _resolver(owner)
    assert not resolver.search_on
    assert resolver.resolve(_venue()).found == Found.NOT_FOUND
    assert photon["calls"] == []


def test_osm_search_disabled(owner, photon):
    SiteConfig.system.search_sites = ["tmdb"]
    assert not _resolver(owner).search_on


def test_nominatim_off_matches_only_known_osm_places(owner, photon, nominatim):
    SiteConfig.system.nominatim_url = ""
    photon["answer"] = [_candidate()]
    assert _resolver(owner).resolve(_venue()).found == Found.NOT_FOUND
    assert nominatim == []


def test_network_error(owner, photon):
    photon["answer"] = httpx.ConnectError("down")
    resolver = _resolver(owner)
    assert resolver.resolve(_venue()).found == Found.ERROR
    # a failure is not cached across imports
    photon["answer"] = [_candidate(name="Other")]
    assert _resolver(owner).resolve(_venue()).found == Found.NOT_FOUND


def test_nominatim_error(owner, photon, monkeypatch):
    def scrape(self):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(OpenStreetMap, "scrape", scrape)
    photon["answer"] = [_candidate()]
    assert _resolver(owner).resolve(_venue()).found == Found.ERROR


def test_errors_in_a_row_stop_searching(owner, photon):
    photon["answer"] = httpx.ConnectError("down")
    resolver = _resolver(owner)
    for i in range(MAX_FAILURES_IN_A_ROW + 3):
        assert resolver.resolve(_venue(key=f"k{i}", name=f"Venue {i}")).found == (
            Found.ERROR
        )
    assert len(photon["calls"]) == MAX_FAILURES_IN_A_ROW


def test_cache_per_venue_and_across_imports(owner, photon):
    photon["answer"] = [_candidate(name="Other")]
    resolver = _resolver(owner)
    assert resolver.resolve(_venue()).found == Found.NOT_FOUND
    assert resolver.resolve(_venue()).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 1
    # a second import asks Photon nothing for the same venue
    assert _resolver(owner).resolve(_venue(key="v9")).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 1
    # but a place added since is found
    place = _place("Café Synthétique")
    assert _resolver(owner).resolve(_venue(key="v10")).place == place


def test_pacing_without_real_sleep(owner, photon, nominatim, limiter):
    fake = FakeClock()
    resolver = PlaceResolver(owner, pacer=Pacer(clock=fake.clock, sleep=fake.sleep))
    photon["answer"] = [_candidate()]
    resolver.resolve(_venue(key="a"))
    photon["answer"] = [_candidate(name="Elsewhere", osm="node/77")]
    resolver.resolve(_venue(key="b", name="Elsewhere"))
    # Photon, Nominatim, Photon, Nominatim: one second apart
    assert fake.slept == [1.0, 1.0, 1.0]
    # every Photon request takes a slot of the shared Nominatim limiter
    assert len(limiter) == 2


def test_pacer_waits_only_what_is_left():
    fake = FakeClock()
    pacer = Pacer(interval=1.0, clock=fake.clock, sleep=fake.sleep)
    pacer.wait()
    fake.now += 0.25
    pacer.wait()
    fake.now += 5
    pacer.wait()
    assert fake.slept == [0.75]


def test_lookup_cap(owner, photon):
    photon["answer"] = []
    resolver = _resolver(owner, max_lookups=2)
    found = [
        resolver.resolve(_venue(key=f"k{i}", name=f"Venue {i}")).found for i in range(4)
    ]
    assert found == [
        Found.NOT_FOUND,
        Found.NOT_FOUND,
        Found.NOT_SEARCHED,
        Found.NOT_SEARCHED,
    ]


def test_no_name(owner, photon):
    assert _resolver(owner).resolve(_venue(name=" - ")).found == Found.NO_NAME


def test_without_point_only_known_places_by_name(owner, photon):
    known = _place("Café Synthétique", None, None)
    _place("Other Place", None, None)
    resolver = _resolver(owner)
    assert resolver.resolve(_venue(point=False)).found == Found.NOT_FOUND
    _visit(owner, known)
    resolver = _resolver(owner)
    assert resolver.resolve(_venue(point=False)).place == known
    assert photon["calls"] == []


def test_without_point_two_known_places_with_the_name(owner, photon):
    for lat in (1.0, 2.0):
        _visit(owner, _place("Café Synthétique", lat, LON))
    assert _resolver(owner).resolve(_venue(point=False)).found == Found.NOT_FOUND


def test_merged_place_resolves_to_its_target(owner, photon):
    target = _place("Café Synthétique", LAT + 0.5, LON)
    old = _place("Café Synthétique")
    old.merged_to_item = target
    old.save()
    # a merged place is not near
    assert _resolver(owner).resolve(_venue()).found == Found.NOT_FOUND


def test_an_unexpected_error_is_one_venue_not_found(owner, photon, monkeypatch):
    calls: list[int] = []

    def nearby(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("broken")

    monkeypatch.setattr(Place, "nearby", nearby)
    resolver = _resolver(owner)
    assert resolver.resolve(_venue()).found == Found.ERROR
    assert resolver.resolve(_venue()).found == Found.ERROR
    assert calls == [1]
