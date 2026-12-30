"""W0 local deployment hardening: security regression tests.

These pin the hardened state of the Compose stack, the SECRET_KEY guard and
the shipped configuration, so a later edit that reopens one of them fails CI
instead of passing silently.

  TM-01  Session interception over insecure transport: plain-HTTP ports
         published on loopback only.
  TM-11  Insecure service defaults and internal Redis trust: privileges,
         capabilities, network segmentation, data stores unpublished, Redis
         ACL users with no unauthenticated access and no admin commands.
  TM-12  Secrets lifecycle and operator privilege: SECRET_KEY and fallback
         validation, .env and .secrets kept out of git and images, read-only
         .git, Compose file secrets, separate admin / migrator / app database
         roles, no fixed CI key.

TM-17 (assistant usage ledger) is an open W3 item with no W0 change. The
assistant tests at the end pin its shipped defaults; they are not TM-17.

No database access: every test here is a SimpleTestCase. The live behaviour
(logins refused, commands denied) is verified against a running stack; see
docs/security/w0-local-hardening-2026-12-26.md.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import yaml
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings
from django.views.debug import SafeExceptionReporterFilter

from assistant.checks import check_embedding_settings
from config.secret_guard import (
    KNOWN_PLACEHOLDER_KEYS,
    validate_secret_key,
    validate_secret_key_fallbacks,
)

BASE_DIR = Path(settings.BASE_DIR)
BASE_FILE = 'docker-compose.yml'
DEV_FILE = 'docker-compose.override.yml'
PROD_FILE = 'docker-compose.prod.yml'
COMPOSE_FILES = (BASE_FILE, DEV_FILE, PROD_FILE)

DATA_STORES = ('postgres', 'redis')
APP_SERVICES = ('web', 'worker', 'migrate', 'ops')

# Tested minimum for each image's entrypoint (see the Compose files).
ALLOWED_CAP_ADD = {
    (BASE_FILE, 'postgres'): {'CHOWN', 'DAC_OVERRIDE', 'FOWNER', 'SETGID', 'SETUID'},
    (BASE_FILE, 'redis'): {'SETGID', 'SETUID'},
    (PROD_FILE, 'nginx'): {'CHOWN', 'NET_BIND_SERVICE', 'SETGID', 'SETUID'},
}

STRONG_KEY = 'w0-test-' + 'aB3dE5gH7jK9mN1pQ2sT4vW6yZ8' * 2
OTHER_STRONG_KEY = 'w0-old-' + 'Zy8Xw7Vu6Ts5Rq4Po3Nm2Lk1Ji#' * 2

DEFAULTED_VARIABLE = re.compile(r'\$\{(\w+):?-([^}]*)\}')

REDIS_START = 'docker/redis/start.sh'
DB_ROLES_INIT = 'docker/postgres/initdb/10-football-hub-roles.sh'
SECRETS_INIT = 'docker/init_local_secrets.py'
APP_DB_ROLE = 'football_hub_app'
MIGRATOR_DB_ROLE = 'football_hub_migrator'

# Which Compose secrets each service may see (least privilege).
SERVICE_SECRETS = {
    'postgres': {'postgres_admin_password', 'postgres_migrator_password', 'postgres_app_password'},
    'redis': {'redis_channels_password', 'redis_cache_password', 'redis_rq_password', 'redis_ops_password'},
    'migrate': {'postgres_migrator_password'},
    # Stage 12-E: the authenticator keys are mounted in every profile, but
    # only where codes are checked (web) and keys are rotated (ops).
    'ops': {'postgres_migrator_password', 'mfa_seed_keys', 'mfa_code_peppers'},
    'web': {'postgres_app_password', 'redis_channels_password', 'redis_cache_password', 'redis_rq_password',
            'mfa_seed_keys', 'mfa_code_peppers'},
    'worker': {'postgres_app_password', 'redis_cache_password', 'redis_rq_password'},
}

# The fixed key .github/workflows/security.yml carried before W0-R2.
RETIRED_CI_KEY = 'ci-only-dummy-key-never-used-in-production-8mP3qR7vN2wL9xJ4hT6yB1cF5dQ0sA'


def load_compose(name):
    with open(BASE_DIR / name, encoding='utf-8') as fh:
        return yaml.safe_load(fh)


def services(name):
    return load_compose(name).get('services') or {}


def with_defaults(text):
    """Resolve ${VAR:-default} the way Compose does when VAR is unset."""
    return DEFAULTED_VARIABLE.sub(lambda m: m.group(2), str(text))


def port_host_ip(port):
    """Host IP a Compose port entry binds to, or None for 'all interfaces'."""
    if isinstance(port, dict):
        return port.get('host_ip')
    parts = with_defaults(port).split(':')
    # "HOST_IP:HOST:CONTAINER" has three parts; "HOST:CONTAINER" and
    # "CONTAINER" bind to every interface.
    return parts[0] if len(parts) == 3 else None


def ignore_lines(name):
    return [line.strip() for line in (BASE_DIR / name).read_text(encoding='utf-8').splitlines()]


def dotenv_values(name):
    values = {}
    with open(BASE_DIR / name, encoding='utf-8') as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                values[key.strip()] = value.strip()
    return values


FALLBACK_SUMMARY = ('import config.settings as s; print(len(s.SECRET_KEY_FALLBACKS)); '
                    'print([len(k) for k in s.SECRET_KEY_FALLBACKS])')


def load_settings_in_subprocess(code=FALLBACK_SUMMARY, **env_overrides):
    """Import config.settings in a fresh interpreter with the given env.
    An override of None removes that variable."""
    env = {**os.environ, **env_overrides}
    env = {key: value for key, value in env.items() if value is not None}
    return subprocess.run(
        [sys.executable, '-c', code],
        cwd=BASE_DIR, env=env, capture_output=True, text=True, timeout=60,
    )


def last_json_line(result):
    return json.loads(result.stdout.strip().splitlines()[-1])


def read_text(name):
    return (BASE_DIR / name).read_text(encoding='utf-8')


def redis_acl_users():
    """{user: rule tokens} from the redis-server configuration in start.sh,
    with the shell variables it uses expanded."""
    text = read_text(REDIS_START)
    variables = dict(re.findall(r"^(\w+)='([^']*)'$", text, re.M))
    users = {}
    for line in re.findall(r'^user .+$', text, re.M):
        for name, value in variables.items():
            line = line.replace('${%s}' % name, value)
        _, user, rules = line.split(' ', 2)
        users[user] = rules.split()
    return users


def service_secret_names(file, name):
    entries = (services(file).get(name) or {}).get('secrets') or []
    return {entry['source'] if isinstance(entry, dict) else entry for entry in entries}


def environment(file, name):
    env = (services(file).get(name) or {}).get('environment') or {}
    if isinstance(env, list):
        env = dict(item.split('=', 1) for item in env)
    return env


# ---------------------------------------------------------------------------
# TM-01: session interception over insecure transport
# ---------------------------------------------------------------------------

class TM01TransportExposureTests(SimpleTestCase):

    def test_every_published_port_binds_to_loopback_by_default(self):
        for file in COMPOSE_FILES:
            for name, service in services(file).items():
                for port in service.get('ports') or []:
                    with self.subTest(file=file, service=name, port=port):
                        self.assertEqual(
                            port_host_ip(port), '127.0.0.1',
                            'Plain-HTTP ports must bind to 127.0.0.1 unless an '
                            'operator opts out explicitly.',
                        )

    def test_dev_web_is_reachable_on_localhost_8000(self):
        self.assertIn('127.0.0.1:8000:8000', services(DEV_FILE)['web']['ports'])

    def test_production_nginx_binding_is_an_explicit_opt_out(self):
        self.assertEqual(services(PROD_FILE)['nginx']['ports'], ['${NGINX_HTTP_BIND:-127.0.0.1}:80:80'])

    def test_production_publishes_only_nginx(self):
        published = {name for name, s in services(PROD_FILE).items() if s.get('ports')}
        self.assertEqual(published, {'nginx'})
        self.assertFalse(services(BASE_FILE)['web'].get('ports'))

    def test_port_parser(self):
        self.assertEqual(port_host_ip('127.0.0.1:8000:8000'), '127.0.0.1')
        self.assertEqual(port_host_ip('${NGINX_HTTP_BIND:-127.0.0.1}:80:80'), '127.0.0.1')
        self.assertIsNone(port_host_ip('8000:8000'))
        self.assertIsNone(port_host_ip('8000'))
        self.assertEqual(port_host_ip({'host_ip': '127.0.0.1', 'published': 8000}), '127.0.0.1')


# ---------------------------------------------------------------------------
# TM-11: insecure service defaults and internal Redis trust
# ---------------------------------------------------------------------------

class TM11ServiceDefaultsTests(SimpleTestCase):

    def test_data_stores_never_publish_ports(self):
        for file in COMPOSE_FILES:
            for name in DATA_STORES:
                service = services(file).get(name) or {}
                with self.subTest(file=file, service=name):
                    self.assertFalse(service.get('ports'))
                    self.assertFalse(service.get('expose'))

    def test_every_service_sets_no_new_privileges(self):
        targets = [(BASE_FILE, name) for name in services(BASE_FILE)] + [(PROD_FILE, 'nginx')]
        for file, name in targets:
            with self.subTest(file=file, service=name):
                self.assertIn('no-new-privileges:true', services(file)[name].get('security_opt') or [])

    def test_every_service_drops_all_capabilities(self):
        targets = [(BASE_FILE, name) for name in services(BASE_FILE)] + [(PROD_FILE, 'nginx')]
        for file, name in targets:
            with self.subTest(file=file, service=name):
                self.assertEqual(services(file)[name].get('cap_drop'), ['ALL'])

    def test_app_containers_add_no_capabilities_back(self):
        for file in COMPOSE_FILES:
            for name in APP_SERVICES:
                with self.subTest(file=file, service=name):
                    self.assertFalse((services(file).get(name) or {}).get('cap_add'))

    def test_capabilities_added_back_are_the_tested_minimum(self):
        for (file, name), allowed in ALLOWED_CAP_ADD.items():
            with self.subTest(file=file, service=name):
                self.assertLessEqual(set(services(file)[name].get('cap_add') or []), allowed)

    def test_backend_network_is_internal(self):
        networks = load_compose(BASE_FILE)['networks']
        self.assertIs(networks['backend'].get('internal'), True)

    def test_data_stores_are_only_on_the_internal_network(self):
        for name in DATA_STORES:
            with self.subTest(service=name):
                self.assertEqual(services(BASE_FILE)[name]['networks'], ['backend'])

    def test_services_that_publish_ports_have_a_routable_network(self):
        # A container only on internal networks cannot publish a host port.
        base_networks = load_compose(BASE_FILE)['networks']
        for file in (DEV_FILE, PROD_FILE):
            for name, service in services(file).items():
                if not service.get('ports'):
                    continue
                networks = service.get('networks') or services(BASE_FILE).get(name, {}).get('networks', [])
                with self.subTest(file=file, service=name):
                    self.assertTrue(any(
                        not (base_networks.get(net) or {}).get('internal') for net in networks
                    ))

    def test_no_host_level_escape_hatches(self):
        for file in COMPOSE_FILES:
            for name, service in services(file).items():
                with self.subTest(file=file, service=name):
                    self.assertFalse(service.get('privileged'))
                    for key in ('network_mode', 'pid', 'ipc', 'userns_mode'):
                        self.assertNotEqual(service.get(key), 'host', key)
                    for volume in service.get('volumes') or []:
                        self.assertNotIn('docker.sock', str(volume))
                    self.assertFalse(service.get('devices'))

    def test_image_runs_as_non_root(self):
        dockerfile = (BASE_DIR / 'Dockerfile').read_text(encoding='utf-8')
        final_stage = dockerfile.rsplit('\nFROM ', 1)[1]
        users = [line.split()[1] for line in final_stage.splitlines() if line.startswith('USER ')]
        self.assertTrue(users, 'final stage sets no USER')
        self.assertNotIn(users[-1], ('root', '0'))


class TM11RedisAuthenticationTests(SimpleTestCase):
    """docker/redis/start.sh: every client authenticates as a per-consumer ACL
    user limited to its own key prefix and without admin commands."""

    APP_USERS = {'fh_channels': '~asgi*', 'fh_cache': '~fh:*', 'fh_rq': '~rq:*'}

    def test_unauthenticated_default_user_is_disabled(self):
        rules = redis_acl_users()['default']
        self.assertIn('off', rules)
        self.assertIn('-@all', rules)
        self.assertNotIn('on', rules)
        self.assertNotIn('nopass', rules)
        self.assertFalse([r for r in rules if r.startswith(('>', '#', '~', '%', '&', '+'))])

    def test_only_the_expected_users_exist(self):
        self.assertEqual(set(redis_acl_users()), {'default', 'fh_channels', 'fh_cache', 'fh_rq', 'fh_ops'})

    def test_users_have_hashed_passwords_only(self):
        for user, rules in redis_acl_users().items():
            with self.subTest(user=user):
                self.assertNotIn('nopass', rules)
                self.assertFalse([r for r in rules if r.startswith(('>', '<'))], 'plaintext password')
                if user != 'default':
                    self.assertEqual(len([r for r in rules if r.startswith('#')]), 1)

    def test_application_users_are_limited_to_their_key_prefix(self):
        users = redis_acl_users()
        for user, pattern in self.APP_USERS.items():
            with self.subTest(user=user):
                self.assertIn('resetkeys', users[user])
                self.assertEqual([r for r in users[user] if r.startswith(('~', '%'))], [pattern])
                self.assertNotIn('allkeys', users[user])

    def test_only_rq_may_use_pubsub_and_only_on_its_channels(self):
        users = redis_acl_users()
        for user in ('fh_channels', 'fh_cache', 'fh_ops'):
            with self.subTest(user=user):
                self.assertNotIn('+@pubsub', users[user])
                self.assertFalse([r for r in users[user] if r.startswith('&')])
        # Consolidated brief J narrowed fh_rq from '&rq:*' to RQ's pubsub
        # channels only; this is a tightening of the W0 rule, not a relaxation.
        self.assertEqual([r for r in users['fh_rq'] if r.startswith('&')], ['&rq:pubsub:*'])
        self.assertNotIn('allchannels', users['fh_rq'])

    def test_application_users_get_no_admin_or_server_scripting_commands(self):
        users = redis_acl_users()
        for user in self.APP_USERS:
            rules = users[user]
            with self.subTest(user=user):
                self.assertNotIn('+@all', rules)
                self.assertNotIn('+@admin', rules)
                # ACL rules apply left to right: each denial must follow the
                # last category grant it narrows.
                last_grant = max(i for i, r in enumerate(rules) if r.startswith('+@'))
                # FUNCTION LOAD/DELETE/FLUSH are in @write, not @dangerous.
                for denial in ('-@dangerous', '-function', '-script|flush', '-script|kill'):
                    self.assertIn(denial, rules)
                    last = len(rules) - 1 - rules[::-1].index(denial)
                    self.assertGreater(last, last_grant, denial)

    def test_ops_user_reads_metadata_but_no_values(self):
        rules = redis_acl_users()['fh_ops']
        self.assertIn('-@all', rules)
        granted = {r[1:] for r in rules if r.startswith('+')}
        self.assertFalse({g for g in granted if g.startswith('@')}, 'fh_ops must not get categories')
        for command in ('get', 'mget', 'hgetall', 'lrange', 'zrange', 'smembers', 'dump',
                        'config', 'flushall', 'acl|setuser', 'eval', 'keys', 'monitor'):
            self.assertNotIn(command, granted)

    def test_passwords_never_reach_a_process_argument(self):
        text = read_text(REDIS_START)
        self.assertIn('redis-server - <<EOF', text)         # configuration on stdin
        self.assertNotRegex(text, r'requirepass|--user\b|redis-cli\s+-a\b')
        self.assertIn("printf 'AUTH fh_ops %s\\nPING\\n'", text)  # healthcheck AUTH on stdin
        self.assertNotIn('\r', text)

    def test_compose_runs_redis_through_the_acl_start_script(self):
        redis = services(BASE_FILE)['redis']
        self.assertEqual(redis['command'], ['sh', '/usr/local/bin/fh-redis-start.sh'])
        self.assertIn('./docker/redis/start.sh:/usr/local/bin/fh-redis-start.sh:ro', redis['volumes'])
        self.assertEqual(redis['healthcheck']['test'],
                         ['CMD', 'sh', '/usr/local/bin/fh-redis-start.sh', 'healthcheck'])

    def test_settings_prefixes_match_the_acl_key_patterns(self):
        result = load_settings_in_subprocess(
            'import json, config.settings as s; print(json.dumps(['
            "s.CACHES['default']['KEY_PREFIX'], "
            "s.CHANNEL_LAYERS['default']['CONFIG']['prefix']]))",
            REDIS_URL='redis://redis:6379/0',
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        cache_prefix, channels_prefix = last_json_line(result)
        self.assertEqual(f'~{cache_prefix}:*', self.APP_USERS['fh_cache'])
        self.assertEqual(f'~{channels_prefix}*', self.APP_USERS['fh_channels'])


class TM11RedisClientCredentialTests(SimpleTestCase):
    """config/settings.py gives each consumer its own ACL user."""

    PROBE = (
        'import json, config.settings as s\n'
        "cache = s.CACHES['default']\n"
        "host = s.CHANNEL_LAYERS['default']['CONFIG']['hosts'][0]\n"
        "rq = s.RQ_QUEUES[s.RQ_JOB_QUEUE]\n"
        'print(json.dumps({\n'
        "  'cache_user': cache.get('OPTIONS', {}).get('username'),\n"
        "  'cache_pw_ok': cache.get('OPTIONS', {}).get('password') == 'cache-pw-from-file',\n"
        "  'cache_location': cache['LOCATION'],\n"
        "  'channels_user': host.get('username'),\n"
        "  'channels_pw_ok': host.get('password') == 'channels-pw',\n"
        "  'channels_address': host['address'],\n"
        "  'rq': {k: (v if k != 'PASSWORD' else v == 'rq-pw') for k, v in rq.items()},\n"
        '}))\n'
    )
    NO_REDIS_SECRETS = {
        f'REDIS_{consumer}_PASSWORD{suffix}': None
        for consumer in ('CHANNELS', 'CACHE', 'RQ') for suffix in ('', '_FILE')
    }

    def run_probe(self, **env):
        result = load_settings_in_subprocess(self.PROBE, **{**self.NO_REDIS_SECRETS, **env})
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        return last_json_line(result)

    def test_each_consumer_authenticates_as_its_own_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / 'cache'
            cache_file.write_text('cache-pw-from-file\n', encoding='utf-8')
            out = self.run_probe(
                REDIS_URL='redis://redis:6379/0',
                REDIS_CHANNELS_PASSWORD='channels-pw',
                REDIS_CACHE_PASSWORD_FILE=str(cache_file),
                REDIS_RQ_PASSWORD='rq-pw',
            )
        self.assertEqual(out['cache_user'], 'fh_cache')
        self.assertTrue(out['cache_pw_ok'])
        self.assertEqual(out['cache_location'], 'redis://redis:6379/1')
        self.assertEqual(out['channels_user'], 'fh_channels')
        self.assertTrue(out['channels_pw_ok'])
        self.assertEqual(out['channels_address'], 'redis://redis:6379/0')
        # The socket timeouts were added deliberately (W1-A R2-3: a stalled
        # Redis must not hang workers); the credential fields are unchanged.
        self.assertEqual(out['rq'], {'HOST': 'redis', 'PORT': 6379, 'DB': 2, 'USERNAME': 'fh_rq',
                                     'PASSWORD': True, 'SSL': False, 'DEFAULT_TIMEOUT': 300,
                                     'SERIALIZER': 'rq.serializers.JSONSerializer',
                                     'REDIS_CLIENT_KWARGS': {'socket_timeout': 5.0,
                                                             'socket_connect_timeout': 5.0}})

    def test_credentials_never_go_into_a_url(self):
        out = self.run_probe(
            REDIS_URL='rediss://redis:6380/0',
            REDIS_CHANNELS_PASSWORD='channels-pw', REDIS_CACHE_PASSWORD='x', REDIS_RQ_PASSWORD='rq-pw',
        )
        for url in (out['cache_location'], out['channels_address']):
            self.assertNotIn('@', url)
        self.assertEqual((out['rq']['PORT'], out['rq']['SSL']), (6380, True))

    def test_without_passwords_redis_stays_unauthenticated(self):
        # Native and CI runs without the Docker secrets keep working as before.
        out = self.run_probe(REDIS_URL='redis://localhost:6379/0')
        self.assertIsNone(out['cache_user'])
        self.assertIsNone(out['channels_user'])
        # Query string: the deliberate W1-A R2-3 socket timeouts; still no credentials.
        self.assertEqual(out['rq'], {'URL': 'redis://localhost:6379/2'
                                            '?socket_timeout=5.0&socket_connect_timeout=5.0',
                                     'DEFAULT_TIMEOUT': 300, 'SERIALIZER': 'rq.serializers.JSONSerializer'})

    def test_debug_pages_mask_redis_passwords(self):
        cleanse = SafeExceptionReporterFilter().cleanse_setting
        rendered = repr([
            cleanse('CACHES', {'default': {'OPTIONS': {'username': 'fh_cache', 'password': 'p-one'}}}),
            cleanse('RQ_QUEUES', {'default': {'USERNAME': 'fh_rq', 'PASSWORD': 'p-two'}}),
            cleanse('CHANNEL_LAYERS', {'default': {'CONFIG': {'hosts': [{'password': 'p-three'}]}}}),
        ])
        for value in ('p-one', 'p-two', 'p-three'):
            self.assertNotIn(value, rendered)
        self.assertIn('fh_cache', rendered)


# ---------------------------------------------------------------------------
# TM-12: secrets lifecycle and operator privilege
# ---------------------------------------------------------------------------

class TM12SecretKeyGuardTests(SimpleTestCase):

    def test_empty_key_is_rejected(self):
        for key in ('', '   ', None, '""', "''"):
            for debug in (True, False):
                with self.subTest(key=key, debug=debug):
                    with self.assertRaises(ImproperlyConfigured):
                        validate_secret_key(key, debug)

    def test_known_placeholders_are_rejected_even_in_debug(self):
        for placeholder in KNOWN_PLACEHOLDER_KEYS:
            for variant in (placeholder, placeholder.upper(), f'  {placeholder} ',
                            f'"{placeholder}"', f"'{placeholder}'"):
                with self.subTest(variant=variant):
                    with self.assertRaises(ImproperlyConfigured):
                        validate_secret_key(variant, debug=True)

    def test_published_example_placeholder_is_covered(self):
        # The value .env.example shipped before W0; local .env files copied
        # from it still carry it.
        self.assertIn('your-secret-key', KNOWN_PLACEHOLDER_KEYS)

    def test_retired_ci_key_is_rejected_everywhere(self):
        for debug in (True, False):
            with self.subTest(debug=debug), self.assertRaises(ImproperlyConfigured):
                validate_secret_key(RETIRED_CI_KEY, debug)

    def test_ci_workflows_hold_no_fixed_secret_key(self):
        workflows = BASE_DIR / '.github' / 'workflows'
        if not workflows.is_dir():
            self.skipTest('.github is not in this tree')
        for path in workflows.glob('*.y*ml'):
            text = path.read_text(encoding='utf-8')
            with self.subTest(workflow=path.name):
                self.assertNotIn(RETIRED_CI_KEY, text)
                for match in re.finditer(r'^\s*SECRET_KEY:\s*(.*)$', text, re.M):
                    self.assertRegex(match.group(1), r'^\$\{\{\s*secrets\.', 'literal SECRET_KEY in CI')
        text = (workflows / 'security.yml').read_text(encoding='utf-8')
        self.assertIn('echo "::add-mask::$key"', text)
        self.assertIn('echo "SECRET_KEY=$key" >> "$GITHUB_ENV"', text)

    def test_weak_keys_are_rejected_without_debug(self):
        for key in ('short-but-not-a-placeholder', 'a' * 60, 'django-insecure-' + 'x1Y2z3' * 10):
            with self.subTest(key=key[:20]):
                with self.assertRaises(ImproperlyConfigured):
                    validate_secret_key(key, debug=False)

    def test_short_non_placeholder_key_is_allowed_in_debug(self):
        validate_secret_key('short-but-not-a-placeholder', debug=True)

    def test_strong_key_is_accepted(self):
        for debug in (True, False):
            validate_secret_key(STRONG_KEY, debug)

    def test_error_never_contains_the_key(self):
        key = 'z9-unique-marker-' + 'q' * 10
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validate_secret_key(key, debug=False)
        self.assertNotIn(key, str(ctx.exception))

    def test_running_settings_key_passes_the_guard(self):
        validate_secret_key(settings.SECRET_KEY, settings.DEBUG)

    def test_settings_refuse_to_load_with_placeholder_key(self):
        """End to end: settings.py itself calls the guard at import."""
        result = load_settings_in_subprocess(SECRET_KEY='your-secret-key', DEBUG='True')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ImproperlyConfigured', result.stderr)
        self.assertIn('published placeholder', result.stderr)

    def test_env_example_ships_no_usable_secret_key(self):
        env = dotenv_values('.env.example')
        with self.assertRaises(ImproperlyConfigured):
            validate_secret_key(env.get('SECRET_KEY', ''), debug=True)
        self.assertEqual(env.get('SECRET_KEY_FALLBACKS'), '')


class TM12SecretKeyFallbackTests(SimpleTestCase):

    def test_placeholder_fallback_is_rejected_even_in_debug(self):
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validate_secret_key_fallbacks([OTHER_STRONG_KEY, 'your-secret-key'], debug=True)
        self.assertIn('SECRET_KEY_FALLBACKS entry 2', str(ctx.exception))
        self.assertNotIn(OTHER_STRONG_KEY, str(ctx.exception))

    def test_weak_fallback_is_rejected_without_debug(self):
        with self.assertRaises(ImproperlyConfigured):
            validate_secret_key_fallbacks(['short-old-key'], debug=False)

    def test_strong_fallbacks_and_none_are_accepted(self):
        for fallbacks in ([], None, [OTHER_STRONG_KEY]):
            validate_secret_key_fallbacks(fallbacks, debug=False)

    def test_running_settings_retain_no_placeholder_fallback(self):
        normalized = {key.strip().strip('\'"').lower() for key in settings.SECRET_KEY_FALLBACKS}
        self.assertFalse(normalized & KNOWN_PLACEHOLDER_KEYS)
        validate_secret_key_fallbacks(settings.SECRET_KEY_FALLBACKS, settings.DEBUG)

    def test_settings_refuse_to_load_with_placeholder_fallback(self):
        result = load_settings_in_subprocess(
            SECRET_KEY=STRONG_KEY, DEBUG='False', SECRET_KEY_FALLBACKS='your-secret-key',
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SECRET_KEY_FALLBACKS entry 1', result.stderr)

    def test_settings_parse_fallbacks_without_truncating_at_hash(self):
        # decouple's Csv (shlex) would cut OTHER_STRONG_KEY at its '#'.
        result = load_settings_in_subprocess(
            SECRET_KEY=STRONG_KEY, DEBUG='False',
            SECRET_KEY_FALLBACKS=f' {OTHER_STRONG_KEY} , {STRONG_KEY[::-1]} ',
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertEqual(result.stdout.split(), ['2', f'[{len(OTHER_STRONG_KEY)},', f'{len(STRONG_KEY)}]'])


class TM12SecretFileHygieneTests(SimpleTestCase):

    def test_env_variants_are_kept_out_of_the_image(self):
        lines = ignore_lines('.dockerignore')
        # Root-anchored and nested forms: .dockerignore matches from the
        # context root, so '.env' alone misses config/.env.
        for pattern in ('.env', '.env.*', '**/.env', '**/.env.*', '!.env.example', '.secrets/'):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, lines)

    def test_env_variants_are_ignored_by_git(self):
        # .dockerignore leaves .gitignore out of the image; the isolated test
        # run mounts it read-only so this runs there too.
        if not (BASE_DIR / '.gitignore').exists():
            self.skipTest('.gitignore is not in this tree')
        lines = ignore_lines('.gitignore')
        for pattern in ('.env', '.env.*', '!.env.example', '.secrets/'):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, lines)

    def test_dev_git_directory_is_read_only(self):
        for name in APP_SERVICES:
            with self.subTest(service=name):
                self.assertIn('./.git:/app/.git:ro', services(DEV_FILE)[name]['volumes'])

    def test_dev_source_mounts_hide_the_secrets_directory(self):
        # `.:/app` would otherwise show every service's secrets to each app
        # container; a tmpfs over /app/.secrets masks the host directory.
        mounted = [name for name, s in services(DEV_FILE).items() if '.:/app' in (s.get('volumes') or [])]
        self.assertEqual(sorted(mounted), sorted(APP_SERVICES))
        for name in mounted:
            with self.subTest(service=name):
                tmpfs = [str(t) for t in services(DEV_FILE)[name].get('tmpfs') or []]
                self.assertTrue([t for t in tmpfs if t.split(':')[0] == '/app/.secrets'])


class TM12ComposeSecretTests(SimpleTestCase):
    """Credentials reach containers as files under /run/secrets, each only
    where it is needed: never as environment values or build arguments."""

    SENSITIVE = re.compile(r'PASSWORD|SECRET|TOKEN|API_KEY', re.I)

    def test_secrets_are_local_files_in_the_ignored_directory(self):
        declared = load_compose(BASE_FILE)['secrets']
        self.assertEqual(set(declared), set().union(*SERVICE_SECRETS.values()))
        for name, spec in declared.items():
            with self.subTest(secret=name):
                self.assertEqual(spec, {'file': f'./.secrets/{name}'})

    def test_each_service_gets_only_the_secrets_it_needs(self):
        self.assertEqual(set(services(BASE_FILE)), set(SERVICE_SECRETS))
        for name, expected in SERVICE_SECRETS.items():
            with self.subTest(service=name):
                self.assertEqual(service_secret_names(BASE_FILE, name), expected)
        for file in (DEV_FILE, PROD_FILE):
            for name, service in services(file).items():
                with self.subTest(file=file, service=name):
                    self.assertFalse(service.get('secrets'), 'overrides must not widen secrets')

    def test_no_credential_is_set_as_an_environment_value(self):
        # A key without a value (None) passes on what the operator put in
        # .env; which service gets which is in test_stage12e_deploy. An empty
        # value ("") is no credential either: it keeps one in .env out.
        for file in COMPOSE_FILES:
            for name, service in services(file).items():
                for key, value in environment(file, name).items():
                    if self.SENSITIVE.search(key) and value not in (None, ''):
                        with self.subTest(file=file, service=name, key=key):
                            self.assertTrue(key.endswith('_FILE'), 'use a *_FILE secret')
                            self.assertTrue(str(value).startswith('/run/secrets/'))
                build = service.get('build')
                if isinstance(build, dict):
                    with self.subTest(file=file, service=name, build='args'):
                        self.assertFalse([a for a in build.get('args') or {} if self.SENSITIVE.search(str(a))])

    def test_secret_files_named_in_environment_are_mounted(self):
        for name in services(BASE_FILE):
            mounted = service_secret_names(BASE_FILE, name)
            for key, value in environment(BASE_FILE, name).items():
                if str(value).startswith('/run/secrets/'):
                    with self.subTest(service=name, key=key):
                        self.assertIn(str(value).rsplit('/', 1)[1], mounted)

    def test_redis_urls_carry_no_credentials(self):
        for file in COMPOSE_FILES:
            for name in services(file):
                with self.subTest(file=file, service=name):
                    self.assertNotIn('@', str(environment(file, name).get('REDIS_URL', '')))
        self.assertNotIn('@', dotenv_values('.env.example').get('REDIS_URL', ''))

    def test_env_example_ships_no_database_password(self):
        env = dotenv_values('.env.example')
        self.assertEqual(env.get('DB_PASSWORD'), '')
        self.assertNotIn('POSTGRES_PASSWORD', env)

    def test_settings_read_the_database_password_from_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            pw_file = Path(tmp) / 'db'
            pw_file.write_text('  from-file-pw\n', encoding='utf-8')
            result = load_settings_in_subprocess(
                "import config.settings as s; print(s.DATABASES['default']['PASSWORD'] == 'from-file-pw')",
                DB_PASSWORD='from-env-pw', DB_PASSWORD_FILE=str(pw_file),
            )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertEqual(result.stdout.strip().splitlines()[-1], 'True')

    @staticmethod
    def load_secrets_init():
        spec = importlib.util.spec_from_file_location('w0_init_local_secrets', BASE_DIR / SECRETS_INIT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def run_secrets_init(module, target, *args):
        out = io.StringIO()
        code = 0
        with mock.patch.object(module, 'SECRETS_DIR', target), \
                mock.patch.object(sys, 'argv', [SECRETS_INIT, *args]), \
                contextlib.redirect_stdout(out):
            try:
                module.main()
            except SystemExit as exit_:
                code = exit_.code
        return out.getvalue(), code

    def test_bootstrap_script_creates_exactly_the_declared_secrets(self):
        self.assertEqual(set(self.load_secrets_init().NAMES), set(load_compose(BASE_FILE)['secrets']))

    def test_bootstrap_creates_strong_secrets_without_printing_them(self):
        module = self.load_secrets_init()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / '.secrets'
            _, code = self.run_secrets_init(module, target, '--check')
            self.assertTrue(code, '--check must fail while secrets are missing')
            self.assertFalse(target.exists(), '--check must create nothing')

            output, code = self.run_secrets_init(module, target)
            self.assertFalse(code)
            values = {name: (target / name).read_text(encoding='ascii') for name in module.NAMES}
            self.assertEqual(len(set(values.values())), len(module.NAMES), 'values must be unique')
            for name, value in values.items():
                with self.subTest(secret=name):
                    self.assertGreaterEqual(len(value), 43)
                    self.assertNotIn('\n', value)
                    self.assertNotIn(value, output)
            if os.name == 'posix':
                self.assertEqual(target.stat().st_mode & 0o777, 0o700)

            # Re-running never overwrites an existing secret.
            output, code = self.run_secrets_init(module, target)
            self.assertFalse(code)
            self.assertEqual({n: (target / n).read_text(encoding='ascii') for n in module.NAMES}, values)
            self.assertNotIn('created', output)


class TM12DatabaseRoleTests(SimpleTestCase):
    """The running app uses a DML-only role; schema changes run in the
    one-shot `migrate` service as a separate non-superuser owner role."""

    def test_app_services_use_the_dml_only_role(self):
        for name in ('web', 'worker'):
            env = environment(BASE_FILE, name)
            with self.subTest(service=name):
                self.assertEqual(env['DB_USER'], APP_DB_ROLE)
                self.assertEqual(env['DB_PASSWORD_FILE'], '/run/secrets/postgres_app_password')
                self.assertEqual(str(env['DJANGO_MIGRATE']), '0')

    def test_migrations_run_once_as_the_migrator_role(self):
        env = environment(BASE_FILE, 'migrate')
        self.assertEqual(env['DB_USER'], MIGRATOR_DB_ROLE)
        self.assertEqual(env['DB_PASSWORD_FILE'], '/run/secrets/postgres_migrator_password')
        self.assertEqual(str(env['DJANGO_MIGRATE']), '1')
        for name in ('web', 'worker'):
            with self.subTest(service=name):
                self.assertEqual(services(BASE_FILE)[name]['depends_on']['migrate'],
                                 {'condition': 'service_completed_successfully'})

    def test_superuser_password_is_only_given_to_postgres(self):
        holders = [name for name in services(BASE_FILE)
                   if 'postgres_admin_password' in service_secret_names(BASE_FILE, name)]
        self.assertEqual(holders, ['postgres'])
        env = environment(BASE_FILE, 'postgres')
        self.assertEqual(env['POSTGRES_PASSWORD_FILE'], '/run/secrets/postgres_admin_password')
        self.assertNotIn('POSTGRES_PASSWORD', env)
        self.assertEqual((env['FH_MIGRATOR_ROLE'], env['FH_APP_ROLE']), (MIGRATOR_DB_ROLE, APP_DB_ROLE))

    def test_entrypoint_migrates_only_when_asked(self):
        text = read_text('docker/entrypoint.sh')
        self.assertIn('if [ "${DJANGO_MIGRATE:-1}" = "1" ]', text)
        self.assertIn('DB_PASSWORD_FILE', text)

    def test_init_script_creates_unprivileged_roles(self):
        self.assertIn('./docker/postgres/initdb:/docker-entrypoint-initdb.d:ro',
                      services(BASE_FILE)['postgres']['volumes'])
        creates = re.findall(r'^CREATE ROLE .+$', read_text(DB_ROLES_INIT), re.M)
        self.assertEqual(len(creates), 2)
        for line in creates:
            with self.subTest(line=line[:30]):
                for attribute in ('NOSUPERUSER', 'NOCREATEDB', 'NOCREATEROLE', 'NOREPLICATION', 'NOBYPASSRLS'):
                    self.assertIn(attribute, line)
                self.assertRegex(line, r"PASSWORD :'\w+_pw';$")   # psql variable, not a literal

    def test_init_script_grants_least_privilege(self):
        text = read_text(DB_ROLES_INIT)
        for statement in (
            'REVOKE ALL ON DATABASE :"db" FROM PUBLIC;',
            'REVOKE ALL ON SCHEMA public FROM PUBLIC;',
            'GRANT USAGE, CREATE ON SCHEMA public TO :"migrator";',
            'GRANT USAGE ON SCHEMA public TO :"app";',
            'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app";',
            'GRANT USAGE, SELECT ON SEQUENCES TO :"app";',
            'CREATE EXTENSION IF NOT EXISTS vector;',
        ):
            with self.subTest(statement=statement):
                self.assertIn(statement, text)
        app_grants = re.findall(r'GRANT ([^;]*?) TO :"app"', text)
        for grant in app_grants:
            with self.subTest(grant=grant):
                self.assertNotRegex(grant.split(' ON ')[0], r'(?i)\b(ALL|CREATE|TRUNCATE|REFERENCES|TRIGGER)\b')
        self.assertNotRegex(text, r'(?<!NO)SUPERUSER')

    def test_init_script_keeps_passwords_out_of_arguments_and_logs(self):
        text = read_text(DB_ROLES_INIT)
        self.assertIn('\\set migrator_pw `cat /run/secrets/postgres_migrator_password`', text)
        self.assertIn('\\set app_pw `cat /run/secrets/postgres_app_password`', text)
        self.assertIn("SET log_statement = 'none';", text)
        self.assertIn("<<'SQL'", text)        # quoted heredoc: the shell expands nothing
        self.assertNotIn('\r', text)


# ---------------------------------------------------------------------------
# Assistant shipped configuration (supporting checks, not TM-17)
# ---------------------------------------------------------------------------

class AssistantShippedConfigurationTests(SimpleTestCase):

    def test_env_example_ships_the_assistant_in_its_safe_state(self):
        env = dotenv_values('.env.example')
        self.assertEqual(env['ASSISTANT_ENABLED'], 'False')
        self.assertEqual(env['ASSISTANT_STAFF_ONLY'], 'True')
        self.assertEqual(env['ASSISTANT_ALLOW_LOADTEST_MODEL'], 'False')
        self.assertEqual(env['ASSISTANT_MODEL'], '')

    def test_env_example_ships_no_provider_secrets(self):
        env = dotenv_values('.env.example')
        for key, value in env.items():
            if key.endswith(('_API_KEY', '_TOKEN', '_PASSWORD')) and key not in ('DB_PASSWORD', 'POSTGRES_PASSWORD'):
                with self.subTest(key=key):
                    self.assertEqual(value, '')

    @override_settings(ASSISTANT_ENABLED=True, ASSISTANT_MODEL='')
    def test_enabled_without_a_model_is_an_error(self):
        self.assertIn('assistant.E003', [e.id for e in check_embedding_settings(None)])

    @override_settings(ASSISTANT_ENABLED=True, ASSISTANT_MODEL='no-provider-prefix')
    def test_enabled_with_an_unprefixed_model_is_an_error(self):
        self.assertIn('assistant.E003', [e.id for e in check_embedding_settings(None)])
