import base64
import functools
import hashlib
import logging
import random
import re
import secrets
import string
import typing
from enum import StrEnum
from urllib.parse import quote, urlencode, urlparse

import django_rq
import requests
from redis.exceptions import RedisError
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, RequestAborted
from django.db import models, transaction
from django.db.models import Count
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

# from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _

from user_messages import api as messages

from common.models import SiteConfig, jsondata
from common.sentry import count as sentry_count
from common.validators import is_valid_url
from mastodon import withdrawals
from mastodon.http import delete, get, post, put
from mastodon.misskey import MisskeyClient, misskey_scope
from takahe.utils import Takahe

from .common import SocialAccount

logger = logging.getLogger(__name__)

if typing.TYPE_CHECKING:
    from catalog.models import Item
    from journal.models.common import Content, VisibilityType


class TootVisibilityEnum(StrEnum):
    PUBLIC = "public"
    PRIVATE = "private"
    DIRECT = "direct"
    UNLISTED = "unlisted"


_sites_cache_key = "login_sites"

# See https://docs.joinmastodon.org/methods/accounts/

# returns user info
# retruns the same info as verify account credentials
# GET
API_GET_ACCOUNT = "/api/v1/accounts/:id"

# returns user info if valid, 401 if invalid
# GET
API_VERIFY_ACCOUNT = "/api/v1/accounts/verify_credentials"

# obtain token
# GET
API_OBTAIN_TOKEN = "/oauth/token"

# obatin auth code
# GET
API_OAUTH_AUTHORIZE = "/oauth/authorize"

# revoke token
# POST
API_REVOKE_TOKEN = "/oauth/revoke"

# relationships
# GET
API_GET_RELATIONSHIPS = "/api/v1/accounts/relationships"

# toot
# POST
API_PUBLISH_TOOT = "/api/v1/statuses"

# create new app
# POST
API_CREATE_APP = "/api/v1/apps"

# search
# GET
API_SEARCH = "/api/v2/search"

USER_AGENT = settings.NEODB_USER_AGENT


def get_api_domain(domain):
    app = MastodonApplication.objects.filter(domain_name=domain).first()
    return app.api_domain if app and app.api_domain else domain


# low level api below


_BOOST_METRIC_ATTRS = {"platform": "mastodon", "mode": "boost"}


def _http_error(response: requests.Response) -> str:
    """HTTP status plus the Mastodon `error` field when the body carries one."""
    try:
        j = response.json()
        error = j.get("error") if isinstance(j, dict) else None
    except ValueError:
        error = None
    s = f"HTTP {response.status_code}"
    return f"{s}: {str(error)[:200]}" if error else s


def boost_toot(domain, token, toot_url) -> tuple[bool, str]:
    """Return (success, reason); reason is shown in the crosspost failure list."""

    def failed(reason: str) -> tuple[bool, str]:
        logger.warning(f"Error boosting {toot_url} on {domain}: {reason}")
        sentry_count("crosspost.failure", attributes=_BOOST_METRIC_ATTRS)
        return False, reason

    headers = {
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {token}",
    }
    url = (
        "https://"
        + domain
        + API_SEARCH
        + "?type=statuses&resolve=true&q="
        + quote(toot_url)
    )
    try:
        response = get(url, headers=headers)
        if response.status_code != 200:
            return failed(
                str(_("Unable to search the post on {domain}: {error}")).format(
                    domain=domain, error=_http_error(response)
                )
            )
        j = response.json()
        if "statuses" in j and len(j["statuses"]) > 0:
            s = j["statuses"][0]
            url_id = toot_url.split("/posts/")[-1]
            url_id2 = s["uri"].split("/posts/")[-1]
            if s["uri"] != toot_url and s["url"] != toot_url and url_id != url_id2:
                logger.warning(
                    f"Error status url mismatch {s['uri']} or {s['uri']} != {toot_url}"
                )
                return failed(
                    str(_("{domain} returned a different post.")).format(domain=domain)
                )
            if s["reblogged"]:
                logger.warning(f"Already boosted {toot_url}")
                # TODO unboost and boost again?
                # treat already-boosted as success (idempotent)
                sentry_count("crosspost.success", attributes=_BOOST_METRIC_ATTRS)
                return True, ""
            url = (
                "https://"
                + domain
                + API_PUBLISH_TOOT
                + "/"
                + j["statuses"][0]["id"]
                + "/reblog"
            )
            response = post(url, headers=headers)
            if response.status_code != 200:
                return failed(
                    str(_("Unable to boost the post on {domain}: {error}")).format(
                        domain=domain, error=_http_error(response)
                    )
                )
            sentry_count("crosspost.success", attributes=_BOOST_METRIC_ATTRS)
            return True, ""
        return failed(str(_("Post not found on {domain}.")).format(domain=domain))
    except Exception as e:
        return failed(
            str(_("Unable to boost the post on {domain}: {error}")).format(
                domain=domain, error=e
            )
        )


def delete_toot(api_domain, access_token, toot_id):
    headers = {
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {access_token}",
    }
    url = "https://" + api_domain + API_PUBLISH_TOOT + "/" + toot_id
    try:
        response = delete(url, headers=headers)
        if response.status_code != 200:
            logger.warning(f"Error DELETE {url} {response.status_code}")
    except Exception as e:
        logger.warning(f"Error deleting {e}")


