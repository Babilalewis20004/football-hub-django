import uuid

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.utils import timezone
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

    # Post.revision these chunks were built from. Retrieval only returns
    # chunks whose revision matches the post's current one, so text from a
    # revision that was edited (and so un-approved) is never served while
    # the re-index is pending. 0 = indexed before revisions were tracked.
    post_revision = models.PositiveIntegerField(default=0)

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


class UsageReservation(models.Model):
    """Worst-case spend held for a model call before it starts (TM-17).

    Admission (assistant.ledger.admit) creates one under a site-wide lock
    after checking the monthly cap, the caller's daily token budget and the
    concurrency limit against settled usage *plus* every active
    reservation, so concurrent requests cannot all pass the same check.
    Settlement turns it into exactly one UsageEvent (UsageEvent.reservation
    is unique). A reservation whose process died is settled at its full
    reserved amount by `manage.py assistant_reconcile` once it expires; one
    whose call never began, at nothing."""

    STATE_ACTIVE = 'active'
    STATE_SETTLED = 'settled'
    STATE_EXPIRED = 'expired'
    STATE_CHOICES = [
        (STATE_ACTIVE, 'Active'),
        (STATE_SETTLED, 'Settled'),
        (STATE_EXPIRED, 'Expired (settled at the reserved amount)'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    kind = models.CharField(max_length=10)
    model = models.CharField(max_length=200, blank=True)
    reserved_tokens = models.PositiveIntegerField()
    reserved_usd = models.DecimalField(max_digits=12, decimal_places=6)
    state = models.CharField(max_length=8, choices=STATE_CHOICES, default=STATE_ACTIVE)
    created_at = models.DateTimeField(default=timezone.now)
    # When the provider was about to be asked (assistant.ledger.begin).
    # Empty: admitted only, so nothing can have been billed.
    begun_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['state', 'expires_at'], name='assistant_resv_state_exp')]

    def __str__(self):
        return f'{self.kind} reservation {self.state} ({self.reserved_tokens} tok)'


class UsageEvent(models.Model):
    """Append-only record of model spend: the source of truth for the
    per-user daily token budget and the site-wide monthly spend cap.

    Kept apart from Message on purpose. Messages are deleted with their
    conversation, which readers can do themselves, so a ledger stored on
    them would let anyone reset their own budget (and shrink the monthly
    total) by deleting conversations. Nothing here references a
    conversation or holds any text, and the user link is nulled rather than
    cascaded when an account is deleted, so the month's spend stays put.

    PostgreSQL refuses UPDATE (other than that user-link nulling), DELETE
    and TRUNCATE from any role that is not a member of the table owner
    (core migration 0002), so the application role cannot alter a
    finalised record."""

    KIND_TURN = 'turn'
    KIND_SUMMARY = 'summary'
    KIND_EMBEDDING = 'embedding'
    KIND_CHOICES = [
        (KIND_TURN, 'Assistant turn'),
        (KIND_SUMMARY, 'Conversation summary'),
        (KIND_EMBEDDING, 'Embeddings'),
    ]

    OUTCOME_COMPLETE = 'complete'
    OUTCOME_CANCELLED = 'cancelled'
    OUTCOME_ERROR = 'error'
    OUTCOME_BLOCKED = 'blocked'
    OUTCOME_EXPIRED = 'expired'
    OUTCOME_ADJUSTED = 'adjusted'
    OUTCOME_CHOICES = [
        ('', 'Unrecorded (before reservations)'),
        (OUTCOME_COMPLETE, 'Complete'),
        (OUTCOME_CANCELLED, 'Cancelled'),
        (OUTCOME_ERROR, 'Error'),
        (OUTCOME_BLOCKED, 'Blocked by output guardrail'),
        (OUTCOME_EXPIRED, 'Reservation expired (charged at the reserved amount)'),
        (OUTCOME_ADJUSTED, 'Usage reported after an estimate, above it'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    model = models.CharField(max_length=200, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    # The reservation this settles. Unique: settling twice (a retry, a
    # reconcile racing a late settle) cannot double-charge. Not a foreign
    # key, so pruning old reservations never touches the ledger.
    reservation_id = models.UUIDField(null=True, blank=True, unique=True)
    # Set instead on an adjustment: usage the provider reported after this
    # reservation had been charged an estimate. Holds only the part above
    # the estimate; unique, so there is at most one per reservation.
    adjusts_reservation = models.UUIDField(null=True, blank=True, unique=True)
    outcome = models.CharField(max_length=10, choices=OUTCOME_CHOICES, blank=True, default='')
    # True when the provider did not report usage (cancelled stream,
    # expired reservation) and the tokens/cost are an estimate.
    estimated = models.BooleanField(default=False)
    # The account id, set by a database trigger and kept when the account is
    # deleted and `user` becomes NULL (core migration 0003, IR-06).
    user_uid = models.BigIntegerField(null=True, blank=True, editable=False)
    # A default rather than auto_now_add, so the backfill migration can set it.
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'created_at'], name='assistant_usage_user_time')]

    def __str__(self):
        return f'{self.kind} {self.input_tokens}+{self.output_tokens} tok ${self.cost_usd}'
