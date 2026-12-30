# Relationships & Referential Behavior

## Foreign key summary

| From | To | On delete | related_name | Nullable | Notes |
|---|---|---|---|---|---|
| `Post.author` | `CustomUser` | **PROTECT** | `posts` | No | An account with posts cannot be deleted |
| `Post.category` | `Category` | **PROTECT** | `posts` | No | A category with posts cannot be deleted |
| `Post.approved_by`, `Post.last_edited_by` | `CustomUser` | **SET_NULL** | (none: `+`) | Yes | |
| `Comment.post` | `Post` | CASCADE | `comments` | No | |
| `Comment.user` | `CustomUser` | CASCADE | `comments` | No | Deleting a user deletes all their comments |
| `Comment.parent` | `Comment` (self) | CASCADE | `replies` | Yes | One level of reply-threading is modeled at the schema level; no UI currently exposes replying |
| `Bookmark.user` | `CustomUser` | CASCADE | `bookmarks` | No | |
| `Bookmark.post` | `Post` | CASCADE | `bookmarked_by` | No | Unique together with `user` |
| `Notification.user` | `CustomUser` | CASCADE | (default `notification_set`) | No | |
| `ChatSession.visitor` | `CustomUser` | **SET_NULL** | `chat_sessions` | Yes | A deleted user's past chat sessions survive, becoming anonymous |
| `ChatSession.agent` | `CustomUser` | **SET_NULL** | `assigned_chats` | Yes | A deleted staff user's assigned chats survive, becoming unassigned |
| `ChatMessage.session` | `ChatSession` | CASCADE | `messages` | No | Deleting a session deletes its full transcript |
| `ChatMessage.sender` | `CustomUser` | **SET_NULL** | (default) | Yes | Message text/sender_name persists even if the sending user is deleted |
| `Feedback.user` | `CustomUser` | **SET_NULL** | `feedback_entries` | Yes | Feedback survives account deletion |
| `ChatSession.conversation` | `assistant.Conversation` | **SET_NULL** | `handoffs` | Yes | Deleting a conversation keeps the human chat, without its transcript |
| `PostChunk.post` | `Post` | CASCADE | `assistant_chunks` | No | Deleting a post removes it from the assistant's index |
| `Conversation.user` | `CustomUser` | CASCADE | `assistant_conversations` | No | Account deletion removes the reader's assistant history |
| `Message.conversation` | `Conversation` | CASCADE | `messages` | No | Readers can delete their own conversations, and with them every message |
| `UsageEvent.user` | `CustomUser` | **SET_NULL** | (none: `+`) | Yes | Spend survives conversation and account deletion, so budgets can't be reset by deleting data |
| `RecoveryCodeDigest.token` | `otp_static.StaticToken` | CASCADE | `recovery_digest` | No | A used or replaced code takes its digest with it |
| `AccountSecurityEvent.actor` / `.target` | `CustomUser` | **SET_NULL** | (none: `+`) | Yes | `actor_uid` / `target_uid` keep the ids as plain numbers |
| `LoginAttempt.username` | *(none — plain string)* | n/a | n/a | n/a | Deliberately not a FK; see [schema.md](schema.md) |

## Many-to-many relationships

| Relationship | Through | Notes |
|---|---|---|
| `Post.likes` ↔ `CustomUser` | Django-managed implicit M2M table | related_name `liked_posts`; toggled by `blog.views.interactions.like_post` |
| `Post.tags` ↔ `taggit.Tag` | `taggit.TaggedItem` (generic, content-type based) | Managed entirely by `django-taggit`; not a project-defined join table |

## Unique constraints

| Model | Constraint | Purpose |
|---|---|---|
| `Category` | `name` unique, `slug` unique | |
| `Post` | `slug` unique | Collision-avoided in `save()` with a numeric suffix loop |
| `Bookmark` | `UniqueConstraint(user, post)` named `unique_bookmark` | Prevents duplicate bookmarks; the view (`bookmark_post`) uses `get_or_create` + delete-if-exists as a toggle, so this constraint is a backstop, not the primary mechanism |
| `Subscriber` | `email` unique | `subscribe_view` uses `get_or_create` on this to avoid duplicate newsletter signups |
| `PostChunk` | `UniqueConstraint(post, chunk_index)` named `assistant_unique_post_chunk` | One row per slice of a post |

## Delete-behavior implications (traced from the models, not assumed)

- **A `Category` or an account with posts cannot be deleted** (`PROTECT`). The admin says which posts are in the way; `delete_account` asks the user to have them reassigned or deleted first.
- **Chat and feedback data intentionally survive user deletion** (`SET_NULL`), preserving support-history and feedback records for site operators even after an account is gone — this is the one place the schema explicitly favors data retention over cascading cleanup.
- **Assistant data follows the reader, spend does not.** Deleting a conversation (self-service) or an account cascades to the conversation's messages, but `UsageEvent` rows only lose their user link. This is what keeps the daily token budget and the monthly spend cap honest: before `UsageEvent` existed the budgets were summed from `Message`, and deleting a conversation reset them.
- **Nothing is deleted by itself.** Old `LoginAttempt`, audit, usage and outbox rows, and conversations if a retention period is set, are removed by the owner's commands `prune_audit_records` and `prune_conversations`, which only report unless told to apply. See [operations-security.md](../security/operations-security.md).

## Role-derived relationships (not FKs, but structurally important)

`CustomUser.role` (a plain `CharField`, not a relation) drives several cross-cutting behaviors documented in [security-architecture.md](../architecture/security-architecture.md):

- `users.twofactor.TWO_FACTOR_REQUIRED_ROLES = {"admin", "editor", "author"}` — which roles must complete TOTP enrollment.
- `users.signals.SINGLE_SESSION_ROLES = {"admin", "editor", "author"}` — which roles keep a single session. A new one replaces it once it has passed the second factor.
- `chat.models.SUPPORT_ROLES = ('admin', 'editor')` — which roles can act as live-chat support agents (`chat.permissions.is_support_agent`).
- `users.views.PUBLIC_LOGIN_ROLES = ("editor", "author", "contributor", "reader")` — which roles are selectable on the public login form (`admin` must use `/admin/`).

These are **application-level policy sets**, independent of the separate Django `Group`/`Permission` system created by `blog/management/commands/setup_roles.py` (see [security-architecture.md](../architecture/security-architecture.md) for how the two systems relate).
