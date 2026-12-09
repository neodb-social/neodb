import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote_plus

from django.core.cache import cache
from django.utils.translation import get_language

from catalog.models import ItemCategory, SiteName

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


@dataclass
class ExternalSearchResource:
    """Stand-in for the ExternalResource of an item not saved locally yet.

    Carries what _site_labels.html and ExternalResource.sort_for_display read.
    """

    url: str
    site_name: SiteName
    site_label: "StrOrPromise"
    pk: int | None = None
    id_value: str = ""


class ExternalSearchResultItem:
    def __init__(
        self,
        category: ItemCategory | None,
        source_site: "SiteName | str",
        source_url: str,
        title: str,
        subtitle: str,
        brief: str,
        cover_url: str,
    ):
        self.class_name = "base"
        self.category = category
        if isinstance(source_site, SiteName):
            site_name, site_label = source_site, source_site.label
        else:
            # federated search passes the peer's hostname as its source site
            site_name, site_label = SiteName.Fediverse, source_site
        self.external_resources = {
            "all": [ExternalSearchResource(source_url, site_name, site_label)]
        }
        self.source_site = source_site
        self.source_url = source_url
        self.display_title = title
        self.subtitle = subtitle
        self.display_description = brief
        self.cover_image_url = cover_url

    def __repr__(self):
        return f"[{self.category}] {self.display_title} {self.source_url}"

    @property
    def verbose_category_name(self):
        return self.category.label if self.category else ""

    @property
    def url(self):
        return f"/search?q={quote_plus(self.source_url)}"

    @property
    def scraped(self):
        return False


async def _gather(tasks: list) -> list:
    return await asyncio.gather(*tasks)


class ExternalSources:
    @classmethod
    def search(
        cls,
        query: str,
        page: int = 1,
        category: str | None = None,
        visible_categories: list[ItemCategory] = [],
        disabled_sources: list[str] = [],
    ) -> list[ExternalSearchResultItem]:
        from catalog.common import SiteManager
        from catalog.sites import FediverseInstance

        if not query or page < 1 or page > 10 or not query or len(query) > 100:
            return []
        if category in ["", None]:
            category = "all"
        page_size = 5 if category == "all" else 10
        match category:
            case "all":
                cache_key = f"search_{','.join(visible_categories)}_{query}"
            case "movietv":
                cache_key = f"search_movie,tv_{query}"
            case _:
                cache_key = f"search_{category}_{query}"
        # cache_key alone is what query_index stores local result urls
        # under, so only the external results get the page in their key;
        # the page goes before the query, which ends the key, so no page
        # key can equal another query's key
        results_key = f"ext_p{page}_{cache_key}"
        if category == ItemCategory.Place:
            # Photon labels follow the UI language
            results_key = f"ext_p{page}_{get_language()}_{cache_key}"
        results = cache.get(results_key, None)
        if results is None:
            tasks = FediverseInstance.search_tasks(query, page, category, page_size)
            for site in SiteManager.get_sites_for_search():
                tasks.append(site.search_task(query, page, category, page_size))
            results = [r for rs in asyncio.run(_gather(tasks)) for r in rs]
            cache.set(results_key, results, 300)
        dedupe_urls = cache.get(cache_key, [])
        results = [i for i in results if i.source_url not in dedupe_urls]
        if disabled_sources:
            ds = set(disabled_sources)
            results = [
                r
                for r in results
                if (
                    r.source_site.value
                    if isinstance(r.source_site, SiteName)
                    else r.source_site
                )
                not in ds
            ]
        return results
