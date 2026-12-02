"""
The Movie Database


these language code from TMDB are not in currently iso-639-1
{'iso_639_1': 'xx', 'english_name': 'No Language', 'name': 'No Language'}
{'iso_639_1': 'sh', 'english_name': 'Serbo-Croatian', 'name': ''} - deprecated for several
{'iso_639_1': 'mo', 'english_name': 'Moldavian', 'name': ''} - deprecated for ro-MD
{'iso_639_1': 'cn', 'english_name': 'Cantonese', 'name': '粤语'} - faked for yue

"""

import logging
import re
import statistics
from urllib.parse import quote_plus

import httpx
from django.conf import settings

from catalog.common import *
from catalog.models import *
from catalog.search import record_search_failure
from common.models import SiteConfig, parse_partial_date
from common.models.lang import SITE_PREFERRED_LANGUAGES

from .douban import *

_logger = logging.getLogger(__name__)


# Both are resolved per call: the site language settings they read are
# runtime-configurable, so caching them at import time would pin TMDB requests
# to whatever was in the environment at startup.
def _get_language_code():
    match settings.LANGUAGE_CODE:
        case "zh-hans":
            return "zh-CN"
        case "zh-hant":
            return "zh-TW"
        case _:
            return "en-US"


def _get_preferred_languages():
    langs = {}
    for lang in SITE_PREFERRED_LANGUAGES:
        if lang == "zh":
            langs.update({"zh-cn": "zh-CN", "zh-tw": "zh-TW", "zh-hk": "zh-HK"})
        else:
            langs[lang] = lang
    return langs


def search_tmdb_by_imdb_id(imdb_id):
    tmdb_api_url = f"https://api.themoviedb.org/3/find/{imdb_id}?api_key={SiteConfig.system.tmdb_api_key}&language={_get_language_code()}&external_source=imdb_id"
    try:
        return BasicDownloader(tmdb_api_url).download().json()
    except Exception:
        return {}


def query_tmdb_tv_episode(tv, season, episode):
    tmdb_api_url = f"https://api.themoviedb.org/3/tv/{tv}/season/{season}/episode/{episode}?api_key={SiteConfig.system.tmdb_api_key}&language={_get_language_code()}&append_to_response=external_ids"
    res_data = BasicDownloader(tmdb_api_url).download().json()
    return res_data


def _add_tvdb_id(
    pd: ResourceContent, external_ids: dict | None, id_type: IdType
) -> None:
    tvdb_id = (external_ids or {}).get("tvdb_id")
    if tvdb_id:
        pd.lookup_ids[id_type] = str(tvdb_id)


TMDB_TO_TVDB_ID_TYPES: dict[str, IdType] = {
    IdType.TMDB_TV: IdType.TVDB_Series,
    IdType.TMDB_TVSeason: IdType.TVDB_Season,
    IdType.TMDB_TVEpisode: IdType.TVDB_Episode,
}


def query_tmdb_tvdb_id(id_type: str, id_value: str) -> str | None:
    """TheTVDB id of a TMDB show, season or episode, from its external_ids.

    For backfilling resources scraped before the TMDB sites stored it; far
    cheaper than a full rescrape, which fetches every preferred language.
    """
    parts = id_value.split("-")
    match id_type, len(parts):
        case IdType.TMDB_TV, 1:
            path = f"tv/{parts[0]}"
        case IdType.TMDB_TVSeason, 2:
            path = f"tv/{parts[0]}/season/{parts[1]}"
        case IdType.TMDB_TVEpisode, 3:
            path = f"tv/{parts[0]}/season/{parts[1]}/episode/{parts[2]}"
        case _:
            return None
    api_url = f"https://api.themoviedb.org/3/{path}/external_ids?api_key={SiteConfig.system.tmdb_api_key}"
    tvdb_id = BasicDownloader(api_url).download().json().get("tvdb_id")
    return str(tvdb_id) if tvdb_id else None


def _season_episode_length(episodes: list[dict], fallback: int | None) -> int | None:
    """Return the median episode runtime in seconds, or the show's runtime in seconds."""
    runtimes = [ep["runtime"] for ep in episodes if (ep.get("runtime") or 0) > 0]
    if runtimes:
        return round(statistics.median(runtimes) * 60)
    return fallback if fallback and fallback > 0 else None


