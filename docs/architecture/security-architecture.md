# Security Architecture

This is the most heavily engineered part of the codebase. Every control documented here is traced to a specific file.

Why the most important ones look the way they do, with the tests behind them, is told in the [application security case study](../case-study/application-security-case-study.md).

## Controls at a glance

| Area | Control | Where |
|---|---|---|
| Authentication | Role must match the account; generic errors; no username enumeration | `users/views.py` |
| Brute force | Lockout after 5 failures per account, longer when repeated, and after 20 per client address whatever the account; CAPTCHA after 2; wrong CAPTCHAs never count, so nobody can lock an account without guessing passwords | `users/throttle.py`, `users/security.py` |
| 2FA | TOTP mandatory for Admin, Editor and Author, staff and superusers, enforced by middleware on every request including `/admin/`; seeds encrypted and recovery codes hashed with keys kept outside the database; a fresh code for sensitive actions | `users/twofactor.py`, `users/mfa_secrets.py`, `users/middleware.py` |
| Sessions | DB-backed; 5-minute inactivity timeout, which background requests do not extend; single session for staff; WebSockets re-check logout, timeout and 2FA on every message and at least every 30 s, and close with `4403` | `users/middleware.py`, `chat/permissions.py`, `chat/consumers.py` |
| Authorization | One set of rules for site, admin and WebSockets; hidden and missing objects answer the same 404; nobody approves their own text; support agents read only chats assigned to them | `blog/permissions.py`, `blog/workflow.py`, `chat/permissions.py` |
| XSS | Auto-escaping; post HTML sanitized with nh3 in `Post.save()`, so admin and shell writes are covered too; assistant output rendered through a tag and link allowlist | `blog/models/post.py`, `assistant/guardrails.py` |
| Uploads | Images only, limited in size and dimensions, re-encoded without metadata; an image is as visible as the post it belongs to | `core/media.py`, `blog/views/media.py` |
| LLM | Tools scoped to published posts and the requesting user's own data, the only write being a handoff to staff that the reader confirms; prompt-leak canary; per-user rate limits, token budgets and a spend ledger that deleting conversations cannot reset | `assistant/` |
| Abuse limits | Request sizes, search, listings, chat messages, connections, feedback, sign-ups, uploads and CSP reports are all bounded | `core/request_limits.py`, `core/ratelimit.py`, `chat/consumers.py` |
| Logging | Separate rotating `security`, `errors`, `activity` and CSP logs per container, without tokens, links or message text; client IP never taken from `X-Forwarded-For` | `config/settings.py`, `users/security.py` |
| Records | Account security events, sign-in attempts and AI usage can be added to but not changed or deleted by the application's own database role | `core/migrations`, `docker/postgres/` |
| Headers | CSP (nonce-based, enforced), `X-Frame-Options: DENY`, `nosniff`, `same-origin` referrer, HttpOnly cookies; HTTPS, HSTS and Secure cookies in the hardened start | `config/settings.py` |
| Containers | Ports on `127.0.0.1` only, the application without root rights or Linux capabilities, secrets as files per service, separate database and Redis accounts, limits on memory and processes | `docker-compose*.yml` |

## Security flow diagram

