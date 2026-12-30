"""Database-enforced append-only protection for the audit and spend ledgers
(consolidated brief E / TM-17).

Tables: users_accountsecurityevent (account-security audit) and
assistant_usageevent (model spend). For any role that is NOT a member of
the table's owner role (in Docker: football_hub_app, which the web and
worker processes use), PostgreSQL refuses:

* UPDATE, except setting the listed user foreign keys to NULL with every
  other column unchanged: that is what Django's on_delete=SET_NULL does
  when an account is deleted, and it must keep working;
* DELETE and TRUNCATE.

The owner (football_hub_migrator, which runs migrations and the
`prune_audit_records` retention command) and superusers are members of the
owner role and are not restricted. This is protection against the
application role (a compromised web process, an admin-site bug, a stray
`.update()`), NOT immutability against a privileged database operator: the
owner can drop the trigger. Only a copy of the security log on another
machine protects against that (docs/security/operations-security.md, section 5).

PostgreSQL only; on any other backend this migration does nothing.
"""
from django.db import migrations

GUARDED = {
    # table: user foreign keys that SET_NULL may clear
    'users_accountsecurityevent': ['actor_id', 'target_id'],
    'assistant_usageevent': ['user_id'],
}

FUNCTION = r"""
CREATE OR REPLACE FUNCTION fh_append_only_guard() RETURNS trigger
LANGUAGE plpgsql AS $fh$
DECLARE
    nullable text[] := TG_ARGV;
    col text;
    owner_role name;
BEGIN
    SELECT pg_get_userbyid(c.relowner) INTO owner_role FROM pg_class c WHERE c.oid = TG_RELID;
    IF pg_has_role(current_user, owner_role, 'MEMBER') THEN
        IF TG_LEVEL = 'STATEMENT' THEN
            RETURN NULL;
        END IF;
        RETURN COALESCE(NEW, OLD);
    END IF;

    IF TG_OP = 'UPDATE' THEN
        FOREACH col IN ARRAY nullable LOOP
            IF (to_jsonb(NEW) -> col) <> 'null'::jsonb
               AND (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
                RAISE EXCEPTION 'append-only: %.% may only be cleared', TG_TABLE_NAME, col
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
        END LOOP;
        IF (to_jsonb(NEW) - nullable) IS DISTINCT FROM (to_jsonb(OLD) - nullable) THEN
            RAISE EXCEPTION 'append-only: rows of % cannot be modified', TG_TABLE_NAME
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'append-only: % on % is restricted to the table owner', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'insufficient_privilege';
END
$fh$;
"""


def _literal_list(columns):
    return ', '.join(f"'{c}'" for c in columns)


def _run(schema_editor, sql):
    # params=None makes Django send the statement as-is. With the default
    # params=() the PostgreSQL backend interpolates it client-side, and the
    # `%` placeholders of the plpgsql RAISE messages are read as parameters.
    schema_editor.execute(sql, params=None)


def install(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    _run(schema_editor, FUNCTION)
    for table, columns in GUARDED.items():
        args = _literal_list(columns)
        _run(schema_editor, f'DROP TRIGGER IF EXISTS fh_append_only_row ON {table}')
        _run(schema_editor, f'DROP TRIGGER IF EXISTS fh_append_only_truncate ON {table}')
        _run(
            schema_editor,
            f'CREATE TRIGGER fh_append_only_row BEFORE UPDATE OR DELETE ON {table} '
            f'FOR EACH ROW EXECUTE FUNCTION fh_append_only_guard({args})'
        )
        _run(
            schema_editor,
            f'CREATE TRIGGER fh_append_only_truncate BEFORE TRUNCATE ON {table} '
            f'FOR EACH STATEMENT EXECUTE FUNCTION fh_append_only_guard({args})'
        )


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    for table in GUARDED:
        _run(schema_editor, f'DROP TRIGGER IF EXISTS fh_append_only_row ON {table}')
        _run(schema_editor, f'DROP TRIGGER IF EXISTS fh_append_only_truncate ON {table}')
    _run(schema_editor, 'DROP FUNCTION IF EXISTS fh_append_only_guard()')


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0001_initial'),
        ('users', '0007_w1b_account_recovery'),
        ('assistant', '0004_usage_reservations_chunk_revision'),
    ]

    operations = [
        migrations.RunPython(install, uninstall),
    ]
