import uuid

from django.conf import settings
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


class Conversation(models.Model):
    STATUS_ACTIVE = 'active'
    STATUS_ESCALATED = 'escalated'
    STATUS_ARCHIVED = 'archived'
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_ESCALATED, 'Escalated to staff'),
        (STATUS_ARCHIVED, 'Archived'),
    ]

    # UUID, not a sequential id: it appears in URLs and must not be guessable.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='assistant_conversations',
    )
    title = models.CharField(max_length=200, blank=True)

    # Rolling summary of turns that no longer fit the history window
    # (assistant.memory), and the last message id it covers.
    summary = models.TextField(blank=True)
    summarized_through_id = models.PositiveBigIntegerField(null=True, blank=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        indexes = [models.Index(fields=['user', '-updated_at'], name='assistant_conv_user_recent')]

    def __str__(self):
        return self.title or str(self.id)


class Message(models.Model):
    ROLE_USER = 'user'
    ROLE_ASSISTANT = 'assistant'
    ROLE_CHOICES = [(ROLE_USER, 'User'), (ROLE_ASSISTANT, 'Assistant')]

    STATUS_STREAMING = 'streaming'
    STATUS_COMPLETE = 'complete'
    STATUS_CANCELLED = 'cancelled'
    STATUS_ERROR = 'error'
    STATUS_BLOCKED = 'blocked'
    STATUS_CHOICES = [
        (STATUS_STREAMING, 'Streaming'),
        (STATUS_COMPLETE, 'Complete'),
        (STATUS_CANCELLED, 'Cancelled by user'),
        (STATUS_ERROR, 'Error'),
        (STATUS_BLOCKED, 'Blocked by output guardrail'),
    ]

    FEEDBACK_CHOICES = [(-1, 'Thumbs down'), (0, 'None'), (1, 'Thumbs up')]

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='messages')
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)

    # Raw text as typed (user) or generated (assistant). Never rendered as
    # HTML: the browser shows assistant replies from content_html only.
    content = models.TextField(blank=True)
    content_html = models.TextField(blank=True)
    citations = models.JSONField(default=list, blank=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_COMPLETE)

    # Usage ledger (assistant replies only). The daily token budget and the
    # monthly spend cap are computed from these columns.
    model = models.CharField(max_length=200, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    latency_ms = models.PositiveIntegerField(null=True, blank=True)

    feedback = models.SmallIntegerField(choices=FEEDBACK_CHOICES, default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['created_at', 'id']
        indexes = [models.Index(fields=['conversation', 'created_at'], name='assistant_msg_conv_time')]

    def __str__(self):
        return f'{self.role}: {self.content[:30]}'
