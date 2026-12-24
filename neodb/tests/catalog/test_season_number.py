import json
from unittest import mock

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import translation
from lxml import html
from openpyxl import load_workbook

from catalog.forms import CatalogForms
from catalog.models import IdType, TVEpisode, TVSeason, TVShow
from catalog.sites.imdb import IMDB
from common.models.lang import localize_number
from common.models.misc import int_if_whole
from common.storage import local_media_path
from journal.exporters import DoufenExporter
from journal.models import Mark, ShelfType
from users.models import User


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1.0, 1), (0.0, 0), (1.1, 1.1), (0.3, 0.3), (2, 2), (None, None)],
)
def test_int_if_whole(value: float | None, expected: float | None) -> None:
    result = int_if_whole(value)
    assert result == expected
    assert type(result) is type(expected)


def test_localize_number_keeps_a_fraction() -> None:
    with translation.override("zh-hans"):
        assert localize_number(1.1) == "1.1"
        assert localize_number(1) == "一"
    with translation.override("en"):
        assert localize_number(0.3) == "0.3"


def _season(number: float | None, show: TVShow | None = None, **kwargs) -> TVSeason:
    return TVSeason.objects.create(
        title=kwargs.pop("title", f"Season {number}"),
        show=show,
        season_number=number,
        **kwargs,
    )


@pytest.mark.django_db(databases="__all__")
class TestSeasonNumber:
    def test_whole_number_reads_as_int(self) -> None:
        for given in (1, 1.0):
            season = _season(given)
            assert type(season.season_number) is int
            season = TVSeason.objects.get(pk=season.pk)
            assert season.season_number == 1
            assert type(season.season_number) is int
        numbers = TVSeason.objects.values_list("season_number", flat=True)
        assert [type(n) for n in numbers] == [int, int]

    def test_fraction_is_kept(self) -> None:
        season = TVSeason.objects.get(pk=_season(1.1).pk)
        assert season.season_number == 1.1
        assert not season.has_whole_season_number
        assert TVSeason.objects.filter(season_number=1.1).count() == 1
        assert _season(1).has_whole_season_number
        assert _season(0).has_whole_season_number
        assert not _season(None).has_whole_season_number

    @pytest.mark.parametrize("number", [-1, -0.5, float("nan"), float("inf")])
    def test_database_refuses_a_bad_number(self, number: float) -> None:
        # a peer payload or a backup reaches save() without form validation
        with pytest.raises(IntegrityError), transaction.atomic():
            _season(number)

    def test_seasons_sort_by_number(self) -> None:
        show = TVShow.objects.create(title="Show")
        for n in (2, 1.1, 10, 1, 0.3, 1.2):
            _season(n, show)
        assert [s.season_number for s in show.all_seasons] == [0.3, 1, 1.1, 1.2, 2, 10]

    def test_form_field(self) -> None:
        field = CatalogForms["TVSeason"]().fields["season_number"]
        assert field.clean("1.1") == 1.1
        assert type(field.clean("1")) is int
        assert (
            type(CatalogForms["TVEpisode"]().fields["season_number"].clean("1")) is int
        )
        with pytest.raises(ValidationError):
            field.clean("-1")
        form = CatalogForms["TVSeason"](instance=_season(1))
        assert 'value="1"' in str(form["season_number"])
        form = CatalogForms["TVSeason"](instance=_season(1.1))
        assert 'value="1.1"' in str(form["season_number"])

    def test_edit_preview_and_save(self, client: Client) -> None:
        def form_data(number: str) -> dict[str, str]:
            return {
                "localized_title": json.dumps([{"lang": "en", "text": "Season 1"}]),
                "localized_description": "[]",
                "season_number": number,
                "episode_count": "10",
                "orig_title": "",
                "director": "[]",
                "playwright": "[]",
                "actor": "[]",
                "producer": "[]",
                "genre": "[]",
                "release_date": "",
                "site": "",
                "origin_country": "[]",
                "language": "[]",
                "length": "",
                "single_episode_length": "",
                "primary_lookup_id_type": "",
                "primary_lookup_id_value": "",
            }

        user = User.register(email="editor@example.com", username="editor")
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
        season = TVSeason.objects.create(
            localized_title=[{"lang": "en", "text": "Season 1"}],
            season_number=1,
            episode_count=10,
        )
        url = f"{season.url}/edit"
        # a whole number must not show as a change from 1 to 1.0
        for same in ("1", "1.0"):
            response = client.post(url, form_data(same))
            assert response.status_code == 200
            assert "No changes detected" in response.content.decode()
        response = client.post(url, form_data("1.1"))
        assert "No changes detected" not in response.content.decode()
        assert TVSeason.objects.get(pk=season.pk).season_number == 1
        response = client.post(url, {**form_data("-1"), "sure": "1"})
        assert response.status_code == 400
        response = client.post(url, {**form_data("1.1"), "sure": "1"})
        assert response.status_code == 302
        assert TVSeason.objects.get(pk=season.pk).season_number == 1.1

    def test_display_title(self) -> None:
        show = TVShow.objects.create(title="Show")
        pks = {n: _season(n, show, title=f"Season {n}").pk for n in (1, 1.1, 0.3)}

        def title(number: float) -> str:
            # display_title is cached, and the first read was with one season
            return TVSeason.objects.get(pk=pks[number]).display_title

        with translation.override("en"):
            assert title(1) == "Show Season 1"
            assert title(1.1) == "Show Season 1.1"
            assert title(0.3) == "Show Season 0.3"
        with translation.override("zh-hans"):
            assert "一" in title(1)
            assert "1.1" in title(1.1)

    def test_output_keeps_int_for_whole_number(self, client: Client) -> None:
        show = TVShow.objects.create(title="Show")
        whole = TVSeason.objects.get(pk=_season(1, show).pk)
        part = TVSeason.objects.get(pk=_season(1.1, show).pk)
        assert '"season_number": 1,' in json.dumps(whole.ap_object)
        assert part.ap_object["season_number"] == 1.1
        assert whole.to_schema_org()["seasonNumber"] == 1
        assert type(whole.to_schema_org()["seasonNumber"]) is int
        assert part.to_schema_org()["seasonNumber"] == 1.1
        response = client.get(whole.api_url)
        assert response.status_code == 200
        assert type(response.json()["season_number"]) is int
        response = client.get(part.api_url)
        assert response.json()["season_number"] == 1.1

    def test_episode_stores_int_for_whole_number(self) -> None:
        episode = TVEpisode.objects.create(title="E", episode_number=1)
        episode.season_number = 1.0
        assert episode.metadata
        assert type(episode.metadata["season_number"]) is int
        episode.save()
        episode = TVEpisode.objects.get(pk=episode.pk)
        assert type(episode.season_number) is int
        episode.season_number = 1.1
        episode.save()
        assert TVEpisode.objects.get(pk=episode.pk).season_number == 1.1

    def test_pages_do_not_localize_the_number(self, client: Client) -> None:
        show = TVShow.objects.create(title="Show")
        labels = {
            _season(n, show, orig_title="Orig").url: label
            for n, label in ((0, "#"), (1, "1"), (1.1, "1.1"), (2, "2"))
        }
        part = show.seasons.get(season_number=1.1)

        def page_of(item: TVShow | TVSeason) -> html.HtmlElement:
            # German writes a decimal comma
            response = client.get(item.url, {"lang": "de"})
            assert response.status_code == 200
            page = html.fromstring(response.content.decode())
            assert page.get("lang") == "de"
            return page

        def links(page: html.HtmlElement) -> dict[str, str]:
            return {
                a.get("href"): a.text
                for a in page.xpath('//span[@class="season-number"]/a[@href]')
            }

        assert links(page_of(show)) == labels
        page = page_of(part)
        assert links(page) == {u: v for u, v in labels.items() if u != part.url}
        current = page.xpath('//span[@class="season-number"]/a[@class="current"]')
        assert "1.1" in [a.text for a in current]
        assert page.xpath('//div[@id="item-title-more"]//small/text()') == [
            "Season 1.1"
        ]

    def test_doufen_export(self) -> None:
        user = User.register(email="export@example.com", username="exporter")
        show = TVShow.objects.create(title="Show")
        for number, episode_number in ((1, 2), (1.1, 3), (None, 4)):
            episode = TVEpisode.objects.create(
                title="E", season=_season(number, show), episode_number=episode_number
            )
            Mark(user.identity, episode).update(ShelfType.COMPLETE, None, None, [], 1)
        exporter = DoufenExporter.create(user=user)
        exporter.run()
        path = local_media_path(exporter.metadata["file"])
        assert path is not None
        rows = list(load_workbook(path)["看过"].iter_rows(values_only=True))
        assert [r[1] for r in rows[1:]] == ["S01E02", "S1.1E03", "S00E04"]


