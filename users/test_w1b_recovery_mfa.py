"""
W1-B acceptance tests: account recovery and MFA lifecycle (TM-23, TM-26).

These cover the W1-B controls end to end through the real views, forms,
commands and models, with synthetic accounts, Django's in-memory email
backend and the configured test database. The base-vs-remediation defect
demonstrations live in users/test_w1b_defects.py; WebSocket revocation is
in chat/test_w1b_socket_revocation.py.

No real account, address or mail server is touched; passwords and tokens are
generated per test so no credential literal is kept in the repository.
"""
import logging
import re
import secrets
import time
from datetime import datetime, timedelta
from io import StringIO
from smtplib import SMTPException
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.oath import totp as raw_totp
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from . import grants, recovery_limits
from .models import AccountSecurityEvent, AccountSecurityGrant, RecoveryAddress, RecoveryThrottle
from .tests import _solved_captcha
from .twofactor import generate_recovery_codes, user_has_2fa_enabled

User = get_user_model()

ORIGIN = "https://hub.example.test"
MAIL = override_settings(ACCOUNT_EMAIL_ORIGIN=ORIGIN, PASSWORD_RESET_MIN_RESPONSE_SECONDS=0)
LINK = re.compile(r"https?://[^\s\"'<>]+")


def password():
    return secrets.token_urlsafe(18)


def code_for(device, drift=0):
    """The device's code for the current time step (+drift steps; django-otp
    accepts one step ahead, which lets a test use a device twice)."""
    token = raw_totp(device.bin_key, device.step, device.t0, device.digits, drift)
    return f"{token:0{device.digits}d}"


def session_client(user, device=None):
    """A client signed in as `user` (password only, or also OTP-verified with
    `device`)."""
    client = Client()
    client.force_login(user)
    if device is not None:
        session = client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()
    return client


def path_of(link):
    return "/" + link.split("://", 1)[1].split("/", 1)[1]


def links_in(message):
    return LINK.findall(message.body)


def events(action, outcome=None):
    qs = AccountSecurityEvent.objects.filter(action=action)
    return qs.filter(outcome=outcome) if outcome else qs


def operator_code(user, minutes=None):
    _, token = grants.issue(
        user, grants.ENROLL_MFA, AccountSecurityGrant.CHANNEL_OPERATOR,
        minutes=minutes or grants.enrollment_minutes(), operator="operator:test", reason="synthetic test",
    )
    return token


def enrolled(user, name="authenticator"):
    device = TOTPDevice.objects.create(user=user, name=name, confirmed=True)
    generate_recovery_codes(user)
    return device


def session_keys(user):
    return {
        s.session_key for s in Session.objects.all()
        if str(s.get_decoded().get("_auth_user_id")) == str(user.pk)
    }


# =====================================================================================
# Workstream A - password reset
# =====================================================================================

def verified_address(user, email=None, usable=True):
    now = timezone.now()
    return RecoveryAddress.objects.create(
        user=user, email=email or user.email, verified_at=now,
        usable_after=now if usable else now + timedelta(hours=24),
    )


LEGACY_ON = override_settings(PASSWORD_RESET_LEGACY_EMAIL_FALLBACK=True)


