"""
Session authorization policy shared by HTTP requests and WebSockets (TM-02).

Django middleware enforces the session rules for every HTTP request:
AuthenticationMiddleware (session exists and is unexpired, user active,
password hash unchanged), SessionInactivityTimeoutMiddleware and
TwoFactorEnforcementMiddleware. Channels never runs that middleware, so a
WebSocket consumer asks this module instead, against a fresh read of the
session row rather than the copy loaded when the socket opened.

The rules themselves live here once (`idle_expired`, and the 2FA gate in
users.twofactor), so the two transports cannot drift apart.

Revocation reaches open sockets two ways:

* immediately, by a channel-layer event to the socket's session group or
  user group when a session is deleted (logout, single-session eviction,
  timeout, password change through cycle_key) or when a user's password,
  active flag, role or 2FA devices change (see users.signals);
* within WEBSOCKET_REVALIDATE_SECONDS otherwise, because every consumer
  re-runs the check on that interval and before forwarding a broadcast once
  its last check is older than that. This also covers changes the signals
  cannot see (queryset .update(), a lost channel-layer event).

Only a valid inbound message counts as socket activity (`touch_activity`):
connecting, idling and receiving broadcasts never extend a session.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from importlib import import_module
from types import SimpleNamespace

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import SESSION_KEY, get_user
from django.contrib.sessions.exceptions import SessionInterrupted
from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .twofactor import session_passes_two_factor

logger = logging.getLogger("security")

LAST_ACTIVITY_SESSION_KEY = "last_activity"
SESSION_INACTIVITY_TIMEOUT = getattr(settings, "SESSION_INACTIVITY_TIMEOUT", 300)

# How often a live socket may write its activity stamp back to the session
# row. Kept well inside SESSION_INACTIVITY_TIMEOUT.
SOCKET_ACTIVITY_REFRESH_SECONDS = 60

# Only database-backed sessions can be updated atomically in place (see
# touch_activity). With any other engine sockets never extend a session:
# the safe direction to fail. users.session_store is the database backend
# with a monotonic activity stamp.
_DB_SESSION_ENGINES = frozenset({
    "django.contrib.sessions.backends.db",
    "users.session_store",
})

# A revocation event must never hang a logout or a password change when the
# channel layer is unreachable.
BROADCAST_TIMEOUT_SECONDS = 2

REVOKE_EVENT = "auth.revoke"
REVALIDATE_EVENT = "auth.revalidate"


def now_ts():
    """Current time as a POSIX timestamp. The single clock for this policy,
    so tests can control it."""
    return timezone.now().timestamp()


def revalidate_interval():
    """Seconds between a socket's background re-checks, and the longest a
    socket may forward broadcasts on the strength of an earlier check."""
    return getattr(settings, "WEBSOCKET_REVALIDATE_SECONDS", 30)


def idle_expired(session, now=None):
    """Whether `session` has been idle past SESSION_INACTIVITY_TIMEOUT. The
    rule SessionInactivityTimeoutMiddleware applies to HTTP requests."""
    last_activity = session.get(LAST_ACTIVITY_SESSION_KEY)
    if last_activity is None:
        return False
    current = now_ts() if now is None else now
    return current - last_activity > SESSION_INACTIVITY_TIMEOUT


def _session_store(session_key):
    return import_module(settings.SESSION_ENGINE).SessionStore(session_key)


def session_user(session_key, now=None):
    """
    The user the session `session_key` may act as right now, or None.

    Never writes activity: reading the policy is not activity. An idle
    session is ended (flushed), as the HTTP middleware's logout() does.
    """
    if not session_key:
        return None

    store = _session_store(session_key)
    # The lookup AuthenticationMiddleware uses: a missing or expired session,
    # an inactive user or a stale password hash gives AnonymousUser.
    try:
        user = get_user(SimpleNamespace(session=store))
    except SessionInterrupted:  # signed out while the lookup rotated its key
        return None
    if not user.is_authenticated:
        return None

    if idle_expired(store, now):
        store.flush()
        return None

    if not session_passes_two_factor(user, store):
        return None

    return user


def touch_activity(session_key, user, now=None):
    """
    Record socket activity for `user` in session `session_key`: the socket
    counterpart of the HTTP middleware's activity stamp.

    Concurrency-safe. The row is re-read under a row lock and written back
    in the same transaction, so a concurrent HTTP write to the session is
    never overwritten with stale data. The write is an UPDATE, never an
    INSERT, so a session deleted meanwhile is never recreated. The stamp
    only moves forwards: an earlier `now` than the stored one is a no-op.

    Returns True when the session is still live and owned by `user`.
    """
    if settings.SESSION_ENGINE not in _DB_SESSION_ENGINES or not session_key:
        return False

    current = now_ts() if now is None else now
    current_dt = datetime.fromtimestamp(current, tz=dt_timezone.utc)
    store = _session_store(session_key)

    with transaction.atomic():
        row = (
            Session.objects.select_for_update()
            .filter(session_key=session_key, expire_date__gt=current_dt)
            .first()
        )
        if row is None:
            return False
        data = store.decode(row.session_data)
        if data.get(SESSION_KEY) != str(user.pk):
            return False

        last_activity = data.get(LAST_ACTIVITY_SESSION_KEY)
        if last_activity is not None and current - last_activity < SOCKET_ACTIVITY_REFRESH_SECONDS:
            return True  # recent enough (or newer than `now`): never move it back

        data[LAST_ACTIVITY_SESSION_KEY] = current
        store._session_cache = data
        expire_date = current_dt + timedelta(seconds=store.get_expiry_age())
        updated = Session.objects.filter(session_key=session_key).update(
            session_data=store.encode(data), expire_date=expire_date,
        )
    return updated == 1


def session_group(session_key):
    """Channel-layer group of every socket opened with this session. Keyed
    on an HMAC, so the session key never appears in Redis."""
    digest = salted_hmac(
        "users.session_policy.session_group", session_key, algorithm="sha256",
    ).hexdigest()
    return f"fh-session.{digest[:32]}"


def user_group(user_pk):
    return f"fh-user.{user_pk}"


def _broadcast(group, event_type):
    from channels.layers import get_channel_layer

    layer = get_channel_layer()
    if layer is None:
        return

    async def send():
        await asyncio.wait_for(
            layer.group_send(group, {"type": event_type}), BROADCAST_TIMEOUT_SECONDS,
        )

    try:
        async_to_sync(send)()
    except Exception as exc:  # the periodic re-check is the fallback
        logger.warning(
            "Socket revocation event could not be sent (%s); open sockets "
            "fall back to re-checking within %ss",
            type(exc).__name__,
            revalidate_interval(),
        )


def _after_commit(callback):
    transaction.on_commit(callback, robust=True)


def notify_sessions_revoked(session_keys):
    """Close every socket opened with one of these (deleted) sessions."""
    keys = [key for key in session_keys if key]
    if not keys:
        return

    def send():
        for key in keys:
            _broadcast(session_group(key), REVOKE_EVENT)

    _after_commit(send)


def notify_user_changed(user_pk):
    """Make every socket of this user re-check the policy now."""
    if user_pk is None:
        return
    _after_commit(lambda: _broadcast(user_group(user_pk), REVALIDATE_EVENT))
