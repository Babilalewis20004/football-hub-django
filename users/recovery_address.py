"""
Recovery addresses and account email (W1-B, TM-23).

Before W1-B the only address on an account was CustomUser.email, typed at
registration (or by an administrator) and never verified. It stays as it is
and is never marked verified retroactively. A *recovery address*
(RecoveryAddress) is one the account holder proved they receive mail at:

1. Signed in, they ask to set it - with a fresh step-up (current password
   and, where enrolled, a current authentication code).
2. A one-time link (users.grants, PURPOSE_VERIFY_EMAIL, bound to this
   account and this address, RECOVERY_ADDRESS_VERIFY_MINUTES) goes to the
   new address; the previous verified address, if any, is told.
3. Opening the link while signed in as the same account, and confirming
   with a POST, records the address.

An address set by a session with no second factor only becomes usable for
recovery after RECOVERY_ADDRESS_SETTLE_HOURS, so a stolen password alone
cannot install an address and recover through it at once. A verified address
belongs to at most one account (case-insensitive unique constraint).

Every account email is built from ACCOUNT_EMAIL_ORIGIN, never from the
request's Host or forwarded headers, and none is sent without it. Tokens
are never logged.
"""
import logging
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.template import loader
from django.urls import reverse
from django.utils import timezone

from .models import RecoveryAddress
from .twofactor import is_privileged

security_logger = logging.getLogger("security")


# --- account email ----------------------------------------------------------------

def email_origin():
    """(scheme, netloc) of ACCOUNT_EMAIL_ORIGIN, or None when unset or not an
    absolute http(s) origin."""
    origin = (getattr(settings, "ACCOUNT_EMAIL_ORIGIN", "") or "").strip()
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/"):
        return None
    return parts.scheme, parts.netloc


def absolute_url(path):
    origin = email_origin()
    if origin is None:
        return None
    return f"{origin[0]}://{origin[1]}{path}"


def send_account_email(to_address, subject_template, body_template, context, *, purpose):
    """Send one account email. Returns True if it was handed to the email
    backend. Never raises and never logs the message, its link or its token:
    a failure is logged by exception class only."""
    origin = email_origin()
    if origin is None:
        security_logger.warning(
            "Account email (%s) not sent: ACCOUNT_EMAIL_ORIGIN is not configured", purpose,
        )
        return False
    context = {
        **context,
        "protocol": origin[0],
        "domain": origin[1],
        "site_name": origin[1],
    }
    subject = "".join(loader.render_to_string(subject_template, context).splitlines())
    body = loader.render_to_string(body_template, context)
    try:
        EmailMultiAlternatives(subject, body, None, [to_address]).send()
    except Exception as exc:  # delivery failure must not change the response
        security_logger.error("Account email (%s) could not be sent (%s)", purpose, type(exc).__name__)
        return False
    return True


# --- which address receives a password-reset link ------------------------------------

def _eligible(user):
    return user.is_active and user.has_usable_password()


def reset_recipient(email):
    """
    The (user, address) a reset link for `email` goes to, or (None, None).

    1. A verified recovery address equal to `email` (case-insensitive; unique
       across accounts) - once it is usable and its account is eligible.
    2. Transition only (PASSWORD_RESET_LEGACY_EMAIL_FALLBACK): exactly one
       eligible account whose registration email equals `email`, provided it
       is not privileged and has never set a recovery address. Two or more
       matching accounts get nothing: no account is picked arbitrarily.
    """
    if not email:
        return None, None

    address = RecoveryAddress.objects.select_related("user").filter(email__iexact=email).first()
    if address is not None:
        user = address.user
        if _eligible(user) and address.is_usable():
            return user, address.email
        return None, None

    if not getattr(settings, "PASSWORD_RESET_LEGACY_EMAIL_FALLBACK", False):
        return None, None
    matches = [u for u in get_user_model().objects.filter(email__iexact=email)[:5] if _eligible(u)]
    if len(matches) != 1:
        if len(matches) > 1:
            security_logger.warning("Password reset: registration address shared by several accounts; nothing sent")
        return None, None
    user = matches[0]
    if is_privileged(user) or RecoveryAddress.objects.filter(user=user).exists():
        return None, None
    return user, user.email


def usable_recovery_address(user):
    address = RecoveryAddress.objects.filter(user=user).first()
    return address if address is not None and address.is_usable() else None


# --- setting an address ------------------------------------------------------------------

# How a requested change must be proved (W1-B-R1). Every route also needs a
# fresh step-up (password, plus a current code where an authenticator is
# enrolled) and a confirmation from the new address itself.
ROUTE_APPROVE = "approve"            # the current verified address approves first
ROUTE_REGISTRATION = "registration"  # transition: verify the registration address itself
ROUTE_FACTOR = "factor"              # no address yet; the session holds a verified second factor
ROUTE_OPERATOR = None                # not provable from this session: operator verification


def change_route(user, email, *, second_factor):
    """
    The proof a recovery-address change for `user` to `email` needs, from a
    session that has (or has not) verified a second factor.

    * The account already has a recovery address: the established channel
      must approve - a link to the current address - before the new address
      is asked to confirm. A stolen password, or even a stolen session, is
      not enough to move recovery elsewhere.
    * No address yet, and `email` is the registration address: the
      transition path - the account holder proves they receive mail there.
      No address is substituted, so a password-only session gains nothing it
      did not have.
    * No address yet, a different address: only with a verified second
      factor (the account's existing factor is the established channel).
    * Otherwise: ROUTE_OPERATOR - an administrator must verify the account
      holder (`manage.py account_recovery approve-address`).
    """
    email = (email or "").strip()
    current = RecoveryAddress.objects.filter(user=user).first()
    if current is not None:
        return ROUTE_APPROVE
    if user.email and email.casefold() == user.email.strip().casefold():
        return ROUTE_REGISTRATION
    if second_factor:
        return ROUTE_FACTOR
    return ROUTE_OPERATOR


def checked_address(email):
    """`email` without outer space, or a ValidationError. Django's rule for
    addresses alone also passes ones longer than the column."""
    return RecoveryAddress._meta.get_field("email").clean((email or "").strip(), None)


def settle_hours():
    return max(getattr(settings, "RECOVERY_ADDRESS_SETTLE_HOURS", 24), 0)


def record_verified_address(user, email, *, second_factor_used):
    """Make `email` the account's recovery address (after its verification
    link was confirmed). Returns (address, previous_email), or (None, None)
    if another account already holds it as a verified address."""
    at = timezone.now()
    usable_after = at if second_factor_used else at + timedelta(hours=settle_hours())
    try:
        with transaction.atomic():
            current = RecoveryAddress.objects.select_for_update().filter(user=user).first()
            previous = current.email if current is not None else ""
            if current is None:
                current = RecoveryAddress(user=user)
            current.email = email
            current.verified_at = at
            current.usable_after = usable_after
            current.previous_email = previous
            current.save()
    except IntegrityError:
        return None, None
    return current, previous


def verification_link(token):
    return absolute_url(reverse("recovery_address_verify", args=[token]))


def approval_link(token):
    return absolute_url(reverse("recovery_address_approve_link", args=[token]))
