"""Retire the human-only chat widget (assistant Phase 6).

Chats are now opened only by an assistant handoff, for logged-in users, so
the anonymous browser-session link is dropped. Chats still open from the old
widget can't be reached by their visitor any more (the widget and its
`start/` endpoint are gone), so they are closed rather than left in the
support inbox forever. Their history is kept.
"""
from django.db import migrations
from django.utils import timezone


def close_legacy_chats(apps, schema_editor):
    ChatSession = apps.get_model('chat', 'ChatSession')
    ChatSession.objects.filter(status='open', conversation__isnull=True).update(
        status='closed', updated_at=timezone.now(),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('chat', '0002_assistant_handoff'),
    ]

    operations = [
        # Reversing re-adds the column (empty) but doesn't reopen chats.
        migrations.RunPython(close_legacy_chats, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name='chatsession',
            name='session_key',
        ),
    ]
