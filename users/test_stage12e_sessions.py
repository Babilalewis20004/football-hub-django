"""Stage 12-E, E1: sign-outs that hold, one session per privileged account,
and activity that means somebody is there (FTM-12, FTM-13, FTM-15, FTM-16)."""
import time
from datetime import timedelta
from unittest import mock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.sessions.backends.db import SessionStore as StockStore
from django.contrib.sessions.exceptions import SessionInterrupted
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_static.models import StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from . import grants, session_store
from .models import AccountSecurityEvent, AccountSecurityGrant
from .session_policy import LAST_ACTIVITY_SESSION_KEY
from .session_store import SessionStore
from .test_w1b_concurrency import code_for, sharing_session
from .test_w1b_defects import run_in_threads
from .test_w1b_recovery_mfa import operator_code, session_client, session_keys
from .twofactor import end_sessions, generate_recovery_codes, user_has_2fa_enabled
from .views import verify_user_code as real_verify_user_code

User = get_user_model()
PASSWORD = "Synthetic-Pass-4821!"


def key_of(client):
    return client.cookies[settings.SESSION_COOKIE_NAME].value


def loaded(key, store_class=SessionStore):
    """The session as a request that has already read it holds it."""
    store = store_class(key)
    store["request"] = "in progress"
    return store


class RotationAndSignOutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("rotating", password=PASSWORD)
        self.key = key_of(session_client(self.user))

    def test_django_alone_would_undo_the_sign_out(self):
        """Why cycle_key() is overridden."""
        request = loaded(self.key, StockStore)
        StockStore(self.key).flush()
        request.cycle_key()
        self.assertEqual(session_keys(self.user), {request.session_key})

    def test_rotation_after_a_sign_out_is_refused(self):
        for rotate in (lambda s: s.cycle_key(), lambda s: async_to_sync(s.acycle_key)()):
            key = key_of(session_client(self.user))
            request = loaded(key)
            SessionStore(key).flush()
            with self.assertRaises(SessionInterrupted):
                rotate(request)
            self.assertEqual(request.session_key, key)
            self.assertNotIn(key, session_keys(self.user))
        self.assertEqual(session_keys(self.user), {self.key})

    def test_a_sign_out_holding_the_old_key_ends_the_new_session(self):
        for end in (lambda s: s.flush(), lambda s: async_to_sync(s.aflush)()):
            key = key_of(session_client(self.user))
            signing_out, verifying = loaded(key), loaded(key)
            verifying.cycle_key()
            self.assertIn(verifying.session_key, session_keys(self.user))
            end(signing_out)
            self.assertEqual(session_keys(self.user), {self.key})

    def test_it_reaches_through_several_rotations(self):
        signing_out, other = loaded(self.key), loaded(self.key)
        for _ in range(3):
            other.cycle_key()
        signing_out.flush()
        self.assertEqual(session_keys(self.user), set())

    def test_the_sign_out_button_works_with_a_key_renewed_a_moment_ago(self):
        old, new = Client(), Client()
        old.cookies[settings.SESSION_COOKIE_NAME] = self.key
        store = loaded(self.key)
        store.cycle_key()
        new.cookies[settings.SESSION_COOKIE_NAME] = store.session_key
        self.assertRedirects(old.post(reverse("logout")), reverse("home"))
        self.assertEqual(session_keys(self.user), set())
        self.assertFalse(new.get(reverse("home")).wsgi_request.user.is_authenticated)

    def test_an_old_key_reaches_nothing_later(self):
        store = loaded(self.key)
        store.cycle_key()
        later = timezone.now() + session_store.ROTATION_MEMORY + timedelta(seconds=1)
        with mock.patch("django.utils.timezone.now", return_value=later):
            session_store.end_session(self.key)
        self.assertTrue(Session.objects.filter(session_key=store.session_key).exists())

    def test_a_request_still_running_cannot_revive_the_old_key(self):
        running, verifying = loaded(self.key), loaded(self.key)
        verifying.cycle_key()
        with self.assertRaises(UpdateError):
            running.save()
        self.assertEqual(session_keys(self.user), {verifying.session_key})

    def test_the_mark_is_not_a_session_and_is_cleaned_up(self):
        store = loaded(self.key)
        store.cycle_key()
        mark = Session.objects.get(session_key__startswith="rot-")
        self.assertEqual(set(mark.get_decoded()), {session_store.ROTATED_TO_KEY})
        self.assertIsNone(SessionStore(mark.session_key).session_key)
        later = timezone.now() + session_store.ROTATION_MEMORY + timedelta(seconds=1)
        with mock.patch("django.utils.timezone.now", return_value=later):
            call_command("clearsessions")
        self.assertFalse(Session.objects.filter(session_key=mark.session_key).exists())

    def test_rotation_keeps_newer_activity(self):
        store = SessionStore(self.key)
        store[LAST_ACTIVITY_SESSION_KEY] = 100.0
        other = SessionStore(self.key)
        other[LAST_ACTIVITY_SESSION_KEY] = 200.0
        other.save()
        store.cycle_key()
        self.assertEqual(SessionStore(store.session_key)[LAST_ACTIVITY_SESSION_KEY], 200.0)

    def test_cookies_that_cannot_be_keys_are_ignored(self):
        for cookie in ('"\\000\\000\\000\\000\\000\\000\\000\\000"', "rot-" + "0" * 36, "x" * 400, "../../etc"):
            client = Client()
            client.cookies[settings.SESSION_COOKIE_NAME] = "placeholder"
            response = client.get(reverse("login"), HTTP_COOKIE=f"{settings.SESSION_COOKIE_NAME}={cookie}")
            self.assertEqual(response.status_code, 200, cookie)
            self.assertFalse(response.wsgi_request.user.is_authenticated)


