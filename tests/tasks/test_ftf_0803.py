#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index"
"""FTF-0803-P1 negative-test proof: the local_nvidia ComputeProvider, its phase-08 contract and the
isolation of GPU control from the web/API (no GPU, database or network required).

A  `ApprovedLocalPaths` on the REAL filesystem: an approved directory resolves; a path outside
   every root, a sibling-prefix path, a symlink or `..` escape, a relative / NUL / empty /
   over-long / non-string path, a missing directory or a file, and any path at all with no
   approved root fail closed with their stable code. The filesystem root can never be approved.
B  `LocalNvidiaProvider.validate()` over FTF-0705's recorded test host (the same double FTF-0705
   uses; the product path always probes the real machine): the all-good machine gives a
   `ComputeInventory` built only from the probes; every no-GPU code is BLOCKED with
   `blocked_external`; a GPU machine failing a probe is BLOCKED without it; an unapproved path
   is BLOCKED before the machine is touched at all.
C  Contract parity: 08-domain.schema.json enums equal the module constants, every real result
   validates against its shape (and tampered ones do not), `to_dict` keys equal the schema
   properties, 08-interface.yaml has zero HTTP paths and lists exactly the Section 18 operations
   the class implements.
D  Isolation (Section 70.2, negative acceptance "Web/API has no Docker socket/root"): the compose
   API service runs as a non-root user with no Docker socket, device, capability, privileged
   flag or host namespace; no deployment file mounts the Docker socket; apps/api and apps/web
   never import the provider or the NVIDIA probes. The checker itself goes RED on each injected
   compose fault.
E  REAL machine: the provider and the worker entry (`python -m workers.training
   compute-inventory`) on this machine. With no NVIDIA GPU (CI, this container) the result is
   BLOCKED with `blocked_external` -- never AVAILABLE -- and the real-GPU qualification script
   reports BLOCKED_EXTERNAL with exit 2, never a pass.

Run: `uv run python3 tests/tasks/test_ftf_0803.py`
"""

# ruff: noqa: E501
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_0705 as t5  # noqa: E402  (FTF-0705's recorded host double)
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import nvidia_environment_validation as nv  # noqa: E402

CID = "FTF-0803"
FAILURES: list[str] = []
CHECKS = [0]
GIB = 1024**3
SCHEMA_PATH = ROOT / "packages" / "contracts" / "jsonschema" / "08-domain.schema.json"
OPENAPI_PATH = ROOT / "packages" / "contracts" / "openapi" / "08-interface.yaml"
COMPOSE_PATH = ROOT / "infra" / "docker" / "docker-compose.yml"
SECTION_18_OPERATIONS = ("validate", "estimate", "provision", "get_status", "terminate", "get_cost")


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def expect_refused(tag: str, policy: lp.ApprovedLocalPaths, path: object, code: str) -> None:
    try:
        got = policy.resolve(path)
    except lp.LocalPathRefused as refused:
        check(tag, f"code {code} (got {refused.code})", refused.code == code)
        check(tag, "detail is stated", bool(refused.detail))
        return
    check(tag, f"{path!r} refused with {code} (resolved to {got!r})", False)


# --------------------------------------------------------------------------------------------
# A: approved local paths (real filesystem)
# --------------------------------------------------------------------------------------------


def part_a_paths(tmp: Path) -> None:
    root = tmp / "Approved Root"
    inner = root / "jobs" / "j1"
    inner.mkdir(parents=True)
    outside = tmp / "outside"
    outside.mkdir()
    sibling = tmp / "Approved Root-sibling"
    sibling.mkdir()
    (root / "a-file").write_text("x")
    (root / "escape").symlink_to(outside, target_is_directory=True)
    (root / "inner-link").symlink_to(inner, target_is_directory=True)
    policy = lp.ApprovedLocalPaths((str(root),))

    check(
        "A1",
        "the approved root itself resolves",
        policy.resolve(str(root)) == os.path.realpath(root),
    )
    check(
        "A2",
        "a directory inside the root resolves",
        policy.resolve(str(inner)) == os.path.realpath(inner),
    )
    check(
        "A3",
        "a symlink that stays inside resolves to its real target",
        policy.resolve(str(root / "inner-link")) == os.path.realpath(inner),
    )
    expect_refused("A4", policy, str(outside), "local_path_not_approved")
    expect_refused("A5", policy, str(sibling), "local_path_not_approved")
    expect_refused("A6", policy, str(root / "escape"), "local_path_not_approved")
    expect_refused("A7", policy, str(root / ".." / "outside"), "local_path_not_approved")
    expect_refused("A8", policy, "/", "local_path_not_approved")
    expect_refused("A9", policy, "relative/path", "local_path_invalid")
    expect_refused("A10", policy, str(inner) + "\x00x", "local_path_invalid")
    expect_refused("A11", policy, "", "local_path_invalid")
    expect_refused("A12", policy, None, "local_path_invalid")
    expect_refused("A13", policy, b"/tmp", "local_path_invalid")
    expect_refused("A14", policy, "/" + "a" * lp.MAX_PATH_CHARS, "local_path_invalid")
    expect_refused("A15", policy, str(root / "missing"), "local_path_invalid")
    expect_refused("A16", policy, str(root / "a-file"), "local_path_invalid")
    check(
        "A17",
        "a path of exactly the maximum length is not refused as too long",
        lp._plain_absolute("/" + "a" * (lp.MAX_PATH_CHARS - 1)),
    )

    empty = lp.ApprovedLocalPaths(())
    expect_refused("A18", empty, str(inner), "no_approved_local_roots")
    expect_refused(
        "A19", lp.ApprovedLocalPaths.from_environment({}), str(inner), "no_approved_local_roots"
    )
    expect_refused(
        "A20",
        lp.ApprovedLocalPaths.from_environment({lp.APPROVED_ROOTS_ENV: os.pathsep}),
        str(inner),
        "no_approved_local_roots",
    )
    two = lp.ApprovedLocalPaths.from_environment(
        {lp.APPROVED_ROOTS_ENV: f"{outside}{os.pathsep}{root}"}
    )
    check(
        "A21",
        "from_environment splits on the path separator",
        two.roots == (str(outside), str(root)),
    )
    check(
        "A22",
        "a second approved root approves its own paths",
        two.resolve(str(inner)) == os.path.realpath(inner),
    )
    expect_refused("A23", two, str(sibling), "local_path_not_approved")

    for tag, roots in (
        ("A24", ("/",)),
        ("A25", ("relative",)),
        ("A26", (str(root) + "\x00",)),
        ("A27", tuple(f"/r{i}" for i in range(lp.MAX_APPROVED_ROOTS + 1))),
        ("A28", [str(root)]),
        ("A29", ("/tmp/../",)),
    ):
        try:
            lp.ApprovedLocalPaths(roots)  # type: ignore[arg-type]
        except ValueError:
            check(tag, "invalid approved roots refused", True)
        else:
            check(tag, f"invalid approved roots {roots!r} refused", False)
    check(
        "A30",
        "exactly the maximum number of roots is accepted",
        len(lp.ApprovedLocalPaths(tuple(f"/r{i}" for i in range(lp.MAX_APPROVED_ROOTS))).roots)
        == lp.MAX_APPROVED_ROOTS,
    )
    try:
        lp.LocalPathRefused(" LOCAL_PATH_INVALID ", "x")
    except ValueError:
        check("A32", "a refusal code is matched exactly", True)
    else:
        check("A32", "a refusal code is matched exactly", False)
    try:
        lp.ApprovedLocalPaths.from_environment({lp.APPROVED_ROOTS_ENV: f"{root}{os.pathsep} "})
    except ValueError:
        check("A33", "a blank-but-not-empty root entry is refused, not ignored", True)
    else:
        check("A33", "a blank-but-not-empty root entry is refused, not ignored", False)
    try:
        lp.LocalPathRefused("made_up", "x")
    except ValueError:
        check("A31", "an unknown refusal code cannot be raised", True)
    else:
        check("A31", "an unknown refusal code cannot be raised", False)


