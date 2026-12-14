from auditlog.registry import auditlog

from .book import Edition, EditionInSchema, EditionSchema, Series, Work
from .collection import Collection as CatalogCollection
from .common import (
    AvailableItemCategory,
    IdealIdTypes,
    IdType,
    ItemCategory,
    SiteName,
)
from .exhibition import Exhibition, ExhibitionKind, ExhibitionSchema
from .creator import (
    VerifiedCreator,
    creator_identity_candidates,
    match_creator_identity,
    resolve_creator_identity,
    user_controls_owner,
    user_owned_claims_q,
)
from .game import Game, GameInSchema, GameSchema
from .item import (
    CreditRole,
    ExternalResource,
    Item,
    ItemCredit,
    ItemInSchema,
    ItemSchema,
    LookupIdDescriptor,
    PrimaryLookupIdDescriptor,
    item_categories,
    item_content_types,
)
from .movie import Movie, MovieInSchema, MovieSchema
from .music import Album, AlbumInSchema, AlbumSchema
from .people import (
    ItemPeopleRelation,
    People,
    PeopleInSchema,
    PeopleRole,
    PeopleSchema,
    PeopleType,
)
from .performance import (
    Performance,
    PerformanceProduction,
    PerformanceProductionSchema,
    PerformanceSchema,
)
from .place import (
    Place,
    PlaceKind,
    PlaceRefSchema,
    PlaceSchema,
    PlaceType,
    VenueRefSchema,
)
from .place_events import PlaceEvents
from .podcast import (
    Podcast,
    PodcastEpisode,
    PodcastEpisodeSchema,
    PodcastInSchema,
    PodcastSchema,
)
from .recommendation import ItemSimilarity, RecommendationDismissal, UserRecommendation
from .tv import (
    TVEpisode,
    TVEpisodeSchema,
    TVSeason,
    TVSeasonInSchema,
    TVSeasonSchema,
    TVShow,
    TVShowInSchema,
    TVShowSchema,
)

# class Fanfic(Item):

#     class Meta:
#         proxy = True


def init_catalog_audit_log():
    for cls in Item.__subclasses__():
        auditlog.register(
            cls,
            exclude_fields=[
                "id",
                "item_ptr",
                "polymorphic_ctype",
                "metadata",
                "created_time",
                "edited_time",
                # related fields are not supported in django-auditlog yet
                "lookup_ids",
                "external_resources",
                "merged_from_items",
                "focused_comments",
            ],
        )

    auditlog.register(
        ExternalResource, include_fields=["item", "id_type", "id_value", "url"]
    )

    auditlog.register(
        ItemCredit,
        include_fields=["item", "person", "role", "name", "character_name"],
    )

    # logger.debug(f"Catalog audit log initialized for {item_content_types().values()}")


__all__ = [
    "IdType",
    "SiteName",
    "ItemCategory",
    "PrimaryLookupIdDescriptor",
    "LookupIdDescriptor",
    "AvailableItemCategory",
    "Item",
    "ExternalResource",
    "CatalogCollection",
    "AvailableItemCategory",
    "ExternalResource",
    "IdType",
    "IdealIdTypes",
    "Item",
    "ItemCategory",
    "ItemInSchema",
    "ItemSchema",
    "SiteName",
    "item_categories",
    "item_content_types",
    "Edition",
    "Exhibition",
    "ExhibitionKind",
    "ExhibitionSchema",
    "EditionInSchema",
    "EditionSchema",
    "Series",
    "Work",
    "Game",
    "GameInSchema",
    "GameSchema",
    "Movie",
    "MovieInSchema",
    "MovieSchema",
    "Album",
    "AlbumInSchema",
    "AlbumSchema",
    "Performance",
    "PerformanceProduction",
    "PerformanceProductionSchema",
    "PerformanceSchema",
    "Place",
    "PlaceKind",
    "PlaceRefSchema",
    "PlaceSchema",
    "PlaceType",
    "PlaceEvents",
    "VenueRefSchema",
    "Podcast",
    "PodcastEpisode",
    "PodcastEpisodeSchema",
    "PodcastInSchema",
    "PodcastSchema",
    "TVEpisode",
    "TVEpisodeSchema",
    "TVSeason",
    "TVSeasonInSchema",
    "TVSeasonSchema",
    "TVShow",
    "TVShowInSchema",
    "TVShowSchema",
    "init_catalog_audit_log",
    "People",
    "PeopleInSchema",
    "PeopleSchema",
    "PeopleType",
    "PeopleRole",
    "ItemPeopleRelation",
    "CreditRole",
    "ItemCredit",
    "ItemSimilarity",
    "UserRecommendation",
    "RecommendationDismissal",
    "VerifiedCreator",
    "creator_identity_candidates",
    "match_creator_identity",
    "resolve_creator_identity",
    "user_controls_owner",
    "user_owned_claims_q",
]
