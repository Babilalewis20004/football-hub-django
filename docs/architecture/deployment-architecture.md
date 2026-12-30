# Deployment Architecture

Football Hub runs with Docker Compose on one machine. This page explains how
the parts fit together; [docs/docker.md](../docker.md) has the commands and
[operations-security.md](../security/operations-security.md) the running of it.
There is no deployment automation: CI scans and tests
([docs/security.md](../security.md)), and starting it is a manual step.

## Current Docker architecture

There are two ways to start it, from the same image:

| | Local demo | Hardened start |
|---|---|---|
| Files | `docker-compose.yml` + `docker-compose.override.yml` (plain `docker compose up`) | `docker-compose.yml` + `docker-compose.prod.yml` + `docker-compose.secrets.yml` + `docker-compose.tls.yml` |
| Address | `http://localhost:8000`, on `127.0.0.1` only | `https://<host>`, on `127.0.0.1` unless `NGINX_HTTPS_BIND` says otherwise; port 80 only redirects |
| Server | `manage.py runserver` on the mounted source | Daphne from the built image, behind Nginx |
| Cookies, HSTS | Without `Secure`, no HSTS | `Secure`, HSTS |
| Containers | Source mounted, `.env` and `./.secrets` hidden from them | Read-only root filesystem, no source mount |
| Missing or unsafe setting | Authenticator keys are required here too | Refuses to start and names it |

The hardened files only work together: with one of them left out, the
containers stop before they serve anything and say what is missing.

```text
                         this machine, 127.0.0.1
                                   |
                     +-------------+-------------+
                     | nginx (:443; :80 redirects)|      hardened start only;
                     | docker/nginx/tls.conf      |      in the local demo web
                     +------+-------------+------+       publishes :8000 itself
                            |             |
             everything, also /media/     | a file, once web has
             and WebSockets |             | allowed it (X-Accel-Redirect)
                            v             v
                     +-------------+   media_data
                     | web         |   (volume)
                     | Daphne      |
                     +--+-------+--+
                        |       |
            football_hub_app    | three Redis accounts
                        |       |
                        v       v
   +---------+     +----------+  +---------+     +-----------------------+
   | migrate |---->| postgres |  | redis   |<----| worker                |
   | (once)  |     | pgvector |  | (ACLs)  |     | rqworker fh_jobs      |
   +---------+     +----------+  +---------+     | indexing, summaries,  |
   +---------+          ^   ^                    | announcements         |
   | ops     |----------+   +--------------------|                       |
   | (on     |  football_hub_migrator            +-----------------------+
   | request)|
   +---------+
```

- **`migrate`** applies migrations and roles as the owner of the tables, once,
  and exits. `web` and `worker` start only if it succeeded.
- **`web`** serves pages, WebSockets and the assistant's stream. Its database
  role can read and write rows, but not change the schema or the protected
  records.
- **`worker`** runs background jobs from the queue `fh_jobs`: JSON messages
  naming one of a few known functions (`core/jobs.py`). It has the Telegram
  token and no authenticator keys or `SECRET_KEY`.
- **`ops`** starts on request only, for what the running site may not do:
  retention, key rotation, rollback.
- **`postgres` and `redis`** are on an internal network without a route to the
  internet and publish no port. Only `web`, `worker` and `nginx` are also on
  the outgoing network.

**Why Nginx:** it ends TLS, limits request sizes and rates before Django sees
them, and sends uploaded files after Django has decided who may see them.
Static files come from WhiteNoise inside `web`.

**Why Redis is needed** as soon as there is more than one process: it carries
chat messages between them, the counters for limits, and the job queue.
Without `REDIS_URL` (native development, CI) an in-process substitute is used
and there is no job queue.

**ASGI server:** `python -m config.daphne_server`, which is Daphne with an
access log that masks one-time links. `gunicorn` is still in
`requirements.txt` but nothing starts it.

**Before anything serves:** `docker/entrypoint.sh` waits for the database, runs
`manage.py preflight` (settings, migrations and authenticator keys must fit
together), collects static files and then starts the server or the worker.

### Future infrastructure recommendations (not implemented)

These are explicitly **not** part of the current implementation — listed
so they aren't mistaken for gaps, and to distinguish "not needed for this
scope" from "not done". Running on several hosts is what the managed platforms
in [../deployment/aws.md](../deployment/aws.md) and
[../deployment/gcp.md](../deployment/gcp.md) are for; those guides deploy the
same image and have not been tried with this release.

- **Object storage for media** (S3-compatible) — would remove the
  single-host limitation on uploads; explicitly out of scope per this
  task's constraints, not attempted.
- **CD (deployment automation)** — `.github/workflows/security.yml` covers
  CI security scanning (see [docs/security.md](../security.md)) but there is
  still no automated build/push/deploy job; deployment remains manual.
