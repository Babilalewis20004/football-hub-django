# Data Flow Diagrams

## 1. User authentication (password + role + optional 2FA)

```text
User
 |
 v
Login form (templates/users/login.html)
 [username, password, role dropdown, optional CAPTCHA]
 |
 v
users.views.login_view
 |
 +--> users.throttle.status()             -- reject if the account name or the client
 |                                            source is locked, same message regardless
 |                                            of whether username exists
 +--> users.throttle.begin_attempt()      -- count the attempt atomically before the
 |                                            password is checked (settled on success)
 +--> users.security.requires_captcha()   -- require + validate CAPTCHA if recent
 |                                            failure streak crossed threshold
 +--> role in PUBLIC_LOGIN_ROLES check    -- reject invalid/admin role selection
 +--> django.contrib.auth.authenticate()  -- verify password
 +--> user.role == submitted role check   -- reject on mismatch (generic error)
 |
 v
users.security.record_attempt()  --> LoginAttempt row (PostgreSQL)
 |
 v
django.contrib.auth.login()
 |
 v
users.signals.enforce_single_session  -- if role in {admin, editor, author}: evicts the
                                          user's Session rows without a second factor
 |
 v
users.twofactor.two_factor_gate(user)
 |
 +--> 'setup'  --> /2fa/setup/  --> QR enrollment --> otp_login() --> recovery codes shown
 +--> 'verify' --> /2fa/verify/ --> TOTP or recovery code --> otp_login() --> a privileged
 |                                                user's other sessions end
 +--> None     --> (reader with no 2FA)
 |
 v
Authenticated + (if applicable) OTP-verified session
 |
 v
Redirect to safe `next` URL, or home
```

See [authentication-flow.md](authentication-flow.md) for the full flowchart including failure/lockout branches.

## 2. Blog post publishing (editorial workflow)

```text
Author
 |
 v
post_create (blog.views.posts, requires blog.add_post permission)
 |
 v
PostForm  --> clean_title (min 5 chars), clean_content (nh3.clean() sanitization)
 |
 v
Post.save()  -- status="draft", is_published=False, is_approved=False
              -- auto-generates unique slug, auto-fills excerpt if blank
 |
 v
PostgreSQL (blog_post row) + Notification("saved as a draft")
 |
 v
Author clicks "Submit for review"  --> blog.workflow.submit
 |     (own post, blog.add_post, and the revision the author saw)
 v
status = "in_review"  --> Notification to author
 |
 v
Editor dashboard (editor_dashboard, requires blog.can_approve_post)
 |
 +--> "Request changes" --> blog.workflow.request_changes --> status="needs_changes",
 |     approval cleared, editor_feedback=<text> --> Notification to author
 |     --> Author can edit + submit again (loop)
 |
 +--> "Approve" --> blog.workflow.approve
                     -- not one's own post, not a text one changed last
                     --> status="approved", approved_revision=<this revision>
                     --> Notification to author
 |
 v
Editor clicks "Publish" --> blog.workflow.publish (requires blog.can_publish_post)
 |     -- only if the current revision is the approved one
 |
 +--> is_published=True, status="published", published_at=now
 +--> outbox entry "announce this post" (same transaction)
 |
 v
PostgreSQL + Notification("now published!") to author
 |
 v
Reader (anonymous or authenticated)
 |
 v
post_detail view  -- workflow.find(): published, or own post, or editor; else 404
 |
 v
One view counted per reader and article in 30 minutes + related_posts computed
 |
 v
Rendered blog/post_detail.html
```

Every transition locks the post's row, checks again whether the actor may see and change it, and compares the revision the form was made from with the current one (409 if the post changed in between).

### Status state diagram

The five real `Post.status` values and the transitions between them — no "Pending"/"Rejected"/"Revision"/"Archived" state exists in the code, only what's below:

```text
                         author/contributor: submit for review
              ┌─────────────────────────────────────────────┐
              │                                               ▼
           Draft                                        In Review
              ▲                                          │      │
              │  author/contributor: withdraw ────────────┘      │
              │                                                   │ editor/admin:
              │                                                   │ request changes
              │                                                   ▼
              │                                          Needs Changes
              │                                                   │
              └───────────────────────────────────────────────────┘
                       author/contributor: submit for review (loop)

In Review ──editor/admin: approve──> Approved ──editor/admin: publish──> Published
```

Notes:
- Author and Contributor follow the identical path above — submitting and withdrawing need ownership and `blog.add_post`, not a particular role (see the editorial action matrix in [security-architecture.md](security-architecture.md)).
- Publishing requires `status == "approved"` and that the approval was given to the current revision. Editing an approved post sends it back to review.
- Editing a **published** post (editors only) changes it at once. It stays marked as carrying unreviewed changes until another editor approves them; unpublished in that state, it returns to review.
- Unpublishing returns a post to "approved". Publishing it again does not announce it again.
- "Withdraw from review" (`in_review` → `draft`) is author/contributor-initiated and distinct from "Request changes" (`in_review` → `needs_changes`), which is editor/admin-initiated.

