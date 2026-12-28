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
| Request body (nginx) | 8 MB | `client_max_body_size`, docker/nginx/default.conf |
| General request rate (nginx, per IP) | 20 r/s, burst | `limit_req_zone fh_general` |
| Credential and token-link pages (nginx, per IP) | 10 r/min | `limit_req_zone fh_auth` |
| Concurrent connections (nginx, per IP) | 50 | `limit_conn fh_conn` |
| Rate-limited response | 429 | `limit_req_status` |
| Image upload | 5 MB, 4096 px per side, 16 Mpx; re-encoded, metadata stripped; JPEG/PNG/GIF/WebP only | `IMAGE_UPLOAD_MAX_BYTES`, `IMAGE_UPLOAD_MAX_DIMENSION`, `IMAGE_UPLOAD_MAX_PIXELS` |
| Media served by nginx | image extensions only, `nosniff`, sandbox CSP; anything else under `/media/` is 404 | default.conf |
| Comment length | 2000 chars | `COMMENT_MAX_CHARS` |
| Comment rate (per user, database-counted) | 10 per 600 s | `COMMENT_RATE_LIMIT`, `COMMENT_RATE_WINDOW` |
| Comments per page | 50 | `COMMENTS_PER_PAGE` |
| Editor feedback | 2000 chars | *code constant* `blog.workflow.FEEDBACK_MAX_CHARS` |
| Search query | 100 chars | *code constant* `SEARCH_QUERY_MAX_CHARS` |
| Feedback form (per IP) | 10 / hour | `FEEDBACK_RATE_LIMIT_PER_HOUR` |
| Newsletter subscribe (per IP; same reply whether or not already subscribed) | 5 / hour | `SUBSCRIBE_RATE_LIMIT_PER_HOUR` |
| WebSocket message (Daphne) | 64 KiB message and frame | `WEBSOCKET_MAX_MESSAGE_BYTES` (docker/entrypoint.sh) |
| WebSocket chat message | 4000 chars; binary or oversized frames close the socket | *code constant* `CHAT_MESSAGE_MAX_CHARS` |
| WebSocket frame rate | 20 per 10 s, then the socket closes | *code constant* `MESSAGE_RATE_LIMIT` |
| WebSockets per user | 10 (close code 4429 beyond); without Redis 3 per user and 200 in total per process | `WEBSOCKET_MAX_PER_USER`, `WEBSOCKET_DEGRADED_MAX_PER_USER`, `WEBSOCKET_DEGRADED_MAX_TOTAL` |
| Registration (per client network, database-counted) | 20 / hour | `REGISTER_MAX_PER_SOURCE`, `REGISTER_WINDOW_MINUTES` |
| Search (per IP) | 120 / minute | `SEARCH_RATE_LIMIT_PER_MINUTE` |
| Socket revalidation (role, MFA or chat access revoked) | 30 s | `WEBSOCKET_REVALIDATE_SECONDS` |
| Chat history per request | 500 messages | *code constant* `CHAT_HISTORY_LIMIT` |
| Support inbox | 200 chats | *code constant* |
| Assistant | per-minute and per-day questions, daily tokens, monthly USD cap, concurrent turns, handoffs per day | `ASSISTANT_*` (section 4) |
| DB statement timeout (web/worker) | 30 s (0 for `migrate`) | `DB_STATEMENT_TIMEOUT_MS` |
| Redis socket timeouts | 5 s | `REDIS_CACHE_SOCKET_TIMEOUT`, `REDIS_RQ_SOCKET_TIMEOUT` |
| Telegram API | 5 s connect / 10 s read | *code constant* |

## 2. Hosts, origins, TLS and cookies

* `ALLOWED_HOSTS` must list real host names; `*` is a deploy-check error
  (`core.E001`).
* `CSRF_TRUSTED_ORIGINS`: exact `https://` origins only (`core.E002`/`E003`).
* `USE_X_FORWARDED_HOST` stays False (`core.E004`).
* TLS: `docker-compose.tls.yml` serves `docker/nginx/tls.conf`, which is
  *generated* from default.conf (`python docker/nginx/build_tls_conf.py`; a
  test fails if it is stale). Put the certificate and key in `./.tls/`
  (`fullchain.pem`, `privkey.pem`). The directory is git- and docker-ignored.
  That file also sets `PRODUCTION=True`, `TRUST_X_FORWARDED_PROTO=True`,
  `SECURE_SSL_REDIRECT=True`, `SESSION_COOKIE_SECURE=True` and
  `CSRF_COOKIE_SECURE=True`. You set `SECURE_HSTS_SECONDS` and an `https://`
  `ACCOUNT_EMAIL_ORIGIN`. With `PRODUCTION=True` the containers refuse to
  start if one of these is wrong (`core.E020` to `core.E026`). Use `SECURE_HSTS_INCLUDE_SUBDOMAINS` and
  `SECURE_HSTS_PRELOAD` only after confirming every subdomain serves HTTPS.
