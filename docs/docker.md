# Docker

Football Hub runs as four long-running containers (`web`, `worker`,
`postgres`, `redis`) and a one-shot `migrate` container, plus `nginx` in
production. This document covers day-to-day commands.
For *why* the architecture looks like this, see
[architecture/deployment-architecture.md](architecture/deployment-architecture.md)
and [architecture/system-architecture.md](architecture/system-architecture.md).

## Prerequisites

- Docker Desktop (or Docker Engine + Compose plugin on Linux)
- Docker Compose v2 (`docker compose`, not the standalone `docker-compose`)

## One-time setup

Copy the example env file and fill in real values (a strong `SECRET_KEY`,
etc.), then create the service passwords (see [Credentials](#credentials)):

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(50))"   # paste as SECRET_KEY=
python docker/init_local_secrets.py                            # creates ./.secrets
```

The app refuses to start with an empty `SECRET_KEY` or a published
placeholder such as the old `.env.example` value `your-secret-key`, and,
with `DEBUG=False`, with one shorter than 50 characters
(`config/secret_guard.py`). Changing the key signs out every session and
invalidates outstanding password-reset links. It also reshuffles which users
fall inside a partial assistant rollout (`ASSISTANT_ROLLOUT_PERCENT` below
100), because rollout buckets are keyed on it. To rotate without signing
everyone out, put the old key in `SECRET_KEY_FALLBACKS`, which the same
guard checks, and remove it once old sessions have expired.

`.env` is read two ways: Django itself reads it via `python-decouple`, and
Docker Compose reads it to fill in `${POSTGRES_DB}`-style placeholders and
to populate each container's environment (`env_file:`). It is never copied
into the image (see `.dockerignore`) — only injected at container-start
time, so rebuilding the image doesn't require rebuilding secrets into it.

`POSTGRES_DB` must equal `DB_NAME`. Compose ignores `DB_USER`/`DB_PASSWORD`
from `.env`: the containers get their database and Redis credentials from
`./.secrets` instead (next section).

## Credentials

Every service password is a Compose secret: a file in `./.secrets`, which
git and Docker builds both ignore. `python docker/init_local_secrets.py`
creates any missing one with a random value; it never overwrites a file and
never prints a value (`--check` only lists them). Each file is mounted
read-only at `/run/secrets/<name>`, and only into the services that use it.
No password is in `.env`, an image layer, a container's environment or a
process's command line. `SECRET_KEY` is the exception: it still comes from
`.env` through `env_file`, so it is visible to `docker inspect` and in the
app containers' process environment, though never in an image or a log.

| Secret | Mounted into | Account and what it may do |
|---|---|---|
| `postgres_admin_password` | `postgres` | `$POSTGRES_USER` superuser. Used only while initialising an empty data volume. |
| `postgres_migrator_password` | `migrate` | `football_hub_migrator`: owns the tables and runs migrations. Not a superuser; cannot create roles, databases, schemas or extensions. |
| `postgres_app_password` | `web`, `worker` | `football_hub_app`: `SELECT`/`INSERT`/`UPDATE`/`DELETE` on tables and use of sequences. No DDL, no `TRUNCATE`, no temporary tables. |
| `redis_channels_password` | `web` | Redis user `fh_channels`: keys `asgi*` (Channels layer). |
| `redis_cache_password` | `web`, `worker` | Redis user `fh_cache`: keys `fh:*` (Django cache). |
| `redis_rq_password` | `web`, `worker` | Redis user `fh_rq`: keys and pub/sub channels `rq:*` (django-rq). |
| `redis_ops_password` | `redis` | Redis user `fh_ops`, for the healthcheck: `PING`, `INFO` and key metadata, never values. |

The database roles are created by
`docker/postgres/initdb/10-football-hub-roles.sh`. That script also creates
the `vector` extension, which only a superuser can do, so migrations never
need one. Redis users are defined by `docker/redis/start.sh`, which passes
redis-server only SHA-256 hashes of the passwords, on stdin. Redis's
unauthenticated `default` user is off, and no application user can run
administrative commands (`FLUSHALL`, `FLUSHDB`, `CONFIG`, `KEYS`, `DEBUG`,
`ACL SETUSER`, `FUNCTION`, `SCRIPT FLUSH`, `SHUTDOWN`, ...) or touch
another consumer's keys.

**Migrations** run in the one-shot `migrate` service, as
`football_hub_migrator`: `migrate`, `setup_roles` and `backfill_user_roles`,
then the container exits. `web` and `worker` start only after it succeeds,
and do not migrate themselves (`DJANGO_MIGRATE=0`).

**Existing `postgres_data` volumes.** The postgres image applies
`POSTGRES_PASSWORD_FILE` and runs the init script only when the data
directory is empty. A volume created before these roles existed keeps its
old superuser password and has neither role, so `migrate`, `web` and
`worker` cannot log in. Do not delete the volume to get past this. Moving
an existing database over means creating the two roles and transferring
ownership of every table and sequence to `football_hub_migrator`. Back it
up first (`pg_dump`) and plan it as a migration.

**Rotating a password.** Put the new value in the file (delete the file and
re-run `init_local_secrets.py`), then:

- Redis: `docker compose up -d --force-recreate redis web worker`. Redis
  reads the passwords at start-up.
- Postgres: the cluster keeps the old password until you change it. Recreate
  the `postgres` container so it mounts the new file, change the role's
  password from that file without echoing it, then recreate the services
  that use it:

  ```bash
  docker compose up -d --force-recreate postgres
  docker compose exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
  \set pw `cat /run/secrets/postgres_app_password`
  SET log_statement = 'none';
  ALTER ROLE football_hub_app PASSWORD :'pw';
  SQL
  docker compose up -d --force-recreate web worker
  ```

  Use `postgres_migrator_password` / `football_hub_migrator` for the
  migrator, and `postgres_admin_password` / `CURRENT_USER` (psql connects
  as the superuser) for the superuser.

## Development

```bash
docker compose up
```

This merges `docker-compose.yml` (services) with `docker-compose.override.yml`
(dev-only settings) automatically — no flags needed. What you get:

- The whole project directory bind-mounted into the container, so edits on
  the host are picked up immediately.
- `python manage.py runserver 0.0.0.0:8000`, Channels/WebSocket-capable
  because `daphne` is registered in `INSTALLED_APPS` (see
  `config/settings.py`) — this is the same dev server behavior the project
  already had outside Docker.
- `DEBUG=True` (from `.env`), so static files are served by
  `django.contrib.staticfiles` directly from `static/` — no `collectstatic`
  step, and media uploads land in `./media` on the host, same as running
  natively.
- App reachable at **http://localhost:8000**.
- Postgres and Redis are present but **not** published to the host — only
  reachable from other containers, at `postgres:5432` / `redis:6379`.

Run in the background:

```bash
docker compose up -d
```

View logs:

```bash
docker compose logs -f          # all services
docker compose logs -f web      # just the app
```

Stop:

```bash
docker compose down
```

**`docker compose down -v` deletes the named volumes** — this destroys the
Postgres database (`postgres_data`) permanently. In dev, media lives in the
bind-mounted `./media` on the host, so it survives `-v`; in production it
would also be destroyed, since production keeps media in a named volume
(`media_data`). Never run `-v` against a database you care about without a
backup.

## Production

Explicitly combine the base file with the production overrides:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml build
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

(`docker-compose.override.yml` is only auto-merged when no `-f` flags are
given, so this command does not pick it up.)

What's different from dev:

- No source bind mount — the image is immutable; a code change requires a
  rebuild.
- The container's own `ENTRYPOINT` (see `docker/entrypoint.sh`) runs
  `collectstatic` on every start, then execs `python -m config.daphne_server
  -b 0.0.0.0 -p 8000 config.asgi:application` — Daphne (a real ASGI server,
  not the dev server) with an access log that masks one-time account-recovery
  tokens.
- `web` publishes no host port. **Nginx** is the only container with a
  published port, `:80`, bound to `127.0.0.1` by default. That port is plain
  HTTP, so on any other interface session cookies would cross the network
  unencrypted. Once TLS terminates in front of this host (a load balancer,
  or a `listen 443 ssl` block), set `NGINX_HTTP_BIND` in `.env` to the
  address that proxy connects to (for example `0.0.0.0`). Nginx
  reverse-proxies everything to `web:8000`
  (including `/ws/...` WebSocket upgrades) and serves `/media/...` directly
  from the `media_data` volume, because nothing in the Django codebase
  itself serves media once `DEBUG=False` (see deployment-architecture.md).
- Media persists in the `media_data` named volume, shared read/write by
  `web` and read-only by `nginx`.
- All services restart automatically (`restart: unless-stopped`) unless
  you stop them explicitly.

`web` and `worker` run `python manage.py preflight` before they start. It
exits with status 2, and the container does not start, if a check fails, a
migration is missing, or the MFA key files are missing or wrong. Create the
secret and key files first with `docker/init_local_secrets.py` (see
[MFA key management](security/mfa-key-management.md)). `docker-compose.tls.yml`
sets `PRODUCTION=True`, which also turns `DEBUG`, missing HSTS, insecure
cookies and a missing HTTPS origin into startup errors.

Set `DEBUG=False` and a strong, unique `SECRET_KEY` in `.env` before running
this. See "Before enabling HTTPS" below before setting
`SECURE_SSL_REDIRECT=True`.

## Database migrations

Migrations run automatically on every `docker compose up`, in both dev and
production: the one-shot `migrate` service runs
`python manage.py migrate --noinput` as the schema-owner role before `web`
and `worker` start (see [Credentials](#credentials)). `web` runs as a role
that cannot change the schema, so `docker compose exec web python manage.py
migrate` fails with a permission error. To apply new migrations without
restarting everything:

```bash
docker compose run --rm migrate
```

## Create a superuser

```bash
docker compose exec web python manage.py createsuperuser
```

`createsuperuser` only sets Django's own `is_superuser`/`is_staff` flags —
it has no concept of this project's `CustomUser.role` field, so the new
account's application role defaults to `reader` like any other new user.
This is a real, previously-hit source of confusion (a genuine superuser
whose role shows as "Reader" everywhere in the app) — see "Root cause of
the 'Admin shown as Reader' bug" in
[security-architecture.md](architecture/security-architecture.md). To make
the new account the application's Admin as well, set its role explicitly
right after creating it:

```bash
docker compose exec web python manage.py shell -c "
from django.contrib.auth import get_user_model
u = get_user_model().objects.get(username='<the-username-you-just-created>')
u.role = 'admin'
u.save()
"
```

`u.save()` triggers `users.signals.sync_role_group`, which adds the
account to the "Admin" Django Group (and removes it from any other
application-role Group) automatically — no separate Group management step
needed. This deliberately stays a manual, shell-driven step rather than
something `createsuperuser` or the entrypoint does automatically: neither
"every superuser" nor "every is_staff account" should be silently
promoted to the application's Admin role (see the same section in
security-architecture.md for why).

## Role setup and backfill

Two idempotent management commands run automatically in the `migrate`
service (`docker/entrypoint.sh`, right after migrations), so a fresh
deployment never needs a manual step for either:

- `python manage.py setup_roles` — creates/refreshes the five application
  Django Groups (Admin/Editor/Author/Contributor/Reader) and their
  `Post` permissions.
- `python manage.py backfill_user_roles` — resets any account with an
  unrecognized `role` value to `reader`, and repairs Group membership for
  any account whose `role` is valid but whose Groups never got synced to
  it (e.g. accounts created before `users.signals.sync_role_group`
  existed). Existing valid roles (including `admin`) are never overwritten.

## Run tests

The test runners (`pytest`, `pytest-django`, `pytest-cov`) are dev
dependencies (`requirements-dev.txt`), deliberately **not** installed in
the image — a production image shouldn't carry test tooling.

The suite creates and drops its own test database, which needs a role
allowed to create databases. The Compose stack's roles deliberately cannot,
so don't run the suite inside `web`. Run it the way CI does
(`.github/workflows/security.yml`, job `test`): against a separate,
throwaway PostgreSQL whose role may create databases, with
`requirements-dev.txt` installed:

```bash
python -m pytest -v
python -m pytest --cov=blog --cov-report=term-missing
```

## Rebuild

After changing `requirements.txt`, the `Dockerfile`, or (in production)
application code:

```bash
docker compose build
docker compose up -d
```

`web`, `worker` and `migrate` each build their own image from the same
`Dockerfile`. Build all of them: a stale `migrate` image would skip new
migrations.

Force a clean rebuild ignoring the layer cache:

```bash
docker compose build --no-cache
```

## Remove volumes (destructive)

```bash
docker compose down -v
```

**Warning:** this deletes `postgres_data` (the entire database) and, in
production, `media_data` (every uploaded avatar/post image) permanently.
There is no confirmation prompt. Back up first if the data matters.

## Networking

Every inter-container hostname is a Compose service name, resolved via
Docker's internal DNS — never `localhost`:

```
web  --> postgres:5432   (DB_HOST=postgres, set in docker-compose.yml)
web  --> redis:6379      (REDIS_URL=redis://redis:6379/0, set in docker-compose.yml)
nginx --> web:8000        (production only)
```

Inside a container, `localhost` refers to *that container itself*, not the
host machine or any other container — `web` trying to reach Postgres at
`localhost:5432` would be connecting to itself (which isn't listening on
that port), not to the `postgres` container. This is why `DB_HOST` and
`REDIS_URL` are overridden at the Compose level rather than left at
whatever `.env` has (which stays `localhost`/blank, correct for running
the app natively outside Docker).

Only `web` (dev) and `nginx` (production) publish a port to the host.
Postgres and Redis never do, in either environment — nothing outside the
`backend` Docker network can reach them directly.

In development `web` publishes `127.0.0.1:8000`, so the `DEBUG=True` dev
server is reachable from this machine only, not from the LAN. To test from
another device on purpose, change the binding locally and don't commit it.

## Container isolation

| Control | Where | Effect |
|---|---|---|
| `backend` network is `internal: true` | all services | Postgres and Redis sit only on it, so they have no route to the internet and cannot publish a port. `web` and `worker` also join `egress` for outbound calls (model provider, Telegram); in production `nginx` joins it to publish `:80`. |
| `no-new-privileges:true` | every service, `nginx` included | setuid binaries can't raise privileges inside a container. |
| `cap_drop: [ALL]` | every service, `nginx` included | `web`/`worker` run as the non-root `appuser` and add nothing back. `postgres` adds back `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETGID`, `SETUID`; `redis` adds back `SETGID`, `SETUID`; `nginx` adds back `CHOWN`, `NET_BIND_SERVICE`, `SETGID`, `SETUID`. Each set was tested as the minimum its image needs to set up its directories (and, for nginx, bind `:80`) before switching to its own unprivileged user. |
| `./.git:/app/.git:ro` | dev `web`/`worker` | The source bind mount stays writable for live editing, but a compromised dev container can't plant git hooks that would run on the host. |

`config/test_w0_hardening.py` asserts these, and the host port bindings,
so a change that loosens them fails the test suite.

`host.docker.internal` stays reachable from `web`/`worker` in development
(for a local Ollama). Any service on the host is reachable through it too,
so don't run host services you wouldn't expose to the dev containers.

## Health checks

- **postgres**: `pg_isready -U $POSTGRES_USER -d $POSTGRES_DB`
- **redis**: an authenticated `PING` as the `fh_ops` user
  (`docker/redis/start.sh healthcheck`; the password goes in on stdin)
- **migrate**: none; it is a one-shot job, and `web`/`worker` wait for it
  to exit successfully
- **web**: no application health endpoint exists in this codebase (and one
  wasn't added just for this), so the healthcheck only confirms something
  is listening on the app port (a plain TCP connect via a one-line Python
  script). It cannot tell you the app is *correctly* serving requests, only
  that the process is up.

`web` waits for `postgres`/`redis` via `depends_on: condition:
service_healthy`, which only means those healthchecks are passing — it
does not guarantee Django's specific credentials/database are ready the
instant Postgres starts accepting TCP connections. `docker/entrypoint.sh`
adds a second line of defense: it polls the actual Django database
connection (via `psycopg2`, up to 30 attempts, 2s apart) before running
`migrate`, so a slow Postgres start can't race the app into crashing on
boot.

## Deployment platform compatibility

The image is portable to any container-hosting platform (Fly.io, Railway,
Render, ECS, Cloud Run, a bare VM with Docker, etc.), not tied to Compose.
For complete, production-oriented walkthroughs of two of these, see
[deployment/aws.md](deployment/aws.md) (ECS + Fargate) and
[deployment/gcp.md](deployment/gcp.md) (Cloud Run) — the general
compatibility notes below are what those two guides build on.

- **Port**: `docker/entrypoint.sh` binds Daphne to `$PORT` if set, falling
  back to `8000`. Platforms that inject their own port (Cloud Run, Render,
  Railway) are handled automatically; platforms that don't (a plain VM) get
  `8000`.
- **Startup command**: the image's `ENTRYPOINT` already runs
  migrate → collectstatic → `python -m config.daphne_server -b 0.0.0.0 -p $PORT config.asgi:application`
  with no arguments needed — deploy the image as-is.
- **Required environment variables**: `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`,
  `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` (all required —
  no defaults, the app refuses to start without them). See `.env.example`
  for the full list including optional settings.
- **PostgreSQL**: any reachable Postgres instance works — managed (RDS,
  Cloud SQL, Neon, etc.) or self-hosted. Point `DB_HOST`/`DB_PORT` at it.
- **Redis**: required for the chat feature to work correctly the moment
  more than one app instance/worker is running (see
  deployment-architecture.md for why) — point `REDIS_URL` at any reachable
  Redis. Optional only for a strictly single-process deployment.
- **Persistent media**: the platform must provide a persistent volume
  mounted at `/app/media`, or media uploads vanish on every redeploy. If
  the platform has no persistent-volume concept, media storage needs
  rethinking (e.g. object storage) — out of scope for this Dockerization,
  see "Limitations" below.
- **WebSockets**: the platform's router/load balancer must support
  WebSocket upgrade passthrough (most container platforms do; verify
  before relying on it). No separate configuration is needed on the Django
  side — `config/asgi.py` already routes `websocket` scope traffic.

## Before enabling HTTPS (`SECURE_SSL_REDIRECT=True`)

If you terminate TLS in front of this stack (a managed load balancer, or
extending `docker/nginx/default.conf` with a `listen 443 ssl` block), set
`SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")` in
`config/settings.py` and make sure whatever proxy sits in front sets
`X-Forwarded-Proto` correctly (the bundled `docker/nginx/default.conf`
already does). Without this, Django can't tell the original request was
HTTPS — it sees plain HTTP from Nginx — and turning on
`SECURE_SSL_REDIRECT` would redirect-loop every request. This setting was
**not** added automatically as part of this Dockerization (it's a
behavior change to `config/settings.py`, and `SECURE_SSL_REDIRECT` stays
off by default, so nothing breaks today) — add it deliberately when you
actually put TLS in front of the stack.

## Scheduled maintenance (proposed, not installed)

Nothing in this repository schedules jobs on the host, and the stack does
not run cron. One job is recommended: pruning stale login-throttle
counters, hourly.

```sh
# Proposed host crontab entry (an owner installs it; adjust the path):
17 * * * *  cd /srv/football-hub && docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T web python manage.py login_throttle prune >> /var/log/football-hub/login-throttle-prune.log 2>&1
```

- **What it does:** deletes `LoginThrottle` counters that are unlocked and
  have not changed for longer than every window that could still read
  them (at least 2 days). Active locks and the `LoginAttempt` audit trail
  are never deleted, and running it twice in a row deletes nothing the
  second time. It runs as the application database role, which already
  has `DELETE` on application tables; no extra privilege is needed.
- **Why hourly:** the table only grows with failed logins, so hourly keeps
  it small during a spraying attack without load worth measuring. A
  missed run is harmless; the next one catches up.
- **Output:** one line, `Pruned N stale login throttle counter(s).`, also
  logged at INFO. Alert if the job fails, not on N.
- A systemd timer (`OnCalendar=hourly`, `Persistent=true`) running the same
  command is equivalent. `LoginAttempt` rows are still never pruned; see
  [docs/database/relationships.md](database/relationships.md).

## Limitations (read before calling this "production ready")

- **Media storage is a single-host Docker volume, not object storage.** It
  persists across container restarts/redeploys on the *same* Docker host,
  but does not survive migrating to a different host, does not scale
  beyond one host, and has no built-in backup/replication. This is
  appropriate for a single-VM deployment; it is not equivalent to S3 or
  similar, and nothing here implements that.
- **No TLS is configured.** `docker/nginx/default.conf` serves plain HTTP
  on `:80`. A real deployment needs TLS termination — either put this
  stack behind a managed load balancer that terminates TLS, or extend the
  Nginx config with real certificates.
- **No CI/CD.** Deployment is manual (`docker compose build && up -d` on
  the target host, or pushing the image to whatever registry/platform you
  use). None was added, per the task scope.
