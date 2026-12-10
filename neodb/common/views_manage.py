import json
import logging
import os
from collections.abc import Callable
from functools import partial
from typing import Any, ClassVar

import pydantic
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.shortcuts import redirect
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView, TemplateView
from django_jsonform.forms.fields import JSONFormField

from catalog.jobs.recommendation import BuildItemSimilarity, BuildUserRecommendations
from common.config import hide_secret
from common.models import SiteConfig
from common.models.site_config import CAPTCHA_MAX_ITEMS

logger = logging.getLogger(__name__)


def superuser_required(view_func):
    return user_passes_test(
        lambda u: getattr(u, "is_superuser", False), login_url="/account/login"
    )(view_func)


MANAGE_NAV_SECTIONS = [
    ("branding", _("Branding"), "common:manage_branding"),
    ("discover", _("Discover"), "common:manage_discover"),
    ("feed", _("Feed"), "common:manage_feed"),
    ("recommendations", _("Recommendations"), "common:manage_recommendations"),
    ("access", _("Access"), "common:manage_access"),
    ("federation", _("Federation"), "common:manage_federation"),
    ("catalog", _("Catalog"), "common:manage_catalog"),
    ("api_keys", _("API keys"), "common:manage_api_keys"),
    ("downloader", _("Downloader"), "common:manage_downloader"),
    ("advanced", _("Advanced"), "common:manage_advanced"),
    ("environment", _("Environment"), "common:manage_environment"),
]

# Environment variables whose value only seeds a SiteConfig field. The field is
# shown on one of the settings pages above, so these are not listed on the
# Environment page. Every other env var read by boofilsic.settings must appear
# in EnvironmentSettings.groups; a test enforces the partition.
ENV_VARS_WITH_SITE_SETTING: dict[str, str] = {
    "NEODB_SITE_NAME": "site_name",
    "NEODB_SITE_LOGO": "site_logo",
    "NEODB_SITE_ICON": "site_icon",
    "NEODB_USER_ICON": "user_icon",
    "NEODB_SITE_COLOR": "site_color",
    "NEODB_SITE_INTRO": "site_intro",
    "NEODB_SITE_HEAD": "site_head",
    "NEODB_SITE_DESCRIPTION": "site_description",
    "NEODB_SITE_LINKS": "site_links",
    "NEODB_ALTERNATIVE_DOMAINS": "alternative_domains",
    "NEODB_PREFERRED_LANGUAGES": "preferred_languages",
    "NEODB_INVITE_ONLY": "invite_only",
    "NEODB_ENABLE_LOCAL_ONLY": "enable_local_only",
    "NEODB_LOGIN_MASTODON_WHITELIST": "mastodon_login_whitelist",
    "NEODB_LOGIN_MASTODON_TIMEOUT": "mastodon_timeout",
    "NEODB_MASTODON_CLIENT_SCOPE": "mastodon_client_scope",
    "NEODB_ENABLE_LOGIN_BLUESKY": "enable_login_bluesky",
    "NEODB_ENABLE_LOGIN_THREADS": "enable_login_threads",
    "NEODB_EMAIL_URL": "email_url",
    "NEODB_EMAIL_FROM": "email_from",
    "NEODB_MIN_MARKS_FOR_DISCOVER": "min_marks_for_discover",
    "NEODB_DISCOVER_UPDATE_INTERVAL": "discover_update_interval",
    "NEODB_DISCOVER_FILTER_LANGUAGE": "discover_filter_language",
    "NEODB_DISCOVER_SHOW_LOCAL_ONLY": "discover_show_local_only",
    "NEODB_DISCOVER_SHOW_POPULAR_POSTS": "discover_show_popular_posts",
    "NEODB_DISCOVER_SHOW_POPULAR_TAGS": "discover_show_popular_tags",
    "NEODB_DISABLE_DEFAULT_RELAY": "disable_default_relay",
    "NEODB_FANOUT_LIMIT_DAYS": "fanout_limit_days",
    "TAKAHE_REMOTE_PRUNE_HORIZON": "remote_prune_horizon",
    "NEODB_SEARCH_SITES": "search_sites",
    "NEODB_SEARCH_PEERS": "search_peers",
    "NEODB_HIDDEN_CATEGORIES": "hidden_categories",
    "SPOTIFY_API_KEY": "spotify_api_key",
    "TMDB_API_V3_KEY": "tmdb_api_key",
    "GOOGLE_API_KEY": "google_api_key",
    "DISCOGS_API_KEY": "discogs_api_key",
    "IGDB_API_CLIENT_ID": "igdb_client_id",
    "IGDB_API_CLIENT_SECRET": "igdb_client_secret",
    "BGG_API_TOKEN": "bgg_api_token",
    "MAL_API_CLIENT_ID": "mal_client_id",
    "TVDB_API_KEY": "tvdb_api_key",
    "NEODB_NOMINATIM_URL": "nominatim_url",
    "NEODB_PHOTON_URL": "photon_url",
    "NEODB_MAP_STYLE_URL": "map_style_url",
    "NEODB_CONSTELLATION_URL": "constellation_url",
    "STEAM_API_KEY": "steam_api_key",
    "DEEPL_API_KEY": "deepl_api_key",
    "LT_API_URL": "lt_api_url",
    "LT_API_KEY": "lt_api_key",
    "THREADS_APP_ID": "threads_app_id",
    "THREADS_APP_SECRET": "threads_app_secret",
    "DISCORD_WEBHOOKS": "discord_webhooks",
    "NEODB_DOWNLOADER_PROXY_LIST": "downloader_proxy_list",
    "NEODB_DOWNLOADER_BACKUP_PROXY": "downloader_backup_proxy",
    "NEODB_DOWNLOADER_PROVIDERS": "downloader_providers",
    "NEODB_DOWNLOADER_SCRAPFLY_KEY": "downloader_scrapfly_key",
    "NEODB_DOWNLOADER_DECODO_TOKEN": "downloader_decodo_token",
    "NEODB_DOWNLOADER_SCRAPERAPI_KEY": "downloader_scraperapi_key",
    "NEODB_DOWNLOADER_SCRAPINGBEE_KEY": "downloader_scrapingbee_key",
    "NEODB_DOWNLOADER_CUSTOMSCRAPER_URL": "downloader_customscraper_url",
    "NEODB_DOWNLOADER_REQUEST_TIMEOUT": "downloader_request_timeout",
    "NEODB_DOWNLOADER_CACHE_TIMEOUT": "downloader_cache_timeout",
    "NEODB_DOWNLOADER_RETRIES": "downloader_retries",
    "NEODB_DISABLE_CRON_JOBS": "disable_cron_jobs",
    "INDEX_ALIASES": "index_aliases",
    "SKIP_MIGRATIONS": "skip_migrations",
}


