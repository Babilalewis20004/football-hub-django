"""RFR-1 workstreams D and F: limits without their cache (IR-07), startup
preflight, production posture and maintenance (R-17)."""
import re
from io import StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.checks import run_checks
from django.core.management import CommandError, call_command
from django.db.migrations.recorder import MigrationRecorder
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from redis.exceptions import ConnectionError as RedisConnectionError

from core import degraded, ratelimit
from core.management.commands import run_maintenance


class LocalFallbackTests(SimpleTestCase):
    def setUp(self):
        degraded._last.clear()
        ratelimit._local.clear()
        down = mock.patch.object(ratelimit, 'cache')
        broken = down.start()
        self.addCleanup(down.stop)
        self.addCleanup(ratelimit._local.clear)
        for name in ('add', 'incr', 'delete'):
            getattr(broken, name).side_effect = RedisConnectionError('redis://user:pw@host is down')

    def hits(self, ident, n, window=60):
        return [ratelimit.exceeded('search', ident, limit=2, window=window) for _ in range(n)]

    def test_limit_still_holds_per_caller(self):
        self.assertEqual(self.hits('a', 4), [False, False, True, True])
        self.assertEqual(self.hits('b', 1), [False])

    def test_window_ends(self):
        self.hits('a', 3)
        for entry in ratelimit._local.values():
            entry[1] = 0
        self.assertEqual(self.hits('a', 1), [False])

    def test_table_is_bounded_and_refuses_when_full(self):
        with mock.patch.object(ratelimit, 'LOCAL_MAX_KEYS', 2):
            self.assertEqual(self.hits('a', 1) + self.hits('b', 1) + self.hits('c', 1), [False, False, True])
            self.assertEqual(len(ratelimit._local), 2)

    def test_reported_once_without_the_connection_url(self):
        with self.assertLogs('security', 'WARNING') as logs:
            self.hits('a', 5)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('limit.degraded', logs.output[0])
        self.assertNotIn('pw@host', logs.output[0])


@override_settings(SEARCH_RATE_LIMIT_PER_MINUTE=2)
class SearchLimitTests(TestCase):
    def test_search_is_limited_per_address(self):
        ratelimit.reset('search', '192.0.2.55', window=60)
        url = reverse('search') if self.has('search') else '/search/'
        codes = [self.client.get(url, {'q': 'cup'}, REMOTE_ADDR='192.0.2.55').status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])
        self.assertEqual(self.client.get(url, REMOTE_ADDR='192.0.2.55').status_code, 200)  # the empty page

    @staticmethod
    def has(name):
        from django.urls import NoReverseMatch
        try:
            return bool(reverse(name))
        except NoReverseMatch:
            return False


GOOD = dict(DEBUG=False, PRODUCTION=True, SECURE_SSL_REDIRECT=True, SESSION_COOKIE_SECURE=True,
            CSRF_COOKIE_SECURE=True, SECURE_HSTS_SECONDS=300, ACCOUNT_EMAIL_ORIGIN='https://hub.example.test',
            SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'), ALLOWED_HOSTS=['hub.example.test'],
            CONTENT_SECURITY_POLICY={'DIRECTIVES': {'default-src': ["'self'"]}})


class ProductionPostureTests(SimpleTestCase):
    def ids(self, **overrides):
        with override_settings(**{**GOOD, **overrides}):
            return {m.id for m in run_checks(include_deployment_checks=True) if m.id.startswith('core.')}

    def test_correct_configuration_passes(self):
        self.assertFalse(self.ids())

    def test_each_insecure_setting_is_an_error(self):
        for check_id, overrides in {
            'core.E020': {'DEBUG': True}, 'core.E021': {'SECURE_SSL_REDIRECT': False},
            'core.E022': {'SESSION_COOKIE_SECURE': False}, 'core.E023': {'CSRF_COOKIE_SECURE': False},
            'core.E024': {'SECURE_HSTS_SECONDS': 0}, 'core.E025': {'SECURE_PROXY_SSL_HEADER': None},
            'core.E026': {'ACCOUNT_EMAIL_ORIGIN': 'http://hub.example.test'},
            'core.E027': {'CONTENT_SECURITY_POLICY': None},
        }.items():
            with self.subTest(check_id):
                self.assertIn(check_id, self.ids(**overrides))
        self.assertIn('core.E026', self.ids(ACCOUNT_EMAIL_ORIGIN=''))

    def test_the_local_profile_warns(self):
        self.assertIn('core.W020', self.ids(PRODUCTION=False))


