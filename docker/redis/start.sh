#!/bin/sh
# Redis with per-consumer ACL users (TM-11). Mounted read-only into the
# `redis` service; see docker-compose.yml.
#
#   sh start.sh               start redis-server (the service command)
#   sh start.sh healthcheck   authenticated PING as the ops user
#
# Each password is read from its Compose secret in /run/secrets, hashed to
# SHA-256 here, and handed to redis-server as configuration on stdin. No
# plaintext password ends up in a process argument list, a config file, the
# image or the logs. The `default` user (what an unauthenticated client gets)
# is switched off.
#
# Redis ACLs cannot be scoped to a logical database, so each user is scoped
# to its consumer's key prefix instead:
#   fh_channels  Django Channels layer   asgi*    (channels_redis default prefix)
#   fh_cache     Django cache            fh:*     (CACHES KEY_PREFIX)
#   fh_rq        django-rq job queue     rq:*     (pub/sub only on rq:pubsub:*)
#   fh_ops       healthcheck/operator    key names and metadata only, no values
# None of them gets @dangerous commands (FLUSH*, CONFIG, KEYS, DEBUG, ...),
# server-wide FUNCTION or SCRIPT FLUSH/KILL, or ACL changes.
set -eu

secret() {
    file="/run/secrets/$1"
    [ -s "$file" ] || { echo "start.sh: missing secret $1" >&2; exit 1; }
    tr -d '\r\n' < "$file"
}

sha256() { printf '%s' "$1" | sha256sum | cut -d' ' -f1; }

if [ "${1:-}" = "healthcheck" ]; then
    printf 'AUTH fh_ops %s\nPING\n' "$(secret redis_ops_password)" | redis-cli 2>/dev/null | grep -qx PONG
    exit $?
fi

channels_hash=$(sha256 "$(secret redis_channels_password)")
cache_hash=$(sha256 "$(secret redis_cache_password)")
rq_hash=$(sha256 "$(secret redis_rq_password)")
ops_hash=$(sha256 "$(secret redis_ops_password)")

# Common to the application users: connection handling, no admin commands.
# FUNCTION LOAD/DELETE/FLUSH sit in @write rather than @dangerous, so every
# user that gets @write also gets no_server_scripting.
base='-@all +@connection -@dangerous'
no_server_scripting='-function -script|flush -script|kill'

exec docker-entrypoint.sh redis-server - <<EOF
# fh_rq's pub/sub is limited to RQ's worker-command channels (rq:pubsub:<worker>,
# rq.command.PUBSUB_CHANNEL_TEMPLATE) - consolidated brief J; it was rq:*.
user default off resetkeys resetchannels -@all
user fh_channels on #${channels_hash} resetkeys ~asgi* resetchannels ${base} +@read +@write +@scripting +@transaction -@dangerous ${no_server_scripting}
user fh_cache on #${cache_hash} resetkeys ~fh:* resetchannels ${base} +@read +@write -@dangerous ${no_server_scripting}
user fh_rq on #${rq_hash} resetkeys ~rq:* resetchannels &rq:pubsub:* ${base} +@read +@write +@scripting +@transaction +@pubsub -@dangerous ${no_server_scripting} +info
user fh_ops on #${ops_hash} resetkeys ~* resetchannels -@all +ping +hello +select +info +dbsize +scan +type +ttl +llen +zcard +scard +hlen +bgsave +lastsave +acl|whoami +acl|log +client|setinfo
EOF
