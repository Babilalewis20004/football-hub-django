#!/bin/sh
# Restore drill: prove a backup can be decrypted and restored, and time it
# (RTO evidence).
#
#   BACKUP_PRIVATE_KEY=/path/key.pem BACKUP_RECIPIENT_CERT=/path/cert.pem \
#     docker/backup/restore_drill.sh BACKUP_DIR STAMP [--keep]
#
# Verifies the checksums and the encryption's authentication tag, restores
# db-<STAMP>.dump.cms into a NEW scratch database
# "<POSTGRES_DB>_restore_drill" on the same server, checks the migration
# table, the row counts of key tables and the protective triggers, lists the
# MFA key ids the backup needs, prints the elapsed time, and drops the
# scratch database again (unless --keep).
#
# With MFA_SEED_KEYS_FILE and MFA_CODE_PEPPERS_FILE set to the key files held
# for this backup, it also fails if one of the needed keys is not in them.
#
# The decrypted dump is only ever piped, never written to a file.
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
HERE="$(dirname "$0")"

if [ -f "$DIR/db-$STAMP.dump.cms" ]; then
  : "${BACKUP_PRIVATE_KEY:?set BACKUP_PRIVATE_KEY to the offline backup key}"
  : "${BACKUP_RECIPIENT_CERT:?set BACKUP_RECIPIENT_CERT to the backup certificate}"
  open_dump() {
    openssl cms -decrypt -binary -inform DER -in "$DIR/db-$STAMP.dump.cms" \
      -recip "$BACKUP_RECIPIENT_CERT" -inkey "$BACKUP_PRIVATE_KEY"
  }
elif [ -f "$DIR/db-$STAMP.dump" ]; then
  echo "[drill] WARNING: this backup is not encrypted" >&2
  open_dump() { cat "$DIR/db-$STAMP.dump"; }
else
  echo "[drill] missing $DIR/db-$STAMP.dump.cms" >&2; exit 2
fi
( cd "$DIR" && sha256sum -c "SHA256SUMS-$STAMP" ) || { echo "[drill] checksum mismatch" >&2; exit 3; }

start="$(date +%s)"

# A first full pass, discarded: openssl writes output before it has verified
# the authentication tag, so only its exit status makes the data trustworthy.
open_dump > /dev/null \
  || { echo "[drill] decryption failed (wrong key or damaged file); nothing was restored" >&2; exit 5; }

target_exists="$($COMPOSE exec -T postgres sh -c \
  'psql -U "$POSTGRES_USER" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '"'"'${POSTGRES_DB}_restore_drill'"'"'"')"
if [ -n "$target_exists" ]; then
  echo "[drill] scratch database already exists; drop it first (refusing to overwrite anything)" >&2
  exit 4
fi

echo "[drill] restoring into <POSTGRES_DB>_restore_drill"
$COMPOSE exec -T postgres sh -c 'exec createdb -U "$POSTGRES_USER" "${POSTGRES_DB}_restore_drill"'
open_dump | $COMPOSE exec -T postgres sh -c \
  'exec pg_restore -U "$POSTGRES_USER" -d "${POSTGRES_DB}_restore_drill" --exit-on-error --single-transaction'

echo "[drill] verifying"
$COMPOSE exec -T postgres sh -c '
  db="${POSTGRES_DB}_restore_drill"
  q() { psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$db" -tAc "$1"; }
  echo "migrations=$(q "SELECT count(*) FROM django_migrations")"
  for t in users_customuser blog_post blog_comment users_accountsecurityevent assistant_usageevent; do
    echo "$t=$(q "SELECT count(*) FROM $t")"
  done
  echo "append_only_triggers=$(q "SELECT count(*) FROM pg_trigger WHERE tgname LIKE '"'"'fh_append_only_%'"'"'")"
  echo "protective_triggers=$(q "SELECT count(*) FROM pg_trigger WHERE tgname LIKE '"'"'fh_%'"'"'")"
' < /dev/null

status=0
needed="$($COMPOSE exec -T postgres sh -c \
  'exec psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "${POSTGRES_DB}_restore_drill" -tA' \
  < "$HERE/mfa_key_ids.sql" | tr -d '\r')"
for item in $needed; do
  id="${item#*:}"
  case "$item" in
    seed:*) file="${MFA_SEED_KEYS_FILE:-}" ;;
    *) file="${MFA_CODE_PEPPERS_FILE:-}" ;;
  esac
  if [ -z "$file" ]; then
    echo "mfa_key_needed=$item (not checked: no key file given)"
  elif grep -q "^$id:" "$file"; then
    echo "mfa_key_needed=$item (present)"
  else
    echo "mfa_key_needed=$item (MISSING from $(basename "$file"))" >&2
    status=6
  fi
done

if [ "$KEEP" != "--keep" ]; then
  $COMPOSE exec -T postgres sh -c 'exec dropdb -U "$POSTGRES_USER" "${POSTGRES_DB}_restore_drill"'
  echo "[drill] scratch database dropped"
fi
echo "[drill] restore + verify took $(( $(date +%s) - start ))s"
exit "$status"
