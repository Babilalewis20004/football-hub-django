"""Stage 12-E, E1: two PostgreSQL guards and one index.

* fh_username_case_guard: a new or renamed account cannot take a name that
  differs from an existing one only in letter case. Django's registration
  form checks that too, but only looks: two registrations at the same moment
  both passed, and commands, imports and the admin's rename never looked at
  all. The guard compares upper(username), as the form's `iexact` does, under
  a lock on that name, so it holds however the row is written.
  Accounts that already differ only in case are left exactly as they are;
  `manage.py username_conflicts` lists them. The guard acts only when a name
  is set or changed.
* fh_mfa_key_registry_guard (CR-01): the application role may register the
  first key of a kind, which it does on first use, and nothing else. Making a
  key active, readable or retired again, or removing one, is for the schema
  owner (docs/security/mfa-key-management.md), so a taken-over web process
  cannot bring a retired key back.

Nothing is rewritten and no row is touched. Reversing drops both guards and
the index. PostgreSQL only; elsewhere only the index is created.
"""
from django.db import migrations, models
from django.db.models.functions import Upper

# pg_advisory_xact_lock(1179123716, ...): "FH" + 4; see users/superusers.py.
USERNAME_GUARD = r"""
CREATE OR REPLACE FUNCTION fh_username_case_guard() RETURNS trigger
LANGUAGE plpgsql AS $fh$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.username IS NOT DISTINCT FROM OLD.username THEN
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(1179123716, hashtext(upper(NEW.username)));
    IF EXISTS (SELECT 1 FROM users_customuser u
               WHERE upper(u.username) = upper(NEW.username) AND u.id IS DISTINCT FROM NEW.id) THEN
        RAISE EXCEPTION 'another account already has this username, or one that differs only in case'
            USING ERRCODE = 'unique_violation', CONSTRAINT = 'fh_username_case_guard';
    END IF;
    RETURN NEW;
END
$fh$;
"""

KEY_REGISTRY_GUARD = r"""
CREATE OR REPLACE FUNCTION fh_mfa_key_registry_guard() RETURNS trigger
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
    IF TG_OP = 'INSERT' AND NEW.state = 'active'
       AND NOT EXISTS (SELECT 1 FROM users_mfakey k WHERE k.kind = NEW.kind) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'mfa key registry: only the schema owner may change key states'
        USING ERRCODE = 'insufficient_privilege';
END
$fh$;
"""

TRIGGERS = (
    ("fh_username_case_guard", "users_customuser",
     "BEFORE INSERT OR UPDATE OF username", "ROW", "fh_username_case_guard()"),
    ("fh_mfa_key_registry_guard", "users_mfakey",
     "BEFORE INSERT OR UPDATE OR DELETE", "ROW", "fh_mfa_key_registry_guard()"),
    ("fh_mfa_key_registry_truncate", "users_mfakey",
     "BEFORE TRUNCATE", "STATEMENT", "fh_mfa_key_registry_guard()"),
)


def _run(schema_editor, sql):
    # params=None: sent as-is (users migration 0008).
    schema_editor.execute(sql, params=None)


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    _run(schema_editor, USERNAME_GUARD)
    _run(schema_editor, KEY_REGISTRY_GUARD)
    for name, table, events, level, function in TRIGGERS:
        _run(schema_editor, f"DROP TRIGGER IF EXISTS {name} ON {table}")
        _run(schema_editor, f"CREATE TRIGGER {name} {events} ON {table} FOR EACH {level} EXECUTE FUNCTION {function}")


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for name, table, _, _, _ in TRIGGERS:
        _run(schema_editor, f"DROP TRIGGER IF EXISTS {name} ON {table}")
    _run(schema_editor, "DROP FUNCTION IF EXISTS fh_username_case_guard()")
    _run(schema_editor, "DROP FUNCTION IF EXISTS fh_mfa_key_registry_guard()")


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0008_rfr1_mfa_keys_and_superuser_guard"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="customuser",
            index=models.Index(Upper("username"), name="users_username_upper"),
        ),
        migrations.RunPython(install, uninstall),
    ]
