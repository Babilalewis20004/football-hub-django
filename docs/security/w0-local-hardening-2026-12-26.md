# W0 local deployment hardening — final report (W0-R2), 2026-12-26

Branch `security/w0-local-hardening`, based on `origin/main` at `517e78b`.
Committed locally on that branch at the W0-R2 checkpoint; not pushed or
merged. Host-specific findings, raw evidence, the environment change log and
the detailed register of unresolved risks are kept outside this repository.

Rounds: W0 (initial hardening), W0-R1 (corrected threat mapping and
verification), W0-R2 (approved changes: Redis authentication, database
credentials and least privilege, assistant configuration, CI key).

## Threat traceability

| ID | Threat | Status after W0-R2 |
|---|---|---|
| TM-01 | Session interception over insecure transport | **Mitigated for local and production-style deployments.** Every plain-HTTP port binds to loopback by default. Residual: no TLS anywhere in the stack yet. |
| TM-11 | Insecure service defaults and internal Redis trust | **Mitigated, with residuals.** Service defaults are hardened. Redis now requires authentication, with one ACL user per consumer limited to its key prefix and denied administrative commands. Residual: job-queue payload hardening (see "RQ serializer assessment"). |
| TM-12 | Secrets lifecycle and operator privilege | **Mitigated, with residuals.** `SECRET_KEY` lifecycle hardened. Every service password is a generated Compose secret file. The app no longer uses the database superuser: separate migrator and DML-only app roles. CI no longer carries a fixed key. |
| TM-17 | Assistant usage ledger deletion, cancellation and undercounting | **Open, W3.** No W0 change. The assistant is disabled and makes no provider calls. |

## TM-01: session interception over insecure transport

Unchanged in W0-R2.

| Change | Where |
|---|---|
| Dev `web` publishes `127.0.0.1:8000:8000`; it previously listened on all interfaces. | `docker-compose.override.yml` |
| Production `nginx` publishes `${NGINX_HTTP_BIND:-127.0.0.1}:80:80`. Binding to a routable address is an explicit opt-out, documented for use only once TLS terminates in front. | `docker-compose.prod.yml`, `.env.example`, `docs/docker.md` |

Re-verified in W0-R2: dev serves on `127.0.0.1:8000` only (200), and
production-style on `127.0.0.1:80` only (200). Postgres and Redis publish
no port in any Compose file.

## TM-11: insecure service defaults and internal Redis trust

### Service defaults

| Control | Services |
|---|---|
| `no-new-privileges:true` | all six (`postgres`, `redis`, `migrate`, `web`, `worker`, `nginx`) |
| `cap_drop: [ALL]` | all six |
| `cap_add`, at the minimum found by testing | `postgres`: CHOWN, DAC_OVERRIDE, FOWNER, SETGID, SETUID. `redis`: SETGID, SETUID. `nginx`: CHOWN, NET_BIND_SERVICE, SETGID, SETUID. `migrate`/`web`/`worker`: none. |
| `backend` network `internal: true` | `postgres`, `redis` and `migrate` are only on `backend`; `web`, `worker` and `nginx` also join `egress` |

Effective runtime state, re-read in W0-R2 from `docker inspect` and
`/proc/<pid>/status` on the dev and production-style stacks:

| Service | uid | Effective caps (pid 1) | NoNewPrivs | Networks | Published |
|---|---|---|---|---|---|
| postgres | 999 | none | 1 | backend | none |
| redis | 999 | none | 1 | backend | none |
| migrate (one-shot) | `appuser` | none (`cap_add` empty) | set | backend | none |
| web | 1000 | none | 1 | backend, egress | dev 127.0.0.1:8000; prod none |
| worker | 1000 | none | 1 | backend, egress | none |
| nginx (prod) | master 0, workers 101 | master: CHOWN, NET_BIND_SERVICE, SETGID, SETUID | 1 | backend, egress | 127.0.0.1:80 |

Postgres and Redis cannot reach the internet (outbound connection blocked).

### Redis authentication (changed in W0-R2)

`docker/redis/start.sh` starts Redis with this ACL configuration. The
configuration goes to `redis-server -` on stdin and carries only SHA-256
hashes of the passwords.