@method_decorator(login_required, name="dispatch")
@method_decorator(superuser_required, name="dispatch")
class SiteConfigSettingsPage(FormView):
    """
    Auto-generates a settings form from ``form_options`` and ``layout`` dicts,
    backed by ``SiteConfig.SystemOptions`` Pydantic fields.
    """

    template_name = "manage/settings.html"
    section: ClassVar[str]
    form_options: ClassVar[dict]
    layout: ClassVar[dict]

    def get_form_class(self):
        fields = {}
        for key, details in self.form_options.items():
            field_info = SiteConfig.SystemOptions.model_fields[key]
            annotation = field_info.annotation
            origin = getattr(annotation, "__origin__", None)

            if annotation is bool:
                form_field = partial(
                    forms.BooleanField,
                    widget=forms.Select(choices=[(True, _("Yes")), (False, _("No"))]),
                )
            elif annotation is str:
                choices = details.get("choices")
                if choices:
                    form_field = partial(
                        forms.CharField,
                        widget=forms.Select(choices=choices),
                    )
                elif details.get("display") == "textarea":
                    form_field = partial(
                        forms.CharField,
                        widget=forms.Textarea(attrs={"rows": 4}),
                    )
                else:
                    form_field = forms.CharField
            elif annotation is int:
                field_kwargs = {}
                for int_kwarg in ("min_value", "max_value", "step_size"):
                    val = details.get(int_kwarg)
                    if val is not None:
                        field_kwargs[int_kwarg] = val
                form_field = partial(forms.IntegerField, **field_kwargs)
            elif annotation is float:
                form_field = partial(
                    forms.FloatField,
                    min_value=details.get("min_value", 0),
                    max_value=details.get("max_value"),
                )
            elif origin is list:
                form_field = partial(
                    forms.CharField,
                    widget=forms.Textarea(attrs={"rows": 3}),
                )
            elif annotation is dict or origin is dict:
                json_schema = details.get("schema")
                if json_schema:
                    fields[key] = JSONFormField(
                        schema=json_schema,
                        label=details["title"],
                        help_text=details.get("help_text", ""),
                        required=False,
                    )
                    continue
                form_field = partial(
                    forms.CharField,
                    widget=forms.Textarea(attrs={"rows": 4}),
                )
            else:
                logger.warning(
                    f"Cannot render settings type {annotation} for key {key}"
                )
                continue

            fields[key] = form_field(
                label=details["title"],
                help_text=details.get("help_text", ""),
                required=False,
            )
        return type("SiteConfigForm", (forms.Form,), fields)

    def get_initial(self):
        config = SiteConfig.load_system()
        initial: dict[str, object] = {}
        for key in self.form_options:
            value = getattr(config, key)
            field_info = SiteConfig.SystemOptions.model_fields[key]
            annotation = field_info.annotation
            origin = getattr(annotation, "__origin__", None)
            if origin is list:
                initial[key] = "\n".join(str(v) for v in value) if value else ""
            elif annotation is dict or origin is dict:
                if self.form_options[key].get("schema"):
                    # JSONFormField handles dicts natively
                    initial[key] = value or {}
                else:
                    # @Key=Value format
                    initial[key] = (
                        "\n".join(f"@{k}={v}" for k, v in value.items())
                        if value
                        else ""
                    )
            else:
                initial[key] = value
        return initial

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["section"] = self.section
        context["fieldsets"] = {}
        for title, fields in self.layout.items():
            context["fieldsets"][title] = [context["form"][field] for field in fields]
        context["nav_sections"] = MANAGE_NAV_SECTIONS
        return context

    def _convert_value(self, key: str, raw_value: object) -> object:
        """Convert form value to the correct type for storage."""
        field_info = SiteConfig.SystemOptions.model_fields[key]
        annotation = field_info.annotation
        origin = getattr(annotation, "__origin__", None)

        if origin is list:
            if not raw_value or not str(raw_value).strip():
                return []
            return [
                line.strip()
                for line in str(raw_value).strip().splitlines()
                if line.strip()
            ]
        elif annotation is dict or origin is dict:
            if self.form_options[key].get("schema"):
                # JSONFormField already returns a parsed dict
                return raw_value if raw_value else {}
            raw_str = str(raw_value).strip() if raw_value else ""
            if not raw_str:
                return {}
            else:
                result = {}
                for line in raw_str.splitlines():
                    line = line.strip()
                    if line.startswith("@") and "=" in line:
                        k, v = line[1:].split("=", 1)
                        result[k.strip()] = v.strip()
                return result
        return raw_value

    def form_valid(self, form):
        updates = {}
        for key in self.form_options:
            raw = form.cleaned_data[key]
            try:
                updates[key] = self._convert_value(key, raw)
            except (json.JSONDecodeError, ValueError) as e:
                form.add_error(key, str(e))
                return self.form_invalid(form)
        try:
            SiteConfig.set_system(**updates)
        except pydantic.ValidationError as e:
            logger.warning(f"SiteConfig validation failed: {e}")
            for error in e.errors():
                if error["loc"] and error["loc"][0] in form.fields:
                    form.add_error(str(error["loc"][0]), _("Invalid value."))
            if not form.errors:
                messages.error(
                    self.request,
                    _("Invalid configuration. Please check your input."),
                )
            return self.form_invalid(form)
        SiteConfig.system = SiteConfig.load_system()
        SiteConfig._apply_to_settings(SiteConfig.system)
        messages.success(self.request, _("Settings have been saved."))
        return redirect(".")


