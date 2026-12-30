# Football Hub — Software Design Documentation

This documentation describes the **actual current implementation** of the Football Hub Django project, produced by reading the source code directly (models, views, URLs, forms, middleware, signals, services, consumers, templates, static assets, and settings) rather than from feature intent or filenames. Where something couldn't be confirmed from the code, it's marked "Not determinable from the current codebase" rather than assumed.

Football Hub is a Django 5.2 monolith: server-rendered templates + Bootstrap 5 + a small amount of HTMX, an AI Football Assistant (PydanticAI, streamed over SSE, with handoff to staff over Django Channels WebSockets), a Redis-backed job worker, and a single PostgreSQL database with pgvector. It is **not** a live football-data platform — there is no fixtures/scores/standings feature; "Champions League," "La Liga," etc. in the navbar are editorial content categories, not live sports data. See [architecture/system-architecture.md](architecture/system-architecture.md) for the full picture.

## Contents

### Application security case study
- [case-study/application-security-case-study.md](case-study/application-security-case-study.md) — how the application was assessed, threat-modelled, corrected and tested before release v1.0.0, and what is still open
- [case-study/security-assessment-results.md](case-study/security-assessment-results.md) — every number in it with its source and the tested version

### System design
- [architecture/README.md](architecture/README.md) — architecture documentation index, plus architecture decisions and feature traceability
- [architecture/system-architecture.md](architecture/system-architecture.md) — high-level component diagram and layer-by-layer explanation
- [architecture/application-architecture.md](architecture/application-architecture.md) — internal Django structure: routing, views, forms, services, middleware, per-app breakdown
- [architecture/security-architecture.md](architecture/security-architecture.md) — authentication, authorization, session security, application security controls
- [architecture/deployment-architecture.md](architecture/deployment-architecture.md) — the two ways to start it with Docker, environment variables, database, Redis, secrets
- [deployment/README.md](deployment/README.md) — cloud deployment index; [deployment/aws.md](deployment/aws.md) (AWS/ECS) and [deployment/gcp.md](deployment/gcp.md) (GCP/Cloud Run), written for the version of August 2026 and not tried with v1.0.0
- [security.md](security.md) — DevSecOps pipeline: SAST, dependency/secret/container scanning, the rules for a merge, and how to run the same scans locally
- [architecture/data-flow.md](architecture/data-flow.md) — six data flow diagrams covering auth, publishing, search, chat, Telegram, feedback/subscription
- [architecture/authentication-flow.md](architecture/authentication-flow.md) — the complete login → lockout/CAPTCHA → 2FA → session flowchart
- [architecture/realtime-chat-flow.md](architecture/realtime-chat-flow.md) — Django Channels architecture with sequence diagrams
- [architecture/technology-stack.md](architecture/technology-stack.md) — every confirmed technology in use, grouped by layer
- [architecture/ai-football-assistant.md](architecture/ai-football-assistant.md) — the AI assistant: ADR, guardrails, rollout runbook, and [choosing a model provider](architecture/ai-football-assistant.md#choosing-a-model-provider) (hosted, local Ollama, or free tiers)

### Database design
- [database/README.md](database/README.md) — database documentation index
- [database/erd.md](database/erd.md) — Entity-Relationship Diagram (Mermaid)
- [database/schema.md](database/schema.md) — full field-by-field table definitions and migration history
- [database/relationships.md](database/relationships.md) — FK delete behavior, M2M relationships, unique constraints, cascade risks
- [database/data-dictionary.md](database/data-dictionary.md) — flat field reference across all models

### UI wireframes
- [wireframes/README.md](wireframes/README.md) — wireframes index, global layout, and confirmed dead/orphaned frontend code
- [wireframes/home-page.md](wireframes/home-page.md), [authentication.md](wireframes/authentication.md), [blog.md](wireframes/blog.md), [post-detail.md](wireframes/post-detail.md), [search.md](wireframes/search.md), [profile.md](wireframes/profile.md), [comments.md](wireframes/comments.md), [live-chat.md](wireframes/live-chat.md), [support-inbox.md](wireframes/support-inbox.md), [notifications.md](wireframes/notifications.md), [2fa.md](wireframes/2fa.md), [feedback.md](wireframes/feedback.md), [admin.md](wireframes/admin.md)

### Security reviews
- [security/operations-security.md](security/operations-security.md) — running the site safely: limits, TLS and cookies, secrets, logs and retention, background jobs, backups, upgrades and rollback, being locked out
- [security/mfa-key-management.md](security/mfa-key-management.md) — the keys behind authenticator secrets and recovery codes: storage, rotation, custody and loss
- [security/authorization-matrix.md](security/authorization-matrix.md) — who may do what, for the site, the admin and the chat
- [security/w0-local-hardening-2026-12-26.md](security/w0-local-hardening-2026-12-26.md) — record of the first local hardening round (separate database and Redis accounts, secret files)
- [security/review-2026-12-21.md](security/review-2026-12-21.md) — code review of that date: findings, fixes, tests, verification and what was open then

### Existing project documentation (preserved, not duplicated here)
- [../SECURITY_AUDIT_2026-08-10.md](../SECURITY_AUDIT_2026-08-10.md) — dependency vulnerability audit and Django deployment-check findings
- [../TELEGRAM.md](../TELEGRAM.md) — Telegram announcement integration setup/behavior
- [../TESTING.md](../TESTING.md) — pytest setup and test-coverage backlog
- [security/csp/CSP_NOTES.md](security/csp/CSP_NOTES.md) — the Content Security Policy, directive by directive, and its limits
- [security/csp/CSP_BROWSER_TESTING.md](security/csp/CSP_BROWSER_TESTING.md) — log of the first CSP browser check, 2026-08-10

## Issues discovered during this documentation effort

Recorded here because they were surfaced by cross-checking the codebase against itself and against the project's own prior documentation — not invented, and not fixed as part of this documentation-only task.

| # | Finding | Where |
|---|---|---|
| 1 | *(Resolved.)* At the time, `CustomUser.role` and the Django Group/Permission system (created by `setup_roles`) were two separate mechanisms with no code path that assigned a user to their matching Group automatically. `users.signals.sync_role_group` (a `post_save` signal on `CustomUser`) now keeps them in sync on every role change, and `manage.py backfill_user_roles` repairs any pre-existing account whose Group membership had drifted from its `role`. | `users/signals.py`, `users/management/commands/backfill_user_roles.py` |
| 2 | *(Resolved.)* At the time, the "Contributor" Django Group had no corresponding `CustomUser.role` value (`role` choices were only `admin`/`editor`/`author`/`reader`). `contributor` is now a full `ROLE_CHOICES` value, assignable through the Django admin's role selector and usable to log in via the public `/login/` form. | `users/models.py: CustomUser.ROLE_CHOICES`, `users/admin.py`, `users/views.py: PUBLIC_LOGIN_ROLES` |
| 3 | *(Resolved.)* `Post.category` was `on_delete=CASCADE`, so deleting a `Category` deleted every post in it. It is `PROTECT` now: a category with posts cannot be deleted. | `blog/models/post.py` |
| 4 | *(Resolved.)* `Post.author` was `on_delete=CASCADE`, so deleting an account deleted every post it had written. It is `PROTECT` now: an account with posts cannot be deleted. | `blog/models/post.py`, `users/views.py: delete_account` |
| 5 | *(Resolved.)* `blog/views/comments.py: delete_comment` had no URL. It is linked from the post page now, for one's own comments. | `blog/urls.py`, `blog/views/comments.py`, `templates/blog/post_detail.html` |
| 6 | *(Resolved.)* `blog/views/search.py` repeated the query of `blog/services/search.py: search_posts_queryset` instead of calling it. It calls it now. | `blog/services/search.py`, `blog/views/search.py` |
| 7 | Several template components are defined but never included by any live page: `article_grid.html` (references a `worldcup_posts` variable no view ever sets — implies an unbuilt "World Cup" content section), `bullet_links.html`, `featured_article.html`, `news_feed.html`, `components/sidebar.html`, `blog/includes/sidebar.html` (a second, also-unused sidebar), `slider.html` (+ its JS/CSS). | `templates/components/`, `templates/blog/includes/` |
| 8 | Footer "Quick Links" (News/About/Contact) and "Latest News" links (Match Reports/Transfer News/Player Interviews/Match Predictions/**League Standings**) are dead `href="#"` placeholders. "League Standings" implies a feature with zero backend support anywhere in the codebase. The homepage CTA band's "Get notified" button is also a dead link, not wired to the working `/subscribe/` endpoint the footer newsletter form *does* use correctly. | `templates/components/footer.html`, `templates/components/cta_band.html` |
| 9 | *(Resolved.)* `post_detail.html` had a status-badge branch for a `"pending"` value that `Post.status` does not have. It is gone. | `templates/blog/post_detail.html` |
| 10 | *(Partially resolved since this table was written.)* At the time, no `Procfile`, deployment script, Dockerfile, or CI/CD configuration existed. A `Dockerfile` + Compose setup now exists (see [architecture/deployment-architecture.md](architecture/deployment-architecture.md)) and resolves the production start command and media-serving gap via Nginx. A CI/CD **security** pipeline now exists (`.github/workflows/security.yml`, see [security.md](security.md)) — but it's scanning/testing only, not deployment automation; there is still no automated build/push/deploy job. | Confirmed by filesystem search; also flagged independently in `SECURITY_AUDIT_2026-08-10.md` §8 |
| 11 | *(Resolved.)* `docs/security/csp/CSP_NOTES.md` described flag images from `https://flagcdn.com` and a `match_block.html` template that no longer existed. It has been rewritten from the current code. | `docs/security/csp/CSP_NOTES.md` |
| 12 | *(Resolved.)* CKEditor 4 (bundled by `django-ckeditor`) was end-of-life. It was replaced by `django-prose-editor`. | `requirements.txt` |
| 13 | *(Resolved.)* CSP was sent as Report-Only. It is enforced now whenever `DEBUG` is off. | `config/settings.py: CONTENT_SECURITY_POLICY` |

This table records what the original documentation pass found; items marked *Resolved* were fixed later. Fixes from the 2026-12-21 code review are recorded separately in [security/review-2026-12-21.md](security/review-2026-12-21.md).

## Validation performed

This is the record of the run on 2026-12-21, after the fixes of that day's code review. The results for v1.0.0, with 1,369 tests, are in [case-study/security-assessment-results.md](case-study/security-assessment-results.md#4-tests-and-checks); later runs are in GitHub Actions.

```text
python manage.py check                        → 0 errors, 1 warning (ckeditor.W001, see issue #12)
python manage.py makemigrations --check       → No changes detected
python -m pytest --collect-only               → 407 tests
targeted pytest run (changed areas)           → 242 passed, 1 environment-dependent failure
```

The targeted run, the one failure and what has not been run yet are explained in [security/review-2026-12-21.md § Verification](security/review-2026-12-21.md#verification). The original documentation pass ran 134 tests, all passing.
