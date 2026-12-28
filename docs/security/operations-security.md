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
| WebSockets per user | 10 (close code 4429 beyond) | `WEBSOCKET_MAX_PER_USER` |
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
  Then set `TRUST_X_FORWARDED_PROTO=True`, `SECURE_SSL_REDIRECT=True`,
  `SESSION_COOKIE_SECURE=True`, `CSRF_COOKIE_SECURE=True` and
  `SECURE_HSTS_SECONDS`. Use `SECURE_HSTS_INCLUDE_SUBDOMAINS` and
  `SECURE_HSTS_PRELOAD` only after confirming every subdomain serves HTTPS.
* CSP is report-only until `CSP_ENFORCE=True`. Enforce it after a clean
  report period.
* `Permissions-Policy` is sent on every response.

## 3. Secrets and keys

| Secret | Source | Rotation |
|---|---|---|
| Django `SECRET_KEY` | `SECRET_KEY_FILE` (docker-compose.secrets.yml) or env | add the old key to `SECRET_KEY_FALLBACKS`, deploy, remove after the session lifetime |
| MFA seed keyring | `MFA_SEED_KEYS_FILE`, lines `id:base64(32 bytes)`, first line active | `manage.py mfa_secrets generate-key --kind seed --id kN --output <file>` (appends; never printed); move the new line first; `mfa_secrets rotate --apply`; keep old lines until `mfa_secrets status` shows none use them |
| Recovery-code pepper | `MFA_CODE_PEPPERS_FILE`, lines `x:base64` | new pepper first; existing digests stay valid while their pepper line remains |
| PostgreSQL, Redis | `.secrets/*` via compose secrets | see docs/docker.md "Credentials" |

Upgrade path for MFA secrets, in order:

1. Provision the two key files.
2. Run `manage.py mfa_secrets status`, which prints counts only.
3. Run `mfa_secrets migrate --apply`. It seals TOTP seeds and hashes
   recovery codes. Reads accept both forms, so this can run online.

To roll back, run `mfa_secrets unseal --apply` before removing the keys.
Losing the seed keyring makes sealed seeds unreadable: those users must
re-enrol, and the `mfa.secret_unreadable` event is logged. **Back the key
files up separately from database dumps.**

## 4. Assistant spend controls (TM-17)

Every paid model call is first *admitted* under a PostgreSQL advisory lock.
Admission checks settled usage plus every reservation still in flight
against:

* `ASSISTANT_MONTHLY_BUDGET_USD`;
* the user's `ASSISTANT_DAILY_TOKEN_BUDGET`;
* `ASSISTANT_MAX_CONCURRENT_TURNS`.

Each admitted call reserves its worst case, `ASSISTANT_TURN_TOKEN_LIMIT` at
the dearest configured rate. The call then settles exactly one `UsageEvent`
with one of these outcomes:

* complete;
* cancelled or error, recorded as an *estimate* when the provider reported
  nothing;
* blocked;
* expired.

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
  migration 0002) refuses UPDATE (other than nulling the user link when an
  account is deleted), DELETE and TRUNCATE from any role that is not a
  member of the table owner (`football_hub_migrator`).
* This is *not* immutability against a privileged database operator. The
  owner or a superuser can drop the trigger. Ship the `security` log stream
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
  usage reservations, after 30 days. Expired sessions:
  `manage.py clearsessions`. Login and MFA throttle rows: `manage.py
  login_throttle` (see its `--help`). Run all three daily from cron.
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

* `docker/backup/backup.sh [DIR]` writes, with owner-only permissions:
  * a `pg_dump` custom-format dump;
  * a tarball of `/app/media`;
  * a `SHA256SUMS` file.

  It is read-only for the stack. `backups/` is git- and docker-ignored.
  Encrypt the output and copy it off-host.
* `docker/backup/restore_drill.sh DIR STAMP`:
  1. verifies the checksums;
  2. restores into a *new* scratch database `<db>_restore_drill`;
  3. checks the migration table, key row counts and the append-only
     triggers;
  4. prints the elapsed time and drops the scratch database.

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
  4. Run `migrate`, then `setup_roles --check`, then
     `mfa_secrets status`.
  5. Start the services.

  The MFA key files must be restored from their separate backup.

## 8. Failure behaviour

| Dependency down | Behaviour |
|---|---|
| Redis (cache) | Login, MFA and recovery limits are database-counted and keep working. Low-value form limits fail open, with a log entry. Sessions are database-backed. |
| Redis (channels) | Chat sockets drop. Pages keep working. |
| Redis (RQ) | Enqueue failures are logged. Publishing still commits: the outbox retries Telegram, and `assistant_reconcile` / `reindex_posts` repair the index. |
| Model provider | The turn ends with an `error` event. The reservation is settled (estimated if text had streamed). |
| Price unknown | Turns, summaries and embeddings are refused (fail closed). |
| MFA keyring missing or unreadable | Affected TOTP verifications fail closed and `mfa.secret_unreadable` is logged. The check `users.E011` reports an unparsable file. |
| PostgreSQL slow | 30 s statement timeout. Connection health checks are on. |
| Telegram | Outbox retries with backoff (30 s to 1 h), then marks the event failed (`outbox.failed`). |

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
