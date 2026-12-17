#!/bin/sh
# FTF-R008-P3b -- OpenBao raft snapshots, run by the operator from the operator's own host.
# The same file is infra/internal/openbao/snapshot.sh (compact) and
# infra/internal/helm/files/openbao/snapshot.sh (chart); neither placement mounts or runs it.
#
#   snapshot.sh save
#   snapshot.sh restore <snapshot> [--restore-older <raft-index>]
#   snapshot.sh rebuild <snapshot> --cluster-id <id> [--restore-older <raft-index>]
#
# Which subcommand serves which incident (README.md, "OpenBao snapshots"):
#   save     routine backup of a running, unsealed cluster.
#   restore  ROLLBACK of the same running cluster (bad writes, deleted secrets). It never passes
#            -force: OpenBao itself refuses a snapshot sealed with other unseal keys (another
#            cluster) with HTTP 400, which this script reports as OTHER_CLUSTER.
#   rebuild  LOST STORAGE (the data volume or PVC is gone; OpenBao starts uninitialised). The only
#            path that passes -force, and only onto a fresh, empty cluster that it checks first.
#
# Secrets reach this script on stdin, never on a command line:
#   save, restore  line 1: an operator token (or BAO_TOKEN in this script's environment)
#   rebuild        line 1: the ORIGINAL cluster's unseal key(s), space-separated;
#                  line 2: empty, or the token of a fresh cluster the operator initialised itself.
# On an uninitialised target, rebuild initialises it with one throwaway key share inside the
# OpenBao container; that key and token live only in that process's memory, are never printed
# and never written anywhere, and are worthless once the snapshot replaces the keyring.
#
# Settings (environment):
#   SOVRA_BAO_EXEC       the command prefix that runs a command inside the OpenBao container with
#                        stdin attached, for example
#                        compact: docker compose -p sovra-internal -f infra/internal/compose.yaml exec -T openbao
#                        chart:   kubectl -n sovra exec -i openbao-0 --
#   SOVRA_BAO_ADDR       OpenBao as seen inside the container (default http://127.0.0.1:8200;
#                        chart: https://127.0.0.1:8200)
#   SOVRA_BAO_CACERT     the CA file inside the container (chart: /etc/sovra/placement-ca/ca.crt)
#   SOVRA_BAO_TLS_SERVER_NAME  the certificate name (chart: openbao)
#   SOVRA_SNAPSHOT_DIR   the operator's private snapshot directory (default
#                        $HOME/.sovra/openbao-snapshots). Mode 0700, owned by the operator, never on
#                        a shared or world-readable volume; each snapshot and sidecar is 0600. The
#                        script refuses anything else, and never prints a snapshot's bytes.
#
# Every snapshot has a sidecar (<snapshot>.meta): the cluster id read from OpenBao, the
# snapshot's own raft index (its meta.json), the applied index, the time and its sha256.
#
# Exit codes (typed refusals print "snapshot.sh: refused (<KIND>): ..." on stderr):
EXIT_USAGE=2
EXIT_STALE=3            # not the newest snapshot saved for its cluster (by raft index)
EXIT_WRONG_INDEX=4      # --restore-older does not name the snapshot's exact recorded index
EXIT_OTHER_CLUSTER=5    # restore: OpenBao refused a snapshot sealed by another cluster's keys
EXIT_CLUSTER_MISMATCH=6 # rebuild: the sidecar's cluster id is not the one the operator named
EXIT_NOT_FRESH=7        # rebuild: the target holds a mount, secret, auth method, policy or history
EXIT_POSTCHECK=8        # after the restore the cluster is not the snapshot's (sealed / id)
EXIT_FILE=9             # snapshot, sidecar or directory missing, altered, or not private
EXIT_BAO=10             # OpenBao unreachable, sealed or failing otherwise
# Raft index, measured on the pinned OpenBao 2.0:
#   29   right after init and unseal
#   30   one secret in the root token's cubbyhole
#   32   one mount enabled and disabled again
#   33   after a restart and re-unseal
#   34   one more token with a cubbyhole secret
# The bound is 29 plus a margin of 1. A node that restarted after its init is refused: wipe it and
# let rebuild initialise it.
FRESH_INDEX_MAX=30

