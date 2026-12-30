"""
W1-B: behavioural tests for the defects confirmed in the review (TM-23,
TM-26, and the admin MFA-reset part of TM-30).

Each test drives only public HTTP endpoints, settings and library objects
that exist both before and after the W1-B change, so the same file runs
against the base commit (where every test here fails, demonstrating the
defect) and against the remediation (where it passes).
"""
import re
import secrets
import threading
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.auth.tokens import PasswordResetTokenGenerator, default_token_generator
from django.core import mail
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.oath import totp as raw_totp
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from config.test_w0_hardening import last_json_line, load_settings_in_subprocess

from .twofactor import generate_recovery_codes, user_has_2fa_enabled

User = get_user_model()

ORIGIN = "https://hub.example.test"


def password():
    return secrets.token_urlsafe(18)


def current_code(device):
    return f"{raw_totp(device.bin_key, device.step, device.t0, device.digits):0{device.digits}d}"


def verified_client(user, device):
    client = Client()
    client.force_login(user)
    session = client.session
    session[DEVICE_ID_SESSION_KEY] = device.persistent_id
    session.save()
    return client


def run_in_threads(*targets, timeout=60):
    """Run each target in its own thread with its own database connection."""
    results, errors = [None] * len(targets), []

    def wrap(index, target):
        def run():
            try:
                results[index] = target()
            except Exception as exc:  # reported by the caller
                errors.append(exc)
            finally:
                connections.close_all()
        return run

    threads = [threading.Thread(target=wrap(i, t)) for i, t in enumerate(targets)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout)
    return results, errors


def rendezvous(parties, timeout=2.0):
    """A wait() that lets `parties` callers meet, but never blocks longer than
    `timeout`: when the code under test serialises them (a row lock), the
    first caller simply proceeds alone."""
    barrier = threading.Barrier(parties)

    def wait():
        try:
            barrier.wait(timeout)
        except threading.BrokenBarrierError:
            pass
    return wait


# --- TM-26: password-only first MFA enrollment ------------------------------

class PasswordOnlyEnrollmentTests(TestCase):
    def setUp(self):
        self.pw = password()
        self.editor = User.objects.create_user(username="w1b-editor", password=self.pw, role="editor")
        self.client.login(username="w1b-editor", password=self.pw)

    def test_setup_secret_is_not_revealed_to_a_password_only_session(self):
        response = self.client.get(reverse("two_factor_setup"))
        self.assertNotContains(response, "data:image/png;base64,")
        self.assertFalse(TOTPDevice.objects.filter(user=self.editor).exists())

    def test_password_only_session_cannot_activate_an_authenticator(self):
        self.client.get(reverse("two_factor_setup"))
        for device in TOTPDevice.objects.filter(user=self.editor):
            self.client.post(reverse("two_factor_setup"), {"code": current_code(device)})
        self.assertFalse(user_has_2fa_enabled(self.editor))


class StaffMandatoryMfaTests(TestCase):
    """is_staff / is_superuser accounts reach /admin/; their `role` field
    (default "reader") must not exempt them from mandatory MFA."""

    def test_superuser_with_default_role_must_enroll_before_admin(self):
        pw = password()
        User.objects.create_superuser(username="w1b-root", email="root@example.test", password=pw)
        self.client.login(username="w1b-root", password=pw)
        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("two_factor_setup"), response["Location"])

    def test_staff_with_default_role_must_enroll_before_admin(self):
        pw = password()
        User.objects.create_user(username="w1b-staff", password=pw, is_staff=True)
        self.client.login(username="w1b-staff", password=pw)
        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("two_factor_setup"), response["Location"])


# --- TM-23: password reset ----------------------------------------------------

# PASSWORD_RESET_LEGACY_EMAIL_FALLBACK: the recipient here is the registration
# address, which exists on both trees (the base has no recovery addresses).
# The defects shown - lifetime, limits, link origin, double submission - do
# not depend on which address receives the link.
@override_settings(ACCOUNT_EMAIL_ORIGIN=ORIGIN, PASSWORD_RESET_MIN_RESPONSE_SECONDS=0,
                   PASSWORD_RESET_LEGACY_EMAIL_FALLBACK=True)
class PasswordResetDefectTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="w1b-reader", email="w1b-reader@example.test", password=password(), role="reader",
        )

    def test_reset_token_expires_after_thirty_minutes(self):
        issued = default_token_generator._now()
        token = default_token_generator.make_token(self.user)
        later = issued + timedelta(minutes=31)
        with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=later):
            self.assertFalse(default_token_generator.check_token(self.user, token))

    def test_reset_requests_are_limited_per_address(self):
        for _ in range(4):
            response = self.client.post(reverse("password_reset"), {"email": "w1b-reader@example.test"})
            self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 3)

    @override_settings(ALLOWED_HOSTS=["testserver", "attacker.example.test"])
    def test_reset_link_uses_the_configured_origin_not_the_request_host(self):
        self.client.post(
            reverse("password_reset"), {"email": "w1b-reader@example.test"}, HTTP_HOST="attacker.example.test",
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("attacker.example.test", mail.outbox[0].body)
        self.assertIn(f"{ORIGIN}/password-reset/confirm/", mail.outbox[0].body)


class ResetEmailNotLoggedByDefaultTests(TestCase):
    def test_non_debug_default_email_backend_does_not_print_messages(self):
        code = (
            "import json, django; from django.conf import settings; "
            "print(json.dumps({'backend': settings.EMAIL_BACKEND}))"
        )
        result = load_settings_in_subprocess(code, DEBUG="False", EMAIL_BACKEND=None, ALLOWED_HOSTS="example.test")
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        backend = last_json_line(result)["backend"]
        self.assertNotIn("console", backend)
        self.assertNotIn("filebased", backend)


# PASSWORD_RESET_LEGACY_EMAIL_FALLBACK: the recipient here is the registration
# address, which exists on both trees (the base has no recovery addresses).
# The defects shown - lifetime, limits, link origin, double submission - do
# not depend on which address receives the link.
@override_settings(ACCOUNT_EMAIL_ORIGIN=ORIGIN, PASSWORD_RESET_MIN_RESPONSE_SECONDS=0,
                   PASSWORD_RESET_LEGACY_EMAIL_FALLBACK=True)
class ConcurrentResetTests(TransactionTestCase):
    def test_two_submissions_of_one_reset_link_cannot_both_succeed(self):
        user = User.objects.create_user(
            username="w1b-race", email="w1b-race@example.test", password=password(), role="reader",
        )
        Client().post(reverse("password_reset"), {"email": "w1b-race@example.test"})
        link = re.search(r"https?://\S+/password-reset/confirm/\S+/", mail.outbox[0].body).group(0)
        path = "/" + link.split("://", 1)[1].split("/", 1)[1]

        clients, set_urls = [Client(), Client()], []
        for client in clients:
            response = client.get(path, follow=True)
            set_urls.append(response.redirect_chain[-1][0])

        from django.contrib.auth.forms import SetPasswordForm
        original_save, meet = SetPasswordForm.save, rendezvous(2)

        def slow_save(form, *args, **kwargs):
            meet()  # both submissions have passed every check before either saves
            return original_save(form, *args, **kwargs)

        def submit(client, url):
            new = password()
            response = client.post(url, {"new_password1": new, "new_password2": new})
            return response.status_code == 302 and "/password-reset/complete/" in response["Location"]

        with mock.patch.object(SetPasswordForm, "save", slow_save):
            results, errors = run_in_threads(
                lambda: submit(clients[0], set_urls[0]), lambda: submit(clients[1], set_urls[1]),
            )
        self.assertEqual(errors, [])
        self.assertEqual(results.count(True), 1, results)
        user.refresh_from_db()


# --- one-time codes under concurrency ------------------------------------------

class ConcurrentCodeTests(TransactionTestCase):
    """A reader with voluntary 2FA (readers may hold several sessions)."""

    def setUp(self):
        self.pw = password()
        self.user = User.objects.create_user(username="w1b-otp", password=self.pw, role="reader")
        self.device = TOTPDevice.objects.create(user=self.user, name="authenticator-app", confirmed=True)
        self.codes = generate_recovery_codes(self.user)
        self.clients = []
        for _ in range(2):
            client = Client()
            client.login(username="w1b-otp", password=self.pw)
            self.clients.append(client)

    def verify_all(self, code):
        def verify(client):
            response = client.post(reverse("two_factor_verify"), {"code": code})
            return response.status_code == 302 and reverse("two_factor_verify") not in response["Location"]
        return run_in_threads(*(lambda c=c: verify(c) for c in self.clients))

    def test_one_recovery_code_cannot_be_used_twice_concurrently(self):
        original_delete, meet = StaticToken.delete, rendezvous(2)

        def slow_delete(token, *args, **kwargs):
            meet()  # both requests found the unused code before either consumed it
            return original_delete(token, *args, **kwargs)

        with mock.patch.object(StaticToken, "delete", slow_delete):
            results, errors = self.verify_all(self.codes[0])
        self.assertEqual(errors, [])
        self.assertEqual(results.count(True), 1, results)

    def test_one_totp_code_cannot_be_used_twice_concurrently(self):
        original_reset, meet = TOTPDevice.throttle_reset, rendezvous(2)

        def slow_reset(device, *args, **kwargs):
            meet()  # both requests accepted the code before either recorded its use
            return original_reset(device, *args, **kwargs)

        with mock.patch.object(TOTPDevice, "throttle_reset", slow_reset):
            results, errors = self.verify_all(current_code(self.device))
        self.assertEqual(errors, [])
        self.assertEqual(results.count(True), 1, results)


# --- MFA lifecycle: an existing session or password alone is not enough --------

class FactorManagementStepUpTests(TestCase):
    def setUp(self):
        self.pw = password()
        self.reader = User.objects.create_user(username="w1b-voluntary", password=self.pw, role="reader")
        self.device = TOTPDevice.objects.create(user=self.reader, name="authenticator-app", confirmed=True)
        generate_recovery_codes(self.reader)
        self.client = verified_client(self.reader, self.device)

    def test_disabling_mfa_needs_the_current_factor_not_just_the_password(self):
        self.client.post(reverse("two_factor_disable"), {"password": self.pw})
        self.assertTrue(user_has_2fa_enabled(self.reader))

    def test_regenerating_recovery_codes_needs_the_current_factor(self):
        before = set(StaticToken.objects.filter(device__user=self.reader).values_list("token", flat=True))
        self.client.post(reverse("two_factor_regenerate_codes"), {"password": self.pw})
        after = set(StaticToken.objects.filter(device__user=self.reader).values_list("token", flat=True))
        self.assertEqual(before, after)


class SessionRotationTests(TestCase):
    def test_session_key_changes_when_the_session_becomes_otp_verified(self):
        pw = password()
        user = User.objects.create_user(username="w1b-rotate", password=pw, role="reader")
        device = TOTPDevice.objects.create(user=user, name="authenticator-app", confirmed=True)
        self.client.login(username="w1b-rotate", password=pw)
        before = self.client.session.session_key
        response = self.client.post(reverse("two_factor_verify"), {"code": current_code(device)})
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(self.client.session.session_key, before)


# --- TM-30 (MFA reset slice): administrative paths ---------------------------------

class AdminMfaAuthorityTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            username="w1b-super", email="super@example.test", password=password(), role="admin",
        )
        TOTPDevice.objects.create(user=self.root, name="authenticator-app", confirmed=True)
        generate_recovery_codes(self.root)
        self.staff = User.objects.create_user(
            username="w1b-staffer", password=password(), role="editor", is_staff=True,
        )
        self.staff_device = TOTPDevice.objects.create(user=self.staff, name="authenticator-app", confirmed=True)

    def grant(self, *codenames):
        self.staff.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
        return verified_client(self.staff, self.staff_device)

    def test_user_change_permission_cannot_reset_a_superusers_mfa(self):
        client = self.grant("change_customuser", "view_customuser")
        client.post(
            reverse("admin:users_customuser_changelist"),
            {"action": "reset_two_factor_enrollment", "_selected_action": [str(self.root.pk)]},
        )
        self.assertTrue(user_has_2fa_enabled(self.root))
        self.assertTrue(StaticDevice.objects.filter(user=self.root).exists())

    def test_device_permissions_cannot_add_an_authenticator_for_another_user(self):
        client = self.grant("add_totpdevice", "view_totpdevice", "change_totpdevice")
        response = client.get("/admin/otp_totp/totpdevice/add/")
        self.assertIn(response.status_code, (302, 403, 404))
        client.post("/admin/otp_totp/totpdevice/add/", {
            "user": str(self.root.pk), "name": "planted", "confirmed": "on",
            "key": secrets.token_hex(20), "step": "30", "t0": "0", "digits": "6", "tolerance": "1", "drift": "0",
        })
        self.assertFalse(TOTPDevice.objects.filter(user=self.root, name="planted").exists())

    def test_device_permissions_cannot_delete_another_users_authenticator(self):
        client = self.grant("delete_totpdevice", "view_totpdevice")
        device = TOTPDevice.objects.get(user=self.root)
        client.post(f"/admin/otp_totp/totpdevice/{device.pk}/delete/", {"post": "yes"})
        self.assertTrue(TOTPDevice.objects.filter(pk=device.pk).exists())
