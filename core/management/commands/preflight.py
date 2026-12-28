"""Refuse to start with a configuration or database that is not safe.

    manage.py preflight

docker/entrypoint.sh runs it before the web server and the worker. It
changes nothing and prints no secret. It fails (exit 2) on:

* any system-check error, including the deployment checks when DEBUG is off or PRODUCTION is on
  (key files missing or malformed; with PRODUCTION=True, insecure transport);
* a migration of this version that the database has not had, so a failed or
  skipped migration never leaves new code running on an old schema;
* stored authenticator secrets whose key is missing, wrong or retired.

A database that is *ahead* of this code (a rollback) is only a warning: see
the rollback section of docs/security/operations-security.md.
"""
from django.conf import settings
from django.core import checks
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader

from users import mfa_secrets


class Command(BaseCommand):
    help = "Check configuration, migrations and MFA keys before starting; changes nothing."
    requires_system_checks = []  # run below, with the deployment checks

    def handle(self, *args, **options):
        problems = []
        for message in checks.run_checks(include_deployment_checks=settings.PRODUCTION or not settings.DEBUG):
            if message.is_silenced():
                continue
            if message.level >= checks.ERROR:
                problems.append(f"{message.id}: {message.msg}")
            else:
                self.stdout.write(f"WARNING: {message.id}: {message.msg}")

        loader = MigrationLoader(connection)
        missing = sorted(set(loader.disk_migrations) - set(loader.applied_migrations))
        # A squashed migration may be recorded under the names it replaces.
        missing = [key for key in missing if key in loader.graph.nodes]
        if missing:
            problems.append("migrations not applied: " + ", ".join(".".join(key) for key in missing))
        else:
            ours = {app for app, _ in loader.disk_migrations}
            ahead = [k for k in loader.applied_migrations if k[0] in ours and k not in loader.disk_migrations]
            if ahead:
                self.stdout.write("WARNING: the database has newer migrations: "
                                  + ", ".join(".".join(key) for key in sorted(ahead)))
            found = mfa_secrets.inventory()
            problems += [f"MFA: {line}" for line in found["problems"]]
            for line in found["warnings"]:
                self.stdout.write(f"WARNING: MFA: {line}")

        for line in problems:
            self.stderr.write(f"PROBLEM: {line}")
        if problems:
            raise CommandError(f"preflight failed with {len(problems)} problem(s); not starting", returncode=2)
        self.stdout.write("preflight passed")