set -u
umask 077
PROG=snapshot.sh
ADDR=${SOVRA_BAO_ADDR:-http://127.0.0.1:8200}
CACERT=${SOVRA_BAO_CACERT:-}
TLSNAME=${SOVRA_BAO_TLS_SERVER_NAME:-}
DIR=${SOVRA_SNAPSHOT_DIR:-${HOME:-/nonexistent}/.sovra/openbao-snapshots}

refuse() {
	code=$1
	kind=$2
	shift 2
	printf '%s: refused (%s): %s\n' "$PROG" "$kind" "$*" >&2
	exit "$code"
}

oplog() {
	printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"$DIR/operator.log"
	chmod 600 "$DIR/operator.log"
	printf '%s: %s\n' "$PROG" "$*" >&2
}

# Runs a command inside the OpenBao container. Word splitting of SOVRA_BAO_EXEC is intended.
bao_exec() {
	set -f
	# shellcheck disable=SC2086
	$SOVRA_BAO_EXEC env "BAO_ADDR=$ADDR" "BAO_CACERT=$CACERT" "BAO_TLS_SERVER_NAME=$TLSNAME" \
		"SOVRA_FRESH_INDEX_MAX=$FRESH_INDEX_MAX" "$@"
}

# The token's first line of stdin is read by the inner shell into BAO_TOKEN.
INNER_TOKEN='IFS= read -r BAO_TOKEN; export BAO_TOKEN; '
INNER_SAVE="${INNER_TOKEN}exec bao operator raft snapshot save /dev/stdout"
INNER_RESTORE="${INNER_TOKEN}exec bao operator raft snapshot restore /dev/stdin"

PY_STATUS='
import json, os, ssl, urllib.request
addr = os.environ["BAO_ADDR"].rstrip("/")
ctx = None
if addr.startswith("https"):
    ctx = ssl.create_default_context(cafile=os.environ.get("BAO_CACERT") or None)
    ctx.check_hostname = False
def get(path):
    with urllib.request.urlopen(addr + path, timeout=10, context=ctx) as r:
        return json.load(r)
s = get("/v1/sys/seal-status")
print("initialized=%s" % str(s["initialized"]).lower())
print("sealed=%s" % str(s["sealed"]).lower())
print("cluster_id=%s" % (s.get("cluster_id") or ""))
index = ""
if s["initialized"] and not s["sealed"]:
    try:
        index = str(get("/v1/sys/leader")["raft_applied_index"])
    except Exception:
        index = ""
print("applied_index=%s" % index)
'

# rebuild, inside the container: initialise an empty target (throwaway key and token in memory
# only), check it is fresh, restore with -force, wait for the seal, unseal with the original key.
PY_REBUILD='
import json, os, ssl, subprocess, sys, time, urllib.error, urllib.request
addr = os.environ["BAO_ADDR"].rstrip("/")
ctx = None
if addr.startswith("https"):
    ctx = ssl.create_default_context(cafile=os.environ.get("BAO_CACERT") or None)
    ctx.check_hostname = False
def call(method, path, body=None, token=None):
    req = urllib.request.Request(addr + path, method=method,
                                 data=None if body is None else json.dumps(body).encode())
    if token:
        req.add_header("X-Vault-Token", token)
    with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}
def say(key, value):
    print("%s=%s" % (key, value), flush=True)
def stop(kind, detail, code):
    say("refused", kind)
    say("detail", detail)
    sys.exit(code)
def line():
    # Byte by byte from fd 0: the rest of stdin is the snapshot, for bao.
    data = b""
    while True:
        c = os.read(0, 1)
        if not c or c == b"\n":
            return data.decode().strip()
        data += c
