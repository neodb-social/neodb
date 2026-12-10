"""
Tests for the WikiData site implementation
"""

from datetime import date
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

from catalog.common import ParseError, ResourceContent
from catalog.common.downloaders import (
    BasicDownloader,
    DownloadError,
    set_mock_mode,
    use_local_response,
)
from catalog.models import (
    Album,
    Exhibition,
    ExternalResource,
    Game,
    IdType,
    Movie,
    People,
    Performance,
    Place,
    PlaceKind,
    PlaceType,
    Podcast,
    PodcastEpisode,
    TVEpisode,
    TVSeason,
    TVShow,
    Work,
)
from catalog.sites.wikidata import (
    _PARENT_TYPE_CACHE,
    WikiData,
    WikidataProperties,
    WikidataTypes,
)


@pytest.fixture(autouse=True)
def clear_parent_type_cache():
    """Subclass graphs mocked by one test must not leak into the next."""
    _PARENT_TYPE_CACHE.clear()
    yield
    _PARENT_TYPE_CACHE.clear()


def v1_statement(content, rank: str = "normal") -> dict:
    """One statement in the shape the Wikibase REST v1 API returns."""
    return {"rank": rank, "value": {"type": "value", "content": content}}


def v1_payload(
    entity_id: str,
    instance_of: list[str] | None = None,
    subclass_of: list[str] | None = None,
    statements: dict | None = None,
    labels: dict | None = None,
    descriptions: dict | None = None,
) -> dict:
    """A raw v1 payload, as _fetch_entity_by_id returns it."""
    stmts = {}
    if instance_of:
        stmts[WikidataProperties.INSTANCE_OF] = [v1_statement(q) for q in instance_of]
    if subclass_of:
        stmts[WikidataProperties.SUBCLASS_OF] = [v1_statement(q) for q in subclass_of]
    stmts.update(statements or {})
    return {
        "id": entity_id,
        "type": "item",
        "labels": labels or {},
        "descriptions": descriptions or {},
        "statements": stmts,
    }


def entity(entity_id: str, **kwargs) -> dict:
    """A normalized entity, the shape every extractor consumes."""
    return WikiData._normalize_entity(v1_payload(entity_id, **kwargs))


def site_for(entity_id: str) -> WikiData:
    return WikiData(url=f"https://www.wikidata.org/wiki/{entity_id}")


def assert_entity_type_mapping(entity_id, entity_types, expected_model):
    """Assert the model selected for an entity's 'instance of' values."""
    if isinstance(entity_types, str):
        entity_types = [entity_types]
    site = site_for(entity_id)
    entity_data = entity(entity_id, instance_of=entity_types)
    assert site._determine_entity_type(entity_data) == expected_model


# Group 1: Basic entity type detection tests
def test_basic_entity_type_detection():
    """Test model detection for common entity types using the helper function"""
    # Movie tests
    assert_entity_type_mapping("Q184843", WikidataTypes.FILM, Movie)
    assert_entity_type_mapping("Q226730", WikidataTypes.SILENT_FILM, Movie)
    assert_entity_type_mapping("Q506240", WikidataTypes.TV_FILM, Movie)
    assert_entity_type_mapping("Q220898", WikidataTypes.OVA, Movie)
    assert_entity_type_mapping("Q24862", WikidataTypes.SHORT_FILM, Movie)
    assert_entity_type_mapping("Q18011172", WikidataTypes.FILM_PROJECT, Movie)

    # Book/Work tests
    assert_entity_type_mapping("Q721", WikidataTypes.LITERARY_WORK, Work)
    assert_entity_type_mapping("Q722", WikidataTypes.NOVEL, Work)
    assert_entity_type_mapping("Q45340", WikidataTypes.MEDIA_FRANCHISE, Work)

    # TV show tests
    assert_entity_type_mapping("Q1079", WikidataTypes.TV_SERIES, TVShow)
    assert_entity_type_mapping("Q15416", WikidataTypes.TV_PROGRAM, TVShow)
    assert_entity_type_mapping("Q117467246", WikidataTypes.ANIMATED_TV_SERIES, TVShow)
    assert_entity_type_mapping("Q581714", WikidataTypes.ANIMATED_SERIES, TVShow)
    assert_entity_type_mapping("Q1259759", WikidataTypes.TV_MINISERIES, TVShow)
    assert_entity_type_mapping("Q113687694", WikidataTypes.OVA_SERIES, TVShow)
    assert_entity_type_mapping("Q113671041", WikidataTypes.ONA_SERIES, TVShow)

    # TV seasons and episodes
    assert_entity_type_mapping("Q25361", WikidataTypes.TV_SEASON, TVSeason)
    assert_entity_type_mapping("Q53234", WikidataTypes.TV_EPISODE, TVEpisode)

    # Game test
    assert_entity_type_mapping("Q7889", WikidataTypes.VIDEO_GAME, Game)

    # Album tests
    assert_entity_type_mapping("Q173643", WikidataTypes.MUSIC_ALBUM, Album)
    assert_entity_type_mapping("Q76606947", WikidataTypes.MUSIC_SINGLE, Album)
    assert_entity_type_mapping("Q912288", WikidataTypes.MUSIC_EP, Album)
    assert_entity_type_mapping("Q5653487", WikidataTypes.VIDEO_ALBUM, Album)

    # Podcast tests
    assert_entity_type_mapping("Q24634210", WikidataTypes.PODCAST_SHOW, Podcast)
    assert_entity_type_mapping(
        "Q61855877", WikidataTypes.PODCAST_EPISODE, PodcastEpisode
    )

    # Performance tests
    assert_entity_type_mapping("Q25379", WikidataTypes.PLAY, Performance)
    assert_entity_type_mapping("Q2743", WikidataTypes.MUSICAL, Performance)
    assert_entity_type_mapping("Q1344", WikidataTypes.OPERA, Performance)

    # People tests
    assert_entity_type_mapping("Q42", WikidataTypes.HUMAN, People)
    assert_entity_type_mapping("Q182950", WikidataTypes.ANIMATION_STUDIO, People)
    assert_entity_type_mapping("Q126399", WikidataTypes.FILM_STUDIO, People)
    assert_entity_type_mapping("Q1146254", WikidataTypes.THEATER_COMPANY, People)


