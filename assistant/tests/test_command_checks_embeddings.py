from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from pydantic_ai.embeddings import TestEmbeddingModel

from assistant import embeddings
from assistant.checks import check_embedding_settings
from assistant.embeddings import (
    EmbeddingDimensionMismatch,
    EmbeddingNotConfigured,
    PostEmbedder,
    get_embedder,
)
from assistant.indexing import index_post
from assistant.models import PostChunk
from blog.models import Post

from .helpers import FakeEmbedder, make_author, make_category, make_post, words

CONFIGURED = override_settings(ASSISTANT_EMBEDDING_MODEL='test:fake')


class ReindexPostsCommandTests(TestCase):
    def setUp(self):
        author, category = make_author(), make_category()
        self.published = make_post(author, category, title='Published', content=words(40))
        self.pulled = make_post(author, category, title='Pulled', content=words(40))
        self.draft = make_post(author, category, title='Draft', content=words(40), published=False)
        self.embedder = FakeEmbedder()
        index_post(self.pulled.id, embedder=self.embedder)
        Post.objects.filter(pk=self.pulled.pk).update(is_published=False, status='approved')

    def run_command(self, *args):
        out = StringIO()
        with mock.patch('assistant.indexing.get_embedder', return_value=self.embedder):
            call_command('reindex_posts', *args, stdout=out)
        return out.getvalue()

    def test_requires_an_embedding_model(self):
        with self.assertRaisesMessage(CommandError, 'ASSISTANT_EMBEDDING_MODEL is not set'):
            call_command('reindex_posts')

    @CONFIGURED
    def test_indexes_published_and_removes_unpublished(self):
        output = self.run_command()

        self.assertIn('1 indexed, 1 removed', output)
        self.assertEqual(
            set(PostChunk.objects.values_list('post_id', flat=True)), {self.published.id},
        )

    @CONFIGURED
    def test_second_run_skips_unchanged_posts(self):
        self.run_command()

        self.assertIn('1 unchanged; 0 chunks embedded', self.run_command())

    @CONFIGURED
    def test_all_re_embeds_unchanged_posts(self):
        self.run_command()

        self.assertIn('1 indexed', self.run_command('--all'))

    @CONFIGURED
    def test_queue_mode_enqueues_instead_of_indexing(self):
        with mock.patch(
            'assistant.management.commands.reindex_posts.enqueue_post_index', return_value=True,
        ) as enqueue:
            output = self.run_command('--queue')

        self.assertEqual(
            sorted(c.args[0] for c in enqueue.call_args_list),
            sorted([self.published.id, self.pulled.id]),
        )
        self.assertIn('Queued 2 of 2 posts.', output)

    @CONFIGURED
    def test_queue_and_all_cannot_be_combined(self):
        with self.assertRaisesMessage(CommandError, '--all runs in-process only'):
            call_command('reindex_posts', '--queue', '--all')


class EmbeddingChecksTests(SimpleTestCase):
    def test_default_settings_pass(self):
        self.assertEqual(check_embedding_settings(None), [])

    @override_settings(ASSISTANT_EMBEDDING_DIMS=1024)
    def test_dimension_mismatch_is_an_error(self):
        self.assertEqual([e.id for e in check_embedding_settings(None)], ['assistant.E001'])

    @override_settings(ASSISTANT_EMBEDDING_MODEL='text-embedding-model')
    def test_model_without_provider_prefix_is_an_error(self):
        self.assertEqual([e.id for e in check_embedding_settings(None)], ['assistant.E002'])


class PostEmbedderTests(TestCase):
    # Real embedder calls are now metered by the spend ledger (consolidated
    # brief H): each call writes a reservation, hence TestCase rather than
    # SimpleTestCase, and a model it cannot price is refused. The fake 'test'
    # model is given an explicit price so these tests still exercise batching
    # and dimension checks; the ledger tests cover the unpriced refusal.
    @override_settings(ASSISTANT_EMBEDDING_PRICE_PER_MTOK='0.02')
    def test_embeds_in_batches_and_returns_one_vector_per_text(self):
        embedder = PostEmbedder(TestEmbeddingModel(dimensions=8), dimensions=8)

        with mock.patch.object(embeddings, 'BATCH_SIZE', 2):
            vectors = embedder.embed_documents(['a', 'b', 'c', 'd', 'e'])

        self.assertEqual(len(vectors), 5)
        self.assertTrue(all(len(v) == 8 for v in vectors))
        self.assertEqual(len(embedder.embed_query('a')), 8)

    @override_settings(ASSISTANT_EMBEDDING_PRICE_PER_MTOK='0.02')
    def test_wrong_vector_size_is_rejected(self):
        embedder = PostEmbedder(TestEmbeddingModel(dimensions=8), dimensions=8)
        embedder.dimensions = 16  # what the column expects

        with self.assertRaises(EmbeddingDimensionMismatch):
            embedder.embed_query('a')

    def test_model_name_is_recorded(self):
        self.assertEqual(
            PostEmbedder(TestEmbeddingModel(dimensions=8), dimensions=8).model_name, 'test',
        )

    def test_get_embedder_requires_configuration(self):
        with self.assertRaises(EmbeddingNotConfigured):
            get_embedder()
