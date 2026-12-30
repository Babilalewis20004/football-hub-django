"""Create and look after the local Compose secrets in ./.secrets (TM-11, TM-12).

    python docker/init_local_secrets.py                  create any missing secret
    python docker/init_local_secrets.py --check          report missing or unusable ones; change nothing
    python docker/init_local_secrets.py --rotate NAME    replace one service password
    python docker/init_local_secrets.py --add-mfa-key seed|pepper ID
                                                         append an authenticator key (first step of a rotation)

Each password is a fresh random value (secrets.token_urlsafe(32), URL-safe
so it can sit in a Redis URL) written without a trailing newline. Existing
files are never overwritten except by --rotate, and no value is ever printed.

docker-compose.yml mounts each file only into the services that need it, at
/run/secrets/<name>. `.secrets/` is ignored by git and by Docker builds.

Permissions: the directory is owner-only (0700). The files are 0644 so the
non-root users inside the containers (postgres, redis, appuser) can read
their bind-mounted copy; the directory mode is what keeps other host users
out. On Windows the files inherit the folder's access list: keep the project
under your own user profile.

After --rotate: a container keeps the value it started with, and PostgreSQL
keeps the role's old password until it is changed there. docs/docker.md,
"Rotating a password", has the remaining steps. The authenticator keys are
never replaced, only added to (docs/security/mfa-key-management.md).
"""
import argparse
import base64
import binascii
import os
import re
import secrets
import sys
from pathlib import Path

SECRETS_DIR = Path(__file__).resolve().parent.parent / '.secrets'


def _mfa_key(key_id):
    return f'{key_id}:{base64.b64encode(secrets.token_bytes(32)).decode("ascii")}'


PASSWORDS = (
    'postgres_admin_password',      # superuser; postgres container initialisation only
    'postgres_migrator_password',   # schema owner; the `migrate` and `ops` services
    'postgres_app_password',        # DML-only role; web and worker
    'redis_channels_password',      # ACL user fh_channels; web
    'redis_cache_password',         # ACL user fh_cache; web and worker
    'redis_rq_password',            # ACL user fh_rq; web and worker
    'redis_ops_password',           # ACL user fh_ops; redis healthcheck only
)

# users.mfa_secrets keyrings, web and `ops`: lines of "<id>:<base64 of 32
# bytes>". A seed key id is 1 to 8 letters or digits, a pepper id one
# lower-case letter or digit.
MFA_KEYS = {
    'mfa_seed_keys': ('seed', 'k1', re.compile(r'[A-Za-z0-9]{1,8}')),
    'mfa_code_peppers': ('pepper', 'a', re.compile(r'[a-z0-9]')),
}

# Declared in docker-compose.yml: every start needs these.
NAMES = PASSWORDS + tuple(MFA_KEYS)

# Used only by the hardened start (docker-compose.secrets.yml). Created
# alongside the others; `--check` reports it separately because the local
# stack takes SECRET_KEY from .env.
OPTIONAL_NAMES = ('django_secret_key',)


def _new_value(name):
    if name in MFA_KEYS:
        return _mfa_key(MFA_KEYS[name][1])
    return secrets.token_urlsafe(50 if name in OPTIONAL_NAMES else 32)


def _problem(name, path):
    """What makes the file unusable, or None. Never quotes its content."""
    try:
        text = path.read_text(encoding='ascii')
    except (UnicodeDecodeError, OSError) as exc:
        return f'cannot be read ({type(exc).__name__})'
    if name in MFA_KEYS:
        ids = set()
        for line in filter(None, (line.strip() for line in text.splitlines())):
            key_id, _, encoded = line.partition(':')
            try:
                size = len(base64.b64decode(encoded, validate=True))
            except (binascii.Error, ValueError):
                size = 0
            if not MFA_KEYS[name][2].fullmatch(key_id) or size != 32:
                return 'has a line that is not "<id>:<base64 of 32 bytes>"'
            if key_id in ids:
                return f'has two keys with the id {key_id}'
            ids.add(key_id)
        return None if ids else 'is empty'
    if text != text.strip() or any(ch.isspace() for ch in text):
        return 'contains white space (a line break added by an editor?)'
    if len(text) < (50 if name in OPTIONAL_NAMES else 32):
        return 'is too short to be a generated value; replace it (--rotate)'
    return None


