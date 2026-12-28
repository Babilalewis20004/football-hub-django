"""Inspect and migrate authenticator secrets at rest (RG-D, brief K).

    manage.py mfa_secrets status
        Counts only: TOTP seeds plaintext / sealed per key id / unreadable,
        recovery codes plaintext / hashed per pepper id. Never prints a value.

    manage.py mfa_secrets migrate [--seeds] [--codes] [--apply]
        Seal plaintext seeds under the active key; replace plaintext recovery
        codes by their digest under the active pepper (the codes the users
        hold keep working). Report-only without --apply.

    manage.py mfa_secrets rotate [--apply]
        Re-seal seeds held under an older key with the active key. Recovery
        code digests cannot be re-keyed (the codes are not stored): they stay
        valid while their pepper remains in the file, and move to the active
        pepper when the user regenerates codes.

    manage.py mfa_secrets unseal [--apply]
        Rollback aid: turn sealed seeds back into plaintext hex, before
        deploying code that predates users.mfa_secrets. Hashed recovery codes
        cannot be reversed; see MIGRATION-AND-ROLLBACK-GUIDE.

    manage.py mfa_secrets generate-key --kind seed|pepper --id ID --output FILE
        Append a new random key line to FILE (created 0600 if missing). The
        key is written to the file only, never to the terminal. Put the new
        line first to make it the active key.

Every row change runs in a transaction with the device row locked, in the
same lock order as verification (device, then token), so a migration can
run while users sign in.
"""
import base64
import os
import secrets
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from core.security_events import SUCCESS, emit
from users import mfa_secrets as ms


