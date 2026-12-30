# Authorization matrix

This matrix shows who may do what, on which objects. It covers the existing
roles only: `CustomUser.role` is one of reader, contributor, author, editor
or admin. On top of those, there are Django's `is_staff` and `is_superuser`
flags.

Permissions come from the role groups. `manage.py setup_roles` reconciles
those groups to `blog/roles.py`, and `setup_roles --check` reports drift.
One set of predicates (`blog/permissions.py`, `chat/permissions.py`)
enforces every rule for the site views, the editorial workflow, the admin
and WebSockets alike. Every rule needs an **active** account and checks
**current** permissions. An account that has been demoted or deactivated
loses access on its next request. Open sockets are revalidated within
30 s.

Legend:

* **Y**: allowed.
* **own**: only the user's own objects.
* **—**: denied. An object the user may not see answers 404, exactly like one
  that does not exist, whatever the request tries to do with it. Denied
  actions on objects the user can see return 403.

## Editorial (blog.Post)

| Action | Reader | Contributor | Author | Editor | Admin | Notes |
|---|---|---|---|---|---|---|
| View published post | Y | Y | Y | Y | Y | Anonymous visitors too |
| View unpublished post | — | own | own | Y | Y | 404 otherwise, on every path: page, edit form, transition, comment, like, image |
| Create post | — | Y | Y | Y | Y | Starts as a draft; flags can't be set on create (admin too) |
| Edit draft / needs-changes | — | own | own | Y | Y | `expected_revision` must match (409 on a stale edit) |
| Edit in-review / approved | — | — | — | Y | Y | Authors withdraw first |
| Edit published post | — | — | — | Y¹ | Y¹ | ¹ needs publish + approve. The change is live at once and flagged as unreviewed until another editor approves it |
| Submit for review | — | own | own | own | own | |
| Withdraw from review | — | own | own | own | own | only `in_review` |
| Approve | — | — | — | Y² | Y² | ² not one's own post, and not a revision one changed last, unless `BLOG_ALLOW_SELF_APPROVAL`; tied to the exact revision |
| Request changes | — | — | — | Y | Y | Feedback ≤ 2000 chars |
| Publish | — | — | — | Y | Y | Only `approved` with `approved_revision == revision` |
| Unpublish | — | — | — | Y | Y | Unreviewed changes return the post to review |
| Delete post | — | — | — | Y | Y | Needs the revision seen, like every transition. Author FK is PROTECT: accounts with posts can't self-delete |
| Change author | — | — | — | — | superuser | Read-only for everyone else in the admin |

A reviewed-field change (title, content, excerpt, category, image, SEO
fields or tags) bumps the revision. If the post is not published, the edit
also clears its approval. Every transition locks the row and re-checks
visibility, permission, state and revision, so concurrent
approve/publish/edit attempts cannot interleave. A request that does not say
which revision it is about is refused (409) as if it were stale.

## Comments, likes, bookmarks

| Action | Anonymous | Any signed-in user | Notes |
|---|---|---|---|
| Comment on a published post | — | Y | ≤ 2000 chars; 10 per 10 min |
| Comment on an unpublished post | — | — | 404; 403 for those who can see the post |
| Delete a comment | — | own | 404 for others' comments |
| Like / bookmark | — | Y (published, or own visible) | 404 for unviewable posts |

## Support chat and assistant

| Action | Visitor (owner) | Support agent³ | Supervisor⁴ | Notes |
|---|---|---|---|---|
| Open / read own chat | Y | — | — | |
| Read or reply to a chat | own | assigned | Y | `CHAT_SUPPORT_SCOPE=assigned` (default); `all` lets any agent see every chat. A supervisor reading somebody else's chat is recorded (`chat.supervisor_view`) |
| See the first 80 characters of an unclaimed chat's latest message | — | Y | Y | To decide whether to claim it |
| Claim an unclaimed chat | — | Y⁵ | Y⁵ | A POST request of its own; opening a page or a socket claims nothing. The first claim wins |
| Mark messages as read | — | assigned | assigned | A POST request; looking in as a supervisor does not count |
| Close a chat | own | assigned | Y | |
| Support inbox | — | own + unclaimed | all | Events are filtered by the same rule |
| Assistant conversations | own | — | — | UUIDs, owner-only, 404 otherwise |
| Assistant handoff | own (confirmed by the reader) | — | — | The model can only offer; ≤ `ASSISTANT_HANDOFFS_PER_DAY` |

³ An active user with role editor or admin.
⁴ Role admin, or a superuser.
⁵ Not one's own request for help.

## Django admin

| Area | Staff (non-superuser) | Superuser | Notes |
|---|---|---|---|
| Users: view/change ordinary accounts | per model perms | Y | |
| Change `is_staff`, `is_superuser`, direct permissions | — | Y | Read-only fields for non-superusers |
| Change role, `is_active` | per perms | Y | Needs MFA verified in the last `ADMIN_FRESH_MFA_MINUTES` |
| Change or delete another privileged account | — | Y | Not oneself; never the last active superuser |
| Add a user / set a password / delete an ordinary account | per perms (fresh MFA) | Y (fresh MFA) | Bulk delete action removed |
| Groups | — | Y (fresh MFA) | The five role groups are read-only (manifest-managed) |
| Posts | via predicates above | via predicates | Workflow fields are read-only; transitions use the workflow. Staff with view permission only see published posts and their own |
| Account security events, sign-in attempts | — | view only | Insert-only in the database too, for the application's role |
| Chat sessions/messages, feedback, subscribers | — | view (+ delete) | No add/change. Each deletion is recorded (`admin.record_delete`) |
| Outbox events | — | view only | |
| MFA devices | — | view only | |

Privilege changes are recorded both as `AccountSecurityEvent` rows and as
`security` log events (`admin.user_change`, `admin.group_change`). Each of
the following makes the affected user's open WebSockets re-check access
within the revalidation interval, and close if access is gone:

* a change of password, active flag, role, or staff/superuser flag;
* a change of group membership or direct permissions;
* a change to a group's permissions.

HTTP requests always use current permissions. Staff and superuser accounts
are limited to one session (`users.signals.holds_single_session`); a new
sign-in replaces it once it has passed the second factor.
