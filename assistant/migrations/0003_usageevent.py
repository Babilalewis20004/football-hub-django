import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models
from django.db.models import Q

BACKFILL_BATCH = 1000


def backfill_from_messages(apps, schema_editor):
    """One ledger row per assistant reply that recorded any usage, so the
    current day's budgets and the current month's spend carry over."""
    Message = apps.get_model('assistant', 'Message')
    UsageEvent = apps.get_model('assistant', 'UsageEvent')

    replies = (
        Message.objects.filter(role='assistant')
        .filter(Q(input_tokens__gt=0) | Q(output_tokens__gt=0) | Q(cost_usd__gt=0))
        .values_list('conversation__user_id', 'model', 'input_tokens', 'output_tokens', 'cost_usd', 'created_at')
        .order_by('pk')
    )
    batch = []
    for user_id, model, input_tokens, output_tokens, cost_usd, created_at in replies.iterator(chunk_size=BACKFILL_BATCH):
        batch.append(UsageEvent(
            user_id=user_id, kind='turn', model=model, input_tokens=input_tokens,
            output_tokens=output_tokens, cost_usd=cost_usd, created_at=created_at,
        ))
        if len(batch) >= BACKFILL_BATCH:
            UsageEvent.objects.bulk_create(batch)
            batch = []
    if batch:
        UsageEvent.objects.bulk_create(batch)


class Migration(migrations.Migration):

    dependencies = [
        ('assistant', '0002_conversations'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='UsageEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(choices=[('turn', 'Assistant turn'), ('summary', 'Conversation summary')], max_length=10)),
                ('model', models.CharField(blank=True, max_length=200)),
                ('input_tokens', models.PositiveIntegerField(default=0)),
                ('output_tokens', models.PositiveIntegerField(default=0)),
                ('cost_usd', models.DecimalField(decimal_places=6, default=0, max_digits=12)),
                ('created_at', models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ('user', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
                'indexes': [models.Index(fields=['user', 'created_at'], name='assistant_usage_user_time')],
            },
        ),
        migrations.RunPython(backfill_from_messages, migrations.RunPython.noop),
    ]