| User | Used by | Keys / channels | Commands |
|---|---|---|---|
| `default` | unauthenticated clients | none | **off**, `-@all` |
| `fh_channels` | `web` (Channels layer) | `~asgi*` | read, write, scripting, transactions; no `@dangerous`, `FUNCTION`, `SCRIPT FLUSH/KILL` |
| `fh_cache` | `web`, `worker` (Django cache) | `~fh:*` | read, write; no `@dangerous`, `FUNCTION`, `SCRIPT FLUSH/KILL` |
| `fh_rq` | `web`, `worker` (django-rq) | `~rq:*`, `&rq:*` | read, write, scripting, transactions, pub/sub on `rq:*`, `INFO`; no `@dangerous`, `FUNCTION`, `SCRIPT FLUSH/KILL` |
| `fh_ops` | healthcheck | metadata only | `PING`, `INFO`, `DBSIZE`, `SCAN`, `TYPE`, `TTL`, length commands, `BGSAVE`, `ACL WHOAMI/LOG`; no value reads |

Redis ACLs cannot be scoped to a logical database, so each user is scoped to
its consumer's key prefix. Settings pass each client its own username and
password as separate options, never in a URL, so Django's debug page masks
them (tested). Without passwords configured (native runs, CI), Redis
connections stay unauthenticated as before.

A gap found during W0-R2 verification was fixed: `FUNCTION LOAD/DELETE/
FLUSH` belong to `@write`, not `@dangerous`, so `fh_cache` could run them.
It now gets the same `-function -script|flush -script|kill` denial as the
other users. A regression test pins it.

Verification, on an isolated stack and then on the real dev stack (73
checks each):

| Check | Result |
|---|---|
| Unauthenticated `PING` / `GET` | `NOAUTH` |
| `AUTH default …` (disabled user) | `WRONGPASS` |
| Wrong password; another user's password | `WRONGPASS` |
| Correct password | `PONG` |
| Each app user on another consumer's prefix (`rq:*`, `asgi:*`, `fh:*`) or channel | `NOPERM` |
| `FLUSHALL`, `FLUSHDB`, `CONFIG`, `KEYS`, `ACL SETUSER/LIST`, `SHUTDOWN`, `MODULE`, `FUNCTION FLUSH/DELETE/LOAD`, `SCRIPT FLUSH`, `CLIENT KILL`, `MONITOR`, `BGSAVE`, `SWAPDB`, `MIGRATE`, for each of the three app users | `NOPERM` |
| `DEBUG`, for each app user | refused by the server before ACL evaluation (`enable-debug-command no`) |
| `fh_ops`: `GET`, `CONFIG SET`, `FLUSHALL`, `ACL SETUSER` | `NOPERM`; `DBSIZE` allowed |
| Synthetic functional test via Django clients | Channels direct and group messages delivered; cache set/get/add/incr/get_or_set/delete; an RQ job finished with the correct result; a failing job reached the failed registry |
| ACL denials caused by the application during the functional test | none (`ACL LOG` empty for that window) |

Pub/Sub isolation, checked separately at the W0-R2 commit checkpoint (85
checks, all passing; each command on a fresh connection):

| Check | Result |
|---|---|
| `SUBSCRIBE`, `SSUBSCRIBE`, `PUBLISH`, `SPUBLISH` by each app user on `rq:*`, `asgi*`, `fh:*`, keyspace-notification and unrelated channels | allowed only for `fh_rq` on `rq:*`; everything else `NOPERM` |
| `PSUBSCRIBE` with `rq:*`, `rq:pubsub:*`, `*`, `asgi*`, `fh:*`, `__key*` | allowed only for `fh_rq` with exactly `rq:*` |
| Delivery to an `fh_rq` subscriber | `fh_channels` and `fh_cache` cannot publish to it; `fh_rq` can, and the subscriber received only that message |
| RQ's own use | the worker is subscribed to its `rq:pubsub:<worker>` command channel |
| `PUBSUB CHANNELS` by `fh_channels` / `fh_cache` | `NOPERM` |