# --------------------------------------------------------------------------------------------
# B: provider over FTF-0705's recorded host
# --------------------------------------------------------------------------------------------

SMI_TWO = (
    "0, NVIDIA A100-SXM4-80GB, GPU-5f1c2d3e-aaaa-bbbb-cccc-0123456789ab, 535.104.05, 81920, 81000, 8.0\n"
    "1, NVIDIA T400, GPU-6a2b3c4d-dddd-eeee-ffff-0123456789ab, 535.104.05, 512, 500, 7.5\n"
)


def host_for(work_dir: str) -> t5.Host:
    host = t5.Host()
    host.work_dirs = {work_dir}
    return host


def provider(
    work_dir: str, roots: tuple[str, ...], host: Any, store: Any = None, **kw: Any
) -> lp.LocalNvidiaProvider:
    return lp.LocalNvidiaProvider(
        approved_paths=lp.ApprovedLocalPaths(roots),
        work_dir=work_dir,
        min_free_storage_bytes=kw.pop("min_free", 10 * GIB),
        object_store=store if store is not None else t5.Store(),
        host=host,
        **kw,
    )


def expect_blocked(tag: str, result: Any, failed_probe: str, code: str, external: bool) -> None:
    check(tag, f"BLOCKED (got {type(result).__name__})", isinstance(result, lp.ProviderBlocked))
    if not isinstance(result, lp.ProviderBlocked):
        return
    check(
        tag,
        f"failed_probe {failed_probe} (got {result.failed_probe})",
        result.failed_probe == failed_probe,
    )
    check(tag, f"code {code} (got {result.code})", result.code == code)
    check(tag, f"blocked_external {external}", result.blocked_external is external)
    check(tag, "status/provider", result.status == "BLOCKED" and result.provider == "local_nvidia")
    check(tag, "failed_probes lists it", failed_probe in result.failed_probes)
    check(tag, "no device or inventory field leaks into BLOCKED", "devices" not in result.to_dict())


