# mypy: disable-error-code="assignment,arg-type,func-returns-value,misc,unused-ignore,name-defined,union-attr"
"""FTF-1004-P2 -- LoRA adapters served by the live serving controller (local NVIDIA provider).

`python -m workers.deploy serving start` -> `ServingController.start` now serves adapters:

  * each requested adapter route name is resolved to an APPROVED adapter model version of the
    same organization and project, by version id only (`adapter_versions` in the serving
    configuration; never a path, never a name alone). Missing, another project's, not validated,
    no active role, not an adapter, unusable artifact: one answer, `adapter_not_approved`,
    before anything is leased, recorded or launched;
  * the adapter's base is the version it was imported against: its recorded weights digest must
    equal the served base's;
  * rank, template and tokenizer facts come from the adapter's and the base's own files under
    their recorded digests (`verify_lora_loading`), re-hashed immediately before launch;
  * each route is compiled to the verified directory of exactly that version;
  * readiness (`LoraEngineProbe`) needs the listing to be exactly base + adapters, each a child
    of the base, and each route's answer to differ from the base's and from every other route's.

The engine here is the stand-in (`tests/tasks/ftf_1003_stand_in_engine.py`): it answers on each
adapter route with a text derived from the bytes of the directory that route was given, so the
routing is proven, not the effect of real LoRA weights (real GPU: owed). The approval reads are
scenario doubles here; the real ones run on PostgreSQL as `sovra_app` in
tests/integration/test_ftf_1004_p2_lora_serving.py.

NOT proven anywhere: that a route's output equals an approved reference output (nothing stores
one; follow-up FTF-1004-F1).

Run: `uv run python3 tests/tasks/test_ftf_1004_p2.py`
"""

# ruff: noqa: E501
from __future__ import annotations

import importlib.util
import json
import sys
import types
import urllib.error
import urllib.request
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


p2 = _load("ftf1003p2_for_1004p2", "tests/tasks/test_ftf_1003_p2.py")
t1004 = _load("ftf1004_for_p2", "tests/tasks/test_ftf_1004.py")

from workers.deploy import serving_store_binding as binding  # noqa: E402
from workers.deploy.adapters.vllm_adapter import lora_loading as ll  # noqa: E402
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402

from app.serving import serving_deployment_store as store  # noqa: E402

CID = "FTF-1004-P2"
FAILURES: list[str] = []
REFUSED = ("REFUSED", "adapter_not_approved")


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        print(f"FAIL [{CID}] {description}", flush=True)
        if mutant_exit.mutant_run():
            mutant_exit.end_mutant_run(f"(stopping: mutant run) [{CID}]")


