# Real-Time Chat Architecture

Readers talk to the **AI Football Assistant** over plain HTTP streaming (`/assistant/…`, see [ai-football-assistant.md](ai-football-assistant.md)). When a conversation needs a person, it is **handed off** to the support team. From then on the reader and staff talk in real time over **Django Channels** WebSockets, and that live part is what this page covers.

A live chat can only start through a handoff. The anonymous "live chat" widget (`chat_widget.js`, `POST /chat/start/`) was retired in assistant Phase 6. Every chat visitor is now a logged-in user.

There is no polling fallback: the widget's human mode, the support inbox and the support room all need a live WebSocket.

Sources: `config/asgi.py`, `chat/routing.py`, `chat/consumers.py`, `chat/views.py`, `chat/services.py`, `chat/permissions.py`, `assistant/views.py`, `assistant/agent.py`, and the JS clients listed below.

## Components

| Component | File | Role |
|---|---|---|
| ASGI entrypoint | `config/asgi.py` | Routes the `websocket` scope to `AllowedHostsOriginValidator(AuthMiddlewareStack(URLRouter(chat.routing.websocket_urlpatterns)))`, which checks the origin and knows the session and user. |
| WebSocket routes | `chat/routing.py` | `ws/chat/support/` → `SupportInboxConsumer`; `ws/chat/<session_id>/` → `ChatConsumer`; any other path is refused |
| Handoff service | `chat/services.py` | `create_handoff(conversation, reason=…)` locks the conversation and either returns the open chat or creates a `ChatSession` with the reason as its first message. It marks the conversation `escalated` and, after commit, sends `handoff.requested` plus `unread.count` to the support group. `release_handoff(session)` puts the conversation back to `active` when the chat closes. |
| The way into a handoff | `assistant/views.py`, `assistant/agent.py` | The widget's **Talk to a person** button calls `POST /assistant/conversations/<uuid>/handoff/`, which calls `create_handoff`. The agent's `request_human_handoff(reason)` tool creates nothing: it offers the reader that button. |
| Visitor HTTP endpoints | `chat/views.py` | `chat_messages` returns a chat's newest 500 messages (GET). `close_chat` closes it (POST). For the chat's own visitor, the agent it is assigned to, and supervisors; anybody else gets the 404 of a chat that does not exist. The visitor never receives an agent's name or id. |
| Staff HTTP endpoints | `chat/views.py` | `support_inbox` lists open chats: one's own and unassigned ones with the first 80 characters of the last message (supervisors: all). `support_chat_room` shows one chat plus the **assistant transcript** from before the handoff, rendered as escaped text; for an unassigned chat it shows a claim page instead. `claim_chat` and `mark_read` are POST requests of their own; opening a page changes nothing. |
| `ChatConsumer` | `chat/consumers.py` | One room group per chat (`chat_<id>`), used by both the visitor's widget and staff. |
| `SupportInboxConsumer` | `chat/consumers.py` | One per connected staff member, in the shared `support_agents` group. It pushes `handoff.requested`, `session.claimed`, `chat.notify`, `session.closed` and `unread.count`, each only to those who may list the chat it is about. |
| Channel layer | `config/settings.py: CHANNEL_LAYERS` | `InMemoryChannelLayer` (dev default), or `channels_redis.core.RedisChannelLayer` when `REDIS_URL` is set |
| Persistence | `chat/models.py` | `ChatSession` (`visitor`, `conversation` → `assistant.Conversation`, `agent`, `status`) and `ChatMessage`. Every message is written to PostgreSQL before it is broadcast. |
| Client: assistant widget | `static/js/assistant_widget.js` | After a handoff the same panel switches to human mode: it loads history over HTTP, joins the chat socket, reconnects with backoff, keeps an unread badge, and returns to the assistant when staff close the chat. |
| Client: support inbox | `static/js/support_inbox.js` | Live list on `chat/support_inbox.html`. Rows are built with `textContent`. |
| Client: support room | `static/js/support_room.js` | Live message stream on `chat/support_room.html` |
| Client: badge | `static/js/support_notifications.js` | Unread count in the navbar (`masthead.html`), shown only to `admin`/`editor` roles |

## Sequence diagram: handoff and the first messages

```mermaid
sequenceDiagram
    participant Reader as Reader (browser)
    participant Widget as assistant_widget.js
    participant API as Django (assistant.views / agent)
    participant Service as chat.services.create_handoff
    participant Consumer as ChatConsumer
    participant Layer as Channel layer<br/>(InMemory or Redis)
    participant InboxConsumer as SupportInboxConsumer
    participant Agent as Support agent (browser)

    opt the assistant thinks the reader needs staff
        Widget->>API: POST …/messages/ (streamed turn)
        API-->>Widget: SSE offer: the "Talk to a person" button
    end
    Widget->>API: the reader presses it: POST /assistant/conversations/<uuid>/handoff/ {reason}
    API->>Service: create_handoff(conversation, reason)
    Service->>Service: Lock conversation; reuse open chat or create ChatSession<br/>+ first ChatMessage (reason); status = escalated
    Service->>Layer: on commit: group_send("support_agents", handoff.requested)
    Layer->>InboxConsumer: handoff.requested
    InboxConsumer-->>Agent: New row "From the assistant" prepended to inbox
    API-->>Widget: 201 {handoff}

    Widget->>API: GET /chat/<id>/messages/ (history)
    Widget->>Consumer: WebSocket connect ws/chat/<id>/
    Consumer->>Consumer: Allow the visitor, the assigned agent or a supervisor
    Consumer->>Layer: group_add("chat_<id>", channel)

    Agent->>API: Opens support_chat_room(<id>)
    API-->>Agent: Claim page: first 80 characters of the last message
    Agent->>API: POST …/claim/ (the first agent gets it)
    API-->>Agent: Chat + assistant transcript
    Agent->>Consumer: WebSocket connect ws/chat/<id>/
    Agent->>API: POST …/read/ while the chat is in view

    Reader->>Widget: Types a message
    Widget->>Consumer: WS send {message}
    Consumer->>Consumer: Save ChatMessage (sender = user)
    Consumer->>Layer: group_send("chat_<id>", chat.message)
    Consumer->>Layer: group_send("support_agents", chat.notify + unread.count)
    Agent->>Consumer: Sends a reply (is_staff_message=True)
    Layer-->>Widget: Delivered in real time ("Football Hub team")
```

