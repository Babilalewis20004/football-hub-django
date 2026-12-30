"""Reconcile the application role Groups to blog.roles.ROLE_PERMISSIONS.

    manage.py setup_roles            create/repair the groups, report changes
    manage.py setup_roles --check    report drift only; exit 1 if any

Runs in one transaction under a PostgreSQL advisory lock, so concurrent runs
(two containers starting) serialize. A permission named in the manifest that
does not exist is an error (run migrations first), never silently skipped.
"""
from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from blog.roles import ADVISORY_LOCK_KEY, ROLE_PERMISSIONS
from core.security_events import FAILED, SUCCESS, emit


def _lock():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ADVISORY_LOCK_KEY])


def resolve(manifest_entries):
    wanted = set(manifest_entries)
    found = {
        (p.content_type.app_label, p.codename): p
        for p in Permission.objects.select_related("content_type").filter(
            codename__in={codename for _, codename in wanted}
        )
        if (p.content_type.app_label, p.codename) in wanted
    }
    missing = wanted - set(found)
    if missing:
        raise CommandError("Permissions not found (run migrations first): "
                           + ", ".join(sorted(f"{a}.{c}" for a, c in missing)))
    return found


def reconcile(check=False):
    """Returns {group: (added, removed)} for every group that differed."""
    drift = {}
    with transaction.atomic():
        _lock()
        for name, entries in ROLE_PERMISSIONS.items():
            wanted = resolve(entries)
            group = Group.objects.filter(name=name).first()
            if group is None:
                drift[name] = (sorted(f"{a}.{c}" for a, c in wanted), [])
                if not check:
                    group = Group.objects.create(name=name)
                    group.permissions.set(wanted.values())
                continue
            current = {
                (p.content_type.app_label, p.codename): p
                for p in group.permissions.select_related("content_type")
            }
            added = set(wanted) - set(current)
            removed = set(current) - set(wanted)
            if added or removed:
                drift[name] = (sorted(f"{a}.{c}" for a, c in added), sorted(f"{a}.{c}" for a, c in removed))
                if not check:
                    group.permissions.set(wanted.values())
        if check:
            transaction.set_rollback(True)
    return drift


class Command(BaseCommand):
    help = "Create the Football Hub role groups and reconcile their permissions to blog.roles."

    def add_arguments(self, parser):
        parser.add_argument("--check", action="store_true",
                            help="Report drift without changing anything; exit 1 if any.")

    def handle(self, *args, check=False, **options):
        drift = reconcile(check=check)
        for name, (added, removed) in sorted(drift.items()):
            verb = "would change" if check else "changed"
            self.stdout.write(f"{name}: {verb}: +{added or '[]'} -{removed or '[]'}")
        emit("roles.reconcile", FAILED if check and drift else SUCCESS, actor=None, check=check,
             groups_differing=len(drift))
        if check and drift:
            raise CommandError(f"Role permission drift in {len(drift)} group(s).", returncode=1)
        if not drift:
            self.stdout.write(self.style.SUCCESS("Role groups match blog.roles."))
        else:
            self.stdout.write(self.style.SUCCESS("Roles created and updated successfully."))