def post_toot2(
    api_domain: str,
    access_token: str,
    content: str,
    visibility: TootVisibilityEnum,
    update_id: str | None = None,
    reply_to_id: str | None = None,
    sensitive: bool = False,
    spoiler_text: str | None = None,
    attachments: list = [],
):
    headers = {
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {access_token}",
        "Idempotency-Key": random_string_generator(16),
    }
    base_url = "https://" + api_domain
    response = None
    url = base_url + API_PUBLISH_TOOT
    payload: dict[str, object] = {
        "status": content,
        "visibility": visibility,
    }
    if reply_to_id:
        payload["in_reply_to_id"] = reply_to_id
    if spoiler_text:
        payload["spoiler_text"] = spoiler_text
    if sensitive:
        payload["sensitive"] = True
    media_ids = []
    for atta in attachments:
        try:
            media_id = (
                post(
                    base_url + "/api/v1/media",
                    headers=headers,
                    data={},
                    files={"file": atta},
                )
                .json()
                .get("id")
            )
            media_ids.append(media_id)
        except Exception as e:
            logger.warning(f"Error uploading image {e}")
        headers["Idempotency-Key"] = random_string_generator(16)
    if media_ids:
        payload["media_ids[]"] = media_ids
    try:
        if update_id:
            response = put(url + "/" + update_id, headers=headers, data=payload)
        if not update_id or (response is not None and response.status_code != 200):
            headers["Idempotency-Key"] = random_string_generator(16)
            response = post(url, headers=headers, data=payload)
        if response is not None and response.status_code != 200:
            headers["Idempotency-Key"] = random_string_generator(16)
            payload["in_reply_to_id"] = None
            response = post(url, headers=headers, data=payload)
        if response is not None and response.status_code == 201:
            response.status_code = 200
        if response is not None and response.status_code != 200:
            logger.warning(f"Error {url} {response.status_code}")
    except Exception as e:
        logger.warning(f"Error posting {e}")
        response = None
    return response


def _get_redirect_uris(server_version: str) -> str:
    v = server_version or ""
    # GoToSocial, Mitra and a few others reject more than one redirect uri
    allow_multiple_redir = not (
        re.search(r"Pixelfed|Friendica|Mitra", v) or v.startswith("0.")
    )
    u = settings.SITE_INFO["site_url"] + "/account/login/oauth"
    if not allow_multiple_redir:
        return u
    uris = [u]
    for d in SiteConfig.system.alternative_domains:
        d = d.strip().lower()
        if not d:
            continue
        alt = f"https://{d}/account/login/oauth"
        if alt not in uris:
            uris.append(alt)
    return "\n".join(uris)


def _response_error(response: requests.Response) -> str:
    """Server-side reason for a failed request, for logs and error messages."""
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(data, dict):
        return str(data.get("error_description") or data.get("error") or "")[:200]
    return ""


def _get_scopes(server_version: str) -> str:
    return (
        settings.MASTODON_LEGACY_CLIENT_SCOPE
        if re.search(r"Pixelfed|Friendica", server_version or "")
        else SiteConfig.system.mastodon_client_scope
    )


def _force_recreate_app(server_version):
    # Preserves prior `re.match(r".+(Sharkey|Firefish).+")` behavior:
    # require at least one character on each side of the name so a bare
    # version string like "Sharkey" does not trigger app recreation.
    # Anchored single-`.` lookarounds replace the linearly-backtracking
    # `.+` quantifiers (CodeQL py/polynomial-redos).
    return re.search(r".(Sharkey|Firefish).", server_version or "")


def create_app(domain_name, server_version):
    url = "https://" + domain_name + API_CREATE_APP
    if not is_valid_url(url):
        raise ValueError(f"Invalid instance domain {domain_name}")
    payload = {
        "client_name": SiteConfig.system.site_name,
        "scopes": _get_scopes(server_version),
        "redirect_uris": _get_redirect_uris(server_version),
        "website": settings.SITE_INFO["site_url"],
    }
    response = post(url, data=payload, headers={"User-Agent": USER_AGENT})
    return response


def webfinger(site, username) -> dict | None:
    url = f"https://{site}/.well-known/webfinger?resource=acct:{username}@{site}"
    try:
        response = get(url, headers={"User-Agent": USER_AGENT})
        if response.status_code != 200:
            logger.warning(f"Error webfinger {username}@{site} {response.status_code}")
            return None
        j = response.json()
        return j
    except Exception:
        logger.warning(f"Error webfinger {username}@{site}")
        return None


def random_string_generator(n):
    s = string.ascii_letters + string.punctuation + string.digits
    return "".join(random.choice(s) for i in range(n))


def verify_account(site, token):
    url = "https://" + get_api_domain(site) + API_VERIFY_ACCOUNT
    try:
        response = get(
            url, headers={"User-Agent": USER_AGENT, "Authorization": f"Bearer {token}"}
        )
        return response.status_code, (
            response.json() if response.status_code == 200 else None
        )
    except Exception:
        return -1, None


def get_related_acct_list(site, token, api):
    api_domain = get_api_domain(site)
    url = "https://" + api_domain + api
    results = []
    while url:
        try:
            response = get(
                url,
                headers={"User-Agent": USER_AGENT, "Authorization": f"Bearer {token}"},
            )
            url = None
            if response.status_code == 200:
                r: list[dict[str, str]] = response.json()
                results.extend(
                    map(
                        lambda u: (
                            (
                                u["acct"]
                                if u["acct"].find("@") != -1
                                else u["acct"] + "@" + site
                            )
                            if "acct" in u
                            else u
                        ),
                        r,
                    )
                )
                if "Link" in response.headers:
                    for ls in response.headers["Link"].split(","):
                        li = ls.strip().split(";")
                        if li[1].strip() == 'rel="next"':
                            next_url = li[0].strip().replace(">", "").replace("<", "")
                            # the bearer token goes along, so stay on the API host
                            parsed = urlparse(next_url)
                            if (
                                parsed.scheme == "https"
                                and (parsed.hostname or "").lower()
                                == api_domain.lower()
                            ):
                                url = next_url
        except Exception as e:
            logger.warning(f"Error GET {url} : {e}")
            url = None
    return results


