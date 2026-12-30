# Content Security Policy

**Status:** enforced whenever `DEBUG` is off, which is every container start, the local demo included. Only `manage.py` with `DEBUG=True`, whose error pages use inline scripts, or `CSP_ENFORCE=False` in the local profile sends the same policy as `Content-Security-Policy-Report-Only`. The hardened start refuses to run with it off.
**Last browser check:** 2026-12-30, headless Microsoft Edge 159, policy enforced, both the hardened start over HTTPS and the local demo over HTTP. No unexpected violation on the pages listed below.

## 1. Policy

Defined in `config/settings.py` (`_CSP_POLICY`), sent by `django-csp`.

| Directive | Value | Why |
|---|---|---|
| `default-src` | `'self'` | |
| `script-src` | `'self' 'nonce-…'` | The site's own files, and what carries the request's nonce: the inline scripts and the two CDN scripts in `base.html` (Bootstrap and htmx). No host is allowed as such, because anybody can publish a package on a public CDN. No `'unsafe-inline'` and no `'unsafe-eval'` |
| `style-src` | `'self' 'unsafe-inline'` and the full addresses of `bootstrap.min.css` and `bootstrap-icons.css` on `cdn.jsdelivr.net` | The editor and some templates set `style` attributes, which a nonce cannot cover |
| `font-src` | `'self'` and the font folder of that Bootstrap Icons version | Bootstrap Icons |
| `img-src` | `'self' data:` | `data:` is the QR code on the 2FA setup page and Bootstrap's inline SVG icons |
| `connect-src` | `'self'` | `fetch()` and the chat WebSocket on the same host |
| `frame-src`, `frame-ancestors`, `object-src` | `'none'` | |
| `base-uri`, `form-action` | `'self'` | |
| `report-uri` | `/csp-report/` | Written to `csp_violations.log` in the web container's log folder, shortened and without the query string. At most 16 KiB per report (413 above); anything that is not a report is ignored (204) |

The four files from the CDN carry an `integrity` hash, so the browser refuses a file that differs from the one reviewed. To update one, change the version, the hash and, for a stylesheet or font, the address in the policy together.

## 2. What the browser check covered

Home, search, article, register, login, second factor (authenticator and recovery code), 2FA enrollment, recovery-link pages, password reset, profile, dashboard, post form with editor and image upload, support inbox and room, assistant and support chat over WebSocket, admin index, lists and post form.

It found and fixed three things that report-only mode and the test suite had not shown:

- **The editor's import map had no nonce**, so an enforced policy blocked the editor. `request.csp_nonce` is lazy and counts as false until something reads it; the code tested it before reading it.
- **The editor did not start at all**, with or without the policy: `Table` was enabled without its row, cell and header parts.
- **Search and tag pages put literal quotes inside the description attribute**, so a search term could add attributes to that `<meta>` tag.

Injected inline scripts, inline handlers and scripts from another host were blocked by the browser.

## 3. Reading the reports

Reports whose source is a browser extension can be ignored. A `script-src` report from one of our own pages is either a missed nonce or injected content: find out which.

Only Edge has been checked. Check Firefox and Safari by hand before relying on the site there.

## 4. Known limits

- `style-src 'unsafe-inline'` remains. It allows injected styles, not scripts.
- Bootstrap, its icons and htmx are still loaded from two public CDNs. A changed file is refused, but the CDNs see that a visitor loaded a page, and without them the pages lose their styling.

[`CSP_BROWSER_TESTING.md`](CSP_BROWSER_TESTING.md) is the log of the first check, on 2026-08-10. Its CKEditor and `flagcdn.com` items no longer apply: both have been removed.
