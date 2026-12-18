#!/usr/bin/env python3
"""FTF-R008-P3a-F1 -- the supervisor's signal-forwarding finding says what happened.

S22's signal check (tests/integration/argilla_log_redaction.py, behaviour_findings) failed once in
CI with only "SIGHUP not forwarded (None, 'ready\\n')". This proof pins that such a finding now
carries the phases of the run and the supervisor's stderr, so the next occurrence tells a slow run
from a lost signal:

F1A the honest supervisor (infra/internal/argilla/start.sh) forwards SIGTERM, SIGINT and SIGHUP:
    no signal finding;
F1B with SIGHUP taken out of the forwarded set (the PROGRAM_FAULTS fault "SIGHUP not forwarded"),
    the finding names SIGHUP and carries the phases: when the child said ready, when the signal
    was sent, when the run ended, whether the read bound was reached and the run killed, what came
    after the bound, and the stderr tail. The child said ready and the signal was sent, and no
    "got SIGHUP" came even after the bound: the reading of a lost signal (here the supervisor
    itself dies of the signal);
F1C the phases are recorded for an honest run too (ready and sent within the bound, not killed);
F1D the window the read-through found: a blocking waitpid loses a signal that lands between the
    interpreter's last signal check and the system call (the C handler only sets a flag). Both
    placements' supervisor polls instead, and putting the blocking call back is RED.
"""

from __future__ import annotations

import re
import secrets
import signal
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "integration"))

import argilla_log_redaction as redaction  # noqa: E402

RESULTS: list[bool] = []


def check(cid: str, what: str, ok: bool) -> None:
    RESULTS.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'} [{cid}] {what}")


def main() -> int:
    text = (ROOT / "infra/internal/argilla/start.sh").read_text(encoding="utf-8")
    program = redaction.supervisor_program(text)
    check("F1A", "the supervisor program is found in the start script", bool(program))
    assert program is not None
    honest = [f for f in redaction.behaviour_findings(program, "F1A") if "forwarded" in f]
    check("F1A", f"the honest supervisor forwards every signal ({honest})", honest == [])

    fault = next(f for f in redaction.PROGRAM_FAULTS if f[0] == "SIGHUP not forwarded")
    _label, old, new = fault
    assert program.count(old) == 1
    broken = program.replace(old, new)
    found = [f for f in redaction.behaviour_findings(broken, "F1B") if "SIGHUP" in f]
    shown = found[0] if found else ""
    check("F1B", f"the fault is RED and the finding names SIGHUP ({shown[:120]})", bool(found))
    keys = ("ready_at", "sent_at", "ended_at", "bound_reached", "killed", "after_bound")
    check(
        "F1B",
        "the finding carries every phase and the stderr tail",
        all(f"'{k}'" in shown for k in keys) and "stderr tail" in shown,
    )
    ready = re.search(r"'ready_at': ([0-9.]+)", shown)
    sent = re.search(r"'sent_at': ([0-9.]+)", shown)
    check(
        "F1B",
        'a lost signal reads as one: ready and sent, and no "got SIGHUP" even after the bound',
        bool(ready and sent) and "got SIGHUP" not in shown.split("'after_bound':", 1)[-1],
    )

    timings: dict[str, object] = {}
    with tempfile.TemporaryDirectory() as tmp:
        bin_dir = Path(tmp)
        # The supervisor refuses to start without a password in the Redis URL to scrub.
        base = {"ARGILLA_REDIS_URL": f"redis://argilla:{secrets.token_urlsafe(8)}@127.0.0.1:1/0"}
        child = bin_dir / "python"  # the stand-in `python` the supervisor starts
        child.write_text(f"#!{sys.executable}\n{redaction._CHILD}", encoding="utf-8")
        child.chmod(0o755)
        code, out, _err, _ = redaction._run_supervisor(
            program, "signal", base, bin_dir, send=signal.SIGHUP, timings=timings
        )
    check(
        "F1C",
        f"an honest run records its phases ({code}, {timings})",
        code == 44
        and "got SIGHUP" in out
        and isinstance(timings.get("ready_at"), float)
        and isinstance(timings.get("sent_at"), float)
        and timings.get("killed") is False,
    )
    # F1D: the lost-signal window the pre-review found -- a blocking waitpid -- is closed in both
    # placements' supervisor, and putting it back is RED.
    helm = (ROOT / "infra/internal/helm/files/argilla/start.sh").read_text(encoding="utf-8")
    for where, script in (("compose", text), ("chart", helm)):
        prog = redaction.supervisor_program(script) or ""
        check(
            "F1D",
            f"the {where} supervisor never blocks in waitpid",
            bool(prog) and redaction.blocking_wait_findings(prog, "F1D") == [],
        )
    blocking = dict(
        redaction.program_faults(program, "F1D", ("a blocking waitpid in the main loop (P3a-F1)",))
    )
    check(
        "F1D",
        f"a blocking waitpid put back is RED ({blocking})",
        blocking == {"a blocking waitpid in the main loop (P3a-F1)": True},
    )
    failed = RESULTS.count(False)
    print(f"FTF-R008-P3a-F1: {len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