class PreflightTests(TestCase):
    def run_it(self):
        out, err = StringIO(), StringIO()
        try:
            call_command('preflight', stdout=out, stderr=err)
        except CommandError as exc:
            return exc.returncode, err.getvalue()
        return 0, out.getvalue()

    @override_settings(**GOOD)
    def test_passes_on_a_migrated_database(self):
        code, text = self.run_it()
        self.assertEqual(code, 0, text)
        self.assertIn('preflight passed', text)

    @override_settings(**{**GOOD, 'DEBUG': True})
    def test_debug_in_production_stops_startup(self):
        code, text = self.run_it()
        self.assertEqual(code, 2)
        self.assertIn('core.E020', text)

    @override_settings(**GOOD)
    def test_unapplied_migration_stops_startup(self):
        MigrationRecorder.Migration.objects.filter(
            app='users', name='0008_rfr1_mfa_keys_and_superuser_guard').delete()
        code, text = self.run_it()
        self.assertEqual(code, 2)
        self.assertIn('users.0008_rfr1_mfa_keys_and_superuser_guard', text)

    @override_settings(**GOOD)
    def test_newer_database_only_warns(self):
        MigrationRecorder.Migration.objects.create(app='users', name='0999_from_the_future', applied='2030-01-01T00:00Z')
        code, text = self.run_it()
        self.assertEqual(code, 0)
        self.assertIn('users.0999_from_the_future', text)

    def test_insecure_production_and_missing_keys_stop_startup(self):
        with override_settings(**{**GOOD, 'SECURE_HSTS_SECONDS': 0}):
            self.assertEqual(self.run_it()[0], 2)
        with override_settings(**{**GOOD, 'MFA_SEED_KEYS_FILE': '/nonexistent/keys'}):
            code, text = self.run_it()
            self.assertEqual(code, 2)
            self.assertIn('users.E011', text)


class MaintenanceTests(TestCase):
    def test_report_only_runs_nothing(self):
        out = StringIO()
        with mock.patch.object(run_maintenance, 'call_command') as call:
            call_command('run_maintenance', stdout=out)
        call.assert_not_called()
        self.assertIn('sessions', out.getvalue())
        self.assertNotIn('retention', out.getvalue())

    def test_all_tasks_run_for_real(self):
        # Stage 12-E: the task `roles` compares the groups with their manifest.
        call_command('setup_roles', stdout=StringIO())
        for role in ('app', 'owner'):
            out = StringIO()
            call_command('run_maintenance', '--apply', '--role', role, stdout=out)
            self.assertNotIn('FAILED', out.getvalue())

    def test_one_failure_does_not_stop_the_others(self):
        real = run_maintenance.call_command

        def flaky(name, *args, **kwargs):
            if name == 'clearsessions':
                raise RuntimeError('synthetic detail')
            return real(name, *args, **kwargs)
        out = StringIO()
        with mock.patch.object(run_maintenance, 'call_command', flaky), self.assertRaises(CommandError):
            call_command('run_maintenance', '--apply', stdout=out)
        text = out.getvalue()
        self.assertIn('sessions: FAILED (RuntimeError)', text)
        self.assertIn('mfa-keys: ok', text)
        self.assertNotIn('synthetic detail', text)


class DeploymentFileTests(SimpleTestCase):
    def read(self, *parts):
        path = Path(settings.BASE_DIR).joinpath(*parts)
        if not path.exists():
            self.skipTest(f'{parts[-1]} not in this build context')
        return path.read_text(encoding='utf-8')

    def test_serving_commands_pass_preflight_first(self):
        entry = self.read('docker', 'entrypoint.sh')
        self.assertLess(entry.index('manage.py preflight'), entry.index('exec python -m config.daphne_server'))

    def test_worker_blocking_read_is_shorter_than_its_socket_timeout(self):
        from rq.worker import Worker

        ttl = int(re.search(r'--worker-ttl (\d+)', self.read('docker-compose.yml')).group(1))
        worker = mock.Mock(worker_ttl=ttl)
        dequeue = Worker.dequeue_timeout.fget(worker)
        worker.dequeue_timeout = dequeue
        self.assertLess(dequeue, Worker.connection_timeout.fget(worker))
        self.assertLessEqual(Worker.connection_timeout.fget(worker), 90)

    def test_no_container_may_store_authenticator_secrets_in_plaintext(self):
        # Until Stage 12-E the development file switched this on by default.
        for name in ('docker-compose.yml', 'docker-compose.override.yml', 'docker-compose.prod.yml',
                     'docker-compose.tls.yml', 'docker-compose.secrets.yml'):
            self.assertNotIn('MFA_ALLOW_PLAINTEXT', self.read(name))

    def test_backup_refuses_plaintext_by_default(self):
        script = self.read('docker', 'backup', 'backup.sh')
        self.assertIn('refusing to write plaintext', script)
        self.assertIn('-aes-256-gcm', script)