def _domain_delegates_to(domain: str, login_domain: str) -> bool:
    """Whether `domain` points its well-known discovery at `login_domain`,
    as a split-domain instance does with host-meta: a redirect to the web
    domain, or an lrdd template on it."""
    # some setups redirect only webfinger, so that counts as well
    for url in (
        f"https://{domain}/.well-known/host-meta",
        f"https://{domain}/.well-known/webfinger?resource=acct:probe@{domain}",
    ):
        if not is_valid_url(url):
            return False
        try:
            response = get(url, headers={"User-Agent": USER_AGENT})
        except Exception:
            continue
        if 300 <= response.status_code < 400:
            location = response.headers.get("location", "")
            if urlparse(location).hostname == login_domain.lower():
                return True
        elif (
            response.status_code == 200
            and f"https://{login_domain.lower()}/" in response.text.lower()
        ):
            return True
    return False


class UnsupportedMastodonAPI(ValueError):
    """The remote endpoint does not implement the Mastodon API."""


def supports_misskey_oauth(domain: str) -> bool:
    origin = f"https://{domain}"
    url = origin + "/.well-known/oauth-authorization-server"
    if not is_valid_url(url) or urlparse(url).hostname != domain:
        return False
    try:
        response = get(url, headers={"User-Agent": USER_AGENT})
        if response.status_code != 200:
            return False
        meta = response.json()
        return (
            isinstance(meta, dict)
            and meta.get("issuer") in (origin, origin + "/")
            and meta.get("authorization_endpoint") == origin + API_OAUTH_AUTHORIZE
            and meta.get("token_endpoint") == origin + API_OBTAIN_TOKEN
            and "read:account" in (meta.get("scopes_supported") or [])
            and "S256" in (meta.get("code_challenge_methods_supported") or [])
        )
    except requests.RequestException, ValueError, TypeError:
        return False


def detect_server_info(login_domain: str) -> tuple[str, str, str]:
    url = f"https://{login_domain}/api/v1/instance"
    if not is_valid_url(url):
        logger.warning(f"Blocked instance probe to non-public domain {login_domain}")
        raise Exception(f"Invalid instance domain {login_domain}")
    try:
        response = get(url, headers={"User-Agent": USER_AGENT})
    except Exception as e:
        logger.warning(f"Error connecting {login_domain}", extra={"exception": e})
        raise Exception(f"Error connecting to instance {login_domain}")
    if response.status_code != 200:
        logger.warning(f"Error in response from {login_domain} {response.status_code}")
        message = f"Instance {login_domain} returned error code {response.status_code}"
        if response.status_code in (404, 405, 501):
            raise UnsupportedMastodonAPI(message)
        raise ValueError(message)
    try:
        j = response.json()
        domain = j["uri"].lower().split("//")[-1].split("/")[0]
        server_version = j["version"]
        if not domain or not isinstance(server_version, str):
            raise ValueError("Invalid instance metadata")
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        logger.warning(
            f"Error parsing response from {login_domain}", extra={"exception": e}
        )
        raise UnsupportedMastodonAPI(
            f"Instance {login_domain} returned invalid data"
        ) from e
    api_domain = domain
    if domain != login_domain:
        url = f"https://{domain}/api/v1/instance"
        if not is_valid_url(url):
            logger.warning(f"Blocked instance probe to non-public domain {domain}")
            api_domain = login_domain
        else:
            try:
                response = get(url, headers={"User-Agent": USER_AGENT})
                response.json()
            except Exception:
                api_domain = login_domain
        if api_domain == login_domain and not _domain_delegates_to(
            domain, login_domain
        ):
            # the instance claims a domain it does not serve; without this
            # check any host could bind an unregistered domain to itself and
            # then answer verify_credentials as any user of that domain
            logger.warning(f"{login_domain} claims {domain} without delegation")
            raise Exception(f"Instance {login_domain} returned invalid data")
    logger.info(
        f"detect_server_info: {login_domain} {domain} {api_domain} {server_version}"
    )
    return domain, api_domain, server_version


def verify_client(mast_app) -> bool | None:
    """False means Mastodon rejected the client credentials, None is inconclusive."""
    payload = {
        "client_id": mast_app.client_id,
        "client_secret": mast_app.client_secret,
        "scope": _get_scopes(mast_app.server_version),
        "grant_type": "client_credentials",
    }
    headers = {"User-Agent": USER_AGENT}
    url = "https://" + (mast_app.api_domain or mast_app.domain_name) + API_OBTAIN_TOKEN
    if not is_valid_url(url):
        logger.warning(f"Blocked client token request to {url}")
        return None
    try:
        response = post(url, data=payload, headers=headers)
    except Exception as e:
        logger.warning(f"Error {url} {e}")
        return None
    try:
        data = response.json()
    except ValueError as e:
        logger.warning(f"Error {url} non-JSON response: {e}")
        return None
    if isinstance(data, dict):
        if response.status_code == 200 and data.get("access_token"):
            return True
        if response.status_code in (400, 401) and data.get("error") == "invalid_client":
            return False
    logger.warning(
        f"Inconclusive client token response from {url}: {response.status_code}"
    )
    return None