def _copy_dict(s, key_map):
    d = {}
    for src, dst in key_map.items():
        d[dst if dst else src] = s.get(src)
    return d


# TMDB writing department job titles we treat as playwright
_WRITER_JOBS = {"Screenplay", "Writer", "Teleplay", "Story"}
# TMDB production department job titles we treat as producer
_PRODUCER_JOBS = {"Producer", "Executive Producer"}


def _extract_tmdb_credits(credits_data: dict, cast_limit: int = 10) -> dict:
    """Pull directors, writers, producers, and cast out of a TMDB credits block.

    Crew roles are deduplicated by person id (a person may be credited under
    multiple jobs within the same role, e.g. "Screenplay" + "Story" or
    "Producer" + "Executive Producer"). Returns a dict with name lists plus a
    deduplicated list of related People resources ready for related_resources.
    """
    crew = credits_data.get("crew") or []
    cast = credits_data.get("cast") or []

    def select_unique(jobs: set[str]) -> list[dict]:
        seen_ids: set = set()
        out: list[dict] = []
        for c in crew:
            if c.get("job") not in jobs:
                continue
            pid = c.get("id")
            if pid is None or pid not in seen_ids:
                out.append(c)
                if pid is not None:
                    seen_ids.add(pid)
        return out

    directors = select_unique({"Director"})
    writers = select_unique(_WRITER_JOBS)
    producers = select_unique(_PRODUCER_JOBS)
    related: list[dict] = []
    seen: set = set()
    for person in directors + writers + producers + cast[:cast_limit]:
        pid = person.get("id")
        if pid and pid not in seen:
            seen.add(pid)
            related.append(
                {
                    "model": "People",
                    "id_type": IdType.TMDB_Person,
                    "id_value": str(pid),
                    "url": f"https://www.themoviedb.org/person/{pid}",
                    "title": person.get("name") or "",
                }
            )
    return {
        "directors": directors,
        "writers": writers,
        "producers": producers,
        "cast": cast,
        "related_people": related,
    }


