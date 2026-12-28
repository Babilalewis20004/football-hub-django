"""RFR-1: pseudonymous account id on usage events (IR-06; filled by core
0003) and one adjustment event per reservation (IR-03). Additive."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('assistant', '0004_usage_reservations_chunk_revision'),
    ]

    operations = [
        migrations.AddField(
            model_name='usageevent',
            name='user_uid',
            field=models.BigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='usageevent',
            name='adjusts_reservation',
            field=models.UUIDField(blank=True, null=True, unique=True),
        ),
        migrations.AlterField(
            model_name='usageevent',
            name='outcome',
            field=models.CharField(blank=True, choices=[('', 'Unrecorded (before reservations)'), ('complete', 'Complete'), ('cancelled', 'Cancelled'), ('error', 'Error'), ('blocked', 'Blocked by output guardrail'), ('expired', 'Reservation expired (charged at the reserved amount)'), ('adjusted', 'Usage reported after an estimate, above it')], default='', max_length=10),
        ),
    ]
