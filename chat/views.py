import logging

from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Left
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_safe

from core.security_events import DENIED, SUCCESS, emit

from .models import CHAT_MESSAGE_MAX_CHARS, ChatMessage, ChatSession
from .permissions import (
    can_access_session,
    claim_session,
    may_claim,
    may_mark_read,
    support_agent_required,
    visible_sessions,
)
from .services import PREVIEW_CHARS, broadcast, for_visitor, notify_support, release_handoff, room_group

logger = logging.getLogger('chat')


# Longest history one page or response holds (newest kept). Bounded so one
# request cannot pull an arbitrarily long chat (consolidated brief C).
CHAT_HISTORY_LIMIT = 500

# Open chats listed in the support inbox, most recently active first.
INBOX_LIMIT = 200


def _hidden(request, session):
    """The answer for a chat this user may not see: the 404 a chat that does
    not exist gives, so the numbers of other people's chats cannot be probed.
    The attempt is recorded."""
    emit("chat.access_denied", DENIED, request=request, chat_id=session.pk)
    return Http404(f'No {ChatSession._meta.object_name} matches the given query.')


def _session_or_404(request, session_id):
    """The chat, for its visitor, the agent it is assigned to and supervisors
    (chat.permissions.can_access_session)."""
    session = get_object_or_404(ChatSession, pk=session_id)
    if not can_access_session(request.user, session):
        raise _hidden(request, session)
    return session


def _record_supervisor(request, session):
    """Reading a chat that is neither one's own nor assigned to one."""
    if request.user.pk not in (session.visitor_id, session.agent_id):
        emit("chat.supervisor_view", SUCCESS, request=request, chat_id=session.pk)


def _history(session):
    """The newest CHAT_HISTORY_LIMIT messages, oldest first."""
    return list(reversed(session.messages.order_by('-created_at', '-id')[:CHAT_HISTORY_LIMIT]))


# ---------------------------------------------------------
# Visitor endpoints (used by the assistant widget after a handoff)
# ---------------------------------------------------------

@require_GET
def chat_messages(request, session_id):
    session = _session_or_404(request, session_id)
    _record_supervisor(request, session)

    messages = [
        {
            'sender_name': message.sender_name,
            'message': message.body,
            'is_staff_message': message.is_staff_message,
            'timestamp': message.created_at.isoformat(),
        }
        for message in _history(session)
    ]
    if request.user.pk == session.visitor_id:
        messages = [for_visitor(message) for message in messages]

    return JsonResponse({
        'session_id': session.id,
        'status': session.status,
        'messages': messages,
    })


@require_POST
def close_chat(request, session_id):
    session = _session_or_404(request, session_id)

    with transaction.atomic():
        # Conditional, so closing twice (two tabs, both sides at once)
        # announces it once and never touches a chat that is already closed.
        closed = (
            ChatSession.objects
            .filter(pk=session.pk, status='open')
            .update(status='closed', updated_at=timezone.now())
        )
        if closed:
            release_handoff(session)

    if closed:
        logger.info('Chat session #%s closed by user %s', session.id, request.user.pk)
        emit("chat.close", SUCCESS, request=request, chat_id=session.id)
        broadcast(room_group(session.id), {
            'type': 'chat.message',
            'session_id': session.id,
            'message': 'This chat has been closed.',
            'sender_name': 'System',
            'is_staff_message': True,
            'system': True,
            'timestamp': timezone.now().isoformat(),
        })
        notify_support({'type': 'session.closed', 'session_id': session.id, 'agent_id': session.agent_id})
        notify_support({'type': 'unread.count'})

    return JsonResponse({'status': 'closed'})


# ---------------------------------------------------------
# Staff support dashboard
# ---------------------------------------------------------

@support_agent_required
@require_safe
def support_inbox(request):
    # The last message only, and only its beginning: agents list chats that
    # nobody has claimed yet, and may not read those in full.
    last = ChatMessage.objects.filter(session=OuterRef('pk')).order_by('-created_at', '-id')
    sessions = (
        visible_sessions(request.user, ChatSession.objects.filter(status='open'))
        .select_related('agent')
        .annotate(
            last_sender=Subquery(last.values('sender_name')[:1]),
            last_preview=Subquery(last.values(start=Left('body', PREVIEW_CHARS))[:1]),
        )
    )[:INBOX_LIMIT]

    return render(
        request,
        'chat/support_inbox.html',
        {
            'sessions': sessions,
            'title': 'Support Inbox',
        }
    )


@support_agent_required
@require_safe
def support_chat_room(request, session_id):
    """Opening the page changes nothing: claiming the chat and marking its
    messages as read are POST requests of their own."""
    session = get_object_or_404(ChatSession, pk=session_id)
    if not can_access_session(request.user, session):
        if not may_claim(request.user, session):
            raise _hidden(request, session)
        latest = session.messages.order_by('-created_at', '-id').first()
        return render(request, 'chat/support_claim.html', {
            'session': session,
            'preview': latest.body[:PREVIEW_CHARS] if latest else '',
            'title': f'Chat with {session.visitor_name}',
        })
    _record_supervisor(request, session)

    return render(
        request,
        'chat/support_room.html',
        {
            'session': session,
            # Not `messages`: that name belongs to django.contrib.messages,
            # which base.html renders as alert banners.
            'chat_messages': _history(session),
            'assistant_transcript': _assistant_transcript(session),
            'chat_message_max_chars': CHAT_MESSAGE_MAX_CHARS,
            'may_claim': may_claim(request.user, session),
            'title': f'Chat with {session.visitor_name}',
        }
    )


@support_agent_required
@require_POST
def claim_chat(request, session_id):
    """Take a chat nobody has. Of two agents only one gets it; the other is
    answered as for any chat of another agent."""
    session = get_object_or_404(ChatSession, pk=session_id)
    if claim_session(session.pk, request.user):
        logger.info('Chat session #%s claimed by user %s', session.id, request.user.pk)
        emit("chat.claim", SUCCESS, request=request, chat_id=session.pk)
        notify_support({'type': 'session.claimed', 'session_id': session.pk, 'agent_id': request.user.pk})
        notify_support({'type': 'unread.count'})
    else:
        session.refresh_from_db()
        if not can_access_session(request.user, session):
            raise _hidden(request, session)
    return redirect('support_chat_room', session_id=session.pk)


@support_agent_required
@require_POST
def mark_read(request, session_id):
    """Sent by the support room while an agent has it in view."""
    session = _session_or_404(request, session_id)
    marked = 0
    if may_mark_read(request.user, session):
        marked = session.messages.filter(is_staff_message=False, is_read=False).update(is_read=True)
    if marked:
        notify_support({'type': 'unread.count'})
    return JsonResponse({'marked': marked})


def _assistant_transcript(session):
    """The AI conversation that led to a handoff, oldest first, so the agent
    starts with context (its newest CHAT_HISTORY_LIMIT messages). Shown as
    escaped text (the raw markdown), never as the assistant's HTML."""
    if not session.conversation_id:
        return []
    from assistant.models import Message

    return list(reversed(
        Message.objects
        .filter(conversation_id=session.conversation_id, created_at__lte=session.created_at)
        .exclude(content='')
        .order_by('-created_at', '-id')
        .only('role', 'content', 'status', 'created_at')[:CHAT_HISTORY_LIMIT]
    ))
