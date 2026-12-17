#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-R008-P3a -- Section 79.1's supporting dependencies in both placements' inventories, the
compact Argilla's Redis client bounds, the store passwords kept out of Argilla's output, and two
P2c-MA follow-ups (the envelope ceilings pinned to their measured basis; L23's wording). What this
proof pins, with no cluster and no Docker:

P3A1 Section 79.1 (tests/integration/inventory_support.py): both inventories are schema-valid and
     state, for the container image, Python package, npm package, Go module and model mirrors,
     internal DNS, time, the certificate authority and observability, an entry that is provided or
     deployed, shared or isolated, and named or run (the chart's model mirror is deferred only
     while vLLM, Axolotl and Inspect AI are); the chart's container image mirror names every image
     value of the chart. S21 (compact) and R17 (chart) run it, and each of their faults is RED.
P3A2 The compact Argilla start script sets the chart's per-role Redis client bounds (the server
     socket_connect_timeout=5, socket_timeout=5, health_check_interval=10; the worker the connect
     bound and the health check only); S22's bound faults are RED, R16 still holds on the chart.
P3A3 FINDING (Argilla 2.8.0's configure_redis prints the whole Redis URL, password included): both
     placements' start scripts carry the same log-redacting supervisor and start the migration,
     the server and the worker only through it; no start script passes a secret on a command line
     (S18/R13) or expands a password, URL or key outside an assignment. Run against a stand-in
     child, the supervisor keeps every form of the Redis, database and OpenSearch passwords (as
     written, decoded, URL- and plus-encoded, Python- and JSON-escaped, percent escapes in any
     case) and of the session key out of stdout and stderr, whole and split at every offset, an
     unterminated line, a pending partial line written at once; forwards SIGTERM, SIGINT and
     SIGHUP, replays one that came before the child existed, keeps the child's exit status (128+N
     for a signal) and refuses to run with no Redis password. Each of the 24 faults on its program
     (argilla_log_redaction.PROGRAM_FAULTS, the hold-back one byte short and, since P3b, the PID-1
     SIGKILL escalation after 600 s among them), "supervisor
     removed" and "the worker's Redis URL printed" is RED.
P3A4 MA-A1: every compact envelope ceiling is the P2c-MA rule's value from its committed measured
     basis; loosening one (the certifier's MLflow memory 4096 -> 99999) is RED.
P3A5 MA-A2: L23 says what it does (its controller scaled to zero, no pod left; scaled back to one),
     not "the pod deleted".
P3A6 Wiring: S21/S22 in the compact static check and P17 last in its live run; R17 in the chart's
     inventory check, R18 in its file check, L24 after L23 in its live run; ci.yml runs this proof.

With --live (Docker and the compact placement's images): P3A7 the real pinned Argilla image, from
the compact placement's own service (its secrets and mounted start script), with PostgreSQL and
OpenSearch up and Redis stopped, and a Redis password with characters the URL must encode: the
server stops, Argilla's Redis error carries the marker, no form of the password is in its output;
the same start with the supervisor removed prints the password (RED).

Under MUTATION_GATE_MUTANT=1 the first failed check ends the run (tests/tasks/ftf_1003_mutant_exit.py).
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

import jsonschema
import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "apps" / "api"),
    str(ROOT / "tests" / "tasks"),
    str(ROOT / "tests" / "integration"),
]

import argilla_log_redaction as redaction  # noqa: E402
import ftf_1003_mutant_exit as mutant_exit  # noqa: E402
import inventory_support as support  # noqa: E402
from script_argv import argv_secret_findings  # noqa: E402

CID = "FTF-R008-P3a"
FAILURES: list[str] = []
CHECKS = [0]
SCHEMA = ROOT / "infra/internal/dependency-inventory.schema.json"
COMPACT_INVENTORY = ROOT / "infra/internal/dependency-inventory.yaml"
PRODUCTION_INVENTORY = ROOT / "infra/internal/helm/dependency-inventory.yaml"
VALUES = ROOT / "infra/internal/helm/values.yaml"
COMPACT_START = ROOT / "infra/internal/argilla/start.sh"
CHART_START = ROOT / "infra/internal/helm/files/argilla/start.sh"
CI = ROOT / ".github/workflows/ci.yml"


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
    "internal_production_for_r008p3a", "tests/integration/test_internal_production.py"
)
placement = _load("internal_placement_for_r008p3a", "tests/integration/test_internal_placement.py")


def _faults_red(tag: str) -> tuple[int, int]:
    texts = placement.read_sources()
    faults = [f for f in placement.FAULTS if f[2] == tag]
    reds = sum(
        any(e.startswith(f"{tag}:") for e in placement.check_static(mutate(texts)))
        for _name, mutate, _tag in faults
    )
    return reds, len(faults)


