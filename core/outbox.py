"""Transactional outbox (TM-09, TM-32). See core.models.OutboxEvent.

    record(kind, key, payload)   inside the transaction of the change
    deliver(event_id)            claim -> run handler -> record outcome
    deliver_event_job(event_id)  the RQ job (core.jobs allowlist)
    queue_due()                  hand overdue events to the worker (again)
    dispatch_due()               deliver overdue events in this process
    retry(id), settle(id)        an operator's decision on a stopped event

Retries of the change itself, repeated enqueue attempts and a sweep running
beside the worker are deduplicated by the unique key and a lease. What is
left is the moment in which a provider may have acted and no answer says so
(the process died, the connection broke while waiting). It depends on the
handler:

* repeatable (the default): the event is delivered again once its lease has
  expired. At least once; for work that may safely run twice.
* repeatable=False: never repeated by the program. The event stops in state
  `unclear` until an operator has looked and calls retry() or settle(). At
  most once; for what people see, such as a channel announcement (N-13).
"""
import logging
from datetime import timedelta
from typing import Callable, NamedTuple

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from .models import OutboxEvent
from .security_events import FAILED, SUCCESS, emit
from .text import exception_outline

logger = logging.getLogger("core")

# Longer than a handler may take in all; past it, its process counts as dead.
LEASE_SECONDS = 120
# Seconds before attempt n+1 (n = attempts made so far); last value repeats.
BACKOFF_SECONDS = (30, 120, 600, 1800, 3600)


class Handler(NamedTuple):
    run: Callable
    repeatable: bool


HANDLERS = {}


class Skip(Exception):
    """Raised by a handler when its event no longer applies (e.g. the post
    was unpublished before the announcement went out)."""


class NotDelivered(Exception):
    """Raised by a handler when the provider certainly did not act, so trying
    again cannot repeat anything. The text is stored and logged: a fixed
    reason, never provider output."""


def handler(kind, *, repeatable=True):
    def register(func):
        HANDLERS[kind] = Handler(func, repeatable)
        return func
    return register


def _repeatable_kinds():
    return [kind for kind, known in HANDLERS.items() if known.repeatable]


def _max_attempts():
    return max(1, int(getattr(settings, "OUTBOX_MAX_ATTEMPTS", 5)))


def record(kind, key, payload=None):
    """Write the event in the current transaction and, once it commits, queue
    its delivery. Idempotent per key: returns (event, queued). An event that
    was skipped, so never sent, is put back in line (a post that was
    unpublished before its announcement went out, and published again)."""
    if kind not in HANDLERS:
        raise ValueError(f"no outbox handler for {kind!r}")
    key = key[:200]
    try:
        with transaction.atomic():
            event = OutboxEvent.objects.create(
                kind=kind, key=key, payload=payload or {}, max_attempts=_max_attempts(),
            )
    except IntegrityError:
        event = OutboxEvent.objects.get(key=key)
        if not _back_in_line(event.pk, OutboxEvent.STATE_SKIPPED):
            return event, False
        event.refresh_from_db()
    transaction.on_commit(lambda: _queue_delivery(event.pk))
    return event, True


def _back_in_line(event_id, *states):
    return bool(OutboxEvent.objects.filter(pk=event_id, state__in=states).update(
        state=OutboxEvent.STATE_PENDING, max_attempts=F("attempts") + _max_attempts(),
        next_attempt_at=timezone.now(), finished_at=None, last_error="",
    ))


def _queue_delivery(event_id, at=None):
    """Hand delivery to the worker. Never raises: if Redis is down the event
    stays pending, and the worker's sweep (core.worker) picks it up."""
    from . import jobs

    try:
        if at:
            jobs.enqueue_at(at, "core.outbox.deliver_event_job", event_id)
        else:
            jobs.enqueue("core.outbox.deliver_event_job", event_id)
        return True
    except Exception as exc:  # noqa: BLE001 - queue outage must not break the request
        logger.warning("Could not queue outbox event %s; it stays pending: %s", event_id, exception_outline(exc))
        return False


def _due(now):
    return OutboxEvent.objects.filter(
        Q(state=OutboxEvent.STATE_PENDING, next_attempt_at__lte=now)
        | Q(state=OutboxEvent.STATE_DELIVERING, lease_until__lt=now)
    ).order_by("next_attempt_at", "id")


def _claim(event_id, now):
    """Conditional UPDATE: only one deliverer holds an event at a time. An
    expired lease is taken over only where repeating does no harm."""
    claimed = OutboxEvent.objects.filter(pk=event_id).filter(
        Q(state=OutboxEvent.STATE_PENDING, next_attempt_at__lte=now)
        | Q(state=OutboxEvent.STATE_DELIVERING, lease_until__lt=now, kind__in=_repeatable_kinds())
    ).update(
        state=OutboxEvent.STATE_DELIVERING,
        lease_until=now + timedelta(seconds=LEASE_SECONDS),
        attempts=F("attempts") + 1,
    )
    return OutboxEvent.objects.get(pk=event_id) if claimed else None


def _close(event_id, state, error="", **where):
    return OutboxEvent.objects.filter(pk=event_id, state=OutboxEvent.STATE_DELIVERING, **where).update(
        state=state, finished_at=timezone.now(), lease_until=None, last_error=error[:200],
    )


