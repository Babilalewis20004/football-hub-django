"""Stage 12-E, E2: safe by default, and each container only what it needs.

FR-02 (docker-compose.prod.yml could start with debug, insecure cookies and
no CSP), FTM-03, FTM-17 and the environment part of W0-S1.

The Compose files are read the way Compose merges them, with a given .env,
and config.settings is loaded in a fresh interpreter with the result. That a
real `docker compose up` behaves the same is checked against an isolated
stack, not here.
"""
import base64
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from django.conf import settings
from django.core.checks import run_checks
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from core import checks as core_checks
from users import checks as user_checks

from . import test_w0_hardening as w0
from .test_w0_hardening import BASE_FILE, DEV_FILE, PROD_FILE, STRONG_KEY, dotenv_values, read_text

BASE_DIR = Path(settings.BASE_DIR)
SECRETS_FILE = 'docker-compose.secrets.yml'
TLS_FILE = 'docker-compose.tls.yml'
LOCAL = (BASE_FILE, DEV_FILE)
HARDENED = (BASE_FILE, PROD_FILE, SECRETS_FILE, TLS_FILE)
APPLICATION = ('web', 'worker', 'migrate', 'ops')

# What someone may have in .env from an older template or from debugging.
LEFTOVERS = {
    'DEBUG': 'True', 'PRODUCTION': 'False', 'SECURE_SSL_REDIRECT': 'False', 'SESSION_COOKIE_SECURE': 'False',
    'CSRF_COOKIE_SECURE': 'False', 'TRUST_X_FORWARDED_PROTO': 'False', 'CSP_ENFORCE': 'False',
    'MFA_ALLOW_PLAINTEXT': 'True', 'DB_SSLMODE': 'disable', 'DB_USER': 'postgres', 'DB_PASSWORD': 'x',
    'REDIS_URL': 'redis://elsewhere:6379', 'FH_SERVICE': 'web',
}
ORDINARY = {'DB_NAME': 'fh', 'SECRET_KEY': STRONG_KEY, 'ALLOWED_HOSTS': 'localhost'}


def load(name):
    # `ports: !override` is Compose's own tag and means nothing to PyYAML.
    return yaml.safe_load(read_text(name).replace('!override', ''))


def service(name, file):
    return (load(file).get('services') or {}).get(name) or {}


def container_environment(files, name, dotenv):
    """What `docker compose -f ... run <name>` puts in the container."""
    merged = {}
    for file in files:
        merged.update(service(name, file).get('environment') or {})
    result = {}
    for key, value in merged.items():
        if value is None:
            if key in dotenv:
                result[key] = dotenv[key]
            continue
        result[key] = re.sub(r'\$\{(\w+)(?::-([^}]*))?\}', lambda m: dotenv.get(m[1]) or m[2] or '', str(value))
    return result


# As in the containers: no .env to fall back on (docker/empty.env).
NO_ENV_FILE = 'import decouple; decouple.AutoConfig.SUPPORTED = {}\n'


def start(environment, code, timeout=60):
    """Run `code` in a fresh interpreter with exactly `environment`, plus what
    Python itself needs, and key files in place of the Compose secrets."""
    keep = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'LD_LIBRARY_PATH', 'TEMP', 'TMP')
            if key in os.environ}
    with tempfile.TemporaryDirectory() as tmp:
        environment = dict(environment)
        for key, value in environment.items():
            if value.startswith('/run/secrets/'):
                path = Path(tmp) / value.rsplit('/', 1)[1]
                raw = base64.b64encode(b'k' * 32).decode()
                path.write_text({'mfa_seed_keys': f'k1:{raw}', 'mfa_code_peppers': f'a:{raw}'}.get(path.name, STRONG_KEY),
                                encoding='ascii')
                environment[key] = str(path)
        return subprocess.run([sys.executable, '-c', NO_ENV_FILE + code], cwd=BASE_DIR, env={**keep, **environment},
                              capture_output=True, text=True, timeout=timeout)


