#!/bin/sh
# FTF-R008-P2a2b -- Redis for Argilla's background jobs only (Section 79.1), the chart form of
# infra/internal/redis/start.sh: TLS only (the plaintext port is 0; the chart's certificate for
# `redis`), the default user off, and the single `argilla` user with a password from a Secret file
# and no administrative or dangerous commands beyond the CLIENT subcommands and INFO its RQ worker
# needs. Clients are not asked for a certificate (password authentication, over TLS).
# Usage: start.sh | start.sh health (the readiness probe, as the argilla user over TLS).
set -eu
pw=$(cat /run/secrets/sovra_redis_argilla)
[ -n "$pw" ] || { echo "secret sovra_redis_argilla is empty" >&2; exit 1; }
T=/etc/sovra/tls
if [ "${1:-}" = health ]; then
	REDISCLI_AUTH=$pw redis-cli --tls --cacert /etc/sovra/placement-ca/ca.crt --sni redis \
		-h 127.0.0.1 -p 6379 --user argilla --no-auth-warning ping | grep -q PONG
	exit $?
fi
umask 077
cat > /tmp/redis.conf <<CONF
bind 0.0.0.0
protected-mode yes
port 0
tls-port 6379
tls-cert-file $T/tls.crt
tls-key-file $T/tls.key
tls-ca-cert-file /etc/sovra/placement-ca/ca.crt
tls-auth-clients no
tls-protocols "TLSv1.2 TLSv1.3"
save ""
appendonly no
user default off
user argilla on >${pw} ~* &* +@all -@admin -@dangerous +client|list +client|setname +client|getname +client|id +info
CONF
exec redis-server /tmp/redis.conf
