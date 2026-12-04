[![codecov](https://img.shields.io/codecov/c/github/neodb-social/neodb?style=for-the-badge&color=56AA54&label=coverage)](https://codecov.io/gh/neodb-social/neodb)
[![Translation](https://img.shields.io/weblate/progress/neodb?style=for-the-badge)](https://hosted.weblate.org/projects/neodb/neodb/)
[![GitHub Release](https://img.shields.io/github/v/release/neodb-social/neodb?style=for-the-badge&color=3791E0&logoColor=fff)](https://github.com/neodb-social/neodb/releases)
[![Docker Pulls](https://img.shields.io/docker/pulls/neodb/neodb?label=docker&color=3791E0&style=for-the-badge)](https://hub.docker.com/r/neodb/neodb)
[![GitHub License](https://img.shields.io/github/license/neodb-social/neodb?color=E69A48&style=for-the-badge)](https://github.com/neodb-social/neodb/blob/main/LICENSE)


# 🧩 NeoDB
_mark the things you love._

[NeoDB](https://neodb.net) (fka boofilsic) is an open source project and free service to help users manage, share and discover collections, reviews and ratings for cultural products (e.g. books, movies, music, podcasts, games and performances) in the Fediverse and Atmosphere.

[NeoDB.social](https://neodb.social) is a free instance hosted by NeoDB developers; more [servers](https://neodb.net/servers/) and [apps](https://neodb.net/apps/) are available.

Follow us on [Fediverse](https://mastodon.online/@neodb), [Atmosphere](https://bsky.app/profile/neodb.net) or join our [Discord community](https://discord.gg/QBHkrV8bxK) to share your ideas/questions/creations. Your support is essential to keep the services free and open source.

[![Mastodon](https://img.shields.io/mastodon/follow/106919732872456302?style=for-the-badge&logo=mastodon&logoColor=fff&label=%40neodb%40mastodon.social&color=6D75D2)](https://mastodon.social/@neodb)
[![Discord](https://img.shields.io/discord/1041738638364528710?label=Discord&logo=discord&logoColor=fff&color=6D75D2&style=for-the-badge)](https://discord.gg/QBHkrV8bxK)
[![Kofi](https://img.shields.io/badge/Ko--Fi-Donate-orange?label=Support%20NeoDB%20on%20Ko-fi&style=for-the-badge&color=ff5f5f&logo=ko-fi)](https://ko-fi.com/neodb)


## Features
- manage a shared catalog of books/movies/TV shows/music albums/games/podcasts/performances
  + search or create catalog items in each category
  + create an item in one click, with links to [many 3rd-party sites](docs/sites.md):
    * books: Goodreads, Google Books, Open Library, WorldCat, BnF, StoryGraph, Bibliotek.dk, BooksTW, Readmoo, Qidian, JinJiang, Ypshuo, Archive of Our Own
    * movies and TV: IMDB, The Movie Database, TheTVDB
    * anime and manga: AniList, MyAnimeList, MangaUpdates
    * music: Discogs, Spotify, Apple Music, Bandcamp, MusicBrainz, RateYourMusic, YouTube Music
    * games: Steam, IGDB, itch.io, MobyGames, Board Game Geek
    * podcasts: Apple Podcasts, any RSS link
    * multiple categories: Douban, Bangumi, WikiData
  + Search from some of the sites above
- logged in users can manage their collections:
  + mark an item as wishlist/in progress/complete/dropped
  + rate and write notes and reviews for an item
  + create tags for an item, either privately or publicly
  + create and share a collection of items
  + track progress of a list (e.g. personal reading challenges)
  + import and export full user data archive
  + import list or archives from some 3rd party sites:
    * Goodreads reading list
    * Letterboxd watch list
    * Douban archive (via [Doufen](https://doufen.org/))
    * StoryGraph reading list
    * Hardcover reading list
    * Steam Library
- social features:
  + view home feed with friends' activities
    * every activity can be set as viewable to self/follower-only/public
    * eligible items, e.g. podcasts and albums, are playable in feed
  + micro-blogging: post status/photos and interact with them
  + login with other Fediverse identity and import social graph
    * supported servers: Mastodon/Misskey/Pleroma/Firefish/GoToSocial/Pixelfed/Friendica/Takahē
  + login with Bluesky / ATProto identity and import social graph
  + login with threads.net (requires app verification by Meta)
  + share collections and reviews to Fediverse/Atmosphere/Threads
- ActivityPub support
  + NeoDB users can follow and interact with users on other ActivityPub services like Mastodon and Pleroma
  + NeoDB instances communicate with each other via an extended version of ActivityPub
  + NeoDB instances may share public rating and reviews with a default relay
  + implementation is based on [Takahē](https://jointakahe.org/) server
- ATProto support
  + NeoDB can store data records to PDS and publish posts to user feed
  + Records from Bookhive and Popfeed are [bridged to NeoDB](https://bridge.neodb.net)
- comprehensive API support
  + RESTful API with OpenAPI specification, see `/developer/` of your instance
  + Mastodon-compatible API is available; most Mastodon apps work out of the box
- other
  + i18n: da, de, en, es, fr, it, pt and zh are partially or fully available; contribution for more languages welcomed


## Participate an existing instance
See the list of [public servers](https://neodb.net/servers/) and [apps](https://neodb.net/apps/).


## Host your own instance
Please see [installation guide](https://neodb.net/install/).


## Contribution
- To build application with NeoDB API, documentation is available in [NeoDB API Developer Console](https://neodb.social/developer/)
- To help develop NeoDB, please see [development guide](https://neodb.net/development/) for some basics to start with
- To translate NeoDB to more languages, please join [our project on Weblate](https://hosted.weblate.org/projects/neodb/neodb/)
- To contribute to NeoDB documentation, please submit a PR to the [docs/](docs/) directory.
- Contributors may use any tools they prefer, but must review all code/text and be sufficiently confident that the contribution is of high enough quality before submitting a PR. Once you have done so, please confirm that in the PR description.


## License
NeoDB is licensed under [AGPL-3.0](LICENSE). Part of the code was originally from [Takahē](https://jointakahe.org/) which is MIT-licensed, and we've been working with its authors to contribute back relevant functionalities.
If you prefer an ActivityPub micro-blogging server without culture-review features, under a more permissive license, please check their [code](https://github.com/jointakahe/takahe) and [fork](https://github.com/avaraline/incarnator).


## Sponsor
If you like this project, please consider donating to [NeoDB.social on ko-fi](https://ko-fi.com/neodb), or [Takahē](https://www.patreon.com/takahe) and [NiceDB](https://patreon.com/tertius) without whom this project wouldn't be possible.
