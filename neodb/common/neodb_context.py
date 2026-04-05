"""JSON-LD terms shared by the NeoDB and Takahē applications."""

ACTIVITYSTREAMS = "https://www.w3.org/ns/activitystreams"
NEODB = "https://neodb.social/ns#"

# Scope journal terms to relatedWith. For example, a rating's "value"
# and a profile field's "value" belong to different vocabularies.
JOURNAL_TERMS = {
    "neodb": NEODB,
    **{
        term: "neodb:" + term
        for term in (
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
    "collection": {"@id": "neodb:collection", "@type": "@id"},
    "post": {"@id": "neodb:post", "@type": "@id"},
    "sensitive": "as:sensitive",
}

POST_TERMS = {
    "neodb": NEODB,
    "relatedWith": {
        "@id": "neodb:relatedWith",
        "@container": "@set",
        "@context": JOURNAL_TERMS,
    },
    # Catalog references also appear as tags alongside ordinary AS tags.
    **{
        term: "neodb:" + term
        for term in (
            "Album",
            "Edition",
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
