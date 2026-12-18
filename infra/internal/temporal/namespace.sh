#!/bin/sh
# FTF-0801-P1 -- one-shot: the Factory's Temporal namespace `sovra`, created once (idempotent: an
# existing namespace is left as it is). Runs in the pinned admin-tools image with its own client
# certificate (CN sovra-temporal-admin), the only use of that certificate.
set -eu
tls="--address temporal:7233 --tls-ca-path /etc/sovra/temporal-admin/ca.pem \
--tls-cert-path /etc/sovra/temporal-admin/client.pem \
--tls-key-path /etc/sovra/temporal-admin/client.key --tls-server-name temporal"
# shellcheck disable=SC2086 # $tls is a fixed list of options naming fixed paths
if temporal operator namespace describe --namespace sovra $tls >/dev/null 2>&1; then
	echo "temporal namespace sovra already present"
	exit 0
fi
# shellcheck disable=SC2086
temporal operator namespace create --namespace sovra --retention 72h $tls
echo "temporal namespace sovra created"