@MAIL
class PasswordResetRequestTests(TestCase):
    def setUp(self):
        self.pw = password()
        self.reader = User.objects.create_user("w1b-reader", "reader@example.test", self.pw, role="reader")
        verified_address(self.reader)

    def request(self, email, ip="198.51.100.7", client=None):
        return (client or self.client).post(reverse("password_reset"), {"email": email}, REMOTE_ADDR=ip)

    def test_every_outcome_gets_the_same_response(self):
        User.objects.create_user("w1b-inactive", "inactive@example.test", password(), is_active=False)
        User.objects.create_user("w1b-editor", "editor@example.test", password(), role="editor")
        User.objects.create_user("w1b-dup1", "dup@example.test", password())
        User.objects.create_user("w1b-dup2", "DUP@example.test", password())
        User.objects.create_user("w1b-legacy", "legacy@example.test", password())
        responses = [
            self.request(email) for email in (
                "reader@example.test", "nobody@example.test", "inactive@example.test",
                "editor@example.test", "dup@example.test", "legacy@example.test",
            )
        ]
        for response in responses:
            self.assertRedirects(response, reverse("password_reset_done"), fetch_redirect_response=False)
        self.assertEqual([m.to for m in mail.outbox], [["reader@example.test"]])

    @LEGACY_ON
    def test_duplicate_registration_addresses_pick_no_account(self):
        User.objects.create_user("w1b-dup1", "dup@example.test", password())
        User.objects.create_user("w1b-dup2", "Dup@Example.test", password())
        self.request("dup@example.test")
        self.assertEqual(mail.outbox, [])

    def test_blank_address_is_a_form_error_and_sends_nothing(self):
        User.objects.create_user("w1b-blank", "", password())
        response = self.request("")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(mail.outbox, [])

    @LEGACY_ON  # even with the transition fallback switched on
    def test_privileged_account_never_resets_through_its_unverified_registration_email(self):
        for role, flags in (("editor", {}), ("reader", {"is_staff": True}), ("reader", {"is_superuser": True})):
            user = User.objects.create_user(f"w1b-{role}-{len(flags)}-{secrets.token_hex(2)}",
                                            f"{secrets.token_hex(4)}@example.test", password(), role=role, **flags)
            self.request(user.email)
        self.assertEqual(mail.outbox, [])

    def test_privileged_account_resets_through_its_verified_recovery_address(self):
        editor = User.objects.create_user("w1b-editor", "editor@example.test", password(), role="editor")
        RecoveryAddress.objects.create(user=editor, email="editor.recovery@example.test",
                                       verified_at=timezone.now(), usable_after=timezone.now())
        self.request("editor@example.test")
        self.assertEqual(mail.outbox, [])
        self.request("Editor.Recovery@example.test")
        self.assertEqual([m.to for m in mail.outbox], [["editor.recovery@example.test"]])

    @LEGACY_ON
    def test_a_settling_recovery_address_is_not_used_yet(self):
        RecoveryAddress.objects.filter(user=self.reader).update(
            email="new@example.test", usable_after=timezone.now() + timedelta(hours=24))
        self.request("new@example.test")
        self.request("reader@example.test")  # no registration-address fallback once an address exists
        self.assertEqual(mail.outbox, [])

    def test_unverified_registration_address_gets_no_reset_by_default(self):
        """W1-B-R1: the registration-address fallback is off by default."""
        User.objects.create_user("w1b-legacy", "legacy@example.test", password())
        response = self.request("legacy@example.test")
        self.assertRedirects(response, reverse("password_reset_done"), fetch_redirect_response=False)
        self.assertEqual(mail.outbox, [])

    @LEGACY_ON
    def test_explicitly_enabled_fallback_serves_only_unique_ordinary_accounts(self):
        User.objects.create_user("w1b-legacy", "legacy@example.test", password())
        User.objects.create_user("w1b-legacy-editor", "legacy.editor@example.test", password(), role="editor")
        self.request("legacy@example.test")
        self.request("legacy.editor@example.test")
        self.assertEqual([m.to for m in mail.outbox], [["legacy@example.test"]])

    @override_settings(ALLOWED_HOSTS=["testserver", "attacker.example.test"])
    def test_link_uses_the_configured_origin_not_the_request_host(self):
        self.request("reader@example.test", client=Client(HTTP_HOST="attacker.example.test"))
        (link,) = [l for l in links_in(mail.outbox[0]) if "/password-reset/confirm/" in l]
        self.assertTrue(link.startswith(ORIGIN + "/password-reset/confirm/"))
        self.assertNotIn("attacker", mail.outbox[0].body)

    @override_settings(ACCOUNT_EMAIL_ORIGIN="")
    def test_without_a_trusted_origin_nothing_is_sent_and_the_response_is_unchanged(self):
        response = self.request("reader@example.test")
        self.assertRedirects(response, reverse("password_reset_done"), fetch_redirect_response=False)
        self.assertEqual(mail.outbox, [])
        self.assertTrue(events("password_reset_requested", "failed").exists())

    def test_address_limit_three_per_window_and_no_login_lockout(self):
        for i in range(5):
            self.request("reader@example.test", ip=f"198.51.100.{10 + i}")
        self.assertEqual(len(mail.outbox), 3)
        # The recovery limit never locks the account's login.
        response = Client().post(reverse("login"), {
            "username": "w1b-reader", "password": self.pw, "role": "reader", **_solved_captcha(),
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", response.wsgi_request.session)

    def test_account_limit_counts_case_and_unicode_variants_together(self):
        for variant in ("reader@example.test", "READER@example.test", "Reader@Example.Test", " reader@example.test"):
            self.request(variant.strip())
        self.assertEqual(len(mail.outbox), 3)

    def test_source_limit_twenty_per_window(self):
        for i in range(20):
            self.request(f"unknown{i}@example.test", ip="203.0.113.9")
        self.request("reader@example.test", ip="203.0.113.9")
        self.assertEqual(mail.outbox, [])
        self.request("reader@example.test", ip="203.0.113.10")
        self.assertEqual(len(mail.outbox), 1)

    def test_the_window_ends(self):
        for _ in range(3):
            self.request("reader@example.test")
        later = timezone.now() + timedelta(minutes=16)
        with mock.patch("users.recovery_limits.now", return_value=later):
            self.request("reader@example.test")
        self.assertEqual(len(mail.outbox), 4)

    def test_mail_delivery_failure_changes_nothing_outward_and_logs_no_address(self):
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=SMTPException("boom")), \
                self.assertLogs("security", level="WARNING") as logs:
            response = self.request("reader@example.test")
        self.assertRedirects(response, reverse("password_reset_done"), fetch_redirect_response=False)
        self.assertTrue(events("password_reset_requested", "failed").exists())
        joined = "\n".join(logs.output)
        self.assertIn("SMTPException", joined)
        self.assertNotIn("reader@example.test", joined)

    @override_settings(PASSWORD_RESET_MIN_RESPONSE_SECONDS=0.3)
    def test_every_request_takes_at_least_the_floor(self):
        for email in ("reader@example.test", "nobody@example.test"):
            started = time.monotonic()
            self.request(email)
            self.assertGreaterEqual(time.monotonic() - started, 0.3)

    def test_request_page_is_not_cached_and_requires_csrf(self):
        response = self.client.get(reverse("password_reset"))
        self.assertIn("no-store", response["Cache-Control"])
        strict = Client(enforce_csrf_checks=True)
        self.assertEqual(self.request("reader@example.test", client=strict).status_code, 403)
        self.assertEqual(mail.outbox, [])

    def test_counters_are_pruned(self):
        self.request("reader@example.test")
        self.assertTrue(RecoveryThrottle.objects.exists())
        self.assertEqual(recovery_limits.prune(), 0)  # nothing older than the floor yet
        RecoveryThrottle.objects.update(updated_at=timezone.now() - timedelta(days=2))
        out = StringIO()
        call_command("account_recovery", "prune", stdout=out)
        self.assertFalse(RecoveryThrottle.objects.exists())


@MAIL
class PasswordResetConfirmTests(TestCase):
    def setUp(self):
        self.old = password()
        self.new = password()
        self.user = User.objects.create_user("w1b-reset", "reset@example.test", self.old, role="reader")
        verified_address(self.user)

    def reset_link(self):
        mail.outbox.clear()
        self.client.post(reverse("password_reset"), {"email": "reset@example.test"})
        (link,) = [l for l in links_in(mail.outbox[0]) if "/password-reset/confirm/" in l]
        return path_of(link)

    def open_link(self, client, path):
        response = client.get(path, follow=True)
        return response.redirect_chain[-1][0] if response.redirect_chain else path, response

    def test_get_does_not_reset_and_post_does_without_logging_in(self):
        set_url, response = self.open_link(self.client, self.reset_link())
        self.assertTrue(response.context["validlink"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.old))

        response = self.client.post(set_url, {"new_password1": self.new, "new_password2": self.new})
        self.assertRedirects(response, reverse("password_reset_complete"), fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.new))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(events("password_reset_completed", "success").exists())

    def test_link_is_single_use(self):
        path = self.reset_link()
        set_url, _ = self.open_link(self.client, path)
        self.client.post(set_url, {"new_password1": self.new, "new_password2": self.new})
        _, response = self.open_link(Client(), path)
        self.assertFalse(response.context["validlink"])

    def test_link_expires_after_thirty_minutes(self):
        path = self.reset_link()
        later = datetime.now() + timedelta(minutes=31)  # the generator's own (naive) clock
        with mock.patch("django.contrib.auth.tokens.PasswordResetTokenGenerator._now", return_value=later):
            _, response = self.open_link(Client(), path)
        self.assertFalse(response.context["validlink"])

    def test_a_recovery_address_change_invalidates_an_outstanding_link(self):
        path = self.reset_link()
        RecoveryAddress.objects.filter(user=self.user).update(
            email="moved@example.test", verified_at=timezone.now())
        _, response = self.open_link(Client(), path)
        self.assertFalse(response.context["validlink"])

    def test_pages_send_no_referrer_and_are_not_stored(self):
        path = self.reset_link()
        first = Client().get(path)
        self.assertEqual(first.status_code, 302)  # the token leaves the URL at once
        self.assertNotIn(path.rstrip("/").rsplit("/", 1)[-1], first["Location"])
        for response in (first, self.client.get(reverse("password_reset")),
                         self.client.get(reverse("password_reset_done")),
                         self.client.get(reverse("password_reset_complete"))):
            self.assertEqual(response["Referrer-Policy"], "strict-origin")
            self.assertIn("no-store", response["Cache-Control"])

    def test_a_password_change_invalidates_an_outstanding_link(self):
        path = self.reset_link()
        self.user.set_password(password())
        self.user.save()
        _, response = self.open_link(Client(), path)
        self.assertFalse(response.context["validlink"])

    def test_password_validators_still_apply(self):
        set_url, _ = self.open_link(self.client, self.reset_link())
        response = self.client.post(set_url, {"new_password1": "123", "new_password2": "123"})
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.old))

    def test_a_reset_ends_every_session_of_the_account(self):
        other = session_client(self.user)
        self.assertTrue(session_keys(self.user))
        set_url, _ = self.open_link(self.client, self.reset_link())
        self.client.post(set_url, {"new_password1": self.new, "new_password2": self.new})
        self.assertEqual(session_keys(self.user), set())
        self.assertNotEqual(other.get(reverse("profile")).status_code, 200)

    def test_a_reset_revokes_outstanding_grants(self):
        code = operator_code(self.user)
        set_url, _ = self.open_link(self.client, self.reset_link())
        self.client.post(set_url, {"new_password1": self.new, "new_password2": self.new})
        self.assertIsNone(grants.redeem_enrollment(self.user, code, "any-session"))

    def test_a_reset_never_bypasses_mfa(self):
        editor = User.objects.create_user("w1b-mfa-editor", "x@example.test", self.old, role="editor")
        enrolled(editor)
        RecoveryAddress.objects.create(user=editor, email="editor.r@example.test",
                                       verified_at=timezone.now(), usable_after=timezone.now())
        self.client.post(reverse("password_reset"), {"email": "editor.r@example.test"})
        (link,) = [l for l in links_in(mail.outbox[-1]) if "/password-reset/confirm/" in l]
        set_url, _ = self.open_link(self.client, path_of(link))
        self.client.post(set_url, {"new_password1": self.new, "new_password2": self.new})

        response = Client().post(reverse("login"), {
            "username": "w1b-mfa-editor", "password": self.new, "role": "editor", **_solved_captcha(),
        })
        self.assertRedirects(response, reverse("two_factor_verify"), fetch_redirect_response=False)
        self.assertTrue(user_has_2fa_enabled(editor))