def part_b_provider(tmp: Path) -> None:
    root = tmp / "approved-b"
    work = root / "work"
    work.mkdir(parents=True)
    real_work = os.path.realpath(work)
    store = t5.Store()
    host = host_for(real_work)
    result = asyncio.run(provider(str(work), (str(root),), host, store).validate())
    check(
        "B1",
        f"all-good machine -> AVAILABLE (got {getattr(result, 'code', result)!r})",
        isinstance(result, lp.ComputeInventory),
    )
    if isinstance(result, lp.ComputeInventory):
        d = result.to_dict()
        check(
            "B2", "provider/status", d["provider"] == "local_nvidia" and d["status"] == "AVAILABLE"
        )
        check(
            "B3",
            "one device, from the nvidia-smi row",
            [x["uuid"] for x in d["devices"]] == ["GPU-5f1c2d3e-aaaa-bbbb-cccc-0123456789ab"],
        )
        dev = d["devices"][0]
        check(
            "B4",
            "VRAM from the probe",
            dev["memory_total_bytes"] == 81920 * 1024 * 1024
            and dev["memory_free_bytes"] == 81000 * 1024 * 1024,
        )
        check(
            "B5",
            "driver and capability from the probe",
            dev["driver_version"] == "535.104.05" and dev["compute_capability"] == [8, 0],
        )
        check("B6", "the device is qualified", dev["qualified"] is True)
        check(
            "B7",
            "CUDA/torch versions from the PyTorch probe",
            d["cuda_version"] == "12.4" and d["torch_version"] == "2.5.1+cu124",
        )
        check("B8", "work_dir is the resolved approved path", d["work_dir"] == real_work)
        check("B9", "free bytes from the host", d["work_dir_free_bytes"] == host.free)
        check("B10", "bucket from the object store", d["object_store_bucket"] == store.bucket)
        check("B11", "bf16 from per-device proof", d["bf16_supported"] is True)
        check("B12", "in container from the host", d["in_container"] is True)
        check("B13", "the object store was really round-tripped", len(store.calls) == 1)
        check("B14", "nvidia-smi really ran", any(c[0][0] == "nvidia-smi" for c in host.calls))
    sync = provider(str(work), (str(root),), host_for(real_work)).validate_now()
    check("B15", "validate() and validate_now() agree", sync.to_dict() == result.to_dict())

    # a second, too-small device is listed but not qualified
    host2 = host_for(real_work)
    host2.commands["nvidia-smi"] = nv.CommandResult(0, SMI_TWO, "")
    host2.commands[sys.executable] = nv.CommandResult(
        0,
        t5.torch_report(
            devices=[
                {
                    "index": 0,
                    "name": "NVIDIA A100-SXM4-80GB",
                    "capability": [8, 0],
                    "total_bytes": 80 * GIB,
                    "free_bytes": 79 * GIB,
                },
                {
                    "index": 1,
                    "name": "NVIDIA T400",
                    "capability": [7, 5],
                    "total_bytes": 512 * 1024 * 1024,
                    "free_bytes": 500 * 1024 * 1024,
                },
            ]
        ),
        "",
    )
    two = provider(str(work), (str(root),), host2).validate_now()
    check("B16", "two-device machine AVAILABLE", isinstance(two, lp.ComputeInventory))
    if isinstance(two, lp.ComputeInventory):
        check("B17", "both devices listed", [x.index for x in two.devices] == [0, 1])
        check(
            "B18",
            "only the device meeting the minimum is qualified",
            [x.qualified for x in two.devices] == [True, False],
        )
        check("B19", "bf16 judged on qualified devices only", two.bf16_supported is True)

    # every no-GPU code is BLOCKED_EXTERNAL
    h = host_for(real_work)
    del h.commands["nvidia-smi"]
    expect_blocked(
        "B20",
        provider(str(work), (str(root),), h).validate_now(),
        "nvidia_smi",
        "nvidia_smi_not_found",
        True,
    )
    h = host_for(real_work)
    h.commands["nvidia-smi"] = nv.CommandResult(0, "", "")
    expect_blocked(
        "B21", provider(str(work), (str(root),), h).validate_now(), "nvidia_smi", "gpu_absent", True
    )
    h = host_for(real_work)
    h.commands["nvidia-smi"] = nv.CommandResult(
        9, "", "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver"
    )
    expect_blocked(
        "B22",
        provider(str(work), (str(root),), h).validate_now(),
        "nvidia_smi",
        "driver_not_loaded",
        True,
    )
    # a GPU machine that fails a probe is a real failure, not external
    h = host_for(real_work)
    h.commands[sys.executable] = nv.CommandResult(0, t5.torch_report(cuda_available=False), "")
    r = provider(str(work), (str(root),), h).validate_now()
    check(
        "B23",
        "GPU machine without CUDA BLOCKED, not external",
        isinstance(r, lp.ProviderBlocked)
        and r.failed_probe == "cuda_runtime"
        and r.blocked_external is False,
    )
    h = host_for(real_work)
    h.free = 1
    expect_blocked(
        "B24",
        provider(str(work), (str(root),), h).validate_now(),
        "storage",
        "storage_insufficient",
        False,
    )
    expect_blocked(
        "B25",
        provider(
            str(work),
            (str(root),),
            host_for(real_work),
            t5.Store(nv.ObjectStoreFailure("object_store_unreachable", "x")),
        ).validate_now(),
        "object_store",
        "object_store_unreachable",
        False,
    )
    expect_blocked(
        "B26",
        lp.LocalNvidiaProvider(
            approved_paths=lp.ApprovedLocalPaths((str(root),)),
            work_dir=str(work),
            min_free_storage_bytes=GIB,
            object_store=None,
            host=host_for(real_work),
        ).validate_now(),
        "object_store",
        "object_store_unconfigured",
        False,
    )
    h = host_for(real_work)
    h.files["/proc/sys/kernel/osrelease"] = "5.15.153.1-microsoft-standard-WSL2\n"
    expect_blocked(
        "B27",
        provider(str(work), (str(root),), h).validate_now(),
        "host_os",
        "wsl2_development_only",
        False,
    )
    check(
        "B28",
        "WSL2 allowed only when the operator opts in",
        isinstance(
            provider(str(work), (str(root),), h, allow_development_host=True).validate_now(),
            lp.ComputeInventory,
        ),
    )

    # unapproved path: BLOCKED before the machine is touched
    for tag, roots, path, code in (
        ("B29", (), str(work), "no_approved_local_roots"),
        ("B30", (str(root),), str(tmp), "local_path_not_approved"),
        ("B31", (str(root),), "work", "local_path_invalid"),
    ):
        h = host_for(real_work)
        s = t5.Store()
        r = provider(path, roots, h, s).validate_now()
        expect_blocked(tag, r, "local_path", code, False)
        check(tag, "no probe command ran", h.calls == [])
        check(tag, "the object store was not touched", s.calls == [])
        check(
            tag,
            "failed_probes is exactly local_path",
            isinstance(r, lp.ProviderBlocked) and r.failed_probes == ("local_path",),
        )

    for bad in (0, -1, 1.5, True):
        try:
            provider(str(work), (str(root),), host_for(real_work), min_free=bad)
        except ValueError:
            check("B32", "bad min_free_storage_bytes refused", True)
        else:
            check("B32", f"bad min_free_storage_bytes {bad!r} refused", False)
    check("B33", "provider kind", lp.LocalNvidiaProvider.kind == "local_nvidia")


# --------------------------------------------------------------------------------------------
# C: contract parity and a stdlib validator
# --------------------------------------------------------------------------------------------


def _type_ok(kind: str | None, value: Any) -> bool:
    return {
        "string": isinstance(value, str),
        "integer": type(value) is int,
        "boolean": type(value) is bool,
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        None: True,
    }[kind]


