"""
Login throttling (TM-03): bounded per-account lockout plus an aggregate
per-source limit against password spraying.

Every login path (users.views.login_view and the /admin/ login form) runs:

    status(username, ip)          read-only: locked? CAPTCHA needed?
    begin_attempt(username, ip)   atomic: refuse if locked, else count the
                                  attempt as a failure *before* the password
                                  is checked
    settle_success(attempt)       the password was right: undo the count

Counting first ("reserve, then settle") is what makes the limit hold under
concurrency: the counter rows are locked and updated in one transaction, so
N parallel guesses against an account one failure short of the threshold
get exactly one password check between them, not N.

Policy, all configurable in settings (defaults in brackets):

* Account: LOGIN_MAX_FAILED_ATTEMPTS [5] failures within
  LOGIN_FAILURE_WINDOW_MINUTES [15] lock the account name for
  LOGIN_LOCKOUT_MINUTES [2]. Repeated lockouts double that, capped at
  LOGIN_LOCKOUT_MAX_MINUTES [30]; the escalation resets after a success, a
  password change or LOGIN_LOCKOUT_RESET_HOURS [24] without a lockout.
* Source: LOGIN_SOURCE_MAX_FAILURES [20] failures from one client address
  (IPv6: its /LOGIN_SOURCE_IPV6_PREFIX [64] network) within
  LOGIN_SOURCE_WINDOW_MINUTES [15], across any usernames, block that source
  for LOGIN_SOURCE_LOCKOUT_MINUTES [15].
* A lock's expiry is fixed when it is set. Refused attempts (locked, wrong
  CAPTCHA) never touch the counters, so they cannot extend it. When it
  expires the counter starts again from zero.
* CAPTCHA after LOGIN_CAPTCHA_AFTER_ATTEMPTS [2] failures, and on every
  attempt after a recent lockout.

State lives in PostgreSQL (LoginThrottle), not in the cache: a Redis outage
neither disables throttling nor blocks logins, and it needs no Redis ACL
change. If the database is unavailable, authentication is unavailable too.

Whose counter: the account name exactly as authentication compares it
(users.usernames, FR-01). Two accounts never share a counter, so neither can
use up or clear the other's.
"""
import hashlib
import ipaddress
import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import LoginThrottle
from .usernames import canonical_username

security_logger = logging.getLogger("security")

ACCOUNT = LoginThrottle.SCOPE_ACCOUNT
SOURCE = LoginThrottle.SCOPE_SOURCE


def now():
    """The throttle's clock. Tests replace it."""
    return timezone.now()


@dataclass(frozen=True)
class Policy:
    max_failures: int
    window: timedelta
    lockout: timedelta
    lockout_max: timedelta
    lockout_reset: timedelta
    source_max_failures: int
    source_window: timedelta
    source_lockout: timedelta
    captcha_after: int
    ipv6_prefix: int


def policy():
    def minutes(name, default):
        return timedelta(minutes=getattr(settings, name, default))

    return Policy(
        max_failures=max(1, getattr(settings, "LOGIN_MAX_FAILED_ATTEMPTS", 5)),
        window=minutes("LOGIN_FAILURE_WINDOW_MINUTES", 15),
        lockout=minutes("LOGIN_LOCKOUT_MINUTES", 2),
        lockout_max=minutes("LOGIN_LOCKOUT_MAX_MINUTES", 30),
        lockout_reset=timedelta(hours=getattr(settings, "LOGIN_LOCKOUT_RESET_HOURS", 24)),
        source_max_failures=max(1, getattr(settings, "LOGIN_SOURCE_MAX_FAILURES", 20)),
        source_window=minutes("LOGIN_SOURCE_WINDOW_MINUTES", 15),
        source_lockout=minutes("LOGIN_SOURCE_LOCKOUT_MINUTES", 15),
        captcha_after=getattr(settings, "LOGIN_CAPTCHA_AFTER_ATTEMPTS", 2),
        ipv6_prefix=getattr(settings, "LOGIN_SOURCE_IPV6_PREFIX", 64),
    )


# --- keys --------------------------------------------------------------------

def _digest(scope, value):
    # errors="replace": a lone surrogate must not become a server error.
    return hashlib.sha256(f"{scope}:{value}".encode("utf-8", "replace")).hexdigest()


