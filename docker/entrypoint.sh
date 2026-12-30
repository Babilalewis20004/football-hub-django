#!/bin/sh
# Container startup sequence for the Django/Daphne image.
#
# Runs on every container start (dev and prod alike): wait for Postgres,
# apply migrations unless DJANGO_MIGRATE=0, check that it is safe to serve,
# optionally collect static files, then hand off to whatever command was
# given (daphne by default, `manage.py runserver` in the dev override,
# `pytest` for test runs, etc.). Any step that fails stops the start.
#
# In Docker Compose the one-shot `migrate` service does the migrating with
# the schema-owner role, and web/worker set DJANGO_MIGRATE=0 because their
# app role has no DDL privileges. Elsewhere (a single container on a managed
# platform) the default, DJANGO_MIGRATE=1, keeps the old behaviour.
set -e

echo "entrypoint: waiting for database..."
python <<'PYEOF'
import os
import sys
import time

import psycopg2

host = os.environ.get("DB_HOST")
port = os.environ.get("DB_PORT")
name = os.environ.get("DB_NAME")
user = os.environ.get("DB_USER")
# DB_PASSWORD_FILE (a Compose secret) takes precedence, as in config/settings.py.
password_file = os.environ.get("DB_PASSWORD_FILE")
if password_file:
    with open(password_file, encoding="utf-8") as fh:
        password = fh.read().strip()
else:
    password = os.environ.get("DB_PASSWORD")

# Waiting does not help with these; say what does.
FATAL = {
    "does not support SSL": "DB_SSLMODE asks for an encrypted connection and this database offers none. "
                            "For a data volume from before the hardened start: docs/docker.md, "
                            '"Database encryption in transit".',
    "password authentication failed": "the database does not accept this role's password. "
                                      'See docs/docker.md, "Credentials".',
}

for attempt in range(1, 31):
    try:
        conn = psycopg2.connect(
            dbname=name, user=user, password=password, host=host, port=port,
            connect_timeout=3, sslmode=os.environ.get("DB_SSLMODE") or "prefer",
        )
        conn.close()
        print("entrypoint: database is accepting connections.")
        break
    except psycopg2.OperationalError as exc:
        for text, advice in FATAL.items():
            if text in str(exc):
                sys.exit(f"entrypoint: {advice}")
        print(f"entrypoint: database not ready yet ({attempt}/30): {exc}".strip())
        time.sleep(2)
else:
    sys.exit("entrypoint: database never became ready, giving up.")
PYEOF

if [ "${DJANGO_MIGRATE:-1}" = "1" ]; then
    echo "entrypoint: applying database migrations..."
    python manage.py migrate --noinput

    echo "entrypoint: setting up default roles..."
    python manage.py setup_roles

    echo "entrypoint: backfilling user roles..."
    python manage.py backfill_user_roles
else
    echo "entrypoint: DJANGO_MIGRATE=0, skipping migrations and role setup."
fi

# Before anything serves requests or runs jobs: configuration, migrations and
# MFA keys must fit together (core/management/commands/preflight.py). Other
# commands (management commands, tests) run without it, so a problem can be
# inspected and fixed from the same image.
case "${*:-serve}" in
    serve|*rqworker*|*runserver*|*daphne*|*gunicorn*)
        echo "entrypoint: preflight..."
        python manage.py preflight
        ;;
esac

# Skipped in the dev override (DJANGO_COLLECTSTATIC=0), where WhiteNoise
# serves the source directories (STATIC_FROM_SOURCE).
if [ "${DJANGO_COLLECTSTATIC:-1}" = "1" ]; then
    echo "entrypoint: collecting static files..."
    python manage.py collectstatic --noinput
fi

if [ "$#" -eq 0 ]; then
    # No command supplied (the normal production path): serve HTTP and
    # WebSocket traffic through Daphne. Honours $PORT for container
    # platforms that inject their own port (see docs/docker.md).
    # config.daphne_server is the `daphne` command with an access log that
    # masks one-time account-recovery tokens in request paths (W1-B-R1).
    echo "entrypoint: starting Daphne on port ${PORT:-8000}..."
    # WebSocket messages and frames are capped before the consumer sees them
    # (consolidated brief C; chat.consumers.MAX_FRAME_CHARS is the
    # application-level limit inside this).
    exec python -m config.daphne_server -b 0.0.0.0 -p "${PORT:-8000}" \
        --websocket-max-message-size "${WEBSOCKET_MAX_MESSAGE_BYTES:-65536}" \
        --websocket-max-frame-size "${WEBSOCKET_MAX_MESSAGE_BYTES:-65536}" \
        config.asgi:application
fi

exec "$@"
