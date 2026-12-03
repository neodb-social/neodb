import logging
import re
from unittest import mock

import pytest
from django.utils import timezone

from catalog.common import ParseError, SiteManager, use_local_response
from catalog.common.downloaders import (
    RESPONSE_NETWORK_ERROR,
    BasicDownloader,
    DownloadError,
)
from catalog.models import ExternalResource, IdType, Movie, TVEpisode, TVSeason, TVShow
from catalog.sites import tmdb as tmdb_site
from catalog.sites.imdb import IMDB
from catalog.sites.tmdb import TMDB_TVSeason
from catalog.views.edit import fetch_episodes_for_season_task


@pytest.mark.django_db(databases="__all__")
class TestTMDBTV:
    def test_parse(self):
        t_id = "57243"
        t_url = "https://www.themoviedb.org/tv/57243-doctor-who"
        t_url1 = "https://www.themoviedb.org/tv/57243-doctor-who/seasons"
        t_url2 = "https://www.themoviedb.org/tv/57243"
        p1 = SiteManager.get_site_cls_by_id_type(IdType.TMDB_TV)
        assert p1 is not None
        assert p1.validate_url(t_url)
        assert p1.validate_url(t_url1)
        assert p1.validate_url(t_url2)
        p2 = SiteManager.get_site_by_url(t_url)
        assert p2 is not None
        assert p1.id_to_url(t_id) == t_url2
        assert p2.url_to_id(t_url) == t_id
        wrong_url = "https://www.themoviedb.org/tv/57243-doctor-who/season/13"
        s1 = SiteManager.get_site_by_url(wrong_url)
        assert s1 is not None
        assert not isinstance(s1, TVShow)

    @use_local_response
    def test_scrape(self):
        t_url = "https://www.themoviedb.org/tv/57243-doctor-who"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert not site.ready
        assert site.id_value == "57243"
        site.get_resource_ready()
        assert site.ready
        assert site.resource is not None
        assert site.resource.metadata["title"] == "Doctor Who"
        assert isinstance(site.resource.item, TVShow)
        assert site.resource.item.primary_lookup_id_type == IdType.IMDB
        assert site.resource.item.__class__.__name__ == "TVShow"
        assert site.resource.item.imdb == "tt0436992"


@pytest.mark.django_db(databases="__all__")
class TestTMDBTVSeason:
    def test_parse(self):
        t_id = "57243-11"
        t_url = "https://www.themoviedb.org/tv/57243-doctor-who/season/11"
        t_url_unique = "https://www.themoviedb.org/tv/57243/season/11"
        p1 = SiteManager.get_site_cls_by_id_type(IdType.TMDB_TVSeason)
        assert p1 is not None
        assert p1.validate_url(t_url)
        assert p1.validate_url(t_url_unique)
        p2 = SiteManager.get_site_by_url(t_url)
        assert p2 is not None
        assert p1.id_to_url(t_id) == t_url_unique
        assert p2.url_to_id(t_url) == t_id

    @use_local_response
    def test_scrape(self):
        t_url = "https://www.themoviedb.org/tv/57243-doctor-who/season/4"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert not site.ready
        assert site.id_value == "57243-4"
        site.get_resource_ready()
        assert site.ready
        assert site.resource is not None
        assert site.resource.metadata["title"] == "Doctor Who Series 4"
        assert isinstance(site.resource.item, TVSeason)
        assert site.resource.item.primary_lookup_id_type == IdType.IMDB
        assert site.resource.item.__class__.__name__ == "TVSeason"
        assert site.resource.item.imdb == "tt1159991"
        assert site.resource.item.show is not None
        assert site.resource.item.show.imdb == "tt0436992"
        assert site.resource.item.single_episode_length == 48 * 60


@pytest.mark.django_db(databases="__all__")
class TestTMDBEpisode:
    @use_local_response
    def test_scrape_tmdb(self):
        t_url = "https://www.themoviedb.org/tv/57243-doctor-who/season/4/episode/1"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert not site.ready
        assert site.id_value == "57243-4-1"
        site.get_resource_ready()
        assert site.ready
        assert site.resource is not None
        assert site.resource.metadata["title"] == "Partners in Crime"
        assert isinstance(site.resource.item, TVEpisode)
        assert site.resource.item.primary_lookup_id_type == IdType.IMDB
        assert site.resource.item.imdb == "tt1159991"
        assert site.resource.item.season is not None
        assert site.resource.item.season.imdb == "tt1159991"
        # assert site.resource.item.season.show is not None
        # assert site.resource.item.season.show.imdb == "tt0436992"


