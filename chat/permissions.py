from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied

from users.session_policy import session_user

from .models import SUPPORT_ROLES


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

    Channels never runs Django middleware, so the rules every HTTP request
    gets from AuthenticationMiddleware, SessionInactivityTimeoutMiddleware
    and TwoFactorEnforcementMiddleware are applied from the shared policy in
    users.session_policy, against a fresh read of the session rather than
    the copy loaded when the socket opened.

    A check is not activity: only a valid inbound message refreshes the
    session (users.session_policy.touch_activity), so an open socket, an
    idle one or one that only receives broadcasts never keeps a session
    alive.
    """
    return session_user(session_key)
