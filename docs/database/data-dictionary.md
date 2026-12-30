# Data Dictionary

Flat reference of the fields that need an explanation, model by model. Primary keys, most inherited fields and the tables for sign-in counters, recovery addresses and one-time authorisations are left out. For type/constraint detail see [schema.md](schema.md); for FK/M2M behavior see [relationships.md](relationships.md).

## `users.CustomUser`

| Field | Type | Default | Description |
|---|---|---|---|
| `username` | CharField | — | Inherited from `AbstractUser`; login identifier |
| `email` | EmailField | `""` | Inherited |
| `password` | CharField | — | Inherited; stored as a salted hash via Django's password hashing (PBKDF2 by default) |
| `bio` | TextField | `None`/blank | Free-text profile bio |
| `avatar` | ImageField | `avatars/default.jpg` | Profile picture, stored under `MEDIA_ROOT/avatars/` |
| `favorite_team` | CharField | `""` | Free-text; not linked to any structured team/league data |
| `role` | CharField | `reader` | One of `admin`, `editor`, `author`, `contributor`, `reader` — the application-level role, kept in sync with Django Group membership by `users.signals.sync_role_group` (see [security-architecture.md](../architecture/security-architecture.md)). Defaults to `reader` for every new account; a public user can never set it directly (`RegisterForm` has no `role` field). |

## `users.LoginAttempt`

| Field | Type | Default | Description |
|---|---|---|---|
| `username` | CharField | — | Raw submitted login username (may not correspond to a real account) |
| `ip_address` | GenericIPAddressField | `None` | `REMOTE_ADDR`, or the header named by `CLIENT_IP_HEADER` when a trusted proxy overwrites it (`X-Real-IP` behind the bundled Nginx). Never `X-Forwarded-For`'s first entry, which the client controls |
| `successful` | BooleanField | `False` | Whether this attempt authenticated successfully |
| `reason` | CharField | `""` | Machine-readable failure/success reason code (see [schema.md](schema.md) for the full list) |
| `timestamp` | DateTimeField | now | When the attempt was recorded |

## `users.MfaKey`

| Field | Type | Default | Description |
|---|---|---|---|
| `kind` / `key_id` | CharField | — | Which key: `seed` or `pepper`, and its id in the key file |
| `state` | CharField | — | `active` (written with), `readable`, or `retired` |
| `fingerprint` | CharField | — | Short hash that identifies the key without revealing it |

## `users.RecoveryCodeDigest`

| Field | Type | Default | Description |
|---|---|---|---|
| `token` | OneToOne(StaticToken) | — | The unused recovery code |
| `pepper_id` / `digest` | CharField | — | Keyed digest bound to the account and device; the code is not recoverable from it |

## `users.AccountSecurityEvent`

| Field | Type | Default | Description |
|---|---|---|---|
| `actor` / `target` | FK(CustomUser) | `None` | Nulled when the account is deleted |
| `actor_uid` / `target_uid` | BigIntegerField | trigger | The same ids as plain numbers; never cleared |

## `blog.Category`

| Field | Type | Default | Description |
|---|---|---|---|
| `name` | CharField | — | Display name (e.g. "Premier League", "Transfers") — these are editorial content buckets, not live league/competition data |
| `slug` | SlugField | auto-derived | URL segment, e.g. `/category/premier-league/` |

## `blog.Post`

