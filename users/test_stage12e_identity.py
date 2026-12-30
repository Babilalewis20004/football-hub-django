"""Stage 12-E, E1: which account a typed name is about (FR-01, FTM-04,
FTM-13), and who may change what protects it (CR-01, CR-02).

Two accounts whose names differ only in letter case could clear each other's
failed sign-ins, because the counters were kept under a case-folded name
while the password check is case-sensitive.
"""
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from core.tests.app_role import AppRoleMixin
from core.tests.logs import captured_logs
from core.tests.test_stage12e_records import events

from . import mfa_secrets as ms
from . import throttle
from .forms import RegisterForm
from .models import AccountSecurityEvent, AccountSecurityGrant, LoginAttempt, MfaKey
from .test_consolidated_admin_authz import verified
from .test_consolidated_mfa_secrets import KeyringMixin, _code, _line
from .test_role_management import _admin_change_form_data
from .tests import _solved_captcha
from .test_w1b_defects import rendezvous, run_in_threads
from .test_w1b_recovery_mfa import session_client, session_keys
from .usernames import canonical_username, possible_username, printable_username

User = get_user_model()

PASSWORD = "Synthetic-Pass-4821!"
WRONG = "not-the-password"
ATTACKER = "198.51.100.7"
OWNER = "203.0.113.9"
LONGEST = "a" * 150


def account(username, **fields):
    return User.objects.create_user(username, password=PASSWORD, **fields)


def older_account(username, **fields):
    """An account as it could be written before users migration 0009: the
    name guard is off while it is created."""
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        cursor.execute("ALTER TABLE users_customuser DISABLE TRIGGER fh_username_case_guard")
        user = User(username=username, **fields)
        user.set_password(PASSWORD)
        user.save()
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        cursor.execute("ALTER TABLE users_customuser ENABLE TRIGGER fh_username_case_guard")
    return user


def public_login(username, password, ip=ATTACKER):
    return Client().post(
        reverse("login"), {"username": username, "password": password, "role": "reader", **_solved_captcha()},
        REMOTE_ADDR=ip)


def admin_login(username, password, ip=ATTACKER):
    return Client().post(
        reverse("admin:login"), {"username": username, "password": password, "next": "/admin/", **_solved_captcha()},
        REMOTE_ADDR=ip)


class CanonicalNameTests(TestCase):
    def test_forms_of_one_name(self):
        for typed in ("mallory", "  mallory\t", "\u3000mallory", "\uff4d\uff41\uff4c\uff4c\uff4f\uff52\uff59"):
            self.assertEqual(canonical_username(typed), "mallory", repr(typed))

    def test_letter_case_is_part_of_the_name(self):
        self.assertEqual(canonical_username("Mallory"), "Mallory")
        self.assertNotEqual(throttle.account_key("Mallory"), throttle.account_key("mallory"))

    def test_it_is_stable(self):
        for typed in ("\u00b4alice", "stra\u00dfe", "\u2075x", "\u0130stanbul", "x" * 151, "\ufb00" * 80):
            once = canonical_username(typed)
            self.assertEqual(canonical_username(once), once, repr(typed))

    def test_what_no_account_can_be_called(self):
        for name in ("", LONGEST + "a", "a\x00b"):
            self.assertFalse(possible_username(canonical_username(name)))
        self.assertTrue(possible_username(LONGEST))
        # Normalising made it longer than the column.
        self.assertFalse(possible_username(canonical_username("\ufb00" * 80)))

    def test_a_long_name_is_not_shortened_to_somebody_elses(self):
        self.assertNotEqual(throttle.account_key(LONGEST + "a"), throttle.account_key(LONGEST))

    def test_the_audit_form_fits_the_column(self):
        self.assertEqual(printable_username("a\x00b"), "a\ufffdb")
        self.assertEqual(len(printable_username("z" * 4000)), 150)


