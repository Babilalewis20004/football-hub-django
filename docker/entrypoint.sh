#!/bin/sh
# Container startup sequence for the Django/Daphne image.
#
# Runs on every container start (dev and prod alike): wait for Postgres,
# apply migrations unless DJANGO_MIGRATE=0, optionally collect static files,
# then hand off to whatever command was given (daphne by default,
# `manage.py runserver` in the dev override, `pytest` for test runs, etc.).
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

for attempt in range(1, 31):
    try:
        conn = psycopg2.connect(
            dbname=name, user=user, password=password, host=host, port=port,
            connect_timeout=3,
        )
        conn.close()
        print("entrypoint: database is accepting connections.")
        break
    except psycopg2.OperationalError as exc:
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

# Skipped in the dev override (DJANGO_COLLECTSTATIC=0): with DEBUG=True,
# django.contrib.staticfiles serves STATICFILES_DIRS directly, so a
# collectstatic pass just slows down container start for no benefit.
if [ "${DJANGO_COLLECTSTATIC:-1}" = "1" ]; then
    echo "entrypoint: collecting static files..."
    python manage.py collectstatic --noinput
fi

# Before anything serves requests or runs jobs: configuration, migrations and
# MFA keys must fit together (core/management/commands/preflight.py). Other
# commands (management commands, tests) run without it, so a problem can be
# inspected and fixed from the same image.
case "${*:-serve}" in
    serve|*rqworker*|*runserver*|*daphne*)
        echo "entrypoint: preflight..."
        python manage.py preflight
        ;;
esac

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