POSTURE = '''
import json, os, django
from django.conf import settings
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()
from django.core.checks import run_checks
print(json.dumps({
    "settings": {name: getattr(settings, name, None) for name in (
        "DEBUG", "PRODUCTION", "SECURE_SSL_REDIRECT", "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE",
        "SECURE_HSTS_SECONDS", "MFA_ALLOW_PLAINTEXT", "TELEGRAM_BOT_TOKEN")},
    "csp": bool(getattr(settings, "CONTENT_SECURITY_POLICY", None)),
    "sslmode": settings.DATABASES["default"]["OPTIONS"]["sslmode"],
    "db_user": settings.DATABASES["default"]["USER"],
    "errors": sorted(m.id for m in run_checks(include_deployment_checks=True) if m.level >= 40),
}))
'''


def posture(files, name, dotenv):
    result = start(container_environment(files, name, dotenv), POSTURE)
    if result.returncode:
        raise AssertionError(result.stderr[-1500:])
    return json.loads(result.stdout.strip().splitlines()[-1])


class HardenedStartTests(SimpleTestCase):
    def test_leftovers_in_env_cannot_weaken_it(self):
        dotenv = {**ORDINARY, **LEFTOVERS, 'ACCOUNT_EMAIL_ORIGIN': 'https://localhost'}
        for name in ('web', 'worker'):
            with self.subTest(service=name):
                found = posture(HARDENED, name, dotenv)
                self.assertEqual(found['errors'], [])
                self.assertEqual({k: found['settings'][k] for k in (
                    'DEBUG', 'PRODUCTION', 'SECURE_SSL_REDIRECT', 'SESSION_COOKIE_SECURE', 'CSRF_COOKIE_SECURE',
                    'SECURE_HSTS_SECONDS', 'MFA_ALLOW_PLAINTEXT')}, {
                    'DEBUG': False, 'PRODUCTION': True, 'SECURE_SSL_REDIRECT': True, 'SESSION_COOKIE_SECURE': True,
                    'CSRF_COOKIE_SECURE': True, 'SECURE_HSTS_SECONDS': 300, 'MFA_ALLOW_PLAINTEXT': False})
                self.assertTrue(found['csp'])
                self.assertEqual(found['sslmode'], 'require')
                self.assertEqual(found['db_user'], 'football_hub_app')

    def test_a_part_of_it_does_not_start(self):
        """The two commands docs/docker.md used to give, and the base file alone."""
        for files in ((BASE_FILE,), (BASE_FILE, PROD_FILE, SECRETS_FILE)):
            with self.subTest(files=files):
                found = posture(files, 'web', {**ORDINARY, **LEFTOVERS})
                self.assertEqual(found['errors'], ['core.E025', 'core.E026'])
                self.assertFalse(found['settings']['DEBUG'])
                served = start(container_environment(files, 'web', ORDINARY), 'import config.asgi')
                self.assertNotEqual(served.returncode, 0)
                self.assertIn('Not starting: core.E025', served.stderr)
                self.assertIn('docker-compose.tls.yml', served.stderr)
        # Without the file that brings the key: a key in .env is not used.
        for files in ((BASE_FILE, PROD_FILE), (BASE_FILE, PROD_FILE, TLS_FILE)):
            with self.subTest(files=files):
                served = start(container_environment(files, 'web', {
                    **ORDINARY, 'ACCOUNT_EMAIL_ORIGIN': 'https://localhost'}), 'import config.asgi')
                self.assertNotEqual(served.returncode, 0)
                self.assertIn('SECRET_KEY is empty', served.stderr)
                self.assertIn('-f docker-compose.secrets.yml -f docker-compose.tls.yml', served.stderr)

    def test_a_missing_https_origin_or_zero_hsts_stops_it(self):
        found = posture(HARDENED, 'web', {**ORDINARY, 'SECURE_HSTS_SECONDS': '0',
                                          'ACCOUNT_EMAIL_ORIGIN': 'http://localhost'})
        self.assertEqual(found['errors'], ['core.E024', 'core.E026'])

    def test_secret_key_comes_from_the_file_only(self):
        environment = container_environment(HARDENED, 'web', ORDINARY)
        self.assertEqual(environment['SECRET_KEY'], '')
        self.assertEqual(environment['SECRET_KEY_FILE'], '/run/secrets/django_secret_key')

    def test_without_debug_the_defaults_are_the_hardened_ones(self):
        """Any start that says nothing at all, in or out of Docker."""
        result = start({'SECRET_KEY': STRONG_KEY, 'DB_NAME': 'x', 'DB_USER': 'x', 'DB_PASSWORD': 'x',
                        'DB_HOST': 'x', 'DB_PORT': '1'}, POSTURE)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        found = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertTrue(found['settings']['PRODUCTION'] and found['settings']['SESSION_COOKIE_SECURE'])
        self.assertTrue(found['csp'])
        self.assertIn('users.E012', found['errors'])


