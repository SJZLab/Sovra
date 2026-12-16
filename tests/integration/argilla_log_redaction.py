"""FTF-R008-P3a -- Argilla's start scripts keep the store passwords out of Argilla's output.

FINDING: Argilla 2.8.0's `configure_redis` (argilla_server/_app.py) raises, when Redis does not
answer at start, an error that contains `settings.redis_url`, and that URL carries the Redis
password (Argilla reads Redis only from ARGILLA_REDIS_URL). uvicorn prints the error to stderr, so
the password reached the container log.

Both placements' Argilla start scripts (infra/internal/argilla/start.sh, compact, and
infra/internal/helm/files/argilla/start.sh, the chart) now run every Argilla process (the
migration, the server, the worker) under one supervisor, written in the script as the heredoc
SOVRA_ARGILLA_SUPERVISOR and started with `python -c` (Python is in the image; no new dependency).
The supervisor runs the process as its child, picked by name from SOVRA_ARGILLA_CHILD (nothing is
passed as an argument, so nothing new is on any command line), passes both output streams through
a filter that replaces every form of each store password and the session key with a fixed marker,
writes a partial line as soon as its tail cannot be the start of a secret, forwards SIGTERM, SIGINT
and SIGHUP to the child, exits with the child's status (128+N for a signal) and, as PID 1, reaps
and stops what the child leaves behind.

This module holds the checks both placement proofs and the task proof share:
  * `supervisor_findings(text, tag)`: the static check on one start script;
  * `behaviour_findings(program, tag)`: the supervisor program run against a stand-in child (a
    `python` on PATH that prints the password in every way the filter must catch, splits it across
    writes, leaves a line unterminated, traps signals and exits with a chosen status);
  * `redaction_verdict(...)`: the live verdict on a real Argilla start with Redis unreachable.
"""

from __future__ import annotations

import os
import re
import secrets
import select
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

MARKER = "[redacted]"
BLOCK = re.compile(
    r"^IFS= read -r -d '' SOVRA_ARGILLA_SUPERVISOR <<'PY' \|\| true\n(.*?)\nPY\n", re.M | re.S
)
CHILDREN = {
    "migrate": '["python", "-m", "argilla_server", "database", "migrate"]',
    "server": '["/bin/bash", "/home/argilla/start_argilla_server.sh"]',
    "worker": '["python", "-m", "argilla_server", "worker", "--num-workers", "1"]',
}
LAUNCHES = {
    "migrate": '\tSOVRA_ARGILLA_CHILD=migrate python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
    "server": '\tSOVRA_ARGILLA_CHILD=server exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
    "worker": '\tSOVRA_ARGILLA_CHILD=worker exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
}
# An Argilla process started any other way than through the supervisor.
UNSUPERVISED = re.compile(r"argilla_server (?:database|worker|server)|start_argilla_server|uvicorn")


def supervisor_program(text: str) -> str | None:
    m = BLOCK.search(text)
    return m.group(1) if m else None


def _outside_heredocs(text: str) -> list[str]:
    lines, out, end = text.splitlines(), [], None
    for line in lines:
        if end is not None:
            if line == end:
                end = None
            continue
        m = re.search(r"<<'(\w+)'", line)
        if m:
            end = m.group(1)
        out.append(line)
    return out


def supervisor_findings(text: str, tag: str) -> list[str]:
    """Static: the script defines the supervisor once, it compiles, names exactly the three
    children, and every Argilla start in the script goes through it (no other start is left)."""
    found = []
    program = supervisor_program(text)
    if program is None or len(BLOCK.findall(text)) != 1:
        return [
            f"{tag}: the Argilla start script does not define its log-redacting supervisor once"
        ]
    try:
        compile(program, "SOVRA_ARGILLA_SUPERVISOR", "exec")
    except SyntaxError as exc:
        found.append(f"{tag}: the Argilla supervisor does not compile ({exc.msg})")
    for name, command in CHILDREN.items():
        if f'"{name}": {command},' not in program:
            found.append(f"{tag}: the Argilla supervisor does not run the {name} as {command}")
    for name, line in LAUNCHES.items():
        if text.count(line) != 1:
            found.append(f"{tag}: Argilla's {name} is not started through the supervisor")
    for line in _outside_heredocs(text):
        code = line.split("#", 1)[0]
        if UNSUPERVISED.search(code) and "SOVRA_ARGILLA_SUPERVISOR" not in code:
            found.append(f"{tag}: an Argilla process starts without the supervisor: {code.strip()}")
    return found


# -- behaviour against a stand-in child ------------------------------------------------------------

