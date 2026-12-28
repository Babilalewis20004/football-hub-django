"""Editorial workflow transitions (TM-04, TM-05, TM-06; brief B).

Every state change of a post goes through one function here, which

  1. locks the post row (SELECT ... FOR UPDATE), so two editors acting at
     once serialize and the second sees the first one's result;
  2. re-checks authority on the locked row with blog.permissions;
  3. checks the revision the actor saw (`expected_revision`, a hidden field
     on every action form) against the current one, and refuses with
     Conflict (HTTP 409) if the post changed in between - an approval is
     given to the text the editor read, never to a newer one;
  4. writes the new state, a notification and a security event in the same
     transaction, and queues side effects (the Telegram announcement)
     through the transactional outbox, so nothing external happens for a
     transition that rolls back and a provider outage never blocks it.

States:  draft -> in_review -> approved -> published
                    |  ^          |            |
           withdraw v  | submit   | request    | unpublish -> approved
                  draft/needs_changes <- changes

An approval names the revision it was given to (approved_revision). Any
change to a reviewed field bumps the revision (Post.save) and an approved,
unpublished post goes back to review.
"""
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from core import outbox
from core.security_events import DENIED, SUCCESS, emit

from . import permissions
from .models import Notification, Post

NOTIFICATION_MAX = Notification._meta.get_field("message").max_length
FEEDBACK_MAX_CHARS = 2000
TELEGRAM_ANNOUNCE = "blog.telegram_announce"


class TransitionError(Exception):
    status = 403

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class Forbidden(TransitionError):
    status = 403


class Conflict(TransitionError):
    status = 409


def lock(slug=None, pk=None):
    """The post row, locked for the rest of the transaction; Http404 if absent."""
    qs = Post.objects.select_for_update()
    try:
        return qs.get(pk=pk) if pk is not None else qs.get(slug=slug)
    except Post.DoesNotExist:
        raise Http404("No post matches the given query.")


