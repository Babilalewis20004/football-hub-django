"""RFR-1 workstream A: fail-closed storage, key rotation, account- and
device-bound secrets, preflight. Synthetic keys in temporary files only."""
import base64
import os
import threading
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from . import mfa_secrets as ms
from .models import MfaKey, RecoveryCodeDigest
from .test_consolidated_mfa_secrets import KeyringMixin, _code, _line
from .twofactor import RECOVERY_DEVICE_NAME, generate_recovery_codes, verify_user_code

User = get_user_model()


def run(*args):
    out = StringIO()
    call_command("mfa_secrets", *args, stdout=out)
    return out.getvalue()


def make_user(name="rfr1-user"):
    return User.objects.create_user(name, password="Synthetic-Pass-1!")


def legacy_token(device, code, pepper_file, pepper_id="a"):
    """Store `code` the way the previous release did."""
    raw = dict(ms.keyring(ms.PEPPER))[pepper_id]
    return StaticToken.objects.create(device=device, token=ms.legacy_digest(code, (pepper_id, raw)))


class FailClosedStorageTests(KeyringMixin, TestCase):
    """R-26."""

    BROKEN = {"empty": "", "comment only": "# nothing\n", "malformed": "k1-no-separator\n",
              "short key": "k1:" + base64.b64encode(b"x" * 16).decode() + "\n"}

    def setUp(self):
        super().setUp()
        self.user = make_user()

    def assert_no_write(self):
        with self.assertRaises(ms.SecretStorageUnavailable) as ctx:
            TOTPDevice.objects.create(user=self.user, name="app")
        self.assertFalse(TOTPDevice.objects.exists())
        return str(ctx.exception)

    def test_unusable_keyring_never_falls_back_to_plaintext(self):
        for label, content in self.BROKEN.items():
            # Not even in the development mode: a configured file must work.
            with self.subTest(label), override_settings(DEBUG=True, MFA_ALLOW_PLAINTEXT=True):
                self.write(self.seed_file, content)
                message = self.assert_no_write()
                if "k1:" in content:
                    self.assertNotIn(content.split(":", 1)[1].strip(), message)
        with self.subTest("missing"), override_settings(MFA_SEED_KEYS_FILE=self.seed_file + ".gone"):
            self.assert_no_write()

    def test_unusable_pepper_file_stores_no_code(self):
        self.write(self.pepper_file, "")
        with self.assertRaises(ms.SecretStorageUnavailable):
            generate_recovery_codes(self.user)
        self.assertFalse(StaticToken.objects.exists())

    def test_regeneration_answers_503_and_keeps_the_old_codes(self):
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        codes = generate_recovery_codes(self.user)
        self.client.force_login(self.user)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()
        good = open(self.pepper_file, encoding="ascii").read()
        self.write(self.pepper_file, "")
        with self.assertLogs("security", "WARNING") as logs:
            response = self.client.post(reverse("two_factor_regenerate_codes"),
                                        {"password": "Synthetic-Pass-1!", "code": _code(device)})
        self.assertEqual(response.status_code, 503)
        self.write(self.pepper_file, good)
        self.assertIsNotNone(ms.find_code(StaticDevice.objects.get(user=self.user), codes[0]))
        self.assertTrue(any("mfa.storage_unavailable" in line for line in logs.output))

    def test_wrong_key_under_the_registered_id_is_refused(self):
        TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        self.write(self.seed_file, _line("k1"))  # same id, other bytes
        with self.assertRaises(ms.SecretStorageUnavailable):
            TOTPDevice.objects.create(user=make_user("second"), name="app")
        with self.assertRaises(CommandError) as ctx:
            run("preflight")
        self.assertEqual(ctx.exception.returncode, 2)