* CSP is report-only until `CSP_ENFORCE=True`. Enforce it after a clean
  report period.
* `Permissions-Policy` is sent on every response.

## 3. Secrets and keys

| Secret | Source | Rotation |
|---|---|---|
| Django `SECRET_KEY` | `SECRET_KEY_FILE` (docker-compose.secrets.yml) or env | add the old key to `SECRET_KEY_FALLBACKS`, deploy, remove after the session lifetime |
| MFA seed keys | `MFA_SEED_KEYS_FILE` | [mfa-key-management.md](mfa-key-management.md), section 3 |
| Recovery-code peppers | `MFA_CODE_PEPPERS_FILE` | same |
| PostgreSQL, Redis | `.secrets/*` via compose secrets | see docs/docker.md "Credentials" |

Upgrade path for MFA secrets, in order:

1. Provision the two key files.
2. Run `manage.py mfa_secrets status`, which prints counts only.
3. Run `mfa_secrets migrate --apply`. It seals TOTP seeds and hashes
   recovery codes. Reads accept both forms, so this can run online.

Production cannot start without the key files. Rotation, offline custody, how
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
from cron.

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
  phone numbers before text is sent to the provider.
* The article index is bound to post revisions. Edited text is not served
  until it is re-indexed. After upgrading, run
  `manage.py reindex_posts --all` once. It re-stamps unchanged chunks
  without new embedding calls. `assistant_reconcile` lists stale posts.

## 5. Audit records and retention

* `AccountSecurityEvent` (account security) and `UsageEvent` (spend) are
  **append-only for the application role**. A PostgreSQL trigger (core
  migration 0002) refuses UPDATE, DELETE and TRUNCATE from any role that is
  not a member of the table owner (`football_hub_migrator`). The user link
  may be cleared only in a transaction that deletes the account (migration
  0003).
* After a deletion the record keeps the numeric account id (`actor_uid`,
  `target_uid`, `user_uid`), so entries by one account stay linked. Audit
  records also keep the user name label until they are pruned.
* This is *not* immutability against a privileged database operator. The
  owner or a superuser can edit rows and drop the triggers. Ship the `security` log stream
  off-host (JSON lines, one event per line, with event IDs and request IDs)
  if you need tamper evidence beyond the database.
* Only active superusers can view audit records in the admin, and nobody
  can edit them there.
* Retention: `prune_audit_records` (report only by default; `--apply`
  deletes) keeps `AUDIT_RETENTION_DAYS` (365) of audit records and
  `USAGE_RETENTION_DAYS` (400) of usage. It never touches the current
  month's usage. It must run as the owner role:
  `docker compose run --rm migrate python manage.py prune_audit_records --apply`.
* The same command removes delivered or skipped outbox events, and settled
  usage reservations, after 30 days. Section 10 schedules it together with
  every other periodic task.
* Log files: rotated by size (`LOG_MAX_BYTES`, `LOG_BACKUP_COUNT`) in a
  0750 directory. Control characters are escaped. Credential-like field
  names are dropped from security events, and chat or assistant text is
  never logged.

## 6. Background jobs

* Jobs use the `fh_jobs` queue with the JSON serializer. The worker runs
  only the functions listed in `core.jobs.ALLOWED_JOBS`, with typed
  arguments (`--job-class core.jobs.AllowlistedJob`). Pickled jobs are
  never loaded. The checks `core.E010` and `core.E011` stop startup if the
  queue is misconfigured.
* Jobs queued before the upgrade on the legacy `default` (pickle) queue:
  `manage.py migrate_legacy_jobs` reports them, and `--apply` re-enqueues
  allowlisted ones. Their payloads are parsed statically and never
  unpickled. Nothing is deleted except the moved queue entry. Refused jobs
  stay where they are, for manual review.
* Telegram announcements go through a transactional outbox (`OutboxEvent`).
  They are delivered once, after commit, with bounded retries. To deliver
  due events without the worker, run `manage.py outbox_dispatch`.

## 7. Backups, restore drill, RTO/RPO

* `BACKUP_RECIPIENT_CERT=<certificate> docker/backup/backup.sh [DIR]` writes,
  with owner-only permissions:
  * a `pg_dump` custom-format dump, encrypted;
  * a tarball of `/app/media`, encrypted;
  * the ids of the MFA keys the dump needs;
  * a `SHA256SUMS` file.

  Encryption is CMS with AES-256-GCM to a certificate, so the server holds
  nothing that can decrypt its backups. Without a certificate the script
  refuses to run. It is read-only for the stack. `backups/` is git- and
  docker-ignored. Copy the output off-host, and `SHA256SUMS` to a second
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
* **Real restore**: an owner-approved, manual procedure.
  1. Stop web and worker.
  2. Restore into a fresh database with the roles created by
     `docker/postgres/initdb`.
  3. Point `DB_NAME` at it.
  4. Run `migrate`, then `setup_roles --check`, then `preflight`.
  5. Start the services.

  The MFA key files must be restored from offline custody
  ([mfa-key-management.md](mfa-key-management.md), section 5).

