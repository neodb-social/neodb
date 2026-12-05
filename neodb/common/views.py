from typing import Any

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import BadRequest, DisallowedHost
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from boofilsic import __version__
from catalog.common.sites import SiteManager
from catalog.views import people_search as catalog_people_search, discover
from catalog.views import search as catalog_search
from journal.search import PERSONAL_SEARCH_SCOPE_ALIASES, JournalQueryParser
from journal.views import collection_search
from journal.views import search as journal_search
from social.views import search as timeline_search
from takahe.models import Domain
from takahe.utils import DEV_CONSOLE_CLIENT_ID, DEV_CONSOLE_SCOPES, Takahe
from users.models.user import User
from users.models.webhook import (
    MAX_WEBHOOKS_PER_USER,
    Webhook,
    WebhookLimitReached,
    has_live_token,
    ping_webhooks,
    remove_webhook,
    set_webhook,
    validate_webhook_url,
)

from .api import api
from .validators import get_safe_redirect_url
from .models import SiteConfig


def render_error(request: HttpRequest, title, message=""):
    return render(
        request, "common/error.html", {"msg": title, "secondary_msg": message}
    )


def opensearch(request):
    return render(request, "common/opensearch.xml.tpl", content_type="text/xml")


def manifest(request):
    return render(request, "common/manifest.json.tpl", content_type="application/json")


def share(request):
    from urllib.parse import quote

    q = request.GET.get("url") or request.GET.get("text") or request.GET.get("title")
    return (
        redirect(reverse("common:search") + "?q=" + quote(q, safe=""))
        if q
        else home(request)
    )


@login_required
def me(request):
    return redirect(request.user.identity.url)


def search(request):
    category = request.GET.get("c", default="all").strip().lower()
    if category in PERSONAL_SEARCH_SCOPE_ALIASES:
        params = request.GET.copy()
        params["c"] = PERSONAL_SEARCH_SCOPE_ALIASES[category]
        types = JournalQueryParser(params.get("q", "")).parsed_fields.get("type")
        if category == "journal" and types and "article" in types.split(","):
            params["c"] = "article"
        return redirect(reverse("common:search") + "?" + params.urlencode())
    match category:
        case "library" | "article":
            return journal_search(request, category)
        case "post":
            return timeline_search(request)
        case "people":
            return catalog_people_search(request)
        case "collection":
            return collection_search(request)
        case _:
            return catalog_search(request)


def scan(request):
    return render(request, "common/scan.html")


def home(request):
    if request.user.is_authenticated:
        home = request.user.preference.classic_homepage
        if home == 1:
            return redirect(request.user.url)
        elif home == 2:
            return redirect(reverse("social:feed"))
        else:
            return redirect(reverse("catalog:discover"))
    else:
        return discover(request)


def ap_redirect(request, uri):
    # a path of "/~neodb~//host" would collapse into a protocol-relative URL
    redirect_to = get_safe_redirect_url(
        request.get_full_path().replace("/~neodb~/", "/")
    )
    return redirect(redirect_to)


# Features this server offers to NeoDB peers, advertised as metadata.neodbFeatures;
# docs/internals/activitypub.md defines each token and the absent-key rule.
def _neodb_features() -> dict[str, Any]:
    if (
        settings.DEBUG
        or (getattr(settings, "SETUP", None) and settings.SETUP.NO_FEDERATION)
        or not SiteConfig.system.allow_incoming_federated_search
    ):
        return {"neodbFeatures": []}
    endpoint = settings.SITE_INFO["site_url"].rstrip("/") + "/api/catalog/search"
    return {
        "neodbFeatures": ["catalog.search"],
        "neodbFeatureParams": {"catalog.search": {"endpoint": endpoint}},
    }


def nodeinfo2(request, version: str):
    if version not in ["2.0", "2.1", "2.2"]:
        return _error_response(
            request, 400, default_message="NodeInfo version not supported"
        )
    # Alternative domains are for web users only; a peer that reads our
    # nodeinfo on one records it as another NeoDB server.
    host = request.get_host().rsplit(":", 1)[0].lower()
    if host in {d.lower() for d in SiteConfig.system.alternative_domains}:
        return _error_response(request, 404, default_message="Not found")
    usage = cache.get("nodeinfo_usage", default={})
    return JsonResponse(
        {
            "version": version,
            "software": {
                "name": "neodb",
                "version": __version__,
                "repository": "https://github.com/neodb-social/neodb",
                "homepage": "https://neodb.net/",
            },
            "instance": {
                "name": SiteConfig.system.site_name,
                "description": SiteConfig.system.site_description,
            },
            "protocols": ["activitypub", "neodb"],
            "openRegistrations": not SiteConfig.system.invite_only,
            "services": {"outbound": [], "inbound": []},
            "usage": usage,
            "metadata": {
                "nodeName": SiteConfig.system.site_name,
                "features": ["quote_posting", "editing", "polls"],
                "nodeRevision": settings.NEODB_VERSION,
                "nodeEnvironment": "development" if settings.DEBUG else "production",
            }
            | _neodb_features()
            | (
                {"federation": {"enabled": False}}
                if getattr(settings, "SETUP", None) and settings.SETUP.NO_FEDERATION
                else {}
            ),
        }
    )


