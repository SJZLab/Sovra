#!/usr/bin/env python3
"""FTF-R008-P3a-F4 -- the Argilla start script's stop handling, pinned where F2/F3 left it argued.

Each live case runs the real start script (both placements) as PID 1 of a new PID and mount
namespace with a stand-in `python` for its steps (tests/integration/argilla_log_redaction.py):
F4A (Q2) a stop during the migration or the owner step waits for the step to finish stopping:
    the step traps the signal, takes 1 s and records that it drained; the record exists once
    PID 1 has ended (with 128 + the signal). A PID 1 that ended at once would take the step
    down mid-way (the namespace ends with it);
F4B (Q1) a stop that came in the preamble, before the migration started, is delivered to the
    migration: the migration (3 s if left alone) does not run to its end, and the start ends
    within the bound;
F4C (Q3) the wait loop ends when `wait` answers 127 (the pid is no longer this shell's child),
    even while `kill -0` on that pid succeeds (a reused pid): run on each script's own
    `forwarding` with `wait` answering 127;
F4D the remaining lines, pinned statically: each exec is preceded by `stop_if_asked`, and
    `forwarding` clears `child` once its step is gone (a later stop then signals no stale pid);
F4E each of F4A-F4C turns RED when its line is taken away: the wait loop collapsed to one
    `wait`, the replay of an earlier stop removed, the 127 break removed;
F4F (F3 RETURN 1) a stop sent right before the server's (and the worker's) final exec ends the
    start with 128 + the signal instead of being lost in the exec -- the script's own traps and
    branch tail in a harness -- and removing the server's check is RED, in both copies;
F4G (S1) the supervisor installs its stop handlers before its other imports (it is PID 1 after
    the exec and drops a stop it has no handler for): static on each copy, the PROGRAM_FAULTS move
    of the install after the imports RED; and the final exec goes through `env --block-signal=
    TERM,INT,HUP`, so a stop sent right after the exec (before the interpreter has started) waits
    pending for the handlers and ends the worker start promptly with 128 + the signal -- the same
    exec without --block-signal drops it (RED), in both copies.
F4A, F4B and F4E need root or `sudo -n` (a PID and mount namespace), as P3b's PID-1 proof does.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/integration"))

import argilla_log_redaction as redaction  # noqa: E402

RESULTS: list[bool] = []
LOOP = "\twhile :; do\n" "\t\tstatus=0\n" '\t\twait "$child" || status=$?\n'
REPLAY = '\t[ -z "$stop" ] || kill "-$stop" "$child" 2>/dev/null || true\n'
BREAK_127 = '\t\t[ "$status" -ne 127 ] || break\n'
CLEAR = '\tchild=""\n\tstop_if_asked\n\treturn "$status"\n'


def check(cid: str, what: str, ok: bool) -> None:
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} [{cid}] {what}")


def collapse_loop(script: str) -> str:
    start = script.index(LOOP)
    end = script.index("\tdone\n", start) + len("\tdone\n")
    return script[:start] + '\tstatus=0\n\twait "$child" || status=$?\n' + script[end:]


def main() -> int:
    scripts = {
        "compose": (ROOT / "infra/internal/argilla/start.sh").read_text(encoding="utf-8"),
        "chart": (ROOT / "infra/internal/helm/files/argilla/start.sh").read_text(encoding="utf-8"),
    }
    for where, script in scripts.items():
        found = redaction.drain_findings(script, f"F4A {where}")
        check("F4A", f"the {where} start waits for a stopped step to drain ({found})", not found)
        found = redaction.replay_findings(script, f"F4B {where}")
        check("F4B", f"the {where} start replays an earlier stop to the step ({found})", not found)
        found = redaction.orphan_wait_findings(script, f"F4C {where}")
        check("F4C", f"the {where} wait loop ends on 127 ({found})", not found)
        for role in ("server", "worker"):
            line = (
                "\tstop_if_asked\n\texec env --block-signal=TERM,INT,HUP "
                f"SOVRA_ARGILLA_CHILD={role} python -c "
                '"$SOVRA_ARGILLA_SUPERVISOR"\n'
            )
            check(
                "F4D",
                f"the {where} {role} exec is preceded by stop_if_asked",
                script.count(line) == 1,
            )
        check(
            "F4D",
            f"the {where} forwarding clears child once its step is gone",
            script.count(CLEAR) == 1,
        )

    compose = scripts["compose"]
    for anchor, label in ((LOOP, "loop"), (REPLAY, "replay"), (BREAK_127, "127 break")):
        check("F4E", f"the {label} line is in the compose script once", compose.count(anchor) == 1)
    faults = (
        ("the wait loop collapsed to one wait", collapse_loop(compose), redaction.drain_findings),
        (
            "the replay of an earlier stop removed",
            compose.replace(REPLAY, ""),
            redaction.replay_findings,
        ),
        ("the 127 break removed", compose.replace(BREAK_127, ""), redaction.orphan_wait_findings),
    )
    for label, broken, finder in faults:
        found = finder(broken, "F4E") if broken != compose else []
        check("F4E", f"fault '{label}' is RED ({[f[:90] for f in found]})", bool(found))

    # F3 RETURN (1): the check right before each exec, live in a harness, RED in both copies.
    server_check = (
        "\tstop_if_asked\n\texec env --block-signal=TERM,INT,HUP SOVRA_ARGILLA_CHILD=server"
    )
    for where, script in scripts.items():
        found = redaction.pre_exec_findings(script, f"F4F {where}")
        check(
            "F4F",
            f"a stop just before the {where} server/worker exec ends the start ({found})",
            not found,
        )
        broken = script.replace(
            server_check, "\texec env --block-signal=TERM,INT,HUP SOVRA_ARGILLA_CHILD=server"
        )
        found = redaction.pre_exec_findings(broken, "F4F") if broken != script else []
        check(
            "F4F",
            f"fault 'the {where} server exec'd without the check' is RED ({found})",
            len(found) == 1 and "server exec" in found[0],
        )

    # S1: the supervisor installs its handlers before its other imports (static, each copy, and
    # the PROGRAM_FAULTS move RED), and a stop right after its exec ends the start promptly.
    label = "the stop handlers installed after the other imports (P3a-F4)"
    for where, script in scripts.items():
        program = redaction.supervisor_program(script) or ""
        check(
            "F4G",
            f"the {where} supervisor installs its handlers first",
            bool(program) and redaction.handler_order_findings(program, "F4G") == [],
        )
        rows = dict(redaction.program_faults(program, "F4G", (label,)))
        check("F4G", f"fault '{label}' is RED in the {where} copy", rows.get(label) is True)
        unblocked = script.replace("exec env --block-signal=TERM,INT,HUP ", "exec env ")
        found = redaction.post_exec_findings(unblocked, "F4G") if unblocked != script else []
        check(
            "F4G", f"fault 'the {where} exec without --block-signal' is RED ({found})", bool(found)
        )
        found = redaction.post_exec_findings(script, f"F4G {where}")
        check(
            "F4G",
            f"a stop right after the {where} supervisor's exec ends the start ({found})",
            not found,
        )

    failed = RESULTS.count(False)
    print(f"FTF-R008-P3a-F4: {len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