def _serve_tmdb_seasons(
    monkeypatch,
    episode_imdb: dict[int, str | None],
    runtimes: list[int | None] | None = None,
):
    """Answer TMDB season and first-episode calls; episode_imdb maps season to its E1 IMDb id."""

    episodes = (
        [{"episode_number": i, "runtime": r} for i, r in enumerate(runtimes, start=1)]
        if runtimes is not None
        else [{"episode_number": 1}]
    )

    class _Resp:
        def __init__(self, data: dict):
            self.data = data

        def json(self) -> dict:
            return self.data

    class _Downloader:
        def __init__(self, url: str):
            self.url = url

        def download(self) -> _Resp:
            m = re.search(r"/3/tv/\d+/season/(\d+)/episode/\d+\?", self.url)
            if m:
                ids = {"imdb_id": episode_imdb.get(int(m[1])), "wikidata_id": "Q1"}
                return _Resp({"id": 1, "external_ids": ids})
            m = re.search(r"/3/tv/\d+/season/(\d+)\?", self.url)
            if m:
                n = int(m[1])
                return _Resp(
                    {
                        "id": 1000 + n,
                        "name": f"Season {n}",
                        "overview": "",
                        "air_date": "2020-01-01",
                        "season_number": n,
                        "external_ids": {},
                        "episodes": episodes,
                    }
                )
            raise AssertionError(f"unexpected download {self.url}")

    monkeypatch.setattr(tmdb_site, "BasicDownloader", _Downloader)


def _make_tmdb_show(
    show_id: str, imdb: str, single_episode_length: int | None = None
) -> ExternalResource:
    return ExternalResource.objects.create(
        id_type=IdType.TMDB_TV,
        id_value=show_id,
        url=f"https://www.themoviedb.org/tv/{show_id}",
        metadata={
            "title": f"Show {show_id}",
            "single_episode_length": single_episode_length,
        },
        other_lookup_ids={IdType.IMDB: imdb},
        scraped_time=timezone.now(),
    )


@pytest.mark.django_db(databases="__all__")
class TestTMDBSeasonImdb:
    def test_specials_get_no_imdb(self, monkeypatch):
        _make_tmdb_show("4426", "tt9000001")
        _serve_tmdb_seasons(monkeypatch, {0: "tt9000001"})
        content = TMDB_TVSeason(id_value="4426-0").scrape()
        assert IdType.IMDB not in content.lookup_ids

    def test_season_skips_show_imdb_on_first_episode(self, monkeypatch):
        _make_tmdb_show("99388", "tt2708580")
        _serve_tmdb_seasons(monkeypatch, {2: "tt2900001", 26: "tt2708580"})
        content = TMDB_TVSeason(id_value="99388-26").scrape()
        assert IdType.IMDB not in content.lookup_ids
        assert IdType.WikiData not in content.lookup_ids
        content = TMDB_TVSeason(id_value="99388-2").scrape()
        assert content.lookup_ids[IdType.IMDB] == "tt2900001"

    def test_later_season_does_not_join_season_one(self, monkeypatch):
        _make_tmdb_show("99388", "tt2708580")
        _serve_tmdb_seasons(monkeypatch, {26: "tt2708580"})
        s1 = TMDB_TVSeason(id_value="99388-1").get_resource_ready()
        assert s1 is not None and s1.item is not None
        assert s1.other_lookup_ids[IdType.IMDB] == "tt2708580"
        s26 = TMDB_TVSeason(id_value="99388-26").get_resource_ready()
        assert s26 is not None and s26.item is not None
        assert s26.item != s1.item

    def test_season_one_still_matches_douban(self, monkeypatch):
        douban = ExternalResource.objects.create(
            id_type=IdType.DoubanMovie,
            id_value="1837856",
            url="https://movie.douban.com/subject/1837856/",
            metadata={"title": "英雄 第一季"},
            other_lookup_ids={IdType.IMDB: "tt0813715"},
            scraped_time=timezone.now(),
        )
        douban.match_and_link_item(TVSeason, False)
        assert douban.item is not None
        _make_tmdb_show("1639", "tt0813715")
        _serve_tmdb_seasons(monkeypatch, {})
        s1 = TMDB_TVSeason(id_value="1639-1").get_resource_ready()
        assert s1 is not None
        assert s1.other_lookup_ids[IdType.IMDB] == "tt0813715"
        assert s1.item == douban.item