class BrandingSettings(SiteConfigSettingsPage):
    section = "branding"

    def form_valid(self, form):
        response = super().form_valid(form)
        # Sync branding changes into Takahe's Config table
        from common.setup import Setup

        try:
            Setup().sync_site_config()
        except Exception:
            pass
        return response

    form_options = {
        "site_name": {
            "title": _("Site name"),
        },
        "site_description": {
            "title": _("Site description"),
            "help_text": _("Short description shown in metadata and about page."),
        },
        "site_logo": {
            "title": _("Site logo URL"),
            "help_text": _("URL path to the site logo image."),
        },
        "site_icon": {
            "title": _("Site icon URL"),
            "help_text": _("URL path to the site icon/favicon."),
        },
        "user_icon": {
            "title": _("Default user avatar URL"),
            "help_text": _("URL path to the default user avatar."),
        },
        "site_color": {
            "title": _("Site color theme"),
            "help_text": _("PicoCSS color theme."),
            "choices": [
                ("amber", "Amber"),
                ("azure", "Azure"),
                ("blue", "Blue"),
                ("cyan", "Cyan"),
                ("fuchsia", "Fuchsia"),
                ("green", "Green"),
                ("grey", "Grey"),
                ("indigo", "Indigo"),
                ("jade", "Jade"),
                ("lime", "Lime"),
                ("orange", "Orange"),
                ("pink", "Pink"),
                ("pumpkin", "Pumpkin"),
                ("purple", "Purple"),
                ("red", "Red"),
                ("sand", "Sand"),
                ("slate", "Slate"),
                ("violet", "Violet"),
                ("yellow", "Yellow"),
                ("zinc", "Zinc"),
            ],
        },
        "site_intro": {
            "title": _("Site introduction"),
            "help_text": _("URL path for the intro/welcome sidebar page."),
        },
        "site_head": {
            "title": _("Custom HTML head"),
            "help_text": _("Extra HTML injected into the <head> of all pages."),
            "display": "textarea",
        },
        "site_links": {
            "title": _("Footer links"),
            "help_text": _("Link title mapped to URL."),
            "schema": {
                "type": "object",
                "properties": {},
                "additionalProperties": {"type": "string"},
            },
        },
    }
    layout = {
        _("Branding"): [
            "site_name",
            "site_description",
            "site_logo",
            "site_icon",
            "user_icon",
            "site_color",
        ],
        _("Advanced"): [
            "site_intro",
            "site_head",
            "site_links",
        ],
    }


class DiscoverSettings(SiteConfigSettingsPage):
    section = "discover"
    form_options = {
        "min_marks_for_discover": {
            "title": _("Minimum marks for Discover"),
            "help_text": _(
                "Number of marks required for an item to appear in discover."
            ),
            "min_value": 0,
        },
        "discover_spotlight_days": {
            "title": _("Spotlight window (days)"),
            "help_text": _(
                "How many days of marks the spotlight ranks items by, and the "
                "number each spotlight card shows."
            ),
            "min_value": 1,
        },
        "discover_update_interval": {
            "title": _("Update interval (minutes)"),
            "help_text": _("How often to refresh the popular items list."),
            "min_value": 1,
        },
        "discover_filter_language": {
            "title": _("Filter by preferred languages"),
            "help_text": _("Only show items with titles in the preferred languages."),
        },
        "discover_user_languages": {
            "title": _("Filter by member languages"),
            "help_text": _(
                "Let members pick catalog languages in their preferences. "
                "Trending, spotlight and For you then show them only "
                "items with a title or an original language in those languages. "
                "More like this, items from people they follow, and items "
                "without a known language are not filtered. With the option "
                "above also on, "
                "trending and spotlight hold only the preferred languages to "
                "begin with."
            ),
        },
        "discover_show_local_only": {
            "title": _("Show local only"),
            "help_text": _(
                "Only show items marked by local users, not the entire network."
            ),
        },
        "discover_show_popular_posts": {
            "title": _("Show popular posts"),
            "help_text": _("Show popular public posts instead of recent ones."),
        },
        "discover_show_popular_tags": {
            "title": _("Show popular tags"),
            "help_text": _("Show popular public tags on the discover page."),
        },
        "discover_show_verified_podcasts": {
            "title": _("Show verified podcasts"),
            "help_text": _(
                "Show a shelf of recent episodes from podcasts with a "
                "verified creator on the discover page."
            ),
        },
        "trend_include_fedi_posts": {
            "title": _("Include fediverse posts in trends"),
            "help_text": _(
                "Add popular public posts from this and other servers to the "
                "trending posts API, ranked by recent likes and boosts seen by "
                "this site."
            ),
        },
        "discover_exclude_posts_from": {
            "title": _("Exclude posts from"),
            "help_text": _(
                "Accounts (@user@domain) or domains, one per line. Their posts "
                "never appear in popular posts or trends, and their marks and "
                "collections are left out of discover and recommendations."
            ),
        },
    }
    layout = {
        _("Discover"): [
            "min_marks_for_discover",
            "discover_spotlight_days",
            "discover_update_interval",
            "discover_filter_language",
            "discover_user_languages",
            "discover_show_local_only",
            "discover_show_popular_posts",
            "discover_show_popular_tags",
            "discover_show_verified_podcasts",
            "trend_include_fedi_posts",
            "discover_exclude_posts_from",
        ],
    }


class FeedSettings(SiteConfigSettingsPage):
    section = "feed"
    form_options = {
        "feed_show_world": {
            "title": _("Show world timeline"),
            "help_text": _(
                "Offer a tab with public posts from this site and every server "
                "it federates with."
            ),
        },
        "feed_show_local": {
            "title": _("Show local timeline"),
            "help_text": _("Offer a tab with public posts from this site only."),
        },
    }
    layout = {
        _("Timelines"): [
            "feed_show_world",
            "feed_show_local",
        ],
    }