@pytest.mark.django_db(databases="__all__")
class TestFetchEpisodesNeedsWholeNumber:
    def _imdb_season(self, number: float, imdb: str = "tt0436992") -> TVSeason:
        return _season(
            number,
            TVShow.objects.create(title="Show"),
            primary_lookup_id_type=IdType.IMDB,
            primary_lookup_id_value=imdb,
        )

    def test_fetcher(self) -> None:
        with mock.patch.object(IMDB, "get_episode_list", return_value=[]) as fetch:
            IMDB.fetch_episodes_for_season(self._imdb_season(1.1, "tt0436993"))
            fetch.assert_not_called()
            IMDB.fetch_episodes_for_season(
                TVSeason.objects.get(pk=self._imdb_season(2.0).pk)
            )
            fetch.assert_called_once_with("tt0436992", 2)
            assert type(fetch.call_args.args[1]) is int

    def test_view_and_sidebar(self, client: Client) -> None:
        user = User.register(email="editor@example.com", username="editor")
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
        whole = self._imdb_season(1)
        part = self._imdb_season(1.1, "tt0436993")
        for season, shown in ((whole, True), (part, False)):
            response = client.get(f"{season.url}/edit")
            assert response.status_code == 200
            assert ("/fetch_tvepisodes" in response.content.decode()) is shown
        with mock.patch("catalog.views.edit.django_rq.get_queue") as get_queue:
            assert client.post(f"{part.url}/fetch_tvepisodes").status_code == 400
            get_queue.assert_not_called()
            assert client.post(f"{whole.url}/fetch_tvepisodes").status_code == 302
            get_queue.assert_called_once()
