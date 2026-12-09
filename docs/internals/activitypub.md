# ActivityPub Federation

NeoDB federates over ActivityPub (server-to-server). The implementation is based
on [Takahē](https://jointakahe.org), extended so that NeoDB instances can
exchange catalog, list and review data on top of ordinary Fediverse posts.
General ActivityPub servers can consume those posts as plain `Note` / `Article`
objects and ignore the NeoDB-specific extensions; NeoDB peers read the extensions
to reconstruct the underlying marks, ratings, reviews and lists.

For NeoDB's ATProto (Bluesky) behaviour, see [atproto.md](atproto.md).

## Federation topology

How NeoDB instances interconnect with each other, the Fediverse, and the Atmosphere:

![How NeoDB instances interconnect](../assets/federation.svg)

## Supported protocols and standards

- [ActivityPub](https://www.w3.org/TR/activitypub/) (server-to-server)
- [WebFinger](https://webfinger.net/)
- [HTTP Signatures](https://datatracker.ietf.org/doc/html/draft-cavage-http-signatures)
- [NodeInfo](https://nodeinfo.diaspora.software/)

## Supported FEPs

- [FEP-f1d5: NodeInfo in Fediverse Software](https://codeberg.org/fediverse/fep/src/branch/main/fep/f1d5/fep-f1d5.md)
- [FEP-8a8e: A common approach to using the Event object type](https://codeberg.org/fediverse/fep/src/branch/main/fep/8a8e/fep-8a8e.md), for [events](#events)

## NodeInfo

A NeoDB instance can be identified from its user agent string
(`NeoDB/x.x (+https://example.org)`) and the `protocols` array in its NodeInfo,
e.g. <https://neodb.social/nodeinfo/2.0/>:

```json
{
  "version": "2.0",
  "software": {
    "name": "neodb",
    "version": "0.10.4.13",
    "repository": "https://github.com/neodb-social/neodb",
    "homepage": "https://neodb.net/"
  },
  "protocols": ["activitypub", "neodb"],
  "metadata": {
    "nodeEnvironment": "production",
    "neodbFeatures": ["catalog.search"],
    "neodbFeatureParams": {
      "catalog.search": {"endpoint": "https://neodb.social/api/catalog/search"}
    }
  }
}
```

A NeoDB instance treats a domain as a NeoDB peer when its NodeInfo has `neodb`
in `protocols` and `nodeEnvironment` of `production`.

### Features

`metadata.neodbFeatures` lists the NeoDB features a server offers to peers;
`metadata.neodbFeatureParams` holds their parameters, keyed by token. A server
offers exactly what it lists: no list, or `[]`, means none. Tokens are
lowercase dotted strings whose meaning never changes; unknown tokens are
ignored.

| Token | Meaning |
|---|---|
| `catalog.search` | Peers may send catalog searches to `neodbFeatureParams["catalog.search"].endpoint` (default `https://<domain>/api/catalog/search`; used only when it is `https` on the server's domain or a subdomain) with the request and response shape of `/api/catalog/search`: `query`, `page` (20 items per page) and optional `category`; `data` is a list of items with `url` (a path on the server's domain), `display_title`, `brief`, `cover_image_url` and `external_resources` (a list). NeoDB advertises it unless *Allow incoming federated search* is off, or the instance runs in debug or without federation; it searches only peers that advertise it. |

## Extended activities

NeoDB adds two fields to the `Note` activity (and to `Article`, which carries
reviews):

- `relatedWith` is a list of NeoDB-specific activities associated with the post.
  For each entry, `id` and `href` are unique links to that activity,
  `withRegardTo` links to the catalog item, `attributedTo` links to the user, and
  `type` is one of:
    - `Status` — `status` is one of `complete`, `progress`, `wishlist`, `dropped`
    - `Rating` — `value` is the grade (integer 1-10); `worst` is always 1, `best` always 10
    - `Comment` — `content` is the comment text
    - `Review` — `name` is the title, `content` the body, `mediaType` is `text/markdown` (see [Review](#review))
    - `Note` — `name` is the title, `content` the note text (older instances sent the title as `title`; it is still emitted alongside `name`, and readers accept either)
    - `Shelf` — the lightweight envelope of a Collection or Shelf (see [Collections and shelves](#collections-and-shelves))
- `tag` carries the catalog items referenced by the activity. Each item's `type`
  is one of `Edition`, `Movie`, `TVShow`, `TVSeason`, `TVEpisode`, `Album`,
  `Game`, `Podcast`, `PodcastEpisode`, `Performance`, `PerformanceProduction`,
  `Exhibition`, or the ActivityStreams core type `Place` for a place, and `href`
  links to the item.

NeoDB terms expand under `https://neodb.net/ns#`, which
[the vocabulary page](../ns.md) documents. For example,
a rating in `relatedWith` has type `https://neodb.net/ns#Rating` and
`withRegardTo` identifies its catalog item by IRI. The enclosing post retains
its ActivityStreams type. The inline context travels with the post and its
Create and Update activities.

Catalog item URLs serve JSON-LD for `application/activity+json` and the
ActivityStreams profile of `application/ld+json`. The same media types on a
local `/p/<uuid>` resolve a status, rating, comment, or collection member. A
reading note has the ActivityStreams type `Note`, so its `/p/<uuid>` redirects
to the post that carries it. Private pieces and their parent lists use the same signed-viewer
visibility rules as shelves. Browsers follow a redirect to the post,
collection, or catalog item. Review and collection pages continue to advertise
the announcement post through an HTML alternate link when one is available.

### Review

A review rides in a post of `type: Article`. The outer object carries `name`,
`content` (HTML), `source` (`{content, mediaType: text/markdown}`) and `summary`
for general AP clients; the full `Review` activity sits in `relatedWith[0]` with
the raw markdown body and `withRegardTo` for NeoDB peers.

### Example

A post from `neodb.social` carrying a `Status`, `Comment` and `Rating`, captured before NeoDB added its namespace:

```json
{
  "@context": ["https://www.w3.org/ns/activitystreams", {
    "blurhash": "toot:blurhash",
    "Emoji": "toot:Emoji",
    "focalPoint": {
      "@container": "@list",
      "@id": "toot:focalPoint"
    },
    "Hashtag": "as:Hashtag",
    "manuallyApprovesFollowers": "as:manuallyApprovesFollowers",
    "sensitive": "as:sensitive",
    "toot": "http://joinmastodon.org/ns#",
    "votersCount": "toot:votersCount",
    "featured": {
      "@id": "toot:featured",
      "@type": "@id"
    }
  }, "https://w3id.org/security/v1"],
  "id": "https://neodb.social/@april_long_face@neodb.social/posts/380919151408919488/",
  "type": "Note",
  "relatedWith": [{
    "id": "https://neodb.social/p/5oyF0qRx96mKKmVpFzHtMM",
    "type": "Status",
    "status": "complete",
    "withRegardTo": "https://neodb.social/movie/7hfF7d0aFMaqHpFjUpq4zR",
    "attributedTo": "https://neodb.social/@april_long_face@neodb.social/",
    "href": "https://neodb.social/p/5oyF0qRx96mKKmVpFzHtMM",
    "published": "2024-11-17T10:16:42.745240+00:00",
    "updated": "2024-11-17T10:16:42.750917+00:00"
  }, {
    "id": "https://neodb.social/p/47cJnbQTkbSSN2izLwQMjo",
    "type": "Comment",
    "withRegardTo": "https://neodb.social/movie/7hfF7d0aFMaqHpFjUpq4zR",
    "attributedTo": "https://neodb.social/@april_long_face@neodb.social/",
    "content": "Broadway cin\u00e9math\u00e8que, at least I laughed hard.",
    "href": "https://neodb.social/p/47cJnbQTkbSSN2izLwQMjo",
    "published": "2024-11-17T10:16:42.745240+00:00",
    "updated": "2024-11-17T10:16:42.777276+00:00"
  }, {
    "id": "https://neodb.social/p/3AyYu974qo6OU09AAsPweQ",
    "type": "Rating",
    "best": 10,
    "value": 7,
    "withRegardTo": "https://neodb.social/movie/7hfF7d0aFMaqHpFjUpq4zR",
    "worst": 1,
    "attributedTo": "https://neodb.social/@april_long_face@neodb.social/",
    "href": "https://neodb.social/p/3AyYu974qo6OU09AAsPweQ",
    "published": "2024-11-17T10:16:42.784220+00:00",
    "updated": "2024-11-17T10:16:42.786458+00:00"
  }],
  "attributedTo": "https://neodb.social/@april_long_face@neodb.social/",
  "content": "<p>\u770b\u8fc7 <a href=\"https://neodb.social/~neodb~/movie/7hfF7d0aFMaqHpFjUpq4zR\" rel=\"nofollow\">\u963f\u8bfa\u62c9</a> \ud83c\udf15\ud83c\udf15\ud83c\udf15\ud83c\udf17\ud83c\udf11  <br>Broadway cin\u00e9math\u00e8que, at least I laughed hard.</p><p><a href=\"https://neodb.social/tags/\u6211\u770b\u6211\u542c\u6211\u8bfb/\" class=\"mention hashtag\" rel=\"tag\">#\u6211\u770b\u6211\u542c\u6211\u8bfb</a></p>",
  "published": "2024-11-17T10:16:42.745Z",
  "sensitive": false,
  "tag": [{
    "type": "Hashtag",
    "href": "https://neodb.social/tags/\u6211\u770b\u6211\u542c\u6211\u8bfb/",
    "name": "#\u6211\u770b\u6211\u542c\u6211\u8bfb"
  }, {
    "type": "Movie",
    "href": "https://neodb.social/movie/7hfF7d0aFMaqHpFjUpq4zR",
    "image": "https://neodb.social/m/item/doubanmovie/2024/09/13/a30bf2f3-4f79-43ef-b22f-58ebc3fd8aae.jpg",
    "name": "Anora"
  }],
  "to": ["https://www.w3.org/ns/activitystreams#Public"],
  "updated": "2024-11-17T10:16:42.750Z",
  "url": "https://neodb.social/@april_long_face/posts/380919151408919488/"
}
```

## Collections and shelves

NeoDB has two kinds of item list:

- **Collection** — a user-curated list.
- **Shelf** — a per-status list: Wishlist, Progress, Complete or Dropped.

Both federate with the same wire shape, `type: "Shelf"`. The type is deliberately
not `Collection`, to avoid colliding with the ActivityStreams `Collection` type:
an AP-aware peer must not mistake a NeoDB list for a generic AS collection.

### Announcement and discovery

When a Collection is created or updated, NeoDB publishes a `Note` post whose
`relatedWith[0]` carries the lightweight `Shelf` envelope described below. Shelves
are not announced this way — the per-mark `Status` posts already cover that
activity — so they are discovered by following a user, fetching a shelf URL
directly, or pasting its link.

### Lightweight envelope

The envelope never inlines the member list; it exposes `totalItems` and
`first` / `last` links to a paginated items endpoint:

```json
{
  "id":           "https://server/collection/<uuid>",
  "type":         "Shelf",
  "name":         "<title or shelf label>",
  "content":      "<description in markdown, Collection only>",
  "mediaType":    "text/markdown",
  "attributedTo": "<actor uri>",
  "published":    "...",
  "updated":      "...",
  "totalItems":   <int>,
  "first":        "https://server/.../items?page=1",
  "last":         "https://server/.../items?page=K",

  "shelfType":    "wishlist|progress|complete|dropped",  // Shelf only
  "query":        "<search query>"                       // dynamic Collection only
}
```

`shelfType` distinguishes the two kinds: present means Shelf, absent means
Collection.

The envelope `id` is the human-facing URL and is not guaranteed to dereference as
ActivityPub. Only the items endpoint is guaranteed to serve
`application/activity+json`, so follow `first` / `next` there to read members.

### Items endpoint

Each list exposes `<id>/items` as a standard `OrderedCollection`:

- With no `?page` parameter it returns the collection envelope (`id`, `type`,
  `totalItems`, `first`, `last`).
- With `?page=N` it returns one `OrderedCollectionPage` (`id`, `partOf`,
  `orderedItems`, and `next` / `prev` where applicable).

```json
// <id>/items
{
  "id":         "https://server/collection/<uuid>/items",
  "type":       "OrderedCollection",
  "totalItems": <int>,
  "first":      "https://server/collection/<uuid>/items?page=1",
  "last":       "https://server/collection/<uuid>/items?page=K"
}

// <id>/items?page=2
{
  "id":           "https://server/collection/<uuid>/items?page=2",
  "type":         "OrderedCollectionPage",
  "partOf":       "https://server/collection/<uuid>/items",
  "next":         "https://server/collection/<uuid>/items?page=3",
  "prev":         "https://server/collection/<uuid>/items?page=1",
  "orderedItems": [ /* ShelfItem entries */ ]
}
```

Pages hold up to 100 entries; the total length is unbounded, so walk `next` until
it is absent.

### ShelfItem entries

Each `orderedItems` entry is a `ShelfItem`:

```json
{
  "type":         "ShelfItem",
  "withRegardTo": "https://server/book/<uuid>",  // catalog item, always present
  "post":         "https://server/@alice/123",   // Shelf only: the mark's Status post
  "commentText":  "..."                           // Collection only: per-item note
}
```

`withRegardTo` links to the catalog item; dereferencing it returns an AP catalog
object (`Edition`, `Movie`, `TVShow`, `Album`, ...). For shelves, `post` links to
the mark's `Status` post, letting a peer fetch the associated mark, rating,
comment and review in a single request without following the user first.

### Fetching

NeoDB signs requests to remote items endpoints as the instance actor.

- Algorithm `rsa-sha256`.
- Outbound requests sign `(request-target) host date`. Inbound signatures must
  cover each of these three components exactly once, in the order the sender declares.
- `Date` required, within a 300-second skew window.
- GET only — no request body or digest.

Public lists are served to any caller, including unsigned requests.
Followers-only and private lists require a signature from an actor entitled to
see them.

### Interoperability notes

- **Follow the origin.** Dereference a list at its original `id` on the origin
  instance. NeoDB holds only possibly-stale mirrors of remote lists and does not
  re-serve them as ActivityPub.
- **Public lists only, for now.** Cross-instance member sync is reliable only for
  public lists; followers-only members do not yet round-trip between instances.
  The announcement Note still reaches followers, so the list is mirrored even
  when its members lag.
- **Not yet federated.** Tag lists and collaborative collections are local-only.
  The `post` link on `ShelfItem` entries is emitted but not yet consumed
  automatically on ingest.

## Events

The post of an event that a member organizes is an ActivityStreams `Event`, as
FEP-8a8e describes:

- `startTime` and `endTime` have the offset of the event zone, which is in
  `timezone` as an IANA name. An event with no end has the last second of its
  start day as `endTime`, with `displayEndTime` false. An all-day event has
  `isAllDayEvent` true and the last second of its last day as `endTime`.
- The status is in `eventStatus` (`EventScheduled`, `EventTentative` or
  `EventCancelled`) and, for Mobilizon, in `ical:status` (`CONFIRMED`,
  `TENTATIVE` or `CANCELLED`). Cancelling sends an `Update`.
- `location` is a `Place` with a `name`. For a place of the catalog, `id` and
  `url` are its NeoDB page, and the place has the coordinates, a Schema.org
  `PostalAddress` and its OpenStreetMap URL in `alsoKnownAs`. An event that is
  only online has a `VirtualLocation` in a list. The online link is also a
  `Link` attachment named `Website`, which Mobilizon and Gancio read.
- `joinMode` is `free`: the event takes answers (see below). An organizer who
  turns answers off sends `external` with the event page in
  `externalParticipationUrl`. These two terms and `isOnline` have the IRIs of
  the Mobilizon context.
- `tag` has `Hashtag` entries, and a `Mention` of each person the organizer
  invites, who is also in `cc`. The catalog item that the event is about is
  in [`relatedItem`](../ns.md#relatedItem).

An invitation is such a mention: the event goes to each invited person, who
can then answer it even when it is followers-only and they do not follow the
organizer. The invited people are named in the event as it is sent, in `cc`
and in its `Mention` tags, also when it is followers-only: everyone who gets
the event can see who is invited, and Mastodon clients show them in the
`mentions` of the status. The tags of an event are `Mention` and `Hashtag`
only, which is what Gancio accepts. A private event mentions no one, so its
invited people are kept but not sent the event. NeoDB keeps at most 50 invited
people for an event, and drops the people that the organizer blocks or who
block the organizer.

When an edit removes an invited person, a member here loses a followers-only
event unless they follow the organizer. A person on another server who was
invited keeps the copy that server received; later changes are not sent to
them. No `Delete` is sent: Mastodon keeps a tombstone of a deleted status and
refuses it again after that, so a new invitation, or a new follower on that
server, could not get the event.

The actor of a member has an `upcomingEvents` collection (FEP-8a8e): an
`OrderedCollection` of the public events of the member that are not over,
the soonest first, at most 50, each as the `Event` object of its post. It is
empty for a member who keeps out of search engines, or whose account is
limited.

NeoDB keeps an event from another server as a post. When the `id` or `url` of
its `location` is a place page of NeoDB or an OpenStreetMap URL, it also lists
the event on the page of that place. The place ids of Mobilizon and Gancio are
their own pages, so their events do not show on a place page.

### Answers to events

A member answers an event going, maybe or not going. NeoDB keeps the answer as
an interaction on the post of the event, one per person, which a new answer
replaces. Peers answer in one of two ways:

- With `Join` and `Leave`, as Mobilizon and Bonfire do. `Join` means going,
  and `Leave` or an `Undo` of the `Join` takes it back.
- With `Accept` (going), `TentativeAccept` (maybe) and `Reject` (not going)
  of the event, as Friendica and Hubzilla do, and `Undo` of the answer to take
  it back. `TentativeReject` also means not going.

NeoDB takes both for a local event. The object can be the event id, an object
with the id, the event, or an `Invite` to it. An `Accept` or `Reject` whose
object is a `Follow` stays an answer to the follow. NeoDB answers a `Join`
with an `Accept` that embeds the `Join`, to the joiner only. It drops an
answer from someone the organizer blocks, an answer to a followers-only event
from someone who does not follow the organizer, to a mentioned-only event from
someone not mentioned, and a new going or maybe to a cancelled or ended event.
An `Undo` takes back only the answer that stands, and an answer older (by
`published`) than the one kept changes nothing. A new `Join` with another id
is accepted again.

Hubzilla and Friendica publish an event as an `Invite` of the `Event`. NeoDB
takes an `Invite` from the event's own author as a `Create` of the event, and
refuses any other `Invite` for now.

To an event from another server, a member here answers as the event asks:

- `joinMode` `free`, `restricted` or `invite`: going sends `Join`, and
  taking it back or changing to maybe or not going sends `Leave`. Maybe and not
  going stay on this site. For `restricted` and `invite` the member waits
  until the organizer sends `Accept` or `Reject` of the `Join`: the author of
  the event, or an actor it names as `organizer`. A Mobilizon group event is
  approved by a moderator of the group, whom the event does not name, so
  NeoDB does not take that answer yet.
- No `joinMode`: `Accept`, `TentativeAccept` or `Reject` of the event; a
  change or taking it back first sends `Undo` of the answer before.
- `joinMode` `external`, `none` or another value: nothing is sent, and the
  card links to `externalParticipationUrl`.

Each answer goes to the organizer only, never to followers. Members who answer
going or maybe to a public or unlisted event get its updates and its deletion.

The data export of a member holds their answers. An import gives a going or
maybe again only to an event of this site that is not over and that the
member sees, so it sends nothing to other servers; it gives no not going.

Members here who answered going or maybe are told when an event is cancelled
or no longer cancelled, or when its time, place or online link changes, by
an `Update` from a peer or by an edit here; a change of the text only tells
no one. They are also reminded within a day before an event starts. These
notifications stay in NeoDB: the Mastodon API does not list them.

A change of the visibility of a local event replaces its post. Answers of
members here who still see the event move to the new post, with nothing sent;
the others are dropped. Answers of peers stay with the old post: its `Delete`
reaches them, and they would have to answer the new post again.

## Location of a note

A `Note` from another server that is not a NeoDB piece can have a
`location`, as Pixelfed sends. NeoDB keeps the type, `id`, `url` and plain
text `name` of at most 3 locations, and nothing else of them. When the `id`
or `url` names a place of the catalog the same way as the location of an
event does, the post shows a link to that place; else it shows the name.
NeoDB never fetches a location and makes no place of it.

## BookWyrm reviews

BookWyrm sends a review to non-BookWyrm servers as an `Article`. NeoDB keeps
the post in the timeline and also maps it to a remote Review and Rating on
the reviewed book:

- `inReplyToBook` names the BookWyrm Edition. NeoDB imports it as a catalog
  source (`IdType.BookWyrm`, the canonical `https://<host>/book/<n>` URL as id
  value). The edition's ISBN, Open Library and Goodreads ids are lookup ids, so
  the review lands on an existing item that shares one; only a book with no
  match creates a new Edition from BookWyrm's metadata.
- `rating`, 0.5 to 5 stars in halves, becomes a Rating of stars × 2. Its
  remote id is the review id plus `#rating`.
- `name` is the translated `Review of "<book>" (<n> stars): <headline>`.
  The headline becomes the Review title; when it is missing BookWyrm renders
  `None`, and NeoDB then uses the name without `: None`.
- A review marked `sensitive` adds the Rating only, because a Review has no
  content warning. The text stays on the post.
- Edits and deletes take the same path as other remote pieces.

Comments, quotations and rating-only statuses arrive as `Note` and are not
mapped. Takahe hands every remote `Article` to NeoDB, which maps only those
with `relatedWith` or `inReplyToBook`.

A BookWyrm book URL is fetched only from a known BookWyrm server: a peer domain
whose nodeinfo names `bookwyrm`, or the server of the review's own author,
which covers an instance whose nodeinfo NeoDB has not fetched yet. Servers in
secure mode get a GET signed by the instance actor when an anonymous GET is
refused. `FediverseInstance` (the remote NeoDB fallback) refuses BookWyrm hosts
and payloads without `category`, so a BookWyrm URL never becomes a `fedi`
resource. Pasting a BookWyrm book URL into "add from URL" imports it the same
way.

BookWyrm serves editions and works under the same `/book/<n>` path, so one
site handles both and picks the model from the fetched `type`. A Work becomes
a catalog Work, with its Open Library work id as lookup id. An Edition names
its Work as parent, so importing an edition also imports and links the work.
Reviews attach to editions only.

Reviews received before this mapping existed are still stored as posts. To
link them, run:

```
neodb-manage journal bookwyrm-reviews        # report only
neodb-manage journal bookwyrm-reviews --fix  # link reviews
```

`--delay` sets the seconds between reviews (default 1), because some instances
refuse bursts. Before that, a one-off job queued by the `journal` migration
`0021_register_bookwyrm_peers` registers the BookWyrm servers listed on
[FediDB](https://fedidb.org) as peer domains with a placeholder nodeinfo;
takahe then fetches their real nodeinfo.

## Relay

NeoDB instances may share public ratings and reviews through a default relay,
currently `https://relay.neodb.net`, which propagates public activities and
catalog information between instances. Instance operators can turn this off in
admin settings.
