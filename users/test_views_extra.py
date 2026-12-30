"""
Targeted tests filling gaps left by users/tests.py and users/test_two_factor.py:
the login view's `next`-redirect branches, wrong CAPTCHAs not counting towards
the lockout, profile updates, account deletion, the "already enrolled" setup
redirect, the OTP-device-throttled verify path, and the "2FA not enabled"
regenerate-codes guard.
"""
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from django_otp.plugins.otp_totp.models import TOTPDevice

from core import ratelimit

from . import throttle
from .models import LoginAttempt
from .security import check_lockout, get_client_ip, requires_captcha
from .tests import WRONG_CAPTCHA, _solved_captcha
from .test_two_factor import _mark_session_verified, PASSWORD
from .twofactor import generate_recovery_codes, user_has_2fa_enabled

User = get_user_model()


class LoginNextRedirectTests(TestCase):

    def setUp(self):
        self.login_url = reverse("login")

    def test_next_redirects_directly_when_no_2fa_gate(self):
        User.objects.create_user(username="readeruser", password=PASSWORD, role="reader")
        next_url = reverse("dashboard")

        response = self.client.post(
            self.login_url,
            {
                "username": "readeruser",
                "password": PASSWORD,
                "role": "reader",
                "next": next_url,
                **_solved_captcha(),
            },
        )

        self.assertRedirects(response, next_url)

    def test_next_is_appended_to_two_factor_url_when_gated(self):
        User.objects.create_user(username="editoruser", password=PASSWORD, role="editor")
        next_url = reverse("dashboard")

        response = self.client.post(
            self.login_url,
            {
                "username": "editoruser",
                "password": PASSWORD,
                "role": "editor",
                "next": next_url,
                **_solved_captcha(),
            },
        )

        self.assertRedirects(response, f"{reverse('two_factor_setup')}?next={next_url}")

    def test_a_next_that_is_no_address_is_ignored(self):
        User.objects.create_user(username="readeruser", password=PASSWORD, role="reader")
        response = self.client.post(self.login_url, {
            "username": "readeruser", "password": PASSWORD, "role": "reader", "next": "no-address",
            **_solved_captcha(),
        })
        self.assertRedirects(response, reverse("home"))


class WrongCaptchaDoesNotLockOutTests(TestCase):
    """
    A wrong CAPTCHA is logged but never counts towards the lockout:
    otherwise anyone could lock any account, without solving a CAPTCHA, by
    sending a handful of wrong answers. Requests refused while locked don't
    count either, so hammering a locked account can't extend the lock.
    """

    def setUp(self):
        self.username = "lockme"
        User.objects.create_user(username=self.username, password=PASSWORD, role="reader")
        self.login_url = reverse("login")

        # 4 prior password failures: enough to require a CAPTCHA (threshold
        # 2) and one short of the lockout threshold (5).
        for _ in range(4):
            self._count_password_failure()

    def _count_password_failure(self):
        # What the login view does for a wrong password: count it in the
        # throttle (users.throttle) and audit it.
        throttle.begin_attempt(self.username, "192.0.2.1")
        LoginAttempt.objects.create(username=self.username, successful=False)

    def _post(self, password="wrong-password", extra=WRONG_CAPTCHA):
        return self.client.post(
            self.login_url,
            {"username": self.username, "password": password, "role": "reader", **extra},
        )

    def test_wrong_captchas_never_lock_the_account(self):
        for _ in range(10):
            response = self._post()
            self.assertContains(response, "Incorrect CAPTCHA")

        self.assertNotContains(response, "temporarily locked")
        self.assertEqual(
            LoginAttempt.objects.filter(username=self.username, reason="captcha_failed").count(), 10,
        )
        locked, _ = check_lockout(self.username)
        self.assertFalse(locked)
        # ...and the CAPTCHA is still demanded on the next try.
        self.assertTrue(requires_captcha(self.username))

    def test_refused_attempts_while_locked_do_not_extend_the_lock(self):
        self._count_password_failure()  # 5th: locked
        locked, unlock_at = check_lockout(self.username)
        self.assertTrue(locked)

        for _ in range(3):
            self.assertContains(self._post(), "temporarily locked")

        self.assertEqual(check_lockout(self.username), (True, unlock_at))


class ClientIpTests(SimpleTestCase):
    """The logged client address can't be chosen by the client."""

    def request(self, **meta):
        return RequestFactory().get("/", REMOTE_ADDR="10.0.0.5", **meta)

    def test_forwarded_for_is_never_trusted(self):
        request = self.request(HTTP_X_FORWARDED_FOR="1.2.3.4, 10.0.0.5", HTTP_X_REAL_IP="1.2.3.4")
        self.assertEqual(get_client_ip(request), "10.0.0.5")

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["10.0.0.5"])
    def test_configured_proxy_header_is_used(self):
        request = self.request(HTTP_X_FORWARDED_FOR="6.6.6.6, 203.0.113.9", HTTP_X_REAL_IP="203.0.113.9")
        self.assertEqual(get_client_ip(request), "203.0.113.9")

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["10.0.0.5"])
    def test_falls_back_to_the_peer_when_the_header_is_missing(self):
        self.assertEqual(get_client_ip(self.request()), "10.0.0.5")

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["10.0.0.99"])
    def test_header_is_ignored_from_a_peer_that_is_not_a_trusted_proxy(self):
        request = self.request(HTTP_X_REAL_IP="203.0.113.9")
        self.assertEqual(get_client_ip(request), "10.0.0.5")


class ProfileUpdateViewTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="reader", password=PASSWORD, role="reader"
        )
        self.client.login(username="reader", password=PASSWORD)
        self.profile_url = reverse("profile")

    def test_valid_update_saves_and_redirects(self):
        response = self.client.post(
            self.profile_url,
            {"bio": "Lifelong Football Hub reader.", "favorite_team": "Arsenal"},
        )

        self.assertRedirects(response, self.profile_url)
        self.user.refresh_from_db()
        self.assertEqual(self.user.bio, "Lifelong Football Hub reader.")
        self.assertEqual(self.user.favorite_team, "Arsenal")

    def test_invalid_avatar_does_not_save_and_shows_form_errors(self):
        bogus_image = SimpleUploadedFile(
            "avatar.jpg", b"not-actually-an-image", content_type="image/jpeg"
        )

        response = self.client.post(
            self.profile_url,
            {"bio": "", "favorite_team": "", "avatar": bogus_image},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.user.refresh_from_db()
        self.assertEqual(self.user.avatar.name, "avatars/default.jpg")

    def test_pictures_per_hour_are_limited(self):
        def send(**extra):
            return self.client.post(self.profile_url, {"bio": "", "favorite_team": "Leeds", **extra}).status_code

        def picture():
            return SimpleUploadedFile("avatar.png", b"no picture", content_type="image/png")

        self.addCleanup(ratelimit.reset, "avatar", self.user.pk, window=3600)
        with mock.patch("users.views.AVATARS_PER_HOUR", 2), mock.patch("core.media.process_image", side_effect=ValidationError("x")) as work:
            self.assertEqual([send(avatar=picture()) for _ in range(3)], [200, 200, 429])
        self.assertEqual(work.call_count, 2)
        self.assertEqual(send(), 302)  # the rest of the profile can still be changed


class DeleteAccountViewTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="reader", password=PASSWORD, role="reader"
        )
        self.client.login(username="reader", password=PASSWORD)
        self.delete_url = reverse("delete_account")

    def test_wrong_password_does_not_delete_account(self):
        response = self.client.post(self.delete_url, {"password": "wrong-password"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("delete_error", response.context)
        self.assertTrue(User.objects.filter(username="reader").exists())

    def test_correct_password_deletes_account_and_redirects_home(self):
        response = self.client.post(self.delete_url, {"password": PASSWORD})

        self.assertRedirects(response, reverse("home"))
        self.assertFalse(User.objects.filter(username="reader").exists())


class TwoFactorSetupAlreadyEnabledTests(TestCase):

    def test_setup_redirects_to_profile_when_already_enabled(self):
        user = User.objects.create_user(username="reader", password=PASSWORD, role="reader")
        device = TOTPDevice.objects.create(user=user, confirmed=True)
        generate_recovery_codes(user)

        self.client.login(username="reader", password=PASSWORD)
        _mark_session_verified(self.client, device)

        response = self.client.get(reverse("two_factor_setup"))

        self.assertRedirects(response, reverse("profile"))


class TwoFactorVerifyWithoutDeviceTests(TestCase):

    def test_verify_redirects_to_setup_when_no_confirmed_device(self):
        User.objects.create_user(username="reader", password=PASSWORD, role="reader")
        self.client.login(username="reader", password=PASSWORD)

        response = self.client.get(reverse("two_factor_verify"))

        self.assertRedirects(response, reverse("two_factor_setup"))


class TwoFactorVerifyThrottledTests(TestCase):

    def test_throttled_device_shows_wait_message_instead_of_invalid_code(self):
        user = User.objects.create_user(username="authoruser", password=PASSWORD, role="author")
        device = TOTPDevice.objects.create(user=user, confirmed=True)
        # Simulate an already-in-progress throttle window rather than
        # brute-forcing real failed attempts through the view. A high
        # failure count pushes the required delay well past however long
        # this request (login + full page render) actually takes to run,
        # so the throttle window can't elapse out from under the test.
        device.throttling_failure_count = 10
        device.throttling_failure_timestamp = timezone.now()
        device.save()

        self.client.login(username="authoruser", password=PASSWORD)
        response = self.client.post(reverse("two_factor_verify"), {"code": "000000"})

        self.assertContains(response, "Too many incorrect attempts")
        self.assertNotContains(response, "Invalid code")


class TwoFactorRegenerateCodesNotEnabledTests(TestCase):

    def test_regenerate_without_2fa_enabled_shows_error(self):
        User.objects.create_user(username="reader", password=PASSWORD, role="reader")
        self.client.login(username="reader", password=PASSWORD)

        response = self.client.post(
            reverse("two_factor_regenerate_codes"), {"password": PASSWORD}
        )

        self.assertRedirects(response, reverse("profile"))
