"""Audit attribution the application role cannot clear (IR-06).

Migration 0002 lets the application role set the user foreign keys of the
two ledgers to NULL, because Django's on_delete=SET_NULL does that when an
account is deleted. It could not tell that from a plain UPDATE hiding who did
something. Now:

* fh_attribution_cleared (deferred constraint trigger): at commit, a cleared
  user link is accepted only if that account no longer exists, that is, if
  it was deleted in the same transaction. Otherwise the transaction fails.
* actor_uid / target_uid / user_uid keep the account id. fh_attribution_ids
  copies them from the foreign keys on INSERT, whatever the client sent, and
  0002's trigger refuses any later change. After a deletion the id is a
  pseudonym: the record still groups by account, the person is not named by
  it. (actor_label / target_label keep the user name for the audit
  retention period, AUDIT_RETENTION_DAYS.)

The schema owner and superusers are not restricted, as in 0002: they can
edit rows or drop the triggers. This is not immutability against a database
operator; ship the security log off-host for that.

Reversing restores 0002's behaviour. PostgreSQL only.
"""
from django.db import migrations

LEDGERS = {
    # table: {foreign key column: pseudonymous id column}
    'users_accountsecurityevent': {'actor_id': 'actor_uid', 'target_id': 'target_uid'},
    'assistant_usageevent': {'user_id': 'user_uid'},
}

CLEARED = r"""
CREATE OR REPLACE FUNCTION fh_attribution_cleared() RETURNS trigger
LANGUAGE plpgsql AS $fh$
DECLARE
    col text;
    was bigint;
    owner_role name;
BEGIN
    SELECT pg_get_userbyid(c.relowner) INTO owner_role FROM pg_class c WHERE c.oid = TG_RELID;
    IF pg_has_role(current_user, owner_role, 'MEMBER') THEN
        RETURN NULL;
    END IF;
    FOREACH col IN ARRAY TG_ARGV LOOP
        was := (to_jsonb(OLD) ->> col)::bigint;
        IF was IS NOT NULL AND (to_jsonb(NEW) ->> col) IS NULL
           AND EXISTS (SELECT 1 FROM users_customuser u WHERE u.id = was) THEN
            RAISE EXCEPTION 'append-only: %.% may only be cleared by deleting the account', TG_TABLE_NAME, col
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    RETURN NULL;
END
$fh$;
"""


def _ids_function(table, columns):
    body = '\n'.join(f'    NEW.{uid} := NEW.{fk};' for fk, uid in columns.items())
    return (f'CREATE OR REPLACE FUNCTION fh_attribution_ids_{table}() RETURNS trigger\n'
            f'LANGUAGE plpgsql AS $fh$\nBEGIN\n{body}\n    RETURN NEW;\nEND\n$fh$;')


def _run(schema_editor, sql):
    schema_editor.execute(sql, params=None)


def install(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    _run(schema_editor, CLEARED)
    for table, columns in LEDGERS.items():
        args = ', '.join(f"'{fk}'" for fk in columns)
        _run(schema_editor, _ids_function(table, columns))
        _run(schema_editor, f'CREATE TRIGGER fh_attribution_ids BEFORE INSERT ON {table} '
                            f'FOR EACH ROW EXECUTE FUNCTION fh_attribution_ids_{table}()')
        _run(schema_editor, f'CREATE CONSTRAINT TRIGGER fh_attribution_cleared AFTER UPDATE ON {table} '
                            f'DEFERRABLE INITIALLY DEFERRED '
                            f'FOR EACH ROW EXECUTE FUNCTION fh_attribution_cleared({args})')
        # Existing rows: the ids still linked. Links cleared before this
        # migration are gone and stay NULL.
        pairs = ', '.join(f'{uid} = {fk}' for fk, uid in columns.items())
        linked = ' OR '.join(f'{fk} IS NOT NULL' for fk in columns)
        _run(schema_editor, f'UPDATE {table} SET {pairs} WHERE {linked}')
    _run(schema_editor, 'SET CONSTRAINTS ALL IMMEDIATE')
    _run(schema_editor, 'SET CONSTRAINTS ALL DEFERRED')


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    for table in LEDGERS:
        _run(schema_editor, f'DROP TRIGGER IF EXISTS fh_attribution_cleared ON {table}')
        _run(schema_editor, f'DROP TRIGGER IF EXISTS fh_attribution_ids ON {table}')
        _run(schema_editor, f'DROP FUNCTION IF EXISTS fh_attribution_ids_{table}()')
    _run(schema_editor, 'DROP FUNCTION IF EXISTS fh_attribution_cleared()')


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0002_append_only_ledgers'),
        ('users', '0008_rfr1_mfa_keys_and_superuser_guard'),
        ('assistant', '0005_usage_attribution_and_adjustments'),
    ]

    operations = [
        migrations.RunPython(install, uninstall),
    ]