def wait(test, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            s = call("GET", "/v1/sys/seal-status")
            if test(s):
                return s
        except (OSError, ValueError):
            pass
        time.sleep(1)
    return None
def active():
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            call("GET", "/v1/sys/health")
            return True
        except (OSError, ValueError):
            time.sleep(1)
    return False
original = line().split()
token = line()
if not original:
    stop("USAGE", "no original unseal key on stdin line 1", 2)
state = call("GET", "/v1/sys/seal-status")
if not state["initialized"]:
    if token:
        stop("NOT_FRESH", "the target is uninitialised but a token was given", 7)  # UNINIT-TOKEN-CHECK
    material = call("PUT", "/v1/sys/init", {"secret_shares": 1, "secret_threshold": 1})
    say("initialised_here", "true")
    token = material["root_token"]
    call("PUT", "/v1/sys/unseal", {"key": material["keys_base64"][0]})
    material = None
    if not active():
        stop("BAO", "the target did not become active after its throwaway unseal", 10)
    say("target", "uninitialised: initialised here with a throwaway key held in memory only")
elif state["sealed"]:
    stop("NOT_FRESH", "the target is initialised and sealed: rebuild only onto an uninitialised node, or a fresh unsealed one with its token on stdin line 2", 7)
elif not token:
    stop("NOT_FRESH", "the target is initialised: give its fresh-cluster token on stdin line 2", 7)
else:
    say("target", "initialised and unsealed: checking that it is fresh")
mounts = set(call("GET", "/v1/sys/mounts", token=token)["data"])
auths = set(call("GET", "/v1/sys/auth", token=token)["data"])
policies = set(call("LIST", "/v1/sys/policies/acl", token=token)["data"]["keys"])
stored = []
for path in ("/v1/cubbyhole", "/v1/identity/entity/id", "/v1/identity/group/id"):
    try:
        stored += [path + "/" + k for k in call("LIST", path, token=token)["data"]["keys"]]
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
# Any other token may hold secrets in its own cubbyhole, which no other token can list: only the
# presented token may exist.
own = call("GET", "/v1/auth/token/lookup-self", token=token)["data"]["accessor"]
others = [a for a in call("LIST", "/v1/auth/token/accessors", token=token)["data"]["keys"] if a != own]
tokens = ["%d other token(s), each with its own cubbyhole" % len(others)] if others else []  # ACCESSOR-CHECK
index = call("GET", "/v1/sys/leader")["raft_applied_index"]
found = sorted((mounts - {"cubbyhole/", "identity/", "sys/"}) | (auths - {"token/"}) | (policies - {"default", "root"})) + stored + tokens
limit = int(os.environ["SOVRA_FRESH_INDEX_MAX"])
if found or index > limit:  # FRESHNESS-CHECK
    stop("NOT_FRESH", "the target is not a fresh, empty cluster: %s; raft index %d (fresh <= %d)" % (", ".join(found) or "no extra mount", index, limit), 7)
say("fresh_index", index)
env = dict(os.environ, BAO_TOKEN=token)
token = None
rc = subprocess.call(["bao", "operator", "raft", "snapshot", "restore", "-force", "/dev/stdin"], env=env)
env = None
if rc != 0:
    stop("BAO", "the forced restore exited %d" % rc, 10)
sealed = wait(lambda s: s["sealed"])
say("sealed_after_restore", "true" if sealed else "false")
if not sealed:
    stop("POSTCHECK", "the node did not seal after the forced restore", 8)
try:
    for key in original:
        call("PUT", "/v1/sys/unseal", {"key": key})
except urllib.error.HTTPError as e:
    stop("POSTCHECK", "the original unseal key was refused (HTTP %d): the snapshot is not that cluster" % e.code, 8)
original = None
state = wait(lambda s: not s["sealed"] and s.get("cluster_id"))
if not state:
    stop("POSTCHECK", "the node did not unseal with the original key", 8)
say("cluster_id", state["cluster_id"])
'

field() {
	sed -n "s/^$1=//p" "$2" | head -n 1
}

private() { # path mode: owned by this user with exactly that mode
	[ -n "$(find "$1" -prune -user "$(id -u)" -perm "$2" 2>/dev/null)" ]
}

digest() {
	if command -v sha256sum >/dev/null 2>&1; then
		sha256sum "$1" | cut -d ' ' -f 1
	else
		shasum -a 256 "$1" | cut -d ' ' -f 1
	fi
}

meta_index() { # the snapshot's own raft index, from the meta.json inside it (metadata only)
	tar -xzOf "$1" meta.json 2>/dev/null | sed -n 's/.*"Index":\([0-9][0-9]*\).*/\1/p' | head -n 1
}

need_dir() {
	[ -d "$DIR" ] || refuse $EXIT_FILE FILE "no snapshot directory $DIR"
	private "$DIR" 0700 || refuse $EXIT_FILE FILE "$DIR must be 0700 and owned by the operator"
}

read_token() {
	if [ -n "${BAO_TOKEN:-}" ]; then
		tok=$BAO_TOKEN
	else
		IFS= read -r tok || tok=
	fi
	[ -n "$tok" ] || refuse $EXIT_USAGE USAGE "no operator token on stdin (line 1) or in BAO_TOKEN"
}

status() { # sets st_initialized st_sealed st_cluster_id st_applied_index
	out=$(bao_exec python3 -c "$PY_STATUS" 2>&1) || refuse $EXIT_BAO BAO "cannot read OpenBao's status: $(printf '%s' "$out" | tail -n 1)"
	st_initialized=$(printf '%s\n' "$out" | sed -n 's/^initialized=//p')
	st_sealed=$(printf '%s\n' "$out" | sed -n 's/^sealed=//p')
	st_cluster_id=$(printf '%s\n' "$out" | sed -n 's/^cluster_id=//p')
	st_applied_index=$(printf '%s\n' "$out" | sed -n 's/^applied_index=//p')
}

newest_index() { # the highest raft index saved in DIR for cluster $1
	max=-1
	for m in "$DIR"/*.snap.meta; do
		[ -f "$m" ] || continue
		[ "$(field cluster_id "$m")" = "$1" ] || continue
		i=$(field raft_index "$m")
		case $i in '' | *[!0-9]*) continue ;; esac
		[ "$i" -gt "$max" ] && max=$i
	done
	printf '%s' "$max"
}

# Checks one snapshot and its sidecar; sets snap meta s_cluster s_index.
check_snapshot() {
	snap=$1
	need_dir
	case $snap in */*) ;; *) snap=./$snap ;; esac
	[ -f "$snap" ] || refuse $EXIT_FILE FILE "no snapshot $snap"
	[ "$(cd "$(dirname "$snap")" && pwd -P)" = "$(cd "$DIR" && pwd -P)" ] ||
		refuse $EXIT_FILE FILE "the snapshot is not in $DIR (the stale check reads that directory)"
	meta=$snap.meta
	[ -f "$meta" ] || refuse $EXIT_FILE FILE "no sidecar $meta"
	private "$snap" 0600 || refuse $EXIT_FILE FILE "$snap must be 0600 and owned by the operator"
	private "$meta" 0600 || refuse $EXIT_FILE FILE "$meta must be 0600 and owned by the operator"
	[ "$(field format "$meta")" = sovra-openbao-snapshot/1 ] || refuse $EXIT_FILE FILE "$meta is not a snapshot sidecar"
	[ "$(digest "$snap")" = "$(field sha256 "$meta")" ] || refuse $EXIT_FILE FILE "$snap does not match its sidecar's sha256"
	s_cluster=$(field cluster_id "$meta")
	s_index=$(field raft_index "$meta")
	[ -n "$s_cluster" ] || refuse $EXIT_FILE FILE "$meta names no cluster id"
	case $s_index in '' | *[!0-9]*) refuse $EXIT_FILE FILE "$meta names no numeric raft index" ;; esac
	[ "$(meta_index "$snap")" = "$s_index" ] || refuse $EXIT_FILE FILE "$snap's own raft index is not its sidecar's"
}