# -- P3A1 ----------------------------------------------------------------------------------------


def p3a1_inventory() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    compact = yaml.safe_load(COMPACT_INVENTORY.read_text(encoding="utf-8"))
    chart = yaml.safe_load(PRODUCTION_INVENTORY.read_text(encoding="utf-8"))
    images = support.chart_image_values(yaml.safe_load(VALUES.read_text(encoding="utf-8")))
    for name, inv in (("compact", compact), ("chart", chart)):
        problems = [e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(inv)]
        check("P3A1", f"the {name} inventory is schema-valid", not problems, problems[:2])
    found = support.support_findings(compact, "S21")
    check(
        "P3A1",
        "compact: every Section 79.1 supporting dependency has an entry with its status",
        not found,
        found,
    )
    found = support.support_findings(chart, "R17", images)
    check(
        "P3A1",
        f"chart: every Section 79.1 supporting dependency has an entry with its status, and the container image mirror names all {len(images)} image values",
        not found
        and len(images) >= 11
        and "images.argilla" in images
        and "images.mlflow.repository" in images,
        (found, images),
    )
    needs = {n for n, _k, _s in support.NEEDS}
    check(
        "P3A1",
        "the needs are Section 79.1's: container, Python and npm package, and model mirrors; DNS, time, CA, observability",
        needs
        == {
            "container image mirror",
            "Python package mirror",
            "npm package mirror",
            "Go module mirror",
            "model mirror",
            "internal DNS",
            "time",
            "certificate authority",
            "observability",
        },
        needs,
    )
    # The rule's own edges.
    bare = {"placement_profile": "INTERNAL_COMPACT", "entries": []}
    check(
        "P3A1",
        "an empty inventory misses all nine needs",
        len(support.support_findings(bare, "X")) == 9,
    )
    deferred = copy.deepcopy(chart)
    for e in deferred["entries"]:
        if e["id"] == "vllm":
            e.update(provision="deployed", workloads=["vllm"])
    check(
        "P3A1",
        "a deferred model mirror is RED once a model-loading component is deployed",
        any("model mirror" in f for f in support.support_findings(deferred, "R17", images)),
    )
    by_cluster = copy.deepcopy(compact)
    for e in by_cluster["entries"]:
        if e["id"] == "time-source":
            e.pop("declared_by")
            e["provided_by"] = "cluster"
    check(
        "P3A1",
        "only INTERNAL_PRODUCTION may have time provided by the cluster with no value",
        any("cluster" in f for f in support.support_findings(by_cluster, "S21")),
    )
    check(
        "P3A1",
        "an image value the container mirror does not name is RED",
        bool(support.support_findings(chart, "R17", [*images, "images.vllm"])),
    )
    reds, total = _faults_red("S21")
    check("P3A1", f"S21's faults each turn it RED ({reds} of {total})", reds == total >= 6)
    missed, out = _quiet(lambda: production.support_inventory_selftest(chart))
    print(out, end="")
    check(
        "P3A1",
        f"R17 holds on the chart's inventory and its {out.count('-> RED (R17)')} faults are RED",
        missed == 0 and out.count("-> RED (R17)") >= 10,
        missed,
    )


# -- P3A2 ----------------------------------------------------------------------------------------


def p3a2_bounds() -> None:
    compact = COMPACT_START.read_text(encoding="utf-8")
    chart = CHART_START.read_text(encoding="utf-8")
    found = placement.argilla_redis_bound_findings(compact)
    check(
        "P3A2",
        "the compact Argilla server and worker carry the chart's per-role Redis bounds",
        not found,
        found,
    )
    check(
        "P3A2",
        "R16 still holds on the chart's Argilla start script",
        not production.argilla_redis_bounds(chart),
    )
    for role, want in (
        ("server", production.SERVER_REDIS_BOUNDS),
        ("worker", production.WORKER_REDIS_BOUNDS),
    ):
        line = (
            placement.ARGILLA_SERVER_REDIS if role == "server" else placement.ARGILLA_WORKER_REDIS
        )
        options = line.split("?", 1)[1].rstrip('"\n').split("&")
        check(
            "P3A2",
            f"the compact {role}'s options are exactly the chart's {want}",
            tuple(options) == want,
            options,
        )
    reds, total = _faults_red("S22")
    check("P3A2", f"S22's faults each turn it RED ({reds} of {total})", reds == total >= 8)


# -- P3A3 ----------------------------------------------------------------------------------------


