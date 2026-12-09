import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    from sentry_sdk._types import Event, Hint, Log

MetricAttributes = Mapping[str, str | int | float | bool | None]

# The default EventScrubber matches keys exactly, so OAuth form fields need
# their own entries, and so does a position of "Near me" or of a nearby
# query, which is never kept. takahe/takahe/settings.py keeps a copy of these
# helpers.
SENTRY_EXTRA_DENYLIST = [
    "access_token",
    "client_secret",
    "refresh_token",
    "lat",
    "lon",
    "latitude",
    "longitude",
]
_SECRET_QUERY = re.compile(
    r"(?:^|[?&;])(?:api_key|access_token|client_secret|key|token|lat|lon)=",
    re.IGNORECASE,
)
_POSITION_KEYS = {"lat", "lon", "latitude", "longitude"}
# a position in any text: a query parameter, as in the repr of a request
# that Django logs with every 4xx and 5xx or the address of a Photon request,
# or a key and value in the repr of a dict or an object
_POSITION = re.compile(
    r"(?:\b|(?<=%3F)|(?<=%26))(lat|lon|latitude|longitude)\b"
    r"(['\"]?\s*(?:[:=]|%3D)\s*['\"]?)[-+\w.]*",
    re.IGNORECASE,
)
# frames whose variables hold a position, or values made from it: box bounds,
# distances, built addresses; the frames they call hold them too
_POSITION_FRAMES: dict[str, set[str] | None] = {
    "catalog.views.place": None,
    "catalog.models.place": {
        "parse_nearby",
        "nearby",
        "nearby_queryset",
        "nearby_box",
        "distance_expression",
    },
    "catalog.apis": {"nearby_places"},
    "catalog.sites.osm": {"near_url", "near_task", "venue_url", "venue_search"},
    "journal.views.checkin": {"place_near"},
    # an import of check-ins holds where the member was
    "journal.importers.checkin": None,
    "journal.importers.swarm": None,
    "journal.importers.anchor": None,
}


# request headers that hold the address of the page a request came from
_PAGE_URL_HEADERS = ("referer", "hx-current-url")

# the secret of a private calendar feed is a segment of its path
_SECRET_PATH = re.compile(r"(/calendar/)[^/?#]+(\.ics)")


def _redact_secret_path(data: dict, key: str) -> None:
    value = data.get(key)
    if isinstance(value, str) and _SECRET_PATH.search(value):
        data[key] = _SECRET_PATH.sub(r"\1[Filtered]\2", value)


def _strip_secret_query(data: dict, url_key: str, query_key: str) -> None:
    url = data.get(url_key)
    if isinstance(url, str) and _SECRET_QUERY.search(url):
        data[url_key] = url.split("?", 1)[0]
    query = data.get(query_key)
    if isinstance(query, str) and _SECRET_QUERY.search(query):
        data[query_key] = ""


def _mask_positions(value: Any) -> Any:
    if isinstance(value, str):
        return _POSITION.sub(r"\1\2[Filtered]", value)
    if isinstance(value, dict):
        for key, item in value.items():
            value[key] = _mask_positions(item)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            value[i] = _mask_positions(item)
    return value


def _holds_position(frame: Any) -> bool:
    if not isinstance(frame, dict):
        return False
    module = frame.get("module")
    if module not in _POSITION_FRAMES:
        return False
    functions = _POSITION_FRAMES[module]
    name = str(frame.get("function") or "").rsplit(".", 1)[-1]
    return functions is None or name in functions


def _drop_position_vars(event: Any) -> None:
    """Drop the variables of the first frame that holds a position and of
    every frame it calls. A chained exception, such as the driver error under
    a database error, has its own stack that starts below those frames, so
    with a position in the event, a stack with none of them loses all its
    variables."""
    stacks = []
    for part in ("exception", "threads"):
        values = (event.get(part) or {}).get("values") or []
        for value in values:
            stack = value.get("stacktrace") if isinstance(value, dict) else None
            frames = stack.get("frames") if isinstance(stack, dict) else None
            if isinstance(frames, list):
                stacks.append([f for f in frames if isinstance(f, dict)])
    marked = [any(_holds_position(f) for f in frames) for frames in stacks]
    if not any(marked):
        return
    for frames, has_position in zip(stacks, marked):
        # outermost first
        inside = not has_position
        for frame in frames:
            inside = inside or _holds_position(frame)
            if inside:
                frame.pop("vars", None)