class RecommendationSettings(SiteConfigSettingsPage):
    section = "recommendations"

    def form_valid(self, form):
        was_enabled = bool(SiteConfig.system.enable_recommendations)
        response = super().form_valid(form)
        is_enabled = bool(SiteConfig.system.enable_recommendations)
        if was_enabled != is_enabled:
            try:
                if is_enabled:
                    BuildItemSimilarity.reschedule(now=True)
                    BuildUserRecommendations.reschedule(now=True)
                else:
                    BuildItemSimilarity.cancel()
                    BuildUserRecommendations.cancel()
            except Exception as e:
                logger.warning(f"Failed to (re)schedule recommendation jobs: {e}")
        return response

    form_options = {
        "enable_recommendations": {
            "title": _("Enable recommendations"),
            "help_text": _(
                "Master switch. When off, all recommendation surfaces are "
                "hidden and the cron jobs are not scheduled."
            ),
        },
        "reco_min_source_marks": {
            "title": _("Source item mark threshold"),
            "help_text": _(
                "Minimum public marks an item needs before similarity rows "
                "are built for it."
            ),
            "min_value": 1,
        },
        "reco_min_target_marks": {
            "title": _("Target item mark threshold"),
            "help_text": _(
                "Minimum public marks an item needs to be eligible as a "
                "recommendation target."
            ),
            "min_value": 1,
        },
        "reco_similarity_top_k": {
            "title": _("Top-K similar items per source"),
            "help_text": _("Number of similar items stored per source item."),
            "min_value": 1,
        },
        "reco_user_top_n": {
            "title": _("Top-N recommendations per user"),
            "help_text": _("Number of personalised rows stored per user."),
            "min_value": 1,
        },
        "reco_user_idf_dampen": {
            "title": _("Dampen heavy shelvers"),
            "help_text": _(
                "Weight each user's contribution by 1/sqrt(n_marks) to "
                "neutralise mega-shelvers in similarity scoring."
            ),
        },
        "reco_user_mark_cap": {
            "title": _("Per-user mark cap (training)"),
            "help_text": _(
                "Truncate each user's contribution to their N most recent "
                "marks when building the similarity matrix."
            ),
            "min_value": 2,
        },
        "reco_user_active_days": {
            "title": _("Active-user window (days)"),
            "help_text": _(
                "Refresh personalised recommendations for users with at "
                "least one mark in the last N days."
            ),
            "min_value": 1,
        },
        "reco_per_user_seed_cap": {
            "title": _("Per-user seed cap (serving)"),
            "help_text": _(
                "Number of recent marks used as seeds when scoring "
                "personalised recommendations for one user."
            ),
            "min_value": 1,
        },
        "reco_lazy_ttl_days": {
            "title": _("Lazy refresh TTL (days)"),
            "help_text": _(
                "How long cached on-demand recommendations are valid before "
                "the next request triggers a refresh."
            ),
            "min_value": 1,
        },
        "reco_circles_window_days": {
            "title": _("Circles window (days)"),
            "help_text": _(
                "Look back N days when finding items recently marked by "
                "people the viewer follows."
            ),
            "min_value": 1,
        },
        "reco_similarity_shrinkage": {
            "title": _("Similarity shrinkage"),
            "help_text": _(
                "Item pairs shared by fewer users than this score lower. "
                "0 turns it off."
            ),
            "min_value": 0,
        },
        "reco_rating_weight": {
            "title": _("Rating weight"),
            "help_text": _(
                "How much a rating above or below the user's own average "
                "raises or lowers the weight of a mark. 0 ignores ratings."
            ),
            "min_value": 0,
            "max_value": 2,
        },
        "reco_review_boost": {
            "title": _("Review boost"),
            "help_text": _(
                "Extra weight for a mark when its owner also wrote a public "
                "review of the item."
            ),
            "min_value": 0,
            "max_value": 1,
        },
        "reco_comment_note_boost": {
            "title": _("Comment and note boost"),
            "help_text": _(
                "Extra weight for a mark for each of a public comment and a "
                "public note by its owner on the item. A mark weighs at most "
                "twice a plain mark."
            ),
            "min_value": 0,
            "max_value": 1,
        },
        "reco_max_feature_items": {
            "title": _("Feature item cap"),
            "help_text": _(
                "Tags, collections and credits shared by more items than this "
                "are too broad to link items and are ignored."
            ),
            "min_value": 2,
        },
        "reco_feature_shrinkage": {
            "title": _("Feature shrinkage"),
            "help_text": _(
                "Items sharing fewer tags, collections or credits than this "
                "score lower. 0 turns it off. Applies from the next "
                "similarity build."
            ),
            "min_value": 0,
        },
        "reco_max_collection_items": {
            "title": _("Collection item cap"),
            "help_text": _(
                "Collections with more items than this are too broad to link "
                "items and are ignored. 0 uses the feature item cap."
            ),
            "min_value": 0,
        },
        "reco_tag_weight": {
            "title": _("Tag weight"),
            "help_text": _(
                "Weight of shared public tags in similar items, relative to "
                "shared marks at 1."
            ),
            "min_value": 0,
        },
        "reco_collection_weight": {
            "title": _("Collection weight"),
            "help_text": _(
                "Weight of shared public collections in similar items, "
                "relative to shared marks at 1."
            ),
            "min_value": 0,
        },
        "reco_content_weight": {
            "title": _("Credit weight"),
            "help_text": _(
                "Weight of shared creators, such as authors, directors and "
                "actors, in similar items, relative to shared marks at 1."
            ),
            "min_value": 0,
        },
        "reco_negative_rating_gap": {
            "title": _("Low rating gap"),
            "help_text": _(
                "A mark rated this far below the user's own average counts "
                "against its similar items instead of for them."
            ),
            "min_value": 0,
        },
        "reco_negative_weight": {
            "title": _("Negative signal weight"),
            "help_text": _(
                "How strongly items similar to low-rated, dropped or "
                "dismissed items are pushed down. 0 turns it off."
            ),
            "min_value": 0,
        },
        "reco_seed_half_life_days": {
            "title": _("Seed half-life (days)"),
            "help_text": _(
                "A mark this old counts half as much as a new one, and never "
                "less than a quarter. 0 turns it off."
            ),
            "min_value": 0,
        },
        "reco_per_seed_slots": {
            "title": _("Recommendations per seed"),
            "help_text": _(
                "At most this many recommendations led by the same mark come "
                "before the rest. 0 turns it off."
            ),
            "min_value": 0,
        },
        "reco_group_items": {
            "title": _("Group editions and seasons"),
            "help_text": _(
                "Recommend one edition of a work and one season of a show, "
                "and count marks on several of them as one."
            ),
        },
        "reco_diversity_lambda": {
            "title": _("Diversity"),
            "help_text": _(
                "How strongly a recommendation similar to a better one in the "
                "same category is pushed down, so that the list varies more. "
                "0 turns it off."
            ),
            "min_value": 0,
            "max_value": 2,
        },
        "reco_seed_agg_decay": {
            "title": _("Extra seed decay"),
            "help_text": _(
                "Each further mark that leads to the same recommendation adds "
                "this share of the previous one. 1 adds them in full."
            ),
            "min_value": 0,
            "max_value": 1,
        },
        "reco_cap_negatives": {
            "title": _("Cap negative signals"),
            "help_text": _(
                "Count only the strongest low-rated, dropped or dismissed items "
                "against each recommendation, as many as count for it."
            ),
        },
        "reco_dismissal_weight": {
            "title": _("Dismissal weight"),
            "help_text": _(
                "How strongly items similar to dismissed items are pushed down. "
                "-1 uses the negative signal weight."
            ),
            "min_value": -1,
        },
        "reco_seed_top_rated": {
            "title": _("Best rated seeds"),
            "help_text": _(
                "Of the seed marks, this many are the user's best rated marks "
                "older than the recent ones. 0 uses only recent marks."
            ),
            "min_value": 0,
        },
        "reco_cold_start_seeds": {
            "title": _("Cold start seeds"),
            "help_text": _(
                "A user with fewer marks than this, editions of a work or seasons "
                "of a show counting once, gets popular items after the "
                "recommendations within each mark's limit and before the rest. "
                "0 turns it off."
            ),
            "min_value": 0,
        },
        "reco_wishlist_seed_weight": {
            "title": _("Wishlist seed weight"),
            "help_text": _(
                "Weight of a wishlist mark as a seed, relative to a mark in "
                "progress or complete at 1."
            ),
            "min_value": 0,
            "max_value": 1,
        },
    }
    layout = {
        _("Master switch"): [
            "enable_recommendations",
        ],
        _("Similarity builder"): [
            "reco_min_source_marks",
            "reco_min_target_marks",
            "reco_similarity_top_k",
            "reco_user_idf_dampen",
            "reco_user_mark_cap",
            "reco_similarity_shrinkage",
            "reco_max_feature_items",
            "reco_max_collection_items",
            "reco_feature_shrinkage",
        ],
        _("Mark weights"): [
            "reco_rating_weight",
            "reco_review_boost",
            "reco_comment_note_boost",
        ],
        _("Signal blend"): [
            "reco_tag_weight",
            "reco_collection_weight",
            "reco_content_weight",
        ],
        _("Personalisation"): [
            "reco_user_top_n",
            "reco_user_active_days",
            "reco_per_user_seed_cap",
            "reco_lazy_ttl_days",
            "reco_circles_window_days",
            "reco_negative_rating_gap",
            "reco_negative_weight",
            "reco_dismissal_weight",
            "reco_cap_negatives",
            "reco_seed_half_life_days",
            "reco_seed_top_rated",
            "reco_wishlist_seed_weight",
            "reco_per_seed_slots",
            "reco_cold_start_seeds",
            "reco_group_items",
            "reco_diversity_lambda",
            "reco_seed_agg_decay",
        ],
    }