# Group 2: Multiple entity type tests
def test_multiple_entity_types():
    """Test entities with multiple types and priority rules"""
    # TV_SPECIAL has priority over TV_EPISODE
    assert_entity_type_mapping(
        "Q53235", [WikidataTypes.TV_EPISODE, WikidataTypes.TV_SPECIAL], Movie
    )

    # TV_SERIES should have priority over TV_PROGRAM by first match
    assert_entity_type_mapping(
        "Q53236", [WikidataTypes.TV_PROGRAM, WikidataTypes.TV_SERIES], TVShow
    )


def test_place_types():
    assert_entity_type_mapping("Q142", WikidataTypes.COUNTRY, Place)
    assert_entity_type_mapping("Q142", WikidataTypes.SOVEREIGN_STATE, Place)
    assert_entity_type_mapping("Q60", WikidataTypes.CITY, Place)
    assert_entity_type_mapping("Q19675", WikidataTypes.ART_MUSEUM, Place)
    assert_entity_type_mapping("Q1809902", WikidataTypes.MOVIE_THEATER, Place)
    assert_entity_type_mapping("Q193639", WikidataTypes.CONCERT_HALL, Place)
    # a direct class of another model wins over a place class, in any order
    for types in (
        [WikidataTypes.BUSINESS_ENTERPRISE, WikidataTypes.LIBRARY],
        [WikidataTypes.LIBRARY, WikidataTypes.BUSINESS_ENTERPRISE],
        [WikidataTypes.THEATRE_BUILDING, WikidataTypes.THEATER_COMPANY],
    ):
        assert_entity_type_mapping("Q999981", types, People)


def test_exhibition_types():
    for class_id in (
        WikidataTypes.EXHIBITION,
        WikidataTypes.ART_EXHIBITION,
        WikidataTypes.TEMPORARY_EXHIBITION,
        WikidataTypes.FILM_FESTIVAL_EDITION,
        WikidataTypes.BOOK_FAIR_EDITION,
        WikidataTypes.FAN_CONVENTION_EDITION,
    ):
        assert_entity_type_mapping("Q999990", class_id, Exhibition)
    site = site_for("Q999990")
    assert site._exhibition_kind([WikidataTypes.FILM_FESTIVAL_EDITION]) == "festival"
    assert site._exhibition_kind([WikidataTypes.BOOK_FAIR_EDITION]) == "fair"
    assert site._exhibition_kind([WikidataTypes.FAN_CONVENTION_EDITION]) == (
        "convention"
    )
    # a place class and the class of another model win over it
    assert_entity_type_mapping(
        "Q999991", [WikidataTypes.ART_EXHIBITION, WikidataTypes.MUSEUM], Place
    )
    assert_entity_type_mapping(
        "Q999992", [WikidataTypes.EXHIBITION, WikidataTypes.FILM], Movie
    )


def test_event_series_and_subclasses_are_not_exhibitions():
    # the yearly series: film festival, book fair, fan convention
    for class_id in ("Q220505", "Q998672", "Q1129398"):
        site = site_for("Q999993")
        graph = {class_id: v1_payload(class_id)}
        series = entity("Q999993", instance_of=[class_id])
        with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
            with pytest.raises(ParseError):
                site._determine_entity_type(series)
    # only a direct class counts: here documenta edition, the class of
    # documenta fifteen, is given art exhibition as its parent
    site = site_for("Q48755880")
    graph = {
        "Q124312714": v1_payload(
            "Q124312714", subclass_of=[WikidataTypes.ART_EXHIBITION]
        ),
        WikidataTypes.ART_EXHIBITION: v1_payload(WikidataTypes.ART_EXHIBITION),
    }
    documenta = entity("Q48755880", instance_of=["Q124312714"])
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        with pytest.raises(ParseError):
            site._determine_entity_type(documenta)


def test_exhibition_catalog_stays_work():
    # shaped like Q121414217, an art catalog and a temporary exhibition
    site = site_for("Q121414217")
    graph = {
        WikidataTypes.ART_CATALOG: v1_payload(
            WikidataTypes.ART_CATALOG, subclass_of=["Q732577"]
        ),
        "Q732577": v1_payload("Q732577", subclass_of=[WikidataTypes.WRITTEN_WORK]),
        WikidataTypes.TEMPORARY_EXHIBITION: v1_payload(
            WikidataTypes.TEMPORARY_EXHIBITION
        ),
    }
    catalog = entity(
        "Q121414217",
        instance_of=[WikidataTypes.ART_CATALOG, WikidataTypes.TEMPORARY_EXHIBITION],
    )
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        assert site._determine_entity_type(catalog) == Work
    plain = entity(
        "Q999989", instance_of=[WikidataTypes.EXHIBITION, WikidataTypes.CATALOG]
    )
    site = site_for("Q999989")
    with patch.object(site, "_fetch_entity_by_id", return_value=None):
        with pytest.raises(ParseError):
            site._determine_entity_type(plain)


def _time(time: str, precision: int) -> dict:
    return v1_statement(
        {
            "time": time,
            "precision": precision,
            "calendarmodel": "http://www.wikidata.org/entity/Q1985727",
        }
    )


