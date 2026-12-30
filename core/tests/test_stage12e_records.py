"""Stage 12-E, E4: sign-in evidence the site cannot rewrite, retention that
previews first and needs the owner's role, who may see and delete records,
and logs without the text people wrote (OBS-07, ARCH-AUDIT, ACA-LOG)."""
import json
import logging
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import CommandError, call_command
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rq.logutils import ColorizingStreamHandler
from rq.serializers import JSONSerializer
from rq.timeouts import JobTimeoutException

from assistant.models import Conversation, Message, UsageEvent, UsageReservation
from chat.models import ChatMessage, ChatSession
from core import jobs
from core.models import OutboxEvent
from core.text import exception_outline, storable
from users.models import AccountSecurityEvent, LoginAttempt
from users.test_consolidated_admin_authz import verified
from users.tests import _solved_captcha

from .app_role import APP_ROLE, AppRoleMixin
from .logs import captured_logs

User = get_user_model()
PASSWORD = 'Synthetic-Pass-4821!'


def ago(days):
    return timezone.now() - timedelta(days=days)


def run(command, *args):
    out = StringIO()
    call_command(command, *args, stdout=out)
    return out.getvalue()


def events(lines, name):
    """The `name` security events in captured log lines."""
    found = [json.loads(line.split('security_event ', 1)[1]) for line in lines if 'security_event ' in line]
    return [event for event in found if event['event'] == name]


def execute(sql, params=None):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)


class SignInEvidenceTests(AppRoleMixin, TestCase):
    """ARCH-AUDIT a: the site records who tried to sign in and cannot take it
    back; an account keeps its id."""

    def setUp(self):
        super().setUp()
        execute(f'GRANT TRUNCATE ON users_loginattempt TO {APP_ROLE}')
        self.user = User.objects.create_user('keeper', 'keeper@example.test', PASSWORD)
        self.attempt = LoginAttempt.objects.create(username='keeper', ip_address='198.51.100.7', reason='bad_credentials')

    def test_the_site_cannot_change_or_remove_an_attempt(self):
        for sql in (
            "UPDATE users_loginattempt SET successful = true",
            "UPDATE users_loginattempt SET ip_address = NULL",
            "DELETE FROM users_loginattempt",
            "TRUNCATE users_loginattempt",
        ):
            with self.subTest(sql=sql):
                self.assertIn('owner-only', self.refused_as_app(lambda sql=sql: execute(sql)))
        self.attempt.refresh_from_db()
        self.assertEqual((self.attempt.successful, self.attempt.ip_address), (False, '198.51.100.7'))

    def test_the_site_cannot_give_an_account_another_id(self):
        # With a new id the old account looks deleted, and its links in the
        # audit records could be cleared (core migration 0003).
        message = self.refused_as_app(
            lambda: execute('UPDATE users_customuser SET id = id + 100000 WHERE id = %s', [self.user.pk]))
        self.assertIn('owner-only', message)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_the_site_cannot_write_the_list_of_applied_migrations(self):
        # Marked as applied, a later migration would be skipped by the next
        # upgrade; preflight reads the same list and would not notice.
        execute(f'GRANT TRUNCATE ON django_migrations TO {APP_ROLE}')
        before = MigrationRecorder(connection).applied_migrations()
        for sql in (
            "INSERT INTO django_migrations (app, name, applied) VALUES ('core', '9999_later_guard', now())",
            "UPDATE django_migrations SET name = '9999_later_guard' WHERE app = 'core'",
            "DELETE FROM django_migrations WHERE app = 'core'",
            "TRUNCATE django_migrations",
        ):
            with self.subTest(sql=sql):
                self.assertIn('owner-only', self.refused_as_app(lambda sql=sql: execute(sql)))
        with self.acting_as_app():  # preflight still can read it
            self.assertEqual(MigrationRecorder(connection).applied_migrations().keys(), before.keys())

    def test_signing_in_and_the_lock_need_nothing_more(self):
        client = Client()

        def sign_in(password):
            return client.post(reverse('login'), {
                'username': 'keeper', 'password': password, 'role': 'reader', **_solved_captcha()})

        with self.acting_as_app():
            self.assertEqual(sign_in(PASSWORD).status_code, 302)
            client.logout()
            for _ in range(5):
                self.assertEqual(sign_in('not-the-password').status_code, 200)
            sign_in(PASSWORD)
            self.assertNotIn('_auth_user_id', client.session)
        kept = LoginAttempt.objects.filter(username='keeper')
        self.assertEqual(kept.filter(successful=True).count(), 1)
        self.assertGreaterEqual(kept.filter(successful=False).count(), 6)

    def test_deleting_the_account_keeps_its_attempts(self):
        with self.acting_as_app():
            self.user.delete()
        self.assertTrue(LoginAttempt.objects.filter(pk=self.attempt.pk).exists())