class AccessSettings(SiteConfigSettingsPage):
    section = "access"
    # annotated so the mix of str/int/list option values does not narrow the
    # inferred type; test_views_manage indexes into this dict
    form_options: ClassVar[dict] = {
        "invite_only": {
            "title": _("Invite only"),
            "help_text": _(
                "Require an invite token to register. Invite tokens can be "
                "generated with neodb-manage invite --create."
            ),
        },
        "enable_local_only": {
            "title": _("Enable local-only posting"),
            "help_text": _("Allow users to create posts visible only to local users."),
        },
        "mastodon_login_whitelist": {
            "title": _("Mastodon login whitelist"),
            "help_text": _("One domain per line. Leave empty to allow any instance."),
        },
        "email_domain_blocklist": {
            "title": _("Email domain blocklist"),
            "help_text": _(
                "One domain per line. A new account or a new email link is "
                "refused when the address is on one of these domains or on a "
                "subdomain of one. Addresses that are already linked keep "
                "working."
            ),
        },
        "registration_captcha_items": {
            "title": _("Registration captcha items"),
            "min_value": 0,
            "max_value": CAPTCHA_MAX_ITEMS,
            "help_text": _(
                "Number of item covers a new user must sort into two category "
                "rows before choosing a username. 0 disables the captcha; "
                "5-6 is recommended. The covers carry no title text, so this "
                "cannot be solved with a screen reader: if you enable it, keep "
                "another way in, such as an invite link."
            ),
        },
        "min_marks_for_captcha": {
            "title": _("Registration captcha minimum marks"),
            "min_value": 1,
            "help_text": _(
                "Marks an item needs before the captcha treats it as well known "
                "enough to be recognizable. Categories with too few such items "
                "fall back to any item."
            ),
        },
        "registration_captcha_email_only": {
            "title": _("Registration captcha for email only"),
            "help_text": _(
                "Show the captcha only to people who register with an email "
                "address. Mastodon, Bluesky and Threads sign-ups already passed "
                "an external login and skip it. Has no effect while captcha "
                "items is 0."
            ),
        },
        "enable_register_email": {
            "title": _("Enable email registration"),
            "help_text": _(
                "Allow new accounts to be created with an email address. When "
                "off, email login keeps working for accounts that already have "
                "an email address linked, and other login methods can still "
                "register. Has no effect while email login is off, which "
                "happens when no email URL is set."
            ),
        },
        "enable_login_mastodon": {
            "title": _("Enable Mastodon login"),
        },
        "enable_login_bluesky": {
            "title": _("Enable Bluesky login"),
        },
        "enable_login_threads": {
            "title": _("Enable Threads login"),
        },
        "email_url": {
            "title": _("Email URL"),
            "help_text": _(
                "Email backend URL for login codes, such as an SMTP or Anymail URL."
            ),
        },
        "email_from": {
            "title": _("Email from"),
            "help_text": _("Sender name and address for outgoing email."),
        },
        "enable_import_twitter": {
            "title": _("Enable Twitter / X archive import"),
            "help_text": _(
                "Show the Twitter / X archive import on the data page. Imported "
                "tweets become local posts that are never federated."
            ),
        },
        "enable_import_mastodon": {
            "title": _("Enable Mastodon archive import"),
            "help_text": _(
                "Show the Mastodon archive import on the data page. Imported "
                "posts become local posts that are never federated."
            ),
        },
        "language_code": {
            "title": _("Default language"),
            "choices": list(settings.LANGUAGES),
            "help_text": _(
                "Interface language for visitors and for users who have not "
                "chosen one themselves."
            ),
        },
        "preferred_languages": {
            "title": _("Preferred languages"),
            "help_text": _(
                "Language codes, one per line (e.g. en, zh, ja). "
                "First language is the default."
            ),
        },
    }
    layout = {
        _("Access control"): [
            "invite_only",
            "enable_local_only",
            "mastodon_login_whitelist",
            "email_domain_blocklist",
            "registration_captcha_items",
            "min_marks_for_captcha",
            "registration_captcha_email_only",
            "enable_register_email",
        ],
        _("Login methods"): [
            "enable_login_mastodon",
            "enable_login_bluesky",
            "enable_login_threads",
        ],
        _("Email"): [
            "email_url",
            "email_from",
        ],
        _("Data import"): [
            "enable_import_twitter",
            "enable_import_mastodon",
        ],
        _("Localization"): [
            "language_code",
            "preferred_languages",
        ],
    }


