# Operations security guide

What an operator needs to run Football Hub securely after the consolidated
security remediation: limits, keys, retention, backups, failure behaviour and
upgrade steps. Names in the tables are Django settings. Those listed in
`.env.example` can also be set from the environment; the rest are set in
`config/settings.py` (the code falls back to the default shown). *Code
constant* means a module constant.

## 1. Input and resource limits

| Surface | Limit | Setting / where |
|---|---|---|
| Request body | 8 MB, else 413; a body that does not state its length is refused (411) | `client_max_body_size`, docker/nginx/default.conf; `MAX_REQUEST_BYTES` in the application (`core/request_limits.py`) |
| General request rate (nginx, per IP) | 20 r/s, burst | `limit_req_zone fh_general` |
| Credential and token-link pages (nginx, per IP) | 10 r/min | `limit_req_zone fh_auth` |
| Concurrent connections (nginx, per IP) | 50 | `limit_conn fh_conn` |
| Rate-limited response | 429 | `limit_req_status` |
| Image requests (nginx, per IP) | 50 r/s, burst | `limit_req_zone fh_media` |
| Image upload, on the site and in the admin alike | 5 MB, 4096 px per side, 16 Mpx; re-encoded, metadata stripped; JPEG/PNG/GIF/WebP only; one at a time per process, waiting at most 20 s | `IMAGE_UPLOAD_MAX_BYTES`, `IMAGE_UPLOAD_MAX_DIMENSION`, `IMAGE_UPLOAD_MAX_PIXELS`; *code constant* `core.media.WAIT_SECONDS` |
| Profile pictures (per account) | 20 / hour | *code constant* `users.views.AVATARS_PER_HOUR` |
| Uploaded images | the application decides who may see one (`blog/views/media.py`), nginx then sends it: image extensions only, `nosniff`, sandbox CSP; everything else is 404 | `MEDIA_ACCEL_REDIRECT`, default.conf |
| Comment length | 2000 chars | `COMMENT_MAX_CHARS` |
| Comment rate (per user, database-counted) | 10 per 600 s | `COMMENT_RATE_LIMIT`, `COMMENT_RATE_WINDOW` |
| Comments per page | 50 | `COMMENTS_PER_PAGE` |
| Article lists (home, search, category, tag, author, saved, dashboards) | 12 per page | *code constant* `blog.paging.PAGE_SIZE` |
| Editor board | 30 articles per column | *code constant* `BOARD_COLUMN_LIMIT` |
| Tags of an article | 30, of at most 80 chars each | *code constants* `blog.forms.MAX_TAGS`, `TAG_MAX_CHARS` |
| Text of an article | 200,000 chars with its HTML tags, 10,000 elements (paragraphs, links, table cells ...), 100 levels of nesting; the summary and the search description 2000 chars each. A text beyond the last two limits that got into the database another way is not shown, only a notice; an editor can still unpublish or simplify it | *code constants* `blog.forms.TEXT_LIMITS`, `blog.sanitize.MAX_ELEMENTS`, `MAX_DEPTH` |
| Sitemap | 500 addresses per file, with an index | *code constant* `SITEMAP_PAGE_SIZE` |
| Likes and bookmarks (per account) | 60 / minute | `ENGAGEMENT_RATE_LIMIT_PER_MINUTE` |
| View counter | published articles only, once per visitor and article in 30 minutes | *code constant* `VIEW_WINDOW_SECONDS` |
| Profile text, feedback text | 2000 and 4000 chars | form fields |
| CSP reports | 16 KiB, else 413; anything that is not a report is ignored with 204; logged as a few short fields, never as received | *code constant* `CSP_REPORT_MAX_BYTES` |
| Editor feedback | 2000 chars | *code constant* `blog.workflow.FEEDBACK_MAX_CHARS` |
| Search query | 100 chars | *code constant* `SEARCH_QUERY_MAX_CHARS` |
| Feedback form (per IP) | 10 / hour | `FEEDBACK_RATE_LIMIT_PER_HOUR` |
| Newsletter subscribe (per IP; same reply whether or not already subscribed) | 5 / hour | `SUBSCRIBE_RATE_LIMIT_PER_HOUR` |
| WebSocket message (Daphne) | 64 KiB message and frame | `WEBSOCKET_MAX_MESSAGE_BYTES` (docker/entrypoint.sh) |
| WebSocket chat message | 4000 chars; binary or oversized frames close the socket | *code constant* `CHAT_MESSAGE_MAX_CHARS` |
| WebSocket frame rate | 20 per 10 s and socket, 60 messages per minute and account, then the socket closes | *code constants* `MESSAGE_RATE_LIMIT`, `ACCOUNT_MESSAGE_LIMIT` |
| WebSockets per user | 10 (close code 4429 beyond); without Redis 3 per user and 200 in total per process | `WEBSOCKET_MAX_PER_USER`, `WEBSOCKET_DEGRADED_MAX_PER_USER`, `WEBSOCKET_DEGRADED_MAX_TOTAL` |
| Registration (per client network, database-counted) | 20 / hour | `REGISTER_MAX_PER_SOURCE`, `REGISTER_WINDOW_MINUTES` |
| Search (per IP) | 120 / minute | `SEARCH_RATE_LIMIT_PER_MINUTE` |
| Socket revalidation (role, MFA or chat access revoked) | 30 s | `WEBSOCKET_REVALIDATE_SECONDS` |
| Chat history per request | 500 messages | *code constant* `CHAT_HISTORY_LIMIT` |
| Support inbox | 200 chats | *code constant* `INBOX_LIMIT` |
| Preview of a chat nobody has taken yet | 80 chars | *code constant* `PREVIEW_CHARS` |
| Assistant | per-minute and per-day questions, daily tokens, monthly USD cap, concurrent turns, handoffs per day | `ASSISTANT_*` (section 4) |
| Assistant lists | newest 50 conversations, newest 200 messages of one | *code constants* |
| DB statement timeout (web/worker) | 30 s (0 for `migrate` and `ops`) | `DB_STATEMENT_TIMEOUT_MS` |
| Redis socket timeouts | 5 s | `REDIS_CACHE_SOCKET_TIMEOUT`, `REDIS_RQ_SOCKET_TIMEOUT` |
| Telegram API | 5 s connect / 10 s read | *code constant* |
| Processes and memory of each container | `pids_limit`, `mem_limit` | docker-compose.yml |

