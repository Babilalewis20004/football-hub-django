"""Editorial workflow transitions (TM-04, TM-05, TM-06; brief B).

Every state change of a post goes through one function here, which

  1. finds the post as the actor may see it: one they may not see answers
     exactly like one that does not exist (Http404), whatever they tried;
  2. locks the row (SELECT ... FOR UPDATE), so two editors acting at once
     serialize and the second sees the first one's result, and looks again;
  3. re-checks authority on the locked row with blog.permissions;
  4. checks the revision the actor saw (`expected_revision`, a hidden field
     on every form) against the current one, and refuses with Conflict (HTTP
     409) if the post changed in between or the request does not say - an
     approval is given to the text the editor read, never to a newer one;
  5. writes the new state, a notification and a security event in the same
     transaction, and queues side effects (the Telegram announcement)
     through the transactional outbox, so nothing external happens for a
     transition that rolls back and a provider outage never blocks it.

States:  draft -> in_review -> approved -> published
                    |  ^          |            |
           withdraw v  | submit   | request    | unpublish -> approved
                  draft/needs_changes <- changes

An approval names the revision it was given to (approved_revision). Any
change to a reviewed field bumps the revision (Post.save): an approved,
unpublished post goes back to review, a live one is flagged as carrying
unreviewed changes. Either way somebody other than the person who made the
change has to approve it (permissions.may_review).
"""
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from core import outbox
from core.security_events import DENIED, SUCCESS, emit
from core.text import storable

from . import permissions
from .models import Notification, Post
from .models.post import REVISION_FIELDS

NOTIFICATION_MAX = Notification._meta.get_field("message").max_length
FEEDBACK_MAX_CHARS = 2000
TELEGRAM_ANNOUNCE = "blog.telegram_announce"

# One text for a hidden and for a missing post (FR-04).
NOT_FOUND = "No post matches the given query."
STALE = "This post changed since you opened it. Reload the page and review the current version."


class TransitionError(Exception):
    status = 403

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class Forbidden(TransitionError):
    status = 403


class Conflict(TransitionError):
    status = 409


def find(user, **lookup):
    """The post (by slug= or pk=), or Http404 if there is none or `user` may
    not see it."""
    post = Post.objects.select_related("author", "category").filter(**lookup).first()
    if post is None or not permissions.can_view_post(user, post):
        raise Http404(NOT_FOUND)
    return post


def lock(user, **lookup):
    """Like find(), with the row locked for the rest of the transaction. The
    unlocked look comes first, so a request for a post one may not see does
    not wait for (or hold up) those who may."""
    post = Post.objects.select_for_update().filter(pk=find(user, **lookup).pk).first()
    if post is None or not permissions.can_view_post(user, post):
        raise Http404(NOT_FOUND)
    return post