def validate(schema: dict[str, Any], defs: dict[str, Any], value: Any) -> bool:
    if "$ref" in schema:
        return validate(defs[schema["$ref"].rsplit("/", 1)[1]], defs, value)
    if "oneOf" in schema:
        return sum(validate(s, defs, value) for s in schema["oneOf"]) == 1
    if not _type_ok(schema.get("type"), value):
        return False
    if "const" in schema and value != schema["const"]:
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if (
        isinstance(value, str)
        and "pattern" in schema
        and re.search(schema["pattern"], value) is None
    ):
        return False
    if type(value) is int and value < schema.get("minimum", value):
        return False
    if isinstance(value, dict):
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False and set(value) - set(props):
            return False
        if set(schema.get("required", [])) - set(value):
            return False
        return all(validate(props[k], defs, v) for k, v in value.items() if k in props)
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 10**9):
            return False
        return all(validate(schema["items"], defs, v) for v in value)
    return True


def part_c_contract(tmp: Path) -> None:
    schema = json.loads(SCHEMA_PATH.read_text())
    defs = schema["$defs"]
    check(
        "C1", "ProviderKind enum equals module", defs["ProviderKind"]["enum"] == [lp.PROVIDER_KIND]
    )
    check(
        "C2",
        "ProviderProbe enum equals module order",
        defs["ProviderProbe"]["enum"] == list(lp.PROVIDER_PROBES),
    )
    check(
        "C3",
        "ProviderProbe = local_path + FTF-0705 PROBE_ORDER",
        tuple(defs["ProviderProbe"]["enum"]) == ("local_path", *nv.PROBE_ORDER),
    )
    check(
        "C4",
        "ProviderBlockedCode equals module",
        defs["ProviderBlockedCode"]["enum"] == list(lp.PROVIDER_BLOCKED_CODES),
    )
    check(
        "C5",
        "status consts",
        defs["ComputeInventory"]["properties"]["status"]["const"] == lp.AVAILABLE
        and defs["ProviderBlocked"]["properties"]["status"]["const"] == lp.BLOCKED,
    )

    root = tmp / "approved-c"
    work = root / "w"
    work.mkdir(parents=True)
    real = os.path.realpath(work)
    inv = provider(str(work), (str(root),), host_for(real)).validate_now()
    h = host_for(real)
    del h.commands["nvidia-smi"]
    blocked = provider(str(work), (str(root),), h).validate_now()
    refused = provider(str(tmp), (str(root),), host_for(real)).validate_now()
    pv = defs["ProviderValidation"]
    for tag, obj, shape in (
        ("C6", inv, "ComputeInventory"),
        ("C7", blocked, "ProviderBlocked"),
        ("C8", refused, "ProviderBlocked"),
    ):
        d = obj.to_dict()
        check(tag, f"real {shape} validates", validate(defs[shape], defs, d))
        check(tag, "and as exactly one ProviderValidation branch", validate(pv, defs, d))
        check(
            tag,
            "to_dict keys equal the schema properties",
            set(d) == set(defs[shape]["properties"]) == set(defs[shape]["required"]),
        )
        check(tag, "round-trips through JSON", json.loads(json.dumps(d)) == d)
    dev = inv.to_dict()["devices"][0]
    check(
        "C9",
        "InventoryDevice keys equal the schema",
        set(dev) == set(defs["InventoryDevice"]["properties"]),
    )
    check(
        "C10",
        "a provider-own code is in ProviderBlockedCode",
        refused.code in defs["ProviderBlockedCode"]["enum"],
    )
    check(
        "C11",
        "a passed-through probe code matches StableCode",
        validate(defs["StableCode"], defs, blocked.code),
    )

    for tag, mutate in (
        ("C12", lambda d: d.update(extra=1)),
        ("C13", lambda d: d.update(status="BLOCKED")),
        ("C14", lambda d: d.update(provider="byoc_kubernetes")),
        ("C15", lambda d: d.update(devices=[])),
        ("C16", lambda d: d["devices"][0].update(uuid="not-a-uuid")),
        ("C17", lambda d: d["devices"][0].update(compute_capability=[8])),
        ("C18", lambda d: d.pop("work_dir")),
        ("C19", lambda d: d["devices"][0].update(qualified="yes")),
    ):
        d = copy.deepcopy(inv.to_dict())
        mutate(d)
        check(tag, "a tampered inventory is refused", not validate(pv, defs, d))
    for tag, mutate in (
        ("C20", lambda d: d.update(failed_probe="gpu")),
        ("C21", lambda d: d.update(code="Not A Code")),
        ("C22", lambda d: d.update(blocked_external="true")),
        ("C23", lambda d: d.update(devices=[])),
    ):
        d = copy.deepcopy(blocked.to_dict())
        mutate(d)
        check(tag, "a tampered BLOCKED is refused", not validate(pv, defs, d))

    api = yaml.safe_load(OPENAPI_PATH.read_text())
    check("C24", "zero HTTP paths (internal worker contract only)", api["paths"] == {})
    ops = api["x-compute-provider"]["operations"]
    built = tuple(
        op for op in SECTION_18_OPERATIONS if callable(getattr(lp.LocalNvidiaProvider, op, None))
    )
    check(
        "C25",
        f"declared operations equal the built Section 18 operations {built}",
        tuple(ops) == built,
    )
    check(
        "C26",
        "every declared operation is a coroutine",
        all(asyncio.iscoroutinefunction(getattr(lp.LocalNvidiaProvider, op)) for op in ops),
    )
    local = api["x-compute-provider"]["providers"]["local_nvidia"]
    check("C27", "declared module exists", (ROOT / local["module"]).is_file())
    check(
        "C28", "declared class is the provider", local["class"] == lp.LocalNvidiaProvider.__name__
    )
    check(
        "C29",
        "declared env var equals module",
        local["approved_roots_env"] == lp.APPROVED_ROOTS_ENV,
    )
    for name, ref in api["components"]["schemas"].items():
        check(
            "C30",
            f"component {name} points into 08-domain",
            ref["$ref"].endswith(f"08-domain.schema.json#/$defs/{name}") and name in defs,
        )


# --------------------------------------------------------------------------------------------
# D: isolation of GPU control from web/API
# --------------------------------------------------------------------------------------------

