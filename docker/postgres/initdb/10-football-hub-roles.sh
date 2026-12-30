#!/bin/sh
# Least-privilege database roles (TM-12). The postgres image runs this once,
# when it initialises an empty data directory (docker-entrypoint-initdb.d),
# as the bootstrap superuser. It never runs against an existing cluster.
#
#   ${POSTGRES_USER}     superuser; used only here, at initialisation. Its
#                        password is removed at the end (W0-S2): from then on
#                        it can sign in only on the container's own socket
#                        (docker compose exec postgres psql), never over the
#                        network.
#   FH_MIGRATOR_ROLE     owns the schema: runs `migrate` (the one-shot
#                        `migrate` service). Not a superuser.
#   FH_APP_ROLE          the running app (web, worker): SELECT/INSERT/UPDATE/
#                        DELETE on tables and USAGE on sequences, through
#                        default privileges. No DDL.
#
# pgvector is not a trusted extension, so only a superuser can create it. It
# is created here; migration assistant.0001's CREATE EXTENSION IF NOT EXISTS
# then finds it present and needs no privilege.
#
# Passwords come from Compose secrets and are read by psql's backtick
# command, so they never appear in a process argument list.
set -eu
: "${FH_MIGRATOR_ROLE:?}" "${FH_APP_ROLE:?}"
for name in postgres_migrator_password postgres_app_password; do
    [ -s "/run/secrets/$name" ] || { echo "initdb: missing secret $name" >&2; exit 1; }
done

psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v migrator="$FH_MIGRATOR_ROLE" -v app="$FH_APP_ROLE" -v db="$POSTGRES_DB" <<'SQL'
\set migrator_pw `cat /run/secrets/postgres_migrator_password`
\set app_pw `cat /run/secrets/postgres_app_password`
SET log_statement = 'none';
CREATE ROLE :"migrator" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'migrator_pw';
CREATE ROLE :"app" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'app_pw';
\unset migrator_pw
\unset app_pw

REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO :"migrator", :"app";

CREATE EXTENSION IF NOT EXISTS vector;

REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO :"migrator";
GRANT USAGE ON SCHEMA public TO :"app";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator" IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migrator" IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO :"app";
ALTER ROLE CURRENT_USER PASSWORD NULL;
SQL