| Field | Type | Default | Description |
|---|---|---|---|
| `title` | CharField | — | Post headline; minimum 5 characters enforced by `PostForm.clean_title` |
| `slug` | SlugField | auto-derived | Permalink segment; recomputed only when the title changes. `post`, `post-1`, … for titles with no ASCII letters or digits |
| `author` | FK(CustomUser) | — | Set to `request.user` on creation; not editable via the form |
| `category` | FK(Category) | — | Selected by the author/editor |
| `content` | ProseEditorField | — | HTML from the editor; sanitized by `blog.sanitize.clean_html` in `Post.save()` on every write path, including the Django admin |
| `featured_image` | ImageField | `None` | Stored under `MEDIA_ROOT/posts/` |
| `excerpt` | TextField | auto-derived | Auto-filled with plain text (tags stripped, entities decoded) from `content`, 200 characters, if left blank. Shown on homepage cards |
| `tags` | TaggableManager | `[]` | Free-form tags via django-taggit |
| `views` | PositiveIntegerField | `0` | One per reader and published article in 30 minutes |
| `likes` | M2M(CustomUser) | `[]` | Toggled via the like button |
| `created_at` | DateTimeField | now | Set once, at creation |
| `updated_at` | DateTimeField | now | Updated on every save |
| `is_published` | BooleanField | `False` | Public-visibility flag, set by publishing; always agrees with `status` |
| `is_approved` | BooleanField | `False` | Editorial-approval flag, set by approving |
| `revision` | PositiveIntegerField | `1` | Goes up with every change to a reviewed field |
| `approved_revision` / `approved_by` / `approved_at` | — | `None` | Which revision was approved, by whom and when |
| `last_edited_by` | FK(CustomUser) | `None` | Who made the current revision; that person may not approve it |
| `status` | CharField | `draft` | Workflow state — see [data-flow.md](../architecture/data-flow.md) for the full transition diagram |
| `editor_feedback` | TextField | `""` | Editor's free-text note when requesting changes |
| `status_changed_at` | DateTimeField | `None` | Timestamp of the most recent `status` transition |
| `published_at` | DateTimeField | `None` | Set when the post is published |
| `telegram_announced_at` | DateTimeField | `None` | Set only if the Telegram announcement send succeeded |
| `seo_title` | CharField | `""` | Optional override for `<title>`/OG title |
| `seo_description` | TextField | `""` | Optional override for meta description/OG description |

## `blog.Comment`

| Field | Type | Default | Description |
|---|---|---|---|
| `post` | FK(Post) | — | Parent post |
| `user` | FK(CustomUser) | — | Comment author; anonymous users are redirected to login before this is ever set |
| `parent` | FK(Comment) | `None` | Self-referential; models one level of reply-threading (schema-level only — no UI writes a non-null `parent`) |
| `content` | TextField | — | Comment body, at most 2000 characters (form); rendered as escaped text in the template, not `\|safe` |
| `created_at` | DateTimeField | now | |

## `blog.Bookmark`

| Field | Type | Default | Description |
|---|---|---|---|
| `user` | FK(CustomUser) | — | |
| `post` | FK(Post) | — | |
| `created_at` | DateTimeField | now | |

## `blog.Notification`

| Field | Type | Default | Description |
|---|---|---|---|
| `user` | FK(CustomUser) | — | Recipient |
| `message` | CharField | — | Free-text notification body, e.g. `"Your post '…' was approved and is pending publication."` |
| `created_at` | DateTimeField | now | |
| `is_read` | BooleanField | `False` | Marked read in bulk when the author/editor dashboard is opened |

## `chat.ChatSession`

