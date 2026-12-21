from functools import wraps
from importlib import import_module
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user
from django.contrib.auth.decorators import login_required
from django.contrib.sessions.backends.base import UpdateError
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from users.middleware import LAST_ACTIVITY_SESSION_KEY, SESSION_INACTIVITY_TIMEOUT
from users.twofactor import session_passes_two_factor

from .models import SUPPORT_ROLES

# How often a live socket may refresh its session's activity stamp. Each
# refresh rewrites the whole session row, so this keeps that rare (and the
# window for racing a concurrent HTTP save of the same session small)
# while still comfortably inside SESSION_INACTIVITY_TIMEOUT.
SOCKET_ACTIVITY_REFRESH_SECONDS = 60


def is_support_agent(user):
    return user.is_authenticated and user.role in SUPPORT_ROLES


def support_agent_required(view_func):
    @login_required
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not is_support_agent(request.user):
            raise PermissionDenied
        return view_func(request, *args, **kwargs)

    return wrapped


def socket_session_user(session_key):
    """
    The user a WebSocket may act as right now, or None.

    Channels never runs Django middleware, so the checks every HTTP request
    gets from AuthenticationMiddleware, SessionInactivityTimeoutMiddleware
    and TwoFactorEnforcementMiddleware are re-applied here, against a fresh
    read of the session rather than the copy loaded when the socket opened.
    That way a logout, a single-session eviction, a password change or a
    role change elsewhere takes effect on the socket's next check.

    A passing check counts as activity, like an HTTP request does, so an
    agent typing in a chat is not timed out for not loading pages.
    """
    if not session_key:
        return None

    store = import_module(settings.SESSION_ENGINE).SessionStore(session_key)
    # Same lookup AuthenticationMiddleware uses: missing or expired session,
    # inactive user or stale password hash -> AnonymousUser.
    user = get_user(SimpleNamespace(session=store))
    if not user.is_authenticated:
        return None

    now = timezone.now().timestamp()
    last_activity = store.get(LAST_ACTIVITY_SESSION_KEY)
    if last_activity is not None and now - last_activity > SESSION_INACTIVITY_TIMEOUT:
        store.flush()  # what the HTTP middleware's logout() does
        return None

    if not session_passes_two_factor(user, store):
        return None

    if last_activity is None or now - last_activity >= SOCKET_ACTIVITY_REFRESH_SECONDS:
        store[LAST_ACTIVITY_SESSION_KEY] = now
        try:
            store.save()
        except UpdateError:  # session deleted since it was read
            return None

    return user
