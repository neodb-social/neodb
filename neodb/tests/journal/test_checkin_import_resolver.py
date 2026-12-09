import datetime

import httpx
import pytest
from django.core.cache import cache

from catalog.common import ResourceContent
from catalog.models import Place, PlaceKind
from catalog.sites.osm import OpenStreetMap, PhotonPlace
from common.models import SiteConfig
from journal.importers import checkin as checkin_import
from journal.importers.checkin import (
    LIMITER_WAIT,
    MAX_FAILURES_IN_A_ROW,
    PHONE_MAX_RADIUS_M,
    Found,
    PlaceResolver,
    Venue,
    Visit,
    distance_m,
    full_key,
    group_venues,
    name_keys,
    names_match,
    phone_radius,
    phone_venue,
    source_name,
    source_text,
)
from journal.models import Checkin, Mark, ShelfType
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")

# a venue in made-up surroundings: 0.001 degrees of latitude is about 111 m
LAT, LON = 10.0, 20.0
# whether the site-wide limiter gives a turn
_TURN = {"free": True}


@pytest.fixture(autouse=True)
def _isolated(isolated_cache, monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))


@pytest.fixture
def limiter(monkeypatch) -> list[float]:
    waits: list[float] = []
    _TURN["free"] = True

    def wait_for_slot(timeout: float) -> bool:
        waits.append(timeout)
        return _TURN["free"]

    monkeypatch.setattr(checkin_import.geocoder_limiter, "wait_for_slot", wait_for_slot)
    return waits


@pytest.fixture
def photon(monkeypatch, limiter) -> dict:
    state: dict = {"answer": [], "calls": [], "decimals": []}

    def search(name, latitude, longitude, size=10, decimals=2):
        state["calls"].append((name, latitude, longitude))
        state["decimals"].append(decimals)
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
    name: str = "Café Synthétique",
    key: str = "v1",
    point: bool = True,
    cache_key: str | None = None,
    **kw,
) -> Venue:
    return Venue(
        key,
        name,
        LAT if point else None,
        LON if point else None,
        cache_key=cache_key,
        **kw,
    )


@pytest.mark.parametrize(
    "a,b",
    [
        ("Café Synthétique", "cafe synthetique"),
        ("The Blue Door", "Blue-Door"),
        ("Barnes & Noble", "Barnes and Noble"),
        ("Acme Coffee Co.", "ACME COFFEE"),
        ("Tokyo Station (東京駅)", "東京駅"),
        ("Tokyo Station (東京駅)", "Tokyo Station"),
        ("スターバックス (Starbucks)", "Starbucks"),
        ("スターバックス (Starbucks)", "スターバックス"),
        ("Starbucks (Terminal 2)", "starbucks terminal 2"),
        ("ｃａｆé", "CAFE"),
    ],
)
def test_names_match(a, b):
    assert names_match(a, [b])
    assert names_match(b, [a])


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
        ("Starbucks (Terminal 2)", "Starbucks"),
        ("Starbucks", "Starbucks (Shibuya)"),
        ("ドトール (新宿店)", "スタバ (新宿店)"),
        ("Cafe (closed)", "Bar (closed)"),
        ("星巴克 (国贸店)", "国贸店"),
        # two names whose only common words are in brackets
        ("Café One (東京駅)", "Bar Two (東京駅)"),
        ("Tokyo Station (東京駅)", "Kyoto Station (東京駅)"),
    ],
)
def test_names_differ(a, b):
    assert not names_match(a, [b])
    assert not names_match(b, [a])


def test_name_keys_rule():
    keys = name_keys("The Café (Ünïcode) Ltd.")
    assert keys.whole == {"cafeunicode"} and not keys.inner
    keys = name_keys("スターバックス (Starbucks)")
    assert keys.whole == {"スターバックスstarbucks", "スターバックス"}
    assert keys.inner == {"starbucks"}
    assert not name_keys(None).whole
    assert full_key("The Café (Paris)") == "cafeparis"
    assert full_key("-") == ""


