"""
One-time account-security authorisations (W1-B: TM-23, TM-26).

A grant authorises exactly one thing for exactly one account:

* PURPOSE_VERIFY_EMAIL - prove that the account holder receives mail at a
  new recovery address (users.recovery_address);
* PURPOSE_ENROLL_MFA - activate an authenticator (users.views.two_factor_
  setup). Issued over a channel that proves account ownership independently
  of the password: the verified recovery address (ordinary accounts), an
  operator (privileged accounts with no trusted factor), or the account's
  existing factor (replacement).

Properties:

* The token is 256 bits from `secrets`; only its SHA-256 is stored, so the
  table cannot be used to recover a live token. (A fast hash is enough for a
  uniformly random 256-bit value; nothing here is a password.)
* Bound to its account (`user`) and purpose; an email grant also to its
  target address.
* Short-lived: enrollment at most 15 minutes, address verification
  RECOVERY_ADDRESS_VERIFY_MINUTES.
* Invalidated by any change to the account's security state - password,
  email, role, active/staff/superuser flags, recovery address or confirmed
  authenticators - through `state_fingerprint`, recomputed from the database
  whenever a grant is used. Issuing a new grant revokes older live grants of
  the same purpose.
* An enrollment grant is redeemed into one session (`session_binding`, an
  HMAC of the session key); only that session can then see the new secret
  and activate it.
* Consumed by one conditional UPDATE, so two concurrent uses cannot both
  succeed.
"""
import hashlib
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .models import AccountSecurityGrant as Grant
from .models import RecoveryAddress

security_logger = logging.getLogger("security")

VERIFY_EMAIL = Grant.PURPOSE_VERIFY_EMAIL
APPROVE_EMAIL = Grant.PURPOSE_APPROVE_EMAIL
# A recovery-address change is one pending operation: a new request makes
# every earlier approval or verification link obsolete.
ADDRESS_CHANGE = (VERIFY_EMAIL, APPROVE_EMAIL)
ENROLL_MFA = Grant.PURPOSE_ENROLL_MFA

TOKEN_BYTES = 32


def now():
    return timezone.now()


def new_token():
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token):
    return hashlib.sha256((token or "").encode()).hexdigest()


def bind_session(session_key):
    if not session_key:
        return ""
    return salted_hmac("users.grants.session", session_key, algorithm="sha256").hexdigest()


def state_fingerprint(user):
    """HMAC of the account's current security state, read from the database
    (never from a possibly stale instance)."""
    from django_otp.plugins.otp_totp.models import TOTPDevice

    fields = ("password", "email", "role", "is_active", "is_staff", "is_superuser")
    # get_user_model(), not type(user): request.user is a SimpleLazyObject.
    row = get_user_model().objects.filter(pk=user.pk).values_list(*fields).first()
    devices = tuple(TOTPDevice.objects.filter(user_id=user.pk, confirmed=True).order_by("pk").values_list("pk", flat=True))
    address = RecoveryAddress.objects.filter(user_id=user.pk).values_list("email", "verified_at").first()
    material = repr((row, devices, address))
    return salted_hmac("users.grants.state", material, algorithm="sha256").hexdigest()


def enrollment_minutes():
    return min(getattr(settings, "MFA_ENROLLMENT_GRANT_MINUTES", 15), 15)


def issue(user, purpose, channel, *, minutes, target_email="", replaces_factor=False,
          issued_by=None, operator="", reason="", session_key=None, supersedes=None):
    """Create a grant and return (grant, token). The token is returned once
    and never stored. Live grants of the same purpose (or of every purpose in
    `supersedes`) are revoked first, with the account row locked, so two
    concurrent requests cannot leave two live grants. With `session_key`,
    the grant is issued already redeemed into that session (used when the
    session itself proved ownership, by step-up)."""
    token = new_token()
    at = now()
    with transaction.atomic():
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        Grant.objects.filter(
            user_id=user.pk, purpose__in=list(supersedes or (purpose,)),
            consumed_at__isnull=True, revoked_at__isnull=True,
        ).update(revoked_at=at)
        grant = Grant.objects.create(
            user=user,
            purpose=purpose,
            channel=channel,
            token_hash=hash_token(token),
            target_email=target_email,
            replaces_factor=replaces_factor,
            state_fingerprint=state_fingerprint(user),
            created_at=at,
            expires_at=at + timedelta(minutes=minutes),
            redeemed_at=at if session_key else None,
            session_binding=bind_session(session_key),
            issued_by=issued_by if getattr(issued_by, "pk", None) else None,
            issued_by_operator=(operator or "")[:64],
            reason=(reason or "")[:200],
        )
    return grant, token


def _live(grant, at):
    return grant.consumed_at is None and grant.revoked_at is None and grant.expires_at > at


