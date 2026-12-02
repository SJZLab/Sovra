#!/bin/sh
# FTF-R008 -- Redis for Argilla's background jobs only (Section 79.1: it serves its owning component
# only). The default user is switched off; the single `argilla` user has a password from a Docker
# secret and no administrative or dangerous commands beyond the four CLIENT subcommands and INFO that
# its RQ worker needs (CLIENT LIST/SETNAME/GETNAME/ID). An unauthenticated client is refused.
set -eu
pw=$(cat /run/secrets/sovra_redis_argilla)
[ -n "$pw" ] || { echo "secret sovra_redis_argilla is empty" >&2; exit 1; }
# `health`: the compose health check, as the argilla user (the secret is read here, never
# written into the compose file; FTF-0803 refuses a shell substitution in a service definition).
if [ "${1:-}" = health ]; then
	REDISCLI_AUTH=$pw redis-cli --user argilla --no-auth-warning ping | grep -q PONG
	exit $?
fi
umask 077
cat > /tmp/redis.conf <<CONF
bind 0.0.0.0
protected-mode yes
user default off
user argilla on >${pw} ~* &* +@all -@admin -@dangerous +client|list +client|setname +client|getname +client|id +info
CONF
exec redis-server /tmp/redis.conf
