from django.test import TestCase

from assistant.indexing import index_post
from assistant.retrieval import hybrid_search
from blog.models import Post

from .helpers import FakeEmbedder, make_author, make_category, make_post


class HybridSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.embedder = FakeEmbedder()
        author = make_author()
        league = make_category('Premier League')
        transfers = make_category('Transfers')

        cls.haaland = make_post(
            author, league,
            title='Haaland hat-trick sinks Arsenal',
            content='<p>Erling Haaland scored three goals as City beat Arsenal at the Etihad.</p>',
        )
        cls.midfield = make_post(
            author, league,
            title='How Liverpool rebuilt their midfield',
            content='<p>Pressing, passing lanes and the new holding midfielder explained.</p>',
        )
        cls.keepers = make_post(
            author, transfers,
            title='Goalkeeper transfers this summer',
            content='<p>Every goalkeeper signing in the summer window, with fees.</p>',
        )
        cls.draft = make_post(
            author, league,
            title='Haaland contract exclusive',
            content='<p>Unpublished notes about Haaland and his contract.</p>',
        )
        for post in (cls.haaland, cls.midfield, cls.keepers, cls.draft):
            index_post(post.id, embedder=cls.embedder)
        # Indexed while public, then pulled: its chunks must never surface,
        # even before the re-index job removes them.
        Post.objects.filter(pk=cls.draft.pk).update(is_published=False, status='approved')

    def search(self, query, **kwargs):
        return hybrid_search(query, embedder=self.embedder, **kwargs)

    def test_exact_player_name_finds_the_right_article(self):
        results = self.search('Haaland')

        self.assertEqual(results[0].post_id, self.haaland.id)
        self.assertEqual(results[0].post_slug, self.haaland.slug)
        self.assertEqual(results[0].post_title, 'Haaland hat-trick sinks Arsenal')

    def test_unpublished_posts_are_never_returned(self):
        post_ids = {r.post_id for r in self.search('Haaland contract', limit=20)}

        self.assertNotIn(self.draft.id, post_ids)

    def test_topic_query_ranks_the_matching_article_first(self):
        self.assertEqual(self.search('goalkeeper signings')[0].post_id, self.keepers.id)

    def test_results_are_ordered_by_score_and_limited(self):
        results = self.search('midfield', limit=2)

        self.assertEqual(len(results), 2)
        self.assertGreaterEqual(results[0].score, results[1].score)
        self.assertEqual(results[0].post_id, self.midfield.id)

    def test_blank_query_returns_nothing_without_embedding(self):
        self.assertEqual(self.search('   '), [])
        self.assertEqual(self.embedder.query_calls, [])

    def test_chunks_from_another_embedding_model_are_ignored_by_the_vector_leg(self):
        other = FakeEmbedder(model_name='test:other')

        # A query with no full-text match can only come from the vector leg,
        # which must skip vectors made by a different model.
        self.assertEqual(hybrid_search('zzzz qqqq', embedder=other), [])
