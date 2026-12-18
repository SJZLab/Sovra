#!/bin/bash
# FTF-R008-P2a2b -- start an Argilla process (the server or its background worker), the chart form
# of infra/internal/argilla/start.sh, every credential read from Secret files under /run/secrets:
#   * its own PostgreSQL role and database on the provided store (SOVRA_DB_HOST / SOVRA_DB_PORT),
#     verify-full against the provided CA (PGSSLMODE / PGSSLROOTCERT, read by asyncpg);
#   * its own Redis user over TLS (rediss://, the certificate and the name `redis` verified);
#   * its own OpenSearch user over TLS verified against OpenSearch's own CA only (FTF-R008-P2b);
#   * the server answers HTTPS only, at the pod (uvicorn with the chart's certificate for `argilla`).
# Nothing comes from the chart's values or this repository. Usage: start.sh server | worker
set -euo pipefail
# FTF-R008-P3a-F2/F3: until its final exec this shell is the container's PID 1, and the kernel
# drops a signal sent to a PID 1 that has no handler for it. So TERM, INT and HUP are trapped from
# the first line: a stop that comes while the script reads its secrets or between its steps is
# kept, ends the start (128 + the signal) before the next step or exec, and one that comes during
# a step is also forwarded to it (see `forwarding`).
stop="" child=""
on_signal() { stop=$1; [ -z "$child" ] || kill "-$1" "$child" 2>/dev/null || true; }
trap 'on_signal TERM' TERM
trap 'on_signal INT' INT
trap 'on_signal HUP' HUP
stop_if_asked() { [ -z "$stop" ] || exit $((128 + $(kill -l "$stop"))); }
# The final exec goes through `env --block-signal=TERM,INT,HUP`: until the supervisor has its
# handlers (its first statements) and unblocks, a stop to the new PID 1 waits pending instead of
# being dropped by an interpreter that is still starting (FTF-R008-P3a-F4, S1).
secret() {
	local value
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
# URL-encode a value read from the environment, never from a command line (visible to every process
# in the container through /proc/<pid>/cmdline).
q() { SOVRA_Q_VALUE="$1" python -c 'import os, urllib.parse; print(urllib.parse.quote(os.environ["SOVRA_Q_VALUE"], safe=""))'; }
setting() {
	local value="${!1-}"
	[ -n "$value" ] || { echo "setting $1 is not set" >&2; exit 1; }
	printf '%s' "$value"
}
CA=/etc/sovra/placement-ca/ca.crt
OS_CA=/etc/sovra/opensearch-ca/ca.crt
[ "$(setting PGSSLMODE)" = verify-full ] || { echo "PGSSLMODE must be verify-full" >&2; exit 1; }
setting PGSSLROOTCERT > /dev/null
db="$(setting SOVRA_DB_HOST):$(setting SOVRA_DB_PORT)"

db_pw=$(secret sovra_db_argilla)
redis_pw=$(secret sovra_redis_argilla)
search_pw=$(secret sovra_opensearch_argilla)
ARGILLA_DATABASE_URL="postgresql://argilla:$(q "$db_pw")@${db}/argilla"
ARGILLA_REDIS_URL="rediss://argilla:$(q "$redis_pw")@redis:6379/0?ssl_ca_certs=$(q "$CA")&ssl_cert_reqs=required&ssl_check_hostname=true"
ARGILLA_ELASTICSEARCH="https://argilla:$(q "$search_pw")@opensearch:9200"
unset db_pw redis_pw search_pw
ARGILLA_AUTH_SECRET_KEY="$(secret sovra_argilla_auth_secret_key)"
export ARGILLA_DATABASE_URL ARGILLA_REDIS_URL ARGILLA_ELASTICSEARCH ARGILLA_AUTH_SECRET_KEY
export ARGILLA_ELASTICSEARCH_SSL_VERIFY=true ARGILLA_ELASTICSEARCH_CA_PATH="$OS_CA"
export ARGILLA_SEARCH_ENGINE=opensearch ARGILLA_ENABLE_TELEMETRY=0 HF_HUB_DISABLE_TELEMETRY=1

# FTF-R008-P3a: Argilla 2.8.0 puts its whole Redis URL, password included, in the error it raises
# when Redis does not answer at start (argilla_server/_app.py, configure_redis), and Argilla reads
# Redis only from that URL. So every Argilla process runs under this supervisor: the process is its
# child, both of its output streams pass through here, and every form of each password in the
# store URLs (as written in the URL, decoded, re-encoded, plus-encoded, Python- and JSON-escaped;
# percent escapes matched in either case) and the session key is replaced by a fixed marker before
# a byte reaches stdout or stderr; a partial line is written as soon as its tail cannot be the
# start of a secret. SIGTERM, SIGINT and SIGHUP go to the child (one that came before the child
# existed is replayed to it), the child's exit status is this process's (128+N for a signal), and
# as PID 1 it reaps orphans and stops what is left when the child ends. The child is picked by name
# from SOVRA_ARGILLA_CHILD (no argument reaches it), so nothing new is on any command line.
IFS= read -r -d '' SOVRA_ARGILLA_SUPERVISOR <<'PY' || true
# FTF-R008-P3a-F4 (S1): as PID 1 this process drops a stop it has no handler for, so its handlers
# are its first statements, before the other imports; from here on a stop is recorded, forwarded
# to the child once there is one, and replayed to it if it came first.
import os, signal
FORWARDED = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}
signals = []
child = None
def forward(signum, _frame):
    signals.append((signum, child is not None))
    if child is not None and child.returncode is None:
        try:
            os.kill(child.pid, signum)
        except ProcessLookupError:
            pass
