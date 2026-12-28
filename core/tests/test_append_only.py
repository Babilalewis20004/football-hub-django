"""Consolidated brief E: the audit and spend ledgers are append-only for the
application role (core migration 0002), and retention runs as the owner.

The test database user is the table owner (a superuser in the harness), so
the denial tests switch to a throwaway NOLOGIN role that holds only the
privileges the deployed application role has. Role DDL is transactional in
PostgreSQL, so the role disappears with the test's transaction.
"""
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from assistant.models import UsageEvent
from users.models import AccountSecurityEvent

User = get_user_model()
APP_ROLE = 'fh_test_append_only_app'
TABLES = ('users_accountsecurityevent', 'assistant_usageevent')


def _can_create_roles():
    with connection.cursor() as cursor:
        cursor.execute('SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user')
        row = cursor.fetchone()
    return bool(row and row[0])


class AppendOnlyTriggerTests(TestCase):
    def setUp(self):
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL trigger')
        if not _can_create_roles():
            self.skipTest('test database user cannot create a role to act as the app role')
        self.actor = User.objects.create_user('ao-actor', 'aoa@test.com', 'Password123!')
        self.audit = AccountSecurityEvent.objects.create(
            occurred_at=timezone.now(), action='login', outcome='success', actor=self.actor, target=self.actor,
        )
        self.usage = UsageEvent.objects.create(
            user=self.actor, kind=UsageEvent.KIND_TURN, input_tokens=5, output_tokens=5, cost_usd=Decimal('0.1'),
        )
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE ROLE {APP_ROLE} NOLOGIN')
            cursor.execute(f'GRANT USAGE ON SCHEMA public TO {APP_ROLE}')
            cursor.execute(f'GRANT SELECT, DELETE ON users_customuser TO {APP_ROLE}')
            for table in TABLES:
                cursor.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON {table} TO {APP_ROLE}')
                cursor.execute('SELECT pg_get_serial_sequence(%s, %s)', [table, 'id'])
                sequence = cursor.fetchone()[0]
                if sequence:
                    cursor.execute(f'GRANT USAGE ON SEQUENCE {sequence} TO {APP_ROLE}')

    def as_app(self, sql, params=None):
        """Run one statement as the app role inside a savepoint; return the
        error (or None)."""
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                # Django's FKs are DEFERRABLE INITIALLY DEFERRED, so setUp's
                # inserts leave constraint checks pending in the test's
                # transaction, and PostgreSQL then rejects TRUNCATE with
                # "pending trigger events" before the guard runs. Checking them
                # now makes each statement reach the trigger under test.
                cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
                cursor.execute(f'SET LOCAL ROLE {APP_ROLE}')
                cursor.execute(sql, params or [])
                cursor.execute('RESET ROLE')
        except DatabaseError as exc:
            return exc
        return None

    def test_app_role_cannot_rewrite_or_delete_records(self):
        cases = [
            ('UPDATE users_accountsecurityevent SET outcome = %s WHERE id = %s', ['failure', self.audit.pk]),
            ('UPDATE users_accountsecurityevent SET reason = %s WHERE id = %s', ['edited', self.audit.pk]),
            ('UPDATE users_accountsecurityevent SET actor_id = %s WHERE id = %s', [self.actor.pk + 999, self.audit.pk]),
            ('DELETE FROM users_accountsecurityevent WHERE id = %s', [self.audit.pk]),
            ('TRUNCATE users_accountsecurityevent', None),
            ('UPDATE assistant_usageevent SET cost_usd = 0 WHERE id = %s', [self.usage.pk]),
            ('UPDATE assistant_usageevent SET created_at = created_at - interval %s WHERE id = %s',
             ['40 days', self.usage.pk]),
            ('DELETE FROM assistant_usageevent WHERE id = %s', [self.usage.pk]),
            ('TRUNCATE assistant_usageevent', None),
        ]
        for sql, params in cases:
            with self.subTest(sql=sql):
                error = self.as_app(sql, params)
                self.assertIsNotNone(error, sql)
                self.assertIn('append-only', str(error))

        self.audit.refresh_from_db()
        self.usage.refresh_from_db()
        self.assertEqual((self.audit.outcome, self.audit.reason), ('success', ''))
        self.assertEqual(self.usage.cost_usd, Decimal('0.1'))

    def test_app_role_cannot_clear_attribution_of_an_existing_account(self):
        # IR-06: allowed by migration 0002 until core 0003.
        for sql, pk in (
            ('UPDATE users_accountsecurityevent SET actor_id = NULL WHERE id = %s', self.audit.pk),
            ('UPDATE users_accountsecurityevent SET actor_id = NULL, target_id = NULL WHERE id = %s', self.audit.pk),
            ('UPDATE assistant_usageevent SET user_id = NULL WHERE id = %s', self.usage.pk),
            ('UPDATE assistant_usageevent SET user_uid = NULL WHERE id = %s', self.usage.pk),
            ('UPDATE users_accountsecurityevent SET actor_uid = 1, target_uid = 1 WHERE id = %s', self.audit.pk),
        ):
            with self.subTest(sql=sql):
                self.assertIn('append-only', str(self.as_app(sql, [pk])))
        self.audit.refresh_from_db()
        self.usage.refresh_from_db()
        self.assertEqual((self.audit.actor_id, self.audit.target_id, self.usage.user_id), (self.actor.pk,) * 3)

    def test_app_role_may_null_user_links_only_while_deleting_the_account(self):
        # What on_delete=SET_NULL and the deletion issue, in one transaction.
        uid = self.actor.pk
        self.actor.groups.clear()  # the role group; not a ledger link
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
            cursor.execute('SET CONSTRAINTS ALL DEFERRED')
            cursor.execute(f'SET LOCAL ROLE {APP_ROLE}')
            cursor.execute('UPDATE users_accountsecurityevent SET actor_id = NULL, target_id = NULL '
                           'WHERE actor_id = %s', [uid])
            cursor.execute('UPDATE assistant_usageevent SET user_id = NULL WHERE user_id = %s', [uid])
            cursor.execute('DELETE FROM users_customuser WHERE id = %s', [uid])
            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')  # what COMMIT would check
            cursor.execute('RESET ROLE')
        self.audit.refresh_from_db()
        self.usage.refresh_from_db()
        self.assertEqual((self.audit.actor_id, self.audit.target_id, self.usage.user_id), (None, None, None))
        # The pseudonymous account id stays.
        self.assertEqual((self.audit.actor_uid, self.audit.target_uid, self.usage.user_uid), (uid, uid, uid))

    def test_nulling_cannot_be_combined_with_another_change(self):
        self.assertIsNotNone(self.as_app(
            'UPDATE assistant_usageevent SET user_id = NULL, input_tokens = 0 WHERE id = %s', [self.usage.pk],
        ))
        self.usage.refresh_from_db()
        self.assertEqual(self.usage.input_tokens, 5)

    def test_app_role_cannot_forge_the_account_id_on_insert(self):
        self.assertIsNone(self.as_app(
            "INSERT INTO assistant_usageevent (kind, model, input_tokens, output_tokens, cost_usd, created_at, "
            "outcome, estimated, user_id, user_uid) VALUES ('turn', 'forged', 1, 1, 0, now(), '', false, %s, 424242)",
            [self.actor.pk],
        ))
        self.assertEqual(UsageEvent.objects.get(model='forged').user_uid, self.actor.pk)

    def test_app_role_can_still_append(self):
        self.assertIsNone(self.as_app(
            "INSERT INTO assistant_usageevent (kind, model, input_tokens, output_tokens, cost_usd, created_at, "
            "outcome, estimated) VALUES ('turn', '', 1, 1, 0, now(), '', false)",
        ))

    def test_owner_is_not_restricted(self):
        # The harness user owns the tables (as the migrator does in Docker).
        AccountSecurityEvent.objects.filter(pk=self.audit.pk).update(reason='owner maintenance')
        self.assertEqual(AccountSecurityEvent.objects.get(pk=self.audit.pk).reason, 'owner maintenance')


