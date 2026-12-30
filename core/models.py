from django.db import models
from django.utils import timezone


class OutboxEvent(models.Model):
    """A side effect outside the database (a Telegram announcement, ...) that
    must happen once a state change has committed, and only then (TM-09,
    TM-32).

    The row is written in the same transaction as the change it announces,
    so a rolled-back change never announces anything. `key` is unique: the
    same logical event (e.g. "post 7, revision 3, published") can be
    recorded any number of times by retries and is delivered at most once
    per successful attempt. Delivery (core.outbox) claims the row with a
    short lease, calls the provider outside any transaction with a bounded
    timeout, and records the outcome; failures retry with backoff up to
    `max_attempts`, then stop in state `failed`. A delivery that may have
    arrived although nothing confirmed it, and that must not be repeated,
    stops in state `unclear`. Stopped events wait for an operator
    (`manage.py outbox_dispatch --list`).

    `payload` holds identifiers only, never message text or secrets: the
    handler reads current data when it runs.
    """

    STATE_PENDING = "pending"
    STATE_DELIVERING = "delivering"
    STATE_DELIVERED = "delivered"
    STATE_SKIPPED = "skipped"
    STATE_FAILED = "failed"
    STATE_UNCLEAR = "unclear"
    STATE_SETTLED = "settled"
    STATE_CHOICES = [
        (STATE_PENDING, "Pending"),
        (STATE_DELIVERING, "Delivering"),
        (STATE_DELIVERED, "Delivered"),
        (STATE_SKIPPED, "Skipped (no longer applicable)"),
        (STATE_FAILED, "Failed (attempts exhausted)"),
        (STATE_UNCLEAR, "Unclear (may have arrived)"),
        (STATE_SETTLED, "Settled by an operator"),
    ]
    # Wait for an operator; nothing moves them on automatically.
    STOPPED_STATES = (STATE_FAILED, STATE_UNCLEAR)
    # Done with; `prune_audit_records` deletes old ones.
    FINISHED_STATES = (STATE_DELIVERED, STATE_SKIPPED, STATE_SETTLED)

    kind = models.CharField(max_length=48, db_index=True)
    key = models.CharField(max_length=200, unique=True)
    payload = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=12, choices=STATE_CHOICES, default=STATE_PENDING, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["state", "next_attempt_at"], name="core_outbox_due")]

    def __str__(self):
        return f"{self.kind} {self.key} ({self.state})"