def _error_response(request, status: int, exception=None, default_message=""):
    message = str(exception) if exception else default_message
    if request.headers.get("HTTP_ACCEPT", "").endswith("json"):
        return JsonResponse({"error": message}, status=status)
    if (
        request.headers.get("HTTP_HX_REQUEST") is not None
        and request.headers.get("HTTP_HX_BOOSTED") is None
    ):
        return HttpResponse(message, status=status)
    return render(
        request,
        f"{status}.html",
        status=status,
        context={"message": message, "exception": exception},
    )


def error_400(request, exception=None):
    if isinstance(exception, DisallowedHost):
        url = settings.SITE_INFO["site_url"] + request.get_full_path()
        return redirect(url, permanent=True)
    return _error_response(request, 400, exception, "invalid request")


def error_403(request, exception=None):
    return _error_response(request, 403, exception, "forbidden")


def error_404(request, exception=None):
    request.session.pop("next_url", None)
    return _error_response(request, 404, exception, "not found")


def error_500(request, exception=None):
    return _error_response(request, 500, exception, "something wrong")


def _dev_console_app():
    return Takahe.get_or_create_app(
        "Dev Console",
        settings.SITE_INFO["site_url"],
        "",
        owner_pk=0,
        scopes=" ".join(DEV_CONSOLE_SCOPES),
        client_id=DEV_CONSOLE_CLIENT_ID,
    )


def console(request):
    token = None
    if request.method == "POST":
        if not request.user.is_authenticated:
            return redirect(reverse("users:login"))
        app = _dev_console_app()
        token = Takahe.refresh_token(app, request.user.identity.pk, request.user.pk)
    show_debug_tools = settings.DEBUG or (
        request.user.is_authenticated and request.user.is_superuser
    )
    webhook = None
    has_token = False
    if request.user.is_authenticated:
        app_id = _dev_console_app().pk
        webhook = Webhook.objects.filter(
            user=request.user, application_id=app_id
        ).first()
        has_token = has_live_token(request.user.identity.pk, app_id)
    pinged = request.GET.get("pinged")
    context = {
        "version": settings.NEODB_VERSION,
        "api": api,
        "token": token,
        "webhook": webhook,
        "has_token": has_token,
        "webhook_count": request.user.webhooks.filter(disabled=False).count()
        if request.user.is_authenticated
        else 0,
        "pinged": int(pinged) if pinged and pinged.isdigit() else None,
        "openapi_json_url": reverse(f"{api.urls_namespace}:openapi-json"),
        "show_debug_tools": show_debug_tools,
    }
    return render(request, "console.html", context)


@login_required
@require_http_methods(["POST"])
def console_webhook(request):
    """Set or clear the webhook of the Dev Console app for the current user."""
    url = request.POST.get("url", "").strip()
    app = _dev_console_app()
    if not url:
        remove_webhook(request.user.pk, app.pk)
    elif not has_live_token(request.user.identity.pk, app.pk):
        # delivery drops webhooks of apps without a token; refuse up front
        raise BadRequest("Generate a test access token first")
    elif validate_webhook_url(url):
        try:
            set_webhook(request.user, app.pk, url)
        except WebhookLimitReached:
            raise BadRequest(f"At most {MAX_WEBHOOKS_PER_USER} webhooks per user")
    else:
        raise BadRequest("Invalid webhook URL")
    return redirect(reverse("common:developer"))


@login_required
@require_http_methods(["POST"])
def console_webhook_ping(request):
    """Send a test delivery (empty `changes`) to all webhooks of the user."""
    count = ping_webhooks(request.user)
    return redirect(reverse("common:developer") + f"?pinged={count}")