- **Multi-host orchestration** (Kubernetes, Swarm, ECS, etc.) — this setup
  is single-host Docker Compose by design; out of scope.
- **A real application health endpoint** — the current `web` healthcheck
  is a bare TCP connect (see docs/docker.md), not an app-level readiness
  check (e.g. verifying DB connectivity from inside the view). Adding one
  would be an application code change, not a Docker config change, and
  wasn't made here to avoid inventing an API the codebase doesn't already
  have.

## Database

- **PostgreSQL only**, with the pgvector extension. `DB_NAME`, `DB_USER`, `DB_PASSWORD` (or `DB_PASSWORD_FILE`), `DB_HOST` and `DB_PORT` have no defaults: the app does not start without them.
- Compose creates two roles: `football_hub_migrator` owns the tables, `football_hub_app` runs the site. The bootstrap superuser is used only to initialise an empty volume.
- In the hardened start the connection is encrypted (`DB_SSLMODE=require`) with a key made on the database's own volume. The certificate is not verified, so this protects against reading along, not against an impostor inside the Docker network. For a database on another machine set `DB_SSLMODE=verify-full` and give libpq the issuer's certificate in `PGSSLROOTCERT`.

## Redis

- **Optional, environment-driven.** `REDIS_URL` is set by Compose. Database 0 carries the channel layer, 1 the cache and 2 the job queue, each with its own Redis account that can only touch its own keys (`docker/redis/start.sh`).
- Its data is temporary by design. What must not be lost is in PostgreSQL: a job whose queue entry disappears is queued again from there (`core/outbox.py`, `manage.py run_maintenance`).

## Environment variables (from `.env.example` — the authoritative list of what this app expects)

