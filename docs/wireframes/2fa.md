# Two-Factor Authentication (2FA)

**Users/roles:** `admin`, `editor`, `author` and every staff or superuser account (mandatory); `contributor` and `reader` (optional, self-service via Profile). See [architecture/security-architecture.md](../architecture/security-architecture.md) for the full policy.

## 2FA Setup (enrollment)

**Template:** `templates/users/two_factor_setup.html`
**Route:** `/users/2fa/setup/` (`users.views.two_factor_setup`, name=`two_factor_setup`)

```text
+----------------------------------------------------+
|  [ REQUIRED FOR YOUR ROLE ] (badge, only if required) |
|                                                      |
|  Set up two-factor authentication                    |
|                                                      |
|  1. Scan this QR code with your authenticator app:    |
|     +----------------+                                |
|     |  [ QR IMAGE ]  |   (data: URI, server-generated) |
|     +----------------+                                |
|     Can't scan? Enter manually: XXXX XXXX XXXX XXXX    |
|                                                      |
|  2. Enter the 6-digit code from your app:              |
|     Code: [........]                                  |
|     [ Activate & Continue ]                            |
|                                                      |
|  --------------------------------------------------  |
|  [ Log out instead ] (POST form)                       |
+----------------------------------------------------+
```

**Before this page:** the password alone does not start an enrollment (`templates/users/two_factor_authorise.html`). A reader or contributor opens a link sent to the confirmed recovery address, or enters a one-time code from an operator. Accounts whose role requires 2FA need the operator's code. Whoever has an authenticator already uses it to start its replacement from the profile page.

**Form:** `TwoFactorCodeForm` (single `code` field, POST, CSRF-protected), hidden `next`.

**On success:** device confirmed, any other unconfirmed devices cleaned up, 10 recovery codes generated and shown exactly once on the recovery-codes screen below, and the account's other sessions end.

**On failure:** "Incorrect code. Check your authenticator app and try again." inline field error.

## Recovery Codes (shown once)

**Template:** `templates/users/two_factor_recovery_codes.html`
**Route:** rendered directly by `two_factor_setup` (on success) and by `/users/2fa/recovery-codes/regenerate/` (name=`two_factor_regenerate_codes`)

```text
+----------------------------------------------------+
|  Save your recovery codes                            |
|                                                      |
|  ⚠ These are shown only once. Store them somewhere    |
|    safe — each can be used once if you lose access    |
|    to your authenticator app.                         |
|                                                      |
|  abcd-efgh-jkmn-pqrs-tuvw   xyz2-3456-789a-bcde-fghj  |
|  kmnp-qrst-uvwx-yz23-4567   89ab-cdef-ghjk-mnpq-rstu  |
|  ... (10 total)                                        |
|                                                      |
|  [ ] I have saved these codes                          |
|  [ Continue ] (disabled until checkbox is checked)     |
+----------------------------------------------------+
```

**Behavior:** the "Continue" link is disabled (`aria-disabled`) until the checkbox is checked, toggled by inline JS. Destination differs: fresh enrollment (`just_enrolled=True`) continues to `next` or `/`; a mid-session regeneration continues to `/users/profile/`.

## 2FA Verify (per-session check after login)

**Template:** `templates/users/two_factor_verify.html`
**Route:** `/users/2fa/verify/` (`users.views.two_factor_verify`, name=`two_factor_verify`)

```text
+----------------------------------------------------+
|  Enter your authentication code                      |
|                                                      |
|  Code: [........]  (accepts a live TOTP code          |
|                      OR an unused recovery code)      |
|                                                      |
|  [ error message, if any — throttle wait time or      |
|    "Invalid code" ]                                   |
|                                                      |
|  [ Verify ]                                           |
|  --------------------------------------------------  |
|  [ Log out instead ] (POST form)                        |
+----------------------------------------------------+
```

**Behavior:**
- Every fresh password login lands here (or at Setup) before reaching the rest of the app, regardless of role, if a confirmed device exists.
- `TwoFactorEnforcementMiddleware` re-checks this on **every subsequent request** in an unverified session — including direct navigation to a bookmarked URL and logins that bypass `login_view` entirely (e.g. `/admin/`).
- Verifying with a recovery code shows a warning with the number of codes remaining.
- TOTP and recovery codes share one failure budget per account, with a growing wait after repeated failures — shown as a "wait N seconds" message.

## Managing 2FA (embedded in Profile, not a standalone page)

See [profile.md](profile.md). "Regenerate recovery codes" and "Replace authenticator" are there for everyone with 2FA on. "Disable 2FA" is only shown to accounts whose role does not require 2FA. Each needs the password and a current code, or an unused recovery code.

## Confirming again (`/users/2fa/reauth/`)

**Template:** `templates/users/two_factor_reauth.html` (`users.views.two_factor_reauth`). Sensitive actions, such as changing accounts in the admin, ask for a fresh code when the last one is older than 15 minutes (`ADMIN_FRESH_MFA_MINUTES`), and return to a safe `next` afterwards.

## Navigation summary

```text
Login (password step)
   |
   v
two_factor_gate(user)
   |
   +--"setup"--> 2FA Setup --> Recovery Codes shown --> next/home
   |
   +--"verify"-> 2FA Verify --(TOTP or recovery code)--> next/home
   |
   +--None-----> next/home directly
```