@SiteManager.register
class TMDB_Movie(AbstractSite):
    SITE_NAME = SiteName.TMDB
    ID_TYPE = IdType.TMDB_Movie
    URL_PATTERNS = [r"^\w+://www.themoviedb.org/movie/(\d+)"]
    WIKI_PROPERTY_ID = "P4947"
    DEFAULT_MODEL = Movie

    @classmethod
    def id_to_url(cls, id_value):
        return f"https://www.themoviedb.org/movie/{id_value}"

    def scrape(self):
        res_data = {}
        localized_title = []
        localized_desc = []
        # GET api urls in all locales
        # btw it seems no way to tell if TMDB does not have a certain translation
        for lang, lang_param in reversed(_get_preferred_languages().items()):
            api_url = f"https://api.themoviedb.org/3/movie/{self.id_value}?api_key={SiteConfig.system.tmdb_api_key}&language={lang_param}&append_to_response=external_ids,credits"
            res_data = BasicDownloader(api_url).download().json()
            if (
                res_data["original_title"] == res_data["title"]
                and res_data["original_language"].split("-")[0]
                != lang_param.split("-")[0]
            ):
                continue
            localized_title.append({"lang": lang, "text": res_data["title"]})
            if res_data.get("overview", "").strip():
                localized_desc.append({"lang": lang, "text": res_data["overview"]})
        title = res_data["title"]
        orig_title = res_data["original_title"]
        orig_lang = res_data["original_language"]
        if orig_title not in [t["text"] for t in localized_title]:
            localized_title.append({"lang": orig_lang, "text": orig_title})
        release_date = parse_partial_date(res_data["release_date"])
        imdb_code = res_data["imdb_id"]
        # API returns minutes
        duration = res_data["runtime"] * 60 if res_data["runtime"] else None

        genre = [x["name"] for x in res_data["genres"]]
        language = list(map(lambda x: x["name"], res_data["spoken_languages"]))
        brief = res_data["overview"]

        credits = _extract_tmdb_credits(res_data.get("credits") or {})
        director = [c["name"] for c in credits["directors"]]
        playwright = [c["name"] for c in credits["writers"]]
        producer = [c["name"] for c in credits["producers"]]
        actor = [c["name"] for c in credits["cast"]]
        related_people = credits["related_people"]
        # origin_country (usually 1-2 codes, matches Douban 制片国家/地区
        # semantics) is preferred over production_countries, which lists
        # every co-production country; older cached responses may lack it
        origin_country = res_data.get("origin_country") or [
            c["iso_3166_1"] for c in res_data.get("production_countries") or []
        ]

        # TODO: use GET /configuration to get base url
        img_url = (
            ("https://image.tmdb.org/t/p/original/" + res_data["poster_path"])
            if res_data.get("poster_path") is not None
            else None
        )

        pd = ResourceContent(
            metadata={
                "localized_title": localized_title,
                "localized_description": localized_desc,
                "title": title,
                "orig_title": orig_title,
                "orig_language": orig_lang,
                "imdb_code": imdb_code,
                "director": director,
                "playwright": playwright,
                "actor": actor,
                "producer": producer,
                "genre": genre,
                "release_date": release_date,
                "site": None,
                "origin_country": origin_country,
                "language": language,
                "length": duration,
                "season": None,
                "episodes": None,
                "single_episode_length": None,
                "brief": brief,
                "cover_image_url": img_url,
                "related_resources": related_people,
            }
        )
        # Add external IDs to lookup_ids
        if imdb_code:
            pd.lookup_ids[IdType.IMDB] = imdb_code

        # Extract Wikidata ID if available in external_ids
        if "external_ids" in res_data and res_data["external_ids"].get("wikidata_id"):
            pd.lookup_ids[IdType.WikiData] = res_data["external_ids"]["wikidata_id"]
        return pd

    @classmethod
    async def search_task(
        cls, q: str, page: int, category: str, page_size: int
    ) -> list[ExternalSearchResultItem]:
        if category not in ["movietv", "all", "movie", "tv"]:
            return []
        p = (page - 1) * page_size // 20 + 1
        offset = (page - 1) * page_size % 20
        results = []
        api_url = f"https://api.themoviedb.org/3/search/multi?query={quote_plus(q)}&page={p}&api_key={SiteConfig.system.tmdb_api_key}&language={_get_language_code()}&include_adult=true"
        async with httpx.AsyncClient() as client:
            try:
                response = await client.get(api_url, timeout=2)
                j = response.json()
                if j.get("results"):
                    for m in j["results"]:
                        if m["media_type"] in ["tv", "movie"]:
                            url = f"https://www.themoviedb.org/{m['media_type']}/{m['id']}"
                            if m["media_type"] == "tv":
                                cat = ItemCategory.TV
                                title = m["name"]
                                subtitle = f"{m.get('first_air_date', '')} {m.get('original_name', '')}"
                            else:
                                cat = ItemCategory.Movie
                                title = m["title"]
                                subtitle = f"{m.get('release_date', '')} {m.get('original_name', '')}"
                            cover = (
                                f"https://image.tmdb.org/t/p/w500/{m.get('poster_path')}"
                                if m.get("poster_path")
                                else ""
                            )
                            results.append(
                                ExternalSearchResultItem(
                                    cat,
                                    SiteName.TMDB,
                                    url,
                                    title,
                                    subtitle,
                                    m.get("overview"),
                                    cover,
                                )
                            )
                else:
                    _logger.warning(f"TMDB search '{q}' no results found.")
            except httpx.ReadTimeout:
                _logger.warning("TMDb search timeout", extra={"query": q})
                record_search_failure(SiteName.TMDB.value, "timeout")
            except Exception as e:
                _logger.error("TMDb search error", extra={"query": q, "exception": e})
                record_search_failure(SiteName.TMDB.value, "error")
        return results[offset : offset + page_size]


