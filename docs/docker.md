# Docker

Football Hub runs as four long-running containers (`web`, `worker`,
`postgres`, `redis`) and a one-shot `migrate` container. The hardened start
adds `nginx`; `ops` runs only when you call it, for tasks that need the
schema owner. This document covers day-to-day commands. For *why* the
architecture looks like this, see
[architecture/deployment-architecture.md](architecture/deployment-architecture.md)
and [architecture/system-architecture.md](architecture/system-architecture.md).

There are two ways to start it, and no others:

| | Command | Address | For |
|---|---|---|---|
| **Local demo** | `docker compose up` | http://localhost:8000 | Trying it out and developing, on this machine |
| **Hardened start** | four `-f` files, [below](#hardened-start) | https://your-host-name | Everything the application can do to protect itself, still on one machine |

A mixture (for example only `docker-compose.prod.yml`) does not start: the
containers name what is missing and stop.

## Prerequisites

- Docker Desktop (or Docker Engine + Compose plugin on Linux)
- Docker Compose v2.24.4 or newer (`docker compose`, not the standalone
  `docker-compose`)
- Python 3 on the host, once, to create the passwords

## One-time setup

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(50))"   # paste as SECRET_KEY=
python docker/init_local_secrets.py                            # creates ./.secrets
```

The second command makes the value for the `SECRET_KEY=` line in `.env`. The
third creates every password and the authenticator keys (see
[Credentials](#credentials)).

The app refuses to start with an empty `SECRET_KEY` or a published
placeholder such as the old `.env.example` value `your-secret-key`, and,
with `DEBUG=False`, with one shorter than 50 characters
(`config/secret_guard.py`). Changing the key signs out every session and
invalidates outstanding password-reset links. It also reshuffles which users
fall inside a partial assistant rollout (`ASSISTANT_ROLLOUT_PERCENT` below
100), because rollout buckets are keyed on it. To rotate without signing
everyone out, put the old key in `SECRET_KEY_FALLBACKS`, which the same
guard checks, and remove it once old sessions have expired.

`.env` is read by Compose, and by Django when you run it without Docker. No
container is given the file. `docker-compose.yml` names, service by service,
which settings it passes on, so a value you add to `.env` has an effect only
if it is listed there (`.env.example` names all of them). It is never copied
into the image either (see `.dockerignore`).

`POSTGRES_DB` must equal `DB_NAME`. Compose ignores `DB_USER`/`DB_PASSWORD`
from `.env`: the containers get their database and Redis credentials from
`./.secrets` instead (next section).

## Credentials

Every service password and key is a Compose secret: a file in `./.secrets`,
which git and Docker builds both ignore. `python docker/init_local_secrets.py`
creates any missing one with a random value; it never overwrites a file and
never prints a value (`--check` lists missing or unusable ones). Each file is
mounted read-only at `/run/secrets/<name>`, and only into the services that
use it. None of them is in `.env`, an image layer, a container's environment
or a process's command line.

| Secret | Mounted into | Account and what it may do |
|---|---|---|
| `postgres_admin_password` | `postgres` | `$POSTGRES_USER` superuser, while an empty data volume is initialised. The setup then removes the password from the role: afterwards the superuser can sign in only on the container's own socket (`docker compose exec postgres psql ...`), not over the network. |
| `postgres_migrator_password` | `migrate`, `ops`, `postgres` (setup) | `football_hub_migrator`: owns the tables, runs migrations and owner tasks. Not a superuser; cannot create roles, databases, schemas or extensions. |
| `postgres_app_password` | `web`, `worker`, `postgres` (setup) | `football_hub_app`: `SELECT`/`INSERT`/`UPDATE`/`DELETE` on tables and use of sequences. No DDL, no `TRUNCATE`, no temporary tables. Triggers keep it from changing audit, spend and sign-in records, account ids, the state of authenticator keys and the list of applied migrations. |
| `redis_channels_password` | `web`, `redis` | Redis user `fh_channels`: keys `asgi*` (Channels layer). |
| `redis_cache_password` | `web`, `worker`, `redis` | Redis user `fh_cache`: keys `fh:*` (Django cache). |
| `redis_rq_password` | `web`, `worker`, `redis` | Redis user `fh_rq`: keys `rq:*` and RQ's worker channels (django-rq). |
| `redis_ops_password` | `redis` | Redis user `fh_ops`, for the healthcheck: `PING`, `INFO` and key metadata, never values. |
| `mfa_seed_keys`, `mfa_code_peppers` | `web`, `ops` | Protect authenticator secrets and recovery codes in the database. **Keep a copy offline**: without them, everyone with an authenticator is locked out ([MFA key management](security/mfa-key-management.md)). |
| `django_secret_key` | `web`, hardened start only | Django's `SECRET_KEY`. The local demo takes it from `.env` instead, so there it is visible in `docker inspect` of the `web` container. |

`web` and `worker` hold different things on purpose. Only `web` can check a
password reset link, a session or an authenticator code; only `worker` holds
the Telegram token. `migrate` gets one database password and nothing else.

Keys of an AI provider, the mail password and the Telegram token are
settings, not files, by default (`.env.example`). To deliver one as a file,
add it as a Compose secret and set `ANTHROPIC_API_KEY_FILE`,
`OPENAI_API_KEY_FILE`, `EMAIL_HOST_PASSWORD_FILE` or
`TELEGRAM_BOT_TOKEN_FILE` to its path; the file wins over the setting.

The database roles are created by
`docker/postgres/initdb/10-football-hub-roles.sh`. That script also creates
the `vector` extension, which only a superuser can do, so migrations never
need one. Redis users are defined by `docker/redis/start.sh`, which passes
redis-server only SHA-256 hashes of the passwords, on stdin. Redis's
unauthenticated `default` user is off, and no application user can run
administrative commands (`FLUSHALL`, `FLUSHDB`, `CONFIG`, `KEYS`, `DEBUG`,
`ACL SETUSER`, `FUNCTION`, `SCRIPT FLUSH`, `SHUTDOWN`, ...) or touch
another consumer's keys.

**Existing `postgres_data` volumes.** The postgres image applies
`POSTGRES_PASSWORD_FILE` and runs the init scripts only when the data
directory is empty. Do not delete a volume to get past an error: back it up
first ([Backups](security/operations-security.md#7-backups-restore-drill-rtorpo)). Then:

- *Created before the two roles existed:* `migrate`, `web` and `worker`
  cannot log in. Moving such a database over means creating the roles and
  transferring ownership of every table and sequence to
  `football_hub_migrator`; plan it as a migration.
- *Created before the database had a TLS key:* the local demo works as
  before; the hardened start stops with "offers none". Run the script once,
  see [Database encryption in transit](#database-encryption-in-transit).
- *Created before the setup removed the superuser's password:* remove it once
  with

  ```bash
  docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "ALTER ROLE CURRENT_USER PASSWORD NULL"'
  ```

**Rotating a password.** Write a new value, then tell the service:

- Redis reads the passwords when it starts:

  ```bash
  python docker/init_local_secrets.py --rotate redis_cache_password
  docker compose up -d --force-recreate redis web worker
  ```

- PostgreSQL keeps the old password until you change it. Recreate the
  `postgres` container so it mounts the new file, change the role's password
  from that file without echoing it, then recreate the services that use it:

  ```bash
  python docker/init_local_secrets.py --rotate postgres_app_password
  docker compose up -d --wait --force-recreate postgres
  docker compose exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
  \set pw `cat /run/secrets/postgres_app_password`
  SET log_statement = 'none';
  ALTER ROLE football_hub_app PASSWORD :'pw';
  SQL
  docker compose up -d --force-recreate web worker
  ```

  Use `postgres_migrator_password` / `football_hub_migrator` for the migrator;
  only `migrate` and `ops` use it.

- Authenticator keys are never replaced, only added to:
  [MFA key management](security/mfa-key-management.md).

In the hardened start, use its four `-f` files in these commands too.

## Local demo

```bash
docker compose up
```

This merges `docker-compose.yml` (services) with `docker-compose.override.yml`
(local settings) automatically — no flags needed. What you get:

- The app at **http://localhost:8000**, published on this machine's loopback
  address only. Traffic is plain HTTP, and the cookies are sent without the
  `Secure` flag: this start is declared as local (`PRODUCTION=False` in the
  override file) and must not be put on a network.
- Everything else as in the hardened start: the Content-Security-Policy is
  enforced, authenticator secrets are encrypted, every service has its own
  credentials.
- The project directory mounted into the containers, so edits on the host are
  picked up at once (`python manage.py runserver`, Channels/WebSocket-capable
  because `daphne` is in `INSTALLED_APPS`). `.env`, `./.secrets` and write
  access to `.git` are hidden from them.
- Static files straight from `static/`, without `collectstatic`; uploads in
  `./media` and logs in `./logs` on the host.
- Uploaded images are sent by Django itself, which first checks who may see
  them (`blog/views/media.py`).
- No debug pages. Set `DEBUG=True` in `.env` while you debug: errors then show
  tracebacks and settings, and account emails (password reset, address
  confirmation) are printed to `docker compose logs web`. Without it such
  emails are discarded unless a mail server is configured (`EMAIL_*`), and the
  start says so.
- Postgres and Redis are **not** published to the host — only reachable from
  other containers, at `postgres:5432` / `redis:6379`.

Run in the background, follow the logs, stop:

```bash
docker compose up -d
docker compose logs -f          # all services
docker compose logs -f web      # just the app
docker compose down
```

**`docker compose down -v` deletes the named volumes** — this destroys the
Postgres database (`postgres_data`) permanently. In the local demo, media and
logs live in the project directory, so they survive `-v`; the hardened start
keeps them in named volumes too (`media_data`, `web_logs`, `worker_logs`,
`ops_logs`), so there `-v` deletes everything. Never run `-v` against a
database you care about without a backup.

## Hardened start

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
               -f docker-compose.secrets.yml -f docker-compose.tls.yml up -d --build
```

