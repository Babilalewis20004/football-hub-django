from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from pgvector.django import HnswIndex, VectorField

# Size of every stored embedding. It is fixed at the column level because
# the HNSW index needs a fixed size, so changing it means a new migration
# plus `manage.py reindex_posts --all`. checks.py fails startup if
# settings.ASSISTANT_EMBEDDING_DIMS disagrees with it.
EMBEDDING_DIMENSIONS = 1536


class PostChunk(models.Model):
    """One retrievable slice of a published Post, with its embedding and a
    full-text search vector (assistant.retrieval searches both)."""

    post = models.ForeignKey(
        'blog.Post',
        on_delete=models.CASCADE,
        related_name='assistant_chunks',
    )
    chunk_index = models.PositiveIntegerField()

    # Plain text (HTML stripped) prefixed with the post's title, category
    # and tags, exactly as it was embedded.
    content = models.TextField()

    # sha256 of `content`. With `embedding_model` it decides whether an
    # existing embedding can be reused when the post is re-indexed.
    content_hash = models.CharField(max_length=64)

    embedding = VectorField(dimensions=EMBEDDING_DIMENSIONS)
    embedding_model = models.CharField(max_length=200)

    # Filled from `content` right after insert (see assistant.indexing).
    search_vector = SearchVectorField(null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['post_id', 'chunk_index']
        constraints = [
            models.UniqueConstraint(
                fields=['post', 'chunk_index'],
                name='assistant_unique_post_chunk',
            ),
        ]
        indexes = [
            HnswIndex(
                name='assistant_chunk_embedding_hnsw',
                fields=['embedding'],
                m=16,
                ef_construction=64,
                opclasses=['vector_cosine_ops'],
            ),
            GinIndex(fields=['search_vector'], name='assistant_chunk_fts_gin'),
        ]

    def __str__(self):
        return f'{self.post_id}#{self.chunk_index}'
