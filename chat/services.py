import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import connection, transaction

from .models import ChatMessage, ChatSession

logger = logging.getLogger('chat')

SUPPORT_GROUP = 'support_agents'
HANDOFF_REASON_MAX = 500
DEFAULT_HANDOFF_MESSAGE = "I'd like to talk to a person, please."


def get_unread_count():
    return ChatMessage.objects.filter(
        is_staff_message=False,
        is_read=False,
        session__status='open',
    ).count()


def notify_support(payload):
    channel_layer = get_channel_layer()
    if channel_layer is not None:
        async_to_sync(channel_layer.group_send)(SUPPORT_GROUP, payload)


def open_handoff(conversation):
    """The conversation's open human-support session, if any."""
    return conversation.handoffs.filter(status='open').order_by('-created_at').first()


class HandoffLimitReached(Exception):
    """The account has opened its daily number of support chats."""


def _lock_handoffs(user_id):
    """One handoff at a time per account, across all its conversations, until
    the transaction ends. Taken before the conversation row lock."""
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', [f'fh-handoff:{user_id}'])


def create_handoff(conversation, *, reason='', daily_limit=None):
    """Hand an assistant conversation to the support team.

    Creates a ChatSession linked to the conversation (its first message is
    the visitor's reason), marks the conversation escalated and tells the
    support inbox. Idempotent: while a handoff is open it is returned as is.
    With `daily_limit`, raises HandoffLimitReached once the account has opened
    that many support chats today (UTC); the count and the creation happen
    under one per-account lock, so parallel requests cannot pass it (R-11).
    Returns (session, created).
    """
    from assistant.models import Conversation  # chat must not import assistant at load time

    user = conversation.user
    reason = ' '.join((reason or '').split())[:HANDOFF_REASON_MAX] or DEFAULT_HANDOFF_MESSAGE

    with transaction.atomic():
        _lock_handoffs(user.pk)
        conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
        existing = open_handoff(conversation)
        if existing is not None:
            if conversation.status != Conversation.STATUS_ESCALATED:
                conversation.status = Conversation.STATUS_ESCALATED
                conversation.save(update_fields=['status', 'updated_at'])
            return existing, False
        if daily_limit is not None:
            from assistant.guardrails import handoffs_today

            if handoffs_today(user.pk) >= daily_limit:
                raise HandoffLimitReached

        visitor_name = (user.get_full_name() or user.username)[:100]
        session = ChatSession.objects.create(
            visitor=user,
            visitor_name=visitor_name,
            conversation=conversation,
        )
        ChatMessage.objects.create(
            session=session,
            sender=user,
            sender_name=user.username,
            is_staff_message=False,
            body=reason,
        )
        conversation.status = Conversation.STATUS_ESCALATED
        conversation.save(update_fields=['status', 'updated_at'])

        def announce():
            notify_support({
                'type': 'handoff.requested',
                'session_id': session.id,
                'agent_id': None,
                'visitor_name': session.visitor_name,
                'reason': reason,
                'created_at': session.created_at.isoformat(),
            })
            notify_support({'type': 'unread.count', 'count': get_unread_count()})

        transaction.on_commit(announce)

    logger.info('Assistant conversation %s handed to support as chat #%s', conversation.pk, session.id)
    return session, True


def release_handoff(session):
    """A handoff chat was closed: the visitor goes back to the assistant."""
    if not session.conversation_id:
        return
    from assistant.models import Conversation

    Conversation.objects.filter(
        pk=session.conversation_id, status=Conversation.STATUS_ESCALATED,
    ).exclude(handoffs__status='open').update(status=Conversation.STATUS_ACTIVE)
