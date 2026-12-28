# Content Security Policy

**Status:** sent as `Content-Security-Policy-Report-Only` by default. `CSP_ENFORCE=True` sends the same policy enforced.
**Last browser check:** 2026-12-28, headless Microsoft Edge 159, policy enforced, production Compose files with TLS. No unexpected violation on the pages listed below.

## 1. Policy

Defined in `config/settings.py` (`_CSP_POLICY`), sent by `django-csp`.

| Directive | Value | Why |
|---|---|---|
| `default-src` | `'self'` | |
| `script-src` | `'self' 'nonce-…' https://cdn.jsdelivr.net https://unpkg.com` | Bootstrap and htmx come from the CDNs. Inline scripts carry the request's nonce. No `'unsafe-inline'` and no `'unsafe-eval'` |
| `style-src` | `'self' 'unsafe-inline' https://cdn.jsdelivr.net` | The editor and some templates set `style` attributes, which a nonce cannot cover |
| `font-src` | `'self' https://cdn.jsdelivr.net` | Bootstrap Icons |
| `img-src` | `'self' data:` | `data:` is the QR code on the 2FA setup page and Bootstrap's inline SVG icons |
| `connect-src` | `'self'` | `fetch()` and the chat WebSocket on the same host |
| `frame-src`, `frame-ancestors`, `object-src` | `'none'` | |
| `base-uri`, `form-action` | `'self'` | |
| `report-uri` | `/csp-report/` | Written to `logs/csp_violations.log` |

## 2. What the browser check covered

Home, search, article, register, login, second factor (authenticator and recovery code), 2FA enrollment, recovery-link pages, password reset, profile, dashboard, post form with editor and image upload, support inbox and room, assistant and support chat over WebSocket, admin index, lists and post form.

It found and fixed three things that report-only mode and the test suite had not shown:

- **The editor's import map had no nonce**, so an enforced policy blocked the editor. `request.csp_nonce` is lazy and counts as false until something reads it; the code tested it before reading it.
- **The editor did not start at all**, with or without the policy: `Table` was enabled without its row, cell and header parts.
- **Search and tag pages put literal quotes inside the description attribute**, so a search term could add attributes to that `<meta>` tag.

Injected inline scripts, inline handlers and scripts from another host were blocked by the browser.

## 3. Before enforcing in production

1. Set nothing yet: run report-only with real traffic for one to two weeks.
2. Read `logs/csp_violations.log`. Reports whose source is a browser extension can be ignored. A `script-src` report from one of our own pages is either a missed nonce or injected content: find out which.
3. Check by hand in Firefox and Safari as well; only Edge has been checked.
4. Set `CSP_ENFORCE=True` and repeat the check in section 2.

## 4. Known limits

- `style-src 'unsafe-inline'` remains. It allows injected styles, not scripts.
- Two public CDNs are trusted for scripts, and `cdn.jsdelivr.net` serves any npm package. Hosting Bootstrap and htmx on this site and removing both hosts would close that.

[`CSP_BROWSER_TESTING.md`](CSP_BROWSER_TESTING.md) is the log of the first check, on 2026-08-10. Its CKEditor and `flagcdn.com` items no longer apply: both have been removed.