def obtain_token(site, code, request):
    """Returns token if success else None."""
    mast_app = MastodonApplication.objects.get(domain_name=site)
    verifier = request.session.pop("misskey_code_verifier", None)
    payload = {
        "redirect_uri": request.build_absolute_uri(reverse("mastodon:oauth")),
        "grant_type": "authorization_code",
        "code": code,
    }
    domain = mast_app.api_domain or site
    issuer = request.GET.get("iss")
    if issuer and issuer.rstrip("/") != f"https://{domain}":
        return None, None
    if mast_app.is_misskey:
        if not verifier or not is_valid_url(f"https://{domain}{API_OBTAIN_TOKEN}"):
            return None, None
        payload.update(
            client_id=request.build_absolute_uri(reverse("users:login")),
            scope=request.session.pop("misskey_scope", "read:account"),
            code_verifier=verifier,
        )
    else:
        payload.update(
            client_id=mast_app.client_id,
            client_secret=mast_app.client_secret,
            scope=_get_scopes(mast_app.server_version),
        )
    url = (
        "https://"
        + (mast_app.proxy_to if mast_app.is_proxy else domain)
        + API_OBTAIN_TOKEN
    )
    headers = {"User-Agent": USER_AGENT}
    try:
        response = post(url, data=payload, headers=headers)
    except Exception as e:
        logger.warning(f"Error {url} {e}")
        return None, None
    if response.status_code != 200:
        # the payload carries the client secret and the authorization code
        logger.warning(f"Error {url} {response.status_code}")
        return None, None
    try:
        data = response.json()
    except ValueError as e:
        logger.warning(f"Error {url} non-JSON response: {e}")
        return None, None
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
        return None, None
    return data["access_token"], data.get("refresh_token", "")


def get_toot_visibility(visibility, user) -> TootVisibilityEnum:
    if visibility == 2:
        return TootVisibilityEnum.DIRECT
    elif visibility == 1:
        return TootVisibilityEnum.PRIVATE
    elif user.preference.post_public_mode == 0:
        return TootVisibilityEnum.PUBLIC
    else:
        return TootVisibilityEnum.UNLISTED


def get_or_create_fediverse_application(login_domain: str):
    domain = login_domain
    app = MastodonApplication.objects.filter(domain_name__iexact=domain).first()
    if not app:
        app = MastodonApplication.objects.filter(api_domain__iexact=domain).first()
    if app:
        if not app.is_misskey and _force_recreate_app(app.server_version):
            logger.warning(f"Force recreate app for {login_domain}")
            data = create_app(app.api_domain, app.server_version).json()
            app.app_id = data["id"]
            app.client_id = data["client_id"]
            app.client_secret = data["client_secret"]
            app.vapid_key = data.get("vapid_key", "")
            app.save()
        return app
    if SiteConfig.system.mastodon_login_whitelist:
        logger.warning(f"Disallowed to create app for {domain}")
        raise ValueError("Unsupported instance")
    if login_domain.lower() in settings.SITE_DOMAINS:
        raise ValueError("Unsupported instance")
    try:
        return _register_mastodon_application(login_domain)
    except UnsupportedMastodonAPI:
        if not supports_misskey_oauth(login_domain):
            raise
        app, _ = MastodonApplication.objects.get_or_create(
            domain_name=login_domain,
            defaults={"api_domain": login_domain, "is_misskey": True},
        )
        return app


def _register_mastodon_application(login_domain):
    domain, api_domain, server_version = detect_server_info(login_domain)
    if (
        domain.lower() in settings.SITE_DOMAINS
        or api_domain.lower() in settings.SITE_DOMAINS
    ):
        raise ValueError("Unsupported instance")
    if "neodb/" in server_version:
        raise ValueError("Unsupported instance type")
    if login_domain != domain:
        app = MastodonApplication.objects.filter(domain_name__iexact=domain).first()
        if app:
            return app
    response = create_app(api_domain, server_version)
    if response.status_code not in (200, 201):
        detail = _response_error(response)
        logger.error(
            f"Error creating app for {domain} on {api_domain}: {response.status_code} {detail}"
        )
        msg = f"Error creating app, code: {response.status_code}"
        message = f"{msg} ({detail})" if detail else msg
        if response.status_code in (400, 404, 405, 422, 501):
            raise UnsupportedMastodonAPI(message)
        raise ValueError(message)
    try:
        data = response.json()
    except ValueError as e:
        raise UnsupportedMastodonAPI("Error creating app, invalid response") from e
    if not isinstance(data, dict) or not all(
        data.get(k) for k in ("id", "client_id", "client_secret")
    ):
        raise UnsupportedMastodonAPI("Error creating app, invalid response")
    app, created = MastodonApplication.objects.get_or_create(
        domain_name=domain.lower(),
        defaults={
            "api_domain": api_domain.lower(),
            "server_version": server_version,
            "app_id": data["id"],
            "client_id": data["client_id"],
            "client_secret": data["client_secret"],
            "vapid_key": data.get("vapid_key", ""),
        },
    )
    if created and app.needs_application_vacuum_workaround:
        verify_client(app)
    return app


