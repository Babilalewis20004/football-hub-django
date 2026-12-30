"""Stage 12-E, E3: `status` says what visitors already see (R-09).

`is_published` decides whether visitors see a post, `status` what the
dashboards show and which transitions are possible. Nothing kept the two in
step: a post published before `status` existed (migration 0013) is live but
still labelled "draft". Here the label is corrected; the next migration adds
the constraint that keeps them together, in its own transaction because
PostgreSQL may refuse to alter a table that the same one has just updated.

No post becomes visible or hidden by this, and no text, date or approval is
changed. Reversing leaves the corrected labels: they describe the same posts.
"""
from django.db import migrations


def align_status(apps, schema_editor):
    Post = apps.get_model('blog', 'Post')
    Post.objects.filter(is_published=True).exclude(status='published').update(status='published')
    # Hidden but labelled as live: an editor has to decide again.
    Post.objects.filter(is_published=False, status='published').update(status='in_review')


class Migration(migrations.Migration):

    dependencies = [
        ('blog', '0017_backfill_approved_revision'),
    ]

    operations = [
        migrations.RunPython(align_status, migrations.RunPython.noop),
    ]
