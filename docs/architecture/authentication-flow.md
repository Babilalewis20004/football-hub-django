# Authentication Flow

Full detail behind the summary in [security-architecture.md](security-architecture.md). Traced from `users/views.py`, `users/security.py`, `users/throttle.py`, `users/twofactor.py`, `users/middleware.py`, `users/signals.py`, and `users/forms.py`.

## Complete flowchart

```mermaid
flowchart TD
    A(["User opens /login/"]) --> B["Submits username, password, role"]
    B --> C{"throttle.status(username, client IP)<br/>account or source locked?"}
    C -- "Locked" --> D["record_attempt(reason=locked_out)<br/>Show lockout message<br/>(same wording regardless of whether<br/>the username is real; never counted,<br/>so it cannot extend the lock)"]
    D --> B
    C -- "Not locked" --> E{"requires_captcha(username)?<br/>(failures >= LOGIN_CAPTCHA_AFTER_ATTEMPTS,<br/>or recently locked)"}
    E -- "Yes" --> F{"CAPTCHA valid?"}
    F -- "No" --> G["record_attempt(reason=captcha_failed)<br/>(logged only: no password was checked,<br/>so it never counts towards the lockout)"]
    G --> C
    F -- "Yes" --> T
    E -- "No" --> T["throttle.begin_attempt(): atomically count<br/>this attempt as a failure up front<br/>(locks at the threshold; refused if a<br/>concurrent attempt locked meanwhile)"]
    T --> H{"role in (editor, author, contributor, reader)?"}
    H -- "No" --> I["record_attempt(reason=invalid_role)<br/>Generic 'Invalid credentials'"]
    I --> B
    H -- "Yes" --> J["authenticate(username, password)"]
    J --> K{"user found AND<br/>user.role == submitted role?"}
    K -- "No" --> L["record_attempt(reason=invalid_credentials<br/>or role_mismatch)<br/>Generic 'Invalid credentials'<br/>(or the lock message if this attempt set it)"]
    L --> B
    K -- "Yes" --> M["throttle.settle_success(): take the count back<br/>record_attempt(successful=True)<br/>django.contrib.auth.login(request, user)"]
    M --> N["enforce_single_session signal handler:<br/>if role in {admin, editor, author}<br/>or the account is staff or superuser,<br/>delete this user's other Session rows that have<br/>not passed the second factor (row locked, so of<br/>two simultaneous sign-ins only one stays)"]
    N --> O{"two_factor_gate(user)"}
    O -- "'setup'<br/>(role requires 2FA, none enrolled yet)" --> P["Redirect to /2fa/setup/"]
    O -- "'verify'<br/>(a confirmed TOTP device exists)" --> Q["Redirect to /2fa/verify/"]
    O -- "None<br/>(reader, no 2FA opted in)" --> R["Redirect to safe `next` or home"]
    P --> S["Scan QR / enter manual key<br/>Submit 6-digit code"]
    S --> T{"device.verify_token(code)?"}
    T -- "No" --> S
    T -- "Yes" --> U["Device confirmed<br/>Old unconfirmed devices cleaned up<br/>10 recovery codes generated + shown once<br/>Every other session of the account ends<br/>otp_login(request, device)"]
    U --> R
    Q --> V["Enter TOTP code or recovery code"]
    V --> W{"Throttled?<br/>(device.verify_is_allowed())"}
    W -- "Yes" --> X["Show wait-time message"]
    X --> V
    W -- "No" --> Y{"Valid TOTP code?"}
    Y -- "Yes" --> Z["otp_login(request, device)<br/>Every other session of a privileged<br/>account ends, verified ones too"]
    Y -- "No" --> AA{"Valid unused recovery code?"}
    AA -- "Yes" --> AB["otp_login(request, recovery_device)<br/>Every other session of a privileged<br/>account ends, verified ones too<br/>Warn: N codes remaining"]
    AA -- "No" --> AC["Invalid code error"]
    AC --> V
    Z --> R
    AB --> R
    R --> AD(["Fully authenticated, OTP-verified session"])
    AD --> AE["Every subsequent request:<br/>SessionInactivityTimeoutMiddleware checks<br/>elapsed time since last_activity"]
    AE --> AF{">SESSION_INACTIVITY_TIMEOUT<br/>(default 300s)?"}
    AF -- "Yes" --> AG["Force logout()<br/>'Session expired due to inactivity' message"]
    AF -- "No" --> AH["Refresh last_activity timestamp<br/>(not for requests a page sends by itself,<br/>such as dashboard refreshes)<br/>Continue request"]
    AD --> AI["Every subsequent request:<br/>TwoFactorEnforcementMiddleware"]
    AI --> AJ{"Gate still 'setup' or<br/>'verify' AND not is_verified()?"}
    AJ -- "Yes" --> AK["Redirect back to the owed 2FA step<br/>(covers /admin/ logins and bookmarked URLs<br/>that bypass login_view)"]
    AJ -- "No" --> AL["Request proceeds normally"]
    AD --> AM["User clicks Logout<br/>(POST /logout/)"]
    AM --> AN["django.contrib.auth.logout()<br/>Redirect home"]
```

