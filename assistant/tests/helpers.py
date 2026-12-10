import re
import zlib

from django.contrib.auth import get_user_model

from assistant.models import EMBEDDING_DIMENSIONS
from blog.models import Category, Post


class FakeEmbedder:
    """Deterministic, offline stand-in for PostEmbedder.

    Bag-of-words hashed into the full vector size, so texts sharing words
    are closer by cosine distance: enough for retrieval ranking to mean
    something in tests. Records every call.
    """

    def __init__(self, model_name='test:fake', dimensions=EMBEDDING_DIMENSIONS):
        self.model_name = model_name
        self.dimensions = dimensions
        self.document_calls = []
        self.query_calls = []

    def _vector(self, text):
        vector = [0.0] * self.dimensions
        vector[0] = 0.01  # never the zero vector (cosine distance undefined)
        for word in re.findall(r'[a-z0-9]+', text.lower()):
            vector[1 + zlib.crc32(word.encode()) % (self.dimensions - 1)] += 1.0
        return vector

    def embed_documents(self, texts):
        self.document_calls.append(list(texts))
        return [self._vector(t) for t in texts]

    def embed_query(self, text):
        self.query_calls.append(text)
        return self._vector(text)

    @property
    def embedded_texts(self):
        return [t for call in self.document_calls for t in call]


def make_author(username='assistant-author'):
    return get_user_model().objects.create_user(
        username=username, email=f'{username}@test.com', password='Password123!',
    )


def make_category(name='Premier League'):
    return Category.objects.get_or_create(name=name)[0]


def make_post(author, category, *, title, content, published=True, tags=()):
    post = Post.objects.create(
        title=title,
        author=author,
        category=category,
        content=content,
        is_published=published,
        status='published' if published else 'draft',
    )
    if tags:
        post.tags.add(*tags)
    return post


def words(count, prefix='word'):
    return ' '.join(f'{prefix}{i}' for i in range(count))
