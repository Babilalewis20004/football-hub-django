"""Retention for the append-only audit and spend ledgers (brief E).

    manage.py prune_audit_records            # report what would go
    manage.py prune_audit_records --apply    # delete it

Defaults (settings, overridable per run):

* AccountSecurityEvent: AUDIT_RETENTION_DAYS (365)
* UsageEvent:           USAGE_RETENTION_DAYS (400; budgets only need the
                        current month, the rest is for cost reporting)
* LoginAttempt:         LOGIN_ATTEMPT_RETENTION_DAYS (180; names and
                        addresses of everybody who tried to sign in)
* UsageReservation:     settled/expired ones after 30 days (mutable working
                        rows, never part of the record)
* OutboxEvent:          finished ones after 30 days (failed and unclear ones
                        are kept for review)

Deleting ledger rows needs the table owner role: core migrations 0002 and
0004 make PostgreSQL refuse DELETE from the application role. In Docker the
`ops` service has it:

    docker compose run --rm ops python manage.py prune_audit_records --apply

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
from core.operators import operator_name, require_table_owner
from core.security_events import SUCCESS, emit
from users.models import AccountSecurityEvent, LoginAttempt


class Command(BaseCommand):
    help = 'Delete audit/usage records past their retention period (run as the schema owner).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--audit-days', type=int, default=None)
        parser.add_argument('--usage-days', type=int, default=None)
        parser.add_argument('--login-days', type=int, default=None)
        parser.add_argument('--reservation-days', type=int, default=30)

    def handle(self, *args, apply=False, audit_days=None, usage_days=None, login_days=None,
               reservation_days=30, **options):
        audit_days = settings.AUDIT_RETENTION_DAYS if audit_days is None else audit_days
        usage_days = settings.USAGE_RETENTION_DAYS if usage_days is None else usage_days
        login_days = settings.LOGIN_ATTEMPT_RETENTION_DAYS if login_days is None else login_days
        for name, value in (('audit-days', audit_days), ('usage-days', usage_days), ('login-days', login_days),
                            ('reservation-days', reservation_days)):
            if value < 30:
                raise CommandError(f'--{name} must be at least 30')

        now = timezone.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        usage_cutoff = min(now - timedelta(days=usage_days), month_start)

        audit = AccountSecurityEvent.objects.filter(occurred_at__lt=now - timedelta(days=audit_days))
        usage = UsageEvent.objects.filter(created_at__lt=usage_cutoff)
        logins = LoginAttempt.objects.filter(timestamp__lt=now - timedelta(days=login_days))
        reservations = UsageReservation.objects.exclude(state=UsageReservation.STATE_ACTIVE).filter(
            created_at__lt=now - timedelta(days=reservation_days),
        )
        outbox = OutboxEvent.objects.filter(
            state__in=OutboxEvent.FINISHED_STATES,
            created_at__lt=now - timedelta(days=reservation_days),
        )
        counts = {'audit': audit.count(), 'usage': usage.count(), 'logins': logins.count(),
                  'reservations': reservations.count(), 'outbox': outbox.count()}

        if apply:
            require_table_owner('prune_audit_records', AccountSecurityEvent, UsageEvent, LoginAttempt)
            try:
                with transaction.atomic():
                    audit._raw_delete(audit.db)
                    usage._raw_delete(usage.db)
                    logins._raw_delete(logins.db)
                    reservations.delete()
                    outbox.delete()
            except DatabaseError as exc:
                raise CommandError(
                    'The database refused the deletion. Ledger rows can only be deleted by the table '
                    'owner role (run this the way migrations run). Nothing was deleted.'
                ) from exc
            emit('audit.prune', SUCCESS, operator=operator_name(), **counts,
                 audit_days=audit_days, usage_days=usage_days, login_days=login_days)

        self.stdout.write(' '.join(f'{name}={count}' for name, count in counts.items()) + f' apply={apply}')