def test_exhibition_dates_follow_precision():
    site = site_for("Q999988")

    def dates(**statements: list[dict]) -> tuple[str | None, str | None]:
        data = ResourceContent(metadata={})
        site._extract_exhibition_metadata(
            entity(
                "Q999988",
                instance_of=[WikidataTypes.EXHIBITION],
                statements=statements,
            ),
            data,
        )
        return data.metadata["opening_date"], data.metadata["closing_date"]

    # a point in time to the day dates an event of one day
    assert dates(P585=[_time("+2024-05-03T00:00:00Z", 11)]) == (
        "2024-05-03",
        "2024-05-03",
    )
    assert dates(P585=[_time("+2024-00-00T00:00:00Z", 9)]) == (None, None)
    assert dates(P585=[_time("+2024-05-01T00:00:00Z", 10)]) == (None, None)
    # start and end time win over it
    assert dates(
        P580=[_time("+2024-05-01T00:00:00Z", 11)],
        P585=[_time("+2024-05-03T00:00:00Z", 11)],
    ) == ("2024-05-01", None)
    # a month given with a day of 01 is kept as the month
    assert dates(
        P580=[_time("+1913-02-01T00:00:00Z", 10)],
        P582=[_time("+1913-03-15T00:00:00Z", 11)],
    ) == ("1913-02", "1913-03-15")


def test_art_museum_and_publishing_house_stays_people():
    # the Metropolitan Museum of Art, P31 as on Wikidata
    met = [WikidataTypes.ART_MUSEUM, WikidataTypes.PUBLISHER, "Q11396960", "Q163740"]
    assert_entity_type_mapping("Q160236", met, People)
    assert_entity_type_mapping("Q160236", list(reversed(met)), People)


def test_art_museum_alone_is_a_place():
    site = site_for("Q999984")
    museum = entity("Q999984", instance_of=[WikidataTypes.ART_MUSEUM])
    with patch.object(site, "_fetch_entity_by_id", side_effect=AssertionError):
        assert site._determine_entity_type(museum) == Place
        data = ResourceContent(metadata={})
        site._extract_place_metadata(museum, data)
    assert data.metadata["kind"] == PlaceKind.VENUE
    assert data.metadata["place_type"] == PlaceType.MUSEUM


def test_subclass_of_a_place_class_is_not_a_place():
    # Project Gutenberg is a digital library, a subclass of library
    site = site_for("Q22673")
    graph = {
        "Q212805": v1_payload(
            "Q212805", subclass_of=["Q7094076", WikidataTypes.LIBRARY]
        ),
        "Q7094076": v1_payload("Q7094076"),
        WikidataTypes.LIBRARY: v1_payload(WikidataTypes.LIBRARY),
    }
    gutenberg = entity("Q22673", instance_of=["Q212805"])
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        with pytest.raises(ParseError):
            site._determine_entity_type(gutenberg)
    # nor through a global city, a subclass of city
    site = site_for("Q999986")
    graph = {"Q208511": v1_payload("Q208511", subclass_of=[WikidataTypes.CITY])}
    city = entity("Q999986", instance_of=["Q208511"])
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        with pytest.raises(ParseError):
            site._determine_entity_type(city)


def test_added_place_classes():
    """Direct classes that well known places carry in place of the generic
    ones, each with its QID as on Wikidata."""
    site = site_for("Q999987")
    for class_id, label, expected in (
        # Tokyo and Shanghai are typed big city, not city
        ("Q1549591", "big city", (PlaceKind.CITY, None)),
        # Paris and Berlin are typed metropolis
        ("Q200250", "metropolis", (PlaceKind.CITY, None)),
        # the Rijksmuseum, the Tokyo National Museum
        ("Q17431399", "national museum", (PlaceKind.VENUE, PlaceType.MUSEUM)),
        # La Scala, the Palais Garnier
        ("Q153562", "opera house", (PlaceKind.VENUE, PlaceType.THEATER)),
        # the Library of Congress, the British Library
        ("Q22806", "national library", (PlaceKind.VENUE, PlaceType.LIBRARY)),
        # the Jacob K. Javits Convention Center
        (
            "Q1378975",
            "convention center",
            (PlaceKind.VENUE, PlaceType.CONVENTION_CENTER),
        ),
    ):
        assert WikiData.PLACE_CLASSES[class_id] == expected, label
        assert_entity_type_mapping("Q999987", class_id, Place)
        assert site._place_class([class_id]) == expected, label
    # a city class still wins over a venue class, and a country over a city
    assert site._place_class(["Q153562", "Q200250"]) == (PlaceKind.CITY, None)
    assert site._place_class(["Q1549591", WikidataTypes.SOVEREIGN_STATE]) == (
        PlaceKind.COUNTRY,
        None,
    )
    # the Bibliothèque nationale de France is also a publisher, so stays People
    assert_entity_type_mapping("Q193563", ["Q22806", WikidataTypes.PUBLISHER], People)


def test_place_class_order_is_fixed():
    site = site_for("Q999985")
    for types in (
        [WikidataTypes.CITY, WikidataTypes.MUSEUM],
        [WikidataTypes.MUSEUM, WikidataTypes.CITY],
    ):
        assert site._determine_entity_type(entity("Q999985", instance_of=types)) == (
            Place
        )
        assert site._place_class(types) == (PlaceKind.CITY, None)
    assert site._place_class(["Q212805"]) is None


def test_place_class_and_coordinates():
    site = site_for("Q90")
    paris = entity(
        "Q90",
        instance_of=[WikidataTypes.CITY],
        statements={
            "P625": [
                v1_statement(
                    {
                        "latitude": 48.856666,
                        "longitude": 2.352222,
                        "precision": 0.0003,
                        "globe": "http://www.wikidata.org/entity/Q2",
                    }
                )
            ],
            "P402": [v1_statement("7444")],
            "P11693": [v1_statement("17807753")],
        },
    )
    assert site._determine_entity_type(paris) == Place
    assert site._extract_coordinates(paris) == (48.856666, 2.352222)
    # a relation is preferred to the node of the same place
    assert {
        "id_type": IdType.OpenStreetMap,
        "id_value": "relation/7444",
    } in site._extract_external_ids(paris)
    assert (
        len(
            [
                r
                for r in site._extract_external_ids(paris)
                if r["id_type"] == IdType.OpenStreetMap
            ]
        )
        == 1
    )

    crater = entity(
        "Q999983",
        instance_of=[WikidataTypes.MUSEUM],
        statements={
            "P625": [
                v1_statement(
                    {
                        "latitude": 1.0,
                        "longitude": 2.0,
                        "globe": "http://www.wikidata.org/entity/Q111",
                    }
                )
            ]
        },
    )
    assert site._extract_coordinates(crater) is None


