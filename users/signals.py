"""
Role-based single-session enforcement.

Admin/editor/author accounts hold elevated privileges, so each one may
have only one active session at a time: a fresh login evicts any other
sessions that account already holds. Readers are unprivileged and may
stay logged in on multiple devices/browsers simultaneously.

Sessions are DB-backed (django.contrib.sessions.backends.db) and the
Session model has no user_id column, so the only way to find a user's
other sessions is to decode each active row and check its
_auth_user_id - the standard approach for this without a dedicated
session-tracking model.

Hooking this to user_logged_in (rather than the login view itself)
means it applies uniformly no matter which code path calls
django.contrib.auth.login() - including the separate /admin/ login
form, which the public login view's role gate never touches.
"""
from django.contrib.auth.models import Group
from django.contrib.auth.signals import user_logged_in
from django.contrib.sessions.models import Session
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice

from .models import CustomUser
from .session_policy import notify_sessions_revoked, notify_user_changed
from .throttle import clear_account_throttle

SINGLE_SESSION_ROLES = {"admin", "editor", "author"}

# Single source of truth for the role<->Group mapping: CustomUser.ROLE_CHOICES
# already pairs each stored role value with the exact display name used as
# the matching Group name (Admin/Editor/Author/Contributor/Reader), so there's
# no separate list to keep in sync by hand.
ROLE_GROUP_NAMES = dict(CustomUser.ROLE_CHOICES)
VALID_ROLES = frozenset(ROLE_GROUP_NAMES)


@receiver(user_logged_in)
def enforce_single_session(sender, request, user, **kwargs):
    if user.role not in SINGLE_SESSION_ROLES:
        return

    current_session_key = request.session.session_key
    other_sessions = Session.objects.filter(expire_date__gte=timezone.now())
    if current_session_key:
        other_sessions = other_sessions.exclude(session_key=current_session_key)

    stale_keys = [
        session.session_key
        for session in other_sessions
        if session.get_decoded().get("_auth_user_id") == str(user.pk)
    ]
    if stale_keys:
        Session.objects.filter(session_key__in=stale_keys).delete()


def apply_role_group(user):
    """
    Make `user`'s Django Group membership match `user.role`: add the one
    Group that corresponds to their current role and remove any of the
    other four application-role Groups they're still sitting in, so a role
    change never leaves a user in two roles' Groups at once (e.g. still in
    "Editor" after being demoted to "Reader").

    Centralised here so both the post_save signal below (the normal path,
    on every role change made through the app or Django admin) and
    users.management.commands.backfill_user_roles (the one-off repair path
    for accounts whose Group membership drifted from `role` before this
    sync existed) share one implementation instead of duplicating the
    add/remove logic.

    Returns True if membership actually changed, False if it already
    matched (or the role isn't a recognised one).
    """
    group_name = ROLE_GROUP_NAMES.get(user.role)
    if group_name is None:
        return False

    current_role_groups = set(
        user.groups.filter(name__in=ROLE_GROUP_NAMES.values()).values_list("name", flat=True)
    )
    if current_role_groups == {group_name}:
        return False

    target_group, _ = Group.objects.get_or_create(name=group_name)
    stale_group_names = current_role_groups - {group_name}
    stale_groups = user.groups.filter(name__in=stale_group_names)

    user.groups.remove(*stale_groups)
    user.groups.add(target_group)
    return True


@receiver(post_save, sender=CustomUser)
def sync_role_group(sender, instance, created, raw, **kwargs):
    """
    Blog permissions (blog.add_post, blog.can_publish_post, etc.) are
    granted through Django Group membership, not the `role` field
    directly - see blog/management/commands/setup_roles.py. Without
    this, changing `role` silently leaves group membership (and thus
    permissions) unchanged, which is how accounts end up with a role
    that doesn't match what they can actually do.

    Only acts when `role` actually changed (or the user is new) rather
    than on every save - CustomUser gets saved for all sorts of unrelated
    reasons (login's last_login update, profile edits, 2FA toggles), and
    those shouldn't silently strip out group membership that was set up
    independently of `role`.
    """
    if raw:
        return

    if not created and instance.role == instance._loaded_role:
        return

    apply_role_group(instance)
    instance._loaded_role = instance.role


# --- WebSocket revocation (TM-02) -------------------------------------------
#
# Open sockets do not see HTTP-side changes by themselves. These receivers
# tell them, after the change commits; users.session_policy explains the
# periodic re-check that backs them up.


@receiver(post_delete, sender=Session)
def revoke_sockets_of_deleted_session(sender, instance, **kwargs):
    """Logout, inactivity timeout, single-session eviction, cycle_key() after
    a password change and admin deletion all delete the session row. Rows
    already past expiry (clearsessions) have no live sockets to tell."""
    if instance.expire_date > timezone.now():
        notify_sessions_revoked([instance.session_key])


@receiver(post_save, sender=CustomUser)
def revalidate_sockets_on_auth_change(sender, instance, created, raw, **kwargs):
    """A changed password, active flag or role re-checks every socket of the
    user now (deactivation and demotion then close them; a session kept by
    update_session_auth_hash stays open). A changed password also clears the
    account's login lockout: whoever set it has already proved control."""
    if raw or created:
        instance._loaded_auth_state = instance.auth_state()
        return

    before = instance._loaded_auth_state
    after = instance.auth_state()
    if before == after:
        return
    instance._loaded_auth_state = after

    notify_user_changed(instance.pk)
    if before[0] != after[0]:
        clear_account_throttle(instance.username)


@receiver(post_delete, sender=CustomUser)
def revalidate_sockets_of_deleted_user(sender, instance, **kwargs):
    notify_user_changed(instance.pk)


@receiver(post_save, sender=TOTPDevice)
@receiver(post_delete, sender=TOTPDevice)
@receiver(post_save, sender=StaticDevice)
@receiver(post_delete, sender=StaticDevice)
def revalidate_sockets_on_device_change(sender, instance, **kwargs):
    """Enabling, resetting or disabling 2FA changes which sessions pass the
    2FA gate (users.twofactor.session_passes_two_factor)."""
    if not kwargs.get("raw"):
        notify_user_changed(instance.user_id)
