"""
W1-B concurrency: one-time authorisations and factor changes, raced.

Real threads, each with its own database connection, against the test
PostgreSQL database. A rendezvous (that never blocks longer than its
timeout) lines the requests up inside the critical section where the code
under test does not serialise them itself.
"""
import re
import secrets
import time
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.oath import totp as raw_totp
from django_otp.plugins.otp_static.models import StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from . import grants, mfa_secrets
from .models import AccountSecurityGrant, RecoveryAddress
from .test_w1b_defects import rendezvous, run_in_threads
from .twofactor import generate_recovery_codes

User = get_user_model()


def code_for(device, drift=0):
    return f"{raw_totp(device.bin_key, device.step, device.t0, device.digits, drift):0{device.digits}d}"


def sharing_session(client):
    """A second client on the same session (two tabs of one browser)."""
    twin = Client()
    twin.cookies[settings.SESSION_COOKIE_NAME] = client.cookies[settings.SESSION_COOKIE_NAME].value
    return twin


class ParallelEnrollmentTests(TransactionTestCase):
    def test_two_tabs_cannot_both_confirm_an_enrollment(self):
        editor = User.objects.create_user("w1b-race-editor", password=secrets.token_urlsafe(18), role="editor")
        _, token = grants.issue(editor, grants.ENROLL_MFA, AccountSecurityGrant.CHANNEL_OPERATOR,
                                minutes=grants.enrollment_minutes(), operator="operator:test", reason="race")
        first = Client()
        first.force_login(editor)
        first.post(reverse("two_factor_setup"), {"enrollment_code": token})
        second = sharing_session(first)
        device = TOTPDevice.objects.get(user=editor, confirmed=False)

        meet = rendezvous(2)
        real = TOTPDevice.verify_token

        def slow_verify(device, code):
            meet()
            return real(device, code)

        def activate(client, drift):
            response = client.post(reverse("two_factor_setup"), {"code": code_for(device, drift)})
            # Judged from the body: the test client's context capture is not thread-safe.
            return response.status_code == 200 and b"<title>Your Recovery Codes" in response.content

        with mock.patch.object(TOTPDevice, "verify_token", slow_verify):
            results, errors = run_in_threads(lambda: activate(first, 0), lambda: activate(second, 1))
        self.assertEqual(errors, [])
        self.assertEqual(results.count(True), 1, results)
        self.assertEqual(TOTPDevice.objects.filter(user=editor, confirmed=True).count(), 1)
        self.assertEqual(StaticToken.objects.filter(device__user=editor).count(), 10)
        self.assertEqual(AccountSecurityGrant.objects.filter(user=editor, consumed_at__isnull=False).count(), 1)

    def test_one_operator_code_redeemed_concurrently_binds_one_session(self):
        editor = User.objects.create_user("w1b-race-redeem", password=secrets.token_urlsafe(18), role="editor")
        _, token = grants.issue(editor, grants.ENROLL_MFA, AccountSecurityGrant.CHANNEL_OPERATOR,
                                minutes=grants.enrollment_minutes(), operator="operator:test", reason="race")
        clients = []
        for _ in range(2):
            client = Client()
            client.force_login(editor)  # editors keep one session: build the second directly
            clients.append(client)

        keys = [c.cookies[settings.SESSION_COOKIE_NAME].value for c in clients]
        results, errors = run_in_threads(
            *(lambda k=k: grants.redeem_enrollment(editor, token, k) is not None for k in keys)
        )
        self.assertEqual(errors, [])
        self.assertEqual(results.count(True), 1, results)


