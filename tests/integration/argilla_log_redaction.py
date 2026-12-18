# ruff: noqa: E501 -- the stand-in child and the fault table keep one statement per line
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

import ast
import json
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
    "migrate": '\tforwarding env SOVRA_ARGILLA_CHILD=migrate python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
    "server": '\tSOVRA_ARGILLA_CHILD=server exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
    "worker": '\tSOVRA_ARGILLA_CHILD=worker exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
}
# An Argilla process started any other way than through the supervisor.
UNSUPERVISED = re.compile(r"argilla_server (?:database|worker|server)|start_argilla_server|uvicorn")


# The variables that hold a store password or a URL carrying one, and the session key.
SENSITIVE = (
    "ARGILLA_REDIS_URL",
    "ARGILLA_DATABASE_URL",
    "ARGILLA_ELASTICSEARCH",
    "ARGILLA_AUTH_SECRET_KEY",
    "db_pw",
    "redis_pw",
    "search_pw",
)
_EXPANDS = re.compile(r"\$\{?(?:" + "|".join(SENSITIVE) + r")(?![A-Za-z0-9_])")
_ASSIGNMENT = re.compile(
    r"^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*=\"[^\"]*(?:\"[^\"]*\"[^\"]*)*\"\s*$"
)
_ENCODE = re.compile(r'\$\(q "\$\{?[A-Za-z_][A-Za-z0-9_]*\}?"\)')


def expansion_findings(text: str, tag: str) -> list[str]:
    """No line of the start script outside its heredocs prints or passes on a password, a URL
    carrying one, or the session key: a line that expands one of them is only an assignment
    (`NAME="..."`), whose only command is the URL encoder `$(q "$name")` (it prints into the
    assignment, never to the log)."""
    found = []
    for line in _outside_heredocs(text):
        if line.lstrip().startswith("#") or not _EXPANDS.search(line):
            continue
        rest = _ENCODE.sub("", line)
        if not _ASSIGNMENT.match(line) or "$(" in rest or "`" in rest:
            found.append(
                f"{tag}: a line expands a password, URL or key outside an assignment: {line.strip()}"
            )
    return found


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
    return found + expansion_findings(text, tag)


# -- behaviour against a stand-in child ------------------------------------------------------------

# The stand-in Argilla process (FTF-R008-P3a tests only), a Python script named `python` first on
# PATH; what it prints is the test's.
_CHILD = r"""
import json, os, signal, sys, time
mode = os.environ["FAKE_MODE"]
def put(fd, text):
    os.write(fd, text.encode("utf-8", "surrogateescape"))
if mode == "lines":
    put(1, "stdout raw %s and encoded %s\n" % (os.environ["FAKE_RAW"], os.environ["FAKE_ENC"]))
    put(2, "stderr partial line, no newline: %s" % os.environ["FAKE_ENC"])
elif mode == "splits":
    # Each case: the first part on both streams, a pause (so the supervisor reads it alone), then
    # the rest; every case ends its line.
    for n, (first, rest) in enumerate(json.load(open(os.environ["FAKE_CASES"], encoding="utf-8"))):
        put(1, "<%d:%s" % (n, first)); put(2, "<%d:%s" % (n, first))
        time.sleep(0.002)
        put(1, "%s>\n" % rest); put(2, "%s>\n" % rest)
elif mode == "adjacent":
    for line in json.loads(os.environ["FAKE_LINES"]):
        put(1, line + "\n"); put(2, line + "\n")
elif mode == "partial":
    put(1, "pending:%s" % os.environ["FAKE_RAW"]); put(2, "pending-err:%s" % os.environ["FAKE_ENC"])
    time.sleep(2)
    put(1, "\n")
elif mode == "exit":
    sys.exit(7)
elif mode == "killed":
    os.kill(os.getpid(), signal.SIGKILL)
elif mode == "signal":
    for signum, status in ((signal.SIGTERM, 42), (signal.SIGINT, 43), (signal.SIGHUP, 44)):
        signal.signal(signum, lambda s, _f, status=status: (put(1, "got %s\n" % signal.Signals(s).name), os._exit(status)))
    put(1, "ready\n")
    while True:
        time.sleep(0.05)
elif mode == "replay":
    time.sleep(3)
elif mode == "orphan":
    # A grandchild that ignores SIGTERM outlives this child (FTF-R008-P3b, P3a-A2): the supervisor,
    # as PID 1, must SIGKILL it about 10 s after its SIGTERM.
    if os.fork() == 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        time.sleep(120)
        os._exit(0)
    put(1, "ready\n")
"""

# The PID-1 cleanup's SIGKILL escalation, measured: the supervisor's whole run with an orphan that
# ignores SIGTERM. It waits 10 s, then kills; the bounds allow the child's start and the reap.
ESCALATION_SECONDS = (9.0, 13.5)
ESCALATION_BOUND = 18