`channels_redis`' `RedisChannelLayer` stores messages in keys and does not
use Redis Pub/Sub, so `fh_channels` has no channel permissions at all.

**Existing data.** No Football Hub Redis data or queued jobs existed before
W0-R2; the first `redis` container was created during this round. Nothing
was discarded. The synthetic jobs were removed afterwards, leaving the queue
and failed registry empty.

### RQ serializer assessment (not changed)

RQ 3.1 uses its pickle-based default serializer. Since W0-R2, only `web`
and `worker`, which hold the `fh_rq` password, can write job data; before,
any process on `backend` could, with no credential. Moving to RQ's JSON
serializer is assessed below. The remaining hardening of the job queue is
tracked in the project's private security backlog.

JSON compatibility: the app enqueues two jobs,
`assistant.tasks.index_post_job(post_id: int)` and
`summarize_conversation_job(conversation_id: str)`. Both return a `str`, and
both use `Retry` (integer counts and interval lists). All of this
round-trips through `rq.serializers.JSONSerializer`.

Proposed migration (not executed: it needs a release with two worker
processes):

1. Add a second queue (for example `assistant`) with
   `'SERIALIZER': 'rq.serializers.JSONSerializer'` in `RQ_QUEUES`, served by
   its own worker process. An RQ worker has one serializer, so it cannot
   drain pickle and JSON queues together.
2. Point `assistant/tasks.py` at the new queue.
3. Keep the existing pickle worker on `default` until the queue and its
   scheduled, deferred and started registries are empty. Pickle jobs are
   never converted or dropped.
4. Retire the pickle worker and remove `default`, or set it to JSON once
   empty.

## TM-12: secrets lifecycle and operator privilege

### `SECRET_KEY`

Unchanged in W0-R2, except for the CI key (below). `config/secret_guard.py`
runs at settings import. It always rejects empty keys and published
placeholders, including quote-wrapped variants. With `DEBUG=False` it also
rejects `django-insecure-` keys and keys shorter than 50 characters or with
fewer than 5 distinct characters. Every `SECRET_KEY_FALLBACKS` entry goes
through the same checks. Errors never contain the key.

**CI dummy key (changed in W0-R2).** `.github/workflows/security.yml`
carried a fixed 73-character key, used by the `test`,
`django-security-checks` and `dast-zap` jobs. It was public, yet passed the
guard, so a copy-paste into a real deployment would have gone unnoticed.
Now each of those jobs generates a random key per run
(`secrets.token_urlsafe(50)`), masks it in the log (`::add-mask::`) and
exports it through `$GITHUB_ENV`. The old literal is on the guard's
placeholder list, so it is refused everywhere, even with `DEBUG=True`. A
test fails if any workflow sets a literal `SECRET_KEY`. No scanner job was
changed.

### Service credentials (changed in W0-R2)

Every database and Redis password is a Compose secret: a file in
`./.secrets`, which git and Docker builds both ignore. Each file is mounted
read-only at `/run/secrets/<name>`, and only into the services that use it.
`docker/init_local_secrets.py` generates each value with
`secrets.token_urlsafe(32)`. It never overwrites an existing file and never
prints a value.

| Secret | Mounted into |
|---|---|
| `postgres_admin_password` | `postgres` only |
| `postgres_migrator_password` | `postgres`, `migrate` |
| `postgres_app_password` | `postgres`, `web`, `worker` |
| `redis_channels_password` | `redis`, `web` |
| `redis_cache_password`, `redis_rq_password` | `redis`, `web`, `worker` |
| `redis_ops_password` | `redis` |

- The dev source mount (`.:/app`) would otherwise show `./.secrets` to the
  app containers. A tmpfs over `/app/.secrets` masks it (root-owned, `0700`;
  `appuser` cannot list it).
- `DB_PASSWORD_FILE` and `REDIS_*_PASSWORD_FILE` are read by
  `config/settings.py`; the file wins over a plain value.
- `.env` no longer holds a database password; the former published example
  value is retired.

Exposure checks (counts only; no value was printed). The seven service
passwords were checked on the isolated, dev and production-style stacks;
`SECRET_KEY` was checked on the dev stack at the commit checkpoint:

