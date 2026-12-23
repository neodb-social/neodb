Catalog
=======

Data Models
-----------
All types of catalog items inherit from `Item`, which is stored as a multi-table Django model.
One `Item` may have multiple `ExternalResource`s, each representing one page on an external site.
See the [catalog schema](schema.md) for the attributes sent through the API.

```mermaid
classDiagram
    class Item {
        <<abstract>>
    }
    Item <|-- Album
    class Album {
        +String barcode
        +String Douban_ID
        +String Spotify_ID
    }
    Item <|-- Game
    class Game {
        +String Steam_ID
    }
    Item <|-- Podcast
    class Podcast {
        +String feed_url
        +String Apple_ID
    }
    Item <|-- Performance
    Item <|-- Work
    class Work {
        +String Douban_Work_ID
        +String Goodreads_Work_ID
    }
    Item <|-- Edition
    Item <|-- Series

    Series *-- Work
    Work *-- Edition

    class Series {
        +String Goodreads_Series_ID
    }
    class Edition{
        +String ISBN
        +String Douban_ID
        +String Goodreads_ID
        +String GoogleBooks_ID
    }

    Item <|-- Movie
    Item <|-- TVShow
    Item <|-- TVSeason
    Item <|-- TVEpisode
    TVShow *-- TVSeason
    TVSeason *-- TVEpisode

    class TVShow{
        +String IMDB_ID
        +String TMDB_ID
    }
    class TVSeason{
        +String Douban_ID
        +String TMDB_ID
    }
    class TVEpisode{
        +String IMDB_ID
        +String TMDB_ID
    }
    class Movie{
        +String Douban_ID
        +String IMDB_ID
        +String TMDB_ID
    }

    Item <|-- Collection

    ExternalResource --* Item
    class ExternalResource {
        +enum site
        +url: string
    }
```

Add a new site
--------------

 - If an official API is available for the site, it should be the preferred way to get data.
 - add a new value to `IdType` and `SiteName` in `catalog/common/models.py`
 - add a new file in `catalog/sites/` containing a class that inherits from `AbstractSite`, with:
    * `SITE_NAME`
    * `ID_TYPE`
    * `URL_PATTERNS`
    * `WIKI_PROPERTY_ID` (not used now)
    * `DEFAULT_MODEL` (unless specified in the return value of `scrape()`)
    * a classmethod `id_to_url()`
    * a `scrape()` method that returns a `ResourceContent` object
        * `BasicDownloader` or `ProxiedDownloader` can be used to download website content or API data, e.g. `content = BasicDownloader(url).download().html()`
    * check out existing files in `catalog/sites/` for more examples
 - add an import in `catalog/sites/__init__.py`
 - add tests to `catalog/<folder>/tests.py` according to site type
    + adding `DOWNLOADER_SAVEDIR = '/tmp'` to `settings.py` will save all responses to `/tmp`
    + run `neodb-manage cat <url>` for debugging or saving response files to `/tmp` (see `catalog/management/commands/cat.py` for the implementation of `cat`)
    + move the captured response file to `test_data/`, except large or image files. Or, if necessary, replace it with a minimal version (e.g., a 1x1 pixel image or 1s audio clip)
    + add the `@use_local_response` decorator to test methods that should pick up these responses (if `BasicDownloader` or `ProxiedDownloader` is used)
 - run all the tests and make sure they pass
      - Command: `neodb-shell /neodb-venv/bin/pytest`.
    - See [this issue](https://github.com/neodb-social/neodb/issues/5) if `lxml.etree.ParserError` occurs on macOS.
 - add a site UI label style to `common/static/scss/_sitelabel.scss`
 - update documentation in [sites.md](../sites.md)
