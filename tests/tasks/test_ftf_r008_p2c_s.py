#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc,union-attr,arg-type,assignment,no-untyped-def,no-untyped-call"
# ruff: noqa: E501
"""FTF-R008-P2c-S -- the serving pod's PriorityClass comes from configuration; L20's verdicts.

Section 71.1: "Training, evaluation and serving have independent quotas; a large training run
cannot starve production inference." The internal production chart ranks serving above training
(R14); live check L20 (tests/integration/test_internal_production.py) shows the controller's real
serving pod keeping its place on kind. What this proof pins, with no cluster:

S1 workers/deploy/byoc_serving_manifests.py: the declaration's `priority_class` is optional (None:
   the pod names none) and, when given, a DNS-1123 name outside the cluster's own `system-`
   classes; anything else is refused before any object exists.
S2 workers/deploy/byoc_serving.py `ByocServingSettings.from_environment`: the class comes from
   SOVRA_SERVING_BYOC_PRIORITY_CLASS only (unset: None; set but empty or a `system-` class:
   refused). The `serving start` help names the variable.
S3 the real `ServingKubernetesProvider` on FTF-0804's scripted kubectl (the FTF-1003-P4-BYOC
   harness): a declared class is on the pod sent to the server dry run, on the pod admission
   judges and on the created Job's template; undeclared, none of them names a class, and a
   cluster default the server adds on the dry run is not a finding (unchanged behaviour).
S4 refusals, nothing created and no lease taken: the admitted pod (server dry run) in another
   class or in none, when one is declared -> REFUSED serving_pod_exposed. `pod_exposure` names the
   finding `priority_class`.
S5 the created Job's template in another class or in none (a Job-level mutating webhook), when
   one is declared -> not started, the Job deleted, the lease released.
S6 Law 11: the simulated GPU of L20 (the node label `sovra.dev/simulated-gpu`, the pod variable
   SOVRA_SIMULATED_GPU) appears in no product code or manifest (apps/, packages/, workers/,
   infra/; documentation excepted); a source carrying it is caught.
S7 L20's own arithmetic and verdicts (free CPU, the watch stream, the serving pod undisturbed, the
   client loop, the preempted Job) with their faults, and the live proof's settings reach the
   serving class through the environment.

Under MUTATION_GATE_MUTANT=1 the first failed check ends the run (tests/tasks/ftf_1003_mutant_exit.py).
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib.util
import io
import json
import sys
import types
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import ftf_1003_mutant_exit as mutant_exit  # noqa: E402


def _load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


byoc = _load("ftf1003p4byoc_for_r008p2cs", "tests/tasks/test_ftf_1003_p4_byoc.py")
p2 = byoc.p2

from workers.deploy import __main__ as deploy_cli  # noqa: E402
from workers.deploy import byoc_serving as bs  # noqa: E402
from workers.deploy import byoc_serving_manifests as bm  # noqa: E402

CID = "FTF-R008-P2c-S"
CLASS = "sovra-serving"
FAILURES: list[str] = []
CHECKS = [0]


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


def declaration(priority_class: str | None) -> Any:
    return dataclasses.replace(byoc.DECLARATION, priority_class=priority_class)


def settings(priority_class: str | None) -> Any:
    return dataclasses.replace(byoc.SETTINGS, serving=declaration(priority_class))


def refused(build: Any) -> bool:
    try:
        build()
    except ValueError:
        return True
    return False


# -- S1 ------------------------------------------------------------------------------------------


def s1_declaration() -> None:
    check("S1", "the class is optional: none by default", byoc.DECLARATION.priority_class is None)
    for name in (CLASS, "a", "serving.sovra-1", "a" * 253):
        check(
            "S1",
            f"a valid class is accepted ({name[:20]})",
            not refused(lambda n=name: declaration(n)),
        )
    for label, name in (
        ("empty", ""),
        ("upper case", "Sovra-serving"),
        ("the cluster's system-cluster-critical", "system-cluster-critical"),
        ("the cluster's system-node-critical", "system-node-critical"),
        ("a leading dash", "-serving"),
        ("a trailing dot", "serving."),
        ("too long", "a" * 254),
        ("not a string", 7),
        ("a space", "sovra serving"),
    ):
        check("S1", f"a class that is {label} is refused", refused(lambda n=name: declaration(n)))


# -- S2 ------------------------------------------------------------------------------------------

BASE_ENV = {
    "SOVRA_SERVING_BYOC_IMAGE": byoc.IMAGE,
    "SOVRA_SERVING_ENGINE_PORT": "8000",
    "SOVRA_SERVING_PORT": "8100",
    "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM": "sovra-weights",
    "SOVRA_SERVING_BYOC_KEY_SECRET": "serving-key",
    "SOVRA_SERVING_BYOC_KEY_SECRET_KEY": "api-key",
    "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS": "app=support-agent",
    "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS": "3600",
}


def s2_environment() -> None:
    unset = bs.ByocServingSettings.from_environment(BASE_ENV)
    check(
        "S2",
        "SOVRA_SERVING_BYOC_PRIORITY_CLASS unset: no class",
        unset.serving.priority_class is None,
    )
    given = bs.ByocServingSettings.from_environment(
        {**BASE_ENV, "SOVRA_SERVING_BYOC_PRIORITY_CLASS": CLASS}
    )
    check(
        "S2",
        "SOVRA_SERVING_BYOC_PRIORITY_CLASS set: that class",
        given.serving.priority_class == CLASS,
    )
    for value in ("", "system-node-critical", "Serving"):
        check(
            "S2",
            f"SOVRA_SERVING_BYOC_PRIORITY_CLASS={value!r} is refused (never defaulted)",
            refused(
                lambda v=value: bs.ByocServingSettings.from_environment(
                    {**BASE_ENV, "SOVRA_SERVING_BYOC_PRIORITY_CLASS": v}
                )
            ),
        )
    check(
        "S2",
        "the `serving start` help names SOVRA_SERVING_BYOC_PRIORITY_CLASS",
        "SOVRA_SERVING_BYOC_PRIORITY_CLASS" in deploy_cli.SERVING_START_HELP,
    )


# -- S3 - S5 -------------------------------------------------------------------------------------


def sent_pods(w: Any) -> list[dict]:
    return [
        json.loads(stdin)
        for args, stdin, _ in w.k.calls
        if "--dry-run=server" in args and stdin and json.loads(stdin).get("kind") == "Pod"
    ]


def started(w: Any, key: str) -> Any:
    w.ready_on_first_poll()
    return w.start(key=key)


def s3_class_on_the_pod(factory: Any) -> None:
    w = byoc.World(factory, settings=settings(CLASS))
    result = started(w, "classed")
    check(
        "S3",
        f"declared: serving STARTED ({result.status} {result.code})",
        result.status == "STARTED",
        result,
    )
    if result.status != "STARTED":
        return
    template = w.k.job()["spec"]["template"]["spec"]
    check(
        "S3",
        "declared: the created Job's pod template names the declared class",
        template.get("priorityClassName") == CLASS,
        template.get("priorityClassName"),
    )
    pods = sent_pods(w)
    check(
        "S3",
        "declared: the pod sent to the server dry run names the declared class",
        bool(pods) and all(p["spec"].get("priorityClassName") == CLASS for p in pods),
        [p["spec"].get("priorityClassName") for p in pods],
    )
    admitted = [call[2] for call in w.admit.calls]
    check(
        "S3",
        "declared: the pod FTF-0805 admission judges names the declared class",
        bool(admitted) and all(m["spec"].get("priorityClassName") == CLASS for m in admitted),
    )

    plain = byoc.World(factory)
    result = started(plain, "unclassed")
    template = plain.k.job()["spec"]["template"]["spec"] if plain.k.jobs else {}
    check(
        "S3",
        "undeclared: STARTED and no class anywhere (sent, admitted, Job), as before",
        result.status == "STARTED"
        and "priorityClassName" not in template
        and not any("priorityClassName" in p["spec"] for p in sent_pods(plain))
        and not any("priorityClassName" in c[2]["spec"] for c in plain.admit.calls),
        result,
    )
    default = byoc.World(factory)
    default.k.dry_mutate["Pod"] = lambda pod: pod["spec"].update(
        priorityClassName="cluster-default", priority=1000
    )
    result = started(default, "cluster-default")
    check(
        "S3",
        "undeclared: a cluster default class the server adds on the dry run is not a finding",
        result.status == "STARTED",
        result,
    )


def s4_admitted_pod(factory: Any) -> None:
    for label, mutate in (
        (
            "in the training class",
            lambda pod: pod["spec"].update(priorityClassName="sovra-training"),
        ),
        ("in no class", lambda pod: pod["spec"].pop("priorityClassName", None)),
    ):
        w = byoc.World(factory, settings=settings(CLASS))
        w.k.dry_mutate["Pod"] = mutate
        result = w.start(key="admitted-" + label.replace(" ", "-"))
        check(
            "S4",
            f"declared: the admitted pod {label} -> REFUSED serving_pod_exposed, nothing created, no lease ({result.status} {result.code})",
            result.status == "REFUSED"
            and result.code == "serving_pod_exposed"
            and not w.k.jobs
            and not w.k.objects
            and not w.leases.calls,
            result,
        )
    pod = {"spec": {"priorityClassName": "sovra-training"}}
    check(
        "S4",
        "pod_exposure names the finding priority_class (declared, another class)",
        "priority_class" in bm.pod_exposure(pod, declaration(CLASS)),
    )
    check(
        "S4",
        "pod_exposure: the declared class is no finding",
        "priority_class"
        not in bm.pod_exposure({"spec": {"priorityClassName": CLASS}}, declaration(CLASS)),
    )
    # The comparison is exact (never normalised), even for a name the constructor would refuse.
    odd = declaration(CLASS)
    object.__setattr__(odd, "priority_class", " Sovra-Serving")
    check(
        "S4",
        "pod_exposure compares the class exactly: the same odd spelling is no finding",
        "priority_class"
        not in bm.pod_exposure({"spec": {"priorityClassName": " Sovra-Serving"}}, odd),
    )
    check(
        "S4",
        "pod_exposure compares the class exactly: a case or space variant is a finding",
        "priority_class" in bm.pod_exposure({"spec": {"priorityClassName": "sovra-serving"}}, odd),
    )
    check(
        "S4",
        "pod_exposure: undeclared, any class is no finding",
        "priority_class" not in bm.pod_exposure(pod, declaration(None)),
    )


def s5_job_template(factory: Any) -> None:
    for label, mutate in (
        (
            "in the training class",
            lambda job: job["spec"]["template"]["spec"].update(priorityClassName="sovra-training"),
        ),
        ("in no class", lambda job: job["spec"]["template"]["spec"].pop("priorityClassName", None)),
    ):
        w = byoc.World(factory, settings=settings(CLASS))
        w.k.create_mutate = mutate
        result = started(w, "job-" + label.replace(" ", "-"))
        check(
            "S5",
            f"declared: the created Job's template {label} -> not started, the Job deleted, the lease released ({result.status} {result.code})",
            result.status != "STARTED" and not w.k.jobs and not w.active_leases(),
            result,
        )
    w = byoc.World(factory, settings=settings(CLASS))
    live = {"spec": {"template": {"spec": {"priorityClassName": "sovra-training"}}}}
    sent = {"spec": {"priorityClassName": CLASS}}
    check(
        "S5",
        "the provider's drift check names priorityClassName",
        "priorityClassName" in w.provider._template_drift(live, {"spec": {}}, sent),
    )
    odd = byoc.World(factory, settings=settings(CLASS))
    object.__setattr__(odd.provider._serving, "priority_class", " Sovra-Serving")
    same = {"spec": {"template": {"spec": {"priorityClassName": " Sovra-Serving"}}}}
    variant = {"spec": {"template": {"spec": {"priorityClassName": "sovra-serving"}}}}
    check(
        "S5",
        "the drift check compares the class exactly (the same odd spelling: no drift; a case or space variant: drift)",
        "priorityClassName" not in odd.provider._template_drift(same, {"spec": {}}, sent)
        and "priorityClassName" in odd.provider._template_drift(variant, {"spec": {}}, sent),
    )
    plain = byoc.World(factory)
    check(
        "S5",
        "undeclared: the template's class is no drift (unchanged behaviour)",
        "priorityClassName" not in plain.provider._template_drift(live, {"spec": {}}, {"spec": {}}),
    )


# -- S6 ------------------------------------------------------------------------------------------

SIMULATION_MARKS = ("sovra.dev/simulated-gpu", "SOVRA_SIMULATED_GPU")
PRODUCT_ROOTS = ("apps", "packages", "workers", "infra")
SKIP_PARTS = {"node_modules", ".next", "__pycache__", ".venv", "dist", "build"}


def simulation_in(texts: dict[str, str]) -> list[str]:
    return sorted(path for path, text in texts.items() if any(m in text for m in SIMULATION_MARKS))


def product_texts() -> dict[str, str]:
    found: dict[str, str] = {}
    for root in PRODUCT_ROOTS:
        for path in (ROOT / root).rglob("*"):
            if (
                not path.is_file()
                or SKIP_PARTS & set(path.parts)
                or path.suffix == ".md"  # documentation may name the proof's simulation
                or path.stat().st_size > 2_000_000
            ):
                continue
            try:
                found[str(path.relative_to(ROOT))] = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
    return found


def s6_law11() -> None:
    texts = product_texts()
    hits = simulation_in(texts)
    check(
        "S6",
        f"Law 11: the simulated GPU appears in no product source ({len(texts)} files under {', '.join(PRODUCT_ROOTS)})",
        bool(texts) and not hits,
        hits,
    )
    faulty = {**texts, "workers/training/x.py": f"LABEL = '{SIMULATION_MARKS[0]}'"}
    check(
        "S6",
        "fault 'a product source carrying the simulated-GPU mark' -> RED",
        simulation_in(faulty) == ["workers/training/x.py"],
    )
    integration = (ROOT / "tests/integration/test_internal_production.py").read_text(
        encoding="utf-8"
    )
    check(
        "S6",
        "the simulated GPU is the live proof's own (it marks the node and every training pod it places)",
        all(m in integration for m in SIMULATION_MARKS),
    )


# -- S7 ------------------------------------------------------------------------------------------


def s7_live_proof() -> None:
    live = _load(
        "internal_production_for_r008p2cs", "tests/integration/test_internal_production.py"
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        missed = live.serving_protection_selftest()
    print(out.getvalue(), end="")
    faults = out.getvalue().count("-> RED (L20)")
    check(
        "S7",
        f"L20's self-test: every verdict holds and each of its {faults} faults reddens",
        missed == 0 and faults >= 15,
        missed,
    )
    cfg = live.serving_settings(
        byoc.IMAGE,
        "sovra-jobs",
        "10.0.0.1:8080",
        "10.0.0.2:8080",
        types.SimpleNamespace(CLIENT_NS="agents"),
    )
    check(
        "S7",
        f"the live proof's serving settings reach the chart's serving class through SOVRA_SERVING_BYOC_PRIORITY_CLASS ({cfg.serving.priority_class})",
        cfg.serving.priority_class == f"{live.RELEASE}-serving" and cfg.gpu_count == 0,
    )
    check(
        "S7",
        "run_live ends with the serving-protection check (L20)",
        "serving_protection_live(tag, extra)" in Path(live.__file__).read_text(encoding="utf-8"),
    )


def main() -> int:
    s1_declaration()
    s2_environment()
    with p2.sqlite_world() as (factory, _audit, gate):
        gate.artifact.source_uri = "models/support-agent-v7"
        s3_class_on_the_pod(factory)
        s4_admitted_pod(factory)
        s5_job_template(factory)
    s6_law11()
    s7_live_proof()
    failures = FAILURES + list(byoc.FAILURES) + list(p2.FAILURES)
    if failures:
        print("\n".join(failures))
        print(f"{CID}: {len(failures)} check(s) failed")
        return 1
    print(f"{CID}: all {CHECKS[0]} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