def _pid1_escalation(
    program: str, env_extra: dict[str, str], bin_dir: Path
) -> tuple[int | None, float, str]:
    """Run the supervisor as PID 1 of a new PID namespace (`unshare`, as root, or through `sudo -n`
    on a CI runner) with the `orphan` stand-in child; return its exit status, its run time and
    its error output. Bounded: a supervisor that has not ended after ESCALATION_BOUND seconds is
    stopped (unshare --kill-child takes the namespace with it)."""
    env = {**os.environ, **env_extra, "SOVRA_ARGILLA_CHILD": "worker", "FAKE_MODE": "orphan"}
    launch = [] if os.geteuid() == 0 else ["sudo", "-n", "-E"]
    path = f"PATH={bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    began = time.monotonic()
    try:
        proc = subprocess.Popen(
            [
                *launch,
                "env",
                path,
                "unshare",
                "--pid",
                "--fork",
                "--kill-child",
                sys.executable,
                "-c",
                program,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
    except OSError as e:
        return None, 0.0, f"cannot start a PID namespace: {e}"
    try:
        _out, err = proc.communicate(timeout=ESCALATION_BOUND)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            _out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            _out, err = proc.communicate()
        return None, time.monotonic() - began, "still running after the bound"
    return proc.returncode, time.monotonic() - began, err.decode(errors="replace")[-300:]


# FTF-R008-P3a-F2/F3: the start script as PID 1, stopped in its preamble, during a step or after
# one, and the owner step's output kept out of the log.
STOP_BOUND = 20
_STEP_STAND_IN = r"""
import os, signal, sys, time
args = sys.argv[1:]
steps = {
    ("-m", "argilla_server", "database", "migrate"): "migrate",
    ("-",): "owner",
    ("-m", "argilla_server", "worker", "--num-workers", "1"): "worker",
}
step = steps.get(tuple(args))
if step is None and args[:1] == ["-c"] and "SOVRA_Q_VALUE" in args[1]:
    step = "quote"  # the script quoting a secret for a URL, in its preamble
target = os.environ.get("FAKE_STOP_AT")
fired = os.environ["FAKE_STEP_LOG"] + ".fired"
stop_here = bool(target) and step == target and not os.path.exists(fired)


def log(name):
    with open(os.environ["FAKE_STEP_LOG"], "a") as out:
        out.write(name + "\n")


if step == "owner":
    # The owner step's own program runs up to its first argilla_server import (its signal set-up),
    # read from stdin as the real `python -` reads it.
    exec(sys.stdin.read().split("from argilla_server", 1)[0])
    if os.environ.get("FAKE_CANARY"):
        # What the real step's output names: the owner's API key, on both streams.
        key = open("/run/secrets/sovra_argilla_owner_api_key").read()
        print("created owner with api key", key, flush=True)
        print("api key:", key, file=sys.stderr, flush=True)
if step is not None and (step != "quote" or stop_here):
    log(step)
if step is not None and step == os.environ.get("FAKE_SLOW_STEP") and not stop_here:
    # FTF-R008-P3a-F4 Q1: a step that a stop which came before it must not let run to its end:
    # told, it says so and ends; untold, it finishes after 3 s.
    def told(signum, _frame):
        log(step + "-told")
        sys.exit(128 + signum)

    for each in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(each, told)
    time.sleep(3)
    log(step + "-done")
    sys.exit(0)
if stop_here:
    open(fired, "w").close()
    signum = int(os.environ["FAKE_STOP_SIGNAL"])
    mode = os.environ.get("FAKE_STOP_MODE", "hang")
    if mode == "ignore":
        signal.signal(signum, signal.SIG_IGN)  # the step ends well; the stop is the script's
    if mode == "drain":
        # FTF-R008-P3a-F4 Q2: a step that takes a moment to stop cleanly; the start script (PID 1)
        # must wait for it, or the namespace ends and the step is killed mid-way.
        def drain(got, _frame):
            time.sleep(1)
            log(step + "-drained")
            sys.exit(128 + got)

        signal.signal(signum, drain)
        mode = "hang"
    # The stop arrives at the container's PID 1 -- the start script. It is sent from inside the
    # namespace: the kernel drops it the same way when PID 1 has no handler.
    os.kill(1, signum)
    if mode == "hang":
        time.sleep(HANG_SECONDS)
        sys.exit(0)
if step is None and os.getpid() == 1 and os.environ.get("FAKE_POST_EXEC_STOP"):
    # FTF-R008-P3a-F4 (S1): the start script has exec'd the supervisor; a helper stops PID 1 the
    # moment the supervisor's TERM handler is in place (SigCgt), and logs how long that took.
    began = time.monotonic()
    me = os.readlink("/proc/self")  # this process in /proc's (the host's) numbering
    if os.fork() == 0:
        while True:
            with open("/proc/%s/status" % me) as status:
                caught = next(l for l in status if l.startswith("SigCgt:")).split()[1]
            if int(caught, 16) & (1 << (signal.SIGTERM - 1)):
                break
            time.sleep(0.0005)
        log("handler-after-ms %d" % ((time.monotonic() - began) * 1000))
        os.kill(1, signal.SIGTERM)
        os._exit(0)
if step is None or step == "quote":  # the supervisor itself and the quoting: the real interpreter
    os.execv(os.environ["SOVRA_REAL_PYTHON"], [os.environ["SOVRA_REAL_PYTHON"], *args])
sys.exit(0)  # every other step succeeds at once
""".replace("HANG_SECONDS", str(STOP_BOUND + 10))
_STOP_SECRETS = (
    "sovra_db_argilla",
    "sovra_redis_argilla",
    "sovra_opensearch_argilla",
    "sovra_argilla_auth_secret_key",
    "sovra_argilla_owner_password",
    "sovra_argilla_owner_api_key",
)


def start_as_pid1(
    script: str, role: str, fake: dict[str, str]
) -> tuple[int | None, float, str, str, str]:
    """Run the start script (`role`: server or worker) as PID 1 of a new PID and mount namespace
    (`unshare`, as root or through `sudo -n` on a CI runner), its Secret files on a private /run
    and a stand-in `python` for its steps, set by `fake` (FAKE_STOP_AT, FAKE_STOP_SIGNAL,
    FAKE_STOP_MODE hang|ignore|continue, FAKE_CANARY). Return the exit status (None if still
    running after STOP_BOUND seconds, then stopped), the seconds taken, the steps the stand-in
    saw, and what the container's log would carry: stdout and stderr. The last item is the owner
    API key written to the Secret file."""
    with tempfile.TemporaryDirectory(prefix="sovra-p3a-f3-") as tmp:
        root = Path(tmp)
        (root / "start.sh").write_text(script, encoding="utf-8")
        secrets_dir = root / "secrets"
        secrets_dir.mkdir()
        values = {name: secrets.token_urlsafe(24) for name in _STOP_SECRETS}
        for name, value in values.items():
            (secrets_dir / name).write_text(value, encoding="utf-8")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        stand_in = bin_dir / "python"
        stand_in.write_text(f"#!{sys.executable}\n{_STEP_STAND_IN}", encoding="utf-8")
        stand_in.chmod(0o755)
        log = root / "steps"
        log.touch()
        wrapper = (
            'mount -t tmpfs tmpfs /run && mkdir /run/secrets && cp "$1"/* /run/secrets/ '
            '&& exec /bin/bash "$2" "$3"'
        )
        launch = [] if os.geteuid() == 0 else ["sudo", "-n", "-E"]
        env = {
            **os.environ,
            "SOVRA_REAL_PYTHON": sys.executable,
            "FAKE_STEP_LOG": str(log),
            # The settings the chart's pod spec gives (the compose script reads none of them).
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": "/etc/sovra/placement-ca/ca.crt",
            "SOVRA_DB_HOST": "postgres",
            "SOVRA_DB_PORT": "5432",
            **fake,
        }
        path = f"PATH={bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        began = time.monotonic()
        try:
            proc = subprocess.Popen(
                [
                    *launch,
                    "env",
                    path,
                    "unshare",
                    "--pid",
                    "--fork",
                    "--mount",
                    "--kill-child",
                    "/bin/bash",
                    "-c",
                    wrapper,
                    "wrapper",
                    str(secrets_dir),
                    str(root / "start.sh"),
                    role,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
        except OSError as e:
            return None, 0.0, "", f"cannot start a PID namespace: {e}", ""
        try:
            out, err = proc.communicate(timeout=STOP_BOUND)
            code: int | None = proc.returncode
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            code = None
        took = time.monotonic() - began
        logged = out.decode(errors="replace") + err.decode(errors="replace")
        steps = log.read_text(encoding="utf-8")
        return code, took, steps, logged, values["sovra_argilla_owner_api_key"]


def stop_during_step(script: str, step: str, signum: int) -> tuple[int | None, float, str, str]:
    """The `server` start stopped by `signum` while the named step (`migrate` or `owner`) runs
    and hangs: exit status, seconds, steps seen, the log's tail."""
    code, took, steps, logged, _key = start_as_pid1(
        script, "server", {"FAKE_STOP_AT": step, "FAKE_STOP_SIGNAL": str(int(signum))}
    )
    return code, took, steps, logged[-300:]


STOP_CASES: tuple[tuple[str, int], ...] = (
    ("migrate", signal.SIGTERM),
    ("migrate", signal.SIGHUP),
    ("owner", signal.SIGTERM),
    ("owner", signal.SIGINT),
)


def stop_findings(
    script: str, tag: str, cases: tuple[tuple[str, int], ...] = STOP_CASES
) -> list[str]:
    """FTF-R008-P3a-F2: a stop during the migration or the owner step ends the start script
    (PID 1) with 128 + the signal within the bound, instead of being dropped until SIGKILL."""
    found = []
    for step, signum in cases:
        name = signal.Signals(signum).name
        code, took, steps, err = stop_during_step(script, step, signum)
        if steps.split()[-1:] != [step]:
            found.append(f"{tag}: the {step} step was not reached ({code}, {steps!r}, {err!r})")
        elif code != 128 + signum:
            found.append(
                f"{tag}: {name} during the {step} step did not end the start script with "
                f"{128 + signum} ({code} after {took:.1f}s, {err!r})"
            )
    return found


# FTF-R008-P3a-F3: (role, where the stop lands, how the step takes it, signal, steps expected).
# "quote" is the preamble (the script quoting a secret, before any step); "ignore" is a step that
# ignores the stop and ends well, so the stop lands between it and what follows.
BETWEEN_CASES: tuple[tuple[str, str, str, int, list[str]], ...] = (
    ("server", "quote", "continue", signal.SIGTERM, ["quote"]),
    ("worker", "quote", "continue", signal.SIGHUP, ["quote"]),
    ("server", "migrate", "ignore", signal.SIGTERM, ["migrate"]),
    ("server", "owner", "ignore", signal.SIGINT, ["migrate", "owner"]),
)


def between_findings(
    script: str, tag: str, cases: tuple[tuple[str, str, str, int, list[str]], ...] = BETWEEN_CASES
) -> list[str]:
    """FTF-R008-P3a-F3: a stop in the preamble (before the migration, or before the worker's
    exec) or right after a step ends the start with 128 + the signal, and nothing after it runs."""
    found = []
    for role, where, mode, signum, expected in cases:
        name = signal.Signals(signum).name
        code, took, steps, logged, _key = start_as_pid1(
            script,
            role,
            {"FAKE_STOP_AT": where, "FAKE_STOP_SIGNAL": str(int(signum)), "FAKE_STOP_MODE": mode},
        )
        if code != 128 + signum or steps.split() != expected:
            found.append(
                f"{tag}: {name} at {where} ({role}) did not end the start with {128 + signum} "
                f"before the next step ({code} after {took:.1f}s, steps {steps.split()}, "
                f"{logged[-200:]!r})"
            )
    return found


def drain_findings(script: str, tag: str) -> list[str]:
    """FTF-R008-P3a-F4 Q2: a stop during a step waits for that step to finish stopping: the step
    traps the signal, takes 1 s and records that it drained, and that record exists once the
    start script (PID 1) has ended -- with 128 + the signal, within the bound."""
    found = []
    for step, signum in (("migrate", signal.SIGTERM), ("owner", signal.SIGTERM)):
        code, took, steps, logged, _key = start_as_pid1(
            script,
            "server",
            {"FAKE_STOP_AT": step, "FAKE_STOP_SIGNAL": str(int(signum)), "FAKE_STOP_MODE": "drain"},
        )
        if f"{step}-drained" not in steps.split() or code != 128 + signum:
            found.append(
                f"{tag}: the start script did not wait for the {step} step to drain "
                f"({code} after {took:.1f}s, steps {steps.split()}, {logged[-200:]!r})"
            )
    return found


def replay_findings(script: str, tag: str) -> list[str]:
    """FTF-R008-P3a-F4 Q1: a stop that came before a step started is delivered to that step: the
    stop lands in the preamble, and the migration (which would run 3 s if left alone) does not
    run to its end; the start ends with 128 + the signal within the bound."""
    code, took, steps, logged, _key = start_as_pid1(
        script,
        "server",
        {
            "FAKE_STOP_AT": "quote",
            "FAKE_STOP_SIGNAL": str(int(signal.SIGTERM)),
            "FAKE_STOP_MODE": "continue",
            "FAKE_SLOW_STEP": "migrate",
        },
    )
    if "migrate-done" in steps.split() or code != 128 + signal.SIGTERM or took > 2.5:
        return [
            f"{tag}: a stop before the migration was not replayed to it ({code} after "
            f"{took:.1f}s, steps {steps.split()}, {logged[-200:]!r})"
        ]
    return []


def post_exec_findings(script: str, tag: str) -> list[str]:
    """FTF-R008-P3a-F4 (S1): a stop that reaches the supervisor right after the start script has
    exec'd it -- as soon as its handlers are in place, before its other imports, its secrets and
    its child -- ends the start promptly with 128 + the signal (worker role, a worker that would
    run 3 s if left alone)."""
    code, took, steps, logged, _key = start_as_pid1(
        script, "worker", {"FAKE_POST_EXEC_STOP": "1", "FAKE_SLOW_STEP": "worker"}
    )
    seen = steps.split()
    if (
        code != 128 + signal.SIGTERM
        or took > 2.5
        or "worker-done" in seen
        or "handler-after-ms" not in seen
    ):
        return [
            f"{tag}: a stop right after the supervisor's exec did not end the start promptly "
            f"({code} after {took:.1f}s, steps {seen}, {logged[-200:]!r})"
        ]
    return []


def pre_exec_findings(script: str, tag: str) -> list[str]:
    """FTF-R008-P3a-F3/F4: a stop recorded just before the final exec ends the start (128 + the
    signal) instead of being lost in the exec: the script's own traps, stop_if_asked and the
    lines of each branch from its last step on, with the stop sent right before them and a
    stand-in `python` that says if it was exec'd."""
    found = []
    tails = {
        "server": ("\tunset USERNAME PASSWORD API_KEY\n", "SOVRA_ARGILLA_CHILD=server exec python"),
        "worker": (
            "\tstop_if_asked\n\tSOVRA_ARGILLA_CHILD=worker",
            "SOVRA_ARGILLA_CHILD=worker exec python",
        ),
    }
    with tempfile.TemporaryDirectory(prefix="sovra-p3a-f4-") as tmp:
        stub = Path(tmp) / "python"
        stub.write_text("#!/bin/sh\necho EXECED\n", encoding="utf-8")
        stub.chmod(0o755)
        for role, (first, last) in tails.items():
            if first not in script or last not in script:
                found.append(f"{tag}: the {role} branch's tail is not in the script")
                continue
            start = script.index(first)
            end = script.index("\n", script.index(last, start)) + 1
            harness = (
                "set -euo pipefail\n"
                + forwarding_function(script)
                + "kill -TERM $$\n"
                + script[start:end]
                + "echo FELL-THROUGH\n"
            )
            run = subprocess.run(
                ["/bin/bash", "-c", harness],
                capture_output=True,
                text=True,
                timeout=10,
                env={**os.environ, "PATH": f"{tmp}{os.pathsep}{os.environ.get('PATH', '')}"},
            )
            if run.returncode != 128 + signal.SIGTERM or "EXECED" in run.stdout:
                found.append(
                    f"{tag}: a stop just before the {role} exec did not end the start with "
                    f"{128 + signal.SIGTERM} ({run.returncode}, {run.stdout.strip()!r})"
                )
    return found


def forwarding_function(script: str) -> str:
    """The `forwarding` function and the stop handling it uses, cut from a start script."""
    start = script.index('stop="" child=""')
    trap_end = script.index("stop_if_asked() {")
    trap_end = script.index("\n", trap_end) + 1
    body_start = script.index("forwarding() {")
    body_end = script.index("\n}\n", body_start) + 3
    return script[start:trap_end] + script[body_start:body_end]


def orphan_wait_findings(script: str, tag: str) -> list[str]:
    """FTF-R008-P3a-F4 Q3: when `wait` answers 127 (the pid is no longer this shell's child) the
    wait loop ends, even if some process now holds that pid (`kill -0` succeeds). Run against the
    script's own `forwarding`, with `wait` answering 127 and every pid alive."""
    harness = (
        "set -euo pipefail\n"
        + forwarding_function(script)
        + "wait() { return 127; }\n"
        + 'kill() { [ "$1" = -0 ] && return 0; command kill "$@"; }\n'
        + 'forwarding true || echo "loop-ended $?"\n'
    )
    try:
        run = subprocess.run(
            ["/bin/bash", "-c", harness], capture_output=True, text=True, timeout=5
        )
    except subprocess.TimeoutExpired:
        return [f"{tag}: the wait loop spins when wait answers 127 and the pid is alive"]
    if "loop-ended 127" not in run.stdout:
        return [
            f"{tag}: forwarding did not return when wait answered 127 ({run.returncode}, {run.stderr[-200:]!r})"
        ]
    return []


def owner_output_findings(script: str, tag: str) -> list[str]:
    """FTF-R008-P3a-F3: the owner step's output -- which names the owner's API key -- reaches no
    line of the container's log (the start script's stdout and stderr). The stand-in step prints
    the key from its Secret file on both streams; the start then goes on to the server's exec."""
    code, _took, steps, logged, key = start_as_pid1(script, "server", {"FAKE_CANARY": "1"})
    if steps.split()[:2] != ["migrate", "owner"]:
        return [f"{tag}: the owner step was not reached ({code}, {steps.split()}, {logged!r})"]
    if key in logged:
        return [f"{tag}: the owner's API key reached the container's log"]
    return []


def _run_supervisor(
    program: str,
    mode: str,
    env_extra: dict[str, str],
    bin_dir: Path,
    send: int | None = None,
    pending: int | None = None,
    timings: dict[str, object] | None = None,
) -> tuple[int | None, str, str, float | None]:
    """Run the supervisor (role `worker`: the stand-in `python` on PATH) and return its exit
    status, stdout, stderr and, for `partial`, the seconds until the first byte of each stream.
    `send` is a signal sent once the child says ready; `pending` a signal already pending (and
    blocked) when the supervisor starts, as one that arrives before its child exists. `timings`,
    when given, is filled with the seconds since the start at which the child said ready, the
    signal was sent and the run ended, whether the read bound was reached, and what the streams
    carried after it (read until the supervisor ends or is killed): a later "got SIG..." means a
    slow run, none means the signal was lost (FTF-R008-P3a-F1)."""

    def hold_pending() -> None:
        if pending is not None:
            signal.pthread_sigmask(signal.SIG_BLOCK, {pending})
            os.kill(os.getpid(), pending)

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
        preexec_fn=hold_pending if pending is not None else None,  # noqa: PLW1509 -- no threads here
    )
    assert proc.stdout is not None and proc.stderr is not None
    out, err = b"", b""
    first: float | None = None
    began = time.monotonic()
    streams = {proc.stdout.fileno(): "out", proc.stderr.fileno(): "err"}
    seen = set()
    signalled = False
    ready_at: float | None = None
    sent_at: float | None = None
    bound = 15 if mode == "splits" else 8
    while streams and time.monotonic() - began < bound:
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
        if ready_at is None and b"ready" in out:
            ready_at = time.monotonic() - began
        if send is not None and not signalled and b"ready" in out:
            proc.send_signal(send)
            sent_at = time.monotonic() - began
            signalled = True
    bound_reached = bool(streams)
    try:
        code: int | None = proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = None
    elapsed = time.monotonic() - began
    if timings is not None:
        late = b""
        for fd in list(streams):
            try:
                os.set_blocking(fd, False)
                late += os.read(fd, 65536)
            except (BlockingIOError, OSError):
                pass
        timings.update(
            ready_at=None if ready_at is None else round(ready_at, 2),
            sent_at=None if sent_at is None else round(sent_at, 2),
            ended_at=round(elapsed, 2),
            bound_reached=bound_reached,
            killed=code is None,
            after_bound=late.decode(errors="replace")[-200:],
        )
    if mode == "replay":
        first = elapsed
    return code, out.decode(errors="replace"), err.decode(errors="replace"), first


def secret_forms_for_test(raw: str) -> list[str]:
    """Every form of a password the supervisor must catch, computed here independently: raw, URL
    encoded (all reserved, and keeping '/'), plus-encoded, Python- and JSON-escaped, and the
    encoded form with its percent escapes in lower and in mixed case."""
    enc = urllib.parse.quote(raw, safe="")
    lower = re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), enc)
    mixed = re.sub(r"%[0-9A-Fa-f]{2}", lambda m: m.group()[:2].lower() + m.group()[2].upper(), enc)
    forms = [
        raw,
        enc,
        urllib.parse.quote(raw),
        urllib.parse.quote_plus(raw),
        repr(raw)[1:-1],
        json.dumps(raw)[1:-1],
        lower,
        mixed,
    ]
    return list(dict.fromkeys(forms))


def _password() -> str:
    # Generated per run; the tail holds every character the encoders treat differently.
    return "Aa1-" + secrets.token_urlsafe(6) + "/+:@ %\\\"'é"


def blocking_wait_findings(program: str, tag: str) -> list[str]:
    """FTF-R008-P3a-F1/F2: the supervisor never blocks waiting for a child. A blocking wait loses
    a signal that lands between the interpreter's last signal check and the system call: the C
    handler only sets a flag, the call does not return, and the child is never told. The window
    is too narrow to hit on demand, so it is pinned on the program itself: every wait is a direct
    `os.waitpid(..., os.WNOHANG)` call (no os.wait/wait3/wait4, no waitpid by another name), and
    every loop that polls sleeps 0.01-0.5 s in its `if pid == 0:` branch (no busy spin, a bounded
    delay; FTF-R008-P3a-F3)."""
    try:
        tree = ast.parse(program)
    except SyntaxError:
        return []
    found = []
    polls: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "waitpid":
                flags = node.args[1] if len(node.args) > 1 else None
                if (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "os"
                    and isinstance(flags, ast.Attribute)
                    and isinstance(flags.value, ast.Name)
                    and flags.value.id == "os"
                    and flags.attr == "WNOHANG"
                ):
                    polls.add(id(node))
                    continue
                found.append(
                    f"{tag}: the supervisor blocks in waitpid (line {node.lineno}), where a "
                    "signal that lands just before the call is not forwarded until the child "
                    "exits"
                )
    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Attribute) and node.attr in ("wait", "wait3", "wait4", "waitpid"):
            if isinstance(node.value, ast.Name) and node.value.id == "os":
                name = f"os.{node.attr}"
        elif isinstance(node, ast.Name) and node.id in ("waitpid", "wait3", "wait4"):
            name = node.id
        elif isinstance(node, ast.alias) and node.name in ("wait", "wait3", "wait4", "waitpid"):
            name = node.name
        if name is None:
            continue
        parent_ok = any(
            isinstance(call, ast.Call) and call.func is node and id(call) in polls
            for call in ast.walk(tree)
        )
        if not parent_ok:
            found.append(
                f"{tag}: the supervisor waits for a child other than by polling os.waitpid "
                f"with os.WNOHANG ({name}, line {getattr(node, 'lineno', '?')})"
            )
    for loop in ast.walk(tree):
        if not isinstance(loop, ast.While):
            continue
        inner = [n for stmt in loop.body for n in ast.walk(stmt)]
        if not any(id(n) in polls for n in inner):
            continue
        # The sleep sits in the branch taken when no child has ended (`if pid == 0:`): a sleep
        # anywhere else in the loop -- or in a branch that never runs -- leaves a busy spin.
        idle = [
            n
            for n in inner
            if isinstance(n, ast.If)
            and isinstance(n.test, ast.Compare)
            and isinstance(n.test.left, ast.Name)
            and n.test.left.id == "pid"
            and len(n.test.ops) == 1
            and isinstance(n.test.ops[0], ast.Eq)
            and isinstance(n.test.comparators[0], ast.Constant)
            and n.test.comparators[0].value == 0
        ]
        sleeps = [
            n.args[0].value
            for branch in idle
            for stmt in branch.body
            for n in ast.walk(stmt)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "sleep"
            and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "time"
            and n.args
            and isinstance(n.args[0], ast.Constant)
            and isinstance(n.args[0].value, int | float)
        ]
        if len(idle) != 1 or not any(0.01 <= value <= 0.5 for value in sleeps):
            found.append(
                f"{tag}: the supervisor's wait loop at line {loop.lineno} does not sleep "
                f"0.01-0.5 s in its `if pid == 0:` branch ({len(idle)} such branch(es), sleeps "
                f"{sleeps}): a busy spin or an unbounded delay"
            )
    return found