The numbers are starting values for a small site, not measurements. nginx's
limits apply in the hardened start only; the application's own apply always.

## 2. Hosts, origins, TLS and cookies

* **Safe unless told otherwise.** `PRODUCTION` is on by itself when `DEBUG` is
  off. With it, HTTPS redirects, `Secure` cookies, HSTS and an enforced CSP are
  the defaults, and the application refuses to start if one of them has been
  switched off or the HTTPS origin, a key file or a trusted proxy header is
  missing (`core.E020` to `core.E027`, `users.E010` ff.). Each message says
  what to do. The check runs in `docker/entrypoint.sh` (`manage.py preflight`)
  and again when `config.asgi` or `config.wsgi` is loaded.
* `PRODUCTION=False` is for one machine over plain HTTP. The local demo sets
  it by name, and warns (`core.W020`, `core.W021`) if `ALLOWED_HOSTS` lists any
  other host.
* `ALLOWED_HOSTS` must list real host names; `*` is a deploy-check error
  (`core.E001`).
* `CSRF_TRUSTED_ORIGINS`: exact `https://` origins only (`core.E002`/`E003`).
* `USE_X_FORWARDED_HOST` stays False (`core.E004`).
* TLS: `docker-compose.tls.yml` serves `docker/nginx/tls.conf`, which is
  *generated* from default.conf (`python docker/nginx/build_tls_conf.py`; a
  test fails if it is stale). How to start it: [docker.md](../docker.md#hardened-start).
* HSTS is sent on HTTPS responses only and starts at 300 s. Set
  `SECURE_HSTS_SECONDS=31536000` once HTTPS is known to work, and
  `SECURE_HSTS_INCLUDE_SUBDOMAINS` / `SECURE_HSTS_PRELOAD` only after confirming
  that every subdomain serves HTTPS. Browsers apply it to every port of the
  host name.
* CSP is enforced in both starts. `CSP_ENFORCE=False` makes the local demo
  report only, for work on the policy; the hardened start refuses it. Files
  from public CDNs are pinned to one version and an integrity hash
  (`templates/base.html`), and the policy names those files, not the CDN hosts.
* Pages for a signed-in visitor are sent with `Cache-Control: private,
  no-store`; so are uploaded images that are not public.
* `Permissions-Policy` is sent on every response.

## 3. Secrets and keys

| Secret | Source | Held by | Rotation |
|---|---|---|---|
| Django `SECRET_KEY` | `SECRET_KEY_FILE` (hardened start) or `.env` | `web` | add the old key to `SECRET_KEY_FALLBACKS`, deploy, remove after the session lifetime |
| MFA seed keys, recovery-code peppers | `MFA_SEED_KEYS_FILE`, `MFA_CODE_PEPPERS_FILE` | `web`, `ops` | [mfa-key-management.md](mfa-key-management.md), section 3 |
| PostgreSQL, Redis | `.secrets/*` via Compose secrets | see the table in [docker.md](../docker.md#credentials) | same document, "Rotating a password" |
| AI provider, Telegram, mail | `.env`, or a file through `*_FILE` | `web` and `worker`; `worker`; `web` | at the provider first, then here, then recreate the containers that hold it |

A key that may have been seen by somebody else is revoked where it was issued
(provider console, BotFather, mail service) before it is replaced here: the
old one works until then.

`worker`, `migrate` and `ops` have no `SECRET_KEY` of the site. They use a
random one of their own, and commands that sign something for a visitor
(enrollment codes, reset links) refuse to run there.

Authenticator secrets are always stored encrypted, in both starts. Only a
native run with `DEBUG=True` can switch that off, by name
(`MFA_ALLOW_PLAINTEXT`). To encrypt what an older installation stored in clear:

1. Provision the two key files.
2. Run `manage.py mfa_secrets status`, which prints counts only.
3. Run `mfa_secrets migrate --apply`. It seals TOTP seeds and hashes
   recovery codes. Reads accept both forms, so this can run online.

Neither start serves without the key files. Rotation, offline custody, how
long to keep old keys, and recovery after losing one are described in
[mfa-key-management.md](mfa-key-management.md).

## 4. Assistant spend controls (TM-17)

Every paid model call is first *admitted* under a PostgreSQL advisory lock.
Admission checks settled usage plus every reservation still in flight
against:

* `ASSISTANT_MONTHLY_BUDGET_USD`;
* the user's `ASSISTANT_DAILY_TOKEN_BUDGET`;
* `ASSISTANT_MAX_CONCURRENT_TURNS`.

Each admitted call reserves its worst case at the dearest configured rate:
twice `ASSISTANT_TURN_TOKEN_LIMIT` plus one full reply (the limit is checked
after each response, so the last request can overshoot it), and that again
for a fallback model. The call then settles exactly one `UsageEvent`
with one of these outcomes:

* complete;
* cancelled or error: what the provider reported for finished requests, plus
  an *estimate* for what it did not report;
* blocked;
* expired;
* adjusted: usage reported after an estimate, above it.

A failed call is recorded at zero only when it certainly cost nothing: the
provider was never reached, or it refused the request with a 4xx status
before starting. Timeouts, dropped connections, 5xx answers and unknown
errors may have been billed, so they are charged the full context and a
full-length reply. To correct an estimate from the provider's usage report:
`manage.py assistant_reconcile --reservation <id> --input-tokens N
--output-tokens N --cost-usd X --apply`. Only a higher figure adds anything,
once; a lower one is ignored.

**This budget is kept by the application, not by the provider.** It limits
what this site starts, at the prices it knows. Also set a spending limit in
the provider's console.

A reservation whose process died is charged in full once
`ASSISTANT_RESERVATION_TTL_SECONDS` has passed. Settlement runs at the next
admission or through `manage.py assistant_reconcile --apply`, which can run
from cron. A reply that never started, because the reader left first, is not
charged: its reservation lapses after 30 seconds.

* A model with no price is **refused**. Prices come from
  `ASSISTANT_INPUT_PRICE_PER_MTOK` / `ASSISTANT_OUTPUT_PRICE_PER_MTOK`
  (`ASSISTANT_EMBEDDING_PRICE_PER_MTOK` for embeddings) or from PydanticAI's
  price table. Set `ASSISTANT_ALLOW_ZERO_PRICE=True` only for genuinely free
  or self-hosted models.
* Summaries and embeddings (indexing and query) are admitted and recorded
  the same way.
* The model can only *offer* a human handoff. The reader confirms it, at
  most `ASSISTANT_HANDOFFS_PER_DAY` times per day.
* Links in replies: site links are kept only if they point at an article
  the turn actually retrieved. External links must be on
  `ASSISTANT_LINK_ALLOWED_HOSTS` and show their host.
* `ASSISTANT_REDACT_PII=True` (the default) replaces e-mail addresses and
  phone numbers in everything a person wrote before it is sent to the provider:
  questions, history, summaries, search texts and the profile's favourite team.
  It recognises common patterns, not every way to write one.
* An embedding answer is used only if it has one vector of the right size for
  each text, with finite values. Anything else is discarded and not asked for
  again, because it has been paid for.
* The article index is bound to post revisions. Edited text is not served
  until it is re-indexed. After upgrading, run
  `manage.py reindex_posts --all` once. It re-stamps unchanged chunks
  without new embedding calls. `assistant_reconcile` lists stale posts.

## 5. Logs, audit records and retention

**Records in the database**

* `AccountSecurityEvent` (account security), `UsageEvent` (spend) and
  `LoginAttempt` (who tried to sign in, from where, with what result) are
  **append-only for the application role**. PostgreSQL triggers (core
  migrations 0002 and 0004) refuse UPDATE, DELETE and TRUNCATE from any role
  that is not a member of the table owner (`football_hub_migrator`). In the
  first two, the user link may be cleared only in a transaction that deletes
  the account (migration 0003), and an account's id cannot be changed.
* Lockouts are counted in a table of their own (`LoginThrottle`). It changes
  all the time; `LoginAttempt` is the evidence beside it.
* Migration 0004 also lets the application role read, but not write, Django's
  list of applied migrations. A site that was taken over could otherwise make
  the next upgrade skip one.
* After a deletion the record keeps the numeric account id (`actor_uid`,
  `target_uid`, `user_uid`), so entries by one account stay linked. Audit
  records also keep the user name label until they are pruned.
* Only active superusers can view these records in the admin, and nobody can
  edit or delete them there.
* Django's own admin history (`django_admin_log`) is *not* protected: it is
  deleted with the account it belongs to. What matters for security is also
  written to the records above and to the security log.

**The limit of this.** It is not immutable storage. The schema owner or a
database superuser can edit rows and drop the triggers, and so can whoever
controls this machine. If you need evidence that outlives a break-in, copy the
`security` log to another machine as it is written. Its events end in a JSON
object with event and request ids.

**Log files**

* `security.log`, `activity.log`, `errors.log` and `csp_violations.log`, each
  rotated at `LOG_MAX_BYTES` (10 MB) with `LOG_BACKUP_COUNT` (5) old copies, in
  a directory only the application's user can open. Each container writes its
  own: in the hardened start to the volumes `web_logs`, `worker_logs` and
  `ops_logs`, which outlive the containers; in the local demo to `./logs`.
* `docker logs` shows the same lines and nginx's access log, at most
  5 × 10 MB per container. It is deleted with the container.
* One record is one line: control characters are escaped. Only an unexpected
  error of the application adds its traceback. One-time links and secret query
  values are masked in the logs of Django, the worker, Daphne and nginx.
  Credential-like field names are dropped from security events.
* What people write is not logged: chat and assistant text, search words,
  CSP report bodies. When a call to a provider fails, the log and the failed
  job name the type of error and where it happened, not the provider's text,
  which can quote the question.
* The application's user owns its log files and could change them. They help to
  see what happened; the database records are the harder evidence.

**Who did what.** Every privileged action has a named event with actor, target,
outcome and, where one is asked for, the reason: publishing steps, account and
group changes, role reconciliation, deletion of private records by a
superuser, chat claims, closings and supervisor reads, MFA resets, key and
recovery actions, retention runs, and operators' decisions about announcements.
Commands record the operating-system user who ran them. In a container that is
usually the image's user, so write who you are into `--reason`.

**Retention.** Nothing is deleted by itself. Two commands report what is past
its age and delete it only with `--apply`. Both must run as the schema owner;
as the application role they stop before deleting anything.

| Command | What | Age (setting) |
|---|---|---|
| `prune_audit_records` | account security events | 365 days (`AUDIT_RETENTION_DAYS`) |
| | usage records; never the current month's | 400 days (`USAGE_RETENTION_DAYS`) |
| | sign-in attempts | 180 days (`LOGIN_ATTEMPT_RETENTION_DAYS`) |
| | finished announcements, settled reservations | 30 days |
| `prune_conversations` | closed support chats with their messages | off (`CHAT_RETENTION_DAYS=0`) |
| | AI conversations with their messages, once no support chat refers to them | off (`ASSISTANT_RETENTION_DAYS=0`) |

```bash
docker compose run --rm ops python manage.py prune_conversations --chat-days 180   # what would go
docker compose run --rm ops python manage.py prune_conversations --chat-days 180 --apply
```

No age is under 30 days. How long to keep conversations is a decision for
whoever runs the site; until it is made, they stay until their owner deletes
them. Uploaded images that nothing refers to any more are listed by
`manage.py media_report`, which deletes nothing.

## 6. Background jobs

* Jobs use the `fh_jobs` queue with the JSON serializer. The worker runs
  only the functions listed in `core.jobs.ALLOWED_JOBS`, with typed
  arguments. Pickled jobs are never loaded. `manage.py rqworker` is the
  project's own command: it uses these settings by default and refuses to start
  with others. The checks `core.E010` and `core.E011` stop startup if the queue
  is misconfigured. django-rq's own pages are switched off: they were open to
  every staff account.
* A change is stored first and its job queued after the commit. If Redis is
  away at that moment, or loses its queue, the worker finds the work in the
  database: when it starts, and every ten minutes, it queues announcements that
  are due and articles whose index for the assistant is out of date.
* Telegram announcements go through a transactional outbox (`OutboxEvent`), for
  posts that are still published at that moment, with a link built from
  `ACCOUNT_EMAIL_ORIGIN`. A refusal is retried with growing pauses. If Telegram
  may have accepted the message but the answer never came, the event becomes
  **unclear** and is *not* repeated: a second announcement cannot be taken back.
* An announcement that failed for good or is unclear waits for somebody.
  `preflight` mentions it at every start; act on it with:

  ```bash
  docker compose exec worker python manage.py outbox_dispatch --list
  docker compose exec worker python manage.py outbox_dispatch --retry 7 --reason "not in the channel"
  docker compose exec worker python manage.py outbox_dispatch --settle 7 --reason "it did arrive"
  ```

* Jobs queued by a release from before `fh_jobs`, on the legacy `default`
  (pickle) queue: `manage.py migrate_legacy_jobs` reports them, and `--apply`
  re-enqueues allowlisted ones. Their payloads are parsed statically and never
  unpickled. Nothing is deleted except the moved queue entry, and an
  interrupted run can be repeated. Refused jobs stay where they are, for manual
  review.
* Role permissions: `manage.py setup_roles --check` compares the five role
  groups with their reviewed list (`blog/roles.py`). Daily maintenance and every
  start do the same and report a difference; only `setup_roles` without
  `--check` changes a group.

## 7. Backups, restore drill, RTO/RPO

* `BACKUP_RECIPIENT_CERT=<certificate> docker/backup/backup.sh [DIR]` writes,
  with owner-only permissions:
  * a `pg_dump` custom-format dump, encrypted;
  * a tarball of `/app/media`, encrypted;
  * the ids of the MFA keys the dump needs;
  * a `SHA256SUMS` file.

  Encryption is CMS with AES-256-GCM to a certificate, so the server holds
  nothing that can decrypt its backups. Without a certificate the script
  refuses to run. It is read-only for the stack, and a run that fails removes
  its own unfinished files. `backups/` is git- and docker-ignored. Copy the output off-host, and `SHA256SUMS` to a second
  place: checksums show damage, not replacement by someone who can write to
  the store.
* Make the key pair once, on a trusted machine that is not the server
  (OpenSSL 3; it asks for a passphrase):

  ```sh
  openssl req -x509 -newkey rsa:4096 -sha256 -days 1825 \
    -subj "/CN=Football Hub backups" -keyout backup-key.pem -out backup-cert.pem
  ```

  Copy only `backup-cert.pem` to the server. Keep `backup-key.pem` offline,
  in two places: without it no backup can be read.
* `docker/backup/verify_backup.sh [DIR] [MAX_AGE_HOURS]` checks, without the
  private key, that the newest backup is recent, undamaged and encrypted.
* `docker/backup/restore_drill.sh DIR STAMP`, with `BACKUP_PRIVATE_KEY` and
  `BACKUP_RECIPIENT_CERT` set:
  1. verifies the checksums and the encryption;
  2. restores into a *new* scratch database `<db>_restore_drill`, without
     writing the decrypted dump to a file;
  3. checks the migration table, key row counts and the protective triggers;
  4. lists the MFA key ids the backup needs and, with `MFA_SEED_KEYS_FILE`
     and `MFA_CODE_PEPPERS_FILE` set, fails if one is missing;
  5. prints the elapsed time and drops the scratch database.

  It refuses to touch an existing database.
* **Targets** (owner to confirm):
  * RPO 24 h with daily backups;
  * RTO 2 h for the database plus media on a prepared host.

  Run the drill at least quarterly and record the elapsed time.
* **Real restore**: an owner-approved, manual procedure, into a *new and
  empty* installation, never over a live database. Use the same `-f` files
  for every `docker compose` command as for the start.
  1. Prepare the checkout with new secrets
     (`python docker/init_local_secrets.py`). Then replace `mfa_seed_keys` and
     `mfa_code_peppers` in `.secrets` with the files from offline custody
     ([mfa-key-management.md](mfa-key-management.md), section 5): new ones
     cannot open the restored authenticators.
  2. Start only the database, which creates the roles:
     `docker compose up -d --wait postgres`.
  3. Check the files, then restore. `openssl` writes output before it has
     verified the file, hence the first pass that throws it away:

     ```sh
     ( cd "$DIR" && sha256sum -c "SHA256SUMS-$STAMP" )
     plain() { openssl cms -decrypt -binary -inform DER -in "$DIR/$1" \
       -recip backup-cert.pem -inkey backup-key.pem; }
     plain "db-$STAMP.dump.cms" > /dev/null &&
     plain "db-$STAMP.dump.cms" | docker compose exec -T postgres sh -c \
       'exec pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --exit-on-error --single-transaction'
     ```
  4. `docker compose up -d --wait` starts everything else, `migrate` first.
     Then run `setup_roles --check` and `preflight` in `web`.
  5. Put the pictures back:
     `plain "media-$STAMP.tar.gz.cms" | docker compose exec -T web tar -C /app -xzf -`.

  Passwords, authenticators and recovery codes work as before. The new
  `SECRET_KEY` ends every session, so everybody signs in again.

## 8. Failure behaviour

| Dependency down | Behaviour |
|---|---|
| Redis (cache) | See the table of limits below. Sessions are database-backed. |
| Redis (channels) | Chat sockets drop. Pages keep working, and so do taking, closing and handing over a chat; other windows show it after a reload. |
| Redis (RQ) | Enqueue failures are logged. Publishing still commits, and the worker queues what was missed once Redis is back (section 6). |
| Redis connection lost while the worker waits | The worker notices within 85 s (`--worker-ttl 90`) and reconnects. |
| The stack is stopped while the worker is still starting | It takes up to 75 s, the worker's grace time: the first process of a container ignores the stop signal until Python has set its handler. No job runs yet, so nothing is lost. |
| Model provider | The turn ends with an `error` event, at the latest after `ASSISTANT_TURN_TIMEOUT_SECONDS`. The reservation is settled as described in section 4. |
| Price unknown | Turns, summaries and embeddings are refused (fail closed). |
| MFA keyring missing or unreadable | Startup stops. If it happens while running, affected verifications fail closed, new secrets are refused with 503, and `mfa.secret_unreadable` or `mfa.storage_unavailable` is logged. |
| A migration failed or was skipped | `migrate` exits with an error and web and worker do not start. Started any other way, `preflight` refuses. |
| PostgreSQL slow | 30 s statement timeout. Connection health checks are on. |
| Telegram | A refused or undeliverable request is retried with backoff (30 s to 1 h), then marked failed (`outbox.failed`). No answer to a request that was sent: marked unclear (`outbox.unclear`), not repeated. |

What each limit does when Redis is down:

| Limit | Kept in | Without Redis |
|---|---|---|
| Login, registration, password reset, MFA codes, step-up, enrollment, recovery address | PostgreSQL | unchanged |
| Comments, support handoffs per day | PostgreSQL | unchanged |
| Assistant budgets and concurrent turns | PostgreSQL | unchanged |
| Assistant questions per minute and day, one reply at a time | Redis | **closed**: the assistant answers 503 |
| Newsletter, feedback, search | Redis | each web process counts by itself, same limit |
| WebSockets per account | Redis | each web process counts by itself, lower limit, plus a total per process |
| WebSocket messages per connection | process memory | unchanged |
| nginx rate and connection limits | nginx memory | unchanged |

No limit is switched off by a Redis outage. **Deliberately accepted:** with N
web processes the two per-process fallbacks allow up to N times their limit,
and a socket that was open before the outage stays open. Neither affects who
may sign in, read a chat or spend money. Every fallback logs `limit.degraded`
at most once a minute per process: alert on it.

## 9. Supply chain

* CI:
  * every action is pinned to a commit SHA, and checkouts do not persist the
    token;
  * workflow tokens default to read-only;
  * pip-audit gates on known vulnerabilities, and a CycloneDX SBOM of the
    production requirements is kept as a build artifact;
  * Gitleaks scans the full history; Trivy scans the repository's files and
    the application image;
  * Bandit, Semgrep and CodeQL run;
  * migration drift fails the build.
* `.github/dependabot.yml` proposes updates for the pip packages, the Actions
  and the base image in the `Dockerfile`. It never auto-merges. The images named
  in the Compose files are not covered: update their digests by hand.
* Images:
  * base images are pinned by digest;
  * the shipped application image contains no pip: the builder installs with
    a pinned pip, and the final stage removes both the base image's pip and
    the virtualenv's;
  * `pip==` in the Dockerfile is not tracked by Dependabot, so bump it with
    base-image updates;
  * direct dependencies are pinned to exact versions, their own dependencies
    are not, and nothing is locked by hash: two builds on different days can
    differ. The scanners look at the built image, not only at the list.
* Repository settings outside these files are a GitHub configuration
  matter, not part of the repository:
  * the ruleset for `main` with its required checks
    ([docs/security.md §9](../security.md#9-rules-for-main-and-required-checks));
  * secret-scanning push protection;
  * Dependabot alerts;
  * the default workflow permission set to read.

## 10. Scheduled maintenance

Nothing in the repository installs a schedule. One command runs every periodic
task; tasks are independent, safe to repeat, and safe beside the live site.
Without `--apply` it only lists them.

| When | Command | Does |
|---|---|---|
| every 10 min | `run_maintenance --task reservations --apply` | settles crashed assistant calls (only with the assistant switched on) |
| daily | `run_maintenance --apply` | the same, plus overdue announcements, role comparison, login, recovery and MFA counters, ended enrollment grants, expired sessions, MFA key check |
| weekly | `run_maintenance --role owner --apply` | retention (section 5); needs the owner role, so it runs in `ops` |
| daily | `docker/backup/backup.sh`, then `verify_backup.sh` | backup and its check |
| quarterly | `restore_drill.sh` | proves a restore |

It exits 1 if a task failed, so the scheduler can alert. `preflight` warns at
the next start if maintenance has not run for more than a week.

On Windows, the Task Scheduler can run the same `docker compose exec` commands;
nothing in this repository creates a task.

cron (`C` is the full `docker compose -f … -f …` command of the deployment):

```cron
*/10 * * * *  cd /srv/football-hub && $C exec -T web python manage.py run_maintenance --task reservations --apply
15 3 * * *    cd /srv/football-hub && $C exec -T web python manage.py run_maintenance --apply
45 3 * * 0    cd /srv/football-hub && $C run --rm -T ops python manage.py run_maintenance --role owner --apply
0 2 * * *     cd /srv/football-hub && BACKUP_RECIPIENT_CERT=/etc/football-hub/backup-cert.pem COMPOSE="$C" docker/backup/backup.sh /var/backups/football-hub && docker/backup/verify_backup.sh /var/backups/football-hub
```

systemd, for the daily run (the others are alike):

```ini
# /etc/systemd/system/football-hub-maintenance.service
[Service]
Type=oneshot
WorkingDirectory=/srv/football-hub
ExecStart=/usr/bin/docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.secrets.yml -f docker-compose.tls.yml exec -T web python manage.py run_maintenance --apply

# /etc/systemd/system/football-hub-maintenance.timer
[Timer]
OnCalendar=*-*-* 03:15:00
Persistent=true
[Install]
WantedBy=timers.target
```

## 11. Upgrading and rolling back

**Upgrade.** Take a backup (section 7), create missing secrets with
`python docker/init_local_secrets.py`, then deploy as usual: `migrate` runs
first, and `web` and `worker` start only if it succeeds. Existing sessions,
codes and authenticators keep working. Then run once:

* `username_conflicts` (in `web`): lists, by id, accounts whose names differ
  only in letter case. They keep working and are never changed for you. No new
  ones can be created.
* `mfa_secrets migrate --apply` (in `web`), if an older release stored
  authenticator secrets in clear. Each one is also sealed when its owner next
  signs in with it; this does them all.
* `media_report` (in `web`), if images were uploaded before this release: it
  lists files that would not pass today's checks or that nothing refers to.

Texts and tags that are longer than the limits in section 1 stay as they are
and are shown. They have to be shortened when somebody next edits the article.
Only a text with more than 10,000 elements or 100 levels of nesting is not
shown: its page has a notice instead, until somebody simplifies it.

A stack that ran the older `docker-compose.prod.yml` alone, over plain HTTP,
must now use the hardened start with all four files, or the local demo. See
[docker.md](../docker.md) also for the database's TLS key and the superuser's
password on an existing volume, and for a line in an older `.env` that has to
go.

**Failed migration.** Each one is a single transaction, so it is applied
completely or not at all. Web and worker do not start. Fix the cause and run
`migrate` again, or start the previous image.

**Migrations of the Stage 12-E release** and what reversing them does. All add
to the schema; none deletes or rewrites content.

| Migration | Adds | Reversed |
|---|---|---|
| `users.0009` | guard against names that differ only in case, owner-only key states, an index | guards and index dropped |
| `core.0004` | sign-in attempts insert-only, account ids fixed, list of applied migrations read-only | guards dropped |
| `core.0005` | two announcement states | nothing in the table changes; older code ignores such rows |
| `blog.0018` | corrects the status label of posts whose visibility says otherwise | labels stay |
| `blog.0019` | `last_edited_by`, and a constraint that status and visibility agree | column (who edited last) and constraint dropped |
| `assistant.0006` | when a reserved call began | column dropped |

**Roll back**, in this order:

1. Stop web and worker.
2. With the *new* image, in `ops`:
   `migrate assistant 0005`, `migrate blog 0017`, `migrate core 0003`,
   `migrate users 0008`. Run `migrate` to put them back.
3. Start the previous image with the same key files, because the
   authenticator secrets are sealed now. Its local demo mounts them only when
   its own `docker-compose.secrets.yml` is added:
   `docker compose -f docker-compose.yml -f docker-compose.override.yml -f docker-compose.secrets.yml up`.
   Without them it stops and names the missing key.

The previous release also runs on the new schema, except that its forms cannot
publish a post whose status and visibility disagree. Going back is only needed
for the constraint and guards themselves.

*Further back, to before RFR-1* (`users.0008`, `assistant.0005`, `core.0003`):
`mfa_secrets downgrade --apply` first, then `migrate core 0002`, `migrate
assistant 0004`, `migrate users 0007`. Without `downgrade` the last step
refuses. Lost by that: recovery codes generated since (users generate new
ones), the pseudonymous account ids on ledger rows, and the key registry.
Usage adjustments stay as ordinary usage rows.

**The last superuser.** The database refuses to demote, deactivate or delete
the last active superuser, whatever the client. If the owner really has to,
in one transaction as the schema owner:
`SET LOCAL fh.allow_no_superuser = 'on';`.

## 12. When you are locked out

The site has no back door. For a small installation with a single owner, the
way back in is this machine: whoever can run commands in the containers is
trusted to (that is also why the shell of this machine must be protected).

| Situation | Way back |
|---|---|
| Too many wrong passwords | Wait: two minutes at first, longer when repeated. Or `login_throttle unlock --username <name> --reason "…"`, with the exact letter case. |
| Password forgotten, ordinary account | The reset page, if the account has a confirmed recovery address. Otherwise, after checking who is asking: `account_recovery send-reset`. |
| Password forgotten, staff or superuser | After checking who is asking: `account_recovery set-password --user <name> --confirm <name> --reason "…"`. It asks for the new password. The authenticator is still needed. Django's own `changepassword` leaves no record. |
| Authenticator lost | A recovery code. None left: `mfa_enrollment break-glass --user <name> --confirm <name> --reason "…"`, which ends the account's sessions and gives one code to set up a new authenticator. |
| The only superuser is locked out | The same two commands. Nobody else has to approve it; the record says it happened. |
| Authenticator keys lost | [mfa-key-management.md](mfa-key-management.md), section 5. |

All of them run in `web` (`docker compose exec web python manage.py …`), ask for
a reason and write an audit record. A password-reset *request* never unlocks an
account. A mail server that answers more slowly than
`PASSWORD_RESET_MIN_RESPONSE_SECONDS` can still show, by timing, that an address
belongs to an account; set that value above the server's usual delay.