class FederationSettings(SiteConfigSettingsPage):
    section = "federation"
    form_options = {
        "disable_default_relay": {
            "title": _("Disable default relay"),
            "help_text": _(
                "Disable relay.neodb.net federation for sharing "
                "public ratings across instances."
            ),
        },
        "fanout_limit_days": {
            "title": _("Fanout limit (days)"),
            "help_text": _("Posts older than this many days will not be fanned out."),
            "min_value": 1,
        },
        "remote_prune_horizon": {
            "title": _("Remote prune horizon (days)"),
            "help_text": _(
                "Remote profiles inactive for this many days will be pruned."
            ),
            "min_value": 1,
        },
        "search_sites": {
            "title": _("Search sites"),
            "help_text": _("External search sites to include, one per line."),
        },
        "search_peers": {
            "title": _("Federated search peers"),
            "help_text": _("NeoDB peer instances for federated search, one per line."),
        },
        "allow_incoming_federated_search": {
            "title": _("Allow incoming federated search"),
            "help_text": _(
                "Tell other NeoDB instances via NodeInfo whether they may include "
                "this site's catalog in their search results. The search API "
                "stays available to apps either way."
            ),
        },
        "hidden_categories": {
            "title": _("Hidden categories"),
            "help_text": _("Category values to hide from the catalog, one per line."),
        },
        "guest_search_max_pages": {
            "title": _("Guest search page limit"),
            "help_text": _(
                "Visitors who are not logged in cannot open search result pages "
                "beyond this one. Lower it to keep crawlers out of deep "
                "pagination, which is expensive to serve."
            ),
            "min_value": 1,
        },
    }
    layout = {
        _("Federation"): [
            "disable_default_relay",
            "fanout_limit_days",
            "remote_prune_horizon",
        ],
        _("Search"): [
            "search_sites",
            "search_peers",
            "allow_incoming_federated_search",
            "hidden_categories",
            "guest_search_max_pages",
        ],
    }


class APIKeysSettings(SiteConfigSettingsPage):
    section = "api_keys"
    form_options = {
        "spotify_api_key": {
            "title": _("Spotify API key"),
            "help_text": _("https://developer.spotify.com/"),
        },
        "tmdb_api_key": {
            "title": _("TMDB API key"),
            "help_text": _("https://developer.themoviedb.org/"),
        },
        "google_api_key": {
            "title": _("Google Books API key"),
            "help_text": _("https://developers.google.com/books/"),
        },
        "discogs_api_key": {
            "title": _("Discogs API key"),
            "help_text": _(
                "Personal access token from https://www.discogs.com/settings/developers"
            ),
        },
        "igdb_client_id": {
            "title": _("IGDB client ID"),
            "help_text": _("https://api-docs.igdb.com/"),
        },
        "igdb_client_secret": {
            "title": _("IGDB client secret"),
        },
        "bgg_api_token": {
            "title": _("BoardGameGeek API token"),
            "help_text": _(
                "Bearer token from https://boardgamegeek.com/applications "
                "(see https://boardgamegeek.com/using_the_xml_api#toc9)."
            ),
        },
        "mal_client_id": {
            "title": _("MyAnimeList client ID"),
            "help_text": _(
                "Client ID of an app registered at https://myanimelist.net/apiconfig. "
                "MyAnimeList is disabled when empty."
            ),
        },
        "tvdb_api_key": {
            "title": _("TheTVDB API key"),
            "help_text": _(
                "Project API key from https://thetvdb.com/api-information. "
                "TheTVDB is disabled when empty."
            ),
        },
        "nominatim_url": {
            "title": _("Nominatim URL"),
            "help_text": _(
                "Base URL of the Nominatim service that OpenStreetMap places "
                "are fetched from. The public instance allows one request per "
                "second."
            ),
        },
        "photon_url": {
            "title": _("Photon URL"),
            "help_text": _(
                "Base URL of the Photon service used to search OpenStreetMap "
                "places. Place search is disabled when empty."
            ),
        },
        "map_style_url": {
            "title": _("Map style URL"),
            "help_text": _(
                "MapLibre style of the maps on place, event and check-in pages. "
                "A map and its tiles load only when a visitor presses Show map. "
                "Maps are disabled when empty."
            ),
        },
        "constellation_url": {
            "title": _("Constellation URL"),
            "help_text": _(
                "Base URL of the Constellation backlink index that counts the "
                "answers to a public event on the Atmosphere, those of members "
                "here included. The count is not shown when empty."
            ),
        },
        "steam_api_key": {
            "title": _("Steam API key"),
            "help_text": _(
                "https://steamcommunity.com/dev - fallback key for Steam importer. "
                "Users can provide their own key when importing."
            ),
        },
        "deepl_api_key": {
            "title": _("DeepL API key"),
            "help_text": _("For translation features."),
        },
        "lt_api_url": {
            "title": _("LibreTranslate API URL"),
        },
        "lt_api_key": {
            "title": _("LibreTranslate API key"),
        },
        "threads_app_id": {
            "title": _("Threads app ID"),
            "help_text": _("OAuth app ID for Threads login."),
        },
        "threads_app_secret": {
            "title": _("Threads app secret"),
        },
        "discord_webhooks": {
            "title": _("Discord webhooks"),
            "help_text": _(
                "Webhook URLs keyed by channel (default, report, audit, suggest, system). "
                "All channels must be Discord forum or media channels (thread mode) "
                "because notifications are posted as threads."
            ),
            "schema": {
                "type": "object",
                "properties": {
                    "default": {"type": "string", "title": "default"},
                    "report": {"type": "string", "title": "report"},
                    "audit": {"type": "string", "title": "audit"},
                    "suggest": {"type": "string", "title": "suggest"},
                    "system": {"type": "string", "title": "system"},
                },
            },
        },
    }
    layout = {
        _("Catalog APIs"): [
            "spotify_api_key",
            "tmdb_api_key",
            "google_api_key",
            "discogs_api_key",
            "igdb_client_id",
            "igdb_client_secret",
            "bgg_api_token",
            "mal_client_id",
            "tvdb_api_key",
            "nominatim_url",
            "photon_url",
            "map_style_url",
            "constellation_url",
            "steam_api_key",
        ],
        _("Translation"): [
            "deepl_api_key",
            "lt_api_url",
            "lt_api_key",
        ],
        _("Third-party login"): [
            "threads_app_id",
            "threads_app_secret",
        ],
        _("Notifications"): [
            "discord_webhooks",
        ],
    }


