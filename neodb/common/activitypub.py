from django.http import HttpRequest, JsonResponse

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
}


def activitypub_media_type(request: HttpRequest) -> str | None:
    offered = [
        fmt
        for fmt in (ACTIVITY_JSON, LD_JSON)
        if (match := request.accepted_type(fmt)) and match.sub_type != "*"
    ]
    preferred = request.get_preferred_type(["text/html", *offered])
    if preferred in offered:
        return preferred
    return None


def journal_ap_response(data: dict, content_type: str = ACTIVITY_JSON) -> JsonResponse:
    return JsonResponse(
        {"@context": [ACTIVITYSTREAMS, JOURNAL_TERMS], **data},
        content_type=content_type,
    )
