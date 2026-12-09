"""JSON-LD terms shared by the NeoDB and Takahē applications."""

ACTIVITYSTREAMS = "https://www.w3.org/ns/activitystreams"
NEODB = "https://neodb.net/ns#"

JOURNAL_TERMS = {
    "neodb": NEODB,
    **{
        term: "neodb:" + term
        for term in (
            "Checkin",
            "Comment",
            "Rating",
            "Review",
            "Shelf",
            "ShelfItem",
            "Status",
            "best",
            "commentText",
            "progress",
            "query",
            "relatedWithItemPosition",
            "relatedWithItemPositionType",
            "shelfType",
            "status",
            "title",
            "value",
            "worst",
            # Note.progress uses these as JSON-LD types.
            "chapter",
            "cycle",
            "episode",
            "page",
            "part",
            "percentage",
            "timestamp",
            "track",
        )
    },
    "withRegardTo": {"@id": "neodb:withRegardTo", "@type": "@id"},
    "relatedItem": {"@id": "neodb:relatedItem", "@type": "@id"},
    "collection": {"@id": "neodb:collection", "@type": "@id"},
    "post": {"@id": "neodb:post", "@type": "@id"},
    "sensitive": "as:sensitive",
}

POST_TERMS = {
    "neodb": NEODB,
    "relatedWith": {
        "@id": "neodb:relatedWith",
        "@container": "@set",
    },
    # Catalog references also appear as tags alongside ordinary AS tags.
    **{
        term: "neodb:" + term
        for term in (
            "Album",
            "Edition",
            "Exhibition",
            "Game",
            "Movie",
            "People",
            "Performance",
            "PerformanceProduction",
            "Podcast",
            "PodcastEpisode",
            "Series",
            "TVEpisode",
            "TVSeason",
            "TVShow",
            "Work",
        )
    },
}

FEP_8A8E = "https://w3id.org/fep/8a8e/"
SCHEMA = "http://schema.org/"
XSD_BOOLEAN = "http://www.w3.org/2001/XMLSchema#boolean"
MOBILIZON = "https://mobilizon.org/ns#"
# the Schema.org namespace as Mobilizon spells it
MOBILIZON_SCHEMA = "http://schema.org#"

# Event terms under the key names that Mobilizon and Gancio read; both read
# keys, not IRIs. Times, zone, status and flags take the IRIs of FEP-8a8e.
# joinMode, externalParticipationUrl and isOnline take the definitions of the
# Mobilizon context, which defined them first and is the one consumer, so
# these three read back under the same keys in a relayed Mobilizon event.
EVENT_TERMS = {
    "timezone": FEP_8A8E + "timezone",
    "eventStatus": {"@id": FEP_8A8E + "eventStatus", "@type": "@vocab"},
    "EventScheduled": FEP_8A8E + "EventScheduled",
    "EventTentative": FEP_8A8E + "EventTentative",
    "EventCancelled": FEP_8A8E + "EventCancelled",
    "isAllDayEvent": {"@id": FEP_8A8E + "isAllDayEvent", "@type": XSD_BOOLEAN},
    "displayEndTime": {"@id": FEP_8A8E + "displayEndTime", "@type": XSD_BOOLEAN},
    "joinMode": {"@id": MOBILIZON + "joinMode", "@type": MOBILIZON + "joinModeType"},
    "externalParticipationUrl": {
        "@id": MOBILIZON + "externalParticipationUrl",
        "@type": MOBILIZON_SCHEMA + "URL",
    },
    "isOnline": {"@id": MOBILIZON + "isOnline", "@type": MOBILIZON_SCHEMA + "Boolean"},
    # the item an event is about, as for a check-in
    "relatedItem": {"@id": NEODB + "relatedItem", "@type": "@id"},
    # Mobilizon reads its status from the prefixed key ical:status; a bare
    # "status" would clash with the term of NeoDB pieces
    "ical": "http://www.w3.org/2002/12/cal/ical#",
}

# Places of an event, from Schema.org as FEP-8a8e says. In the trusted inbound
# context they apply within "location" only, so a generic "address" elsewhere
# stays undefined.
LOCATION_TERMS = {
    "VirtualLocation": SCHEMA + "VirtualLocation",
    "PostalAddress": SCHEMA + "PostalAddress",
    "address": SCHEMA + "address",
    "streetAddress": SCHEMA + "streetAddress",
    "addressLocality": SCHEMA + "addressLocality",
    "addressRegion": SCHEMA + "addressRegion",
    "postalCode": SCHEMA + "postalCode",
    "addressCountry": SCHEMA + "addressCountry",
}