@pytest.mark.django_db(databases="__all__")
class TestTMDBSeasonEpisodeLength:
    def test_median_of_episode_runtimes(self, monkeypatch):
        _make_tmdb_show("4426", "tt9000001", single_episode_length=30 * 60)
        _serve_tmdb_seasons(monkeypatch, {}, runtimes=[42, None, 0, -1, 44, 60, 45])
        content = TMDB_TVSeason(id_value="4426-2").scrape()
        assert content.metadata["single_episode_length"] == 44 * 60 + 30
        assert content.metadata["episode_count"] == 7

    def test_falls_back_to_show_run_time(self, monkeypatch):
        _make_tmdb_show("4426", "tt9000001", single_episode_length=25 * 60)
        _serve_tmdb_seasons(monkeypatch, {}, runtimes=[None, None])
        content = TMDB_TVSeason(id_value="4426-2").scrape()
        assert content.metadata["single_episode_length"] == 25 * 60

    def test_unknown_when_nothing_known(self, monkeypatch):
        _make_tmdb_show("4426", "tt9000001")
        _serve_tmdb_seasons(monkeypatch, {}, runtimes=[])
        content = TMDB_TVSeason(id_value="4426-2").scrape()
        assert content.metadata["single_episode_length"] is None


@pytest.mark.django_db(databases="__all__")
class TestDoubanMovieTV:
    @use_local_response
    def test_scrape(self):
        url3 = "https://movie.douban.com/subject/3627919/"
        site3 = SiteManager.get_site_by_url(url3)
        assert site3 is not None
        p3 = site3.get_resource_ready()
        assert p3 is not None
        assert isinstance(p3.item, TVSeason)
        assert p3.item.show is not None
        assert p3.item.show.imdb == "tt0436992"

    @use_local_response
    def test_scrape_singleseason(self):
        url3 = "https://movie.douban.com/subject/26895436/"
        site3 = SiteManager.get_site_by_url(url3)
        assert site3 is not None
        p3 = site3.get_resource_ready()
        assert p3 is not None
        assert p3.item is not None
        assert p3.item.__class__.__name__ == "TVSeason"

    @use_local_response
    def test_scrape_fix_imdb(self):
        # this douban links to S6E3, we'll change it to S6E1 to keep consistant
        url = "https://movie.douban.com/subject/35597581/"
        site = SiteManager.get_site_by_url(url)
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        # disable this test to make douban data less disrupted
        assert isinstance(resource.item, TVSeason)
        assert resource.item.imdb == "tt21599650"