_CHILD = r"""#!/bin/bash
# The stand-in Argilla process (FTF-R008-P3a tests only): what it prints is the test's.
case "$FAKE_MODE" in
lines)
	printf 'stdout raw %s and encoded %s\n' "$FAKE_RAW" "$FAKE_ENC"
	printf 'stderr partial line, no newline: %s' "$FAKE_ENC" >&2
	;;
split)
	printf 'out:%s' "${FAKE_RAW:0:5}"; printf 'err:%s' "${FAKE_ENC:0:4}" >&2
	sleep 0.4
	printf '%s|end\n' "${FAKE_RAW:5}"; printf '%s|end' "${FAKE_ENC:4}" >&2
	;;
partial)
	printf 'pending:%s' "$FAKE_RAW"; printf 'pending-err:%s' "$FAKE_ENC" >&2
	sleep 2
	printf '\n'
	;;
exit) exit 7 ;;
killed) kill -KILL $$ ;;
signal)
	trap 'echo "got TERM"; exit 42' TERM
	trap 'echo "got INT"; exit 43' INT
	echo ready
	# `wait` returns at once on a trapped signal (a foreground `sleep` would defer SIGINT).
	while true; do sleep 0.05 & wait $!; done
	;;
esac
"""


def _run_supervisor(
    program: str, mode: str, env_extra: dict[str, str], bin_dir: Path, send: int | None = None
) -> tuple[int | None, str, str, float | None]:
    """Run the supervisor (role `worker`: the stand-in `python` on PATH) and return its exit
    status, stdout, stderr and, for `partial`, the seconds until the first byte of each stream."""
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "SOVRA_ARGILLA_CHILD": "worker",
        "FAKE_MODE": mode,
        **env_extra,
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", program],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdout is not None and proc.stderr is not None
    out, err = b"", b""
    first: float | None = None
    began = time.monotonic()
    streams = {proc.stdout.fileno(): "out", proc.stderr.fileno(): "err"}
    seen = set()
    signalled = False
    while streams and time.monotonic() - began < 20:
        ready, _, _ = select.select(list(streams), [], [], 0.1)
        for fd in ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                del streams[fd]
                continue
            if streams[fd] == "out":
                out += chunk
            else:
                err += chunk
            if mode == "partial":
                seen.add(streams[fd])
                if seen == {"out", "err"} and first is None:
                    first = time.monotonic() - began
        if send is not None and not signalled and b"ready" in out:
            proc.send_signal(send)
            signalled = True
    try:
        code: int | None = proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = None
    return code, out.decode(errors="replace"), err.decode(errors="replace"), first


def behaviour_findings(program: str | None, tag: str) -> list[str]:
    """The supervisor program against the stand-in child: each way a password reaches its output,
    each stream, a split and a partial line, signals and exit statuses."""
    if not program:
        return [f"{tag}: no supervisor program to run"]
    found: list[str] = []
    raw = "Aa1-" + secrets.token_urlsafe(12) + "/+:@ %"
    enc = urllib.parse.quote(raw, safe="")
    base = {
        "ARGILLA_REDIS_URL": f"redis://argilla:{enc}@127.0.0.1:1/0?socket_connect_timeout=5",
        "FAKE_RAW": raw,
        "FAKE_ENC": enc,
    }

    def leaked(text: str) -> bool:
        return raw in text or enc in text or raw[4:16] in text

    with tempfile.TemporaryDirectory(prefix="sovra-p3a-") as tmp:
        bin_dir = Path(tmp)
        child = bin_dir / "python"
        child.write_text(_CHILD, encoding="utf-8")
        child.chmod(0o755)

        code, out, err, _ = _run_supervisor(program, "lines", base, bin_dir)
        if leaked(out) or leaked(err):
            found.append(f"{tag}: a password reached the output ({out!r} {err!r})")
        if not (
            out == f"stdout raw {MARKER} and encoded {MARKER}\n"
            and err == f"stderr partial line, no newline: {MARKER}"
        ):
            found.append(f"{tag}: whole and unterminated lines are not redacted ({out!r} {err!r})")
        if code != 0:
            found.append(f"{tag}: a clean exit became {code}")

        code, out, err, _ = _run_supervisor(program, "split", base, bin_dir)
        if leaked(out) or leaked(err) or out != f"out:{MARKER}|end\n" or err != f"err:{MARKER}|end":
            found.append(f"{tag}: a password split across writes is not redacted ({out!r} {err!r})")

        code, out, err, first = _run_supervisor(program, "partial", base, bin_dir)
        if (
            leaked(out)
            or leaked(err)
            or out != f"pending:{MARKER}\n"
            or err != f"pending-err:{MARKER}"
        ):
            found.append(f"{tag}: a pending partial line is not redacted ({out!r} {err!r})")
        if first is None or first > 1.5:
            found.append(f"{tag}: a partial line waits for its newline ({first})")

        code, *_ = _run_supervisor(program, "exit", base, bin_dir)
        if code != 7:
            found.append(f"{tag}: the child's exit status 7 became {code}")
        code, *_ = _run_supervisor(program, "killed", base, bin_dir)
        if code != 128 + signal.SIGKILL:
            found.append(
                f"{tag}: a child killed by SIGKILL did not give {128 + signal.SIGKILL} ({code})"
            )
        for signum, said, status in (
            (signal.SIGTERM, "got TERM", 42),
            (signal.SIGINT, "got INT", 43),
        ):
            code, out, err, _ = _run_supervisor(program, "signal", base, bin_dir, send=signum)
            if said not in out or code != status:
                found.append(
                    f"{tag}: {signal.Signals(signum).name} is not forwarded to the child "
                    f"({code}, {out!r})"
                )

        no_pw = {**base, "ARGILLA_REDIS_URL": "redis://argilla@127.0.0.1:1/0"}
        code, out, err, _ = _run_supervisor(program, "lines", no_pw, bin_dir)
        if code == 0 or "stdout raw" in out:
            found.append(f"{tag}: the supervisor ran a child with no Redis password to redact")
    return found


