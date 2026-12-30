# Database Schema

Engine: **PostgreSQL** only (`config/settings.py` → `DATABASES.default.ENGINE = 'django.db.backends.postgresql'`, config supplied via `DB_NAME`/`DB_USER`/`DB_PASSWORD`/`DB_HOST`/`DB_PORT` env vars, read with `python-decouple`). SQLite is not used anywhere — `db.sqlite3` is gitignored defensively but no code path creates or reads one; tests run against the same `postgresql` engine defined in settings.

All tables below are current as of migrations: `blog` 0001–0019, `users` 0001–0009, `chat` 0001–0003, `pages` 0001–0002, `assistant` 0001–0006, `core` 0001–0005. The account-recovery tables of `users.0007` (`RecoveryAddress`, `AccountSecurityGrant`) and `core.OutboxEvent` are documented on their model classes.

## `users` app

### `CustomUser` (table: `users_customuser`)
Extends `django.contrib.auth.models.AbstractUser` (`AUTH_USER_MODEL = 'users.CustomUser'`), so it also carries every standard Django auth field (`username`, `first_name`, `last_name`, `email`, `password`, `is_staff`, `is_superuser`, `is_active`, `date_joined`, `last_login`).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `bio` | TextField | blank, null | |
| `avatar` | ImageField | upload_to `avatars/`, default `avatars/default.jpg`, blank | |
| `favorite_team` | CharField(100) | blank | Free-text, not a FK to any team model — no `Team` model exists in this project |
| `role` | CharField(20) | choices: `admin`, `editor`, `author`, `contributor`, `reader`; default `reader` | Application-level role, kept in sync with Django Group membership by `users.signals.sync_role_group`. Drives permission checks, 2FA requirement, single-session enforcement (see [relationships.md](relationships.md)) |

Names that differ only in letter case cannot be created: a trigger (migration `users.0009`) refuses the second one, also when both are created at the same moment. Pairs from before keep working.

### `LoginAttempt` (table: `users_loginattempt`)
Migration `0003_loginattempt`.

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `username` | CharField(150) | db_index | **Not a ForeignKey** — stores the raw submitted username string, including attempts against usernames with no matching account, deliberately (see `users/security.py` docstring — avoids turning lockout into a username-enumeration oracle) |
| `ip_address` | GenericIPAddressField | null, blank | |
| `successful` | BooleanField | default `False` | |
| `reason` | CharField(32) | blank | e.g. `locked_out`, `captcha_failed`, `invalid_role`, `invalid_credentials`, `role_mismatch`, `admin_locked_out`, `admin_captcha_failed`, `admin_invalid_login`, `admin_success`. Rows with `captcha_failed`, `admin_captcha_failed`, `locked_out` or `admin_locked_out` (no password was checked) are kept for audit but ignored by the lockout and CAPTCHA logic (`users.security.NO_CREDENTIAL_CHECK_REASONS`) |
| `timestamp` | DateTimeField | auto_now_add, db_index | |

`Meta.ordering = ["-timestamp"]`.

The rows are evidence only; `LoginThrottle` drives the lockout. A trigger (migration `core.0004`) lets the application's database role add rows but not change or delete them; the owner's retention command removes old ones.

### `LoginThrottle` (table: `users_loginthrottle`)
Migration `0006_loginthrottle`. Failed-login counters for one account name or one client source (`users/throttle.py`), read and written under a row lock so concurrent attempts are counted exactly.

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `scope` | CharField(8) | choices `account`, `source`; unique with `key` | |
| `key` | CharField(64) | unique with `scope` | SHA-256 of the scope and the submitted username in its one Unicode form (letter case kept), or of the client address (IPv6: its /64). Neither is stored in clear |
| `failures` | PositiveIntegerField | default `0` | Failures in the current window |
| `window_started_at` | DateTimeField | | Start of the current counting window |
| `locked_until` | DateTimeField | null | Fixed when the lock is set; refused attempts never move it |
| `lockouts` | PositiveIntegerField | default `0` | Recent lockouts, for the capped escalation |
| `last_locked_at` | DateTimeField | null | |
| `updated_at` | DateTimeField | auto_now, db_index | Used by `manage.py login_throttle prune` |

### `AccountSecurityEvent` (table: `users_accountsecurityevent`)

