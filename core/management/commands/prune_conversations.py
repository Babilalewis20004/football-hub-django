"""Retention for private conversations: support chats and AI conversations.

    manage.py prune_conversations                       # report what would go
    manage.py prune_conversations --chat-days 180       # the same, for 180 days
    manage.py prune_conversations --chat-days 180 --apply

Off by default: CHAT_RETENTION_DAYS and ASSISTANT_RETENTION_DAYS are 0, and
nothing is deleted until the owner of the site chooses an age. An age is
counted from the last activity and is at least 30 days.

* ChatSession:  closed ones only, with their messages.
* Conversation: AI conversations with their messages, except those that a
                support chat still refers to (staff see them in the room).

What stays: usage and cost records (they hold no text and are not linked to
a conversation), account-security events, sign-in attempts, and anything a
reader deletes or keeps by themselves.

Like prune_audit_records it is run by the schema owner:

    docker compose run --rm ops python manage.py prune_conversations --apply

Deletes at most --limit of each per run, the oldest first, in short
transactions; a conversation somebody is writing in is left for the next run.
Prints counts only.
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from assistant.models import Conversation
from chat.models import ChatSession
from core.operators import operator_name, require_table_owner
from core.security_events import SUCCESS, emit

MIN_DAYS = 30
BATCH = 100


def _old_chats(days):
    return ChatSession.objects.filter(status='closed', updated_at__lt=timezone.now() - timedelta(days=days))


def _old_conversations(days):
    # A subquery, not a join: the rows are locked, and an outer join cannot be.
    chats = ChatSession.objects.filter(conversation=OuterRef('pk'))
    return Conversation.objects.filter(~Exists(chats), updated_at__lt=timezone.now() - timedelta(days=days))


class Command(BaseCommand):
    help = 'Delete closed support chats and AI conversations past their age (report only without --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--chat-days', type=int, default=None, help='0 = keep (default: CHAT_RETENTION_DAYS)')
        parser.add_argument('--assistant-days', type=int, default=None,
                            help='0 = keep (default: ASSISTANT_RETENTION_DAYS)')
        parser.add_argument('--limit', type=int, default=1000, help='at most this many of each per run')

    def handle(self, *args, apply=False, chat_days=None, assistant_days=None, limit=1000, **options):
        chat_days = settings.CHAT_RETENTION_DAYS if chat_days is None else chat_days
        assistant_days = settings.ASSISTANT_RETENTION_DAYS if assistant_days is None else assistant_days
        for name, value in (('chat-days', chat_days), ('assistant-days', assistant_days)):
            if value != 0 and value < MIN_DAYS:
                raise CommandError(f'--{name} must be 0 (keep everything) or at least {MIN_DAYS}')
        if limit < 1:
            raise CommandError('--limit must be at least 1')

        # Chats first: a conversation goes once no chat refers to it any more.
        wanted = [(name, find, days) for name, find, days in (
            ('chats', _old_chats, chat_days), ('conversations', _old_conversations, assistant_days),
        ) if days]
        if not wanted:
            self.stdout.write('Nothing is deleted: no age is set (CHAT_RETENTION_DAYS, ASSISTANT_RETENTION_DAYS).')
            return

        if apply:
            require_table_owner('prune_conversations', ChatSession, Conversation)
        counts = {}
        for name, find, days in wanted:
            counts[name] = self._delete(find(days), limit) if apply else find(days).count()
        if apply:
            emit('conversation.prune', SUCCESS, operator=operator_name(), **counts,
                 chat_days=chat_days, assistant_days=assistant_days)
        self.stdout.write(' '.join(f'{name}={count}' for name, count in counts.items()) + f' apply={apply}')

    def _delete(self, queryset, limit):
        """Delete up to `limit` rows of `queryset` with what belongs to them."""
        deleted = 0
        while deleted < limit:
            with transaction.atomic():
                # Locked, and the age checked again on the current row.
                ids = list(
                    queryset.select_for_update(skip_locked=True).order_by('updated_at')
                    .values_list('pk', flat=True)[:min(BATCH, limit - deleted)]
                )
                if not ids:
                    break
                queryset.model.objects.filter(pk__in=ids).delete()
            deleted += len(ids)
        return deleted
