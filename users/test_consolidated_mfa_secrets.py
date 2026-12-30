"""Consolidated remediation, workstream K (RG-D): sealed TOTP seeds and
hashed recovery codes. Synthetic keyrings in a temporary directory only."""
import base64
import os
import shutil
import tempfile
import threading
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.checks import run_checks
from django.core.management import CommandError, call_command
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django_otp.oath import totp as raw_totp
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from . import mfa_secrets as ms
from .models import RecoveryCodeDigest
from .twofactor import generate_recovery_codes, verify_user_code

User = get_user_model()


def _code(device):
    return f"{raw_totp(device.bin_key, device.step, device.t0, device.digits):0{device.digits}d}"


def _line(key_id):
    return f"{key_id}:{base64.b64encode(os.urandom(32)).decode()}\n"


class KeyringMixin:
    def setUp(self):
        super().setUp()
        self.dir = tempfile.mkdtemp(prefix="fh-mfa-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.seed_file = os.path.join(self.dir, "seeds")
        self.pepper_file = os.path.join(self.dir, "peppers")
        self.write(self.seed_file, _line("k1"))
        self.write(self.pepper_file, _line("a"))
        override = override_settings(MFA_SEED_KEYS_FILE=self.seed_file, MFA_CODE_PEPPERS_FILE=self.pepper_file)
        override.enable()
        self.addCleanup(override.disable)
        ms.reset_caches()
        self.addCleanup(ms.reset_caches)

    def write(self, path, text):
        with open(path, "w", encoding="ascii") as fh:
            fh.write(text)
        ms.reset_caches()


class SealedSeedTests(KeyringMixin, TestCase):

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("seed-user", password="Synthetic-Pass-1!")

    def test_new_seed_is_sealed_and_still_verifies(self):
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        stored = TOTPDevice.objects.values_list("key", flat=True).get(pk=device.pk)
        self.assertTrue(stored.startswith("enc2:k1:"))
        self.assertLessEqual(len(stored), 80)
        device.refresh_from_db()
        self.assertEqual(len(device.bin_key), 20)
        self.assertTrue(device.verify_token(_code(device)))

    def test_sealed_seed_is_bound_to_its_account(self):
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        code = _code(device)
        other = User.objects.create_user("thief", password="Synthetic-Pass-1!")
        stolen = TOTPDevice.objects.create(user=other, name="app", confirmed=True)
        TOTPDevice.objects.filter(pk=stolen.pk).update(key=device.key)
        stolen.refresh_from_db()
        self.assertFalse(stolen.verify_token(code))  # fails closed, no exception

    def test_missing_key_fails_closed_and_status_reports_it(self):
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        code = _code(device)
        self.write(self.seed_file, _line("k9"))
        device.refresh_from_db()
        self.assertFalse(device.verify_token(code))
        with self.assertRaises(CommandError):
            call_command("mfa_secrets", "status", stdout=StringIO())

    def test_legacy_plaintext_seed_still_verifies_and_migrates(self):
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        plain = ms.unseal(device.key, self.user.pk, device.pk).hex()
        TOTPDevice.objects.filter(pk=device.pk).update(key=plain)
        device.refresh_from_db()
        self.assertTrue(device.verify_token(_code(device)))
        # A successful verification saves the device, and the pre_save hook
        # seals a legacy seed on the way (lazy migration).
        self.assertTrue(TOTPDevice.objects.get(pk=device.pk).key.startswith("enc2:k1:"))

        # The migrate command covers devices nobody signs in with.
        TOTPDevice.objects.filter(pk=device.pk).update(key=plain)
        out = StringIO()
        call_command("mfa_secrets", "migrate", "--seeds", stdout=out)
        self.assertIn("to seal: 1", out.getvalue())
        self.assertEqual(TOTPDevice.objects.get(pk=device.pk).key, plain)  # report only
        call_command("mfa_secrets", "migrate", "--seeds", "--apply", stdout=StringIO())
        device.refresh_from_db()
        self.assertTrue(device.key.startswith("enc2:k1:"))
        self.assertEqual(device.bin_key.hex(), plain)

    def test_rotation_and_rollback(self):
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        seed = device.bin_key
        old = open(self.seed_file, encoding="ascii").read()
        self.write(self.seed_file, _line("k2") + old)
        call_command("mfa_secrets", "activate", "--kind", "seed", "--id", "k2", "--all-processes-restarted",
                     stdout=StringIO())
        call_command("mfa_secrets", "rotate", "--apply", stdout=StringIO())
        device.refresh_from_db()
        self.assertTrue(device.key.startswith("enc2:k2:"))
        self.write(self.seed_file, open(self.seed_file, encoding="ascii").readline())  # drop k1
        self.assertEqual(device.bin_key, seed)

        call_command("mfa_secrets", "unseal", "--apply", stdout=StringIO())
        self.assertEqual(TOTPDevice.objects.get(pk=device.pk).key, seed.hex())

    def test_status_never_prints_secret_material(self):
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        generate_recovery_codes(self.user)
        out = StringIO()
        call_command("mfa_secrets", "status", stdout=out)
        text = out.getvalue()
        self.assertNotIn(device.key, text)
        self.assertNotIn(device.bin_key.hex(), text)
        for line in open(self.seed_file, encoding="ascii"):
            self.assertNotIn(line.split(":", 1)[1].strip(), text)


class HashedRecoveryCodeTests(KeyringMixin, TestCase):

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("code-user", password="Synthetic-Pass-1!")
        TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)

    def test_codes_are_stored_as_digests_and_verify_once(self):
        codes = generate_recovery_codes(self.user)
        stored = set(StaticToken.objects.values_list("token", flat=True))
        self.assertTrue(all(ms.is_handle(t) and len(t) == 16 for t in stored))
        digests = RecoveryCodeDigest.objects.filter(token__device__user=self.user)
        self.assertEqual({(d.pepper_id, len(d.digest)) for d in digests}, {("a", 64)})
        self.assertFalse(stored & {ms.normalize_code(c) for c in codes})

        device, _ = verify_user_code(self.user, codes[0].upper().replace("-", " "))
        self.assertIsInstance(device, StaticDevice)
        device, _ = verify_user_code(self.user, codes[0])
        self.assertIsNone(device)

    def test_new_codes_have_twenty_characters(self):
        code = generate_recovery_codes(self.user)[0]
        self.assertEqual(len(ms.normalize_code(code)), 20)

    def test_legacy_plaintext_codes_verify_and_migrate(self):
        static = StaticDevice.objects.create(user=self.user, name="recovery", confirmed=True)
        StaticToken.objects.create(device=static, token="legacy23")
        call_command("mfa_secrets", "migrate", "--codes", "--apply", stdout=StringIO())
        self.assertTrue(ms.is_handle(StaticToken.objects.get(device=static).token))
        self.assertTrue(static.verify_token("legacy23"))

    def test_old_pepper_keeps_codes_valid_after_a_new_one_is_added(self):
        codes = generate_recovery_codes(self.user)
        self.write(self.pepper_file, _line("b") + open(self.pepper_file, encoding="ascii").read())
        device, _ = verify_user_code(self.user, codes[1])
        self.assertIsNotNone(device)