def _write(path, value, flags):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | flags, 0o644)
    with os.fdopen(fd, 'w', encoding='ascii', newline='') as fh:
        fh.write(value)


def rotate(name):
    path = SECRETS_DIR / name
    if not path.exists():
        sys.exit(f'{name} does not exist yet: run this script without arguments')
    fresh = path.with_name(f'{name}.new')
    fresh.unlink(missing_ok=True)
    _write(fresh, _new_value(name), os.O_EXCL)
    os.replace(fresh, path)
    print(f'{name}: replaced. The services still use the old value: '
          'follow docs/docker.md, "Rotating a password".')


def add_mfa_key(kind, key_id):
    name, pattern = next((n, p) for n, (k, _, p) in MFA_KEYS.items() if k == kind)
    path = SECRETS_DIR / name
    if not pattern.fullmatch(key_id):
        sys.exit('bad id: seed ids are 1 to 8 letters or digits, pepper ids one lower-case letter or digit')
    if not path.exists():
        sys.exit(f'{name} does not exist yet: run this script without arguments')
    problem = _problem(name, path)
    if problem:
        sys.exit(f'{name} {problem}; nothing was changed')
    text = path.read_text(encoding='ascii')
    if any(line.partition(':')[0].strip() == key_id for line in text.splitlines()):
        sys.exit(f'{name} already has a key with the id {key_id}')
    _write(path, ('' if text.endswith('\n') else '\n') + _mfa_key(key_id), os.O_APPEND)
    print(f'{name}: added {key_id}. It is not in use yet: continue with '
          'docs/security/mfa-key-management.md, "Rotation".')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--check', action='store_true', help='report only; create nothing')
    action.add_argument('--rotate', metavar='NAME', choices=PASSWORDS, help='replace one service password')
    action.add_argument('--add-mfa-key', nargs=2, metavar=('KIND', 'ID'), help='append an authenticator key')
    args = parser.parse_args()

    if args.rotate:
        return rotate(args.rotate)
    if args.add_mfa_key:
        if args.add_mfa_key[0] not in ('seed', 'pepper'):
            parser.error('KIND is seed or pepper')
        return add_mfa_key(*args.add_mfa_key)

    if not args.check:
        SECRETS_DIR.mkdir(mode=0o700, exist_ok=True)
        try:
            os.chmod(SECRETS_DIR, 0o700)
        except OSError:
            pass

    missing, unusable = [], []
    for name in NAMES + OPTIONAL_NAMES:
        path = SECRETS_DIR / name
        note = ' (hardened start only: docker-compose.secrets.yml)' if name in OPTIONAL_NAMES else ''
        if path.exists() and path.stat().st_size > 0:
            problem = _problem(name, path)
            print(f'{name}: {"UNUSABLE, it " + problem if problem else "present"}{note}')
            if problem:
                unusable.append(name)
        elif args.check:
            print(f'{name}: {"missing" if note else "MISSING"}{note}')
            if not note:
                missing.append(name)
        else:
            path.unlink(missing_ok=True)  # only ever an empty file
            # O_EXCL: never replace a file that appeared in the meantime.
            _write(path, _new_value(name), os.O_EXCL)
            print(f'{name}: created{note}')

    if missing:
        sys.exit(f'{len(missing)} secret(s) missing: run python docker/init_local_secrets.py')
    if unusable:
        sys.exit(f'{len(unusable)} secret(s) unusable: {", ".join(unusable)}')


if __name__ == '__main__':
    main()
