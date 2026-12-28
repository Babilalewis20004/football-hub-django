"""
Rate limits for account-recovery actions (W1-B, TM-23).

Fixed-window counters in PostgreSQL (RecoveryThrottle), updated atomically
under a row lock, the same storage model as the login throttle (users.
throttle) so they hold across processes and survive a Redis outage. They are
kept apart from the login throttle on purpose: reaching a recovery limit only
refuses further recovery requests until the window ends. It never locks the
account's login, so nobody can lock someone else out by asking to reset
their password.

    allow(scope, value, limit)   count one request; False once over the limit
    failures_exceeded(...)       read-only check for failure budgets
    record_failure(...)          count one failure against a budget
    prune()                      delete counters whose window has ended

Keys are SHA-256 digests of the scope and a normalised value (an email
address, an account id, a client network): none is stored in clear.
"""
import hashlib
import unicodedata
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import RecoveryThrottle
from .throttle import source_network

RESET_ADDRESS = "reset_address"
RESET_ACCOUNT = "reset_account"
RESET_SOURCE = "reset_source"
STEP_UP = "step_up"
OTP_VERIFY = "otp_verify"
ENROLL_CODE = "enroll_code"
ENROLL_MAIL = "enroll_mail"
ADDRESS_VERIFY = "address_verify"
REGISTER_SOURCE = "register_source"


def now():
    return timezone.now()


def normalise_email(email):
    return unicodedata.normalize("NFKC", email or "").strip().casefold()[:254]


def key_for(scope, value):
    return hashlib.sha256(f"{scope}:{value}".encode()).hexdigest()


def source_value(ip):
    return source_network(ip)


def _window(minutes=None):
    return timedelta(minutes=minutes or getattr(settings, "PASSWORD_RESET_WINDOW_MINUTES", 15))


def _locked_row(scope, key, at):
    """The counter row for (scope, key), locked for update; created if
    missing. Two first requests racing to create it both end up locking the
    same row."""
    row = RecoveryThrottle.objects.select_for_update().filter(scope=scope, key=key).first()
    if row is not None:
        return row
    try:
        with transaction.atomic():
            return RecoveryThrottle.objects.create(scope=scope, key=key, count=0, window_started_at=at)
    except IntegrityError:
        return RecoveryThrottle.objects.select_for_update().get(scope=scope, key=key)


def allow(scope, value, limit, window_minutes=None):
    """Count one request for `value` in `scope`. True while at most `limit`
    requests (this one included) fell in the current window. A missing value
    (no address, an unparseable client address) is always allowed: it has no
    counter to exceed, and the other scopes still apply."""
    if not value:
        return True
    at, window = now(), _window(window_minutes)
    with transaction.atomic():
        row = _locked_row(scope, key_for(scope, value), at)
        if at - row.window_started_at >= window:
            row.count, row.window_started_at = 0, at
        if row.count >= limit:
            row.save(update_fields=["count", "window_started_at", "updated_at"])
            return False
        row.count += 1
        row.save(update_fields=["count", "window_started_at", "updated_at"])
        return True


def failures_exceeded(scope, value, limit, window_minutes=None):
    """Read-only: has `value` used up its failure budget in this window?"""
    if not value:
        return False
    row = RecoveryThrottle.objects.filter(scope=scope, key=key_for(scope, value)).first()
    if row is None or now() - row.window_started_at >= _window(window_minutes):
        return False
    return row.count >= limit


def record_failure(scope, value, window_minutes=None):
    """Count one failure (no limit check: callers check first)."""
    if not value:
        return
    at, window = now(), _window(window_minutes)
    with transaction.atomic():
        row = _locked_row(scope, key_for(scope, value), at)
        if at - row.window_started_at >= window:
            row.count, row.window_started_at = 0, at
        row.count += 1
        row.save(update_fields=["count", "window_started_at", "updated_at"])


def clear(scope, value):
    if value:
        RecoveryThrottle.objects.filter(scope=scope, key=key_for(scope, value)).delete()


def prune(older_than=None):
    """Delete counters untouched for longer than every recovery window (and
    never less than a day): their windows have ended, so they hold no state.
    Bounds the table to the keys seen in roughly the last day. Returns the
    number of rows deleted."""
    longest = max(
        getattr(settings, "PASSWORD_RESET_WINDOW_MINUTES", 15),
        getattr(settings, "MFA_ATTEMPT_WINDOW_MINUTES", 15),
        getattr(settings, "REGISTER_WINDOW_MINUTES", 60),
    )
    floor = max(timedelta(days=1), timedelta(minutes=longest) + timedelta(hours=1))
    cutoff = now() - max(older_than or floor, floor)
    deleted, _ = RecoveryThrottle.objects.filter(updated_at__lt=cutoff).delete()
    return deleted
