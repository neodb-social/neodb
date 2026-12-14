from ..common.sites import SiteManager
from .anilist import AniListAnime, AniListManga
from .ao3 import ArchiveOfOurOwn
from .apple_music import AppleMusic
from .apple_podcast import ApplePodcast
from .bandcamp import Bandcamp
from .bangumi import Bangumi
from .bgg import BoardGameGeek
from .bibliotek_dk import BibliotekDK_Edition, BibliotekDK_Work
from .bnf import BnF
from .bookstw import BooksTW
from .bookwyrm import BookWyrm
from .discogs import DiscogsMaster, DiscogsRelease
from .douban_book import DoubanBook
from .douban_drama import DoubanDrama
from .douban_game import DoubanGame
from .douban_movie import DoubanMovie
from .douban_music import DoubanMusic
from .douban_personage import DoubanPersonage
from .fedi import FediverseInstance
from .goodreads import Goodreads
from .google_books import GoogleBooks
from .igdb import IGDB
from .imdb import IMDB
from .itch import Itch
from .jjwxc import JJWXC
from .mangaupdates import MangaUpdates
from .mobygames import MobyGames
from .musicbrainz import MusicBrainzRelease, MusicBrainzReleaseGroup
from .myanimelist import MyAnimeListAnime, MyAnimeListManga
from .openlibrary import OpenLibrary, OpenLibrary_Work
from .osm import OpenStreetMap
from .qidian import Qidian
from .rateyourmusic import RateYourMusic
from .readmoo import Readmoo
from .rss import RSS
from .spotify import Spotify
from .steam import Steam
from .storygraph import StoryGraph
from .tmdb import TMDB_Movie
from .tvdb import TVDB_Movie, TVDB_Series
from .wikidata import WikiData
from .worldcat import WorldCat
from .youtube_music import YouTubeMusic
from .ypshuo import Ypshuo

__all__ = [
    "SiteManager",
    "AniListAnime",
    "AniListManga",
    "ArchiveOfOurOwn",
    "AppleMusic",
    "ApplePodcast",
    "Bandcamp",
    "Bangumi",
    "BibliotekDK_Edition",
    "BibliotekDK_Work",
    "BnF",
    "BoardGameGeek",
    "BooksTW",
    "BookWyrm",
    "DiscogsMaster",
    "DiscogsRelease",
    "DoubanBook",
    "DoubanPersonage",
    "DoubanDrama",
    "DoubanGame",
    "DoubanMovie",
    "DoubanMusic",
    "FediverseInstance",
    "Goodreads",
    "GoogleBooks",
    "IGDB",
    "OpenLibrary",
    "OpenLibrary_Work",
    "OpenStreetMap",
    "IMDB",
    "Itch",
    "JJWXC",
    "MangaUpdates",
    "MyAnimeListAnime",
    "MyAnimeListManga",
    "Qidian",
    "RateYourMusic",
    "Readmoo",
    "RSS",
    "Spotify",
    "Steam",
    "StoryGraph",
    "TMDB_Movie",
    "TVDB_Movie",
    "TVDB_Series",
    "WikiData",
    "WorldCat",
    "Ypshuo",
    "MobyGames",
    "MusicBrainzReleaseGroup",
    "MusicBrainzRelease",
    "YouTubeMusic",
    # "ApplePodcast",
]
