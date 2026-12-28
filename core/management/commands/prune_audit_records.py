"""Retention for the append-only audit and spend ledgers (brief E).

    manage.py prune_audit_records            # report what would go
    manage.py prune_audit_records --apply    # delete it

Defaults (settings, overridable per run):

* AccountSecurityEvent: AUDIT_RETENTION_DAYS (365)
* UsageEvent:           USAGE_RETENTION_DAYS (400; budgets only need the
                        current month, the rest is for cost reporting)
* UsageReservation:     settled/expired ones after 30 days (mutable working
                        rows, never part of the record)
* OutboxEvent:          delivered/skipped ones after 30 days (failed ones are
                        kept for review)

Deleting ledger rows needs the table owner role: core migration 0002 makes
PostgreSQL refuse DELETE from the application role. Run it the way
migrations run, e.g.

    docker compose run --rm migrate python manage.py prune_audit_records --apply

Prints counts only. Never deletes anything newer than the current month's
start from the usage ledger, whatever the arguments, so a mistaken run
cannot reset this month's budgets.
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction
from django.utils import timezone

from assistant.models import UsageEvent, UsageReservation
from core.models import OutboxEvent
from core.security_events import SUCCESS, emit
from users.models import AccountSecurityEvent


class Command(BaseCommand):
    help = 'Delete audit/usage records past their retention period (run as the schema owner).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--audit-days', type=int, default=None)
        parser.add_argument('--usage-days', type=int, default=None)
        parser.add_argument('--reservation-days', type=int, default=30)

    def handle(self, *args, apply=False, audit_days=None, usage_days=None, reservation_days=30, **options):
        audit_days = audit_days if audit_days is not None else getattr(settings, 'AUDIT_RETENTION_DAYS', 365)
        usage_days = usage_days if usage_days is not None else getattr(settings, 'USAGE_RETENTION_DAYS', 400)
        for name, value in (('audit-days', audit_days), ('usage-days', usage_days), ('reservation-days', reservation_days)):
            if value < 30:
                raise CommandError(f'--{name} must be at least 30')

        now = timezone.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        usage_cutoff = min(now - timedelta(days=usage_days), month_start)

        audit = AccountSecurityEvent.objects.filter(occurred_at__lt=now - timedelta(days=audit_days))
        usage = UsageEvent.objects.filter(created_at__lt=usage_cutoff)
        reservations = UsageReservation.objects.exclude(state=UsageReservation.STATE_ACTIVE).filter(
            created_at__lt=now - timedelta(days=reservation_days),
        )
        outbox = OutboxEvent.objects.filter(
            state__in=(OutboxEvent.STATE_DELIVERED, OutboxEvent.STATE_SKIPPED),
            created_at__lt=now - timedelta(days=reservation_days),
        )
        counts = {'audit': audit.count(), 'usage': usage.count(), 'reservations': reservations.count(),
                  'outbox': outbox.count()}

        if apply:
            try:
                with transaction.atomic():
                    audit._raw_delete(audit.db)
                    usage._raw_delete(usage.db)
                    reservations.delete()
                    outbox.delete()
            except DatabaseError as exc:
                raise CommandError(
                    'The database refused the deletion. Ledger rows can only be deleted by the table '
                    'owner role (run this the way migrations run). Nothing was deleted.'
                ) from exc
            emit('audit.prune', SUCCESS, audit=counts['audit'], usage=counts['usage'],
                 reservations=counts['reservations'], outbox=counts['outbox'],
                 audit_days=audit_days, usage_days=usage_days)

        self.stdout.write(
            f"audit={counts['audit']} usage={counts['usage']} reservations={counts['reservations']} "
            f"outbox={counts['outbox']} apply={apply}"
        )
