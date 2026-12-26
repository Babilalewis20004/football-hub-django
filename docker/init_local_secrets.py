"""Create the local Compose secrets in ./.secrets (TM-11, TM-12).

    python docker/init_local_secrets.py           create any missing secret
    python docker/init_local_secrets.py --check   list which exist; change nothing

Each secret is a fresh random value (secrets.token_urlsafe(32), URL-safe so
it can sit in a Redis URL) written without a trailing newline. Existing files
are never overwritten, and no value is ever printed.

docker-compose.yml mounts each file only into the services that need it, at
/run/secrets/<name>. `.secrets/` is ignored by git and by Docker builds.

Permissions: the directory is owner-only (0700). The files are 0644 so the
non-root users inside the containers (postgres, redis, appuser) can read
their bind-mounted copy; the directory mode is what keeps other host users
out.

Rotation: these are initial values. Postgres reads the postgres_* files only
when it initialises an empty data directory, so replacing a file later does
not change a password in an existing database (see docs/docker.md).
"""
import argparse
import os
import secrets
import sys
from pathlib import Path

SECRETS_DIR = Path(__file__).resolve().parent.parent / '.secrets'

NAMES = (
    'postgres_admin_password',      # superuser; postgres container initialisation only
    'postgres_migrator_password',   # schema owner; the one-shot `migrate` service
    'postgres_app_password',        # DML-only role; web and worker
    'redis_channels_password',      # ACL user fh_channels; web
    'redis_cache_password',         # ACL user fh_cache; web and worker
    'redis_rq_password',            # ACL user fh_rq; web and worker
    'redis_ops_password',           # ACL user fh_ops; redis healthcheck only
)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true', help='report only; create nothing')
    args = parser.parse_args()

    if not args.check:
        SECRETS_DIR.mkdir(mode=0o700, exist_ok=True)
        try:
            os.chmod(SECRETS_DIR, 0o700)
        except OSError:
            pass

    missing = []
    for name in NAMES:
        path = SECRETS_DIR / name
        if path.exists() and path.stat().st_size > 0:
            print(f'{name}: present')
            continue
        if args.check:
            print(f'{name}: MISSING')
            missing.append(name)
            continue
        # O_EXCL: never replace a file that appeared in the meantime.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, 'w', encoding='ascii', newline='') as fh:
            fh.write(secrets.token_urlsafe(32))
        print(f'{name}: created')

    if missing:
        sys.exit(f'{len(missing)} secret(s) missing: run python docker/init_local_secrets.py')


if __name__ == '__main__':
    main()
