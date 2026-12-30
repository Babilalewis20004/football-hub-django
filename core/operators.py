"""For management commands that an operator runs by hand."""
import getpass

from django.core.management.base import CommandError
from django.db import connection

OWNER_ONLY = (
    "Records past retention are deleted by the schema owner, not by the role the site runs with. In "
    "Docker: docker compose run --rm ops python manage.py {command} ... Nothing was deleted."
)


def operator_name():
    """Who started this command, for the security log."""
    try:
        return getpass.getuser()
    except Exception:  # no passwd entry, e.g. an arbitrary container uid
        return "unknown"


def require_table_owner(command, *models):
    """Stop unless this process's database role owns the models' tables.

    Triggers already protect some of these tables from the site's role. This
    says so before anything is touched, and covers the tables without one.
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relname = ANY(%s::text[]) "
            "AND pg_has_role(current_user, c.relowner, 'MEMBER')",
            [[model._meta.db_table for model in models]],
        )
        owned = cursor.fetchone()[0]
    if owned != len(models):
        raise CommandError(OWNER_ONLY.format(command=command))
