"""All periodic maintenance in one command (R-17).

    manage.py run_maintenance                      report what each task is
    manage.py run_maintenance --apply              run the application-role tasks
    manage.py run_maintenance --role owner --apply run as the schema owner
    manage.py run_maintenance --task sessions --apply

Tasks run one after another; one that fails is reported and does not stop the
others, and the command then exits 1. Each is safe to repeat and to run beside
the live site. Nothing installs a schedule: examples for cron and systemd are
in docs/security/operations-security.md, "Scheduled maintenance". Backups are
checked on the host, where they are kept: docker/backup/verify_backup.sh.
"""
import logging
import time
from io import StringIO

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

logger = logging.getLogger("core")


def _command(*args, **kwargs):
    def run():
        out = StringIO()
        call_command(*args, stdout=out, stderr=out, **kwargs)
        return " | ".join(out.getvalue().split("\n")).strip(" |")
    return run


# name -> (database role, what it does, function)
TASKS = {
    "reservations": ("app", "settle assistant reservations of crashed calls",
                     _command("assistant_reconcile", apply=True)),
    "outbox": ("app", "queue overdue outbox events for the worker", _command("outbox_dispatch")),
    "roles": ("app", "compare the role groups with their reviewed manifest (blog/roles.py)",
              _command("setup_roles", check=True)),
    "login-throttle": ("app", "delete lapsed login counters", _command("login_throttle", "prune")),
    "recovery": ("app", "delete lapsed recovery, MFA and registration counters and ended enrollment grants",
                 _command("account_recovery", "prune")),
    "sessions": ("app", "delete expired sessions", _command("clearsessions")),
    "mfa-keys": ("app", "check that every stored MFA secret has its key", _command("mfa_secrets", "preflight")),
    "retention": ("owner", "delete audit, usage and sign-in records past retention",
                  _command("prune_audit_records", apply=True)),
    "conversations": ("owner", "delete support chats and AI conversations past the age that is set (none by default)",
                      _command("prune_conversations", apply=True)),
}


class Command(BaseCommand):
    help = "Run the periodic maintenance tasks (report only without --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--role", choices=("app", "owner"), default="app",
                            help="which database role this process uses (selects the tasks)")
        parser.add_argument("--task", action="append", choices=sorted(TASKS))

    def handle(self, *args, apply=False, role="app", task=None, **options):
        names = task or [name for name, (needs, _, _) in TASKS.items() if needs == role]
        failed = []
        for name in names:
            needs, what, run = TASKS[name]
            if not apply:
                self.stdout.write(f"{name} ({needs}): would {what}")
                continue
            started = time.monotonic()
            try:
                result = run()
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - the other tasks must still run
                failed.append(name)
                logger.error("Maintenance task %s failed: %s", name, type(exc).__name__)
                detail = str(exc) if isinstance(exc, CommandError) else type(exc).__name__
                self.stdout.write(f"{name}: FAILED ({detail})")
                continue
            self.stdout.write(f"{name}: ok in {time.monotonic() - started:.1f}s: {result or 'done'}")
        if failed:
            raise CommandError(f"{len(failed)} maintenance task(s) failed: {', '.join(failed)}")
