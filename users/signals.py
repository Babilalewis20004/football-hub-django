"""
Role-based single-session enforcement.

Admin/editor/author accounts hold elevated privileges, so each one may
have only one active session at a time: a fresh login evicts any other
sessions that account already holds. Readers are unprivileged and may
stay logged in on multiple devices/browsers simultaneously.

A session that has passed the second factor is evicted only by another one
that has passed it too (users.views.two_factor_verify). The password alone
evicts sessions that are still waiting for theirs, and nothing more:
otherwise whoever knows the password could keep its owner signed out.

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
from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice

from .models import CustomUser
from .session_policy import notify_sessions_revoked, notify_user_changed
from .throttle import clear_for_account
from .twofactor import end_sessions, lock_account

SINGLE_SESSION_ROLES = {"admin", "editor", "author"}


def holds_single_session(user):
    """Privileged roles, and any staff or superuser account whatever its
    role field says (brief A: is_staff without role=admin is still an
    administrative account)."""
    return user.role in SINGLE_SESSION_ROLES or user.is_staff or user.is_superuser

# Single source of truth for the role<->Group mapping: CustomUser.ROLE_CHOICES
# already pairs each stored role value with the exact display name used as
# the matching Group name (Admin/Editor/Author/Contributor/Reader), so there's
# no separate list to keep in sync by hand.
ROLE_GROUP_NAMES = dict(CustomUser.ROLE_CHOICES)
VALID_ROLES = frozenset(ROLE_GROUP_NAMES)


@receiver(user_logged_in)
def enforce_single_session(sender, request, user, **kwargs):
    """The newest sign-in wins, also when two arrive together. The account
    row is locked and this session is stored as signed in before the others
    are looked up: otherwise each of two simultaneous sign-ins would see the
    other's session while it still looked anonymous, and both would stay.
    A verified session stays until this one is verified as well."""
    if not holds_single_session(user):
        return

    with transaction.atomic():
        lock_account(user)
        request.session.save()
        end_sessions(user, keep_session_key=request.session.session_key, include_verified=False)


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
        clear_for_account(instance)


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


@receiver(m2m_changed, sender=CustomUser.groups.through)
@receiver(m2m_changed, sender=CustomUser.user_permissions.through)
def revalidate_sockets_on_permission_change(sender, instance, action, reverse, pk_set, **kwargs):
    """Group membership and direct permissions decide what an account may
    do (blog and support permissions). A change re-checks the affected
    users' open sockets, from either side of the relation (user.groups.add
    or group.user_set.add)."""
    if not reverse:
        if action in ("post_add", "post_remove", "post_clear"):
            notify_user_changed(instance.pk)
        return
    # reverse: instance is a Group or Permission and pk_set holds user ids.
    # A clear has no pk_set afterwards, so members are read before it.
    if action == "pre_clear":
        user_pks = list(instance.user_set.values_list("pk", flat=True))
    elif action in ("post_add", "post_remove"):
        user_pks = pk_set or ()
    else:
        return
    for user_pk in user_pks:
        notify_user_changed(user_pk)


@receiver(m2m_changed, sender=Group.permissions.through)
def revalidate_sockets_on_group_permission_change(sender, instance, action, reverse, **kwargs):
    """A permission added to or removed from a group changes what every
    member may do."""
    if action not in ("post_add", "post_remove", "pre_clear"):
        return
    groups = [instance] if not reverse else list(instance.group_set.all())
    for group in groups:
        for user_pk in group.user_set.values_list("pk", flat=True):
            notify_user_changed(user_pk)