def _parse_revision(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1  # never matches: treated as stale


def _check_revision(post, expected, required):
    expected = _parse_revision(expected)
    if expected is None and not required:
        return
    if expected != post.revision:
        raise Conflict("This post changed since you opened it. Reload the page and review the current version.")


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


_TRANSITION_FIELDS = [
    "status", "status_changed_at", "is_approved", "is_published", "approved_revision",
    "approved_by", "approved_at", "published_at", "editor_feedback", "updated_at",
]


def _save_transition(post):
    # update_fields: a transition never touches reviewed fields, so it never
    # bumps the revision, and it cannot overwrite a concurrent edit's text.
    post.save(update_fields=_TRANSITION_FIELDS)


@transaction.atomic
def submit(user, slug, expected_revision=None, request=None):
    post = lock(slug=slug)
    if not permissions.can_submit(user, post):
        if not permissions.is_owner(user, post):
            _deny("submit", user, post, request, "You cannot submit another user's post for review.")
        _deny("submit", user, post, request, "This post cannot be submitted for review right now.")
    _check_revision(post, expected_revision, required=False)
    _set_status(post, "in_review", timezone.now())
    post.is_approved = False
    post.approved_revision = None
    post.approved_by = None
    post.approved_at = None
    _save_transition(post)
    _notify(post.author, f"Your post '{_short_title(post)}' was submitted for review.")
    emit("post.submit", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision)
    return post


@transaction.atomic
def withdraw(user, slug, expected_revision=None, request=None):
    post = lock(slug=slug)
    if not permissions.can_withdraw(user, post):
        if not permissions.is_owner(user, post):
            _deny("withdraw", user, post, request, "You cannot withdraw another user's post from review.")
        _deny("withdraw", user, post, request, "This post is not in review.")
    _check_revision(post, expected_revision, required=False)
    _set_status(post, "draft", timezone.now())
    post.is_approved = False
    post.approved_revision = None
    post.approved_by = None
    post.approved_at = None
    _save_transition(post)
    emit("post.withdraw", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision)
    return post


@transaction.atomic
def approve(user, slug, expected_revision, request=None):
    post = lock(slug=slug)
    if not permissions.can_approve(user, post):
        if post.author_id == getattr(user, "pk", None) and not permissions.self_approval_allowed():
            _deny("approve", user, post, request, "You cannot approve your own post. Another editor must review it.")
        if post.status != "in_review":
            _deny("approve", user, post, request, "Only a post in review can be approved.", exc=Conflict)
        _deny("approve", user, post, request, "You do not have permission to approve posts.")
    _check_revision(post, expected_revision, required=True)
    now = timezone.now()
    _set_status(post, "approved", now)
    post.is_approved = True
    post.approved_revision = post.revision
    post.approved_by = user
    post.approved_at = now
    _save_transition(post)
    _notify(post.author, f"Your post '{_short_title(post)}' was approved and is pending publication.")
    emit("post.approve", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision)
    return post


@transaction.atomic
def request_changes(user, slug, feedback="", expected_revision=None, request=None):
    post = lock(slug=slug)
    if not permissions.can_request_changes(user, post):
        if post.status not in ("in_review", "approved"):
            _deny("request_changes", user, post, request, "Changes can only be requested on a post in review or approved.", exc=Conflict)
        _deny("request_changes", user, post, request, "You do not have permission to review posts.")
    _check_revision(post, expected_revision, required=False)
    feedback = (feedback or "").strip()[:FEEDBACK_MAX_CHARS]
    _set_status(post, "needs_changes", timezone.now())
    post.is_approved = False
    post.approved_revision = None
    post.approved_by = None
    post.approved_at = None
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
def publish(user, slug, expected_revision, absolute_url="", request=None):
    post = lock(slug=slug)
    if not permissions.can_publish(user, post):
        if not (permissions._active(user) and user.has_perm("blog.can_publish_post")):
            _deny("publish", user, post, request, "You do not have permission to publish posts.")
        if post.is_published:
            _deny("publish", user, post, request, "This post is already published.", exc=Conflict)
        _deny("publish", user, post, request,
              "Only an approved post can be published, and only the revision that was approved.", exc=Conflict)
    _check_revision(post, expected_revision, required=True)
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
        # unpublish) or a double submit reuse the existing event.
        outbox.record(TELEGRAM_ANNOUNCE, f"telegram:post:{post.pk}", {"post_id": post.pk, "url": absolute_url[:500]})
    return post


@transaction.atomic
def unpublish(user, slug, expected_revision=None, request=None):
    post = lock(slug=slug)
    if not permissions.can_unpublish(user, post):
        if not post.is_published:
            _deny("unpublish", user, post, request, "This post is not published.", exc=Conflict)
        _deny("unpublish", user, post, request, "You do not have permission to unpublish posts.")
    _check_revision(post, expected_revision, required=False)
    _set_status(post, "approved", timezone.now())
    post.is_published = False
    if post.approved_revision != post.revision:
        # The live text carried unreviewed changes: it goes back to review.
        post.status = "in_review"
        post.is_approved = False
        post.approved_revision = None
        post.approved_by = None
        post.approved_at = None
    _save_transition(post)
    _notify(post.author, f"Your post '{_short_title(post)}' was unpublished by an editor.")
    emit("post.unpublish", SUCCESS, actor=user, request=request, post_id=post.pk, revision=post.revision)
    return post


def save_edit(user, post, form, request=None):
    """Save a validated PostForm bound to a post locked with lock() in the
    caller's transaction. Authority was checked on the locked row by the
    caller (permissions.can_edit_post); the form's expected_revision is
    checked here."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("save_edit must run inside the transaction that locked the post")
    _check_revision(post, form.cleaned_data.get("expected_revision"), required=False)
    before_revision = post.revision
    old_tags = set(post.tags.names())
    updated = form.save(commit=False)
    updated.save()
    form.save_m2m()
    return after_edit(user, updated, before_revision, old_tags, request=request)


def after_edit(user, post, before_revision, old_tags, request=None):
    """Shared tail of an edit (site form and admin): tags are a many-to-many
    that Post.save cannot see, so a tag change bumps the revision here; and
    an editor's edit of a live post is the review of the new revision."""
    if post.revision == before_revision and set(post.tags.names()) != old_tags:
        post.mark_revised(before_revision)
        post.save(update_fields=["revision", "status", "status_changed_at", "is_approved",
                                 "approved_revision", "approved_by", "approved_at", "updated_at"])
    revised = post.revision != before_revision
    if revised and post.is_published:
        # can_edit_post only lets an editor who can approve and publish
        # change a live post; their edit is the review of the new revision,
        # unless it is their own post and self-approval is off - then the
        # post shows as carrying unreviewed changes until another editor
        # approves it (unpublish -> review).
        if post.author_id != user.pk or permissions.self_approval_allowed():
            post.approved_revision = post.revision
            post.approved_by = user
            post.approved_at = timezone.now()
            post.save(update_fields=["approved_revision", "approved_by", "approved_at", "updated_at"])
    emit("post.update", SUCCESS, actor=user, request=request, post_id=post.pk,
         revision=post.revision, revised=revised)
    return post


@outbox.handler(TELEGRAM_ANNOUNCE)
def _deliver_telegram_announcement(payload):
    from .services.telegram import TelegramNotConfigured, announce_or_raise

    post = Post.objects.filter(pk=payload.get("post_id")).first()
    if post is None or not post.is_published:
        raise outbox.Skip("post no longer published")
    if post.telegram_announced_at is not None:
        raise outbox.Skip("already announced")
    try:
        announce_or_raise(post, payload.get("url") or post.get_absolute_url())
    except TelegramNotConfigured:
        raise outbox.Skip("telegram not configured")
    Post.objects.filter(pk=post.pk, telegram_announced_at__isnull=True).update(telegram_announced_at=timezone.now())