def _refuse(why, grant=None):
    security_logger.warning(
        "Account security grant refused (%s)%s", why,
        f" for user {grant.user_id}, purpose {grant.purpose}" if grant is not None else "",
    )
    return None


def redeem_enrollment(user, token, session_key):
    """Bind an enrollment grant to this session. Returns the grant, or None
    for any token that is unknown, for another account, expired, revoked,
    consumed, already redeemed elsewhere, or issued before the account's
    security state changed. The caller shows one message for all of them."""
    if not token or not session_key:
        return None
    at = now()
    binding = bind_session(session_key)
    with transaction.atomic():
        grant = Grant.objects.select_for_update().filter(
            token_hash=hash_token(token), purpose=ENROLL_MFA,
        ).first()
        if grant is None:
            return _refuse("unknown token")
        if grant.user_id != user.pk:
            return _refuse("other account", grant)
        if not _live(grant, at):
            return _refuse("not live", grant)
        if grant.redeemed_at is not None and grant.session_binding != binding:
            return _refuse("redeemed by another session", grant)
        if grant.state_fingerprint != state_fingerprint(user):
            return _refuse("account security state changed", grant)
        grant.redeemed_at = grant.redeemed_at or at
        grant.session_binding = binding
        grant.save(update_fields=["redeemed_at", "session_binding"])
    return grant


def active_enrollment(user, session_key):
    """The live enrollment grant redeemed into this session, or None."""
    if not session_key:
        return None
    grant = (
        Grant.objects.filter(
            user_id=user.pk, purpose=ENROLL_MFA, session_binding=bind_session(session_key),
            redeemed_at__isnull=False, consumed_at__isnull=True, revoked_at__isnull=True,
            expires_at__gt=now(),
        ).order_by("-created_at").first()
    )
    if grant is None or grant.state_fingerprint != state_fingerprint(user):
        return None
    return grant


def consume_enrollment(grant, user, session_key):
    """Consume a redeemed enrollment grant: one conditional UPDATE, so only
    one caller can ever succeed. Call inside the transaction that activates
    the authenticator, with the account row locked."""
    if grant.state_fingerprint != state_fingerprint(user):
        return False
    updated = Grant.objects.filter(
        pk=grant.pk, user_id=user.pk, purpose=ENROLL_MFA, session_binding=bind_session(session_key),
        consumed_at__isnull=True, revoked_at__isnull=True, expires_at__gt=now(),
    ).update(consumed_at=now())
    return updated == 1


def consume_email_verification(user, token):
    """Consume an address-verification grant for `user`. Returns the grant
    (its target_email is the verified address) or None."""
    return consume(user, token, VERIFY_EMAIL)


def consume(user, token, purpose):
    """Consume a single-use, token-delivered grant of `purpose` for `user`.
    Returns the grant or None (unknown, other account, expired, revoked,
    consumed, or issued before the account's security state changed)."""
    if not token:
        return None
    at = now()
    with transaction.atomic():
        grant = Grant.objects.select_for_update().filter(
            token_hash=hash_token(token), purpose=purpose,
        ).first()
        if grant is None:
            return _refuse("unknown token")
        if grant.user_id != user.pk:
            return _refuse("other account", grant)
        if not _live(grant, at):
            return _refuse("not live", grant)
        if grant.state_fingerprint != state_fingerprint(user):
            return _refuse("account security state changed", grant)
        updated = Grant.objects.filter(pk=grant.pk, consumed_at__isnull=True).update(consumed_at=at)
        if updated != 1:
            return _refuse("consumed concurrently", grant)
    return grant


def peek(user, token, purpose):
    """The live grant of `purpose` for `user` behind `token`, without using
    it - to show the account holder what they are about to confirm."""
    if not token:
        return None
    grant = Grant.objects.filter(token_hash=hash_token(token), purpose=purpose, user_id=user.pk).first()
    if grant is None or not _live(grant, now()) or grant.state_fingerprint != state_fingerprint(user):
        return None
    return grant


def revoke_all(user, purposes=None):
    """Revoke every live grant of `user` (optionally only some purposes)."""
    live = Grant.objects.filter(user_id=user.pk, consumed_at__isnull=True, revoked_at__isnull=True)
    if purposes:
        live = live.filter(purpose__in=purposes)
    return live.update(revoked_at=now())


def prune(older_than_days=7):
    """Delete grants that ended (expired, consumed or revoked) more than
    `older_than_days` ago. Their audit trail lives in AccountSecurityEvent."""
    cutoff = now() - timedelta(days=max(older_than_days, 1))
    deleted, _ = Grant.objects.filter(expires_at__lt=cutoff).delete()
    return deleted