class AuditRetentionTests(AppRoleMixin, TestCase):

    def setUp(self):
        super().setUp()
        for days in (500, 1):
            attempt = LoginAttempt.objects.create(username=f'since{days}')
            LoginAttempt.objects.filter(pk=attempt.pk).update(timestamp=ago(days))
            for state in (OutboxEvent.STATE_SETTLED, OutboxEvent.STATE_FAILED, OutboxEvent.STATE_UNCLEAR):
                row = OutboxEvent.objects.create(kind='test.kind', key=f'{state}-{days}', state=state)
                OutboxEvent.objects.filter(pk=row.pk).update(created_at=ago(days))

    def left(self):
        return (set(LoginAttempt.objects.values_list('username', flat=True)),
                set(OutboxEvent.objects.values_list('key', flat=True)))

    def test_a_preview_counts_and_deletes_nothing(self):
        before = self.left()
        self.assertIn('logins=1 reservations=0 outbox=1 apply=False', run('prune_audit_records'))
        self.assertEqual(self.left(), before)

    def test_only_what_is_past_its_age_and_finished_goes(self):
        with captured_logs() as lines:
            run('prune_audit_records', '--apply')
        self.assertEqual(self.left(), ({'since1'}, {
            'settled-1', 'failed-500', 'failed-1', 'unclear-500', 'unclear-1'}))
        (event,) = events(lines, 'audit.prune')
        self.assertEqual((event['outcome'], event['fields']['logins'], event['fields']['login_days']),
                         ('success', 1, 180))
        self.assertTrue(event['fields']['operator'])

    def test_the_site_role_is_refused_before_anything_goes(self):
        before = self.left()
        with self.assertRaisesMessage(CommandError, 'ops python manage.py prune_audit_records'), self.acting_as_app():
            run('prune_audit_records', '--apply')
        self.assertEqual(self.left(), before)

    def test_no_age_below_thirty_days(self):
        for option in ('--audit-days', '--usage-days', '--login-days', '--reservation-days'):
            with self.subTest(option=option), self.assertRaises(CommandError):
                run('prune_audit_records', option, '29', '--apply')