## 8. Failure behaviour

| Dependency down | Behaviour |
|---|---|
| Redis (cache) | See the table of limits below. Sessions are database-backed. |
| Redis (channels) | Chat sockets drop. Pages keep working. |
| Redis (RQ) | Enqueue failures are logged. Publishing still commits: the outbox retries Telegram, and `assistant_reconcile` / `reindex_posts` repair the index. |
| Redis connection lost while the worker waits | The worker notices within 85 s (`--worker-ttl 90`) and reconnects. |
| Model provider | The turn ends with an `error` event, at the latest after `ASSISTANT_TURN_TIMEOUT_SECONDS`. The reservation is settled as described in section 4. |
| Price unknown | Turns, summaries and embeddings are refused (fail closed). |
| MFA keyring missing or unreadable | Startup stops. If it happens while running, affected verifications fail closed, new secrets are refused with 503, and `mfa.secret_unreadable` or `mfa.storage_unavailable` is logged. |
| A migration failed or was skipped | `migrate` exits with an error and web and worker do not start. Started any other way, `preflight` refuses. |
| PostgreSQL slow | 30 s statement timeout. Connection health checks are on. |
| Telegram | Outbox retries with backoff (30 s to 1 h), then marks the event failed (`outbox.failed`). |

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
  * Gitleaks scans the full history; Trivy scans the filesystem and image;
  * Bandit, Semgrep and CodeQL run;
  * migration drift fails the build.
* `.github/dependabot.yml` proposes pip, Actions and Docker updates. It never
  auto-merges.
* Images:
  * base images are pinned by digest;
  * the shipped application image contains no pip: the builder installs with
    a pinned pip, and the final stage removes both the base image's pip and
    the virtualenv's;
  * `pip==` in the Dockerfile is not tracked by Dependabot, so bump it with
    base-image updates.
* Repository settings outside these files are a GitHub configuration
  matter, not part of the repository:
  * branch protection;
  * required checks;
  * secret-scanning push protection;
  * Dependabot alerts;
  * the default workflow permission set to read.

## 10. Scheduled maintenance

Nothing in the repository installs a schedule. One command runs every periodic
task; tasks are independent, safe to repeat, and safe beside the live site.
Without `--apply` it only lists them.

| When | Command | Does |
|---|---|---|
| every 10 min | `run_maintenance --task reservations --task outbox --apply` | settles crashed assistant calls, delivers due events |
| daily | `run_maintenance --apply` | the same, plus login, recovery and MFA counters, ended enrollment grants, expired sessions, MFA key check |
| weekly | `run_maintenance --role owner --apply` | audit and usage retention (needs the owner role) |
| daily | `docker/backup/backup.sh`, then `verify_backup.sh` | backup and its check |
| quarterly | `restore_drill.sh` | proves a restore |

It exits 1 if a task failed, so the scheduler can alert.

cron (`C` is the full `docker compose -f … -f …` command of the deployment):

```cron
*/10 * * * *  cd /srv/football-hub && $C exec -T web python manage.py run_maintenance --task reservations --task outbox --apply
15 3 * * *    cd /srv/football-hub && $C exec -T web python manage.py run_maintenance --apply
45 3 * * 0    cd /srv/football-hub && $C run --rm -T migrate python manage.py run_maintenance --role owner --apply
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

## 11. Upgrading to and back from the RFR-1 release

**Upgrade.** Take a backup, provision the MFA key files if there are none
(section 3), then deploy as usual: `migrate` runs first and web and worker
start only if it succeeds. Existing codes and authenticators keep working.
Afterwards run `mfa_secrets migrate --apply`. Do not run the previous release
beside this one: it cannot check recovery codes issued by this one.

The migrations are `users.0008`, `assistant.0005` and `core.0003`. They add
tables, columns and triggers, and copy account ids into the audit and usage
rows.

**Failed migration.** Each one is a single transaction, so it is applied
completely or not at all. Web and worker do not start. Fix the cause and run
`migrate` again, or start the previous image.

**Roll back**, in this order:

1. Stop web and worker.
2. With the new image, as the owner role:
   `mfa_secrets downgrade --apply`, `migrate core 0002`,
   `migrate assistant 0004`, `migrate users 0007`.
   Run `downgrade` first: without it the last step refuses, and by then
   `core.0003` is already reversed. Run `migrate` to put it back.
3. Start the previous image with the same key files.

Lost by rolling back: recovery codes generated on this release (users
generate new ones), the pseudonymous account ids on ledger rows, and the key
registry. Usage adjustments stay as ordinary usage rows.

**The last superuser.** The database refuses to demote, deactivate or delete
the last active superuser, whatever the client. If the owner really has to,
in one transaction as the schema owner:
`SET LOCAL fh.allow_no_superuser = 'on';`.