class DownloaderSettings(SiteConfigSettingsPage):
    section = "downloader"
    form_options = {
        "downloader_providers": {
            "title": _("Scraping providers"),
            "help_text": _("Comma-separated list of providers to try in order."),
        },
        "downloader_proxy_list": {
            "title": _("Proxy list"),
            "help_text": _("One per line, format: http://server?url=__URL__"),
        },
        "downloader_backup_proxy": {
            "title": _("Backup proxy"),
        },
        "downloader_scrapfly_key": {
            "title": _("Scrapfly API key"),
        },
        "downloader_decodo_token": {
            "title": _("Decodo base64 auth token"),
        },
        "downloader_scraperapi_key": {
            "title": _("ScraperAPI key"),
        },
        "downloader_scrapingbee_key": {
            "title": _("ScrapingBee API key"),
        },
        "downloader_customscraper_url": {
            "title": _("Custom scraper URL"),
            "help_text": _("URL with __URL__ and __SELECTOR__ placeholders."),
        },
        "downloader_request_timeout": {
            "title": _("Request timeout (seconds)"),
            "min_value": 1,
        },
        "downloader_cache_timeout": {
            "title": _("Cache timeout (seconds)"),
            "min_value": 0,
        },
        "downloader_retries": {
            "title": _("Retries"),
            "min_value": 0,
        },
    }
    layout = {
        _("Providers"): [
            "downloader_providers",
            "downloader_proxy_list",
            "downloader_backup_proxy",
        ],
        _("Provider keys"): [
            "downloader_scrapfly_key",
            "downloader_decodo_token",
            "downloader_scraperapi_key",
            "downloader_scrapingbee_key",
            "downloader_customscraper_url",
        ],
        _("Timeouts"): [
            "downloader_request_timeout",
            "downloader_cache_timeout",
            "downloader_retries",
        ],
    }


class AdvancedSettings(SiteConfigSettingsPage):
    section = "advanced"
    form_options = {
        "alternative_domains": {
            "title": _("Alternative domains"),
            "help_text": _("One domain per line."),
        },
        "mastodon_client_scope": {
            "title": _("Mastodon client scope"),
            "help_text": _("OAuth scope when creating Mastodon apps."),
        },
        "mastodon_timeout": {
            "title": _("Mastodon API timeout (seconds)"),
            "help_text": _(
                "Timeout for requests to Mastodon instances and remote "
                "fediverse servers."
            ),
            "min_value": 1,
        },
        "disable_cron_jobs": {
            "title": _("Disable cron jobs"),
            "help_text": _("Job names to disable, one per line. Use * to disable all."),
        },
        "index_aliases": {
            "title": _("Index aliases"),
            "help_text": _("Map index names to their aliases."),
            "schema": {
                "type": "object",
                "properties": {
                    "catalog": {"type": "string", "title": "catalog"},
                },
                "additionalProperties": {"type": "string"},
            },
        },
        "task_cleanup_days": {
            "title": _("Task cleanup (days)"),
            "help_text": _(
                "Delete import/export tasks and their files after this many days. "
                "Set to 0 to disable cleanup."
            ),
            "min_value": 0,
        },
        "skip_migrations": {
            "title": _("Skip migration jobs"),
            "help_text": _(
                "Post-migration job keys to skip, one per line "
                "(e.g. normalize_genre). Checked by the worker at dequeue time; "
                "skipped jobs log a warning and notify the Discord system channel."
            ),
        },
        "atproto_client_jwk": {
            "title": _("ATProto OAuth client key"),
            "help_text": _(
                "Private key (JWK) identifying this site to ATProto "
                "authorization servers. Auto-generated on first Bluesky "
                "login; clear to regenerate."
            ),
        },
        "webhook_timeout": {
            "title": _("Webhook timeout (milliseconds)"),
            "help_text": _("Timeout for delivering webhook requests to applications."),
            "min_value": 100,
        },
    }
    layout = {
        _("Domains"): [
            "alternative_domains",
        ],
        _("Operational"): [
            "mastodon_client_scope",
            "mastodon_timeout",
            "disable_cron_jobs",
            "index_aliases",
            "task_cleanup_days",
            "skip_migrations",
            "atproto_client_jwk",
            "webhook_timeout",
        ],
    }