# Stale snapshots: only the newest for its cluster, unless the operator names the exact index.
check_stale() {
	older=$1
	newest=$(newest_index "$s_cluster")
	if [ -z "$older" ]; then
		if [ "$s_index" -lt "$newest" ]; then # STALE-CHECK
			refuse $EXIT_STALE STALE "$(basename "$snap") is raft index $s_index; the newest saved for cluster $s_cluster is $newest. Restore it deliberately with --restore-older $s_index"
		fi
	else
		if [ "$older" != "$s_index" ]; then # RESTORE-OLDER-CHECK
			refuse $EXIT_WRONG_INDEX WRONG_INDEX "--restore-older $older is not $(basename "$snap")'s recorded raft index"
		fi
		oplog "operator chose an older snapshot: $(basename "$snap") raft index $s_index (newest $newest) for cluster $s_cluster"
	fi
}

cmd_save() {
	[ $# -eq 0 ] || refuse $EXIT_USAGE USAGE "save takes no arguments"
	if [ ! -d "$DIR" ]; then
		mkdir -p "$DIR" && chmod 700 "$DIR" || refuse $EXIT_FILE FILE "cannot create $DIR"
	fi
	need_dir
	read_token
	status
	[ "$st_initialized" = true ] && [ "$st_sealed" = false ] && [ -n "$st_cluster_id" ] ||
		refuse $EXIT_BAO BAO "OpenBao must be initialised and unsealed to save (initialized=$st_initialized sealed=$st_sealed)"
	partial="$DIR/.partial-$$"
	printf '%s\n' "$tok" | bao_exec sh -c "$INNER_SAVE" >"$partial"
	rc=$?
	chmod 600 "$partial" 2>/dev/null
	index=$(meta_index "$partial")
	if [ $rc -ne 0 ] || [ -z "$index" ]; then
		rm -f "$partial"
		refuse $EXIT_BAO BAO "bao operator raft snapshot save failed (exit $rc)"
	fi
	name="openbao-$st_cluster_id-$index-$(date -u +%Y%m%dT%H%M%SZ)-$$.snap"
	snap="$DIR/$name"
	meta="$snap.meta"
	mv "$partial" "$snap" || {
		rm -f "$partial"
		refuse $EXIT_FILE FILE "cannot move the snapshot into $DIR"
	}
	{
		printf 'format=sovra-openbao-snapshot/1\n'
		printf 'cluster_id=%s\n' "$st_cluster_id"
		printf 'raft_index=%s\n' "$index"
		printf 'applied_index=%s\n' "$st_applied_index"
		printf 'saved_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
		printf 'sha256=%s\n' "$(digest "$snap")"
		printf 'snapshot=%s\n' "$name"
	} >"$meta" || {
		rm -f "$snap" "$meta"
		refuse $EXIT_FILE FILE "cannot write the sidecar $meta"
	}
	chmod 600 "$snap" "$meta" || refuse $EXIT_FILE FILE "cannot make $snap and its sidecar 0600"
	oplog "saved $name (cluster $st_cluster_id, raft index $index)"
	printf '%s\n' "$snap"
}

cmd_restore() {
	[ $# -ge 1 ] || refuse $EXIT_USAGE USAGE "restore <snapshot> [--restore-older <raft-index>]"
	file=$1
	shift
	older=
	while [ $# -gt 0 ]; do
		case $1 in
		--restore-older)
			[ $# -ge 2 ] || refuse $EXIT_USAGE USAGE "--restore-older needs a raft index"
			older=$2
			shift 2
			;;
		*) refuse $EXIT_USAGE USAGE "unknown argument $1" ;;
		esac
	done
	case $older in *[!0-9]*) refuse $EXIT_USAGE USAGE "--restore-older takes a raft index" ;; esac
	check_snapshot "$file"
	check_stale "$older"
	read_token
	status
	[ "$st_initialized" = true ] && [ "$st_sealed" = false ] ||
		refuse $EXIT_BAO BAO "restore is a rollback of a running, unsealed cluster (initialized=$st_initialized sealed=$st_sealed); for lost storage use rebuild"
	err=$({ { printf '%s\n' "$tok"; cat; } <"$snap" | bao_exec sh -c "$INNER_RESTORE" >/dev/null; } 2>&1)
	rc=$?
	if [ $rc -ne 0 ]; then
		reason=$(printf '%s\n' "$err" | sed -n 's/^\* //p' | head -n 1)
		case $err in
		*"could not verify hash file"*)
			refuse $EXIT_OTHER_CLUSTER OTHER_CLUSTER "OpenBao refused $(basename "$snap") (HTTP 400): $reason"
			;;
		esac
		refuse $EXIT_BAO BAO "bao operator raft snapshot restore failed (exit $rc): ${reason:-$(printf '%s' "$err" | tail -n 1)}"
	fi
	status
	[ "$st_sealed" = false ] && [ "$st_cluster_id" = "$s_cluster" ] ||
		refuse $EXIT_POSTCHECK POSTCHECK "after the restore: sealed=$st_sealed cluster $st_cluster_id (the snapshot's is $s_cluster)"
	oplog "restored $(basename "$snap") (cluster $s_cluster, raft index $s_index)"
}