def account_key(username):
    """The counter key for a submitted name: a digest of the whole canonical
    name. Never shortened first, or a long name would be charged to the
    account whose name is its first 150 characters."""
    name = canonical_username(username)
    return _digest(ACCOUNT, name) if name else None


def source_network(ip):
    """The address an attempt is counted against: the IPv4 address itself,
    or the IPv6 /64 (by default) it belongs to, since one client usually
    controls a whole /64."""
    try:
        address = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return None
    if address.version == 6:
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        prefix = min(max(policy().ipv6_prefix, 0), 128)
        return str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))
    return str(address)


def source_key(ip):
    network = source_network(ip)
    return _digest(SOURCE, network) if network else None


# --- state transitions -------------------------------------------------------

def _limits(scope, p):
    if scope == ACCOUNT:
        return p.max_failures, p.window
    return p.source_max_failures, p.source_window


def _roll(row, at, p):
    """Bring `row` up to time `at` without counting anything."""
    _, window = _limits(row.scope, p)
    if row.locked_until is not None:
        if at >= row.locked_until:  # served its full term: start afresh
            row.locked_until = None
            row.failures = 0
            row.window_started_at = at
    elif row.failures and at - row.window_started_at >= window:
        row.failures = 0
        row.window_started_at = at
    if row.lockouts and row.last_locked_at and at - row.last_locked_at >= p.lockout_reset:
        row.lockouts = 0
        row.last_locked_at = None


def _lock_duration(row, p):
    if row.scope == SOURCE:
        return p.source_lockout
    return min(p.lockout * (2 ** min(row.lockouts, 16)), max(p.lockout_max, p.lockout))


def _count_failure(row, at, p):
    """Count one failure; returns True if this one set the lock."""
    threshold, _ = _limits(row.scope, p)
    if row.failures == 0:
        row.window_started_at = at
    row.failures += 1
    if row.failures >= threshold:
        row.locked_until = at + _lock_duration(row, p)
        row.lockouts += 1
        row.last_locked_at = at
        return True
    return False


def _locked_rows(keys, at):
    """The counter rows for `keys`, created if missing, locked FOR UPDATE in
    a fixed order (scope, key) so concurrent attempts cannot deadlock."""
    LoginThrottle.objects.bulk_create(
        [LoginThrottle(scope=scope, key=key, window_started_at=at) for scope, key in keys],
        ignore_conflicts=True,
    )
    condition = Q()
    for scope, key in keys:
        condition |= Q(scope=scope, key=key)
    rows = LoginThrottle.objects.select_for_update().filter(condition).order_by("scope", "key")
    return {(row.scope, row.key): row for row in rows}


def _keys(username, ip):
    keys = []
    if (key := account_key(username)) is not None:
        keys.append((ACCOUNT, key))
    if (key := source_key(ip)) is not None:
        keys.append((SOURCE, key))
    return keys


# --- public API --------------------------------------------------------------

@dataclass(frozen=True)
class Status:
    locked_scope: str | None = None  # ACCOUNT or SOURCE
    unlock_at: object = None
    captcha_required: bool = False

    @property
    def locked(self):
        return self.locked_scope is not None


@dataclass
class Attempt:
    allowed: bool
    at: object
    account_key: str | None = None
    source_key: str | None = None
    locked_scope: str | None = None
    unlock_at: object = None
    set_source_lock: bool = False


def status(username, ip=None):
    """Read-only view of the throttle for this attempt. Never writes, so
    looking (and refusing) cannot move a lock."""
    at, p = now(), policy()
    rows = {
        (row.scope, row.key): row
        for row in LoginThrottle.objects.filter(
            Q(scope=ACCOUNT, key=account_key(username) or "") | Q(scope=SOURCE, key=source_key(ip) or "")
        )
    }
    for row in rows.values():
        _roll(row, at, p)
    account = rows.get((ACCOUNT, account_key(username)))
    source = rows.get((SOURCE, source_key(ip)))

    captcha = bool(account) and (account.failures >= p.captcha_after or account.lockouts > 0)
    if account is not None and account.locked_until:
        return Status(ACCOUNT, account.locked_until, captcha)
    if source is not None and source.locked_until:
        return Status(SOURCE, source.locked_until, captcha)
    return Status(captcha_required=captcha)


