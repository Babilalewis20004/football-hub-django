from unittest import mock

from django.test import TestCase, override_settings
from redis.exceptions import ConnectionError as RedisConnectionError

from assistant.indexing import index_post
from assistant.tasks import enqueue_post_index, index_post_job
from blog.models import Post

from .helpers import FakeEmbedder, make_author, make_category, make_post, words

CONFIGURED = override_settings(ASSISTANT_EMBEDDING_MODEL='test:fake')


class PostSaveSignalTests(TestCase):
    def setUp(self):
        self.author = make_author()
        self.category = make_category()

    def test_does_nothing_without_an_embedding_model(self):
        with mock.patch('assistant.signals.enqueue_post_index') as enqueue, \
                self.captureOnCommitCallbacks(execute=True) as callbacks:
            make_post(self.author, self.category, title='Match report', content='Report.')

        self.assertEqual(callbacks, [])
        enqueue.assert_not_called()

    @CONFIGURED
    def test_published_post_is_queued_after_commit(self):
        with mock.patch('assistant.signals.enqueue_post_index') as enqueue, \
                self.captureOnCommitCallbacks(execute=True):
            post = make_post(self.author, self.category, title='Match report', content='Report.')

        enqueue.assert_called_once_with(post.id)

    @CONFIGURED
    def test_draft_with_nothing_indexed_is_not_queued(self):
        with mock.patch('assistant.signals.enqueue_post_index') as enqueue, \
                self.captureOnCommitCallbacks(execute=True):
            make_post(self.author, self.category, title='Draft', content='Notes.', published=False)

        enqueue.assert_not_called()

    @CONFIGURED
    def test_unpublishing_an_indexed_post_is_queued_for_removal(self):
        post = make_post(self.author, self.category, title='Match report', content=words(20))
        index_post(post.id, embedder=FakeEmbedder())

        with mock.patch('assistant.signals.enqueue_post_index') as enqueue, \
                self.captureOnCommitCallbacks(execute=True):
            post.is_published = False
            post.save()

        enqueue.assert_called_once_with(post.id)


class EnqueueTests(TestCase):
    def test_not_configured_queues_nothing(self):
        with mock.patch('core.jobs.get_queue') as get_queue:
            self.assertFalse(enqueue_post_index(1))
        get_queue.assert_not_called()

    @CONFIGURED
    def test_queues_the_index_job_with_retries(self):
        with mock.patch('core.jobs.get_queue') as get_queue:
            self.assertTrue(enqueue_post_index(42))

        # Brief D: the JSON, allowlisted queue (core.jobs), by dotted path -
        # was django_rq.get_queue('default') with the function object.
        get_queue.assert_called_once_with()
        args, kwargs = get_queue.return_value.enqueue.call_args
        self.assertEqual(args, ('assistant.tasks.index_post_job', 42))
        self.assertEqual(kwargs['retry'].max, 3)

    @CONFIGURED
    def test_redis_outage_is_logged_not_raised(self):
        with mock.patch('core.jobs.get_queue', side_effect=RedisConnectionError('down')), \
                self.assertLogs('assistant', level='ERROR') as logs:
            self.assertFalse(enqueue_post_index(42))

        self.assertIn('post 42', logs.output[0])

    @CONFIGURED
    def test_redis_outage_does_not_break_publishing(self):
        author, category = make_author(), make_category()
        with mock.patch('core.jobs.get_queue', side_effect=RedisConnectionError('down')), \
                self.assertLogs('assistant', level='ERROR'), \
                self.captureOnCommitCallbacks(execute=True):
            post = make_post(author, category, title='Match report', content='Report.')

        self.assertTrue(Post.objects.filter(pk=post.pk, is_published=True).exists())

    def test_job_indexes_the_post(self):
        author, category = make_author(), make_category()
        post = make_post(author, category, title='Match report', content=words(20))

        with mock.patch('assistant.indexing.get_embedder', return_value=FakeEmbedder()):
            self.assertEqual(index_post_job(post.id), 'indexed')