class ConversationRetentionTests(AppRoleMixin, TestCase):
    """OBS-07: chats and AI conversations can be given an age, and none is
    deleted until somebody does."""

    def setUp(self):
        super().setUp()
        self.reader = User.objects.create_user('talker', 'talker@example.test', PASSWORD)
        self.old_conversation = self.conversation(400)
        self.new_conversation = self.conversation(5)
        self.handed_over = self.conversation(400)
        self.old_chat = self.chat(400, conversation=self.handed_over)
        self.open_chat = self.chat(400, status='open')
        self.new_chat = self.chat(5)
        UsageEvent.objects.create(user=self.reader, kind=UsageEvent.KIND_TURN, input_tokens=7)

    def conversation(self, days):
        row = Conversation.objects.create(user=self.reader)
        Message.objects.create(conversation=row, role='user', content='Who won?')
        Conversation.objects.filter(pk=row.pk).update(updated_at=ago(days))
        return row

    def chat(self, days, status='closed', **fields):
        row = ChatSession.objects.create(visitor=self.reader, visitor_name='talker', status=status, **fields)
        ChatMessage.objects.create(session=row, sender=self.reader, sender_name='talker', body='Hello')
        ChatSession.objects.filter(pk=row.pk).update(updated_at=ago(days))
        return row

    def left(self):
        return (set(Conversation.objects.values_list('pk', flat=True)),
                set(ChatSession.objects.values_list('pk', flat=True)))

    def test_nothing_happens_until_an_age_is_chosen(self):
        before = self.left()
        self.assertIn('Nothing is deleted', run('prune_conversations', '--apply'))
        self.assertIn('Nothing is deleted', run('run_maintenance', '--task', 'conversations', '--apply'))
        self.assertEqual(self.left(), before)

    @override_settings(CHAT_RETENTION_DAYS=180, ASSISTANT_RETENTION_DAYS=180)
    def test_a_preview_counts_and_deletes_nothing(self):
        before = self.left()
        # The handed-over conversation still belongs to a chat at this point.
        self.assertIn('chats=1 conversations=1 apply=False', run('prune_conversations'))
        self.assertEqual(self.left(), before)

    @override_settings(CHAT_RETENTION_DAYS=180, ASSISTANT_RETENTION_DAYS=180)
    def test_closed_and_old_ones_go_with_their_messages(self):
        with captured_logs() as lines:
            self.assertIn('chats=1 conversations=2 apply=True', run('prune_conversations', '--apply'))
        self.assertEqual(self.left(), ({self.new_conversation.pk}, {self.open_chat.pk, self.new_chat.pk}))
        self.assertEqual((Message.objects.count(), ChatMessage.objects.count()), (1, 2))
        # What was used stays: it holds no text and is not linked to them.
        self.assertEqual(UsageEvent.objects.get().input_tokens, 7)
        (event,) = events(lines, 'conversation.prune')
        self.assertEqual((event['fields']['chats'], event['fields']['conversations'], event['fields']['chat_days']),
                         (1, 2, 180))
        self.assertTrue(event['fields']['operator'])

    def test_a_conversation_stays_as_long_as_its_chat(self):
        run('prune_conversations', '--assistant-days', '180', '--apply')
        self.assertEqual(self.left()[0], {self.new_conversation.pk, self.handed_over.pk})

    def test_a_run_is_bounded(self):
        more = [self.conversation(300 + n).pk for n in range(3)]
        self.assertIn('conversations=2', run('prune_conversations', '--assistant-days', '180', '--limit', '2', '--apply'))
        # The oldest went first.
        self.assertEqual(self.left()[0], {self.new_conversation.pk, self.handed_over.pk, more[0], more[1]})

    def test_the_site_role_is_refused(self):
        before = self.left()
        with self.assertRaisesMessage(CommandError, 'schema owner'), self.acting_as_app():
            run('prune_conversations', '--chat-days', '180', '--apply')
        self.assertEqual(self.left(), before)

    def test_ages_and_limits_that_make_no_sense(self):
        for args in (['--chat-days', '29'], ['--assistant-days', '-1'], ['--chat-days', '90', '--limit', '0']):
            with self.subTest(args=args), self.assertRaises(CommandError):
                run('prune_conversations', *args, '--apply')


class CorrectedSpendingTests(TestCase):
    def test_a_correction_names_who_made_it(self):
        call = UsageReservation.objects.create(kind=UsageEvent.KIND_TURN, model='test:model', reserved_tokens=10,
                                               reserved_usd=0, begun_at=ago(1), expires_at=ago(1))
        with captured_logs() as lines:
            run('assistant_reconcile', '--apply')
            run('assistant_reconcile', '--reservation', str(call.pk), '--input-tokens', '25', '--apply')
        expired, corrected = (event['fields'] for event in events(lines, 'assistant.reconcile'))
        self.assertEqual((expired['settled'], corrected['reservation']), (1, str(call.pk)))
        self.assertTrue(expired['operator'] and corrected['operator'])
        self.assertEqual(sum(event.input_tokens for event in UsageEvent.objects.all()), 25)