def p3a3_supervisor() -> None:
    compact = COMPACT_START.read_text(encoding="utf-8")
    chart = CHART_START.read_text(encoding="utf-8")
    program = redaction.supervisor_program(compact)
    check(
        "P3A3",
        "both placements' Argilla start scripts carry the same supervisor",
        program is not None and program == redaction.supervisor_program(chart),
    )
    for name, text in (("compact", compact), ("chart", chart)):
        found = redaction.supervisor_findings(text, name)
        check(
            "P3A3",
            f"{name}: the migration, the server and the worker start only through the supervisor",
            not found,
            found,
        )
        found = argv_secret_findings(name, text)
        check("P3A3", f"{name}: no secret on a command line (S18/R13 rules)", not found, found)
        found = redaction.supervisor_findings(redaction.supervisor_removed(text), name)
        check("P3A3", f"{name}: fault 'supervisor removed' -> RED", bool(found))
        found = redaction.supervisor_findings(redaction.url_echoed(text), name)
        check(
            "P3A3",
            f"{name}: fault 'the worker's Redis URL printed before it starts' -> RED",
            bool(found),
        )
    found = redaction.behaviour_findings(program, "P3A3")
    check(
        "P3A3",
        "against a stand-in child: no form of the password on stdout or stderr (whole, unterminated, split, pending partial line), SIGTERM and SIGINT forwarded, exit statuses kept",
        not found,
        found,
    )
    assert program is not None
    rows = redaction.program_faults(program, "P3A3")
    check(
        "P3A3",
        f"every supervisor fault is listed ({len(rows)})",
        len(rows) == len(redaction.PROGRAM_FAULTS) >= 24,
    )
    for label, hit in rows:
        check("P3A3", f"fault '{label}' -> RED", hit)
    pw = "Aa1-" + secrets.token_hex(8)
    check(
        "P3A3",
        "the live verdict: a clean redacted start holds; the password in the log, no Argilla error, no marker, a zero exit are each RED",
        not redaction.redaction_verdict(
            3, f"Your redis instance at redis://argilla:{redaction.MARKER}@redis:6379/0", pw
        )
        and redaction.redaction_verdict(3, f"Your redis instance at redis://argilla:{pw}@redis", pw)
        and redaction.redaction_verdict(3, f"argilla:{redaction.MARKER}@", pw)
        and redaction.redaction_verdict(3, "Your redis instance at", pw)
        and redaction.redaction_verdict(
            0, f"Your redis instance at redis://argilla:{redaction.MARKER}@", pw
        ),
    )


# -- P3A4 ----------------------------------------------------------------------------------------


def p3a4_envelope() -> None:
    envelope = placement.declared_envelope()
    wrong = {
        s: c
        for s, c in envelope.items()
        if not isinstance(c.get("basis"), dict)
        or placement.envelope_ceilings(c["basis"])
        != {m: c[m] for m in ("cpu_percent", "memory_mib", "connections")}
    }
    check(
        "P3A4",
        f"each of the {len(envelope)} ceilings is the rule's value from its measured basis",
        not wrong and len(envelope) >= 14,
        wrong,
    )
    check(
        "P3A4",
        "the rule: CPU x3 up to 25 (floor 25), memory x1.5 up to 64 (floor 64), connections x2 up to 5 (floor 10)",
        placement.envelope_ceilings(
            {"cpu_percent": 12.92, "memory_mib": 2703.36, "connections": 16}
        )
        == {"cpu_percent": 50, "memory_mib": 4096, "connections": 35}
        and placement.envelope_ceilings({"cpu_percent": 0.0, "memory_mib": 0.0, "connections": 0})
        == {"cpu_percent": 25, "memory_mib": 64, "connections": 10},
    )
    texts = placement.read_sources()
    loosened = texts["inventory"].replace(
        "mlflow: {cpu_percent: 50, memory_mib: 4096,",
        "mlflow: {cpu_percent: 50, memory_mib: 99999,",
    )
    check(
        "P3A4",
        "the certifier's fault (MLflow memory 4096 -> 99999) -> RED (S20)",
        loosened != texts["inventory"]
        and any(
            e.startswith("S20:") for e in placement.check_static({**texts, "inventory": loosened})
        ),
    )
    reds, total = _faults_red("S20")
    check("P3A4", f"S20's faults each turn it RED ({reds} of {total})", reds == total >= 7)


# -- P3A5 ----------------------------------------------------------------------------------------


def p3a5_l23_wording() -> None:
    source = Path(production.__file__).read_text(encoding="utf-8")
    body = source[source.index("def availability_live(") :]
    body = body[: body.index("\ndef ")]
    check(
        "P3A5",
        "L23's PASS text says scaled to zero (no pod left) and scaled back to one, not 'the pod deleted'",
        "scaled to zero (no pod left)" in body
        and "scaled back to one" in body
        and "the pod deleted" not in source,
    )


