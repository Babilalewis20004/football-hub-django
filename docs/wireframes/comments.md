# Comments

There is no standalone comments page or view — commenting is embedded entirely within [post-detail.md](post-detail.md) (`#ig-comments` section of `blog/post_detail.html`). This document exists to satisfy the requested documentation structure and to record what does and doesn't exist for this feature, since it's easy to assume more exists than does.

## What exists

| Capability | Exists? | Where |
|---|---|---|
| View comments on a post | Yes | `post_detail.html`, `#ig-comments`, ordered oldest-first, 50 per page (`?cpage=`) |
| Add a comment | Yes | Same page, `CommentForm`, authenticated users only, on published posts only; at most 10 in 10 minutes per account |
| Reply to a comment (threading) | **Schema only, no UI** | `Comment.parent` self-FK exists in the model (`blog/models/comment.py`) and is queryable via `replies`, but no template renders a reply control or nested comment display |
| Edit a comment | **No** | No edit view, form, or UI exists anywhere |
| Delete a comment | Yes | `blog/views/comments.py: delete_comment`, registered at `comment/<pk>/delete/` (`delete_comment` in `blog/urls.py`), POST only; it looks only among the caller's own comments, so somebody else's comment answers 404 like a missing one. A "Delete" button appears next to a comment in `post_detail.html` only when it's the logged-in user's own comment |
| Moderate/report comments | **No queue** | No flagging mechanism. A staff account with the comment permissions can edit the text of a comment or delete it in the admin (`blog/admin.py: CommentAdmin`); author, post and time are read-only there |
| Comment content sanitization | Relies on template auto-escaping | Unlike `Post.content`, `Comment.content` is not run through `nh3.clean()` — it's rendered without `\|safe`, so Django's default template auto-escaping is the only protection against injected HTML/script content |

## Wireframe (embedded section, repeated from post-detail.md for completeness)

```text
#ig-comments
+--------------------------------------------------------+
| [avatar] username   "comment text"           Xh ago      |
| [avatar] username   "comment text"           Xh ago      |
+--------------------------------------------------------+

{% if user.is_authenticated %}
  [ Add a comment...                    ] [ Post ]
  (submit disabled client-side until non-empty)
{% else %}
  "Login to leave a comment" -> /login/?next=/post/<slug>/
{% endif %}
```

## Form

`CommentForm` (`blog/forms.py`) — single `content` `Textarea` field. `method="POST"`, posts back to the same `post_detail` URL as the page it's embedded in. On success: `blog.services.comments.create_comment()` sets `user`/`post` server-side and saves, then redirects back to `post_detail` (POST-redirect-GET).
