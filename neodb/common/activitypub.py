from urllib.request import parse_http_list

from django.http import HttpRequest, JsonResponse
from django.http.request import MediaType

from .neodb_context import ACTIVITYSTREAMS, JOURNAL_TERMS, NEODB

ACTIVITY_JSON = "application/activity+json"
LD_JSON = f'application/ld+json; profile="{ACTIVITYSTREAMS}"'

# Catalog fields follow the API schema. In particular a movie's "actor"
# is a credit name, not an ActivityStreams actor IRI.
CATALOG_CONTEXT = {
    "@vocab": NEODB,
    "id": "@id",
    "type": "@type",
    "url": {"@id": ACTIVITYSTREAMS + "#url", "@type": "@id"},
    "name": ACTIVITYSTREAMS + "#name",
    # a place item is the ActivityStreams core type, as in post tags, with
    # its coordinates where a generic consumer looks for them
    "Place": ACTIVITYSTREAMS + "#Place",
    "latitude": ACTIVITYSTREAMS + "#latitude",
    "longitude": ACTIVITYSTREAMS + "#longitude",
}


def activitypub_media_type(request: HttpRequest) -> str | None:
    accept = request.headers.get("Accept", "")
    ranges = [(MediaType(value), value) for value in parse_http_list(accept)]
    # A specific q=0 overrides a wildcard. Django drops q=0 ranges before
    # ranking, so exclude refused representations before asking for its choice.
    ranges.sort(key=lambda pair: (pair[0].specificity, pair[0].quality), reverse=True)
    offered = []
    for content_type in ("text/html", ACTIVITY_JSON, LD_JSON):
        representation = MediaType(content_type)
        match = next(
            (media for media, raw in ranges if representation.match(raw)), None
        )
        if (
            match
            and match.quality
            and (content_type == "text/html" or match.specificity >= 2)
        ):
            offered.append(content_type)
    preferred = request.get_preferred_type(offered)
    return None if preferred == "text/html" else preferred


def journal_ap_response(data: dict, content_type: str = ACTIVITY_JSON) -> JsonResponse:
    return JsonResponse(
        {"@context": [ACTIVITYSTREAMS, JOURNAL_TERMS], **data},
        content_type=content_type,
    )
