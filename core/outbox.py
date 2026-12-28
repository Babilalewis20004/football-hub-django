"""Transactional outbox (TM-09, TM-32). See core.models.OutboxEvent.

    record(kind, key, payload)   inside the transaction of the change
    deliver(event_id)            claim -> run handler -> record outcome
    deliver_event_job(event_id)  the RQ job (core.jobs allowlist)
    dispatch_due()               sweep for `manage.py outbox_dispatch`

Delivery is at-least-once: a process that dies after the provider accepted
a message but before the outcome is saved re-delivers it once the lease
expires. Everything else (retries of the change itself, repeated enqueue
attempts, the sweep running beside the worker) is deduplicated by the
unique key and the lease.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import OutboxEvent
from .security_events import FAILED, emit

logger = logging.getLogger("core")

LEASE_SECONDS = 120
# Seconds before attempt n+1 (n = attempts made so far); last value repeats.
BACKOFF_SECONDS = (30, 120, 600, 1800, 3600)

HANDLERS = {}


class Skip(Exception):
    """Raised by a handler when its event no longer applies (e.g. the post
    was unpublished before the announcement went out)."""


def handler(kind):
    def register(func):
        HANDLERS[kind] = func
        return func
    return register


def _max_attempts():
    return max(1, int(getattr(settings, "OUTBOX_MAX_ATTEMPTS", 5)))


def record(kind, key, payload=None):
    """Write the event in the current transaction and, once it commits,
    queue its delivery. Idempotent per key: returns (event, created)."""
    if kind not in HANDLERS:
        raise ValueError(f"no outbox handler for {kind!r}")
    try:
        with transaction.atomic():
            event = OutboxEvent.objects.create(
                kind=kind, key=key[:200], payload=payload or {}, max_attempts=_max_attempts(),
            )
    except IntegrityError:
        return OutboxEvent.objects.get(key=key[:200]), False
    transaction.on_commit(lambda: _queue_delivery(event.pk))
    return event, True


def _queue_delivery(event_id, delay=None):
    """Hand delivery to the worker. Never raises: if Redis is down the event
    stays pending and `outbox_dispatch` (or the next attempt) picks it up."""
    from . import jobs

    try:
        if delay:
            jobs.enqueue_in(delay, "core.outbox.deliver_event_job", event_id)
        else:
            jobs.enqueue("core.outbox.deliver_event_job", event_id)
        return True
    except Exception:  # noqa: BLE001 - queue outage must not break the request
        logger.warning("Could not queue outbox event %s; it stays pending", event_id, exc_info=True)
        return False


def _claim(event_id, now):
    """Conditional UPDATE: only one deliverer holds an event at a time."""
    claimable = OutboxEvent.objects.filter(pk=event_id).filter(
        Q(state=OutboxEvent.STATE_PENDING, next_attempt_at__lte=now)
        | Q(state=OutboxEvent.STATE_DELIVERING, lease_until__lt=now)
    )
    claimed = claimable.update(
        state=OutboxEvent.STATE_DELIVERING,
        lease_until=now + timedelta(seconds=LEASE_SECONDS),
        attempts=F("attempts") + 1,
    )
    if not claimed:
        return None
    return OutboxEvent.objects.get(pk=event_id)


def _finish(event, state, error=""):
    OutboxEvent.objects.filter(pk=event.pk, state=OutboxEvent.STATE_DELIVERING).update(
        state=state, finished_at=timezone.now(), lease_until=None, last_error=error[:200],
    )


def deliver(event_id):
    """Run one event's handler if it is due. Returns the resulting state, or
    None when the event was not claimable (already done, held by another
    deliverer, or not yet due)."""
    now = timezone.now()
    event = _claim(event_id, now)
    if event is None:
        return None
    func = HANDLERS.get(event.kind)
    try:
        if func is None:
            raise Skip(f"unknown kind {event.kind}")
        func(event.payload)
    except Skip as exc:
        _finish(event, OutboxEvent.STATE_SKIPPED, str(exc))
        return OutboxEvent.STATE_SKIPPED
    except Exception as exc:  # noqa: BLE001 - provider failures are retried
        error = type(exc).__name__  # never the message: it may echo payload or secrets
        if event.attempts >= event.max_attempts:
            _finish(event, OutboxEvent.STATE_FAILED, error)
            logger.error("Outbox event %s (%s) failed after %s attempts", event.pk, event.kind, event.attempts)
            emit("outbox.failed", FAILED, outbox_id=event.pk, kind=event.kind, attempts=event.attempts, error=error)
            return OutboxEvent.STATE_FAILED
        delay = BACKOFF_SECONDS[min(event.attempts - 1, len(BACKOFF_SECONDS) - 1)]
        OutboxEvent.objects.filter(pk=event.pk, state=OutboxEvent.STATE_DELIVERING).update(
            state=OutboxEvent.STATE_PENDING, lease_until=None, last_error=error,
            next_attempt_at=timezone.now() + timedelta(seconds=delay),
        )
        logger.warning("Outbox event %s (%s) attempt %s failed (%s); retry in %ss",
                       event.pk, event.kind, event.attempts, error, delay)
        _queue_delivery(event.pk, delay=timedelta(seconds=delay))
        return OutboxEvent.STATE_PENDING
    _finish(event, OutboxEvent.STATE_DELIVERED)
    return OutboxEvent.STATE_DELIVERED


def deliver_event_job(event_id):
    return deliver(event_id) or "not-claimable"


def dispatch_due(limit=100):
    """Deliver due events directly (no queue). For `manage.py
    outbox_dispatch`, which an operator can schedule as a safety net."""
    now = timezone.now()
    due = list(
        OutboxEvent.objects.filter(
            Q(state=OutboxEvent.STATE_PENDING, next_attempt_at__lte=now)
            | Q(state=OutboxEvent.STATE_DELIVERING, lease_until__lt=now)
        ).order_by("next_attempt_at", "id").values_list("pk", flat=True)[:limit]
    )
    return [(pk, deliver(pk)) for pk in due]