@pytest.mark.django_db(databases="__all__")
class TestMultiTVSites:
    @use_local_response
    def test_tvshows(self):
        url1 = "https://www.themoviedb.org/tv/57243-doctor-who"
        url2 = "https://www.imdb.com/title/tt0436992/"
        # url3 = 'https://movie.douban.com/subject/3541415/'
        site1 = SiteManager.get_site_by_url(url1)
        site2 = SiteManager.get_site_by_url(url2)
        assert site1 is not None
        assert site2 is not None
        p1 = site1.get_resource_ready()
        p2 = site2.get_resource_ready()
        # p3 = SiteManager.get_site_by_url(url3).get_resource_ready()
        assert p1 is not None
        assert p1.item is not None
        assert p2 is not None
        assert p2.item is not None
        assert p1.item == p2.item
        # assert p2.item.id == p3.item.id

    @use_local_response
    def test_tvseasons(self):
        url1 = "https://www.themoviedb.org/tv/57243-doctor-who/season/4"
        url2 = "https://movie.douban.com/subject/3627919/"
        url3 = "https://www.imdb.com/title/tt1159991/"
        site1 = SiteManager.get_site_by_url(url1)
        site2 = SiteManager.get_site_by_url(url2)
        site3 = SiteManager.get_site_by_url(url3)
        assert site1 is not None
        assert site2 is not None
        assert site3 is not None
        p1 = site1.get_resource_ready()
        p2 = site2.get_resource_ready()
        p3 = site3.get_resource_ready()
        assert p1 is not None
        assert p1.item is not None
        assert p2 is not None
        assert p2.item is not None
        assert p3 is not None
        assert p3.item is not None
        assert isinstance(p1.item, TVSeason)
        assert isinstance(p2.item, TVSeason)
        assert isinstance(p3.item, TVEpisode)
        assert p1.item.imdb == p2.item.imdb
        assert p2.item.imdb == p3.item.imdb
        assert p1.item == p2.item
        assert p2.item != p3.item

    @use_local_response
    def test_miniseries(self):
        url1 = "https://www.themoviedb.org/tv/86941-the-north-water"
        url3 = "https://movie.douban.com/subject/26895436/"
        site1 = SiteManager.get_site_by_url(url1)
        site3 = SiteManager.get_site_by_url(url3)
        assert site1 is not None
        assert site3 is not None
        p1 = site1.get_resource_ready()
        p3 = site3.get_resource_ready()
        assert p1 is not None
        assert p1.item is not None
        assert p3 is not None
        assert p3.item is not None
        assert isinstance(p3.item, TVSeason)
        assert p3.item.show is not None
        assert p1.item == p3.item.show

    @use_local_response
    def test_tvspecial(self):
        """test how imdb / tmdb / douban handle tv special episodes"""
        # a movie in tmdb, linked to imdb episode below
        url1 = "https://www.themoviedb.org/movie/282758-doctor-who-the-runaway-bride"
        # an episode in imdb (season=unknown), tmdb claims it's both a movie and a tv episode
        url2 = "https://www.imdb.com/title/tt0827573/"
        # a movie in douban, linked to imdb episode
        url3 = "https://movie.douban.com/subject/4296866/"
        # an episode in tmdb (season=0), linked to same imdb above
        url4 = "https://www.themoviedb.org/tv/57243-doctor-who/season/0/episode/4"
        # wikibase tv episode / tv special, linked to imdb, douban and tmdb movie
        url5 = "https://www.wikidata.org/wiki/Q2082426"
        site1 = SiteManager.get_site_by_url(url1)
        site2 = SiteManager.get_site_by_url(url2)
        site3 = SiteManager.get_site_by_url(url3)
        site4 = SiteManager.get_site_by_url(url4)
        site5 = SiteManager.get_site_by_url(url5)
        assert site1 is not None
        assert site2 is not None
        assert site3 is not None
        assert site4 is not None
        assert site5 is not None
        p1 = site1.get_resource_ready()
        p2 = site2.get_resource_ready()
        p3 = site3.get_resource_ready()
        p4 = site4.get_resource_ready()
        p5 = site5.get_resource_ready()
        assert p1 is not None
        assert p2 is not None
        assert p3 is not None
        assert p4 is not None
        assert p5 is not None
        assert isinstance(p1.item, Movie)
        assert isinstance(p2.item, Movie)
        assert isinstance(p3.item, Movie)
        assert isinstance(p4.item, TVEpisode)
        assert isinstance(p5.item, Movie)
        assert p1.item.imdb == p2.item.imdb
        assert p2.item.imdb == p3.item.imdb
        assert p1.item.imdb == p4.item.imdb
        assert p1.item.imdb == p5.item.imdb
        assert p1.item == p2.item
        assert p1.item == p3.item
        assert p1.item != p4.item
        assert p1.item == p5.item


@pytest.mark.django_db(databases="__all__")
class TestMovieTVModelRecast:
    @use_local_response
    def test_recast(self):
        url2 = "https://www.imdb.com/title/tt0436992/"
        site2 = SiteManager.get_site_by_url(url2)
        assert site2 is not None
        p2 = site2.get_resource_ready()
        assert p2 is not None
        assert p2.item is not None
        tv = p2.item
        assert tv.class_name == "tvshow"
        assert tv.display_title == "Doctor Who"
        movie = tv.recast_to(Movie)
        assert movie.class_name == "movie"
        assert movie.display_title == "Doctor Who"


