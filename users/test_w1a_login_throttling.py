"""
W1-A regression tests for TM-03 (targeted lockout and client-IP trust).

Written against observable behaviour only (HTTP login requests, the
LoginAttempt audit trail, log output), with a controlled clock, synthetic
accounts and documentation-range addresses (RFC 5737), so the same tests run
before and after the remediation.
"""
import threading
import time
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm
from django.core.cache.backends.base import BaseCache
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from captcha.models import CaptchaStore

from .models import LoginAttempt

User = get_user_model()

PASSWORD = "Synthetic-Pass-4821!"
WRONG = "not-the-password"
ATTACKER = "198.51.100.7"
OTHER_CLIENT = "203.0.113.9"
PROXY = "10.0.0.1"

# The defaults these tests were written for (settings.py).
MAX_FAILURES = 5
LOCKOUT = timedelta(minutes=2)
SOURCE_MAX_FAILURES = 20


class FakeClock:
    """Replaces django.utils.timezone.now for the duration of a test, so
    lock windows are crossed without sleeping."""

    def __init__(self):
        self.current = timezone.now()

    def __call__(self):
        return self.current

    def advance(self, **delta):
        self.current += timedelta(**delta)


def solved_captcha():
    store = CaptchaStore.objects.create(challenge="w1a", response="w1a")
    return {"captcha_0": store.hashkey, "captcha_1": store.response}


class ClockedTestMixin:
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        patcher = mock.patch("django.utils.timezone.now", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)


def post_login(client, username, password, ip=ATTACKER, role="reader", **meta):
    return client.post(
        reverse("login"),
        {"username": username, "password": password, "role": role, **solved_captcha()},
        REMOTE_ADDR=ip,
        **meta,
    )


def post_admin_login(client, username, password, ip=ATTACKER, **meta):
    return client.post(
        reverse("admin:login"),
        {"username": username, "password": password, "next": "/admin/", **solved_captcha()},
        REMOTE_ADDR=ip,
        **meta,
    )


def logged_in(response):
    return response.status_code == 302 and "_auth_user_id" in response.wsgi_request.session


class AccountLockoutWindowTests(ClockedTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="w1a-reader", password=PASSWORD, role="reader")

    def lock(self):
        for _ in range(MAX_FAILURES):
            response = post_login(self.client, "w1a-reader", WRONG)
        self.assertContains(response, "temporarily locked")

    def test_refused_attempts_do_not_move_the_expiry(self):
        self.lock()
        for _ in range(3):  # correct password, while locked
            self.clock.advance(seconds=30)
            self.assertContains(post_login(self.client, "w1a-reader", PASSWORD), "temporarily locked")
        self.clock.advance(seconds=31)  # 2m01s after the lock was set
        self.assertTrue(logged_in(post_login(self.client, "w1a-reader", PASSWORD)))

    def test_one_failure_after_expiry_does_not_relock(self):
        """The lock must be a fixed window: once served, the count starts
        again, instead of every single later failure re-locking the
        account for another full term."""
        self.lock()
        self.clock.advance(minutes=2, seconds=1)
        response = post_login(self.client, "w1a-reader", WRONG)
        self.assertContains(response, "Invalid credentials")
        self.assertNotContains(response, "temporarily locked")
        self.assertTrue(logged_in(post_login(self.client, "w1a-reader", PASSWORD)))

    def test_attacker_cannot_hold_the_account_locked_with_one_guess_per_window(self):
        self.lock()
        for _ in range(4):
            self.clock.advance(minutes=31)  # past even the longest lockout
            post_login(self.client, "w1a-reader", WRONG, ip=ATTACKER)
        self.assertTrue(logged_in(post_login(self.client, "w1a-reader", PASSWORD, ip=OTHER_CLIENT)))

    def test_wrong_captchas_while_locked_do_not_extend_it(self):
        self.lock()
        for _ in range(5):
            self.clock.advance(seconds=20)
            self.client.post(
                reverse("login"),
                {"username": "w1a-reader", "password": PASSWORD, "role": "reader",
                 "captcha_0": "nope", "captcha_1": "nope"},
                REMOTE_ADDR=ATTACKER,
            )
        self.clock.advance(seconds=21)
        self.assertTrue(logged_in(post_login(self.client, "w1a-reader", PASSWORD)))

    def test_password_reset_restores_access_while_locked(self):
        """Legitimate recovery: a reset (here, the form PasswordResetConfirmView
        saves) proves control of the account and must not leave it locked."""
        self.lock()
        form = SetPasswordForm(self.user, {"new_password1": "Fresh-Synthetic-77!", "new_password2": "Fresh-Synthetic-77!"})
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertTrue(logged_in(post_login(self.client, "w1a-reader", "Fresh-Synthetic-77!", ip=OTHER_CLIENT)))

    def test_admin_path_uses_the_same_fixed_window(self):
        User.objects.create_user(username="w1a-staff", password=PASSWORD, role="admin", is_staff=True)
        for _ in range(MAX_FAILURES):
            post_admin_login(self.client, "w1a-staff", WRONG)
        self.assertContains(post_admin_login(self.client, "w1a-staff", PASSWORD), "temporarily locked")
        self.clock.advance(minutes=2, seconds=1)
        self.assertNotContains(post_admin_login(self.client, "w1a-staff", WRONG), "temporarily locked")
        response = post_admin_login(self.client, "w1a-staff", PASSWORD)
        self.assertEqual(response.status_code, 302)


