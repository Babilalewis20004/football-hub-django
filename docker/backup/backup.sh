#!/bin/sh
# Back up the PostgreSQL database and uploaded media of a running stack.
#
#   docker/backup/backup.sh [OUTPUT_DIR]          (default: ./backups)
#   COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml" docker/backup/backup.sh
#
# Writes, with owner-only permissions (umask 077):
#   db-<UTC stamp>.dump          pg_dump custom format (schema, data, grants)
#   media-<UTC stamp>.tar.gz     /app/media from the web container, if present
#   SHA256SUMS-<UTC stamp>       checksums, verified by restore_drill.sh
#
# The dump contains personal data, password hashes and (sealed) MFA secrets:
# store it encrypted and off-host. The MFA keyring files (.secrets/
# mfa_seed_keys, mfa_code_peppers) are NOT in the dump by design: back them up
# separately and keep them apart from the dumps - sealed seeds cannot be
# opened without them, and a thief holding both could. See
# docs/security/operations-security.md.
#
# Read-only for the stack: pg_dump takes a consistent snapshot without
# locking writers; nothing is stopped, changed or deleted.
set -eu

OUT="${1:-./backups}"
COMPOSE="${COMPOSE:-docker compose}"
umask 077
mkdir -p "$OUT"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DB_FILE="db-$STAMP.dump"
MEDIA_FILE="media-$STAMP.tar.gz"

echo "[backup] database -> $OUT/$DB_FILE"
# Inside the container: the image trusts local-socket connections from its
# own superuser, so no password crosses the command line.
$COMPOSE exec -T postgres sh -c \
  'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --compress=6 --no-password' \
  > "$OUT/$DB_FILE.partial"
mv "$OUT/$DB_FILE.partial" "$OUT/$DB_FILE"

files="$DB_FILE"
if $COMPOSE exec -T web test -d /app/media >/dev/null 2>&1; then
  echo "[backup] media -> $OUT/$MEDIA_FILE"
  $COMPOSE exec -T web tar -C /app -czf - media > "$OUT/$MEDIA_FILE.partial"
  mv "$OUT/$MEDIA_FILE.partial" "$OUT/$MEDIA_FILE"
  files="$files $MEDIA_FILE"
else
  echo "[backup] no /app/media in the web container; media skipped"
fi

( cd "$OUT" && sha256sum $files > "SHA256SUMS-$STAMP" )
echo "[backup] done: $OUT (stamp $STAMP)"