class SeparateCountersTests(TestCase):
    """FR-01 on both sign-in pages."""

    def exercise(self, login, **fields):
        victim, other = older_account("river", **fields), older_account("River", **fields)
        for _ in range(4):
            login("river", WRONG)
        # The attack: sign in to the twin account, and the failures are gone.
        self.assertEqual(login("River", PASSWORD).status_code, 302)
        self.assertContains(login("river", WRONG), "temporarily locked")
        self.assertContains(login("river", PASSWORD, ip=OWNER), "temporarily locked")
        # Nor does the victim's lock keep the other account out.
        self.assertEqual(login("River", PASSWORD, ip=OWNER).status_code, 302)
        return victim, other

    def test_public_login(self):
        self.exercise(public_login)

    def test_admin_login(self):
        self.exercise(admin_login, role="admin", is_staff=True)

    def test_guesses_at_another_spelling_do_not_lock_the_account(self):
        account("river")
        for _ in range(5):
            response = public_login("RIVER", WRONG)
        self.assertContains(response, "temporarily locked")
        self.assertEqual(public_login("river", PASSWORD, ip=OWNER).status_code, 302)

    def test_another_spelling_answers_like_an_unknown_account(self):
        account("river")
        answers = []
        for name in ("RIVER", "nobody-here"):
            answers.append([public_login(name, WRONG, ip=OWNER).context["error"] for _ in range(6)])
        self.assertEqual(answers[0], answers[1])

    def test_a_password_change_unlocks_only_that_account(self):
        victim, other = older_account("river"), older_account("River")
        for _ in range(5):
            throttle.begin_attempt("river", None)
        other.set_password("Another-Pass-77!")
        other.save()
        self.assertTrue(throttle.status("river").locked)
        victim.set_password("Another-Pass-78!")
        victim.save()
        self.assertFalse(throttle.status("river").locked)

    def test_a_name_stored_with_a_space_cannot_unlock_the_one_without(self):
        account("river")
        padded = User(username=" river")
        padded.set_password(PASSWORD)
        padded.save()
        for _ in range(5):
            throttle.begin_attempt("river", None)
        padded.set_password("Another-Pass-77!")
        padded.save()
        self.assertTrue(throttle.status("river").locked)


class ImpossibleNameTests(TestCase):
    """Names no account can have: too long, or with a NUL."""

    def test_they_are_refused_like_any_wrong_login_and_recorded(self):
        account("river")
        for login in (public_login, admin_login):
            for name in ("river\x00", "river" * 40, "\x00"):
                with self.subTest(login=login.__name__, name=name[:12]):
                    response = login(name, WRONG)
                    self.assertEqual(response.status_code, 200)
        self.assertEqual(LoginAttempt.objects.filter(successful=False).count(), 6)
        self.assertFalse(LoginAttempt.objects.filter(successful=True).exists())

    def test_admin_login_never_counts_an_unchecked_password_as_success(self):
        # The name field refuses the NUL, Django's clean() then returns
        # without checking anything, and the first 150 characters used to be
        # taken for the account: its failures were cleared.
        account(LONGEST, role="admin", is_staff=True)
        for _ in range(3):
            admin_login(LONGEST, WRONG)
        admin_login(LONGEST + "\x00", WRONG)
        self.assertFalse(LoginAttempt.objects.filter(reason="admin_success").exists())
        for _ in range(2):
            response = admin_login(LONGEST, WRONG)
        self.assertContains(response, "temporarily locked")

    def test_a_longer_name_does_not_lock_the_account_it_starts_with(self):
        account(LONGEST)
        for _ in range(5):
            response = public_login(LONGEST + "a", WRONG)
        self.assertContains(response, "temporarily locked")
        self.assertEqual(public_login(LONGEST, PASSWORD, ip=OWNER).status_code, 302)

    def test_every_refusal_costs_one_password_hash(self):
        account("river")
        real = PBKDF2PasswordHasher.encode
        for login in (public_login, admin_login):
            for name in ("river", "nobody-here", "river" * 40, "river\x00"):
                with self.subTest(login=login.__name__, name=name[:12]):
                    with mock.patch.object(PBKDF2PasswordHasher, "encode", autospec=True, side_effect=real) as encode:
                        login(name, WRONG)
                    self.assertEqual(encode.call_count, 1)

    def test_full_width_letters_reach_the_same_account_and_counter(self):
        wide = "\uff52\uff49\uff56\uff45\uff52"
        account("river")
        for _ in range(4):
            public_login("river", WRONG)
        self.assertContains(public_login(wide, WRONG), "temporarily locked")
        throttle.clear_account_throttle("river")
        self.assertEqual(public_login(wide, PASSWORD, ip=OWNER).status_code, 302)


