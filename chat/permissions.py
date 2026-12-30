from functools import wraps

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q

from users.session_policy import session_user

from .models import SUPPORT_ROLES, ChatSession


def is_support_agent(user):
    return user.is_authenticated and user.is_active and user.role in SUPPORT_ROLES


# --- object-level chat authorization (consolidated brief F, Stage 12-E) ------
#
# Deny by default. With CHAT_SUPPORT_SCOPE="assigned" (the default):
#
#   visitor      their own chats only;
#   agent        the chats assigned to them. A chat nobody has yet is listed
#                with a short preview; its messages, and the conversation with
#                the assistant behind it, can be read only after claiming it
#                (an explicit POST, chat.views.claim_chat);
#   supervisor   (role "admin" or superuser) every chat. Looking into one that
#                is not theirs is recorded as chat.supervisor_view.
#
# CHAT_SUPPORT_SCOPE="all" gives every agent access to every chat.

def support_scope():
    scope = getattr(settings, "CHAT_SUPPORT_SCOPE", "assigned")
    return scope if scope in ("assigned", "all") else "assigned"


def is_supervisor(user):
    return bool(is_support_agent(user) and (user.is_superuser or user.role == "admin"))


def sees_all_chats(user):
    return is_supervisor(user) or (is_support_agent(user) and support_scope() == "all")


def can_access_session(user, session):
    """Read the whole chat, take part in it and close it."""
    if not (user.is_authenticated and user.is_active):
        return False
    if session.visitor_id is not None and session.visitor_id == user.pk:
        return True
    if not is_support_agent(user):
        return False
    return sees_all_chats(user) or session.agent_id == user.pk


def may_claim(user, session):
    """An agent may take an open chat that nobody has, except their own
    request for help."""
    return bool(
        is_support_agent(user)
        and session.status == "open"
        and session.agent_id is None
        and session.visitor_id != user.pk
    )


def claim_session(session_id, user):
    """Assign the chat to `user` under the conditions of may_claim. One
    conditional UPDATE, so of two agents only one gets it. True if this call
    assigned it."""
    return bool(
        ChatSession.objects
        .filter(pk=session_id, agent__isnull=True, status="open")
        .exclude(visitor=user)
        .update(agent=user)
    )


def may_mark_read(user, session):
    """Whose reading counts: the agent the chat is assigned to. A supervisor
    who looks in must not clear that agent's unread messages."""
    if not is_support_agent(user) or session.visitor_id == user.pk:
        return False
    return session.agent_id == user.pk or support_scope() == "all"


def visible_sessions(user, queryset):
    """The inbox: the chats this support user may list (chats they could
    claim included, so this is wider than can_access_session)."""
    if sees_all_chats(user):
        return queryset
    return queryset.filter(Q(agent__isnull=True) | Q(agent_id=user.pk))


def may_receive_event(user, event):
    """Inbox broadcasts carry the chat's agent_id; an agent receives events
    for unassigned chats and their own, supervisors receive all."""
    if sees_all_chats(user):
        return True
    return event.get("agent_id") in (None, user.pk)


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
