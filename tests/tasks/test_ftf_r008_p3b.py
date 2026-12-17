#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-R008-P3b -- OpenBao raft snapshots for the operator, in both placements, under the Control
plane's route (A) (2026-12-16): `restore` rolls back a running cluster and never passes -force;
`rebuild` recovers lost storage and is the only -force path, onto a fresh, empty cluster only.
Plus the P3a certifier's A2: the Argilla supervisor's PID-1 SIGKILL escalation pinned. What this
proof pins, with no cluster:

P3B1 The script (infra/internal/openbao/snapshot.sh; the chart's files/openbao/snapshot.sh is the
     same bytes, both executable) holds every rule of tests/integration/openbao_snapshot.py:
     - restore never passes -force; -force appears once, in rebuild;
     - rebuild refuses a sidecar cluster id that is not the operator-named one, and, before
       -force, a target with any non-default mount, auth method, policy, stored secret or raft
       history; it is checked after (sealed, unsealed by the original key, the sidecar's
       cluster id);
     - a snapshot that is not the newest for its cluster is refused unless --restore-older names
       its exact index, and that choice is logged;
     - 0600 files in a 0700 directory;
     - a snapshot's bytes are only streamed into OpenBao;
     - tokens and keys arrive only on stdin; the throwaway init key and token are never printed
       or written; no secret is on a command line;
     - (pre-review round 1) rebuild's freshness: no token but the presented one (accessors),
       nothing in its cubbyhole or identity, raft index at most 30 (29 measured fresh); a
       non-numeric sidecar index, a sha256 or archive-index mismatch and a snapshot outside the
       directory refused; restore's post-check; newest per cluster; save's exit status, mv and
       sidecar write checked.
     Each of its faults is RED.
