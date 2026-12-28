"""RFR-1 IR-05: at least one active superuser remains, whatever the path and
however requests interleave. IR-07: registration limit."""
import threading

from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from . import superusers
from .models import AccountSecurityEvent

User = get_user_model()
PASSWORD = "Synthetic-Pass-1!"


def root(name):
    return User.objects.create_superuser(name, f"{name}@example.test", PASSWORD)


class LastSuperuserTests(TestCase):
    def setUp(self):
        self.only = root("only-root")

    def assert_refused(self, action):
        with self.assertRaises(DatabaseError), transaction.atomic():
            action()
        self.only.refresh_from_db()
        self.assertTrue(self.only.is_superuser and self.only.is_active)

    def test_every_direct_path_is_refused(self):
        rows = User.objects.filter(pk=self.only.pk)
        self.assert_refused(lambda: rows.update(is_superuser=False))
        self.assert_refused(lambda: rows.update(is_active=False))
        self.assert_refused(lambda: rows._raw_delete(rows.db))
        self.assert_refused(lambda: User.objects.get(pk=self.only.pk).delete())
        self.assert_refused(lambda: User.objects.update(is_superuser=False))  # all at once

    def test_allowed_while_another_active_one_exists(self):
        other = root("other-root")
        User.objects.filter(pk=self.only.pk).update(is_superuser=False)
        with self.assertRaises(DatabaseError), transaction.atomic():
            User.objects.filter(pk=other.pk).update(is_active=False)

    def test_an_inactive_superuser_does_not_count(self):
        User.objects.filter(pk=root("sleeper").pk).update(is_active=False)
        self.assert_refused(lambda: User.objects.filter(pk=self.only.pk).update(is_superuser=False))

    def test_self_deletion_is_refused_with_a_message(self):
        self.client.force_login(self.only)
        with transaction.atomic(), self.assertRaises(superusers.LastSuperuser):
            superusers.ensure_another_remains(self.only)

    def test_owner_break_glass_is_explicit(self):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL fh.allow_no_superuser = 'on'")
            User.objects.filter(pk=self.only.pk).update(is_superuser=False)
        self.assertFalse(User.objects.get(pk=self.only.pk).is_superuser)


class ConcurrentPrivilegeTests(TransactionTestCase):
    def race(self, *actions):
        barrier, results = threading.Barrier(len(actions)), []

        def attempt(action):
            try:
                with transaction.atomic():
                    barrier.wait(10)
                    action()
                results.append("done")
            except (DatabaseError, superusers.LastSuperuser) as exc:
                results.append(type(exc).__name__)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=attempt, args=(a,)) for a in actions]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertFalse(any(t.is_alive() for t in threads))
        return results

    def remaining(self):
        return User.objects.filter(is_superuser=True, is_active=True).count()

    def test_two_superusers_demoting_each_other(self):
        for attempt in range(5):
            a, b = root(f"race-a{attempt}"), root(f"race-b{attempt}")
            User.objects.filter(is_superuser=True).exclude(pk__in=[a.pk, b.pk]).delete()
            results = self.race(
                lambda: User.objects.filter(pk=a.pk).update(is_superuser=False),
                lambda: User.objects.filter(pk=b.pk).update(is_active=False),
            )
            self.assertEqual((results.count("done"), self.remaining()), (1, 1), results)

    def test_checked_paths_race_with_a_message(self):
        a, b = root("msg-a"), root("msg-b")

        def demote(user):
            superusers.ensure_another_remains(user)
            User.objects.filter(pk=user.pk).delete()

        results = self.race(lambda: demote(a), lambda: demote(b))
        self.assertEqual(sorted(results), ["LastSuperuser", "done"])
        self.assertEqual(self.remaining(), 1)


@override_settings(REGISTER_MAX_PER_SOURCE=2)
class RegistrationLimitTests(TestCase):
    def test_limit_is_per_source_and_database_counted(self):
        url = reverse("register")
        for _ in range(2):
            self.assertEqual(self.client.post(url, {}, REMOTE_ADDR="198.51.100.7").status_code, 200)
        self.assertEqual(self.client.post(url, {}, REMOTE_ADDR="198.51.100.7").status_code, 429)
        self.assertEqual(self.client.post(url, {}, REMOTE_ADDR="203.0.113.9").status_code, 200)


class DeletionAuditTests(TestCase):
    def test_deleted_account_leaves_pseudonymous_attribution(self):
        user = User.objects.create_user("gone", password=PASSWORD)
        uid = user.pk
        AccountSecurityEvent.objects.create(occurred_at=user.date_joined, action="login", outcome="success",
                                            actor=user, target=user)
        user.delete()
        event = AccountSecurityEvent.objects.filter(actor_uid=uid).first()
        self.assertEqual((event.actor_id, event.actor_uid, event.target_uid), (None, uid, uid))