def get_mastodon_login_url(app, login_domain, request):
    state = secrets.token_urlsafe(32)
    params = {
        "redirect_uri": request.build_absolute_uri(reverse("mastodon:oauth")),
        "response_type": "code",
        "state": state,
    }
    if app.is_misskey:
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        request.session["misskey_code_verifier"] = verifier
        scope = misskey_scope(SiteConfig.system.mastodon_client_scope)
        request.session["misskey_scope"] = scope
        params.update(
            client_id=request.build_absolute_uri(reverse("users:login")),
            scope=scope,
            code_challenge=base64.urlsafe_b64encode(digest)
            .rstrip(b"=")
            .decode("ascii"),
            code_challenge_method="S256",
        )
    else:
        request.session.pop("misskey_code_verifier", None)
        request.session.pop("misskey_scope", None)
        params.update(client_id=app.client_id, scope=_get_scopes(app.server_version))
    request.session["mastodon_oauth_state"] = state
    return f"https://{login_domain}{API_OAUTH_AUTHORIZE}?{urlencode(params)}"


class MastodonApplication(models.Model):
    domain_name = models.CharField(_("site domain name"), max_length=200, unique=True)
    api_domain = models.CharField(_("domain for api call"), max_length=200, blank=True)
    server_version = models.CharField(_("type and verion"), max_length=200, blank=True)
    app_id = models.CharField(_("in-site app id"), max_length=200)
    client_id = models.CharField(_("client id"), max_length=200)
    client_secret = models.CharField(_("client secret"), max_length=200)
    vapid_key = models.CharField(_("vapid key"), max_length=200, null=True, blank=True)
    star_mode = models.PositiveIntegerField(
        _("0: unicode moon; 1: custom emoji"), blank=False, default=0
    )
    max_status_len = models.PositiveIntegerField(
        _("max toot len"), blank=False, default=500
    )
    last_reachable_date = models.DateTimeField(null=True, default=None)
    disabled = models.BooleanField(default=False)
    is_misskey = models.BooleanField(default=False)
    is_proxy = models.BooleanField(default=False, blank=True)
    proxy_to = models.CharField(max_length=100, blank=True, default="")

    def __str__(self):
        return self.domain_name

    def detect_configurations(self) -> None:
        api_domain = self.api_domain or self.domain_name
        url = f"https://{api_domain}/api/v1/instance"
        response = get(url, headers={"User-Agent": settings.NEODB_USER_AGENT})
        if response.status_code == 200:
            j = response.json()
            max_chars = (
                j.get("configuration", {}).get("statuses", {}).get("max_characters")
                if isinstance(j, dict)
                else None
            )
            if max_chars:
                self.max_status_len = max_chars
        url = f"https://{api_domain}/api/v1/custom_emojis"
        response = get(url, headers={"User-Agent": settings.NEODB_USER_AGENT})
        if response.status_code == 200:
            j = response.json()
            shortcodes = {
                e["shortcode"]
                for e in (j if isinstance(j, list) else [])
                if isinstance(e, dict) and isinstance(e.get("shortcode"), str)
            }
            required = {
                settings.STAR_SOLID.strip(":"),
                settings.STAR_HALF.strip(":"),
                settings.STAR_EMPTY.strip(":"),
            }
            # use custom emoji only if every star used by render_rating exists,
            # and reset to unicode if any was removed since last check
            self.star_mode = 1 if required <= shortcodes else 0

    @property
    def mastodon_release(self) -> tuple[int, int, int] | None:
        if self.is_misskey or "(compatible;" in self.server_version:
            return None
        match = re.match(r"([0-9]+)\.([0-9]+)\.([0-9]+)", self.server_version)
        return (int(match[1]), int(match[2]), int(match[3])) if match else None

    @property
    def should_verify_client(self) -> bool:
        release = self.mastodon_release
        # Proxy registrations exchange codes at a separately configured endpoint.
        return not self.is_proxy and release is not None and release[0] >= 4

    @property
    def needs_application_vacuum_workaround(self) -> bool:
        # Mastodon 4.2.0–4.2.8 deleted unused apps older than one day.
        # https://github.com/mastodon/mastodon/pull/30316
        release = self.mastodon_release
        return release is not None and (4, 2, 0) <= release < (4, 2, 9)

    def verify(self):
        return verify_client(self)

    def refresh(self):
        # Another worker may already have repaired the credentials we verified.
        with transaction.atomic():
            rejected = MastodonApplication.objects.select_for_update().filter(
                pk=self.pk,
                client_id=self.client_id,
                client_secret=self.client_secret,
                api_domain=self.api_domain,
                domain_name=self.domain_name,
                is_proxy=False,
                disabled=False,
            )
            if not rejected.exists():
                return False
            response = create_app(
                self.api_domain or self.domain_name, self.server_version
            )
            if response.status_code not in (200, 201):
                logger.error(
                    f"Error creating app for {self.domain_name} on {self.api_domain}: {response.status_code} {_response_error(response)}"
                )
                return False
            data = response.json()
            self.app_id = data["id"]
            self.client_id = data["client_id"]
            self.client_secret = data["client_secret"]
            self.vapid_key = data.get("vapid_key", "")
            self.save(
                update_fields=["app_id", "client_id", "client_secret", "vapid_key"]
            )
        if self.needs_application_vacuum_workaround:
            verify_client(self)
        logger.info(f"Refreshed {self.api_domain}")
        return True