class SourceThrottleTests(ClockedTestMixin, TestCase):
    """Password spraying: one guess per account stays under every account
    limit, so the source needs a limit of its own."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="w1a-victim", password=PASSWORD, role="reader")

    def spray(self, count=SOURCE_MAX_FAILURES, post=post_login, **kwargs):
        for i in range(count):
            post(self.client, f"w1a-sprayed-{i}", WRONG, **kwargs)

    def test_spraying_from_one_source_is_blocked(self):
        self.spray()
        response = post_login(self.client, "w1a-victim", PASSWORD, ip=ATTACKER)
        self.assertFalse(logged_in(response))
        self.assertContains(response, "Too many failed login attempts")

    def test_other_sources_are_unaffected(self):
        self.spray()
        self.assertTrue(logged_in(post_login(self.client, "w1a-victim", PASSWORD, ip=OTHER_CLIENT)))

    def test_source_block_expires(self):
        self.spray()
        self.clock.advance(minutes=15, seconds=1)
        self.assertTrue(logged_in(post_login(self.client, "w1a-victim", PASSWORD, ip=ATTACKER)))

    def test_admin_and_public_failures_share_the_source_limit(self):
        self.spray(SOURCE_MAX_FAILURES // 2)
        self.spray(SOURCE_MAX_FAILURES - SOURCE_MAX_FAILURES // 2, post=post_admin_login)
        User.objects.create_user(username="w1a-admin", password=PASSWORD, role="admin", is_staff=True)
        response = post_admin_login(self.client, "w1a-admin", PASSWORD)
        self.assertNotEqual(response.status_code, 302)
        self.assertContains(response, "Too many failed login attempts")

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=[PROXY])
    def test_forged_forwarding_headers_cannot_evade_or_poison(self):
        """A client reaching the app directly picks a new X-Real-IP (and
        X-Forwarded-For) on every request: neither may change the address
        that is throttled and audited."""
        for i in range(SOURCE_MAX_FAILURES):
            post_login(
                self.client, f"w1a-sprayed-{i}", WRONG, ip=ATTACKER,
                HTTP_X_REAL_IP=f"192.0.2.{i + 1}", HTTP_X_FORWARDED_FOR=f"192.0.2.{i + 1}",
            )
        self.assertEqual(
            set(LoginAttempt.objects.values_list("ip_address", flat=True)), {ATTACKER},
        )
        response = post_login(self.client, "w1a-victim", PASSWORD, ip=ATTACKER, HTTP_X_REAL_IP="192.0.2.200")
        self.assertFalse(logged_in(response))

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=[PROXY])
    def test_trusted_proxy_header_separates_clients_behind_the_proxy(self):
        for i in range(SOURCE_MAX_FAILURES):
            post_login(self.client, f"w1a-sprayed-{i}", WRONG, ip=PROXY, HTTP_X_REAL_IP=ATTACKER)
        self.assertEqual(
            set(LoginAttempt.objects.values_list("ip_address", flat=True)), {ATTACKER},
        )
        self.assertFalse(logged_in(post_login(self.client, "w1a-victim", PASSWORD, ip=PROXY, HTTP_X_REAL_IP=ATTACKER)))
        self.assertTrue(logged_in(post_login(self.client, "w1a-victim", PASSWORD, ip=PROXY, HTTP_X_REAL_IP=OTHER_CLIENT)))

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=[PROXY])
    def test_malformed_header_from_the_proxy_falls_back_to_the_peer(self):
        post_login(self.client, "w1a-sprayed", WRONG, ip=PROXY, HTTP_X_REAL_IP="192.0.2.1, 192.0.2.2")
        self.assertEqual(LoginAttempt.objects.get().ip_address, PROXY)


class _BrokenCache(BaseCache):
    """A cache whose every operation fails, like Redis being unreachable."""

    def __init__(self, *args, **kwargs):
        super().__init__({})

    def _fail(self, *args, **kwargs):
        raise ConnectionError("cache unavailable (test)")

    add = get = set = touch = delete = clear = incr = get_many = set_many = delete_many = has_key = _fail


@override_settings(CACHES={"default": {"BACKEND": "users.test_w1a_login_throttling._BrokenCache"}})
class CacheOutageTests(ClockedTestMixin, TestCase):
    """Selected failure behaviour: throttling does not depend on the cache,
    so a cache (Redis) outage neither disables it nor blocks logins."""

    def setUp(self):
        super().setUp()
        User.objects.create_user(username="w1a-reader", password=PASSWORD, role="reader")

    def test_lockout_still_applies(self):
        for _ in range(MAX_FAILURES):
            post_login(self.client, "w1a-reader", WRONG)
        self.assertContains(post_login(self.client, "w1a-reader", PASSWORD), "temporarily locked")

    def test_legitimate_login_still_works(self):
        self.assertTrue(logged_in(post_login(self.client, "w1a-reader", PASSWORD)))


class AuditLoggingTests(ClockedTestMixin, TestCase):
    def test_no_credentials_and_no_forged_log_lines(self):
        User.objects.create_user(username="w1a-reader", password=PASSWORD, role="reader")
        secret = "Do-Not-Log-This-7731"
        with self.assertLogs("security", level="WARNING") as logs:
            post_login(self.client, "w1a-reader", secret)
            post_login(self.client, "w1a-reader\nINFO forged entry", secret)
            for _ in range(MAX_FAILURES):
                post_login(self.client, "w1a-reader", secret)
        output = "\n".join(record.getMessage() for record in logs.records)
        self.assertNotIn(secret, output)
        self.assertNotIn(PASSWORD, output)
        for record in logs.records:
            self.assertNotIn("\n", record.getMessage())


class ConcurrentFailureTests(TransactionTestCase):
    """N parallel wrong guesses against an account one failure short of the
    lock must get one password check between them, not N."""

    THREADS = 8

    def setUp(self):
        User.objects.create_user(username="w1a-reader", password=PASSWORD, role="reader")
        User.objects.create_user(username="w1a-staff", password=PASSWORD, role="admin", is_staff=True)

    def prime(self, username, post):
        client = Client()
        for _ in range(MAX_FAILURES - 1):
            post(client, username, WRONG, ip=OTHER_CLIENT)

    def race(self, username, post, authenticate_target):
        self.prime(username, post)
        captchas = [solved_captcha() for _ in range(self.THREADS)]
        barrier = threading.Barrier(self.THREADS)
        checked = []
        lock = threading.Lock()

        from django.contrib.auth import authenticate as real_authenticate

        def slow_authenticate(*args, **kwargs):
            with lock:
                checked.append(1)
            time.sleep(0.3)  # widen the race window
            return real_authenticate(*args, **kwargs)

        def worker(index):
            try:
                barrier.wait()
                data = {"username": username, "password": WRONG, "role": "reader", "next": "/admin/", **captchas[index]}
                url = reverse("login") if post is post_login else reverse("admin:login")
                Client().post(url, data, REMOTE_ADDR=f"192.0.2.{index + 1}")
            finally:
                connections.close_all()

        with mock.patch(authenticate_target, side_effect=slow_authenticate):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(self.THREADS)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        return len(checked)

    def test_public_login(self):
        self.assertEqual(self.race("w1a-reader", post_login, "users.views.authenticate"), 1)
        self.assertEqual(
            LoginAttempt.objects.filter(username="w1a-reader", reason="invalid_credentials").count(),
            MAX_FAILURES,
        )

    def test_admin_login(self):
        self.assertEqual(self.race("w1a-staff", post_admin_login, "django.contrib.auth.forms.authenticate"), 1)