def handler_order_findings(program: str, tag: str) -> list[str]:
    """FTF-R008-P3a-F4 (S1): the supervisor's stop handlers are installed before any import but
    `os` and `signal`. Exec'd as PID 1 it drops a stop it has no handler for, so every statement
    run before the handlers -- the other imports above all -- widens that window."""
    try:
        tree = ast.parse(program)
    except SyntaxError:
        return []
    install = None
    first_other_import = None
    for index, stmt in enumerate(tree.body):
        names: list[str] = []
        if isinstance(stmt, ast.Import):
            names = [alias.name for alias in stmt.names]
        elif isinstance(stmt, ast.ImportFrom):
            names = [stmt.module or ""]
        if names and first_other_import is None and set(names) - {"os", "signal"}:
            first_other_import = index
        installs = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "signal"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "signal"
            for node in ast.walk(stmt)
        )
        if installs and install is None:
            install = index
    if install is None:
        return [f"{tag}: the supervisor installs no stop handler at its top level"]
    if first_other_import is not None and first_other_import < install:
        return [
            f"{tag}: the supervisor imports other modules (statement {first_other_import + 1}) "
            f"before it installs its stop handlers (statement {install + 1}): a stop that lands "
            "in between is dropped while it is PID 1"
        ]
    return []


def behaviour_findings(program: str | None, tag: str, first_only: bool = False) -> list[str]:
    """The supervisor program against the stand-in child: every form of every store password and
    the session key, whole and split at every offset, on both streams; an unterminated line and a
    pending partial line; signals (forwarded, and one pending before the child existed) and exit
    statuses."""
    if not program:
        return [f"{tag}: no supervisor program to run"]
    found: list[str] = blocking_wait_findings(program, tag) + handler_order_findings(program, tag)
    redis_pw, db_pw, search_pw = _password(), _password(), _password()
    key = secrets.token_urlsafe(24)
    # The Redis URL writes its password in a form none of the encoders produce (its first letter
    # percent-encoded too), so the form "as written in the URL" is a case of its own.
    enc = "%41" + urllib.parse.quote(redis_pw, safe="")[1:]
    base = {
        "ARGILLA_REDIS_URL": f"redis://argilla:{enc}@127.0.0.1:1/0?socket_connect_timeout=5",
        "ARGILLA_DATABASE_URL": f"postgresql://argilla:{urllib.parse.quote(db_pw, safe='')}@db:5432/argilla",
        "ARGILLA_ELASTICSEARCH": f"https://argilla:{urllib.parse.quote(search_pw, safe='')}@os:9200",
        "ARGILLA_AUTH_SECRET_KEY": key,
        "FAKE_RAW": redis_pw,
        "FAKE_ENC": enc,
    }
    secrets_forms = {
        "the Redis password": [enc, *secret_forms_for_test(redis_pw)],
        "the database password": secret_forms_for_test(db_pw),
        "the OpenSearch password": secret_forms_for_test(search_pw),
        "the session key": [key],
    }

    def leaked(text: str) -> bool:
        return any(f in text for forms in secrets_forms.values() for f in forms)

    with tempfile.TemporaryDirectory(prefix="sovra-p3a-") as tmp:
        bin_dir = Path(tmp)
        child = bin_dir / "python"
        child.write_text(f"#!{sys.executable}\n{_CHILD}", encoding="utf-8")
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

        if first_only and found:
            return found
        # Every form, whole and split at every offset, on both streams.
        cases: list[tuple[str, str, str]] = []
        for what, forms in secrets_forms.items():
            for form in forms:
                cases += [(what, form[:k], form[k:]) for k in range(len(form))]
        case_file = bin_dir / "cases.json"
        case_file.write_text(json.dumps([[a, b] for _w, a, b in cases]), encoding="utf-8")
        code, out, err, _ = _run_supervisor(
            program, "splits", {**base, "FAKE_CASES": str(case_file)}, bin_dir
        )
        for name, got in (("stdout", out), ("stderr", err)):
            lines = got.splitlines()
            bad = [
                f"{cases[n][0]} split at {len(cases[n][1])}"
                for n in range(len(cases))
                if n >= len(lines) or lines[n] != f"<{n}:{MARKER}>"
            ]
            if bad or len(lines) != len(cases):
                found.append(
                    f"{tag}: on {name}, {len(bad)} of {len(cases)} whole or split forms are not "
                    f"redacted (first: {bad[:3]})"
                )

        if first_only and found:
            return found
        # A password right after text the old whole-buffer escape view rewrote ('%', '%' and a
        # hex digit), and passwords that are part of the marker (a redaction that searched its own
        # marker again never ended), each on both streams, within the run's bound.
        for label, password, lines in (
            ("after '%'", "ab" + secrets.token_hex(9), ["100%{pw}", "x%a{pw}"]),
            ("after '%2'", "f" + secrets.token_hex(9), ["%2{pw}"]),
            ("equal to 'red'", "red", ["a {pw} b", "{pw}acted {pw}"]),
            ("equal to 'redacted'", "redacted", ["the {pw} word", "[{pw}]"]),
        ):
            shown = [line.format(pw=password) for line in lines]
            env = {
                **base,
                "ARGILLA_REDIS_URL": f"redis://argilla:{password}@127.0.0.1:1/0",
                "FAKE_LINES": json.dumps(shown),
            }
            want = "".join(line.replace(password, MARKER) + "\n" for line in shown)
            code, out, err, _ = _run_supervisor(program, "adjacent", env, bin_dir)
            if code != 0 or out != want or err != want:
                found.append(
                    f"{tag}: a password {label} is not redacted, or the run did not end "
                    f"({code}, {out[-120:]!r}, {err[-120:]!r})"
                )
                if first_only:
                    return found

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

        if first_only and found:
            return found
        code, *_ = _run_supervisor(program, "exit", base, bin_dir)
        if code != 7:
            found.append(f"{tag}: the child's exit status 7 became {code}")
        code, *_ = _run_supervisor(program, "killed", base, bin_dir)
        if code != 128 + signal.SIGKILL:
            found.append(
                f"{tag}: a child killed by SIGKILL did not give {128 + signal.SIGKILL} ({code})"
            )
        if first_only and found:
            return found
        for signum, status in ((signal.SIGTERM, 42), (signal.SIGINT, 43), (signal.SIGHUP, 44)):
            name = signal.Signals(signum).name
            timings: dict[str, object] = {}
            code, out, err, _ = _run_supervisor(
                program, "signal", base, bin_dir, send=signum, timings=timings
            )
            if f"got {name}" not in out or code != status:
                # FTF-R008-P3a-F1: the phases (ready, sent, ended; whether the bound was reached
                # and the run killed), what came after the bound, and the supervisor's stderr, so
                # a slow run and a lost signal read differently.
                found.append(
                    f"{tag}: {name} is not forwarded to the child ({code}, {out!r}; phases "
                    f"{timings}; stderr tail {err[-300:]!r})"
                )
                if first_only:
                    return found
        if first_only and found:
            return found
        code, out, err, took = _run_supervisor(
            program, "replay", base, bin_dir, pending=signal.SIGTERM
        )
        if code != 128 + signal.SIGTERM or took is None or took > 2:
            found.append(
                f"{tag}: a SIGTERM that came before the child existed is not replayed to it "
                f"({code}, {took})"
            )

        if first_only and found:
            return found
        no_pw = {**base, "ARGILLA_REDIS_URL": "redis://argilla@127.0.0.1:1/0"}
        code, out, err, _ = _run_supervisor(program, "lines", no_pw, bin_dir)
        if code == 0 or "stdout raw" in out:
            found.append(f"{tag}: the supervisor ran a child with no Redis password to redact")

        if first_only and found:
            return found
        # Last (it takes about 10 s): as PID 1, an orphan that ignores SIGTERM is SIGKILLed about
        # 10 s after the SIGTERM, and the supervisor ends with its child's status.
        code, took, err = _pid1_escalation(program, base, bin_dir)
        low, high = ESCALATION_SECONDS
        if code != 0 or not low <= took <= high:
            found.append(
                f"{tag}: as PID 1, an orphan that ignores SIGTERM is not SIGKILLed about 10 s after it ({code}, {took:.1f} s, {err!r})"
            )
    return found


