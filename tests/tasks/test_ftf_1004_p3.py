# mypy: disable-error-code="assignment,arg-type,func-returns-value,misc,unused-ignore,name-defined,union-attr,attr-defined,index"
# ruff: noqa: E501
"""FTF-1004-P3 -- LoRA adapters on the Kubernetes (BYOC) serving pod.

1. The plan: `plan_serving_inputs` plans the approved adapters with no file read and gives the
   exact identity the pod reproduces from the files (`compile_serving_inputs`); the pod plan
   carries each adapter (name, version id, recorded location, digest, base digest) and a
   base-only plan is the text it always was.
2. The pod (`serving_pod.run_pod`, through the test-only stand-in entry): the base and every
   adapter are verified from the read-only mount, re-hashed immediately before the engine is
   launched, each route compiled to its own version's directory; readiness is the adapter probe
   (exact listing, each adapter a child of the base, answers pairwise distinct). Wrong rank,
   wrong template, a drifted adapter end REFUSED with a typed code before any launch.
3. The controller (`ByocServingController.start`, scripted cluster): adapters are resolved by an
   approved version id through the same gate as the local provider; a missing, other-project,
   unvalidated or roleless adapter is `adapter_not_approved` before anything is dry-run, leased
   or applied; the Job's plan carries the approved versions' own locations under the mount.

The pod spec is unchanged by this slice (the adapters lie on the one declared read-only claim),
so the FTF-0805 admission is imported unchanged: `admission_unchanged` runs the REAL
`admit_provisioning` on the pod the controller builds for a deployment with adapters.

The engine is the stand-in (it applies no weights); real adapters on a GPU are owed. NOT proven
anywhere: that a route's output equals an approved reference output (FTF-1004-F1).

Run: `uv run python3 tests/tasks/test_ftf_1004_p3.py`
"""

from __future__ import annotations

import copy
import dataclasses
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import types
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import ftf_1003_mutant_exit as mutant_exit  # noqa: E402


def _load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p4 = _load("ftf1003p4_for_1004p3", "tests/tasks/test_ftf_1003_p4.py")
pb = _load("ftf1003p4byoc_for_1004p3", "tests/tasks/test_ftf_1003_p4_byoc.py")
l2 = _load("ftf1004p2_for_p3", "tests/tasks/test_ftf_1004_p2.py")

from workers.deploy import byoc_serving as bs  # noqa: E402
from workers.deploy import serving_pod as sp  # noqa: E402
from workers.deploy.adapters.vllm_adapter import lora_loading as ll  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402
from workers.training import provisioning_security_policies as psp  # noqa: E402

CID = "FTF-1004-P3"
FAILURES: list[str] = []
KEY = "sk-pod-key"
BASE = "support-agent-v7"
REFUSED = ("REFUSED", "adapter_not_approved")
ENTRY = p4.ENTRY


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        print(f"FAIL [{CID}] {description}", flush=True)
        if mutant_exit.mutant_run():
            mutant_exit.end_mutant_run(f"(stopping: mutant run) [{CID}]")


def refused(label: str, action: Any, code: str, reason: str | None = None) -> None:
    try:
        action()
    except sc.VllmServingConfigError as exc:
        check(
            f"{label}: {code} {reason or ''} (got {exc.code} {exc.reason})",
            exc.code == code and (reason is None or exc.reason == reason),
        )
        return
    check(f"{label}: expected refusal {code}, got success", False)


def refs(pod: Any, fx: Any, *names: str, **over: Any) -> tuple[sc.ApprovedAdapterRef, ...]:
    made = []
    for name in names:
        uri = f"adapters/p3-{name}"
        made.append(
            sc.ApprovedAdapterRef(
                name=name,
                organization_id=p4.ORG,
                project_id=p4.PROJECT,
                model_version_id=str(uuid.uuid5(uuid.NAMESPACE_DNS, name)),
                approved_root=fx.root,
                source_uri=uri,
                registry_weights_digest=fx.digest(uri),
                base_weights_digest=pod.artifact.registry_weights_digest,
            )
        )
    return tuple(dataclasses.replace(r, **over) for r in made) if over else tuple(made)


def lora_request(pod: Any, *names: str, **over: Any) -> dict[str, Any]:
    return pod.request(adapters=list(names), max_lora_rank=16, **over)


