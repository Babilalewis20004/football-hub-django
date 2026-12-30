"""Who may do what to a post (TM-04, TM-05, TM-06, TM-28).

One set of predicates shared by the views, blog.workflow and the Django
admin, so the rules cannot drift between write paths. Every predicate
checks *current* authority - the account is active and holds the
permission now - not only ownership, so a demoted author loses the ability
to edit, submit or withdraw drafts they still own.

Capabilities come from Django permissions, granted per role by
`manage.py setup_roles` (blog.roles):

    blog.add_post          contributor, author, editor, admin
    blog.change_post       editor, admin      (edit any post)
    blog.delete_post       editor, admin
    blog.can_approve_post  editor, admin
    blog.can_publish_post  editor, admin

Separation of duties: nobody approves their own post, or a revision they made
themselves, unless BLOG_ALLOW_SELF_APPROVAL is set; publishing needs an
approval of the exact current revision (blog.workflow). An editor's change to
a live post is visible at once and flagged until another editor approves it.

Somebody who may not see a post (can_view_post) is told that it does not
exist, whatever they try to do with it. Only on a post they can see does a
missing permission show as "forbidden".
"""
from django.conf import settings

# Statuses in which an author (without blog.change_post) may edit their own post.
AUTHOR_EDITABLE_STATUSES = ("draft", "needs_changes")


def is_signed_in(user):
    return bool(user is not None and user.is_authenticated and user.is_active)


def is_owner(user, post):
    return is_signed_in(user) and post.author_id == user.pk


def sees_every_post(user):
    """Editors: drafts and posts in review included."""
    return is_signed_in(user) and (user.has_perm("blog.change_post") or user.has_perm("blog.can_approve_post"))


def can_view_post(user, post):
    """PostQuerySet.visible_to() is the same rule as a query."""
    return post.is_published or is_owner(user, post) or sees_every_post(user)


def is_editor(user):
    return is_signed_in(user) and user.has_perm("blog.change_post")


def can_edit_post(user, post):
    """(allowed, reason). Editors edit any post; a published post's text is
    live, so editing it also needs the publish and approve permissions.
    Authors and contributors edit their own posts only while they are theirs
    to change, and only while they still hold blog.add_post."""
    if not is_signed_in(user):
        return False, "Sign in to edit posts."
    if user.has_perm("blog.change_post"):
        if post.is_published and not (
            user.has_perm("blog.can_publish_post") and user.has_perm("blog.can_approve_post")
        ):
            return False, "Only an editor who can publish may change a published post."
        return True, ""
    if post.author_id != user.pk:
        return False, "You cannot edit another user's post."
    if not user.has_perm("blog.add_post"):
        return False, "Your account can no longer edit posts."
    if post.is_published:
        return False, "You cannot edit a published post."
    if post.status not in AUTHOR_EDITABLE_STATUSES:
        if post.status == "in_review":
            return False, "This post is with the editors. Withdraw it from review to edit it."
        return False, "This post has been approved. Ask an editor to request changes if it needs editing."
    return True, ""


def can_submit(user, post):
    return is_owner(user, post) and user.has_perm("blog.add_post") and post.status in AUTHOR_EDITABLE_STATUSES


def can_withdraw(user, post):
    return is_owner(user, post) and user.has_perm("blog.add_post") and post.status == "in_review"


def self_approval_allowed():
    return bool(getattr(settings, "BLOG_ALLOW_SELF_APPROVAL", False))


def may_review(user, post):
    """Not one's own post, and not a text whose latest change is one's own."""
    return self_approval_allowed() or user.pk not in (post.author_id, post.last_edited_by_id)


def awaits_approval(post):
    """In review, or live with changes nobody else has approved yet."""
    return post.status == "in_review" or post.has_unreviewed_changes


def can_approve(user, post):
    return (
        is_signed_in(user)
        and user.has_perm("blog.can_approve_post")
        and awaits_approval(post)
        and may_review(user, post)
    )


def can_request_changes(user, post):
    return is_signed_in(user) and user.has_perm("blog.can_approve_post") and post.status in ("in_review", "approved")


def can_publish(user, post):
    return (
        is_signed_in(user)
        and user.has_perm("blog.can_publish_post")
        and post.status == "approved"
        and not post.is_published
        and post.approved_revision is not None
        and post.approved_revision == post.revision
    )


def can_unpublish(user, post):
    return is_signed_in(user) and user.has_perm("blog.can_publish_post") and post.is_published


def can_delete(user, post):
    return is_signed_in(user) and user.has_perm("blog.delete_post")