# -- P3A6 ----------------------------------------------------------------------------------------


def p3a6_wiring() -> None:
    p_source = Path(placement.__file__).read_text(encoding="utf-8")
    static = p_source[p_source.index("def check_static(") :]
    static = static[: static.index("\ndef ")]
    check(
        "P3A6",
        "the compact static check runs S21 and S22",
        'support_findings(inv, "S21")' in static and "supervisor_findings(" in static,
    )
    live = p_source[
        p_source.index("def live(") : p_source.index("\ndef argilla_redaction_live_checks(")
    ]
    check(
        "P3A6",
        "the compact live run runs P17 last (it stops Redis)",
        live.rstrip().endswith("argilla_redaction_live_checks(env, secrets_env)")
        and live.index("upload_live_checks(env, secrets_env)")
        < live.index("argilla_redaction_live_checks("),
    )
    check(
        "P3A6",
        "the compact static run runs the supervisor's behaviour",
        "argilla_supervisor_selftest(texts[" in p_source,
    )
    q_source = Path(production.__file__).read_text(encoding="utf-8")
    inv_check = q_source[q_source.index("def check_inventory(") :]
    inv_check = inv_check[: inv_check.index("\ndef ")]
    files = q_source[q_source.index("def check_files(") :]
    files = files[: files.index("\ndef ")]
    run_live = q_source[q_source.index("def run_live(") :]
    check(
        "P3A6",
        "the chart's inventory check runs R17",
        "support_inventory_findings(inv)" in inv_check,
    )
    check("P3A6", "the chart's file check runs R18", '"R18"' in files)
    check(
        "P3A6",
        "the chart's live run runs L24 after L23 and before L10's regenerate",
        run_live.index("availability_live(root, unseal_key, creds)")
        < run_live.index("argilla_redaction_live(creds)")
        < run_live.index("tls_upgrade("),
    )
    l24 = q_source[q_source.index("def argilla_redaction_live(") :]
    l24 = l24[: l24.index("\ndef ")]
    check(
        "P3A6",
        "L24 makes Redis refuse (redis -> the pod's loopback, a hostAliases patch it reverts), not a Redis scaled to zero (black-holed in kind: TimeoutError, no URL in the error)",
        production.L24_REDIS_ALIAS == [{"ip": "127.0.0.1", "hostnames": ["redis"]}]
        and '"path": "/spec/template/spec/hostAliases", "value": L24_REDIS_ALIAS' in l24
        and '"op": "remove", "path": "/spec/template/spec/hostAliases"' in l24
        and "l23_down(" not in l24
        and "redaction_verdict(code, log, password)" in l24,
    )
    run_static = q_source[q_source.index("def run_static(") :]
    run_static = run_static[: run_static.index("if shutil.which")]
    check(
        "P3A6",
        "R17 and R18 run before the render too",
        "support_inventory_selftest(inventory_text)" in run_static
        and "argilla_supervisor_selftest()" in run_static,
    )
    ci = CI.read_text(encoding="utf-8")
    check("P3A6", "ci.yml runs this proof", "tests/tasks/test_ftf_r008_p3a.py" in ci)


# -- P3A7 (--live) -------------------------------------------------------------------------------


def p3a7_live() -> None:
    secrets_env = {n: "Aa1-" + secrets.token_hex(16) for n in placement.SECRET_VARS}
    password = "Aa1-" + secrets.token_urlsafe(12) + "/+:@ %"
    secrets_env["SOVRA_REDIS_ARGILLA_PASSWORD"] = password
    env = {**os.environ, **secrets_env, **placement.SETTINGS}
    compose = ["docker", "compose", "-p", "sovra-p3a", "-f", str(placement.COMPOSE)]
    try:
        rows = redaction.compose_redaction_live(
            compose, env, password, COMPACT_START.read_text(encoding="utf-8")
        )
    finally:
        subprocess.run(
            [*compose, "down", "-v", "--remove-orphans"],
            env=env,
            capture_output=True,
            timeout=600,
            check=False,
        )
    for label, ok, detail in rows:
        if ok and isinstance(detail, tuple) and len(detail) == 3:
            print(f"info P3A7 log tail: {str(detail[2])[-700:]}")
        check("P3A7", label, ok, detail)


def main() -> int:
    p3a1_inventory()
    p3a2_bounds()
    p3a3_supervisor()
    p3a4_envelope()
    p3a5_l23_wording()
    p3a6_wiring()
    if "--live" in sys.argv:
        p3a7_live()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{CID}: {len(FAILURES)} check(s) failed")
        return 1
    print(f"{CID}: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
