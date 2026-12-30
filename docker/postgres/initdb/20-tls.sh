#!/bin/sh
# Encrypted database connections on the internal network. The postgres image
# runs this once, when it initialises an empty data directory, like
# 10-football-hub-roles.sh. On a cluster that is older than this script:
#
#   docker compose exec -u postgres postgres sh /docker-entrypoint-initdb.d/20-tls.sh
#   docker compose restart postgres
#
# The key is made here, for this cluster only, and never leaves the data
# directory. Clients use TLS when the server offers it (libpq's default,
# "prefer"); the hardened start insists on it (DB_SSLMODE=require). The
# certificate is self-signed and the clients do not check it: this keeps the
# traffic from being read, it does not prove which server answered.
#
# In a subshell, because the image sources scripts that are not executable.
(
    set -eu
    cd "$PGDATA"
    if [ ! -s server.key ] || [ ! -s server.crt ]; then
        umask 077
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -sha256 -days 3650 \
            -subj "/CN=postgres" -keyout server.key.new -out server.crt.new 2>/dev/null
        mv server.key.new server.key
        mv server.crt.new server.crt
    fi
    psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
        -c "ALTER SYSTEM SET ssl = 'on'"
)
