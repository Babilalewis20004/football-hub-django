# Database Design

Football Hub persists data in a single **PostgreSQL** database (with the pgvector extension) via the Django ORM. There is no read replica and no secondary datastore for application data. Redis, when configured, holds only what may be lost: the Channels layer, the cache with the request counters, and the job queue. See [system-architecture.md](../architecture/system-architecture.md) for how the database fits into the overall system.

Migrations run as the owner role; the application connects as a second role that can read and write rows but not change the schema, and for which the audit, usage and sign-in records are append-only (see [schema.md](schema.md)).

## Contents

- [erd.md](erd.md) — Entity-Relationship Diagram (Mermaid) of the accounts, articles, chats and the assistant, without the tables for account security and outside messages, plus a summary of third-party tables that exist in the schema but aren't defined in this codebase.
- [schema.md](schema.md) — Field-by-field table definitions, grouped by Django app, with the migration history that produced them. The account-recovery tables are documented on their model classes instead.
- [relationships.md](relationships.md) — Foreign key `on_delete` behavior, many-to-many relationships, unique constraints, and the delete-cascade risks they create.
- [data-dictionary.md](data-dictionary.md) — Flat reference of the fields that need an explanation, with defaults and behavioral notes.

## Apps and their models

| Django app | Models |
|---|---|
| `users` | `CustomUser` (custom `AUTH_USER_MODEL`), `LoginAttempt`, `LoginThrottle`, `RecoveryThrottle`, `RecoveryAddress`, `AccountSecurityGrant`, `AccountSecurityEvent`, `MfaKey`, `RecoveryCodeDigest` |
| `blog` | `Category`, `Post`, `Comment`, `Bookmark`, `Notification` |
| `chat` | `ChatSession`, `ChatMessage` |
| `pages` | `Feedback`, `Subscriber` |
| `assistant` | `PostChunk`, `Conversation`, `Message`, `UsageEvent`, `UsageReservation` |
| `core` | `OutboxEvent` |

`config` (the Django project package) defines no models of its own.

## Scope note

This documentation covers only what the model classes and migrations actually define. There is no `League`, `Match`, `Fixture`, `Team`, or `Standing` model anywhere in the codebase — the navbar's "Champions League", "La Liga", "Premier League", "Serie A" links are `Category` rows (editorial content taxonomy), not live football data. See [wireframes/home-page.md](../wireframes/home-page.md) for how this is presented in the UI.