def test_osm_qid_lookup_property():
    requests: list[str] = []

    def download(self):
        requests.append(self.url)
        raise DownloadError(self)

    with patch.object(BasicDownloader, "download", download):
        assert WikiData.lookup_qid_by_external_id(IdType.OpenStreetMap, "way/1") is None
        assert (
            WikiData.lookup_qid_by_external_id(IdType.OpenStreetMap, "area/1") is None
        )
    assert len(requests) == 1
    assert "wdt%3AP10689+%221%22" in requests[0]


# Group 3: Parent type lookup tests
def test_parent_type_lookup():
    """Test model detection using parent type lookup"""
    # 'subclass of' carried by the entity itself
    entity_data = entity(
        "Q999999",
        instance_of=["Q12345"],  # Unknown instance type
        subclass_of=[WikidataTypes.FILM],  # Known parent type (Film)
    )
    site = site_for("Q999999")
    with patch.object(site, "_fetch_entity_by_id", side_effect={}.get):
        assert site._determine_entity_type(entity_data) == Movie

    # 'subclass of' of the instance class, which needs an API lookup
    entity_data = entity("Q999998", instance_of=["Q12346"])
    graph = {"Q12346": v1_payload("Q12346", subclass_of=[WikidataTypes.TV_SERIES])}
    site = site_for("Q999998")
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        assert site._determine_entity_type(entity_data) == TVShow


def test_recursive_parent_type_lookup():
    """Test model detection using recursive parent type lookup"""
    entity_data = entity("Q999997", instance_of=["Q12347"], subclass_of=["Q54321"])
    # A deeper hierarchy: Q12347 -> Q98765 -> Q54321 -> PODCAST_SHOW
    graph = {
        "Q12347": v1_payload("Q12347", subclass_of=["Q98765"]),
        "Q98765": v1_payload("Q98765", subclass_of=["Q54321"]),
        "Q54321": v1_payload("Q54321", subclass_of=[WikidataTypes.PODCAST_SHOW]),
    }

    site = site_for("Q999997")
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        assert site._determine_entity_type(entity_data) == Podcast


def test_ambiguous_ancestor_does_not_map_to_book():
    """A type whose only mapped ancestor is 'creative work' stays unsupported.

    Regression for radio shows: 'radio series' (Q14623351) is not mapped, and
    walking up its subclass graph reaches 'creative work', which used to turn
    every such entity into a book Work.
    """
    radio_series = "Q14623351"
    radio_program = "Q1555508"
    series_of_creative_works = "Q7725310"

    entity_data = entity("Q2388264", instance_of=[radio_series])
    graph = {
        radio_series: v1_payload(
            radio_series, subclass_of=[radio_program, series_of_creative_works]
        ),
        radio_program: v1_payload(
            radio_program,
            subclass_of=["Q11578774", "Q11033", "Q110879422", "Q119649004"],
        ),
        series_of_creative_works: v1_payload(
            series_of_creative_works,
            subclass_of=["Q17489659", WikidataTypes.CREATIVE_WORK],
        ),
    }

    site = site_for("Q2388264")
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        with pytest.raises(ParseError):
            site._determine_entity_type(entity_data)

    # 'creative work' is still honoured as a direct 'instance of' value
    assert_entity_type_mapping("Q999996", WikidataTypes.CREATIVE_WORK, Work)


def test_nearest_ancestor_wins():
    """The closest mapped ancestor decides the model, and does so every run."""
    entity_data = entity("Q999995", instance_of=["Q12348"])
    graph = {
        # one hop up: TV series; two hops up: novel
        "Q12348": v1_payload("Q12348", subclass_of=[WikidataTypes.TV_SERIES, "Q12349"]),
        "Q12349": v1_payload("Q12349", subclass_of=[WikidataTypes.NOVEL]),
    }

    site = site_for("Q999995")
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        assert site._determine_entity_type(entity_data) == TVShow


def test_nearest_ancestor_across_branches_wins():
    """An ancestor one hop above an instance class beats one two hops up."""
    entity_data = entity("Q999990", instance_of=["Q12352"], subclass_of=["Q12353"])
    graph = {
        "Q12352": v1_payload("Q12352", subclass_of=[WikidataTypes.FILM]),
        "Q12353": v1_payload("Q12353", subclass_of=["Q12354"]),
        "Q12354": v1_payload("Q12354", subclass_of=[WikidataTypes.NOVEL]),
    }

    site = site_for("Q999990")
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        assert site._determine_entity_type(entity_data) == Movie


def test_release_group_umbrella_covers_subtypes():
    """Release classes off the mapped umbrellas classify as Album via the walk."""
    # mini album (Q107154516) -> release group (Q108346082) -> Album
    entity_data = entity("Q999989", instance_of=["Q107154516"])
    graph = {
        "Q107154516": v1_payload(
            "Q107154516", subclass_of=[WikidataTypes.MUSIC_RELEASE_GROUP]
        ),
    }
    site = site_for("Q999989")
    with patch.object(site, "_fetch_entity_by_id", side_effect=graph.get):
        assert site._determine_entity_type(entity_data) == Album


def test_classification_survives_fetch_failure():
    """An unreachable class is skipped, not fatal, so other branches still match."""
    entity_data = entity("Q999991", instance_of=["Q12350", "Q12351"])
    graph = {"Q12351": v1_payload("Q12351", subclass_of=[WikidataTypes.FILM])}

    def fetch(entity_id):
        if entity_id == "Q12350":
            raise DownloadError(BasicDownloader(WikiData.id_to_url(entity_id)))
        return graph.get(entity_id)

    site = site_for("Q999991")
    with patch.object(site, "_fetch_entity_by_id", side_effect=fetch):
        assert site._determine_entity_type(entity_data) == Movie