# The third-party infrastructure images of FTF-0004; every other service is product code (the API,
# a future web service, or anything renamed) and is held to the isolation rule.
INFRA_SERVICES = ("postgres", "temporal", "s3")
FORBIDDEN_KEYS = (
    "privileged",
    "cap_add",
    "devices",
    "device_cgroup_rules",
    "security_opt",
    "deploy",
    "gpus",
    "group_add",
    "env_file",
    "extends",
    "volumes_from",
    "cgroup_parent",
    "sysctls",
)
HOST_NAMESPACE_KEYS = ("pid", "ipc", "network_mode", "userns_mode", "uts", "cgroup")
# A product service may bind-mount only repository code, read from inside `apps/`.
ALLOWED_BIND_DIR = "apps"
# A literal, numeric, non-zero uid with an optional numeric, non-zero gid. Names, variables and
# zero are refused: none of them can be shown not to be root from the file alone.
_LITERAL_USER = re.compile(r"^([0-9]{1,10}):([0-9]{1,10})$")
# Other compose files under infra/: separately named projects of pinned third-party images
# (FTF-0004's Argilla stack). Any other compose file is an override or include and may not
# define a service at all.
THIRD_PARTY_STACKS: dict[str, tuple[str, set[str]]] = {
    "docker/argilla/docker-compose.yml": (
        "sovra-argilla",
        {"opensearch", "redis", "argilla-postgres", "argilla-server", "argilla-worker"},
    ),
}
GPU_MODULES = (
    "local_nvidia_provider",
    "nvidia_environment_validation",
    "object_store_probe",
    "workers.training.__main__",
)


def _user_violation(user: object) -> str | None:
    if not isinstance(user, str | int) or isinstance(user, bool):
        return f"runs as root (no literal user: {user!r})"
    match = _LITERAL_USER.match(str(user))
    if match is None:
        return f"runs as root or unverifiable user {user!r}"
    if int(match.group(1)) == 0 or int(match.group(2)) == 0:
        return f"runs as root (uid/gid 0 in {user!r})"
    return None


def _is_root(user: str) -> bool:
    return _user_violation(user) is not None


def _volume_violation(
    volume: object, compose: dict[str, Any], compose_dir: Path, repo_root: Path
) -> str | None:
    """None only for a bind of repository code under apps/ or a plain named volume."""
    text = volume if isinstance(volume, str) else json.dumps(volume)
    if "$" in text:
        return f"variable volume source {text}"
    if "docker.sock" in text:
        return f"host socket/system mount {text}"
    if isinstance(volume, dict):
        if volume.get("type") not in (None, "bind", "volume"):
            return f"volume type {volume.get('type')!r} {text}"
        source = str(volume.get("source", ""))
    elif isinstance(volume, str):
        source = volume.split(":")[0] if ":" in volume else ""
    else:
        return f"unreadable volume {text}"
    if not source:
        return None  # anonymous volume: container-local storage, no host path
    if source.startswith(("/", ".", "~")):
        if source.startswith("~"):
            return f"host system mount {text}"
        # realpath follows symlinks: a link under apps/ that points at the host is refused
        resolved = Path(os.path.realpath(compose_dir / source))
        allowed = os.path.realpath(repo_root / ALLOWED_BIND_DIR)
        if os.path.commonpath([allowed, str(resolved)]) != allowed:
            return f"host socket/system mount {text} (resolves to {resolved})"
        return None
    named = (compose.get("volumes") or {}).get(source)
    if isinstance(named, dict) and (
        named.get("driver_opts") or named.get("driver") or named.get("external")
    ):
        return f"named volume {source} binds or imports host storage"
    return None


def compose_violations(
    compose: dict[str, Any], compose_dir: Path | None = None, repo_root: Path = ROOT
) -> list[str]:
    """Every way a web/API (non-infrastructure) service could reach host Docker, GPU or root."""
    base = compose_dir if compose_dir is not None else COMPOSE_PATH.parent
    found: list[str] = []
    if "include" in compose:
        found.append("compose: include pulls in services this checker cannot see")
    services = compose.get("services") or {}
    if "api" not in services:
        found.append("no api service to check")
    for name, svc in services.items():
        if name in INFRA_SERVICES:
            continue
        if "$" in json.dumps(svc):
            # Compose interpolates `${VAR:-default}` anywhere in a service; a product service's
            # effective value must be readable from the file alone
            found.append(f"{name}: variable interpolation in the service definition")
        for volume in svc.get("volumes") or []:
            problem = _volume_violation(volume, compose, base, repo_root)
            if problem is not None:
                found.append(f"{name}: {problem}")
        for key in FORBIDDEN_KEYS:
            if key in svc:
                found.append(f"{name}: {key}")
        for key in HOST_NAMESPACE_KEYS:
            if str(svc.get(key, "")).startswith("host"):
                found.append(f"{name}: {key} host")
        if "runtime" in svc:
            found.append(f"{name}: runtime {svc['runtime']}")
        problem = _user_violation(svc.get("user"))
        if problem is not None:
            found.append(f"{name}: {problem}")
        for kind in ("secrets", "configs"):
            for ref in svc.get(kind) or []:
                ref_name = ref.get("source") if isinstance(ref, dict) else ref
                top = (compose.get(kind) or {}).get(ref_name)
                if not isinstance(top, dict) or "file" in top:
                    found.append(f"{name}: {kind} {ref_name!r} reads a host file")
        env = svc.get("environment") or {}
        pairs = env.items() if isinstance(env, dict) else (e.partition("=")[::2] for e in env)
        for key, value in pairs:
            if key == "DOCKER_HOST" or "docker.sock" in str(value):
                found.append(f"{name}: DOCKER_HOST")
    return found