| Location | Service passwords (`./.secrets`) | `SECRET_KEY` (from `.env`) |
|---|---|---|
| Process argument lists, every container | 0 | 0 |
| Process environments | 0 | **present** in the app processes (3 in `web`, 2 in `worker`); 0 in `postgres`, `redis` |
| `docker inspect` (environment, command, labels), running and exited containers | 0 | **present** once in each of `web`, `worker`, `migrate` (`Config.Env`); 0 in `postgres`, `redis` |
| Container logs, including the one-shot `migrate` | 0 | 0 |
| Image history and full image filesystem | 0 | 0; the image's only `.env`-like file is `.env.example` |

Correction to the first W0-R2 report: its exposure table said "0" for
process environments and `docker inspect` without saying that only the
`./.secrets` values had been searched. `SECRET_KEY` still reaches the app
containers through `env_file`, as before W0, so anyone who can run
`docker inspect` on the host, or read `/proc/<pid>/environ` inside an app
container, can read it. It never appears in a command line, a log or the
image. Moving it to a Compose secret (`SECRET_KEY_FILE`) is listed under
"Remaining risks".

The comparison itself reads each value from its file (`grep -f`, or stdin
into the container), so no value appeared in a host command line either.

### Database credential rotation

The prepared rotation script from W0-R1 was inspected and superseded rather
than run: containers now read passwords from secret files, so rotating a
value in `.env` would have had no effect. Before acting, the state was
checked: no Football Hub database volume or initialised cluster existed.
The real dev volume was therefore initialised fresh with the generated
secrets. No database, volume or role was deleted, recreated or reset.

Verified over TCP from another container on `backend` (pg_hba
`scram-sha-256`):

| Login | Result |
|---|---|
| Superuser, app and migrator with their current secret | accepted |
| Each of the three with the retired `.env` placeholder | rejected (`password authentication failed`) |
| Each with a wrong password, or with another role's password | rejected |
| Superuser with an empty password | rejected |
| Stored verifiers | `SCRAM-SHA-256` for both application roles |

`docs/docker.md` ("Credentials") documents rotation in place:
`ALTER ROLE … PASSWORD` from the mounted file, with `log_statement` off.

### Database least privilege (changed in W0-R2)

| Role | Attributes | Privileges | Used by |
|---|---|---|---|
| `$POSTGRES_USER` | superuser | everything | initialisation only (`postgres` container) |
| `football_hub_migrator` | `NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`, no memberships | `CONNECT`; `USAGE, CREATE` on schema `public`; owns every table | one-shot `migrate` service |
| `football_hub_app` | same | `CONNECT`; `USAGE` on `public`; `SELECT/INSERT/UPDATE/DELETE` on tables and `USAGE/SELECT` on sequences, through default privileges | `web`, `worker` |

`PUBLIC` loses its default `CONNECT`/`TEMP` on the database and `CREATE`
on `public`. pgvector is not a trusted extension, so the init script
(`docker/postgres/initdb/10-football-hub-roles.sh`) creates it as the
superuser. Migration `assistant.0001`'s `CREATE EXTENSION IF NOT EXISTS
vector` then succeeds as the migrator, with no privilege needed. Django
migrations ran cleanly as the migrator (63 applied, 31 tables), and `web`
and `worker` start only after `migrate` exits 0.

**Migration gate**, verified at the commit checkpoint on throwaway Compose
projects:

| Scenario | `docker compose up` | `web` / `worker` |
|---|---|---|
| Fresh deploy; `migrate` fails with a real error (permission denied creating tables) | exit 1, `service "migrate" didn't complete successfully` | `Created`, never started |
| Fresh deploy; `migrate` exits 3 | exit 1 | `Created`, never started |
| Same project after the cause is fixed | exit 0 | started, healthy |
| Redeploy that recreates `web`/`worker` (new image or `--force-recreate`) while `migrate` fails | exit 1 | old containers replaced; new ones `not started: condition "service_completed_successfully" … not met`. New code never runs against an un-migrated schema; the app is down until the migration is fixed. |
| Redeploy in which only `migrate` changes, and it fails | exit 1 | existing containers left running unchanged |

