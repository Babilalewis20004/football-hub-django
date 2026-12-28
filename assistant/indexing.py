"""Turns published posts into PostChunk rows (text + embedding + FTS).

Only posts with is_published=True are indexed: the same rule the rest of
the site uses for what readers can see, so the assistant can never cite a
draft. Unpublishing or deleting a post removes its chunks.
"""
import hashlib
import html
import logging
from dataclasses import dataclass

from django.contrib.postgres.search import SearchVector
from django.db import transaction
from django.db.models import F
from django.utils.html import strip_tags

from blog.models import Post

from .embeddings import get_embedder
from .models import PostChunk

logger = logging.getLogger('assistant')

# ~300 English words is roughly 400 tokens: small enough that a retrieved
# chunk is on one topic, large enough to carry a paragraph of context.
CHUNK_WORDS = 300
# Shared between neighbouring chunks so a fact split at a boundary still
# appears whole in one of them.
OVERLAP_WORDS = 50

FTS_CONFIG = 'english'


@dataclass(frozen=True)
class IndexResult:
    post_id: int
    action: str  # 'indexed' | 'unchanged' | 'removed' | 'skipped' | 'superseded'
    chunks: int = 0
    embedded: int = 0
    reused: int = 0


def post_plain_text(post: Post) -> str:
    """The post body as plain text (rich-text HTML stripped, entities
    decoded, whitespace collapsed)."""
    return ' '.join(html.unescape(strip_tags(post.content or '')).split())


def chunk_header(post: Post) -> str:
    lines = [post.title, f'Category: {post.category.name}']
    tags = sorted(post.tags.names())
    if tags:
        lines.append(f'Tags: {", ".join(tags)}')
    return '\n'.join(lines)


def chunk_post(post: Post) -> list[str]:
    """Split a post into overlapping word windows, each prefixed with the
    post's title/category/tags so every chunk stands on its own."""
    header = chunk_header(post)
    words = post_plain_text(post).split()
    if not words:
        return [header]

    step = CHUNK_WORDS - OVERLAP_WORDS
    chunks = []
    for start in range(0, len(words), step):
        chunks.append(f'{header}\n\n{" ".join(words[start:start + CHUNK_WORDS])}')
        if start + CHUNK_WORDS >= len(words):
            break
    return chunks


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def index_post(post_id: int, *, force: bool = False, embedder=None) -> IndexResult:
    """Bring one post's chunks in line with its current state.

    Unchanged chunks (same text, same embedding model) keep their stored
    embedding, so editing one paragraph re-embeds only the chunks it
    touched. `force` re-embeds everything.
    """
    post = Post.objects.select_related('category').filter(pk=post_id).first()
    if post is None or not post.is_published:
        deleted, _ = PostChunk.objects.filter(post_id=post_id).delete()
        return IndexResult(post_id, 'removed' if deleted else 'skipped')

    embedder = embedder or get_embedder()
    model_name = embedder.model_name
    revision = post.revision
    texts = chunk_post(post)
    hashes = [content_hash(t) for t in texts]

    existing = list(
        PostChunk.objects.filter(post_id=post_id)
        .order_by('chunk_index')
        .values('content_hash', 'embedding_model', 'embedding')
    )
    if not force and [(e['content_hash'], e['embedding_model']) for e in existing] == [
        (h, model_name) for h in hashes
    ]:
        # Same text: only re-stamp the revision (e.g. an excerpt-only edit),
        # under the same lock and recheck as a full write.
        with transaction.atomic():
            current = _locked_state(post_id)
            if current is None or not current['is_published']:
                deleted, _ = PostChunk.objects.filter(post_id=post_id).delete()
                return IndexResult(post_id, 'removed' if deleted else 'skipped')
            if current['revision'] != revision:
                return IndexResult(post_id, 'superseded')
            PostChunk.objects.filter(post_id=post_id).exclude(post_revision=revision).update(post_revision=revision)
        return IndexResult(post_id, 'unchanged', chunks=len(texts), reused=len(texts))

    vectors = {} if force else {
        e['content_hash']: e['embedding'] for e in existing if e['embedding_model'] == model_name
    }
    reused = sum(1 for h in hashes if h in vectors)

    missing = {}  # hash -> text, de-duplicated
    for text, digest in zip(texts, hashes):
        if digest not in vectors:
            missing.setdefault(digest, text)
    if missing:
        # Network call: done before taking any lock.
        new_vectors = embedder.embed_documents(list(missing.values()))
        vectors.update(zip(missing.keys(), new_vectors))

    with transaction.atomic():
        # Lock the post and re-check it: the embedding call above took
        # time, and the post may have been edited, unpublished or deleted
        # meanwhile. Only chunks built from the post's *current* revision
        # are ever written, so a slow job can never overwrite newer chunks
        # with older text (the job for the newer revision does the write).
        current = _locked_state(post_id)
        if current is None or not current['is_published']:
            deleted, _ = PostChunk.objects.filter(post_id=post_id).delete()
            return IndexResult(post_id, 'removed' if deleted else 'skipped')
        if current['revision'] != revision:
            logger.info('Index of post %s superseded (revision %s -> %s)', post_id, revision, current['revision'])
            return IndexResult(post_id, 'superseded')

        PostChunk.objects.filter(post_id=post_id).delete()
        PostChunk.objects.bulk_create([
            PostChunk(
                post_id=post_id,
                chunk_index=index,
                post_revision=revision,
                content=text,
                content_hash=digest,
                embedding=vectors[digest],
                embedding_model=model_name,
            )
            for index, (text, digest) in enumerate(zip(texts, hashes))
        ])
        PostChunk.objects.filter(post_id=post_id).update(
            search_vector=SearchVector('content', config=FTS_CONFIG),
        )

    logger.info(
        'Indexed post %s: %s chunks (%s embedded, %s reused)',
        post_id, len(texts), len(missing), reused,
    )
    return IndexResult(post_id, 'indexed', chunks=len(texts), embedded=len(missing), reused=reused)


def _locked_state(post_id: int):
    """The post's publication state and revision, row-locked (call inside
    an atomic block). Post.save() locks the same row, so an edit and an
    index write for the same post are serialised."""
    return Post.objects.select_for_update().filter(pk=post_id).values('is_published', 'revision').first()


def stale_index_post_ids():
    """Published posts whose chunks are missing or from another revision,
    and unpublished/deleted posts that still have chunks."""
    published = Post.objects.filter(is_published=True)
    missing = published.exclude(assistant_chunks__isnull=False).values_list('pk', flat=True)
    outdated = (
        PostChunk.objects.filter(post__is_published=True)
        .exclude(post_revision=F('post__revision'))
        .values_list('post_id', flat=True)
    )
    orphaned = PostChunk.objects.filter(post__is_published=False).values_list('post_id', flat=True)
    return sorted(set(missing) | set(outdated) | set(orphaned))