def infra_violations(infra: Path) -> list[str]:
    """Every compose file under `infra`: the main stack is checked in full; any other compose
    file (an override, an included or extended file) may not define or change a product service,
    because Compose merges it into the stack."""
    found: list[str] = []
    files = sorted(
        p for p in infra.rglob("*") if p.is_file() and re.search(r"compose.*\.ya?ml$", p.name)
    )
    main = infra / "docker" / "docker-compose.yml"
    if main not in files:
        found.append("the main compose file is missing")
    for path in files:
        doc = yaml.safe_load(path.read_text()) or {}
        if path == main:
            found.extend(compose_violations(doc, path.parent, infra.parent))
            continue
        rel = path.relative_to(infra).as_posix()
        if "include" in doc:
            found.append(f"{rel}: include")
        services = doc.get("services") or {}
        stack = THIRD_PARTY_STACKS.get(rel)
        if stack is not None and doc.get("name") == stack[0] and set(services) == stack[1]:
            # a separately named Compose project of pinned third-party images, never merged
            # into the product stack; it still may not extend anything
            found.extend(
                f"{rel}: {n} extends" for n, svc in services.items() if "extends" in (svc or {})
            )
            continue
        for name in services:
            found.append(f"{rel}: defines product service {name}")
    return found


def part_d_isolation() -> None:
    compose = yaml.safe_load(COMPOSE_PATH.read_text())
    check(
        "D1",
        f"compose web/API services isolated: {compose_violations(compose)}",
        compose_violations(compose) == [],
    )
    check(
        "D2",
        "the api service runs as a fixed non-root uid",
        not _is_root(str(compose["services"]["api"].get("user", ""))),
    )

    for tag, mutate, needle in (
        (
            "D3",
            lambda s: s["volumes"].append("/var/run/docker.sock:/var/run/docker.sock"),
            "docker.sock",
        ),
        ("D4", lambda s: s.update(privileged=True), "privileged"),
        ("D5", lambda s: s.update(user="0:0"), "root"),
        ("D6", lambda s: s.pop("user"), "root"),
        ("D7", lambda s: s.update(cap_add=["SYS_ADMIN"]), "cap_add"),
        ("D8", lambda s: s.update(devices=["/dev/nvidia0:/dev/nvidia0"]), "devices"),
        ("D9", lambda s: s.update(pid="host"), "pid host"),
        ("D10", lambda s: s.update(network_mode="host"), "network_mode host"),
        ("D11", lambda s: s.update(runtime="nvidia"), "runtime"),
        (
            "D12",
            lambda s: s.update(environment={"DOCKER_HOST": "unix:///var/run/docker.sock"}),
            "DOCKER_HOST",
        ),
        ("D13", lambda s: s.update(user="root"), "root"),
        ("D14", lambda s: s["volumes"].append("/:/host"), "system mount"),
        (
            "D15",
            lambda s: s.update(
                deploy={"resources": {"reservations": {"devices": [{"capabilities": ["gpu"]}]}}}
            ),
            "deploy",
        ),
        ("D19", lambda s: s.update(gpus="all"), "gpus"),
        ("D20", lambda s: s.update(group_add=["docker"]), "group_add"),
        (
            "D21",
            lambda s: s["volumes"].append({"type": "bind", "source": "/", "target": "/h"}),
            "system mount",
        ),
        ("D22", lambda s: s.update(user="00"), "root"),
        ("D23", lambda s: s["volumes"].append("/var/lib/docker:/d"), "system mount"),
        ("D24", lambda s: s.update(env_file=[".env"]), "env_file"),
        (
            "D27",
            lambda s: s["volumes"].append("../../../../../../../../var/run:/hostrun"),
            "system mount",
        ),
        ("D28", lambda s: s["volumes"].append("${HOST_RUN:-/var/run}:/hostrun"), "variable"),
        ("D29", lambda s: s.update(user="${SOVRA_API_UID:-0}"), "root"),
        ("D30", lambda s: s.update(user="1000:0"), "root"),
        ("D31", lambda s: s.update(user="app"), "root"),
        ("D32", lambda s: s.update(volumes_from=["postgres"]), "volumes_from"),
        ("D33", lambda s: s.update(cgroup_parent="/"), "cgroup_parent"),
        ("D34", lambda s: s.update(sysctls={"kernel.x": 1}), "sysctls"),
        ("D35", lambda s: s.update(extends={"file": "x.yml", "service": "y"}), "extends"),
        ("D36", lambda s: s["volumes"].append("~/.docker:/d"), "system mount"),
        ("D37", lambda s: s["volumes"].append("../..:/repo"), "system mount"),
        (
            "D38",
            lambda s: s["volumes"].append(
                {"type": "bind", "source": "../../../etc", "target": "/e"}
            ),
            "system mount",
        ),
        (
            "D39",
            lambda s: s["volumes"].append({"type": "tmpfs", "target": "/t", "source": "/var/run"}),
            "volume type",
        ),
        (
            "D40",
            lambda s: s.update(environment={"X": "unix:///var/run/docker.sock"}),
            "DOCKER_HOST",
        ),
        ("D41", lambda s: s.update(user=0), "root"),
        ("D59", lambda s: s.update(pid="${P:-host}"), "variable interpolation"),
        ("D60", lambda s: s.update(network_mode="${NM:-host}"), "variable interpolation"),
        ("D61", lambda s: s.update(ipc="$IPC"), "variable interpolation"),
        ("D62", lambda s: s.update(user="1000"), "root"),
    ):
        faulty = copy.deepcopy(compose)
        mutate(faulty["services"]["api"])
        got = compose_violations(faulty)
        check(
            tag, f"injected fault ({needle}) turns the checker RED", any(needle in v for v in got)
        )
    web = copy.deepcopy(compose)
    web["services"]["web"] = {
        "image": "x",
        "volumes": ["/var/run/docker.sock:/var/run/docker.sock"],
        "user": "1000",
    }
    check(
        "D16",
        "a future web service is checked too",
        any(v.startswith("web:") for v in compose_violations(web)),
    )
    renamed = copy.deepcopy(compose)
    renamed["services"]["factory-api"] = {"image": "x", "privileged": True, "user": "1000"}
    check(
        "D25",
        "a renamed product service is checked too",
        any(v.startswith("factory-api:") for v in compose_violations(renamed)),
    )
    for tag, extra, mount, needle in (
        (
            "D42",
            {
                "volumes": {
                    "hostrun": {
                        "driver_opts": {"type": "none", "o": "bind", "device": "/var/run"},
                    }
                }
            },
            "hostrun:/hostrun",
            "named volume",
        ),
        ("D43", {"volumes": {"ext": {"external": True}}}, "ext:/e", "named volume"),
        ("D63", {"volumes": {"drv": {"driver": "local"}}}, "drv:/d", "named volume"),
        ("D44", {"secrets": {"s": {"file": "/var/run/docker.sock"}}}, None, "secrets"),
        ("D45", {"configs": {"c": {"file": "/etc/shadow"}}}, None, "configs"),
        ("D46", {"include": ["other.yml"]}, None, "include"),
    ):
        faulty = copy.deepcopy(compose)
        faulty.update(extra)
        api = faulty["services"]["api"]
        if mount is not None:
            api["volumes"].append(mount)
        if needle in ("secrets", "configs"):
            api[needle] = ["s" if needle == "secrets" else "c"]
        check(
            tag,
            f"injected fault ({needle}) turns the checker RED",
            any(needle in v for v in compose_violations(faulty)),
        )
    plain = copy.deepcopy(compose)
    plain["volumes"]["scratch"] = None
    plain["services"]["api"]["volumes"].append("scratch:/scratch")
    check(
        "D47",
        "a plain named volume and the repository bind are allowed",
        compose_violations(plain) == [],
    )

    stray = [
        str(p.relative_to(ROOT))
        for p in ROOT.rglob("*")
        if re.search(r"compose.*\.ya?ml$", p.name)
        and p.is_file()
        and not {"node_modules", ".git", ".venv"} & set(p.parts)
        and ROOT / "infra" not in p.parents
    ]
    check("D58", f"no compose file outside infra/ escapes the checker: {stray}", stray == [])
    check(
        "D48",
        f"every compose file under infra/ is clean: {infra_violations(ROOT / 'infra')}",
        infra_violations(ROOT / "infra") == [],
    )
    with tempfile.TemporaryDirectory() as raw:
        copy_root = Path(raw) / "infra"
        shutil.copytree(ROOT / "infra", copy_root)
        check(
            "D57",
            f"the unmodified copy is clean: {infra_violations(copy_root)}",
            infra_violations(copy_root) == [],
        )
        override = copy_root / "docker" / "docker-compose.override.yml"
        override.write_text(
            yaml.safe_dump(
                {
                    "services": {
                        "api": {"privileged": True, "user": "0", "volumes": ["/var/run:/hostrun"]}
                    }
                }
            )
        )
        check(
            "D49",
            "an override file that changes api turns RED",
            any("override" in v and "api" in v for v in infra_violations(copy_root)),
        )
        override.write_text(
            yaml.safe_dump(
                {"services": {"postgres": {"extends": {"file": "x.yml", "service": "api"}}}}
            )
        )
        check(
            "D50",
            "an override that extends into an infra service turns RED",
            any("postgres" in v for v in infra_violations(copy_root)),
        )
        override.write_text(yaml.safe_dump({"include": ["../other.yml"]}))
        check(
            "D51",
            "an override with include turns RED",
            any("include" in v for v in infra_violations(copy_root)),
        )
        override.unlink()
        nested = copy_root / "extra" / "compose.yaml"
        nested.parent.mkdir()
        nested.write_text(yaml.safe_dump({"services": {"web": {"image": "x", "user": "1000"}}}))
        check(
            "D52",
            "a second compose file defining a product service turns RED",
            any("extra" in v and "web" in v for v in infra_violations(copy_root)),
        )
        nested.unlink()
        link = Path(raw) / "apps" / "api" / "hostlink"
        link.parent.mkdir(parents=True)
        link.symlink_to("/var/run", target_is_directory=True)
        linked = yaml.safe_load((copy_root / "docker" / "docker-compose.yml").read_text())
        linked["services"]["api"]["volumes"].append("../../apps/api/hostlink:/h")
        check(
            "D64",
            "a symlink under apps/ pointing at the host turns RED",
            any(
                "hostlink" in v for v in compose_violations(linked, copy_root / "docker", Path(raw))
            ),
        )
        argilla = copy_root / "docker" / "argilla" / "docker-compose.yml"
        original = argilla.read_text()
        argilla.write_text(original.replace("name: sovra-argilla", "name: sovra-local-stack"))
        check(
            "D55",
            "a third-party stack renamed into the product project turns RED",
            any("argilla" in v for v in infra_violations(copy_root)),
        )
        doc = yaml.safe_load(original)
        doc["services"]["api"] = {"image": "x", "user": "0"}
        argilla.write_text(yaml.safe_dump(doc))
        check(
            "D56",
            "a third-party stack that gains an api service turns RED",
            any("argilla" in v and "api" in v for v in infra_violations(copy_root)),
        )
        argilla.write_text(original)
        main = copy_root / "docker" / "docker-compose.yml"
        before = main.read_text()
        main.write_text(before.replace('user: "65534:65534"', 'user: "0"'))
        check("D53a", "the D53 fault was really applied", main.read_text() != before)
        check(
            "D53",
            "the main file read from disk is checked in full",
            any("root" in v for v in infra_violations(copy_root)),
        )
        main.unlink()
        check(
            "D54",
            "a missing main compose file turns RED",
            "the main compose file is missing" in infra_violations(copy_root),
        )

    check(
        "D26",
        "the services are exactly FTF-0004's infrastructure plus api",
        set(compose["services"]) == {*INFRA_SERVICES, "api"},
    )

    deploy_files = [p for p in ROOT.joinpath("infra").rglob("*") if p.is_file()]
    deploy_files += [p for p in ROOT.rglob("Dockerfile*") if "node_modules" not in p.parts]
    deploy_files += [p for p in ROOT.glob("railway.*")] + [
        p for p in ROOT.joinpath("apps").rglob("railway.*") if "node_modules" not in p.parts
    ]
    mounting = [
        str(p.relative_to(ROOT))
        for p in deploy_files
        if "docker.sock" in p.read_text(errors="replace")
    ]
    check("D17", f"no deployment file mounts the Docker socket: {mounting}", mounting == [])

    leaks: list[str] = []
    for top in ("apps/api", "apps/web"):
        for p in ROOT.joinpath(top).rglob("*"):
            if (
                not p.is_file()
                or p.suffix not in {".py", ".ts", ".tsx", ".js", ".mjs"}
                or "node_modules" in p.parts
            ):
                continue
            text = p.read_text(errors="replace")
            if (
                "docker.sock" in text
                or "DOCKER_HOST" in text
                or any(m in text for m in GPU_MODULES)
            ):
                leaks.append(str(p.relative_to(ROOT)))
    check(
        "D18",
        f"apps/api and apps/web never reach the provider, the GPU probes or Docker: {leaks}",
        leaks == [],
    )


