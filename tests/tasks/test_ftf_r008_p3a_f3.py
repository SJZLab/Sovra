#!/usr/bin/env python3
"""FTF-R008-P3a-F3 -- no stop is dropped anywhere before Argilla's final exec, and the owner step's
output (which names the owner's API key) never reaches the container's log.

Each case runs the real start script (both placements) as PID 1 of a new PID and mount namespace,
its Secret files on a private /run and a stand-in `python` for its steps:
F3A a stop in the preamble (while the script quotes its secrets, before the migration; and before
    the worker's exec) or right after a step that ignored it and ended well ends the start with
    128 + the signal, and nothing after it runs;
F3B each part is RED when taken away: the traps set from the first line, and the check before the
    worker's exec;
F3C the owner step prints the owner's API key (from its Secret file) on stdout and stderr, and
    the key is in no line of the start script's output -- the container's log;
F3D sending either stream of the owner step to the log is RED, in both placements;
F3E a change to either start script selects internal-placement-integration and
    internal-production-integration (the jobs that run it in a real container: a step in each job's
    ci.yml block names both paths), RED without the paths;
F3F each copy's poll loop sleeps in its `if pid == 0:` branch: a busy spin or a sleep moved to a
    branch that never runs is RED in both.
Needs root or `sudo -n` (a PID and mount namespace), as P3b's PID-1 escalation does.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/integration"))

import argilla_log_redaction as redaction  # noqa: E402

RESULTS: list[bool] = []
TRAPS = "trap 'on_signal TERM' TERM\ntrap 'on_signal INT' INT\ntrap 'on_signal HUP' HUP\n"
WORKER_CHECK = (
    '\tstop_if_asked\n\texec env --block-signal=TERM,INT,HUP SOVRA_ARGILLA_CHILD=worker python -c "$SOVRA_ARGILLA_SUPERVISOR"\n'
)
OWNER = "\tif ! forwarding python - > /dev/null 2>&1 <<'PY'\n"


def check(cid: str, what: str, ok: bool) -> None:
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} [{cid}] {what}")


def main() -> int:
    scripts = {
        "compose": (ROOT / "infra/internal/argilla/start.sh").read_text(encoding="utf-8"),
        "chart": (ROOT / "infra/internal/helm/files/argilla/start.sh").read_text(encoding="utf-8"),
    }
    for where, script in scripts.items():
        found = redaction.between_findings(script, f"F3A {where}")
        check(
            "F3A",
            f"the {where} start ends on a stop in its preamble or after a step ({found})",
            not found,
        )

    compose = scripts["compose"]
    preamble = tuple(c for c in redaction.BETWEEN_CASES if c[1] == "quote")
    worker = tuple(c for c in preamble if c[0] == "worker")
    for label, old, new, cases in (
        ("no traps from the first line", TRAPS, "", preamble),
        (
            "the worker exec'd without the check",
            WORKER_CHECK,
            WORKER_CHECK.replace("\tstop_if_asked\n", ""),
            worker,
        ),
    ):
        anchored = compose.count(old) == 1
        found = (
            redaction.between_findings(compose.replace(old, new), "F3B", cases) if anchored else []
        )
        check(
            "F3B",
            f"fault '{label}' is RED ({[f[:100] for f in found]})",
            anchored and len(found) == len(cases),
        )

    for where, script in scripts.items():
        found = redaction.owner_output_findings(script, f"F3C {where}")
        check("F3C", f"the {where} owner step's API key is in no log line ({found})", not found)

    for where, script in scripts.items():
        for label, new in (
            ("both streams", "\tif ! forwarding python - <<'PY'\n"),
            ("stderr", "\tif ! forwarding python - > /dev/null <<'PY'\n"),
            ("stdout", "\tif ! forwarding python - 2> /dev/null <<'PY'\n"),
        ):
            anchored = script.count(OWNER) == 1
            found = (
                redaction.owner_output_findings(script.replace(OWNER, new), "F3D")
                if anchored
                else []
            )
            check(
                "F3D",
                f"the {where} owner step's {label} sent to the log is RED ({found})",
                anchored and found == ["F3D: the owner's API key reached the container's log"],
            )

    # F3E: a change to either start script selects both integration jobs that run it in a real
    # container (ci_policy: a job block names the changed file -- each job has a step that parses
    # both scripts); without the paths it does not.
    sys.path.insert(0, str(ROOT / "scripts"))
    import ci_policy

    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    jobs = [j for j in ci_policy.workflow_jobs(workflow) if j.endswith("-integration")]
    wanted = ["internal-placement-integration", "internal-production-integration"]
    paths = ("infra/internal/argilla/start.sh", "infra/internal/helm/files/argilla/start.sh")
    for path in paths:
        got, _ = ci_policy.select_jobs([path], workflow, workflow, "", jobs)
        check("F3E", f"a change to {path} selects {wanted} ({got})", all(j in got for j in wanted))
    unnamed = workflow
    for path in paths:
        unnamed = unnamed.replace(path, "infra/internal/elsewhere.sh")
    for path in paths:
        got, _ = ci_policy.select_jobs([path], unnamed, unnamed, "", jobs)
        check(
            "F3E",
            f"without the paths in the job blocks, {path} selects neither ({got})",
            not any(j in got for j in wanted),
        )

    # F3F: the poll loop's sleep is pinned in its `if pid == 0:` branch, in each placement's copy:
    # a busy spin, and a sleep moved to a branch that never runs, are each RED in both.
    branch = "    if pid == 0:\n        time.sleep(0.05)\n        continue\n"
    for where, script in scripts.items():
        program = redaction.supervisor_program(script) or ""
        for label, new in (
            ("a busy spin", "    if pid == 0:\n        continue\n"),
            (
                "the sleep in a branch that never runs",
                "    if pid == 0:\n        continue\n    if pid == -1:\n        time.sleep(0.05)\n",
            ),
        ):
            anchored = program.count(branch) == 1
            found = redaction.blocking_wait_findings(program.replace(branch, new), "F3F")
            check("F3F", f"{label} in the {where} copy is RED ({found})", anchored and bool(found))

    failed = RESULTS.count(False)
    print(f"FTF-R008-P3a-F3: {len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