def begin_attempt(username, ip):
    """Atomically refuse a locked attempt or count it as a failure up front.
    Call settle_success() once the password has been accepted."""
    at, p = now(), policy()
    keys = _keys(username, ip)
    attempt = Attempt(allowed=True, at=at, account_key=account_key(username), source_key=source_key(ip))
    if not keys:
        return attempt

    with transaction.atomic():
        rows = _locked_rows(keys, at)
        for row in rows.values():
            _roll(row, at, p)
        account = rows.get((ACCOUNT, attempt.account_key))
        source = rows.get((SOURCE, attempt.source_key))

        if account is not None and account.locked_until:
            attempt.allowed, attempt.locked_scope, attempt.unlock_at = False, ACCOUNT, account.locked_until
        elif source is not None and source.locked_until:
            attempt.allowed, attempt.locked_scope, attempt.unlock_at = False, SOURCE, source.locked_until
        else:
            if account is not None and _count_failure(account, at, p):
                attempt.locked_scope, attempt.unlock_at = ACCOUNT, account.locked_until
                security_logger.warning(
                    "Login throttle: account locked until %s after %d failures (lockout #%d)",
                    account.locked_until.isoformat(), account.failures, account.lockouts,
                )
            if source is not None and _count_failure(source, at, p):
                attempt.set_source_lock = True
                if attempt.locked_scope is None:
                    attempt.locked_scope, attempt.unlock_at = SOURCE, source.locked_until
                security_logger.warning(
                    "Login throttle: source locked until %s after %d failures",
                    source.locked_until.isoformat(), source.failures,
                )

        for row in rows.values():
            row.save()
    return attempt


def settle_success(attempt):
    """The password was right: clear the account's counter and lockout
    history, and take back this attempt's count against its source (other
    failures from the source stay counted)."""
    if not attempt.allowed:
        return
    keys = [(scope, key) for scope, key in ((ACCOUNT, attempt.account_key), (SOURCE, attempt.source_key)) if key]
    if not keys:
        return
    with transaction.atomic():
        rows = _locked_rows(keys, attempt.at)
        account = rows.get((ACCOUNT, attempt.account_key))
        source = rows.get((SOURCE, attempt.source_key))
        if account is not None:
            account.failures = 0
            account.locked_until = None
            account.lockouts = 0
            account.last_locked_at = None
            account.save()
        if source is not None and source.failures:
            source.failures -= 1
            if attempt.set_source_lock and source.locked_until is not None:
                source.locked_until = None
                source.lockouts = max(0, source.lockouts - 1)
            source.save()


def clear_account_throttle(username):
    """Unlock an account name (by an operator). Returns the number of rows
    removed."""
    key = account_key(username)
    if key is None:
        return 0
    deleted, _ = LoginThrottle.objects.filter(scope=ACCOUNT, key=key).delete()
    return deleted


def clear_for_account(account):
    """Unlock `account` after its password was changed or reset. A stored
    name that is not canonical (written around the forms) cannot be signed in
    to, and its canonical form may be somebody else's name: nothing to clear."""
    if canonical_username(account.username) != account.username:
        return 0
    return clear_account_throttle(account.username)


def clear_source_throttle(ip):
    key = source_key(ip)
    if key is None:
        return 0
    deleted, _ = LoginThrottle.objects.filter(scope=SOURCE, key=key).delete()
    return deleted


def prune_cutoff(older_than=None):
    """Counters untouched since this time carry no state that still matters:
    their failure window, any lock and the lockout-escalation memory have all
    lapsed. Never less than two days, nor less than the longest of those
    periods plus an hour, whatever `older_than` asks for."""
    p = policy()
    floor = max(timedelta(days=2), p.lockout_reset + timedelta(hours=1),
                p.window + timedelta(hours=1), p.source_window + timedelta(hours=1))
    return now() - max(older_than or floor, floor)


def prune(older_than=None):
    """Delete eligible counters: untouched since prune_cutoff() and holding
    no lock that is still running. Idempotent; never touches LoginAttempt
    (the audit trail). Returns the number of rows deleted."""
    current = now()
    deleted, _ = LoginThrottle.objects.filter(updated_at__lt=prune_cutoff(older_than)).filter(
        Q(locked_until__isnull=True) | Q(locked_until__lte=current)
    ).delete()
    return deleted