def test_source_text_drops_what_a_database_cannot_store():
    assert source_text("a\x00b\ud800c\x07\td\n") == "abc\td"
    assert source_name(" Café \n\x00 Two ") == "Café Two"
    assert source_text(5) == ""


def test_distance():
    assert 110 < distance_m(LAT, LON, LAT + 0.001, LON) < 112


def test_phone_radius():
    assert phone_radius(None) == 150
    assert phone_radius(65) == 215
    assert phone_radius(5000) == PHONE_MAX_RADIUS_M


def test_existing_place_within_range(owner, photon):
    place = _place("Café Synthétique", LAT + 0.0006, LON)
    _place("Café Synthétique", LAT + 0.01, LON)
    r = PlaceResolver(owner).resolve(_venue())
    assert r.found == Found.PLACE and r.place == place
    assert photon["calls"] == []


def test_existing_place_out_of_range_or_other_name(owner, photon):
    # about 89 m from the point of a venue
    _place("Café Synthétique", LAT + 0.0008, LON)
    _place("Other Café", LAT, LON)
    _place("Café Synthétique", LAT, LON, kind=PlaceKind.CITY)
    r = PlaceResolver(owner).resolve(_venue())
    assert r.found == Found.NOT_FOUND
    assert len(photon["calls"]) == 1


def test_phone_point_is_matched_within_its_radius(owner, photon):
    # about 250 m from where the phone was
    place = _place("Café Synthétique", LAT + 0.00225, LON)
    near = _venue(catalog_radius_m=phone_radius(30))
    assert PlaceResolver(owner).resolve(near).found == Found.NOT_FOUND
    wide = _venue(key="v2", catalog_radius_m=phone_radius(200))
    assert PlaceResolver(owner).resolve(wide).place == place


def test_photon_hit_accepted(owner, photon, nominatim, limiter):
    photon["answer"] = [
        _candidate(lat=LAT + 0.0005, osm="node/123"),
        _candidate(lat=LAT + 0.0001, osm="node/9", name="Other"),
    ]
    r = PlaceResolver(owner).resolve(_venue())
    assert r.found == Found.PLACE and isinstance(r.place, Place)
    assert r.place.osm_id == "node/123"
    assert nominatim == ["https://www.openstreetmap.org/node/123"]
    assert photon["calls"] == [("Café Synthétique", LAT, LON)]
    # the point of a venue goes out to 3 decimals
    assert photon["decimals"] == [3]
    # the search and the lookup each wait for the slot of the site
    assert limiter == [LIMITER_WAIT, LIMITER_WAIT]
    # an OSM place already in the catalog is not read again
    r2 = PlaceResolver(owner).resolve(
        _venue(key="v2", name="Café Synthetique", catalog_radius_m=10)
    )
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
    r = PlaceResolver(owner).resolve(_venue())
    assert r.found == Found.NOT_FOUND
    assert nominatim == []
    assert not Place.objects.exists()


def test_photon_hit_further_for_a_phone(owner, photon, nominatim):
    photon["answer"] = [_candidate(lat=LAT + 0.0025)]  # about 278 m
    venue = _venue(**phone_venue(10))
    assert PlaceResolver(owner).resolve(venue).found == Found.PLACE
    # where a phone was goes out to 2 decimals
    assert photon["decimals"] == [2]


def test_no_turn_of_the_limiter_skips_the_venue(owner, photon, limiter):
    _TURN["free"] = False
    venue = _venue(cache_key="anchor:x")
    assert PlaceResolver(owner).resolve(venue).found == Found.NOT_SEARCHED
    assert photon["calls"] == []
    # nothing is kept, so the next import looks it up
    _TURN["free"] = True
    assert PlaceResolver(owner).resolve(venue).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 1


def test_cache_key_has_a_version_and_takes_any_text():
    key = checkin_import._venue_cache_key("swarm:\ud800\x00")
    assert key.startswith("checkin_import:venue:v1:")


def test_photon_off(owner, photon):
    SiteConfig.system.photon_url = ""
    resolver = PlaceResolver(owner)
    assert not resolver.search_on
    assert resolver.resolve(_venue()).found == Found.NOT_FOUND
    assert photon["calls"] == []


