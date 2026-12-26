# Football Hub

[![Security Pipeline](https://github.com/Babilalewis20004/football-hub-django/actions/workflows/security.yml/badge.svg)](https://github.com/Babilalewis20004/football-hub-django/actions/workflows/security.yml)
[![CodeQL](https://github.com/Babilalewis20004/football-hub-django/actions/workflows/codeql.yml/badge.svg)](https://github.com/Babilalewis20004/football-hub-django/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Football Hub is a Django 5.2 editorial platform for publishing and discussing
football content. Articles go through an editorial workflow (draft → review →
approval → publish) with role-based permissions, and readers can comment,
like and bookmark. An **AI Football Assistant** answers questions from the
site's published articles and hands the conversation to a human support agent
over WebSockets when it can't help.

It is a server-rendered monolith (Django templates, Bootstrap 5, a little
HTMX) served by Daphne over ASGI, backed by PostgreSQL with pgvector, with
Redis for real-time messaging, caching and background jobs.

## Contents

- [Screenshots](#screenshots)
- [Features](#features)
- [Architecture](#architecture)
- [Security](#security)
- [Getting started](#getting-started)
- [Trying the AI assistant](#trying-the-ai-assistant)
- [Configuration](#configuration)
- [Project structure](#project-structure)
- [Testing](#testing)
- [Documentation](#documentation)
- [Known limitations](#known-limitations)

## Screenshots

| Homepage | Post detail |
|---|---|
| ![Homepage](docs/screenshots/homepage.png) | ![Post detail](docs/screenshots/post-detail.png) |

| Editorial workflow (Editor dashboard) | Author dashboard |
|---|---|
| ![Editor dashboard](docs/screenshots/editor-dashboard.png) | ![Author dashboard](docs/screenshots/author-dashboard.png) |

| Support inbox (live chat) | Login (role-based + 2FA) |
|---|---|
| ![Support inbox](docs/screenshots/support-inbox.png) | ![Login](docs/screenshots/login.png) |

## Features

- **Editorial workflow.** Five roles (Admin, Editor, Author, Contributor,
  Reader) with draft, in-review, needs-changes, approved and published
  states. Authors can edit their own posts only while they are drafts or
  sent back for changes, so nothing goes live without review. New accounts
  start as Readers. See the
  [editorial action matrix](docs/architecture/security-architecture.md#editorial-action-matrix).
- **AI Football Assistant.** A PydanticAI agent with read-only tools over
  published articles and the reader's own profile. It uses hybrid search
  (pgvector + PostgreSQL full-text), streams replies over server-sent events,
  and enforces per-user rate limits, token budgets and a site-wide monthly
  spend cap. Works with Anthropic or OpenAI, or for free with a local
  **Ollama** model. Off by default, with a staged rollout.
  See [ai-football-assistant.md](docs/architecture/ai-football-assistant.md).
- **Human handoff and support inbox.** The assistant can hand a conversation
  to staff. Staff answer in a real-time inbox (Django Channels WebSockets,
  Redis channel layer).
- **Account security.** Mandatory TOTP 2FA for privileged roles
  (`django-otp`, with recovery codes), progressive CAPTCHA and account
  lockout, single-session enforcement for staff, and a 5-minute inactivity
  timeout that also applies to open WebSockets.
- **Security pipeline.** SAST, dependency, secret and container scanning,
  DAST and the test suite on every push. See [docs/security.md](docs/security.md).
- **Telegram announcements (optional).** Posts to a Telegram channel when an
  article is published. See [TELEGRAM.md](TELEGRAM.md).

## Architecture

```mermaid
flowchart LR
    Browser -->|HTTPS| Nginx
    Nginx -->|/media/| Media[(media volume)]
    Nginx -->|HTTP, WebSocket, SSE| Web["web: Daphne (ASGI)<br/>users · blog · chat · pages · assistant"]
    Web --> PG[(PostgreSQL 16<br/>+ pgvector)]
    Web --> Redis[(Redis<br/>0 channels · 1 cache · 2 jobs)]
    Redis --> Worker["worker: rqworker<br/>indexing · summaries"]
    Worker --> PG
    Web -.->|prompts, tool results| LLM["Model provider<br/>Anthropic / OpenAI / Ollama"]
    Worker -.->|embeddings, summaries| LLM
```

| Layer | Technology |
|---|---|
| Web | Django 5.2.17, Daphne 4.2 (ASGI), Django Channels 4.3, WhiteNoise |
| Data | PostgreSQL 16 with pgvector (`pgvector/pgvector:pg16`), Redis 7 |
| AI assistant | PydanticAI 2.80 (`pydantic-ai-slim[anthropic,openai]`), django-rq |
| Front end | Django templates, Bootstrap 5.3, HTMX 1.9, vanilla JS (no build step) |
| Security | django-otp, django-simple-captcha, django-csp 4.0, nh3 |
| Runtime | Python 3.12, Docker Compose, Nginx |

Every dependency, and where it is used, is listed in
[technology-stack.md](docs/architecture/technology-stack.md).
The design docs are written from the code, not from intent:

- [System architecture](docs/architecture/system-architecture.md) and
  [application architecture](docs/architecture/application-architecture.md)
  (per-app models, views, services)
- [Security architecture](docs/architecture/security-architecture.md):
  authentication, authorization, sessions, application controls, known gaps
- [AI assistant](docs/architecture/ai-football-assistant.md): ADR, guardrails,
  rollout runbook, model providers
- [Authentication flow](docs/architecture/authentication-flow.md),
  [real-time chat flow](docs/architecture/realtime-chat-flow.md),
  [data flow](docs/architecture/data-flow.md)
- [Deployment architecture](docs/architecture/deployment-architecture.md):
  topology, every environment variable, dev vs. production
- Database: [ERD](docs/database/erd.md), [schema](docs/database/schema.md),
  [relationships and cascade risks](docs/database/relationships.md),
  [data dictionary](docs/database/data-dictionary.md)

## Security

### Controls at a glance

| Area | Control | Where |
|---|---|---|
| Authentication | Role must match the account; generic errors; no username enumeration | `users/views.py` |
| Brute force | Per-username lockout after 5 failures; CAPTCHA after 2; wrong CAPTCHAs never count, so nobody can lock an account without guessing passwords | `users/security.py` |
| 2FA | TOTP mandatory for Admin, Editor and Author, enforced by middleware on every request including `/admin/`; throttled verification; one-time recovery codes | `users/twofactor.py`, `users/middleware.py` |
| Sessions | DB-backed; 5-minute inactivity timeout; single session for staff; WebSockets re-check logout, timeout and 2FA on every message and close with `4403` | `users/middleware.py`, `chat/permissions.py`, `chat/consumers.py` |
| Authorization | Django Groups kept in sync with `role` by a signal; object-level ownership and status checks for authors | `users/signals.py`, `blog/views/posts.py` |
| XSS | Auto-escaping; post HTML sanitized with nh3 in `Post.save()`, so admin and shell writes are covered too; assistant output rendered through a tag and link allowlist | `blog/models/post.py`, `assistant/guardrails.py` |
| LLM | Tools scoped to published posts and the requesting user's own data, the only write being a handoff to staff; prompt-leak canary; per-user rate limits, token budgets and a spend ledger that deleting conversations cannot reset | `assistant/` |
| Abuse limits | Chat messages capped at 4000 characters and 20 per 10 s; CSP report bodies capped at 16 KiB | `chat/consumers.py`, `config/views.py` |
| Logging | Separate rotating `security`, `errors`, `activity` and CSP logs; client IP never taken from `X-Forwarded-For` | `config/settings.py`, `users/security.py` |
| Headers | CSP (nonce-based, **Report-Only**), `X-Frame-Options: DENY`, `nosniff`, `same-origin` referrer, HttpOnly cookies; HTTPS settings driven by environment | `config/settings.py` |

Full detail, with file references, is in
[security-architecture.md](docs/architecture/security-architecture.md).

### Reviews and testing

- **Code review, 2026-12-21:** 11 findings fixed, including WebSocket
  session revocation, CAPTCHA-driven lockout, post-review edits and a
  resettable spend budget. Each has a test; open items are listed.
  See [docs/security/review-2026-12-21.md](docs/security/review-2026-12-21.md).
- **Penetration test:** a manual test of a live deployment from a separate
  Kali Linux host: reconnaissance, enumeration and scanning (Nmap, Gobuster,
  Nikto, Nessus), then exploitation, verification and remediation with
  Metasploit. The test instance (Docker Compose on Ubuntu 24.04) has since
  been decommissioned.
  See the [penetration test report (PDF)](Football-Hub-Penetration-Test-Report.pdf).
- **Dependency audit:** [SECURITY_AUDIT_2026-08-10.md](SECURITY_AUDIT_2026-08-10.md).

### CI pipeline

Every push runs [`.github/workflows/security.yml`](.github/workflows/security.yml);
its `security-gate` job combines the results into one status check that
branch protection on `main` can require.
[docs/security.md](docs/security.md) explains each job and how to run the
scans locally.

| Job | Purpose |
|---|---|
| Test suite | `pytest` against PostgreSQL with pgvector |
| Django deploy checks | `manage.py check --deploy` with production settings |
| Bandit, Semgrep | SAST (SARIF uploaded to the GitHub Security tab) |
| CodeQL | SAST, separate workflow, also scheduled |
| pip-audit | Known CVEs in pinned Python dependencies |
| Gitleaks | Committed secrets |
| Trivy | Filesystem and container image vulnerabilities |
| OWASP ZAP | DAST baseline scan against the running app |

## Getting started

Requires Docker with Compose v2. Docker Compose starts the app, PostgreSQL,
Redis and the job worker; migrations and role setup run automatically.

```bash
git clone https://github.com/Babilalewis20004/football-hub-django.git
cd football-hub-django
cp .env.example .env        # Windows PowerShell: Copy-Item .env.example .env
# Edit .env: set SECRET_KEY to a long random value.
python docker/init_local_secrets.py   # database and Redis passwords in ./.secrets
docker compose up --build -d
docker compose exec web python manage.py createsuperuser
```

Then open <http://localhost:8000>. Register a reader account at
`/users/register/`, or sign in to `/admin/` with the superuser to promote
users to Author or Editor. Privileged roles are asked to enrol in 2FA at
their first login.

The [deployment guide](docs/deployment.md) covers native (non-Docker)
setup, troubleshooting and the production Compose file. For cloud
deployments see [AWS](docs/deployment/aws.md) or [GCP](docs/deployment/gcp.md).

## Trying the AI assistant

The assistant is off by default. To try it, set these in `.env`, pick a
model from the options below, then run
`docker compose up -d --force-recreate web worker`:

```ini
ASSISTANT_ENABLED=True
ASSISTANT_STAFF_ONLY=False      # default True: only staff see it
ASSISTANT_ROLLOUT_PERCENT=100
```

| Option | Cost | Settings |
|---|---|---|
| **Ollama** (local model) | Free | Install [Ollama](https://ollama.com), run `ollama pull qwen2.5:7b`, then set `ASSISTANT_MODEL=ollama:qwen2.5:7b` and `OLLAMA_BASE_URL=http://host.docker.internal:11434/v1` |
| Offline test model | Free | `ASSISTANT_MODEL=loadtest:stream` and `ASSISTANT_ALLOW_LOADTEST_MODEL=True`. Canned replies, for checking the UI only |
| Anthropic or OpenAI | Paid | `ASSISTANT_MODEL=anthropic:<model>` with `ANTHROPIC_API_KEY`, or `openai:<model>` with `OPENAI_API_KEY` |
| OpenRouter free tier | Free, rate-limited | `ASSISTANT_MODEL=openrouter:<model>:free` with `OPENROUTER_API_KEY` |

Log in as any user and the assistant widget appears on every page. Article
search also needs an embedding model (`ASSISTANT_EMBEDDING_MODEL`, followed by
`manage.py reindex_posts --all`). Ollama has no supported embedding model,
so with Ollama alone the assistant answers without searching articles.
[Choosing a model provider](docs/architecture/ai-football-assistant.md#choosing-a-model-provider)
explains the trade-offs, and the
[rollout runbook](docs/architecture/ai-football-assistant.md#rollout-runbook)
covers enabling it in production.

## Configuration

All settings come from environment variables, read from `.env` with
`python-decouple`. [.env.example](.env.example) documents every one inline,
and [deployment-architecture.md](docs/architecture/deployment-architecture.md#environment-variables-from-envexample--the-authoritative-list-of-what-this-app-expects)
lists defaults. The application refuses to start without `SECRET_KEY` and the
`DB_*` variables.

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Django signing key. Also keys the assistant's prompt canary |
| `DEBUG` | `True` for local development only |
| `DB_NAME` / `DB_USER` / `DB_PASSWORD` (or `DB_PASSWORD_FILE`) / `DB_HOST` / `DB_PORT` | Database connection for a native run. Docker Compose sets the user and password itself, from `./.secrets` |
| `POSTGRES_DB` / `POSTGRES_USER` | Database and bootstrap superuser the Postgres container creates. `POSTGRES_DB` must match `DB_NAME`. Database and Redis passwords for Docker come from `python docker/init_local_secrets.py`; see [docs/docker.md](docs/docker.md#credentials) |
| `ALLOWED_HOSTS` | Comma-separated host allowlist |
| `REDIS_URL` | Channel layer, cache and job queue. Compose sets it; unset falls back to in-memory (single process only) |
| `SECURE_SSL_REDIRECT` / `SESSION_COOKIE_SECURE` / `CSRF_COOKIE_SECURE` / `SECURE_HSTS_SECONDS` | HTTPS hardening; off by default, turn on in production |
| `CLIENT_IP_HEADER` | `request.META` key your proxy sets to the client IP (production Compose: `HTTP_X_REAL_IP`). Never `X-Forwarded-For` |
| `LOGIN_MAX_FAILED_ATTEMPTS` / `LOGIN_LOCKOUT_MINUTES` / `LOGIN_CAPTCHA_AFTER_ATTEMPTS` / `SESSION_INACTIVITY_TIMEOUT` | Login and session policy |
| `LOG_MAX_BYTES` / `LOG_BACKUP_COUNT` | Log rotation |
| `ASSISTANT_*` | AI assistant: switch, model, rollout, limits and budget. See [Trying the AI assistant](#trying-the-ai-assistant) |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `OPENROUTER_API_KEY` / `OLLAMA_BASE_URL` | Credentials or endpoint for the chosen model provider |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHANNEL_ID` | Optional Telegram announcements |
| `EMAIL_BACKEND` / `DEFAULT_FROM_EMAIL` | Password-reset email (console backend by default) |

## Project structure

```text
config/       settings, URLs, ASGI entrypoint, CSP report endpoint
users/        accounts, roles, login lockout and CAPTCHA, 2FA, session middleware
blog/         posts, categories, comments, likes, bookmarks, editorial workflow
chat/         staff live chat: WebSocket consumers, support inbox, handoff
assistant/    AI assistant: agent, tools, guardrails, retrieval, usage ledger, evals
pages/        static pages, feedback and newsletter forms
templates/    Django templates (base layout, per-app pages, components)
static/       CSS and vanilla JS (assistant widget, support inbox, ...)
docker/       entrypoint and Nginx config
docs/         architecture, database, deployment, security and wireframe docs
.github/      CI security pipeline and CodeQL
```

[application-architecture.md](docs/architecture/application-architecture.md#app-by-app-breakdown)
breaks down each app's models, views, services and URLs.

## Testing

```bash
pip install -r requirements-dev.txt
python -m pytest -v
```

The suite has **407 tests** and needs PostgreSQL with the pgvector extension.
CI runs all of them on every push. Run it outside the Compose `web` container,
or with `REDIS_URL` unset: one test checks that tests use the in-memory cache.
[TESTING.md](TESTING.md) covers coverage and history, and the
[deployment guide](docs/deployment.md#16-running-tests) covers running tests
inside Docker.

## Documentation

| Document | Contents |
|---|---|
| [docs/README.md](docs/README.md) | Index of the architecture, database and wireframe docs |
| [docs/deployment.md](docs/deployment.md) | Local setup and deployment guide |
| [docs/docker.md](docs/docker.md) | Day-to-day Docker Compose commands |
| [docs/deployment/aws.md](docs/deployment/aws.md), [gcp.md](docs/deployment/gcp.md) | Production deployment to AWS (ECS Fargate, RDS, ElastiCache) or GCP (Cloud Run, Cloud SQL, Memorystore) |
| [docs/security.md](docs/security.md) | CI security pipeline |
| [docs/security/review-2026-12-21.md](docs/security/review-2026-12-21.md) | Latest code review: findings, fixes, verification, open items |
| [docs/security/csp/CSP_NOTES.md](docs/security/csp/CSP_NOTES.md) | CSP directives and the plan for enforcement |
| [Football-Hub-Penetration-Test-Report.pdf](Football-Hub-Penetration-Test-Report.pdf) | Manual penetration test report |
| [SECURITY_AUDIT_2026-08-10.md](SECURITY_AUDIT_2026-08-10.md) | Dependency and deploy-check audit |
| [TESTING.md](TESTING.md) | Test setup and coverage history |
| [TELEGRAM.md](TELEGRAM.md) | Telegram integration |

## Known limitations

These are tracked, not overlooked. Details and suggested fixes are in the
[review's open items](docs/security/review-2026-12-21.md#open-items).

- **Deleting a user or category deletes their posts.** `Post.author` and
  `Post.category` use `on_delete=CASCADE`; a fix needs a product decision.
- **Login throttling is per username, not per IP**, so password spraying
  across many accounts isn't rate-limited by the application.
- **CKEditor 4 is end-of-life** (`ckeditor.W001`). Server-side sanitization
  limits the stored-XSS impact.
- **CSP is Report-Only.** Violations are logged but not blocked yet.
- **HTTPS settings are off by default** and must be enabled per environment;
  the bundled Nginx config does not terminate TLS.
- **No deployment automation.** CI scans and tests; deploys are manual.

## License

[MIT](LICENSE)