| Field | Type | Default | Description |
|---|---|---|---|
| `visitor` | FK(CustomUser) | `None` | The logged-in reader whose assistant conversation was handed off; null only after account deletion or for chats from the retired anonymous widget |
| `visitor_name` | CharField | — | Display name shown to staff (the account's full name or username) |
| `conversation` | FK(assistant.Conversation) | `None` | The assistant conversation this chat continues; its transcript is shown to staff |
| `agent` | FK(CustomUser) | `None` | The staff member (`admin`/`editor`) who claimed this chat |
| `status` | CharField | `open` | `open` or `closed` |
| `created_at` | DateTimeField | now | |
| `updated_at` | DateTimeField | now | Bumped on every new message and status change |

## `chat.ChatMessage`

| Field | Type | Default | Description |
|---|---|---|---|
| `session` | FK(ChatSession) | — | |
| `sender` | FK(CustomUser) | `None` | Null for anonymous-visitor messages and system messages (e.g. "This chat has been closed.") |
| `sender_name` | CharField | — | Denormalized display name, preserved even if `sender` is later deleted |
| `is_staff_message` | BooleanField | `False` | Distinguishes visitor vs. staff messages for styling and unread-count logic |
| `body` | TextField | — | Message text |
| `created_at` | DateTimeField | now | |
| `is_read` | BooleanField | `False` | Only tracked for non-staff (visitor) messages, set while the assigned agent has the chat open; drives `chat.services.get_unread_count` |

## `assistant.PostChunk`

| Field | Type | Default | Description |
|---|---|---|---|
| `post` | FK(Post) | — | Published post this slice belongs to |
| `chunk_index` | PositiveIntegerField | — | Position of the slice within the post |
| `content` | TextField | — | Plain text that was embedded (title, category and tags prefixed) |
| `content_hash` | CharField | — | sha256 of `content`, for embedding reuse on re-index |
| `embedding` | VectorField(1536) | — | Embedding vector for semantic search |
| `embedding_model` | CharField | — | `"<provider>:<model>"` that produced `embedding` |
| `search_vector` | SearchVectorField | `None` | Postgres full-text vector for keyword search |
| `created_at` | DateTimeField | now | |

## `assistant.Conversation`

| Field | Type | Default | Description |
|---|---|---|---|
| `id` | UUIDField | random | Unguessable id used in API URLs |
| `user` | FK(CustomUser) | — | Owner; every endpoint filters by it |
| `title` | CharField | `""` | First question, truncated |
| `summary` | TextField | `""` | Rolling summary of older turns |
| `summarized_through_id` | PositiveBigIntegerField | `None` | Last message folded into `summary` |
| `status` | CharField | `active` | `active`, `escalated` (handed to staff) or `archived` |
| `created_at` / `updated_at` | DateTimeField | now | |

## `assistant.Message`

| Field | Type | Default | Description |
|---|---|---|---|
| `conversation` | FK(Conversation) | — | |
| `role` | CharField | — | `user` or `assistant` |
| `content` | TextField | `""` | Raw question or answer markdown; never rendered as HTML |
| `content_html` | TextField | `""` | Sanitized answer HTML shown in the widget |
| `citations` | JSONField | `[]` | Linked articles: `post_id`, `slug`, `title`, `url` |
| `status` | CharField | `complete` | `streaming`, `complete`, `cancelled`, `error`, `blocked` |
| `model` | CharField | `""` | Model that produced the reply |
| `input_tokens` / `output_tokens` | PositiveIntegerField | `0` | Per-reply analytics (budgets read `UsageEvent`) |
| `cost_usd` | DecimalField | `0` | Per-reply analytics |
| `latency_ms` | PositiveIntegerField | `None` | Time to finish the reply |
| `feedback` | SmallIntegerField | `0` | -1, 0 or 1 from the reader |
| `created_at` | DateTimeField | now | |

## `assistant.UsageEvent`

| Field | Type | Default | Description |
|---|---|---|---|
| `user` | FK(CustomUser) | `None` | Who the spend is charged to; nulled (not deleted) when the account is deleted |
| `kind` | CharField | — | `turn` (an answer, including failed or cancelled ones) or `summary` (background summarisation) |
| `model` | CharField | `""` | |
| `input_tokens` / `output_tokens` | PositiveIntegerField | `0` | Summed for the per-user daily token budget |
| `cost_usd` | DecimalField | `0` | Summed for the site-wide monthly spend cap |
| `adjusts_reservation` | UUIDField | `None` | The reservation whose charge this row corrects; at most one per reservation |
| `user_uid` | BigIntegerField | trigger | Account id as a plain number; kept after account deletion |
| `created_at` | DateTimeField | now | |

## `assistant.UsageReservation`

| Field | Type | Default | Description |
|---|---|---|---|
| `reserved_tokens` and the reserved cost | — | — | The most a model call may use, held while it runs |
| `state` | CharField | `active` | `active`, `settled` or `expired` |
| `begun_at` | DateTimeField | `None` | Set just before the provider is called. Never begun: no charge |

## `core.OutboxEvent`

| Field | Type | Default | Description |
|---|---|---|---|
| `kind` / `key` | CharField | — | What to do, and the name that makes it happen once |
| `payload` | JSONField | `{}` | Ids only |
| `state` | CharField | `pending` | `failed` and `unclear` wait for an operator (`manage.py outbox_dispatch --list`) |

## `pages.Feedback`

| Field | Type | Default | Description |
|---|---|---|---|
| `user` | FK(CustomUser) | `None` | Populated automatically if the submitter is authenticated |
| `name` | CharField | `""` | Falls back to the user's full name/username if authenticated and left blank |
| `email` | EmailField | `""` | Falls back to the user's account email if authenticated and left blank |
| `rating` | PositiveSmallIntegerField | — | 1–5 star rating, required |
| `comment` | TextField | `""` | Optional free-text, at most 4000 characters (form) |
| `created_at` | DateTimeField | now | |

## `pages.Subscriber`

| Field | Type | Default | Description |
|---|---|---|---|
| `email` | EmailField | — | Unique; newsletter signup, no confirmation/double opt-in flow exists |
| `created_at` | DateTimeField | now | |
