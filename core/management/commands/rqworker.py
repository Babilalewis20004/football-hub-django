"""The background worker, with safe settings only.

    manage.py rqworker

Replaces django-rq's command of the same name (`core` comes before
`django_rq` in INSTALLED_APPS). That one, started without options, loads jobs
with pickle and calls any function they name; whoever can write to the queue
would then run code here. This one takes the project's job class, serializer
and queue by default and refuses to start with any others, so a forgotten or
mistyped option stops the worker instead of weakening it.
"""
from django.core.management.base import CommandError
from django_rq.management.commands.rqworker import Command as RqWorkerCommand

from core.jobs import job_queue_name

REQUIRED = {
    "job_class": "core.jobs.AllowlistedJob",
    "serializer": "rq.serializers.JSONSerializer",
    "worker_class": "core.worker.RecoveringWorker",
}


class Command(RqWorkerCommand):
    help = "Run the background worker on the project's queue (allowlisted JSON jobs only)."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        # The scheduler runs delayed retries; without it they never happen.
        parser.set_defaults(with_scheduler=True, **REQUIRED)

    def handle(self, *args, **options):
        queue = job_queue_name()
        if set(args) - {queue}:
            raise CommandError(f"This worker only serves the queue {queue!r}. "
                               "Move old jobs there with `manage.py migrate_legacy_jobs`.")
        for name, value in REQUIRED.items():
            if options.get(name) != value:
                raise CommandError(f"--{name.replace('_', '-')} must be {value} (or left out).")
        if options.get("queue_class"):
            raise CommandError("--queue-class is not supported.")
        return super().handle(queue, **options)
