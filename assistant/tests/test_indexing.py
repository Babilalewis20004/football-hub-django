from django.test import TestCase

from assistant.indexing import (
    CHUNK_WORDS,
    OVERLAP_WORDS,
    chunk_post,
    index_post,
)
from assistant.models import EMBEDDING_DIMENSIONS, PostChunk
from blog.models import Post

from .helpers import FakeEmbedder, make_author, make_category, make_post, words


class ChunkPostTests(TestCase):
    def setUp(self):
        self.author = make_author()
        self.category = make_category('Champions League')

    def test_short_post_is_one_chunk_with_header_and_plain_text(self):
        post = make_post(
            self.author, self.category,
            title='Final preview',
            content='<p>Real Madrid &amp; Bayern <strong>meet</strong> again.</p>',
            tags=('ucl', 'bayern'),
        )

        chunks = chunk_post(post)

        self.assertEqual(len(chunks), 1)
        self.assertEqual(
            chunks[0],
            'Final preview\nCategory: Champions League\nTags: bayern, ucl\n\n'
            'Real Madrid & Bayern meet again.',
        )

    def test_long_post_is_split_into_overlapping_windows(self):
        post = make_post(self.author, self.category, title='Long read', content=words(700))

        chunks = chunk_post(post)
        bodies = [c.split('\n\n', 1)[1].split() for c in chunks]

        # Windows start at 0, 250 and 500; the last one reaches the end.
        self.assertEqual(len(chunks), 3)
        self.assertTrue(all(len(b) <= CHUNK_WORDS for b in bodies))
        self.assertEqual(bodies[0][-OVERLAP_WORDS:], bodies[1][:OVERLAP_WORDS])
        self.assertEqual(bodies[-1][-1], 'word699')
        self.assertTrue(all(c.startswith('Long read\nCategory: Champions League') for c in chunks))

    def test_post_without_body_still_indexes_its_header(self):
        post = make_post(self.author, self.category, title='Teaser', content='<p>&nbsp;</p>')

        self.assertEqual(chunk_post(post), ['Teaser\nCategory: Champions League'])


class IndexPostTests(TestCase):
    def setUp(self):
        self.author = make_author()
        self.category = make_category()
        self.embedder = FakeEmbedder()

    def test_published_post_is_indexed_with_vectors_and_search_text(self):
        post = make_post(self.author, self.category, title='Derby day', content=words(400))

        result = index_post(post.id, embedder=self.embedder)

        self.assertEqual(result.action, 'indexed')
        self.assertEqual(result.chunks, 2)
        self.assertEqual(result.embedded, 2)
        chunks = list(PostChunk.objects.filter(post=post).order_by('chunk_index'))
        self.assertEqual([c.chunk_index for c in chunks], [0, 1])
        self.assertTrue(all(c.embedding_model == 'test:fake' for c in chunks))
        self.assertTrue(all(len(c.embedding) == EMBEDDING_DIMENSIONS for c in chunks))
        self.assertTrue(all(c.search_vector for c in chunks))

    def test_unchanged_post_is_not_re_embedded(self):
        post = make_post(self.author, self.category, title='Derby day', content=words(400))
        index_post(post.id, embedder=self.embedder)
        calls_before = len(self.embedder.document_calls)

        result = index_post(post.id, embedder=self.embedder)

        self.assertEqual(result.action, 'unchanged')
        self.assertEqual(len(self.embedder.document_calls), calls_before)

    def test_editing_one_section_re_embeds_only_changed_chunks(self):
        post = make_post(self.author, self.category, title='Long read', content=words(700))
        index_post(post.id, embedder=self.embedder)
        # Change the final words only: they sit in the last window alone.
        Post.objects.filter(pk=post.pk).update(content=words(690) + ' ' + words(10, 'late'))

        result = index_post(post.id, embedder=self.embedder)

        self.assertEqual(result.action, 'indexed')
        self.assertEqual(result.chunks, 3)
        self.assertEqual(result.embedded, 1)
        self.assertEqual(result.reused, 2)

    def test_force_re_embeds_every_chunk(self):
        post = make_post(self.author, self.category, title='Long read', content=words(700))
        index_post(post.id, embedder=self.embedder)

        result = index_post(post.id, force=True, embedder=self.embedder)

        self.assertEqual((result.action, result.embedded, result.reused), ('indexed', 3, 0))

    def test_new_embedding_model_re_embeds_everything(self):
        post = make_post(self.author, self.category, title='Derby day', content=words(400))
        index_post(post.id, embedder=self.embedder)

        result = index_post(post.id, embedder=FakeEmbedder(model_name='test:other'))

        self.assertEqual((result.embedded, result.reused), (2, 0))
        self.assertEqual(
            set(PostChunk.objects.filter(post=post).values_list('embedding_model', flat=True)),
            {'test:other'},
        )

    def test_unpublished_post_has_its_chunks_removed(self):
        post = make_post(self.author, self.category, title='Derby day', content=words(50))
        index_post(post.id, embedder=self.embedder)
        Post.objects.filter(pk=post.pk).update(is_published=False, status='approved')

        result = index_post(post.id, embedder=self.embedder)

        self.assertEqual(result.action, 'removed')
        self.assertFalse(PostChunk.objects.filter(post=post).exists())

    def test_draft_is_never_indexed(self):
        post = make_post(self.author, self.category, title='Draft', content=words(50), published=False)

        result = index_post(post.id, embedder=self.embedder)

        self.assertEqual(result.action, 'skipped')
        self.assertEqual(self.embedder.document_calls, [])

    def test_missing_post_is_skipped(self):
        self.assertEqual(index_post(999999, embedder=self.embedder).action, 'skipped')

    def test_deleting_a_post_deletes_its_chunks(self):
        post = make_post(self.author, self.category, title='Derby day', content=words(50))
        index_post(post.id, embedder=self.embedder)

        post.delete()

        self.assertFalse(PostChunk.objects.exists())