## Sequence diagram: closing a chat

```mermaid
sequenceDiagram
    participant Agent as Support agent
    participant HTTP as Django (chat.views.close_chat)
    participant Layer as Channel layer
    participant Room as ChatConsumer (both parties)
    participant Inbox as SupportInboxConsumer (all staff)

    Agent->>HTTP: POST /chat/<id>/close/
    HTTP->>HTTP: ChatSession.status = "closed"<br/>release_handoff: conversation back to "active"
    HTTP->>Layer: group_send("chat_<id>", system message "This chat has been closed.")
    Layer-->>Room: Widget shows it and returns to the assistant
    HTTP->>Layer: group_send("support_agents", session.closed)
    Layer-->>Inbox: Row removed from the open-chats list
    HTTP->>Layer: group_send("support_agents", unread.count)
```

## Access control

- **Who the socket acts as** comes from the shared session policy in `users/session_policy.py` (called through `chat.permissions.socket_session_user()`), not from `scope['user']` (which `AuthMiddlewareStack` loads once, at connect, and never refreshes). Consumers **bypass Django's HTTP middleware**, so the policy re-applies the same rules the middleware uses to a fresh read of the session store:
  - the session must still exist and its password hash must still match (`django.contrib.auth.get_user`), and the user must still be active;
  - the inactivity timeout (`SESSION_INACTIVITY_TIMEOUT`, rule `idle_expired`, shared with `SessionInactivityTimeoutMiddleware`): an idle session is flushed, as the middleware's logout does;
  - the 2FA gate (`users.twofactor.session_passes_two_factor`): staff who owe enrollment, or whose session never passed the OTP step, are refused - otherwise a password alone would open the support inbox.
- **Only a valid inbound message is activity.** It refreshes the session's activity stamp (at most once a minute) with `touch_activity`, which re-reads the session row under a row lock and updates it in place: a concurrent HTTP write to the session is never overwritten, and a session deleted meanwhile is never recreated. In the other direction, an HTTP request that saves its copy of the session keeps the newer of the two stamps (`users.session_store`), so the stamp only ever moves forwards. Connecting, idling, receiving broadcasts and sending invalid or rejected messages never extend a session.
- **When it is checked:** at connect; before every inbound message; immediately when a revocation event arrives; every `WEBSOCKET_REVALIDATE_SECONDS` (default 30) by a background task that ends with the connection; and before forwarding a broadcast once the last check is older than that interval. A socket that fails is closed with code 4403 and forwards nothing more.
- **Revocation events** (`users/signals.py`, sent after the change commits): deleting a session (logout, inactivity timeout, single-session eviction, `cycle_key()` after a password change, admin deletion) sends `auth.revoke` to that session's group, `fh-session.<HMAC of the session key>`; a change to a user's password, active flag or role, or to their 2FA devices, sends `auth.revalidate` to `fh-user.<id>`. If the channel layer is unreachable, the logout or change still completes and the periodic check closes the socket within the interval.
- **`ChatConsumer`** accepts only the chat's visitor, the agent it is assigned to and supervisors (`chat.permissions.can_access_session`; `CHAT_SUPPORT_SCOPE=all` lets every agent in), re-checked with the role every time, so a demoted agent loses the room. Messages over `CHAT_MESSAGE_MAX_CHARS` (4000), more than 20 in 10 seconds on one socket, or more than 60 in a minute from one account over all its sockets, close it with code 4408. The sender name always comes from the server-side user and never from client data.
- **Open connections** are limited per account (`WEBSOCKET_MAX_PER_USER`, 10) through slots in Redis that are given back on close and expire if the server stops first. While Redis is down, a lower limit per process applies (`chat/socket_slots.py`). Over the limit, the socket closes with code 4429.
- **`SupportInboxConsumer`** accepts only `chat.permissions.is_support_agent(user)` (`user.role in ('admin', 'editor')`), and forwards an event only to those who may list the chat (`may_receive_event`).
- `AllowedHostsOriginValidator` rejects foreign `Origin` headers, which is what stands in for CSRF on the socket. The assistant itself runs over HTTP streaming, so it gets the full middleware stack.

## A structural note

On `chat/support_inbox.html`, a signed-in `admin`/`editor` has **two WebSocket connections** to `ws/chat/support/` at the same time:
- one from `support_notifications.js`, which is in the masthead on every page;
- one from `support_inbox.js`.

That doubles the group membership for that tab but doesn't change behaviour.

## Why Redis matters here

`InMemoryChannelLayer` only delivers `group_send()` to consumers in the **same process**. The handoff service, `close_chat`, a visitor's `ChatConsumer` and staff's `SupportInboxConsumer` may each run in different ASGI worker processes. Without Redis, a broadcast would never cross from one process to another. Any deployment with more than one Daphne process needs `REDIS_URL`. The assistant's load-test guidance recommends several processes (see [ai-football-assistant.md](ai-football-assistant.md), Phase 5), and [deployment-architecture.md](deployment-architecture.md) covers the setup.
