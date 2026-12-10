Wikidata
========

`catalog.sites.wikidata.WikiData` imports catalog items from [Wikidata](https://www.wikidata.org/).
It fetches an entity from the Wikibase REST v1 API, decides which NeoDB model the entity is,
extracts metadata for that model, and collects external identifiers for deduplication.
This page explains how the type decision works and how to change it.

Type classification
-------------------

Wikidata does not have a fixed type system. An entity declares its types with
`instance of` (P31) statements, and each type class declares parents with
`subclass of` (P279) statements. NeoDB maps a small set of well-known class QIDs
to its own models in `WikiData.TYPE_TO_MODEL_MAP`.

The classification runs in four steps:

1. Match the entity's direct P31 values against the map. A priority type
   (see below) wins over statement order; otherwise the first mapped value wins.
2. If no direct value matches, a direct P31 value that is a place class (see
   Places below) makes the entity a Place.
3. If there is no place class, a direct P31 value that is an exhibition class
   (see Exhibitions below) makes the entity an Exhibition.
4. Otherwise walk up the subclass graph level by level,
   starting from the entity's direct P279 values and the parents of its P31
   classes. At each level, match all classes on that level against the map.
   The walk stops at the first level with a match, so the nearest mapped
   ancestor always wins. The walk gives up after three levels.

```mermaid
flowchart TD
    A[entity] --> B{direct P31 in map?}
    B -- yes --> M[model]
    B -- no --> P{direct P31 a place class?}
    P -- yes --> PL[Place]
    P -- no --> X{direct P31 an exhibition class?}
    X -- yes --> EX[Exhibition]
    X -- no --> C[level 1: direct P279 + parents of P31 classes]
    C --> D{any class in map?}
    D -- yes --> M
    D -- no --> E[next level: parents of previous level]
    E --> D
    D -- "no match after 3 levels" --> F[ParseError: unsupported type]
```

Notes on the walk:

- Each class lookup is one API call. Results go into a process-level cache,
  so repeated imports do not fetch the same class twice.
- A failed class lookup (deleted QID, rate limit, network error) skips that
  class. It never aborts the import.
- Deprecated-rank P31 statements are ignored, like all deprecated statements
  (see Statement ranks below).

Type-to-model map
-----------------

All QIDs and labels below are verified against the live Wikidata API.
The NeoDB category follows from the model.

| Wikidata class | Label | NeoDB model | Category |
|---|---|---|---|
| Q5 | human | People | people |
| Q4830453 | business | People | people |
| Q2085381 | publishing house | People | people |
| Q18127 | record label | People | people |
| Q1762059 | film production company | People | people |
| Q375336 | film studio | People | people |
| Q1107679 | animation studio | People | people |
| Q742421 | theatre company | People | people |
| Q210167 | video game developer | People | people |
| Q1137109 | video game publisher | People | people |
| Q11424 | film | Movie | movie |
| Q20650540 | anime film | Movie | movie |
| Q202866 | animated film | Movie | movie |
| Q226730 | silent film | Movie | movie |
| Q506240 | television film | Movie | movie |
| Q24862 | short film | Movie | movie |
| Q18011172 | film project | Movie | movie |
| Q220898 | original video animation | Movie | movie |
| Q1261214 | television special | Movie | movie |
| Q5398426 | television series | TVShow | tv |
| Q15416 | television program | TVShow | tv |
| Q1259759 | miniseries | TVShow | tv |
| Q63952888 | anime television series | TVShow | tv |
| Q11086742 | anime television program | TVShow | tv |
| Q581714 | animated series | TVShow | tv |
| Q117467246 | animated television series | TVShow | tv |
| Q113687694 | original video animation series | TVShow | tv |
| Q113671041 | original net animation series | TVShow | tv |
| Q3464665 | television series season | TVSeason | tv |
| Q21191270 | television series episode | TVEpisode | tv |
| Q11410 | game | Game | game |
| Q7889 | video game | Game | game |
| Q865493 | video game mod | Game | game |
| Q209163 | expansion add-on | Game | game |
| Q107466928 | expansion pack | Game | game |
| Q1066707 | downloadable content | Game | game |
| Q131436 | board game | Game | game |
| Q3244175 | tabletop game | Game | game |
| Q1196126 | video game console emulator | Game | game |
| Q482994 | album | Album | music |
| Q134556 | single | Album | music |
| Q169930 | extended play | Album | music |
| Q10590726 | video album | Album | music |
| Q108346082 | release group | Album | music |
| Q2031291 | musical release | Album | music |
| Q24634210 | podcast show | Podcast | podcast |
| Q61855877 | podcast episode | PodcastEpisode | podcast |
| Q25379 | play | Performance | performance |
| Q2743 | musical play | Performance | performance |
| Q1344 | opera | Performance | performance |
| Q43099500 | performing arts production | Performance | performance |
| Q116476516 | dramatic work | Performance | performance |
| Q7725634 | literary work | Work | book |
| Q8261 | novel | Work | book |
| Q571 | book | Work | book |
| Q47461344 | written work | Work | book |
| Q21198342 | manga series | Work | book |
| Q196600 | media franchise | Work | book |
| Q17537576 | creative work | Work | book |
| Q3331189 | version, edition or translation | Edition | book |

Q108346082 (release group) and Q2031291 (musical release) are umbrella
classes: their subclasses (mini album, single album, demo, album release, and
the other release-level classes) classify as Album through the subclass walk.
Album subtypes such as live album or compilation album subclass Q482994 and
are covered the same way. In practice most albums carry plain Q482994 as P31,
whatever their subtype.

Priority types
--------------

`WikiData.PRIORITY_TYPES` lists classes that win over all other mapped classes
when an entity has several types. Q1261214 (television special) is one: an
entity that is both a television episode and a television special becomes a
Movie, not a TVEpisode.

Places
------

`WikiData.PLACE_CLASSES` maps place classes to a place kind and type. It is
kept apart from the type-to-model map, and a place class counts only as a
direct P31 value:

- The subclass walk never makes an entity a Place. Digital library is a
  subclass of library, so Project Gutenberg (Q22673) and the Internet Archive
  (Q461) would otherwise become places.
- A direct P31 value mapped to any other model wins, whatever the statement
  order. The Metropolitan Museum of Art (Q160236) is an art museum and a
  publishing house, so it stays People.
- The kind and type come from the same direct class that made the entity a
  Place. When an entity has several, the first in table order wins, so an
  entity typed both as a city and as a museum is a city.
- The place check runs before the subclass walk, so an entity typed both as
  an opera house and as an opera company is a Place, whatever the walk would
  make of the company class.

| Wikidata class | Label | Kind | Type |
|---|---|---|---|
| Q6256 | country | country | |
| Q3624078 | sovereign state | country | |
| Q515 | city | city | |
| Q1549591 | big city | city | |
| Q200250 | metropolis | city | |
| Q33506 | museum | venue | museum |
| Q207694 | art museum | venue | museum |
| Q17431399 | national museum | venue | museum |
| Q41253 | movie theater | venue | cinema |
| Q24354 | theatre building | venue | theater |
| Q153562 | opera house | venue | theater |
| Q1060829 | concert hall | venue | music venue |
| Q7075 | library | venue | library |
| Q22806 | national library | venue | library |
| Q1365056 | book shop | venue | bookstore |
| Q1378975 | convention center | venue | convention center |

Q200764 (book vendor) is left out: Wikidata describes it as a company that
sells books, so it does not tell a shop from a bookselling business; most
famous bookshops carry only that class. Big city, metropolis, national museum,
opera house, national library and convention center are listed because well
known places carry them in place of the generic class: Tokyo is a big city and
Paris a metropolis, with no direct city statement at their best rank. A city
typed only through another subclass of city, such as global city, is still not
imported as a Place.

Coordinates come from P625, only when the globe is Earth (Q2). The
OpenStreetMap id comes from P402 (relation), P10689 (way) or P11693 (node), in
that order, as `relation/7444` and the like.

Exhibitions
-----------

`WikiData.EXHIBITION_CLASSES` maps exhibition classes to an exhibition kind. A
class in it counts only as a direct P31 value, after the place classes, by the
same rules as for places.

| Wikidata class | Label | Kind |
|---|---|---|
| Q464980 | exhibition | exhibition |
| Q667276 | art exhibition | exhibition |
| Q29023906 | temporary exhibition | exhibition |
| Q27787439 | film festival edition | festival |
| Q107474077 | book fair edition | fair |
| Q135656546 | fan convention edition | convention |

Q220505 (film festival), Q998672 (book fair) and Q1129398 (fan convention) are
left out. Their instances are mostly the yearly series, such as the Torino Film
Festival (Q1441481), the Frankfurt Book Fair (Q57293) and San Diego Comic-Con
(Q279385), and NeoDB has no model for a series. One edition of such a series
uses the edition class instead. An edition typed with the generic Q27968055
(recurring event edition), as San Diego Comic-Con 2013 is, is not imported.
Art exhibition also holds a few series: the Armory Show art fair (Q1709961)
is typed as art exhibition and art fair, so it comes in as an exhibition with
no dates.

An entity with a direct P31 value of Q47114558 (art catalog) or Q2352616
(catalog) is never made an Exhibition by its exhibition class
(`WikiData.NOT_EXHIBITION_CLASSES`). The catalog of a show is often typed as
the show too, as Q121414217 is both an art catalog and a temporary exhibition;
such an entity goes on to the subclass walk, which makes it a Work.

The opening date comes from P580 (start time) and the closing date from P582
(end time), cut to the precision Wikidata gives, and stored only when the day
is known. When both are absent, a P585 (point in time) known to the day is
used for both dates, as for an event of one day. Many editions carry only P585
with the year, so they get no dates. A date known only to the year or month
never replaces a stored day on a refresh. P276 (location) links the venue
only when a place on this site already holds that Wikidata id, as its own
resource or as a lookup id of its OpenStreetMap resource. The place is never
fetched with the exhibition, and an unknown place leaves the location empty,
as Wikidata gives only its id.

Ambiguous ancestor classes
--------------------------

`WikiData.AMBIGUOUS_ANCESTOR_TYPES` lists classes that are too generic to
identify a category from the subclass graph. There is one entry: Q17537576
(creative work). Almost every creative type on Wikidata is a descendant of it,
so matching it during the walk would turn any unmapped type into a book. The
walk therefore never matches it. A direct `instance of` creative work statement
still maps to Work, because the editor of that entity chose the class
deliberately.

An entity whose types resolve only to ambiguous or unmapped classes raises
`ParseError` with the unsupported type list. This is intentional: a clear
failure is better than an item in the wrong category.

Statement ranks
---------------

Wikidata statements carry a rank. `_normalize_entity` applies the standard
best-rank rule to every property before extraction: deprecated statements are
dropped, and when a property has preferred statements, only those are kept.
Statements without a value (`novalue`, `somevalue`) are also dropped. This
applies to classification (P31) and to all metadata and external identifiers.

How to add a new type mapping
-----------------------------

1. Find the class QID. Verify its English label against the live Wikidata API;
   do not trust memory or third-party lists. Check that real entities use it as
   a P31 value, for example with the query `haswbstatement:P31=Q...` in the
   Wikidata search box.
2. Add a constant to `WikidataTypes` with the verified label as comment.
3. Add the constant to `TYPE_TO_MODEL_MAP`. Prefer mapping the specific class
   over relying on the subclass walk; direct matches are faster and stable
   against edits to the Wikidata class graph.
4. If the model is new to this site, add an extractor method and register it
   in the dispatch table in `scrape()`.
5. Add a case to `test_basic_entity_type_detection` in
   `neodb/tests/catalog/test_wikidata.py`.

The verification step matters. Three organization QIDs in this map once pointed
at a moth species, a scorpion species, and a deleted entity, and nobody noticed
until the labels were checked against the live API.

Known limits
------------

- Q1107 (anime) has a constant but no mapping; it is too broad to pick a
  model.
- Compositions are not releases. Q7366 (song) and the musical-work classes
  stay unmapped because NeoDB has no Song model. An entity typed as both
  single and song classifies as Album through the single class.
- Q10590726 (video album) is also a subclass of film on Wikidata. A few dozen
  entities carry both P31 values; for those, the first mapped statement in
  payload order decides between Album and Movie.
- Radio series (Q14623351) and radio program (Q1555508) are deliberately
  unmapped. NeoDB has no radio category, and mapping them elsewhere would be a
  product decision. Importing one fails with the unsupported-type error.
- A merged (redirected) QID is imported under the requested QID; the canonical
  QID is only logged. Deduplication of both sides is a known follow-up.
