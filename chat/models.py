from django.conf import settings
from django.db import models

SUPPORT_ROLES = ('admin', 'editor')

# Longest chat message accepted over the socket. Above the assistant
# widget's own input cap (ASSISTANT_MAX_INPUT_CHARS, 2000 by default), which
# visitors type into after a handoff; the staff room input uses this value.
CHAT_MESSAGE_MAX_CHARS = 4000


class ChatSession(models.Model):
    """A live chat between a visitor and the support team. Opened only by
    an AI assistant handoff (chat.services.create_handoff), so the visitor
    is always a logged-in user. `visitor` is nulled if they delete their
    account; `visitor_name` keeps the inbox readable."""

    STATUS_CHOICES = [
        ('open', 'Open'),
        ('closed', 'Closed'),
    ]

    visitor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='chat_sessions',
    )
    visitor_name = models.CharField(max_length=100)

    # The assistant conversation that was handed to staff; the support room
    # shows its transcript for context. Null only for chats from the retired
    # human-only widget (before Phase 6) or if the conversation was deleted.
    conversation = models.ForeignKey(
        'assistant.Conversation',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='handoffs',
    )

    agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_chats',
    )

    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default='open',
        db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f'Chat #{self.pk} with {self.visitor_name}'


class ChatMessage(models.Model):
    session = models.ForeignKey(
        ChatSession,
        on_delete=models.CASCADE,
        related_name='messages',
    )

    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    sender_name = models.CharField(max_length=100)
    is_staff_message = models.BooleanField(default=False)

    body = models.TextField()

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_read = models.BooleanField(default=False)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f'{self.sender_name}: {self.body[:30]}'
