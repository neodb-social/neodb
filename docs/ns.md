# NeoDB ActivityPub vocabulary

NeoDB extends ActivityStreams with the terms on this page. The IRI of a term is
`https://neodb.net/ns#` followed by the term, for example
`https://neodb.net/ns#Rating`. The usual prefix is `neodb`.

NeoDB sends its JSON-LD context inline in every document, so a processor does
not need to fetch this page. For the shape of posts, lists and catalog items on
the wire, see [ActivityPub federation](internals/activitypub.md).

## JSON-LD context

<https://neodb.net/ns.jsonld> holds the term definitions that
NeoDB puts in the inline context of its posts. Use it after the ActivityStreams
context:

```json
{
  "@context": [
    "https://www.w3.org/ns/activitystreams",
    "https://neodb.net/ns.jsonld"
  ]
}
```

The context also maps `sensitive` to the ActivityStreams extension
`as:sensitive`.

## Classes

| Term | Description |
|---|---|
| <span id="Status"></span>`Status` | The shelf status that a user gives to a catalog item. Properties: `status`, `withRegardTo`. |
| <span id="Rating"></span>`Rating` | A grade for a catalog item. Properties: `value`, `best`, `worst`, `withRegardTo`. |
| <span id="Comment"></span>`Comment` | A short comment on a catalog item. The text is in `content`. Optional properties: `relatedWithItemPosition`, `relatedWithItemPositionType`. |
| <span id="Review"></span>`Review` | A long review of a catalog item. The title is in `name` and the Markdown body is in `content`, with `mediaType` `text/markdown`. |
| <span id="Shelf"></span>`Shelf` | The envelope of a list: a collection that a user curates, or a shelf that holds the items with one status. The members are in an `OrderedCollection` that `first` and `last` link to. A shelf has `shelfType`. A dynamic collection has `query`. |
| <span id="ShelfItem"></span>`ShelfItem` | One member of a list. Properties: `withRegardTo`, `collection`, `post`, `commentText`. |

A reading note has the ActivityStreams type `Note`, with `withRegardTo` and
`progress`.

## Properties

| Term | Description |
|---|---|
| <span id="relatedWith"></span>`relatedWith` | On a `Note` or `Article` post: the NeoDB objects that the post carries, for example a `Status`, a `Comment` and a `Rating` for the same item. Always a set. |
| <span id="withRegardTo"></span>`withRegardTo` | The IRI of the catalog item that the object is about. |
| <span id="status"></span>`status` | On a `Status`: `wishlist`, `progress`, `complete` or `dropped`. |
| <span id="value"></span>`value` | On a `Rating`: the grade, an integer from 1 to 10. On a `progress` object: the position, as a string. |
| <span id="best"></span>`best` | On a `Rating`: the highest grade, always 10. |
| <span id="worst"></span>`worst` | On a `Rating`: the lowest grade, always 1. |
| <span id="progress"></span>`progress` | On a reading note: how far the user got. An object with a [progress type](#progress-types) as `type` and the position as `value`. |
| <span id="title"></span>`title` | On a reading note: the title. Older NeoDB versions send only `title`. NeoDB now also sends `name`, and readers accept either. |
| <span id="relatedWithItemPosition"></span>`relatedWithItemPosition` | On a `Comment`: the position in the item that the comment is about, in seconds, for example in a podcast episode. |
| <span id="relatedWithItemPositionType"></span>`relatedWithItemPositionType` | On a `Comment`: the kind of `relatedWithItemPosition`. The only value is `time`. |
| <span id="shelfType"></span>`shelfType` | On a `Shelf`: `wishlist`, `progress`, `complete` or `dropped`. A collection does not have it. |
| <span id="query"></span>`query` | On a `Shelf`: the search query that selects the items of a dynamic collection. |
| <span id="collection"></span>`collection` | On a `ShelfItem`: the IRI of the collection that holds the member. |
| <span id="post"></span>`post` | On a `ShelfItem` of a shelf: the IRI of the post for the mark. |
| <span id="commentText"></span>`commentText` | On a `ShelfItem` of a collection: the note that the user wrote for the member. |

## Progress types

These terms are values of `type` in a `progress` object.

| Term | The `value` is |
|---|---|
| <span id="page"></span>`page` | a page number |
| <span id="chapter"></span>`chapter` | a chapter number |
| <span id="part"></span>`part` | a part number |
| <span id="episode"></span>`episode` | an episode number |
| <span id="track"></span>`track` | a track number |
| <span id="cycle"></span>`cycle` | a cycle number |
| <span id="percentage"></span>`percentage` | a percentage, from 0 to 100 |
| <span id="timestamp"></span>`timestamp` | a time, for example `1:23:45` |

## Catalog types

A catalog item has one of these types. A post shows the items that it refers
to as `tag` entries of these types, with `href`, `name` and `image`.

| Term | Description |
|---|---|
| <span id="Edition"></span>`Edition` | A book edition |
| <span id="Work"></span>`Work` | A book work, which groups editions |
| <span id="Series"></span>`Series` | A book series |
| <span id="Movie"></span>`Movie` | A movie |
| <span id="TVShow"></span>`TVShow` | A TV show |
| <span id="TVSeason"></span>`TVSeason` | A season of a TV show |
| <span id="TVEpisode"></span>`TVEpisode` | An episode of a TV season |
| <span id="Album"></span>`Album` | A music album |
| <span id="Game"></span>`Game` | A game |
| <span id="Podcast"></span>`Podcast` | A podcast |
| <span id="PodcastEpisode"></span>`PodcastEpisode` | An episode of a podcast |
| <span id="Performance"></span>`Performance` | A performance, for example a play |
| <span id="PerformanceProduction"></span>`PerformanceProduction` | A production of a performance |
| <span id="People"></span>`People` | A person or an organization |

## Catalog item fields

A catalog item URL serves JSON-LD for `application/activity+json` and for the
ActivityStreams profile of `application/ld+json`. Its context sets `@vocab` to
`https://neodb.net/ns#`, so each field of the item expands under this
namespace. Only `id`, `type`, `url` and `name` keep their ActivityStreams
meaning. The fields follow the item schema of the [NeoDB API](api.md), and this
page does not list them. For example, the `actor` of a movie is a credit name,
not an ActivityStreams actor.