`docker compose up --no-deps` bypasses the gate by design; it is an
explicit operator action.

Tested on an isolated database first, then on the real dev database (52
checks each, all passing):

| Role | Allowed (rolled back) | Denied (`InsufficientPrivilege`) |
|---|---|---|
| app | `SELECT`, `INSERT`, `UPDATE`, `DELETE` on application tables; DML on all 31 tables and all sequences | `CREATE TABLE`, `CREATE TEMP TABLE`, `CREATE SCHEMA`, `CREATE INDEX`, `CREATE FUNCTION`, `ALTER`/`DROP`/`TRUNCATE` on application tables, `CREATE EXTENSION` (trusted and untrusted), `CREATE ROLE`, `CREATE DATABASE`, `ALTER SYSTEM`, `SET ROLE` to the migrator, reading `pg_authid`, `COPY … TO PROGRAM`, `pg_read_file`, server-side `lo_import`; `GRANT` on a table it doesn't own is a warning-only no-op (ACL unchanged) |
| migrator | `CREATE TABLE`, `ALTER` on its own tables | `CREATE EXTENSION`, `CREATE SCHEMA`, `CREATE ROLE`, `CREATE DATABASE`, `ALTER SYSTEM`, `SET ROLE` to app or superuser, reading `pg_authid`, `COPY … TO PROGRAM`, `pg_read_file` |

**Existing clusters.** The init script runs only on an empty data
directory. A database created before W0-R2 would need both roles created
and ownership of every table and sequence transferred to the migrator.
That is a data-ownership migration, so it requires separate approval. None
existed, so none was performed; `docs/docker.md` warns against deleting the
volume to get past it.

**Developer impact.** The app role cannot create a test database, so the
test suite no longer runs inside the `web` container. The docs now point to
the CI-style throwaway database. `docker compose exec web python manage.py
migrate` now fails by design; the docs use `docker compose run --rm
migrate`. Rebuilds build all three app images, because a stale `migrate`
image would skip migrations.

## Assistant configuration (TM-17 context)

- Load-test mode is disabled for normal development:
  `ASSISTANT_ALLOW_LOADTEST_MODEL=False` and no model configured, alongside
  `ASSISTANT_ENABLED=False` and `ASSISTANT_STAFF_ONLY=True`. The shipped
  `.env.example` already had these defaults.
- No external model-provider requests: no model, fallback or embedding
  model is set, and no provider API key exists in any container. Every
  assistant endpoint returns 404 for a staff user, and `web` and `worker`
  held no outbound connections to port 443 during and after the probe.
- No conversations or queued assistant jobs existed. Nothing was deleted.
- No paid AI provider was enabled.

## TM-17: assistant usage ledger (open, W3)

No W0 change. The app no longer runs as a database superuser, but the
ledger's integrity, cancellation and accounting controls are W3 scope. The
W3 analysis is tracked in the project's private security backlog.

## Tests

`config/test_w0_hardening.py`: 71 tests (224 subtests), no database needed.

| Class | Tests |
|---|---|
| `TM01TransportExposureTests` | 5 |
| `TM11ServiceDefaultsTests` | 10 |
| `TM11RedisAuthenticationTests` | 10 |
| `TM11RedisClientCredentialTests` | 4 |
| `TM12SecretKeyGuardTests` | 12 |
| `TM12SecretKeyFallbackTests` | 6 |
| `TM12SecretFileHygieneTests` | 4 |
| `TM12ComposeSecretTests` | 9 |
| `TM12DatabaseRoleTests` | 7 |
| `AssistantShippedConfigurationTests` | 4 |

These pin the configuration. The live behaviour (refused logins, denied
commands, secret exposure) was verified against running stacks, as reported
above, and is not part of the unit suite.

Isolated environment: its own Compose project, with a throwaway
`pgvector/pgvector:pg16` database on tmpfs, an internal-only network (no
internet, no host ports) and generated secrets. No `.env` is used,
`REDIS_URL` is unset (as in CI) and `DEBUG=False`. At the commit
checkpoint, each commit's image was built from exactly that commit's tree
(`git archive`), not from the working directory.

