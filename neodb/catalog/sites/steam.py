import logging

import dateparser
from django.conf import settings

from catalog.common import *
from catalog.common.rate_limit import RateLimitedDownloader, RedisRateLimiter
from catalog.models import *
from common.models import SiteConfig, parse_partial_date
from common.models.lang import SITE_PREFERRED_LANGUAGES
from journal.models.renderers import html_to_text

from .igdb import search_igdb_by_3p_url

_logger = logging.getLogger(__name__)

# the store API is undocumented; it answers 429 once about 200 requests land in
# a 5-minute window, and scrape() makes one request per preferred language
steam_store_limiter = RedisRateLimiter(key="ratelimit:store.steampowered.com", rate=0.6)


def _get_preferred_languages():
    langs = {}
    for la in SITE_PREFERRED_LANGUAGES:
        if la == "zh":
            langs.update({"zh-cn": "zh-CN", "zh-tw": "zh-TW"})
            # zh-HK data is not good
        else:
            langs[la] = la
    return langs


STEAM_PREFERRED_LANGS = _get_preferred_languages()


@SiteManager.register
class Steam(AbstractSite):
    SITE_NAME = SiteName.Steam
    ID_TYPE = IdType.Steam
    URL_PATTERNS = [r"\w+://store\.steampowered\.com/app/(\d+)"]
    WIKI_PROPERTY_ID = "P1733"
    DEFAULT_MODEL = Game
    api_key: str = ""

    @classmethod
    def id_to_url(cls, id_value):
        return "https://store.steampowered.com/app/" + str(id_value)

    def download(self, lang):
        api_url = (
            f"https://store.steampowered.com/api/appdetails?appids={self.id_value}"
        )
        key = self.api_key or SiteConfig.system.steam_api_key
        if key:
            api_url += f"&key={key}"
        headers = {
            "User-Agent": settings.NEODB_USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": STEAM_PREFERRED_LANGS[lang],
        }
        return (
            RateLimitedDownloader(api_url, steam_store_limiter, headers=headers)
            .download()
            .json()
        )

    def scrape(self):
        i = search_igdb_by_3p_url(self.url)
        pd = i.scrape() if i else ResourceContent()

        en_data = {}
        localized_title = []
        localized_desc = []
        for lang in STEAM_PREFERRED_LANGS.keys():
            data = self.download(lang).get(self.id_value, {}).get("data", {})
            name = data.get("name")
            if not name:
                continue
            if lang == "en":
                en_data = data
            localized_title.append({"lang": lang, "text": name})
            desc = html_to_text(data["detailed_description"])
            localized_desc.append({"lang": lang, "text": desc})
        if not en_data:
            en_data = self.download("en").get(self.id_value, {}).get("data", {})
        if not en_data or not en_data.get("name"):
            raise ParseError(self, "id")
        # Steam dates may be year-only ("2011") or localized free text
        # ("18 Apr, 2011"); keep partial precision, then fall back to
        # dateparser instead of storing raw text
        release_date_raw = en_data.get("release_date", {}).get("date")
        release_date = parse_partial_date(release_date_raw)
        if not release_date and release_date_raw:
            parsed = dateparser.parse(release_date_raw)
            release_date = parsed.strftime("%Y-%m-%d") if parsed else None
        # merge data from IGDB, use localized Steam data if available
        d = {
            "developer": en_data.get("developers", []),
            "publisher": en_data.get("publishers", []),
            "release_date": release_date,
            "genre": [g["description"] for g in en_data.get("genres", [])],
            "platform": ["windows"],
        }
        d.update(pd.metadata)
        d.update(
            {
                "localized_title": localized_title,
                "localized_description": localized_desc,
            }
        )
        pd.metadata = d

        # try Steam images if no image from IGDB;
        # header.jpg is horizontal, so prefer vertical covers when available
        header = en_data.get("header_image")
        if header and pd.cover_image is None:
            candidates = dict.fromkeys(
                header.replace("header.jpg", asset)
                for asset in (
                    "library_600x900_2x.jpg",
                    "library_600x900.jpg",
                    "hero_capsule.jpg",
                    "header.jpg",
                )
            )
            for cover in candidates:
                img, ext = BasicImageDownloader.download_image(cover, self.url)
                if img is not None:
                    pd.cover_image = img
                    pd.cover_image_extention = ext
                    pd.metadata["cover_image_url"] = cover
                    break
        return pd
