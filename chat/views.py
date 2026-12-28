import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.http import Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .models import CHAT_MESSAGE_MAX_CHARS, ChatSession
from core.security_events import DENIED, SUCCESS, emit

from .permissions import can_access_session, support_agent_required, visible_sessions
from .services import SUPPORT_GROUP, get_unread_count, notify_support, release_handoff

logger = logging.getLogger('chat')


# Longest history the JSON endpoint returns (newest kept). Bounded so one
# request cannot pull an arbitrarily long chat (consolidated brief C).
CHAT_HISTORY_LIMIT = 500


def _can_access_session(request, session):
    """The visitor the chat belongs to, the agent it is assigned to (or any
    agent while it is unassigned) and supervisors - chat.permissions."""
    allowed = can_access_session(request.user, session)
    if not allowed:
        emit("chat.access_denied", DENIED, request=request, chat_id=session.pk)
    return allowed


# ---------------------------------------------------------
# Visitor endpoints (used by the assistant widget after a handoff)
# ---------------------------------------------------------

@require_GET
def chat_messages(request, session_id):
    session = get_object_or_404(ChatSession, pk=session_id)

    if not _can_access_session(request, session):
        return HttpResponseForbidden()

    return JsonResponse({
        'session_id': session.id,
        'status': session.status,
        'messages': [
            {
                'sender_name': message.sender_name,
                'message': message.body,
                'is_staff_message': message.is_staff_message,
                'timestamp': message.created_at.isoformat(),
            }
            for message in reversed(list(session.messages.order_by('-created_at', '-id')[:CHAT_HISTORY_LIMIT]))
        ],
    })


@require_POST
def close_chat(request, session_id):
    session = get_object_or_404(ChatSession, pk=session_id)

    if not _can_access_session(request, session):
        return HttpResponseForbidden()

    session.status = 'closed'
    session.save(update_fields=['status', 'updated_at'])
    release_handoff(session)

    logger.info('Chat session #%s closed by user %s', session.id, request.user.pk)
    emit("chat.close", SUCCESS, request=request, chat_id=session.id)

    channel_layer = get_channel_layer()
    if channel_layer is not None:
        async_to_sync(channel_layer.group_send)(
            f'chat_{session.id}',
            {
                'type': 'chat.message',
                'session_id': session.id,
                'message': 'This chat has been closed.',
                'sender_name': 'System',
                'is_staff_message': True,
                'system': True,
                'timestamp': timezone.now().isoformat(),
            },
        )
        async_to_sync(channel_layer.group_send)(
            SUPPORT_GROUP,
            {'type': 'session.closed', 'session_id': session.id, 'agent_id': session.agent_id},
        )

    notify_support({'type': 'unread.count', 'count': get_unread_count()})

    return JsonResponse({'status': 'closed'})


# ---------------------------------------------------------
# Staff support dashboard
# ---------------------------------------------------------

@support_agent_required
def support_inbox(request):
    sessions = visible_sessions(
        request.user,
        ChatSession.objects
        .filter(status='open')
        .select_related('agent', 'visitor', 'conversation')
        .prefetch_related('messages'),
    )[:200]

    return render(
        request,
        'chat/support_inbox.html',
        {
            'sessions': sessions,
            'title': 'Support Inbox',
        }
    )


@support_agent_required
def support_chat_room(request, session_id):
    session = get_object_or_404(ChatSession, pk=session_id)
    if not _can_access_session(request, session):
        # Assigned to another agent: indistinguishable from a missing chat.
        raise Http404("No chat matches the given query.")
    # Not `messages`: that name belongs to django.contrib.messages, which
    # base.html renders as alert banners.
    chat_messages = session.messages.all()

    unread = chat_messages.filter(is_staff_message=False, is_read=False)
    if unread.exists():
        unread.update(is_read=True)
        notify_support({'type': 'unread.count', 'count': get_unread_count()})

    return render(
        request,
        'chat/support_room.html',
        {
            'session': session,
            'chat_messages': chat_messages,
            'assistant_transcript': _assistant_transcript(session),
            'chat_message_max_chars': CHAT_MESSAGE_MAX_CHARS,
            'title': f'Chat with {session.visitor_name}',
        }
    )


def _assistant_transcript(session):
    """The AI conversation that led to a handoff, oldest first, so the agent
    starts with context. Shown as escaped text (the raw markdown), never as
    the assistant's HTML."""
    if not session.conversation_id:
        return []
    from assistant.models import Message

    return list(
        Message.objects
        .filter(conversation_id=session.conversation_id, created_at__lte=session.created_at)
        .exclude(content='')
        .order_by('created_at', 'id')
        .only('role', 'content', 'status', 'created_at')
    )
