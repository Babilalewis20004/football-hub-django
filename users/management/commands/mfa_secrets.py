"""Inspect, migrate and rotate authenticator secrets at rest.

    manage.py mfa_secrets status      counts per format and key id; opens every
                                      seed; exit 2 if anything cannot be used
    manage.py mfa_secrets preflight   exit 2 if stored records need a key that is
                                      missing, wrong or retired (run at startup).
                                      Opens every seed; single damaged ones are
                                      reported and do not stop the site
    manage.py mfa_secrets migrate [--seeds] [--codes] [--apply]
        Seal plaintext seeds, rewrite enc1 seeds as enc2 (bound to the
        device), and replace plaintext recovery codes by digests. The codes
        users hold keep working. Older digests cannot be rewritten: the code
        is not known. They work until used or regenerated.

  Rotation (docs/security/mfa-key-management.md), in this order:
    manage.py mfa_secrets generate-key --kind seed|pepper --id ID --output FILE
        Append a new random key line to FILE (0600 if created). The key is
        never printed. Then restart every process, so all of them can read it.
    manage.py mfa_secrets activate --kind K --id ID --all-processes-restarted
        Every process writes with this key from now on; old keys stay readable.
    manage.py mfa_secrets rotate [--apply]
        Re-seal seeds held under any other key with the active one.
    manage.py mfa_secrets retire --kind K --id ID --backups-checked
        Refused while any record uses the key. Afterwards the database
        refuses writes under it. Keep the key offline for as long as a
        backup that needs it is kept.

    `activate` and `retire` change the key registry, which only the schema
    owner may do (users migration 0009). In Docker:
        docker compose run --rm ops python manage.py mfa_secrets activate ...

  Rollback aids, before deploying older code:
    manage.py mfa_secrets downgrade [--apply]   enc2 seeds -> enc1
    manage.py mfa_secrets unseal [--apply]      sealed seeds -> plaintext hex

Report-only without --apply. Values are never printed, only ids and counts.
Each row changes in its own transaction with the device row locked, in the
same order as verification (device, then token), so this can run while
users sign in.
"""
import base64
import os
import secrets

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from core.operators import operator_name
from core.security_events import SUCCESS, emit
from users import mfa_secrets as ms
from users.models import MfaKey, RecoveryCodeDigest

KINDS = (ms.SEED, ms.PEPPER)

OWNER_ONLY = (
    "The database refused the change. Key states are changed by the schema owner, not by the role the "
    "site runs with. In Docker: docker compose run --rm ops python manage.py mfa_secrets ... "
    "Nothing was changed."
)