@pytest.mark.django_db(databases="__all__")
class TestIMDB:
    @use_local_response
    def test_fetch_episodes(self):
        t_url = "https://movie.douban.com/subject/1920763/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        assert resource.item is not None
        season = resource.item
        assert isinstance(season, TVSeason)
        assert season.season_number is None
        IMDB.fetch_episodes_for_season(season)
        # no episodes fetch bc no season number
        episodes = list(season.episodes.all().order_by("episode_number"))
        assert len(episodes) == 0
        # set season number and fetch again
        season.season_number = 1
        season.save()
        IMDB.fetch_episodes_for_season(season)
        episodes = list(season.episodes.all().order_by("episode_number"))
        assert len(episodes) == 2
        # fetch again, no duplicated episodes
        IMDB.fetch_episodes_for_season(season)
        episodes2 = list(season.episodes.all().order_by("episode_number"))
        assert episodes == episodes2
        # delete one episode and fetch again
        episodes[0].delete()
        episodes3 = list(season.episodes.all().order_by("episode_number"))
        assert len(episodes3) == 1
        IMDB.fetch_episodes_for_season(season)
        episodes4 = list(season.episodes.all().order_by("episode_number"))
        assert len(episodes4) == 2
        assert episodes[1] == episodes4[1]

    @use_local_response
    def test_get_episode_list(self):
        episodes = IMDB.get_episode_list("tt0436992", 4)
        assert len(episodes) == 14
        episodes = IMDB.get_episode_list("tt1205438", 4)
        assert len(episodes) == 14

    def test_parse_episode_label(self):
        assert IMDB.parse_episode_label("S1. E1 ∙ The Target") == (1, "The Target")
        assert IMDB.parse_episode_label("S1.E12 ∙ Sentencing") == (12, "Sentencing")
        assert IMDB.parse_episode_label("S4.E0 ∙ Voyage of the Damned") == (
            0,
            "Voyage of the Damned",
        )
        assert IMDB.parse_episode_label("S1.E1 The Target") is None
        assert IMDB.parse_episode_label("Pilot ∙ The Target") is None
        assert IMDB.parse_episode_label("") is None

    @use_local_response
    def test_get_episode_list_unparsed_label(self):
        parse = IMDB.parse_episode_label
        with (
            mock.patch.object(
                IMDB,
                "parse_episode_label",
                side_effect=lambda label: (
                    None if label.startswith("S4.E5 ") else parse(label)
                ),
            ),
            pytest.raises(
                ParseError,
                match=r"episode label 'S4\.E5 ∙ .+ for url "
                r"https://m\.imdb\.com/title/tt0436992/episodes/\?season=4",
            ),
        ):
            IMDB.get_episode_list("tt0436992", 4)

    @pytest.mark.parametrize(
        ("error", "level"),
        [
            (
                lambda d: DownloadError(d),
                logging.WARNING,
            ),
            (
                lambda d: ParseError(d, "episode label"),
                logging.ERROR,
            ),
        ],
    )
    def test_fetch_episodes_task_handles_fetch_errors(
        self, caplog: pytest.LogCaptureFixture, error, level: int
    ):
        season = TVSeason.objects.create(title="Season", season_number=1)
        downloader = BasicDownloader("https://m.imdb.com/title/tt0436992/")
        downloader.response_type = RESPONSE_NETWORK_ERROR
        with (
            mock.patch.object(
                IMDB, "fetch_episodes_for_season", side_effect=error(downloader)
            ),
            caplog.at_level(logging.WARNING, logger="catalog.views.edit"),
        ):
            fetch_episodes_for_season_task(season.uuid, None)
        records = [r for r in caplog.records if r.name == "catalog.views.edit"]
        assert [r.levelno for r in records] == [level]

    @use_local_response
    def test_fetch_episodes_dummy_fallback(self):
        # When no episode list can be scraped, placeholder episodes are
        # created up to the season's episode_count.
        t_url = "https://movie.douban.com/subject/1920763/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        season = resource.item
        assert isinstance(season, TVSeason)
        season.season_number = 1
        season.episode_count = 3
        season.save()
        with mock.patch.object(IMDB, "get_episode_list", return_value=[]):
            IMDB.fetch_episodes_for_season(season)
        episodes = list(season.episodes.all().order_by("episode_number"))
        assert [e.episode_number for e in episodes] == [1, 2, 3]
        # Re-running does not create duplicates.
        with mock.patch.object(IMDB, "get_episode_list", return_value=[]):
            IMDB.fetch_episodes_for_season(season)
        assert season.episodes.count() == 3

    @use_local_response
    def test_fetch_episodes_dummy_cap(self):
        # episode_count beyond the cap is clamped to MAX_DUMMY_EPISODES.
        t_url = "https://movie.douban.com/subject/1920763/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        season = resource.item
        assert isinstance(season, TVSeason)
        season.season_number = 1
        season.episode_count = 8
        season.save()
        with (
            mock.patch.object(IMDB, "get_episode_list", return_value=[]),
            mock.patch("catalog.sites.imdb.MAX_DUMMY_EPISODES", 5),
        ):
            IMDB.fetch_episodes_for_season(season)
        assert season.episodes.count() == 5

    @use_local_response
    def test_tvshow(self):
        t_url = "https://m.imdb.com/title/tt10751754/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert not site.ready
        assert site.id_value == "tt10751754"
        site.get_resource_ready()
        assert site.ready
        assert site.resource is not None
        assert site.resource.metadata["title"] == "Li Shi Na Xie Shi"
        assert isinstance(site.resource.item, TVShow)
        assert site.resource.item.primary_lookup_id_type == IdType.IMDB
        assert site.resource.item.year == 2018
        assert site.resource.item.imdb == "tt10751754"

    @use_local_response
    def test_tvepisode_from_tmdb(self):
        t_url = "https://m.imdb.com/title/tt1159991/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert not site.ready
        assert site.id_value == "tt1159991"
        site.get_resource_ready()
        assert site.ready
        assert site.resource is not None
        assert site.resource.metadata["title"] == "Partners in Crime"
        assert site.resource.item is not None
        assert site.resource.item.primary_lookup_id_type == IdType.IMDB
        assert isinstance(site.resource.item, TVEpisode)
        assert site.resource.item.imdb == "tt1159991"
        assert site.resource.item.season_number == 4
        assert site.resource.item.episode_number == 1
        assert site.resource.item.season is None
        # assert site.resource.item.season.imdb == "tt1159991"
        # assert site.resource.item.season.show is not None
        # assert site.resource.item.season.show.imdb == "tt0436992"

    @use_local_response
    def test_tvepisode_from_imdb(self):
        t_url = "https://m.imdb.com/title/tt10751820/"
        site = SiteManager.get_site_by_url(t_url)
        assert site is not None
        assert not site.ready
        assert site.id_value == "tt10751820"
        site.get_resource_ready()
        assert site.ready
        assert site.resource is not None
        assert site.resource.metadata["title"] == "Cong tou kai shi"
        assert site.resource.item is not None
        assert site.resource.item.primary_lookup_id_type == IdType.IMDB
        assert isinstance(site.resource.item, TVEpisode)
        assert site.resource.item.imdb == "tt10751820"
        assert site.resource.item.season_number == 2
        assert site.resource.item.episode_number == 1


@pytest.mark.django_db(databases="__all__")
class TestBangumiTV:
    @use_local_response
    def test_scrape(self):
        url1 = "https://bgm.tv/subject/7157"
        site1 = SiteManager.get_site_by_url(url1)
        assert site1 is not None
        p1 = site1.get_resource_ready()
        assert p1 is not None
        assert p1.item is not None
        assert isinstance(p1.item, TVSeason)
        assert p1.item.orig_title == "ヨスガノソラ"
        assert p1.item.site == "http://king-cr.jp/special/yosuganosora/"
        assert p1.item.director == ["高橋丈夫"]

        url2 = "https://bgm.tv/subject/253"
        site2 = SiteManager.get_site_by_url(url2)
        assert site2 is not None
        p2 = site2.get_resource_ready()
        assert p2 is not None
        assert isinstance(p2.item, TVSeason)
        assert p2.item.orig_title == "カウボーイビバップ"
        assert p2.item.site == "http://www.cowboybebop.org/"
        assert p2.item.director == ["渡辺信一郎"]
        assert p2.item.episode_count == 26
