#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-R008-P2c-MA -- availability of the single-replica components, the compact placement's
measured envelope, a second organisation in the upload journey, and a real browser's upload under
the shipped Content-Security-Policy. What this proof pins, with no cluster and no Docker:

MA1 the production inventory (infra/internal/helm/dependency-inventory.yaml): every component the
    chart runs as one replica (Temporal, MLflow, Argilla, OpenSearch, Redis, OpenBao) has an
    `availability` line (failure effect, recovery path, where its data lives, proven by L21),
    schema-valid; R16 (tests/integration/test_internal_production.py) holds on the inventory's own
    shape and each of its faults reddens it. The chart README keeps the single-replica statement.
MA2 L21's verdict: a recovered component holds; a success, a raw error or a refusal while it is
    down, data missing after it returns, a pod that never went or never came back, and OpenBao
    answering while sealed are each RED. Each typed result L21 expects is the product client's own:
    TrackingUnavailableError (MLflow client), ArgillaUnavailableError (Argilla client, which the
    review routes return as 503 argilla_unavailable), secret_backend_error (the secret resolver's
    typed state). run_live runs L21 before L10's regenerate.
MA3 the compact placement's envelope (infra/internal/dependency-inventory.yaml): one per long-running
    service compose starts on a CPU host, on the entry that runs it (S20, its faults RED); P16's
    comparison fails closed (a value over its ceiling, a service or metric not measured) and reads
    `docker stats` units exactly; the live run measures before any check that stops a service, and
    ci.yml's internal-placement-integration job uploads the raw results with the pinned
    upload-artifact action.

Under MUTATION_GATE_MUTANT=1 the first failed check ends the run (tests/tasks/ftf_1003_mutant_exit.py).
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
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

import ftf_1003_mutant_exit as mutant_exit  # noqa: E402

CID = "FTF-R008-P2c-MA"
FAILURES: list[str] = []
CHECKS = [0]
SCHEMA = ROOT / "infra/internal/dependency-inventory.schema.json"
PRODUCTION_INVENTORY = ROOT / "infra/internal/helm/dependency-inventory.yaml"
CHART_README = ROOT / "infra/internal/helm/README.md"
SINGLE_REPLICA = ("temporal", "mlflow", "argilla", "opensearch", "redis", "openbao")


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
    "internal_production_for_r008p2cma", "tests/integration/test_internal_production.py"
)
placement = _load(
    "internal_placement_for_r008p2cma", "tests/integration/test_internal_placement.py"
)
CI = ROOT / ".github/workflows/ci.yml"
UPLOAD_ACTION = "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"


# -- MA1 -----------------------------------------------------------------------------------------