class Command(BaseCommand):
    help = "Status, migration, rotation and rollback of sealed MFA seeds and hashed recovery codes."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        sub.add_parser("status")
        migrate = sub.add_parser("migrate")
        migrate.add_argument("--seeds", action="store_true")
        migrate.add_argument("--codes", action="store_true")
        migrate.add_argument("--apply", action="store_true")
        rotate = sub.add_parser("rotate")
        rotate.add_argument("--apply", action="store_true")
        unseal = sub.add_parser("unseal")
        unseal.add_argument("--apply", action="store_true")
        gen = sub.add_parser("generate-key")
        gen.add_argument("--kind", choices=("seed", "pepper"), required=True)
        gen.add_argument("--id", dest="key_id", required=True)
        gen.add_argument("--output", required=True)

    def handle(self, *args, action, **options):
        ms.reset_caches()
        try:
            return getattr(self, "do_" + action.replace("-", "_"))(**options)
        except ms.KeyringError as exc:
            raise CommandError(f"keyring: {exc}")

    # --- status -------------------------------------------------------------

    def _seed_states(self):
        keys = dict(ms.seed_keys())
        states = Counter()
        for device_id, user_id, key in TOTPDevice.objects.values_list("pk", "user_id", "key").iterator():
            if not ms.is_sealed(key):
                states["plaintext"] += 1
                continue
            kid = ms.sealed_key_id(key)
            if kid not in keys:
                states[f"unreadable (key {kid} missing)"] += 1
                continue
            try:
                ms.unseal(key, user_id)
                states[f"sealed:{kid}"] += 1
            except ms.SecretUnavailable:
                states[f"unreadable (key {kid} does not open it)"] += 1
        return states

    def do_status(self, **options):
        seeds = self._seed_states()
        codes = Counter(
            f"hashed:{token[1]}" if ms.is_digest(token) else "plaintext"
            for token in StaticToken.objects.values_list("token", flat=True).iterator()
        )
        self.stdout.write(f"seed keys configured: {[k for k, _ in ms.seed_keys()]} (first is active)")
        self.stdout.write(f"code peppers configured: {[k for k, _ in ms.code_peppers()]} (first is active)")
        self.stdout.write(f"TOTP seeds: {dict(seeds) or 'none'}")
        self.stdout.write(f"recovery codes: {dict(codes) or 'none'}")
        if any(state.startswith("unreadable") for state in seeds):
            raise CommandError("Some sealed seeds cannot be read with the configured keys.", returncode=2)

    # --- migrate / rotate / unseal -------------------------------------------

    def _rewrite_seeds(self, choose, apply):
        """choose(key) -> new key value or None. Returns rows (would) change."""
        changed = 0
        for device_id in TOTPDevice.objects.values_list("pk", flat=True).iterator():
            with transaction.atomic():
                device = TOTPDevice.objects.select_for_update().filter(pk=device_id).first()
                if device is None:
                    continue
                new = choose(device)
                if new is None or new == device.key:
                    continue
                changed += 1
                if apply:
                    # update(): no pre_save, so unseal really writes plaintext.
                    TOTPDevice.objects.filter(pk=device.pk).update(key=new)
        return changed

    def do_migrate(self, seeds=False, codes=False, apply=False, **options):
        if not (seeds or codes):
            seeds = codes = True
        if seeds:
            active = ms.seed_keys()[:1]
            if not active:
                raise CommandError("MFA_SEED_KEYS_FILE has no key: nothing to seal with.")
            n = self._rewrite_seeds(
                lambda d: None if ms.is_sealed(d.key) else ms.seal(d.key, d.user_id, active[0]), apply)
            self.stdout.write(f"seeds {'sealed' if apply else 'to seal'}: {n}")
        if codes:
            peppers = ms.code_peppers()[:1]
            if not peppers:
                raise CommandError("MFA_CODE_PEPPERS_FILE has no pepper: nothing to hash with.")
            n = 0
            for device_id in StaticDevice.objects.values_list("pk", flat=True).iterator():
                with transaction.atomic():
                    if not StaticDevice.objects.select_for_update().filter(pk=device_id).exists():
                        continue
                    for token in StaticToken.objects.select_for_update().filter(device_id=device_id):
                        if ms.is_digest(token.token):
                            continue
                        n += 1
                        if apply:
                            StaticToken.objects.filter(pk=token.pk).update(
                                token=ms.digest_code(token.token, peppers[0]))
            self.stdout.write(f"recovery codes {'hashed' if apply else 'to hash'}: {n}")
        if apply:
            emit("mfa.secrets_migrate", SUCCESS, actor=None, seeds=bool(seeds), recovery=bool(codes))
        else:
            self.stdout.write("report only; add --apply to change rows")

    def do_rotate(self, apply=False, **options):
        keys = ms.seed_keys()
        if not keys:
            raise CommandError("MFA_SEED_KEYS_FILE has no key.")
        active = keys[0]

        def choose(device):
            if not ms.is_sealed(device.key) or ms.sealed_key_id(device.key) == active[0]:
                return None
            return ms.seal(ms.unseal(device.key, device.user_id).hex(), device.user_id, active)

        try:
            n = self._rewrite_seeds(choose, apply)
        except ms.SecretUnavailable as exc:
            raise CommandError(f"rotation stopped: {exc}")
        self.stdout.write(f"seeds {'re-sealed' if apply else 'to re-seal'} under {active[0]}: {n}")
        if apply:
            emit("mfa.secrets_rotate", SUCCESS, actor=None, resealed=n)

    def do_unseal(self, apply=False, **options):
        def choose(device):
            return ms.unseal(device.key, device.user_id).hex() if ms.is_sealed(device.key) else None

        try:
            n = self._rewrite_seeds(choose, apply)
        except ms.SecretUnavailable as exc:
            raise CommandError(f"unseal stopped: {exc}")
        self.stdout.write(f"seeds {'unsealed' if apply else 'to unseal'}: {n}")
        if apply:
            emit("mfa.secrets_migrate", SUCCESS, actor=None, unsealed=n)

    # --- keys ---------------------------------------------------------------

    def do_generate_key(self, kind, key_id, output, **options):
        pattern = ms.SEED_KEY_ID if kind == "seed" else ms.PEPPER_ID
        if not pattern.match(key_id):
            raise CommandError("bad id: seed ids are 1-8 of [A-Za-z0-9], pepper ids one of [a-z0-9]")
        line = f"{key_id}:{base64.b64encode(secrets.token_bytes(32)).decode('ascii')}\n"
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="ascii", newline="\n") as fh:
            fh.write(line)
        ms.reset_caches()
        self.stdout.write(f"appended a {kind} key with id {key_id} to {os.path.basename(output)}")