def _parse_revision(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None  # never matches: treated as stale


def check_revision(post, expected):
    if _parse_revision(expected) != post.revision:
        raise Conflict(STALE)


def _notify(user, message):
    if user is None:
        return
    if len(message) > NOTIFICATION_MAX:
        message = message[: NOTIFICATION_MAX - 1] + "…"
    Notification.objects.create(user=user, message=message)


def _short_title(post, limit=80):
    return post.title if len(post.title) <= limit else post.title[: limit - 1] + "…"


def _deny(event, user, post, request, reason, exc=Forbidden):
    emit("post.transition_denied", DENIED, actor=user, request=request,
         post_id=post.pk, action=event, status=post.status)
    raise exc(reason)


def _set_status(post, status, now):
    post.status = status
    post.status_changed_at = now


def _clear_approval(post):
    post.is_approved = False
    post.approved_revision = None
    post.approved_by = None
    post.approved_at = None


def _give_approval(user, post, now):
    post.is_approved = True
    post.approved_revision = post.revision
    post.approved_by = user
    post.approved_at = now


_TRANSITION_FIELDS = [
    "status", "status_changed_at", "is_approved", "is_published", "approved_revision",
    "approved_by", "approved_at", "published_at", "editor_feedback", "updated_at",
]


def _save_transition(post):
    # update_fields: a transition never touches reviewed fields, so it never
    # bumps the revision, and it cannot overwrite a concurrent edit's text.
    post.save(update_fields=_TRANSITION_FIELDS)


@transaction.atomic
def submit(user, slug, expected_revision, request=None):
    post = lock(user, slug=slug)
    if not permissions.can_submit(user, post):
        if not permissions.is_owner(user, post):
            _deny("submit", user, post, request, "You cannot submit another user's post for review.")
        _deny("submit", user, post, request, "This post cannot be submitted for review right now.")
    check_revision(post, expected_revision)
    _set_status(post, "in_review", timezone.now())
    _clear_approval(post)
    _save_transition(post)
    _notify(post.author, f"Your post '{_short_title(post)}' was submitted for review.")
    emit("post.submit", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision)
    return post


@transaction.atomic
def withdraw(user, slug, expected_revision, request=None):
    post = lock(user, slug=slug)
    if not permissions.can_withdraw(user, post):
        if not permissions.is_owner(user, post):
            _deny("withdraw", user, post, request, "You cannot withdraw another user's post from review.")
        _deny("withdraw", user, post, request, "This post is not in review.")
    check_revision(post, expected_revision)
    _set_status(post, "draft", timezone.now())
    _clear_approval(post)
    _save_transition(post)
    emit("post.withdraw", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision)
    return post


@transaction.atomic
def approve(user, slug, expected_revision, request=None):
    """Approve a post in review, or the changes made to a live one."""
    post = lock(user, slug=slug)
    if not permissions.can_approve(user, post):
        if not user.has_perm("blog.can_approve_post"):
            _deny("approve", user, post, request, "You do not have permission to approve posts.")
        if not permissions.awaits_approval(post):
            _deny("approve", user, post, request,
                  "Only a post in review, or changes to a published post, can be approved.", exc=Conflict)
        if post.author_id == user.pk:
            _deny("approve", user, post, request, "You cannot approve your own post. Another editor must review it.")
        _deny("approve", user, post, request,
              "You made the latest change to this post. Another editor must review it.")
    check_revision(post, expected_revision)
    now = timezone.now()
    if not post.is_published:
        _set_status(post, "approved", now)
    _give_approval(user, post, now)
    _save_transition(post)
    _notify(post.author, f"The latest changes to your published post '{_short_title(post)}' were approved."
            if post.is_published else f"Your post '{_short_title(post)}' was approved and is pending publication.")
    emit("post.approve", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision,
         live=post.is_published)
    return post


@transaction.atomic
def request_changes(user, slug, feedback="", expected_revision=None, request=None):
    post = lock(user, slug=slug)
    if not permissions.can_request_changes(user, post):
        if not user.has_perm("blog.can_approve_post"):
            _deny("request_changes", user, post, request, "You do not have permission to review posts.")
        _deny("request_changes", user, post, request,
              "Changes can only be requested on a post in review or approved.", exc=Conflict)
    check_revision(post, expected_revision)
    feedback = storable(feedback or "").strip()[:FEEDBACK_MAX_CHARS]
    _set_status(post, "needs_changes", timezone.now())
    _clear_approval(post)
    post.editor_feedback = feedback
    _save_transition(post)
    _notify(
        post.author,
        f"Changes requested on '{_short_title(post)}': {feedback}" if feedback
        else f"Changes requested on '{_short_title(post)}'.",
    )
    emit("post.request_changes", SUCCESS, actor=user, request=request, post_id=post.pk,
         revision=post.revision, feedback_chars=len(feedback))
    return post


@transaction.atomic
def publish(user, slug, expected_revision, request=None):
    post = lock(user, slug=slug)
    if not permissions.can_publish(user, post):
        if not user.has_perm("blog.can_publish_post"):
            _deny("publish", user, post, request, "You do not have permission to publish posts.")
        if post.is_published:
            _deny("publish", user, post, request, "This post is already published.", exc=Conflict)
        _deny("publish", user, post, request,
              "Only an approved post can be published, and only the revision that was approved.", exc=Conflict)
    check_revision(post, expected_revision)
    now = timezone.now()
    _set_status(post, "published", now)
    post.is_published = True
    post.is_approved = True
    post.published_at = now
    _save_transition(post)
    _notify(post.author, f"Your post '{_short_title(post)}' is now published!")
    emit("post.publish", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision)
    if post.telegram_announced_at is None:
        # One announcement per post, ever: the key makes a re-publish (after
        # unpublish) or a double submit reuse the existing event, which goes
        # out only if it was skipped before.
        outbox.record(TELEGRAM_ANNOUNCE, f"telegram:post:{post.pk}", {"post_id": post.pk})
    return post


@transaction.atomic
def unpublish(user, slug, expected_revision, request=None):
    post = lock(user, slug=slug)
    if not permissions.can_unpublish(user, post):
        if not user.has_perm("blog.can_publish_post"):
            _deny("unpublish", user, post, request, "You do not have permission to unpublish posts.")
        _deny("unpublish", user, post, request, "This post is not published.", exc=Conflict)
    check_revision(post, expected_revision)
    unreviewed = post.has_unreviewed_changes
    post.is_published = False
    _set_status(post, "in_review" if unreviewed else "approved", timezone.now())
    if unreviewed:
        _clear_approval(post)
    _save_transition(post)
    _notify(post.author, f"Your post '{_short_title(post)}' was unpublished by an editor.")
    emit("post.unpublish", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision)
    return post


@transaction.atomic
def delete(user, slug, expected_revision, request=None):
    post = lock(user, slug=slug)
    if not permissions.can_delete(user, post):
        _deny("delete", user, post, request, "You do not have permission to delete posts.")
    check_revision(post, expected_revision)
    post_id, revision, live = post.pk, post.revision, post.is_published
    post.delete()
    emit("post.delete", SUCCESS, actor=user, request=request, post_id=post_id, revision=revision, live=live)


def save_edit(user, post, form, request=None):
    """Save a validated PostForm bound to a post locked with lock() in the
    caller's transaction. Authority was checked on the locked row by the
    caller (permissions.can_edit_post); the form's expected_revision is
    checked here."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("save_edit must run inside the transaction that locked the post")
    check_revision(post, form.cleaned_data.get("expected_revision"))
    before_revision = post.revision
    old_tags = set(post.tags.names())
    updated = form.save(commit=False)
    updated.edited_by(user).save()
    form.save_m2m()
    return after_edit(user, updated, before_revision, old_tags, request=request)


def after_edit(user, post, before_revision, old_tags, request=None):
    """Shared tail of an edit (site form and admin): tags are a many-to-many
    that Post.save cannot see, so a tag change bumps the revision here."""
    if post.revision == before_revision and set(post.tags.names()) != old_tags:
        post.edited_by(user).mark_revised(before_revision)
        post.save(update_fields=REVISION_FIELDS)
    revised = post.revision != before_revision
    if revised and post.is_published and permissions.self_approval_allowed():
        _give_approval(user, post, timezone.now())
        post.save(update_fields=["is_approved", "approved_revision", "approved_by", "approved_at", "updated_at"])
    emit("post.update", SUCCESS, actor=user, request=request, post_id=post.pk,
         revision=post.revision, revised=revised, live=post.is_published)
    return post


@outbox.handler(TELEGRAM_ANNOUNCE, repeatable=False)
def _deliver_telegram_announcement(payload):
    """Runs in the worker, on the post as it is now: only a published one is
    announced. The link is built from the configured address of the site
    (N-12), never from a request."""
    from users.recovery_address import absolute_url

    from .services import telegram

    if not telegram.is_configured():
        raise outbox.Skip("telegram not configured")
    post = Post.objects.published().filter(pk=payload.get("post_id")).first()
    if post is None:
        raise outbox.Skip("post no longer published")
    if post.telegram_announced_at is not None:
        raise outbox.Skip("already announced")
    link = absolute_url(post.get_absolute_url())
    if link is None:
        raise outbox.NotDelivered("ACCOUNT_EMAIL_ORIGIN is not set")
    try:
        telegram.announce(post, link)
    except telegram.NotSent as exc:
        raise outbox.NotDelivered(f"not sent: {exc}") from exc
    Post.objects.filter(pk=post.pk, telegram_announced_at__isnull=True).update(telegram_announced_at=timezone.now())
