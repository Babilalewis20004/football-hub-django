"""Startup validation for SECRET_KEY.

Imported by config/settings.py, so a missing or publicly known key stops the
process before it serves a request, under every entry point (runserver,
daphne, rqworker, migrate, tests).

A known key lets anyone forge what Django signs with it: signed cookies,
password-reset tokens and anything built on django.core.signing.
"""
from django.core.exceptions import ImproperlyConfigured

# Values published in this repository (.env.example and CI, now and
# historically) and common copy-paste placeholders. Stored lower-case and
# compared case-insensitively.
KNOWN_PLACEHOLDER_KEYS = frozenset({
    'your-secret-key',
    'your_secret_key',
    'secret',
    'secret-key',
    'secret_key',
    'changeme',
    'change-me',
    'replace-me',
    'django-insecure',
    # Fixed CI key once committed in .github/workflows/security.yml (CI now
    # generates a random key per run). Public, so never acceptable.
    'ci-only-dummy-key-never-used-in-production-8mp3qr7vn2wl9xj4ht6yb1cf5dq0sa',
})

# Django's own deploy check (security.W009) uses the same thresholds.
MIN_LENGTH = 50
MIN_UNIQUE_CHARACTERS = 5

GENERATE_HINT = (
    'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(50))" '
    'and put it in .env as SECRET_KEY=... (The hardened Docker start takes it from a file instead: run '
    'python docker/init_local_secrets.py and add -f docker-compose.secrets.yml -f docker-compose.tls.yml '
    'to the start command.)'
)


def _normalize(key):
    """The key as compared: whitespace and one pair of matching surrounding
    quotes removed. python-decouple already unquotes .env values, but a raw
    environment variable (docker run -e, a CI secret) can carry them."""
    value = (key or '').strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in '\'"':
        value = value[1:-1].strip()
    return value


def validate_secret_key(key, debug, *, name='SECRET_KEY'):
    """Raise ImproperlyConfigured if `key` is unusable.

    Always rejected: empty or a known placeholder. Also rejected when DEBUG is
    off (production posture): shorter than MIN_LENGTH characters or fewer
    than MIN_UNIQUE_CHARACTERS distinct characters, or Django's generated
    'django-insecure-' development key. The error never includes the key.
    """
    normalized = _normalize(key)

    if not normalized:
        raise ImproperlyConfigured(f'{name} is empty. {GENERATE_HINT}')

    if normalized.lower() in KNOWN_PLACEHOLDER_KEYS:
        raise ImproperlyConfigured(
            f'{name} is a published placeholder value, so anyone can forge '
            f'signed data for this site. {GENERATE_HINT}'
        )

    if debug:
        return

    if normalized.startswith('django-insecure-'):
        raise ImproperlyConfigured(
            f"{name} is Django's 'django-insecure-' development key, which must "
            f'not be used with DEBUG=False. {GENERATE_HINT}'
        )
    if len(normalized) < MIN_LENGTH or len(set(normalized)) < MIN_UNIQUE_CHARACTERS:
        raise ImproperlyConfigured(
            f'{name} is too weak for DEBUG=False: it needs at least {MIN_LENGTH} '
            f'characters and {MIN_UNIQUE_CHARACTERS} distinct characters. {GENERATE_HINT}'
        )


def validate_secret_key_fallbacks(fallbacks, debug):
    """Apply the same rules to every SECRET_KEY_FALLBACKS entry.

    Django still verifies signatures made with a fallback key, so a
    placeholder kept here during a rotation would leave the site as forgeable
    as if it were still the primary key.
    """
    for position, key in enumerate(fallbacks or [], start=1):
        validate_secret_key(key, debug, name=f'SECRET_KEY_FALLBACKS entry {position}')
