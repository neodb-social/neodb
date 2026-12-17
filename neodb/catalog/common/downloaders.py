import json
import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Tuple, Union, cast
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

import filetype
import httpx
import requests
from django.conf import settings
from django.core.cache import cache
from lxml import etree, html
from PIL import Image
from requests import Response
from requests.exceptions import RequestException
from requests.utils import requote_uri

from common.models import SiteConfig, register_language_cache_refresh
from common.sentry import count as sentry_count
from common.sentry import url_domain
from common.validators import is_valid_url, resolve_public_http_url

logger = logging.getLogger(__name__)

RESPONSE_OK = 0  # response is ready for pasring
RESPONSE_INVALID_CONTENT = -1  # content not valid but no need to retry
RESPONSE_NETWORK_ERROR = -2  # network error, retry next proxied url
RESPONSE_CENSORSHIP = -3  # censored, try sth special if possible
RESPONSE_QUOTA_EXCEEDED = -4

_mock_mode = False

# (timeout, retries) caps for downloads in the current context, set by
# short_requests(); None leaves the site config values in place
_request_limits: ContextVar[tuple[float, int] | None] = ContextVar(
    "downloader_request_limits", default=None
)


@contextmanager
def short_requests(timeout: float, retries: int = 1):
    """Cap the timeout and retries of every download made in this block.

    For a fetch done synchronously on behalf of another one, which must not
    hold its caller for the full configured timeout. Sites that talk HTTP
    without a downloader are not capped.
    """
    token = _request_limits.set((timeout, retries))
    try:
        yield
    finally:
        _request_limits.reset(token)


# query parameters that carry a credential; several sites (Google Books, Steam,
# TMDB) pass their API key this way, so a downloader URL must never reach a log
# or an error message verbatim
_SECRET_QUERY_KEYS = frozenset(
    {
        "key",
        "api_key",
        "apikey",
        "access_token",
        "token",
        "client_secret",
        "secret",
        "password",
        "sig",
        "signature",
    }
)


