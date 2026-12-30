"""
Unit tests for users.throttle and users.security.get_client_ip (W1-A,
TM-03). These exercise the new API directly; the behavioural before/after
tests are in test_w1a_login_throttling.py.
"""
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.checks import run_checks
from django.core.management import call_command
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import security, throttle
from .models import LoginThrottle


class Clock:
    def __init__(self):
        self.current = timezone.now()

    def __call__(self):
        return self.current

    def advance(self, **delta):
        self.current += timedelta(**delta)


class ThrottleTestCase(TestCase):
    def setUp(self):
        self.clock = Clock()
        patcher = mock.patch.object(throttle, "now", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def record_failure(self, username="alice", ip="198.51.100.7"):
        attempt = throttle.begin_attempt(username, ip)
        return attempt

    def lock_account(self, username="alice"):
        for i in range(5):
            attempt = throttle.begin_attempt(username, f"192.0.2.{i + 1}")
        self.assertEqual(attempt.locked_scope, throttle.ACCOUNT)
        return attempt.unlock_at


class AccountThrottleTests(ThrottleTestCase):
    def test_lock_is_anchored_at_the_threshold_event(self):
        unlock_at = self.lock_account()
        self.assertEqual(unlock_at, self.clock.current + timedelta(minutes=2))

    def test_refused_attempts_leave_the_row_untouched(self):
        self.lock_account()
        before = LoginThrottle.objects.get(scope=throttle.ACCOUNT)
        for _ in range(10):
            self.clock.advance(seconds=5)
            self.assertFalse(throttle.begin_attempt("alice", "192.0.2.50").allowed)
        after = LoginThrottle.objects.get(scope=throttle.ACCOUNT)
        self.assertEqual(
            (before.failures, before.locked_until, before.lockouts),
            (after.failures, after.locked_until, after.lockouts),
        )

    def test_repeated_lockouts_escalate_and_are_capped(self):
        durations = []
        for _ in range(7):
            start = self.clock.current
            unlock_at = self.lock_account()
            durations.append(unlock_at - start)
            self.clock.current = unlock_at
        self.assertEqual(
            [d.total_seconds() / 60 for d in durations], [2, 4, 8, 16, 30, 30, 30],
        )

    def test_escalation_resets_after_a_quiet_day(self):
        self.lock_account()
        self.clock.advance(hours=24, minutes=3)
        start = self.clock.current
        self.assertEqual(self.lock_account() - start, timedelta(minutes=2))

    def test_success_clears_the_account(self):
        for _ in range(4):
            self.record_failure()
        attempt = throttle.begin_attempt("alice", "198.51.100.7")
        self.assertEqual(attempt.locked_scope, throttle.ACCOUNT)  # the 5th, counted up front
        throttle.settle_success(attempt)
        self.assertFalse(throttle.status("alice").locked)
        self.assertFalse(throttle.status("alice").captcha_required)

    def test_failures_outside_the_window_are_forgotten(self):
        for _ in range(4):
            self.record_failure()
        self.clock.advance(minutes=15)
        self.assertIsNone(self.record_failure().locked_scope)

    def test_forms_of_one_name_share_a_counter_and_other_names_do_not(self):
        # Stage 12-E (FR-01): letter case is part of the name, because the
        # password check is case-sensitive too. Spaces around it are not.
        for name in ("alice", "alice ", " alice", "\talice", "\uff41lice"):
            attempt = throttle.begin_attempt(name, "192.0.2.9")
        self.assertEqual(attempt.locked_scope, throttle.ACCOUNT)
        self.assertFalse(throttle.status("Alice").locked)

    def test_captcha_required_after_threshold_and_after_a_lockout(self):
        self.assertFalse(throttle.status("alice").captcha_required)
        self.record_failure()
        self.record_failure()
        self.assertTrue(throttle.status("alice").captcha_required)
        self.lock_account("bob")
        self.clock.advance(minutes=3)
        self.assertTrue(throttle.status("bob").captcha_required)

    def test_no_plaintext_names_or_addresses_are_stored(self):
        self.record_failure("alice", "198.51.100.7")
        stored = " ".join(LoginThrottle.objects.values_list("key", flat=True))
        self.assertNotIn("alice", stored)
        self.assertNotIn("198.51.100.7", stored)

    def test_password_change_clears_the_lock(self):
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(username="alice", password="x-Synthetic-1")
        self.lock_account("alice")
        user.set_password("y-Synthetic-2")
        user.save()
        self.assertFalse(throttle.status("alice").locked)

    def test_unlock_and_prune_commands(self):
        self.lock_account()
        out = StringIO()
        call_command("login_throttle", "unlock", "--username", "alice", "--reason", "test", stdout=out)
        self.assertFalse(throttle.status("alice").locked)
        call_command("login_throttle", "prune", stdout=out)


class SourceThrottleTests(ThrottleTestCase):
    def test_source_locks_after_aggregate_failures(self):
        for i in range(19):
            self.assertIsNone(throttle.begin_attempt(f"user{i}", "198.51.100.7").locked_scope)
        attempt = throttle.begin_attempt("user19", "198.51.100.7")
        self.assertEqual(attempt.locked_scope, throttle.SOURCE)
        self.assertEqual(throttle.status("someone-else", "198.51.100.7").locked_scope, throttle.SOURCE)
        self.assertFalse(throttle.status("someone-else", "203.0.113.9").locked)

    def test_ipv6_clients_are_counted_per_64(self):
        for i in range(20):
            throttle.begin_attempt(f"user{i}", f"2001:db8:1:2::{i + 1:x}")
        self.assertTrue(throttle.status("x", "2001:db8:1:2:ffff::1").locked)
        self.assertFalse(throttle.status("x", "2001:db8:1:3::1").locked)

    def test_ipv4_mapped_addresses_count_as_ipv4(self):
        self.assertEqual(throttle.source_key("::ffff:198.51.100.7"), throttle.source_key("198.51.100.7"))

    def test_a_success_takes_back_only_its_own_count(self):
        for i in range(10):
            throttle.begin_attempt(f"user{i}", "198.51.100.7")
        throttle.settle_success(throttle.begin_attempt("good", "198.51.100.7"))
        row = LoginThrottle.objects.get(scope=throttle.SOURCE)
        self.assertEqual(row.failures, 10)

    @override_settings(LOGIN_SOURCE_MAX_FAILURES=3)
    def test_thresholds_are_configurable(self):
        for i in range(3):
            attempt = throttle.begin_attempt(f"user{i}", "198.51.100.7")
        self.assertEqual(attempt.locked_scope, throttle.SOURCE)


class ClientIpTests(SimpleTestCase):
    def request(self, peer, **meta):
        return RequestFactory().get("/", REMOTE_ADDR=peer, **meta)

    def setUp(self):
        security._proxy_cache.update(spec=None, networks=(), expires=0.0)

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["10.0.0.0/24"])
    def test_cidr_ranges(self):
        self.assertEqual(security.get_client_ip(self.request("10.0.0.7", HTTP_X_REAL_IP="203.0.113.5")), "203.0.113.5")
        self.assertEqual(security.get_client_ip(self.request("10.0.1.7", HTTP_X_REAL_IP="203.0.113.5")), "10.0.1.7")

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["nginx"])
    def test_host_names_are_resolved_and_cached(self):
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.3", 0))]) as lookup:
            for _ in range(3):
                self.assertEqual(
                    security.get_client_ip(self.request("10.0.0.3", HTTP_X_REAL_IP="203.0.113.5")), "203.0.113.5",
                )
        self.assertEqual(lookup.call_count, 1)

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["nginx"])
    def test_unresolvable_proxy_is_not_trusted(self):
        with mock.patch("socket.getaddrinfo", side_effect=OSError):
            self.assertEqual(
                security.get_client_ip(self.request("10.0.0.3", HTTP_X_REAL_IP="203.0.113.5")), "10.0.0.3",
            )

    def test_audit_name_neutralises_control_characters(self):
        self.assertEqual(security.audit_name("a\nb\rc\x1b"), "a?b?c?")
        self.assertTrue(security.audit_name("x" * 500).endswith("..."))
        self.assertLessEqual(len(security.audit_name("x" * 500)), 67)


class ProxyConfigurationCheckTests(SimpleTestCase):
    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=[])
    def test_warns_when_the_header_has_no_trusted_proxy(self):
        ids = [message.id for message in run_checks()]
        self.assertIn("users.W001", ids)

    @override_settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["nginx"])
    def test_quiet_when_configured(self):
        ids = [message.id for message in run_checks()]
        self.assertNotIn("users.W001", ids)
