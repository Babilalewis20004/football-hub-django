from django.db import migrations, models


class Migration(migrations.Migration):
    """Two more outbox states (core.models.OutboxEvent). Choices only: the
    column does not change, so older code runs on it. It treats events in a
    new state as finished."""

    dependencies = [
        ('core', '0004_login_evidence_and_account_ids'),
    ]

    operations = [
        migrations.AlterField(
            model_name='outboxevent',
            name='state',
            field=models.CharField(
                choices=[
                    ('pending', 'Pending'),
                    ('delivering', 'Delivering'),
                    ('delivered', 'Delivered'),
                    ('skipped', 'Skipped (no longer applicable)'),
                    ('failed', 'Failed (attempts exhausted)'),
                    ('unclear', 'Unclear (may have arrived)'),
                    ('settled', 'Settled by an operator'),
                ],
                db_index=True, default='pending', max_length=12,
            ),
        ),
    ]