class RetentionCommandTests(TestCase):
    def setUp(self):
        old = timezone.now() - timedelta(days=800)
        AccountSecurityEvent.objects.create(occurred_at=old, action='login', outcome='success')
        AccountSecurityEvent.objects.create(occurred_at=timezone.now(), action='login', outcome='success')
        UsageEvent.objects.create(kind=UsageEvent.KIND_TURN, input_tokens=1, created_at=old)
        UsageEvent.objects.create(kind=UsageEvent.KIND_TURN, input_tokens=1)

    def test_report_only_by_default(self):
        out = StringIO()
        call_command('prune_audit_records', stdout=out)
        self.assertIn('audit=1 usage=1', out.getvalue())
        self.assertEqual(AccountSecurityEvent.objects.count(), 2)

    def test_apply_as_owner_deletes_only_expired_rows(self):
        call_command('prune_audit_records', '--apply', stdout=StringIO())
        self.assertEqual(AccountSecurityEvent.objects.count(), 1)
        self.assertEqual(UsageEvent.objects.count(), 1)

    def test_never_prunes_the_current_month_and_rejects_tiny_windows(self):
        with self.assertRaises(CommandError):
            call_command('prune_audit_records', '--usage-days', '1', stdout=StringIO())
        call_command('prune_audit_records', '--apply', '--usage-days', '30', stdout=StringIO())
        month_start = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        self.assertTrue(UsageEvent.objects.filter(created_at__gte=month_start).exists())