class LocalStackTests(SimpleTestCase):
    def test_plain_http_is_declared_and_debug_is_not_implied(self):
        found = posture(LOCAL, 'web', ORDINARY)
        self.assertEqual(found['errors'], [])
        self.assertEqual((found['settings']['DEBUG'], found['settings']['PRODUCTION'],
                          found['settings']['SECURE_SSL_REDIRECT']), (False, False, False))
        self.assertTrue(found['csp'])

    def test_debug_needs_an_explicit_setting(self):
        self.assertTrue(posture(LOCAL, 'web', {**ORDINARY, 'DEBUG': 'True'})['settings']['DEBUG'])
        self.assertEqual(dotenv_values('.env.example')['DEBUG'], 'False')

    def test_authenticator_secrets_are_sealed_here_too(self):
        found = posture(LOCAL, 'web', {**ORDINARY, **LEFTOVERS})
        self.assertFalse(found['settings']['MFA_ALLOW_PLAINTEXT'])
        self.assertNotIn('users.E012', found['errors'])

    def test_the_source_mount_does_not_bring_the_env_file(self):
        for name in APPLICATION:
            with self.subTest(service=name):
                self.assertIn('./docker/empty.env:/app/.env:ro', service(name, DEV_FILE)['volumes'])
        self.assertFalse(dotenv_values('docker/empty.env'))


# Settings no container is given, and why.
NOT_PASSED = {
    # fixed by the Compose files, never taken from .env
    'DB_USER', 'DB_PASSWORD', 'DB_HOST', 'DB_PORT', 'REDIS_URL', 'PRODUCTION', 'FH_SERVICE', 'SECURE_SSL_REDIRECT',
    'SESSION_COOKIE_SECURE', 'CSRF_COOKIE_SECURE', 'SECURE_HSTS_SECONDS', 'SECURE_HSTS_INCLUDE_SUBDOMAINS',
    'SECURE_HSTS_PRELOAD', 'TRUST_X_FORWARDED_PROTO', 'STATIC_FROM_SOURCE', 'CSP_ENFORCE', 'MEDIA_ACCEL_REDIRECT',
    'MFA_SEED_KEYS_FILE', 'MFA_CODE_PEPPERS_FILE', 'DEBUG',
    # the ACL users of docker/redis/start.sh are the defaults
    'REDIS_CHANNELS_USER', 'REDIS_CACHE_USER', 'REDIS_RQ_USER',
    # native development only
    'MFA_ALLOW_PLAINTEXT',
}