class Command(BaseCommand):
    help = "Status, preflight, migration, key rotation and rollback of MFA secrets at rest."
    # Must run while the keyring checks fail: it is how they are fixed.
    requires_system_checks = []

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        sub.add_parser("status")
        sub.add_parser("preflight")
        migrate = sub.add_parser("migrate")
        migrate.add_argument("--seeds", action="store_true")
        migrate.add_argument("--codes", action="store_true")
        migrate.add_argument("--apply", action="store_true")
        for name in ("rotate", "downgrade", "unseal"):
            sub.add_parser(name).add_argument("--apply", action="store_true")
        activate = sub.add_parser("activate")
        activate.add_argument("--kind", choices=KINDS, required=True)
        activate.add_argument("--id", dest="key_id", required=True)
        activate.add_argument("--all-processes-restarted", action="store_true")
        retire = sub.add_parser("retire")
        retire.add_argument("--kind", choices=KINDS, required=True)
        retire.add_argument("--id", dest="key_id", required=True)
        retire.add_argument("--backups-checked", action="store_true")
        gen = sub.add_parser("generate-key")
        gen.add_argument("--kind", choices=KINDS, required=True)
        gen.add_argument("--id", dest="key_id", required=True)
        gen.add_argument("--output", required=True)

    def handle(self, *args, action, **options):
        ms.reset_caches()
        try:
            return getattr(self, "do_" + action.replace("-", "_"))(**options)
        except ms.KeyringError as exc:
            raise CommandError(f"keyring: {exc}")
        except ms.SecretUnavailable as exc:
            raise CommandError(f"stopped: {exc}")
        except DatabaseError as exc:
            if action not in ("activate", "retire"):
                raise
            raise CommandError(OWNER_ONLY) from exc

    # --- status, preflight ----------------------------------------------------

    def _report(self, found):
        for level in ("warnings", "problems"):
            for line in found[level]:
                self.stdout.write(f"{level[:-1].upper()}: {line}")

    def do_status(self, **options):
        found = ms.inventory(open_seeds=True)
        for kind in KINDS:
            try:
                in_file = [key_id for key_id, _ in ms.keyring(kind)]
            except ms.KeyringError:
                in_file = "unusable"
            states = {row.key_id: row.state for row in MfaKey.objects.filter(kind=kind)}
            self.stdout.write(f"{kind} keys: in file {in_file}; registered {states or 'none'}")
        self.stdout.write(f"TOTP seeds: {found['seeds'] or 'none'}")
        self.stdout.write(f"recovery codes: {found['codes'] or 'none'}")
        self._report(found)
        if found["problems"] or found["unreadable_seeds"]:
            raise CommandError("Some authenticator secrets cannot be used with the configured keys.", returncode=2)

    def do_preflight(self, **options):
        found = ms.inventory(open_seeds=True)
        self._report(found)
        if found["problems"]:
            raise CommandError(
                "MFA preflight failed. Restore the named key(s) from offline custody "
                "(docs/security/mfa-key-management.md). Nothing was changed.", returncode=2)
        self.stdout.write("MFA preflight passed")

    # --- migrate / rotate / rollback --------------------------------------------

    def _rewrite_seeds(self, choose, apply):
        """choose(device) -> new key value or None. Returns rows (would) change."""
        changed = 0
        for device_id in TOTPDevice.objects.values_list("pk", flat=True).iterator():
            with transaction.atomic():
                device = TOTPDevice.objects.select_for_update().filter(pk=device_id).first()
                new = choose(device) if device is not None else None
                if new is None:
                    continue
                changed += 1
                if apply:
                    # update(): no pre_save, so unseal really writes plaintext.
                    TOTPDevice.objects.filter(pk=device.pk).update(key=new)
        return changed

    @staticmethod
    def _active(kind):
        key = ms.active_key(kind)
        if key is None:
            raise CommandError(f"no {kind} key file is configured")
        return key

    @staticmethod
    def _hex(device):
        return ms.unseal(device.key, device.user_id, device.pk).hex()

    def do_migrate(self, seeds=False, codes=False, apply=False, **options):
        if not (seeds or codes):
            seeds = codes = True
        if seeds:
            active = self._active(ms.SEED)
            n = self._rewrite_seeds(
                lambda d: None if ms.sealed_version(d.key) == ms.SEALED_V2
                else ms.seal(self._hex(d), d.user_id, d.pk, active), apply)
            self.stdout.write(f"seeds {'sealed' if apply else 'to seal'}: {n}")
        if codes:
            self._active(ms.PEPPER)
            n = legacy = 0
            for device_id in StaticDevice.objects.values_list("pk", flat=True).iterator():
                with transaction.atomic():
                    device = StaticDevice.objects.select_for_update().filter(pk=device_id).first()
                    if device is None:
                        continue
                    for token in StaticToken.objects.filter(device=device, recovery_digest__isnull=True):
                        if ms.is_handle(token.token):
                            continue
                        if ms.is_legacy_digest(token.token):
                            legacy += 1
                            continue
                        n += 1
                        if apply:
                            ms.store_code(device, token.token, token=token)
            self.stdout.write(f"recovery codes {'hashed' if apply else 'to hash'}: {n}")
            self.stdout.write(f"recovery codes in the older digest format, left as they are: {legacy}")
        if apply:
            emit("mfa.secrets_migrate", SUCCESS, operator=operator_name(), seeds=bool(seeds), recovery=bool(codes))
        else:
            self.stdout.write("report only; add --apply to change rows")

    def do_rotate(self, apply=False, **options):
        active = self._active(ms.SEED)
        n = self._rewrite_seeds(
            lambda d: None if not ms.is_sealed(d.key) or ms.sealed_key_id(d.key) == active[0]
            else ms.seal(self._hex(d), d.user_id, d.pk, active), apply)
        self.stdout.write(f"seeds {'re-sealed' if apply else 'to re-seal'} under {active[0]}: {n}")
        if apply:
            emit("mfa.secrets_rotate", SUCCESS, operator=operator_name(), resealed=n)

    def do_downgrade(self, apply=False, **options):
        active = self._active(ms.SEED)
        n = self._rewrite_seeds(
            lambda d: ms.seal(self._hex(d), d.user_id, d.pk, active, version=ms.SEALED_V1)
            if ms.sealed_version(d.key) == ms.SEALED_V2 else None, apply)
        self.stdout.write(f"seeds {'downgraded' if apply else 'to downgrade'} to enc1: {n}")
        if apply:
            emit("mfa.secrets_migrate", SUCCESS, operator=operator_name(), downgraded=n)

    def do_unseal(self, apply=False, **options):
        n = self._rewrite_seeds(lambda d: self._hex(d) if ms.is_sealed(d.key) else None, apply)
        self.stdout.write(f"seeds {'unsealed' if apply else 'to unseal'}: {n}")
        if apply:
            emit("mfa.secrets_migrate", SUCCESS, operator=operator_name(), unsealed=n)

    # --- keys ---------------------------------------------------------------

    def do_activate(self, kind, key_id, all_processes_restarted=False, **options):
        ring = dict(ms.keyring(kind))
        if key_id not in ring:
            raise CommandError(f"{kind} key {key_id!r} is not in the keyring")
        mark = ms.fingerprint(ring[key_id])
        with transaction.atomic():
            rows = {row.key_id: row for row in MfaKey.objects.select_for_update().filter(kind=kind)}
            row = rows.get(key_id)
            if row is not None and row.state == MfaKey.RETIRED:
                raise CommandError(f"{kind} key {key_id!r} is retired; generate a new one")
            if row is not None and row.fingerprint != mark:
                raise CommandError(f"{kind} key {key_id!r} in the keyring is not the registered key of that id")
            if row is not None and row.state == MfaKey.ACTIVE:
                self.stdout.write(f"{kind} key {key_id} is already active")
                return
            if not all_processes_restarted:
                raise CommandError(
                    "Restart every web and worker process with the new key file first, then repeat with "
                    "--all-processes-restarted: a process without this key cannot verify codes written under it.")
            if not rows:
                # Records written before keys were registered: keep the file's
                # first key known, so it can be retired later.
                first_id, first_raw = ms.keyring(kind)[0]
                if first_id != key_id:
                    MfaKey.objects.create(kind=kind, key_id=first_id, state=MfaKey.READABLE,
                                          fingerprint=ms.fingerprint(first_raw))
            MfaKey.objects.filter(kind=kind, state=MfaKey.ACTIVE).update(state=MfaKey.READABLE)
            MfaKey.objects.update_or_create(
                kind=kind, key_id=key_id, defaults={"state": MfaKey.ACTIVE, "fingerprint": mark})
        emit("mfa.key_state", SUCCESS, operator=operator_name(), kind=kind, kid=key_id, state="active")
        self.stdout.write(f"{kind} key {key_id} is now active; earlier keys stay readable")

    def _references(self, kind, key_id):
        if kind == ms.SEED:
            return TOTPDevice.objects.filter(
                key__regex=rf"^enc[12]:{key_id}:").count()
        return (RecoveryCodeDigest.objects.filter(pepper_id=key_id).count()
                + StaticToken.objects.filter(token__startswith=ms.DIGEST_PREFIX + key_id).count())

    def do_retire(self, kind, key_id, backups_checked=False, **options):
        pattern = ms.SEED_KEY_ID if kind == ms.SEED else ms.PEPPER_ID
        if not pattern.match(key_id):
            raise CommandError("bad key id")
        with transaction.atomic():
            # FOR UPDATE waits for writers holding this key (the trigger takes
            # FOR SHARE), so the count below sees whatever they wrote.
            row = MfaKey.objects.select_for_update().filter(kind=kind, key_id=key_id).first()
            if row is None:
                raise CommandError(f"{kind} key {key_id!r} is not registered")
            if row.state == MfaKey.ACTIVE:
                raise CommandError(f"{kind} key {key_id!r} is active; activate another key first")
            in_use = self._references(kind, key_id)
            if in_use:
                raise CommandError(
                    f"{in_use} record(s) still use {kind} key {key_id!r}: run rotate --apply"
                    if kind == ms.SEED else
                    f"{in_use} recovery code(s) still use pepper {key_id!r}; they end when used or regenerated")
            if not backups_checked:
                raise CommandError(
                    "Check which kept backups need this key (restore_drill.sh prints the ids each one uses) and "
                    "store it offline for as long as they are kept; then repeat with --backups-checked.")
            row.state = MfaKey.RETIRED
            row.save(update_fields=["state", "changed_at"])
        emit("mfa.key_state", SUCCESS, operator=operator_name(), kind=kind, kid=key_id, state="retired")
        self.stdout.write(f"{kind} key {key_id} retired; it can be removed from the live key file")

    def do_generate_key(self, kind, key_id, output, **options):
        pattern = ms.SEED_KEY_ID if kind == ms.SEED else ms.PEPPER_ID
        if not pattern.match(key_id):
            raise CommandError("bad id: seed ids are 1-8 of [A-Za-z0-9], pepper ids one of [a-z0-9]")
        existing = ""
        if os.path.exists(output):
            with open(output, encoding="utf-8") as fh:
                existing = fh.read()
        if any(line.strip().partition(":")[0] == key_id for line in existing.splitlines()):
            raise CommandError(f"{os.path.basename(output)} already has a key with id {key_id}")
        line = f"{key_id}:{base64.b64encode(secrets.token_bytes(32)).decode('ascii')}\n"
        if existing and not existing.endswith("\n"):
            line = "\n" + line
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="ascii", newline="\n") as fh:
            fh.write(line)
        ms.reset_caches()
        self.stdout.write(f"appended a {kind} key with id {key_id} to {os.path.basename(output)}")
