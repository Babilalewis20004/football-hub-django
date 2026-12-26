"""W0 local deployment hardening: security regression tests.

These pin the hardened state of the SECRET_KEY guard and the shipped
configuration, so a later edit that reopens one of them fails CI instead of
passing silently.

  TM-12  Secrets lifecycle and operator privilege: SECRET_KEY and fallback
         validation, .env kept out of git and images.

TM-17 (assistant usage ledger) is an open W3 item with no W0 change. The
assistant tests at the end pin its shipped defaults; they are not TM-17.

No database access: every test here is a SimpleTestCase.
"""
import os
import subprocess
import sys
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from assistant.checks import check_embedding_settings
from config.secret_guard import (
    KNOWN_PLACEHOLDER_KEYS,
    validate_secret_key,
    validate_secret_key_fallbacks,
)

BASE_DIR = Path(settings.BASE_DIR)

STRONG_KEY = 'w0-test-' + 'aB3dE5gH7jK9mN1pQ2sT4vW6yZ8' * 2
OTHER_STRONG_KEY = 'w0-old-' + 'Zy8Xw7Vu6Ts5Rq4Po3Nm2Lk1Ji#' * 2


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
        for pattern in ('.env', '.env.*', '**/.env', '**/.env.*', '!.env.example'):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, lines)

    def test_env_variants_are_ignored_by_git(self):
        # .dockerignore leaves .gitignore out of the image; the isolated test
        # run mounts it read-only so this runs there too.
        if not (BASE_DIR / '.gitignore').exists():
            self.skipTest('.gitignore is not in this tree')
        lines = ignore_lines('.gitignore')
        for pattern in ('.env', '.env.*', '!.env.example'):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, lines)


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
