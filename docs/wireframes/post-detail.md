# Post Detail

**Template:** `templates/blog/post_detail.html` + `templates/partials/post_engagement.html` (included as `#ig-engagement`)
**Route:** `/post/<slug>/` (`blog.views.posts.post_detail`, name=`post_detail`)
**Users/roles:** Public for published posts; the author or anyone with `blog.change_post` may view an unpublished post via this same URL (`blog.permissions.can_view_post`); anyone else gets the same 404 as for a post that does not exist.

## Wireframe

```text
+----------------------------------------------------------------+
| MASTHEAD / NAVBAR                                                |
+----------------------------------------------------------------+
| < Back (falls back to home)                                      |
|                                                                    |
|  "Instagram-style" post card (ig-post-card)                        |
|  +--------------------------------------------------------+       |
|  | [author avatar]  author name   posted Xh ago  [status?]  |     |
|  |                                  (edited Yh ago, if updated)|   |
|  |------------------------------------------------------------|   |
|  |  Title                                                       | |
|  |                                                                | |
|  |  [ Featured image, full width ]                                |
|  |                                                                | |
|  |  #ig-engagement (partials/post_engagement.html)                |
|  |  [♥ Like]  [💬 Comment]  [↗ Share]  [🔖 Bookmark]               |
|  |  N likes · M views                                              |
|  |------------------------------------------------------------|   |
|  |  Excerpt (caption style)                                       ||
|  |                                                                | |
|  |  Full body content (sanitised on save and on output)            |
|  +--------------------------------------------------------+       |
|                                                                    |
|  #ig-comments                                                      |
|  +--------------------------------------------------------+       |
|  | [avatar] username   "comment text"   Xh ago               |    |
|  | [avatar] username   "comment text"   Xh ago               |    |
|  | ...                                                        |    |
|  +--------------------------------------------------------+       |
|                                                                    |
|  {% if user.is_authenticated %}                                    |
|    [ Add a comment... ] [ Post ] (#igPostCommentBtn, disabled       |
|                                    until non-empty)                 |
|  {% else %}                                                        |
|    "Login to leave a comment" -> /login/?next=...                   |
|  {% endif %}                                                       |
|                                                                    |
|  Related posts (from blog.services.posts.get_related_posts —        |
|  by shared tags or category, up to 4) — layout not independently    |
|  verified line-by-line during this audit                            |
+----------------------------------------------------------------+
| FOOTER                                                            |
+----------------------------------------------------------------+
```

## Engagement partial detail (`partials/post_engagement.html`, `#ig-engagement`)

| Element | Behavior |
|---|---|
| Like button | Authenticated only. `hx-post="{% url 'like_post' post.slug %}" hx-target="#ig-engagement" hx-swap="outerHTML"`. Toggles filled/outline heart based on `user in post.likes.all`. Anonymous users see a login link instead. |
| Comment icon | In-page anchor jump to `#ig-comments`, not a network request. |
| Share button | `#igShareBtn`, JS-driven (not HTMX) — uses `navigator.share()` if available, falls back to clipboard copy. Delegated listener specifically because HTMX replaces the whole `#ig-engagement` block on like/bookmark. |
| Bookmark button | Authenticated only. `hx-post="{% url 'bookmark_post' slug=post.slug %}" hx-target="#ig-engagement" hx-swap="outerHTML"`. Toggles filled/outline bookmark icon. Anonymous → login link. |
| Footer counts | `post.likes.count` + `post.views` shown as plain text |

## Comment form

**Form:** `CommentForm` (single `content` field), `method="POST"`, CSRF-protected, posts back to the same `post_detail` URL. Submit is disabled client-side until the textarea has content (inline JS), but the server does not separately validate a minimum length.

**On submit:** anonymous users are redirected to login rather than seeing a form-level error (the form is simply not rendered for them). On success, redirects back to `post_detail` (POST-redirect-GET pattern), so the page reloads with the new comment visible.

One's own comments have a "Delete" button (POST to `delete_comment`). Comments are shown 50 per page.

## View counting

`Post.views` is increased atomically (`F("views") + 1`), at most once per reader (account or source address) and post in a time window, and only for published posts. Previews and `HEAD` requests do not count.

## SEO

This template overrides `base.html`'s SEO blocks with post-specific Open Graph/Twitter Card meta tags, a canonical URL, and a dynamic OG image sourced from `post.featured_image` when present.