| Run | Result |
|---|---|
| W0 security tests, per commit (SECRET_KEY guard / Compose hardening / CI key) | 22 / 69 / 71 passed, 0 skipped, 0 failed |
| `manage.py check`, per commit | one warning each, the existing `ckeditor.W001` (dependency notice, not introduced by W0) |
| Full regression suite, final tree | **478 passed, 0 skipped, 0 failed** (407 existing + 71 W0), 264 subtests, 630 s; one warning, the existing django-ckeditor `JS()` deprecation |

## Scans and checks

| Check | Result |
|---|---|
| Gitleaks v8.30.1 (the CI version), W0 commits, redacted | no leaks (all 4 commits scanned) |
| Gitleaks, full history (`--all`) | no leaks; 55 commits reported scanned of 56 non-merge commits |
| Gitleaks, the final tree exported with `git archive` (`.env` and `.secrets` are not in it) | no leaks |
| `git diff --check` over the W0 range | clean |
| Staged content reviewed for credentials, local machine details and exploit-level detail of unresolved issues | none; the detailed residual-risk register stays outside the repository |
| Shell scripts executed in Linux containers | LF line endings, enforced by the new `.gitattributes` |

## Remaining risks

| Risk | TM | Owner action |
|---|---|---|
| Job-queue payload hardening (JSON serializer migration and further controls) | TM-11 | Planned follow-up; details in the private backlog. |
| No TLS (HTTP, Redis, Postgres); `Secure` cookie flags off | TM-01, TM-11 | Before any non-loopback deployment. |
| Usage-ledger integrity and accounting | TM-17 | W3. |
| `SECRET_KEY` still reaches the app containers through `env_file`: visible in `docker inspect` and the app processes' environment, never in argv, logs or the image | TM-12 | Follow-up: deliver it as a Compose secret (`SECRET_KEY_FILE`), copying the current value so sessions survive. |
| Superuser password stays mounted in the `postgres` container after initialisation | TM-12 | Optional: unmount it after the first start. |
| Existing pre-W0-R2 databases need an ownership migration | TM-12 | Separate approval if one ever appears. |
| RQ retries need a scheduler the worker doesn't run | — | Reliability fix, outside W0. |

## Files changed

| File | Change |
|---|---|
| `docker-compose.yml` | Hardening (W0); Compose secrets, Redis ACL start script, one-shot `migrate` service, app/migrator database roles, init script mount (W0-R2) |
| `docker-compose.override.yml` | Loopback port, `.git` read-only (W0); `migrate` dev mounts, tmpfs mask over `/app/.secrets` (W0-R2) |
| `docker-compose.prod.yml` | `nginx` loopback-by-default port, `no-new-privileges`, minimal capabilities, `egress` |
| `docker/entrypoint.sh` | `DB_PASSWORD_FILE` support; migrates only when `DJANGO_MIGRATE=1` |
| `docker/redis/start.sh` (new) | Redis ACL users, hashed passwords on stdin, authenticated healthcheck |
| `docker/postgres/initdb/10-football-hub-roles.sh` (new) | Migrator and app roles, grants, pgvector |
| `docker/init_local_secrets.py` (new) | Generates `./.secrets` without printing or overwriting |
| `config/secret_guard.py` (new) | `SECRET_KEY` and fallback validation; retired CI key listed |
| `config/settings.py` | Guard; `SECRET_KEY_FALLBACKS`; `*_FILE` secrets; per-consumer Redis credentials |
| `config/test_w0_hardening.py` (new) | 71 regression tests |
| `.github/workflows/security.yml` | Per-run masked `SECRET_KEY` instead of a fixed literal |
| `.env.example` | Empty secrets; no database password; credential notes; `NGINX_HTTP_BIND` |
| `.gitignore`, `.dockerignore` | `.env` variants at any depth; `.secrets/` |
| `.gitattributes` (new) | `*.sh` checked out with LF |
| `docs/docker.md`, `docs/deployment.md`, `README.md`, `docs/architecture/system-architecture.md` | Credentials, migrations, rebuild, tests and troubleshooting updated for the new setup |
| `docs/security/w0-local-hardening-2026-12-26.md` (new) | This report |
