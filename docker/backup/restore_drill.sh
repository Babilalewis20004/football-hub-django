#!/bin/sh
# Restore drill: prove a backup can be restored, and time it (RTO evidence).
#
#   docker/backup/restore_drill.sh BACKUP_DIR STAMP [--keep]
#
# Verifies the checksums, restores db-<STAMP>.dump into a NEW scratch
# database "<POSTGRES_DB>_restore_drill" on the same server, checks the
# migration table and the row counts of key tables, prints the elapsed
# time, and drops the scratch database again (unless --keep).
#
# It never writes to the live database: the target name is fixed and the
# script refuses to run if that database already exists. Restoring over a
# live database is a manual, owner-approved procedure (see
# docs/security/operations-security.md "Real restore").
set -eu

DIR="${1:?usage: restore_drill.sh BACKUP_DIR STAMP [--keep]}"
STAMP="${2:?usage: restore_drill.sh BACKUP_DIR STAMP [--keep]}"
KEEP="${3:-}"
COMPOSE="${COMPOSE:-docker compose}"
DUMP="$DIR/db-$STAMP.dump"

[ -f "$DUMP" ] || { echo "[drill] missing $DUMP" >&2; exit 2; }
( cd "$DIR" && sha256sum -c "SHA256SUMS-$STAMP" ) || { echo "[drill] checksum mismatch" >&2; exit 3; }

start="$(date +%s)"

target_exists="$($COMPOSE exec -T postgres sh -c \
  'psql -U "$POSTGRES_USER" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '"'"'${POSTGRES_DB}_restore_drill'"'"'"')"
if [ -n "$target_exists" ]; then
  echo "[drill] scratch database already exists; drop it first (refusing to overwrite anything)" >&2
  exit 4
fi

echo "[drill] restoring into <POSTGRES_DB>_restore_drill"
$COMPOSE exec -T postgres sh -c 'exec createdb -U "$POSTGRES_USER" "${POSTGRES_DB}_restore_drill"'
$COMPOSE exec -T postgres sh -c \
  'exec pg_restore -U "$POSTGRES_USER" -d "${POSTGRES_DB}_restore_drill" --exit-on-error --single-transaction' \
  < "$DUMP"

echo "[drill] verifying"
$COMPOSE exec -T postgres sh -c '
  db="${POSTGRES_DB}_restore_drill"
  q() { psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$db" -tAc "$1"; }
  echo "migrations=$(q "SELECT count(*) FROM django_migrations")"
  for t in users_customuser blog_post blog_comment users_accountsecurityevent assistant_usageevent; do
    echo "$t=$(q "SELECT count(*) FROM $t")"
  done
  echo "append_only_triggers=$(q "SELECT count(*) FROM pg_trigger WHERE tgname LIKE '"'"'fh_append_only_%'"'"'")"
'

if [ "$KEEP" != "--keep" ]; then
  $COMPOSE exec -T postgres sh -c 'exec dropdb -U "$POSTGRES_USER" "${POSTGRES_DB}_restore_drill"'
  echo "[drill] scratch database dropped"
fi
echo "[drill] restore + verify took $(( $(date +%s) - start ))s"