class Registry:
    """Scenario doubles for the adapter gate's database reads, beside the base version the
    FTF-1003-P2 `Gate` already answers for: several adapter versions, each with its own facts."""

    def __init__(self, fx: Any) -> None:
        self.fx = fx
        self.versions: dict[uuid.UUID, Any] = {}
        self.artifacts: dict[uuid.UUID, Any] = {}
        self.validated: dict[uuid.UUID, bool] = {}
        self.roles: dict[uuid.UUID, frozenset[str]] = {}
        self.usable: dict[uuid.UUID, bool] = {}
        self.license: dict[uuid.UUID, bool] = {}
        self.reads: list[uuid.UUID] = []

    def add(self, uri: str, *, project: uuid.UUID = p2.PROJECT, **over: Any) -> uuid.UUID:
        version = types.SimpleNamespace(
            id=uuid.uuid4(),
            project_id=project,
            import_kind="adapter",
            adapter_only=True,
            trainable_artifact_id=uuid.uuid4(),
            weights_digest=self.fx.digest(uri),
            parent_model_version_id=p2.VERSION,
        )
        for key, value in over.items():
            setattr(version, key, value)
        self.versions[version.id] = version
        self.artifacts[version.id] = types.SimpleNamespace(
            source_type="local_filesystem", source_uri=uri
        )
        return version.id

    def install(self) -> Any:
        names = (
            "get_model_version",
            "is_validated",
            "_active_roles",
            "_artifact_of",
            "_weights_artifact_usable",
            "_license_accepted",
        )
        before = {name: getattr(store, name) for name in names}
        mine = lambda v: getattr(v, "id", None) in self.versions  # noqa: E731

        def get_model_version(session: Any, context: Any, project_id: Any, version_id: Any) -> Any:
            # the gate never looks a version up by a null id (an adapter with no recorded base
            # is refused before its base is read)
            assert isinstance(version_id, uuid.UUID), "a model version is read by a UUID only"
            found = self.versions.get(version_id)
            if found is None:
                return before["get_model_version"](session, context, project_id, version_id)
            self.reads.append(version_id)
            if found.project_id != project_id or context.organization_id != p2.ORG:
                raise store.ModelVersionNotFoundError("x")
            return found

        def artifact_of(session: Any, context: Any, artifact_id: Any) -> Any:
            for version_id, version in self.versions.items():
                if version.trainable_artifact_id == artifact_id:
                    return self.artifacts.get(version_id)
            return before["_artifact_of"](session, context, artifact_id)

        def owner(artifact: Any) -> uuid.UUID | None:
            return next((i for i, a in self.artifacts.items() if a is artifact), None)

        store.get_model_version = get_model_version
        store.is_validated = lambda s, c, v: (
            self.validated.get(v.id, True) if mine(v) else before["is_validated"](s, c, v)
        )
        store._active_roles = lambda s, c, v: (
            self.roles.get(v.id, frozenset({"candidate"}))
            if mine(v)
            else before["_active_roles"](s, c, v)
        )
        store._artifact_of = artifact_of
        store._weights_artifact_usable = lambda v, a: (
            self.usable.get(v.id, True) and owner(a) == v.id
            if mine(v)
            else before["_weights_artifact_usable"](v, a)
        )
        store._license_accepted = lambda a: (
            self.license.get(owner(a), True)  # type: ignore[arg-type]
            if owner(a) is not None
            else before["_license_accepted"](a)
        )

        def restore() -> None:
            for name, value in before.items():
                setattr(store, name, value)

        return restore


class Store(p2.MemoryStore):  # type: ignore[name-defined,misc]
    """The FTF-1003-P2 store port (the real binding over SQLite) plus the adapter gate."""

    def approve_adapter(self, project_id: uuid.UUID, version_id: uuid.UUID) -> Any:
        if "approve_adapter" in self.unreachable:
            raise vc.StoreUnavailable
        with self._lock:
            return self.inner.approve_adapter(project_id, version_id)


def serving(versions: dict[str, Any], **over: Any) -> dict[str, object]:
    document: dict[str, object] = {
        **p2.SERVING,
        "adapters": list(versions),
        "max_lora_rank": 16,
        "adapter_versions": {name: str(value) for name, value in versions.items()},
    }
    document.update(over)
    return document


def adapter(fx: Any, uri: str, rank: int = 8, **files: Any) -> None:
    extra = {k: v for k, v in files.items() if k != "config"}
    fx.write(uri, {**t1004.Fixture.adapter_files(rank, **files.get("config", {})), **extra})


