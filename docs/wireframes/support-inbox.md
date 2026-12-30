# Support Inbox (Staff Chat Management)

**Users/roles:** `admin`, `editor` only (`chat.permissions.is_support_agent` / `support_agent_required` decorator — `chat.models.SUPPORT_ROLES = ('admin', 'editor')`). `author`/`reader` accounts get a 403 if they navigate here directly.

## Support Inbox

**Template:** `templates/chat/support_inbox.html`
**JS:** `static/js/support_inbox.js`
**Route:** `/chat/support/` (`chat.views.support_inbox`, name=`support_inbox`)

```text
+----------------------------------------------------------------+
| MASTHEAD (badge: Support Inbox N)  / NAVBAR                      |
| (note: chat widget bubble is NOT rendered on this page)          |
+----------------------------------------------------------------+
| < Back                                                            |
|                                                                    |
|  Support Inbox                                                    |
|  #support-session-list                                            |
|  +--------------------------------------------------------+       |
|  | Visitor name        Updated Xm ago                       |     |
|  | "last message preview..."             [ Agent: username ] |     |
|  |                                        or [ Unassigned ]   |     |
|  |--------------------------------------------------------- |      |
|  | Visitor name        Updated Xm ago                        |     |
|  | "last message preview..."             [ Unassigned ]       |     |
|  +--------------------------------------------------------+       |
|                                                                    |
|  #support-empty-msg  ("No open chats" — shown when list is empty)  |
+----------------------------------------------------------------+
```

Each row is an `<a>` to `support_chat_room` for that session's ID. Only open chats are listed: an agent sees their own and the unassigned ones, a supervisor all. The preview is the first 80 characters of the last message.

**Real-time behavior:** `support_inbox.js` opens `ws/chat/support/` and handles four event types without a page reload: `handoff.requested` (prepend a new row with a "From the assistant" badge and the reader's reason, built with `textContent`), `chat.notify` (bump an existing row to top + brief highlight), `session.claimed` (another agent took it: remove the row, or show who has it to supervisors), `session.closed` (remove the row).

## Support Chat Room

**Template:** `templates/chat/support_room.html`
**JS:** `static/js/support_room.js`
**Route:** `/chat/support/<session_id>/` (`chat.views.support_chat_room`, name=`support_chat_room`)

```text
+----------------------------------------------------------------+
| < Back to inbox                                                   |
|                                                                    |
|  Chat with {{ session.visitor_name }}    [ Open / Closed ]         |
|                                              [ End chat ]           |
|  (End chat button disabled if session already closed)              |
|                                                                    |
|  #support-room-messages (server-rendered history on first paint,    |
|   then live-appended via WebSocket)                                 |
|  +--------------------------------------------------------+        |
|  | Visitor: message text                       time         |      |
|  | Staff (you): message text                    time         |      |
|  +--------------------------------------------------------+        |
|                                                                    |
|  #support-room-form                                                |
|  [.......................................] [ Send ]                |
|  (disabled if session is closed)                                    |
+----------------------------------------------------------------+
```

**Claiming:** an unassigned chat shows a claim page first (`support_claim.html`): the visitor's name, the beginning of the last message and a "Claim chat" button. Only after claiming can an agent read the messages and the assistant transcript. One's own request for help cannot be claimed.

**Read receipts:** opening the page changes nothing. While the assigned agent has the chat in view, the page sends a POST request that marks the visitor's messages as read and updates the unread badges.

**Supervisors** (role `admin`, or a superuser) can open every chat without claiming it. Looking into one that is assigned to somebody else is recorded and does not mark its messages as read.

## Unread badge (embedded in the global masthead, staff only)

**Template:** `components/masthead.html` (conditional block), **JS:** `static/js/support_notifications.js`

```text
Masthead (admin/editor only):
  [ Support Inbox  🔴 3 ]   <- #support-unread-badge, hidden via d-none
                               unless support_unread_count > 0 initially,
                               then kept live by its own WebSocket
```

This badge script opens its own independent WebSocket to `ws/chat/support/` — so on `support_inbox.html` itself, a staff member has **two simultaneous connections** to that same endpoint (one from the badge script in the masthead, one from `support_inbox.js`). Both display the same underlying event stream; this is a structural inefficiency, not a functional bug (see [architecture/realtime-chat-flow.md](../architecture/realtime-chat-flow.md)).

## Access control summary

| Action | Requirement |
|---|---|
| View support inbox / room (HTTP) | `chat.permissions.support_agent_required` → `@login_required` + `role in ('admin', 'editor')`, else `PermissionDenied` (403) |
| Connect to `ws/chat/support/` | Same role check inside `SupportInboxConsumer.connect()` |
| Connect to `ws/chat/<id>/` as staff | The agent the chat is assigned to, or a supervisor. `CHAT_SUPPORT_SCOPE=all` opens every chat to every agent |