P3B2 S23 in the compact static check and R19 in the chart's: both hold, and every S23 fault (the
     script's, a ci.yml upload of the snapshot directory or of *.snap, a compose mount) and every
     R19 fault (the script's, a template mount) is RED.
P3B3 No ci.yml upload-artifact path can match a snapshot, a sidecar or the operator log;
     neither placement names the script or a snapshot directory; ci.yml runs this proof in sorted
     position.
P3B4 Both inventories' OpenBao backup lines name the script, its three subcommands and their
     proofs; both READMEs carry the runbook (which subcommand serves which incident, the typed
     exit codes, OpenBao's real HTTP 400 text).
P3B5 Wiring:
     - P18 runs in the compact live run before P17 (P17 stays last);
     - L25 runs in the chart's live run after L24 and before L10's regenerate;
     - L25 is only P3b's;
     - both suites drive tests/integration/openbao_snapshot.py's scenario with its fault matrix.
P3B6 P3a-A2: as PID 1 of a PID namespace, the Argilla supervisor SIGKILLs an orphan that ignores
     SIGTERM about 10 s after it (the run ends in 9-13.5 s with the child's status). The
     escalation after 600 s is RED (in PROGRAM_FAULTS, so S22, R18 and FTF-R008-P3a turn RED on
     it). Both start scripts escalate after 10 s.

With --live (Docker and the pinned OpenBao image, sovra-internal-openbao, built from
infra/internal/openbao if absent), P3B7 runs the whole scenario against throwaway OpenBao
containers:
- save; the container and its data volume removed; rebuild with the original key on stdin: A
  reads back, B does not;
- restore's rollback; the stale and wrong --restore-older refusals; the exact index (logged); a
  world-readable snapshot refused;
- a snapshot from a second OpenBao refused by OpenBao's HTTP 400, typed OTHER_CLUSTER;
- rebuild's CLUSTER_MISMATCH and NOT_FRESH refusals; nothing printed;
- every fault RED live.

Under MUTATION_GATE_MUTANT=1 the first failed check ends the run (tests/tasks/ftf_1003_mutant_exit.py).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "apps" / "api"),
    str(ROOT / "tests" / "tasks"),
    str(ROOT / "tests" / "integration"),
]

import argilla_log_redaction as redaction  # noqa: E402
import ftf_1003_mutant_exit as mutant_exit  # noqa: E402
import openbao_snapshot as snap  # noqa: E402

CID = "FTF-R008-P3b"
FAILURES: list[str] = []
CHECKS = [0]
CI = ROOT / ".github/workflows/ci.yml"
COMPACT_INVENTORY = ROOT / "infra/internal/dependency-inventory.yaml"
CHART_INVENTORY = ROOT / "infra/internal/helm/dependency-inventory.yaml"
COMPACT_README = ROOT / "infra/internal/README.md"
CHART_README = ROOT / "infra/internal/helm/README.md"
A2_FAULT = "the PID-1 SIGKILL escalation after 600 s, not 10 s (P3a-A2)"


def check(tag: str, description: str, ok: object, detail: object = "") -> None:
    CHECKS[0] += 1
    print(
        f"[{'PASS' if ok else 'FAIL'}] {tag}: {description}" + ("" if ok else f" -- {detail}"),
        flush=True,
    )
    if not ok:
        FAILURES.append(f"{tag}: {description}")
        if mutant_exit.mutant_run():
            mutant_exit.end_mutant_run(f"(stopping: mutant run) [{CID}]")


def _load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _quiet(call: Any) -> tuple[Any, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        value = call()
    return value, out.getvalue()


production = _load(
    "internal_production_for_r008p3b", "tests/integration/test_internal_production.py"
)
placement = _load("internal_placement_for_r008p3b", "tests/integration/test_internal_placement.py")


def _body(source: str, start: str) -> str:
    body = source[source.index(start) :]
    return body[: body.index("\ndef ", 1)]


# -- P3B1 ----------------------------------------------------------------------------------------


def p3b1_script() -> None:
    text = snap.SCRIPT.read_text(encoding="utf-8")
    for name, path in (("compact", snap.SCRIPT), ("chart", snap.CHART_SCRIPT)):
        found = snap.script_findings(path.read_text(encoding="utf-8"), "P3B1")
        check("P3B1", f"the {name} snapshot script holds every rule", not found, found)
    found = snap.copies_findings("P3B1")
    check(
        "P3B1",
        "the chart's copy is the compact script byte for byte, both executable",
        not found,
        found,
    )
    check(
        "P3B1",
        "restore's bao call has no -force; rebuild's has it, inside the program that checked freshness first",
        snap.FORCE_FREE_RESTORE in text
        and "-force" not in snap.FORCE_FREE_RESTORE
        and snap.FORCED_REBUILD in snap.script_block(text, "PY_REBUILD"),
    )
    check(
        "P3B1",
        "the typed exit codes are the runbook's",
        all(f"EXIT_{k}={v}" in text for k, v in snap.EXIT.items()),
        snap.EXIT,
    )
    check("P3B1", f"every script fault is listed ({len(snap.FAULTS)})", len(snap.FAULTS) >= 11)
    for label, old, new in snap.FAULTS:
        check(
            "P3B1",
            f"fault '{label}' -> RED",
            bool(snap.script_findings(snap.mutate(text, old, new), "P3B1")),
        )


# -- P3B2 ----------------------------------------------------------------------------------------


def p3b2_static_checks() -> None:
    texts = placement.read_sources()
    errors = [e for e in placement.check_static(texts) if e.startswith("S23:")]
    check("P3B2", "S23 holds on the compact placement", not errors, errors)
    faults = [f for f in placement.FAULTS if f[2] == "S23"]
    reds = sum(
        any(e.startswith("S23:") for e in placement.check_static(mutate(texts)))
        for _name, mutate, _tag in faults
    )
    check(
        "P3B2",
        f"S23's faults each turn it RED ({reds} of {len(faults)})",
        reds == len(faults) == len(snap.FAULTS) + 3,
    )
    found = production.snapshot_script_findings()
    check("P3B2", "R19 holds on the chart", not found, found)
    missed, out = _quiet(production.snapshot_script_selftest)
    print(out, end="")
    check(
        "P3B2",
        f"R19's {out.count('-> RED (R19)')} faults are RED",
        missed == 0 and out.count("-> RED (R19)") == len(snap.FAULTS) + 1,
        missed,
    )


# -- P3B3 ----------------------------------------------------------------------------------------


def p3b3_artifacts() -> None:
    ci = CI.read_text(encoding="utf-8")
    found = snap.ci_artifact_findings(ci, "P3B3")
    check(
        "P3B3",
        "no ci.yml upload-artifact path can match a snapshot, a sidecar or the operator log",
        not found,
        found,
    )
    check(
        "P3B3",
        "the artifact rule is not empty: ci.yml uploads at least the four reports, and a snapshot path or a glob is RED",
        ci.count("actions/upload-artifact@") >= 4
        and snap.ci_artifact_findings(
            ci.replace("path: reports/ci-verdict.json", "path: ~/.sovra/"), "X"
        )
        and snap.ci_artifact_findings(
            ci.replace("path: reports/ci-verdict.json", "path: '*.snap'"), "X"
        )
        and snap.ci_artifact_findings(
            ci.replace("path: reports/ci-verdict.json", "path: reports/**"), "X"
        ),
    )
    compose = (ROOT / "infra/internal/compose.yaml").read_text(encoding="utf-8")
    templates = {
        p.name: p.read_text(encoding="utf-8")
        for p in (ROOT / "infra/internal/helm/templates").glob("*")
    }
    dockerfile = (ROOT / "infra/internal/openbao/Dockerfile").read_text(encoding="utf-8")
    found = snap.placement_findings(
        {"compose": compose, "Dockerfile": dockerfile, **templates}, "P3B3"
    )
    check(
        "P3B3",
        "neither placement mounts, ships or names the script or a snapshot directory",
        not found,
        found,
    )
    step = 'run: python3 "$RUNNER_TEMP/ci_gate_step.py" uv run python3 tests/tasks/test_ftf_r008_p3b.py'
    a = ci.find("tests/tasks/test_ftf_r008_p3a.py")
    b = ci.find(step)
    nxt = ci.find("tests/tasks/", b + len(step))
    check(
        "P3B3",
        "ci.yml runs this proof once, right after FTF-R008-P3a's (sorted position)",
        ci.count(step) == 1 and 0 < a < b and ci[b:nxt].count("\n") <= 3,
    )


# -- P3B4 ----------------------------------------------------------------------------------------


def p3b4_docs() -> None:
    import yaml

    for name, path, script, proof in (
        ("compact", COMPACT_INVENTORY, "infra/internal/openbao/snapshot.sh", "P18"),
        ("chart", CHART_INVENTORY, "files/openbao/snapshot.sh", "L25"),
    ):
        entry = next(
            e
            for e in yaml.safe_load(path.read_text(encoding="utf-8"))["entries"]
            if e["id"] == "openbao"
        )
        backup = entry["backup"]
        check(
            "P3B4",
            f"the {name} inventory's OpenBao backup line names {script}, save/restore/rebuild and its proofs",
            script in backup
            and all(f"`{s}`" in backup for s in ("save", "restore", "rebuild"))
            and proof in backup
            and "tests/tasks/test_ftf_r008_p3b.py" in backup
            and "never -force" in backup,
            backup,
        )
    for name, path in (("compact", COMPACT_README), ("chart", CHART_README)):
        text = path.read_text(encoding="utf-8")
        section = text[text.index("## OpenBao snapshots (FTF-R008-P3b)") :]
        section = section[: section.index("\n## ", 4)]
        check(
            "P3B4",
            f"the {name} README's runbook: which subcommand serves which incident, every typed code, OpenBao's HTTP 400 text",
            "Which subcommand serves which incident" in section
            and "| Routine backup | `save` |" in section
            and "| `restore` |" in section
            and "| `rebuild` |" in section
            and all(f"| {v} | `{k}` |" in section for k, v in snap.EXIT.items() if k != "USAGE")
            and snap.OTHER_CLUSTER_TEXT in section
            and "--restore-older" in section
            and "0600" in section
            and "0700" in section,
        )
        check(
            "P3B4",
            f"the {name} README tells the operator to wipe the storage again when rebuild fails after its throwaway init (pre-review A4)",
            "If `rebuild` fails after" in section
            and "throwaway key that nobody holds" in section
            and "rerun `rebuild`" in section,
        )
    script = snap.SCRIPT.read_text(encoding="utf-8")
    check(
        "P3B4",
        "the script says it too: a refusal after its own init names the throwaway key and the wipe",
        'say("initialised_here", "true")' in script
        and "This run initialised the node with a throwaway key that nobody holds: wipe its volume (compact) or PVC (chart) again before retrying"
        in script
        and script.count("$detail$again") == 4
        and script.count("tail -n 1)$again") == 1,
    )


# -- P3B5 ----------------------------------------------------------------------------------------


def p3b5_wiring() -> None:
    p_source = Path(placement.__file__).read_text(encoding="utf-8")
    live = p_source[
        p_source.index("def live(") : p_source.index("\ndef argilla_redaction_live_checks(")
    ]
    check(
        "P3B5",
        "the compact live run runs P18 after the upload checks and before P17, which stays last",
        live.index("upload_live_checks(env, secrets_env)")
        < live.index("openbao_snapshot_live_checks(env)")
        < live.index("argilla_redaction_live_checks(")
        and live.rstrip().endswith("argilla_redaction_live_checks(env, secrets_env)"),
    )
    p18 = _body(p_source, "def openbao_snapshot_live_checks(")
    check(
        "P3B5",
        "P18 drives the shared scenario through compose exec, after deleting the compose data volume",
        'openbao_snapshot.scenario(\n        INTERNAL / "openbao/snapshot.sh", main, make_other\n    )'
        in p18
        and '"exec", "-T", "openbao"' in p18
        and '["docker", "volume", "rm", volume]' in p18
        and 'live_check("P18", label, ok, detail)' in p18,
    )
    q_source = Path(production.__file__).read_text(encoding="utf-8")
    run_live = q_source[q_source.index("def run_live(") :]
    check(
        "P3B5",
        "the chart's live run runs L25 after L24 and before L10's regenerate",
        run_live.index("argilla_redaction_live(creds)")
        < run_live.index("openbao_snapshot_live(root, unseal_key, tag)")
        < run_live.index("tls_upgrade("),
    )
    l25 = _body(q_source, "def openbao_snapshot_live(")
    check(
        "P3B5",
        "L25 drives the shared scenario on the chart's copy through kubectl exec, after deleting the PVC (StatefulSet scaled to zero)",
        "snap.scenario(snap.CHART_SCRIPT, main, make_other)" in l25
        and '"scale", "statefulset/openbao", "--replicas=0"' in l25
        and '"delete", "pvc", "data-openbao-0"' in l25
        and 'live_check("L25", label, ok, detail)' in l25,
    )
    others = [line for line in q_source.splitlines() if '"L25"' in line]
    check(
        "P3B5",
        "L25 is P3b's alone (every L25 check is in openbao_snapshot_live)",
        len(others) >= 3 and all(line.strip() in l25 for line in others),
        others,
    )
    scenario = _body(Path(snap.__file__).read_text(encoding="utf-8"), "def scenario(")
    check(
        "P3B5",
        "the scenario runs the live fault matrix by default",
        "faults: bool = True" in scenario and "rows += fault_matrix(" in scenario,
    )


# -- P3B6 ----------------------------------------------------------------------------------------


def p3b6_escalation() -> None:
    compact = (ROOT / "infra/internal/argilla/start.sh").read_text(encoding="utf-8")
    chart = (ROOT / "infra/internal/helm/files/argilla/start.sh").read_text(encoding="utf-8")
    program = redaction.supervisor_program(compact) or ""
    check(
        "P3B6",
        "both start scripts' supervisors escalate to SIGKILL 10 s after the PID-1 SIGTERM",
        "    deadline = time.monotonic() + 10\n" in program
        and program == redaction.supervisor_program(chart),
    )
    check(
        "P3B6",
        "the 600 s escalation is a shared PROGRAM_FAULTS entry",
        any(label == A2_FAULT for label, _o, _n in redaction.PROGRAM_FAULTS),
    )
    with tempfile.TemporaryDirectory(prefix="sovra-p3b-") as tmp:
        bin_dir = Path(tmp)
        child = bin_dir / "python"
        child.write_text(f"#!{sys.executable}\n{redaction._CHILD}", encoding="utf-8")
        child.chmod(0o755)
        env = {
            "ARGILLA_REDIS_URL": "redis://argilla:" + os.urandom(6).hex() + "@127.0.0.1:1/0",
            "ARGILLA_AUTH_SECRET_KEY": os.urandom(8).hex(),
        }
        code, took, err = redaction._pid1_escalation(program, env, bin_dir)
        low, high = redaction.ESCALATION_SECONDS
        check(
            "P3B6",
            f"as PID 1, an orphan ignoring SIGTERM is SIGKILLed about 10 s later ({took:.1f} s, exit {code})",
            code == 0 and low <= took <= high,
            err,
        )
        faulty = program.replace(
            "    deadline = time.monotonic() + 10\n", "    deadline = time.monotonic() + 600\n"
        )
        code, took, err = redaction._pid1_escalation(faulty, env, bin_dir)
        check(
            "P3B6",
            f"the escalation after 600 s is RED: the run is stopped at the bound ({took:.1f} s)",
            faulty != program and code is None and took >= redaction.ESCALATION_BOUND,
            (code, err),
        )
    rows = redaction.program_faults(program, "P3B6", (A2_FAULT,))
    check(
        "P3B6",
        "behaviour_findings (S22, R18, FTF-R008-P3a) turns RED on the 600 s fault",
        rows == [(A2_FAULT, True)],
        rows,
    )


# -- P3B7 (--live) -------------------------------------------------------------------------------


def p3b7_live() -> None:
    image = os.environ.get("SOVRA_OPENBAO_IMAGE", "sovra-internal-openbao")
    have = subprocess.run(["docker", "image", "inspect", image], capture_output=True, check=False)
    if have.returncode != 0:
        built = subprocess.run(
            ["docker", "build", "-q", "-t", image, str(ROOT / "infra/internal/openbao")],
            capture_output=True,
            text=True,
            timeout=3600,
            check=False,
        )
        check("P3B7", "the pinned OpenBao image builds", built.returncode == 0, built.stderr[-800:])
    main = snap.docker_cluster("sovra-p3b-main", image)
    try:
        main.ready()
        rows = snap.scenario(
            snap.SCRIPT, main, lambda s: snap.docker_cluster(f"sovra-p3b-{s}", image)
        )
    finally:
        if main.destroy:
            main.destroy()
    check("P3B7", f"the live scenario ran every step ({len(rows)})", len(rows) >= 23, len(rows))
    for label, ok, detail in rows:
        check("P3B7", label, ok, detail)


def main() -> int:
    p3b1_script()
    p3b2_static_checks()
    p3b3_artifacts()
    p3b4_docs()
    p3b5_wiring()
    p3b6_escalation()
    if "--live" in sys.argv:
        p3b7_live()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{CID}: {len(FAILURES)} check(s) failed")
        return 1
    print(f"{CID}: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
