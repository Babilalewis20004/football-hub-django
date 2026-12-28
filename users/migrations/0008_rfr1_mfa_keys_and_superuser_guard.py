"""RFR-1: key registry and account-bound recovery-code digests (R-25, R-27),
pseudonymous audit ids (IR-06; filled by core 0003), and two PostgreSQL
guards:

* fh_mfa_key_guard: no authenticator secret can be written under a retired
  key, whichever process or code version writes it. It takes FOR SHARE on
  the key's row, which `mfa_secrets retire` locks FOR UPDATE, so a write in
  flight and a retirement cannot miss each other.
* fh_keep_a_superuser: no statement can remove the last active superuser
  (IR-05). See users/superusers.py.

Additive. Reversing it drops the digests, so codes issued since stop
working: their StaticTokens are deleted too, because older code would
otherwise accept the random handle in them as a code. It refuses to reverse
while enc2 seeds exist, which older code cannot read; run
`manage.py mfa_secrets downgrade --apply` first.
"""
import django.db.models.deletion
from django.db import migrations, models

KEY_GUARD = r"""
CREATE OR REPLACE FUNCTION fh_mfa_key_guard() RETURNS trigger
LANGUAGE plpgsql AS $fh$
DECLARE
    used text;
    kind_ text := TG_ARGV[0];
BEGIN
    IF kind_ = 'seed' THEN
        IF TG_OP = 'UPDATE' AND NEW.key IS NOT DISTINCT FROM OLD.key THEN
            RETURN NEW;
        END IF;
        IF NEW.key !~ '^enc[0-9]:' THEN
            RETURN NEW;
        END IF;
        used := split_part(NEW.key, ':', 2);
    ELSE
        used := NEW.pepper_id;
    END IF;
    PERFORM 1 FROM users_mfakey k WHERE k.kind = kind_ AND k.key_id = used FOR SHARE;
    IF EXISTS (SELECT 1 FROM users_mfakey k
               WHERE k.kind = kind_ AND k.key_id = used AND k.state = 'retired') THEN
        RAISE EXCEPTION 'mfa key guard: % key % is retired', kind_, used
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fh$;
"""

SUPERUSER_GUARD = r"""
CREATE OR REPLACE FUNCTION fh_keep_a_superuser() RETURNS trigger
LANGUAGE plpgsql AS $fh$
DECLARE
    owner_role name;
BEGIN
    IF NOT (OLD.is_superuser AND OLD.is_active) THEN
        RETURN COALESCE(NEW, OLD);
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.is_superuser AND NEW.is_active THEN
        RETURN NEW;
    END IF;
    IF current_setting('fh.allow_no_superuser', true) = 'on' THEN
        SELECT pg_get_userbyid(c.relowner) INTO owner_role FROM pg_class c WHERE c.oid = TG_RELID;
        IF pg_has_role(current_user, owner_role, 'MEMBER') THEN
            RETURN COALESCE(NEW, OLD);
        END IF;
    END IF;
    PERFORM pg_advisory_xact_lock(1179123715);
    IF NOT EXISTS (SELECT 1 FROM users_customuser u
                   WHERE u.is_superuser AND u.is_active AND u.id <> OLD.id) THEN
        RAISE EXCEPTION 'last active superuser: account % cannot be demoted, deactivated or deleted', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN COALESCE(NEW, OLD);
END
$fh$;
"""

TRIGGERS = (
    ("fh_mfa_key_guard_seed", "otp_totp_totpdevice",
     "BEFORE INSERT OR UPDATE OF key", "fh_mfa_key_guard('seed')"),
    ("fh_mfa_key_guard_pepper", "users_recoverycodedigest",
     "BEFORE INSERT OR UPDATE", "fh_mfa_key_guard('pepper')"),
    ("fh_keep_a_superuser", "users_customuser",
     "BEFORE DELETE OR UPDATE OF is_superuser, is_active", "fh_keep_a_superuser()"),
)


def _run(schema_editor, sql):
    # params=None: sent as-is, so the % placeholders of RAISE survive.
    schema_editor.execute(sql, params=None)


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    _run(schema_editor, KEY_GUARD)
    _run(schema_editor, SUPERUSER_GUARD)
    for name, table, events, function in TRIGGERS:
        _run(schema_editor, f"DROP TRIGGER IF EXISTS {name} ON {table}")
        _run(schema_editor, f"CREATE TRIGGER {name} {events} ON {table} FOR EACH ROW EXECUTE FUNCTION {function}")


def uninstall(apps, schema_editor):
    TOTPDevice = apps.get_model("otp_totp", "TOTPDevice")
    StaticToken = apps.get_model("otp_static", "StaticToken")
    if TOTPDevice.objects.filter(key__startswith="enc2:").exists():
        raise RuntimeError(
            "enc2 seeds exist, which older code cannot read. Run `manage.py mfa_secrets downgrade --apply` "
            "(or unseal --apply) first. This migration was not reversed; run `migrate` to restore any "
            "later one that was.")
    if schema_editor.connection.vendor == "postgresql":
        for name, table, _, _ in TRIGGERS:
            _run(schema_editor, f"DROP TRIGGER IF EXISTS {name} ON {table}")
        _run(schema_editor, "DROP FUNCTION IF EXISTS fh_mfa_key_guard()")
        _run(schema_editor, "DROP FUNCTION IF EXISTS fh_keep_a_superuser()")
    StaticToken.objects.filter(token__startswith="#2").delete()
    if schema_editor.connection.vendor == "postgresql":
        # Fire the deferred key checks of those deletions now; the tables are
        # altered next, which PostgreSQL refuses while any are pending.
        _run(schema_editor, "SET CONSTRAINTS ALL IMMEDIATE")
        _run(schema_editor, "SET CONSTRAINTS ALL DEFERRED")


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0007_w1b_account_recovery"),
        ("otp_static", "0003_add_timestamps"),
        ("otp_totp", "0003_add_timestamps"),
    ]

    operations = [
        migrations.CreateModel(
            name="MfaKey",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(choices=[("seed", "TOTP seed key"), ("pepper", "Recovery-code pepper")], max_length=8)),
                ("key_id", models.CharField(max_length=8)),
                ("state", models.CharField(choices=[("active", "Active"), ("readable", "Readable"), ("retired", "Retired")], max_length=8)),
                ("fingerprint", models.CharField(max_length=16)),
                ("changed_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("kind", "key_id"), name="users_mfakey_kind_id"),
                    models.UniqueConstraint(condition=models.Q(("state", "active")), fields=("kind",), name="users_mfakey_one_active"),
                ],
            },
        ),
        migrations.CreateModel(
            name="RecoveryCodeDigest",
            fields=[
                ("token", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True, related_name="recovery_digest", serialize=False, to="otp_static.statictoken")),
                ("pepper_id", models.CharField(blank=True, db_index=True, max_length=8)),
                ("digest", models.CharField(max_length=64)),
            ],
        ),
        migrations.AddField(
            model_name="accountsecurityevent", name="actor_uid",
            field=models.BigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="accountsecurityevent", name="target_uid",
            field=models.BigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.RunPython(install, uninstall),
    ]
