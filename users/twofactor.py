"""
Two-factor authentication (TOTP) helpers built on django-otp.

django-otp supplies the actual cryptographic TOTP implementation
(django_otp.plugins.otp_totp.models.TOTPDevice) and the recovery-code
mechanism (django_otp.plugins.otp_static.models.StaticDevice/StaticToken) -
nothing here re-implements any of that. This module just encodes this
project's policy on top of those primitives: who is required to enrol,
how a device moves from "provisioned" to "confirmed", and how recovery
codes are (re)issued.

Roles that must complete TOTP enrollment before doing anything else -
mirrors users.signals.SINGLE_SESSION_ROLES, the existing boundary this
codebase already draws between privileged and unprivileged accounts.
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.models import Device
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken

from . import mfa_secrets, recovery_limits
from .session_store import end_session

TWO_FACTOR_REQUIRED_ROLES = {"admin", "editor", "author"}

RECOVERY_CODE_COUNT = 10
RECOVERY_DEVICE_NAME = "recovery-codes"
TOTP_DEVICE_NAME = "authenticator-app"


def user_requires_2fa(user) -> bool:
    """Whether this account must use TOTP before doing anything else: a
    privileged application role, or any Django staff/superuser account
    (those reach /admin/ whatever their `role` says, and createsuperuser
    leaves `role` at its "reader" default)."""
    return (
        getattr(user, "role", None) in TWO_FACTOR_REQUIRED_ROLES
        or bool(getattr(user, "is_staff", False))
        or bool(getattr(user, "is_superuser", False))
    )


def is_privileged(user) -> bool:
    """Accounts whose second factor may only be (re)established through an
    operator-issued authorisation, never by email alone (TM-26)."""
    return user_requires_2fa(user)


def get_confirmed_totp_device(user):
    return TOTPDevice.objects.filter(user=user, confirmed=True).order_by("pk").first()


def user_has_2fa_enabled(user) -> bool:
    return TOTPDevice.objects.filter(user=user, confirmed=True).exists()


def two_factor_gate(user):
    """
    What, if anything, a user must do about 2FA before continuing past
    login: 'verify' if they already have a confirmed device (whether
    because their role requires it or because they opted in voluntarily -
    once enabled, it's always checked), 'setup' if their role mandates
    enrollment and they haven't completed it yet, or None if neither
    applies (the default for unprivileged users who haven't opted in).
    """
    if user_has_2fa_enabled(user):
        return "verify"
    if user_requires_2fa(user):
        return "setup"
    return None


def session_passes_two_factor(user, session) -> bool:
    """
    Whether `session` may act for `user` as far as 2FA is concerned - the
    same rule TwoFactorEnforcementMiddleware applies to HTTP requests, for
    callers that never pass through Django middleware (Channels consumers).

    True when the user owes no 2FA step at all, or when the session carries
    an OTP verification (django_otp.login() stores the verifying device's
    persistent id in the session) for a device that belongs to this user -
    the same binding check django_otp.middleware.OTPMiddleware makes.
    """
    gate = two_factor_gate(user)
    if gate is None:
        return True
    if gate == "setup":
        return False

    persistent_id = session.get(DEVICE_ID_SESSION_KEY)
    if not persistent_id:
        return False
    device = Device.from_persistent_id(persistent_id)
    return device is not None and device.user_id == user.pk


def get_or_create_pending_totp_device(user):
    """
    The single in-progress (unconfirmed) TOTP device for a user, creating
    one if none exists yet. Confirmed devices are never touched here - this
    is only for the enrollment step, before a device is activated.
    """
    device = TOTPDevice.objects.filter(user=user, confirmed=False).order_by("pk").first()
    if device is None:
        device = TOTPDevice.objects.create(
            user=user, name=TOTP_DEVICE_NAME, confirmed=False
        )
    return device


def fresh_pending_totp_device(user):
    """Discard any unconfirmed device (whose secret may have been shown
    before the enrollment was authorised) and provision a new secret."""
    with transaction.atomic():
        TOTPDevice.objects.filter(user=user, confirmed=False).delete()
        return TOTPDevice.objects.create(user=user, name=TOTP_DEVICE_NAME, confirmed=False)


def lock_account(user):
    """Lock the account row for the rest of the current transaction, so
    concurrent changes to its factors run one at a time."""
    return get_user_model().objects.select_for_update().get(pk=user.pk)


def lock_devices(queryset):
    """Lock device rows before deleting them (W1-B-R1). verify_with_lock
    takes a device row and then deletes one of its tokens; a deletion that
    removed the tokens first and the device second would take the same two
    locks in the opposite order and deadlock with a concurrent verification
    (seen on PostgreSQL). Lock order everywhere: account, device, token."""
    return list(queryset.select_for_update().values_list("pk", flat=True))


# --- verifying codes ----------------------------------------------------------

def verify_with_lock(device, code):
    """
    Check `code` against `device` with the device row locked for the check.

    django-otp's verify_token() reads and writes the device without a lock:
    two concurrent requests could both accept one TOTP code (both read the
    old `last_t`), both consume one recovery code (both find it before either
    deletes it), and lose throttle increments. Re-reading the device under
    SELECT ... FOR UPDATE serialises those checks; the library's own
    verification, replay window and exponential back-off then hold.
    Returns (verified, the re-read device).
    """
    model = type(device)
    with transaction.atomic():
        locked = model.objects.select_for_update().filter(pk=device.pk).first()
        if locked is None:
            return False, device
        return bool(locked.verify_token(code)), locked


def verify_failures_exceeded(user):
    return recovery_limits.failures_exceeded(
        recovery_limits.OTP_VERIFY, str(user.pk), getattr(settings, "MFA_VERIFY_MAX_FAILURES", 10),
        getattr(settings, "MFA_ATTEMPT_WINDOW_MINUTES", 15),
    )


def verify_user_code(user, code):
    """
    Check a code entered by `user` against their authenticator and then
    their recovery codes. Returns (device, error): the device that accepted
    the code, or None and a message.

    Each device keeps django-otp's own exponential back-off. On top of that,
    MFA_VERIFY_MAX_FAILURES failed codes per MFA_ATTEMPT_WINDOW_MINUTES, of
    either kind, stop all checking for the rest of the window - so recovery
    codes are not a second, independent guessing budget.
    """
    if verify_failures_exceeded(user):
        return None, "Too many incorrect codes. Please wait a few minutes and try again."

    totp = get_confirmed_totp_device(user)
    recovery = StaticDevice.objects.filter(user=user, name=RECOVERY_DEVICE_NAME).first()
    checked = False
    for device in (totp, recovery):
        if device is None or not device.verify_is_allowed()[0]:
            continue
        checked = True
        verified, locked = verify_with_lock(device, code)
        if verified:
            recovery_limits.clear(recovery_limits.OTP_VERIFY, str(user.pk))
            return locked, None
    if not checked:
        return None, "Too many incorrect attempts. Please wait a moment and try again."
    recovery_limits.record_failure(
        recovery_limits.OTP_VERIFY, str(user.pk), getattr(settings, "MFA_ATTEMPT_WINDOW_MINUTES", 15),
    )
    return None, "Invalid code. Please try again."


# --- sessions -----------------------------------------------------------------

def sessions_of(user, include_verified=True):
    """Keys of every unexpired session logged in as `user` (sessions have no
    user column, so each one is decoded). Without `include_verified`, only
    those that have not passed the second factor."""
    keys = []
    for session in Session.objects.filter(expire_date__gte=timezone.now()):
        data = session.get_decoded()
        if data.get("_auth_user_id") == str(user.pk) and (include_verified or DEVICE_ID_SESSION_KEY not in data):
            keys.append(session.session_key)
    return keys


def end_sessions(user, keep_session_key=None, include_verified=True):
    """Delete every session of `user` except `keep_session_key`. Deleting
    the rows fires users.signals' post_delete receiver, which closes the
    sockets opened with them once the transaction commits. Each one is ended
    through the session store, so a session whose key is being rotated at
    this moment ends as well. Returns the number of sessions ended."""
    keys = [key for key in sessions_of(user, include_verified) if key != keep_session_key]
    for key in keys:
        end_session(key)
    return len(keys)


def rotate_session(request):
    """New session key, same data: at every change of a session's assurance
    (password-only to OTP-verified, a factor added or replaced), so a key
    captured before the change never carries the new authority.

    Call it inside the transaction that makes the change. If the session was
    signed out meanwhile it raises SessionInterrupted, the change rolls back,
    and nobody is left with recovery codes they never saw."""
    request.session.cycle_key()


# --- step-up --------------------------------------------------------------------

STEP_UP_ERROR = "Your password or authentication code was not accepted."


def check_step_up(user, password, code):
    """
    Fresh proof of ownership for a sensitive change, from an already
    signed-in session: the current password and, when the account has an
    authenticator, a current code from it (or an unused recovery code).
    Returns (ok, error).

    MFA_STEP_UP_MAX_FAILURES failures per MFA_ATTEMPT_WINDOW_MINUTES then
    refuse further step-ups until the window ends - without locking the
    account's login.
    """
    key = str(user.pk)
    window = getattr(settings, "MFA_ATTEMPT_WINDOW_MINUTES", 15)
    if recovery_limits.failures_exceeded(
        recovery_limits.STEP_UP, key, getattr(settings, "MFA_STEP_UP_MAX_FAILURES", 5), window,
    ):
        return False, "Too many failed confirmations. Please wait a few minutes and try again."

    ok = user.check_password(password or "")
    if ok and user_has_2fa_enabled(user):
        code = (code or "").strip()
        # A missing code fails the step-up without being tried against the
        # devices, so it cannot start their back-off or use the OTP budget.
        device = verify_user_code(user, code)[0] if code else None
        ok = device is not None
    if not ok:
        recovery_limits.record_failure(recovery_limits.STEP_UP, key, window)
        return False, STEP_UP_ERROR
    recovery_limits.clear(recovery_limits.STEP_UP, key)
    return True, None


def generate_recovery_codes(user):
    """
    Issues a fresh batch of one-time recovery codes, replacing any that
    existed before (old codes are invalidated the moment new ones are
    generated - there is never more than one valid batch at a time).

    Returns the plaintext codes. This is the only point at which they are
    ever available in plaintext outside the database - callers must display
    them to the user immediately and not persist them anywhere themselves.
    """
    with transaction.atomic():
        # One regeneration at a time per account, so two concurrent ones
        # cannot leave two valid batches behind.
        lock_account(user)
        old_batch = StaticDevice.objects.filter(user=user, name=RECOVERY_DEVICE_NAME)
        lock_devices(old_batch)
        old_batch.delete()
        device = StaticDevice.objects.create(
            user=user, name=RECOVERY_DEVICE_NAME, confirmed=True
        )

        # 20 characters from an unambiguous alphabet (~99 bits), shown in
        # groups of four; only an account-bound digest is stored. If it
        # cannot be stored safely this raises and the old batch stays valid.
        codes = []
        for _ in range(RECOVERY_CODE_COUNT):
            code = mfa_secrets.new_recovery_code()
            mfa_secrets.store_code(device, code)
            codes.append(code)

    return codes


def recovery_codes_remaining(user) -> int:
    return StaticToken.objects.filter(
        device__user=user, device__name=RECOVERY_DEVICE_NAME
    ).count()


def reset_2fa_for_user(user):
    """
    Wipes all TOTP and recovery-code devices for a user, forcing them back
    through enrollment next time they're subject to it. Used by admin
    "reset 2FA enrollment" management and by the user's own "disable 2FA".
    """
    with transaction.atomic():
        lock_account(user)
        lock_devices(TOTPDevice.objects.filter(user=user))
        lock_devices(StaticDevice.objects.filter(user=user))
        totp, _ = TOTPDevice.objects.filter(user=user).delete()
        static, _ = StaticDevice.objects.filter(user=user).delete()
    return totp + static
