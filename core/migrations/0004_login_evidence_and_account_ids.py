"""Records the application cannot rewrite, and account ids that cannot be
swapped (Stage 12-E, E4).

* users_loginattempt becomes insert-only for the application role: it records
  who tried to sign in, from where, and with what result. Lockouts are decided
  from users_loginthrottle, which stays mutable, so nothing the site does
  needs to change or remove these rows. The schema owner deletes old ones
  with `manage.py prune_audit_records` (dry run first).
* An account's id cannot change. Migration 0003 accepts a cleared user link
  in the ledgers only when that account no longer exists; changing the id in
  the same transaction made an existing account look deleted. No code ever
  changes an id, and the schema owner is not restricted.
* django_migrations, the list of applied migrations, becomes read-only for
  the application role. By writing to it, a site that was taken over could
  have made the next upgrade skip a migration, such as one that installs a
  guard like these.

As in 0002, this limits the application role. The owner can still edit rows
or drop the triggers; it is not immutable storage. PostgreSQL only.
"""
from django.db import migrations

OWNER_ONLY = r"""
CREATE OR REPLACE FUNCTION fh_owner_only_guard() RETURNS trigger
LANGUAGE plpgsql AS $fh$
DECLARE
    owner_role name;
BEGIN
    SELECT pg_get_userbyid(c.relowner) INTO owner_role FROM pg_class c WHERE c.oid = TG_RELID;
    IF pg_has_role(current_user, owner_role, 'MEMBER') THEN
        IF TG_LEVEL = 'STATEMENT' THEN
            RETURN NULL;
        END IF;
        RETURN COALESCE(NEW, OLD);
    END IF;
    RAISE EXCEPTION 'owner-only: % on % is restricted to the table owner', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'insufficient_privilege';
END
$fh$;
"""

TRIGGERS = (
    ('fh_insert_only_row', 'users_loginattempt', 'BEFORE UPDATE OR DELETE', 'ROW', ''),
    ('fh_insert_only_truncate', 'users_loginattempt', 'BEFORE TRUNCATE', 'STATEMENT', ''),
    ('fh_account_id_fixed', 'users_customuser', 'BEFORE UPDATE OF id', 'ROW',
     'WHEN (OLD.id IS DISTINCT FROM NEW.id) '),
    ('fh_migration_list_row', 'django_migrations', 'BEFORE INSERT OR UPDATE OR DELETE', 'ROW', ''),
    ('fh_migration_list_truncate', 'django_migrations', 'BEFORE TRUNCATE', 'STATEMENT', ''),
)


def _run(schema_editor, sql):
    # params=None: sent as-is, so the % placeholders of RAISE survive.
    schema_editor.execute(sql, params=None)


def install(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    _run(schema_editor, OWNER_ONLY)
    for name, table, events, level, when in TRIGGERS:
        _run(schema_editor, f'DROP TRIGGER IF EXISTS {name} ON {table}')
        _run(schema_editor, f'CREATE TRIGGER {name} {events} ON {table} '
                            f'FOR EACH {level} {when}EXECUTE FUNCTION fh_owner_only_guard()')


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    for name, table, _, _, _ in TRIGGERS:
        _run(schema_editor, f'DROP TRIGGER IF EXISTS {name} ON {table}')
    _run(schema_editor, 'DROP FUNCTION IF EXISTS fh_owner_only_guard()')


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0003_audit_attribution'),
        ('users', '0009_stage12e_username_and_key_guards'),
    ]

    operations = [
        migrations.RunPython(install, uninstall),
    ]