Append-only audit record of account-security changes (`users.audit`). `actor_id` / `target_id` are `SET_NULL` foreign keys. `actor_uid` / `target_uid` (BigInteger, null; migration `core.0003`) hold the same ids as plain numbers: a trigger sets them on insert, no update can change them, and they remain when an account is deleted. Never holds a password, code, token or key.

### `MfaKey` (table: `users_mfakey`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `kind` | CharField(8) | choices: `seed`, `pepper`; unique with `key_id` | |
| `key_id` | CharField(8) | | Matches the id in the key file |
| `state` | CharField(8) | choices: `active`, `readable`, `retired`; one `active` per kind (`users_mfakey_one_active`) | A trigger refuses writes under any key that is not usable |
| `fingerprint` | CharField(16) | | Detects a different key under the same id. The key itself is never stored |
| `changed_at` | DateTimeField | auto_now | |

### `RecoveryCodeDigest` (table: `users_recoverycodedigest`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `token_id` | OneToOne → `otp_static.StaticToken` | PK, on_delete=CASCADE | Goes when the code is used or replaced |
| `pepper_id` | CharField(8) | db_index | Empty only in explicit local development mode |
| `digest` | CharField(64) | | HMAC-SHA-256 over account, device and code |

See [MFA key management](../security/mfa-key-management.md).

## `blog` app

### `Category` (table: `blog_category`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `name` | CharField(100) | unique | |
| `slug` | SlugField | unique, blank, db_index | Auto-generated from `name` in `save()` if not set, with numeric-suffix collision handling. Falls back to `category` when the name has no ASCII letters or digits |

`Meta.ordering = ["name"]`; `verbose_name_plural = "Categories"`.

### `Post` (table: `blog_post`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `title` | CharField(255) | | |
| `slug` | SlugField | unique, blank, db_index | Auto-generated/re-generated in `save()` only when the title changes or on creation (see code comment — prevents permalink drift). ASCII only, to match the `<slug:>` URL converter; a title with no ASCII letters or digits gets `post`, `post-1`, … |
| `author_id` | FK → `CustomUser` | on_delete=PROTECT, db_index | related_name `posts` |
| `category_id` | FK → `Category` | on_delete=PROTECT, db_index | related_name `posts` |
| `content` | ProseEditorField (django-prose-editor) | | Sanitized by `blog.sanitize.clean_html` in `Post.save()`, so every write path (site form, Django admin, shell) is covered, and again when rendered |
| `featured_image` | UploadedImageField | upload_to `posts/`, blank, null | Checked, re-encoded and renamed on upload (`core/media.py`) |
| `excerpt` | TextField | blank | Auto-filled in `save()` if left blank: tags stripped, HTML entities decoded, whitespace collapsed, first 200 characters. Plain text; the card templates show it autoescaped |
| `tags` | TaggableManager (django-taggit) | blank | M2M through `taggit.TaggedItem` |
| `views` | PositiveIntegerField | default 0, db_index | One per reader and article in 30 minutes, published posts only; incremented atomically (`F("views") + 1`) |
| `likes` | ManyToManyField → `CustomUser` | blank | related_name `liked_posts` |
| `created_at` | DateTimeField | auto_now_add, db_index | |
| `updated_at` | DateTimeField | auto_now | |
| `is_published` | BooleanField | default `False`, db_index | |
| `is_approved` | BooleanField | default `False`, db_index | |
| `status` | CharField(20) | choices: `draft`, `in_review`, `needs_changes`, `approved`, `published`; default `draft`, db_index | Editorial workflow state (see [data-flow.md](../architecture/data-flow.md)) |
| `editor_feedback` | TextField | blank, default `""` | Set when changes are requested, at most 2000 characters |
| `status_changed_at` | DateTimeField | null, blank | Set manually on every status transition, not `auto_now` (an unrelated content edit must not bump it) |
| `published_at` | DateTimeField | null, blank | Set on publishing |
| `telegram_announced_at` | DateTimeField | null, blank | Set only if the Telegram announcement actually sent |
| `revision` | PositiveIntegerField | default 1 | Goes up with every change to a reviewed field (title, text, excerpt, category, image, SEO fields, tags) |
| `approved_revision` | PositiveIntegerField | null, blank | The revision the approval was given to; only that one can be published |
| `approved_by_id`, `approved_at` | FK → `CustomUser` (SET_NULL), DateTimeField | null, blank | Who approved it, and when |
| `last_edited_by_id` | FK → `CustomUser` | on_delete=SET_NULL, null, blank | Who made the current revision and therefore may not approve it (migration `blog.0019`) |
| `seo_title` | CharField(255) | blank | |
| `seo_description` | TextField | blank | |

