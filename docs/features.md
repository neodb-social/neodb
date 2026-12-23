# Features

You can think of NeoDB as a mix of Mastodon, Goodreads, Letterboxd, RateYourMusic, Podchaser, and more.

## Public catalog

  - a shared catalog of books, movies, TV shows, music albums, games, podcasts, and performances
  - search or create catalog items in each category
  - create an item in one click from links to third-party sites:
    - Goodreads
    - IMDB
    - The Movie Database
    - Douban
    - Google Books
    - Discogs
    - Spotify
    - Apple Music
    - Bandcamp
    - Steam
    - IGDB
    - Bangumi
    - Board Game Geek
    - any RSS link to a podcast
    - ...[full list](sites.md)


## Personal collections

  - mark an item as wishlist, in progress, complete, or dropped
  - rate and write reviews for an item
  - write notes for an item with progress (e.g. reading notes at page 42)
  - create tags for an item, either privately or publicly
  - create and share lists of items
  - track progress on a list (e.g. personal reading challenges)
  - import and export your full data archive
  - import lists or archives from third-party sites (see [supported sites](sites.md) for details):
    - Goodreads reading list (CSV export)
    - StoryGraph reading list (CSV export)
    - Hardcover reading list (CSV export)
    - Letterboxd watch list (ZIP export)
    - RateYourMusic album collection (CSV export)
    - Podcast subscriptions (OPML)
    - Douban archive (via [Doubak](https://doubak.com/) or [Doufen](https://doufen.org/))


## Social

  - publish and reply to text and image posts
  - view a home feed with friends' activities
    - every activity can be set to private, followers-only, or public
    - supported items, such as podcasts and albums, are playable right in the feed
  - log in with other Fediverse identities and import your social graph
    - supported servers: Mastodon, Misskey, Pleroma, Firefish, GoToSocial, Pixelfed, Friendica, Takahē
  - log in with a Bluesky / ATProto identity and import your social graph
  - log in with threads.net (requires app verification by Meta)
  - share collections and reviews to the Fediverse, Bluesky, and Threads
  - ActivityPub support
    - NeoDB users can follow and interact with users on other ActivityPub services like Mastodon and Pleroma
    - NeoDB instances communicate with each other via an extended version of ActivityPub
    - NeoDB instances may share public ratings and reviews through a default relay
    - implementation is based on the [Takahē](https://jointakahe.org/) server
  - ATProto support
    - NeoDB is not a PDS, but publishes public reviews and ratings to your ATProto repository as structured records
    - a human-readable version is also cross-posted to Bluesky so other Atmosphere apps can discover it
    - records from Bookhive and Popfeed are [bridged to NeoDB](https://bridge.neodb.net), so you can see ratings and reviews from those apps


## API
  - Mastodon-compatible API
    - most Mastodon-compatible apps work with NeoDB
  - NeoDB API to manage reviews and collections

## Languages

  - English, Simplified Chinese, Traditional Chinese, Danish, German, Spanish, French, Italian, and Portuguese are partially or fully available
  - more languages are on the way, and your contributions are welcome on [Weblate](https://hosted.weblate.org/projects/neodb/neodb/)