class ParallelFactorChangeTests(TransactionTestCase):
    def setUp(self):
        self.pw = secrets.token_urlsafe(18)
        self.reader = User.objects.create_user("w1b-race-reader", password=self.pw, role="reader")
        self.device = TOTPDevice.objects.create(user=self.reader, name="app", confirmed=True)
        self.codes = generate_recovery_codes(self.reader)

    def verified(self):
        client = Client()
        client.force_login(self.reader)
        session = client.session
        session[DEVICE_ID_SESSION_KEY] = self.device.persistent_id
        session.save()
        return client

    def test_concurrent_regenerations_leave_exactly_one_whole_batch(self):
        clients = [self.verified(), self.verified()]

        def regenerate(client, code):
            response = client.post(reverse("two_factor_regenerate_codes"), {"password": self.pw, "code": code})
            if response.status_code != 200:
                return None
            # Codes are shown in dashed groups of four since brief K; compare
            # them in the form they are stored in (normalized or digested).
            shown = re.findall(r"<li>\s*([a-z0-9-]+)\s*</li>", response.content.decode())
            return {mfa_secrets.stored_form(code) for code in shown}

        results, errors = run_in_threads(
            lambda: regenerate(clients[0], self.codes[0]), lambda: regenerate(clients[1], self.codes[1]),
        )
        self.assertEqual(errors, [])
        stored = set(StaticToken.objects.filter(device__user=self.reader).values_list("token", flat=True))
        self.assertEqual(len(stored), 10)
        self.assertIn(stored, [r for r in results if r])
        self.assertTrue(stored.isdisjoint(self.codes))

    def test_regeneration_while_a_recovery_code_is_being_checked_does_not_deadlock(self):
        """W1-B-R1 finding: verify_with_lock holds the recovery device row and
        then deletes the matched token; regeneration used to delete the
        tokens first and the device second - opposite lock order, a
        PostgreSQL deadlock (a 500 for one request). The check below holds
        the device lock across a barrier so the regeneration starts inside
        that window; both must now finish, one after the other."""
        from . import twofactor
        from django_otp.plugins.otp_static.models import StaticDevice

        meet = rendezvous(2)
        real_verify = StaticDevice.verify_token

        def held_verify(device, token):
            meet()          # the device row is locked by verify_with_lock
            time.sleep(0.5)  # the regeneration reaches its deletes meanwhile
            return real_verify(device, token)

        recovery = StaticDevice.objects.get(user=self.reader)

        def check():
            return twofactor.verify_with_lock(recovery, self.codes[0])[0]

        def regenerate():
            meet()
            return twofactor.generate_recovery_codes(self.reader)

        with mock.patch.object(StaticDevice, "verify_token", held_verify):
            results, errors = run_in_threads(check, regenerate)
        self.assertEqual(errors, [])
        self.assertTrue(results[0])  # the code was checked against the batch it belonged to
        stored = set(StaticToken.objects.filter(device__user=self.reader).values_list("token", flat=True))
        # generate_recovery_codes returns the displayed (dashed) form; the
        # stored form is normalized or digested (brief K).
        self.assertEqual(stored, {mfa_secrets.stored_form(code) for code in results[1]})


@override_settings(ACCOUNT_EMAIL_ORIGIN="https://hub.example.test")
class ParallelAddressConfirmationTests(TransactionTestCase):
    def test_one_verification_link_confirmed_twice_concurrently(self):
        pw = secrets.token_urlsafe(18)
        user = User.objects.create_user("w1b-race-address", "race@example.test", pw, role="reader")
        first = Client()
        first.force_login(user)
        first.post(reverse("recovery_address_change"), {"email": "race@example.test", "password": pw})
        link = re.search(r"https?://\S+/recovery-address/verify/\S+/", mail.outbox[-1].body).group(0)
        path = "/" + link.split("://", 1)[1].split("/", 1)[1]
        second = Client()
        second.force_login(user)
        for client in (first, second):
            client.get(path)

        meet = rendezvous(2)
        real = grants.consume_email_verification

        def slow_consume(*args, **kwargs):
            meet()
            return real(*args, **kwargs)

        def confirm(client):
            client.post(reverse("recovery_address_confirm"))
            return True

        with mock.patch("users.views.grants.consume_email_verification", slow_consume):
            _, errors = run_in_threads(lambda: confirm(first), lambda: confirm(second))
        self.assertEqual(errors, [])
        address = RecoveryAddress.objects.get(user=user)
        self.assertEqual(address.email, "race@example.test")
        self.assertLessEqual(address.verified_at, timezone.now())
        self.assertEqual(AccountSecurityGrant.objects.filter(user=user, consumed_at__isnull=False).count(), 1)
        from .models import AccountSecurityEvent
        self.assertEqual(
            AccountSecurityEvent.objects.filter(action="recovery_address_verified", outcome="success").count(), 1,
        )

    def test_concurrent_change_requests_leave_one_live_authorisation(self):
        """Two change requests raced (W1-B-R1: protection against concurrent
        changes): the user-row lock in grants.issue serialises them, so the
        later one supersedes the earlier and one live link remains."""
        pw = secrets.token_urlsafe(18)
        user = User.objects.create_user("w1b-race-request", "racer@example.test", pw, role="reader")
        device = TOTPDevice.objects.create(user=user, name="d", confirmed=True)
        # Two independent step-up proofs (two TOTP steps would be refused as
        # a replay when the later step is checked first).
        codes = generate_recovery_codes(user)
        clients = []
        for drift in (0, 1):
            client = Client()
            client.force_login(user)
            session = client.session
            session[DEVICE_ID_SESSION_KEY] = device.persistent_id
            session.save()
            clients.append((client, drift))

        meet = rendezvous(2)
        real = grants.issue

        def slow_issue(*args, **kwargs):
            meet()
            return real(*args, **kwargs)

        def request(client, drift, email):
            client.post(reverse("recovery_address_change"),
                        {"email": email, "password": pw, "code": codes[drift]})
            return True

        with mock.patch("users.views.grants.issue", slow_issue):
            _, errors = run_in_threads(lambda: request(*clients[0], "one@example.test"),
                                       lambda: request(*clients[1], "two@example.test"))
        self.assertEqual(errors, [])
        live = AccountSecurityGrant.objects.filter(user=user, purpose=AccountSecurityGrant.PURPOSE_VERIFY_EMAIL,
                                                   consumed_at__isnull=True, revoked_at__isnull=True)
        self.assertEqual(live.count(), 1)
        self.assertEqual(AccountSecurityGrant.objects.filter(user=user).count(), 2)