# =====================================================================================
# Workstream B - recovery address ownership
# =====================================================================================

@MAIL
class RecoveryAddressTests(TestCase):
    """The transition path (registration address) and the general rules
    every route shares."""

    REGISTRATION = "owner@example.test"

    def setUp(self):
        self.pw = password()
        self.user = User.objects.create_user("w1b-owner", self.REGISTRATION, self.pw, role="reader")

    def change(self, client, email, code=None, pw=None):
        data = {"email": email, "password": pw or self.pw}
        if code is not None:
            data["code"] = code
        return client.post(reverse("recovery_address_change"), data)

    def link(self, to, kind="verify"):
        (message,) = [m for m in mail.outbox if m.to == [to] and f"/recovery-address/{kind}/" in m.body]
        (link,) = [l for l in links_in(message) if f"/recovery-address/{kind}/" in l]
        return path_of(link)

    def verify_link(self, to):
        return self.link(to, "verify")

    def confirm(self, client, path):
        client.get(path)
        return client.post(reverse("recovery_address_confirm"))

    def test_existing_registration_emails_are_not_treated_as_verified(self):
        self.assertFalse(RecoveryAddress.objects.exists())
        self.assertNotIn("_w1b_address_link", self.client.session)

    def test_change_needs_the_current_password(self):
        client = session_client(self.user)
        self.change(client, self.REGISTRATION, pw=password())
        self.assertEqual(mail.outbox, [])
        self.assertFalse(AccountSecurityGrant.objects.exists())
        self.assertTrue(events("recovery_address_change_requested", "denied").exists())

    def test_change_needs_a_code_when_enrolled(self):
        device = enrolled(self.user)
        client = session_client(self.user, device)
        self.change(client, "new@example.test")
        self.assertEqual(mail.outbox, [])
        self.change(client, "new@example.test", code=code_for(device))
        self.assertEqual(len(mail.outbox), 1)

    def test_password_only_session_cannot_nominate_a_new_address(self):
        """W1-B-R1: nominating any address other than the registration
        address needs a second factor, the current recovery address, or an
        operator - and waiting does not change that."""
        client = session_client(self.user)
        response = self.change(client, "attacker@example.test")
        self.assertRedirects(response, reverse("profile"), fetch_redirect_response=False)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(AccountSecurityGrant.objects.exists())
        self.assertTrue(events("recovery_address_change_requested", "denied")
                        .filter(detail__reason_code="needs_operator").exists())
        later = timezone.now() + timedelta(hours=25)
        with mock.patch("django.utils.timezone.now", return_value=later), \
                mock.patch("users.recovery_limits.now", return_value=later):
            self.client.post(reverse("password_reset"), {"email": "attacker@example.test"})
        self.assertEqual(mail.outbox, [])
        self.assertFalse(RecoveryAddress.objects.exists())

    def test_registration_address_transition_from_a_password_only_session(self):
        client = session_client(self.user)
        self.change(client, self.REGISTRATION)
        path = self.verify_link(self.REGISTRATION)
        self.assertTrue(all(link.startswith(ORIGIN) for link in links_in(mail.outbox[0])))
        self.confirm(client, path)
        address = RecoveryAddress.objects.get(user=self.user)
        self.assertEqual(address.email, self.REGISTRATION)
        self.assertEqual(AccountSecurityGrant.objects.get(consumed_at__isnull=False).channel, "registration")
        # Defence in depth: set without a second factor, it settles first.
        self.assertFalse(address.is_usable())
        self.assertTrue(address.is_usable(at=timezone.now() + timedelta(hours=24, minutes=1)))
        mail.outbox.clear()
        self.client.post(reverse("password_reset"), {"email": self.REGISTRATION})
        self.assertEqual(mail.outbox, [])

    def test_get_alone_records_nothing_and_needs_no_login(self):
        client = session_client(self.user)
        self.change(client, self.REGISTRATION)
        path = self.verify_link(self.REGISTRATION)
        token = path.rstrip("/").rsplit("/", 1)[-1]
        # A mail scanner or link preview, signed out: the token goes into its
        # own session, the redirect is a clean URL, nothing is recorded.
        scanner = Client().get(path)
        self.assertRedirects(scanner, reverse("recovery_address_confirm"), fetch_redirect_response=False)
        self.assertNotIn(token, scanner["Location"])
        self.assertEqual(scanner["Referrer-Policy"], "strict-origin")
        follow = Client().get(path, follow=True)
        self.assertNotIn(token, follow.redirect_chain[-1][0])  # login redirect: ?next= is the clean URL
        response = client.get(path)
        self.assertNotIn(token, response["Location"])
        page = client.get(reverse("recovery_address_confirm"))
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(page["Referrer-Policy"], "strict-origin")
        self.assertFalse(RecoveryAddress.objects.exists())

    def test_mfa_verified_session_may_nominate_a_new_address_usable_at_once(self):
        device = enrolled(self.user)
        client = session_client(self.user, device)
        self.change(client, "new@example.test", code=code_for(device))
        self.confirm(client, self.verify_link("new@example.test"))
        address = RecoveryAddress.objects.get(user=self.user)
        self.assertEqual(address.email, "new@example.test")
        self.assertTrue(address.is_usable())
        # The registration address is told about the first recovery address.
        self.assertTrue([m for m in mail.outbox if m.to == [self.REGISTRATION]])

    def test_link_is_bound_to_the_account(self):
        client = session_client(self.user)
        self.change(client, self.REGISTRATION)
        path = self.verify_link(self.REGISTRATION)
        intruder = User.objects.create_user("w1b-intruder", "i@example.test", password())
        response = self.confirm(session_client(intruder), path)
        self.assertRedirects(response, reverse("profile"), fetch_redirect_response=False)
        self.assertFalse(RecoveryAddress.objects.exists())
        self.assertTrue(events("recovery_address_verified", "denied").exists())

    def test_link_is_single_use(self):
        client = session_client(self.user)
        self.change(client, self.REGISTRATION)
        path = self.verify_link(self.REGISTRATION)
        self.confirm(client, path)
        RecoveryAddress.objects.all().delete()
        self.confirm(client, path)
        self.assertFalse(RecoveryAddress.objects.exists())

    def test_link_expires(self):
        client = session_client(self.user)
        self.change(client, self.REGISTRATION)
        path = self.verify_link(self.REGISTRATION)
        with mock.patch("users.grants.now", return_value=timezone.now() + timedelta(minutes=31)):
            self.confirm(client, path)
        self.assertFalse(RecoveryAddress.objects.exists())

    def test_a_new_request_makes_the_earlier_link_obsolete(self):
        device = enrolled(self.user)
        client = session_client(self.user, device)
        self.change(client, "first@example.test", code=code_for(device))
        first = self.verify_link("first@example.test")
        self.change(client, "second@example.test", code=code_for(device, drift=1))
        self.confirm(client, first)
        self.assertFalse(RecoveryAddress.objects.exists())
        self.confirm(client, self.verify_link("second@example.test"))
        self.assertEqual(RecoveryAddress.objects.get(user=self.user).email, "second@example.test")

    def test_a_password_change_invalidates_a_pending_verification(self):
        client = session_client(self.user)
        self.change(client, self.REGISTRATION)
        path = self.verify_link(self.REGISTRATION)
        self.user.set_password(password())
        self.user.save()
        client.force_login(self.user)
        self.confirm(client, path)
        self.assertFalse(RecoveryAddress.objects.exists())

    def test_an_address_verified_by_another_account_cannot_be_taken(self):
        other = User.objects.create_user("w1b-other", "o@example.test", password())
        verified_address(other, "shared@example.test")
        device = enrolled(self.user)
        client = session_client(self.user, device)
        self.change(client, "Shared@Example.test", code=code_for(device))
        self.confirm(client, self.verify_link("Shared@Example.test"))
        self.assertFalse(RecoveryAddress.objects.filter(user=self.user).exists())
        self.assertEqual(RecoveryAddress.objects.get(user=other).email, "shared@example.test")

    def test_confirmation_ends_the_accounts_other_sessions(self):
        other = session_client(self.user)
        client = session_client(self.user)
        self.change(client, self.REGISTRATION)
        self.confirm(client, self.verify_link(self.REGISTRATION))
        self.assertEqual(len(session_keys(self.user)), 1)
        self.assertNotEqual(other.get(reverse("profile")).status_code, 200)
        self.assertEqual(client.get(reverse("profile")).status_code, 200)

    def test_requests_are_limited(self):
        client = session_client(self.user)
        for _ in range(5):
            self.change(client, self.REGISTRATION)
        self.assertEqual(len(mail.outbox), 3)