class LeastPrivilegeEnvironmentTests(SimpleTestCase):
    def passed(self, name):
        return {key for key, value in (service(name, BASE_FILE).get('environment') or {}).items() if value is None}

    def test_no_service_is_given_the_whole_env_file(self):
        for file in (*LOCAL, PROD_FILE, SECRETS_FILE, TLS_FILE):
            for name, spec in (load(file).get('services') or {}).items():
                with self.subTest(file=file, service=name):
                    self.assertNotIn('env_file', spec or {})

    def test_every_setting_reaches_a_container_or_is_listed(self):
        names = set(re.findall(r"""\b(?:config|secret)\(\s*['"](\w+)['"]""", read_text('config/settings.py')))
        self.assertGreater(len(names), 100)
        passed = set().union(*(self.passed(name) for name in APPLICATION))
        self.assertEqual(names - passed - NOT_PASSED, {'REDIS_CHANNELS_PASSWORD', 'REDIS_CACHE_PASSWORD',
                                                       'REDIS_RQ_PASSWORD'} & names)
        self.assertFalse(passed & NOT_PASSED, 'listed as not passed, but passed')

    def test_everything_in_the_example_file_has_an_effect(self):
        example = set(re.findall(r'^#? ?([A-Z][A-Z0-9_]+)=', read_text('.env.example'), re.M))
        compose = ''.join(read_text(file) for file in (*HARDENED, DEV_FILE))
        for name in sorted(example):
            with self.subTest(name=name):
                self.assertTrue(re.search(rf'\b{name}\b', compose + read_text('config/settings.py')), name)

    def test_credentials_go_only_where_they_are_used(self):
        holders = {}
        for name in APPLICATION:
            for key in service(name, BASE_FILE)['environment']:
                holders.setdefault(key, set()).add(name)
        for key, expected in {
            'SECRET_KEY': {'web'}, 'SECRET_KEY_FALLBACKS': {'web'}, 'EMAIL_HOST_PASSWORD': {'web'},
            'TELEGRAM_BOT_TOKEN': {'worker'}, 'TELEGRAM_CHANNEL_ID': {'worker'},
            'ANTHROPIC_API_KEY': {'web', 'worker'}, 'OPENAI_API_KEY': {'web', 'worker'},
            'OPENROUTER_API_KEY': {'web', 'worker'}, 'MFA_SEED_KEYS_FILE': {'web', 'ops'},
            'MFA_CODE_PEPPERS_FILE': {'web', 'ops'}, 'REDIS_CHANNELS_PASSWORD_FILE': {'web'},
        }.items():
            with self.subTest(key=key):
                self.assertEqual(holders[key], expected)

    def test_migrate_gets_the_database_and_nothing_else(self):
        environment = service('migrate', BASE_FILE)['environment']
        self.assertEqual({key for key in environment if not key.startswith(('DB_', 'DJANGO_', 'LOG_'))},
                         {'DEBUG', 'ALLOWED_HOSTS', 'FH_SERVICE', 'REDIS_URL'})
        self.assertEqual(environment['REDIS_URL'], '')

    def test_ops_runs_on_request_only_and_has_no_way_out(self):
        ops = service('ops', BASE_FILE)
        self.assertEqual(ops['profiles'], ['ops'])
        self.assertEqual(ops['networks'], ['backend'])
        self.assertEqual(ops['environment']['DB_USER'], 'football_hub_migrator')
        self.assertEqual(ops['environment']['DJANGO_MIGRATE'], '0')