class Mastodon:
    @staticmethod
    def get_sites():
        sites = cache.get(_sites_cache_key, [])
        if not sites:
            sites = list(
                MastodonAccount.objects.values("domain")
                .annotate(total=Count("domain"))
                .order_by("-total")
                .values_list("domain", flat=True)
            )
            cache.set(_sites_cache_key, sites, timeout=3600 * 8)

    @staticmethod
    def obtain_token(domain: str, code: str, request: HttpRequest):
        return obtain_token(domain, code, request)

    @staticmethod
    def generate_auth_url(domain: str, request):
        login_domain = (
            domain.strip().lower().split("//")[-1].split("/")[0].split("@")[-1]
        )
        app = get_or_create_fediverse_application(login_domain)
        login_url = get_mastodon_login_url(
            app, app.api_domain or app.domain_name, request
        )
        request.session["mastodon_domain"] = app.domain_name
        return login_url

    @staticmethod
    def authenticate(domain, access_token, refresh_token) -> "MastodonAccount | None":
        mastodon_account = MastodonAccount()
        mastodon_account.domain = domain
        mastodon_account.access_token = access_token
        mastodon_account.refresh_token = refresh_token
        if mastodon_account.refresh(save=False):
            existing_account = MastodonAccount.objects.filter(
                uid=mastodon_account.uid,
                domain=mastodon_account.domain,
            ).first()
            if not existing_account:
                existing_account = MastodonAccount.objects.filter(
                    handle=mastodon_account.handle,
                    domain=mastodon_account.domain,
                ).first()
                if existing_account:
                    if mastodon_account.is_misskey:
                        # A reused handle does not prove ownership of the previous UID.
                        return None
                    # this is only needed if server is Firefish
                    logger.warning(
                        f"USER ID CHANGED: {existing_account.uid} -> {mastodon_account.uid} for {existing_account.handle}"
                    )
                    existing_account.uid = mastodon_account.uid
            if existing_account:
                existing_account.handle = mastodon_account.handle
                existing_account.access_token = mastodon_account.access_token
                existing_account.refresh_token = mastodon_account.refresh_token
                existing_account.account_data = mastodon_account.account_data
                existing_account.save(
                    update_fields=["uid", "handle", "access_data", "account_data"]
                )
                return existing_account
            # for fresh account, ping them for convenience
            Takahe.fetch_remote_identity(mastodon_account.handle)
            return mastodon_account


def _misskey_profile(user, domain):
    if not isinstance(user, dict) or user.get("host") is not None:
        return None
    uid = user.get("id")
    username = user.get("username")
    if not isinstance(uid, str) or not uid or len(uid) > 255:
        return None
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", username):
        return None
    return {
        "id": uid,
        "username": username,
        "display_name": user.get("name") or username,
        "avatar": user.get("avatarUrl") or "",
        "locked": user.get("isLocked"),
        "note": str(escape(user.get("description") or "")),
        "url": f"https://{domain}/@{username}",
        "created_at": user.get("createdAt"),
        "muted_instances": user.get("mutedInstances") or [],
    }