def test_osm_search_disabled(owner, photon):
    SiteConfig.system.search_sites = ["tmdb"]
    assert not PlaceResolver(owner).search_on


def test_nominatim_off_searches_nothing(owner, photon, nominatim):
    SiteConfig.system.nominatim_url = ""
    photon["answer"] = [_candidate()]
    assert PlaceResolver(owner).resolve(_venue()).found == Found.NOT_FOUND
    assert photon["calls"] == [] and nominatim == []


def test_network_error(owner, photon):
    photon["answer"] = httpx.ConnectError("down")
    venue = _venue(cache_key="anchor:x")
    assert PlaceResolver(owner).resolve(venue).found == Found.ERROR
    # a failure is not kept across imports
    photon["answer"] = [_candidate(name="Other")]
    assert PlaceResolver(owner).resolve(venue).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 2


def test_nominatim_error(owner, photon, monkeypatch):
    def scrape(self):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(OpenStreetMap, "scrape", scrape)
    photon["answer"] = [_candidate()]
    assert PlaceResolver(owner).resolve(_venue()).found == Found.ERROR
    # the url may be looked up again by the next import
    assert cache.get("_fetch_lock:https://www.openstreetmap.org/node/123") is None


def test_url_looked_up_elsewhere_now(owner, photon, nominatim):
    cache.set("_fetch_lock:https://www.openstreetmap.org/node/123", 1, 60)
    photon["answer"] = [_candidate()]
    assert PlaceResolver(owner).resolve(_venue()).found == Found.ERROR
    assert nominatim == []


def test_errors_in_a_row_stop_searching(owner, photon):
    photon["answer"] = httpx.ConnectError("down")
    resolver = PlaceResolver(owner)
    for i in range(MAX_FAILURES_IN_A_ROW + 3):
        assert resolver.resolve(_venue(key=f"k{i}", name=f"Venue {i}")).found == (
            Found.ERROR
        )
    assert len(photon["calls"]) == MAX_FAILURES_IN_A_ROW


def test_none_found_is_kept_a_day_for_all_imports(owner, photon):
    photon["answer"] = [_candidate(name="Other")]
    resolver = PlaceResolver(owner)
    venue = _venue(cache_key="swarm:abc")
    assert resolver.resolve(venue).found == Found.NOT_FOUND
    assert resolver.resolve(venue).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 1
    # another import, of another member, asks Photon nothing for the venue
    other = User.register(email="resolver2@example.com", username="resolver2")
    assert PlaceResolver(other.identity).resolve(venue).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 1
    # but a place added to the catalog since is found
    place = _place("Café Synthétique")
    assert PlaceResolver(owner).resolve(venue).place == place
    # a venue kept by no key is searched again
    assert PlaceResolver(owner).resolve(_venue(name="Elsewhere")).found == (
        Found.NOT_FOUND
    )
    assert len(photon["calls"]) == 2


def test_place_found_is_kept_for_all_imports(owner, photon):
    place = _place("Café Synthétique", LAT + 0.0005, LON)
    assert PlaceResolver(owner).resolve(_venue(cache_key="swarm:abc")).place == place
    keys = [k for k in cache._cache if "checkin_import:venue:" in k]  # pyrefly: ignore[missing-attribute]
    # the key holds no member and no venue in plain text
    assert len(keys) == 1 and "swarm" not in keys[0] and "resolver" not in keys[0]
    # a visit without a point at the same venue gets the place
    other = User.register(email="resolver3@example.com", username="resolver3")
    r = PlaceResolver(other.identity).resolve(
        _venue(point=False, key="v2", cache_key="swarm:abc")
    )
    assert r.place == place
    # a place deleted since is not used
    place.is_deleted = True
    place.save()
    r = PlaceResolver(other.identity).resolve(
        _venue(point=False, key="v3", cache_key="swarm:abc")
    )
    assert r.found == Found.NO_POINT


