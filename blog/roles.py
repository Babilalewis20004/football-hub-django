"""Role -> permission manifest (TM-29, consolidated brief A).

The single statement of what each application role may do. Permissions are
named by exact (app_label, codename): a bare codename such as "add_post"
would also match a same-named permission of any other app's "post" model.

`manage.py setup_roles` reconciles the role Groups to this manifest (adding
missing and removing extra permissions) and reports drift; `--check` only
reports and exits non-zero when anything differs. The Group admin shows role
groups read-only, so this file - reviewed in version control - is the only
place role permissions change.
"""
POST_ADMIN = frozenset({
    ("blog", "add_post"), ("blog", "change_post"), ("blog", "delete_post"), ("blog", "view_post"),
    ("blog", "can_publish_post"), ("blog", "can_feature_post"), ("blog", "can_approve_post"),
})

ROLE_PERMISSIONS = {
    "Admin": POST_ADMIN,
    "Editor": POST_ADMIN,
    # No change_post: it is a global "edit any post" permission. Authors and
    # contributors edit their own drafts through blog.permissions.can_edit_post.
    "Author": frozenset({("blog", "add_post"), ("blog", "view_post")}),
    "Contributor": frozenset({("blog", "add_post"), ("blog", "view_post")}),
    "Reader": frozenset({("blog", "view_post")}),
}

ROLE_GROUP_NAMES = frozenset(ROLE_PERMISSIONS)

# Advisory-lock key for setup_roles (arbitrary, stable): two deploys running
# the command at once serialize instead of interleaving set() calls.
ADVISORY_LOCK_KEY = 0x46480001