# -- the live verdict ---------------------------------------------------------------------------


def redaction_verdict(code: int | None, log: str, password: str) -> list[str]:
    """A real Argilla server started with Redis unreachable: it stopped (non-zero), its log shows
    Argilla's own Redis error with the marker where the URL's password was, and no form of the
    password anywhere."""
    found = []
    forms = {password, urllib.parse.quote(password, safe=""), urllib.parse.quote_plus(password)}
    if code in (0, None):
        found.append(f"the server did not stop on the unreachable Redis (exit {code})")
    if "Your redis instance at" not in log:
        found.append("Argilla's Redis error is not in the log (the error path was not reached)")
    if f"argilla:{MARKER}@" not in log:
        found.append("the marker is not where the URL's password was")
    if any(f in log for f in forms):
        found.append("the Redis password is in the log")
    return found


def supervisor_removed(text: str) -> str:
    """The fault: the start script as it was before FTF-R008-P3a (the server started directly)."""
    return text.replace(
        LAUNCHES["server"], "\texec /bin/bash /home/argilla/start_argilla_server.sh\n"
    )


def compose_redaction_live(
    compose: list[str], env: dict[str, str], password: str, start_text: str
) -> list[tuple[str, bool, object]]:
    """Live, on the compact placement (`compose` is the `docker compose -p .. -f ..` prefix):
    with Redis stopped and PostgreSQL and OpenSearch up, a one-off Argilla server from the
    placement's own service definition (its image, secrets and mounted start script) stops on the
    unreachable Redis with the marker in Argilla's error and no form of the password in its log;
    then the same start with the supervisor removed (the script handed to bash on stdin) is RED
    on the same verdict, so the check can fail. Returns (label, ok, detail) rows."""

    def run(
        *args: str, inp: str | None = None, timeout: int = 600
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*compose, *args],
            capture_output=True,
            text=True,
            env=env,
            input=inp,
            timeout=timeout,
            check=False,
        )

    rows: list[tuple[str, bool, object]] = []
    up = run("up", "-d", "--no-build", "--wait", "--wait-timeout", "600", "postgres", "opensearch")
    rows.append(
        (
            "PostgreSQL and OpenSearch up for the one-off Argilla",
            up.returncode == 0,
            up.stderr[-600:],
        )
    )
    stop = run("stop", "redis")
    rows.append(("Redis stopped", stop.returncode == 0, stop.stderr[-400:]))
    good = run("run", "--rm", "--no-deps", "-T", "argilla-server", "server", timeout=420)
    found = redaction_verdict(good.returncode, good.stdout + good.stderr, password)
    rows.append(
        (
            "Argilla's server with Redis unreachable: stopped, Argilla's Redis error shown with "
            "the marker, no form of the Redis password in its stdout or stderr",
            not found,
            (
                found,
                good.returncode,
                (good.stdout + good.stderr)[-1500:].replace(password, "<PASSWORD>"),
            ),
        )
    )
    bad = run(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        "/bin/bash",
        "argilla-server",
        "-s",
        "server",
        inp=supervisor_removed(start_text),
        timeout=420,
    )
    red = redaction_verdict(bad.returncode, bad.stdout + bad.stderr, password)
    rows.append(
        (
            "fault 'supervisor removed' -> RED: the same start prints the Redis password",
            "the Redis password is in the log" in red,
            (red, bad.returncode),
        )
    )
    return rows