# --------------------------------------------------------------------------------------------
# E: the real machine
# --------------------------------------------------------------------------------------------


def _no_nvidia_here() -> bool:
    return shutil.which("nvidia-smi") is None


def _entry(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    full = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}
    full.update(env)
    return subprocess.run(
        [sys.executable, "-m", "workers.training", "compute-inventory", *args],
        cwd=ROOT,
        env=full,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def part_e_real(tmp: Path) -> None:
    root = tmp / "approved-e"
    work = root / "work"
    work.mkdir(parents=True)
    real = lp.LocalNvidiaProvider(
        approved_paths=lp.ApprovedLocalPaths((str(root),)),
        work_dir=str(work),
        min_free_storage_bytes=1,
        object_store=None,
    )
    result = asyncio.run(real.validate())
    if _no_nvidia_here():
        check(
            "E1",
            f"no GPU here -> BLOCKED (got {type(result).__name__})",
            isinstance(result, lp.ProviderBlocked),
        )
        check("E2", "and blocked_external", getattr(result, "blocked_external", False) is True)
    else:
        print("NOTE: nvidia-smi present; the real-GPU script is the authority here")
    check(
        "E3",
        "the real machine never reports AVAILABLE without nvidia-smi",
        not (_no_nvidia_here() and isinstance(result, lp.ComputeInventory)),
    )

    roots_env = {lp.APPROVED_ROOTS_ENV: str(root)}
    done = _entry({}, "--min-free-storage-gb", "1", "--work-dir", str(work))
    out = json.loads(done.stdout or "{}")
    check(
        "E4", f"entry with no approved root -> exit 3 (got {done.returncode})", done.returncode == 3
    )
    check(
        "E5",
        "no_approved_local_roots",
        out.get("code") == "no_approved_local_roots" and out.get("failed_probe") == "local_path",
    )
    done = _entry(roots_env, "--min-free-storage-gb", "1", "--work-dir", str(tmp))
    out = json.loads(done.stdout or "{}")
    check("E6", f"entry outside the root -> exit 3 (got {done.returncode})", done.returncode == 3)
    check("E7", "local_path_not_approved", out.get("code") == "local_path_not_approved")
    done = _entry({**roots_env, "SOVRA_TRAINING_WORK_DIR": str(work)}, "--min-free-storage-gb", "1")
    out = json.loads(done.stdout or "{}")
    if _no_nvidia_here():
        check(
            "E8",
            f"entry on this GPU-less machine -> exit 3 (got {done.returncode})",
            done.returncode == 3,
        )
        check(
            "E9",
            "BLOCKED external, never AVAILABLE",
            out.get("status") == "BLOCKED" and out.get("blocked_external") is True,
        )
        check(
            "E10",
            "work dir taken from SOVRA_TRAINING_WORK_DIR (not a path refusal)",
            out.get("failed_probe") != "local_path",
        )
    done = _entry(roots_env, "--work-dir", str(work))
    check(
        "E11",
        f"missing --min-free-storage-gb -> exit 2 (got {done.returncode})",
        done.returncode == 2,
    )
    done = _entry(
        {lp.APPROVED_ROOTS_ENV: "relative"}, "--min-free-storage-gb", "1", "--work-dir", str(work)
    )
    check(
        "E12",
        f"a relative approved root -> exit 2 (got {done.returncode})",
        done.returncode == 2 and "USAGE_ERROR" in done.stderr,
    )
    done = _entry(roots_env, "--min-free-storage-gb", "0", "--work-dir", str(work))
    check("E13", f"zero storage -> exit 2 (got {done.returncode})", done.returncode == 2)

    # the shared entry keeps FTF-0705's validate-environment work-dir fallback intact
    full = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}
    full["SOVRA_TRAINING_WORK_DIR"] = str(work)
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "workers.training",
            "validate-environment",
            "--min-gpu-vram-gb",
            "1",
            "--precision",
            "fp16",
            "--min-free-storage-gb",
            "1",
        ],
        cwd=ROOT,
        env=full,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if _no_nvidia_here():
        check(
            "E18",
            f"validate-environment takes SOVRA_TRAINING_WORK_DIR (exit 3, not usage 2; got {done.returncode})",
            done.returncode == 3,
        )

    script = ROOT / "tests" / "integration" / "test_ftf_0803_real_gpu.py"
    check("E14", "real-GPU qualification script exists", script.is_file())
    if not _no_nvidia_here():
        return
    done = subprocess.run(
        [sys.executable, str(script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    check("E15", f"no GPU -> real-GPU script exit 2 (got {done.returncode})", done.returncode == 2)
    check(
        "E16",
        "BLOCKED_EXTERNAL reported loudly with the need",
        "BLOCKED_EXTERNAL" in done.stderr and "NVIDIA GPU" in done.stderr,
    )
    check("E17", "never reported as a pass", "PASS" not in done.stdout and "OK " not in done.stdout)


def main() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(os.path.realpath(raw))
        part_a_paths(tmp)
        part_b_provider(tmp)
        part_c_contract(tmp)
        part_d_isolation()
        part_e_real(tmp)
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
