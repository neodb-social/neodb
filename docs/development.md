Development
===========

Overview
--------
NeoDB is a Django project (code in the `neodb` folder of this repo), and it runs side by side with a [modified version](https://github.com/neodb-social/neodb-takahe) of [Takahē](https://github.com/jointakahe/takahe) (a separate Django project, code in the `takahe` folder of this repo). They communicate with each other mainly through the database and task queue; [the diagram](troubleshooting.md#containers) demonstrates a typical architecture. Currently the two are loosely coupled, so you may take either one offline without immediate impact on the other, which makes it very easy to conduct maintenance and troubleshooting separately. In the future, they may get combined but it's not decided and will not be decided very soon.


Prerequisite
------------
- Python 3.13.x
- Docker Compose v2 or newer


Prepare the code
----------------
Check out the NeoDB source code:
```
git clone https://github.com/neodb-social/neodb.git
cd neodb
```

Install [uv](https://docs.astral.sh/uv/) package manager, packages and pre-commit hooks:
```
curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync
. .venv/bin/activate
prek install
```

[prek](https://prek.j178.dev/) runs the hooks in `.pre-commit-config.yaml`. To run all of them by hand: `prek run -a`.

To develop Takahē, install requirements(-dev) and pre-commit hooks for `takahe` project as well, preferably using a different virtual environment.

Note: the virtual environments and packages installed in this step are mostly for type checking; the actual virtual environments and packages for development runtime are from the NeoDB docker image, and they can be configured differently, more on this later in this document.


Start local instance for development
------------------------------------
Follow [install guide](install.md) to create `.env` in the root folder of NeoDB code, including at least the following configuration:
```
NEODB_SITE_DOMAIN=mydomain.dev
NEODB_SECRET_KEY=_random_string__50_characters_of_length__no_whitespaces_
NEODB_IMAGE=neodb/neodb:edge
NEODB_DEBUG=True
```

Download docker images and start pgsql/redis/typesense before initializing database schema:
```
docker compose --profile dev pull
docker compose up -d
```

Initialize database schema:
```
docker compose --profile dev run --rm dev-shell takahe-manage collectstatic --noinput
docker compose --profile dev run --rm dev-shell neodb-init
```

Start the cluster:
```
docker compose --profile dev up -d
```

Watch the logs:
```
docker compose --profile dev logs -f
```

Now the local development instance is ready to serve at `http://localhost:8000`, but to develop or test anything related to ActivityPub, reverse proxying it from externally reachable https://`NEODB_SITE_DOMAIN`/ is required; https is optional theoretically but in reality required for various compatibility reasons.

Note: `dev` profile is for development only, and quite different from `production`, so always use `--profile dev` instead of `--profile production`, more on those differences later in this document.


Common development tasks
------------------------
Shutdown the cluster:
```
docker compose --profile dev down
```

Restart background tasks (unlike web servers, background tasks don't auto reload after code change):
```
docker compose --profile dev restart dev-neodb-worker dev-takahe-stator
```

When updating code:
```
git pull
```


To save some typing, consider adding some aliases to `~/.profile`:
```
alias neodb-logs='docker compose --profile dev logs'
alias neodb-shell='docker compose --profile dev run --rm dev-shell'
alias neodb-manage='docker compose --profile dev run --rm dev-shell neodb-manage'
```

Always use `neodb-init`, not `python3 manage.py migrate`, to update db schema after updating code:
```
neodb-shell neodb-init
```

Run unit test:
```
neodb-shell /neodb-venv/bin/pytest
```

Update translations (run from the `neodb` directory):
```
cd neodb
django-admin makemessages --no-wrap --no-obsolete --keep-pot -l zh_Hans -l zh_Hant

# edit .po files, run the following to make sure edits are correct

django-admin makemessages --no-wrap --no-obsolete --keep-pot -l zh_Hans -l zh_Hant
django-admin compilemessages
```

`--no-wrap` keeps each `msgid` and `msgstr` on one line and `--no-obsolete`
drops removed strings. The Weblate component is configured to write the same
form: "Long lines wrapping" is set to "Only wrap lines at newlines", "Remove
obsolete strings" is on, and "Report msgid bugs to" is off, so that Weblate does
not rewrite the `Report-Msgid-Bugs-To` header that `makemessages` blanks. Keep
these two sides in sync. If one of them changes, every regenerated locale
conflicts with Weblate on formatting alone.

Weblate pushes its commits to the `weblate` branch of the fork configured as its
push URL. Merge that branch into `main` with a merge commit, never a squash or
rebase merge. Weblate rebases its local commits onto `main`, and it can only
skip them when `main` already contains them. If a conflict must be resolved by
hand, compare the two sides message by message with polib, keyed on
`(msgctxt, msgid)`, and make sure that no translation is lost. A text diff
hides obsolete `#~` entries, which makes translations that are still present
look lost.

Preview documentation:
```
uv run zensical serve
```

A full build runs `misc/docs/postbuild.py` after Zensical, which fills the server list and writes `ns.jsonld`; `serve` shows the server list placeholder instead:
```
uv run zensical build && uv run python misc/docs/postbuild.py
```

Development in Docker Compose
-----------------------------
The `dev` profile is different from `production`:

- code in `SRC` (default: .) will be mounted and used in the container instead of code in the image (neodb at `SRC/neodb`, takahe at `SRC/takahe`)
- NeoDB and Takahe use `runserver` with autoreload. The separate `dev-takahe-streaming` service uses Uvicorn with autoreload for WebSocket and server-sent events.
- /static/ and /s/ urls are not mapped to the pre-generated/collected static file path; `NEODB_DEBUG=True` is required to locate static files from source code
- one `rqworker` container will be started, instead of two
- use `dev-shell` and `dev-root` to invoke shells, instead of `shell` and `root`
- there's no automatic `migration` container, but it can be triggered manually via `docker compose run dev-shell neodb-init`

Note:

- A single Python virtual environment inside the docker image, `/neodb-venv`, is shared by both the neodb and takahe apps and used by default (its dependencies come from the unified `pyproject.toml`/`uv.lock` at the repo root). It can be changed to a different location with `NEODB_VENV` and `TAKAHE_VENV` if needed, usually in a case of development code using a package not in docker venv.
- Some packages inside python virtual environments are platform dependent, so mounting a venv built on a macOS host into the Linux container will likely not work.
- Python servers are launched as `app` user, who has no write access to anywhere except /tmp and media path, that's by design.
- Database/redis/typesense used in the container cluster are not accessible from host directly, which is by design. Querying them can be done by one of the following:
    - `neodb-manage dbshell`
    - `neodb-shell redis-cli -h redis`
    - or create `compose.override.yml` to uncomment `ports` section.
- To expose the neodb and takahe web server directly, in the folder for configuration, create `compose.override.yml` with the following content:

```
services:
  dev-neodb-web:
    ports:
      - "8001:8000"

  dev-takahe-web:
    ports:
      - "8002:8000"
```


Development with GitHub Codespaces
----------------------------------
At the time of writing, docker compose will work in GitHub Codespaces by adding this in `.env`:

```
NEODB_SITE_DOMAIN=${CODESPACE_NAME}-8000.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}
```


Applications
------------
Main Django apps for NeoDB:

 - `users` manages users in typical Django fashion
 - `mastodon` this leverages [Mastodon API](https://docs.joinmastodon.org/client/intro/), [Threads API](https://developers.facebook.com/docs/threads/) and [ATProto](https://atproto.com) for user login and data sync. See [ATProto](internals/atproto.md) for details of ATProto implementation
 - `catalog` manages different types of items user may collect, and scrapers to fetch from external resources, see [catalog.md](internals/catalog.md) for more details
 - `journal` manages user-created content (reviews/ratings) and lists (collection/shelf/tag/note), see [journal.md](internals/journal.md) for more details
 - `social` presents timeline and notifications for local users
 - `takahe` communicates with Takahē (a separate Django server, running side by side with this server, code in the `takahe` folder of this repo), see [internals/activitypub.md](internals/activitypub.md) for customization of ActivityPub protocol
 - `legacy` this is only used by instances upgraded from 0.4.x and earlier, to provide a link mapping from old URLs to new ones. If your journey starts with 0.5 and later, feel free to ignore it.


Miscellaneous notes
-------------------
If models in `neodb/takahe/models.py` are changed, instead of adding incremental migrations, just regenerate `neodb/takahe/migrations/0001_initial.py` instead, because these migrations will never be applied except for constructing a test database.

A `libsass` wheel is stored in the repo to speed up the docker image building process in GitHub Actions.
