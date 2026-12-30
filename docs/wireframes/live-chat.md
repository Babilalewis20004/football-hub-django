# Assistant Widget (and live chat with staff)

**Template:** `templates/components/assistant_widget.html`
**JS / CSS:** `static/js/assistant_widget.js`, `static/css/components/chat.css` (bubble and panel chrome, shared with the support room) and `static/css/components/assistant.css`
**Included:** from `base.html` on every page except `chat/support_inbox.html` and `chat/support_room.html`, which have their own chat UI (see [support-inbox.md](support-inbox.md)). It is only included when `assistant.context_processors.assistant_widget` returns `assistant` or `login`. Otherwise the page has no chat widget.
**Backing endpoints:**
- `/assistant/conversations/…`: create, list, history, streamed messages, delete, handoff;
- `/assistant/messages/<id>/feedback/`;
- after a handoff: `GET /chat/<id>/messages/` and the WebSocket `ws(s)://<host>/ws/chat/<session_id>/`.

**Who sees it:**

| Visitor | Widget |
|---|---|
| Assistant off (`ASSISTANT_ENABLED=False`) | none |
| Staff (admin/editor roles, `is_staff`) | assistant |
| Logged-in reader inside the rollout (`ASSISTANT_STAFF_ONLY=False`, bucket < `ASSISTANT_ROLLOUT_PERCENT`) | assistant |
| Logged-in reader outside the rollout | none |
| Logged out, rollout complete (100%) | log-in prompt |
| Logged out, rollout not complete | none |

The human-only "live chat" widget that used to appear here (`chat_widget.js`, a pre-chat name form, `POST /chat/start/`, open to anonymous visitors) was retired in assistant Phase 6. Staff are now reached through the assistant's handoff.

## Wireframe

```text
Collapsed (floating over page content):
                                                    +------+
                                                    |  ✨  |  <- #chat-bubble-btn (+ unread badge)
                                                    +------+

Log-in prompt (logged out, rollout complete):
                                   +----------------------------------+
                                   | Football Hub Assistant         X |
                                   |----------------------------------|
                                   | Log in to ask our assistant ...  |
                                   |            [ Log in ]            |
                                   +----------------------------------+

Assistant, empty conversation:
                                   +----------------------------------+
                                   | Football Hub Assistant [New chat] X |
                                   |----------------------------------|
                                   | Hi Sam! I answer football ...    |
                                   | (Latest on my team)              |
                                   | (Summarise my saved articles)    |
                                   | (Explain the offside rule)       |
                                   |----------------------------------|
                                   | [Ask a football question…] [➤]   |
                                   | AI answers can be wrong.  Talk to a person |
                                   +----------------------------------+

Assistant, answering:
                                   +----------------------------------+
                                   | You: Who won the derby?          |
                                   | Assistant: Searching articles…   |
                                   |   ...streamed answer text...     |
                                   |   [Derby report] (citation chip) |
                                   |   👍 👎                           |
                                   |----------------------------------|
                                   | [..............................] [■ Stop] |
                                   +----------------------------------+

Handed off to staff (same panel):
                                   +----------------------------------+
                                   | 🎧 You're chatting with the      |
                                   |    Football Hub team.            |
                                   | You: I'd like to talk to a person|
                                   | Football Hub team: Hi, how can   |
                                   |   I help?                        |
                                   |----------------------------------|
                                   | [Message the Football Hub team…] [➤] |
                                   +----------------------------------+
```

## Data flow

1. **Starting a conversation:** the widget creates one with `POST /assistant/conversations/` and keeps its id in `localStorage` (`footballhub_assistant_conversation_<user id>`, so a shared browser never shows one account another's thread). On reload it restores the history.
2. **Asking a question:** `POST /assistant/conversations/<uuid>/messages/` returns an SSE-formatted stream, which the widget reads with `fetch` + `ReadableStream`. The events are:
   - `meta`;
   - `tool` (status text such as "Searching articles…");
   - `delta` (text, inserted inertly);
   - `citations`;
   - `handoff`;
   - `done` (the sanitized final HTML) or `error`.

   **Stop** aborts the request, and the server saves the partial reply as cancelled.
3. **Refused requests:** a question that gets a 429 or 503 is taken out of the thread and put back in the input. The notice shows the server's message and the wait from `Retry-After`.
4. **Talk to a person** opens a handoff chat. The assistant can offer that button; only the reader can press it. The panel then shows the handoff banner, loads the chat history (`GET /chat/<id>/messages/`) and joins `ws/chat/<id>/`. Staff replies show as "Football Hub team" and add to the unread badge while the panel is closed.
5. **When staff close the chat**, a system message arrives, the socket closes and the panel returns to the assistant.

See [architecture/realtime-chat-flow.md](../architecture/realtime-chat-flow.md) for the handoff sequence diagrams and [architecture/ai-football-assistant.md](../architecture/ai-football-assistant.md) for the assistant itself.

## Access control

- **Assistant endpoints:**
  - return 404 unless the visitor may use the assistant;
  - return 401 JSON when logged out;
  - enforce CSRF, 2FA and the inactivity timeout through normal Django middleware;
  - check that the conversation belongs to the visitor.
- **Chat endpoints and socket:** the chat's own logged-in visitor, the agent it is assigned to, and supervisors (`chat.permissions.can_access_session`). Everybody else gets a 404.

## States / error handling

- **Streaming errors** show an inline note on the reply. A conversation id the server no longer knows (404) is forgotten, and a new conversation starts.
- **Lost socket in human mode:** the widget reconnects with exponential backoff (5 attempts). After that it asks the reader to reload.

## Responsive behaviour

- The panel is 370×540 px (`assistant.css`), limited to the viewport (`max-width: calc(100vw - 32px)`, `max-height: calc(100vh - 120px)`), so it fits phone widths.
- The log-in prompt panel sizes to its content.
