# Profile

**Template:** `templates/users/profile.html`
**Route:** `/users/profile/` (`users.views.profile`, name=`profile`)
**Users/roles:** Any authenticated user (`@login_required`).

## Wireframe

```text
+----------------------------------------------------------------+
| MASTHEAD / NAVBAR                                                |
+----------------------------------------------------------------+
| < Back                                                           |
|                                                                    |
|  [ Avatar image ]                                                 |
|                                                                    |
|  Update Profile                                                   |
|  +--------------------------------------------------------+       |
|  | Avatar:         [ Choose file ]                          |     |
|  | Bio:             [........................]              |     |
|  | Favorite team:   [........................]              |     |
|  | [ Update Profile ]                                        |     |
|  +--------------------------------------------------------+       |
|                                                                    |
|  Two-Factor Authentication                                        |
|  +--------------------------------------------------------+       |
|  | {% if two_factor_enabled %}                                |   |
|  |   Status: Enabled     Recovery codes remaining: N            | |
|  |   [ Regenerate recovery codes ] -> modal (password + code)    ||
|  |   [ Replace authenticator ]     -> modal (password + code)    ||
|  |   {% if not two_factor_required %}                            ||
|  |     [ Disable 2FA ] -> modal (password + code)                ||
|  |   {% endif %}                                                  ||
|  | {% else %}                                                     ||
|  |   [ Enable two-factor authentication ] -> /users/2fa/setup/    ||
|  | {% endif %}                                                    ||
|  +--------------------------------------------------------+       |
|                                                                    |
|  Account recovery                                                 |
|  +--------------------------------------------------------+       |
|  | Recovery address, confirmed or waiting                    |    |
|  | New address, password (+ code with 2FA) [ Save ]          |    |
|  +--------------------------------------------------------+       |
|                                                                    |
|  Danger Zone                                                      |
|  +--------------------------------------------------------+       |
|  | [ Delete Your Account ] -> modal (password, + code with 2FA) |  |
|  +--------------------------------------------------------+       |
+----------------------------------------------------------------+
| FOOTER                                                            |
+----------------------------------------------------------------+
```

## Forms

| Form | Fields | Action | Notes |
|---|---|---|---|
| Profile update | `avatar` (file), `bio`, `favorite_team` | `POST`, `enctype="multipart/form-data"`, self (`/users/profile/`) | `ProfileUpdateForm` (ModelForm on `CustomUser`) |
| Regenerate recovery codes | `password`, `code` | `POST /users/2fa/recovery-codes/regenerate/` | Bootstrap modal `#regenerateCodesModal`; only shown if 2FA already enabled |
| Replace authenticator | `password`, `code` | `POST /users/2fa/replace/` | Bootstrap modal `#replaceAuthenticatorModal`; starts a new enrollment for this session only. The old authenticator works until the new one is confirmed |
| Disable 2FA | `password`, `code` | `POST /users/2fa/disable/` | Bootstrap modal `#disable2faModal`; only shown if 2FA enabled **and** the account's role doesn't mandate it |
| Recovery address | `email`, `password`, with 2FA also `code` | `POST` to `recovery_address_change` | The new address works only after it was confirmed from the link sent to it |
| Delete account | `password`, with 2FA also `code` | `POST /users/profile/delete/` | Bootstrap modal `#deleteAccountModal`; auto-opens via inline script if a `delete_error` (wrong password or code) is in context. An account that has posts, and the last superuser, cannot be deleted |

## Interactions

- No HTMX on this page — all actions are full-page POST/redirect cycles.
- Modals are standard Bootstrap 5 JS components (bundle loaded globally in `base.html`).

## Validation / error states

- Profile form: Django `ModelForm` validation. The avatar goes through the same checks as every other image (`core/media.py`): size and dimension limits, allowed formats, re-encoding without metadata. The bio is limited to 2,000 characters.
- All confirmation actions show an inline error message or a message on the profile page and keep the user there if the password or the code is wrong. Failures count towards one budget per account.

## Related

- Back button falls back to `/dashboard/` if there's no same-origin referrer.
- See [2fa.md](2fa.md) for the full enrollment/verification flow this page links out to.
