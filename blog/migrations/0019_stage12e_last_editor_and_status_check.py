"""Stage 12-E, E3: who made the current revision (OBS-05), and a constraint
that `is_published` and `status` agree (R-09; see 0018).

`last_edited_by` starts empty: who made the existing revisions is unknown.
"""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('blog', '0018_stage12e_align_status'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='post',
            name='last_edited_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddConstraint(
            model_name='post',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('is_published', True), ('status', 'published')), models.Q(('is_published', False), models.Q(('status', 'published'), _negated=True)), _connector='OR'), name='blog_post_published_status'),
        ),
    ]