class ParallelSignOutTests(TransactionTestCase):
    """Real threads and row locks, both orders of arrival."""

    def race(self, end):
        user = User.objects.create_user("racing", password=PASSWORD)
        for _ in range(8):
            key = key_of(session_client(user))
            request, ending = loaded(key), loaded(key)

            def rotate():
                try:
                    request.cycle_key()
                except SessionInterrupted:
                    return "refused"
                return "rotated"

            results, errors = run_in_threads(rotate, lambda: end(user, ending))
            self.assertEqual(errors, [])
            self.assertIn(results[0], ("refused", "rotated"))
            self.assertEqual(session_keys(user), set(), results)

    def test_signing_out(self):
        self.race(lambda user, session: session.flush())

    def test_ending_every_session_of_the_account(self):
        # Password reset, MFA reset by an administrator, recovery address.
        self.race(lambda user, session: end_sessions(user))

    def test_two_sign_ins_of_a_privileged_account_leave_one_session(self):
        editor = User.objects.create_user("editor-race", password=PASSWORD, role="editor")
        for _ in range(5):
            _, errors = run_in_threads(lambda: session_client(editor), lambda: session_client(editor))
            # The one that lost may find its session already ended.
            self.assertEqual([e for e in errors if not isinstance(e, UpdateError)], [])
            self.assertEqual(len(session_keys(editor)), 1)


