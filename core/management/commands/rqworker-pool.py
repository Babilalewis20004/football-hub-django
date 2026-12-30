"""Replaces django-rq's worker pool, whose defaults load pickled jobs and
which could not be held to the checks of core/management/commands/rqworker.py."""
import argparse

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Not supported; run `manage.py rqworker` (more than once, for more workers)."

    def add_arguments(self, parser):
        parser.add_argument("anything", nargs=argparse.REMAINDER)

    def handle(self, *args, **options):
        raise CommandError(self.help)