@SiteManager.register
class TMDB_TV(AbstractSite):
    SITE_NAME = SiteName.TMDB
    ID_TYPE = IdType.TMDB_TV
    URL_PATTERNS = [
        r"^\w+://www.themoviedb.org/tv/(\d+)[^/]*/?$",
        r"^\w+://www.themoviedb.org/tv/(\d+)[^/]*/seasons$",
    ]
    WIKI_PROPERTY_ID = "P4983"
    DEFAULT_MODEL = TVShow

    @classmethod
    def id_to_url(cls, id_value):
        return f"https://www.themoviedb.org/tv/{id_value}"

    def scrape(self):
        res_data = {}
        localized_title = []
        localized_desc = []
        for lang, lang_param in reversed(_get_preferred_languages().items()):
            api_url = f"https://api.themoviedb.org/3/tv/{self.id_value}?api_key={SiteConfig.system.tmdb_api_key}&language={lang_param}&append_to_response=external_ids,credits"
            res_data = BasicDownloader(api_url).download().json()
            if (
                res_data["original_name"] == res_data["name"]
                and res_data["original_language"].split("-")[0]
                != lang_param.split("-")[0]
            ):
                continue
            localized_title.append({"lang": lang, "text": res_data["name"]})
            if res_data.get("overview", "").strip():
                localized_desc.append({"lang": lang, "text": res_data["overview"]})

        title = res_data["name"]
        orig_title = res_data["original_name"]
        orig_lang = res_data["original_language"]
        if orig_title not in [t["text"] for t in localized_title]:
            localized_title.append({"lang": orig_lang, "text": orig_title})
        release_date = parse_partial_date(res_data["first_air_date"])
        imdb_code = res_data["external_ids"]["imdb_id"]
        # API returns minutes
        episode_run_time = res_data.get("episode_run_time") or []
        single_episode_length = episode_run_time[0] * 60 if episode_run_time else None
        genre = [x["name"] for x in res_data["genres"]]
        language = list(map(lambda x: x["name"], res_data["spoken_languages"]))
        brief = res_data["overview"]
        creators = res_data.get("created_by") or []
        credits = _extract_tmdb_credits(res_data.get("credits") or {})
        # TV shows rarely list a single series-level director; fall back to
        # "created_by" when crew Director entries are empty so the field stays
        # meaningful for Douban compatibility.
        director_people = credits["directors"] or creators
        director = [c["name"] for c in director_people]
        playwright = [c["name"] for c in credits["writers"]]
        producer = [c["name"] for c in credits["producers"]]
        actor = [c["name"] for c in credits["cast"]]
        origin_country = res_data.get("origin_country") or []

        related_people = credits["related_people"]
        seen_ids = {int(r["id_value"]) for r in related_people}
        for person in creators:
            pid = person.get("id")
            if pid and pid not in seen_ids:
                seen_ids.add(pid)
                related_people.append(
                    {
                        "model": "People",
                        "id_type": IdType.TMDB_Person,
                        "id_value": str(pid),
                        "url": f"https://www.themoviedb.org/person/{pid}",
                        "title": person.get("name") or "",
                    }
                )
        # TODO: use GET /configuration to get base url
        img_url = (
            ("https://image.tmdb.org/t/p/original/" + res_data["poster_path"])
            if res_data.get("poster_path") is not None
            else None
        )
        season_links = list(
            map(
                lambda s: {
                    "model": "TVSeason",
                    "id_type": IdType.TMDB_TVSeason,
                    "id_value": f"{self.id_value}-{s['season_number']}",
                    "title": s["name"],
                    "url": f"{self.url}/season/{s['season_number']}",
                },
                res_data["seasons"],
            )
        )
        pd = ResourceContent(
            metadata={
                "localized_title": localized_title,
                "localized_description": localized_desc,
                "title": title,
                "orig_title": orig_title,
                "orig_language": orig_lang,
                "imdb_code": imdb_code,
                "director": director,
                "playwright": playwright,
                "actor": actor,
                "producer": producer,
                "genre": genre,
                "release_date": release_date,
                "site": None,
                "origin_country": origin_country,
                "language": language,
                "season_count": res_data["number_of_seasons"],
                "season": None,
                "episodes": None,
                "single_episode_length": single_episode_length,
                "brief": brief,
                "cover_image_url": img_url,
                "related_resources": season_links
                + related_people,  # FIXME crawling them for now, but many douban tv season data may have wrong imdb links
            }
        )
        # Add external IDs to lookup_ids
        if imdb_code:
            pd.lookup_ids[IdType.IMDB] = imdb_code

        # Extract Wikidata ID if available in external_ids
        if "external_ids" in res_data and res_data["external_ids"].get("wikidata_id"):
            pd.lookup_ids[IdType.WikiData] = res_data["external_ids"]["wikidata_id"]
        _add_tvdb_id(pd, res_data.get("external_ids"), IdType.TVDB_Series)

        return pd


