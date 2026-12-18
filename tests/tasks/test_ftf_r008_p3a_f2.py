#!/usr/bin/env python3
"""FTF-R008-P3a-F2 -- a stop is never lost at Argilla's start, and the signal finding reads true.

F2A until its final exec, the Argilla start script (both placements) is the container's PID 1,
    and the kernel drops a signal sent to a PID 1 with no handler for it. Run as PID 1 of a new
    PID namespace with a stand-in for the step, a SIGTERM or SIGHUP during the migration and a
    SIGTERM or SIGINT during the owner step end the script with 128 + the signal within the bound;
F2B each part of that is RED when taken away: the migration run without `forwarding`, the owner
    step run without it, the owner step leaving SIGINT ignored, and its stdin not passed on;
F2C the S22 finding tells a slow run from a lost one, on its content: a supervisor that forwards
    late (after the read bound) shows the bound reached, not killed, a "got SIGHUP" after the
    bound and its own stderr line in the tail; one that never forwards shows the bound reached,
    killed, and nothing after the bound;
F2D the supervisor's wait is pinned on the program: waitpid by another name, os.wait() and a
    poll loop with no sleep (a busy spin) are each RED, and the honest program has no finding.
F2A and F2B need root or `sudo -n` (a PID and mount namespace), as P3b's PID-1 escalation does.
"""

from __future__ import annotations

import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/integration"))

import argilla_log_redaction as redaction  # noqa: E402

RESULTS: list[bool] = []


def check(cid: str, what: str, ok: bool) -> None:
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} [{cid}] {what}")


def _signal_finding(program: str, tag: str) -> str:
    found = [f for f in redaction.behaviour_findings(program, tag) if "SIGHUP is not" in f]
    return found[0] if found else ""


def main() -> int:
    scripts = {
        "compose": (ROOT / "infra/internal/argilla/start.sh").read_text(encoding="utf-8"),
        "chart": (ROOT / "infra/internal/helm/files/argilla/start.sh").read_text(encoding="utf-8"),
    }
    for where, script in scripts.items():
        found = redaction.stop_findings(script, f"F2A {where}")
        check(
            "F2A", f"the {where} start script ends on a stop during each step ({found})", not found
        )

    compose = scripts["compose"]
    faults = (
        (
            "the migration run without forwarding",
            '\tforwarding env SOVRA_ARGILLA_CHILD=migrate python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
            '\tSOVRA_ARGILLA_CHILD=migrate python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
            (("migrate", signal.SIGTERM),),
        ),
        (
            "the owner step run without forwarding",
            "\tif ! forwarding python - > /dev/null 2>&1 <<'PY'\n",
            "\tif ! python - > /dev/null 2>&1 <<'PY'\n",
            (("owner", signal.SIGTERM),),
        ),
        (
            "the owner step leaving SIGINT ignored",
            "signal.signal(signal.SIGINT, signal.default_int_handler)\n",
            "",
            (("owner", signal.SIGINT),),
        ),
        (
            "the owner step's stdin not passed on",
            '\t"$@" <&0 &\n',
            '\t"$@" &\n',
            (("owner", signal.SIGINT),),
        ),
    )
    for label, old, new, cases in faults:
        ok_anchor = compose.count(old) == 1
        found = (
            redaction.stop_findings(compose.replace(old, new), "F2B", cases) if ok_anchor else []
        )
        check("F2B", f"fault '{label}' is RED ({found[:1]})", ok_anchor and bool(found))

    program = redaction.supervisor_program(compose) or ""
    check("F2C", "the supervisor program is found", bool(program))
    forward = "def forward(signum, _frame):\n"
    slow = program.replace(
        forward,
        forward + "    sys.stderr.write('slow-forward-p3a-f2\\n')\n    time.sleep(9)\n",
    )
    shown = _signal_finding(slow, "F2C")
    tail = shown.split("stderr tail", 1)[-1]
    after = shown.split("'after_bound':", 1)[-1].split("}", 1)[0]
    check(
        "F2C",
        f"a slow forward reads as slow ({shown[-260:]!r})",
        program.count(forward) == 1
        and "'bound_reached': True" in shown
        and "'killed': False" in shown
        and "got SIGHUP" in after
        and "slow-forward-p3a-f2" in tail,
    )
    lost_old = "            os.kill(child.pid, signum)\n"
    lost = program.replace(lost_old, "            pass\n", 1)
    shown = _signal_finding(lost, "F2C")
    after = shown.split("'after_bound':", 1)[-1].split("}", 1)[0]
    check(
        "F2C",
        f"a forward that never happens reads as lost ({shown[-200:]!r})",
        program.count(lost_old) >= 1
        and "'bound_reached': True" in shown
        and "'killed': True" in shown
        and "'after_bound'" in shown
        and "got SIGHUP" not in after,
    )

    check(
        "F2D",
        "the honest supervisor's wait has no finding",
        redaction.blocking_wait_findings(program, "F2D") == [],
    )
    labels = (
        "waitpid called by another name (P3a-F2)",
        "os.wait() in the main loop (P3a-F2)",
        "the main loop polls in a busy spin (P3a-F2)",
    )
    rows = dict(redaction.program_faults(program, "F2D", labels))
    for label in labels:
        check("F2D", f"fault '{label}' is RED", rows.get(label) is True)

    failed = RESULTS.count(False)
    print(f"FTF-R008-P3a-F2: {len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