class OneVerifiedSessionTests(TestCase):
    """Only a verified session of a privileged account ends another one
    (V-13): whoever knows just the password cannot sign its owner out."""

    @classmethod
    def setUpTestData(cls):
        call_command("setup_roles", verbosity=0)

    def setUp(self):
        self.editor = User.objects.create_user("one-session", password=PASSWORD, role="editor", is_staff=True)
        self.device = TOTPDevice.objects.create(user=self.editor, name="app", confirmed=True)
        self.owner = session_client(self.editor, self.device)
        self.page = reverse("editor_dashboard")

    def opens(self, client):
        return client.get(self.page).status_code == 200

    def test_the_password_alone_leaves_it_open(self):
        self.assertTrue(self.opens(self.owner))
        for address, extra in ((reverse("login"), {"role": "editor"}), (reverse("admin:login"), {"next": "/admin/"})):
            with self.subTest(address=address):
                other = Client()
                response = other.post(address, {"username": self.editor.username, "password": PASSWORD, **extra})
                self.assertEqual(response.status_code, 302)
                self.assertTrue(other.get(reverse("home")).wsgi_request.user.is_authenticated)
                self.assertFalse(self.opens(other))
                self.assertTrue(self.opens(self.owner))
        # Of the sessions still waiting for their second factor the newest is left.
        self.assertEqual(session_keys(self.editor), {key_of(self.owner), key_of(other)})

    def test_a_wrong_code_leaves_it_open(self):
        other = session_client(self.editor)
        response = other.post(reverse("two_factor_verify"), {"code": "000000"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.opens(self.owner))

    def test_the_second_factor_ends_it(self):
        other = session_client(self.editor)
        code = generate_recovery_codes(self.editor)[0]
        self.assertEqual(other.post(reverse("two_factor_verify"), {"code": code}).status_code, 302)
        self.assertTrue(self.opens(other))
        self.assertFalse(self.opens(self.owner))
        self.assertEqual(session_keys(self.editor), {key_of(other)})

    def test_readers_keep_their_devices(self):
        reader = User.objects.create_user("two-devices", password=PASSWORD)
        device = TOTPDevice.objects.create(user=reader, name="app", confirmed=True)
        first, second = session_client(reader, device), session_client(reader)
        code = generate_recovery_codes(reader)[0]
        self.assertEqual(second.post(reverse("two_factor_verify"), {"code": code}).status_code, 302)
        self.assertEqual(session_keys(reader), {key_of(first), key_of(second)})


class AllOrNothingFactorChangeTests(TestCase):
    """A session signed out while a factor change runs undoes the change."""

    def setUp(self):
        self.editor = User.objects.create_user("factor", password=PASSWORD, role="editor")

    def signed_out_during(self, target, real):
        def step(*args, **kwargs):
            result = real(*args, **kwargs)
            for key in session_keys(self.editor):
                session_store.end_session(key)
            return result
        return mock.patch(target, step)

    def test_enrollment(self):
        client = session_client(self.editor)
        client.post(reverse("two_factor_setup"), {"enrollment_code": operator_code(self.editor)})
        device = TOTPDevice.objects.get(user=self.editor)
        with self.signed_out_during("users.views.generate_recovery_codes", generate_recovery_codes):
            response = client.post(reverse("two_factor_setup"), {"code": code_for(device)})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(user_has_2fa_enabled(self.editor))
        self.assertFalse(StaticToken.objects.filter(device__user=self.editor).exists())
        self.assertFalse(AccountSecurityGrant.objects.filter(user=self.editor, consumed_at__isnull=False).exists())

    def test_a_recovery_code_is_not_spent(self):
        TOTPDevice.objects.create(user=self.editor, name="app", confirmed=True)
        code = generate_recovery_codes(self.editor)[0]
        client = session_client(self.editor)
        with self.signed_out_during("users.views.verify_user_code", real_verify_user_code):
            response = client.post(reverse("two_factor_verify"), {"code": code})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(StaticToken.objects.filter(device__user=self.editor).count(), 10)
        response = session_client(self.editor).post(reverse("two_factor_verify"), {"code": code})
        self.assertEqual(response.status_code, 302)

    def test_new_recovery_codes_come_with_a_new_session_key(self):
        device = TOTPDevice.objects.create(user=self.editor, name="app", confirmed=True)
        generate_recovery_codes(self.editor)
        client = session_client(self.editor, device)
        before = key_of(client)
        response = client.post(reverse("two_factor_regenerate_codes"),
                               {"password": PASSWORD, "code": code_for(device)})
        self.assertContains(response, "Your Recovery Codes")
        self.assertNotEqual(key_of(client), before)


class PassiveRequestTests(TestCase):
    """A page refreshing itself does not keep its session alive."""

    @classmethod
    def setUpTestData(cls):
        call_command("setup_roles", verbosity=0)

    def setUp(self):
        self.editor = User.objects.create_user("dashboard", password=PASSWORD, role="editor")
        self.device = TOTPDevice.objects.create(user=self.editor, name="app", confirmed=True)
        self.client = session_client(self.editor, self.device)

    def stamp(self, seconds_ago):
        session = self.client.session
        session[LAST_ACTIVITY_SESSION_KEY] = time.time() - seconds_ago
        Session.objects.filter(session_key=session.session_key).update(
            session_data=session.encode(dict(session.items())))
        return self.client.session[LAST_ACTIVITY_SESSION_KEY]

    def refresh(self):
        return self.client.get(reverse("editor_dashboard_partial"), HTTP_HX_REQUEST="true",
                               HTTP_HX_CURRENT_URL="http://testserver" + reverse("editor_dashboard"))

    def test_dashboard_refreshes_are_not_activity(self):
        stamped = self.stamp(120)
        self.assertEqual(self.refresh().status_code, 200)
        self.assertEqual(self.client.session[LAST_ACTIVITY_SESSION_KEY], stamped)
        self.client.get(reverse("editor_dashboard"))
        self.assertGreater(self.client.session[LAST_ACTIVITY_SESSION_KEY], stamped)

    def test_what_a_browser_asks_for_by_itself_is_not_activity(self):
        stamped = self.stamp(120)
        self.client.post(reverse("csp_report"), "{}", content_type="application/csp-report")
        self.client.get(reverse("media", args=["avatars/none.png"]))
        self.client.get(reverse("favicon"))
        self.assertEqual(self.client.session[LAST_ACTIVITY_SESSION_KEY], stamped)

    def test_an_unattended_dashboard_signs_out_and_shows_the_sign_in_page(self):
        self.stamp(settings.SESSION_INACTIVITY_TIMEOUT + 5)
        response = self.refresh()
        self.assertEqual(response.status_code, 204)
        self.assertTrue(response["HX-Redirect"].startswith(reverse("login") + "?next="))
        self.assertIn("dashboard/editor", response["HX-Redirect"])
        self.assertEqual(session_keys(self.editor), set())
        self.assertContains(self.client.get(response["HX-Redirect"]), "expired due to inactivity")

    def test_the_return_address_cannot_lead_elsewhere(self):
        self.stamp(settings.SESSION_INACTIVITY_TIMEOUT + 5)
        response = self.client.get(reverse("editor_dashboard_partial"), HTTP_HX_REQUEST="true",
                                   HTTP_HX_CURRENT_URL="https://elsewhere.example/dashboard/")
        self.assertEqual(response["HX-Redirect"], reverse("login"))

    def test_the_first_request_starts_the_clock_even_if_passive(self):
        self.assertNotIn(LAST_ACTIVITY_SESSION_KEY, self.client.session)
        self.refresh()
        self.assertIn(LAST_ACTIVITY_SESSION_KEY, self.client.session)


class DeleteAccountStepUpTests(TestCase):
    def setUp(self):
        self.reader = User.objects.create_user("leaving", password=PASSWORD)
        self.url = reverse("delete_account")

    def test_with_an_authenticator_the_password_is_not_enough(self):
        device = TOTPDevice.objects.create(user=self.reader, name="app", confirmed=True)
        generate_recovery_codes(self.reader)
        client = session_client(self.reader, device)
        response = client.post(self.url, {"password": PASSWORD})
        self.assertContains(response, "Your account was not deleted")
        self.assertContains(response, 'id="delete-code"')
        self.assertTrue(User.objects.filter(pk=self.reader.pk).exists())
        self.assertTrue(AccountSecurityEvent.objects.filter(action="account_deleted", outcome="denied").exists())
        client.post(self.url, {"password": PASSWORD, "code": code_for(device)})
        self.assertFalse(User.objects.filter(pk=self.reader.pk).exists())

    def test_password_guesses_are_limited(self):
        client = session_client(self.reader)
        for _ in range(settings.MFA_STEP_UP_MAX_FAILURES):
            client.post(self.url, {"password": "wrong"})
        response = client.post(self.url, {"password": PASSWORD})
        self.assertContains(response, "Too many failed confirmations")
        self.assertTrue(User.objects.filter(pk=self.reader.pk).exists())


class RecoveryCodeFieldTests(TestCase):
    def test_every_code_field_has_room_for_a_recovery_code(self):
        """24 characters with the dashes; the profile page allowed 16."""
        device_owner = User.objects.create_user("fields", password=PASSWORD)
        device = TOTPDevice.objects.create(user=device_owner, name="app", confirmed=True)
        code = generate_recovery_codes(device_owner)[0]
        html = session_client(device_owner, device).get(reverse("profile")).content.decode()
        fields = [part.split(">", 1)[0] for part in html.split("<input")[1:] if 'name="code"' in part.split(">", 1)[0]]
        self.assertGreaterEqual(len(fields), 4)
        for field in fields:
            self.assertGreaterEqual(int(field.split('maxlength="', 1)[1].split('"', 1)[0]), len(code), field)