class MastodonAccount(SocialAccount):
    class CrosspostMode(models.IntegerChoices):
        BOOST = 0, _("Boost")
        POST = 1, _("New Post")

    access_token = jsondata.EncryptedTextField(
        json_field_name="access_data", default=""
    )
    refresh_token = jsondata.EncryptedTextField(
        json_field_name="access_data", default=""
    )
    display_name = jsondata.CharField(json_field_name="account_data", default="")
    username = jsondata.CharField(json_field_name="account_data", default="")
    avatar = jsondata.CharField(json_field_name="account_data", default="")
    locked = jsondata.BooleanField(json_field_name="account_data", null=True)
    note = jsondata.CharField(json_field_name="account_data", default="")
    url = jsondata.CharField(json_field_name="account_data", default="")

    crosspost_mode = jsondata.IntegerField(
        json_field_name="preference_data", choices=CrosspostMode.choices, default=0
    )

    def webfinger(self) -> dict | None:
        acct = self.handle
        site = self.domain
        url = f"https://{site}/.well-known/webfinger?resource=acct:{acct}"
        try:
            response = get(url, headers={"User-Agent": settings.NEODB_USER_AGENT})
            if response.status_code != 200:
                logger.warning(f"Error webfinger {acct} {response.status_code}")
                return None
            j = response.json()
            return j
        except Exception:
            logger.warning(f"Error webfinger {acct}")
            return None

    @functools.cached_property
    def _application(self) -> MastodonApplication | None:
        return MastodonApplication.objects.filter(domain_name=self.domain).first()

    @property
    def application(self) -> MastodonApplication | None:
        return self._application

    @property
    def is_misskey(self) -> bool:
        return bool(self._application and self._application.is_misskey)

    @functools.cached_property
    def _api_domain(self) -> str:
        app = self.application
        return app.api_domain if app and app.api_domain else self.domain

    @property
    def _misskey(self) -> MisskeyClient:
        return MisskeyClient(self._api_domain, self.access_token or "")

    def rating_to_emoji(self, rating_grade: int | None) -> str:
        from journal.models.renderers import render_rating

        app = self.application
        return render_rating(rating_grade, app.star_mode if app else 0)

    def _get(self, url: str):
        url = url if url.startswith("https://") else f"https://{self._api_domain}{url}"
        headers = {
            "User-Agent": settings.NEODB_USER_AGENT,
            "Authorization": f"Bearer {self.access_token}",
        }
        return get(url, headers=headers)

    def _post(self, url: str, data, files=None):
        url = url if url.startswith("https://") else f"https://{self._api_domain}{url}"
        return post(
            url,
            data=data,
            files=files,
            headers={
                "User-Agent": settings.NEODB_USER_AGENT,
                "Authorization": f"Bearer {self.access_token}",
                "Idempotency-Key": random_string_generator(16),
            },
        )

    def _delete(self, url: str, data, files=None):
        url = url if url.startswith("https://") else f"https://{self._api_domain}{url}"
        return delete(
            url,
            headers={
                "User-Agent": settings.NEODB_USER_AGENT,
                "Authorization": f"Bearer {self.access_token}",
            },
        )

    def _put(self, url: str, data, files=None):
        url = url if url.startswith("https://") else f"https://{self._api_domain}{url}"
        return put(
            url,
            data=data,
            files=files,
            headers={
                "User-Agent": settings.NEODB_USER_AGENT,
                "Authorization": f"Bearer {self.access_token}",
                "Idempotency-Key": random_string_generator(16),
            },
        )

    def verify_account(self):
        try:
            if self.is_misskey:
                url = f"https://{self._api_domain}/api/i"
                if not is_valid_url(url):
                    return -1, None
                response = post(
                    url,
                    json={},
                    headers={
                        "User-Agent": USER_AGENT,
                        "Authorization": f"Bearer {self.access_token}",
                    },
                )
                if response.status_code != 200:
                    return response.status_code, None
                return 200, _misskey_profile(response.json(), self.domain)
            response = self._get("/api/v1/accounts/verify_credentials")
            return response.status_code, (
                response.json() if response.status_code == 200 else None
            )
        except Exception:
            return -1, None

    def get_related_accounts(self, api_path):
        if api_path in ["followers", "following"]:
            url = f"/api/v1/accounts/{self.account_data['id']}/{api_path}"
        else:
            url = f"/api/v1/{api_path}"
        results = []
        while url:
            try:
                response = self._get(url)
                url = None
                if response.status_code == 200:
                    r: list[dict[str, str]] = response.json()
                    results.extend(
                        map(
                            lambda u: (
                                (
                                    u["acct"]
                                    if u["acct"].find("@") != -1
                                    else u["acct"] + "@" + self.domain
                                )
                                if "acct" in u
                                else u
                            ),
                            r,
                        )
                    )
                    if "Link" in response.headers:
                        for ls in response.headers["Link"].split(","):
                            li = ls.strip().split(";")
                            if li[1].strip() == 'rel="next"':
                                url = li[0].strip().replace(">", "").replace("<", "")
            except Exception as e:
                logger.warning(f"Error GET {url} : {e}")
                url = None
        return results

    def check_alive(self, save=True):
        self.last_refresh = timezone.now()
        if not self.webfinger():
            logger.warning(f"Unable to fetch web finger for {self}")
            return False
        self.last_reachable = timezone.now()
        if save:
            self.save_fields("last_reachable")
        return True

    def refresh(self, save=True):
        code, mastodon_account = self.verify_account()
        self.last_refresh = timezone.now()
        if code == 401:
            logger.warning(f"Refresh mastodon data error 401 for {self}")
            # self.access_token = ""
            # if save:
            #     self.save(update_fields=["access_data"])
            return False
        if not mastodon_account:
            logger.warning(f"Refresh mastodon data error {code} for {self}")
            return False
        handle = f"{mastodon_account['username']}@{self.domain}"
        uid = mastodon_account["id"]
        if self.uid != uid:
            if self.uid:
                logger.warning(f"user id changed {self.uid} -> {uid}")
            self.uid = uid
        if self.handle != handle:
            if self.handle:
                logger.warning(f"username changed {self.handle} -> {handle}")
            self.handle = handle
        self.account_data = mastodon_account
        if save:
            self.save_fields("uid", "handle", "account_data", "last_refresh")
        return True

    def refresh_graph(self, save=True):
        if self.is_misskey:
            try:
                graph = self._misskey.relationships(self.uid, self.domain)
            except (RequestAborted, PermissionDenied) as exc:
                logger.warning(
                    "Unable to refresh Misskey relationships for %s: %s", self, exc
                )
                return False
            # Commit only a complete snapshot, including when a later page fails.
            for field, handles in graph.items():
                setattr(self, field, handles)
            self.domain_blocks = []
        else:
            self.followers = self.get_related_accounts("followers")
            self.following = self.get_related_accounts("following")
            self.mutes = self.get_related_accounts("mutes")
            self.blocks = self.get_related_accounts("blocks")
            self.domain_blocks = self.get_related_accounts("domain_blocks")
        if save:
            self.save_fields(
                "followers", "following", "mutes", "blocks", "domain_blocks"
            )
        return True

    def sync_graph(self):
        if not self.pk:
            return 0
        c = 0

        def get_identity_ids(accts: list):
            return set(
                MastodonAccount.objects.filter(handle__in=accts).values_list(
                    "user__identity", flat=True
                )
            ) - {None}

        def get_identity_ids_in_domains(domains: list):
            return set(
                MastodonAccount.objects.filter(domain__in=domains).values_list(
                    "user__identity", flat=True
                )
            ) - {None}

        assert self.user is not None
        me = self.user.identity.pk

        follow_targets = get_identity_ids(self.following)
        already_following = Takahe.get_existing_following_ids(me, follow_targets)
        for target_identity in follow_targets - already_following:
            Takahe.follow(me, target_identity, True)
            c += 1

        block_targets = get_identity_ids(self.blocks) | get_identity_ids_in_domains(
            self.domain_blocks
        )
        already_blocking = Takahe.get_existing_blocking_ids(me, block_targets)
        for target_identity in block_targets - already_blocking:
            Takahe.block(me, target_identity)
            c += 1

        mute_targets = get_identity_ids(self.mutes)
        if (
            self.is_misskey
            and (domains := self.account_data.get("muted_instances"))
            and "read:mutes"
            in misskey_scope(SiteConfig.system.mastodon_client_scope).split()
        ):
            mute_targets |= get_identity_ids_in_domains(domains)
        already_muting = Takahe.get_existing_muting_ids(me, mute_targets)
        for target_identity in mute_targets - already_muting:
            Takahe.mute(me, target_identity)
            c += 1

        return c

    def boost(self, post_url: str) -> tuple[bool, str]:
        if self.is_misskey:
            try:
                assert self.user is not None
                self._misskey.renote(
                    post_url, self.uid, self.user.preference.post_public_mode
                )
            except RequestAborted as exc:
                logger.warning("Misskey renote on %s failed: %s", self.domain, exc)
                sentry_count("crosspost.failure", attributes=_BOOST_METRIC_ATTRS)
                return False, str(exc)
            sentry_count("crosspost.success", attributes=_BOOST_METRIC_ATTRS)
            return True, ""
        return boost_toot(self._api_domain, self.access_token, post_url)

    @staticmethod
    def _boost_linked_post(account_pk, owner_pk, post_url: str):
        # Fetch the current grant. The account may have been refreshed or
        # unlinked since the share was requested.
        account = MastodonAccount.objects.filter(
            pk=account_pk, user_id=owner_pk
        ).first()
        if not account or not account.user:
            return
        try:
            boosted, _reason = account.boost(post_url)
        except PermissionDenied:
            messages.error(
                account.user,
                _(
                    "Reconnect your Fediverse account, then share this post again: {url}"
                ).format(url=post_url),
                meta={"url": account.get_reauthorize_url()},
            )
            return
        if not boosted:
            messages.error(
                account.user, _("Your Fediverse account could not boost a recent post.")
            )

    def boost_later(self, post_url: str):
        if self.is_misskey:
            if self.user:
                django_rq.get_queue("fetch").enqueue(
                    self._boost_linked_post, self.pk, self.user.pk, post_url
                )
            return
        django_rq.get_queue("fetch").enqueue(
            boost_toot, self._api_domain, self.access_token, post_url
        )

    @property
    def withdrawal_key(self):
        assert self.user is not None
        return [self.user.pk, self.domain, self.uid]

    def delete_post(self, post_id: str):
        if self.is_misskey:
            transaction.on_commit(
                functools.partial(withdrawals.schedule, self.withdrawal_key, post_id)
            )
            return
        delete_toot(self._api_domain, self.access_token, post_id)

    def delete_post_later(self, post_id: str):
        if self.is_misskey:
            django_rq.get_queue("fetch").enqueue(self.delete_post, post_id)
            return
        django_rq.get_queue("fetch").enqueue(
            delete_toot, self._api_domain, self.access_token, post_id
        )

    def post(
        self,
        content: str,
        visibility: "VisibilityType",
        update_id: str | None = None,
        reply_to_id: str | None = None,
        sensitive: bool = False,
        spoiler_text: str | None = None,
        attachments: list = [],
        obj: "Item | Content | None" = None,
        rating: int | None = None,
        *,
        piece_id: int | None = None,
    ) -> dict:
        v = get_toot_visibility(visibility, self.user)
        text = (
            content.replace("##rating##", self.rating_to_emoji(rating))
            .replace("##obj_link_if_plain##", obj.absolute_url + "\n" if obj else "")
            .replace("##obj##", obj.display_title if obj else "")
        )
        if self.is_misskey:
            assert self.user is not None
            if update_id and piece_id is not None:
                # Prepare the old ID before the remote write. The worker checks
                # the committed piece even if the publishing process stops.
                withdrawals.schedule(self.withdrawal_key, update_id, piece_id)
            note = self._misskey.publish(
                text,
                v,
                reply_id=reply_to_id,
                cw=spoiler_text,
                sensitive=sensitive,
                attachments=attachments,
                local_only=self.user.preference.post_public_mode == 4
                and visibility == 0,
            )
            if piece_id is not None:
                # A DB rollback can also orphan a freshly created remote note.
                try:
                    withdrawals.schedule(self.withdrawal_key, note["id"], piece_id)
                except RedisError:
                    # If compensation also fails, return the known ID so the
                    # journal transaction tracks the copy that may still exist.
                    try:
                        self._misskey.delete_note(note["id"])
                    except (RequestAborted, PermissionDenied) as exc:
                        logger.warning(
                            "Keeping Misskey note %s on %s after withdrawal tracking failed: %s",
                            note["id"],
                            self.domain,
                            exc,
                        )
                    else:
                        raise RequestAborted(
                            _(
                                "Misskey crossposting is temporarily unavailable. Please retry."
                            )
                        )
            elif update_id:
                self.delete_post(update_id)
            return note
        response = post_toot2(
            self._api_domain,
            self.access_token or "",
            text,
            v,
            update_id,
            reply_to_id,
            sensitive,
            spoiler_text,
            attachments,
        )
        if response is not None:
            if response.status_code in [200, 201]:
                # a domain no longer running Mastodon may answer 200 with anything
                try:
                    j = response.json()
                except ValueError:
                    j = None
                if not isinstance(j, dict) or not j.get("id") or not j.get("url"):
                    logger.warning(
                        f"Error posting to {self._api_domain}, unexpected response {response.text[:200]!r}"
                    )
                    raise RequestAborted(
                        str(_("{domain} returned an unexpected response.")).format(
                            domain=self._api_domain
                        )
                    )
                return {"id": j["id"], "url": j["url"]}
            elif response.status_code == 401:
                raise PermissionDenied()
            raise RequestAborted(
                str(_("Unable to post to {domain}: {error}")).format(
                    domain=self._api_domain, error=_http_error(response)
                )
            )
        raise RequestAborted(
            str(_("Unable to connect to {domain}.")).format(domain=self._api_domain)
        )

    def get_reauthorize_url(self):
        return reverse("mastodon:login") + "?domain=" + self.domain