class RecordsInTheAdminTests(TestCase):

    def setUp(self):
        self.root = User.objects.create_superuser('records-root', 'root@example.test', PASSWORD, role='admin')
        self.staff = User.objects.create_user('records-staff', password=PASSWORD, is_staff=True)
        self.attempt = LoginAttempt.objects.create(username='somebody', ip_address='198.51.100.7')

    def test_the_sign_in_log_is_for_superusers_and_read_only(self):
        self.staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='users', content_type__model='loginattempt'))
        listing = reverse('admin:users_loginattempt_changelist')
        delete = reverse('admin:users_loginattempt_delete', args=[self.attempt.pk])
        self.assertEqual(verified(self.staff)[0].get(listing).status_code, 403)

        root = verified(self.root)[0]
        self.assertContains(root.get(listing), 'somebody')
        self.assertEqual(root.post(delete, {'post': 'yes'}).status_code, 403)
        root.post(listing, {'action': 'delete_selected', '_selected_action': [self.attempt.pk], 'post': 'yes'})
        self.assertTrue(LoginAttempt.objects.filter(pk=self.attempt.pk).exists())

    def test_deleting_a_private_record_is_reported_without_its_content(self):
        chats = [ChatSession.objects.create(visitor_name='Jo Private') for _ in range(3)]
        root = verified(self.root)[0]
        with captured_logs() as lines:
            root.post(reverse('admin:chat_chatsession_delete', args=[chats[0].pk]), {'post': 'yes'})
            root.post(reverse('admin:chat_chatsession_changelist'), {
                'action': 'delete_selected', '_selected_action': [c.pk for c in chats[1:]], 'post': 'yes'})
        self.assertFalse(ChatSession.objects.exists())
        one, two = events(lines, 'admin.record_delete')
        self.assertEqual((one['actor'], one['fields']['model'], one['fields']['records'], one['fields']['ids']),
                         ('records-root', 'chat.chatsession', 1, str(chats[0].pk)))
        self.assertEqual(two['fields']['records'], 2)
        self.assertNotIn('Jo Private', '\n'.join(lines))


class StorableTextTests(SimpleTestCase):
    def test_only_what_the_database_refuses_is_changed(self):
        for text, stored in (
            ('a\x00b', 'ab'),
            ('cut \ud83d', 'cut \ufffd'),
            ('\ud83d\ude00', '\U0001f600'),  # two halves that belong together
            ('\ude00\ud83d', '\ufffd\ufffd'),
            ('\ufeffGo\u0308tze ⚽ \U0001f600\n', '\ufeffGo\u0308tze ⚽ \U0001f600\n'),
            ('', ''),
        ):
            with self.subTest(text=ascii(text)):
                self.assertEqual(storable(text), stored)
                stored.encode()  # as PostgreSQL gets it


class FailureTextTests(SimpleTestCase):
    """The error text of a provider can quote the question it was asked."""

    SECRET = 'my flat is above the old bakery'

    def _error(self):
        try:
            try:
                raise ValueError(f'input_value={self.SECRET!r}')
            except ValueError as inner:
                error = RuntimeError(f'body: {self.SECRET}')
                error.status_code = 400
                raise error from inner
        except RuntimeError as exc:
            return exc

    def test_an_outline_names_types_status_and_place_only(self):
        outline = exception_outline(self._error())
        self.assertRegex(outline, r'^RuntimeError 400 at test_stage12e_records\.py:\d+; '
                                  r'from ValueError at test_stage12e_records\.py:\d+$')

    def test_a_group_names_what_it_holds(self):
        outline = exception_outline(ExceptionGroup(self.SECRET, [self._error(), KeyError(self.SECRET)]))
        self.assertEqual(outline, 'ExceptionGroup RuntimeError KeyError')

    def _perform(self, error):
        job = jobs.AllowlistedJob.create('assistant.tasks.index_post_job', args=(5,),
                                         connection=mock.MagicMock(), serializer=JSONSerializer)
        with mock.patch('assistant.tasks.index_post', side_effect=error):
            job.perform()

    def test_a_failed_job_keeps_the_text_out_of_the_queue_and_the_log(self):
        with self.assertRaises(jobs.JobFailed) as caught:
            self._perform(self._error())
        self.assertIn('RuntimeError 400', str(caught.exception))
        self.assertNotIn(self.SECRET, str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_a_timeout_stays_a_timeout(self):
        with self.assertRaises(JobTimeoutException):
            self._perform(JobTimeoutException('Task exceeded maximum timeout value (180 seconds)'))

    def test_the_workers_lines_pass_the_filters(self):
        # RQ adds handlers of its own to a logger that has none. (pytest adds
        # its capture handler to every logger; only named ones are ours.)
        configured = settings.LOGGING['loggers']['rq']['handlers']
        handlers = {handler.name: handler for handler in logging.getLogger('rq').handlers if handler.name}
        self.assertTrue(configured)
        self.assertEqual(set(handlers), set(configured))
        for handler in handlers.values():
            self.assertEqual({type(f).__name__ for f in handler.filters}, {'ControlCharacterFilter', 'RedactingFilter'})
        for name in ('rq.worker', 'rq.job'):
            self.assertEqual([h for h in logging.getLogger(name).handlers if isinstance(h, ColorizingStreamHandler)], [])