`Meta.ordering = ["-created_at"]`. Indexes: `views`, `author`, `is_published` (explicit `models.Index` entries, in addition to the `db_index=True` columns above). Check constraint `blog_post_published_status`: `is_published` is true exactly when `status` is `published`. Custom permissions: `can_publish_post`, `can_feature_post`, `can_approve_post` (in addition to Django's default `add_post`/`change_post`/`delete_post`/`view_post`).

### `Comment` (table: `blog_comment`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `post_id` | FK → `Post` | on_delete=CASCADE | related_name `comments` |
| `user_id` | FK → `CustomUser` | on_delete=CASCADE | related_name `comments` |
| `parent_id` | FK → `Comment` (self) | on_delete=CASCADE, null, blank, db_index | related_name `replies` — one level of threading is modeled, though no template currently renders reply UI (see wireframes) |
| `content` | TextField | | |
| `created_at` | DateTimeField | auto_now_add, db_index | |

`Meta.ordering = ["created_at"]`.

### `Bookmark` (table: `blog_bookmark`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `user_id` | FK → `CustomUser` | on_delete=CASCADE, db_index | related_name `bookmarks` |
| `post_id` | FK → `Post` | on_delete=CASCADE, db_index | related_name `bookmarked_by` |
| `created_at` | DateTimeField | auto_now_add | |

`UniqueConstraint(fields=["user", "post"], name="unique_bookmark")` — a user can bookmark a given post only once.

### `Notification` (table: `blog_notification`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `user_id` | FK → `CustomUser` | on_delete=CASCADE | No `related_name` set (default reverse accessor `notification_set`) |
| `message` | CharField(255) | | |
| `created_at` | DateTimeField | auto_now_add | |
| `is_read` | BooleanField | default `False` | |

No `Meta` class — default ordering (insertion order / PK order).

## `chat` app

### `ChatSession` (table: `chat_chatsession`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `visitor_id` | FK → `CustomUser` | on_delete=SET_NULL, null, blank | related_name `chat_sessions`. Always set when a chat is opened, because chats come only from assistant handoffs by logged-in users. Null after the user deletes their account, or for chats from the retired anonymous widget. |
| `visitor_name` | CharField(100) | | Display name, kept so the inbox stays readable if the user is deleted |
| `conversation_id` | FK → `assistant.Conversation` (UUID) | on_delete=SET_NULL, null, blank | related_name `handoffs`. The assistant conversation that was handed to staff; the support room shows its transcript. |
| `agent_id` | FK → `CustomUser` | on_delete=SET_NULL, null, blank | related_name `assigned_chats` — the staff member who claimed the chat |
| `status` | CharField(10) | choices: `open`, `closed`; default `open`, db_index | |
| `created_at` | DateTimeField | auto_now_add | |
| `updated_at` | DateTimeField | auto_now, db_index | |

`Meta.ordering = ["-updated_at"]`.

### `ChatMessage` (table: `chat_chatmessage`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `session_id` | FK → `ChatSession` | on_delete=CASCADE | related_name `messages` |
| `sender_id` | FK → `CustomUser` | on_delete=SET_NULL, null, blank | Null for anonymous-visitor or system messages |
| `sender_name` | CharField(100) | | |
| `is_staff_message` | BooleanField | default `False` | |
| `body` | TextField | | |
| `created_at` | DateTimeField | auto_now_add, db_index | |
| `is_read` | BooleanField | default `False` | Tracked for visitor-sent messages only; set while the assigned agent has the chat open. Drives the unread-count badge |

`Meta.ordering = ["created_at"]`.

## `assistant` app

The AI assistant's knowledge base, conversations and usage ledger. Requires the `pgvector` extension (enabled by `assistant/migrations/0001_initial.py`; the `pgvector/pgvector:pg16` image provides it). See [ai-football-assistant.md](../architecture/ai-football-assistant.md).

### `PostChunk` (table: `assistant_postchunk`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `post_id` | FK → `blog.Post` | on_delete=CASCADE | related_name `assistant_chunks`. Only published posts are indexed (`assistant.signals`, `reindex_posts`) |
| `chunk_index` | PositiveIntegerField | unique together with `post` (`assistant_unique_post_chunk`) | |
| `content` | TextField | | Plain text (HTML stripped), prefixed with the post's title, category and tags, exactly as embedded |
| `content_hash` | CharField(64) | | sha256 of `content`; with `embedding_model` decides whether an embedding can be reused on re-index |
| `embedding` | VectorField(1536) | HNSW index `assistant_chunk_embedding_hnsw` (cosine) | Size fixed by `assistant.models.EMBEDDING_DIMENSIONS`; system check `assistant.E001` enforces `ASSISTANT_EMBEDDING_DIMS` matches |
| `embedding_model` | CharField(200) | | Model that produced the vector; vector search only compares vectors from the configured model |
| `search_vector` | SearchVectorField | null; GIN index `assistant_chunk_fts_gin` | Postgres full-text leg of the hybrid search |
| `created_at` | DateTimeField | auto_now_add | |

### `Conversation` (table: `assistant_conversation`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | UUIDField | PK, default `uuid4` | Not sequential: it appears in URLs and must not be guessable. Every endpoint also filters by owner |
| `user_id` | FK → `CustomUser` | on_delete=CASCADE | related_name `assistant_conversations` |
| `title` | CharField(200) | blank | First 80 characters of the first question |
| `summary` | TextField | blank | Rolling summary of turns that fell out of the history window (`assistant.summaries`) |
| `summarized_through_id` | PositiveBigIntegerField | null | Last `Message.id` the summary covers |
| `status` | CharField(10) | choices: `active`, `escalated`, `archived`; default `active` | `escalated` while a human handoff is open |
| `created_at` / `updated_at` | DateTimeField | auto_now_add / auto_now | Index `assistant_conv_user_recent` on (`user`, `-updated_at`) |

### `Message` (table: `assistant_message`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `conversation_id` | FK → `Conversation` | on_delete=CASCADE | related_name `messages` |
| `role` | CharField(10) | choices: `user`, `assistant` | |
| `content` | TextField | blank | Raw text (question, or the model's markdown). Never rendered as HTML |
| `content_html` | TextField | blank | Sanitized rendering of an answer (markdown → `nh3` allowlist); the only HTML the widget inserts |
| `citations` | JSONField | default `[]` | Articles the answer actually links to |
| `status` | CharField(10) | choices: `streaming`, `complete`, `cancelled`, `error`, `blocked` | `blocked` = output guardrail (prompt-canary) withheld the reply |
| `model`, `input_tokens`, `output_tokens`, `cost_usd`, `latency_ms` | | | Per-reply analytics for `assistant_stats`. **Not** what the budgets read - see `UsageEvent` |
| `feedback` | SmallIntegerField | choices -1, 0, 1 | Reader thumbs up/down |
| `created_at` | DateTimeField | auto_now_add, db_index | Index `assistant_msg_conv_time` on (`conversation`, `created_at`) |

### `UsageEvent` (table: `assistant_usageevent`)
Migration `0003_usageevent`, which also backfills one row per existing assistant reply that recorded usage.

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `user_id` | FK → `CustomUser` | on_delete=**SET_NULL**, null | `related_name='+'` (no reverse accessor) |
| `kind` | CharField(10) | choices: `turn`, `summary` | |
| `model` | CharField(200) | blank | |
| `input_tokens` / `output_tokens` | PositiveIntegerField | default 0 | |
| `cost_usd` | DecimalField(12, 6) | default 0 | |
| `reservation_id` | UUIDField | unique, null | The budget reservation this row settled |
| `adjusts_reservation` | UUIDField | unique, null | Set on the one correcting row written when an earlier charge turned out wrong |
| `outcome` / `estimated` | CharField(10) / BooleanField | | `estimated` = the provider's usage was not known, so the reserved amount was charged |
| `user_uid` | BigIntegerField | null | Account id as a plain number, set by trigger; survives account deletion |
| `created_at` | DateTimeField | default `timezone.now`, db_index | Index `assistant_usage_user_time` on (`user`, `created_at`) |

The append-only spend ledger that the per-user daily token budget and the site-wide monthly spend cap are computed from (`assistant.guardrails`). Deliberately **not** linked to `Conversation` and holding no text: readers can delete their conversations (which cascades to `Message`), and a ledger stored there would let them reset their own budget. Rows outlive account deletion so the month's spend stays accurate.

### `UsageReservation` (table: `assistant_usagereservation`)

What a model call may cost at most, held before it starts so that simultaneous calls cannot pass the same budget check (`assistant/ledger.py`). Settling turns it into exactly one `UsageEvent`. `begun_at` (migration `assistant.0006`) is set just before the provider is called: a reservation that never began lapses without a charge, one that began and was never settled is charged in full.

## `core` app

### `OutboxEvent` (table: `core_outboxevent`)

A side effect outside the database, such as a Telegram announcement, written in the same transaction as the change it belongs to and carried out by the worker (`core/outbox.py`).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `kind` | CharField(48) | db_index | Which registered handler carries it out |
| `key` | CharField(200) | unique | Names the logical event, so it is recorded and delivered once |
| `payload` | JSONField | | Ids only, never text or secrets |
| `state` | CharField(12) | `pending`, `delivering`, `delivered`, `skipped`, `failed`, `unclear`, `settled` | `failed` and `unclear` wait for an operator |
| `attempts`, `max_attempts`, `next_attempt_at`, `lease_until` | | | Bounded retries with growing pauses |
| `last_error` | CharField(200) | blank | Kind of error, without the provider's text |
| `created_at`, `finished_at` | DateTimeField | | |

## `pages` app

### `Feedback` (table: `pages_feedback`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `user_id` | FK → `CustomUser` | on_delete=SET_NULL, null, blank | related_name `feedback_entries` |
| `name` | CharField(150) | blank | |
| `email` | EmailField | blank | |
| `rating` | PositiveSmallIntegerField | choices 1–5 | |
| `comment` | TextField | blank | |
| `created_at` | DateTimeField | auto_now_add | |

`Meta.ordering = ["-created_at"]`; `verbose_name_plural = "Feedback"`.

### `Subscriber` (table: `pages_subscriber`)

| Field | Type | Constraints | Notes |
|---|---|---|---|
| `id` | BigAutoField | PK | |
| `email` | EmailField | unique | |
| `created_at` | DateTimeField | auto_now_add | |

`Meta.ordering = ["-created_at"]`.

## Migration history (for traceability)

| App | Migrations |
|---|---|
| `blog` | `0001_initial` → `0002_post_views_bookmark` → `0003_comment_parent` → `0004_post_seo_description_post_seo_title` → `0005_post_likes` → `0006_post_excerpt_alter_post_category_and_more` → `0007_alter_category_options_alter_bookmark_post_and_more` → `0008_alter_bookmark_unique_together_and_more` → `0009_post_bookmarks` → `0010_alter_post_options_and_more` → `0011_alter_post_options_post_blog_post_views_9a8dee_idx_and_more` → `0012_alter_post_options` → `0013_post_is_approved_post_status_alter_post_is_published` → `0014_notification` → `0015_post_editor_feedback_post_published_at_and_more` → `0016_post_revision_binding` → `0017_backfill_approved_revision` → `0018_stage12e_align_status` → `0019_stage12e_last_editor_and_status_check` |
| `users` | `0001_initial` → `0002_customuser_role` → `0003_loginattempt` → `0004_alter_customuser_avatar` → `0005_alter_customuser_role` → `0006_loginthrottle` → `0007_w1b_account_recovery` → `0008_rfr1_mfa_keys_and_superuser_guard` → `0009_stage12e_username_and_key_guards` |
| `chat` | `0001_initial` → `0002_assistant_handoff` → `0003_retire_legacy_widget` |
| `assistant` | `0001_initial` → `0002_conversations` → `0003_usageevent` → `0004_usage_reservations_chunk_revision` → `0005_usage_attribution_and_adjustments` → `0006_stage12e_reservation_begun` |
| `pages` | `0001_initial` → `0002_subscriber` |
| `core` | `0001_initial` → `0002_append_only_ledgers` → `0003_audit_attribution` → `0004_login_evidence_and_account_ids` → `0005_stage12e_outbox_states` |

This confirms the editorial workflow (`status`, `editor_feedback`, `published_at`, `telegram_announced_at`), 2FA/lockout audit trail, and Telegram integration were all added incrementally after the apps' initial creation — see `git log` for exact dates if needed (not duplicated here per the "don't restate git history" guidance).