@MAIL
class RecoveryAddressApprovalTests(TestCase):
    """An account that already has a recovery address: the established
    channel must approve a change before the new address can confirm."""

    def setUp(self):
        self.pw = password()
        self.user = User.objects.create_user("w1b-approver", "reg@example.test", self.pw, role="reader")
        self.current = verified_address(self.user, "current@example.test")

    def request_change(self, client, email, **extra):
        return client.post(reverse("recovery_address_change"), {"email": email, "password": self.pw, **extra})

    def link(self, to, kind):
        found = [l for m in mail.outbox if m.to == [to] for l in links_in(m) if f"/recovery-address/{kind}/" in l]
        self.assertEqual(len(found), 1, (to, kind, [m.to for m in mail.outbox]))
        return path_of(found[0])

    def approve(self, client, path):
        client.get(path)
        return client.post(reverse("recovery_address_approve"))

    def confirm(self, client, path):
        client.get(path)
        return client.post(reverse("recovery_address_confirm"))

    def test_the_new_address_hears_nothing_until_the_current_one_approves(self):
        client = session_client(self.user)
        self.request_change(client, "next@example.test")
        self.assertEqual([m.to for m in mail.outbox], [["current@example.test"]])
        self.assertIn("next@example.test", mail.outbox[0].body)
        self.assertFalse(AccountSecurityGrant.objects.filter(purpose="verify_email").exists())

        self.approve(client, self.link("current@example.test", "approve"))
        self.confirm(client, self.link("next@example.test", "verify"))
        self.assertEqual(RecoveryAddress.objects.get(user=self.user).email, "next@example.test")
        self.assertTrue(events("recovery_address_change_approved", "success").exists())
        # The previous address is told once the change takes effect.
        notices = [m for m in mail.outbox if m.to == ["current@example.test"] and "changed" in m.body]
        self.assertEqual(len(notices), 1)

    def test_mfa_does_not_replace_the_approval_of_the_established_channel(self):
        device = enrolled(self.user)
        client = session_client(self.user, device)
        self.request_change(client, "next@example.test", code=code_for(device))
        self.assertEqual([m.to for m in mail.outbox], [["current@example.test"]])

    def test_password_only_session_cannot_acquire_recovery_by_waiting(self):
        """The attacker knows the password but not the current mailbox: the
        change never proceeds, however long they wait."""
        client = session_client(self.user)
        self.request_change(client, "attacker@example.test")
        later = timezone.now() + timedelta(hours=25)
        with mock.patch("django.utils.timezone.now", return_value=later):
            client.post(reverse("recovery_address_confirm"))
            client.post(reverse("recovery_address_approve"))
        self.assertEqual(RecoveryAddress.objects.get(user=self.user).email, "current@example.test")
        self.assertFalse([m for m in mail.outbox if m.to == ["attacker@example.test"]])

    def test_approval_page_get_changes_nothing_and_shows_the_proposed_address(self):
        client = session_client(self.user)
        self.request_change(client, "next@example.test")
        path = self.link("current@example.test", "approve")
        scanner = Client().get(path)
        self.assertRedirects(scanner, reverse("recovery_address_approve"), fetch_redirect_response=False)
        client.get(path)
        page = client.get(reverse("recovery_address_approve"))
        self.assertContains(page, "next@example.test")
        self.assertEqual(page["Referrer-Policy"], "strict-origin")
        self.assertFalse(AccountSecurityGrant.objects.filter(purpose="verify_email").exists())

    def test_approval_is_bound_to_the_account(self):
        client = session_client(self.user)
        self.request_change(client, "next@example.test")
        path = self.link("current@example.test", "approve")
        intruder = User.objects.create_user("w1b-intruder", "i@example.test", password())
        self.approve(session_client(intruder), path)
        self.assertFalse(AccountSecurityGrant.objects.filter(purpose="verify_email").exists())
        self.assertTrue(events("recovery_address_change_approved", "denied").exists())

    def test_a_new_request_makes_an_earlier_approval_obsolete(self):
        client = session_client(self.user)
        self.request_change(client, "first@example.test")
        first = self.link("current@example.test", "approve")
        mail.outbox.clear()
        self.request_change(client, "second@example.test")
        self.approve(client, first)
        self.assertFalse(AccountSecurityGrant.objects.filter(purpose="verify_email").exists())

    def test_completed_change_revokes_every_outstanding_authorisation(self):
        client = session_client(self.user)
        reset = Client()
        reset.post(reverse("password_reset"), {"email": "current@example.test"})
        (reset_link,) = [l for l in links_in(mail.outbox[-1]) if "/password-reset/confirm/" in l]
        self.request_change(client, "next@example.test")
        self.approve(client, self.link("current@example.test", "approve"))
        self.confirm(client, self.link("next@example.test", "verify"))
        self.assertFalse(AccountSecurityGrant.objects.filter(consumed_at__isnull=True, revoked_at__isnull=True)
                         .exists())
        response = Client().get(path_of(reset_link), follow=True)
        self.assertFalse(response.context["validlink"])

    def test_operator_approval_path(self):
        out = StringIO()
        call_command("account_recovery", "approve-address", "--user", "w1b-approver",
                     "--email", "lost.mailbox.replacement@example.test",
                     "--reason", "holder verified by video call", stdout=out)
        path = self.link("lost.mailbox.replacement@example.test", "verify")
        self.confirm(session_client(self.user), path)
        self.assertEqual(RecoveryAddress.objects.get(user=self.user).email, "lost.mailbox.replacement@example.test")
        event = events("recovery_address_change_requested", "success").get()
        self.assertTrue(event.actor_label.startswith("operator:"))
        self.assertEqual(event.detail["channel"], "operator")

    def test_an_address_longer_than_the_column_is_refused(self):
        """Django's rule for addresses passes 320 characters; 254 can be kept."""
        longest, longer = ("a" * (length - len("@example.test")) + "@example.test" for length in (254, 255))
        client = session_client(self.user)
        self.assertRedirects(self.request_change(client, longer), reverse("profile"), fetch_redirect_response=False)
        with self.assertRaisesMessage(CommandError, "Not a valid email address."):
            call_command("account_recovery", "approve-address", "--user", "w1b-approver", "--email", longer,
                         "--reason", "holder verified by video call")
        self.assertFalse(AccountSecurityGrant.objects.exists())
        self.assertEqual(mail.outbox, [])
        self.request_change(client, longest)
        self.assertEqual(AccountSecurityGrant.objects.get().target_email, longest)