# Group 4: Statement normalization tests
def test_entity_types_and_parent_types():
    """Test extraction of 'instance of' and 'subclass of' values"""
    entity_data = entity(
        "Q999999",
        instance_of=["Q12345", "Q67890"],
        subclass_of=[WikidataTypes.TV_SERIES],
    )

    site = site_for("Q999999")
    instance_types = site._extract_entity_types(
        entity_data, WikidataProperties.INSTANCE_OF
    )
    parent_types = site._extract_entity_types(
        entity_data, WikidataProperties.SUBCLASS_OF
    )
    with patch.object(site, "_fetch_entity_by_id", side_effect={}.get):
        model = site._determine_entity_type(entity_data)

    assert instance_types == ["Q12345", "Q67890"]
    assert parent_types == [WikidataTypes.TV_SERIES]
    assert model == TVShow  # Should identify as TVShow from parent type


def test_deprecated_rank_is_ignored():
    """A deprecated 'instance of' statement does not classify the entity."""
    entity_data = WikiData._normalize_entity(
        v1_payload(
            "Q999994",
            statements={
                WikidataProperties.INSTANCE_OF: [
                    v1_statement(WikidataTypes.FILM, rank="deprecated"),
                    v1_statement(WikidataTypes.TV_SERIES),
                ]
            },
        )
    )

    assert site_for("Q999994")._determine_entity_type(entity_data) == TVShow


def test_preferred_rank_wins():
    """A preferred-rank value hides the normal-rank ones on the same property."""
    entity_data = WikiData._normalize_entity(
        v1_payload(
            "Q999993",
            statements={
                WikidataProperties.PUBLICATION_DATE: [
                    v1_statement({"time": "+1999-03-31T00:00:00Z"}),
                    v1_statement({"time": "+2003-05-15T00:00:00Z"}, rank="preferred"),
                ]
            },
        )
    )

    site = site_for("Q999993")
    assert (
        site._extract_date(entity_data, WikidataProperties.PUBLICATION_DATE)
        == "2003-05-15"
    )
    assert (
        len(
            site._extract_property_values(
                entity_data, WikidataProperties.PUBLICATION_DATE
            )
        )
        == 1
    )


def test_valueless_statements_are_dropped():
    """novalue and somevalue statements carry no content and are skipped."""
    entity_data = WikiData._normalize_entity(
        v1_payload(
            "Q999992",
            statements={
                WikidataProperties.OFFICIAL_WEBSITE: [
                    {"rank": "normal", "value": {"type": "somevalue"}},
                    v1_statement("https://example.org"),
                ]
            },
        )
    )

    url = site_for("Q999992")._extract_url(
        entity_data, WikidataProperties.OFFICIAL_WEBSITE
    )
    assert url == "https://example.org"


# Group 5: Edge case and error tests
def test_edge_cases_and_errors():
    """Test edge cases and error handling"""
    # Test person entity - should map to People
    assert_entity_type_mapping("Q42", WikidataTypes.HUMAN, People)

    site = site_for("Q42")

    # Test entity with no instance of properties
    with pytest.raises(ParseError):
        site._determine_entity_type(entity("Q12345"))

    # Test unsupported entity type with no known ancestor
    with patch.object(site, "_fetch_entity_by_id", side_effect={}.get):
        with pytest.raises(ParseError):
            site._determine_entity_type(entity("Q123456", instance_of=["Q123"]))


# Group 6: Scrape behaviour tests
def test_scrape_accepts_redirected_payload():
    """A merged QID redirects; the target's content is kept under the old QID."""
    site = site_for("Q999989")
    payload = v1_payload(
        "Q83495", instance_of=[WikidataTypes.FILM], labels={"en": "The Matrix"}
    )

    with patch("catalog.sites.wikidata.WIKIDATA_PREFERRED_LANGS", ["en"]):
        with patch.object(site, "_fetch_entity_by_id", return_value=payload):
            content = site.scrape()

    assert content.metadata["title"] == "The Matrix"
    assert content.metadata["preferred_model"] == "Movie"


def test_scrape_rejects_payload_without_id():
    """A payload that is not an entity is still a parse error."""
    site = site_for("Q999989")
    with patch.object(site, "_fetch_entity_by_id", return_value={"error": "not-found"}):
        with pytest.raises(ParseError):
            site.scrape()


def test_title_falls_back_outside_preferred_languages():
    """Without a preferred-language label, English wins, then any other label."""
    site = site_for("Q999988")

    def scrape_with_labels(labels):
        payload = v1_payload("Q999988", instance_of=[WikidataTypes.FILM], labels=labels)
        with patch("catalog.sites.wikidata.WIKIDATA_PREFERRED_LANGS", ["zh"]):
            with patch.object(site, "_fetch_entity_by_id", return_value=payload):
                return site.scrape()

    content = scrape_with_labels({"fr": "Matrice", "en": "The Matrix"})
    assert content.metadata["title"] == "The Matrix"
    assert content.metadata["localized_title"] == [{"lang": "en", "text": "The Matrix"}]

    content = scrape_with_labels({"fr": "Matrice"})
    assert content.metadata["title"] == "Matrice"
    assert content.metadata["localized_title"] == [{"lang": "fr", "text": "Matrice"}]

    content = scrape_with_labels({})
    assert content.metadata["title"] == "Q999988"
    assert content.metadata["localized_title"] == []


def test_sparql_string_escaping():
    """An external ID cannot break out of the SPARQL literal it is placed in."""
    assert WikiData._escape_sparql_string("tt0133093") == "tt0133093"
    assert WikiData._escape_sparql_string('a"b') == 'a\\"b'
    assert WikiData._escape_sparql_string("a\\b") == "a\\\\b"
    # backslashes are escaped before quotes, so an escaped quote stays escaped
    assert WikiData._escape_sparql_string('\\"') == '\\\\\\"'


@pytest.fixture
def mock_mode():
    # use_local_response cannot wrap a module-level test function
    set_mock_mode(True)
    yield
    set_mock_mode(False)