def redact_url(url: str | None) -> str:
    """Return `url` with the value of any credential-bearing query parameter
    replaced, leaving the rest intact so logs stay useful."""
    if not url:
        return ""
    try:
        parts = urlparse(url)
    except ValueError:
        return "<malformed url>"
    # Always rebuild from the parsed parts, never hand back `url` itself:
    # CodeQL tracks the raw string as tainted by the API key it may carry.
    redacted = [
        (k, "***" if k.lower() in _SECRET_QUERY_KEYS else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunparse(parts._replace(query=urlencode(redacted, safe="*")))


MAX_REDIRECTS = 10


def resolve_public_redirects(url: str, timeout: float) -> str:
    """Follow HEAD redirects against the public address checked for each hop."""
    current = httpx.URL(url)
    cookies = httpx.Cookies()
    for hop in range(MAX_REDIRECTS):
        ip = resolve_public_http_url(str(current), may_have_port=hop > 0)
        if not ip:
            raise ValueError("Host has no public address")
        logical = httpx.Request("HEAD", current)
        cookies.set_cookie_header(logical)
        # A new client per hop keeps cookies and TLS connections for hosts
        # sharing an IP separate. Resolve relative redirects against the name.
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.head(
                current.copy_with(host=ip),
                headers=logical.headers,
                extensions={"sni_hostname": current.raw_host.decode("ascii")},
            )
        response.request = logical
        cookies.extract_cookies(response)
        if not response.has_redirect_location:
            return str(current)
        current = current.join(response.headers["location"])
    raise ValueError("Too many redirects")


def request_with_checked_redirects(method: str, url: str, **kwargs: Any) -> Response:
    """Send `method` to `url` and follow redirects one hop at a time, refusing
    any hop that `is_valid_url` rejects, so a public URL cannot bounce the
    fetch to an internal host."""
    headers = dict(kwargs.pop("headers", None) or {})
    with requests.Session() as session:
        for _ in range(MAX_REDIRECTS):
            resp = session.request(
                method, url, headers=headers, allow_redirects=False, **kwargs
            )
            if not resp.is_redirect:
                return resp
            # as requests does: the header was decoded as latin-1 but is
            # almost always UTF-8, and the result must be a quoted URI
            location = resp.headers["location"].encode("latin1").decode("utf8")
            target = requote_uri(urljoin(url, location))
            if not is_valid_url(target, may_have_port=True):
                raise RequestException(
                    f"redirect to a non-public url: {redact_url(target)}"
                )
            before, after = urlparse(url), urlparse(target)
            if before.hostname != after.hostname or (
                before.scheme == "https" and after.scheme == "http"
            ):
                # as requests does on its own: credentials stay on the origin
                headers = {
                    k: v for k, v in headers.items() if k.lower() != "authorization"
                }
            url = target
    raise requests.TooManyRedirects(f"exceeded {MAX_REDIRECTS} redirects")


def use_local_response(func):
    def _func(args):
        set_mock_mode(True)
        try:
            func(args)
        finally:
            set_mock_mode(False)

    return _func


def set_mock_mode(enabled):
    global _mock_mode
    _mock_mode = enabled


def get_mock_mode():
    global _mock_mode
    return _mock_mode


def get_mock_file(url):
    fn = url.replace("***REMOVED***", "1234")  # Thank you, Github Action -_-!
    fn = re.sub(r"key=[*A-Za-z0-9_\-]+", "key_8964", fn)
    fn = re.sub(r"[^\w]", "_", fn)
    if len(fn) > 255:
        fn = fn[:255]
    return fn


_local_response_path = (
    str(Path(__file__).parent.parent.parent.absolute()) + "/test_data/"
)


class MockResponse:
    def __init__(self, url):
        self.url = url
        base = Path(_local_response_path).resolve()
        candidate = (base / get_mock_file(url)).resolve()
        if not candidate.is_relative_to(base):
            self.content = b"Error: response file not found"
            self.status_code = 404
            if ".jpg" not in self.url:
                logger.warning(f"invalid mock response path for {redact_url(url)}")
            return
        try:
            self.content = candidate.read_bytes()
            self.status_code = 200
        except Exception:
            self.content = b"Error: response file not found"
            self.status_code = 404
            if ".jpg" not in self.url:
                logger.warning(
                    f"local response not found for {redact_url(url)} in {base}"
                )

    @property
    def text(self):
        return self.content.decode("utf-8")

    def json(self):
        return json.load(StringIO(self.text))

    def html(self):
        return html.fromstring(  # may throw exception unexpectedly due to OS bug, see https://github.com/neodb-social/neodb/issues/5
            self.content.decode("utf-8")
        )

    def xml(self):
        return etree.fromstring(self.content, base_url=self.url)

    @property
    def headers(self):
        return {"content-type": "image/jpeg" if ".jpg" in self.url else "text/html"}


class DownloaderResponse(Response):
    url: str

    def html(self):
        return html.fromstring(  # may throw exception unexpectedly due to OS bug, see https://github.com/neodb-social/neodb/issues/5
            self.content.decode("utf-8")
        )

    def xml(self):
        return etree.fromstring(self.content, base_url=self.url)


class ScraperResponse:
    """Response class for scraper API results, similar to MockResponse."""

    def __init__(
        self,
        url: str,
        content: bytes,
        status_code: int = 200,
        headers: dict | None = None,
    ):
        self.url = url
        self.content = content
        self.status_code = status_code
        self._headers = headers or {"content-type": "text/html"}

    @property
    def text(self):
        return self.content.decode("utf-8")

    def json(self):
        return json.load(StringIO(self.text))

    def html(self):
        return html.fromstring(self.content.decode("utf-8"))

    def xml(self):
        return etree.fromstring(self.content, base_url=self.url)

    @property
    def headers(self):
        return self._headers


class DownloaderResponse2(httpx.Response):
    def html(self):
        return html.fromstring(self.content.decode("utf-8"))

    def xml(self):
        return etree.fromstring(self.content, base_url=str(self.url))


# Type alias for all response types returned by downloaders
ResponseType = Union[
    DownloaderResponse, DownloaderResponse2, MockResponse, ScraperResponse
]


class DownloadError(Exception):
    def __init__(self, downloader, msg=None):
        self.url = downloader.url
        self.logs = downloader.logs
        self.response_type = downloader.response_type
        if downloader.response_type == RESPONSE_INVALID_CONTENT:
            error = "Invalid Response"
        elif downloader.response_type == RESPONSE_NETWORK_ERROR:
            error = "Network Error"
        elif downloader.response_type == RESPONSE_CENSORSHIP:
            error = "Censored Content"
        elif downloader.response_type == RESPONSE_QUOTA_EXCEEDED:
            error = "API Quota Exceeded"
        else:
            error = "Unknown Error"
        self.message = (
            f"Download Failed: {error}{', ' + msg if msg else ''}, "
            f"url: {redact_url(self.url)}"
        )
        super().__init__(self.message)


class BasicDownloader:
    @staticmethod
    def get_accept_language():
        match settings.LANGUAGE_CODE:
            case "zh-hans":
                return "zh-CN,zh;q=0.8,zh-TW;q=0.7,zh-HK;q=0.5,en-US;q=0.3,en;q=0.2"
            case "zh-hant":
                return "zh-TW,zh-HK;q=0.7,zh;q=0.5,en-US;q=0.3,en;q=0.2"
            case _:
                return "en-US;q=0.3,en;q=0.2"

    headers = {
        # "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:107.0) Gecko/20100101 Firefox/107.0",
        "User-Agent": "Mozilla/5.0 (iPad; CPU OS 14_7_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.1.2 Mobile/15E148 Safari/604.1",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": get_accept_language(),
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
        "DNT": "1",
        "Upgrade-Insecure-Requests": "1",
        "Cache-Control": "no-cache",
    }

    @classmethod
    def _refresh_accept_language(cls) -> None:
        cls.headers["Accept-Language"] = cls.get_accept_language()

    @property
    def timeout(self):
        if hasattr(self, "_timeout"):
            t = self._timeout
        else:
            t = SiteConfig.system.downloader_request_timeout
        limits = _request_limits.get()
        return min(t, limits[0]) if limits else t

    @timeout.setter
    def timeout(self, value):
        self._timeout = value

    def __init__(
        self, url: str, headers: dict | None = None, timeout: float | None = None
    ):
        self.url = url
        self.response_type = RESPONSE_OK
        self.logs = []
        if headers:
            self.headers = headers
        if timeout:
            self.timeout = timeout

    def _record_download_invocation(self) -> None:
        if getattr(self, "_suppress_download_invocation_metric", False):
            self._suppress_download_invocation_metric = False
            return
        sentry_count(
            "catalog.download",
            attributes={"domain": url_domain(self.url)},
        )

    def _suppress_next_download_invocation_metric(self) -> None:
        self._suppress_download_invocation_metric = True

    def validate_response(self, response) -> int:
        if response is None:
            return RESPONSE_NETWORK_ERROR
        elif response.status_code == 200:
            return RESPONSE_OK
        elif response.status_code == 429:
            return RESPONSE_QUOTA_EXCEEDED
        else:
            return RESPONSE_INVALID_CONTENT

    def _download(
        self, url
    ) -> Tuple[DownloaderResponse | DownloaderResponse2 | MockResponse | None, int]:
        try:
            if not _mock_mode:
                resp = cast(
                    DownloaderResponse,
                    request_with_checked_redirects(
                        "GET", url, headers=self.headers, timeout=self.timeout
                    ),
                )
                resp.__class__ = DownloaderResponse
                if settings.DOWNLOADER_SAVEDIR:
                    savedir = Path(settings.DOWNLOADER_SAVEDIR).resolve()
                    target = (savedir / get_mock_file(url)).resolve()
                    if target.is_relative_to(savedir):
                        try:
                            with open(target, "w", encoding="utf-8") as fp:
                                fp.write(resp.text)
                        except Exception:
                            logger.warning("Save downloaded data failed.")
            else:
                resp = MockResponse(self.url)
            response_type = self.validate_response(resp)
            self.logs.append(
                {"response_type": response_type, "url": url, "exception": None}
            )
            return resp, response_type
        except RequestException as e:
            # logger.debug(f"RequestException: {e}")
            self.logs.append(
                {"response_type": RESPONSE_NETWORK_ERROR, "url": url, "exception": e}
            )
            return None, RESPONSE_NETWORK_ERROR

    def download(self) -> ResponseType:
        self._record_download_invocation()
        resp, self.response_type = self._download(self.url)
        if self.response_type == RESPONSE_OK and resp:
            return resp
        raise DownloadError(self)


# headers is a class attribute that callers also read directly (and spread into
# their own dicts), so the language entry is rewritten in place when the site
# language settings change rather than resolved per request.
register_language_cache_refresh(BasicDownloader._refresh_accept_language)


class BasicDownloader2(BasicDownloader):
    def _download(self, url):
        try:
            if not _mock_mode:
                resp = cast(
                    DownloaderResponse2,
                    httpx.get(url, headers=self.headers, timeout=self.timeout),
                )
                resp.__class__ = DownloaderResponse2
                if settings.DOWNLOADER_SAVEDIR:
                    savedir = Path(settings.DOWNLOADER_SAVEDIR).resolve()
                    target = (savedir / get_mock_file(url)).resolve()
                    if target.is_relative_to(savedir):
                        try:
                            with open(target, "w", encoding="utf-8") as fp:
                                fp.write(resp.text)
                        except Exception:
                            logger.warning("Save downloaded data failed.")
            else:
                resp = MockResponse(self.url)
            response_type = self.validate_response(resp)
            self.logs.append(
                {"response_type": response_type, "url": url, "exception": None}
            )

            return resp, response_type
        except (RequestException, httpx.HTTPError) as e:
            self.logs.append(
                {"response_type": RESPONSE_NETWORK_ERROR, "url": url, "exception": e}
            )
            return None, RESPONSE_NETWORK_ERROR

    def download(self) -> ResponseType:
        self._record_download_invocation()
        resp, self.response_type = self._download(self.url)
        if self.response_type == RESPONSE_OK and resp:
            return resp
        raise DownloadError(self)


class ProxiedDownloader(BasicDownloader):
    def get_proxied_urls(self):
        if not SiteConfig.system.downloader_proxy_list:
            return [self.url]
        urls = []
        for p in SiteConfig.system.downloader_proxy_list:
            urls.append(p.replace("__URL__", quote(self.url)))
        return urls

    def get_special_proxied_url(self):
        return (
            SiteConfig.system.downloader_backup_proxy.replace(
                "__URL__", quote(self.url)
            )
            if SiteConfig.system.downloader_backup_proxy
            else None
        )

    def download(self):
        self._record_download_invocation()
        urls = self.get_proxied_urls()
        last_try = False
        url = urls.pop(0) if len(urls) else None
        resp = None
        resp_type = None
        while url:
            resp, resp_type = self._download(url)
            if (
                resp_type == RESPONSE_OK
                or resp_type == RESPONSE_INVALID_CONTENT
                or last_try
            ):
                url = None
            elif resp_type == RESPONSE_CENSORSHIP:
                url = self.get_special_proxied_url()
                last_try = True
            else:  # resp_type == RESPONSE_NETWORK_ERROR:
                url = urls.pop(0) if len(urls) else None
        assert resp_type is not None
        self.response_type = resp_type
        if self.response_type == RESPONSE_OK and resp:
            return resp
        else:
            raise DownloadError(self)


class RetryDownloader(BasicDownloader):
    def download(self):
        self._record_download_invocation()
        retries = SiteConfig.system.downloader_retries
        limits = _request_limits.get()
        if limits:
            retries = min(retries, limits[1])
        total_retries = retries
        while retries:
            retries -= 1
            resp, self.response_type = self._download(self.url)
            if self.response_type == RESPONSE_OK and resp:
                return resp
            elif self.response_type != RESPONSE_NETWORK_ERROR and retries == 0:
                raise DownloadError(self)
            elif retries > 0:
                logger.debug("Retry " + self.url)
                time.sleep((total_retries - retries) * 0.5)
        raise DownloadError(self, "max out of retries")


class CachedDownloader(BasicDownloader):
    def download(self):
        self._record_download_invocation()
        cache_key = "dl:" + self.url
        resp = cache.get(cache_key)
        if resp:
            self.response_type = RESPONSE_OK
        else:
            self._suppress_next_download_invocation_metric()
            resp = super().download()
            if self.response_type == RESPONSE_OK:
                cache.set(
                    cache_key, resp, timeout=SiteConfig.system.downloader_cache_timeout
                )
        return resp


class ImageDownloaderMixin:
    # Non-standard MIME types that should be treated as standard image MIMEs.
    # Many CDNs return these for valid JPEG bytes.
    _MIME_ALIASES = {
        "image/jpg": "image/jpeg",
        "image/x-jpg": "image/jpeg",
        "image/pjpeg": "image/jpeg",
    }

    def __init__(self, url: str, referer=None):
        self.extention = None
        if referer is not None:
            # copy: headers is the class dict shared by every downloader
            self.headers = {**self.headers, "Referer": referer}
        super().__init__(url)  # type: ignore

    def validate_response(self, response):
        if response and response.status_code == 200:
            try:
                content_type = response.headers.get("content-type", "")
                mime = content_type.partition(";")[0].strip().lower()
                mime = self._MIME_ALIASES.get(mime, mime)
                if mime.startswith("image/svg+xml"):
                    self.extention = "svg"
                    return RESPONSE_OK
                file_type = filetype.get_type(mime=mime) if mime else None
                if file_type is None or not (file_type.mime or "").startswith("image/"):
                    # Fall back to magic-byte sniffing -- some CDNs send empty
                    # or non-standard Content-Type for valid images. The
                    # declared type must not be trusted when it is not an
                    # image: filetype maps application/octet-stream, which
                    # proxies commonly return, to the EOT font type.
                    file_type = filetype.guess(response.content)
                if file_type is None or not (file_type.mime or "").startswith("image/"):
                    # a blocked or hotlink-protected cover is served as an
                    # error page, which is an expected third-party outcome
                    logger.warning(
                        f"Unsupported image type: {content_type}",
                        extra={"url": redact_url(response.url)},
                    )
                    return RESPONSE_NETWORK_ERROR
                self.extention = file_type.extension
                raw_img = response.content
                img = Image.open(BytesIO(raw_img))
                img.load()  # corrupted image will trigger exception
                return RESPONSE_OK
            except Exception as e:
                logger.error(
                    f"Invalid downloaded image {e}",
                    extra={"url": redact_url(response.url)},
                )
                return RESPONSE_NETWORK_ERROR
        if response and response.status_code >= 400 and response.status_code < 500:
            return RESPONSE_INVALID_CONTENT
        else:
            return RESPONSE_NETWORK_ERROR

    @classmethod
    def download_image(cls, image_url, page_url, headers=None):
        if image_url and not get_mock_mode() and not is_valid_url(image_url):
            logger.warning(
                "Blocked image download from non-public URL",
                extra={"url": image_url},
            )
            return None, None
        imgdl: BasicDownloader = cls(image_url, page_url)  # type:ignore
        if headers is not None:
            imgdl.headers = headers
        try:
            image = imgdl.download().content
            image_extention = imgdl.extention  # type:ignore
            return image, image_extention
        except Exception:
            return None, None


class BasicImageDownloader(ImageDownloaderMixin, BasicDownloader):
    pass


class ProxiedImageDownloader(ImageDownloaderMixin, ProxiedDownloader):
    pass


class ScrapDownloader(BasicDownloader):
    """
    Downloader that uses third-party scraping APIs with JavaScript rendering support.

    Supported providers:
      - scrapfly    : https://scrapfly.io
      - decodo      : https://decodo.com
      - scraperapi  : https://scraperapi.com
      - scrapingbee : https://scrapingbee.com
      - custom      : Custom URL template

    Configuration (via Django settings):
      DOWNLOADER_PROVIDERS         - Comma-separated list of providers to try in order
      DOWNLOADER_SCRAPFLY_KEY      - Scrapfly API key
      DOWNLOADER_DECODO_TOKEN      - Decodo Base64 Basic auth token
      DOWNLOADER_SCRAPERAPI_KEY    - ScraperAPI key
      DOWNLOADER_SCRAPINGBEE_KEY   - ScrapingBee API key
      DOWNLOADER_CUSTOMSCRAPER_URL - Custom URL with __URL__ and __SELECTOR__ placeholders
    """

    def __init__(
        self,
        url: str,
        headers: dict | None = None,
        timeout: float | None = None,
        wait_for_selector: str | None = None,
    ):
        super().__init__(url, headers, timeout)
        self.wait_for_selector = wait_for_selector

    def _scrape_with_scrapfly(self, api_key: str) -> Tuple[ResponseType | None, int]:
        """Scrape using Scrapfly API."""
        params = {
            "key": api_key,
            "url": self.url,
            "render_js": "true",
        }
        if self.wait_for_selector:
            params["wait_for_selector"] = self.wait_for_selector

        api_url = f"https://api.scrapfly.io/scrape?{urlencode(params)}"

        try:
            response = requests.get(api_url, timeout=self.timeout)

            if response.status_code == 200:
                data = response.json()
                content = data.get("result", {}).get("content", "")
                resp = ScraperResponse(self.url, content.encode("utf-8"))

                self.logs.append(
                    {
                        "response_type": RESPONSE_OK,
                        "url": api_url,
                        "provider": "scrapfly",
                        "exception": None,
                    }
                )
                return resp, RESPONSE_OK
            elif response.status_code == 429:
                reject_code = response.headers.get("X-Scrapfly-Reject-Code", "")
                reject_desc = response.headers.get("X-Scrapfly-Reject-Description", "")
                logger.warning(
                    f"Scrapfly quota exceeded: {reject_code} - {reject_desc}"
                )
                self.logs.append(
                    {
                        "response_type": RESPONSE_QUOTA_EXCEEDED,
                        "url": api_url,
                        "provider": "scrapfly",
                        "exception": f"{reject_code}: {reject_desc}",
                    }
                )
                return None, RESPONSE_QUOTA_EXCEEDED
            else:
                self.logs.append(
                    {
                        "response_type": RESPONSE_NETWORK_ERROR,
                        "url": api_url,
                        "provider": "scrapfly",
                        "exception": f"HTTP {response.status_code}",
                    }
                )
                return None, RESPONSE_NETWORK_ERROR

        except Exception as e:
            logger.debug(f"Scrapfly error: {e}")
            self.logs.append(
                {
                    "response_type": RESPONSE_NETWORK_ERROR,
                    "url": api_url,
                    "provider": "scrapfly",
                    "exception": e,
                }
            )
            return None, RESPONSE_NETWORK_ERROR

    def _scrape_with_decodo(self, token: str) -> Tuple[ResponseType | None, int]:
        """Scrape using Decodo Web Scraping API."""
        api_url = "https://scraper-api.decodo.com/v2/scrape"
        payload: dict[str, Any] = {
            "target": "universal",
            "url": self.url,
            "headless": "html",
        }

        if self.wait_for_selector:
            payload["browser_actions"] = [
                {
                    "type": "wait_for_element",
                    "selector": {"type": "css", "value": self.wait_for_selector},
                    "timeout_s": 30,
                }
            ]

        headers = {"Authorization": f"Basic {token}"}

        try:
            response = requests.post(
                api_url, json=payload, headers=headers, timeout=self.timeout
            )

            if response.status_code == 200:
                data = response.json()
                content = data.get("results", [{}])[0].get("content", "")
                resp = ScraperResponse(self.url, content.encode("utf-8"))

                self.logs.append(
                    {
                        "response_type": RESPONSE_OK,
                        "url": api_url,
                        "provider": "decodo",
                        "exception": None,
                    }
                )
                return resp, RESPONSE_OK
            elif response.status_code == 429:
                logger.warning("Decodo quota exceeded")
                self.logs.append(
                    {
                        "response_type": RESPONSE_QUOTA_EXCEEDED,
                        "url": api_url,
                        "provider": "decodo",
                        "exception": response.text,
                    }
                )
                return None, RESPONSE_QUOTA_EXCEEDED
            else:
                self.logs.append(
                    {
                        "response_type": RESPONSE_NETWORK_ERROR,
                        "url": api_url,
                        "provider": "decodo",
                        "exception": f"HTTP {response.status_code}",
                    }
                )
                return None, RESPONSE_NETWORK_ERROR

        except Exception as e:
            logger.debug(f"Decodo error: {e}")
            self.logs.append(
                {
                    "response_type": RESPONSE_NETWORK_ERROR,
                    "url": api_url,
                    "provider": "decodo",
                    "exception": e,
                }
            )
            return None, RESPONSE_NETWORK_ERROR

    def _scrape_with_scraperapi(self, api_key: str) -> Tuple[ResponseType | None, int]:
        """Scrape using ScraperAPI."""
        params = {
            "api_key": api_key,
            "url": self.url,
            "render": "true",
        }
        if self.wait_for_selector:
            params["wait_for_selector"] = self.wait_for_selector

        api_url = f"https://api.scraperapi.com?{urlencode(params)}"

        try:
            response = requests.get(api_url, timeout=self.timeout)

            if response.status_code == 200:
                resp = ScraperResponse(
                    self.url, response.content, headers=dict(response.headers)
                )

                self.logs.append(
                    {
                        "response_type": RESPONSE_OK,
                        "url": api_url,
                        "provider": "scraperapi",
                        "exception": None,
                    }
                )
                return resp, RESPONSE_OK
            elif response.status_code == 429:
                logger.warning("ScraperAPI quota exceeded")
                self.logs.append(
                    {
                        "response_type": RESPONSE_QUOTA_EXCEEDED,
                        "url": api_url,
                        "provider": "scraperapi",
                        "exception": response.text,
                    }
                )
                return None, RESPONSE_QUOTA_EXCEEDED
            else:
                self.logs.append(
                    {
                        "response_type": RESPONSE_NETWORK_ERROR,
                        "url": api_url,
                        "provider": "scraperapi",
                        "exception": f"HTTP {response.status_code}",
                    }
                )
                return None, RESPONSE_NETWORK_ERROR

        except Exception as e:
            logger.debug(f"ScraperAPI error: {e}")
            self.logs.append(
                {
                    "response_type": RESPONSE_NETWORK_ERROR,
                    "url": api_url,
                    "provider": "scraperapi",
                    "exception": e,
                }
            )
            return None, RESPONSE_NETWORK_ERROR

    def _scrape_with_scrapingbee(self, api_key: str) -> Tuple[ResponseType | None, int]:
        """Scrape using ScrapingBee API."""
        params = {
            "api_key": api_key,
            "url": self.url,
            "render_js": "true",
            "premium_proxy": "true",
        }
        if self.wait_for_selector:
            params["wait_for"] = self.wait_for_selector

        api_url = f"https://app.scrapingbee.com/api/v1/?{urlencode(params)}"

        try:
            response = requests.get(api_url, timeout=self.timeout)

            if response.status_code == 200:
                resp = ScraperResponse(
                    self.url, response.content, headers=dict(response.headers)
                )

                self.logs.append(
                    {
                        "response_type": RESPONSE_OK,
                        "url": api_url,
                        "provider": "scrapingbee",
                        "exception": None,
                    }
                )
                return resp, RESPONSE_OK
            elif response.status_code == 429:
                logger.warning("ScrapingBee quota exceeded")
                self.logs.append(
                    {
                        "response_type": RESPONSE_QUOTA_EXCEEDED,
                        "url": api_url,
                        "provider": "scrapingbee",
                        "exception": response.text,
                    }
                )
                return None, RESPONSE_QUOTA_EXCEEDED
            else:
                self.logs.append(
                    {
                        "response_type": RESPONSE_NETWORK_ERROR,
                        "url": api_url,
                        "provider": "scrapingbee",
                        "exception": f"HTTP {response.status_code}",
                    }
                )
                return None, RESPONSE_NETWORK_ERROR

        except Exception as e:
            logger.debug(f"ScrapingBee error: {e}")
            self.logs.append(
                {
                    "response_type": RESPONSE_NETWORK_ERROR,
                    "url": api_url,
                    "provider": "scrapingbee",
                    "exception": e,
                }
            )
            return None, RESPONSE_NETWORK_ERROR

    def _scrape_with_custom(self, custom_url: str) -> Tuple[ResponseType | None, int]:
        """Scrape using custom URL template (backup provider)."""
        if not self.url.startswith(("http://", "https://")) or not is_valid_url(
            self.url
        ):
            return None, RESPONSE_NETWORK_ERROR
        # Validate custom_url is a proper URL with a server-controlled host before substitution
        custom_parsed = urlparse(custom_url)
        if custom_parsed.scheme not in ("http", "https") or not custom_parsed.netloc:
            logger.error("DOWNLOADER_CUSTOMSCRAPER_URL is not a valid http/https URL")
            return None, RESPONSE_NETWORK_ERROR
        api_url = custom_url.replace("__URL__", quote(self.url, safe=""))
        if self.wait_for_selector:
            api_url = api_url.replace(
                "__SELECTOR__", quote(self.wait_for_selector, safe="")
            )
        # Ensure substitution did not alter the configured host (prevents SSRF via template injection)
        api_parsed = urlparse(api_url)
        if (
            api_parsed.scheme != custom_parsed.scheme
            or api_parsed.netloc != custom_parsed.netloc
        ):
            logger.error(
                "SSRF check failed: api_url host does not match custom_url template"
            )
            return None, RESPONSE_NETWORK_ERROR

        try:
            response = requests.get(api_url, timeout=self.timeout)

            if response.status_code == 200:
                resp = ScraperResponse(
                    self.url, response.content, headers=dict(response.headers)
                )

                self.logs.append(
                    {
                        "response_type": RESPONSE_OK,
                        "url": api_url,
                        "provider": "custom",
                        "exception": None,
                    }
                )
                return resp, RESPONSE_OK
            else:
                self.logs.append(
                    {
                        "response_type": RESPONSE_NETWORK_ERROR,
                        "url": api_url,
                        "provider": "custom",
                        "exception": f"HTTP {response.status_code}",
                    }
                )
                return None, RESPONSE_NETWORK_ERROR

        except Exception as e:
            logger.debug(f"Custom provider error: {e}")
            self.logs.append(
                {
                    "response_type": RESPONSE_NETWORK_ERROR,
                    "url": api_url,
                    "provider": "custom",
                    "exception": e,
                }
            )
            return None, RESPONSE_NETWORK_ERROR

    def _scrape_with_provider(self, provider: str) -> Tuple[ResponseType | None, int]:
        """Scrape using the specified provider."""
        sentry_count(
            "catalog.scraper",
            attributes={"domain": url_domain(self.url), "provider": provider},
        )
        logger.debug(f"Fetching {self.url} with {provider}...")
        if provider == "scrapfly":
            api_key = SiteConfig.system.downloader_scrapfly_key
            if not api_key:
                logger.debug("DOWNLOADER_SCRAPFLY_KEY not configured")
                return None, RESPONSE_NETWORK_ERROR
            return self._scrape_with_scrapfly(api_key)

        elif provider == "decodo":
            token = SiteConfig.system.downloader_decodo_token
            if not token:
                logger.debug("DOWNLOADER_DECODO_TOKEN not configured")
                return None, RESPONSE_NETWORK_ERROR
            return self._scrape_with_decodo(token)

        elif provider == "scraperapi":
            api_key = SiteConfig.system.downloader_scraperapi_key
            if not api_key:
                logger.debug("DOWNLOADER_SCRAPERAPI_KEY not configured")
                return None, RESPONSE_NETWORK_ERROR
            return self._scrape_with_scraperapi(api_key)

        elif provider == "scrapingbee":
            api_key = SiteConfig.system.downloader_scrapingbee_key
            if not api_key:
                logger.debug("DOWNLOADER_SCRAPINGBEE_KEY not configured")
                return None, RESPONSE_NETWORK_ERROR
            return self._scrape_with_scrapingbee(api_key)

        elif provider == "custom":
            custom_url = SiteConfig.system.downloader_customscraper_url
            if not custom_url:
                logger.debug("DOWNLOADER_CUSTOMSCRAPER_URL not configured")
                return None, RESPONSE_NETWORK_ERROR
            return self._scrape_with_custom(custom_url)

        else:
            logger.error(f"Unknown provider: {provider}")
            return None, RESPONSE_NETWORK_ERROR

    def get_providers(self):
        """Get list of providers to try, from settings."""
        providers_str = SiteConfig.system.downloader_providers
        if not providers_str:
            return []
        return [p.strip() for p in providers_str.split(",") if p.strip()]

    def get_backup_provider(self):
        """Get the backup provider (custom scraper)."""
        return "custom" if SiteConfig.system.downloader_customscraper_url else None

    def download(self) -> ResponseType:
        """Download using configured scraping providers in order, with custom as backup."""
        # Fall back to BasicDownloader behavior when in mock mode or no providers configured
        if _mock_mode:
            return super().download()

        providers = self.get_providers()

        if not providers:
            # No scraping providers configured, fall back to basic download
            logger.debug("No scraping providers configured, using basic download")
            return super().download()

        self._record_download_invocation()
        resp = None
        resp_type = None

        # Try each configured provider
        for provider in providers:
            resp, resp_type = self._scrape_with_provider(provider)
            if resp_type == RESPONSE_OK and resp is not None:
                # let subclasses reject challenge/error pages served with HTTP 200
                resp_type = self.validate_response(resp)

            if resp_type == RESPONSE_OK and resp is not None:
                self.response_type = resp_type
                return resp
            elif resp_type == RESPONSE_INVALID_CONTENT:
                # Don't retry on invalid content
                break
            elif resp_type == RESPONSE_CENSORSHIP:
                # Try backup provider for censored content
                break
            # Continue to next provider on network error or quota exceeded

        # Try backup provider if main providers failed and not already tried
        backup = self.get_backup_provider()
        if backup and backup not in providers:
            logger.debug(f"Trying backup provider: {backup}")
            resp, resp_type = self._scrape_with_provider(backup)
            if resp_type == RESPONSE_OK and resp is not None:
                resp_type = self.validate_response(resp)

        assert resp_type is not None
        self.response_type = resp_type
        if self.response_type == RESPONSE_OK and resp:
            return resp
        else:
            raise DownloadError(self)
