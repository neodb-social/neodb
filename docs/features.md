# Features

NeoDB has various features, and you may imagine it as a mix of Mastodon, Goodreads, Letterboxd, RateYourMusic, Podchaser, and more.

## Public catalog

  - a shared catalog of books/movies/TV shows/music albums/games/podcasts/performances
  - search or create catalog items in each category
  - create an item in one click, with links to 3rd-party sites:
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


## Places

  - places from OpenStreetMap and Wikidata, from countries down to venues, with the exhibitions, shows and events held there
  - check in at a place, or tell where you saw an item when you mark or review it
  - a map on place, event and check-in pages; it loads only when you press "Show map", or on every page once you tick "Always show maps", which only your browser remembers
  - the places near a place on its page, and a nearby page for each place with the places, the exhibitions on now and the events to come around it; cities, districts, regions and countries are not listed as near
  - "Near me" on the nearby page and in the "Where" field asks your browser for your position only when you press it, and rounds it in the browser to 3 decimals (about 100 m). It goes to the site in the body of a POST request, never in the address of a page, so it is not in the access log of the web server or in the browser history, and the site does not store it. The map of the places near you loads only when you press "Show map", even with "Always show maps" ticked. In the "Where" field, the site sends the position, rounded to 2 decimals (about 1 km), to the Photon server it uses to find OpenStreetMap places
  - the API call for places near a point (`/api/place/nearby`) is a GET, so the point it is given is in the access log of the web server


## Personal collections

  - mark an item as wishlist/in progress/complete/dropped
  - rate and write reviews for an item
  - write notes for an item with progress (e.g. reading notes at page 42)
  - create tags for an item, either privately or publicly
  - create and share lists of items
  - track progress of a list (e.g. personal reading challenges)
  - import and export full user data archive
  - import list or archives from some 3rd party sites (see [supported sites](sites.md) for details):
    - Goodreads reading list (CSV export)
    - StoryGraph reading list (CSV export)
    - Hardcover reading list (CSV export)
    - Letterboxd watch list (ZIP export)
    - RateYourMusic album collection (CSV export)
    - Podcast subscriptions (OPML)
    - Douban archive (via [Doubak](https://doubak.com/) or [Doufen](https://doufen.org/))


## Social

  - publish and reply to posts in text and image
  - view home feed with friends' activities
    - every activity can be set as viewable to self/follower-only/public
    - eligible items, e.g. podcasts and albums, are playable in feed
  - log in with other Fediverse identities and import social graph
    - supported servers: Mastodon/Misskey/Pleroma/Firefish/GoToSocial/Pixelfed/Friendica/Takahē
  - log in with Bluesky / ATProto identity and import social graph
  - log in with threads.net (requires app verification by Meta)
  - share collections and reviews to Fediverse/Bluesky/Threads
  - ActivityPub support
    - NeoDB users can follow and interact with users on other ActivityPub services like Mastodon and Pleroma
    - NeoDB instances communicate with each other via an extended version of ActivityPub
    - NeoDB instances may share public ratings and reviews with a default relay
    - implementation is based on [Takahē](https://jointakahe.org/) server
  - ATProto support
    - NeoDB is not a PDS, but publishes public reviews and ratings to your ATProto repository as structured records
    - a human-readable version is also cross-posted to Bluesky, so other Atmosphere apps may discover it
    - Records from Bookhive and Popfeed are [bridged to NeoDB](https://bridge.neodb.net), so you can see ratings and reviews from those apps


## API
  - Mastodon-compatible API
    - most Mastodon-compatible apps work with NeoDB
  - NeoDB API to manage reviews and collections

## Languages

  - English
  - Simplified Chinese
  - Traditional Chinese
  - more to come and your contributions are welcome!