(`docker-compose.override.yml` is only merged when no `-f` is given.) All four
are needed; with fewer, `web` and `worker` stop and say what is missing.

Before the first start:

1. **Host name.** Choose the name you will open, and set it in `.env`. For
   this machine only, a name under `.localhost` always points to it and keeps
   the browser from applying the HTTPS rule below to `http://localhost:8000`:

   ```
   ALLOWED_HOSTS=127.0.0.1,localhost,football-hub.localhost
   ACCOUNT_EMAIL_ORIGIN=https://football-hub.localhost
   ```

   An `.env` made for an earlier release also has `SECURE_HSTS_SECONDS=0`.
   Delete that line: the hardened start refuses it.

2. **Certificate** in `./.tls` (ignored by git and Docker builds):
   `fullchain.pem` and `privkey.pem`. For this machine only, a self-signed one
   (PowerShell or a Linux shell; in Git Bash put `MSYS_NO_PATHCONV=1` in front):

   ```bash
   mkdir .tls
   docker run --rm -v "${PWD}/.tls:/tls" --entrypoint openssl pgvector/pgvector:pg16 req -x509 -newkey rsa:2048 -nodes -sha256 -days 365 -subj "/CN=football-hub.localhost" -addext "subjectAltName=DNS:football-hub.localhost" -keyout /tls/privkey.pem -out /tls/fullchain.pem
   ```

   Browsers warn about a self-signed certificate; that is expected here. Never
   use one, or this key, for a site other people open.

