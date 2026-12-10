from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from assistant.embeddings import embeddings_configured
from assistant.indexing import index_post
from assistant.models import PostChunk
from assistant.tasks import enqueue_post_index
from blog.models import Post


class Command(BaseCommand):
    help = (
        "Bring the AI assistant's article index in line with published posts: "
        'index new or changed posts and remove chunks of unpublished ones. '
        'Unchanged chunks are skipped unless --all is given.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--all',
            action='store_true',
            dest='force_all',
            help='Re-embed every chunk, e.g. after changing the embedding model.',
        )
        parser.add_argument(
            '--post',
            type=int,
            action='append',
            dest='post_ids',
            metavar='ID',
            help='Only this post (repeatable).',
        )
        parser.add_argument(
            '--queue',
            action='store_true',
            help='Enqueue jobs for the worker instead of indexing in this process.',
        )

    def handle(self, *args, force_all=False, post_ids=None, queue=False, **options):
        if not embeddings_configured():
            raise CommandError('ASSISTANT_EMBEDDING_MODEL is not set; nothing to index with.')
        if queue and force_all:
            raise CommandError('--all runs in-process only; drop --queue.')

        if post_ids:
            ids = sorted(set(post_ids))
        else:
            # Published posts, plus any post that still has chunks but is no
            # longer published (or was removed outside the ORM's signals).
            ids = sorted(
                set(Post.objects.filter(is_published=True).values_list('id', flat=True))
                | set(PostChunk.objects.values_list('post_id', flat=True).distinct())
            )

        if queue:
            queued = sum(enqueue_post_index(pid) for pid in ids)
            self.stdout.write(self.style.SUCCESS(f'Queued {queued} of {len(ids)} posts.'))
            return

        actions = Counter()
        embedded = 0
        for pid in ids:
            result = index_post(pid, force=force_all)
            actions[result.action] += 1
            embedded += result.embedded
            if options['verbosity'] >= 2:
                self.stdout.write(f'post {pid}: {result.action} ({result.chunks} chunks)')

        summary = ', '.join(f'{count} {action}' for action, count in sorted(actions.items())) or 'no posts'
        self.stdout.write(self.style.SUCCESS(
            f'{summary}; {embedded} chunks embedded; {PostChunk.objects.count()} chunks in the index.'
        ))