@MAIL
class OperatorAssistedResetTests(TestCase):
    """Users who cannot sign in and have no verified address (the fallback
    is off): an operator verifies them and sends one reset link."""

    def test_ordinary_account_gets_one_reset_link_at_its_registration_address(self):
        user = User.objects.create_user("w1b-forgot", "forgot@example.test", password())
        call_command("account_recovery", "send-reset", "--user", "w1b-forgot", "--reason",
                     "holder verified by phone", "--confirm", "w1b-forgot", stdout=StringIO())
        (message,) = mail.outbox
        self.assertEqual(message.to, ["forgot@example.test"])
        (link,) = [l for l in links_in(message) if "/password-reset/confirm/" in l]
        response = Client().get(path_of(link), follow=True)
        self.assertTrue(response.context["validlink"])
        self.assertTrue(events("password_reset_operator", "success").filter(target=user).exists())

    def test_privileged_accounts_are_refused(self):
        for flags in ({"role": "editor"}, {"role": "reader", "is_staff": True}):
            User.objects.create_user(f"w1b-p-{len(flags)}", "p@example.test", password(), **flags)
            with self.assertRaises(CommandError):
                call_command("account_recovery", "send-reset", "--user", f"w1b-p-{len(flags)}", "--reason",
                             "holder verified by phone", "--confirm", f"w1b-p-{len(flags)}", stdout=StringIO())
        self.assertEqual(mail.outbox, [])
        self.assertEqual(events("password_reset_operator", "denied").count(), 2)

    def test_confirmation_and_reason_are_required(self):
        User.objects.create_user("w1b-forgot", "forgot@example.test", password())
        for args in (("--reason", "too short", "--confirm", "w1b-forgot"),
                     ("--reason", "holder verified by phone", "--confirm", "someone-else")):
            with self.assertRaises(CommandError):
                call_command("account_recovery", "send-reset", "--user", "w1b-forgot", *args, stdout=StringIO())
        self.assertEqual(mail.outbox, [])

    @override_settings(ACCOUNT_EMAIL_ORIGIN="")
    def test_refuses_without_a_configured_origin(self):
        User.objects.create_user("w1b-forgot", "forgot@example.test", password())
        with self.assertRaises(CommandError):
            call_command("account_recovery", "send-reset", "--user", "w1b-forgot", "--reason",
                         "holder verified by phone", "--confirm", "w1b-forgot", stdout=StringIO())


# =====================================================================================
# Workstream C - initial MFA enrollment
# =====================================================================================

@MAIL
class PrivilegedEnrollmentTests(TestCase):
    def setUp(self):
        self.pw = password()
        self.editor = User.objects.create_user("w1b-editor", "e@example.test", self.pw, role="editor")
        self.client = session_client(self.editor)
        self.setup_url = reverse("two_factor_setup")

    def redeem(self, token, client=None):
        return (client or self.client).post(self.setup_url, {"enrollment_code": token})

    def activate(self, client=None):
        client = client or self.client
        device = TOTPDevice.objects.get(user=self.editor, confirmed=False)
        return client.post(self.setup_url, {"code": code_for(device)})

    def test_authorise_page_shows_no_secret_and_creates_no_device(self):
        response = self.client.get(self.setup_url)
        self.assertTemplateUsed(response, "users/two_factor_authorise.html")
        self.assertNotContains(response, "data:image/png;base64,")
        self.assertFalse(TOTPDevice.objects.filter(user=self.editor).exists())
        self.assertIn("no-store", response["Cache-Control"])

    def test_no_email_only_fallback_for_privileged_accounts(self):
        RecoveryAddress.objects.create(user=self.editor, email="e.r@example.test",
                                       verified_at=timezone.now(), usable_after=timezone.now())
        self.client.post(self.setup_url, {"action": "email_link"})
        self.assertEqual(mail.outbox, [])
        self.assertFalse(AccountSecurityGrant.objects.exists())

    def test_operator_code_works_once(self):
        token = operator_code(self.editor)
        self.assertRedirects(self.redeem(token), self.setup_url, fetch_redirect_response=False)
        response = self.client.get(self.setup_url)
        self.assertContains(response, "data:image/png;base64,")
        self.assertIn("no-store", response["Cache-Control"])
        response = self.activate()
        self.assertTemplateUsed(response, "users/two_factor_recovery_codes.html")
        self.assertTrue(user_has_2fa_enabled(self.editor))
        self.assertTrue(events("mfa_enrolled", "success").exists())
        self.assertIsNone(grants.redeem_enrollment(self.editor, token, self.client.session.session_key))

    def test_wrong_expired_and_foreign_codes_are_refused_alike(self):
        other = User.objects.create_user("w1b-other-editor", "o@example.test", password(), role="editor")
        foreign = operator_code(other)
        expired = operator_code(self.editor)
        for token in ("not-a-code", foreign):
            response = self.redeem(token)
            self.assertTemplateUsed(response, "users/two_factor_authorise.html")
        with mock.patch("users.grants.now", return_value=timezone.now() + timedelta(minutes=16)):
            response = self.redeem(expired)
        self.assertTemplateUsed(response, "users/two_factor_authorise.html")
        self.assertFalse(TOTPDevice.objects.filter(user=self.editor).exists())

    def test_grant_lifetime_is_capped_at_fifteen_minutes(self):
        self.assertLessEqual(grants.enrollment_minutes(), 15)
        with override_settings(MFA_ENROLLMENT_GRANT_MINUTES=120):
            self.assertLessEqual(grants.enrollment_minutes(), 15)

    def test_issuing_a_new_code_revokes_the_old_one(self):
        first = operator_code(self.editor)
        operator_code(self.editor)
        response = self.redeem(first)
        self.assertTemplateUsed(response, "users/two_factor_authorise.html")

    def test_code_is_invalidated_by_security_state_changes(self):
        changes = (
            lambda u: (u.set_password(password()), u.save()),
            lambda u: (setattr(u, "email", "changed@example.test"), u.save()),
            lambda u: (setattr(u, "role", "author"), u.save()),
            lambda u: (setattr(u, "is_staff", True), u.save()),
            lambda u: RecoveryAddress.objects.create(user=u, email="r@example.test", verified_at=timezone.now(),
                                                     usable_after=timezone.now()),
        )
        for change in changes:
            with self.subTest(change=change):
                RecoveryAddress.objects.filter(user=self.editor).delete()
                token = operator_code(self.editor)
                editor = User.objects.get(pk=self.editor.pk)
                change(editor)
                client = session_client(editor)
                response = self.redeem(token, client)
                self.assertTemplateUsed(response, "users/two_factor_authorise.html")

    def test_redeemed_code_belongs_to_one_session(self):
        token = operator_code(self.editor)
        self.redeem(token)
        # The editor's other session (single-session roles evict the first on
        # login, so a second session is made directly).
        second = Client()
        second.force_login(self.editor)
        response = self.redeem(token, second)
        self.assertTemplateUsed(response, "users/two_factor_authorise.html")
        response = second.get(self.setup_url)
        self.assertNotContains(response, "data:image/png;base64,", status_code=200)

    def test_a_security_change_after_redemption_withdraws_the_secret(self):
        self.redeem(operator_code(self.editor))
        self.editor.role = "author"
        self.editor.save()
        response = self.client.get(self.setup_url)
        self.assertTemplateUsed(response, "users/two_factor_authorise.html")

    def test_failed_codes_are_limited(self):
        token = operator_code(self.editor)
        for _ in range(5):
            self.redeem("wrong-" + secrets.token_hex(4))
        response = self.redeem(token)
        self.assertContains(response, "Too many invalid codes")
        self.assertFalse(TOTPDevice.objects.filter(user=self.editor).exists())

    def test_wrong_authenticator_code_does_not_activate_or_consume(self):
        self.redeem(operator_code(self.editor))
        self.client.get(self.setup_url)
        response = self.client.post(self.setup_url, {"code": "000000"})
        self.assertContains(response, "Incorrect code")
        self.assertFalse(user_has_2fa_enabled(self.editor))
        # django-otp's own back-off (1 s after one failure) has passed; the
        # authorisation itself was not consumed by the failed attempt.
        TOTPDevice.objects.filter(user=self.editor, confirmed=False).update(
            throttling_failure_timestamp=timezone.now() - timedelta(seconds=5))
        self.assertTemplateUsed(self.activate(), "users/two_factor_recovery_codes.html")

    def test_abandoning_setup_does_not_lock_the_account(self):
        self.redeem(operator_code(self.editor))
        self.client.get(self.setup_url)
        self.client.post(reverse("logout"))
        client = session_client(self.editor)
        self.assertTemplateUsed(client.get(self.setup_url), "users/two_factor_authorise.html")
        self.redeem(operator_code(self.editor), client)
        self.assertTemplateUsed(self.activate(client), "users/two_factor_recovery_codes.html")

    def test_a_confirmed_factor_cannot_be_replaced_through_initial_enrollment(self):
        device = enrolled(self.editor)
        token = operator_code(self.editor)  # e.g. issued directly, bypassing the command's check
        client = session_client(self.editor, device)
        response = client.post(self.setup_url, {"enrollment_code": token})
        self.assertRedirects(response, reverse("profile"), fetch_redirect_response=False)
        self.assertEqual(list(TOTPDevice.objects.filter(user=self.editor)), [device])

    def test_pending_session_has_no_privileged_access(self):
        self.redeem(operator_code(self.editor))
        for path in ("/admin/", reverse("profile"), "/chat/support/"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302, path)
            self.assertTrue(response["Location"].startswith(self.setup_url), path)

    def test_activation_rotates_the_session_and_ends_other_sessions(self):
        self.redeem(operator_code(self.editor))
        before = self.client.session.session_key
        stale = Session.objects.create(
            session_key=secrets.token_hex(16),
            session_data=Session.objects.get(session_key=before).session_data,
            expire_date=timezone.now() + timedelta(hours=1),
        )
        self.activate()
        self.assertNotEqual(self.client.session.session_key, before)
        self.assertFalse(Session.objects.filter(session_key=stale.session_key).exists())


