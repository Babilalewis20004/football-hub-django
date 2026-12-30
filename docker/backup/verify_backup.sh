#!/bin/sh
# Check the newest backup without the private key: recent, complete,
# undamaged and encrypted. For a daily schedule; exits non-zero on a problem.
#
#   docker/backup/verify_backup.sh [BACKUP_DIR] [MAX_AGE_HOURS]   (./backups, 26)
#
# It does not prove the backup restores: run restore_drill.sh for that.
set -eu

DIR="${1:-./backups}"
MAX_AGE_HOURS="${2:-26}"

newest="$(cd "$DIR" && ls SHA256SUMS-*Z 2>/dev/null | sort | tail -n 1)"
[ -n "$newest" ] || { echo "[verify] no backup in $DIR" >&2; exit 2; }
STAMP="${newest#SHA256SUMS-}"

oldest_allowed="$(date -u -d "-$MAX_AGE_HOURS hours" +%Y%m%dT%H%M%SZ)"
if [ "$(printf '%s\n%s\n' "$oldest_allowed" "$STAMP" | sort | head -n 1)" != "$oldest_allowed" ]; then
  echo "[verify] newest backup ($STAMP) is older than $MAX_AGE_HOURS h" >&2
  exit 3
fi
( cd "$DIR" && sha256sum -c "$newest" ) || { echo "[verify] checksum mismatch" >&2; exit 4; }
grep -q " [ *]db-$STAMP\.dump" "$DIR/$newest" || { echo "[verify] no database dump listed" >&2; exit 5; }
if [ ! -f "$DIR/db-$STAMP.dump.cms" ]; then
  echo "[verify] the database dump is NOT encrypted" >&2
  exit 6
fi
echo "[verify] backup $STAMP is recent, undamaged and encrypted"