@pytest.mark.usefixtures("mock_mode")
def test_preferred_model_in_metadata():
    """Test preferred model is included in metadata"""
    wiki_site = WikiData(url="https://www.wikidata.org/wiki/Q184843")
    content = wiki_site.scrape()
    assert "preferred_model" in content.metadata
    assert content.metadata["preferred_model"] == "Movie"


# Group 7: Language handling tests
def test_language_handling():
    """Test language handling in labels and descriptions extraction"""
    # Test preferred labels extraction
    with patch(
        "catalog.sites.wikidata.WIKIDATA_PREFERRED_LANGS",
        ["en", "zh", "zh-cn", "zh-tw"],
    ):
        # Mock entity data with labels in multiple languages
        entity_data = entity(
            "Q42",
            labels={
                "en": "Douglas Adams",
                "zh": "道格拉斯·亚当斯",
                "zh-cn": "道格拉斯·亚当斯",
                "zh-tw": "道格拉斯·亞當斯",
                "de": "Douglas Adams",
                "fr": "Douglas Adams",
                "es": "Douglas Adams",
                "ja": "ダグラス・アダムズ",
            },
        )

        labels = site_for("Q42")._extract_labels(entity_data)

        # Verify that only preferred labels are included
        assert "en" in labels
        assert "zh" in labels
        assert "zh-cn" in labels
        assert "zh-tw" in labels
        assert "de" not in labels
        assert "fr" not in labels
        assert labels["en"] == "Douglas Adams"
        assert labels["zh"] == "道格拉斯·亚当斯"
        assert labels["zh-cn"] == "道格拉斯·亚当斯"
        assert labels["zh-tw"] == "道格拉斯·亞當斯"

    # Test preferred descriptions extraction
    with patch(
        "catalog.sites.wikidata.WIKIDATA_PREFERRED_LANGS",
        ["en", "zh", "zh-cn", "zh-tw"],
    ):
        # Mock entity data with descriptions in multiple languages
        entity_data = entity(
            "Q42",
            descriptions={
                "en": "English writer and humorist",
                "zh": "英国作家",
                "zh-cn": "英国作家",
                "zh-tw": "英國作家",
                "de": "britischer Science-Fiction-Autor",
                "fr": "écrivain de science-fiction",
            },
        )

        descriptions = site_for("Q42")._extract_descriptions(entity_data)

        # Verify that only preferred language descriptions are included
        assert len(descriptions) == 4
        assert any(
            d["lang"] == "en" and d["text"] == "English writer and humorist"
            for d in descriptions
        )
        assert any(d["lang"] == "zh" and d["text"] == "英国作家" for d in descriptions)
        assert any(
            d["lang"] == "zh-cn" and d["text"] == "英国作家" for d in descriptions
        )
        assert any(
            d["lang"] == "zh-tw" and d["text"] == "英國作家" for d in descriptions
        )
        assert not any(d["lang"] == "de" for d in descriptions)
        assert not any(d["lang"] == "fr" for d in descriptions)


def test_preferred_languages_expansion():
    """Test language expansion for preferred languages"""
    with patch("catalog.sites.wikidata.SITE_PREFERRED_LANGUAGES", ["en", "zh"]):
        from catalog.sites.wikidata import _get_preferred_languages

        preferred_langs = _get_preferred_languages()
        assert "en" in preferred_langs
        assert "zh" in preferred_langs
        assert "zh-hans" in preferred_langs
        assert "zh-hant" in preferred_langs


class TestWikiData:
    @use_local_response
    def test_url_parsing(self):
        movie_url = "https://www.wikidata.org/wiki/Q83495"  # The Matrix
        site = WikiData(url=movie_url)
        assert site.url == movie_url
        assert site.ID_TYPE == IdType.WikiData
        assert site.id_value == "Q83495"
        alt_url = "https://www.wikidata.org/entity/Q83495"
        site2 = WikiData(url=alt_url)
        assert site2.id_value == "Q83495"

    @use_local_response
    def test_scrape_album(self):
        site = WikiData(url="https://www.wikidata.org/wiki/Q173643")
        content = site.scrape()
        assert content.metadata["title"] == "Abbey Road"
        assert content.metadata["preferred_model"] == "Album"
        assert content.metadata["release_date"] == "1969-09-26"
        assert content.metadata["length"] == 2844
        assert content.metadata["album_type"] == ["album"]
        assert content.metadata["artist"] == []
        assert content.metadata["cover_image_url"] == (
            "https://commons.wikimedia.org/wiki/Special:FilePath/"
            "The%20Beatles%20Abbey%20Road%20album%20cover.jpg?width=1000"
        )
        assert (
            content.lookup_ids[IdType.MusicBrainz_ReleaseGroup]
            == "9162580e-5df4-32de-80cc-f45a8d8a9b1d"
        )
        assert content.lookup_ids[IdType.Discogs_Master] == "24047"
        assert content.lookup_ids[IdType.Spotify_Album] == "0ETFjACtuP2ADo6LFhL6HN"

    @patch(
        "catalog.sites.wikidata.WIKIDATA_PREFERRED_LANGS",
        ["en", "zh", "zh-hans", "zh-hant"],
    )
    @use_local_response
    def test_scrape_movie(self):
        site = WikiData(url="https://www.wikidata.org/wiki/Q83495")
        content = site.scrape()
        assert content.metadata["title"] == "The Matrix"
        localized_titles = content.metadata["localized_title"]
        assert any(
            t["lang"] == "en" and t["text"] == "The Matrix" for t in localized_titles
        )
        assert any(
            t["lang"] == "zh" and t["text"] == "黑客帝国" for t in localized_titles
        )
        assert any(
            t["lang"] == "zh-hans" and t["text"] == "黑客帝国" for t in localized_titles
        )
        descriptions = content.metadata["localized_description"]
        assert any(
            d["lang"] == "en" and "1999" in d["text"] and "film" in d["text"]
            for d in descriptions
        )
        assert content.metadata["preferred_model"] == "Movie"
        assert "cover_image_url" in content.metadata
        assert (
            content.metadata["cover_image_url"]
            == "https://commons.wikimedia.org/wiki/Special:FilePath/The.Matrix.glmatrix.1.png?width=1000"
        )
        assert content.metadata["release_date"] == "1999-03-31"
        assert content.lookup_ids.get(IdType.IMDB) == "tt0133093"
        assert content.lookup_ids.get(IdType.TMDB_Movie) == "603"
        assert content.lookup_ids.get(IdType.DoubanMovie) == "1291843"

    @use_local_response
    def test_v1_api_format(self):
        site = WikiData(url="https://www.wikidata.org/wiki/Q83495")
        content = site.scrape()
        assert content.metadata["preferred_model"] == "Movie"
        assert (
            content.metadata["cover_image_url"]
            == "https://commons.wikimedia.org/wiki/Special:FilePath/The.Matrix.glmatrix.1.png?width=1000"
        )

    @use_local_response
    def test_scrape_game(self):
        site = WikiData(url="https://www.wikidata.org/wiki/Q3182559")
        content = site.scrape()
        assert content.metadata["title"] == "Cyberpunk 2077"
        assert content.metadata["preferred_model"] == "Game"
        assert content.metadata["release_date"] == "2020-12-10"
        assert content.metadata["official_site"] == "https://www.cyberpunk.net"
        assert content.lookup_ids.get(IdType.Steam) == "1091500"
        assert content.lookup_ids.get(IdType.DoubanGame) == "25931998"

    @use_local_response
    def test_scrape_performance(self):
        site = WikiData(url="https://www.wikidata.org/wiki/Q41567")
        content = site.scrape()
        assert content.metadata["title"] == "Hamlet"
        assert content.metadata["preferred_model"] == "Performance"
        # assert "Q692" in content.metadata["playwright"]  # Shakespeare
        # assert "Q1860" in content.metadata["language"]  # English
        # assert "Q80930" in content.metadata["genre"]  # Tragedy
        assert (
            content.metadata["opening_date"] == "1602"
        )  # 1602-00-00 keeps year precision


