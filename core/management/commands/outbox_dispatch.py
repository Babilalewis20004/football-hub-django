"""Announcements that are overdue, failed or unclear (core.outbox).

    manage.py outbox_dispatch                    queue overdue events for the worker
    manage.py outbox_dispatch --direct           deliver them in this process instead
    manage.py outbox_dispatch --list             show the events that stopped
    manage.py outbox_dispatch --retry 7 --reason "not in the channel"
    manage.py outbox_dispatch --settle 7 --reason "it did arrive"

The worker sweeps by itself when it starts and every ten minutes
(core.worker); this command does the same on demand and is safe to run beside
it. Only the worker holds the providers' credentials, so --direct is for a
setup in which one process does everything.

A stopped event is `failed` (its attempts are used up) or `unclear` (it may
have arrived, and must not be repeated). Look in the channel before retrying
an unclear one.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core import outbox
from core.models import OutboxEvent
from core.operators import operator_name


class Command(BaseCommand):
    help = "Queue overdue outbox events, or show and settle the ones that stopped."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--reason", default="", help="Why, for the security log (--retry, --settle).")
        what = parser.add_mutually_exclusive_group()
        what.add_argument("--direct", action="store_true")
        what.add_argument("--list", action="store_true", dest="list_stopped")
        what.add_argument("--retry", type=int, metavar="ID")
        what.add_argument("--settle", type=int, metavar="ID")

    def handle(self, *args, limit=100, reason="", direct=False, list_stopped=False, retry=None, settle=None,
               **options):
        if retry is not None or settle is not None:
            return self._decide(outbox.retry if settle is None else outbox.settle,
                                retry if settle is None else settle, reason.strip())
        if list_stopped:
            return self._list(limit)

        if direct:
            if settings.SERVICE not in ("", "worker"):
                raise CommandError("--direct needs the providers' credentials, which only the worker has. "
                                   "Leave it out to queue the events for the worker.")
            states = [state or "not-claimable" for _, state in outbox.dispatch_due(limit=limit)]
            summary = ", ".join(f"{state}: {states.count(state)}" for state in sorted(set(states))) or "nothing due"
        else:
            queued, due = outbox.queue_due(limit=limit)
            if queued < due:
                raise CommandError(f"the queue cannot be reached; {due - queued} event(s) stay pending")
            summary = f"queued: {queued}" if due else "nothing due"
        stopped = outbox.needing_attention()
        if stopped:
            summary += "; stopped, see --list: " + ", ".join(f"{n} {state}" for state, n in sorted(stopped.items()))
        self.stdout.write(summary)

    def _list(self, limit):
        events = OutboxEvent.objects.filter(state__in=OutboxEvent.STOPPED_STATES).order_by("id")[:limit]
        for event in events:
            self.stdout.write(f"{event.pk}  {event.state}  {event.key}  attempts={event.attempts}  "
                              f"{event.created_at:%Y-%m-%d %H:%M}  {event.last_error}")
        if not events:
            self.stdout.write("no stopped events")

    def _decide(self, action, event_id, reason):
        if not reason:
            raise CommandError("--reason is required.")
        if not action(event_id, operator=operator_name(), reason=reason):
            raise CommandError(f"Event {event_id} is not a stopped event (see --list).")
        self.stdout.write(f"{action.__name__}: event {event_id}")