class CatalogSettings(SiteConfigSettingsPage):
    section = "catalog"
    form_options = {
        "genres_movie": {
            "title": _("Movie genres"),
            "help_text": _(
                "Genre codes offered in the Movie edit dropdown, one per line. "
                "Leave empty to use the built-in default."
            ),
        },
        "genres_tv": {
            "title": _("TV genres"),
            "help_text": _(
                "Genre codes offered in the TV edit dropdown, one per line. "
                "Leave empty to use the built-in default."
            ),
        },
        "genres_music": {
            "title": _("Music genres"),
            "help_text": _(
                "Genre codes offered in the Music edit dropdown, one per line. "
                "Leave empty to use the built-in default."
            ),
        },
        "genres_game": {
            "title": _("Game genres"),
            "help_text": _(
                "Genre codes offered in the Game edit dropdown, one per line. "
                "Leave empty to use the built-in default."
            ),
        },
        "genres_podcast": {
            "title": _("Podcast genres"),
            "help_text": _(
                "Genre codes offered in the Podcast edit dropdown, one per line. "
                "Leave empty to use the built-in default."
            ),
        },
        "genres_performance": {
            "title": _("Performance genres"),
            "help_text": _(
                "Genre codes offered in the Performance edit dropdown, one per "
                "line. Leave empty to use the built-in default."
            ),
        },
    }
    layout = {
        _("Genres by category"): [
            "genres_movie",
            "genres_tv",
            "genres_music",
            "genres_game",
            "genres_podcast",
            "genres_performance",
        ],
    }


@method_decorator(login_required, name="dispatch")
@method_decorator(superuser_required, name="dispatch")
class EnvironmentSettings(TemplateView):
    """
    Read-only view of the settings that come from environment variables and
    have no SiteConfig counterpart, so the manage pages together show every
    active setting. Passwords and keys are masked before display.
    """

    template_name = "manage/environment.html"
    section = "environment"
    # group title -> [(env var, getter of the effective value from settings)]
    groups: ClassVar[dict[Any, list[tuple[str, Callable[[], object]]]]] = {
        _("Site"): [
            ("NEODB_SITE_DOMAIN", lambda: settings.SITE_DOMAIN),
            ("NEODB_SITE_URL", lambda: settings.SITE_INFO["site_url"]),
            ("NEODB_DEBUG", lambda: settings.DEBUG),
            ("SSL_ONLY", lambda: settings.SSL_ONLY),
            ("NEODB_TIMEZONE", lambda: settings.TIME_ZONE),
            ("NEODB_LOG_LEVEL", lambda: settings.LOG_LEVEL),
            ("NEODB_ADMIN_HANDLES", lambda: settings.ADMIN_HANDLES),
            ("NEODB_EXTRA_APPS", lambda: settings.EXTRA_APPS),
        ],
        _("Database and services"): [
            ("NEODB_DB_URL", lambda: settings.DB_URL),
            ("TAKAHE_DB_URL", lambda: settings.TAKAHE_DB_URL),
            (
                "NEODB_DB_CONN_MAX_AGE",
                lambda: settings.DATABASES["default"]["CONN_MAX_AGE"],
            ),
            ("NEODB_REDIS_URL", lambda: settings.REDIS_URL),
            ("NEODB_SEARCH_URL", lambda: settings.SEARCH_URL),
        ],
        _("Media and files"): [
            ("MEDIA_BACKEND", lambda: settings.MEDIA_BACKEND),
            ("NEODB_MEDIA_ROOT", lambda: settings.MEDIA_ROOT),
            ("NEODB_MEDIA_URL", lambda: settings.MEDIA_URL),
            ("TAKAHE_MEDIA_ROOT", lambda: settings.TAKAHE_MEDIA_ROOT),
            ("TAKAHE_MEDIA_URL", lambda: settings.TAKAHE_MEDIA_URL),
            ("NEODB_STATIC_ROOT", lambda: settings.STATIC_ROOT),
            ("NEODB_DOWNLOADER_SAVE_DIR", lambda: settings.DOWNLOADER_SAVEDIR),
        ],
        _("Monitoring"): [
            ("NEODB_SENTRY_DSN", lambda: settings.SENTRY_DSN),
            ("NEODB_SENTRY_SAMPLE_RATE", lambda: settings.SENTRY_SAMPLE_RATE),
        ],
        _("Security"): [
            ("NEODB_SECRET_KEY", lambda: settings.SECRET_KEY),
            ("NEODB_TRUSTED_PROXY_DEPTH", lambda: settings.TRUSTED_PROXY_DEPTH),
        ],
    }

    @classmethod
    def env_var_names(cls) -> set[str]:
        return {name for entries in cls.groups.values() for name, _getter in entries}

    other_title = _("Other environment variables")
    other_help = _(
        "Present in the environment of this process but not read by NeoDB "
        "settings. They are used by Docker Compose or by Takahe."
    )

    @staticmethod
    def _is_set(name: str) -> bool:
        # FileAwareEnv also accepts the value from a file named by VAR_FILE
        return name in os.environ or f"{name}_FILE" in os.environ

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["section"] = self.section
        context["nav_sections"] = MANAGE_NAV_SECTIONS
        groups = [
            {
                "title": title,
                "rows": [
                    {
                        "name": name,
                        "value": hide_secret(name, getter()),
                        "is_default": not self._is_set(name),
                    }
                    for name, getter in entries
                ],
            }
            for title, entries in self.groups.items()
        ]
        # Variables this process received that boofilsic.settings never reads,
        # e.g. what docker compose forwards for Takahe. Shown raw, masked.
        known = self.env_var_names() | set(ENV_VARS_WITH_SITE_SETTING)
        other_rows = [
            {"name": name, "value": hide_secret(name, value)}
            for name, value in sorted(os.environ.items())
            if name.startswith(("NEODB_", "TAKAHE_"))
            and name not in known
            and name.removesuffix("_FILE") not in known
        ]
        if other_rows:
            groups.append(
                {"title": self.other_title, "help": self.other_help, "rows": other_rows}
            )
        context["groups"] = groups
        return context


@login_required
@superuser_required
def manage_root(request):
    return redirect("common:manage_branding")