class RecoveryCodeBindingTests(KeyringMixin, TestCase):
    """R-27, IR-01 and ND-1."""

    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.device = StaticDevice.objects.create(user=self.user, name=RECOVERY_DEVICE_NAME, confirmed=True)

    def test_stored_values_are_not_accepted_as_codes(self):
        # ND-1: the previous release accepted the stored digest itself.
        generate_recovery_codes(self.user)
        device = StaticDevice.objects.get(user=self.user)
        legacy = legacy_token(device, "abcdefghjkmn", self.pepper_file)
        stored = [legacy.token]
        stored += list(StaticToken.objects.values_list("token", flat=True))
        stored += list(RecoveryCodeDigest.objects.values_list("digest", flat=True))
        for value in stored:
            self.assertIsNone(ms.find_code(device, value))
        self.assertIsNotNone(ms.find_code(device, "abcd-efgh-jkmn"))

    def test_a_digest_moved_to_another_account_is_useless(self):
        codes = generate_recovery_codes(self.user)
        thief = make_user("thief")
        generate_recovery_codes(thief)
        theirs = StaticDevice.objects.get(user=thief)
        StaticToken.objects.filter(device__user=self.user).update(device=theirs)
        self.assertTrue(all(ms.find_code(theirs, code) is None for code in codes))

    def test_every_stored_code_is_compared(self):
        codes = generate_recovery_codes(self.user)
        device = StaticDevice.objects.get(user=self.user)
        with mock.patch.object(ms.hmac, "compare_digest", wraps=ms.hmac.compare_digest) as compare:
            ms.find_code(device, codes[0])
            first = compare.call_count
            ms.find_code(device, "wrong-code")
        self.assertEqual((first, compare.call_count - first), (10, 10))

    def test_legacy_digest_works_once_and_shows_a_notice(self):
        TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        legacy_token(self.device, "abcdefghjkmn", self.pepper_file)
        self.assertTrue(ms.has_legacy_codes(self.user))
        self.assertIsNotNone(verify_user_code(self.user, "abcd-efgh-jkmn")[0])
        self.assertIsNone(verify_user_code(self.user, "abcd-efgh-jkmn")[0])

    def test_regeneration_replaces_legacy_codes(self):
        legacy_token(self.device, "abcdefghjkmn", self.pepper_file)
        generate_recovery_codes(self.user)
        self.assertFalse(ms.has_legacy_codes(self.user))


class DeviceBoundSeedTests(KeyringMixin, TestCase):
    """R-30."""

    def setUp(self):
        super().setUp()
        self.user = make_user()

    def test_seed_does_not_open_on_another_device_of_the_same_account(self):
        first = TOTPDevice.objects.create(user=self.user, name="old", confirmed=True)
        second = TOTPDevice.objects.create(user=self.user, name="new", confirmed=True)
        TOTPDevice.objects.filter(pk=second.pk).update(key=first.key)
        second.refresh_from_db()
        self.assertFalse(second.verify_token(_code(first)))

    def test_enc1_still_verifies_migrates_and_can_be_downgraded(self):
        device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        seed = device.bin_key
        old = ms.seal(seed.hex(), self.user.pk, device.pk, ms.keyring(ms.SEED)[0], version=ms.SEALED_V1)
        TOTPDevice.objects.filter(pk=device.pk).update(key=old)
        device.refresh_from_db()
        self.assertTrue(device.verify_token(_code(device)))
        run("migrate", "--seeds", "--apply")
        device.refresh_from_db()
        self.assertEqual((ms.sealed_version(device.key), device.bin_key), (ms.SEALED_V2, seed))
        run("downgrade", "--apply")
        device.refresh_from_db()
        self.assertEqual((ms.sealed_version(device.key), device.bin_key), (ms.SEALED_V1, seed))