def registration(username, email="someone@example.test"):
    return {"username": username, "email": email, "password1": PASSWORD, "password2": PASSWORD, **_solved_captcha()}


class NameGuardTests(TestCase):
    def test_registration_refuses_another_spelling(self):
        account("river")
        response = self.client.post(reverse("register"), registration("RiVeR"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("username", response.context["form"].errors)
        self.assertEqual(User.objects.count(), 1)

    def test_the_database_refuses_it_however_it_is_written(self):
        river, lake = account("river"), account("lake")
        for action in (
            lambda: account("River"),
            lambda: User.objects.bulk_create([User(username="RIVER")]),
            lambda: User.objects.filter(pk=lake.pk).update(username="rIver"),
        ):
            with self.assertRaises(IntegrityError), transaction.atomic():
                action()
        # The holder may change the spelling of their own name.
        User.objects.filter(pk=river.pk).update(username="River")

    def test_existing_twins_keep_working(self):
        lower, upper = older_account("river"), older_account("River")
        for user in (lower, upper):
            user.bio = "still here"
            user.save()
            self.assertEqual(public_login(user.username, PASSWORD, ip=OWNER).status_code, 302)
        User.objects.filter(pk=upper.pk).update(username="river-two")

    def test_renaming_in_the_admin_gives_a_form_error(self):
        root = User.objects.create_superuser("root", "root@example.test", PASSWORD, role="admin")
        account("river")
        lake = account("lake")
        client, _ = verified(root)
        url = reverse("admin:users_customuser_change", args=[lake.pk])
        form = client.get(url).context["adminform"].form
        response = client.post(url, _admin_change_form_data(form, username="River"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("username", response.context["adminform"].form.errors)
        lake.refresh_from_db()
        self.assertEqual(lake.username, "lake")

    def test_twins_can_still_be_edited_in_the_admin(self):
        root = User.objects.create_superuser("root", "root@example.test", PASSWORD, role="admin")
        older_account("river")
        upper = older_account("River")
        client, _ = verified(root)
        url = reverse("admin:users_customuser_change", args=[upper.pk])
        form = client.get(url).context["adminform"].form
        response = client.post(url, _admin_change_form_data(form, email="new@example.test"))
        self.assertEqual(response.status_code, 302)


class RegistrationRaceTests(TransactionTestCase):
    def test_two_spellings_registered_at_once_make_one_account(self):
        meet = rendezvous(2)
        real = RegisterForm.save

        def save_together(form, *args, **kwargs):
            meet()  # both forms have already found the name free
            return real(form, *args, **kwargs)

        def register(name, ip):
            data = registration(name, f"{name}@example.test")
            return lambda: Client().post(reverse("register"), data, REMOTE_ADDR=ip)

        with mock.patch.object(RegisterForm, "save", save_together):
            results, errors = run_in_threads(register("Racer", "192.0.2.1"), register("racer", "192.0.2.2"))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(r.status_code for r in results), [200, 302])
        refused = next(r for r in results if r.status_code == 200)
        self.assertIn(b"already exists", refused.content)
        self.assertEqual(User.objects.filter(username__iexact="racer").count(), 1)


class OperatorCommandTests(TestCase):
    def run_command(self, *args):
        out = StringIO()
        call_command(*args, stdout=out)
        return out.getvalue()

    def test_conflict_report_reads_only_and_prints_ids(self):
        lower, upper = older_account("river"), older_account("River")
        straight, sharp = account("strasse"), account("stra\u00dfe")
        padded = User.objects.create(username=" lake")
        before = list(User.objects.order_by("pk").values_list("pk", "username"))
        out = self.run_command("username_conflicts")
        self.assertIn("differ only in letter case: 1", out)
        self.assertIn(f"accounts {lower.pk}, {upper.pk}", out)
        self.assertIn(f"accounts {straight.pk}, {sharp.pk}", out)
        self.assertIn(f"cannot be signed in to as stored: 1\n  accounts {padded.pk}", out)
        self.assertNotIn("river", out.lower())
        self.assertIn("'River'", self.run_command("username_conflicts", "--names"))
        self.assertEqual(before, list(User.objects.order_by("pk").values_list("pk", "username")))

    def test_unlock_takes_the_exact_name(self):
        account("river")
        for _ in range(5):
            throttle.begin_attempt("river", None)
        out = self.run_command("login_throttle", "unlock", "--username", "RIVER", "--reason", "test")
        self.assertIn("no account is spelled that way", out)
        self.assertTrue(throttle.status("river").locked)
        out = self.run_command("login_throttle", "unlock", "--username", " river ", "--reason", "test")
        self.assertIn("(1 row(s))", out)
        self.assertFalse(throttle.status("river").locked)
        self.assertIn("the account is not locked",
                      self.run_command("login_throttle", "unlock", "--username", "river", "--reason", "again"))

    def test_links_and_codes_are_not_issued_where_the_site_key_is_missing(self):
        account("river")
        reason = ("--reason", "holder verified by phone")
        for service in ("ops", "migrate", "worker"):
            for command in (
                ("account_recovery", "send-reset", "--user", "river", "--confirm", "river", *reason),
                ("account_recovery", "approve-address", "--user", "river", "--email", "r@example.test", *reason),
                ("account_recovery", "set-password", "--user", "river", "--confirm", "river", *reason),
                ("mfa_enrollment", "issue", "--user", "river", *reason),
                ("mfa_enrollment", "break-glass", "--user", "river", "--confirm", "river", *reason),
            ):
                with self.subTest(service=service, command=command[:2]), override_settings(SERVICE=service):
                    with self.assertRaisesRegex(CommandError, "Run it in the web container"):
                        self.run_command(*command)
        self.assertFalse(AccountSecurityGrant.objects.exists())
        with override_settings(SERVICE="web"):
            self.assertIn("One-time enrollment code",
                          self.run_command("mfa_enrollment", "issue", "--user", "river", *reason))

    def set_password(self, *typed, reason="holder verified in person", confirm="editor"):
        with mock.patch("getpass.getpass", side_effect=typed):
            return self.run_command("account_recovery", "set-password", "--user", "editor", "--confirm", confirm,
                                    "--reason", reason)

    @override_settings(ACCOUNT_EMAIL_ORIGIN="")
    def test_a_password_set_by_the_operator_is_recorded(self):
        editor = account("editor", role="editor", is_staff=True)
        TOTPDevice.objects.create(user=editor, name="app", confirmed=True)
        session_client(editor)
        for _ in range(5):
            throttle.begin_attempt("editor", None)
        new = "Another-Pass-77!"
        out = self.set_password(new, new)
        editor.refresh_from_db()
        self.assertTrue(editor.check_password(new))
        self.assertEqual(session_keys(editor), set())
        self.assertFalse(throttle.status("editor").locked)
        self.assertTrue(TOTPDevice.objects.filter(user=editor, confirmed=True).exists())
        event = AccountSecurityEvent.objects.get()
        self.assertEqual((event.action, event.outcome, event.target, event.reason),
                         ("password_set_operator", "success", editor, "holder verified in person"))
        self.assertTrue(event.actor_label.startswith("operator:"))
        self.assertEqual(event.detail["sessions_ended"], 1)
        self.assertNotIn(new, out + str(AccountSecurityEvent.objects.values()))

    def test_a_refused_password_changes_nothing(self):
        editor = account("editor", role="editor")
        good = "Another-Pass-77!"
        for typed, options, message in (
            ((good, good + "x"), {}, "do not match"),
            (("password1", "password1"), {}, "too common"),
            ((good, good), {"reason": "too short"}, "reason"),
            ((good, good), {"confirm": "somebody"}, "--confirm"),
        ):
            with self.subTest(message), self.assertRaisesRegex(CommandError, message):
                self.set_password(*typed, **options)
        editor.refresh_from_db()
        self.assertTrue(editor.check_password(PASSWORD))
        self.assertFalse(AccountSecurityEvent.objects.exists())


class KeyRegistryGuardTests(AppRoleMixin, KeyringMixin, TestCase):
    """CR-01: the running site cannot change which keys are in use."""

    def setUp(self):
        super().setUp()
        self.user = account("keys")

    def test_the_site_registers_the_first_key_and_seals_with_it(self):
        with self.acting_as_app():
            device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        self.assertTrue(device.key.startswith("enc2:k1:"))
        self.assertEqual(MfaKey.objects.get(kind="seed").state, MfaKey.ACTIVE)

    def test_the_site_cannot_change_key_states(self):
        ms.active_key(ms.SEED)
        self.write(self.seed_file, open(self.seed_file, encoding="ascii").read() + _line("k2"))
        for action in (
            lambda: MfaKey.objects.filter(kind="seed").update(state=MfaKey.READABLE),
            lambda: MfaKey.objects.filter(kind="seed").delete(),
            lambda: MfaKey.objects.create(kind="seed", key_id="k2", state=MfaKey.READABLE, fingerprint="0" * 16),
        ):
            self.assertIn("only the schema owner", self.refused_as_app(action))
        with self.assertRaisesRegex(CommandError, "schema owner"), self.acting_as_app():
            call_command("mfa_secrets", "activate", "--kind", "seed", "--id", "k2", "--all-processes-restarted",
                         stdout=StringIO())
        self.assertEqual(list(MfaKey.objects.filter(kind="seed").values_list("key_id", "state")),
                         [("k1", MfaKey.ACTIVE)])

    def test_the_owner_can_rotate_while_the_site_keeps_running(self):
        with self.acting_as_app():
            device = TOTPDevice.objects.create(user=self.user, name="app", confirmed=True)
        self.write(self.seed_file, open(self.seed_file, encoding="ascii").read() + _line("k2"))
        with captured_logs() as lines:
            call_command("mfa_secrets", "activate", "--kind", "seed", "--id", "k2", "--all-processes-restarted",
                         stdout=StringIO())
        (event,) = events(lines, "mfa.key_state")
        self.assertEqual((event["fields"]["kid"], event["fields"]["state"]), ("k2", "active"))
        self.assertTrue(event["fields"]["operator"])
        with self.acting_as_app():
            call_command("mfa_secrets", "rotate", "--apply", stdout=StringIO())
            device.refresh_from_db()
            self.assertTrue(device.verify_token(_code(device)))
        self.assertTrue(TOTPDevice.objects.get(pk=device.pk).key.startswith("enc2:k2:"))


class DamagedSeedTests(KeyringMixin, TestCase):
    """CR-02: startup opens every seed; one bad record does not stop the site."""

    def setUp(self):
        super().setUp()
        self.first = TOTPDevice.objects.create(user=account("first"), name="app", confirmed=True)
        self.second = TOTPDevice.objects.create(user=account("second"), name="app", confirmed=True)

    def preflight(self):
        out = StringIO()
        call_command("mfa_secrets", "preflight", stdout=out)
        return out.getvalue()

    def test_an_altered_seed_is_reported_and_fails_closed(self):
        self.assertNotIn("do not open", self.preflight())
        TOTPDevice.objects.filter(pk=self.second.pk).update(key=self.first.key)
        out = self.preflight()
        self.assertIn("1 of 2 seed(s) sealed under key 'k1' do not open", out)
        self.assertNotIn(self.first.key, out)
        self.second.refresh_from_db()
        self.assertFalse(self.second.verify_token(_code(self.first)))
        with self.assertRaises(CommandError) as refused:
            call_command("mfa_secrets", "status", stdout=StringIO())
        self.assertEqual(refused.exception.returncode, 2)

    def test_a_wrong_key_that_was_never_registered_stops_the_start(self):
        MfaKey.objects.all().delete()
        self.write(self.seed_file, _line("k1"))
        with self.assertRaises(CommandError) as refused:
            self.preflight()
        self.assertEqual(refused.exception.returncode, 2)