## Key behaviors worth calling out explicitly

- **The lockout/CAPTCHA/error responses are indistinguishable for real vs. nonexistent usernames.** This is a deliberate anti-enumeration measure (see code comments in `users/security.py`), not an oversight — a penetration tester should expect this and not flag it as a bug.
- **Role selection is a genuine authorization input, not decoration.** Because `login_view` compares the submitted `role` against `user.role`, a correct password with the wrong role selected fails exactly like a wrong password. `admin` is deliberately not one of the selectable options here - admin accounts authenticate through the separate `/admin/` login form instead (see below).
- **The `/admin/` login path is a separate code path** (`users/forms.py: LockoutAwareAdminAuthenticationForm`, installed via `users.admin: admin.site.login_form = ...`) that applies the same throttle (`users/throttle.py`) and CAPTCHA logic against the same counters, but does **not** duplicate the role-matching check (Django admin login only checks `is_staff`). It is covered by `enforce_single_session` (via the shared `user_logged_in` signal) and by `TwoFactorEnforcementMiddleware` (which runs on every request regardless of login path), but not by `login_view`'s own post-login redirect logic.
- **2FA verification state lives on the session** (`django_otp`'s `is_verified()`), separate from Django's own `is_authenticated`. A user can be `is_authenticated=True` but not yet `is_verified()` — that gap is exactly what `TwoFactorEnforcementMiddleware` closes on every request, not just immediately after login. Sensitive actions (changing accounts in the admin, for example) also want a recent code: `users/fresh_mfa.py` asks for one again after 15 minutes.
- **A username means one account.** The name is brought to one Unicode form before the counters, the password check and the audit row see it (`users/usernames.py`). The account counter uses the exact spelling, because sign-in does too, so two accounts whose names differ only in letter case can neither lock nor unlock each other. New names that differ only in letter case are refused by the forms and by a database trigger; `manage.py username_conflicts` lists the ones from before.
- **Recovery codes are single-use and finite.** Only a keyed digest of each code is stored (`users/mfa_secrets.py`), and a code is deleted when it is used; the UI warns with the number that is left. See [mfa-key-management.md](../security/mfa-key-management.md).

## Where this is enforced (file map)

| Step | File |
|---|---|
| Lockout / CAPTCHA policy | `users/security.py`, `users/throttle.py` (counters and locks) |
| Login view logic | `users/views.py: login_view` |
| Admin login form override | `users/forms.py: LockoutAwareAdminAuthenticationForm`, `users/admin.py` |
| Single-session eviction | `users/signals.py: enforce_single_session`; `users/views.py: two_factor_verify` for verified sessions, which the password alone does not end |
| 2FA policy (who/when) | `users/twofactor.py` |
| 2FA views (setup/verify/disable/regenerate) | `users/views.py` |
| Session inactivity timeout | `users/middleware.py: SessionInactivityTimeoutMiddleware` |
| 2FA enforcement backstop | `users/middleware.py: TwoFactorEnforcementMiddleware` |
| Middleware ordering | `config/settings.py: MIDDLEWARE` (both custom middlewares run after `django_otp.middleware.OTPMiddleware`, which populates `request.user.is_verified()`) |
