"""Reconcile the assistant's durable state (TM-17, brief I).

    manage.py assistant_reconcile            # report only
    manage.py assistant_reconcile --apply    # settle + re-queue

* Usage reservations past their expiry (the process that held them died)
  are settled at their full reserved amount, exactly once each: a UsageEvent
  is unique per reservation, so re-running is harmless. Those whose call
  never began are settled at nothing.
* Posts whose assistant chunks are missing, from another revision, or that
  are no longer published are listed, and with --apply re-indexed through
  the job queue (or inline with --inline).

* With --reservation ID, --input-tokens, --output-tokens and --cost-usd:
  record what the provider's own usage report says about one call that was
  charged an estimate. Only a higher figure adds anything, and only once.

Safe to run from cron at any interval. Prints counts only.
"""
import uuid
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from assistant import ledger
from assistant.indexing import index_post, stale_index_post_ids
from assistant.models import UsageReservation
from assistant.tasks import enqueue_post_index
from core.operators import operator_name
from core.security_events import SUCCESS, emit


class Command(BaseCommand):
    help = 'Settle expired usage reservations and repair stale assistant indexes.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Make changes (default: report only).')
        parser.add_argument('--inline', action='store_true', help='Re-index in this process instead of queueing.')
        parser.add_argument('--limit', type=int, default=500)
        parser.add_argument('--reservation', type=uuid.UUID)
        parser.add_argument('--input-tokens', type=int, default=0)
        parser.add_argument('--output-tokens', type=int, default=0)
        parser.add_argument('--cost-usd', type=Decimal, default=Decimal(0))

    def handle(self, *args, apply=False, inline=False, limit=500, **options):
        if options['reservation'] is not None:
            return self._one(apply=apply, **options)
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
            emit('assistant.reconcile', SUCCESS, operator=operator_name(), settled=settled, reindexed=requeued)

        self.stdout.write(
            f'expired_reservations={expired} settled={settled} '
            f'stale_index_posts={len(stale)} reindexed={requeued} apply={apply}'
        )

    def _one(self, *, apply, reservation, input_tokens, output_tokens, cost_usd, **options):
        if min(input_tokens, output_tokens, cost_usd) < 0:
            raise CommandError('Reported usage cannot be negative.')
        if not UsageReservation.objects.filter(pk=reservation).exists():
            raise CommandError('No such reservation.')
        if not apply:
            self.stdout.write('report only; add --apply to record this usage')
            return
        event = ledger.reconcile_usage(
            reservation, input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost_usd)
        if event is not None:
            emit('assistant.reconcile', SUCCESS, operator=operator_name(), reservation=str(reservation))
        self.stdout.write(
            'nothing to add: the charge already covers it' if event is None else
            f'recorded {event.input_tokens}+{event.output_tokens} tokens, {event.cost_usd} USD ({event.outcome})'
        )
