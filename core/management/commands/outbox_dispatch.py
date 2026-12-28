"""Deliver due outbox events directly (core.outbox.dispatch_due).

    manage.py outbox_dispatch [--limit N]

A safety net beside the queue: events whose enqueue failed (Redis down at
commit time) or whose lease expired are picked up here. Safe to run
alongside the worker - claims are conditional updates. Scheduling it (cron,
a systemd timer) is an operator decision; nothing installs a scheduler.
"""
from collections import Counter

from django.core.management.base import BaseCommand

from core.outbox import dispatch_due


class Command(BaseCommand):
    help = "Deliver due transactional-outbox events once."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)

    def handle(self, *args, limit=100, **options):
        results = Counter(state or "not-claimable" for _, state in dispatch_due(limit=limit))
        self.stdout.write(", ".join(f"{k}: {v}" for k, v in sorted(results.items())) or "nothing due")