@MAIL
class StaffAndAdminLoginEnrollmentTests(TestCase):
    def setUp(self):
        self.pw = password()

    def test_staff_and_superusers_with_any_role_must_enroll(self):
        for flags in ({"is_staff": True}, {"is_superuser": True, "is_staff": True}):
            user = User.objects.create_user(f"w1b-{secrets.token_hex(3)}", "", self.pw, role="reader", **flags)
            response = session_client(user).get("/admin/")
            self.assertTrue(response["Location"].startswith(reverse("two_factor_setup")))

    def test_public_and_admin_logins_reach_the_same_gate(self):
        # An editor with staff status: a role both login forms accept (the
        # public form never accepts role "admin").
        admin = User.objects.create_user("w1b-admin", "", self.pw, role="editor", is_staff=True)
        logins = (
            lambda c: c.post(reverse("login"), {"username": "w1b-admin", "password": self.pw, "role": "editor",
                                                **_solved_captcha()}),
            lambda c: c.post(reverse("admin:login"), {"username": "w1b-admin", "password": self.pw,
                                                      "next": "/admin/", **_solved_captcha()}),
        )
        # One after the other: an admin's second login ends the first session.
        for login in logins:
            client = Client()
            login(client)
            self.assertIn("_auth_user_id", client.session)
            response = client.get(reverse("two_factor_setup"))
            self.assertTemplateUsed(response, "users/two_factor_authorise.html")
            self.assertNotContains(response, "data:image/png;base64,")
            self.assertEqual(client.get("/admin/").status_code, 302)
        self.assertFalse(TOTPDevice.objects.filter(user=admin).exists())

    def test_first_superuser_bootstrap(self):
        """createsuperuser, then an operator code from the host, then normal
        enrollment: the first administrator has no MFA exemption at any step."""
        call_command("createsuperuser", "--noinput", "--username", "w1b-root", "--email", "root@example.test",
                     stdout=StringIO(), stderr=StringIO())
        root = User.objects.get(username="w1b-root")
        root.set_password(self.pw)
        root.save()

        client = Client()
        client.post(reverse("admin:login"), {"username": "w1b-root", "password": self.pw, "next": "/admin/",
                                             **_solved_captcha()})
        self.assertTrue(client.get("/admin/")["Location"].startswith(reverse("two_factor_setup")))

        out = StringIO()
        call_command("mfa_enrollment", "report", stdout=out)
        self.assertIn("w1b-root", out.getvalue())

        out = StringIO()
        call_command("mfa_enrollment", "issue", "--user", "w1b-root", "--reason", "first administrator bootstrap",
                     stdout=out)
        token = out.getvalue().split("\n\n")[1].strip()
        self.assertTrue(events("mfa_enrollment_issued", "success").filter(target=root).exists())

        client.post(reverse("two_factor_setup"), {"enrollment_code": token})
        device = TOTPDevice.objects.get(user=root, confirmed=False)
        response = client.post(reverse("two_factor_setup"), {"code": code_for(device)})
        self.assertTemplateUsed(response, "users/two_factor_recovery_codes.html")
        self.assertEqual(client.get("/admin/").status_code, 200)

        with self.assertRaises(CommandError):
            call_command("mfa_enrollment", "issue", "--user", "w1b-root", "--reason", "should be refused now",
                         stdout=StringIO())
        out = StringIO()
        call_command("mfa_enrollment", "report", stdout=out)
        self.assertNotIn("w1b-root", out.getvalue())

    def test_issue_needs_a_reason(self):
        User.objects.create_user("w1b-e", "", self.pw, role="editor")
        with self.assertRaises(CommandError):
            call_command("mfa_enrollment", "issue", "--user", "w1b-e", "--reason", "short", stdout=StringIO())
        self.assertFalse(AccountSecurityGrant.objects.exists())


@MAIL
class OrdinaryEnrollmentTests(TestCase):
    def setUp(self):
        self.reader = User.objects.create_user("w1b-reader", "reader@example.test", password(), role="reader")
        self.client = session_client(self.reader)
        self.setup_url = reverse("two_factor_setup")

    def test_without_a_usable_address_there_is_no_email_link(self):
        self.client.post(self.setup_url, {"action": "email_link"})
        self.assertEqual(mail.outbox, [])
        RecoveryAddress.objects.create(user=self.reader, email="settling@example.test", verified_at=timezone.now(),
                                       usable_after=timezone.now() + timedelta(hours=10))
        self.client.post(self.setup_url, {"action": "email_link"})
        self.assertEqual(mail.outbox, [])

    def test_email_link_enrollment(self):
        RecoveryAddress.objects.create(user=self.reader, email="r.verified@example.test",
                                       verified_at=timezone.now(), usable_after=timezone.now())
        self.client.post(self.setup_url, {"action": "email_link"})
        self.assertEqual([m.to for m in mail.outbox], [["r.verified@example.test"]])
        (link,) = [l for l in links_in(mail.outbox[0]) if "/2fa/enroll/" in l]
        self.assertTrue(link.startswith(ORIGIN))

        # Following the link in another browser that is not signed in does nothing.
        self.assertEqual(Client().get(path_of(link)).status_code, 302)
        self.assertFalse(TOTPDevice.objects.filter(user=self.reader).exists())

        self.client.get(path_of(link))
        self.assertFalse(TOTPDevice.objects.filter(user=self.reader).exists())  # GET alone redeems nothing
        self.client.post(reverse("two_factor_enroll_confirm"))
        device = TOTPDevice.objects.get(user=self.reader, confirmed=False)
        response = self.client.post(self.setup_url, {"code": code_for(device)})
        self.assertTemplateUsed(response, "users/two_factor_recovery_codes.html")

        # Single use.
        self.client.get(path_of(link))
        self.client.post(reverse("two_factor_enroll_confirm"))
        self.assertEqual(TOTPDevice.objects.filter(user=self.reader).count(), 1)

    def test_email_links_are_limited(self):
        RecoveryAddress.objects.create(user=self.reader, email="r.verified@example.test",
                                       verified_at=timezone.now(), usable_after=timezone.now())
        for _ in range(5):
            self.client.post(self.setup_url, {"action": "email_link"})
        self.assertEqual(len(mail.outbox), 3)


