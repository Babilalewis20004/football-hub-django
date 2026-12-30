"""
W1-A-R1 (TM-03): concurrency at the source threshold, username
normalisation, the real password-reset flow, database failure, source
isolation, the operator unlock and counter pruning.
"""
import re
import secrets
import threading
import time
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import authenticate as real_authenticate
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import throttle
from .models import LoginAttempt, LoginThrottle, RecoveryAddress
from .test_w1a_login_throttling import (
    MAX_FAILURES, PASSWORD, SOURCE_MAX_FAILURES, WRONG, logged_in, post_admin_login, post_login, solved_captcha,
)

User = get_user_model()


class ConcurrentSourceThresholdTests(TransactionTestCase):
    """Parallel guesses against different usernames from one source sitting
    one failure below its limit: one password check between them."""

    THREADS = 8

    def test_one_password_check_at_the_source_threshold(self):
        client = Client()
        for i in range(SOURCE_MAX_FAILURES - 1):
            post_login(client, f"r1-spray-{i}", WRONG, ip="198.51.100.20")
        captchas = [solved_captcha() for _ in range(self.THREADS)]
        barrier = threading.Barrier(self.THREADS)
        checked, lock = [], threading.Lock()

        def slow(*args, **kwargs):
            with lock:
                checked.append(1)
            time.sleep(0.3)
            return real_authenticate(*args, **kwargs)

        def worker(i):
            try:
                barrier.wait()
                Client().post(
                    reverse("login"),
                    {"username": f"r1-parallel-{i}", "password": WRONG, "role": "reader", **captchas[i]},
                    REMOTE_ADDR="198.51.100.20",
                )
            finally:
                connections.close_all()

        with mock.patch("users.views.authenticate", side_effect=slow):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(self.THREADS)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        self.assertEqual(len(checked), 1)
        self.assertTrue(throttle.status("anyone", "198.51.100.20").locked)


class UsernameNormalisationTests(TestCase):
    def setUp(self):
        User.objects.create_user(username="r1reader", password=PASSWORD, role="reader")

    def test_variants_share_one_account_counter(self):
        # Every form the login accepts for this account. Letter case is not
        # one of them (Stage 12-E, FR-01): see the next test.
        for name in ("r1reader ", " r1reader ", "ｒ１ｒｅａｄｅｒ", "r1ｒeader", "r1reader"):
            post_login(self.client, name, WRONG)
        self.assertContains(post_login(self.client, "r1reader", PASSWORD), "temporarily locked")

    def test_another_letter_case_is_another_name(self):
        for name in ("R1Reader", "R1READER", "R1reader", "r1READER", "r1Reader"):
            self.assertFalse(logged_in(post_login(self.client, name, PASSWORD)))
        self.assertTrue(logged_in(post_login(self.client, "r1reader", PASSWORD)))

    def test_admin_form_counts_nfkc_variants_against_the_real_account(self):
        User.objects.create_user(username="r1staff", password=PASSWORD, role="admin", is_staff=True)
        for _ in range(MAX_FAILURES):
            post_admin_login(self.client, "ｒ１ｓｔａｆｆ", WRONG)  # Django's UsernameField NFKC-normalises
        self.assertContains(post_admin_login(self.client, "r1staff", PASSWORD), "temporarily locked")