for signum in FORWARDED:
    signal.signal(signum, forward)
import json, re, subprocess, sys, threading, time, urllib.parse
CHILDREN = {
    "migrate": ["python", "-m", "argilla_server", "database", "migrate"],
    "server": ["/bin/bash", "/home/argilla/start_argilla_server.sh"],
    "worker": ["python", "-m", "argilla_server", "worker", "--num-workers", "1"],
}
MARKER = b"[redacted]"
def secret_forms():
    forms = set()
    for name in ("ARGILLA_REDIS_URL", "ARGILLA_DATABASE_URL", "ARGILLA_ELASTICSEARCH"):
        written = urllib.parse.urlsplit(os.environ.get(name, "")).password
        if not written:
            if name == "ARGILLA_REDIS_URL":
                sys.exit("argilla supervisor: the Redis URL carries no password")
            continue
        raw = urllib.parse.unquote(written)
        for form in (written, raw, urllib.parse.quote(raw, safe=""), urllib.parse.quote(raw),
                     urllib.parse.quote_plus(raw), repr(raw)[1:-1], json.dumps(raw)[1:-1]):
            forms.add(form.encode())
    key = os.environ.get("ARGILLA_AUTH_SECRET_KEY", "")
    if key:
        forms.add(key.encode())
    forms.discard(b"")
    return sorted(forms, key=len, reverse=True)
def byte_patterns(form):
    # One pattern per byte of the form, the form's own percent escapes matching in either case
    # (%2f and %2F are one form); nothing around the form is rewritten, so a '%' just before it in
    # the output cannot change what matches.
    tokens, i = [], 0
    while i < len(form):
        if form[i:i + 1] == b"%" and re.fullmatch(rb"[0-9a-fA-F]{2}", form[i + 1:i + 3]):
            tokens.append(b"%")
            for c in form[i + 1:i + 3]:
                tokens.append(b"[" + bytes([c]).lower() + bytes([c]).upper() + b"]")
            i += 3
        else:
            tokens.append(re.escape(form[i:i + 1]))
            i += 1
    return tokens
def matchers(forms):
    # One alternation, longest form first, applied in a single pass: a marker it writes is never
    # searched again (a password that is part of the marker, such as "red", cannot loop). And for
    # each length n, the alternation of every form's first n bytes: a tail that may still become a
    # secret is held back.
    tokens = [byte_patterns(form) for form in forms]
    whole = re.compile(b"|".join(b"".join(t) for t in tokens))
    longest = max(len(t) for t in tokens)
    prefixes = {
        size: re.compile(b"|".join(b"".join(t[:size]) for t in tokens if len(t) > size))
        for size in range(1, longest)
    }
    return whole, prefixes, longest
def write(fd, data):
    while data:
        try:
            data = data[os.write(fd, data):]
        except OSError:
            return
def pump(src, dst, forms):
    whole, prefixes, longest = matchers(forms)
    pending = b""
    while True:
        chunk = os.read(src, 65536)
        if not chunk:
            break
        pending = whole.sub(MARKER, pending + chunk)
        hold = 0
        for size in range(min(len(pending), longest - 1), 0, -1):
            if prefixes[size].fullmatch(pending[-size:]):
                hold = size
                break
        cut = len(pending) - hold
        write(dst, pending[:cut])
        pending = pending[cut:]
    write(dst, whole.sub(MARKER, pending))
role = os.environ.pop("SOVRA_ARGILLA_CHILD", "")
if role not in CHILDREN:
    sys.exit("argilla supervisor: unknown process")
