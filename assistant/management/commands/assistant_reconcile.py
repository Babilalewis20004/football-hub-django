"""Reconcile the assistant's durable state (TM-17, brief I).

    manage.py assistant_reconcile            # report only
    manage.py assistant_reconcile --apply    # settle + re-queue

* Usage reservations past their expiry (the process that held them died)
  are settled at their full reserved amount, exactly once each: a UsageEvent
  is unique per reservation, so re-running is harmless.
* Posts whose assistant chunks are missing, from another revision, or that
  are no longer published are listed, and with --apply re-indexed through
  the job queue (or inline with --inline).

Safe to run from cron at any interval. Prints counts only.
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from assistant import ledger
from assistant.indexing import index_post, stale_index_post_ids
from assistant.models import UsageReservation
from assistant.tasks import enqueue_post_index
from core.security_events import SUCCESS, emit


class Command(BaseCommand):
    help = 'Settle expired usage reservations and repair stale assistant indexes.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Make changes (default: report only).')
        parser.add_argument('--inline', action='store_true', help='Re-index in this process instead of queueing.')
        parser.add_argument('--limit', type=int, default=500)

    def handle(self, *args, apply=False, inline=False, limit=500, **options):
        expired = UsageReservation.objects.filter(
            state=UsageReservation.STATE_ACTIVE, expires_at__lt=timezone.now(),
        ).count()
        stale = stale_index_post_ids()[:limit]

        settled = requeued = 0
        if apply:
            settled = ledger.reconcile_expired(limit=limit)
            for post_id in stale:
                if inline:
                    index_post(post_id)
                    requeued += 1
                elif enqueue_post_index(post_id):
                    requeued += 1
            emit('assistant.reconcile', SUCCESS, settled=settled, reindexed=requeued)

        self.stdout.write(
            f'expired_reservations={expired} settled={settled} '
            f'stale_index_posts={len(stale)} reindexed={requeued} apply={apply}'
        )