# Faults on the supervisor program (label, old, new); each must turn behaviour_findings RED.
# Not here, and why: `longest - 1` -> `longest` is an equivalent mutant (a held tail as long as the
# longest form would be a whole form, already replaced); dropping the start-up SIG_UNBLOCK is
# equivalent too (the pending signal is then delivered at the later unblock, to the same handler,
# after the child exists); the pump threads' blocked mask closes a scheduling race that no test can
# provoke on demand. The PID-1 cleanup's SIGKILL escalation is run as PID 1 of a PID namespace
# (FTF-R008-P3b, P3a-A2); its SIGTERM to the leftovers is proven live in the real image.
PROGRAM_FAULTS: tuple[tuple[str, str, str], ...] = (
    (
        "the filter cut",
        "        pending = whole.sub(MARKER, pending + chunk)\n",
        "        pending = pending + chunk\n",
    ),
    (
        "the buffer upper-cased around '%' before matching (round 2's escape view)",
        "        pending = whole.sub(MARKER, pending + chunk)\n",
        '        pending = whole.sub(MARKER, re.sub(rb"%[0-9a-fA-F]{1,2}", lambda m: m.group().upper(), pending + chunk))\n',
    ),
    (
        "redaction searches its own marker again",
        "        pending = whole.sub(MARKER, pending + chunk)\n",
        "        pending = pending + chunk\n        while whole.search(pending):\n            pending = whole.sub(MARKER, pending)\n",
    ),
    (
        "no hold-back of a possible secret prefix",
        "                hold = size\n",
        "                hold = 0\n",
    ),
    ("the hold-back one byte short (longest - 2)", "longest - 1), 0, -1)", "longest - 2), 0, -1)"),
    ("no one-byte hold-back (range stop 1)", "longest - 1), 0, -1)", "longest - 1), 1, -1)"),
    (
        "partial lines held to their newline",
        "        cut = len(pending) - hold\n",
        '        cut = pending.rfind(b"\\n") + 1\n',
    ),
    ("stderr not filtered", "stderr=subprocess.PIPE)", "stderr=None)"),
    ("the form as written in the URL not redacted", "(written, raw, ", "(raw, "),
    ("the decoded password not redacted", "(written, raw, ", "(written, "),
    ("the '/'-keeping encoding not redacted", " urllib.parse.quote(raw),", ""),
    ("the plus encoding not redacted", "urllib.parse.quote_plus(raw), ", ""),
    ("the Python-escaped form not redacted", " repr(raw)[1:-1],", ""),
    ("the JSON-escaped form not redacted", ", json.dumps(raw)[1:-1]", ""),
    (
        "percent escapes matched in one case only",
        '                tokens.append(b"[" + bytes([c]).lower() + bytes([c]).upper() + b"]")\n',
        "                tokens.append(re.escape(bytes([c])))\n",
    ),
    ("the database password not redacted", ' "ARGILLA_DATABASE_URL",', ""),
    ("the OpenSearch password not redacted", ', "ARGILLA_ELASTICSEARCH")', ")"),
    ("the session key not redacted", "    if key:\n", "    if False:\n"),
    ("no signal forwarded", "            os.kill(child.pid, signum)\n", "            pass\n"),
    ("SIGHUP not forwarded", ", signal.SIGHUP}", "}"),
    (
        "a blocking waitpid in the main loop (P3a-F1)",
        "        pid, raw_status = os.waitpid(-1, os.WNOHANG)\n",
        "        pid, raw_status = os.waitpid(-1, 0)\n",
    ),
    (
        "the stop handlers installed after the other imports (P3a-F4)",
        "for signum in FORWARDED:\n    signal.signal(signum, forward)\n"
        "import json, re, subprocess, sys, threading, time, urllib.parse\n",
        "import json, re, subprocess, sys, threading, time, urllib.parse\n"
        "for signum in FORWARDED:\n    signal.signal(signum, forward)\n",
    ),
    (
        "waitpid called by another name (P3a-F2)",
        "        pid, raw_status = os.waitpid(-1, os.WNOHANG)\n",
        "        wait = os.waitpid\n        pid, raw_status = wait(-1, 0)\n",
    ),
    (
        "os.wait() in the main loop (P3a-F2)",
        "        pid, raw_status = os.waitpid(-1, os.WNOHANG)\n",
        "        pid, raw_status = os.wait()\n",
    ),
    (
        "the main loop polls in a busy spin (P3a-F2)",
        "        time.sleep(0.05)\n        continue\n",
        "        continue\n",
    ),
    (
        "a signal before the child not replayed",
        "        os.kill(child.pid, signum)\nstatus = 1\n",
        "        pass\nstatus = 1\n",
    ),
    ("the exit status dropped", "sys.exit(128 - status if status < 0 else status)", "sys.exit(0)"),
    (
        "the PID-1 SIGKILL escalation after 600 s, not 10 s (P3a-A2)",
        "    deadline = time.monotonic() + 10\n",
        "    deadline = time.monotonic() + 600\n",
    ),
    (
        "a signal's status dropped",
        "sys.exit(128 - status if status < 0 else status)",
        "sys.exit(abs(status))",
    ),
)


def program_faults(
    program: str, tag: str, labels: tuple[str, ...] | None = None
) -> list[tuple[str, bool]]:
    """(label, RED?) for each fault in PROGRAM_FAULTS (or the named ones); a fault whose anchor is
    not in the program is not RED."""
    rows = []
    for label, old, new in PROGRAM_FAULTS:
        if labels is not None and label not in labels:
            continue
        faulty = program.replace(old, new)
        rows.append(
            (label, faulty != program and bool(behaviour_findings(faulty, tag, first_only=True)))
        )
    return rows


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


def url_echoed(text: str) -> str:
    """The fault A4: the worker's Redis URL printed to stderr before the worker starts."""
    return text.replace(
        LAUNCHES["worker"], '\techo "$ARGILLA_REDIS_URL" >&2\n' + LAUNCHES["worker"]
    )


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