def test_extract_openlibrary_ids():
    """Test extraction of OpenLibrary work IDs from WikiData"""
    # Create a WikiData site instance
    site = WikiData(id_value="Q12345")

    # Mock entity data with OpenLibrary work ID (P648)
    entity_data = entity("Q12345", statements={"P648": [v1_statement("OL8694710W")]})

    # Extract external IDs
    resources = site._extract_external_ids(entity_data)

    # Find OpenLibrary_Work in the extracted resources
    openlibrary_work = None
    for resource in resources:
        if resource["id_type"] == IdType.OpenLibrary_Work:
            openlibrary_work = resource
            break

    # Verify OpenLibrary work ID was extracted correctly
    assert openlibrary_work is not None
    assert openlibrary_work["id_value"] == "OL8694710W"
    assert openlibrary_work["id_type"] == IdType.OpenLibrary_Work


def test_openlibrary_author_id_detection():
    """Test that OL...A author IDs are correctly detected"""
    from catalog.sites.openlibrary import OpenLibrary

    assert OpenLibrary.guess_id_type("OL34184A") == IdType.OpenLibrary_Author
    assert OpenLibrary.guess_id_type("OL8694710W") == IdType.OpenLibrary_Work
    assert OpenLibrary.guess_id_type("OL7353617M") == IdType.OpenLibrary


class TestWikiDataPlace:
    @patch(
        "catalog.sites.wikidata.WIKIDATA_PREFERRED_LANGS",
        ["en", "fr", "zh"],
    )
    @use_local_response
    def test_scrape_museum(self):
        content = WikiData(url="https://www.wikidata.org/wiki/Q19675").scrape()
        m = content.metadata
        assert m["preferred_model"] == "Place"
        assert m["title"] == "Louvre Museum"
        assert {"lang": "fr", "text": "Musée du Louvre"} in m["localized_title"]
        assert m["kind"] == "venue"
        assert m["place_type"] == "museum"
        assert m["latitude"] == pytest.approx(48.8611111)
        assert m["longitude"] == pytest.approx(2.3358333)
        assert m["official_site"] == "https://www.louvre.fr/"
        assert content.lookup_ids[IdType.OpenStreetMap] == "relation/7515426"

    @use_local_response
    def test_scrape_cinema(self):
        content = WikiData(url="https://www.wikidata.org/wiki/Q1809902").scrape()
        m = content.metadata
        assert m["preferred_model"] == "Place"
        assert m["place_type"] == "cinema"
        assert content.lookup_ids[IdType.OpenStreetMap] == "node/690982176"


class TestWikiDataExhibition:
    @use_local_response
    def test_scrape_art_exhibition(self):
        # the Armory Show of 1913
        content = WikiData(url="https://www.wikidata.org/wiki/Q688909").scrape()
        m = content.metadata
        assert m["preferred_model"] == "Exhibition"
        assert m["kind"] == "exhibition"
        assert m["opening_date"] == "1913-02-17"
        assert m["closing_date"] == "1913-05-19"
        urls = [r["url"] for r in m["venue"]["external_resources"]]
        assert urls[0] == "https://www.wikidata.org/wiki/Q5168633"
        assert all(u.startswith("https://www.wikidata.org/wiki/Q") for u in urls)

    @use_local_response
    def test_scrape_film_festival_edition(self):
        content = WikiData(url="https://www.wikidata.org/wiki/Q119141934").scrape()
        m = content.metadata
        assert m["preferred_model"] == "Exhibition"
        assert m["kind"] == "festival"
        # an edition dated only by its year (P585) has no opening date
        assert m["opening_date"] is None
        assert m["venue"] == {
            "external_resources": [{"url": "https://www.wikidata.org/wiki/Q39984"}]
        }