def test_place_kept_for_a_venue_is_checked(owner, photon):
    """An export may name any venue id: a place kept for it is used only
    when it has the name of the venue and is near its point."""
    other = _place("Other Place", LAT, LON)
    far = _place("Café Synthétique", LAT + 0.01, LON)
    for kept in (other, far):
        cache.set(checkin_import._venue_cache_key("swarm:abc"), kept.pk, 60)
        r = PlaceResolver(owner).resolve(_venue(cache_key="swarm:abc"))
        assert r.place != kept
        r = PlaceResolver(owner).resolve(
            _venue(point=False, key="v2", cache_key="swarm:abc")
        )
        assert r.place != other
    # without a point, the name decides
    r = PlaceResolver(owner).resolve(
        _venue(point=False, key="v3", cache_key="swarm:abc")
    )
    assert r.place == far


def test_lookup_cap(owner, photon):
    photon["answer"] = []
    resolver = PlaceResolver(owner, max_lookups=2)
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
    assert PlaceResolver(owner).resolve(_venue(name=" - ")).found == Found.NO_NAME


def test_without_point_only_known_places_by_full_name(owner, photon):
    known = _place("Café Synthétique", None, None)
    _place("Other Place", None, None)
    assert PlaceResolver(owner).resolve(_venue(point=False)).found == Found.NO_POINT
    _visit(owner, known)
    resolver = PlaceResolver(owner)
    assert resolver.resolve(_venue(point=False)).place == known
    # only the full name: no part, no words in brackets
    assert resolver.resolve(_venue("Café Synthétique (Paris)", "v2", False)).found == (
        Found.NO_POINT
    )
    assert photon["calls"] == []


def test_without_point_a_marked_place(owner, photon):
    marked = _place("Synthetic Museum", None, None)
    Mark(owner, marked).update(ShelfType.WISHLIST)
    r = PlaceResolver(owner).resolve(_venue("Synthetic Museum", point=False))
    assert r.place == marked


def test_without_point_two_known_places_with_the_name(owner, photon):
    for lat in (1.0, 2.0):
        _visit(owner, _place("Café Synthétique", lat, LON))
    assert PlaceResolver(owner).resolve(_venue(point=False)).found == Found.NO_POINT


def test_merged_place_resolves_to_its_target(owner, photon):
    target = _place("Café Synthétique", LAT + 0.5, LON)
    old = _place("Café Synthétique")
    old.merged_to_item = target
    old.save()
    # a merged place is not near
    assert PlaceResolver(owner).resolve(_venue()).found == Found.NOT_FOUND


def test_an_unexpected_error_is_one_venue_not_found(owner, photon, monkeypatch):
    calls: list[int] = []

    def nearby(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("broken")

    monkeypatch.setattr(Place, "nearby", nearby)
    resolver = PlaceResolver(owner)
    assert resolver.resolve(_venue()).found == Found.ERROR
    assert resolver.resolve(_venue()).found == Found.ERROR
    assert calls == [1]


def test_group_venues_uses_medians_in_memory():
    when = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
    visits = [
        Visit(f"r{i}", when, Venue("swarm:a", "A", LAT + d, LON, catalog_radius_m=r))
        for i, (d, r) in enumerate([(0.0, 150), (0.001, 200), (0.5, 300)])
    ]
    visits.append(Visit("r9", when, Venue("swarm:a", "A")))
    group_venues(visits)
    assert {id(v.venue) for v in visits[:3]} == {id(visits[0].venue)}
    assert visits[0].venue.latitude == LAT + 0.001
    assert visits[0].venue.catalog_radius_m == 200
    # a visit without a point gets the point of its venue
    assert visits[3].venue is visits[0].venue


def test_none_found_under_a_false_name_keeps_the_true_one(owner, photon):
    photon["answer"] = [_candidate(name="Other")]
    false = _venue("Made Up Name", cache_key="swarm:abc")
    assert PlaceResolver(owner).resolve(false).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 1
    # the venue under its true name is still looked up
    true = _venue(key="v2", cache_key="swarm:abc")
    assert PlaceResolver(owner).resolve(true).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 2
    # and under the false name, not again for a day
    assert PlaceResolver(owner).resolve(false).found == Found.NOT_FOUND
    assert len(photon["calls"]) == 2