forms = secret_forms()
# A mask inherited from whoever started this process is cleared: a signal it held pending arrives
# now, is recorded, and is replayed to the child once the child exists.
signal.pthread_sigmask(signal.SIG_UNBLOCK, FORWARDED)
started = subprocess.Popen(CHILDREN[role], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
# The pump threads start with the forwarded signals blocked (a thread inherits its creator's
# mask), so the kernel delivers them only to this main thread, where the handler runs: at once if
# it interrupts the poll loop's sleep, otherwise at the next bytecode. A signal delivered to a pump
# thread instead would only set a flag, which the main thread sees only after its next check.
signal.pthread_sigmask(signal.SIG_BLOCK, FORWARDED)
child = started
pumps = [
    threading.Thread(target=pump, args=(child.stdout.fileno(), 1, forms), daemon=True),
    threading.Thread(target=pump, args=(child.stderr.fileno(), 2, forms), daemon=True),
]
for thread in pumps:
    thread.start()
signal.pthread_sigmask(signal.SIG_UNBLOCK, FORWARDED)
for signum, sent in list(signals):
    if not sent:
        os.kill(child.pid, signum)
status = 1
# FTF-R008-P3a-F1: never a blocking waitpid. A signal that lands after the interpreter's last
# check and before a blocking waitpid enters the kernel only sets a flag; the call does not return
# and the child is never told until it exits by itself. Polling bounds that wait: the handler runs
# at the next bytecode or when the sleep is interrupted, within 50 ms.
while True:
    try:
        pid, raw_status = os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        break
    if pid == 0:
        time.sleep(0.05)
        continue
    if pid == child.pid:
        status = os.waitstatus_to_exitcode(raw_status)
        child.returncode = status
        break
if os.getpid() == 1:
    # The container ends with its child: what the child left behind gets the same signal (or
    # SIGTERM), then SIGKILL after 10 s, and is reaped.
    try:
        os.kill(-1, signals[-1][0] if signals else signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 10
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid == 0:
            if time.monotonic() > deadline:
                try:
                    os.kill(-1, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            time.sleep(0.1)
for thread in pumps:
    thread.join(timeout=5)
sys.exit(128 - status if status < 0 else status)
PY

# FTF-R008-P2c-MA: Argilla 2.8.0 serves from one uvicorn process and calls Redis synchronously
# inside its async handlers, so a Redis call with no bound blocks every request (the review
# queue's too), and a pooled connection to a Redis pod that is gone hangs until TCP gives up.
# redis-py's own URL options bound it: the server's commands and connects (5 s each) and a PING
# before reusing a connection idle for 10 s. The worker gets the connect bound and the health
# check only: rq sets its own socket timeout above its blocking dequeue (a 5 s one stops it).
# FTF-R008-P3a-F2: each step before the final exec runs as a child that the shell waits for (a
# trapped signal interrupts the wait); a stop is forwarded to it -- also one that came before it
# existed -- and the start ends 128 + the signal once the child is gone. stdin is passed on
# explicitly (an asynchronous command gets /dev/null).
forwarding() {
	local status
	"$@" <&0 &
	child=$!
	[ -z "$stop" ] || kill "-$stop" "$child" 2>/dev/null || true
	while :; do
		status=0
		wait "$child" || status=$?
		# 127: the pid is no longer this shell's child (reaped; the number may now be another
		# process's), so `kill -0` proves nothing; FTF-R008-P3a-F4.
		[ "$status" -ne 127 ] || break
		kill -0 "$child" 2>/dev/null || break
	done
	child=""
	stop_if_asked
	return "$status"
}

case "${1:-}" in
server)
	ARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}&socket_connect_timeout=5&socket_timeout=5&health_check_interval=10"
	forwarding env SOVRA_ARGILLA_CHILD=migrate python -c "$SOVRA_ARGILLA_SUPERVISOR"
	# The owner user is created here, not by the upstream start script (which prints the new user's
	# API key to the log), by argilla_server's own user creation called in-process: the password and
	# API key are read from their Secret files, never passed on a command line (FTF-R008-P2a2b-F1).
	# An existing owner is skipped (an idempotent restart). The step's output names the key, so all
	# of it is discarded; any failure stops the start with a fixed message.
	if ! forwarding python - > /dev/null 2>&1 <<'PY'
import asyncio, signal
# Started in the background by `forwarding`, which leaves SIGINT ignored: it stops this step again.
signal.signal(signal.SIGINT, signal.default_int_handler)
from argilla_server.cli.database.users.create import _create
from argilla_server.models import UserRole
def read(name):
    # As the shell's $(cat) does: a trailing newline is not part of the value.
    value = open("/run/secrets/" + name).read().rstrip("\n")
    if not value:
        raise SystemExit(1)
    return value
asyncio.run(_create(
    first_name="sovra-owner", username="sovra-owner", role=UserRole.owner,
    password=read("sovra_argilla_owner_password"), api_key=read("sovra_argilla_owner_api_key"),
    workspace=["sovra-default"],
))
PY
	then
		echo "argilla owner user could not be created" >&2
		exit 1
	fi
	unset USERNAME PASSWORD API_KEY
	# HTTPS only: uvicorn reads its settings from UVICORN_* (the upstream script adds --host only).
	export UVICORN_PORT=6900 UVICORN_SSL_CERTFILE=/etc/sovra/tls/tls.crt UVICORN_SSL_KEYFILE=/etc/sovra/tls/tls.key
	stop_if_asked
	exec env --block-signal=TERM,INT,HUP SOVRA_ARGILLA_CHILD=server python -c "$SOVRA_ARGILLA_SUPERVISOR"
	;;
worker)
	ARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}&socket_connect_timeout=5&health_check_interval=10"
	stop_if_asked
	exec env --block-signal=TERM,INT,HUP SOVRA_ARGILLA_CHILD=worker python -c "$SOVRA_ARGILLA_SUPERVISOR"
	;;
*)
	echo "usage: start.sh server|worker" >&2
	exit 2
	;;
esac