```mermaid
flowchart TD
    Start(["User submits login form"]) --> Lockout{"Account or client address locked?<br/>(users.throttle)"}
    Lockout -- "Yes" --> LockedMsg["Show lockout message<br/>(generic, same for real/unreal usernames)"]
    Lockout -- "No" --> Captcha{"Recent failure streak<br/>>= LOGIN_CAPTCHA_AFTER_ATTEMPTS?"}
    Captcha -- "Yes" --> CaptchaCheck{"CAPTCHA valid?"}
    CaptchaCheck -- "No" --> RecordFail1["Record attempt (reason=captcha_failed)<br/>not counted towards lockout"] --> Lockout
    CaptchaCheck -- "Yes" --> RoleCheck
    Captcha -- "No" --> RoleCheck{"role in<br/>(editor, author, contributor, reader)?"}
    RoleCheck -- "No" --> RecordFail2["Record failed attempt<br/>(reason=invalid_role)"] --> GenericError["Generic 'Invalid credentials'"]
    RoleCheck -- "Yes" --> Authn{"authenticate()<br/>succeeds AND<br/>user.role == submitted role?"}
    Authn -- "No" --> RecordFail3["Record failed attempt<br/>(reason=invalid_credentials/role_mismatch)"] --> GenericError
    Authn -- "Yes" --> RecordSuccess["Record successful attempt"] --> DjangoLogin["django.contrib.auth.login()"]
    DjangoLogin --> SingleSession["users.signals.enforce_single_session<br/>(role admin/editor/author: evicts other sessions<br/>that have not passed the second factor)"]
    SingleSession --> Gate{"users.twofactor.two_factor_gate(user)"}
    Gate -- "'setup' (role requires 2FA, none enrolled)" --> Setup["/2fa/setup/ — QR enrollment"]
    Gate -- "'verify' (device confirmed, any role)" --> Verify["/2fa/verify/ — TOTP or recovery code<br/>(role admin/editor/author: then every other session ends)"]
    Gate -- "None" --> Session["Authenticated session established"]
    Setup --> Verify2["otp_login() on confirmation"] --> Session
    Verify --> Session
    Session --> PermCheck{"Django permission /<br/>role check per view"}
    PermCheck --> App["Django application response"]
```

## Authentication

### Username/password authentication
Standard Django `authenticate()`/`login()` (`django.contrib.auth`), backed by `CustomUser` (`AUTH_USER_MODEL = 'users.CustomUser'`). Passwords are stored using Django's default hasher chain (PBKDF2-SHA256 first).

**Names and letter case.** Signing in, throttling and the operator commands all use the name exactly as stored, letter case included. No two accounts can have names that differ only in case: the registration form, the admin and a database trigger (`users.0009`) refuse it, also when two requests arrive together. Names with invisible or control characters are refused as well. Older pairs keep working; `manage.py username_conflicts` lists them by id.

**Unusual, load-bearing detail:** the public login form (`templates/users/login.html`) requires the user to additionally select a **role** (`Editor`/`Author`/`Contributor`/`Reader`) from a dropdown. `users/views.py: login_view` rejects the attempt — with the same generic error as a wrong password — if `user.role != role`. This means a valid password alone is not sufficient; the submitted role must also match the account's actual role. `admin` accounts are excluded from `PUBLIC_LOGIN_ROLES` entirely and must authenticate through `/admin/` instead.

### Login attempt tracking & throttling
`users/throttle.py` + `users/models.py: LoginThrottle` (counters) and `LoginAttempt` (audit trail). Every attempt (success or failure, real or nonexistent username) is recorded in `LoginAttempt`. Throttling uses separate counter rows, read and written under a row lock: each attempt is counted as a failure *before* its password is checked and taken back on success, so concurrent guesses cannot overshoot a limit.