class ServiceRoleTests(SimpleTestCase):
    """The containers that hold fewer secrets still start."""

    def test_keyless_services_make_a_key_of_their_own(self):
        code = 'import config.settings as s; print(s.SECRET_KEY)'
        keys = set()
        for name in ('migrate', 'worker', 'ops', 'worker'):
            environment = container_environment(LOCAL, name, ORDINARY)
            self.assertNotIn('SECRET_KEY', environment)
            result = start(environment, code)
            self.assertEqual(result.returncode, 0, result.stderr[-800:])
            keys.add(result.stdout.strip().splitlines()[-1])
        self.assertEqual(len(keys), 4)
        environment = container_environment(LOCAL, 'web', {'DB_NAME': 'fh'})
        self.assertIn('SECRET_KEY not found', start(environment, code).stderr)

    def test_only_services_that_use_mfa_keys_are_asked_for_them(self):
        with override_settings(MFA_SEED_KEYS_FILE='', MFA_CODE_PEPPERS_FILE='', MFA_ALLOW_PLAINTEXT=False):
            for name, expected in {'': 2, 'web': 2, 'ops': 2, 'worker': 0, 'migrate': 0}.items():
                with self.subTest(service=name), override_settings(SERVICE=name):
                    self.assertEqual([p.id for p in user_checks.mfa_secret_keyrings(None)], ['users.E012'] * expected)
            with override_settings(SERVICE='worker', DEBUG=False, MFA_ALLOW_PLAINTEXT=True):
                self.assertEqual([p.id for p in user_checks.mfa_secret_keyrings(None)], ['users.E013'])

    def test_only_services_that_send_mail_or_links_are_warned_about_them(self):
        services = ('', 'web', 'worker', 'ops', 'migrate')
        with override_settings(DEBUG=False, EMAIL_BACKEND='django.core.mail.backends.dummy.EmailBackend',
                               ACCOUNT_EMAIL_ORIGIN=''):
            for check, number, warned in (
                (user_checks.account_email_delivery_configured, 'users.W003', ('', 'web')),
                (user_checks.account_email_origin_configured, 'users.W002', ('', 'web', 'worker')),
            ):
                for name in services:
                    with self.subTest(check=number, service=name), override_settings(SERVICE=name):
                        self.assertEqual([p.id for p in check(None)], [number] if name in warned else [])

    def test_provider_keys_can_come_from_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'key'
            path.write_text('from-the-file\n', encoding='ascii')
            environment = {**container_environment(LOCAL, 'worker', ORDINARY), 'ANTHROPIC_API_KEY_FILE': str(path),
                           'TELEGRAM_BOT_TOKEN_FILE': str(path)}
            result = start(environment, 'import config.settings as s, os; '
                                        'print(os.environ["ANTHROPIC_API_KEY"], s.TELEGRAM_BOT_TOKEN)')
        self.assertEqual(result.stdout.split(), ['from-the-file', 'from-the-file'], result.stderr[-800:])

    def test_each_container_writes_its_own_log_files(self):
        # Account names and addresses are in them: nobody else may look inside.
        code = ('import config.settings as s; '
                'print(s.LOG_DIR.relative_to(s.BASE_DIR).as_posix(), oct(s.LOG_DIR.stat().st_mode & 0o777))')
        for name, expected in {'web': 'logs', 'worker': 'logs/worker', 'ops': 'logs/ops'}.items():
            with self.subTest(service=name):
                self.assertEqual(start(container_environment(LOCAL, name, ORDINARY), code).stdout.split(),
                                 [expected, '0o750'])
        volumes = {name: [v for v in service(name, PROD_FILE)['volumes'] if v.endswith(':/app/logs')]
                   for name in ('web', 'worker', 'ops')}
        self.assertEqual(volumes, {'web': ['web_logs:/app/logs'], 'worker': ['worker_logs:/app/logs'],
                                   'ops': ['ops_logs:/app/logs']})

    def test_no_line_gets_past_the_filters(self):
        # Daphne's command line gives the root logger a handler of its own
        # before it loads the application.
        code = (
            'import logging; logging.basicConfig(level=logging.INFO, format="UNFILTERED %(message)s")\n'
            'import django; django.setup()\n'
            'link = "/password-reset/confirm/MTA/one-time-token/"\n'
            'logging.getLogger("a.library").error("%s\\nforged line", link)\n'
            'logging.getLogger("a.library").info("chatter")\n'
            'logging.getLogger("django.request").error("Internal Server Error: %s", link)\n'
            'try:\n    raise ValueError(link)\n'
            'except ValueError:\n'
            '    logging.getLogger("django.security.DisallowedHost").error("Invalid HTTP_HOST header", exc_info=True)\n'
        )
        result = start({**container_environment(LOCAL, 'web', ORDINARY), 'DJANGO_SETTINGS_MODULE': 'config.settings'}, code)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        lines = result.stderr.strip().splitlines()
        self.assertEqual(len(lines), 3, result.stderr[-800:])
        for line, expected in zip(lines, (
            r'ERROR a\.library: /password-reset/confirm/MTA/\[redacted\]/\\u000aforged line',
            r'ERROR django\.request: Internal Server Error: /password-reset/confirm/MTA/\[redacted\]/',
            r'ERROR django\.security\.DisallowedHost: Invalid HTTP_HOST header',
        )):
            self.assertRegex(line, r'^\[[-\d: ]+\] ' + expected + '$')

    def test_every_log_handler_has_the_filters(self):
        for name, handler in settings.LOGGING['handlers'].items():
            with self.subTest(handler=name):
                self.assertEqual(handler['filters'], ['escape_controls', 'redact_tokens'])
        for name, logger in settings.LOGGING['loggers'].items():
            with self.subTest(logger=name):
                self.assertTrue(logger['handlers'])
                self.assertIs(logger['propagate'], False)

    def test_container_output_is_bounded(self):
        for file, names in ((BASE_FILE, load(BASE_FILE)['services']), (PROD_FILE, ['nginx'])):
            for name in names:
                with self.subTest(file=file, service=name):
                    options = service(name, file)['logging']['options']
                    self.assertEqual(options, {'max-size': '10m', 'max-file': '5'})