@pytest.mark.django_db(databases="__all__")
class TestWikiDataExhibitionVenue:
    @use_local_response
    def test_known_place_is_linked(self):
        armory = Place.objects.create(
            localized_title=[{"lang": "en", "text": "69th Regiment Armory"}]
        )
        ExternalResource.objects.create(
            item=armory,
            id_type=IdType.WikiData,
            id_value="Q5168633",
            url="https://www.wikidata.org/wiki/Q5168633",
        )
        site = WikiData(url="https://www.wikidata.org/wiki/Q688909")
        resource = site.get_resource_ready()
        assert resource is not None
        show = resource.item
        assert isinstance(show, Exhibition)
        assert show.venue_id == armory.pk
        assert show.opening_date == date(1913, 2, 17)
        assert show.closing_date == date(1913, 5, 19)

    @use_local_response
    def test_unknown_place_is_not_fetched(self):
        site = WikiData(url="https://www.wikidata.org/wiki/Q119141934")
        resource = site.get_resource_ready()
        assert resource is not None
        festival = resource.item
        assert isinstance(festival, Exhibition)
        assert festival.venue_id is None
        assert festival.opening_date is None
        assert not ExternalResource.objects.filter(id_value="Q39984").exists()


class TestWikiDataPerson:
    @use_local_response
    def test_scrape_person(self):
        """Test scraping Wikidata Q42 (Douglas Adams) as a People entity"""
        site = WikiData(url="https://www.wikidata.org/wiki/Q42")
        content = site.scrape()

        # Should detect as People model
        assert content.metadata["preferred_model"] == "People"

        # localized_name (remapped from localized_title)
        assert "localized_name" in content.metadata
        assert "localized_title" not in content.metadata
        names = content.metadata["localized_name"]
        assert any(n["lang"] == "en" and n["text"] == "Douglas Adams" for n in names)

        # localized_bio (remapped from localized_description)
        assert "localized_bio" in content.metadata
        assert "localized_description" not in content.metadata

        # Birth and death dates
        assert content.metadata["birth_date"] == "1952-03-11"
        assert content.metadata["death_date"] == "2001-05-11"

        # Official site
        assert content.metadata["official_site"] == "https://douglasadams.com"

        # Cover image
        assert content.metadata.get("cover_image_url") is not None

        # External ID lookup_ids
        assert content.lookup_ids.get(IdType.IMDB) == "nm0010930"
        assert content.lookup_ids.get(IdType.TMDB_Person) == "52843"


class TestTMDBPerson:
    def test_url_parsing(self):
        from catalog.sites.tmdb import TMDB_Person

        assert TMDB_Person.ID_TYPE == IdType.TMDB_Person
        assert TMDB_Person.DEFAULT_MODEL == People
        assert (
            TMDB_Person.id_to_url("17419") == "https://www.themoviedb.org/person/17419"
        )
        site = TMDB_Person(url="https://www.themoviedb.org/person/17419")
        assert site.id_value == "17419"

    @use_local_response
    def test_scrape_person(self):
        """Test scraping TMDB person 17419 (Bryan Cranston) with real cached data"""
        from catalog.sites.tmdb import TMDB_Person

        site = TMDB_Person(url="https://www.themoviedb.org/person/17419")
        content = site.scrape()

        assert content.metadata["title"] == "Bryan Cranston"
        assert content.metadata["birth_date"] == "1956-03-07"
        assert content.metadata["death_date"] is None

        # Cover image (profile photo)
        assert content.metadata["cover_image_url"] is not None
        assert (
            urlparse(content.metadata["cover_image_url"]).hostname == "image.tmdb.org"
        )

        # Verify localized_name (not localized_title)
        assert any(
            n["text"] == "Bryan Cranston" for n in content.metadata["localized_name"]
        )
        # Verify localized_bio (not localized_description)
        assert any("Bryan" in b["text"] for b in content.metadata["localized_bio"])

        # External IDs
        assert content.lookup_ids.get(IdType.IMDB) == "nm0186505"
        assert content.lookup_ids.get(IdType.WikiData) == "Q23547"


class TestGoodreadsAuthor:
    def test_url_parsing(self):
        from catalog.sites.goodreads import Goodreads_Author

        assert Goodreads_Author.ID_TYPE == IdType.Goodreads_Author
        assert Goodreads_Author.DEFAULT_MODEL == People
        assert (
            Goodreads_Author.id_to_url("874602")
            == "https://www.goodreads.com/author/show/874602"
        )
        site = Goodreads_Author(
            url="https://www.goodreads.com/author/show/874602.Ursula_K_Le_Guin"
        )
        assert site.id_value == "874602"

    @use_local_response
    def test_scrape_author(self):
        """Test scraping Goodreads author 874602 (Ursula K. Le Guin) with real cached data"""
        from catalog.sites.goodreads import Goodreads_Author

        site = Goodreads_Author(
            url="https://www.goodreads.com/author/show/874602.Ursula_K_Le_Guin"
        )
        content = site.scrape()

        assert content.metadata["title"] == "Ursula K. Le Guin"

        # Localized name
        names = content.metadata["localized_name"]
        assert any(n["text"] == "Ursula K. Le Guin" for n in names)

        # Bio
        assert len(content.metadata["localized_bio"]) > 0
        assert "novel" in content.metadata["localized_bio"][0]["text"].lower()

        # Birth and death dates
        assert content.metadata["birth_date"] == "1929-10-21"
        assert content.metadata["death_date"] == "2018-01-22"

        # Website
        assert content.metadata["official_site"] == "http://www.ursulakleguin.com/"

        # Cover image
        assert content.metadata["cover_image_url"] is not None
        cover_host = urlparse(content.metadata["cover_image_url"]).hostname or ""
        assert cover_host == "gr-assets.com" or cover_host.endswith(".gr-assets.com")

    def test_parse_date(self):
        from catalog.sites.goodreads import Goodreads_Author

        assert Goodreads_Author._parse_date("October 21, 1929") == "1929-10-21"
        assert Goodreads_Author._parse_date("January 22, 2018") == "2018-01-22"
        assert Goodreads_Author._parse_date("March 1964") == "1964-03"
        assert Goodreads_Author._parse_date("") is None
        assert not Goodreads_Author._parse_date("  ")