- **Per account name:** `LOGIN_MAX_FAILED_ATTEMPTS` (default 5) failures within `LOGIN_FAILURE_WINDOW_MINUTES` (15) lock the name for `LOGIN_LOCKOUT_MINUTES` (2). Further lockouts double that, capped at `LOGIN_LOCKOUT_MAX_MINUTES` (30); the escalation resets on success, on a password change or reset, or after `LOGIN_LOCKOUT_RESET_HOURS` (24) without a lockout.
- **Per client source:** `LOGIN_SOURCE_MAX_FAILURES` (20) failures from one address (an IPv6 client's /64), across any usernames, within `LOGIN_SOURCE_WINDOW_MINUTES` (15) block that source for `LOGIN_SOURCE_LOCKOUT_MINUTES` (15). This is the control against password spraying.
- **Fixed expiry:** a lock's expiry is set once, at the attempt that reaches the threshold. Requests refused while locked and wrong CAPTCHAs (`NO_CREDENTIAL_CHECK_REASONS`) are audited but never touch the counters, so they cannot extend a lock. When a lock expires, the count starts again from zero.
- **What clears a counter:** only a complete sign-in of that same account, with its exact name. Another account, or an admin login that still waits for its second factor, clears nothing.
- **Recovery:** a password change or reset clears the account's lock; asking for a reset does not. An operator can clear one lock early with `python manage.py login_throttle unlock --username NAME --reason TEXT` (or `--ip ADDR` for a source); exactly one target and a reason are required, nothing else is touched, and each unlock is audited as a `LoginAttempt` row (`operator_unlock_account` / `operator_unlock_source`) plus a `security` log line naming the operating-system user, target, rows cleared and reason.
- **Maintenance:** `python manage.py login_throttle prune` deletes only counters that are unlocked and untouched for longer than every window that could still read them (at least 2 days; see `users.throttle.prune_cutoff`). It never removes an active lock or a `LoginAttempt` row and is safe to repeat. Run it hourly; the proposed schedule is in the [operations guide](../security/operations-security.md#10-scheduled-maintenance).
- Counters are kept in PostgreSQL, not the cache, so a Redis outage neither disables throttling nor blocks logins.

**Deliberate design choice:** lockout is keyed on the *submitted username string*, not on whether it maps to a real account, and the lockout/CAPTCHA/error responses are identical either way — this prevents the login form from being usable to enumerate valid usernames.

### CAPTCHA
`django-simple-captcha`. Progressive: once a username's failure count reaches `LOGIN_CAPTCHA_AFTER_ATTEMPTS` (default 2, must stay below the lockout threshold), or the account was recently locked, the next attempt must include a solved CAPTCHA, checked *before* credentials. Applied identically to:
- The public login form (`LoginCaptchaForm` in `users/forms.py`).
- Registration (`RegisterForm` includes a `CaptchaField` unconditionally).
- The Django admin login (`LockoutAwareAdminAuthenticationForm`, installed via `admin.site.login_form = ...` in `users/admin.py`) — so `/admin/` cannot be used to bypass lockout/CAPTCHA.

### TOTP two-factor authentication (django-otp)
`users/twofactor.py`, `users/views.py`, `users/mfa_secrets.py`. Built on `django_otp.plugins.otp_totp` (TOTP devices) and `otp_static` (recovery codes). What the database holds is protected with keys that are not in it: seeds are encrypted with AES-256-GCM, bound to the account and the device, and recovery codes are kept as HMAC-SHA-256 digests. See [mfa-key-management.md](../security/mfa-key-management.md).

- **Mandatory** for `admin`, `editor`, `author` roles (`TWO_FACTOR_REQUIRED_ROLES`) and for every staff or superuser account. These roles are redirected to `/2fa/setup/` before they can do anything else, enforced both immediately after login (`login_view`) and on every subsequent request (`TwoFactorEnforcementMiddleware`, covering the `/admin/` login path too, which bypasses `login_view` entirely).
- **Optional** for `reader` and `contributor` accounts, self-service via the profile page.
- **A fresh code** (at most `ADMIN_FRESH_MFA_MINUTES` old) is needed for sensitive steps in the admin, and the password and a code for changing one's own security settings. A code is accepted once.
- Enrollment: a QR code (`otpauth://` URL rendered via `qrcode`, embedded as a `data:image/png;base64,...` URI — this is why `img-src` in the CSP allows `data:`) plus a manual base32 key fallback. A device is created unconfirmed and flips to confirmed only once the user proves a valid code.
- **10 recovery codes** are generated at enrollment (and on-demand regeneration) and shown exactly once. Each works once; regenerating invalidates all previous codes.
- Login-time verification (`/2fa/verify/`) accepts either a live TOTP code or an unused recovery code, both throttled with django-otp's built-in exponential backoff (`device.verify_is_allowed()`).
- Privileged roles cannot disable 2FA themselves (`two_factor_disable` blocks it). A superuser can reset somebody else's, never their own, with a reason, their password and a current code (`CustomUserAdmin.reset_mfa_view`). That ends the account's sessions, and enrolling again needs an enrollment authorisation from an operator. Without any superuser left to ask, there is `manage.py mfa_enrollment break-glass`: see [operations-security.md](../security/operations-security.md#12-when-you-are-locked-out).
- `OTP_ADMIN_HIDE_SENSITIVE_DATA = True` hides raw TOTP secrets/recovery codes in Django admin, even from superusers browsing the device list.

### Session management
- Sessions are DB-backed: `SESSION_ENGINE = "users.session_store"`, Django's database backend with two changes. Saving a session never moves its `last_activity` stamp back behind a newer one written meanwhile by a chat socket. And a sign-out is final: a request that was still running cannot bring the session back, not even if it was just giving it a new key.
- `SessionInactivityTimeoutMiddleware` (`users/middleware.py`) stamps a `last_activity` timestamp into the session on every authenticated request that a person made; what pages and browsers send by themselves (polling, CSP reports, images, the icon) does not count (`PASSIVE_URL_NAMES`); if more than `SESSION_INACTIVITY_TIMEOUT` seconds (default 300 = 5 minutes) have passed, it force-logs-out the user and shows an explanatory message — rather than letting the session silently expire at the storage layer.
- `SESSION_COOKIE_AGE = SESSION_INACTIVITY_TIMEOUT` and `SESSION_SAVE_EVERY_REQUEST = True` provide a *backstop* at the storage layer with the same window, in case the middleware is ever bypassed.
- `SESSION_EXPIRE_AT_BROWSER_CLOSE = True`.
- **Single-session enforcement for privileged roles**: `users/signals.py: enforce_single_session`, hooked to Django's `user_logged_in` signal (so it applies no matter which login path is used, including `/admin/`). For `admin`/`editor`/`author` accounts, a fresh login deletes the user's other `django_session` rows that have not passed the second factor (found by decoding each session's `_auth_user_id`, since the `Session` model has no user FK). Verified sessions end when the new one is verified (`users/views.py: two_factor_verify`): the password alone does not sign its owner out. `reader` accounts may stay logged in on multiple devices simultaneously.
- `SESSION_COOKIE_HTTPONLY = True`.
- **WebSockets follow the same rules**, from one shared policy (`users/session_policy.py`). A chat socket's session is re-read from the session store on connect, on every inbound message, every `WEBSOCKET_REVALIDATE_SECONDS` (default 30) and before forwarding outbound traffic once its last check is older than that (`chat/consumers.py: AuthorisedSocketMixin`). Logout, single-session eviction, password changes, deactivation, role changes and 2FA resets also close affected sockets immediately through channel-layer events (`users/signals.py`). The socket closes with code `4403` once the session no longer passes the policy. Only a valid inbound message counts as activity, so an open or idle socket never keeps a session alive. See [realtime-chat-flow.md](realtime-chat-flow.md).

### Logout
`POST`-only (`@require_POST`), `@login_required`, at `/logout/` (`users.views.logout_view`) — calls `django.contrib.auth.logout()` and logs the event. Also reachable from within the 2FA setup/verify pages ("Log out instead") for a user stuck mid-flow.

## Authorization

Two authorization mechanisms, now kept in sync by `users/signals.py: sync_role_group` (see below — this was previously a known gap; it has since been fixed):

### 1. `CustomUser.role` (application-level role field)
A plain string field — one of `admin`/`editor`/`author`/`contributor`/`reader` (`CustomUser.ROLE_CHOICES`) — checked directly in code for: which login roles are selectable, which roles require 2FA, which roles get single-session enforcement, which roles can act as chat support agents, and object-level post-editing rules. `role` defaults to `"reader"` at the model level, so every newly registered account (`users/forms.py: RegisterForm`, which deliberately has no `role` field for a public user to submit) starts as a Reader.

### 2. Django Groups & Permissions (`blog/management/commands/setup_roles.py`)
A `manage.py setup_roles`-driven system that creates five Django `Group`s — **Admin, Editor, Author, Contributor, Reader** — and assigns `Permission` rows to each. This is the system Django's own permission checks (`request.user.has_perm(...)`, `@permission_required` in `blog/views/posts.py`) actually resolve against for a non-superuser:

| Group | Permissions granted |
|---|---|
| Admin | All permissions on the `Post` content type (add/change/delete/view + `can_publish_post`/`can_feature_post`/`can_approve_post`) |
| Editor | `add_post`, `change_post`, `delete_post`, `view_post`, `can_publish_post`, `can_feature_post`, `can_approve_post` |
| Author | `add_post`, `view_post` only — **deliberately excludes `change_post`** (a code comment explains: that permission is checked globally, not per-object, so granting it would let any author edit every other author's posts; authors edit their own posts via an object-level ownership check in `post_update` instead, which needs no permission) |
| Contributor | `add_post`, `view_post` (same as Author) |
| Reader | `view_post` only |

### Editorial action matrix

The table above lists raw Django permission codenames; this is the same authorization mapped onto the actions available. The rules are in `blog/permissions.py` and the transitions in `blog/workflow.py`, shared by the site and the admin. The full table, with chat and admin, is in [authorization-matrix.md](../security/authorization-matrix.md).

| Role | Create Articles | Edit Own Articles | Edit Others' Articles | Submit for Review | Withdraw from Review | Approve / Request Changes | Publish | Delete |
|---|---|---|---|---|---|---|---|---|
| **Admin** | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Editor** | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| **Author** | ✅ | ✅¹ | ❌ | ✅² | ✅² | ❌ | ❌ | ❌ |
| **Contributor** | ✅ | ✅¹ | ❌ | ✅² | ✅² | ❌ | ❌ | ❌ |
| **Reader** | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |

¹ Own post only, and only while it's `draft` or `needs_changes` (`AUTHOR_EDITABLE_STATUSES`, `blog/permissions.py`). Once the post is submitted (`in_review`), approved or published, the author can no longer edit it: otherwise an edit made after review would go live without anyone re-reviewing it. To change a post that's in review, the author withdraws it first; an approved post needs an editor to request changes. Holding `blog.change_post` (Admin/Editor) skips the ownership and status checks; a published post also needs the publish and approve permissions.
² Own post only; "Submit for review" requires status `draft`/`needs_changes`, "Withdraw" requires `in_review`.

Behaviors worth calling out because they're easy to assume otherwise:
- There is no "Reject" action or status — a post an Editor/Admin sends back is `needs_changes` (`post_request_changes`), and the author resubmits it through the same `post_submit_for_review` action, not a separate re-draft step.
- **Publishing needs an approval of the exact text.** Every change to a reviewed field raises the post's `revision`, and only a post whose current revision was approved can be published. Every form carries the revision it was made from; a request about an older one gets a 409. Tags count as part of the text: the admin lists them, and they change only with a post.
- **Nobody approves their own work:** not the author, and not whoever made the latest change. An editor's change to a published post is live at once and marked as unreviewed until another editor approves it. An installation with a single editor can switch this off with `BLOG_ALLOW_SELF_APPROVAL = True` in `config/settings.py`; it is not read from `.env`.
- **A hidden post does not exist** for whoever may not see it: pages, forms, transitions, likes and its images all answer the same 404 as a slug that was never used.

### Keeping the two in sync: `users/signals.py: sync_role_group`
A `post_save` signal on `CustomUser` that runs whenever `role` actually changes (new user, or an existing user's `role` was edited) and calls `apply_role_group()`: it adds the user to the one Group matching their new `role` and removes them from the other four application-role Groups, so a role change can never leave a user holding two roles' worth of Group permissions at once (e.g. still in "Editor" after being demoted to "Reader"). The mapping itself (`ROLE_GROUP_NAMES`) is derived directly from `CustomUser.ROLE_CHOICES` rather than duplicated, since the choice labels (Admin/Editor/Author/Contributor/Reader) already match the Group names exactly.

`apply_role_group()` is also reused by `manage.py backfill_user_roles` (see below) to repair any account whose Group membership drifted from its `role` field before this signal existed, without duplicating the add/remove logic a second time.

### Default Reader assignment and legacy accounts
- **New registrations:** `role` defaults to `"reader"` at the model level, and `RegisterForm.Meta.fields` doesn't include `role` — so nothing in `request.POST` can ever set it, even a deliberately crafted extra `role=admin` field. Django `ModelForm`s only ever populate fields listed in `Meta.fields`; anything else in the POST body is silently ignored.
- **Existing/legacy accounts:** `manage.py backfill_user_roles` (`users/management/commands/backfill_user_roles.py`) resets any account whose `role` value isn't one of `ROLE_CHOICES` to `"reader"` — never any other role — and, separately, repairs Group membership for accounts whose `role` is already valid but whose Groups never got synced to it. It's idempotent and wired into `docker/entrypoint.sh` right after `setup_roles`, so it runs automatically on every deploy rather than needing a manual shell command.

### Root cause of the "Admin shown as Reader" bug
`users/migrations/0002_customuser_role.py` added the `role` column with `default='reader'` via `AddField` — which, per Django's migration semantics, backfills that default onto **every existing row**, including any superuser created via `createsuperuser` *before* that migration ran. `createsuperuser` only ever sets `is_superuser`/`is_staff`/the username/password — it doesn't know about this project's custom `role` field, so it was never set explicitly either. The result: an account that's a genuine Django superuser (`is_superuser=True`, full DB/admin access) can have `role="reader"`, and anything reading `user.role` (the masthead's admin-only UI, `TWO_FACTOR_REQUIRED_ROLES`, `SINGLE_SESSION_ROLES`, `chat.permissions.SUPPORT_ROLES`, `PUBLIC_LOGIN_ROLES`) sees "Reader", not "Admin".

### Relationship between Django superuser, `is_staff`, and the application Admin role
These are three genuinely independent flags/values, and this project does **not** collapse them into one another automatically:

- **`is_superuser`** — Django's own "bypass every permission check" flag. Only ever set explicitly (`createsuperuser`, or by another superuser in Django admin).
- **`is_staff`** — required to log into `/admin/` at all. Also only ever set explicitly.
- **Application `role="admin"`** — this project's own concept, checked directly in `user.role`-based code paths (2FA requirement, single-session eviction, chat support-agent access, the masthead's admin-only UI) and, via `sync_role_group`, in the "Admin" Django Group's `Post` permissions.

Nothing in this codebase sets any one of these from the others — a superuser is not automatically given `role="admin"`, and setting `role="admin"` does not grant `is_staff`/`is_superuser`. This is deliberate: `manage.py backfill_user_roles` and the Django-admin role selector both intentionally avoid ever promoting an account to the application Admin role on their own (see "Protecting the Admin role" below) — only a human with shell/superuser access decides that, the same existing mechanism the test fixtures already use (`role="admin", is_staff=True`, set together by hand). Because Django admin's user-management screens require the `users.change_customuser`/`users.view_customuser` permissions — which no application-role Group grants — only a superuser (who bypasses permission checks entirely) can currently reach the role-management UI in practice, regardless of what `role` value a staff account happens to hold.

### Protecting the Admin role in the Django admin UI
`users/admin.py: CustomUserAdmin.get_form` strips `"admin"` out of the `role` dropdown's choices for any request user that isn't a Django superuser, leaving Reader/Contributor/Author/Editor as the only selectable values. A superuser still sees the full choice list — that's the one remaining path to grant the Admin role through the UI, consistent with it already being the only role that requires deliberate, out-of-band setup (`is_staff`/`is_superuser`) alongside it.

### Role summary table

| Role | 2FA | Single-session | Public login option | Can create posts | Can approve/publish | Chat support agent |
|---|---|---|---|---|---|---|
| Admin | Mandatory | Yes | No (uses `/admin/`) | Yes (via Group) | Yes (via Group) | Yes |
| Editor | Mandatory | Yes | Yes | Yes (via Group) | Yes (via Group) | Yes |
| Author | Mandatory | Yes | Yes | Yes (via Group) | No | No |
| Contributor | Optional (self-service) | No | Yes | Yes (via Group) | No | No |
| Reader | Optional (self-service) | No | Yes | No | No | No |

## Application security

| Control | Setting/mechanism | Notes |
|---|---|---|
| CSRF protection | `django.middleware.csrf.CsrfViewMiddleware`, `CSRF_COOKIE_HTTPONLY = True` | Standard Django CSRF tokens in every form; HTMX requests get the token injected via a global `htmx:configRequest` listener reading the `<meta name="csrf-token">` tag. The `/csp-report/` endpoint is explicitly `@csrf_exempt` because browsers POST CSP reports without a token. Everything that changes something is a POST request, claiming a chat and marking messages as read included. |
| XSS protection | Django template auto-escaping (default) + `nh3.clean()` of `Post.content` in `Post.save()` (`blog/models/post.py`) | Sanitizing in the model rather than the form covers every write path: the editor form, Django admin, management commands and the shell. The editor's own filtering runs in the browser and is not relied on. `Post.excerpt` is derived as plain text (tags stripped, entities unescaped) and the listing templates render it auto-escaped, never `\|safe`. Comment content is rendered without `\|safe`, relying on auto-escaping. Assistant replies are rendered from Markdown and then cleaned with a tag/URL allowlist (see `ai-football-assistant.md` §3.6). Both filters check an address the way a browser reads it and drop one they cannot read (`core/html.py`). An article that would take far more time or memory to clean than its length suggests is refused (`blog/sanitize.py`; limits in `docs/security/operations-security.md`). |
| SQL injection protection | Django ORM; the few raw statements (advisory locks, triggers in migrations) take parameters or contain no input | Search/homepage/taxonomy views build querysets with `Q()` objects, never string-interpolated SQL |
| Uploaded images | `core/media.py`, `blog/views/media.py` | PNG, JPEG, WebP and GIF only, by content; limits on bytes, pixels and frames; re-encoded without metadata under a new name, on the site and in the admin. A file is served by the visibility of what shows it: a draft's picture answers 404 to everyone who may not open the draft, and one that nothing refers to any more to everybody. Behind Nginx, Django decides and Nginx sends (`X-Accel-Redirect`). |
| Request limits | `core/request_limits.py`, `core/ratelimit.py`, `docker/nginx/default.conf` | Bodies are limited by path (413), a body without a stated size is refused (411), NUL characters in an address are refused (400). Feedback, sign-ups, comments, likes, uploads, searches and password resets are limited per account or address. |
| Pages with personal content | `core/headers.py` | `private, no-store` for everyone signed in and for account pages, so neither a shared cache nor the browser's back button shows them after signing out. |
| Clickjacking | `X_FRAME_OPTIONS = 'DENY'`, `django.middleware.clickjacking.XFrameOptionsMiddleware`, plus CSP `frame-ancestors 'none'` (belt-and-suspenders) | |
| MIME sniffing | `SECURE_CONTENT_TYPE_NOSNIFF = True` | |
| Referrer leakage | `SECURE_REFERRER_POLICY = 'same-origin'`; account-recovery pages `strict-origin` (never the path; `no-referrer` would break their own forms) | |
| HTTPS enforcement | `PRODUCTION`, on unless `DEBUG` is on: `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_HSTS_SECONDS` | The safe values are the defaults, and the app refuses to start when one is switched off (`core/checks.py`). The local demo declares `PRODUCTION=False` for plain HTTP on `127.0.0.1`; the hardened start ignores such an entry. HSTS starts at 300 seconds and is sent over HTTPS only. |
| Content Security Policy | `django-csp` 4.0, enforced (`CONTENT_SECURITY_POLICY`) unless `DEBUG` is on | Nonces for the inline `<script>` blocks and the CDN scripts, no script host allowed as such, hashes on the CDN files. `'unsafe-inline'` remains for `style-src` only. Violations are logged via `/csp-report/`. See [CSP_NOTES.md](../security/csp/CSP_NOTES.md). |
| Password hashing | Django's default hasher chain (PBKDF2-SHA256) | Reused for admin, chat, and account-deletion password-confirmation checks (`user.check_password(...)`) throughout `users/views.py` |
| Password strength validation | `AUTH_PASSWORD_VALIDATORS`: `UserAttributeSimilarityValidator`, `MinimumLengthValidator`, `CommonPasswordValidator` | Server-side; a separate client-side JS meter (`password-strength.js`) on the registration page is advisory only, not enforced |
| Open-redirect protection | `users.security.safe_next_url()` / `django.utils.http.url_has_allowed_host_and_scheme()` | Applied to every `?next=` parameter across login, 2FA, and newsletter-subscribe redirect flows |
| WebSocket abuse limits | `chat/consumers.py`, `chat/socket_slots.py` | Inbound messages over `CHAT_MESSAGE_MAX_CHARS` (4000), more than 20 in 10 s on one socket, or more than 60 a minute from one account over all its sockets close the socket with code `4408`; unauthorised access closes with `4403`. Open connections per account are limited, in the hardened start also per address (Nginx); an account's slot is given back on close, or expires if the server stopped without doing so. |
| Client IP attribution | `users.security.get_client_ip()`, `CLIENT_IP_HEADER`, `TRUSTED_PROXY_IPS` | `X-Forwarded-For` is never trusted, because any client can set it and spoof the IP recorded against a login attempt. Behind a proxy, set `CLIENT_IP_HEADER` to the header *that proxy* overwrites and list the proxy in `TRUSTED_PROXY_IPS` (addresses, CIDR ranges or host names); the header is used only on requests from a listed proxy and only if it holds a single valid address. Host names are looked up at most every 10 seconds, and again (at most every 5 seconds) when an unknown peer appears, so a recreated proxy is recognised at its new address; a name that fails to resolve is trusted at nothing until it resolves again, because Docker answers a removed container the same way as a DNS outage. `docker-compose.prod.yml` sets `HTTP_X_REAL_IP` and `nginx`. Otherwise `REMOTE_ADDR` is used. `manage.py check` warns (`users.W001`) if the header is set without trusted proxies. |
| CSP report endpoint | `config/views.py: csp_report` | Unauthenticated by necessity, so bodies over 16 KiB are refused with `413` before parsing, to stop it being used to fill the disk. Malformed, deeply nested or unexpected JSON is ignored with `204`; only known fields are logged, shortened. |
| Security event logging | `security` logger → `security.log` in each container's own log folder | Records lockouts, failed logins (public and admin), CAPTCHA failures, denied transitions, 2FA failures/successes, privilege changes, deletions, operator commands and chat sockets closed for oversized or too-frequent messages: who, what, result and ids, never message text, tokens or links. All log files rotate (`LOG_MAX_BYTES` default 10 MiB × `LOG_BACKUP_COUNT` default 5), and the containers' own output is bounded too. |
| Protected records | Triggers on `AccountSecurityEvent`, `LoginAttempt` and the AI usage tables | The database role the application runs as can add to them, not change or delete. Old records are removed only by an owner's command, which previews first. See [operations-security.md](../security/operations-security.md). |

## Known gaps

- `style-src` still allows inline styles (see `CSP_NOTES.md`).
- The local demo is plain HTTP on `127.0.0.1`. In the hardened start, traffic between Nginx, the app and Redis stays unencrypted inside Docker's internal networks.
- Whoever controls the machine or the database owner's password can change any record or log.
- When Redis is down, limits that are counted there fall back to a counter per process, and open chats rely on their own regular re-check instead of being closed at once.
- Per-source login throttling counts one client address (or IPv6 /64). A spraying campaign spread over many addresses is limited only by the per-account limit and the CAPTCHA.
- An account that has written posts cannot be deleted before the posts are reassigned or deleted (`PROTECT`).
