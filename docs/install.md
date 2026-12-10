Install
=======

For small and medium NeoDB instances, it's recommended to deploy as a container cluster with Docker Compose. To run a large instance, please see [scaling up](configuration.md#scaling-parameters) for some tips.

## Install docker compose

Follow [official instructions](https://docs.docker.com/compose/install/) to install Docker Compose if you haven't already.

Please verify its version is 2.x or higher before the next step:

```
docker compose version
```

The rest of this doc assumes you can run docker commands without `sudo`, to verify that:

```
docker run --rm hello-world
```

Follow [official instructions](https://docs.docker.com/engine/install/linux-postinstall/) if it's not enabled, or use `sudo` to run commands in this doc.


## Prepare configuration files
 - create a folder for configuration, e.g. `~/mysite/config`
 - grab `compose.yml` and `neodb.env.example` from [latest release](https://github.com/neodb-social/neodb/releases)
 - rename `neodb.env.example` to `.env`


## Set up .env file and web root
Change essential options like `NEODB_SITE_DOMAIN` in `.env` before starting the cluster for the first time. Changing them later may have unintended consequences, please make sure they are correct before exposing the service externally.

- `NEODB_SITE_DOMAIN` - domain name of your site
- `NEODB_SECRET_KEY` - encryption key of session data
- `NEODB_DATA` is the path to store db/media/cache, it's `../data` by default, but can be any path that's writable
- `NEODB_DEBUG` - set to `False` for production deployment

Optionally:

- `NEODB_ADMIN_HANDLES` - auto-promote users to superuser on registration by matching handle, in `type:handle` format (e.g. `mastodon:user@mastodon.social,email:admin@example.com`). Supported types: `mastodon`, `email`, `bluesky`, `threads`.
- `robots.txt` and `logo.png` may be placed under `$NEODB_DATA/www-root/`.

Site name, preferred languages, and other customization options can be configured later through the Site Settings UI at `/manage/`.

See [neodb.env.example](https://raw.githubusercontent.com/neodb-social/neodb/main/neodb.env.example) and [configuration](configuration.md) for more options.


## Start container

In the folder with `compose.yml` and `.env`, run:
```
docker compose --profile production pull
docker compose --profile production up -d
```

Starting up for the first time might take a few minutes depending on download speed. Use the following commands for status and logs:
```
docker compose ps
docker compose --profile production logs -f
```

In a few seconds, the site should be up at 127.0.0.1:8000. You may check it with:
```
curl http://localhost:8000/nodeinfo/2.0/
```

JSON response will be returned if the server is up and running:
```
{"version": "2.0", "software": {"name": "neodb", "version": "0.8-dev"}, "protocols": ["activitypub", "neodb"], "services": {"outbound": [], "inbound": []}, "usage": {"users": {"total": 1}, "localPosts": 0}, "openRegistrations": true, "metadata": {}}
```


## Make the site available publicly

The next step is to expose `http://127.0.0.1:8000` to the external network as `https://yourdomain.tld` (NeoDB requires `https`). There are many ways to do it, you may use nginx or caddy as a reverse proxy server with an SSL cert configured, or configure a tunnel provider like cloudflared to do the same. Once done, you may check it with:

```
curl https://yourdomain.tld/nodeinfo/2.0/
```

You should see the same JSON response as above, and the site is now accessible to the public.


## Register an account and make it admin

Open `https://yourdomain.tld` in your browser and register an account. If `NEODB_ADMIN_HANDLES` is configured, the account will be auto-promoted to superuser on registration. Otherwise, assuming the username is `admin`, run the following command to make it a superuser:

```
docker compose --profile production run --rm shell neodb-manage user --super admin
```

Take a look at [Manage Accounts](accounts.md) for more information.

## Add sample catalog items (optional)

A new instance has an empty catalog. To fill it with a small set of well known books, albums, games, films and TV shows:

```
docker compose --profile production run --rm shell neodb-manage seed_catalog --wait
```

This fetches 90 items and takes several minutes. `--wait` holds until the queued jobs for related items, such as seasons and people, are done. Use `--type book,album,game,movie,tv` to load one category only, and `--force` to fetch everything again. The command is safe to run more than one time.

Each category needs the API key for its source in `.env`: `GOOGLE_API_KEY` for books, `IGDB_API_CLIENT_ID` and `IGDB_API_CLIENT_SECRET` for games, and `TMDB_API_V3_KEY` for films and TV shows. See [Configuration](configuration.md) for these keys. Albums come from MusicBrainz and need no key.

## Add well known places (optional)

A new instance has no places either. A member who searches the Places tab gets results from OpenStreetMap, and a place is added to the catalog when a member picks one. To have well known places in the catalog from the start, so that a first search for "Louvre" or "Tokyo" finds them, fetch them from Wikidata:

```
docker compose --profile production run --rm shell neodb-manage seed_places --wait
```

This fetches the `curated` tier, a fixed list of 63 world cities and cultural venues on all continents: museums, theatres and opera houses, concert halls, cinemas, libraries, a bookshop and convention centres. Add more with `--tier`, which you can give more than once:

| Tier | What it fetches | Count | Time |
|---|---|---|---|
| `curated` | the fixed list | 63 | about 2 minutes |
| `countries` | all sovereign states | about 200 | about 7 minutes |
| `cities` | cities with at least `--city-population` people (default 1000000), the largest first | at most `--limit` (default 300, at most 2000) | about 10 minutes for 300 |
| `venues` | museums, theatres, opera houses, concert halls, cinemas, libraries, bookshops and convention centres with coordinates and at least `--venue-sitelinks` Wikipedia and other Wikimedia pages (default 40), the most linked first | about 170 with the default 40, at most `--limit` (default 500, at most 5000) | about 6 minutes for 170, and about 11 minutes of queries, one for each of the 11 classes of venue |

The times assume about 30 places a minute: the command fetches each place and its picture one request a second. For example, `neodb-manage seed_places --tier countries --tier cities --tier venues --wait` fetches the other three tiers. The tiers run in the order countries, cities, curated, venues, whatever the order of the options. `--dry-run` lists what would be fetched and fetches nothing; the `countries`, `cities` and `venues` tiers still send their queries to the Wikidata Query Service to know the list.

At the end the command shows, for each tier, how many places it fetched, how many were in the catalog already, which failed, and which have no cover. A place in two tiers, such as Tokyo in `cities` and `curated`, is fetched once and counted in the later tier as "in an earlier tier".

The command is safe to run again. A place fetched from Wikidata before is skipped without a request, so a run that stopped part way continues where it ended. A place that came from OpenStreetMap and holds the Wikidata id only as a lookup id is fetched from Wikidata once and joined to it. A place whose picture could not be downloaded is fetched without a cover; a run again downloads the picture and does not fetch the place again. One failed place does not stop the run, but 10 in a row do, as Wikidata is then likely down or refusing. After 5 pictures in a row have failed, the run downloads no more pictures and says so; a run again adds the covers.

The command is polite to Wikidata, as its [User-Agent policy](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy), [robot policy](https://wikitech.wikimedia.org/wiki/Robot_policy) and [Query Service limits](https://www.mediawiki.org/wiki/Wikidata_Query_Service/User_Manual#Query_limits) ask:

- Every request names your instance in its User-Agent, `NeoDB/<version> (+<your site URL>)`, so Wikimedia knows whom to contact.
- It sends one query at a time to the Query Service, a minute after the previous one ended, and gives up on a query after 60 seconds. The `venues` tier asks one class of venue at a time, as one query of all of them runs out of time.
- If the Query Service refuses a query (HTTP 429, 403 or 503) and asks for a pause of at most two minutes, the command waits and asks once more. Otherwise it sends no more queries in that run and tells you to wait and run it again; the `curated` tier needs no query and still runs.
- It sends one request at a time to Wikidata and Wikimedia Commons, for a place or its picture, at most one a second, with none of the browser headers that the site sends when a member pastes a link. If Wikidata answers that there are too many requests, or Commons refuses a picture (HTTP 429, 403 or 503), the command waits a minute and halves its pace; if it is refused again, the command stops, and you can run it again later.
- It fetches only the place itself: an entity whose own classes are not place classes is reported as not a place, without the further requests that a pasted link makes to look up its classes.

Places are fetched as when a member pastes a Wikidata link, so each gets its names in the site languages, its picture, its coordinates and its website. A place that Wikidata links to OpenStreetMap also gets its address and opening hours from Nominatim, in the background, one lookup a second for the whole site. `--wait` holds until those lookups are done, for at most `--wait-timeout` seconds (default 1800). The `venues` tier with a high `--limit` makes thousands of these lookups; if you expect that, consider your own Nominatim (see `NEODB_NOMINATIM_URL` in [Configuration](configuration.md)).

A place from Wikidata and the same place from OpenStreetMap become one place in the catalog, whichever comes first.

The command also puts a place in the place it is in, its "within", when it can do so without another request. It takes the first of these that is in the catalog already as a place of a broader kind (country, region, city, district, venue, broadest first):

1. for a venue of the curated list, its city, when that city is in the list too (28 of the 47 venues);
2. the places that Wikidata says it is located in (P131);
3. its country on Wikidata (P17).

The command keeps the P131 and P17 values of each place it fetches, so a later run links a place that is in the catalog already without a request, as soon as the place it is in arrives. The order of the runs does not matter, as long as a later run lists the place again: a venue that went into its country because its city was not there yet moves into the city on the next run of its own tier, once the city is in that country. For example, after `--tier venues` puts the Prado in Spain, a run of `--tier cities` adds Madrid but does not move the Prado; the next run of `--tier venues` does. Apart from that, a "within" that is set already is never changed, so one an editor set stays. A place fetched before the command kept these values gets only its city from the curated list. Nothing is fetched to link a place. A place whose city is not in the catalog goes into its country, if that is in the catalog, or is left without one; an editor can set "within" on the place page.

All other places arrive on demand, when members search for them.

## What now?
Now your instance should be ready to serve. More tweaks are available, see [Configuration](configuration.md) for options.