# =====================================================================================
# Workstream D - factor lifecycle
# =====================================================================================

class FactorLifecycleTests(TestCase):
    def setUp(self):
        self.pw = password()
        self.reader = User.objects.create_user("w1b-reader", "r@example.test", self.pw, role="reader")
        self.device = enrolled(self.reader)
        self.client = session_client(self.reader, self.device)

    def codes(self):
        return set(StaticToken.objects.filter(device__user=self.reader).values_list("token", flat=True))

    def test_replacement_needs_the_existing_factor(self):
        self.client.post(reverse("two_factor_replace"), {"password": self.pw})
        self.client.post(reverse("two_factor_replace"), {"password": self.pw, "code": "000000"})
        self.assertFalse(AccountSecurityGrant.objects.exists())
        self.assertEqual(events("mfa_replace_started", "denied").count(), 2)

    def test_replacement_swaps_the_factor_and_ends_other_sessions(self):
        other = session_client(self.reader, self.device)
        old_codes = self.codes()
        response = self.client.post(reverse("two_factor_replace"), {"password": self.pw,
                                                                    "code": code_for(self.device)})
        self.assertRedirects(response, reverse("two_factor_setup"), fetch_redirect_response=False)
        page = self.client.get(reverse("two_factor_setup"))
        self.assertContains(page, "replacing your current authenticator")
        self.assertTrue(TOTPDevice.objects.filter(pk=self.device.pk, confirmed=True).exists())  # still works

        new = TOTPDevice.objects.get(user=self.reader, confirmed=False)
        response = self.client.post(reverse("two_factor_setup"), {"code": code_for(new)})
        self.assertTemplateUsed(response, "users/two_factor_recovery_codes.html")
        self.assertEqual(list(TOTPDevice.objects.filter(user=self.reader)), [new])
        self.assertTrue(old_codes.isdisjoint(self.codes()))
        self.assertTrue(events("mfa_replaced", "success").exists())
        self.assertNotEqual(other.get(reverse("profile")).status_code, 200)

    def test_replacement_by_recovery_code(self):
        # A code as shown to the user. This test used to send the value stored
        # in the database, which was accepted as a code (RFR-1, ND-1).
        recovery = generate_recovery_codes(self.reader)[0]
        stored = sorted(self.codes())[0]
        self.client.post(reverse("two_factor_replace"), {"password": self.pw, "code": stored})
        self.assertFalse(AccountSecurityGrant.objects.filter(replaces_factor=True).exists())
        StaticDevice.objects.filter(user=self.reader).update(throttling_failure_count=0)
        TOTPDevice.objects.filter(user=self.reader).update(throttling_failure_count=0)
        self.client.post(reverse("two_factor_replace"), {"password": self.pw, "code": recovery})
        self.assertTrue(AccountSecurityGrant.objects.filter(replaces_factor=True).exists())
        self.assertEqual(len(self.codes()), 9)

    def test_regeneration_invalidates_the_old_batch(self):
        old = self.codes()
        response = self.client.post(reverse("two_factor_regenerate_codes"),
                                    {"password": self.pw, "code": code_for(self.device)})
        self.assertIn("no-store", response["Cache-Control"])
        self.assertTrue(old.isdisjoint(self.codes()))
        client = Client()
        client.force_login(self.reader)
        response = client.post(reverse("two_factor_verify"), {"code": sorted(old)[0]})
        self.assertContains(response, "Invalid code")

    def test_a_totp_code_is_accepted_once(self):
        code = code_for(self.device)
        first, second = Client(), Client()
        first.force_login(self.reader)
        second.force_login(self.reader)
        self.assertEqual(first.post(reverse("two_factor_verify"), {"code": code}).status_code, 302)
        self.assertContains(second.post(reverse("two_factor_verify"), {"code": code}), "Invalid code")

    def test_recovery_codes_share_the_otp_failure_budget(self):
        client = Client()
        client.force_login(self.reader)
        with mock.patch("django_otp.models.ThrottlingMixin.verify_is_allowed", return_value=(True, None)):
            for i in range(10):
                client.post(reverse("two_factor_verify"), {"code": f"{i:08d}"})
            response = client.post(reverse("two_factor_verify"), {"code": sorted(self.codes())[0]})
        self.assertContains(response, "Too many incorrect codes")

    def test_step_up_failures_are_limited_without_locking_login(self):
        for _ in range(5):
            self.client.post(reverse("two_factor_regenerate_codes"), {"password": password(), "code": "000000"})
        old = self.codes()
        self.client.post(reverse("two_factor_regenerate_codes"), {"password": self.pw,
                                                                  "code": code_for(self.device)})
        self.assertEqual(old, self.codes())
        response = Client().post(reverse("login"), {"username": "w1b-reader", "password": self.pw,
                                                    "role": "reader", **_solved_captcha()})
        self.assertRedirects(response, reverse("two_factor_verify"), fetch_redirect_response=False)

    def test_disable_ends_other_sessions_and_is_audited(self):
        other = session_client(self.reader, self.device)
        self.client.post(reverse("two_factor_disable"), {"password": self.pw, "code": code_for(self.device)})
        self.assertFalse(user_has_2fa_enabled(self.reader))
        self.assertTrue(events("mfa_disabled", "success").exists())
        self.assertNotEqual(other.get(reverse("profile")).status_code, 200)

    def test_mandatory_accounts_cannot_disable_even_with_a_step_up(self):
        for flags in ({"role": "admin"}, {"role": "reader", "is_staff": True}):
            user = User.objects.create_user(f"w1b-{secrets.token_hex(3)}", "", self.pw, **flags)
            device = enrolled(user)
            session_client(user, device).post(reverse("two_factor_disable"),
                                              {"password": self.pw, "code": code_for(device)})
            self.assertTrue(user_has_2fa_enabled(user))

    def test_sensitive_pages_are_not_cached(self):
        self.assertIn("no-store", self.client.get(reverse("profile"))["Cache-Control"])
        client = Client()
        client.force_login(self.reader)
        self.assertIn("no-store", client.get(reverse("two_factor_verify"))["Cache-Control"])


# =====================================================================================
# Workstream E - administrative MFA reset
# =====================================================================================

