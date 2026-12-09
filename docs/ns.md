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
| `Status`{#Status} | The shelf status that a user gives to a catalog item. Properties: `status`, `withRegardTo`. |
| `Rating`{#Rating} | A grade for a catalog item. Properties: `value`, `best`, `worst`, `withRegardTo`. |
| `Comment`{#Comment} | A short comment on a catalog item. The text is in `content`. Optional properties: `relatedWithItemPosition`, `relatedWithItemPositionType`. |
| `Review`{#Review} | A long review of a catalog item. The title is in `name` and the Markdown body is in `content`, with `mediaType` `text/markdown`. |
| `Shelf`{#Shelf} | The envelope of a list: a collection that a user curates, or a shelf that holds the items with one status. `first` and `last` link to the first and last `OrderedCollectionPage` of its members. A shelf has `shelfType`. A dynamic collection has `query`. |
| `ShelfItem`{#ShelfItem} | One member of a list. Properties: `withRegardTo`, `collection`, `post`, `commentText`. |
| `Checkin`{#Checkin} | A visit of a user to a place. `withRegardTo` is the place, `published` is the time of the visit, and the optional text is in `content`. Optional property: `relatedItem`. The post also has the place as an ActivityStreams `Place` in `location`. When a mark or a review tells where the item was seen, its post carries the `Checkin` next to the `Status` or `Review`, with the item as `relatedItem`. |

A reading note has the ActivityStreams type `Note`, with `withRegardTo` and
`progress`.

## Properties

| Term | Description |
|---|---|
| `relatedWith`{#relatedWith} | On a `Note` or `Article` post: the NeoDB objects that the post carries, for example a `Status`, a `Comment` and a `Rating` for the same item. Always a set. |
| `withRegardTo`{#withRegardTo} | The IRI of the catalog item that the object is about. |
| `relatedItem`{#relatedItem} | On a `Checkin`: the IRI of the catalog item that the user saw at the place, for example a performance or an exhibition. On an `Event`: the IRI of the catalog item that the event is about, for example the book of a book club meeting. |
| `status`{#status} | On a `Status`: `wishlist`, `progress`, `complete` or `dropped`. |
| `value`{#value} | On a `Rating`: the grade, an integer from 1 to 10. On a `progress` object: the position, as a string. |
| `best`{#best} | On a `Rating`: the highest grade, always 10. |
| `worst`{#worst} | On a `Rating`: the lowest grade, always 1. |
| `progress`{#progress} | On a reading note: how far the user got. An object with a [progress type](#progress-types) as `type` and the position as `value`. |
| `title`{#title} | On a reading note: the title. Older NeoDB versions send only `title`. NeoDB now also sends `name`, and readers accept either. |
| `relatedWithItemPosition`{#relatedWithItemPosition} | On a `Comment`: the position in the item that the comment is about, in seconds, for example in a podcast episode. |
| `relatedWithItemPositionType`{#relatedWithItemPositionType} | On a `Comment`: the kind of `relatedWithItemPosition`. The only value is `time`. |
| `shelfType`{#shelfType} | On a `Shelf`: `wishlist`, `progress`, `complete` or `dropped`. A collection does not have it. |
| `query`{#query} | On a `Shelf`: the search query that selects the items of a dynamic collection. |
| `collection`{#collection} | On a `ShelfItem`: the IRI of the collection that holds the member. |
| `post`{#post} | On a `ShelfItem` of a shelf: the IRI of the post for the mark. |
| `commentText`{#commentText} | On a `ShelfItem` of a collection: the note that the user wrote for the member. |

## Progress types

These terms are values of `type` in a `progress` object.

| Term | The `value` is |
|---|---|
| `page`{#page} | a page number |
| `chapter`{#chapter} | a chapter number |
| `part`{#part} | a part number |
| `episode`{#episode} | an episode number |
| `track`{#track} | a track number |
| `cycle`{#cycle} | a cycle number |
| `percentage`{#percentage} | a percentage, from 0 to 100 |
| `timestamp`{#timestamp} | a time, for example `1:23:45` |

## Catalog types

A catalog item has one of these types. A post shows the items that it refers
to as `tag` entries of these types, with `href`, `name` and `image`.

| Term | Description |
|---|---|
| `Edition`{#Edition} | A book edition |
| `Work`{#Work} | A book work, which groups editions |
| `Series`{#Series} | A book series |
| `Movie`{#Movie} | A movie |
| `TVShow`{#TVShow} | A TV show |
| `TVSeason`{#TVSeason} | A season of a TV show |
| `TVEpisode`{#TVEpisode} | An episode of a TV season |
| `Album`{#Album} | A music album |
| `Game`{#Game} | A game |
| `Podcast`{#Podcast} | A podcast |
| `PodcastEpisode`{#PodcastEpisode} | An episode of a podcast |
| `Performance`{#Performance} | A performance, for example a play |
| `PerformanceProduction`{#PerformanceProduction} | A production of a performance |
| `Exhibition`{#Exhibition} | An exhibition, convention, festival or fair, held at a place for a time |
| `People`{#People} | A person or an organization |

A place item uses the ActivityStreams core type
[`Place`](https://www.w3.org/TR/activitystreams-vocabulary/#dfn-place), not a
term of this vocabulary, both as a `tag` entry and in its item document.

## Catalog item fields

A catalog item URL serves JSON-LD for `application/activity+json` and for the
ActivityStreams profile of `application/ld+json`. Its context sets `@vocab` to
`https://neodb.net/ns#`, so each field of the item expands under this
namespace. Only `id`, `type`, `url` and `name` keep their ActivityStreams
meaning, and so do `latitude` and `longitude`, which only a place has. The fields follow the item schema of the [NeoDB API](api.md), and this
page does not list them. For example, the `actor` of a movie is a credit name,
not an ActivityStreams actor.
