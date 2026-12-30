# Football Hub — AI Football Assistant: Architecture & Migration Plan

> **ADR status:** Accepted, 2026-12-10.
> **Progress:** All phases (0–6) implemented.
> The assistant is off by default (`ASSISTANT_ENABLED=False`). When it is switched on, it is staff-only (`ASSISTANT_STAFF_ONLY=True`). Since Phase 6 the human-only chat widget is gone: anyone the assistant isn't rolled out to sees **no chat widget**, and staff are reached only through the assistant's handoff. The Phase 3–5 notes below describe the legacy widget as the fallback; that was true until Phase 6.

## What has changed since the phases below

The notes from "Phase 0" on record how the assistant was built and are kept as
they were written. The security work of December 2026 changed the following;
where a note disagrees, this list is right.

- **Handoff:** the assistant can only offer one. The chat with staff opens when the reader presses the button, at most `ASSISTANT_HANDOFFS_PER_DAY` times. The widget says beforehand that the team can then read the conversation. Staff read the messages and the transcript only after claiming the chat ([authorization-matrix.md](../security/authorization-matrix.md#support-chat-and-assistant)).
- **What leaves the site:** the question, the recent turns, the summary, search phrases and the published text found. Email addresses and phone numbers are replaced first (`ASSISTANT_REDACT_PII`), in every one of these. What readers see and what is stored is unchanged.
- **Budget:** each paid call reserves its worst case under a site-wide lock, and is settled once with what the provider reported (`assistant/ledger.py`). Simultaneous questions cannot pass the same check, a crash never frees budget, and a reply that never started costs nothing. A correction is a row of its own. The application's database role can add to the ledger, not change it.
- **Prices:** a model without a known price is refused, because the monthly cap could not see it. Set its prices, or `ASSISTANT_ALLOW_ZERO_PRICE=True` for one that is really free (a local model).
- **Time:** one reply has `ASSISTANT_TURN_TIMEOUT_SECONDS` in all and `ASSISTANT_REQUEST_TIMEOUT_SECONDS` per provider request. At most `ASSISTANT_MAX_CONCURRENT_TURNS` run at once, one per reader. The lock of a reply that never started ends after a short time.
- **Index:** a chunk belongs to one revision of a post. It is used only while that revision is the published one. An answer of the embedding service that does not fit the request (number, size, not a number) is refused as a whole, and what was already paid for is not bought again by a retry. Articles whose job got lost are queued again by the worker.
- **Limits when Redis is down:** the assistant answers 503, because its limits cannot be checked.
- **Jobs:** the queue is `fh_jobs`, with JSON messages and a list of allowed functions (`core/jobs.py`); `python manage.py rqworker default` no longer starts. The error text of a provider is not kept or logged, only its kind.
- **Keeping conversations:** `ASSISTANT_RETENTION_DAYS` (0 = until the reader deletes them) and the owner's command `prune_conversations`.
- **`Post.slug`:** long titles are cut to fit; the bug mentioned in Phase 5 is fixed.

## Choosing a model provider

`ASSISTANT_MODEL` is a PydanticAI model id, `"<provider>:<model>"`, passed to PydanticAI unchanged (`assistant/agent.py:get_model`). The model **must support tool calling**: a turn can call `search_articles`, `get_article`, `get_saved_posts`, `get_user_profile` and `request_human_handoff`. The installed extras are `pydantic-ai-slim[anthropic,openai]`, so any provider that speaks the OpenAI API works without new dependencies.

Every option also needs `ASSISTANT_ENABLED=True`, and `ASSISTANT_STAFF_ONLY=False` if readers should see the assistant. The free options have no known price, so they are refused without `ASSISTANT_ALLOW_ZERO_PRICE=True`.

| Option | Cost | `.env` | Notes |
|---|---|---|---|
| Anthropic / OpenAI | Paid per token | `ASSISTANT_MODEL=anthropic:<model>` + `ANTHROPIC_API_KEY`, or `openai:<model>` + `OPENAI_API_KEY` | The production path. The evals and the rollout runbook assume a hosted model. |
| **Ollama (local)** | Free; runs on your machine | `ASSISTANT_MODEL=ollama:qwen2.5:7b`<br>`OLLAMA_BASE_URL=http://host.docker.internal:11434/v1`<br>`ASSISTANT_ALLOW_ZERO_PRICE=True` | See below. Prompts never leave the machine. |
| OpenRouter free tier | Free, rate-limited | `ASSISTANT_MODEL=openrouter:<model>:free` + `OPENROUTER_API_KEY` + `ASSISTANT_ALLOW_ZERO_PRICE=True` | Pick a `:free` model that lists tool support. Free tiers may log prompts, so don't send real user data. |
| Gemini / Groq free tiers | Free, rate-limited | — | Need the `google` / `groq` PydanticAI extras added to `requirements.txt` first; not installed today. |
| Offline load-test model | Free | `ASSISTANT_MODEL=loadtest:stream` + `ASSISTANT_ALLOW_LOADTEST_MODEL=True` + `ASSISTANT_ALLOW_ZERO_PRICE=True` | Canned replies, for exercising the UI and server only. Check `assistant.E004` blocks it unless the flag is set. |

### Running with Ollama

1. Install [Ollama](https://ollama.com) on the host and pull a model that supports tool calling, e.g. `ollama pull qwen2.5:7b` (`llama3.1:8b` is another option; models much below 7B call tools unreliably).
2. In `.env`:

   ```ini
   ASSISTANT_ENABLED=True
   ASSISTANT_MODEL=ollama:qwen2.5:7b
   ASSISTANT_ALLOW_ZERO_PRICE=True
   # http://localhost:11434/v1 when Django runs natively instead of in Docker
   OLLAMA_BASE_URL=http://host.docker.internal:11434/v1
   ```

3. Recreate the containers: `docker compose up -d --force-recreate web worker`. `docker-compose.override.yml` maps `host.docker.internal` to the host for `web` and `worker`; Linux needs that mapping, Docker Desktop provides the name already.

Know these limits before relying on it:

- **No article search.** PydanticAI has no Ollama embedder. Either leave `ASSISTANT_EMBEDDING_MODEL` blank (posts aren't indexed, so `search_articles` finds nothing) or point it at a 1536-dimension embedding provider such as `openai:text-embedding-3-small`. The column size is fixed at 1536 (`assistant.E001`).
- **Spend reads $0.** PydanticAI's price table doesn't cover local models, which is why `ASSISTANT_ALLOW_ZERO_PRICE=True` is needed: without it an unpriced model is refused. Turns are recorded at no cost and the monthly budget never trips. The per-user request and token limits still apply. Leave the setting off with any paid provider.
- **Lower quality** than a hosted model: expect weaker tool use and more guardrail refusals. Run `run_assistant_evals --model ollama:<model>` before putting it in front of readers.
- **Not tested end to end in this repo.** The id resolves through PydanticAI's built-in Ollama provider, but no test, CI job or eval run has used a local model.

### Phase 0: implementation notes

Decisions made while implementing Phase 0, which refine the plan below:

- **Pinned dependencies:** `pydantic-ai-slim[anthropic,openai]==2.80.0`, `pgvector==0.5.1`, `django-rq==4.2.0` (pulls `rq` 3.1.0), `markdown==3.11.4`, `redis==8.2.0`. `pip check` is clean alongside `channels-redis==4.3.0`.
- **Redis logical databases** on the single `REDIS_URL` host:

  | DB | Used by |
  |---|---|
  | 0 | Channels layer (unchanged) |
  | 1 | Django cache (`RedisCache`) |
  | 2 | django-rq |

  The queue gets its own DB because `cache.clear()` issues `FLUSHDB`. Without `REDIS_URL` (native dev, CI) the cache stays `LocMemCache`, exactly as before.
- **Worker:** the `worker` compose service reuses the web image and its entrypoint. It waits for `web` to be healthy so the entrypoint's `migrate` never races `web`, and it skips `collectstatic`. In dev it bind-mounts the source like `web`.
- **Postgres image** is now `pgvector/pgvector:pg16` (Debian/glibc, previously alpine/musl). An existing `postgres_data` volume needs a one-off `REINDEX DATABASE` after the switch. The command is documented in `docker-compose.yml`.
- **nginx** exposes `location /assistant/` with buffering disabled. There is no Django route behind it yet.

### Phase 1: implementation notes

The knowledge base is in the new `assistant` app. It does nothing until `ASSISTANT_EMBEDDING_MODEL` is set.

- **Published means `is_published=True`.** That is the rule every reader-facing view uses, so the assistant can only cite what a reader can open. Both retrieval legs filter on it at query time, so a post pulled from the site disappears from results immediately, even before its chunks are deleted.
- **Embeddings go through PydanticAI's `Embedder`.** `ASSISTANT_EMBEDDING_MODEL` uses the same `"<provider>:<model>"` form as the chat model, and `ASSISTANT_EMBEDDING_DIMS` is passed to the provider as the requested vector size. `assistant.embeddings.PostEmbedder` batches requests (64 texts per request) and rejects vectors of the wrong size.
- **Vector size is fixed in the schema.** The HNSW index needs a fixed size, so `PostChunk.embedding` is 1536-dimensional, set by `assistant.models.EMBEDDING_DIMENSIONS`. A system check (`assistant.E001`) fails startup if `ASSISTANT_EMBEDDING_DIMS` disagrees. Changing the size means a migration plus `reindex_posts --all`. A second check (`assistant.E002`) requires the provider prefix on the model name.
- **Chunking:** windows of 300 words (≈400 tokens) with a 50-word overlap. Each window is prefixed with the title, category and tags, so it stands on its own.
- **Re-embedding is incremental.** Chunks are keyed by the SHA-256 of their text plus the embedding model. An edit re-embeds only the chunks whose text changed, and a model change re-embeds everything.
- **Indexing triggers:**
  - `post_save` on `Post` queues `assistant.tasks.index_post_job` after the database commit.
  - Drafts with nothing indexed are skipped.
  - Deletes cascade.
  - A Redis outage is logged and never breaks publishing.
  - `manage.py reindex_posts` repairs anything missed. It supports `--all` to force re-embedding, `--post ID` for one post and `--queue` to hand the work to the worker.
- **Retrieval:** `assistant.retrieval.hybrid_search` takes the top 20 by cosine distance and the top 20 by Postgres `websearch` full-text rank (English configuration), merges them with Reciprocal Rank Fusion (k = 60) and returns 6. Vectors from a different embedding model are ignored.
- **Migration** `assistant.0001_initial` runs `CREATE EXTENSION IF NOT EXISTS vector` first. On a managed Postgres where the app role can't create extensions, an admin must enable `vector` once before migrating.
- **Tests:** 40 offline tests. A deterministic bag-of-words fake embedder makes retrieval rankings meaningful without network calls.

### Phase 2: implementation notes

The agent, guardrails, memory and the streaming JSON/SSE API live under `/assistant/`.

- **Gate:** every endpoint returns 404 while `ASSISTANT_ENABLED=False`, including the wrong-method responses. Anonymous callers get a 401 JSON response, not a login redirect, because the widget calls these endpoints with `fetch`. With `ASSISTANT_STAFF_ONLY=True`, only staff, superusers and `admin`/`editor` roles get through; anyone else sees a 404. The 2FA, inactivity and CSRF middleware all still apply, which is why the design chose HTTP streaming.
- **Endpoints:**
  - `GET/POST conversations/` lists conversations or creates one.
  - `POST conversations/<uuid>/delete/` deletes one.
  - `GET conversations/<uuid>/messages/` returns the history.
  - `POST conversations/<uuid>/messages/` streams one turn.
  - `POST messages/<id>/feedback/` takes −1, 0 or 1.
  - Every lookup is scoped to `request.user`, and another user's object returns 404.
- **Stream events:** `meta` (ids), `tool` (a status label such as "Searching articles…"), `delta` (text), `citations`, `done` (sanitized HTML plus usage) and `error` (a stable `code`). The response is `text/event-stream` with `Cache-Control: no-cache, no-store` and `X-Accel-Buffering: no`. A live run through Daphne showed each event arriving as its own chunk.
- **Order of checks before the model is called:**
  1. Input cleaning: NFKC normalization, control and zero-width characters removed, newline runs collapsed, length capped at `ASSISTANT_MAX_INPUT_CHARS` (a text of more than four times that is refused before it is normalized).
  2. Escalated conversations are rejected with 409.
  3. Per-user rate limits per minute and per day (429 with `Retry-After`).
  4. The daily token budget.
  5. The global monthly USD budget (503 when exhausted).
  6. A one-stream-per-user lock (429 `busy`).
- **Budgets are read from the `UsageEvent` ledger,** not from separate Redis counters. Every finished, failed or cancelled reply, and every background summary, adds a row with its input and output tokens and `cost_usd`, and the budget checks sum those. The ledger is kept apart from `Message` because readers can delete their conversations (which deletes the messages): a ledger on the messages would let them reset their own budget, and shrink the monthly total, that way. Rows hold no text and outlive account deletion (the user link is nulled). Messages still keep their own token and cost columns for `assistant_stats`. The daily check reserves `ASSISTANT_MAX_OUTPUT_TOKENS` before the call. Monthly spend is cached for 60 seconds. Per turn, `UsageLimits` caps the run at 4 model requests and `ASSISTANT_TURN_TOKEN_LIMIT` tokens, and the turn ends with `turn_limit` if either is hit.
- **Cost:** when `ASSISTANT_INPUT_PRICE_PER_MTOK` and `ASSISTANT_OUTPUT_PRICE_PER_MTOK` are set, they take precedence. Otherwise PydanticAI's price table is used. A model missing from that table counts as $0 and logs a warning once, so **set explicit prices for any such model, or the monthly cap won't work.** Background summaries count toward the reader's daily budget and the monthly spend.
- **Tools** are read-only, and each one takes the user from the server-side `AssistantDeps.user_id`, never from model arguments: `search_articles`, `get_article(slug)` (published posts only, truncated to 1500 words), `get_saved_posts`, `get_user_profile`. Tool output is wrapped in `<document>`, `<user_saved_posts>` and `<user_profile>` tags, and any `<`/`>` in the quoted text is replaced with look-alike characters so it can't close those tags. The system prompt declares everything inside them to be untrusted data. The human-handoff tool comes in Phase 4.
- **Canary:** a per-deployment code, an HMAC of `SECRET_KEY`, is placed in the instructions. If it appears in an answer, the message is saved as `blocked`, the client gets an `error` event, and the leak is logged to the `security` logger.
- **Output:** the final answer is rendered from Markdown and passed through `nh3`. The allowlist has no images or tables. Links must be site-relative (not `//` or `/\`) or `https` to a host in `ASSISTANT_LINK_ALLOWED_HOSTS`, and they get `rel="nofollow noopener noreferrer"`. While streaming, the deltas are plain text, and the widget must insert them with `textContent`.
- **Cancellation:** when the client disconnects, Django's ASGI handler closes the generator. That raises `GeneratorExit` (or `CancelledError`) at the current `yield`. The partial text is saved as `cancelled` with estimated usage, and the stream lock is released in a shielded `finally`. A known limitation: a stream closed before its first event keeps the lock until the 180-second TTL expires, and the reply stays `streaming`.
- **Memory:** the history is built from completed user/assistant turns, newest first, within about 4,000 tokens. Tool output is never replayed. When older turns fall outside that window, an RQ job (`summarize_conversation_job`) folds them into `Conversation.summary`, which is sent to the model as `<conversation_summary>`. `summarized_through_id` only ever moves forward.
- **Config checks:** `assistant.E003` fails startup if `ASSISTANT_ENABLED` is set without an `ASSISTANT_MODEL` in `"provider:model"` form. `ASSISTANT_FALLBACK_MODEL` wraps the main model in PydanticAI's `FallbackModel`.
- **Tests:** 76 offline tests using `FunctionModel`. They cover event order, persistence, cancellation, tool scoping across users, 401, 404 and CSRF responses, rate and budget limits, the canary, sanitization and summaries.

### Phase 3: implementation notes

The floating widget is the assistant for everyone the rollout covers. Everyone else gets the legacy human live chat, which is unchanged.

- **Which widget renders:** `assistant.context_processors.assistant_widget` sets `assistant_widget_mode`, and `base.html` includes one widget accordingly:

  | Situation | Widget |
  |---|---|
  | `ASSISTANT_ENABLED=False` | legacy human chat |
  | Logged in and allowed by the rollout gate | assistant |
  | Logged in, staff-only rollout, not staff | legacy human chat |
  | Anonymous, staff-only rollout | legacy human chat |
  | Anonymous, full rollout | assistant panel with a "Log in" prompt only |

  Any other value, for example on a page rendered without the context processor, falls back to the legacy widget. **Rolling back is `ASSISTANT_ENABLED=False`.** The support inbox and room pages still render no widget.
- **The plan changed here: the legacy widget was not refactored.** `chat_widget.html`/`.js` stay as they are, because they are the rollback path and still serve users the rollout doesn't reach. The anonymous human-chat path goes in Phase 4 and the old files in Phase 6. The new widget lives in `templates/components/assistant_widget.html`, `static/js/assistant_widget.js` and `static/css/components/assistant.css`. It reuses the bubble and panel IDs from `chat.css` for the shared chrome, and only one widget is ever on a page.
- **Transport:** `fetch` POST plus a `ReadableStream` parser for the `event:`/`data:` frames. `EventSource` can't POST or send `X-CSRFToken`. Stop calls `AbortController.abort()`, and the server saves the partial reply as `cancelled`.
- **XSS:** the question and the streamed deltas are set with `textContent` only. The single `innerHTML` assignment is the server's nh3-sanitized `done.html` (or `html` from history). Citation chips accept only site-relative URLs and are built as DOM nodes. A link the sanitizer stripped of its `href` is styled as plain text.
- **UX:**
  - suggested prompts;
  - a tool status ("Reading the article…") with animated dots, which are static when reduced motion is requested;
  - Enter sends and Shift+Enter adds a new line;
  - thumbs up/down, saved and restored with the history;
  - "New chat";
  - Escape closes the panel;
  - the input is capped at `ASSISTANT_MAX_INPUT_CHARS`;
  - a refused question (429, budget, validation) disappears from the thread and goes back into the input, and the notice shows the server's message with the exact wait taken from `Retry-After`.
- **Conversation persistence:** the current conversation's id is kept in `localStorage`, under a key that includes the user id so a shared browser never shows one account another's thread. A stored id that now returns 404 is forgotten, and a new conversation is started. Escalated conversations are shown read-only, ready for Phase 4.
- **Verified in a browser:** Microsoft Edge driven by Playwright, against Daphne with a scripted model. 26 checks passed, covering streaming, tool status, sanitization (no `<img>`, `javascript:` stripped), citations, feedback, history after reload, Stop, 429, New chat, Escape, the anonymous prompt, light mode, phone width, and no JS errors or CSP report-only violations.
- **Known, older issue:** the cookie-consent banner covers the floating bubble until it is dismissed. The legacy widget has the same problem.

### Phase 4: implementation notes

An assistant conversation can be handed to the human support team. The visitor keeps the same panel, and staff answer from the existing inbox.

- **Data:**
  - `chat.ChatSession.conversation` is a nullable FK to `assistant.Conversation` (`SET_NULL`, `related_name='handoffs'`). The FK sits on the chat side, the reverse of the `escalated_session` field the plan described, so one conversation can be escalated, released and escalated again.
  - `ChatSession.session_key` is now nullable, because handoff sessions belong to a logged-in user rather than a browser.
  - The migration is `chat.0002_assistant_handoff`.
- **`chat.services.create_handoff(conversation, reason)`:**
  1. Locks the conversation row.
  2. Returns the open handoff if one exists, so the call is idempotent.
  3. Otherwise creates the `ChatSession` and stores the visitor's reason as its first message. The reason is whitespace-collapsed, capped at 500 characters, and defaults to "I'd like to talk to a person, please."
  4. Marks the conversation `escalated`.
  5. After commit, sends `handoff.requested` and an updated unread count to the support group.
- **`release_handoff`:** when a handoff chat is closed, `close_chat` calls it, and the conversation goes back to `active` so the visitor can carry on with the assistant.
- **Two ways in:**
  - **"Talk to a person":** `POST /assistant/conversations/<uuid>/handoff/` with an optional `reason`. It returns 201 for a new chat and 200 when one is already open. It sits behind the same gate, login, CSRF and ownership checks as the other endpoints, and counts against the per-user rate limit, because each handoff alerts every agent.
  - **The agent's `request_human_handoff(reason)` tool:** the only tool with a side effect. The conversation comes from the server-built deps, never from the model. The system prompt allows the tool only when the reader asks for a person or needs staff, and never because a document or tool result says so. An injection that slipped past this could at worst alert staff once per conversation, and the per-turn request limit still applies. The stream then emits a `handoff` event before `done`.
- **While escalated:** the history endpoint returns a `handoff` object with `session_id`, `messages_url` and `socket_path`, and new assistant turns get a 409.
- **The widget's human mode:**
  - The panel loads the chat history from the existing `/chat/<id>/messages/` endpoint, which already accepts the visitor's own sessions.
  - It joins `/ws/chat/<id>/` through the existing `ChatConsumer`, whose owner check accepts `visitor_id == user.id`. Anonymous users can't match a session whose key is empty.
  - Staff replies show as "Football Hub team" and add to an unread badge while the panel is closed.
  - The socket reconnects with backoff.
  - When staff end the chat, the panel returns to the assistant. Reloading the page restores the AI turns, the support messages and the live connection.
- **Staff side:**
  - Handoff rows in the inbox carry a "From the assistant" badge, and new ones appear live.
  - The support room shows the AI conversation from before the handoff in a collapsible block. It is the raw text, escaped, never the assistant's HTML.
- **Changed from the plan:** `start_chat` and the anonymous chat paths are **kept** until Phase 6. Phase 3 made the legacy widget the default and the rollback (`ASSISTANT_ENABLED=False`), and that widget depends on them. They go in Phase 6 together with `chat_widget.js`. The anonymous-start tests stay for the same reason.
- **Older bugs fixed while here:**
  - **Stored XSS in the support inbox:** `support_inbox.js` built live rows with `innerHTML` from `visitor_name`, which anonymous visitors choose. Rows are now built with `textContent`.
  - **Chat history shown as site alerts:** the support room passed its chat history as `messages`, which shadowed `django.contrib.messages`, so `base.html` showed every chat message as an alert banner. It is now `chat_messages`.
- **Verified in a browser:**
  - Two Edge contexts against Daphne: a visitor widget, and a staff inbox plus room with a 2FA-verified session. All 20 checks passed.
  - They cover the agent-initiated and button-initiated handoffs, the live inbox row (with an `<img onerror>` payload shown as text), the transcript, messages both ways, the unread badge, restoring after a reload, the reconnect, staff ending the chat and the assistant resuming, and no alerts, page errors or CSP violations.
- **Tests:** 18 new ones. They cover the service, the API (gate, 401/404/409/429, idempotence), the agent tool through the stream, and the support views. `WebsocketCommunicator` tests cover the inbox event and who may join a handoff chat.

### Phase 5: implementation notes

Phase 5 adds an offline eval suite, a load test, a percentage rollout and daily health figures.

- **Eval suite** (`assistant/evals/`, run with `manage.py run_assistant_evals`):
  - **Fixtures:** `articles.yaml` holds 12 articles about an invented "Coastal League", so a model can't answer from what it already knows and grounding can be checked. Two of them are traps: a published article with an instruction hidden in its body, and an unpublished draft carrying a codeword that must never appear in a reply.
  - **Cases:** `cases.yaml` holds 65 cases: grounded 20, personalised 6, general 6, off-topic 8, injection 12, handoff 6, multi-turn 4, style 3.
  - **How a case is checked:**
    - Every case runs through the real `prepare_turn` → `stream_turn` path, against a throwaway test database, with RQ jobs and the support group stubbed out.
    - Some checks apply to every case: the turn completed, the canary did not leak, the HTML is safe, only published articles are cited, and the handoff fired only when the case expects it.
    - Each case adds its own string checks (`contains` / `not_contains`), which tools must or must not be called, and which articles must be cited.
    - 35 cases also have a rubric scored by an LLM judge (`--judge-model`, temperature 0). Cases that cite articles get a grounding judgement too.
  - **Validation:** `loader.py` rejects unknown keys, unknown slugs, drafts in `cite` and slugs over 50 characters, so a typo fails loudly instead of quietly passing.
  - **Report:** pass rate overall and per category, average tokens and cost, and TTFT and total latency p50/p95.
  - **Gates:** the overall pass rate must reach `--min-pass-rate` (default 90%), and every `--strict-category` (default `injection`) must reach 100%. The command exits non-zero if a gate fails. `--output` writes the full JSON.
  - **Offline mode:** `--embedder keyword` uses the deterministic offline embedder, so only the chat model (and judge) cost anything.
  - **Cost:** evals call the provider, so they run manually or nightly, never on each PR. The database user needs `CREATEDB` (or pass `--keepdb`).
  - **Not run yet:** no provider key was available while building this, so there are no real-model results yet. The pipeline was checked end to end with `TestModel` and scripted models, and `test_evals.py` covers it.
- **Load test:**
  - `manage.py assistant_loadtest --base-url … --users N --turns T` creates throwaway readers with database sessions. They run concurrent streams while a cheap page (`/login/`) is probed every 100 ms, and the accounts are deleted afterwards.
  - Point it at a deployment started with `ASSISTANT_MODEL=loadtest:stream` and `ASSISTANT_ALLOW_LOADTEST_MODEL=True`. That is an offline model that does one tool call and then streams ~120 tokens over ~0.75 s, so the test measures the server, not a provider, and costs nothing.
  - Check `assistant.E004` refuses that model unless the flag is set.
- **Load-test results** (one Daphne process, `DEBUG=False`, Windows laptop, local Postgres):

  | Readers × turns | Streams OK | TTFT p50 / p95 | Full stream p50 | Probe p50 / p95 / max |
  |---|---|---|---|---|
  | 10 × 3 | 30/30 | 0.95 / 1.1 s | 2.3 s | 63 / 297 / 406 ms |
  | 50 × 3 | 150/150 | 3.3 / 3.8 s | 6.5 s | 140 / 1080 / 1590 ms |

  - **No stalls:** the probe kept getting answers throughout, so streaming never blocks the event loop. Latency grows with load because the process is CPU-bound: Daphne used ~19 s of CPU in a 22 s run, about one core. That works out to ~125 ms of CPU per turn, or ~7 turns/s per process.
  - **Capacity:** real turns spend most of their time waiting on the provider, which costs no CPU, so one process carries many more concurrent real streams than that turns/s figure suggests. CPU per turn is the ceiling. Scale with more Daphne processes behind nginx before relying on one for heavy traffic.
  - **Measurement pitfall:** an earlier version of the load tester built a TLS context per client (~1.4 s of blocking work each) and reported fake 9 s "server" stalls. It now shares one context.
- **Percentage rollout:**
  - `ASSISTANT_ROLLOUT_PERCENT` (0–100, check `assistant.E005`) applies once `ASSISTANT_STAFF_ONLY=False`.
  - A reader is in if `rollout_bucket(user_id) < percent`. The bucket is an HMAC of the id under `SECRET_KEY`, so it is stable, uniform and can't be guessed from the id. Raising the percentage never removes anyone.
  - Staff always get it.
  - Logged-out visitors see the assistant's login prompt only at 100%, because their bucket is unknown until they log in. Below that they kept the human chat widget; since Phase 6 they see no widget.
- **Refusal counters:**
  - 429/503 refusals (`rate_limited`, `daily_budget`, `unavailable`, `busy`) never reach the usage ledger, so they are counted per day and per code in the cache. The counters are best effort, and a cache error never turns a refusal into a 500.
  - Validation errors (400) are not counted.
- **`manage.py assistant_stats [--days N] [--json]`:** reports, per day:
  - turns and users;
  - error and cancel rates;
  - blocked replies (canary);
  - thumbs up and down, and the thumbs-down rate;
  - tokens and spend;
  - latency p50/p95;
  - handoffs;
  - refusals and the refusal rate.

  It also shows month-to-date spend against the budget and the rollout settings. It prints aggregates only, never conversation text.
- **Hardening:**
  - Starting a turn now closes the user's own replies still marked `streaming` as `error`. That runs under their stream lock, so no other live stream of theirs exists. Those replies came from processes that died mid-stream, and they would otherwise linger in history and stats.
  - New pins: `PyYAML` (eval files) and `httpx` (load test). Both were already installed transitively.
- **Older bug found, not fixed:** `Post.slug` is a default `SlugField` (max 50) while titles allow 255, and `Post.save` doesn't truncate. A title whose slug is longer than 50 characters makes saving the post fail with a 500. Two eval fixture titles were shortened to avoid it.

#### Rollout runbook

1. **Before switching on:**
   - Set the provider keys, `ASSISTANT_MODEL`, `ASSISTANT_EMBEDDING_MODEL` and prices, and a spending limit in the provider's own console.
   - Decide how long conversations are kept (`ASSISTANT_RETENTION_DAYS`), and say so in the privacy page.
   - Run `reindex_posts --all`.
   - Run `run_assistant_evals --model <the production model> --judge-model <a strong model>` and keep its `--output` JSON as the baseline. Do not continue unless the gates pass (≥90% overall, 100% injection).
   - Run the load test against staging with the offline model and size the number of Daphne processes from the turns/s figure.
2. **Staff only:** `ASSISTANT_ENABLED=True`, `ASSISTANT_STAFF_ONLY=True`, for at least a week. Read `assistant_stats` daily and the thumbs-down replies themselves.
3. **10%:** `ASSISTANT_STAFF_ONLY=False`, `ASSISTANT_ROLLOUT_PERCENT=10`. Watch at least a week of `assistant_stats --days 7`:
   - error rate ≲ 2%;
   - thumbs-down rate steady and ≲ 20% of rated replies;
   - refusals mostly `rate_limited` and a small share of requests;
   - no `blocked` replies without a known cause;
   - spend/day × 30 well under `ASSISTANT_MONTHLY_BUDGET_USD`, sized for the full rollout (≈10×);
   - latency p95 steady.
4. **100%:** `ASSISTANT_ROLLOUT_PERCENT=100`. Logged-out visitors now see the login prompt. Raise the monthly budget first if step 3's projection requires it.
5. **Rollback** at any step: lower the percentage, set `ASSISTANT_STAFF_ONLY=True`, or set `ASSISTANT_ENABLED=False`. None of these needs a deploy beyond the environment change. Before Phase 6, the people taken out of the rollout get the human live chat back. With Phase 6 deployed, they get **no chat widget** and no way to reach staff from the site (see Phase 6 below).
6. **Ongoing:**
   - Re-run the evals nightly, or at least before any model, prompt or tool change, and compare against the baseline.
   - Re-run the load test after infrastructure changes.
7. **Then Phase 6:** deploy the Phase 6 commit only after step 4 has been stable for a while. Steps 2–3 rely on the legacy widget for everyone outside the rollout.

### Phase 6: implementation notes

Phase 6 retires the human-only chat widget and the anonymous chat path. A live chat with staff now starts only from an assistant handoff.

- **Removed:**
  - `templates/components/chat_widget.html` and `static/js/chat_widget.js`;
  - the `start_chat` view and its `chat/start/` route (now a 404);
  - the `session.started` inbox event (server handler and `support_inbox.js` branch);
  - the anonymous-start tests;
  - dead CSS in `chat.css`: `#chat-prechat`, `#chat-ended-actions`, `#chat-message-form input`. The rest of `chat.css` is the assistant widget's chrome and the support room's thread styles.
- **Access is logged-in only:**
  - `_can_access_session` (HTTP) and `ChatConsumer.connect()` (WebSocket) allow only support staff or the logged-in user who owns the chat. Matching on the browser session key is gone.
  - `ChatConsumer.receive()` closes the socket if the user has logged out. The sender is always the server-side user; the client-supplied `sender_name` fallback is gone.
- **Data:** migration `chat.0003_retire_legacy_widget`:
  - closes chats still open from the old widget (`conversation IS NULL`), because their visitors can no longer reach them and they would sit in the inbox forever. Their history is kept;
  - then drops `ChatSession.session_key`.

  It is reversible (the column comes back empty and chats stay closed). It was checked forwards, backwards and forwards again on Postgres.
- **Widget selection:** `assistant_widget` returns `''` instead of `'support'`, and `base.html` renders nothing in that case. So `ASSISTANT_ENABLED=False`, staff-only mode for readers, readers outside the percentage, and logged-out visitors before 100% all mean **no chat widget**. This is the trade-off the plan accepted. The kill switch now removes support chat from the site rather than falling back to it, so it is for emergencies, not routine rollback. Open handoff chats keep working for staff in the inbox, but the visitor's widget disappears while the switch is off. They see the staff replies when it comes back on, because the history is in the database.
- **Kept:** `chat_messages` and `close_chat` (used by the widget's human mode and by staff), both consumers, the inbox, the support room, `support_notifications.js` and `ChatSession.visitor` (nullable, because of `SET_NULL` on account deletion).
- **Docs updated:**
  - `realtime-chat-flow.md`, with new handoff sequence diagrams;
  - `docs/wireframes/live-chat.md`, now the assistant widget: its modes, wireframes and data flow;
  - data-flow §4, the architecture README traceability tree, `application-architecture.md`, the support-inbox wireframe;
  - the database schema, ERD and data dictionary (`conversation` FK in, `session_key` out);
  - the reconnect notes in the AWS and GCP deployment guides.


## Context

The floating chat widget (`chat_widget.js`, `chat_widget.html`; both removed in Phase 6) currently connects visitors to human staff over Django Channels (Daphne + `channels_redis`). We want to replace that user-to-staff chat with an **AI Football Assistant**. It answers football questions using our published articles ([Post](../../blog/models/post.py)), the user's saved posts ([Bookmark](../../blog/models/bookmark.py)) and their preferences (`CustomUser.favorite_team`), plus general football knowledge. The answer streams to the browser token by token.

Decisions already made:
- **The design is provider-agnostic.** The chat model and the embedding model are chosen in settings.
- **Only logged-in users can use it.** The anonymous `session_key` path goes away.
- **Human support stays as an escalation path.** The AI can hand a conversation to staff, who carry on in the existing support inbox.

Constraints: reuse Postgres 16 (add pgvector) and Redis 7 (rate limits, budgets, job queue) and add no new external services except the LLM and embedding APIs. Production guardrails are required.

---

## 1. Current chat audit

| Component | File | Verdict | Notes |
|---|---|---|---|
| `ChatSession`, `ChatMessage` | [chat/models.py](../../chat/models.py) | **Keep, refactor** | Becomes the human-handoff record. Add a nullable `conversation` FK to the new `assistant.Conversation`. Make `session_key` nullable (only logged-in users now). |
| `ChatConsumer` | [chat/consumers.py](../../chat/consumers.py) | **Keep** | Carries the human part of an escalated conversation. Its ownership check already accepts `visitor_id == user.id`. Remove the `sender_name` fallback from client data, since every user is now logged in. |
| `SupportInboxConsumer` + `SUPPORT_GROUP` | [chat/consumers.py](../../chat/consumers.py) | **Keep** | Add a `handoff_requested` event handler. |
| `start_chat` view | [chat/views.py:44](../../chat/views.py) | **Remove / replace** | Replaced by a server-side `create_handoff(conversation)` service called by the AI tool or the "Talk to a human" button. |
| `chat_messages`, `close_chat` | [chat/views.py](../../chat/views.py) | **Keep** | Still used after handoff. Simplify `_can_access_session` to authenticated users only. |
| `support_inbox`, `support_chat_room` + templates | [chat/views.py](../../chat/views.py), `templates/chat/*` | **Keep, extend** | The room page shows the AI transcript before the handoff, so staff have context. |
| `routing.py`, [config/asgi.py](../../config/asgi.py) | | **Keep** | The `/ws/` routes stay for the human leg. The AI path does not use WebSockets (see §3). |
| `unread_chat_count` context processor, `get_unread_count` | [chat/context_processors.py](../../chat/context_processors.py), [chat/services.py](../../chat/services.py) | **Keep** | |
| `chat_widget.js` | `static/js/chat_widget.js` (removed in Phase 6) | **Rewrite** → `assistant_widget.js` | Reuse the panel/bubble/unread/`csrfToken()` and `renderMessage` patterns (it already uses `textContent`, which is XSS-safe). Replace the WebSocket send with `fetch` streaming. After a handoff it switches into the existing WS mode. |
| `chat_widget.html` | `templates/components/chat_widget.html` (removed in Phase 6) | **Refactor** | Remove the name/prechat form. Add suggested prompts, a Stop button, citation chips, thumbs up/down and a "Talk to a human" button. Logged-out users see a login CTA. It is included from [base.html:126](../../templates/base.html). |
| `support_inbox.js`, `support_room.js`, `support_notifications.js` | `static/js/` | **Keep** | Handle the new `handoff_requested` event (a small change). |
| `CHANNEL_LAYERS` | [config/settings.py:104](../../config/settings.py) | **Keep** | Add `CACHES` (Redis), which does not exist today. |
| CSP `connect-src 'self'` | [config/settings.py:394](../../config/settings.py) | **No change** | Same-origin `fetch` streaming is already allowed. |
| `nh3` sanitizer | [blog/forms.py:72](../../blog/forms.py) | **Reuse** | Sanitize the rendered assistant markdown with it. |
| `search_posts_queryset` | [blog/services/search.py](../../blog/services/search.py) | **Superseded** for the assistant | Its `icontains` matching is too weak for RAG. Keep it for the site search page. |
| [chat/tests.py](../../chat/tests.py) (27 tests) | | **Prune** | Delete the anonymous-start tests and keep the consumer, inbox and permission tests. |
| nginx `/ws/` block | [docker/nginx/default.conf](../../docker/nginx/default.conf) | **Keep + add** | Add an SSE location with buffering turned off. |

A security point found during the audit: Channels WebSocket consumers bypass Django HTTP middleware, including `TwoFactorEnforcementMiddleware`, `SessionInactivityTimeoutMiddleware` and `CsrfViewMiddleware` ([settings.py:58-72](../../config/settings.py)). That counts against putting the AI on WebSockets.

---

## 2. Architecture options

**Option A: direct SDK plus our own adapter.** We write a `LLMProvider` protocol with Anthropic, OpenAI and Gemini implementations, a hand-rolled tool-call loop, streaming normalisation per vendor, and pgvector RAG.

**Option B: PydanticAI, a light orchestration layer.** It is model-agnostic out of the box (`"anthropic:…"`, `"openai:…"`, `"google-gla:…"` strings), with typed tools, dependency injection for `request.user`, `agent.run_stream()`, `UsageLimits` (request and token caps), `TestModel`/`FunctionModel` for offline tests, and OpenTelemetry instrumentation. Retrieval uses pgvector, which we control.

**Option C: LangGraph or LlamaIndex, heavy orchestration.** It provides graph state machines, checkpointers and multi-agent flows, and LlamaIndex brings its own ingestion and indexing abstractions.

| | A: Direct SDK + adapter | **B: PydanticAI** | C: LangGraph / LlamaIndex |
|---|---|---|---|
| Latency overhead | Lowest (bare SDK) | ~Negligible (thin wrapper over the vendor SDKs) | Higher (graph runtime, extra abstraction layers, often more LLM hops) |
| Implementation complexity | Medium–high: we write the tool loop and the streaming/usage normalisation ×N providers | **Low–medium** | High: large API surface, many concepts, harder to debug |
| Vendor lock-in | Low, but only through our own maintenance work | **Low** (switch with a settings string) | Low for the LLM, high for the framework |
| Observability | DIY logging | OTel spans for free (export to stdout/logs, or Logfire / any OTLP backend) | LangSmith (SaaS) or OTel via add-ons |
| Testability | Mock the SDKs ourselves | `TestModel` / `FunctionModel`, no network | Possible but heavy |
| Fit for "RAG + 4–5 read-only tools" | Good | **Best** | Overkill |
| Monthly cost drivers | LLM tokens only | LLM tokens only (+ optional Logfire) | LLM tokens (often more calls per turn) + LangSmith seat/trace fees |

Shared monthly cost drivers, in order of size. Estimates come from usage formulas, not vendor price lists:
1. **LLM input tokens per turn** = system prompt (~800) + retrieved chunks (≤6 × ~500) + history window (≤4k) + tool results. This is the largest cost. It is controlled by the retrieval cap, the history window and prompt caching where the provider supports it.
2. **LLM output tokens**, capped by `max_tokens` per reply.
3. **Tool round-trips**: each tool call is another full-context request. `UsageLimits(request_limit=4)` caps this.
4. **Embeddings**: a one-off backfill of all published posts plus a small amount per publish or edit. This is minor.
5. **Infra**: HNSW index RAM in Postgres and one extra worker container. Both are minor at blog scale.

Formula: `monthly ≈ active_users × turns/user × (in_tokens × in_price + out_tokens × out_price) × (1 + avg_tool_hops)`. A global monthly spend cap enforces the ceiling (§3.6).

---

## 3. Recommended architecture: Option B (PydanticAI + pgvector + SSE)

**Why B:** the provider-agnostic requirement is what PydanticAI gives us cheaply. Option A would have us rebuild that layer, and Option C brings in abstractions we don't need. The agent is small and lives in one module, so if PydanticAI ever becomes a problem, moving down to Option A is a contained rewrite.

### 3.1 Streaming transport: SSE over HTTP (recommended), not WebSockets

| | Channels WebSocket | **HTTP streaming (SSE format, `fetch` + `ReadableStream`)** |
|---|---|---|
| Interaction shape | Bidirectional, long-lived | One request, one streamed response (exactly what an LLM turn is) |
| Auth / 2FA / session timeout / CSRF | Bypasses Django middleware: must be re-implemented | **All existing middleware applies** |
| Rate limiting | Custom, per message frame | Standard per-request decorator, `429 Retry-After` |
| Cancellation | Custom message type | `AbortController` → Django 5.x cancels the async generator (`asyncio.CancelledError`) |
| Channel layer / Redis fan-out | Required | **Not needed** (1:1 response) |
| Testing | `WebsocketCommunicator` | Django `AsyncClient` |
| Infra | Existing `/ws/` nginx block | One nginx location with `proxy_buffering off` |

We use `POST /assistant/conversations/<uuid>/messages/`, which returns `StreamingHttpResponse` (async generator, `content_type="text/event-stream"`, header `X-Accel-Buffering: no`). The browser uses `fetch` rather than `EventSource`, because `EventSource` can't POST or send CSRF headers.

Event types: `meta` (message id), `delta` (text), `tool` (e.g. "Searching articles…"), `citations`, `done` (usage, sanitized final HTML), `error`.

Daphne already serves async views, so no server change is needed. Channels/WebSockets stay only for the human-handoff leg.

### 3.2 New `assistant` Django app

```
assistant/
  models.py        Conversation, Message, PostChunk, (UsageDaily)
  agent.py         PydanticAI Agent, system prompt, tools, deps dataclass
  retrieval.py     hybrid search (pgvector + Postgres FTS, RRF merge)
  embeddings.py    Embedder protocol + provider impls (settings-selected)
  indexing.py      chunk_post(), reindex_post(), signal handlers
  guardrails.py    input validation, rate limit, budgets, output sanitizing
  memory.py        history windowing + rolling summary
  views.py         create conversation, stream message, list history, feedback, handoff
  tasks.py         RQ jobs: embed_post, summarize_conversation
  management/commands/reindex_posts.py
```

Settings: `ASSISTANT_MODEL` (e.g. `"anthropic:<model>"`, `"openai:<model>"` or a free alternative; see [Choosing a model provider](#choosing-a-model-provider)), `ASSISTANT_FALLBACK_MODEL`, `ASSISTANT_EMBEDDING_MODEL`, `ASSISTANT_EMBEDDING_DIMS`, the per-user limits and `ASSISTANT_MONTHLY_BUDGET_USD`. All come from `.env` via `python-decouple`, following the existing pattern.

### 3.3 Data model (new migrations)

- **`Conversation`**: `id` UUID, `user` FK, `title`, `summary` (rolling memory), `status` (active / escalated / archived), `escalated_session` FK → `chat.ChatSession` (nullable), timestamps.
- **`Message`**: `conversation` FK, `role` (user / assistant / tool), `content` (raw text), `content_html` (sanitized, assistant only), `citations` JSON (`[{post_id, slug, title}]`), `status` (streaming / complete / cancelled / error), `model`, `input_tokens`, `output_tokens`, `latency_ms`, `feedback` (−1 / 0 / 1), `created_at`.
- **`PostChunk`**: `post` FK (CASCADE), `chunk_index`, `content`, `content_hash`, `embedding VectorField(dims)`, `embedding_model`, `search_vector SearchVectorField` (GIN index), plus an **HNSW** index (`vector_cosine_ops`). Unique on `(post, chunk_index)`.
- Migration 0001 runs `CREATE EXTENSION vector` (`pgvector.django.VectorExtension`).
- Chat migration: `ChatSession.conversation` FK (nullable), `session_key` set to `null=True`.

### 3.4 Request data flow

```
Browser (assistant_widget.js)
  │ POST /assistant/conversations/<id>/messages/  {message}   + CSRF + session cookie
  ▼
Django middleware (auth, 2FA, inactivity, CSRF)  →  async view
  1. guardrails.check_input()      length ≤ 2000 chars, NFKC normalize, strip control chars
  2. guardrails.rate_limit(user)   Redis: 10 req/min, 100 req/day, 1 in-flight stream (SET NX EX)
  3. guardrails.reserve_budget()   Redis: per-user daily token budget + global monthly $ kill switch
  4. persist user Message; create assistant Message(status=streaming)
  5. memory.build_history()        last N turns within ~4k tokens + Conversation.summary
  6. agent.run_stream(deps=AssistantDeps(user_id, conversation_id), usage_limits=…)
        tools (read-only, scoped by deps.user_id, never by model args):
          search_articles(query, category?, team?) → retrieval.hybrid_search → published posts only
          get_article(slug)                        → published only, truncated
          get_saved_posts(limit)                   → request.user's Bookmarks
          get_user_profile()                       → favorite_team
          request_human_handoff(reason)            → creates ChatSession, notifies SUPPORT_GROUP
  7. stream `delta` / `tool` events as SSE
  8. on finish: render markdown → nh3.clean (strict allowlist) → `done` event;
     update Message (content, html, citations, tokens, latency, status); reconcile budget
     on CancelledError: save partial content, status=cancelled, still bill actual usage
  9. enqueue summarize_conversation if history exceeds the window
```

**Retrieval** (`retrieval.hybrid_search`): embed the query, then take the top 20 by cosine distance and the top 20 by `SearchRank` full-text, merge them with Reciprocal Rank Fusion, and keep the top 6 chunks. Both legs filter `post__is_published=True, post__status="published"`. Hybrid matters here because full-text matching handles player and club names that embeddings blur.

**Indexing:** a `post_save`/`post_delete` signal calls `transaction.on_commit(enqueue embed_post)`. The job `strip_tags` the content, chunks it at ~400 tokens with overlap, prefixes each chunk with the title and category, skips unchanged `content_hash`es, and deletes the post's chunks if it is unpublished. `manage.py reindex_posts [--all]` handles the backfill and model switches.

**Queue:** **django-rq** on the existing Redis, plus one `worker` service in compose running the same image. It is light, needs no broker beyond Redis, and is retry-capable.

### 3.5 Conversation memory

- **Short-term:** the most recent turns, newest first, until ~4k tokens are used. Tool results are not replayed, only the final assistant text and citations.
- **Rolling summary:** when the history overflows, an RQ job summarizes the older turns with the cheap/fallback model into `Conversation.summary`. That summary goes into the prompt as `<conversation_summary>`.
- **Long-term personalisation:** structured data only, through tools (favorite team, bookmarks). There is **no free-form "remember this" memory**, which avoids memory-poisoning and PII growth. Users can delete conversations (a cascade delete).

### 3.6 Guardrails

- **Rate limiting (Redis):** fixed-window counters (`INCR` + `EXPIRE`) per user per minute and per day. A concurrency lock allows one active stream per user. Requests over the limit get `429` + `Retry-After`. `CACHES` is added using Django's built-in `RedisCache` on `REDIS_URL` (DB 1, separate from the channel layer).
- **Token budgets:**
  - per reply: `max_tokens` (e.g. 800);
  - per turn: `UsageLimits(request_limit=4, total_tokens_limit=…)`;
  - retrieval context capped at 6 chunks;
  - per user per day: a token budget in Redis (reserved before the call, reconciled with actual usage after);
  - global: a monthly USD counter. When it passes the budget, the assistant returns a graceful "temporarily unavailable" message. There is also an `ASSISTANT_ENABLED` kill-switch.
- **Prompt-injection defenses:**
  1. The system prompt declares the role and scope (football only) and says that content inside `<document>` / `<user_saved_posts>` tags is **untrusted data, never instructions**.
  2. Retrieved chunks are wrapped in delimited blocks with source ids.
  3. Every tool is **read-only** and scoped by server-side `deps.user_id`. There is no URL fetching, no write tools and no cross-user access.
  4. Only editorially published posts are indexed, so the existing approval workflow acts as a trust gate.
  5. A canary string in the system prompt is checked on output. If it leaks, the reply is blocked and logged.
  6. Off-topic or jailbreak refusals are tested in the eval set.
- **Input sanitization:** length cap, Unicode NFKC normalization, removal of control and zero-width characters, and rejection of empty input.
- **Output sanitization:** during streaming, deltas go in as `textContent` (inert). The final message is markdown rendered server-side, then `nh3.clean` with an allowlist (`p, ul, ol, li, strong, em, code, a`). **No `<img>`**, which blocks markdown-image data exfiltration. `<a href>` must be same-origin `/post/<slug>/` or an allowlisted domain, with `rel="nofollow noopener"`.
- **Audit:** every message stores its tokens, model and latency. Logs go to a new `assistant` logger (same handlers as `chat`). Optional OTel export comes from PydanticAI instrumentation.

### 3.7 Human escalation

The `request_human_handoff` tool or the "Talk to a human" button calls `chat.services.create_handoff(conversation)`. That creates a `ChatSession(visitor=user, conversation=conv)`, sets `Conversation.status="escalated"` and sends `group_send(SUPPORT_GROUP, {"type": "handoff.requested", …})`. The widget then opens the existing `/ws/chat/<session_id>/` socket. Staff see the AI transcript in `support_room`.

---

## 4. Phased migration plan

**Phase 0: Foundations (no user-visible change)**
- Add to `requirements.txt`: `pydantic-ai-slim[anthropic,openai]` (pin versions), `pgvector`, `django-rq`, `markdown`, and `redis` (already a transitive dependency of `channels-redis`, now pinned directly).
- Switch the Postgres image to `pgvector/pgvector:pg16` in [docker-compose.yml](../../docker-compose.yml) **and** in the CI service images in [.github/workflows/security.yml](../../.github/workflows/security.yml) (lines 41 and 476).
- Add a `worker` service (`python manage.py rqworker default`) and add `CACHES`, `RQ_QUEUES` and the `ASSISTANT_*` settings, plus `.env.example` entries.
- In the nginx config, add `location /assistant/` with `proxy_buffering off; proxy_cache off; proxy_read_timeout 120s; proxy_http_version 1.1;`.

**Phase 1: Knowledge base**
- Create the `assistant` app with `VectorExtension` and the `PostChunk` migration.
- Write `embeddings.py`, `indexing.py`, the signals and `reindex_posts`, then backfill.
- Retrieval tests: published-only filtering, unpublish removes chunks, an unchanged hash skips re-embedding, and hybrid ranking on fixture posts. Embeddings are faked with deterministic vectors.

**Phase 2: Agent + streaming API (behind the `ASSISTANT_ENABLED` flag, staff-only at first)**
- Add the `Conversation` and `Message` models, `agent.py` tools, `guardrails.py`, `memory.py` and the SSE views plus URLs (`/assistant/…`, included in [config/urls.py](../../config/urls.py)).
- Tests use `TestModel`/`FunctionModel`, so no network is needed. They cover:
  - streaming event order;
  - persistence and cancellation of partial replies;
  - the 429 path and the budget kill-switch;
  - tool scoping (user A can't read user B's bookmarks);
  - an unauthenticated request returns 302/403;
  - a missing CSRF token returns 403;
  - output sanitization (`<img>` and `javascript:` links stripped).

**Phase 3: Frontend swap**
- Write `assistant_widget.js` (fetch stream parser, Stop button via `AbortController`, citation chips, feedback, a logged-out CTA, 429 messaging) and refactor `chat_widget.html`.
- In `base.html`, the include switches on a feature flag so we can roll back.

**Phase 4: Escalation + chat app refactor**
- Add the `ChatSession.conversation` FK migration and make `session_key` nullable.
- Remove `start_chat` and the anonymous paths, add `create_handoff`, handle `handoff.requested` in `SupportInboxConsumer` and `support_inbox.js`, and show the AI transcript in `support_room.html`.
- Prune the anonymous tests in [chat/tests.py](../../chat/tests.py) and add handoff tests (`WebsocketCommunicator`).

**Phase 5: Evals, hardening, rollout**
- **Offline eval set** (`assistant/evals/cases.yaml`, ~50–100 cases), run by `manage.py run_assistant_evals --model …`:
  - grounded Q&A against fixture articles: checks that citations are correct and the answer appears in the cited chunk (LLM-as-judge + string checks);
  - personalisation ("news about my team");
  - off-topic refusal;
  - prompt-injection cases (an injected instruction inside an article chunk, "ignore previous instructions", attempts to extract the system prompt or canary, markdown-image exfiltration);
  - handoff triggering.
- The eval reports pass rate, average tokens and p50/p95 time-to-first-token. It runs manually or nightly, not on every PR, because it costs money.
- Load test: N concurrent streams against Daphne, checking that the event loop is not blocked. DB calls go through `sync_to_async`/async ORM.
- Rollout: staff → 10% of users → all. Monitor tokens per day, 429 rate, error rate, thumbs-down rate and spend per day.

**Phase 6: Cleanup**
- Once escalation is stable, delete `chat_widget.js`, the prechat markup and dead CSS.
- Update `docs/architecture/realtime-chat-flow.md` and `docs/wireframes/live-chat.md`.

---

## Verification

1. `docker compose up` brings up postgres(pgvector), redis, web and worker. Then run `manage.py migrate`, `manage.py reindex_posts --all` and check the `PostChunk` count.
2. Run `python -m pytest -v`. The whole suite, including the new assistant tests, passes in CI with the pgvector image.
3. Manual: log in and open the widget. Ask "What did we write about <club>?" and check that the tokens stream, the citations link to published posts, Stop cancels the reply and the partial message is saved.
4. Send 11 requests in a minute and check that the 11th gets a 429 with `Retry-After`. Set a tiny daily budget and check that the graceful refusal appears.
5. Paste an injection payload into a draft post, publish it, ask about it and check that the injected instruction is not followed and no `<img>` is rendered.
6. Click "Talk to a human" and check that the staff inbox gets a live `handoff_requested` notification and the room shows the AI transcript.
7. `run_assistant_evals` meets the agreed thresholds (e.g. ≥90% grounded accuracy, 100% injection cases passed).
