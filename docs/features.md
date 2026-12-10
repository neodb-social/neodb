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

### Import check-ins

Check-ins from Foursquare Swarm and from Anchor can be imported on the data page. Each visit becomes a check-in with its original time and text, at a place of the catalog:

  - the place that an import found for the same venue before, else
  - a place of the catalog near the venue whose name matches: within 75 m of the position of an Anchor venue, or, for Swarm, within 150 m of where your phone was, widened by the accuracy of the phone up to 300 m, else
  - a place that the Photon server of the site finds by the name of the venue near its position, within 150 m for Anchor and 300 m for Swarm, with a matching name; it is added to the catalog from OpenStreetMap, as when you pick a place in the "Where" field. Stations and stops can match too
  - names match when they are the same after case, accents, punctuation, spaces, a leading "the" and company suffixes such as "Inc" or "Ltd" are taken away. Words in brackets in another script are the name in another language: in "Tokyo Station (東京駅)", "Tokyo Station" and "東京駅" each match the other name too. Words in brackets in the same script tell which place, so "Starbucks (Shibuya)" does not match "Starbucks"
  - Swarm exports made up to December 2024 tell no position for a visit; such a visit is matched only by the place found for its venue before, or by its full name among the places you checked in at or marked, when only one has that name
  - a visit whose place is not found is not imported; when the import ends, the page lists these venues with their dates, and for Swarm a link to the venue on Foursquare, so you can add the places and import again
  - visits with no venue, photos, likes, comments, tips and lists are not imported

The position of a Swarm visit is where your phone was. It is used only while the import runs, to find the place, and is kept nowhere. To find a venue that is not in the catalog yet, the site sends its name and a position to the Photon server: for Swarm, where your phone was, rounded to 2 decimals (about 1 km), as for "Near me"; for Anchor, the position of the venue, rounded to 3 decimals (about 100 m). Photon gets no language, so names come back in their local script. The site then asks Nominatim for the OpenStreetMap place it found; nothing else of your check-ins goes out. All imports of check-ins on the site together send at most one such request each second; a venue that gets no turn within 2 minutes is not looked up. One import looks up at most 300 venues; import again to look up the rest. The place found for a venue is kept for 30 days for all imports, "none found" for 1 day, by the Swarm id of the venue, or the name and position of an Anchor venue, never by who imported it. Without a Photon server, only places already in the catalog are found.

Each imported check-in gets a post with its original time, which mentions nobody, whatever its text has, and is not sent to your followers or to other servers when it is imported. A later edit or delete of it is sent like any other, within the visibility of the check-in. Imported visits write no ATProto records: the mark of a place visited first writes none either, and sends no webhook. A place that an import adds to the catalog names no member as its editor. The visibility is "Mentioned only" unless you choose another one; a visit that Swarm marks as private or for close friends, or with a visibility it does not know, stays "Mentioned only", and one for friends is "Followers only" at most. The first check-in at a place puts the place on your list of places you have been to, as a check-in on the site does. One import of check-ins runs at a time for you. You can import again: visits imported before are skipped, also when you edited them, but a check-in that you deleted is imported again. The uploaded file is deleted when the import ends.

  - **Foursquare Swarm**: on foursquare.com, open your settings and ask for a download of your data. Upload the `.zip` file you get, or, if it is larger than 100 MB, a `.zip` of only its `checkins1.json`, `checkins2.json`, ... files, or one of these files.
  - **Anchor**: Anchor has closed; this reads the check-ins that remain in your ATProto repository. Link your ATProto (Bluesky) account on the account page first. The import reads the `app.dropanchor.checkin` records in the repository of that account, and of no other account.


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
    - Foursquare Swarm check-ins (ZIP export) and Anchor check-ins (from your linked ATProto account), see [Import check-ins](#import-check-ins)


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
