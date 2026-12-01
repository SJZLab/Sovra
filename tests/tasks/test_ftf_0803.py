#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,method-assign,misc"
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

F  (FTF-0803-P2) the durable lease through the provider's `LeaseStore` port: no store -> every lease
   operation is `lease_store_not_configured` (no fabricated lease); a malformed request or lease id
   never reaches the store; a BLOCKED machine (no GPU, unapproved path) gets its `ProviderBlocked`
   and never a lease; only QUALIFIED devices are offered to the store; the store's row, replay flag
   and every refusal code come back unchanged; `get_status` / `terminate` never probe the GPU and
   work with a dead driver; a store that claims success without a released lease is not believed;
   every real lease result validates against 08-domain and a tampered one does not; the worker
   entry `device-lease` maps results to exit codes 0 / 3 / 2. The database half (exclusivity, RLS,
   one-way lifecycle) is `tests/integration/test_ftf_0803_p2_device_leases.py` on real Postgres.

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
        "null": value is None,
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
    if isinstance(value, str) and len(value) < schema.get("minLength", 0):
        return False
    if isinstance(value, str) and schema.get("format") == "date-time":
        from datetime import datetime

        try:
            if datetime.fromisoformat(value).tzinfo is None:
                return False
        except ValueError:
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


# --------------------------------------------------------------------------------------------
# F: the lease through the provider's LeaseStore port (FTF-0803-P2)
# --------------------------------------------------------------------------------------------

LEASE_A = "6f1d2c3b-1111-4222-8333-444455556666"
LEASE_B = "7a2e3d4c-aaaa-4bbb-8ccc-ddddeeeeffff"
REAL_UUID = "GPU-5f1c2d3e-aaaa-bbbb-cccc-0123456789ab"


def lease_row(**kw: Any) -> lp.LeaseRow:
    values: dict[str, Any] = {
        "lease_id": LEASE_A,
        "holder_ref": "job-1",
        "state": "active",
        "device_index": 0,
        "device_uuid": REAL_UUID,
        "device_name": "NVIDIA A100-SXM4-80GB",
        "device_memory_total_bytes": 80 * GIB,
        "min_vram_bytes": 10 * GIB,
        "fencing_epoch": 7,
        "acquired_at": "2026-12-01T10:00:00+00:00",
        "released_at": None,
    }
    values.update(kw)
    return lp.LeaseRow(**values)