def lora_plan(pod: Any, adapters: tuple, request: dict[str, Any] | None = None) -> sp.PodPlan:
    request = request or lora_request(pod, *(a.name for a in adapters))
    planned = sc.plan_serving_inputs(
        request, declaration=pod.declaration, artifact=pod.artifact, adapters=adapters
    )
    return sp.PodPlan(
        request=request,
        artifact=pod.artifact,
        declaration=pod.declaration,
        serving_config_sha256=planned.serving_config_sha256,
        front_port=pod.front_port,
        engine_port=pod.engine_port,
        deployment_id=p4.DEPLOYMENT,
        adapters=adapters,
    )


# -- 1. the plan ---------------------------------------------------------------------------------


def plan_suite(fx: Any) -> None:
    pod = p4.Pod(fx)
    both = refs(pod, fx, "tone", "billing")
    request = lora_request(pod, "tone", "billing")
    planned = sc.plan_serving_inputs(
        request, declaration=pod.declaration, artifact=pod.artifact, adapters=both
    )
    compiled = sc.compile_serving_inputs(
        request, declaration=pod.declaration, artifact=pod.artifact, adapters=both
    )
    check(
        "plan: the controller's file-free plan and the pod's verified compile are one identity",
        planned.serving_config_sha256 == compiled.serving_config_sha256
        and planned.argv == compiled.argv
        and dict(planned.adapter_digests) == {r.name: r.registry_weights_digest for r in both},
    )
    at = list(planned.argv).index("--lora-modules")
    check(
        "plan: each route is planned at its own version's location under the mount",
        list(planned.argv[at + 1 : at + 3])
        == [f"tone={fx.root / 'adapters/p3-tone'}", f"billing={fx.root / 'adapters/p3-billing'}"],
    )
    one = sc.plan_serving_inputs(
        lora_request(pod, "tone"),
        declaration=pod.declaration,
        artifact=pod.artifact,
        adapters=both[:1],
    )
    check(
        "plan: the identity follows the adapter set",
        one.serving_config_sha256 != planned.serving_config_sha256,
    )

    def plan(adapters: tuple, req: dict[str, Any] | None = None) -> Any:
        return lambda: sc.plan_serving_inputs(
            req or request, declaration=pod.declaration, artifact=pod.artifact, adapters=adapters
        )

    refused(
        "plan: adapters requested, none approved",
        plan(()),
        "adapter_not_approved",
        "adapters_not_planned_for_this_provider",
    )
    differs = "adapter_set_differs_from_approved"
    refused(
        "plan: an approved adapter that is not requested",
        plan(both, lora_request(pod, "tone")),
        "adapter_not_approved",
        differs,
    )
    refused(
        "plan: a requested adapter that is not approved",
        plan(both[:1]),
        "adapter_not_approved",
        differs,
    )
    refused(
        "plan: the approved adapters in another order than requested",
        plan(both[::-1]),
        "adapter_not_approved",
        differs,
    )
    refused(
        "plan: an adapter of another organization handed in",
        plan((both[0], dataclasses.replace(both[1], organization_id=str(uuid.uuid4())))),
        "adapter_not_approved",
        differs,
    )
    refused(
        "plan: an adapter of another project handed in",
        plan((both[0], dataclasses.replace(both[1], project_id=str(uuid.uuid4())))),
        "adapter_not_approved",
        differs,
    )
    for label, digest in (
        ("another base", "sha256:" + "b" * 64),
        ("a malformed base digest", "sha256:xyz"),
    ):
        refused(
            f"plan: an adapter recorded against {label}",
            plan(refs(pod, fx, "tone", "billing", base_weights_digest=digest)),
            "adapter_not_approved",
            "adapter_not_approved_for_this_base",
        )
    refused(
        "plan: an adapter digest that is not a digest",
        plan(refs(pod, fx, "tone", "billing", registry_weights_digest="sha256:nope")),
        "artifact_digest_mismatch",
        "registry_digest_malformed",
    )
    refused(
        "plan: an adapter outside the weights mount",
        plan(refs(pod, fx, "tone", "billing", approved_root=fx.root.parent)),
        "path_not_approved",
        "adapter_outside_the_weights_mount",
    )
    twice = "adapter_served_under_two_names"
    two = lora_request(pod, "tone", "tone2")
    refused(
        "plan: one version under two route names",
        plan((both[0], dataclasses.replace(both[0], name="tone2")), two),
        "adapter_not_approved",
        twice,
    )
    refused(
        "plan: two versions at one location under two route names",
        plan(
            (
                both[0],
                dataclasses.replace(both[0], name="tone2", model_version_id=str(uuid.uuid4())),
            ),
            two,
        ),
        "adapter_not_approved",
        twice,
    )
    refused(
        "plan: one location spelled two ways under two route names",
        plan(
            (
                both[0],
                dataclasses.replace(
                    both[0],
                    name="tone2",
                    model_version_id=str(uuid.uuid4()),
                    source_uri=both[0].source_uri.replace("/", "/./", 1),
                ),
            ),
            two,
        ),
        "adapter_not_approved",
        twice,
    )
    for uri in ("../adapters/p3-tone", "/etc", "adapters//x", "adapters/./x", ""):
        refused(
            f"plan: an adapter location {uri!r}",
            plan((dataclasses.replace(both[0], source_uri=uri), both[1])),
            "path_not_approved",
            "artifact_path_refused",
        )

    # the pod plan's text
    base_only = pod.plan()
    with_adapters = lora_plan(pod, both)
    text = with_adapters.to_json()
    parsed = sp.parse_plan(text)
    check(
        "plan json: adapters round trip (name, version, location, digests; scope and mount from the plan)",
        parsed == with_adapters and parsed.adapters == both and parsed.to_json() == text,
    )
    document = json.loads(base_only.to_json())
    check(
        "plan json: a base-only plan carries no adapters key and parses to no adapters",
        "adapters" not in document and sp.parse_plan(base_only.to_json()).adapters == (),
    )
    check(
        "plan json: it travels in the Job command's bounded parts",
        "".join(sp.plan_arguments(with_adapters)[1::2]) == text
        and all(len(part) <= sp.PLAN_PART_CHARS for part in sp.plan_arguments(with_adapters)[1::2]),
    )
    good = json.loads(text)
    entry = good["adapters"][0]
    for label, change in (
        ("an empty adapters list", {"adapters": []}),
        ("adapters that are not a list", {"adapters": {"tone": entry}}),
        ("an adapter that is not an object", {"adapters": ["tone"]}),
        ("an adapter with an unknown key", {"adapters": [{**entry, "path": "/x"}]}),
        (
            "an adapter with a key missing",
            {"adapters": [{k: v for k, v in entry.items() if k != "weights_digest"}]},
        ),
        ("an adapter with an empty value", {"adapters": [{**entry, "source_uri": ""}]}),
        ("an adapter value that is not text", {"adapters": [{**entry, "name": 7}]}),
        ("an adapter id that is not a UUID", {"adapters": [{**entry, "model_version_id": "mv-1"}]}),
        ("an unknown plan key beside adapters", {"extra": 1}),
    ):
        try:
            sp.parse_plan(json.dumps({**good, **change}))
            check(f"plan json: {label} refused", False)
        except ValueError:
            pass
    check(
        "the pod's closed outcome set holds every adapter refusal code",
        set(ll.LORA_LOADING_ERROR_CODES) <= sp.POD_OUTCOME_CODES,
    )