def before_send(event: "Event", hint: "Hint") -> "Event":
    """Drop cookies, credential-bearing query strings, a position, and the
    secret of a calendar feed from an event or transaction."""
    _drop_position_vars(event)
    _mask_positions(event)
    request: Any = event.get("request")
    if isinstance(request, dict):
        request.pop("cookies", None)
        headers = request.get("headers")
        if isinstance(headers, dict):
            for key, value in headers.items():
                if key.lower() == "cookie":
                    headers[key] = "[Filtered]"
                elif (
                    key.lower() in _PAGE_URL_HEADERS
                    and isinstance(value, str)
                    and _SECRET_QUERY.search(value)
                ):
                    headers[key] = value.split("?", 1)[0]
        _strip_secret_query(request, "url", "query_string")
        _redact_secret_path(request, "url")
    _redact_secret_path(event, "transaction")  # pyrefly: ignore[bad-argument-type]
    spans: Any = event.get("spans") or []
    for span in spans:
        data = span.get("data") if isinstance(span, dict) else None
        if isinstance(data, dict):
            _strip_secret_query(data, "url", "http.query")
    return event


def before_breadcrumb(crumb: dict, hint: dict) -> dict:
    """The SDK keeps an outgoing request's query in `http.query`, which no
    scrubber key matches."""
    data = crumb.get("data")
    if isinstance(data, dict):
        _strip_secret_query(data, "url", "http.query")
    return _mask_positions(crumb)


def before_send_log(log: "Log", hint: "Hint") -> "Log":
    """Mask a position in a log, whose attributes hold the extra of the
    record, such as the request Django logs with every 4xx and 5xx."""
    log["body"] = _mask_positions(log.get("body"))
    attributes: Any = log.get("attributes")
    if isinstance(attributes, dict):
        for key, value in attributes.items():
            if str(key).lower() in _POSITION_KEYS:
                attributes[key] = "[Filtered]"
            elif isinstance(value, (str, list)):
                attributes[key] = _mask_positions(value)
            elif not isinstance(value, (bool, int, float)) and value is not None:
                try:
                    text = repr(value)
                except Exception:
                    continue
                if _POSITION.search(text):
                    attributes[key] = _mask_positions(text)
    return log


def sentry_options() -> dict[str, Any]:
    """The options of sentry_sdk.init that keep private data out of Sentry."""
    from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

    return {
        "send_default_pii": True,
        "event_scrubber": EventScrubber(
            denylist=[*DEFAULT_DENYLIST, *SENTRY_EXTRA_DENYLIST],
            recursive=True,
            send_default_pii=True,
        ),
        "before_send": before_send,
        "before_send_transaction": before_send,
        "before_breadcrumb": before_breadcrumb,
        "before_send_log": before_send_log,
    }


def url_domain(url: str | None) -> str:
    if not url:
        return "unknown"
    parsed = urlparse(url if "://" in url else f"//{url}")
    return (parsed.hostname or "unknown").lower()


def _clean_attributes(attributes: MetricAttributes | None) -> dict[str, Any]:
    if not attributes:
        return {}
    return {key: value for key, value in attributes.items() if value is not None}


def count(
    key: str,
    value: int | float = 1,
    attributes: MetricAttributes | None = None,
) -> None:
    """Emit a Sentry counter metric when Sentry is configured."""
    try:
        import sentry_sdk
    except ImportError:
        return

    is_initialized = getattr(sentry_sdk, "is_initialized", None)
    if not callable(is_initialized) or not is_initialized():
        return

    metrics = getattr(sentry_sdk, "metrics", None)
    metrics_count = getattr(metrics, "count", None)
    if not callable(metrics_count):
        return

    try:
        metrics_count(key, value, attributes=_clean_attributes(attributes))
    except Exception:
        return


def record_activity(action: str, source: str) -> None:
    """Emit a `user.activity` counter for a user-initiated action.

    ``source`` is ``"api"`` or ``"web"``. Call this at the view/API layer;
    importer/exporter per-item processing should not call it (the import or
    export *start* is recorded by the triggering view instead).
    """
    count("user.activity", attributes={"action": action, "source": source})


def record_registration_captcha(outcome: str, reason: str = "") -> None:
    """Emit a `registration.captcha` counter for one captcha outcome.

    ``outcome`` is the coarse bucket (``issued``, ``passed``, ``wrong_answer``,
    ``bad_trace``, ``expired``, ``exhausted``, ``rate_limited``, ``fail_open``).
    For ``bad_trace``, ``reason`` names the check that rejected it, so a
    false-positive spike is diagnosable rather than merely visible.

    Attributes stay low-cardinality on purpose: never pass an IP address, item
    id, tile token or handle. Per-address state belongs in the cache, where the
    failure cap keeps it.
    """
    count(
        "registration.captcha",
        attributes={"outcome": outcome, "reason": reason or outcome},
    )


def record_catalog_edit(action: str, item_type: str, op: str = "") -> None:
    """Emit a `catalog.edit` counter for a user-initiated catalog change.

    ``action`` is the coarse bucket (``create``/``update``/``delete``, plus
    ``fetch``/``verify`` for the crawl and verification triggers); ``op`` names
    the specific view so a single bucket stays breakable down. ``item_type`` is
    ``Item.class_name``.

    Call this at the view layer only. Background refresh writes items through
    the same models, so a model-level hook could not tell the two apart.
    """
    count(
        "catalog.edit",
        attributes={"action": action, "type": item_type, "op": op or action},
    )