## 3. Search

```text
User
 |
 v
GET /search/?q=<term>  (masthead search box)
 |
 v
blog.views.search.search_posts
 |
 +--> rate limit per address (429); the query's length is logged, never its text
 |
 v
Post.objects.filter(Q(title__icontains) | Q(content__icontains) |
                     Q(category__name__icontains) | Q(tags__name__icontains),
                     is_published=True).distinct()
 |
 v
Paginator (10 per page)
 |
 v
blog/search_results.html
```

The query is limited to 100 characters and to a number of searches per minute and address.

## 4. Assistant handoff and live chat (reader to support agent)

Readers normally talk to the AI assistant over HTTP streaming (see [ai-football-assistant.md](ai-football-assistant.md)). A live chat with staff can only start from that conversation. The anonymous `/chat/start/` widget was retired in assistant Phase 6.

```text
Logged-in reader in the assistant widget (components/assistant_widget.html + assistant_widget.js)
 |
 v
"Talk to a person": POST /assistant/conversations/<uuid>/handoff/
   (the agent's request_human_handoff tool only offers this button)
 |
 v
chat.services.create_handoff(conversation, reason)
 |
 +--> Locks the conversation; returns the open ChatSession if there is one
 +--> Otherwise creates ChatSession(visitor, conversation) + first ChatMessage (reason)
 +--> Conversation.status = escalated
 +--> On commit: notifies "support_agents" (type: handoff.requested, unread.count)
       -- only reaches other processes if REDIS_URL is set
 |
 v
Widget loads GET /chat/<id>/messages/ and opens ws(s)://<host>/ws/chat/<session_id>/
 |
 v
chat.consumers.ChatConsumer.connect()
 |
 +--> Access check: the visitor of the chat, the agent it is assigned to, or
 |     a supervisor. An agent claims an unassigned chat first, with a POST
 +--> Joins channel-layer group "chat_<session_id>"
 |
 v
User sends a message over the socket
 |
 v
ChatConsumer.receive() --> ChatMessage.objects.create() --> PostgreSQL
 |
 +--> channel_layer.group_send("chat_<session_id>", ...) --> both parties in the room
 +--> channel_layer.group_send("support_agents", type=chat.notify) --> supervisors, the
       assigned agent, or all agents while nobody has the chat (first 80 characters)
 +--> If sender is a visitor: recomputed unread count broadcast to "support_agents"
 |
 v
Support agent (in Support Inbox or an open chat room)
```

See [realtime-chat-flow.md](realtime-chat-flow.md) for the full sequence diagram and channel-layer detail, including the Redis-vs-in-memory distinction.

## 5. Telegram announcement

```text
Django (blog.workflow.publish)
 |
 v
core.outbox.record("blog.telegram_announce", key="telegram:post:<id>")
 |     -- a row in the same transaction: no publication without it, and none
 |        for a publication that was rolled back; one per post, ever
 v
After the commit: a job in Redis (or, if Redis is down, the next maintenance run)
 |
 v
Worker: blog.workflow._deliver_telegram_announcement
 |
 +--> not configured, not published any more, or announced before: skipped
 |
 v
blog.services.telegram.announce(post, link)   -- plain text, bounded waits
 |
 v
Telegram Bot API --> channel subscribers
 |
 +--> sent:              post.telegram_announced_at = now (shown in the dashboards)
 +--> certainly not sent: tried again later, a limited number of times, then "failed"
 +--> not known:          "unclear", never repeated by itself
```

This is strictly one-way (outbound announcements only) — the bot does not poll or receive webhooks, and no other post-status transition (approve, request-changes, etc.) triggers a Telegram message, only publishing. See [TELEGRAM.md](../../TELEGRAM.md).

## 6. Feedback & newsletter subscription

```text
User (any, including anonymous)
 |
 v
pages/feedback.html  -- 1-5 star rating (required), optional name/email/comment
 |
 v
pages.views.feedback_view
 |
 +--> If authenticated: user/name/email auto-filled from the account
 |
 v
Feedback.objects.create()  --> PostgreSQL (pages_feedback)
 |
 v
Success message, redirect back to the feedback page

---

User
 |
 v
Newsletter form (footer, on every page)
 |
 v
pages.views.subscribe_view  --> Subscriber.objects.get_or_create(email=...)
 |
 v
PostgreSQL (pages_subscriber)  -- no confirmation/double opt-in email is sent
```
