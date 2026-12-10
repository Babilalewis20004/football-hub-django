"""Daily health figures for the assistant rollout (see the ADR runbook).

Reads the Message ledger (turns, outcomes, feedback, tokens, spend,
latency), handoff chats, and the per-day refusal counters the API keeps in
the cache. Aggregates only: no conversation text is printed.
"""
import json
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from assistant import guardrails
from assistant.models import Message
from chat.models import ChatSession


def percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return ordered[index]


def rate(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


class Command(BaseCommand):
    help = 'Per-day assistant usage, quality and cost figures for monitoring a rollout.'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=7, help='How many days back, including today (default 7).')
        parser.add_argument('--json', action='store_true', dest='as_json', help='Print JSON instead of a table.')

    def handle(self, *args, days, as_json, **options):
        if not 1 <= days <= 90:
            raise CommandError('--days must be between 1 and 90.')

        today = timezone.localdate()
        first_day = today - timedelta(days=days - 1)
        start = timezone.make_aware(datetime.combine(first_day, time.min))
        replies = Message.objects.filter(role=Message.ROLE_ASSISTANT, created_at__gte=start)

        per_day = {
            row['day']: row
            for row in replies.annotate(day=TruncDate('created_at')).values('day').annotate(
                turns=Count('id'),
                users=Count('conversation__user', distinct=True),
                complete=Count('id', filter=Q(status=Message.STATUS_COMPLETE)),
                errors=Count('id', filter=Q(status=Message.STATUS_ERROR)),
                cancelled=Count('id', filter=Q(status=Message.STATUS_CANCELLED)),
                blocked=Count('id', filter=Q(status=Message.STATUS_BLOCKED)),
                thumbs_up=Count('id', filter=Q(feedback=1)),
                thumbs_down=Count('id', filter=Q(feedback=-1)),
                input_tokens=Sum('input_tokens'),
                output_tokens=Sum('output_tokens'),
                spend=Sum('cost_usd'),
            )
        }
        latencies: dict = {}
        for day, latency in (
            replies.filter(status=Message.STATUS_COMPLETE, latency_ms__isnull=False)
            .annotate(day=TruncDate('created_at')).values_list('day', 'latency_ms')
        ):
            latencies.setdefault(day, []).append(latency)
        handoffs = dict(
            ChatSession.objects.filter(conversation__isnull=False, created_at__gte=start)
            .annotate(day=TruncDate('created_at')).values('day').annotate(n=Count('id')).values_list('day', 'n')
        )

        rows = []
        for offset in range(days):
            day = first_day + timedelta(days=offset)
            data = per_day.get(day, {})
            turns = data.get('turns', 0)
            refused = guardrails.rejection_counts(day)
            refused_total = sum(refused.values())
            rated = data.get('thumbs_up', 0) + data.get('thumbs_down', 0)
            rows.append({
                'day': day.isoformat(),
                'turns': turns,
                'users': data.get('users', 0),
                'error_rate_pct': rate(data.get('errors', 0), turns),
                'cancel_rate_pct': rate(data.get('cancelled', 0), turns),
                'blocked': data.get('blocked', 0),
                'thumbs_up': data.get('thumbs_up', 0),
                'thumbs_down': data.get('thumbs_down', 0),
                'thumbs_down_rate_pct': rate(data.get('thumbs_down', 0), rated),
                'input_tokens': data.get('input_tokens') or 0,
                'output_tokens': data.get('output_tokens') or 0,
                'spend_usd': float(data.get('spend') or Decimal('0')),
                'latency_p50_ms': percentile(latencies.get(day, []), 50),
                'latency_p95_ms': percentile(latencies.get(day, []), 95),
                'handoffs': handoffs.get(day, 0),
                'refused': refused,
                'refused_rate_pct': rate(refused_total, turns + refused_total),
            })

        month_spend = float(guardrails.monthly_spend())
        summary = {
            'days': rows,
            'month_to_date_spend_usd': round(month_spend, 4),
            'monthly_budget_usd': settings.ASSISTANT_MONTHLY_BUDGET_USD,
            'rollout': {
                'enabled': settings.ASSISTANT_ENABLED,
                'staff_only': settings.ASSISTANT_STAFF_ONLY,
                'percent': settings.ASSISTANT_ROLLOUT_PERCENT,
            },
        }

        if as_json:
            self.stdout.write(json.dumps(summary, indent=2, default=str))
            return
        self._print_table(summary)

    def _print_table(self, summary):
        def fmt(value, suffix=''):
            return '-' if value is None else f'{value}{suffix}'

        rollout = summary['rollout']
        self.stdout.write(
            f"Rollout: enabled={rollout['enabled']} staff_only={rollout['staff_only']} "
            f"percent={rollout['percent']}"
        )
        header = (f"{'day':<10} {'turns':>5} {'users':>5} {'err%':>5} {'stop%':>5} {'blk':>3} "
                  f"{'+1':>4} {'-1':>4} {'-1%':>5} {'tok in':>8} {'tok out':>8} {'spend$':>8} "
                  f"{'p50ms':>6} {'p95ms':>6} {'hand':>4} {'refused':>7} {'ref%':>5}")
        self.stdout.write(header)
        self.stdout.write('-' * len(header))
        for r in summary['days']:
            self.stdout.write(
                f"{r['day']:<10} {r['turns']:>5} {r['users']:>5} {fmt(r['error_rate_pct']):>5} "
                f"{fmt(r['cancel_rate_pct']):>5} {r['blocked']:>3} {r['thumbs_up']:>4} {r['thumbs_down']:>4} "
                f"{fmt(r['thumbs_down_rate_pct']):>5} {r['input_tokens']:>8} {r['output_tokens']:>8} "
                f"{r['spend_usd']:>8.4f} {fmt(r['latency_p50_ms']):>6} {fmt(r['latency_p95_ms']):>6} "
                f"{r['handoffs']:>4} {sum(r['refused'].values()):>7} {fmt(r['refused_rate_pct']):>5}"
            )
        budget = summary['monthly_budget_usd']
        spend = summary['month_to_date_spend_usd']
        self.stdout.write(
            f"\nMonth to date: ${spend:.4f} of ${budget:.2f} "
            f"({rate(spend, budget) if budget else '-'}%)."
        )
        self.stdout.write('Refusals by code (window): ' + ', '.join(
            f"{code}={sum(r['refused'][code] for r in summary['days'])}" for code in guardrails.REJECTION_CODES
        ))
