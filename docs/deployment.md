# Deployment Guide

A complete walkthrough for getting **Football Hub** running on your own
machine, from a fresh `git clone` to a working local site — using Docker
Compose, which is the recommended and tested way to run this project
locally. No prior familiarity with this codebase is assumed.

> Looking for terse day-to-day commands instead of a full walkthrough? See
> [docker.md](docker.md). For *why* the Docker setup is shaped the way it
> is, see [architecture/deployment-architecture.md](architecture/deployment-architecture.md).
> Deploying to a cloud provider instead of a single host you manage
> yourself? See [deployment/aws.md](deployment/aws.md) or
> [deployment/gcp.md](deployment/gcp.md).

## Contents

1. [Overview](#1-overview)
2. [Prerequisites](#2-prerequisites)
3. [Clone the Repository](#3-clone-the-repository)
4. [Environment Configuration](#4-environment-configuration)
5. [Create the Environment File](#5-create-the-environment-file)
6. [Build and Start the Application](#6-build-and-start-the-application)
7. [Verify Containers](#7-verify-containers)
8. [Database Initialisation](#8-database-initialisation)
9. [Create a Django Superuser](#9-create-a-django-superuser)
10. [Static Files](#10-static-files)
11. [Media Files](#11-media-files)
12. [Accessing the Application](#12-accessing-the-application)
13. [Django Admin](#13-django-admin)
14. [Real-Time Features](#14-real-time-features)
15. [Useful Docker Commands](#15-useful-docker-commands)
16. [Running Tests](#16-running-tests)
17. [Troubleshooting](#17-troubleshooting)
18. [Clean Reset](#18-clean-reset)
19. [Development Workflow](#19-development-workflow)
20. [Production Deployment](#20-production-deployment)
21. [Security Notes](#21-security-notes)
22. [Architecture Overview](#22-architecture-overview)
23. [Quick Start](#23-quick-start)

---

## 1. Overview

Football Hub is a Django 5.2 monolith: server-rendered templates
(Bootstrap 5 + a little HTMX), PostgreSQL as the only supported database,
and one real-time subsystem — a live chat/support-inbox feature built on
Django Channels (WebSockets), backed by Daphne as the ASGI server. It is
an editorial/blog platform (posts, categories, comments, user roles,
2FA), not a live sports-data product.

**Docker Compose is the recommended way to run this project locally.** It
starts every service the app needs — the app itself, its database, and
its WebSocket message broker — with no manual installation of Python,
PostgreSQL, or Redis on your machine, and no machine-specific setup.

Docker Compose starts these services locally (`docker-compose.yml` +
`docker-compose.override.yml`, merged automatically):

| Service | Image / build | Purpose |
|---|---|---|
| `migrate` | built from this repo's `Dockerfile` | Applies migrations and roles once, then exits |
| `web` | same image | Django app, served by `manage.py runserver` in dev (WebSocket-capable — see [§14](#14-real-time-features)) |
| `worker` | same image | Background jobs: article index, summaries, announcements |
| `postgres` | `pgvector/pgvector:pg16` | Primary database |
| `redis` | `redis:7-alpine` | Chat messages between processes, counters, job queue |

Another service, `nginx`, is added only in the hardened start — see
[§20](#20-production-deployment).

## 2. Prerequisites

You need:

- **Git** — to clone the repository.
- **Docker Desktop** (Windows/macOS) or **Docker Engine + the Compose
  plugin** (Linux) — runs every service; you do **not** need Python,
  PostgreSQL, or Redis installed on your host.

Nothing else is required to run the app via Docker. (A local Python 3.12
install is only useful if you want to run `pytest` or Django management
commands *outside* the container — see [§16](#16-running-tests) — but is
not needed for the Docker workflow itself.)

Verify your tools before continuing:

```bash
git --version
docker --version
docker compose version
```

`docker compose version` must succeed (this project uses Compose v2, the
`docker compose` subcommand — not the older standalone `docker-compose`
binary). If it fails, update Docker Desktop, or install the
[Compose plugin](https://docs.docker.com/compose/install/) on Linux.

## 3. Clone the Repository

```bash
git clone https://github.com/Babilalewis20004/football-hub-django.git
cd football-hub-django
```

## 4. Environment Configuration

The app reads all configuration from environment variables via
`python-decouple` (`config/settings.py`), loaded from a `.env` file in the
project root. `.env.example` is the template documenting every variable —
it is **not** used by the app directly.

`.env` is read two ways: Django reads it directly in a native run, and
Docker Compose reads it to fill in `${POSTGRES_DB}`-style placeholders and to
hand each service the settings listed for it in `docker-compose.yml`. No
container can read the file itself. `.env` is gitignored (see `.gitignore` /
`.dockerignore`) and is never baked into the Docker image — **never commit it**.

### Required (no default — the app refuses to start without these)

| Variable | Purpose | Safe local placeholder |
|---|---|---|
| `SECRET_KEY` | Django's cryptographic signing key | Any long random string for local dev — **must** be a strong, unique value in production |
| `DB_NAME` | PostgreSQL database name | `football_blog` |
| `DB_USER` | PostgreSQL user | `postgres` |
| `DB_PASSWORD` | PostgreSQL password | Any local-only value — must be a strong secret in production |
| `DB_HOST` | Database hostname | `localhost` (Docker Compose overrides this to `postgres` automatically — see the note below) |
| `DB_PORT` | Database port | `5432` |

### Also required when running via Docker Compose specifically

Compose ignores `DB_USER`/`DB_PASSWORD`. The containers connect as
dedicated, least-privilege database roles, and every password (database
and Redis) and authenticator key is a file in `./.secrets` created by
`python docker/init_local_secrets.py`. See
[docker.md, "Credentials"](docker.md#credentials).

| Variable | Purpose |
|---|---|
| `POSTGRES_DB` | Database the `postgres` container creates. Must match `DB_NAME` |
| `POSTGRES_USER` | Name of its bootstrap superuser, used only to initialise an empty volume. Its password is the `postgres_admin_password` secret |

### Optional (have safe defaults)

| Variable | Default | Purpose |
|---|---|---|
| `DEBUG` | `False` | Debug mode — `True` shows tracebacks and settings on error pages and prints account emails to the log. Only while debugging, only on this machine |
| `PRODUCTION` | on unless `DEBUG` is on | Expects HTTPS; an unsafe setting then stops the start. The local Compose files set `False`. Set `PRODUCTION=False` for a native run over plain HTTP |
| `ALLOWED_HOSTS` | `127.0.0.1,localhost` | Comma-separated allowed hostnames |
| `REDIS_URL` | `""` (empty → in-memory channel layer) | Live chat channel layer backend. Leave blank for Docker — Compose overrides it automatically to `redis://redis:6379/0` (see the networking note below) |
| `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE` | follow `PRODUCTION` | HTTPS redirect and HTTPS-only cookies |
| `SECURE_HSTS_SECONDS` | `300` with `PRODUCTION`, else `0` | HSTS header duration |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID` | `""` (unset → disabled) | Optional: announces published posts to a Telegram channel. See [../TELEGRAM.md](../TELEGRAM.md) |
| `EMAIL_BACKEND` | Discards mail (with `DEBUG=True`: prints it) | Password-reset email delivery |
| `DEFAULT_FROM_EMAIL` | `noreply@footballhub.local` | From-address for outgoing email |
| `LOGIN_MAX_FAILED_ATTEMPTS` | `5` | Login lockout threshold |
| `LOGIN_LOCKOUT_MINUTES` | `2` | Login lockout duration |
| `LOGIN_CAPTCHA_AFTER_ATTEMPTS` | `2` | Progressive CAPTCHA threshold |
| `SESSION_INACTIVITY_TIMEOUT` | `300` (5 min) | Session auto-logout window, seconds |
| `CSP_VIOLATION_REPORT_PATH` | `/csp-report/` | CSP report-collection endpoint |

### Container networking note

Inside Docker, `DB_HOST`/`DB_PORT`/`REDIS_URL` from `.env` are
**overridden automatically** by `docker-compose.yml` to `postgres`/`5432`
and `redis://redis:6379/0` — the internal Compose service hostnames. This
is why `.env` can keep `DB_HOST=localhost` and a blank `REDIS_URL`: those
values are only used if you run the app natively (outside Docker), and
Compose substitutes the correct container-network values for you. You do
not need to edit these for Docker use.

### Security warning

**Never commit real secrets to Git.** `.env` is already gitignored — keep
it that way. Generate a unique `SECRET_KEY` for every environment, local
included (`python -c "import secrets; print(secrets.token_urlsafe(50))"`):
the app refuses to start with an empty key or a published placeholder such
as `your-secret-key`, and with `DEBUG=False` also with one shorter than 50
characters (`config/secret_guard.py`). Under Docker Compose the database
and Redis passwords are random values in `./.secrets` (gitignored), never
in `.env`. For a native run, give `DB_PASSWORD` (or `DB_PASSWORD_FILE`) a
strong, unique value before any production deployment — see
[§21](#21-security-notes).

## 5. Create the Environment File

Copy the template to `.env`:

**Windows (PowerShell):**

```powershell
Copy-Item .env.example .env
```

**Linux / macOS:**

```bash
cp .env.example .env
```

Then open `.env` in an editor and fill in at least `SECRET_KEY` (see
[§4](#4-environment-configuration) for what's required vs. optional), and
create the service passwords once:

```bash
python docker/init_local_secrets.py
```

This writes random database and Redis passwords and the authenticator keys to
`./.secrets` (gitignored). It never overwrites an existing file and never
prints a value.

## 6. Build and Start the Application

From the project root (with `.env` in place):

```bash
docker compose up --build
```

Run detached (in the background) instead:

```bash
docker compose up --build -d
```

`--build` is only strictly necessary the first time, or after changing
`requirements.txt`/`Dockerfile` — see [§15](#15-useful-docker-commands)
for rebuild-only commands.

**What happens on startup**, in order:

1. Compose merges `docker-compose.yml` (base service definitions) with
   `docker-compose.override.yml` (dev-only settings) automatically — no
   `-f` flags needed for local development.
2. The `web`, `worker` and `migrate` images are built from the repo's
   `Dockerfile` (multi-stage: dependencies installed in a builder stage,
   copied into a slim non-root runtime image).
3. `postgres` and `redis` start and must pass their health checks
   (`pg_isready`, an authenticated Redis `PING`). On a new volume,
   `postgres` first creates the application's database roles.
4. The one-shot `migrate` container runs `docker/entrypoint.sh` as the
   schema-owner role: it polls the database connection via `psycopg2` (up
   to 30 attempts, 2 seconds apart), runs
   `python manage.py migrate --noinput`, `setup_roles` and
   `backfill_user_roles`, then exits. `web` and `worker` start only after
   it succeeds, and connect as a role that cannot change the schema.
5. `web` and `worker` run `python manage.py preflight`. If a setting, a
   migration or a key file is missing or does not fit, they stop and the log
   says what to do.
6. In dev, `collectstatic` is **skipped** (`DJANGO_COLLECTSTATIC=0` is
   set by `docker-compose.override.yml`): WhiteNoise serves static files
   directly from `static/`.
7. Finally, `python manage.py runserver 0.0.0.0:8000` starts (this
   command is set by `docker-compose.override.yml`, replacing the
   image's default Daphne command — see [§14](#14-real-time-features)
   for why this is still WebSocket-capable).

The whole project directory is bind-mounted read/write into the
container in dev, so code edits on your host are picked up immediately
by Django's autoreloader — no rebuild needed for ordinary code changes.

## 7. Verify Containers

```bash
docker compose ps
```

A healthy local deployment shows four running services (`postgres`,
`redis` and `web` also show `(healthy)` once their health checks pass).
The one-shot `migrate` container has exited, so it appears only with
`docker compose ps -a`, as `Exited (0)`:

```text
NAME                     STATUS
<project>-postgres-1     Up (healthy)
<project>-redis-1        Up (healthy)
<project>-web-1          Up (healthy)
<project>-worker-1       Up
```

If `web` is missing or restarting, check its logs (`docker compose logs
web`) — see [§17](#17-troubleshooting).

## 8. Database Initialisation

**Migrations are applied automatically on every `docker compose up`.**
The one-shot `migrate` service runs `python manage.py migrate --noinput`
before `web` and `worker` start, so you do not need to run it manually
after the initial `docker compose up`.

If you pull new migration files while the containers are already
running (without restarting them), apply them manually:

```bash
docker compose run --rm migrate
```

`docker compose exec web python manage.py migrate` is no replacement: `web`
connects as a role that cannot change the schema, so it stops with a
permission error as soon as there is something to apply.

## 9. Create a Django Superuser

To access the Django admin, create an administrator account inside the
running `web` container:

```bash
docker compose exec web python manage.py createsuperuser
```

Follow the interactive prompts for username, email, and password.

Staff and superusers must use an authenticator app, and the password alone
does not let them set one up. Issue the one-time code the first sign-in asks
for (valid 15 minutes):

```bash
docker compose exec web python manage.py mfa_enrollment issue --user <name> --reason "first administrator"
```

## 10. Static Files

- **Local demo**: WhiteNoise serves files directly from `static/`
  (`STATIC_FROM_SOURCE`) — no `collectstatic` step is run
  (`docker-compose.override.yml` sets `DJANGO_COLLECTSTATIC=0`).
- **Hardened start**: `docker/entrypoint.sh` runs `python manage.py
  collectstatic --noinput` automatically on every container start,
  populating `STATIC_ROOT` (`staticfiles/`), and WhiteNoise serves those.

You do not need to run `collectstatic` by hand in either case.

## 11. Media Files

User-uploaded content (`Post.featured_image`, `CustomUser.avatar`) is
stored under `MEDIA_ROOT` (`media/`), served at `MEDIA_URL` (`/media/`).

- **Local demo**: the whole project directory — including `media/` — is
  bind-mounted into the container (`docker-compose.override.yml`), so
  uploads land directly in `./media` on your host and persist across
  `docker compose down` / `up` just like any other file on disk.
- **Hardened start**: media is stored in the named Docker volume `media_data`
  (`docker-compose.prod.yml`), mounted read-write into `web` and read-only
  into `nginx`.

In both, Django first decides who may see a file (`blog/views/media.py`): the
picture of a published post and an avatar are public, the picture of a draft
is for those who may open the draft, and a file that nothing refers to is a
404. In the hardened start Nginx then sends the file.

## 12. Accessing the Application

Local development publishes the app on **port 8000** only
of this machine's loopback address (`127.0.0.1`), so no other computer can
reach it. `postgres` and `redis` do not publish any host port — they're
reachable only from other containers on the internal `backend` network.

Open in your browser:

```text
http://localhost:8000
```

(The hardened start uses HTTPS and another name — see [§20](#20-production-deployment).)

## 13. Django Admin

```text
http://localhost:8000/admin/
```

(`config/urls.py`: `path('admin/', admin.site.urls)`.) Log in with the
superuser credentials you created in [§9](#9-create-a-django-superuser). The
first login asks for the one-time code from there and then sets up an
authenticator app; without a confirmed one, staff accounts cannot use the site.

## 14. Real-Time Features

Football Hub's live chat (and the staff support inbox) uses **Django
Channels** over WebSockets, not plain HTTP polling.

- **ASGI application**: `config/asgi.py` defines a `ProtocolTypeRouter`
  that routes `http` traffic to the normal Django app and `websocket`
  traffic to `chat.routing.websocket_urlpatterns`, wrapped in
  `AllowedHostsOriginValidator(AuthMiddlewareStack(...))`.
- **WebSocket routes** (`chat/routing.py`):
  - `ws/chat/support/` — `SupportInboxConsumer`
  - `ws/chat/<session_id>/` — `ChatConsumer`
- **Who serves it**: in dev, `manage.py runserver` is WebSocket-capable
  because `daphne` is registered first in `INSTALLED_APPS`
  (`config/settings.py`) — Channels patches the dev server to handle ASGI
  automatically. In production, `docker/entrypoint.sh`'s default command
  runs Daphne directly: `python -m config.daphne_server -b 0.0.0.0 -p 8000 config.asgi:application`.
- **Is Redis required?** Not strictly, for a single dev process. Django
  falls back to `channels.layers.InMemoryChannelLayer` when `REDIS_URL`
  is unset (the default in `.env.example`), which is correct for a
  single process. Docker Compose, however, always provides a `redis`
  service and overrides `REDIS_URL` to `redis://redis:6379/0` for the
  `web` container regardless of what `.env` has — so under Docker Compose
  you're always exercising the Redis-backed `channels_redis.core.RedisChannelLayer`
  path, not the in-memory fallback. Redis becomes a **hard requirement**
  the moment more than one app process/worker runs, since the in-memory
  layer can't fan messages out across processes.
- **Verifying it works**: switch the assistant on (`ASSISTANT_ENABLED`, see
  the README), log in as a reader in one browser and as an editor in another.
  In the reader's assistant choose "Talk to a person"; the editor claims the
  chat in the support inbox. A message sent in one window should appear in the
  other without a page reload. You can also confirm the WebSocket connection itself in your
  browser's DevTools → Network → WS tab: you should see a connection to
  `ws://localhost:8000/ws/chat/...` with status `101 Switching Protocols`.

## 15. Useful Docker Commands

```bash
# Start services (foreground)
docker compose up

# Start services (background)
docker compose up -d

# Stop services (containers removed, volumes kept)
docker compose down

# Rebuild the app images: web, worker, migrate (after requirements.txt /
# Dockerfile changes). Build all three: a stale migrate image would skip
# new migrations.
docker compose build

# Rebuild ignoring the layer cache entirely
docker compose build --no-cache

# View logs for all services (follow)
docker compose logs -f

# View logs for one service only
docker compose logs -f web

# Open a shell inside the Django container
docker compose exec web bash

# Run a Django management command
docker compose exec web python manage.py <command>

# Restart a single service
docker compose restart web

# Check container status
docker compose ps
```

**Removing containers** (`down`) does not delete the `postgres_data`
volume by default — your database is preserved across restarts. See
[§18](#18-clean-reset) for the destructive variant that does remove it.

## 16. Running Tests

The project's test suite runs via `pytest` (with `pytest-django`),
alongside — not instead of — `python manage.py test`. This is also the
exact command the CI security pipeline runs (`.github/workflows/security.yml`).

`pytest`/`pytest-django`/`pytest-cov` are **dev-only dependencies**
(`requirements-dev.txt`), deliberately not installed in the production
image.

The suite creates its own test database, so it needs a database role that
may create databases. The Compose stack's roles deliberately cannot, so run
the suite the way CI does: with `requirements-dev.txt` installed, against a
separate, throwaway PostgreSQL (the `test` job in
`.github/workflows/security.yml` shows the settings):

```bash
python -m pytest -v
```

With coverage (for the `blog` app, matching [../TESTING.md](../TESTING.md)):

```bash
python -m pytest --cov=blog --cov-report=term-missing
```

## 17. Troubleshooting

**`.env` missing / `decouple.UndefinedValueError`**
`web` will crash on startup with an error naming the missing variable
(e.g. `SECRET_KEY`). Confirm `.env` exists in the project root (see
[§5](#5-create-the-environment-file)) and defines every required variable
from [§4](#4-environment-configuration).

**Environment variables not taking effect**
Compose only re-reads `.env` when a container is (re)created, not on a
plain restart. After editing `.env`:
```bash
docker compose up -d --force-recreate web
```

**PostgreSQL connection failure**
`docker/entrypoint.sh` retries the database connection for up to ~60
seconds before giving up, so brief startup delays resolve themselves.
If `web` still fails after that:
```bash
docker compose logs postgres
docker compose ps
```
Confirm `postgres` shows `(healthy)`. If it's crash-looping, check that
`POSTGRES_DB`/`POSTGRES_USER` are set in `.env` (they have no defaults) and
that `python docker/init_local_secrets.py --check` reports every secret
present.

**Database authentication failure**
Check that `./.secrets` holds every secret
(`python docker/init_local_secrets.py --check`) and that `DB_NAME` equals
`POSTGRES_DB`. Postgres applies the password files and creates the
application roles only the first time it initialises an empty data
directory. A `postgres_data` volume created before the current role setup
therefore has neither role nor the current passwords. **Do not delete the
volume to fix this:** see
[docker.md, "Credentials"](docker.md#credentials) for bringing an existing
database over, and for rotating a password in place.

**Port already in use** (`8000` in the local demo, `80` and `443` in the hardened start)
Another process on your host is already bound to that port. Either stop
it, or change the published port in `docker-compose.override.yml`
/ `docker-compose.tls.yml` — e.g. `"127.0.0.1:8001:8000"`, keeping the
`127.0.0.1:` — then restart.

**The start is refused** (`preflight`, exit status 2)
The log of `web` names each problem with its code and what to do. It means a
setting is unsafe or something is missing; nothing has been served or changed.

**Container repeatedly restarting**
```bash
docker compose logs web
```
Read the traceback at the bottom — it's almost always a missing/invalid
environment variable, or a database connection problem (see above).

**Migration errors**
```bash
docker compose run --rm migrate
docker compose logs migrate
```
Run manually to see the full traceback. If migrations conflict after a
`git pull`, confirm you're on the correct branch and that no local,
uncommitted migration files exist that clash with new ones.

**Static files not appearing**
With Docker Compose this should just work. In a native run with `DEBUG=False`
they appear after `collectstatic`, or with `STATIC_FROM_SOURCE=True` — see
[§10](#10-static-files).

**Media files not appearing**
First check whether the image may be shown at all: the picture of a post that
is not published answers 404 to everybody who may not open the post, and so
does a file no post or profile uses any more
([§11](#11-media-files)). Then confirm the file landed in `./media` on your
host (local demo), or that the `nginx` container is up (hardened start).

**WebSocket / Channels connection problems**
Check the browser DevTools Network tab for the `/ws/...` connection's
status. A failure here usually means either `ALLOWED_HOSTS` doesn't
include the host you're browsing from (Channels' `AllowedHostsOriginValidator`
rejects it), or (in a production-style setup) the reverse proxy isn't
passing the WebSocket `Upgrade`/`Connection` headers through — the
bundled `docker/nginx/default.conf` already handles this correctly for
the bundled Nginx config.

**Redis connection problems**
```bash
docker compose logs redis
docker compose exec redis sh /usr/local/bin/fh-redis-start.sh healthcheck && echo PONG
```
Should print `PONG`. A plain `redis-cli ping` returns `NOAUTH`: every
client must authenticate (see [docker.md, "Credentials"](docker.md#credentials)).
If `web` can't reach it, confirm you haven't
overridden `REDIS_URL` in `.env` to point somewhere unreachable —
Compose normally overrides it to `redis://redis:6379/0` automatically
regardless of `.env` (see [§4](#4-environment-configuration)).

**Permission / file-sharing problems on Windows**
If Docker Desktop can't bind-mount the project directory, confirm the
project folder is under a drive shared with Docker Desktop (Settings →
Resources → File sharing) and that Docker Desktop is using the WSL2
backend (Settings → General). Restarting Docker Desktop resolves most
transient mount errors.

**Stale Docker volumes / weird persistent state**
If the database seems to be in an inconsistent state that a normal
restart doesn't fix, see the destructive reset in
[§18](#18-clean-reset) — only use it if you don't need the current
local data.

**Rebuilding after dependency changes**
Any change to `requirements.txt` or the `Dockerfile` requires a rebuild —
a plain restart re-uses the existing image and won't pick up the change:
```bash
docker compose build
docker compose up -d
```

## 18. Clean Reset

To completely reset your local Docker environment — removing containers,
networks, **and named volumes**:

```bash
docker compose down -v
```

> **Warning:** `-v` deletes the `postgres_data` volume, which
> **permanently destroys your local PostgreSQL database** (every post,
> user, comment — everything). In the hardened start it also deletes the
> `media_data` volume — every uploaded avatar/post image — and the logs.
> There is no confirmation prompt.
> Only run this if you don't need the current local data, or have backed
> it up first. (In plain dev, uploaded media itself is safe from `-v` —
> it lives in the bind-mounted `./media` on your host, not a volume — but
> the database is not.)

After a full reset, start again from [§6](#6-build-and-start-the-application):

```bash
docker compose up --build -d
```

## 19. Development Workflow

Once initial setup ([§1](#1-overview)–[§9](#9-create-a-django-superuser))
is done, the normal day-to-day loop is:

```bash
# Pull the latest changes
git pull

# Rebuild only if requirements.txt or the Dockerfile changed
docker compose build

# Start the application (applies new migrations first, via `migrate`)
docker compose up -d

# Apply new migrations without restarting the stack (see §8)
docker compose run --rm migrate

# Run tests before committing, against a throwaway database (see §16)
python -m pytest -v

# Inspect logs while developing
docker compose logs -f web

# Stop the environment when done
docker compose down
```

## 20. Production Deployment

Football Hub is a portfolio project for one machine and has not been approved
for production use. What the repository offers beyond the local demo is a
**hardened start**: HTTPS, no source mount, and settings that refuse to be
unsafe.

| Aspect | Local demo | Hardened start |
|---|---|---|
| Command | `docker compose up` | `docker compose` with `-f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.secrets.yml -f docker-compose.tls.yml` (the override file is **not** picked up) |
| Address | `http://localhost:8000` | `https://<host>`; port 80 only redirects |
| Source code | Bind-mounted read/write, live-reload | Baked into an immutable image — a code change requires a rebuild |
| Server | `manage.py runserver` | Daphne behind **Nginx**, the only container with published ports |
| Media | `./media` bind mount | `media_data` named volume |
| Cookies, HSTS | Without `Secure`, none | `Secure`, HSTS |
| Unsafe or missing setting | Key files are checked | The start is refused and names it |

How to prepare it (host name, certificate, keys) and what it does and does not
protect is in [docker.md, "Hardened start"](docker.md#hardened-start) and
["Limitations"](docker.md#limitations). The cloud guides are in
[deployment/](deployment/README.md).

## 21. Security Notes

- **Never commit `.env`, `./.secrets` or `./.tls`** — all are gitignored; keep
  it that way. Never put a password, token or key anywhere else in the
  repository, commit messages and comments included.
- **Never reuse development secrets elsewhere.** Create `.env` and `./.secrets`
  anew on every machine.
- **Keep the ports on `127.0.0.1`.** The local demo is plain HTTP; anyone who
  can reach it can read along.
- **Leave `DEBUG` off** unless you are debugging: its error pages show code and
  settings.
- **Keep a copy of the authenticator keys** apart from the database backups
  ([mfa-key-management.md](security/mfa-key-management.md)).
- **Keep dependencies updated** — the pipeline ([security.md](security.md))
  reports known vulnerabilities on every push; don't ignore its findings.
- Limits, logs, backups, maintenance and what to do when locked out:
  [operations-security.md](security/operations-security.md).

## 22. Architecture Overview

The containers of both starts, their networks and database roles are drawn in
[architecture/deployment-architecture.md](architecture/deployment-architecture.md#current-docker-architecture).

## 23. Quick Start

For an experienced developer who just wants the commands:

```bash
git clone https://github.com/Babilalewis20004/football-hub-django.git
cd football-hub-django
cp .env.example .env            # Windows: Copy-Item .env.example .env
# edit .env — set SECRET_KEY
python docker/init_local_secrets.py   # passwords and authenticator keys in ./.secrets
docker compose up --build -d
docker compose exec web python manage.py createsuperuser
```

Then open <http://localhost:8000> (app) and
<http://localhost:8000/admin/> (admin).