3. **`SECRET_KEY`** now comes from `./.secrets/django_secret_key`
   (created with the others). You can remove it from `.env`; a leftover is
   ignored.

What it does differently from the local demo:

- **Unsafe settings stop the start.** Before serving, `python manage.py
  preflight` runs in `web` and `worker` and exits with status 2 if debug is
  on, a cookie or HTTPS setting is weakened, HSTS is off, the HTTPS origin is
  missing, a migration is missing, or a key file is missing, damaged or does
  not fit the database. `up` then only says that a container failed or is
  unhealthy; `docker compose … logs migrate web` names each problem. The same
  checks run when the application is loaded without the entrypoint
  (`config/asgi.py`, `config/wsgi.py`).
- **HTTPS only.** Nginx is the only container with published ports, `:443` and
  a `:80` that redirects to it, both on `127.0.0.1` unless `NGINX_HTTPS_BIND`
  and `NGINX_HTTP_BIND` say otherwise. Cookies carry `Secure`, WebSockets use
  `wss:`. HSTS starts at five minutes; set `SECURE_HSTS_SECONDS=31536000` once
  HTTPS is known to work. Browsers apply HSTS to a host name on *every* port,
  which is why the example uses a name of its own.
- **Immutable image.** No source mount, read-only root filesystem; a code
  change requires a rebuild. The entrypoint runs `collectstatic` into memory,
  then `python -m config.daphne_server` — Daphne (a real ASGI server) with an
  access log that masks one-time account-recovery tokens.