class FakeLeaseStore:
    """Records every call; returns / raises what the test configures. Not a model of the
    database: exclusivity, RLS and the lifecycle are proven on real Postgres."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.acquire_result: Any = (lease_row(), False)
        self.get_result: Any = lease_row()
        self.release_result: Any = (
            lease_row(state="released", released_at="2026-12-01T11:00:00+00:00"),
            False,
        )

    def _out(self, value: Any) -> Any:
        if isinstance(value, Exception):
            raise value
        return value

    def acquire(self, holder_ref: str, min_vram_bytes: int, devices: Any) -> Any:
        self.calls.append(("acquire", (holder_ref, min_vram_bytes, tuple(devices))))
        return self._out(self.acquire_result)

    def get(self, lease_id: Any) -> Any:
        self.calls.append(("get", (lease_id,)))
        return self._out(self.get_result)

    def release(self, lease_id: Any) -> Any:
        self.calls.append(("release", (lease_id,)))
        return self._out(self.release_result)


def expect_lease_refused(tag: str, result: Any, operation: str, code: str) -> None:
    check(
        tag,
        f"REFUSED {code} (got {type(result).__name__} {getattr(result, 'code', '')})",
        isinstance(result, lp.LeaseRefused),
    )
    if isinstance(result, lp.LeaseRefused):
        check(tag, f"code {code}", result.code == code)
        check(tag, f"operation {operation}", result.operation == operation)
        check(
            tag, "status/provider", result.status == "REFUSED" and result.provider == "local_nvidia"
        )
        check(tag, "detail is non-empty", bool(result.detail))


def two_device_host(work: str) -> t5.Host:
    host = host_for(work)
    host.commands["nvidia-smi"] = nv.CommandResult(0, SMI_TWO, "")
    host.commands[sys.executable] = nv.CommandResult(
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
    return host


def part_f_lease(tmp: Path) -> None:
    root = tmp / "approved-f"
    work = root / "work"
    work.mkdir(parents=True)
    real_work = os.path.realpath(work)
    request = lp.ComputeRequest(holder_ref="job-1", min_vram_bytes=10 * GIB)

    # F1 no store configured: nothing is fabricated, nothing is probed
    host = host_for(real_work)
    bare = provider(str(work), (str(root),), host)
    expect_lease_refused(
        "F1", asyncio.run(bare.provision(request)), "provision", "lease_store_not_configured"
    )
    expect_lease_refused(
        "F1", asyncio.run(bare.get_status(LEASE_A)), "get_status", "lease_store_not_configured"
    )
    expect_lease_refused(
        "F1", asyncio.run(bare.terminate(LEASE_A)), "terminate", "lease_store_not_configured"
    )
    check("F1", "no probe ran without a store", host.calls == [])

    # F2 malformed requests never reach the store (or the machine)
    store = FakeLeaseStore()
    host = host_for(real_work)
    p = provider(str(work), (str(root),), host, lease_store=store)
    bad_requests: list[Any] = [
        lp.ComputeRequest("", GIB),
        lp.ComputeRequest("h" * 129, GIB),
        lp.ComputeRequest("job-1", 0),
        lp.ComputeRequest("job-1", -1),
        lp.ComputeRequest("job-1", True),
        lp.ComputeRequest("job-1", 1.5),
        lp.ComputeRequest("job-1", "10"),
        lp.ComputeRequest(None, GIB),
        {"holder_ref": "job-1", "min_vram_bytes": GIB},
        None,
    ]
    for i, bad in enumerate(bad_requests):
        expect_lease_refused(f"F2.{i}", p.provision_now(bad), "provision", "invalid_request")
    check(
        "F2",
        "no malformed request reached the store or the machine",
        store.calls == [] and host.calls == [],
    )

    # F3 a BLOCKED machine never leases
    h = host_for(real_work)
    del h.commands["nvidia-smi"]
    blocked = provider(str(work), (str(root),), h, lease_store=store).provision_now(request)
    expect_blocked("F3", blocked, "nvidia_smi", "nvidia_smi_not_found", True)
    unapproved = provider(
        str(tmp), (str(root),), host_for(real_work), lease_store=store
    ).provision_now(request)
    expect_blocked("F3", unapproved, "local_path", "local_path_not_approved", False)
    check("F3", "the store was never asked for a lease on a BLOCKED machine", store.calls == [])

    # F4 only QUALIFIED devices are offered, with their real inventory numbers
    two = provider(str(work), (str(root),), two_device_host(real_work), lease_store=store)
    result = asyncio.run(two.provision(request))
    check(
        "F4",
        f"provision on the two-device machine leases (got {type(result).__name__})",
        isinstance(result, lp.ComputeLease),
    )
    check("F4", "the store was asked exactly once", [c[0] for c in store.calls] == ["acquire"])
    if store.calls:
        holder, vram, devices = store.calls[0][1]
        check("F4", "holder and request passed through", holder == "job-1" and vram == 10 * GIB)
        check("F4", "only the qualified device is offered", [d.index for d in devices] == [0])
        check(
            "F4",
            "its numbers are the probed numbers",
            devices[0] == two.validate_now().devices[0]
            and devices[0].uuid == REAL_UUID
            and devices[0].memory_free_bytes > 10 * GIB,
        )
    if isinstance(result, lp.ComputeLease):
        check(
            "F5",
            "the lease mirrors the store row",
            result.lease_id == LEASE_A
            and result.fencing_epoch == 7
            and result.device_uuid == REAL_UUID
            and result.state == "active"
            and result.status == "LEASED",
        )
        check("F5", "a fresh lease is not a replay", result.replayed is False)
    store.acquire_result = (lease_row(), True)
    replay = two.provision_now(request)
    check(
        "F5",
        "a replay is flagged as one",
        isinstance(replay, lp.ComputeLease) and replay.replayed is True,
    )

    # F6 every store refusal comes back as the typed refusal with its code
    for code in (
        "invalid_request",
        "no_device_with_capacity",
        "device_busy",
        "holder_conflict",
        "lease_not_found",
        "lease_store_not_configured",
    ):
        store.acquire_result = lp.LeaseStoreRefused(code)
        expect_lease_refused(f"F6.{code}", two.provision_now(request), "provision", code)
    try:
        lp.LeaseStoreRefused("made_up")
        check("F6", "an unknown refusal code is refused at construction", False)
    except ValueError:
        check("F6", "an unknown refusal code is refused at construction", True)
    # a database fault is not a refusal: it propagates (Law 17)
    store.acquire_result = RuntimeError("database down")
    try:
        two.provision_now(request)
        check("F6", "a store fault propagates instead of becoming a lease or a refusal", False)
    except RuntimeError:
        check("F6", "a store fault propagates instead of becoming a lease or a refusal", True)
    # the machine with no qualified device
    low = host_for(real_work)
    low.commands["nvidia-smi"] = nv.CommandResult(0, SMI_TWO.splitlines(keepends=True)[1], "")
    low.commands[sys.executable] = nv.CommandResult(
        0,
        t5.torch_report(
            devices=[
                {
                    "index": 1,
                    "name": "NVIDIA T400",
                    "capability": [7, 5],
                    "total_bytes": 512 * 1024 * 1024,
                    "free_bytes": 500 * 1024 * 1024,
                }
            ]
        ),
        "",
    )
    store.calls.clear()
    none = provider(str(work), (str(root),), low, lease_store=store).provision_now(request)
    check(
        "F7",
        "a machine whose only device is below the inventory minimum is not a lease",
        not isinstance(none, lp.ComputeLease),
    )
    check("F7", "and the store is not asked for an empty device list", store.calls == [])

    # F8 get_status / terminate: id validation, store only, no GPU probe even with a dead driver
    dead = host_for(real_work)
    del dead.commands["nvidia-smi"]
    store2 = FakeLeaseStore()
    q = provider(str(work), (str(root),), dead, lease_store=store2)
    for i, bad in enumerate(
        [
            "",
            "x",
            LEASE_A.upper(),
            LEASE_A.replace("-", ""),
            LEASE_A + " ",
            "{" + LEASE_A + "}",
            None,
            5,
            b"x",
        ]
    ):
        expect_lease_refused(f"F8.s{i}", q.get_status_now(bad), "get_status", "invalid_request")
        expect_lease_refused(f"F8.t{i}", q.terminate_now(bad), "terminate", "invalid_request")
    check("F8", "no bad id reached the store", store2.calls == [])
    status = asyncio.run(q.get_status(LEASE_A))
    check(
        "F8",
        f"get_status works with a dead driver (got {type(status).__name__})",
        isinstance(status, lp.ComputeStatus),
    )
    if isinstance(status, lp.ComputeStatus):
        check(
            "F8",
            "status mirrors the row",
            status.lease_id == LEASE_A
            and status.state == "active"
            and status.released_at is None
            and status.fencing_epoch == 7,
        )
    done = asyncio.run(q.terminate(LEASE_A))
    check(
        "F8",
        f"terminate works with a dead driver (got {type(done).__name__})",
        isinstance(done, lp.TerminationResult),
    )
    if isinstance(done, lp.TerminationResult):
        check(
            "F8",
            "terminated, first time",
            done.state == "released"
            and done.already_released is False
            and done.status == "TERMINATED",
        )
    check("F8", "no GPU or storage probe ran for status/terminate", dead.calls == [])
    store2.release_result = (
        lease_row(state="released", released_at="2026-12-01T11:00:00+00:00"),
        True,
    )
    again = q.terminate_now(LEASE_A)
    check(
        "F8",
        "a second terminate is a flagged replay",
        isinstance(again, lp.TerminationResult) and again.already_released is True,
    )
    store2.get_result = lease_row(state="released", released_at="2026-12-01T11:00:00+00:00")
    rel = q.get_status_now(LEASE_A)
    check(
        "F8",
        "a released lease reads as released with its time",
        isinstance(rel, lp.ComputeStatus)
        and rel.state == "released"
        and rel.released_at == "2026-12-01T11:00:00+00:00",
    )
    for code in ("lease_not_found", "invalid_request"):
        store2.get_result = lp.LeaseStoreRefused(code)
        store2.release_result = lp.LeaseStoreRefused(code)
        expect_lease_refused(f"F9.s.{code}", q.get_status_now(LEASE_B), "get_status", code)
        expect_lease_refused(f"F9.t.{code}", q.terminate_now(LEASE_B), "terminate", code)
    store2.release_result = (lease_row(state="active"), False)
    expect_lease_refused("F9", q.terminate_now(LEASE_A), "terminate", "lease_not_found")
    store2.release_result = (lease_row(state="released", released_at=None), False)
    expect_lease_refused("F9", q.terminate_now(LEASE_A), "terminate", "lease_not_found")

    # F10 contract: enums equal the module, real results validate, tampered ones do not
    schema = json.loads(SCHEMA_PATH.read_text())
    defs = schema["$defs"]
    check(
        "F10",
        "LeaseRefusalCode equals the module",
        defs["LeaseRefusalCode"]["enum"] == list(lp.LEASE_REFUSAL_CODES),
    )
    check(
        "F10",
        "LeaseOperation equals the module",
        defs["LeaseOperation"]["enum"] == list(lp.LEASE_OPERATIONS),
    )
    check(
        "F10", "LeaseState equals the module", defs["LeaseState"]["enum"] == list(lp.LEASE_STATES)
    )
    store.acquire_result = (lease_row(), False)
    leased = two.provision_now(request)
    store2.get_result = lease_row()
    store2.release_result = (
        lease_row(state="released", released_at="2026-12-01T11:00:00+00:00"),
        False,
    )
    status_active = q.get_status_now(LEASE_A)
    terminated = q.terminate_now(LEASE_A)
    store2.get_result = lease_row(state="released", released_at="2026-12-01T11:00:00+00:00")
    status_released = q.get_status_now(LEASE_A)
    refused = q.get_status_now("nope")
    for tag, obj, shape, union in (
        ("F11a", leased, "ComputeLease", "ProvisionResult"),
        ("F11b", blocked, "ProviderBlocked", "ProvisionResult"),
        ("F11c", refused, "LeaseRefused", "ProvisionResult"),
        ("F11d", status_active, "ComputeStatus", "StatusResult"),
        ("F11e", status_released, "ComputeStatus", "StatusResult"),
        ("F11f", refused, "LeaseRefused", "StatusResult"),
        ("F11g", terminated, "TerminationResult", "TerminateResult"),
        ("F11h", refused, "LeaseRefused", "TerminateResult"),
    ):
        d = obj.to_dict()
        check(
            tag, f"real {type(obj).__name__} validates as {shape}", validate(defs[shape], defs, d)
        )
        check(tag, f"and as exactly one {union} branch", validate(defs[union], defs, d))
        check(
            tag,
            "to_dict keys equal the schema properties",
            set(d) == set(defs[shape]["properties"]) == set(defs[shape]["required"]),
        )
        check(tag, "round-trips through JSON", json.loads(json.dumps(d)) == d)
    req_ok = {"holder_ref": request.holder_ref, "min_vram_bytes": request.min_vram_bytes}
    check("F11", "a real ComputeRequest validates", validate(defs["ComputeRequest"], defs, req_ok))
    for tag, mutate in (
        ("F12a", lambda d: d.update(extra=1)),
        ("F12b", lambda d: d.update(status="LEASED2")),
        ("F12c", lambda d: d.update(state="released")),
        ("F12d", lambda d: d.update(lease_id="not-a-uuid")),
        ("F12e", lambda d: d.update(fencing_epoch=0)),
        ("F12f", lambda d: d.update(device_uuid="not-gpu")),
        ("F12g", lambda d: d.pop("replayed")),
        ("F12h", lambda d: d.update(acquired_at="yesterday")),
    ):
        d = copy.deepcopy(leased.to_dict())
        mutate(d)
        check(
            tag,
            "a tampered ComputeLease is refused",
            not validate(defs["ProvisionResult"], defs, d),
        )
    for tag, mutate in (
        ("F12i", lambda d: d.update(code="bad_code")),
        ("F12j", lambda d: d.update(operation="estimate")),
        ("F12k", lambda d: d.update(status="BLOCKED")),
    ):
        d = copy.deepcopy(refused.to_dict())
        mutate(d)
        check(
            tag, "a tampered LeaseRefused is refused", not validate(defs["StatusResult"], defs, d)
        )
    for tag, mutate in (
        ("F12l", lambda d: d.update(released_at=None)),
        ("F12m", lambda d: d.update(state="active")),
        ("F12n", lambda d: d.pop("already_released")),
    ):
        d = copy.deepcopy(terminated.to_dict())
        mutate(d)
        check(
            tag,
            "a tampered TerminationResult is refused",
            not validate(defs["TerminateResult"], defs, d),
        )
    d = copy.deepcopy(status_active.to_dict())
    d["released_at"] = "not-a-time"
    check("F12o", "a malformed released_at is refused", not validate(defs["StatusResult"], defs, d))

    api = yaml.safe_load(OPENAPI_PATH.read_text())
    ops = api["x-compute-provider"]["operations"]
    check(
        "F13",
        "the lease operations are declared with their result unions",
        all(
            ops[o]["result"].endswith(r)
            for o, r in (
                ("provision", "ProvisionResult"),
                ("get_status", "StatusResult"),
                ("terminate", "TerminateResult"),
            )
        ),
    )
    local = api["x-compute-provider"]["providers"]["local_nvidia"]
    check(
        "F13",
        "the declared store module and table exist",
        (ROOT / local["lease_store"]).is_file() and local["lease_table"] == "compute_device_leases",
    )
    migration = (
        ROOT / "apps" / "api" / "alembic" / "versions" / "0043_compute_device_leases.py"
    ).read_text()
    check(
        "F13",
        "the declared table is the one migration 0043 creates",
        f'TABLE = "{local["lease_table"]}"' in migration,
    )
    check(
        "F13",
        "the lease worker entry names the real command",
        local["lease_worker_entry"] == "python -m workers.training device-lease",
    )

    # F15 boundaries, an empty qualified list, and stored states are exact
    store3 = FakeLeaseStore()
    p3 = provider(str(work), (str(root),), host_for(real_work), lease_store=store3)
    ok = p3.provision_now(lp.ComputeRequest("h" * 128, 1))
    check(
        "F15",
        f"a 128-char holder and a 1-byte request are accepted (got {type(ok).__name__})",
        isinstance(ok, lp.ComputeLease),
    )
    expect_lease_refused(
        "F15", p3.provision_now(lp.ComputeRequest("h" * 129, 1)), "provision", "invalid_request"
    )
    inv = p3.validate_now()
    none_qualified = lp.ComputeInventory(
        **{
            **{f: getattr(inv, f) for f in inv.__dataclass_fields__},
            "devices": tuple(
                lp.InventoryDevice(
                    d.index,
                    d.name,
                    d.uuid,
                    d.driver_version,
                    d.memory_total_bytes,
                    d.memory_free_bytes,
                    d.compute_capability,
                    False,
                )
                for d in inv.devices
            ),
        }
    )
    store3.calls.clear()
    p3.validate_now = lambda: none_qualified
    expect_lease_refused(
        "F15",
        p3.provision_now(lp.ComputeRequest("job-1", GIB)),
        "provision",
        "no_device_with_capacity",
    )
    check(
        "F15", "an inventory with no qualified device never reaches the store", store3.calls == []
    )
    for bad_state in (
        "Released",
        " released",
        "RELEASED",
        "released ",
        "active ",
        "Active",
        "",
        "paused",
    ):
        store3.release_result = (
            lease_row(state=bad_state, released_at="2026-12-01T11:00:00+00:00"),
            False,
        )
        expect_lease_refused(
            f"F15.t{bad_state!r}", p3.terminate_now(LEASE_A), "terminate", "lease_not_found"
        )
        store3.get_result = lease_row(state=bad_state)
        try:
            p3.get_status_now(LEASE_A)
            check("F15", f"a stored state {bad_state!r} is a store fault, not a status", False)
        except KeyError:
            check("F15", f"a stored state {bad_state!r} is a store fault, not a status", True)

    # F14 the worker entry
    from workers.training import __main__ as entry

    org = "1a1a1a1a-2b2b-4c3c-8d4d-5e5e5e5e5e5e"
    env = {"SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(root), "SOVRA_TRAINING_WORK_DIR": str(work)}
    estore = FakeLeaseStore()

    def run(
        *argv: str, e: dict[str, str] | None = None, h: Any = None, s: Any = None
    ) -> tuple[int, str]:
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = entry.main(
                list(argv),
                e if e is not None else env,
                h if h is not None else host_for(real_work),
                s,
            )
        return code, out.getvalue()

    entry.probe_from_environment = lambda _env: (
        t5.Store()
    )  # the S3 endpoint; the GPU/lease path is real
    base = (
        "device-lease",
        "provision",
        "--organization-id",
        org,
        "--holder-ref",
        "job-1",
        "--min-vram-gb",
        "10",
        "--min-free-storage-gb",
        "10",
    )
    code, out = run(*base, s=estore)
    check(
        "F14",
        f"provision exits 0 and prints the lease (exit {code})",
        code == 0 and json.loads(out)["status"] == "LEASED",
    )
    check("F14", "the entry asked for 10 GiB", estore.calls and estore.calls[0][1][1] == 10 * GIB)
    estore.acquire_result = lp.LeaseStoreRefused("device_busy")
    code, out = run(*base, s=estore)
    check(
        "F14",
        "a refusal exits 3 with its code",
        code == 3 and json.loads(out)["code"] == "device_busy",
    )
    h2 = host_for(real_work)
    del h2.commands["nvidia-smi"]
    code, out = run(*base, h=h2, s=FakeLeaseStore())
    check(
        "F14",
        "a BLOCKED machine exits 3 with BLOCKED",
        code == 3 and json.loads(out)["status"] == "BLOCKED",
    )
    code, out = run(
        "device-lease", "status", "--organization-id", org, "--lease-id", LEASE_A, s=estore
    )
    check("F14", "status exits 0", code == 0 and json.loads(out)["status"] == "STATUS")
    code, out = run(
        "device-lease", "terminate", "--organization-id", org, "--lease-id", LEASE_A, s=estore
    )
    check("F14", "terminate exits 0", code == 0 and json.loads(out)["status"] == "TERMINATED")
    code, out = run(
        "device-lease", "terminate", "--organization-id", org, "--lease-id", "nope", s=estore
    )
    check(
        "F14",
        "a bad lease id exits 3 invalid_request",
        code == 3 and json.loads(out)["code"] == "invalid_request",
    )
    code, _ = run(
        "device-lease", "status", "--organization-id", "not-a-uuid", "--lease-id", LEASE_A, s=estore
    )
    check("F14", "a bad organization id is a usage error (2)", code == 2)
    code, _ = run(
        "device-lease", "status", "--organization-id", org.upper(), "--lease-id", LEASE_A, s=estore
    )
    check("F14", "a non-canonical organization id is a usage error (2)", code == 2)
    code, _ = run("device-lease", "status", "--organization-id", org, "--lease-id", LEASE_A, e={})
    check(
        "F14",
        "no store and no SOVRA_DATABASE_URL is a usage error (2), never a fake lease",
        code == 2,
    )
    code, _ = run("device-lease", "provision", "--organization-id", org)
    check("F14", "missing arguments are a usage error (2)", code == 2)


def main() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(os.path.realpath(raw))
        part_a_paths(tmp)
        part_b_provider(tmp)
        part_c_contract(tmp)
        part_d_isolation()
        part_e_real(tmp)
        part_f_lease(tmp)
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
