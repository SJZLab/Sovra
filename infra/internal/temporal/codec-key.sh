#!/bin/sh
# FTF-0801-P1 (FTF-H027 C10; Control-plane ruling, option b) -- one-shot: the compact placement's
# Temporal payload-codec keyring. No Factory process reaches OpenBao in this placement (FTF-0803
# D198), so the key is file-held here, not in OpenBao (the production chart reads it from OpenBao
# KV). It is generated once, inside this container (no network), as
#   /key/keyring.json  {"active": "<id>", "keys": {"<id>": "<base64 of 32 random bytes>"}}
# owned by uid 10001 (the Temporal callers' user) and mode 0600, in a volume that only the Temporal
# callers mount (never Temporal itself). The key is never printed or logged. Existing material is
# kept (idempotent). Rotation: add a key under a new id to "keys", make it "active", and keep the
# old ids (decrypt only) until no open workflow needs them.
set -eu
K=/key/keyring.json
if [ -s "$K" ]; then
	# kept as it is, but its owner and mode are set again (a run that died before them leaves
	# the file root-owned, and the callers would refuse it)
	chown 10001:10001 "$K"
	chmod 600 "$K"
	echo "temporal codec keyring already present"
	exit 0
fi
umask 077
python3 - <<'PY'
import base64, json, os
path = "/key/keyring.json"
key_id = "compact-1"
doc = {"active": key_id, "keys": {key_id: base64.b64encode(os.urandom(32)).decode("ascii")}}
with open(path + ".tmp", "w", encoding="utf-8") as handle:
    json.dump(doc, handle)
os.replace(path + ".tmp", path)
PY
chown 10001:10001 "$K"
chmod 600 "$K"
echo "temporal codec keyring created"