class AdminMfaResetTests(TestCase):
    def setUp(self):
        self.pw = password()
        self.root = User.objects.create_superuser("w1b-root", "root@example.test", self.pw)
        self.root_device = enrolled(self.root, "root-app")
        self.target = User.objects.create_user("w1b-target", "t@example.test", password(), role="editor")
        self.target_device = enrolled(self.target)
        self.url = reverse("admin:users_customuser_reset_mfa", args=[self.target.pk])

    def reset(self, client, **data):
        payload = {"reason": "Lost phone; identity checked in person", "password": self.pw,
                   "code": code_for(self.root_device)}
        payload.update(data)
        return client.post(self.url, payload)

    def test_verified_superuser_reset_is_audited_and_ends_target_sessions(self):
        target_session = session_client(self.target, self.target_device)
        client = session_client(self.root, self.root_device)
        get = client.get(self.url)
        self.assertEqual(get.status_code, 200)
        self.assertIn("no-store", get["Cache-Control"])
        self.assertTrue(user_has_2fa_enabled(self.target))  # GET changes nothing

        response = self.reset(client)
        self.assertRedirects(response, reverse("admin:users_customuser_change", args=[self.target.pk]),
                             fetch_redirect_response=False)
        self.assertFalse(user_has_2fa_enabled(self.target))
        self.assertFalse(StaticToken.objects.filter(device__user=self.target).exists())
        self.assertEqual(session_keys(self.target), set())
        self.assertNotEqual(target_session.get(reverse("profile")).status_code, 200)

        event = events("admin_mfa_reset", "success").get()
        self.assertEqual((event.actor, event.target), (self.root, self.target))
        self.assertEqual(event.reason, "Lost phone; identity checked in person")
        self.assertIsNotNone(event.occurred_at)

    def test_after_a_reset_reenrollment_still_needs_independent_proof(self):
        self.reset(session_client(self.root, self.root_device))
        response = session_client(self.target).get(reverse("two_factor_setup"))
        self.assertTemplateUsed(response, "users/two_factor_authorise.html")
        self.assertNotContains(response, "data:image/png;base64,")

    def test_reason_and_step_up_are_required(self):
        client = session_client(self.root, self.root_device)
        self.reset(client, reason="short")
        self.reset(client, password=password())
        self.reset(client, code="")
        self.assertTrue(user_has_2fa_enabled(self.target))
        self.assertTrue(events("admin_mfa_reset", "denied").exists())

    def test_staff_with_every_user_permission_is_refused(self):
        from django.contrib.auth.models import Permission

        staff = User.objects.create_user("w1b-staff", "", self.pw, role="admin", is_staff=True)
        staff.user_permissions.set(Permission.objects.filter(content_type__app_label__in=["users", "otp_totp",
                                                                                           "otp_static"]))
        device = enrolled(staff, "staff-app")
        client = session_client(staff, device)
        self.assertEqual(client.post(self.url, {"reason": "x" * 20, "password": self.pw,
                                                "code": code_for(device)}).status_code, 403)
        self.assertTrue(user_has_2fa_enabled(self.target))
        self.assertTrue(events("admin_mfa_reset", "denied").filter(actor=staff).exists())

        # Nor through the device admins, which are read-only and superuser-only.
        for path in (f"/admin/otp_totp/totpdevice/{self.target_device.pk}/delete/",
                     "/admin/otp_totp/totpdevice/add/",
                     f"/admin/otp_totp/totpdevice/{self.target_device.pk}/change/"):
            self.assertIn(client.post(path, {"post": "yes"}).status_code, (302, 403, 404), path)
        self.assertTrue(TOTPDevice.objects.filter(pk=self.target_device.pk).exists())

    def test_superuser_device_admin_is_read_only(self):
        client = session_client(self.root, self.root_device)
        self.assertEqual(client.get(f"/admin/otp_totp/totpdevice/{self.target_device.pk}/change/").status_code, 200)
        client.post(f"/admin/otp_totp/totpdevice/{self.target_device.pk}/delete/", {"post": "yes"})
        client.post("/admin/otp_totp/totpdevice/add/", {"user": self.target.pk, "name": "x"})
        self.assertEqual(list(TOTPDevice.objects.filter(user=self.target)), [self.target_device])

    def test_unverified_superuser_cannot_reach_it(self):
        response = session_client(self.root).post(self.url, {"reason": "x" * 20, "password": self.pw})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(user_has_2fa_enabled(self.target))

    def test_self_reset_is_refused(self):
        client = session_client(self.root, self.root_device)
        url = reverse("admin:users_customuser_reset_mfa", args=[self.root.pk])
        self.assertEqual(client.post(url, {"reason": "x" * 20, "password": self.pw,
                                           "code": code_for(self.root_device)}).status_code, 403)
        self.assertTrue(user_has_2fa_enabled(self.root))

    def test_csrf_is_enforced(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.root)
        session = client.session
        session[DEVICE_ID_SESSION_KEY] = self.root_device.persistent_id
        session.save()
        self.assertEqual(self.reset(client).status_code, 403)
        self.assertTrue(user_has_2fa_enabled(self.target))

    def test_rollback_leaves_devices_sessions_and_audit_untouched(self):
        session_client(self.target, self.target_device)
        before = session_keys(self.target)
        client = Client(raise_request_exception=False)
        client.force_login(self.root)
        session = client.session
        session[DEVICE_ID_SESSION_KEY] = self.root_device.persistent_id
        session.save()
        with mock.patch("users.admin.end_sessions", side_effect=RuntimeError("simulated failure")):
            response = self.reset(client)
        self.assertEqual(response.status_code, 500)
        self.assertTrue(user_has_2fa_enabled(self.target))
        self.assertEqual(session_keys(self.target), before)
        self.assertFalse(events("admin_mfa_reset", "success").exists())

    def test_break_glass(self):
        target_session = session_client(self.target, self.target_device)
        with self.assertRaises(CommandError):
            call_command("mfa_enrollment", "break-glass", "--user", "w1b-target",
                         "--reason", "lost every factor", "--confirm", "someone-else", stdout=StringIO())
        self.assertTrue(user_has_2fa_enabled(self.target))

        out = StringIO()
        call_command("mfa_enrollment", "break-glass", "--user", "w1b-target",
                     "--reason", "lost every factor", "--confirm", "w1b-target", stdout=out)
        self.assertFalse(user_has_2fa_enabled(self.target))
        self.assertEqual(session_keys(self.target), set())
        self.assertNotEqual(target_session.get(reverse("profile")).status_code, 200)
        event = events("mfa_break_glass", "success").get()
        self.assertTrue(event.actor_label.startswith("operator:"))
        token = out.getvalue().split("\n\n")[1].strip()
        self.assertNotIn(token, event.reason + str(event.detail))

        client = session_client(self.target)
        client.post(reverse("two_factor_setup"), {"enrollment_code": token})
        self.assertTrue(TOTPDevice.objects.filter(user=self.target, confirmed=False).exists())


# =====================================================================================
# Workstream F - audit and log hygiene
# =====================================================================================

@MAIL
class NoSecretsInLogsOrAuditTests(TestCase):
    def test_tokens_codes_and_passwords_never_reach_logs_or_audit_rows(self):
        pw = password()
        user = User.objects.create_user("w1b-logs", "logs@example.test", pw, role="editor")
        secrets_seen = [pw]
        handler_records = []

        class Collect(logging.Handler):
            def emit(self, record):
                handler_records.append(record.getMessage())

        collector = Collect(level=logging.DEBUG)
        loggers = [logging.getLogger(name) for name in ("security", "users", "django", "")]
        for log in loggers:
            log.addHandler(collector)
        try:
            out = StringIO()
            call_command("mfa_enrollment", "issue", "--user", "w1b-logs", "--reason", "log hygiene test", stdout=out)
            token = out.getvalue().split("\n\n")[1].strip()
            secrets_seen.append(token)
            client = session_client(user)
            client.post(reverse("two_factor_setup"), {"enrollment_code": "wrong-" + token[:6]})
            client.post(reverse("two_factor_setup"), {"enrollment_code": token})
            device = TOTPDevice.objects.get(user=user, confirmed=False)
            secrets_seen.append(device.key)
            secrets_seen.append(code_for(device))
            response = client.post(reverse("two_factor_setup"), {"code": code_for(device)})
            secrets_seen.extend(response.context["recovery_codes"])

            RecoveryAddress.objects.create(user=user, email="logs.r@example.test", verified_at=timezone.now(),
                                           usable_after=timezone.now())
            Client().post(reverse("password_reset"), {"email": "logs.r@example.test"})
            (link,) = [l for l in links_in(mail.outbox[-1]) if "/password-reset/confirm/" in l]
            secrets_seen.append(link.rstrip("/").rsplit("/", 1)[-1])
        finally:
            for log in loggers:
                log.removeHandler(collector)

        audit_text = "\n".join(
            f"{e.action} {e.actor_label} {e.target_label} {e.reason} {e.detail}"
            for e in AccountSecurityEvent.objects.all()
        )
        logged = "\n".join(handler_records)
        self.assertTrue(handler_records)
        for value in secrets_seen:
            self.assertNotIn(value, logged)
            self.assertNotIn(value, audit_text)
        self.assertFalse(AccountSecurityGrant.objects.filter(token_hash=token).exists())

    def test_audit_detail_is_allow_listed_and_text_cleaned(self):
        from . import audit

        event = audit.record("t", audit.SUCCESS, reason="line one\nforged line", token="abc", channel="x")
        self.assertEqual(event.detail, {"channel": "x"})
        self.assertNotIn("\n", event.reason)