def oauth_protected_resource(request):
    """Return OAuth 2.0 Resource Server Metadata."""
    base_url = "" if settings.DEBUG else settings.SITE_INFO["site_url"].rstrip("/")
    if not base_url:
        scheme = "https" if request.is_secure() else "http"
        base_url = f"{scheme}://{request.get_host()}"
    metadata = {
        "resource": base_url,
        "authorization_endpoint": f"{base_url}/oauth/authorize",
        "token_endpoint": f"{base_url}/oauth/token",
        "revocation_endpoint": f"{base_url}/oauth/revoke",
        "token_types_supported": ["bearer"],
        "scopes_supported": ["read", "write", "push"],
        "resource_server": {
            "name": SiteConfig.system.site_name,
            "description": SiteConfig.system.site_description,
            "version": settings.NEODB_VERSION,
        },
        "api_version": "1.0.0",
        "api_base_url": f"{base_url}/api",
        "token_endpoint_auth_methods_supported": [
            "client_secret_basic",
            "client_secret_post",
        ],
        "grant_types_supported": ["authorization_code", "client_credentials"],
        "response_types_supported": ["code"],
        "service_documentation": f"{base_url}/developer/",
        # "contact": settings.SITE_INFO.get("admin_email", ""),
    }
    return JsonResponse(metadata)


def oauth_authorization_server(request):
    """Return OAuth 2.0 Authorization Server Metadata (RFC 8414)."""
    base_url = "" if settings.DEBUG else settings.SITE_INFO["site_url"].rstrip("/")
    if not base_url:
        scheme = "https" if request.is_secure() else "http"
        base_url = f"{scheme}://{request.get_host()}"

    metadata = {
        # Required fields
        "issuer": base_url,
        "authorization_endpoint": f"{base_url}/oauth/authorize",
        "token_endpoint": f"{base_url}/oauth/token",
        # Supported grant types
        "grant_types_supported": ["authorization_code", "client_credentials"],
        # Supported response types
        "response_types_supported": ["code"],
        # Supported scopes
        "scopes_supported": ["read", "write", "push"],
        # Token endpoint authentication methods
        "token_endpoint_auth_methods_supported": [
            "client_secret_basic",
            "client_secret_post",
        ],
        # Additional endpoints
        "revocation_endpoint": f"{base_url}/oauth/revoke",
        # Server capabilities
        "code_challenge_methods_supported": ["plain", "S256"],
        # Response modes
        "response_modes_supported": ["query", "fragment"],
        # Service documentation
        "service_documentation": f"{base_url}/developer/",
        # Server information
        "op_policy_uri": f"{base_url}/about/",
        # Additional metadata
        "ui_locales_supported": ["en"],
        # Claim types supported
        "claim_types_supported": ["normal"],
        # Claims supported (basic user info)
        "claims_supported": ["sub", "username", "display_name", "avatar", "url"],
        # Authorization server features
        "request_parameter_supported": False,
        "request_uri_parameter_supported": False,
        "require_request_uri_registration": False,
        "registration_endpoint": f"{base_url}/api/v1/apps",
        "introspection_endpoint": f"{base_url}/api/token",
        "userinfo_endpoint": f"{base_url}/api/me",
        # JWKS - not used since we don't use JWT tokens
        "jwks_uri": None,
        # Additional server info
        "software_id": "neodb",
        "software_version": settings.NEODB_VERSION,
    }

    return JsonResponse(metadata)


def _catalog_sites() -> list[str]:
    """Names of the sites the catalog can fetch from, for the about page.

    Several site classes share one SITE_NAME (the three MusicBrainz ones, for
    example), so collapse them. Sorted by the localized label, which is what
    the reader sees.
    """
    names = {site.SITE_NAME for site in SiteManager.get_all_sites()}
    return sorted((str(name.label) for name in names), key=str.casefold)


def about(request):
    context = {
        "neodb_version": settings.NEODB_VERSION,
    }
    context["catalog_sites"] = _catalog_sites()
    context["catalog_stats"] = cache.get("catalog_stats") or []
    context["instance_info_stats"] = cache.get("instance_info_stats") or {}
    context["invite_only"] = SiteConfig.system.invite_only
    context["admin_users"] = User.objects.filter(is_superuser=True, is_active=True)
    context["staff_users"] = User.objects.filter(
        is_staff=True, is_superuser=False, is_active=True
    )
    peers = []
    for peer in Takahe.get_neodb_peers():
        d = Domain.objects.filter(domain=peer).first()
        if d:
            name = (d.nodeinfo or {}).get("metadata", {}).get("nodeName", peer)
            peers.append({"name": name, "domain": peer})
    context["neodb_peers"] = peers
    context["preferred_languages"] = SiteConfig.system.preferred_languages
    context["all_announcements"] = Takahe.get_announcements()
    return render(request, "common/about.html", context)


def signup(request, code: str | None = None):
    if request.user.is_authenticated:
        return redirect(reverse("common:home"))
    if code:
        return redirect(reverse("users:login") + "?invite=" + code)
    return redirect(reverse("users:login"))