| Variable | Required? | Default | Purpose |
|---|---|---|---|
| `SECRET_KEY` | Yes (no default) | — | Django cryptographic signing key. The assistant derives its hidden prompt marker and its rollout groups from it |
| `DEBUG` | No | `False` | Debug pages. The hardened start refuses it |
| `PRODUCTION` | No | on unless `DEBUG` is on | Expects HTTPS and makes the safe values below the defaults; an unsafe one stops the start. `docker-compose.override.yml` sets `False` for the local demo |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` | Yes (no defaults) | — | PostgreSQL connection. Compose sets the user itself and takes the password from `./.secrets` |
| `POSTGRES_DB`, `POSTGRES_USER` | With Compose | `football_blog`, `postgres` in `.env.example` | Database and bootstrap superuser that the Postgres container creates. `POSTGRES_DB` must match `DB_NAME` |
| `ALLOWED_HOSTS` | No | `127.0.0.1,localhost` | Comma-separated host allowlist |
| `REDIS_URL` | No | `""` (empty → in-memory channel layer) | Channels channel layer backend |
| `SECURE_SSL_REDIRECT` | No | follows `PRODUCTION` | Force HTTPS redirect |
| `SESSION_COOKIE_SECURE` | No | follows `PRODUCTION` | HTTPS-only session cookie |
| `CSRF_COOKIE_SECURE` | No | follows `PRODUCTION` | HTTPS-only CSRF cookie |
| `SECURE_HSTS_SECONDS` | No | `300` with `PRODUCTION`, else `0` | HSTS header duration |
| `CSP_ENFORCE` | No | on unless `DEBUG` is on | `False` only reports, in the local profile |
| `MFA_SEED_KEYS_FILE`, `MFA_CODE_PEPPERS_FILE` | Yes, unless `DEBUG` and `MFA_ALLOW_PLAINTEXT` are on | set by Compose | Keys for authenticator secrets, see [mfa-key-management.md](../security/mfa-key-management.md) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID` | No | `""` (empty → integration disabled) | Telegram publish announcements |
| `EMAIL_BACKEND` | No | discards mail (`DEBUG`: prints it) | Password-reset email delivery |
| `ACCOUNT_EMAIL_ORIGIN` | For links in mail and announcements | `""` (local demo: `http://localhost:8000`) | The site's own address. Links are never built from a request |
| `DEFAULT_FROM_EMAIL` | No | `noreply@footballhub.local` | From-address for outgoing email |
| `LOGIN_MAX_FAILED_ATTEMPTS` | No | `5` | Per-account failures that lock the account name |
| `LOGIN_FAILURE_WINDOW_MINUTES` | No | `15` | Window those failures must fall in |
| `LOGIN_LOCKOUT_MINUTES` | No | `2` | First lockout; doubles on each further lockout |
| `LOGIN_LOCKOUT_MAX_MINUTES` | No | `30` | Cap on an escalated lockout |
| `LOGIN_LOCKOUT_RESET_HOURS` | No | `24` | Lockout-free period after which escalation resets |
| `LOGIN_SOURCE_MAX_FAILURES` | No | `20` | Failures from one client address (IPv6: /64) that block it |
| `LOGIN_SOURCE_WINDOW_MINUTES`, `LOGIN_SOURCE_LOCKOUT_MINUTES` | No | `15`, `15` | Per-source window and block duration |
| `WEBSOCKET_REVALIDATE_SECONDS` | No | `30` | Longest an open chat socket works after its session is revoked, if the immediate revocation event is missed |
| `LOGIN_CAPTCHA_AFTER_ATTEMPTS` | No | `2` | Progressive CAPTCHA threshold |
| `SESSION_INACTIVITY_TIMEOUT` | No | `300` (5 min) | Session auto-logout window |
| `CSP_VIOLATION_REPORT_PATH` | No | `/csp-report/` | CSP report-collection endpoint |
| `CLIENT_IP_HEADER` | No | `""` (use `REMOTE_ADDR`) | `request.META` key holding the client IP set by *your* proxy. `docker-compose.prod.yml` sets `HTTP_X_REAL_IP`. Never point it at `X-Forwarded-For`. |
| `TRUSTED_PROXY_IPS` | With `CLIENT_IP_HEADER` | `""` | Comma-separated addresses, CIDR ranges or host names of the proxies `CLIENT_IP_HEADER` is accepted from. `docker-compose.prod.yml` sets `nginx`. |
| `LOG_MAX_BYTES`, `LOG_BACKUP_COUNT` | No | `10485760`, `5` | Size-based rotation for each log file |
| `LOGIN_ATTEMPT_RETENTION_DAYS`, `CHAT_RETENTION_DAYS`, `ASSISTANT_RETENTION_DAYS` | No | `180`, `0`, `0` (0 = keep) | What the owner's retention commands offer to delete |
| `ASSISTANT_ENABLED` | No | `False` | Master switch; every `/assistant/` endpoint 404s while off |
| `ASSISTANT_MODEL`, `ASSISTANT_FALLBACK_MODEL` | Yes when enabled | `""` | PydanticAI `"<provider>:<model>"` ids, plus that provider's key (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`) or `OLLAMA_BASE_URL` for a local Ollama server |
| `ASSISTANT_EMBEDDING_MODEL`, `ASSISTANT_EMBEDDING_DIMS` | No | `""`, `1536` | Article indexing; blank disables search. Dims must be 1536 (`assistant.E001`) |
| `ASSISTANT_STAFF_ONLY`, `ASSISTANT_ROLLOUT_PERCENT` | No | `True`, `100` | Who sees the assistant |
| `ASSISTANT_RATE_LIMIT_PER_MINUTE`, `ASSISTANT_RATE_LIMIT_PER_DAY`, `ASSISTANT_DAILY_TOKEN_BUDGET`, `ASSISTANT_TURN_TOKEN_LIMIT`, `ASSISTANT_MAX_OUTPUT_TOKENS`, `ASSISTANT_MAX_INPUT_CHARS` | No | `10`, `100`, `100000`, `20000`, `800`, `2000` | Per-user and per-turn limits |
| `ASSISTANT_MONTHLY_BUDGET_USD`, `ASSISTANT_INPUT_PRICE_PER_MTOK`, `ASSISTANT_OUTPUT_PRICE_PER_MTOK` | No | `50`, `0`, `0` | Site-wide spend cap; prices override PydanticAI's price table |
| `ASSISTANT_LINK_ALLOWED_HOSTS` | No | `""` | Extra hosts the assistant may link to |
| `ASSISTANT_ALLOW_LOADTEST_MODEL` | No | `False` | Permits the offline `loadtest:stream` model; never enable in production |
| `ASSISTANT_ALLOW_ZERO_PRICE` | No | `False` | Permits a model without a known price, such as a local one or the offline model. Leave it off with any paid provider |

`SECRET_KEY` and the five `DB_*` variables have no defaults in code — the application will refuse to start without them. The table lists the ones that matter for a deployment; [`.env.example`](../../.env.example) documents every one.

## Health checks and startup

- `web` counts as healthy when its port answers. There is no health URL in the application. `postgres` and `redis` have their own checks.
- A start that is refused leaves the reason in the container's log (`docker compose logs web`): the failed check with its code, or the line starting with `entrypoint:`.

## Secrets management

Passwords and keys are files in `./.secrets`, made by `python docker/init_local_secrets.py` and mounted only into the services that need them (`/run/secrets/<name>`). `.env` holds ordinary settings; Compose reads it and hands each service only the ones listed for it. Both are ignored by git and by the image build. No external secret store is used. Rotation is in [docs/docker.md](../docker.md).