# W1-B: reset links are built from the configured ACCOUNT_EMAIL_ORIGIN, never
# from the request's Host header, and no reset mail is sent when it is unset.
# The response-time floor is switched off here only to keep the test fast.
@override_settings(ACCOUNT_EMAIL_ORIGIN="https://hub.example.test", PASSWORD_RESET_MIN_RESPONSE_SECONDS=0)
class PasswordResetFlowTests(TestCase):
    """Through the real reset views, not just the form."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="r1reset", email="r1reset@example.test", password=PASSWORD, role="reader",
        )
        # W1-B-R1: reset links go only to a verified recovery address.
        RecoveryAddress.objects.create(user=self.user, email="r1reset@example.test",
                                       verified_at=timezone.now(), usable_after=timezone.now())
        for _ in range(MAX_FAILURES):
            post_login(self.client, "r1reset", WRONG)

    def test_requesting_a_reset_alone_does_not_unlock(self):
        self.client.post(reverse("password_reset"), {"email": "r1reset@example.test"})
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(throttle.status("r1reset").locked)

    def test_completing_a_reset_unlocks_and_the_new_password_works(self):
        new_password = secrets.token_urlsafe(16)  # generated, so no credential literal in the repo
        self.client.post(reverse("password_reset"), {"email": "r1reset@example.test"})
        link = re.search(r"https?://\S+/password-reset/confirm/\S+/", mail.outbox[0].body).group(0)
        path = link.split("://", 1)[1].split("/", 1)[1]
        response = self.client.get("/" + path, follow=True)
        set_password_url = response.redirect_chain[-1][0]
        response = self.client.post(
            set_password_url, {"new_password1": new_password, "new_password2": new_password},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(throttle.status("r1reset").locked)
        self.assertTrue(logged_in(post_login(Client(), "r1reset", new_password, ip="203.0.113.50")))


class DatabaseFailureTests(TestCase):
    """If the throttle's storage fails, login fails closed: no password is
    checked and nobody is logged in."""

    def setUp(self):
        User.objects.create_user(username="r1db", password=PASSWORD, role="reader")
        self.client = Client(raise_request_exception=False)

    def assert_fails_closed(self, target, admin=False):
        checked = []
        tracker = "django.contrib.auth.forms.authenticate" if admin else "users.views.authenticate"
        with mock.patch(target, side_effect=OperationalError("database unavailable (test)")), \
                mock.patch(tracker, side_effect=lambda *a, **k: checked.append(1)):
            response = (post_admin_login if admin else post_login)(self.client, "r1db", PASSWORD)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(checked, [])
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_counter_write_failure(self):
        self.assert_fails_closed("users.throttle._locked_rows")

    def test_status_read_failure(self):
        self.assert_fails_closed("users.throttle.status")

    def test_admin_counter_write_failure(self):
        User.objects.create_user(username="r1dbadmin", password=PASSWORD, role="admin", is_staff=True)
        checked = []
        with mock.patch("users.throttle._locked_rows", side_effect=OperationalError("down")), \
                mock.patch("django.contrib.auth.forms.authenticate", side_effect=lambda *a, **k: checked.append(1)):
            response = post_admin_login(self.client, "r1dbadmin", PASSWORD)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(checked, [])


class SourceIsolationTests(TestCase):
    def test_neighbouring_ipv4_addresses_are_separate(self):
        for i in range(SOURCE_MAX_FAILURES):
            post_login(self.client, f"r1-iso-{i}", WRONG, ip="198.51.100.30")
        User.objects.create_user(username="r1iso", password=PASSWORD, role="reader")
        self.assertFalse(logged_in(post_login(self.client, "r1iso", PASSWORD, ip="198.51.100.30")))
        self.assertTrue(logged_in(post_login(Client(), "r1iso", PASSWORD, ip="198.51.100.31")))


class OperatorUnlockTests(TestCase):
    def setUp(self):
        for name in ("r1-alice", "r1-bob"):
            for i in range(MAX_FAILURES):
                throttle.begin_attempt(name, f"192.0.2.{i + 1}")
        for i in range(SOURCE_MAX_FAILURES):
            throttle.begin_attempt(f"r1-spray-{i}", "198.51.100.40")

    def unlock(self, *args):
        out = StringIO()
        with self.assertLogs("security", "WARNING") as logs:
            call_command("login_throttle", "unlock", *args, stdout=out)
        return out.getvalue(), "\n".join(r.getMessage() for r in logs.records)

    def test_account_unlock_is_scoped_to_that_account(self):
        # Stage 12-E (FR-01): the name is taken in its exact letter case.
        other, _ = self.unlock("--username", "R1-Alice", "--reason", "TICKET-0")
        self.assertIn("Letter case counts", other)
        self.assertTrue(throttle.status("r1-alice").locked)
        _, log = self.unlock("--username", "r1-alice", "--reason", "TICKET-1")
        self.assertFalse(throttle.status("r1-alice").locked)
        self.assertTrue(throttle.status("r1-bob").locked)
        self.assertTrue(throttle.status("x", "198.51.100.40").locked)
        self.assertIn("TICKET-1", log)
        self.assertIn("r1-alice", log)
        self.assertTrue(LoginAttempt.objects.filter(reason="operator_unlock_account", username="r1-alice").exists())

    def test_source_unlock_is_scoped_to_that_source(self):
        _, log = self.unlock("--ip", "198.51.100.40", "--reason", "TICKET-2")
        self.assertFalse(throttle.status("x", "198.51.100.40").locked)
        self.assertTrue(throttle.status("r1-alice").locked)
        self.assertIn("198.51.100.40", log)
        self.assertTrue(LoginAttempt.objects.filter(reason="operator_unlock_source", ip_address="198.51.100.40").exists())

    def test_reason_is_required_and_targets_are_exclusive(self):
        with self.assertRaises(CommandError):
            call_command("login_throttle", "unlock", "--username", "r1-alice", stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command("login_throttle", "unlock", "--username", "r1-alice", "--ip", "198.51.100.40",
                         "--reason", "x", stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command("login_throttle", "unlock", "--ip", "not-an-ip", "--reason", "x", stdout=StringIO())
        self.assertTrue(throttle.status("r1-alice").locked)

    def test_log_line_neutralises_control_characters(self):
        _, log = self.unlock("--username", "r1-alice\nINFO forged", "--reason", "x\ny")
        self.assertNotIn("\n", log)


class PruneTests(TestCase):
    def make(self, name, *, age, locked_for=None, lockouts=0):
        attempt = throttle.begin_attempt(name, None)
        row = LoginThrottle.objects.get(key=attempt.account_key)
        now = throttle.now()
        LoginThrottle.objects.filter(pk=row.pk).update(
            updated_at=now - age,
            window_started_at=now - age,
            locked_until=(now + locked_for) if locked_for else None,
            lockouts=lockouts,
            last_locked_at=(now - age) if lockouts else None,
        )
        return row.pk

    def setUp(self):
        self.stale = self.make("r1-stale", age=timedelta(days=3))
        self.stale_expired_lock = self.make("r1-expired", age=timedelta(days=3), locked_for=-timedelta(days=2))
        self.stale_active_lock = self.make("r1-active", age=timedelta(days=3), locked_for=timedelta(minutes=10))
        self.recent = self.make("r1-recent", age=timedelta(hours=1))
        self.escalation_memory = self.make("r1-escalated", age=timedelta(hours=30), lockouts=3)
        LoginAttempt.objects.create(username="r1-stale", successful=False, reason="invalid_credentials")

    def remaining(self):
        return set(LoginThrottle.objects.values_list("pk", flat=True))

    def test_removes_only_eligible_counters(self):
        self.assertEqual(throttle.prune(), 2)
        self.assertEqual(self.remaining(), {self.stale_active_lock, self.recent, self.escalation_memory})

    def test_is_idempotent_and_keeps_the_audit_trail(self):
        audit = LoginAttempt.objects.count()
        call_command("login_throttle", "prune", stdout=StringIO())
        after_first = self.remaining()
        out = StringIO()
        call_command("login_throttle", "prune", stdout=out)
        self.assertIn("Pruned 0", out.getvalue())
        self.assertEqual(self.remaining(), after_first)
        self.assertEqual(LoginAttempt.objects.count(), audit)

    def test_a_short_older_than_cannot_cut_into_live_state(self):
        throttle.prune(older_than=timedelta(minutes=1))
        self.assertIn(self.escalation_memory, self.remaining())
        self.assertIn(self.recent, self.remaining())

    def test_cutoff_follows_a_longer_escalation_reset(self):
        with self.settings(LOGIN_LOCKOUT_RESET_HOURS=96):
            self.assertEqual(throttle.prune(), 0)


class ProxyReResolutionTests(TestCase):
    """A recreated proxy may come back with a new address: a request from an
    unknown peer triggers a fresh lookup, at most every few seconds."""

    def setUp(self):
        from . import security
        self.security = security
        security._proxy_cache.update(spec=None, networks=(), expires=0.0, resolved_at=0.0, has_names=False)

    def request(self, peer):
        from django.test import RequestFactory
        return RequestFactory().get("/", REMOTE_ADDR=peer, HTTP_X_REAL_IP="203.0.113.77")

    def test_new_proxy_address_is_picked_up_without_waiting_for_the_cache(self):
        answers = {"addr": "10.0.0.3"}

        def lookup(*args, **kwargs):
            return [(2, 1, 6, "", (answers["addr"], 0))]

        with self.settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["nginx"]), \
                mock.patch("socket.getaddrinfo", side_effect=lookup) as dns:
            self.assertEqual(self.security.get_client_ip(self.request("10.0.0.3")), "203.0.113.77")
            answers["addr"] = "10.0.0.9"  # nginx recreated
            self.security._proxy_cache["resolved_at"] -= 10
            self.assertEqual(self.security.get_client_ip(self.request("10.0.0.9")), "203.0.113.77")
            self.assertEqual(dns.call_count, 2)
            # The old address is no longer trusted.
            self.assertEqual(self.security.get_client_ip(self.request("10.0.0.3")), "10.0.0.3")

    def test_lookups_on_misses_are_rate_limited(self):
        with self.settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["nginx"]), \
                mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.3", 0))]) as dns:
            for _ in range(20):
                self.assertEqual(self.security.get_client_ip(self.request("10.0.0.66")), "10.0.0.66")
        self.assertEqual(dns.call_count, 1)

    def test_lookup_failure_trusts_nothing_until_the_name_resolves_again(self):
        """Docker answers a removed container with "temporary failure", so
        the old address must not stay trusted: whoever gets it next could
        choose their own recorded address."""
        good = [(2, 1, 6, "", ("10.0.0.3", 0))]
        with self.settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["nginx"]):
            with mock.patch("socket.getaddrinfo", return_value=good):
                self.assertEqual(self.security.get_client_ip(self.request("10.0.0.3")), "203.0.113.77")
            self.security._proxy_cache["expires"] = 0.0
            with mock.patch("socket.getaddrinfo", side_effect=OSError("dns down")) as dns, \
                    self.assertLogs("security", "WARNING"):
                self.assertEqual(self.security.get_client_ip(self.request("10.0.0.3")), "10.0.0.3")
                # Not looked up again on every request while it's failing.
                self.assertEqual(self.security.get_client_ip(self.request("10.0.0.3")), "10.0.0.3")
            self.assertEqual(dns.call_count, 1)
            # The retry comes sooner than a normal refresh.
            self.assertLess(self.security._proxy_cache["expires"] - self.security._proxy_cache["resolved_at"],
                            self.security._PROXY_CACHE_SECONDS)
            self.security._proxy_cache["expires"] = 0.0
            with mock.patch("socket.getaddrinfo", return_value=good):
                self.assertEqual(self.security.get_client_ip(self.request("10.0.0.3")), "203.0.113.77")

    def test_one_failing_name_does_not_drop_the_others(self):
        def lookup(host, *args, **kwargs):
            if host == "nginx-b":
                raise OSError("gone")
            return [(2, 1, 6, "", ("10.0.0.3", 0))]

        with self.settings(CLIENT_IP_HEADER="HTTP_X_REAL_IP", TRUSTED_PROXY_IPS=["nginx-a", "nginx-b", "10.9.0.0/16"]), \
                mock.patch("socket.getaddrinfo", side_effect=lookup), self.assertLogs("security", "WARNING"):
            self.assertEqual(self.security.get_client_ip(self.request("10.0.0.3")), "203.0.113.77")
            self.assertEqual(self.security.get_client_ip(self.request("10.9.1.1")), "203.0.113.77")
            self.assertEqual(self.security.get_client_ip(self.request("10.0.0.4")), "10.0.0.4")
