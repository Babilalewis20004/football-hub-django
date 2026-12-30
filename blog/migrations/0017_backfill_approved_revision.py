from django.db import migrations
from django.db.models import F, Q


def bind_existing_approvals(apps, schema_editor):
    """Posts approved or published before revision binding existed: their
    approval is taken to cover their current (first tracked) revision, so
    publishing and the "unreviewed changes" badge behave as before. Who
    approved and when is unknown and stays empty. Drafts and posts in
    review are left unapproved."""
    Post = apps.get_model('blog', 'Post')
    Post.objects.filter(
        Q(is_approved=True) | Q(is_published=True) | Q(status__in=('approved', 'published')),
        approved_revision__isnull=True,
    ).update(approved_revision=F('revision'))


class Migration(migrations.Migration):

    dependencies = [
        ('blog', '0016_post_revision_binding'),
    ]

    operations = [
        # Reverse is a no-op: 0016's reverse drops the column.
        migrations.RunPython(bind_existing_approvals, migrations.RunPython.noop),
    ]
