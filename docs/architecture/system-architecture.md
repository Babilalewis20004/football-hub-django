# System Architecture

Football Hub is a server-rendered **Django monolith** served over ASGI, with two asynchronous paths: Django Channels WebSockets for staff live chat, and async views that stream the AI assistant's replies as server-sent events. A `worker` process runs background jobs from a Redis queue. There is no separate frontend application, no microservices, and no public REST/GraphQL API: pages are rendered server-side from Django templates, with HTMX partial updates, a small JSON API used only by the assistant widget, and hand-written WebSocket/SSE clients.

## High-level diagram

```mermaid
flowchart TB
    Browser["Web Browser<br/>(HTML + Bootstrap + HTMX + vanilla JS)"]

    subgraph ASGI["ASGI process (Daphne)"]
        DjangoHTTP["Django views<br/>(HTTP, via ASGI or WSGI)"]
        Channels["Django Channels<br/>ProtocolTypeRouter"]
        Consumers["Chat Consumers<br/>ChatConsumer / SupportInboxConsumer"]
        SSE["Assistant async views<br/>(SSE stream)"]
    end

    subgraph Apps["Django apps"]
        Users["users app<br/>auth, 2FA, lockout"]
        Blog["blog app<br/>posts, comments, search"]
        Chat["chat app<br/>live chat, support inbox"]
        Pages["pages app<br/>static pages, feedback, subscribe"]
        Assistant["assistant app<br/>agent, guardrails, retrieval"]
    end

    Worker["rq worker<br/>(indexing, summaries,<br/>announcements)"]
    LLM["Model provider<br/>(Anthropic / OpenAI / Ollama / ...)"]

    DB[(PostgreSQL + pgvector)]
    ChannelLayer{{"Redis: channel layer (0),<br/>cache (1), job queue (2)"}}
    Telegram["Telegram Bot API"]
    Static["WhiteNoise<br/>(static files)"]
    Media["Local filesystem<br/>(MEDIA_ROOT: avatars/, posts/)"]

    Browser -- "HTTP requests" --> DjangoHTTP
    Browser -- "WebSocket ws/wss" --> Channels
    Browser -- "fetch + SSE /assistant/" --> SSE
    SSE --> Assistant
    Assistant -- "prompts + tool results" --> LLM
    Assistant -- "handoff" --> Chat
    Assistant --> DB
    Assistant -- "enqueue" --> ChannelLayer
    ChannelLayer --> Worker
    Worker --> DB
    Worker -- "embeddings, summaries" --> LLM
    Channels --> Consumers

    DjangoHTTP --> Users
    DjangoHTTP --> Blog
    DjangoHTTP --> Pages
    DjangoHTTP --> Chat
    Consumers --> Chat

    Users --> DB
    Blog --> DB
    Chat --> DB
    Pages --> DB

    Consumers --> ChannelLayer

    Blog -- "publish: outbox entry" --> DB
    Worker -- "announcement, if configured" --> Telegram

    DjangoHTTP --> Static
    DjangoHTTP --> Media
```

## Component explanations

### Presentation layer
- **Django templates** (`templates/`) — server-side rendered HTML, organized as `base.html` + per-app template directories + a `components/` directory of reusable includes (navbar, footer, hero, chat widget, etc.).
- **Bootstrap 5.3.3** and **Bootstrap Icons** — loaded from `cdn.jsdelivr.net`, used throughout for layout/styling.
- **HTMX 1.9.12** — loaded from `unpkg.com`, used for exactly four interactions in the live app: the like button, the bookmark button (both `hx-post` + `outerHTML` swap of the post-engagement partial), and the author/editor dashboards' auto-refreshing post lists (`hx-get` with `hx-trigger="load, every 10s"`).
- **Vanilla JavaScript** (`static/js/`) — no framework, no bundler. Handles the assistant widget (`assistant_widget.js`: SSE stream, and the WebSocket after a handoff to staff), the support inbox and support room WebSocket clients, the password-strength meter, image-dropzone preview, cookie-consent banner and back-button history logic.
- **django-prose-editor** — rich-text editing widget for post content, rendered client-side inside `post_form.html` and the admin. The server cleans the HTML it receives with its own allowlist (`blog/sanitize.py`).

### Application layer
Five Django apps, each with a clear responsibility (see [application-architecture.md](application-architecture.md) for the internal structure of each):
- **`users`** — authentication, registration, profile, TOTP 2FA enrollment/verification, login lockout/CAPTCHA, account deletion.
- **`blog`** — posts, categories, tags, comments, likes, bookmarks, notifications, search, the editorial workflow (draft → review → approved → published), and the homepage.
- **`chat`** — live chat between a reader and staff (opened only by an assistant handoff since Phase 6) and the staff support inbox, built on Django Channels.
- **`assistant`** — the AI Football Assistant: a PydanticAI agent with read-only tools over published posts and the reader's own profile, hybrid (pgvector + full-text) article search, per-user rate limits and spend budgets, output sanitization and handoff to staff. Off unless `ASSISTANT_ENABLED=True`. See [ai-football-assistant.md](ai-football-assistant.md).
- **`pages`** — static informational pages (About, Careers, Privacy, Terms, Cookies, Contact), the feedback form, and newsletter subscription.