class ContainerLimitTests(SimpleTestCase):
    """R-37: no container may take the machine down, and in the hardened
    start none can change the files it runs from."""

    def merged(self, name, key):
        found = None
        for file in HARDENED:
            found = service(name, file).get(key, found)
        return found

    def names(self):
        return sorted(set(load(BASE_FILE)['services']) | set(load(PROD_FILE)['services']))

    def test_every_service_has_a_process_and_a_memory_limit(self):
        for name in self.names():
            with self.subTest(service=name):
                self.assertLessEqual(self.merged(name, 'pids_limit') or 10**6, 256)
                self.assertRegex(self.merged(name, 'mem_limit') or '', r'^(1g|\d{2,3}m)$')

    def test_the_hardened_start_is_read_only(self):
        for name in self.names():
            with self.subTest(service=name):
                self.assertIs(self.merged(name, 'read_only'), True)
        # Everything else a service writes is a volume; never the code. The
        # mount points are compared without their first slash.
        writable = {name: [entry.split(':')[0].strip('/') for entry in self.merged(name, 'tmpfs') or []]
                    for name in self.names()}
        self.assertEqual(writable['web'], ['tmp', 'app/staticfiles'])
        self.assertEqual(writable['worker'], ['tmp'])


class PostureCheckTests(SimpleTestCase):
    def test_every_error_says_what_to_do(self):
        with override_settings(PRODUCTION=True, DEBUG=True, SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False,
                               CSRF_COOKIE_SECURE=False, SECURE_HSTS_SECONDS=0, SECURE_PROXY_SSL_HEADER=None,
                               ACCOUNT_EMAIL_ORIGIN='', CONTENT_SECURITY_POLICY=None):
            found = core_checks.check_production_posture(None)
        self.assertEqual([m.id for m in found], [f'core.E0{n}' for n in range(20, 28)])
        self.assertTrue(all(m.hint for m in found))

    @override_settings(PRODUCTION=False, DEBUG=False, ALLOWED_HOSTS=['localhost', 'hub.example.test'])
    def test_the_local_profile_is_warned_about_other_hosts(self):
        ids = {m.id for m in run_checks(include_deployment_checks=True)}
        self.assertLessEqual({'core.W020', 'core.W021'}, ids)

    def test_an_unsafe_server_does_not_start_even_without_preflight(self):
        with override_settings(PRODUCTION=True, SECURE_SSL_REDIRECT=False), \
                self.assertRaisesRegex(ImproperlyConfigured, 'core.E021'):
            core_checks.refuse_unsafe_start()
        with override_settings(PRODUCTION=False):
            core_checks.refuse_unsafe_start()
        for name in ('config/asgi.py', 'config/wsgi.py'):
            self.assertIn('\nrefuse_unsafe_start()', read_text(name).replace('\r\n', '\n'))