- **Uploaded images** are stored in the `media_data` volume. Django decides
  who may see one, and nginx sends it (`X-Accel-Redirect`); nginx serves none
  by itself.
- **Logs** in `web_logs`, `worker_logs` and `ops_logs` outlive their
  containers ([Logs](security/operations-security.md#5-logs-audit-records-and-retention)).
- **The database connection is encrypted**, or refused (next section).
- The long-running services restart by themselves (`restart: unless-stopped`).

Neither start makes this a production system: see
[Limitations](#limitations).

## Database encryption in transit

A new data volume gets its own TLS key when it is initialised
(`docker/postgres/initdb/20-tls.sh`). The application then uses an encrypted
connection whenever the database offers one, and the hardened start accepts
nothing else (`DB_SSLMODE=require`). For a volume from before that script, run
it once; it changes no data:

```bash
docker compose exec -u postgres postgres sh /docker-entrypoint-initdb.d/20-tls.sh
docker compose restart postgres
```

The certificate is self-signed and not verified by the clients. That stops
traffic from being read on the internal network; it does not prove which
server answered.

**What is not encrypted:** traffic between nginx and `web`, and between the
containers and Redis. Both stay on Docker's internal network on this machine,
which keeps other hosts out but is not encryption. For a Redis on another
host, use a `rediss://` address in `REDIS_URL`. The volumes (database, media,
logs, Redis' data) are ordinary files on this machine's disk: use full-disk
encryption (BitLocker, LUKS) if the disk could be lost. Backups are encrypted
by the backup script.

## Database migrations

Migrations run automatically on every `up`, in both starts: the one-shot
`migrate` service runs `python manage.py migrate --noinput`, `setup_roles` and
`backfill_user_roles` as `football_hub_migrator`, then exits. `web` and
`worker` start only after it succeeds and do not migrate themselves
(`DJANGO_MIGRATE=0`). Their role cannot change the schema:
`docker compose exec web python manage.py migrate` stops with a permission
error as soon as there is something to apply. To apply new migrations without
restarting everything:

```bash
docker compose run --rm migrate
```

Going back to an older version: see "Rollback" in
[operations-security.md](security/operations-security.md).

## Owner tasks

The running site's database role cannot delete audit records or change which
authenticator key is in use. The `ops` service can; `up` never starts it, and
it has no route to the internet:

```bash
docker compose run --rm ops python manage.py prune_audit_records     # report only
docker compose run --rm ops python manage.py prune_conversations     # report only
docker compose run --rm ops python manage.py mfa_secrets status
```

What to run how often: "Scheduled maintenance" in
[operations-security.md](security/operations-security.md). Nothing here installs a
schedule.

## Create a superuser

```bash
docker compose exec web python manage.py createsuperuser
```

Staff and superusers must use an authenticator app. Before the first sign-in,
issue the enrollment code that lets the new account set one up, and hand it
over in person or by phone:

```bash
docker compose exec web python manage.py mfa_enrollment issue --user <name> --reason "first administrator"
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

After changing `requirements.txt`, the `Dockerfile`, or (in the hardened
start) application code:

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

## Networking

Every inter-container hostname is a Compose service name, resolved via
Docker's internal DNS — never `localhost`:

```
web  --> postgres:5432   (DB_HOST=postgres, set in docker-compose.yml)
web  --> redis:6379      (REDIS_URL=redis://redis:6379/0, set in docker-compose.yml)
nginx --> web:8000        (hardened start only)
```

Inside a container, `localhost` refers to *that container itself*, not the
host machine or any other container — `web` trying to reach Postgres at
`localhost:5432` would be connecting to itself (which isn't listening on
that port), not to the `postgres` container. This is why `DB_HOST` and
`REDIS_URL` are overridden at the Compose level rather than left at
whatever `.env` has (which stays `localhost`/blank, correct for running
the app natively outside Docker).

Only `web` (local demo) and `nginx` (hardened start) publish a port to the
host, on `127.0.0.1`. Postgres and Redis never do — nothing outside the
`backend` Docker network can reach them directly.

The local demo speaks plain HTTP, so keep its binding as it is. To open the
site from another device, use the hardened start with a certificate that
device trusts.

## Container isolation

| Control | Where | Effect |
|---|---|---|
| `backend` network is `internal: true` | all services | Postgres, Redis, `migrate` and `ops` sit only on it, so they have no route to the internet and cannot publish a port. `web` and `worker` also join `egress` for outbound calls (model provider, Telegram, mail); `nginx` joins it to publish its ports. |
| `no-new-privileges:true` | every service | setuid binaries can't raise privileges inside a container. |
| `cap_drop: [ALL]` | every service | `web`/`worker`/`migrate`/`ops` run as the non-root `appuser` and add nothing back. `postgres` adds back `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETGID`, `SETUID`; `redis` adds back `SETGID`, `SETUID`; `nginx` adds back `CHOWN`, `NET_BIND_SERVICE`, `SETGID`, `SETUID`. Each set was tested as the minimum its image needs to set up its directories (and, for nginx, bind its ports) before switching to its own unprivileged user. |
| `pids_limit`, `mem_limit` | every service | One runaway container cannot take the machine down. The limits are far above what the demo uses. |
| `read_only: true` | every service, hardened start | A container cannot change the files it runs from. What it writes goes to a volume or to memory (`tmpfs`). |
| Bounded output | every service | At most 5 × 10 MB of `docker logs` per container. |
| `./.git:/app/.git:ro`, empty `.env`, hidden `.secrets` | local demo, all app containers | The source mount stays writable for live editing, but a compromised container can't plant git hooks that would run on the host, and does not see settings or passwords meant for others. |

`config/test_w0_hardening.py` and `config/test_stage12e_deploy.py` assert
these, and the host port bindings, so a change that loosens them fails the
test suite.

`host.docker.internal` stays reachable from `web`/`worker` in the local demo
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
connection (via `psycopg2`, up to 30 attempts, 2s apart) before anything
else, so a slow Postgres start can't race the app into crashing on boot. A
wrong password or a refused encrypted connection ends the start at once, with
the section of this document that helps.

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
  migrate → preflight → collectstatic → `python -m config.daphne_server -b 0.0.0.0 -p $PORT config.asgi:application`
  with no arguments needed — deploy the image as-is.
- **Required settings**: `SECRET_KEY`, `ALLOWED_HOSTS`, `DB_NAME`, `DB_USER`,
  `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, the two authenticator key files
  (`MFA_SEED_KEYS_FILE`, `MFA_CODE_PEPPERS_FILE`) and
  `ACCOUNT_EMAIL_ORIGIN=https://<host>`. Outside this repository's local demo
  the app takes itself to be in production (`PRODUCTION` is on unless `DEBUG`
  is, or it is switched off by name) and expects HTTPS:
  `TRUST_X_FORWARDED_PROTO=True` if the platform's proxy terminates TLS and
  sets that header itself. Anything missing stops the start with a message.
  See `.env.example` for the full list.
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

## Limitations

Read this before calling it "production ready"; nothing here claims that.

- **Media storage is a single-host Docker volume, not object storage.** It
  persists across container restarts/redeploys on the *same* Docker host,
  but does not survive migrating to a different host and does not scale
  beyond one host.
- **One machine.** No failover, no offsite copy of the backups, no monitoring
  or alerting. Backups and maintenance are commands somebody has to run
  ([operations-security.md](security/operations-security.md)).
- **HTTPS with your own certificate.** The hardened start expects a
  certificate; it does not obtain or renew one.
- **Whoever controls the machine controls the data.** Files on the host, the
  Docker socket and the schema owner's password are outside what the
  application can protect.
- **No deployment automation.** CI tests and scans every push
  ([security.md](security.md)). Starting a new version is manual
  (`docker compose ... build && up -d` on the target host).