class NoKeyringTests(TestCase):

    def setUp(self):
        ms.reset_caches()
        self.addCleanup(ms.reset_caches)

    @override_settings(MFA_SEED_KEYS_FILE="", MFA_CODE_PEPPERS_FILE="", DEBUG=True, MFA_ALLOW_PLAINTEXT=True)
    def test_explicit_development_mode_stores_plaintext_and_warns(self):
        user = User.objects.create_user("plain-user", password="Synthetic-Pass-1!")
        device = TOTPDevice.objects.create(user=user, name="app", confirmed=True)
        self.assertFalse(ms.is_sealed(device.key))
        ids = [m.id for m in run_checks()]
        self.assertIn("users.W010", ids)
        self.assertNotIn("users.E012", ids)

    @override_settings(MFA_SEED_KEYS_FILE="", MFA_CODE_PEPPERS_FILE="")
    def test_without_keys_nothing_is_stored_and_check_fails(self):
        user = User.objects.create_user("plain-user", password="Synthetic-Pass-1!")
        for overrides in ({"DEBUG": False, "MFA_ALLOW_PLAINTEXT": False},
                          {"DEBUG": True, "MFA_ALLOW_PLAINTEXT": False},
                          {"DEBUG": False, "MFA_ALLOW_PLAINTEXT": True}):
            with self.subTest(**overrides), override_settings(**overrides):
                with self.assertRaises(ms.SecretStorageUnavailable):
                    TOTPDevice.objects.create(user=user, name="app", confirmed=True)
                self.assertIn("users.E012", [m.id for m in run_checks()])
        self.assertFalse(TOTPDevice.objects.exists())

    def test_malformed_keyring_is_an_error(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        bad = os.path.join(directory, "bad")
        with open(bad, "w", encoding="ascii") as fh:
            fh.write("toolongkeyid99:abc\n")
        with override_settings(MFA_SEED_KEYS_FILE=bad):
            ms.reset_caches()
            self.assertIn("users.E011", [m.id for m in run_checks()])

    def test_generate_key_writes_a_private_file_and_prints_no_key(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "seeds")
        out = StringIO()
        call_command("mfa_secrets", "generate-key", "--kind", "seed", "--id", "k3", "--output", path, stdout=out)
        content = open(path, encoding="ascii").read()
        self.assertTrue(content.startswith("k3:"))
        self.assertNotIn(content.split(":", 1)[1].strip(), out.getvalue())
        if os.name == "posix":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


class ConcurrentRecoveryCodeTests(KeyringMixin, TransactionTestCase):

    def test_one_code_is_accepted_once_under_concurrency(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock behaviour is verified on PostgreSQL")
        user = User.objects.create_user("race-user", password="Synthetic-Pass-1!")
        TOTPDevice.objects.create(user=user, name="app", confirmed=True)
        code = generate_recovery_codes(user)[0]
        barrier = threading.Barrier(2)
        results = []

        def attempt():
            try:
                barrier.wait(timeout=10)
                results.append(verify_user_code(user, code)[0] is not None)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(sorted(results), [False, True])