cmd_rebuild() {
	[ $# -ge 1 ] || refuse $EXIT_USAGE USAGE "rebuild <snapshot> --cluster-id <id> [--restore-older <raft-index>]"
	file=$1
	shift
	older=
	want=
	while [ $# -gt 0 ]; do
		case $1 in
		--restore-older)
			[ $# -ge 2 ] || refuse $EXIT_USAGE USAGE "--restore-older needs a raft index"
			older=$2
			shift 2
			;;
		--cluster-id)
			[ $# -ge 2 ] || refuse $EXIT_USAGE USAGE "--cluster-id needs the original cluster's id"
			want=$2
			shift 2
			;;
		*) refuse $EXIT_USAGE USAGE "unknown argument $1" ;;
		esac
	done
	[ -n "$want" ] || refuse $EXIT_USAGE USAGE "rebuild needs --cluster-id <the original cluster's id>"
	case $older in *[!0-9]*) refuse $EXIT_USAGE USAGE "--restore-older takes a raft index" ;; esac
	check_snapshot "$file"
	if [ "$s_cluster" != "$want" ]; then # CLUSTER-ID-CHECK
		refuse $EXIT_CLUSTER_MISMATCH CLUSTER_MISMATCH "$(basename "$snap") is from cluster $s_cluster, not the named cluster $want"
	fi
	check_stale "$older"
	IFS= read -r keys || keys=
	IFS= read -r fresh || fresh=
	[ -n "$keys" ] || refuse $EXIT_USAGE USAGE "no original unseal key on stdin (line 1)"
	out=$({ printf '%s\n%s\n' "$keys" "$fresh"; cat; } <"$snap" | bao_exec python3 -c "$PY_REBUILD" 2>&1)
	rc=$?
	keys=
	fresh=
	kind=$(printf '%s\n' "$out" | sed -n 's/^refused=//p' | head -n 1)
	detail=$(printf '%s\n' "$out" | sed -n 's/^detail=//p' | head -n 1)
	again=
	if [ "$(printf '%s\n' "$out" | sed -n 's/^initialised_here=//p')" = true ] && [ -z "$(printf '%s\n' "$out" | sed -n 's/^cluster_id=//p')" ]; then
		again=". This run initialised the node with a throwaway key that nobody holds: wipe its volume (compact) or PVC (chart) again before retrying"
	fi
	case $kind in
	NOT_FRESH) refuse $EXIT_NOT_FRESH NOT_FRESH "$detail$again" ;;
	POSTCHECK) refuse $EXIT_POSTCHECK POSTCHECK "$detail$again" ;;
	USAGE) refuse $EXIT_USAGE USAGE "$detail$again" ;;
	?*) refuse $EXIT_BAO BAO "$detail$again" ;;
	esac
	[ $rc -eq 0 ] || refuse $EXIT_BAO BAO "rebuild failed inside the OpenBao container (exit $rc): $(printf '%s' "$out" | tail -n 1)$again"
	got=$(printf '%s\n' "$out" | sed -n 's/^cluster_id=//p' | head -n 1)
	[ "$(printf '%s\n' "$out" | sed -n 's/^sealed_after_restore=//p')" = true ] ||
		refuse $EXIT_POSTCHECK POSTCHECK "the node did not seal after the forced restore"
	[ "$got" = "$s_cluster" ] ||
		refuse $EXIT_POSTCHECK POSTCHECK "the unsealed cluster is $got, not the snapshot's $s_cluster"
	oplog "rebuilt cluster $s_cluster from $(basename "$snap") (raft index $s_index) onto a fresh node"
}

[ -n "${SOVRA_BAO_EXEC:-}" ] || refuse $EXIT_USAGE USAGE "set SOVRA_BAO_EXEC (see the header)"
[ $# -ge 1 ] || refuse $EXIT_USAGE USAGE "save | restore <snapshot> | rebuild <snapshot> --cluster-id <id>"
sub=$1
shift
case $sub in
save) cmd_save "$@" ;;
restore) cmd_restore "$@" ;;
rebuild) cmd_rebuild "$@" ;;
*) refuse $EXIT_USAGE USAGE "unknown subcommand $sub" ;;
esac
