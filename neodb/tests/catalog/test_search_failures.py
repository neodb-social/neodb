import asyncio
import uuid
from unittest.mock import patch

import pytest
from django.test import Client

from catalog.models import ItemCategory, SiteName
from catalog.search import ExternalSearchResultItem, ExternalSources


@pytest.mark.django_db(databases="__all__")
def test_catalog_search_outage_is_not_no_results():
    with patch(
        "catalog.views.search.query_index",
        return_value=([], 0, 0, {}, "book", "timed out"),
    ):
        response = Client().get("/search?q=book")
    assert response.status_code == 200
    assert response.context["search_error"] is True
    body = response.content.decode()
    assert "Search is temporarily unavailable" in body
    assert "No items matching your search query." not in body


@pytest.mark.django_db(databases="__all__")
def test_catalog_search_without_outage_shows_no_results():
    with patch(
        "catalog.views.search.query_index", return_value=([], 0, 0, {}, "book", None)
    ):
        response = Client().get("/search?q=book")
    assert "No items matching your search query." in response.content.decode()


class _FakeSite:
    calls: list[int] = []

    @classmethod
    async def search_task(cls, query, page, category, page_size):
        cls.calls.append(page)
        await asyncio.sleep(0)
        return [
            ExternalSearchResultItem(
                ItemCategory.Book,
                SiteName.Goodreads,
                f"https://example.org/{query}/{page}",
                f"page {page}",
                "",
                "",
                "",
            )
        ]


def test_external_search_caches_each_page():
    _FakeSite.calls = []
    query = f"q{uuid.uuid4().hex}"
    with (
        patch(
            "catalog.common.SiteManager.get_sites_for_search",
            return_value=[_FakeSite],
        ),
        patch(
            "catalog.sites.FediverseInstance.search_tasks",
            side_effect=lambda *args, **kwargs: [],
        ),
    ):
        page1 = ExternalSources.search(query, 1, "book")
        page2 = ExternalSources.search(query, 2, "book")
        page1_again = ExternalSources.search(query, 1, "book")
    assert [r.display_title for r in page1] == ["page 1"]
    assert [r.display_title for r in page2] == ["page 2"]
    assert [r.display_title for r in page1_again] == ["page 1"]
    assert _FakeSite.calls == [1, 2]
