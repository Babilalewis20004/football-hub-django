from unittest import mock

from django.test import TestCase, override_settings
from redis.exceptions import ConnectionError as RedisConnectionError

from assistant.indexing import index_post
from assistant.tasks import enqueue_post_index, index_post_job, queue_stale_posts
from blog.models import Post

from .agent_helpers import reset_cache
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
            post.is_published, post.status = False, 'approved'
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


class StaleIndexSweepTests(TestCase):
    """Stage 12-E (N-10): the worker finds articles whose index job was lost,
    without embedding anything twice or asking a refusing provider forever."""

    def setUp(self):
        reset_cache()
        self.addCleanup(reset_cache)
        author, category = make_author(), make_category()
        self.posts = {name: make_post(author, category, title=name, content=words(20))
                      for name in ('indexed', 'never indexed', 'edited since', 'withdrawn')}
        for name in ('indexed', 'edited since', 'withdrawn'):
            index_post(self.posts[name].id, embedder=FakeEmbedder())
        self.posts['edited since'].content = words(20, prefix='new')
        self.posts['edited since'].save()
        Post.objects.filter(pk=self.posts['withdrawn'].pk).update(is_published=False, status='approved')
        make_post(author, category, title='draft', content=words(20), published=False)
        patcher = mock.patch('assistant.tasks.jobs.enqueue')
        self.enqueue = patcher.start()
        self.addCleanup(patcher.stop)

    def queued(self):
        return {call.args[1] for call in self.enqueue.call_args_list}

    def test_nothing_happens_without_an_embedding_model(self):
        with self.assertNumQueries(0):
            self.assertEqual(queue_stale_posts(), 0)

    @CONFIGURED
    def test_only_articles_out_of_step_are_queued_and_not_again_at_once(self):
        self.assertEqual(queue_stale_posts(), 3)
        self.assertEqual(self.queued(), {self.posts[name].id for name in ('never indexed', 'edited since', 'withdrawn')})
        self.assertEqual(queue_stale_posts(), 0)

    @CONFIGURED
    def test_bounded_and_continued_in_the_next_sweep(self):
        self.assertEqual([queue_stale_posts(limit=2), queue_stale_posts(limit=2)], [2, 1])
        self.assertEqual(len(self.queued()), 3)

    @CONFIGURED
    def test_a_queue_that_is_down_is_asked_once_and_again_next_time(self):
        self.enqueue.side_effect = RedisConnectionError('down')
        with self.assertLogs('assistant', level='ERROR'):
            self.assertEqual(queue_stale_posts(), 0)
        self.assertEqual(self.enqueue.call_count, 1)
        self.enqueue.side_effect = None
        self.assertEqual(queue_stale_posts(), 3)
