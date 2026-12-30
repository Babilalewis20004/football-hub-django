#!/bin/sh
# Back up the PostgreSQL database and uploaded media of a running stack,
# encrypted.
#
#   BACKUP_RECIPIENT_CERT=/path/backup-cert.pem docker/backup/backup.sh [OUTPUT_DIR]
#   COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml" ...
#
# Writes to OUTPUT_DIR (default ./backups), with owner-only permissions:
#   db-<UTC stamp>.dump.cms        pg_dump custom format, encrypted
#   media-<UTC stamp>.tar.gz.cms   /app/media from the web container, encrypted
#   mfa-key-ids-<UTC stamp>.txt    ids (not keys) of the MFA keys the dump needs
#   SHA256SUMS-<UTC stamp>         checksums of the files above
#
# Encryption: CMS with AES-256-GCM to the public key in BACKUP_RECIPIENT_CERT
# (openssl cms). This host needs only the certificate; keep the private key
# offline and use it for restores. Data is encrypted as it is read: no
# plaintext dump is written to disk. How to make the pair:
# docs/security/operations-security.md, "Backups".
#
# Without a certificate the script refuses to run. BACKUP_ALLOW_PLAINTEXT=1
# overrides that for a throwaway test stack; the files then have no .cms suffix.
#
# The MFA key files are NOT in the backup, by design: keep them offline and
# apart from the dumps (docs/security/mfa-key-management.md).
#
# Checksums detect damage, not deliberate replacement by someone who can
# write to the backup store: copy SHA256SUMS to a separate place as well.
#
# Read-only for the stack: pg_dump takes a consistent snapshot without
# locking writers. Nothing is stopped or changed. A run that fails removes
# its own unfinished *.partial files; earlier backups are never touched. Only
# a run that is killed outright can leave one, encrypted like the rest.
set -eu

OUT="${1:-./backups}"
COMPOSE="${COMPOSE:-docker compose}"
CERT="${BACKUP_RECIPIENT_CERT:-}"
umask 077

if [ -n "$CERT" ]; then
  openssl x509 -in "$CERT" -noout -checkend 0 >/dev/null 2>&1 \
    || { echo "[backup] BACKUP_RECIPIENT_CERT is not a valid, unexpired certificate" >&2; exit 2; }
  SUFFIX=".cms"
elif [ "${BACKUP_ALLOW_PLAINTEXT:-0}" = "1" ]; then
  echo "[backup] WARNING: writing UNENCRYPTED backups (BACKUP_ALLOW_PLAINTEXT=1)" >&2
  SUFFIX=""
else
  echo "[backup] set BACKUP_RECIPIENT_CERT to the backup certificate; refusing to write plaintext" >&2
  exit 2
fi

mkdir -p "$OUT"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
# This run's unfinished files, by its own stamp.
trap 'rm -f "$OUT"/*"$STAMP"*.partial' EXIT
trap 'exit 130' HUP INT TERM

seal() {
  if [ -n "$CERT" ]; then
    openssl cms -encrypt -binary -stream -aes-256-gcm -outform DER -recip "$CERT"
  else
    cat
  fi
}

# store NAME COMMAND...: run COMMAND and encrypt its output into NAME. The
# status of a pipe is that of its last command, so COMMAND's own status is
# passed out on descriptor 3; the file gets its final name only if both
# sides succeeded.
store() {
  name="$1$SUFFIX"; shift
  if ! code="$( { { "$@"; echo "$?" >&3; } | seal > "$OUT/$name.partial"; } 3>&1 )" \
     || [ "$code" != "0" ] || [ ! -s "$OUT/$name.partial" ]; then
    echo "[backup] FAILED: $name" >&2
    exit 1
  fi
  mv "$OUT/$name.partial" "$OUT/$name"
  echo "[backup] wrote $OUT/$name"
}

# Inside the container: the image trusts local-socket connections from its
# own superuser, so no password crosses the command line.
store "db-$STAMP.dump" $COMPOSE exec -T postgres sh -c \
  'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --compress=6 --no-password'
files="db-$STAMP.dump$SUFFIX"

if $COMPOSE exec -T web test -d /app/media >/dev/null 2>&1; then
  store "media-$STAMP.tar.gz" $COMPOSE exec -T web tar -C /app -czf - media
  files="$files media-$STAMP.tar.gz$SUFFIX"
else
  echo "[backup] no /app/media in the web container; media skipped"
fi

$COMPOSE exec -T postgres sh -c 'exec psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA' \
  < "$(dirname "$0")/mfa_key_ids.sql" > "$OUT/mfa-key-ids-$STAMP.txt"
files="$files mfa-key-ids-$STAMP.txt"

( cd "$OUT" && sha256sum $files > "SHA256SUMS-$STAMP" )
echo "[backup] done: $OUT (stamp $STAMP)"