# -- 2. the pod ----------------------------------------------------------------------------------


def run_entry(pod: Any, plan: sp.PodPlan, mode: str = "serve", startup: float = 30.0) -> Any:
    tmp = Path(pod.fx.base) / f"tmp-{uuid.uuid4().hex[:6]}"
    tmp.mkdir()
    process = subprocess.Popen(
        [
            sys.executable,
            str(ENTRY),
            *sp.plan_arguments(plan),
            "--mode",
            mode,
            "--startup-timeout",
            str(startup),
            "--termination-log",
            str(tmp / "termination-log"),
        ],
        env={"PATH": os.environ["PATH"], "TMPDIR": str(tmp), "SOVRA_SERVING_API_KEY": KEY},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    process.tmp = tmp  # type: ignore[attr-defined]
    return process


def ended(process: Any, timeout: float = 60.0) -> tuple[int, dict[str, Any], dict[str, Any]]:
    """(exit code, the last printed answer, the termination message) of a pod that ends itself."""
    try:
        out, _err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.send_signal(signal.SIGTERM)
        out, _err = process.communicate(timeout=60)
        return -1, {"status": "STILL_RUNNING"}, {}
    docs = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    message = process.tmp / "termination-log"
    return (
        process.returncode,
        docs[-1] if docs else {},
        json.loads(message.read_text()) if message.exists() else {},
    )


def _chat(port: int, route: str) -> tuple[int, Any]:
    status, answer = l2.call(
        port,
        "/v1/chat/completions",
        KEY,
        {
            "model": route,
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 8,
            "temperature": 0,
        },
    )
    if status != 200 or not isinstance(answer, dict):
        return status, None
    return status, answer["choices"][0]["message"]["content"]


def pod_suite(fx: Any) -> None:
    pod = p4.Pod(fx)
    both = refs(pod, fx, "tone", "billing")
    process = run_entry(pod, lora_plan(pod, both))
    try:
        check("pod: ready with two adapters (the adapter probe)", p4.wait_ready(pod.front_port))
        status, listing = l2.call(pod.front_port, "/v1/models", KEY)
        listed = {m["id"]: m.get("parent") for m in (listing or {}).get("data", [])}
        check(
            f"pod: the front lists the base and both adapters under it ({listed})",
            status == 200 and listed == {BASE: None, "tone": BASE, "billing": BASE},
        )
        answers = {route: _chat(pod.front_port, route) for route in (BASE, "tone", "billing")}
        check(
            f"pod: each route answers as its own files, all different ({answers})",
            all(s == 200 for s, _ in answers.values())
            and len({t for _, t in answers.values()}) == 3,
        )
        record = json.loads((process.tmp / "serving" / "stand-in-record.json").read_text())
        argv = record["argv"]
        at = argv.index("--lora-modules")
        check(
            "pod: the engine was given each route's own verified directory",
            argv[at + 1 : at + 3]
            == [
                f"tone={fx.root / 'adapters/p3-tone'}",
                f"billing={fx.root / 'adapters/p3-billing'}",
            ],
        )
    finally:
        process.send_signal(signal.SIGTERM)
    code, last, message = ended(process)
    check(
        f"pod: stop -> TERMINATED, exit 0, the same answer as the termination message ({code} {last})",
        code == sp.EXIT_STOPPED and last.get("status") == "TERMINATED" and message == last,
    )

    # readiness: an engine that does not apply, over-lists or orphans the adapters is never ready
    for mode in ("lora_ignored", "lora_extra", "lora_orphan"):
        pod = p4.Pod(fx)
        code, last, message = ended(run_entry(pod, lora_plan(pod, both), mode=mode, startup=1.5))
        check(
            f"pod {mode}: never ready, FAILED startup_timeout ({code} {last})",
            code == sp.EXIT_FAILED
            and (last.get("status"), last.get("code")) == ("FAILED", "startup_timeout")
            and message == last,
        )

    # the pod verifies the adapters' own files before any launch
    def files_refused(label: str, name: str, code: str, plan_from: Any = None) -> None:
        pod = p4.Pod(fx)
        adapters = refs(pod, fx, name)
        plan = (plan_from or (lambda: lora_plan(pod, adapters, lora_request(pod, name))))()
        process = run_entry(pod, plan)
        exit_code, last, message = ended(process)
        check(
            f"pod: {label}: REFUSED {code}, nothing launched ({exit_code} {last})",
            exit_code == sp.EXIT_REFUSED
            and (last.get("status"), last.get("code")) == ("REFUSED", code)
            and message == last
            and not (process.tmp / "serving" / "stand-in-record.json").exists(),
        )

    files_refused("wrong rank (config 8, tensors 16)", "rank", "adapter_rank_mismatch")
    files_refused("rank above the declared ceiling", "rank32", "adapter_rank_mismatch")
    files_refused("another chat template than the base", "template", "adapter_template_mismatch")
    files_refused("tokenizer additions", "tokens", "adapter_tokenizer_additions_refused")
    files_refused("not a LoRA adapter", "ia3", "adapter_config_invalid")
    pod = p4.Pod(fx)
    drifted = refs(pod, fx, "drift")
    plan = lora_plan(pod, drifted, lora_request(pod, "drift"))
    target = fx.root / "adapters/p3-drift/adapter_model.safetensors"
    original = target.read_bytes()
    target.write_bytes(original + b"changed on the claim")
    try:
        process = run_entry(pod, plan)
        exit_code, last, _message = ended(process)
    finally:
        target.write_bytes(original)
    check(
        f"pod: adapter files that differ from the planned digest: REFUSED artifact_digest_mismatch ({exit_code} {last})",
        exit_code == sp.EXIT_REFUSED
        and (last.get("status"), last.get("code")) == ("REFUSED", "artifact_digest_mismatch")
        and not (process.tmp / "serving" / "stand-in-record.json").exists(),
    )
    # a plan whose identity is not the one the verified files give
    pod = p4.Pod(fx)
    plan = dataclasses.replace(lora_plan(pod, both), serving_config_sha256="0" * 64)
    exit_code, last, _message = ended(run_entry(pod, plan))
    check(
        f"pod: a planned identity the files do not reproduce: REFUSED serving_config_mismatch ({exit_code} {last})",
        exit_code == sp.EXIT_REFUSED and last.get("code") == "serving_config_mismatch",
    )

    # re-hash immediately before launch, and the probe choice, in process
    def in_process(plan: sp.PodPlan, **kw: Any) -> tuple[int, list, list]:
        documents: list[Any] = []
        launched: list[Any] = []

        def never(argv: Any, env: Any, cwd: Path) -> Any:
            launched.append(list(argv))
            raise OSError("this proof launches nothing")

        options: dict[str, Any] = dict(
            api_key=KEY,
            validate=lambda compiled: None,
            launch=never,
            probe=p4.ScriptedProbe(),
            stop=threading.Event(),
            run_dir=Path(fx.base) / f"inproc-{uuid.uuid4().hex[:6]}",
            events=lambda event: None,
            emit=documents.append,
            final=lambda document: None,
        )
        options.update(kw)
        return sp.run_pod(plan, **options), documents, launched

    pod = p4.Pod(fx)
    late = refs(pod, fx, "late")
    plan = lora_plan(pod, late, lora_request(pod, "late"))
    target = fx.root / "adapters/p3-late/adapter_model.safetensors"
    original = target.read_bytes()

    def swap(compiled: Any) -> None:
        target.write_bytes(original + b"changed after the compile")

    try:
        code, documents, launched = in_process(plan, validate=swap)
    finally:
        target.write_bytes(original)
    check(
        f"pod: adapter changed between the compile and the launch: REFUSED artifact_digest_mismatch, never launched ({code} {documents[-1:]})",
        code == sp.EXIT_REFUSED
        and documents[-1].get("code") == "artifact_digest_mismatch"
        and launched == [],
    )
    chosen: list[Any] = []
    pod = p4.Pod(fx)
    code, documents, launched = in_process(
        lora_plan(pod, both),
        adapter_probe=lambda served, names: chosen.append((served, tuple(names))),
    )
    check(
        f"pod: the adapter probe is built for the base and the adapter routes, before the launch ({chosen})",
        chosen == [(BASE, ("tone", "billing"))]
        and len(launched) == 1
        and documents[-1].get("code") == "engine_launch_failed",
    )
    chosen.clear()
    pod = p4.Pod(fx)
    code, documents, launched = in_process(
        pod.plan(), adapter_probe=lambda served, names: chosen.append(served)
    )
    check(
        "pod: a base-only plan builds no adapter probe and does no adapter re-check",
        chosen == [] and len(launched) == 1,
    )


# -- 3. the controller on the scripted cluster ---------------------------------------------------


def controller_suite(fx: Any) -> None:
    p2 = pb.p2

    class Store(p2.MemoryStore):
        def approve_adapter(self, project_id: uuid.UUID, version_id: uuid.UUID) -> Any:
            with self._lock:
                return self.inner.approve_adapter(project_id, version_id)

    p2.MemoryStore = Store
    with p2.sqlite_world() as (factory, _audit, gate):
        gate.artifact.source_uri = "models/support-agent-v7"
        registry = l2.Registry(fx)
        restore = registry.install()
        try:
            tone = registry.add("adapters/p3-tone")
            billing = registry.add("adapters/p3-billing")
            w = pb.World(factory)
            w.ready_on_first_poll()
            result = w.start(key="lora", serving=l2.serving({"tone": tone, "billing": billing}))
            check(f"controller: STARTED with two adapters ({result})", result.status == "STARTED")
            command = w.k.job()["spec"]["template"]["spec"]["containers"][0]["command"]
            parts = [command[i + 1] for i, a in enumerate(command) if a == "--plan-part"]
            plan = sp.parse_plan("".join(parts))
            mount = Path(pb.SETTINGS.serving.weights_mount)
            check(
                f"controller: the Job's plan carries each approved version at its own location under the mount ({plan.adapters})",
                [
                    (a.name, a.model_version_id, a.source_uri, str(a.approved_root))
                    for a in plan.adapters
                ]
                == [
                    ("tone", str(tone), "adapters/p3-tone", str(mount)),
                    ("billing", str(billing), "adapters/p3-billing", str(mount)),
                ]
                and all(a.registry_weights_digest == fx.digest(a.source_uri) for a in plan.adapters)
                and all(
                    a.base_weights_digest == gate.version.weights_digest for a in plan.adapters
                ),
            )
            check(
                "controller: the version ids are the controller's own key (never in the pod's request)",
                vc.ADAPTER_VERSIONS_KEY not in plan.request
                and plan.request.get("adapters") == ["tone", "billing"],
            )
            check(
                "controller: the recorded configuration digest is the plan's identity",
                result.deployment is not None
                and result.deployment.serving_config_sha256 == plan.serving_config_sha256,
            )
            container = w.k.job()["spec"]["template"]["spec"]
            claims = [v for v in container["volumes"] if "persistentVolumeClaim" in v]
            check(
                "controller: the pod is the same pod as without adapters: one claim, read-only (the adapters lie on it)",
                claims
                == [
                    {
                        "name": "weights",
                        "persistentVolumeClaim": {
                            "claimName": pb.SETTINGS.serving.weights_claim,
                            "readOnly": True,
                        },
                    }
                ],
            )

            def nothing_applied(world: Any) -> bool:
                return (
                    not world.k.jobs
                    and not world.k.objects
                    and world.k.dry_runs == []
                    and not world.active_leases()
                )

            def refused_start(label: str, document: dict, expected: tuple = REFUSED) -> None:
                world = pb.World(factory)
                outcome = world.start(key="refused", serving=document)
                check(
                    f"controller: {label}: {expected}, nothing dry-run, leased or applied ({outcome.status} {outcome.code})",
                    (outcome.status, outcome.code) == expected and nothing_applied(world),
                )

            refused_start("an unknown adapter version id", l2.serving({"tone": uuid.uuid4()}))
            refused_start(
                "another project's adapter",
                l2.serving({"tone": registry.add("adapters/p3-tone", project=p2.PROJECT2)}),
            )
            version = registry.add("adapters/p3-tone")
            registry.validated[version] = False
            refused_start("an adapter that is not validated", l2.serving({"tone": version}))
            version = registry.add("adapters/p3-tone")
            registry.roles[version] = frozenset()
            refused_start(
                "an adapter with no active role (or revoked)", l2.serving({"tone": version})
            )
            refused_start(
                "a full-weight version given as an adapter",
                l2.serving({"tone": registry.add("adapters/p3-tone", import_kind="full_weight")}),
            )
            refused_start(
                "a route with no version", l2.serving({"tone": tone}, adapter_versions={})
            )
            refused_start(
                "a path where the version id belongs", l2.serving({"tone": "/weights/adapters/x"})
            )
            other = uuid.uuid4()
            registry.versions[other] = types.SimpleNamespace(
                id=other,
                project_id=p2.PROJECT,
                weights_digest="sha256:" + "b" * 64,
                trainable_artifact_id=uuid.uuid4(),
            )
            refused_start(
                "an adapter imported against another base than the one served",
                l2.serving(
                    {"tone": registry.add("adapters/p3-tone", parent_model_version_id=other)}
                ),
            )
            escaped = registry.add("adapters/p3-tone")
            registry.artifacts[escaped].source_uri = "../outside"
            refused_start(
                "an adapter whose recorded location leaves the mount",
                l2.serving({"tone": escaped}),
                ("REFUSED", "path_not_approved"),
            )
            refused_start(
                "an engine adapter flag in the request",
                {**l2.serving({"tone": tone}), "lora_modules": ["tone=/x"]},
            )
            refused_start(
                "one adapter version under two route names",
                l2.serving({"tone": tone, "tone2": tone}),
            )
            refused_start(
                "two versions at one location under two route names",
                l2.serving({"tone": tone, "tone2": registry.add("adapters/p3-tone")}),
            )
            for lookalike in ("Adapter_Versions ", "ADAPTER_VERSIONS", " adapter_versions"):
                world = pb.World(factory)
                outcome = world.start(
                    key="lookalike", serving={**l2.serving({"tone": tone}), lookalike: {}}
                )
                check(
                    f"controller: {lookalike!r} is not the controller's key: an unknown serving key, REFUSED, nothing applied ({outcome.status} {outcome.code})",
                    outcome.status == "REFUSED" and nothing_applied(world),
                )
            world = pb.World(factory)

            def unreachable(project_id: Any, version_id: Any) -> Any:
                raise vc.StoreUnavailable

            world.store.approve_adapter = unreachable
            outcome = world.start(key="store-down", serving=l2.serving({"tone": tone}))
            check(
                f"controller: the store unreachable while an adapter is resolved is BLOCKED store_unavailable, never a refusal ({outcome.status} {outcome.code})",
                (outcome.status, outcome.code) == ("BLOCKED", "store_unavailable")
                and outcome.to_dict().get("blocked_external") is True
                and nothing_applied(world),
            )
            check(
                "controller: this is the Kubernetes serving controller",
                isinstance(w.controller, bs.ByocServingController),
            )

            # the FTF-0805 admission, unchanged, on the pod of a deployment with adapters
            t0805 = pb.t804._load_0805()
            seen: list[tuple[Any, dict]] = []

            def real(target: Any, _kubectl: Any, **kw: Any) -> Any:
                seen.append((target, copy.deepcopy(kw["job_manifest"])))
                return psp.admit_provisioning(target, t0805.FakeCluster(), **kw)

            world = pb.World(factory, admit=real, admission=pb.t804.policy(serving=pb.ALLOWANCE))
            world.ready_on_first_poll()
            outcome = world.start(key="admitted", serving=l2.serving({"tone": tone}))
            check(
                f"admission_unchanged: the REAL admit_provisioning admits the pod of a deployment with adapters ({outcome.status})",
                outcome.status == "STARTED" and len(seen) == 1,
            )
            base_world = pb.World(
                factory, admit=real, admission=pb.t804.policy(serving=pb.ALLOWANCE)
            )
            base_world.ready_on_first_poll()
            base_world.start(key="admitted-base")

            def shape(pod: dict) -> dict:
                spec = copy.deepcopy(pod["spec"])
                for container in spec["containers"]:
                    container.pop("command", None)
                return spec

            check(
                "admission_unchanged: apart from its command (the plan), the pod is identical to the base-only pod",
                len(seen) == 2 and shape(seen[0][1]) == shape(seen[1][1]),
            )
        finally:
            restore()


def main() -> None:
    fx = p4.p1.Fixture()
    try:
        files = l2.t1004.Fixture.adapter_files
        for name, rank in (("tone", 8), ("billing", 16), ("rank32", 32), ("drift", 8), ("late", 8)):
            l2.adapter(fx, f"adapters/p3-{name}", rank)
        fx.write(
            "adapters/p3-rank",
            {**files(8), "adapter_model.safetensors": l2.t1004.lora_weights(16)},
        )
        l2.adapter(
            fx,
            "adapters/p3-template",
            **{"tokenizer_config.json": json.dumps({"chat_template": "{{ other }}"})},
        )
        l2.adapter(fx, "adapters/p3-tokens", **{"added_tokens.json": "{}"})
        l2.adapter(fx, "adapters/p3-ia3", config={"peft_type": "IA3"})
        plan_suite(fx)
        pod_suite(fx)
        controller_suite(fx)
    finally:
        fx.close()
    failures = FAILURES + p4.FAILURES + pb.FAILURES
    if failures:
        print("\n".join(failures))
        print(f"{len(failures)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