def call(port: int, path: str, key: str | None, body: dict | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={
            **({"Authorization": f"Bearer {key}"} if key else {}),
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as answer:
            return answer.status, json.loads(answer.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


def chat(port: int, route: str) -> tuple[int, str | None]:
    status, answer = call(
        port,
        "/v1/chat/completions",
        "sk-test-key",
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


def bounded(case: Any, key: str, document: dict[str, object], timeout: float = 40.0) -> Any:
    """`start` for an outcome that must come back by itself; one that keeps serving is stopped
    and reported HUNG."""
    import threading

    thread = threading.Thread(
        target=lambda: setattr(case, "result", case.start(key, document)), daemon=True
    )
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        case.controller.request_stop()
        thread.join(30)
        return vc.ServingOutcome("HUNG", "start_did_not_return")
    return case.result


def nothing_started(case: Any) -> bool:
    return case.events == [] and not any(case.run_dir.iterdir()) and case.leases.calls == []


def happy(fx: Any, gate: Any, factory: Any, registry: Registry) -> None:
    tone, billing = registry.add("adapters/p2-tone"), registry.add("adapters/p2-billing")
    case = p2.Case(fx, gate, factory)
    document = serving({"tone": tone, "billing": billing})
    thread = __import__("threading").Thread(
        target=lambda: setattr(case, "result", case.start("lora-prod", document)), daemon=True
    )
    thread.start()
    check("happy: ready with two adapters", case.wait_event("ready"))
    first = case.events[0]["deployment"] if case.events else {}
    deployment_id = str(first.get("id"))
    seen = case.record(deployment_id)
    argv = list(seen.get("argv", []))
    modules = (
        argv[argv.index("--lora-modules") + 1 : argv.index("--lora-modules") + 3]
        if "--lora-modules" in argv
        else []
    )
    check(
        f"happy: each route is compiled to the verified directory of exactly its version ({modules})",
        modules
        == [
            f"tone={fx.root / 'adapters/p2-tone'}",
            f"billing={fx.root / 'adapters/p2-billing'}",
        ],
    )
    check(
        "happy: the version ids never reach the engine (argv or environment)",
        not any(str(tone) in str(v) or "adapter_versions" in str(v) for v in argv)
        and not any(str(tone) in str(v) for v in seen.get("env", {}).values()),
    )
    compiled = case.validated[0] if case.validated else None
    check(
        "happy: the recorded configuration digest covers each adapter's digest",
        compiled is not None
        and dict(compiled.adapter_digests)
        == {
            "tone": fx.digest("adapters/p2-tone"),
            "billing": fx.digest("adapters/p2-billing"),
        }
        and first.get("serving_config_sha256") == compiled.serving_config_sha256,
    )
    status, listing = call(case.port, "/v1/models", "sk-test-key")
    listed = {m["id"]: m.get("parent") for m in (listing or {}).get("data", [])}
    check(
        f"happy: the serving address lists the base and both adapters under it ({listed})",
        status == 200
        and listed
        == {
            "support-agent-v7": None,
            "tone": "support-agent-v7",
            "billing": "support-agent-v7",
        },
    )
    answers = {route: chat(case.port, route) for route in ("support-agent-v7", "tone", "billing")}
    check(
        f"happy: each route answers as its own files, all different ({answers})",
        all(status == 200 for status, _ in answers.values())
        and len({text for _, text in answers.values()}) == 3
        and answers["support-agent-v7"][1] == "ok",
    )
    check(
        "happy: a route that was not declared does not exist",
        chat(case.port, "ghost")[0] != 200,
    )
    check(
        "happy: the record is ready",
        case.store.get(p2.PROJECT, uuid.UUID(deployment_id)).state == "ready",
    )
    case.controller.request_stop()
    thread.join(30)
    result = case.result
    check(
        f"happy: stop -> TERMINATED ({getattr(result, 'status', None)})",
        not thread.is_alive() and getattr(result, "status", None) == "TERMINATED",
    )
    check(
        "happy: both versions were read through the gate, by id",
        {tone, billing} <= set(registry.reads),
    )

    # the configuration digest follows the adapter set and the adapter files
    one = p2.Case(fx, gate, factory)
    outcome = one.controller._compile(
        one.store.approve(p2.PROJECT, p2.VERSION),
        "k",
        serving({"tone": tone}),
        {"tone": one.store.approve_adapter(p2.PROJECT, tone)},
    )
    check(
        "the configuration digest differs when the adapter set differs",
        compiled is not None
        and not isinstance(outcome, vc.ServingOutcome)
        and outcome.serving_config_sha256 != compiled.serving_config_sha256,
    )


def refusals(fx: Any, gate: Any, factory: Any, registry: Registry) -> None:
    good = registry.add("adapters/p2-tone")

    def refused(label: str, document: dict[str, object], expected: tuple[str, str]) -> None:
        case = p2.Case(fx, gate, factory)
        result = bounded(case, "refuse", document)
        check(
            f"{label}: {expected} (got {result.status} {result.code})",
            (result.status, result.code) == expected,
        )
        check(
            f"{label}: nothing leased, recorded or launched, nothing validated",
            nothing_started(case) and case.validated == [],
        )

    refused("an unknown version id", serving({"tone": uuid.uuid4()}), REFUSED)
    refused(
        "another project's adapter",
        serving({"tone": registry.add("adapters/p2-tone", project=p2.PROJECT2)}),
        REFUSED,
    )
    for label, over in (
        ("a full-weight version given as an adapter", {"import_kind": "full_weight"}),
        ("a version that is not adapter-only", {"adapter_only": False}),
        ("an adapter with no artifact", {"trainable_artifact_id": None}),
        ("an adapter with no recorded base", {"parent_model_version_id": None}),
        ("an adapter whose base cannot be read", {"parent_model_version_id": uuid.uuid4()}),
        ("an adapter kind in another letter case", {"import_kind": "Adapter"}),
    ):
        refused(label, serving({"tone": registry.add("adapters/p2-tone", **over)}), REFUSED)
    for label, facts in (
        ("an adapter that is not validated", "validated"),
        ("an adapter whose artifact is not usable", "usable"),
        ("an adapter whose license is not accepted", "license"),
    ):
        version = registry.add("adapters/p2-tone")
        getattr(registry, facts)[version] = False
        refused(label, serving({"tone": version}), REFUSED)
    version = registry.add("adapters/p2-tone")
    registry.roles[version] = frozenset()
    refused(
        "an adapter with no active role (never assigned, or revoked)",
        serving({"tone": version}),
        REFUSED,
    )
    version = registry.add("adapters/p2-tone")
    registry.artifacts[version].source_type = "s3"
    refused("an adapter that is not on an approved local path", serving({"tone": version}), REFUSED)
    version = registry.add("adapters/p2-tone")
    del registry.artifacts[version]
    refused("an adapter whose artifact row is gone", serving({"tone": version}), REFUSED)

    # the request shape: every route names its version, by a canonical id, and nothing else
    for label, document in (
        ("a route with no version", serving({"tone": good}, adapter_versions={})),
        (
            "a version for a route that is not requested",
            serving({"tone": good}, adapter_versions={"tone": str(good), "other": str(good)}),
        ),
        ("no version mapping at all", {**serving({"tone": good}), "adapter_versions": None}),
        ("a version id that is not a UUID", serving({"tone": "not-a-uuid"})),
        ("a version id in another spelling", serving({"tone": str(good).upper()})),
        ("a version id that is not text", serving({"tone": good}, adapter_versions={"tone": 7})),
        ("a path where the version id belongs", serving({"tone": "/etc/passwd"})),
        ("adapters that are not a list", serving({"tone": good}, adapters="tone")),
        ("a route named twice", serving({"tone": good}, adapters=["tone", "tone"])),
        (
            "more routes than the bound",
            serving({f"a{i}": good for i in range(9)}),
        ),
    ):
        refused(label, document, REFUSED)
    refused(
        "versions named with no adapters requested",
        {**p2.SERVING, "adapter_versions": {"tone": str(good)}},
        REFUSED,
    )

    # the base: the version the adapter was imported against must be the served base (digest)
    other_base = registry.add("adapters/p2-tone")
    saved = gate.version.weights_digest

    def with_other_parent() -> None:
        case = p2.Case(fx, gate, factory)  # sets gate.version.weights_digest to the real one
        real = store.get_model_version

        def parent_differs(session: Any, context: Any, project_id: Any, version_id: Any) -> Any:
            found = real(session, context, project_id, version_id)
            if version_id == p2.VERSION and getattr(parent_differs, "asked_as_parent", False):
                return types.SimpleNamespace(
                    **{**vars(found), "weights_digest": "sha256:" + "b" * 64}
                )
            return found

        # the base is read first (approve); afterwards every read of it is as an adapter's parent
        original_approve = case.store.approve

        def approve(project_id: Any, version_id: Any) -> Any:
            answer = original_approve(project_id, version_id)
            parent_differs.asked_as_parent = True  # type: ignore[attr-defined]
            return answer

        case.store.approve = approve
        store.get_model_version = parent_differs
        try:
            result = bounded(case, "other-base", serving({"tone": other_base}))
        finally:
            store.get_model_version = real
        check(
            f"an adapter imported against another base than the one served: {REFUSED} ({result.status} {result.code})",
            (result.status, result.code) == REFUSED and nothing_started(case),
        )

    with_other_parent()
    gate.version.weights_digest = saved

    # the adapter's own files decide rank, template and tokenizer facts
    def files_refused(label: str, uri: str, code: str, **over: Any) -> None:
        version = registry.add(uri)
        case = p2.Case(fx, gate, factory)
        result = bounded(case, "files", serving({"tone": version}, **over))
        check(
            f"{label}: REFUSED {code} (got {result.status} {result.code})",
            (result.status, result.code) == ("REFUSED", code) and nothing_started(case),
        )

    fx.write(
        "adapters/p2-rank",
        {
            **t1004.Fixture.adapter_files(8),
            "adapter_model.safetensors": t1004.lora_weights(16),
        },
    )
    files_refused(
        "wrong rank: the config says 8, the tensors are rank 16",
        "adapters/p2-rank",
        "adapter_rank_mismatch",
    )
    adapter(fx, "adapters/p2-rank32", 32)
    files_refused(
        "wrong rank: above the declared ceiling",
        "adapters/p2-rank32",
        "adapter_rank_mismatch",
    )
    adapter(
        fx,
        "adapters/p2-template",
        **{"tokenizer_config.json": json.dumps({"chat_template": "{{ other }}"})},
    )
    files_refused(
        "wrong template: the adapter carries another chat template than the base",
        "adapters/p2-template",
        "adapter_template_mismatch",
    )
    adapter(fx, "adapters/p2-tokens", **{"added_tokens.json": "{}"})
    files_refused(
        "tokenizer additions ride along",
        "adapters/p2-tokens",
        "adapter_tokenizer_additions_refused",
    )
    adapter(fx, "adapters/p2-ia3", config={"peft_type": "IA3"})
    files_refused("not a LoRA adapter", "adapters/p2-ia3", "adapter_config_invalid")
    adapter(fx, "adapters/p2-drift")
    drifted = registry.add("adapters/p2-drift")
    (fx.root / "adapters/p2-drift/adapter_model.safetensors").write_bytes(
        t1004.lora_weights(8) + b"x"
    )
    case = p2.Case(fx, gate, factory)
    result = bounded(case, "drift", serving({"tone": drifted}))
    check(
        f"adapter files that no longer hash to the recorded digest: REFUSED artifact_digest_mismatch ({result.status} {result.code})",
        (result.status, result.code) == ("REFUSED", "artifact_digest_mismatch")
        and nothing_started(case),
    )
    # one set of weights under two route names
    case = p2.Case(fx, gate, factory)
    result = bounded(case, "alias", serving({"tone": good, "tone2": good}))
    check(
        f"one adapter version under two route names: {REFUSED} ({result.status} {result.code})",
        (result.status, result.code) == REFUSED and nothing_started(case),
    )
    twin = registry.add("adapters/p2-tone")
    case = p2.Case(fx, gate, factory)
    result = bounded(case, "alias-dir", serving({"tone": good, "tone2": twin}))
    check(
        f"two versions that are one directory, under two route names: {REFUSED} ({result.status} {result.code})",
        (result.status, result.code) == REFUSED and nothing_started(case),
    )
    # a route cannot be pointed at a path by the request
    for label, document in (
        ("a route name carrying a path", serving({"tone=/etc": good})),
        (
            "an engine adapter flag in the request",
            serving({"tone": good}, lora_modules=["tone=/x"]),
        ),
    ):
        case = p2.Case(fx, gate, factory)
        result = bounded(case, "inject", document)
        check(
            f"{label}: refused, nothing started ({result.status} {result.code})",
            result.status == "REFUSED" and nothing_started(case),
        )
    # the store being unreachable while an adapter is resolved is a block, never a refusal
    case = p2.Case(fx, gate, factory)
    case.store.unreachable.add("approve_adapter")
    result = bounded(case, "store", serving({"tone": good}))
    check(
        f"store unreachable while resolving an adapter: BLOCKED store_unavailable ({result.status} {result.code})",
        (result.status, result.code) == ("BLOCKED", "store_unavailable")
        and result.to_dict().get("blocked_external") is True
        and nothing_started(case),
    )


def before_launch(fx: Any, gate: Any, factory: Any, registry: Registry) -> None:
    """The adapter is re-hashed immediately before launch: files changed after the compile (here:
    while the pinned validation runs) end the deployment with nothing launched."""
    adapter(fx, "adapters/p2-late")
    version = registry.add("adapters/p2-late")
    target = fx.root / "adapters/p2-late/adapter_model.safetensors"

    def swap(compiled: Any) -> None:
        target.write_bytes(t1004.lora_weights(8) + b"changed after the compile")

    case = p2.Case(fx, gate, factory, validate=swap)
    result = bounded(case, "late", serving({"tone": version}))
    row = result.deployment
    check(
        f"adapter changed between compile and launch: FAILED artifact_digest_mismatch ({result.status} {result.code})",
        (result.status, result.code) == ("FAILED", "artifact_digest_mismatch"),
    )
    check(
        "...the engine was never launched, the lease released, the record closed with the code",
        row is not None
        and (row.state, row.failure_code) == ("terminated", "artifact_digest_mismatch")
        and not (case.run_dir / row.id / "stand-in-record.json").exists()
        and [c[0] for c in case.leases.calls][-1:] == ["release"]
        and not any(e.get("event") == "starting" for e in case.events),
    )
    adapter(fx, "adapters/p2-late")


def readiness(fx: Any, gate: Any, factory: Any, registry: Registry) -> None:
    tone, billing = registry.add("adapters/p2-tone"), registry.add("adapters/p2-billing")
    for mode, why in (
        ("lora_ignored", "adapter routes answer as the base (not applied)"),
        ("lora_extra", "the engine lists an adapter that was not declared"),
        ("lora_orphan", "the adapters are not children of the base"),
    ):
        case = p2.Case(fx, gate, factory, mode=mode, startup=1.0)
        document = serving({"tone": tone, "billing": billing})
        result = bounded(case, f"r-{mode.replace('_', '-')}", document)
        check(
            f"{mode} ({why}): never ready, FAILED startup_timeout ({getattr(result, 'status', None)} {getattr(result, 'code', None)})",
            getattr(result, "status", None) == "FAILED"
            and getattr(result, "code", None) == "startup_timeout"
            and not any(e.get("event") == "ready" for e in case.events),
        )
    # the controller's default probe for adapters is the adapter probe; a base-only deployment
    # keeps the base probe
    case = p2.Case(fx, gate, factory)
    compiled = case.controller._compile(
        case.store.approve(p2.PROJECT, p2.VERSION),
        "k",
        serving({"tone": tone}),
        {"tone": case.store.approve_adapter(p2.PROJECT, tone)},
    )
    plain = case.controller._compile(
        case.store.approve(p2.PROJECT, p2.VERSION), "k", dict(p2.SERVING), {}
    )
    check(
        "the adapter probe is used exactly when adapters are served",
        isinstance(case.controller._probe_for("support-agent-v7", compiled), ll.LoraEngineProbe)
        and case.controller._probe_for("support-agent-v7", plain) is case.controller._probe,
    )
    chosen: list[tuple[str, tuple[str, ...]]] = []
    injected = vc.ServingController(
        organization_id=p2.ORG,
        settings=case.settings,
        store=case.store,
        secrets_source=case.secret,
        provider=case.provider,
        adapter_probe=lambda served, names: (
            chosen.append((served, tuple(names))) or case.controller._probe
        ),
    )
    injected._probe_for("support-agent-v7", compiled)
    check(
        f"an injected adapter probe is given the base and the adapter route names ({chosen})",
        chosen == [("support-agent-v7", ("tone",))],
    )


def roots_and_reuse(fx: Any, gate: Any, factory: Any, registry: Registry) -> None:
    """An adapter found under more than one approved root is refused; a base-only start after an
    adapter start on the same controller does no adapter re-check."""
    import shutil
    import tempfile

    tone = registry.add("adapters/p2-tone")
    second = Path(tempfile.mkdtemp(dir=fx.base)) / "approved2"
    shutil.copytree(fx.root / "adapters/p2-tone", second / "adapters/p2-tone")
    case = p2.Case(fx, gate, factory)
    twice = vc.ServingController(
        organization_id=p2.ORG,
        settings=__import__("dataclasses").replace(case.settings, approved_roots=(fx.root, second)),
        store=case.store,
        secrets_source=case.secret,
        provider=case.provider,
        validate=lambda compiled: None,
    )
    result = twice._compile(
        case.store.approve(p2.PROJECT, p2.VERSION),
        "k",
        serving({"tone": tone}),
        {"tone": case.store.approve_adapter(p2.PROJECT, tone)},
    )
    check(
        f"an adapter present under two approved roots: REFUSED path_not_approved ({result})",
        isinstance(result, vc.ServingOutcome)
        and (result.status, result.code) == ("REFUSED", "path_not_approved"),
    )
    base, adapters = (
        case.store.approve(p2.PROJECT, p2.VERSION),
        {"tone": case.store.approve_adapter(p2.PROJECT, tone)},
    )
    case.controller._compile(base, "k", serving({"tone": tone}), adapters)
    target = fx.root / "adapters/p2-tone/adapter_model.safetensors"
    original = target.read_bytes()
    target.write_bytes(original + b"changed")
    try:
        armed = case.controller._before_launch()
        case.controller._compile(base, "k", dict(p2.SERVING), {})
        disarmed = case.controller._before_launch()
    finally:
        target.write_bytes(original)
    check(
        f"the re-check belongs to the start that compiled adapters; a base-only start has none ({armed} {disarmed})",
        armed == "artifact_digest_mismatch" and disarmed is None,
    )
    # the port answers with exactly the version's own facts
    answer = case.store.approve_adapter(p2.PROJECT, tone)
    check(
        f"the store port returns the adapter's own facts and its base's digest ({answer})",
        isinstance(case.store.inner, binding.SqlServingStore)
        and answer
        == vc.ApprovedAdapter(
            organization_id=str(p2.ORG),
            project_id=str(p2.PROJECT),
            model_version_id=str(tone),
            weights_digest=fx.digest("adapters/p2-tone"),
            source_uri="adapters/p2-tone",
            base_weights_digest=fx.artifact.registry_weights_digest,
        ),
    )
    # the bound on adapters is eight: eight resolve, nine are refused (in `refusals`)
    eight = {f"a{i}": registry.add("adapters/p2-tone") for i in range(8)}
    resolved = case.controller._approve_adapters(p2.PROJECT, serving(eight))
    check(
        "eight adapters are within the bound",
        isinstance(resolved, dict) and list(resolved) == list(eight),
    )
    # an adapter whose recorded location exists under no approved root
    gone = registry.add("adapters/p2-tone")
    registry.artifacts[gone].source_uri = "adapters/not-there"
    result = bounded(p2.Case(fx, gate, factory), "gone", serving({"tone": gone}))
    check(
        f"an adapter whose recorded location is under no approved root: REFUSED path_not_approved ({result.status} {result.code})",
        (result.status, result.code) == ("REFUSED", "path_not_approved"),
    )
    # only the exact key is the controller's; a look-alike reaches the compiler and is refused
    case = p2.Case(fx, gate, factory)
    result = bounded(case, "lookalike", {**serving({"tone": tone}), "Adapter_Versions ": {}})
    check(
        f"a look-alike of the version key is an unknown serving key: REFUSED, nothing started ({result.status} {result.code})",
        result.status == "REFUSED" and nothing_started(case),
    )
    # the gate reads kinds and the base's digest exactly
    odd = registry.add("adapters/p2-tone")
    registry.artifacts[odd].source_type = "Local_Filesystem "
    no_digest_base = uuid.uuid4()
    registry.versions[no_digest_base] = types.SimpleNamespace(
        id=no_digest_base,
        project_id=p2.PROJECT,
        weights_digest=None,
        trainable_artifact_id=uuid.uuid4(),
    )
    orphan = registry.add("adapters/p2-tone", parent_model_version_id=no_digest_base)
    check(
        "the gate itself refuses an adapter whose base has no recorded digest (not the compile later)",
        p2.code_of(lambda: case.store.approve_adapter(p2.PROJECT, orphan))
        == "adapter_not_approved",
    )
    for label, version in (
        ("an artifact source type in another spelling", odd),
        ("an adapter whose base has no recorded digest", orphan),
    ):
        case = p2.Case(fx, gate, factory)
        result = bounded(case, "exact", serving({"tone": version}))
        check(
            f"{label}: {REFUSED} ({result.status} {result.code})",
            (result.status, result.code) == REFUSED and nothing_started(case),
        )


def gate_unit(gate: Any) -> None:
    """The base gate's judgement of an adapter version, and the adapter gate's argument check."""
    code = p2.code_of
    session, context = object(), types.SimpleNamespace(organization_id=p2.ORG)
    for attr, value in (("import_kind", "adapter"), ("adapter_only", True)):
        saved = getattr(gate.version, attr)
        setattr(gate.version, attr, value)
        check(
            f"an adapter version ({attr}={value!r}) is never the served base: not_weight_backed",
            code(lambda: store.approve_for_serving(session, context, p2.PROJECT, p2.VERSION))
            == "not_weight_backed",
        )
        setattr(gate.version, attr, saved)
    for label, args in (
        ("a project id that is not a UUID", ("p", uuid.uuid4())),
        ("a version id that is not a UUID", (p2.PROJECT, "v")),
    ):
        check(
            f"the adapter gate with {label}: invalid_request",
            code(lambda args=args: store.approve_adapter_for_serving(session, context, *args))
            == "invalid_request",
        )
    check(
        "the retired code is gone and the adapter refusal is declared",
        "adapter_serving_not_in_this_slice" not in store.ERROR_CODES
        and "adapter_not_approved" in store.ERROR_CODES,
    )


def main() -> None:
    fx = p2.p1.Fixture()
    p2.MemoryStore = Store
    try:
        for name, rank in (("p2-tone", 8), ("p2-billing", 16)):
            adapter(fx, f"adapters/{name}", rank)
        with p2.sqlite_world() as (factory, _audit, gate):
            registry = Registry(fx)
            restore = registry.install()
            try:
                happy(fx, gate, factory, registry)
                refusals(fx, gate, factory, registry)
                before_launch(fx, gate, factory, registry)
                readiness(fx, gate, factory, registry)
                roots_and_reuse(fx, gate, factory, registry)
                gate_unit(gate)
            finally:
                restore()
    finally:
        fx.close()
    failures = FAILURES + p2.FAILURES
    if failures:
        print("\n".join(failures))
        print(f"{len(failures)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