@SiteManager.register
class TMDB_TVSeason(AbstractSite):
    SITE_NAME = SiteName.TMDB
    ID_TYPE = IdType.TMDB_TVSeason
    URL_PATTERNS = [r"^\w+://www.themoviedb.org/tv/(\d+)[^/]*/season/(\d+)[^/]*/?$"]
    WIKI_PROPERTY_ID = ""
    DEFAULT_MODEL = TVSeason
    ID_PATTERN = r"^(\d+)-(\d+)$"

    @classmethod
    def url_to_id(cls, url: str):
        u = next(
            iter([re.match(p, url) for p in cls.URL_PATTERNS if re.match(p, url)]), None
        )
        return u[1] + "-" + u[2] if u else None

    @classmethod
    def id_to_url(cls, id_value):
        v = id_value.split("-")
        return f"https://www.themoviedb.org/tv/{v[0]}/season/{v[1]}"

    def scrape(self):
        if not self.id_value:
            raise ParseError(self, "id_value")
        v = self.id_value.split("-")
        show_id = v[0]
        season_id = v[1]
        site = TMDB_TV(TMDB_TV.id_to_url(show_id))
        show_resource = site.get_resource_ready(auto_create=False, auto_link=False)
        if not show_resource:
            raise ValueError(f"TMDB: failed to get show for season {self.url}")

        res_data = {}
        localized_title = []
        localized_desc = []
        for lang, lang_param in reversed(_get_preferred_languages().items()):
            api_url = f"https://api.themoviedb.org/3/tv/{show_id}/season/{season_id}?api_key={SiteConfig.system.tmdb_api_key}&language={lang_param}&append_to_response=external_ids,credits"
            res_data = BasicDownloader(api_url).download().json()
            localized_title.append({"lang": lang, "text": res_data["name"]})
            if res_data.get("overview", "").strip():
                localized_desc.append({"lang": lang, "text": res_data["overview"]})
        if not res_data.get("id"):
            raise ParseError(self, "id")
        d = res_data
        r = _copy_dict(
            res_data,
            {
                "name": "title",
                "overview": "brief",
                "air_date": "air_date",
                "season_number": 0,
                "external_ids": [],
            },
        )
        r["localized_title"] = localized_title
        r["localized_description"] = localized_desc
        r["release_date"] = parse_partial_date(res_data.get("air_date"))
        pd = ResourceContent(metadata=r)
        pd.metadata["title"] = (
            show_resource.metadata["title"] + " " + pd.metadata["title"]
        )
        # season endpoint has no origin_country; inherit from the show
        pd.metadata["origin_country"] = (
            show_resource.metadata.get("origin_country") or []
        )
        pd.metadata["required_resources"] = [
            {
                "model": "TVShow",
                "id_type": IdType.TMDB_TV,
                "id_value": show_id,
                "title": f"TMDB TV Show {show_id}",
                "url": f"https://www.themoviedb.org/tv/{show_id}",
            }
        ]
        credits = _extract_tmdb_credits(d.get("credits") or {})
        pd.metadata["director"] = [c["name"] for c in credits["directors"]]
        pd.metadata["playwright"] = [c["name"] for c in credits["writers"]]
        pd.metadata["producer"] = [c["name"] for c in credits["producers"]]
        pd.metadata["actor"] = [c["name"] for c in credits["cast"]]
        pd.metadata["related_resources"] = credits["related_people"]
        # Add external IDs to lookup_ids
        if d["external_ids"].get("imdb_id"):
            pd.lookup_ids[IdType.IMDB] = d["external_ids"].get("imdb_id")

        # Extract Wikidata ID if available
        if d["external_ids"].get("wikidata_id"):
            pd.lookup_ids[IdType.WikiData] = d["external_ids"].get("wikidata_id")
        _add_tvdb_id(pd, d.get("external_ids"), IdType.TVDB_Season)
        pd.metadata["cover_image_url"] = (
            ("https://image.tmdb.org/t/p/original/" + d["poster_path"])
            if d.get("poster_path")
            else None
        )
        pd.metadata["title"] = (
            pd.metadata["title"]
            if pd.metadata.get("title")
            else f"Season {d['season_number']}"
        )
        pd.metadata["episode_number_list"] = list(
            map(lambda ep: ep["episode_number"], d["episodes"])
        )
        pd.metadata["episode_count"] = len(pd.metadata["episode_number_list"])
        pd.metadata["single_episode_length"] = _season_episode_length(
            d["episodes"], show_resource.metadata.get("single_episode_length")
        )

        # use show's IMDB (for Season 1) or 1st episode's IMDB (if not Season 1) as this season's IMDB so that it can be compatible with TVSeason data from Douban
        if pd.lookup_ids.get(IdType.IMDB):
            # this should not happen
            _logger.warning("Unexpected IMDB id for TMDB tv season")
        elif pd.metadata.get("season_number") == 0:
            # Specials have no IMDb counterpart; a borrowed id would match Season 1
            pass
        elif pd.metadata.get("season_number") == 1:
            site = SiteManager.get_site_by_url(
                f"https://www.themoviedb.org/tv/{show_id}"
            )
            if site:
                res = site.get_resource_ready()
                pd.lookup_ids[IdType.IMDB] = (
                    res.other_lookup_ids.get(IdType.IMDB) if res else None
                )
        elif len(pd.metadata["episode_number_list"]) == 0:
            _logger.warning(
                "Unable to lookup IMDB id for TMDB tv season with zero episodes"
            )
        else:
            ep = pd.metadata["episode_number_list"][0]
            api_url2 = f"https://api.themoviedb.org/3/tv/{v[0]}/season/{v[1]}/episode/{ep}?api_key={SiteConfig.system.tmdb_api_key}&language={_get_language_code()}&append_to_response=external_ids,credits"
            d2 = BasicDownloader(api_url2).download().json()
            if not d2.get("id"):
                raise ParseError(self, "first episode id for season")
            # TMDB often gives the first episode the show's IMDb id, which
            # would match this season to Season 1. The episode's Wikidata id
            # names the episode, not the season, so it is not borrowed either.
            ep_imdb = d2["external_ids"].get("imdb_id")
            if ep_imdb and ep_imdb != show_resource.other_lookup_ids.get(IdType.IMDB):
                pd.lookup_ids[IdType.IMDB] = ep_imdb
        return pd