class DatabaseBootstrapTests(SimpleTestCase):
    def test_the_superuser_keeps_no_password(self):
        script = read_text('docker/postgres/initdb/10-football-hub-roles.sh')
        self.assertTrue(script.rstrip().endswith('ALTER ROLE CURRENT_USER PASSWORD NULL;\nSQL'))

    def test_the_cluster_gets_its_own_tls_key(self):
        script = read_text('docker/postgres/initdb/20-tls.sh')
        self.assertNotIn('\r', script)
        self.assertIn('umask 077', script)
        self.assertIn("ALTER SYSTEM SET ssl = 'on'", script)
        for name in APPLICATION:
            with self.subTest(service=name):
                self.assertEqual(service(name, TLS_FILE)['environment']['DB_SSLMODE'], 'require')

    def test_entrypoint_checks_before_it_prepares_and_serves(self):
        entry = read_text('docker/entrypoint.sh')
        order = [entry.index(text) for text in (
            'manage.py migrate --noinput', 'manage.py preflight', 'manage.py collectstatic',
            'exec python -m config.daphne_server')]
        self.assertEqual(order, sorted(order))
        self.assertIn('\nset -e\n', entry)
        self.assertIn('sslmode=os.environ.get("DB_SSLMODE") or "prefer"', entry)


class SecretsHelperTests(SimpleTestCase):
    def setUp(self):
        self.module = w0.TM12ComposeSecretTests.load_secrets_init()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / '.secrets'

    def run_it(self, *args):
        with contextlib.redirect_stderr(open(os.devnull, 'w', encoding='ascii')):
            return w0.TM12ComposeSecretTests.run_secrets_init(self.module, self.target, *args)

    def text(self, name):
        return (self.target / name).read_text(encoding='ascii')

    def test_check_finds_values_a_service_could_not_use(self):
        self.run_it()
        self.assertFalse(self.run_it('--check')[1])
        for name, bad in {
            'postgres_app_password': 'a' * 43 + '\r\n', 'redis_rq_password': 'x7' * 4, 'mfa_seed_keys': 'k1:not-base64',
            'mfa_code_peppers': f"a:{base64.b64encode(b'x' * 16).decode()}", 'django_secret_key': 'x y' * 30,
        }.items():
            with self.subTest(name=name):
                good = self.text(name)
                (self.target / name).write_text(bad, encoding='ascii', newline='')
                output, code = self.run_it('--check')
                self.assertIn(name, str(code))
                self.assertIn(f'{name}: UNUSABLE', output)
                self.assertNotIn(bad.strip(), output)
                (self.target / name).write_text(good, encoding='ascii', newline='')

    def test_rotation_replaces_one_password_and_prints_none(self):
        self.run_it()
        before = {name: self.text(name) for name in self.module.NAMES}
        output, code = self.run_it('--rotate', 'redis_cache_password')
        self.assertFalse(code)
        after = {name: self.text(name) for name in self.module.NAMES}
        self.assertEqual({n for n in before if before[n] != after[n]}, {'redis_cache_password'})
        self.assertNotIn(after['redis_cache_password'], output)
        self.assertEqual(sorted(p.name for p in self.target.iterdir()),
                         sorted((*self.module.NAMES, *self.module.OPTIONAL_NAMES)))

    def test_authenticator_keys_are_only_ever_added_to(self):
        from users import mfa_secrets as ms

        self.run_it()
        before = self.text('mfa_seed_keys')
        self.assertTrue(self.run_it('--rotate', 'mfa_seed_keys')[1])
        output, code = self.run_it('--add-mfa-key', 'seed', 'k2')
        self.assertFalse(code, output)
        self.assertTrue(self.text('mfa_seed_keys').startswith(before + '\n'))
        self.assertTrue(self.run_it('--add-mfa-key', 'seed', 'k2')[1])
        self.assertTrue(self.run_it('--add-mfa-key', 'pepper', 'too-long')[1])
        self.run_it('--add-mfa-key', 'pepper', 'b')
        with override_settings(MFA_SEED_KEYS_FILE=str(self.target / 'mfa_seed_keys'),
                               MFA_CODE_PEPPERS_FILE=str(self.target / 'mfa_code_peppers')):
            ms.reset_caches()
            self.addCleanup(ms.reset_caches)
            self.assertEqual([key_id for key_id, _ in ms.keyring(ms.SEED)], ['k1', 'k2'])
            self.assertEqual([key_id for key_id, _ in ms.keyring(ms.PEPPER)], ['a', 'b'])