Cross-cutting middleware (`config/settings.py: MIDDLEWARE`) enforces session inactivity timeout and 2FA gating on every request (see [security-architecture.md](security-architecture.md)).

### Real-time layer
- **Django Channels** (`channels==4.3.2`) — provides the ASGI routing and WebSocket consumer framework used exclusively by the `chat` app.
- **ASGI entrypoint** (`config/asgi.py`) — a `ProtocolTypeRouter` that routes `http` to the standard Django ASGI application and `websocket` to `chat.routing.websocket_urlpatterns`, wrapped in `AllowedHostsOriginValidator` (origin checking) and `AuthMiddlewareStack` (session/auth available inside consumers). Consumers re-check the session on every message (logout, inactivity, 2FA), not only at the handshake; see [realtime-chat-flow.md](realtime-chat-flow.md).
- **Daphne** — the ASGI server that serves both HTTP and WebSocket traffic in this configuration (it is listed first in `INSTALLED_APPS`, which is required for Channels to hook into `manage.py runserver` in development). In the Docker production image, `docker/entrypoint.sh` runs it directly: `python -m config.daphne_server -b 0.0.0.0 -p 8000 config.asgi:application`, after `migrate`/`collectstatic` (Docker Compose sets `DJANGO_MIGRATE=0` on `web` and runs migrations in its one-shot `migrate` service instead). `gunicorn` remains in `requirements.txt` but is not invoked anywhere in the Docker setup — see [deployment-architecture.md](deployment-architecture.md).
- **Channel layer** — configurable: if `REDIS_URL` is set, uses `channels_redis.core.RedisChannelLayer`; otherwise falls back to `channels.layers.InMemoryChannelLayer`. See [deployment-architecture.md](deployment-architecture.md) for why this matters in multi-process production deployments.

### Data layer
- **PostgreSQL** with the **pgvector** extension — the only configured database engine (`django.db.backends.postgresql`), connected via `psycopg2-binary`. It also holds the assistant's article embeddings. Redis holds only transient data (channel messages, cache entries, queued jobs).
- **Django ORM** — all data access goes through Django models. The few raw SQL statements are advisory locks, ownership checks and the triggers in migrations.
- **Migrations** — schema is fully migration-managed, one series per app. See [database/schema.md](../database/schema.md).

### External services
- **Telegram Bot API** — `blog/services/telegram.py` sends a one-way announcement when an editor publishes a post, via `python-telegram-bot`. Disabled by default unless `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHANNEL_ID` are set. Publishing only records an outbox entry; the worker sends it, so Telegram can neither delay nor stop publishing. See [TELEGRAM.md](../../TELEGRAM.md) and [data-flow.md](data-flow.md).
- **CAPTCHA** — `django-simple-captcha` generates challenge images server-side (stored in `captcha_captchastore`, a local DB table — no external CAPTCHA service like reCAPTCHA is used).
- **Email** — used for password resets, recovery addresses and enrollment links. With `DEBUG` off and no mail server configured, messages are discarded; they are never written to a log or a file (`users.E001`). An SMTP server is set with `EMAIL_BACKEND` and the `EMAIL_*` settings.
- **LLM provider** — the assistant sends the reader's question, recent conversation history and tool results (published post text, the reader's own profile) to the configured model provider. Hosted (Anthropic/OpenAI/OpenRouter) or local (Ollama), chosen by `ASSISTANT_MODEL`. Nothing is sent while the assistant is disabled.
- No other external APIs (no payment gateway, no SMS, no third-party OAuth/SSO, no analytics SDK) exist in the codebase.

### Static/media layer
- **WhiteNoise** (`whitenoise.middleware.WhiteNoiseMiddleware`) — serves collected static files (`STATIC_ROOT = staticfiles/`) directly from the Django/ASGI process, without a separate static file server like Nginx being required for correctness (though one still sits in front in the Docker production setup, for media — see below).
- **Media files** — `MEDIA_ROOT = media/`. Every request for one goes through `blog/views/media.py`, which looks up what the file belongs to: pictures of published posts and avatars are public, those of unpublished posts are for whoever may open the post, everything else is a 404. In the hardened start Django only decides and Nginx sends the file from the shared `media_data` volume (`X-Accel-Redirect`, an `internal` location). This is a single-host volume, not object storage — see [docker.md](../docker.md) and [deployment-architecture.md](deployment-architecture.md) for what that does and doesn't guarantee.

## Logging (cross-cutting, worth noting at the system level)

`config/settings.py`'s `LOGGING` config routes to four separate rotating log files (`errors.log`, `security.log`, `activity.log`, `csp_violations.log`; `LOG_MAX_BYTES` × `LOG_BACKUP_COUNT`), one set per container under `logs/<service>/`, each also mirrored to the container's own output. Every line passes two filters, also those of the job worker, of libraries and of Daphne: one masks one-time links and secret query values, the other escapes control characters, so that one entry cannot pose as several. Security events (`core/security_events.py`) name who did what, to which id and with what result, never the content. See [operations-security.md](../security/operations-security.md).