class RotationTests(KeyringMixin, TestCase):
    """R-25 and R-28."""

    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        self.codes = generate_recovery_codes(self.user)
        self.old = open(self.seed_file, encoding="ascii").read()
        self.new = _line("k2")

    def test_adding_a_key_does_not_change_the_write_key(self):
        self.write(self.seed_file, self.new + self.old)  # even as the first line
        self.assertEqual(ms.active_key(ms.SEED)[0], "k1")

    def test_activation_needs_confirmation_and_the_key(self):
        with self.assertRaises(CommandError):
            run("activate", "--kind", "seed", "--id", "k2", "--all-processes-restarted")  # not in the file
        self.write(self.seed_file, self.old + self.new)
        with self.assertRaises(CommandError):
            run("activate", "--kind", "seed", "--id", "k2")
        run("activate", "--kind", "seed", "--id", "k2", "--all-processes-restarted")
        self.assertEqual(ms.active_key(ms.SEED)[0], "k2")
        # Verification went on working under the old key.
        self.device.refresh_from_db()
        self.assertTrue(self.device.verify_token(_code(self.device)))

    def rotate(self):
        self.write(self.seed_file, self.old + self.new)
        run("activate", "--kind", "seed", "--id", "k2", "--all-processes-restarted")
        run("rotate", "--apply")

    def test_a_process_with_the_old_file_cannot_write(self):
        self.rotate()
        self.write(self.seed_file, self.old)  # what a stale process still has
        with self.assertRaises(ms.SecretStorageUnavailable):
            TOTPDevice.objects.create(user=make_user("late"), name="app")

    def test_retired_key_is_refused_by_the_database(self):
        self.write(self.seed_file, self.old + self.new)
        run("activate", "--kind", "seed", "--id", "k2", "--all-processes-restarted")
        with self.assertRaisesRegex(CommandError, "still use"):
            run("retire", "--kind", "seed", "--id", "k1", "--backups-checked")
        run("rotate", "--apply")
        with self.assertRaisesRegex(CommandError, "backups"):
            run("retire", "--kind", "seed", "--id", "k1")
        run("retire", "--kind", "seed", "--id", "k1", "--backups-checked")

        # The previous release knows nothing of the registry: it would write
        # an enc1 value under k1 straight to the column.
        stale = ms.seal("00" * 20, self.user.pk, self.device.pk, ms.keyring(ms.SEED)[0], version=ms.SEALED_V1)
        with self.assertRaises(DatabaseError), transaction.atomic():
            TOTPDevice.objects.filter(pk=self.device.pk).update(key=stale)
        with self.assertRaises(CommandError):
            run("activate", "--kind", "seed", "--id", "k1", "--all-processes-restarted")

    def test_active_key_cannot_be_retired(self):
        with self.assertRaisesRegex(CommandError, "active"):
            run("retire", "--kind", "seed", "--id", "k1", "--backups-checked")

    def test_pepper_rotation_keeps_old_codes_until_used(self):
        old = open(self.pepper_file, encoding="ascii").read()
        self.write(self.pepper_file, old + _line("b"))
        run("activate", "--kind", "pepper", "--id", "b", "--all-processes-restarted")
        with self.assertRaisesRegex(CommandError, "still use pepper"):
            run("retire", "--kind", "pepper", "--id", "a", "--backups-checked")
        self.assertIsNotNone(verify_user_code(self.user, self.codes[0])[0])
        generate_recovery_codes(self.user)
        self.assertEqual(set(RecoveryCodeDigest.objects.values_list("pepper_id", flat=True)), {"b"})
        run("retire", "--kind", "pepper", "--id", "a", "--backups-checked")

    def test_preflight_names_the_missing_key_and_nothing_secret(self):
        self.assertIn("passed", run("preflight"))
        self.write(self.seed_file, self.new)
        out = StringIO()
        with self.assertRaises(CommandError) as ctx:
            call_command("mfa_secrets", "preflight", stdout=out)
        self.assertEqual(ctx.exception.returncode, 2)
        self.assertIn("'k1' is needed by 1 record", out.getvalue())
        self.assertNotIn(self.new.split(":", 1)[1].strip(), out.getvalue())
        self.assertNotIn(self.device.key, out.getvalue())


class RetireRaceTests(KeyringMixin, TransactionTestCase):
    """A write under a key and its retirement cannot both succeed."""

    def test_retire_waits_for_a_write_in_progress(self):
        user = make_user()
        device = TOTPDevice.objects.create(user=user, name="app", confirmed=True)
        old = open(self.seed_file, encoding="ascii").read()
        self.write(self.seed_file, old + _line("k2"))
        run("activate", "--kind", "seed", "--id", "k2", "--all-processes-restarted")
        run("rotate", "--apply")
        stale = ms.seal("00" * 20, user.pk, device.pk, ms.keyring(ms.SEED)[0], version=ms.SEALED_V1)
        written, outcome = threading.Event(), []

        def retire():
            try:
                written.wait(10)
                run("retire", "--kind", "seed", "--id", "k1", "--backups-checked")
                outcome.append("retired")
            except CommandError:
                outcome.append("refused")
            finally:
                connections.close_all()

        thread = threading.Thread(target=retire)
        thread.start()
        with transaction.atomic():
            TOTPDevice.objects.filter(pk=device.pk).update(key=stale)
            written.set()
            thread.join(1)
            self.assertEqual(outcome, [])  # waiting for this transaction
        thread.join(30)
        self.assertEqual(outcome, ["refused"])
        self.assertEqual(MfaKey.objects.get(kind="seed", key_id="k1").state, MfaKey.READABLE)


class FirstKeyRaceTests(KeyringMixin, TransactionTestCase):
    def test_concurrent_first_use_registers_one_key(self):
        barrier, results = threading.Barrier(4), []

        def first():
            try:
                barrier.wait(10)
                results.append(ms.active_key(ms.SEED)[0])
            finally:
                connections.close_all()

        threads = [threading.Thread(target=first) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(results, ["k1"] * 4)
        self.assertEqual(MfaKey.objects.filter(kind="seed").count(), 1)


class FilePermissionTests(KeyringMixin, TestCase):
    def test_unreadable_file_fails_closed(self):
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("needs a non-root POSIX user")
        os.chmod(self.seed_file, 0)
        ms.reset_caches()
        with self.assertRaises(ms.SecretStorageUnavailable):
            TOTPDevice.objects.create(user=make_user(), name="app")