@SiteManager.register
class TMDB_TVEpisode(AbstractSite):
    SITE_NAME = SiteName.TMDB
    ID_TYPE = IdType.TMDB_TVEpisode
    URL_PATTERNS = [
        r"\w+://www.themoviedb.org/tv/(\d+)[^/]*/season/(\d+)/episode/(\d+)[^/]*$"
    ]
    WIKI_PROPERTY_ID = "P12559"
    DEFAULT_MODEL = TVEpisode
    ID_PATTERN = r"^(\d+)-(\d+)-(\d+)$"

    @classmethod
    def url_to_id(cls, url: str):
        u = next(
            iter([re.match(p, url) for p in cls.URL_PATTERNS if re.match(p, url)]), None
        )
        return u[1] + "-" + u[2] + "-" + u[3] if u else None

    @classmethod
    def id_to_url(cls, id_value):
        v = id_value.split("-")
        return f"https://www.themoviedb.org/tv/{v[0]}/season/{v[1]}/episode/{v[2]}"

    def scrape(self):
        if not self.id_value:
            raise ParseError(self, "id_value")
        v = self.id_value.split("-")
        show_id = v[0]
        season_id = v[1]
        episode_id = v[2]
        site = TMDB_TV(TMDB_TV.id_to_url(show_id))
        site.get_resource_ready(auto_create=False, auto_link=False)
        api_url = f"https://api.themoviedb.org/3/tv/{show_id}/season/{season_id}/episode/{episode_id}?api_key={SiteConfig.system.tmdb_api_key}&language={_get_language_code()}&append_to_response=external_ids,credits"
        d = BasicDownloader(api_url).download().json()
        if not d.get("id"):
            raise ParseError(self, "id")
        pd = ResourceContent(
            metadata=_copy_dict(
                d,
                {
                    "name": "title",
                    "overview": "brief",
                    # "air_date": "air_date",
                    "season_number": 0,
                    "episode_number": 0,
                    "external_ids": [],
                },
            )
        )
        pd.metadata["required_resources"] = [
            {
                "model": "TVSeason",
                "id_type": IdType.TMDB_TVSeason,
                "id_value": f"{show_id}-{season_id}",
                "title": f"TMDB TV Season {show_id}-{season_id}",
                "url": f"https://www.themoviedb.org/tv/{show_id}/season/{season_id}",
            }
        ]
        # Add external IDs to lookup_ids
        if d["external_ids"].get("imdb_id"):
            pd.lookup_ids[IdType.IMDB] = d["external_ids"].get("imdb_id")

        # Extract Wikidata ID if available
        if d["external_ids"].get("wikidata_id"):
            pd.lookup_ids[IdType.WikiData] = d["external_ids"].get("wikidata_id")
        _add_tvdb_id(pd, d.get("external_ids"), IdType.TVDB_Episode)
        pd.metadata["cover_image_url"] = (
            ("https://image.tmdb.org/t/p/original/" + d["poster_path"])
            if d.get("poster_path")
            else None
        )
        pd.metadata["title"] = (
            pd.metadata["title"]
            if pd.metadata["title"]
            else f"S{d['season_number']} E{d['episode_number']}"
        )

        # This redundant code is removed
        return pd


