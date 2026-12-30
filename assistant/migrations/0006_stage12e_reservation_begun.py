"""Stage 12-E (R-08): when a reserved call began, so that a reply that never
starts costs nothing. Additive; code from before this migration ignores it."""
from django.db import migrations, models
from django.db.models import F


def calls_under_way_have_begun(apps, schema_editor):
    apps.get_model('assistant', 'UsageReservation').objects.using(schema_editor.connection.alias).filter(
        state='active', begun_at=None,
    ).update(begun_at=F('created_at'))


class Migration(migrations.Migration):

    dependencies = [
        ('assistant', '0005_usage_attribution_and_adjustments'),
    ]

    operations = [
        migrations.AddField(
            model_name='usagereservation',
            name='begun_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(calls_under_way_have_begun, migrations.RunPython.noop),
    ]
