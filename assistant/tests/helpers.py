from django.contrib.auth import get_user_model

from assistant.evals.offline import KeywordEmbedder
from blog.models import Category, Post


# The deterministic offline embedder, shared with the eval harness.
FakeEmbedder = KeywordEmbedder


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