def _report(event_id, name, error):
    """An event that will not move on by itself: somebody has to look."""
    event = OutboxEvent.objects.get(pk=event_id)
    logger.error("Outbox event %s (%s) stopped as %s after %s attempt(s): %s",
                 event.pk, event.kind, event.state, event.attempts, error)
    emit(name, FAILED, outbox_id=event.pk, kind=event.kind, attempts=event.attempts, error=error)


def _abandoned(event_id, now):
    """An event whose deliverer died and that must not be repeated."""
    error = "the process stopped during delivery"
    if not _close(event_id, OutboxEvent.STATE_UNCLEAR, error, lease_until__lt=now):
        return None
    _report(event_id, "outbox.unclear", error)
    return OutboxEvent.STATE_UNCLEAR


def deliver(event_id):
    """Run one event's handler if it is due. Returns the resulting state, or
    None when there was nothing to do (already done, held by another
    deliverer, or not yet due)."""
    now = timezone.now()
    event = _claim(event_id, now)
    if event is None:
        return _abandoned(event_id, now)
    known = HANDLERS.get(event.kind)
    try:
        if known is None:
            # Recorded by a newer version (a rollback): kept, not dropped.
            raise NotDelivered("this version has no handler for the kind")
        known.run(event.payload)
    except Skip as exc:
        _close(event.pk, OutboxEvent.STATE_SKIPPED, str(exc))
        return OutboxEvent.STATE_SKIPPED
    except Exception as exc:  # noqa: BLE001 - whatever the provider's client raises
        surely_not_done = isinstance(exc, NotDelivered)
        # The type otherwise, never the text: it may echo payload or secrets.
        error = str(exc)[:200] if surely_not_done else type(exc).__name__
        if known is not None and not known.repeatable and not surely_not_done:
            _close(event.pk, OutboxEvent.STATE_UNCLEAR, error)
            _report(event.pk, "outbox.unclear", error)
            return OutboxEvent.STATE_UNCLEAR
        if event.attempts >= event.max_attempts:
            _close(event.pk, OutboxEvent.STATE_FAILED, error)
            _report(event.pk, "outbox.failed", error)
            return OutboxEvent.STATE_FAILED
        delay = BACKOFF_SECONDS[min(event.attempts - 1, len(BACKOFF_SECONDS) - 1)]
        # One instant for the row and the queue, without a fraction: a job
        # that came a moment early would find its event not yet due, and
        # nothing would follow until the next sweep.
        again = timezone.now().replace(microsecond=0) + timedelta(seconds=delay)
        OutboxEvent.objects.filter(pk=event.pk, state=OutboxEvent.STATE_DELIVERING).update(
            state=OutboxEvent.STATE_PENDING, lease_until=None, last_error=error, next_attempt_at=again,
        )
        logger.warning("Outbox event %s (%s) attempt %s failed (%s); retry in %ss",
                       event.pk, event.kind, event.attempts, error, delay)
        _queue_delivery(event.pk, at=again)
        return OutboxEvent.STATE_PENDING
    _close(event.pk, OutboxEvent.STATE_DELIVERED)
    return OutboxEvent.STATE_DELIVERED


def deliver_event_job(event_id):
    return deliver(event_id) or "not-claimable"


def queue_due(limit=100):
    """Hand overdue events to the worker again: the job was lost (Redis was
    down at commit, the queue was flushed) or its process died. Returns
    (queued, due). If the job was not lost after all, the second one finds
    the event taken. Stops at the first refusal: the queue is down, and the
    events stay pending for the next sweep."""
    due = list(_due(timezone.now()).values_list("pk", flat=True)[:limit])
    queued = 0
    for event_id in due:
        if not _queue_delivery(event_id):
            break
        queued += 1
    return queued, len(due)


def dispatch_due(limit=100):
    """Deliver overdue events in this process (`outbox_dispatch --direct`,
    for a setup without a worker)."""
    due = list(_due(timezone.now()).values_list("pk", flat=True)[:limit])
    return [(event_id, deliver(event_id)) for event_id in due]


def needing_attention():
    """{state: number} of the events that wait for an operator."""
    return dict(
        OutboxEvent.objects
        .filter(state__in=OutboxEvent.STOPPED_STATES)
        .order_by().values_list("state").annotate(Count("pk"))
    )


def retry(event_id, **who):
    """Send a stopped event (again). For an unclear one, only after checking
    that it did not arrive. False if the event is not a stopped one."""
    if not _back_in_line(event_id, *OutboxEvent.STOPPED_STATES):
        return False
    emit("outbox.retry", SUCCESS, outbox_id=event_id, **who)
    transaction.on_commit(lambda: _queue_delivery(event_id))
    return True


def settle(event_id, **who):
    """Close a stopped event that did arrive, or is no longer wanted."""
    if not OutboxEvent.objects.filter(pk=event_id, state__in=OutboxEvent.STOPPED_STATES).update(
        state=OutboxEvent.STATE_SETTLED, finished_at=timezone.now(),
    ):
        return False
    emit("outbox.settle", SUCCESS, outbox_id=event_id, **who)
    return True