def ma1_inventory() -> None:
    inv = yaml.safe_load(PRODUCTION_INVENTORY.read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    problems = [e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(inv)]
    check("MA1", "the production inventory is valid against the schema", not problems, problems[:2])
    lines = {e["id"]: e.get("availability") for e in inv["entries"] if "availability" in e}
    check(
        "MA1",
        f"availability lines on exactly the six single-replica components ({sorted(lines)})",
        sorted(lines) == sorted(SINGLE_REPLICA),
        sorted(lines),
    )
    check(
        "MA1",
        "each line: one replica, a failure effect, a recovery path, where its data lives, proven by L21",
        all(
            line["replicas"] == 1
            and line["failure_effect"].strip()
            and line["recovery"].strip()
            and line["data"].strip()
            and line["proven_by"] == "L21"
            for line in lines.values()
        ),
    )
    check(
        "MA1",
        "OpenBao's recovery names the operator's unseal; Redis's data line states no persistence",
        "unseal" in lines.get("openbao", {}).get("recovery", "")
        and "no persistence" in lines.get("redis", {}).get("data", ""),
    )
    bad = copy.deepcopy(inv)
    next(e for e in bad["entries"] if e["id"] == "mlflow")["availability"].pop("recovery")
    check(
        "MA1",
        "fault 'an availability line with no recovery path' -> RED (schema)",
        any(True for _ in jsonschema.Draft202012Validator(schema).iter_errors(bad)),
    )
    check(
        "MA1",
        "L21 takes down exactly these components, in its order (Temporal first, OpenBao last)",
        tuple(production.AVAILABILITY) == SINGLE_REPLICA,
        tuple(production.AVAILABILITY),
    )
    docs = production.availability_docs(inv)
    errors = production.check_availability(docs, inv)
    check("MA1", "R16 holds on the inventory's own shape", not errors, errors)
    missed, out = _quiet(lambda: production.availability_faults_missed(docs, inv))
    print(out, end="")
    reds = out.count("-> RED (R16)")
    check(
        "MA1",
        f"R16's faults each turn it RED ({reds} of {len(production.AVAILABILITY_FAULTS)})",
        missed == 0 and reds == len(production.AVAILABILITY_FAULTS) >= 6,
        missed,
    )
    readme = CHART_README.read_text(encoding="utf-8")
    check(
        "MA1",
        "the chart README's Limits keep the single-replica statement and name L21",
        "Single replicas, no availability claim" in readme and "L21" in readme,
    )


# -- MA2 -----------------------------------------------------------------------------------------


def ma2_l21_verdict() -> None:
    from packages.integrations.argilla.client import ArgillaUnavailableError
    from packages.integrations.mlflow.client import TrackingUnavailableError
    from packages.litellm_client.connection_validation import InferenceCheckState

    typed = production.L21_TYPED_DOWN
    check(
        "MA2",
        "the typed results L21 expects are the product clients' own (MLflow, Argilla, the secret resolver)",
        typed["mlflow"] == TrackingUnavailableError.__name__
        and {typed[c] for c in ("argilla", "opensearch", "redis")}
        == {ArgillaUnavailableError.__name__}
        and typed["openbao"] == InferenceCheckState.SECRET_BACKEND_ERROR.value
        and typed["temporal"] == "failed reaching server",
        typed,
    )
    missed, out = _quiet(production.availability_selftest)
    print(out, end="")
    reds = out.count("-> RED (L21)")
    check(
        "MA2",
        f"L21's verdict: every recovered component holds and each of its {reds} faults reddens it",
        missed == 0 and reds == len(production.L21_FAULTS) >= 15,
        missed,
    )
    for component in SINGLE_REPLICA:
        good = production._l21_good(component)
        good["down"]["read"] = "ok"
        check(
            "MA2",
            f"Law 17: {component} answering success while its pod is gone is RED",
            bool(production.availability_verdict(component, good)),
        )
    source = Path(production.__file__).read_text(encoding="utf-8")
    run_live = source[source.index("def run_live() -> int:") :]
    check(
        "MA2",
        "run_live runs L21 after L15/L16 and before L10's regenerate",
        run_live.index("opensearch_rotation(")
        < run_live.index("availability_live(root, unseal_key, creds)")
        < run_live.index("tls_upgrade("),
    )


# -- MA3 -----------------------------------------------------------------------------------------


def ma3_envelope() -> None:
    texts = placement.read_sources()
    errors = [e for e in placement.check_static(texts) if e.startswith("S20")]
    check(
        "MA3",
        "S20: an envelope for exactly the long-running services, each on its own entry",
        not errors,
        errors,
    )
    envelope = placement.declared_envelope()
    check(
        "MA3",
        f"the envelope covers the compact profile's {len(envelope)} long-running services (vLLM's gpu profile excepted)",
        len(envelope) >= 14
        and "vllm" not in envelope
        and {"postgres", "opensearch", "factory-api", "factory-web"} <= set(envelope),
        sorted(envelope),
    )
    s20 = [f for f in placement.FAULTS if f[2] == "S20"]
    reds = 0
    for _name, mutate, _tag in s20:
        reds += any(e.startswith("S20:") for e in placement.check_static(mutate(texts)))
    check("MA3", f"S20's faults each turn it RED ({reds} of {len(s20)})", reds == len(s20) >= 3)
    missed, out = _quiet(placement.envelope_selftest)
    print(out, end="")
    check(
        "MA3",
        f"P16's comparison and parsing hold and its {out.count('-> RED (P16)')} faults are RED",
        missed == 0 and out.count("-> RED (P16)") >= 8,
        missed,
    )
    ceiling = {"x": {"cpu_percent": 10, "memory_mib": 10, "connections": 10}}
    at = {
        p: {"x": {"cpu_percent": 10, "memory_mib": 10, "connections": 10}} for p in ("idle", "load")
    }
    over = {
        p: {"x": {"cpu_percent": 10, "memory_mib": 10.001, "connections": 10}}
        for p in ("idle", "load")
    }
    check(
        "MA3",
        "the comparison is strictly 'above the ceiling' (equal is within, any excess is RED)",
        placement.envelope_breaches(at, ceiling) == []
        and len(placement.envelope_breaches(over, ceiling)) == 2,
    )
    source = Path(placement.__file__).read_text(encoding="utf-8")
    live = source[source.index("def live(secrets_env") :]
    check(
        "MA3",
        "the live run measures after P10 and before the checks that stop a service",
        live.index("# P10 (FTF-R008-P1b)")
        < live.index("measure_live(env)")
        < live.index("health_live_checks(env)"),
    )
    ci = CI.read_text(encoding="utf-8")
    job = ci[
        ci.index("  internal-placement-integration:") : ci.index(
            "  internal-production-integration:"
        )
    ]
    check(
        "MA3",
        "internal-placement-integration uploads reports/placement-measure.json with the pinned upload-artifact action, always",
        UPLOAD_ACTION in job
        and "path: reports/placement-measure.json" in job
        and "if: always()" in job
        and str(placement.MEASURE_REPORT.relative_to(ROOT)) == "reports/placement-measure.json",
    )


def main() -> int:
    ma1_inventory()
    ma2_l21_verdict()
    ma3_envelope()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{CID}: {len(FAILURES)} check(s) failed")
        return 1
    print(f"{CID}: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