@SiteManager.register
class TMDB_Person(AbstractSite):
    SITE_NAME = SiteName.TMDB
    ID_TYPE = IdType.TMDB_Person
    URL_PATTERNS = [r"^\w+://www.themoviedb.org/person/(\d+)"]
    WIKI_PROPERTY_ID = "P4985"
    DEFAULT_MODEL = People
    SUPPORTS_PEOPLE_WORK_FETCH = True
    PEOPLE_WORKS_SOURCE_LABEL = "tmdb"

    @classmethod
    def id_to_url(cls, id_value):
        return f"https://www.themoviedb.org/person/{id_value}"

    def scrape(self):
        localized_name = []
        localized_bio = []
        res_data = {}
        for lang, lang_param in reversed(_get_preferred_languages().items()):
            api_url = (
                f"https://api.themoviedb.org/3/person/{self.id_value}"
                f"?api_key={SiteConfig.system.tmdb_api_key}"
                f"&language={lang_param}&append_to_response=external_ids"
            )
            res_data = BasicDownloader(api_url).download().json()
            if res_data.get("name"):
                localized_name.append({"lang": lang, "text": res_data["name"]})
            if res_data.get("biography", "").strip():
                localized_bio.append({"lang": lang, "text": res_data["biography"]})

        if not localized_name:
            raise ParseError(self, "name")
        name = res_data.get("name", "")
        img_url = (
            f"https://image.tmdb.org/t/p/original{res_data['profile_path']}"
            if res_data.get("profile_path")
            else None
        )
        pd = ResourceContent(
            metadata={
                "localized_name": localized_name,
                "localized_bio": localized_bio,
                "title": name,
                "birth_date": res_data.get("birthday"),
                "death_date": res_data.get("deathday"),
                "official_site": res_data.get("homepage"),
                "cover_image_url": img_url,
            }
        )
        ext = res_data.get("external_ids", {})
        if ext.get("imdb_id"):
            pd.lookup_ids[IdType.IMDB] = ext["imdb_id"]
        if ext.get("wikidata_id"):
            pd.lookup_ids[IdType.WikiData] = ext["wikidata_id"]
        return pd

    def fetch_people_work_urls(self) -> list[str]:
        """Return deduped Movie/TV TMDB URLs from /person/{id}/combined_credits.

        Returns an empty list on download or parse failure so background tasks stay
        resilient. The endpoint is single-response (not paginated).
        """
        if not self.id_value:
            return []
        api_url = (
            f"https://api.themoviedb.org/3/person/{self.id_value}/combined_credits"
            f"?api_key={SiteConfig.system.tmdb_api_key}"
        )
        try:
            data = BasicDownloader(api_url).download().json()
        except Exception as e:
            _logger.error(
                f"TMDB combined_credits fetch failed for {self.id_value}: {e}"
            )
            return []
        if not isinstance(data, dict):
            _logger.error(
                f"TMDB combined_credits response is invalid for {self.id_value}"
            )
            return []
        urls: set[str] = set()
        for entry in (data.get("cast") or []) + (data.get("crew") or []):
            if not isinstance(entry, dict):
                continue
            media_type = entry.get("media_type")
            tmdb_id = entry.get("id")
            template = TMDB_WORK_URL_TEMPLATES.get(media_type) if media_type else None
            if template and tmdb_id:
                urls.add(template.format(id=tmdb_id))
        return sorted(urls)


TMDB_WORK_URL_TEMPLATES = {
    "movie": "https://www.themoviedb.org/movie/{id}",
    "tv": "https://www.themoviedb.org/tv/{id}",
}


def tmdb_person_combined_credit_urls(tmdb_person_id: str) -> list[str]:
    return TMDB_Person(id_value=tmdb_person_id).fetch_people_work_urls()
