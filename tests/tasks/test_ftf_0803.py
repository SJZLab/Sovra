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
   and every refusal code come back unchanged; `get_status` never probes the GPU and works with a
   dead driver; `terminate` (FTF-0802-F1) is kill-and-verify-then-release: it refuses a wrong holder
   (`lease_holder_mismatch`) or epoch (`stale_epoch`) before touching anything, is BLOCKED with its
   own code for every step it cannot verify (no trainer store, unreadable nvidia-smi, device not on
   this host, trainer not verified gone, no trainer and not past expiry, device still in use) and
   never releases then, and releases last, bound to the holder and epoch, only once the device is
   verified free (nvidia-smi is a scripted HostAccess here, per CLAUDE.md "GPU evidence until
   release"); a store that claims success without a released lease is not believed;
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
from collections.abc import Callable, Mapping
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

# Default-deny compose isolation (Control-plane ruling, round 3): every compose file in the
# repository, every service it may define, every key a product service may use and every mount
# it may have are enumerated below. Anything not listed is a violation, so no path arithmetic,
# variable or relative form can slip through a pattern.
MAIN_COMPOSE = "infra/docker/docker-compose.yml"
ARGILLA_COMPOSE = "infra/docker/argilla/docker-compose.yml"
# rel path -> (Compose project name, exact service set, product services in it)
ALLOWED_COMPOSE_FILES: dict[str, tuple[str, frozenset[str], frozenset[str]]] = {
    MAIN_COMPOSE: (
        "sovra-local-stack",
        frozenset({"postgres", "temporal", "s3", "api"}),
        frozenset({"api"}),
    ),
    ARGILLA_COMPOSE: (
        "sovra-argilla",
        frozenset({"opensearch", "redis", "argilla-postgres", "argilla-server", "argilla-worker"}),
        frozenset(),
    ),
}
PRODUCT_KEYS = frozenset(
    {
        "image",
        "build",
        "working_dir",
        "user",
        "volumes",
        "command",
        "environment",
        "ports",
        "depends_on",
        "networks",
        "healthcheck",
        "restart",
        "expose",
    }
)
# (file, service) -> the only mounts it may have: (type, source, target, read_only). Every
# service is covered, infrastructure included. The raw form is the literal written in the file;
# in the resolved form (what `docker compose config` prints) a bind source is relative to the
# repository root and made absolute before comparing.
Mount = tuple[str, str, str, bool]
ALLOWED_MOUNTS_RAW: dict[tuple[str, str], tuple[Mount, ...]] = {
    ("infra/docker/docker-compose.yml", "postgres"): (
        ("volume", "postgres_data", "/var/lib/postgresql/data", False),
    ),
    ("infra/docker/docker-compose.yml", "s3"): (
        ("volume", "s3_data", "/data", False),
        ("bind", "./seaweedfs-s3-identity.json", "/etc/seaweedfs/s3-identity.json", True),
    ),
    ("infra/docker/docker-compose.yml", "api"): (
        ("bind", "../../apps/api", "/app/apps/api", True),
    ),
}
ALLOWED_MOUNTS_RESOLVED: dict[tuple[str, str], tuple[Mount, ...]] = {
    ("infra/docker/docker-compose.yml", "postgres"): (
        ("volume", "postgres_data", "/var/lib/postgresql/data", False),
    ),
    ("infra/docker/docker-compose.yml", "s3"): (
        ("volume", "s3_data", "/data", False),
        (
            "bind",
            "infra/docker/seaweedfs-s3-identity.json",
            "/etc/seaweedfs/s3-identity.json",
            True,
        ),
    ),
    ("infra/docker/docker-compose.yml", "api"): (("bind", "apps/api", "/app/apps/api", True),),
}
_ANY = object()
# file -> its only top-level keys and their exact values (_ANY: checked elsewhere or inert data).
ALLOWED_TOP_RAW: dict[str, dict[str, object]] = {
    "infra/docker/docker-compose.yml": {
        "name": "sovra-local-stack",
        "services": _ANY,
        "volumes": {"postgres_data": None, "s3_data": None},
    },
    "infra/docker/argilla/docker-compose.yml": {
        "name": "sovra-argilla",
        "services": _ANY,
        "x-argilla-env": _ANY,
    },
}


def _allowed_top(rel: str, resolved: bool) -> dict[str, object]:
    top = dict(ALLOWED_TOP_RAW[rel])
    if resolved and rel == INTERNAL_COMPOSE:
        project = top["name"]
        top["networks"] = INTERNAL_TOP_RESOLVED_NETWORKS
        top["secrets"] = INTERNAL_TOP_RESOLVED_SECRETS
        top["volumes"] = {k: {"name": f"{project}_{k}"} for k in INTERNAL_TOP_VOLUMES}
    elif resolved:
        project = top["name"]
        top["networks"] = {"default": {"name": f"{project}_default", "ipam": {}}}
        if isinstance(top.get("volumes"), dict):
            top["volumes"] = {k: {"name": f"{project}_{k}"} for k in top["volumes"]}
    return top


# service -> its only allowed build {context, dockerfile}; no product service builds today.
ALLOWED_BUILDS: dict[str, dict[str, str]] = {}
_PRODUCT_USER = re.compile(r"^[1-9][0-9]*:[1-9][0-9]*$")
# Keys no service may use, product or not: every service shares the product's network.
# (file, infrastructure service) -> its only allowed keys (default-deny, like PRODUCT_KEYS).
# `networks` may only be the default network (checked like a product service's).
INFRA_KEYS: dict[tuple[str, str], frozenset[str]] = {
    ("infra/docker/docker-compose.yml", "postgres"): frozenset(
        {"image", "environment", "healthcheck", "ports", "volumes", "networks"}
    ),
    ("infra/docker/docker-compose.yml", "temporal"): frozenset(
        {"image", "environment", "ports", "depends_on", "networks"}
    ),
    ("infra/docker/docker-compose.yml", "s3"): frozenset(
        {"image", "command", "ports", "volumes", "networks"}
    ),
    ("infra/docker/argilla/docker-compose.yml", "opensearch"): frozenset(
        {"image", "environment", "healthcheck", "networks"}
    ),
    ("infra/docker/argilla/docker-compose.yml", "redis"): frozenset(
        {"image", "healthcheck", "networks"}
    ),
    ("infra/docker/argilla/docker-compose.yml", "argilla-postgres"): frozenset(
        {"image", "environment", "healthcheck", "networks"}
    ),
    ("infra/docker/argilla/docker-compose.yml", "argilla-server"): frozenset(
        {"image", "container_name", "depends_on", "environment", "healthcheck", "ports", "networks"}
    ),
    ("infra/docker/argilla/docker-compose.yml", "argilla-worker"): frozenset(
        {"image", "command", "depends_on", "environment", "networks"}
    ),
}
# FTF-R008 (Control-plane ruling, 2026-12-02): the internal compact placement. Same default-deny
# rules, extended for THIS file only and by exact enumeration: each service joins exactly its listed
# networks (no default network, so a service with no `networks` key is RED) and every top-level
# network is exactly `{internal: true}`; `network_mode` is allowed only as "none", only on the three
# certificate one-shots, which then have no networks, ports or expose. No product service in P1a.
INTERNAL_COMPOSE = "infra/internal/compose.yaml"
INTERNAL_SERVICES = frozenset(
    {
        "postgres",
        "seaweedfs-tls",
        "seaweedfs-mlflow",
        "seaweedfs-factory",
        "openbao",
        "mlflow-bucket",
        "mlflow",
        "redis",
        "opensearch-tls-volume",
        "opensearch",
        "argilla-server",
        "argilla-worker",
        "temporal-tls",
        "temporal-schema",
        "temporal",
    }
)
INTERNAL_MOUNTS_RAW: dict[tuple[str, str], tuple[Mount, ...]] = {
    (INTERNAL_COMPOSE, "postgres"): (
        ("bind", "./postgres/pg_hba.conf", "/etc/sovra/pg_hba.conf", True),
        (
            "bind",
            "./postgres/init-databases.sh",
            "/docker-entrypoint-initdb.d/10-databases.sh",
            True,
        ),
        ("volume", "postgres_data", "/var/lib/postgresql/data", False),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-tls"): (
        ("bind", "./seaweedfs/tls.sh", "/etc/sovra/tls.sh", True),
        ("volume", "seaweedfs_tls", "/tls", False),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): (
        ("bind", "./seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "seaweedfs_mlflow_data", "/data", False),
        ("volume", "seaweedfs_tls", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): (
        ("bind", "./seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "seaweedfs_factory_data", "/data", False),
        ("volume", "seaweedfs_tls", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "openbao"): (("volume", "openbao_data", "/openbao/data", False),),
    (INTERNAL_COMPOSE, "redis"): (("bind", "./redis/start.sh", "/etc/sovra/start.sh", True),),
    (INTERNAL_COMPOSE, "opensearch-tls-volume"): (
        ("volume", "opensearch_tls", "/usr/share/opensearch/config/sovra-tls", False),
        ("volume", "opensearch_ca", "/usr/share/opensearch/config/sovra-ca", False),
    ),
    (INTERNAL_COMPOSE, "opensearch"): (
        ("bind", "./opensearch/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_tls", "/usr/share/opensearch/config/sovra-tls", False),
        ("volume", "opensearch_ca", "/usr/share/opensearch/config/sovra-ca", False),
        ("volume", "opensearch_data", "/usr/share/opensearch/data", False),
    ),
    (INTERNAL_COMPOSE, "argilla-server"): (
        ("bind", "./argilla/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_ca", "/etc/sovra/opensearch-ca", True),
    ),
    (INTERNAL_COMPOSE, "argilla-worker"): (
        ("bind", "./argilla/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_ca", "/etc/sovra/opensearch-ca", True),
    ),
    (INTERNAL_COMPOSE, "temporal-tls"): (
        ("bind", "./temporal/tls.sh", "/etc/sovra/tls.sh", True),
        ("volume", "temporal_tls_server", "/tls/server", False),
        ("volume", "temporal_tls_factory", "/tls/factory", False),
    ),
    (INTERNAL_COMPOSE, "temporal-schema"): (
        ("bind", "./temporal/schema.sh", "/etc/sovra/schema.sh", True),
    ),
    (INTERNAL_COMPOSE, "temporal"): (
        ("bind", "./temporal/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "temporal_tls_server", "/etc/sovra/temporal-tls", True),
    ),
}
INTERNAL_MOUNTS_RESOLVED: dict[tuple[str, str], tuple[Mount, ...]] = {
    (INTERNAL_COMPOSE, "argilla-server"): (
        ("bind", "infra/internal/argilla/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_ca", "/etc/sovra/opensearch-ca", True),
    ),
    (INTERNAL_COMPOSE, "argilla-worker"): (
        ("bind", "infra/internal/argilla/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_ca", "/etc/sovra/opensearch-ca", True),
    ),
    (INTERNAL_COMPOSE, "openbao"): (("volume", "openbao_data", "/openbao/data", False),),
    (INTERNAL_COMPOSE, "opensearch"): (
        ("bind", "infra/internal/opensearch/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_tls", "/usr/share/opensearch/config/sovra-tls", False),
        ("volume", "opensearch_ca", "/usr/share/opensearch/config/sovra-ca", False),
        ("volume", "opensearch_data", "/usr/share/opensearch/data", False),
    ),
    (INTERNAL_COMPOSE, "opensearch-tls-volume"): (
        ("volume", "opensearch_tls", "/usr/share/opensearch/config/sovra-tls", False),
        ("volume", "opensearch_ca", "/usr/share/opensearch/config/sovra-ca", False),
    ),
    (INTERNAL_COMPOSE, "postgres"): (
        ("bind", "infra/internal/postgres/pg_hba.conf", "/etc/sovra/pg_hba.conf", True),
        (
            "bind",
            "infra/internal/postgres/init-databases.sh",
            "/docker-entrypoint-initdb.d/10-databases.sh",
            True,
        ),
        ("volume", "postgres_data", "/var/lib/postgresql/data", False),
    ),
    (INTERNAL_COMPOSE, "redis"): (
        ("bind", "infra/internal/redis/start.sh", "/etc/sovra/start.sh", True),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): (
        ("bind", "infra/internal/seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "seaweedfs_factory_data", "/data", False),
        ("volume", "seaweedfs_tls", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): (
        ("bind", "infra/internal/seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "seaweedfs_mlflow_data", "/data", False),
        ("volume", "seaweedfs_tls", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-tls"): (
        ("bind", "infra/internal/seaweedfs/tls.sh", "/etc/sovra/tls.sh", True),
        ("volume", "seaweedfs_tls", "/tls", False),
    ),
    (INTERNAL_COMPOSE, "temporal"): (
        ("bind", "infra/internal/temporal/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "temporal_tls_server", "/etc/sovra/temporal-tls", True),
    ),
    (INTERNAL_COMPOSE, "temporal-schema"): (
        ("bind", "infra/internal/temporal/schema.sh", "/etc/sovra/schema.sh", True),
    ),
    (INTERNAL_COMPOSE, "temporal-tls"): (
        ("bind", "infra/internal/temporal/tls.sh", "/etc/sovra/tls.sh", True),
        ("volume", "temporal_tls_server", "/tls/server", False),
        ("volume", "temporal_tls_factory", "/tls/factory", False),
    ),
}
INTERNAL_KEYS: dict[tuple[str, str], frozenset[str]] = {
    (INTERNAL_COMPOSE, "postgres"): frozenset(
        {"healthcheck", "volumes", "environment", "secrets", "networks", "command", "image"}
    ),
    (INTERNAL_COMPOSE, "seaweedfs-tls"): frozenset(
        {"volumes", "tmpfs", "user", "restart", "entrypoint", "network_mode", "image"}
    ),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): frozenset(
        {
            "healthcheck",
            "volumes",
            "depends_on",
            "secrets",
            "entrypoint",
            "networks",
            "command",
            "image",
        }
    ),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): frozenset(
        {
            "healthcheck",
            "volumes",
            "depends_on",
            "secrets",
            "entrypoint",
            "networks",
            "command",
            "image",
        }
    ),
    (INTERNAL_COMPOSE, "openbao"): frozenset({"healthcheck", "build", "networks", "volumes"}),
    (INTERNAL_COMPOSE, "mlflow-bucket"): frozenset(
        {"depends_on", "secrets", "entrypoint", "restart", "networks", "build"}
    ),
    (INTERNAL_COMPOSE, "mlflow"): frozenset(
        {"healthcheck", "depends_on", "secrets", "networks", "build"}
    ),
    (INTERNAL_COMPOSE, "redis"): frozenset(
        {"healthcheck", "volumes", "secrets", "entrypoint", "networks", "image"}
    ),
    (INTERNAL_COMPOSE, "opensearch-tls-volume"): frozenset(
        {"volumes", "user", "restart", "entrypoint", "network_mode", "image"}
    ),
    (INTERNAL_COMPOSE, "opensearch"): frozenset(
        {
            "healthcheck",
            "volumes",
            "depends_on",
            "secrets",
            "entrypoint",
            "networks",
            "environment",
            "image",
        }
    ),
    (INTERNAL_COMPOSE, "argilla-server"): frozenset(
        {
            "healthcheck",
            "volumes",
            "depends_on",
            "secrets",
            "entrypoint",
            "networks",
            "command",
            "image",
        }
    ),
    (INTERNAL_COMPOSE, "argilla-worker"): frozenset(
        {"volumes", "depends_on", "secrets", "entrypoint", "networks", "command", "image"}
    ),
    (INTERNAL_COMPOSE, "temporal-tls"): frozenset(
        {"volumes", "tmpfs", "user", "restart", "entrypoint", "network_mode", "image"}
    ),
    (INTERNAL_COMPOSE, "temporal-schema"): frozenset(
        {"volumes", "depends_on", "secrets", "restart", "entrypoint", "networks", "image"}
    ),
    (INTERNAL_COMPOSE, "temporal"): frozenset(
        {"healthcheck", "volumes", "depends_on", "secrets", "entrypoint", "networks", "image"}
    ),
}
# (file, service) -> its exact set of networks (every one `internal: true`, see below)
INTERNAL_SERVICE_NETWORKS: dict[tuple[str, str], frozenset[str]] = {
    (INTERNAL_COMPOSE, "postgres"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "openbao"): frozenset({"secrets"}),
    (INTERNAL_COMPOSE, "mlflow-bucket"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "mlflow"): frozenset({"control", "data"}),
    (INTERNAL_COMPOSE, "redis"): frozenset({"review"}),
    (INTERNAL_COMPOSE, "opensearch"): frozenset({"review"}),
    (INTERNAL_COMPOSE, "argilla-server"): frozenset({"review", "control", "data"}),
    (INTERNAL_COMPOSE, "argilla-worker"): frozenset({"review", "data"}),
    (INTERNAL_COMPOSE, "temporal-schema"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "temporal"): frozenset({"control", "data"}),
}
NETWORK_MODE_NONE = frozenset(
    {
        (INTERNAL_COMPOSE, "seaweedfs-tls"),
        (INTERNAL_COMPOSE, "opensearch-tls-volume"),
        (INTERNAL_COMPOSE, "temporal-tls"),
    }
)
INTERNAL_TOP_NETWORKS = {
    "data": {"internal": True},
    "control": {"internal": True},
    "review": {"internal": True},
    "secrets": {"internal": True},
}
INTERNAL_TOP_VOLUMES = {
    "postgres_data": None,
    "seaweedfs_mlflow_data": None,
    "seaweedfs_factory_data": None,
    "seaweedfs_tls": None,
    "openbao_data": None,
    "opensearch_tls": None,
    "opensearch_ca": None,
    "opensearch_data": None,
    "temporal_tls_server": None,
    "temporal_tls_factory": None,
}
INTERNAL_TOP_SECRETS = {
    "sovra_db_superuser": {"environment": "SOVRA_DB_SUPERUSER_PASSWORD"},
    "sovra_db_factory_migrate": {"environment": "SOVRA_DB_FACTORY_MIGRATE_PASSWORD"},
    "sovra_db_factory_app": {"environment": "SOVRA_DB_FACTORY_APP_PASSWORD"},
    "sovra_db_temporal": {"environment": "SOVRA_DB_TEMPORAL_PASSWORD"},
    "sovra_db_mlflow": {"environment": "SOVRA_DB_MLFLOW_PASSWORD"},
    "sovra_db_argilla": {"environment": "SOVRA_DB_ARGILLA_PASSWORD"},
    "sovra_s3_mlflow_access_key": {"environment": "SOVRA_S3_MLFLOW_ACCESS_KEY"},
    "sovra_s3_mlflow_secret_key": {"environment": "SOVRA_S3_MLFLOW_SECRET_KEY"},
    "sovra_s3_factory_access_key": {"environment": "SOVRA_S3_FACTORY_ACCESS_KEY"},
    "sovra_s3_factory_secret_key": {"environment": "SOVRA_S3_FACTORY_SECRET_KEY"},
    "sovra_mlflow_admin_password": {"environment": "SOVRA_MLFLOW_ADMIN_PASSWORD"},
    "sovra_mlflow_flask_secret_key": {"environment": "SOVRA_MLFLOW_FLASK_SECRET_KEY"},
    "sovra_redis_argilla": {"environment": "SOVRA_REDIS_ARGILLA_PASSWORD"},
    "sovra_opensearch_admin": {"environment": "SOVRA_OPENSEARCH_ADMIN_PASSWORD"},
    "sovra_opensearch_argilla": {"environment": "SOVRA_OPENSEARCH_ARGILLA_PASSWORD"},
    "sovra_argilla_auth_secret_key": {"environment": "SOVRA_ARGILLA_AUTH_SECRET_KEY"},
    "sovra_argilla_owner_password": {"environment": "SOVRA_ARGILLA_OWNER_PASSWORD"},
    "sovra_argilla_owner_api_key": {"environment": "SOVRA_ARGILLA_OWNER_API_KEY"},
}
INTERNAL_POSTGRES_IMAGE = (
    "postgres@sha256:075f7ba66bc9b3ce7d6b8b635208ff61cd7cf1a67d71ec530eec5d7ae0cbe571"
)

INTERNAL_TOP_RESOLVED_NETWORKS = {
    n: {"name": f"sovra-internal_{n}", "ipam": {}, "internal": True} for n in INTERNAL_TOP_NETWORKS
}
INTERNAL_TOP_RESOLVED_SECRETS = {
    k: {"name": f"sovra-internal_{k}", **v} for k, v in INTERNAL_TOP_SECRETS.items()
}
ALLOWED_COMPOSE_FILES[INTERNAL_COMPOSE] = ("sovra-internal", INTERNAL_SERVICES, frozenset())
ALLOWED_MOUNTS_RAW.update(INTERNAL_MOUNTS_RAW)
ALLOWED_MOUNTS_RESOLVED.update(INTERNAL_MOUNTS_RESOLVED)
INFRA_KEYS.update(INTERNAL_KEYS)
ALLOWED_TOP_RAW[INTERNAL_COMPOSE] = {
    "name": "sovra-internal",
    "x-postgres-image": INTERNAL_POSTGRES_IMAGE,
    "services": _ANY,
    "networks": INTERNAL_TOP_NETWORKS,
    "volumes": INTERNAL_TOP_VOLUMES,
    "secrets": INTERNAL_TOP_SECRETS,
}
# files whose services are held to INTERNAL_SERVICE_NETWORKS instead of the default network
ENUMERATED_NETWORK_FILES = frozenset({INTERNAL_COMPOSE})
# The only interpolation an infrastructure service may use: a REQUIRED variable (`${NAME:?msg}`,
# no default) inside an `environment` value, which is how the Argilla secrets are supplied.
_REQUIRED_VAR = re.compile(r"\$\{[A-Z][A-Z0-9_]*:\?[^}$]*\}")
INFRA_FORBIDDEN_KEYS = frozenset(
    {
        "privileged",
        "cap_add",
        "devices",
        "security_opt",
        "pid",
        "ipc",
        "network_mode",
        "userns_mode",
        "uts",
        "cgroup",
        "cgroup_parent",
        "volumes_from",
        "runtime",
        "gpus",
        "extends",
    }
)
# Placeholder values ONLY so `docker compose config` can render the Argilla file, whose secrets
# are required variables; nothing is started and the values never reach a service.
RESOLVE_ENV = {
    "ARGILLA_DB_PASSWORD": "resolved-config-check",
    "ARGILLA_OWNER_API_KEY": "resolved-config-check",
    "ARGILLA_AUTH_SECRET_KEY": "resolved-config-check",
    "ARGILLA_OWNER_PASSWORD": "resolved-config-check",
}
GPU_MODULES = (
    "local_nvidia_provider",
    "nvidia_environment_validation",
    "object_store_probe",
    "workers.training.__main__",
)


def _present(svc: dict[str, Any]) -> dict[str, Any]:
    """Keys with a value (`docker compose config` prints some keys as null)."""
    return {k: v for k, v in svc.items() if v is not None}


def _mount(volume: object) -> Mount | None:
    """(type, source, target, read_only) of a mount in short or long syntax; None for any other
    shape, which therefore can never equal an allowed mount."""
    if isinstance(volume, str):
        parts = volume.split(":")
        if len(parts) == 3 and parts[2] in ("ro", "rw"):
            source, target, read_only = parts[0], parts[1], parts[2] == "ro"
        elif len(parts) == 2:
            source, target, read_only = parts[0], parts[1], False
        else:
            return None
        kind = "bind" if source.startswith((".", "/", "~")) else "volume"
        return (kind, source, target, read_only)
    if isinstance(volume, dict):
        if not set(_present(volume)) <= {"type", "source", "target", "read_only", "bind", "volume"}:
            return None
        # older Compose prints a short-syntax bind's default `create_host_path: true`; any other
        # bind or volume option (propagation, selinux, nocopy, subpath) is refused
        if volume.get("bind") not in (None, {}, {"create_host_path": True}) or volume.get(
            "volume"
        ) not in (None, {}):
            return None
        d_kind, d_source, d_target = volume.get("type"), volume.get("source"), volume.get("target")
        read_only = volume.get("read_only", False)
        if (
            d_kind in ("bind", "volume")
            and isinstance(d_source, str)
            and isinstance(d_target, str)
            and type(read_only) is bool
        ):
            return (str(d_kind), d_source, d_target, read_only)
    return None


def _allowed_mounts(rel: str, name: str, resolved: bool, repo: Path) -> tuple[Mount, ...]:
    if not resolved:
        return ALLOWED_MOUNTS_RAW.get((rel, name), ())
    return tuple(
        (kind, str(repo / src) if kind == "bind" else src, tgt, ro)
        for kind, src, tgt, ro in ALLOWED_MOUNTS_RESOLVED.get((rel, name), ())
    )


def _socket_or_host_docker(text: str) -> bool:
    return "docker.sock" in text or "DOCKER_HOST" in text


def service_violations(
    name: str, svc: object, *, product: bool, resolved: bool, repo: Path, rel: str = MAIN_COMPOSE
) -> list[str]:
    if not isinstance(svc, dict):
        return [f"{name}: not a mapping"]
    keys = _present(svc)
    text = json.dumps(svc, sort_keys=True)
    found: list[str] = []
    if _socket_or_host_docker(text):
        found.append(f"{name}: names the Docker socket or DOCKER_HOST")
    allowed = _allowed_mounts(rel, name, resolved, repo)
    for volume in keys.get("volumes") or []:
        if _mount(volume) not in allowed:
            found.append(f"{name}: mount {json.dumps(volume)} is not an allowed mount")
    if not product:
        forbidden = INFRA_FORBIDDEN_KEYS & set(keys)
        if (rel, name) in NETWORK_MODE_NONE and keys.get("network_mode") == "none":
            # the one exception (ruling 2026-12-02): no network at all, nothing reachable
            forbidden -= {"network_mode"}
            found.extend(
                f"{name}: network_mode none with {k}"
                for k in ("networks", "ports", "expose")
                if k in keys
            )
        found.extend(f"{name}: forbidden key {k}" for k in sorted(forbidden))
        allowed_keys = INFRA_KEYS.get((rel, name), frozenset())
        found.extend(f"{name}: key {k} is not allowed" for k in sorted(set(keys) - allowed_keys))
        if not resolved:
            outside_env = json.dumps({k: v for k, v in keys.items() if k != "environment"})
            env_text = _REQUIRED_VAR.sub("", json.dumps(keys.get("environment")))
            if "$" in outside_env or "$" in env_text:
                found.append(f"{name}: variable interpolation other than a required env variable")
        networks = keys.get("networks")
        if rel in ENUMERATED_NETWORK_FILES:
            if (rel, name) not in NETWORK_MODE_NONE:
                names = (
                    frozenset(networks)
                    if isinstance(networks, list)
                    or (isinstance(networks, dict) and all(v is None for v in networks.values()))
                    else None
                )
                expected = INTERNAL_SERVICE_NETWORKS.get((rel, name))
                if names is None or expected is None or names != expected:
                    found.append(f"{name}: networks {networks!r} are not exactly {expected!r}")
        elif networks is not None and networks not in ({"default": None}, ["default"]):
            found.append(f"{name}: networks {networks!r} is not the default network")
        return found
    if not resolved and "$" in text:
        found.append(f"{name}: variable interpolation in the service definition")
    found.extend(f"{name}: key {k} is not allowed" for k in sorted(set(keys) - PRODUCT_KEYS))
    user = keys.get("user")
    if not isinstance(user, str) or _PRODUCT_USER.match(user) is None:
        found.append(f"{name}: user {user!r} is not a literal non-zero uid:gid")
    if "build" in keys and keys["build"] != ALLOWED_BUILDS.get(name):
        found.append(f"{name}: build {keys['build']!r} is not an allowed build")
    networks = keys.get("networks")
    if networks is not None and networks not in ({"default": None}, ["default"]):
        found.append(f"{name}: networks {networks!r} is not the default network")
    return found


def compose_violations(
    compose: object, rel: str = MAIN_COMPOSE, repo: Path = ROOT, *, resolved: bool = False
) -> list[str]:
    """Violations of one compose document against its allow-list entry."""
    if rel not in ALLOWED_COMPOSE_FILES:
        return [f"{rel}: compose file not in the allow-list"]
    if not isinstance(compose, dict):
        return [f"{rel}: not a mapping"]
    _project, services_allowed, products = ALLOWED_COMPOSE_FILES[rel]
    found: list[str] = []
    top = _allowed_top(rel, resolved)
    for key in sorted(set(compose) - set(top)):
        found.append(f"{rel}: top-level key {key} is not allowed")
    for key, expected in top.items():
        if expected is not _ANY and compose.get(key) != expected:
            found.append(f"{rel}: top-level {key} {compose.get(key)!r} is not {expected!r}")
    if "docker.sock" in json.dumps(compose) or "DOCKER_HOST" in json.dumps(compose):
        found.append(f"{rel}: names the Docker socket or DOCKER_HOST")
    services = compose.get("services") or {}
    if set(services) != services_allowed:
        found.append(
            f"{rel}: services {sorted(services)} are not exactly {sorted(services_allowed)}"
        )
    for name, svc in services.items():
        found.extend(
            f"{rel}: {v}"
            for v in service_violations(
                name, svc, product=name in products, resolved=resolved, repo=repo, rel=rel
            )
        )
    return found


def _repository_files(repo: Path) -> list[Path]:
    """Every file Git would see (tracked or untracked, not ignored); every file of a plain copy."""
    if (repo / ".git").exists():
        done = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            check=True,
        )
        return [repo / n for n in done.stdout.decode().split("\0") if n]
    return [p for p in repo.rglob("*") if p.is_file()]


def _documents(path: Path) -> list[object]:
    try:
        text = path.read_text(errors="replace")
        if path.suffix == ".json":
            return [json.loads(text)]
        return list(yaml.safe_load_all(text))
    except (ValueError, yaml.YAMLError):
        return []  # Compose cannot load what does not parse


def _compose_shaped(doc: object) -> bool:
    """A top-level `services` key, or an `include` that names compose files (a tsconfig
    `include` of source globs is not one)."""
    if not isinstance(doc, dict):
        return False
    if "services" in doc:
        return True
    include = doc.get("include")
    if include is None or "include" not in doc:
        return False
    items = include if isinstance(include, list) else [include]
    return any(
        not isinstance(i, str) or i.endswith((".yml", ".yaml", ".json")) or "compose" in i
        for i in items
    )


def compose_shaped_files(repo: Path) -> list[str]:
    """Every YAML/JSON file in the repository with a top-level `services` or `include` key in
    any document, whatever its name or syntax (quoted keys and flow style included)."""
    out: list[str] = []
    for path in _repository_files(repo):
        if path.suffix not in (".yml", ".yaml", ".json") or not path.is_file():
            continue
        if any(_compose_shaped(d) for d in _documents(path)):
            out.append(path.relative_to(repo).as_posix())
    return sorted(out)


_COMPOSE_ENV = re.compile(r"(?m)^\s*(export\s+)?COMPOSE_[A-Z_]*\s*=")
_COMPOSE_F = re.compile(r"compose\b[^\n]*?\s(?:-f|--file)[ =]+(\S+)")


def compose_redirect_violations(repo: Path) -> list[str]:
    """Ways to make Compose load something other than the allowed files: a COMPOSE_* variable in
    any env file, any env file next to a compose file, or `docker compose -f` naming another file."""
    found: list[str] = []
    for path in _repository_files(repo):
        rel = path.relative_to(repo).as_posix()
        if not path.is_file():
            continue
        if ".env" in path.name:
            text = path.read_text(errors="replace")
            if _COMPOSE_ENV.search(text):
                found.append(f"{rel}: sets a COMPOSE_* variable")
            if rel.startswith("infra/"):
                found.append(f"{rel}: env file beside the compose files")
        if rel.startswith((".github/", "scripts/", "infra/", "tools/")) and path.suffix in (
            ".yml",
            ".yaml",
            ".sh",
            ".py",
            ".md",
            "",
        ):
            for target in _COMPOSE_F.findall(path.read_text(errors="replace")):
                cleaned = target.strip("\"'")
                if cleaned not in ALLOWED_COMPOSE_FILES:
                    found.append(f"{rel}: docker compose -f {cleaned} is not an allowed file")
    return found


def repository_violations(repo: Path) -> list[str]:
    found: list[str] = []
    shaped = compose_shaped_files(repo)
    found.extend(
        f"{rel}: compose file not in the allow-list"
        for rel in shaped
        if rel not in ALLOWED_COMPOSE_FILES
    )
    found.extend(compose_redirect_violations(repo))
    for rel in ALLOWED_COMPOSE_FILES:
        path = repo / rel
        if not path.is_file():
            found.append(f"{rel}: allowed compose file is missing")
            continue
        found.extend(compose_violations(yaml.safe_load(path.read_text()), rel, repo))
    return found


def missing_compose_outcome(env: Mapping[str, str]) -> str:
    """Without docker compose the resolved check cannot run: a FAILURE in CI (which must run
    it), a loud warning elsewhere."""
    return "fail" if env.get("CI") == "true" else "warn"


def docker_compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    done = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, text=True, timeout=60, check=False
    )
    return done.returncode == 0


def resolved_violations(repo: Path) -> list[str]:
    """The same allow-list applied to what Compose itself resolves for each allowed file."""
    found: list[str] = []
    env = {**os.environ, **RESOLVE_ENV}
    for rel in ALLOWED_COMPOSE_FILES:
        done = subprocess.run(
            ["docker", "compose", "-f", str(repo / rel), "config", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=env,
        )
        if done.returncode != 0:
            found.append(f"{rel}: docker compose config failed: {done.stderr.strip()[:300]}")
            continue
        found.extend(
            f"resolved {v}"
            for v in compose_violations(json.loads(done.stdout), rel, repo, resolved=True)
        )
    return found


def part_d_isolation() -> None:
    compose = yaml.safe_load(COMPOSE_PATH.read_text())
    check(
        "D1",
        f"compose services isolated: {compose_violations(compose)}",
        compose_violations(compose) == [],
    )
    check(
        "D2",
        "the api service runs as a literal non-zero uid:gid",
        _PRODUCT_USER.match(str(compose["services"]["api"].get("user"))) is not None,
    )

    def api_red(tag: str, mutate: Any) -> None:
        faulty = copy.deepcopy(compose)
        mutate(faulty)
        got = compose_violations(faulty)
        check(tag, f"injected fault turns the checker RED (got {got})", got != [])

    api_faults: list[tuple[str, Any]] = [
        ("D3", lambda s: s["volumes"].append("/var/run/docker.sock:/var/run/docker.sock")),
        ("D4", lambda s: s.update(privileged=True)),
        ("D5", lambda s: s.update(user="0:0")),
        ("D6", lambda s: s.pop("user")),
        ("D7", lambda s: s.update(cap_add=["SYS_ADMIN"])),
        ("D8", lambda s: s.update(devices=["/dev/nvidia0:/dev/nvidia0"])),
        ("D9", lambda s: s.update(pid="host")),
        ("D10", lambda s: s.update(network_mode="host")),
        ("D11", lambda s: s.update(runtime="nvidia")),
        ("D12", lambda s: s.update(environment={"DOCKER_HOST": "unix:///var/run/docker.sock"})),
        ("D13", lambda s: s.update(user="root")),
        ("D14", lambda s: s["volumes"].append("/:/host")),
        (
            "D15",
            lambda s: s.update(
                deploy={"resources": {"reservations": {"devices": [{"capabilities": ["gpu"]}]}}}
            ),
        ),
        ("D19", lambda s: s.update(gpus="all")),
        ("D20", lambda s: s.update(group_add=["docker"])),
        ("D21", lambda s: s["volumes"].append({"type": "bind", "source": "/", "target": "/h"})),
        ("D22", lambda s: s.update(user="00:00")),
        ("D23", lambda s: s["volumes"].append("/var/lib/docker:/d")),
        ("D24", lambda s: s.update(env_file=[".env"])),
        ("D27", lambda s: s["volumes"].append("../../../../../../../../var/run:/hostrun")),
        ("D28", lambda s: s["volumes"].append("${HOST_RUN:-/var/run}:/hostrun")),
        ("D29", lambda s: s.update(user="${SOVRA_API_UID:-0}")),
        ("D30", lambda s: s.update(user="1000:0")),
        ("D31", lambda s: s.update(user="app")),
        ("D32", lambda s: s.update(volumes_from=["postgres"])),
        ("D33", lambda s: s.update(cgroup_parent="/")),
        ("D34", lambda s: s.update(sysctls={"kernel.x": 1})),
        ("D35", lambda s: s.update(extends={"file": "x.yml", "service": "y"})),
        ("D36", lambda s: s["volumes"].append("~/.docker:/d")),
        ("D37", lambda s: s["volumes"].append("../..:/repo")),
        (
            "D38",
            lambda s: s["volumes"].append(
                {"type": "bind", "source": "../../../etc", "target": "/e"}
            ),
        ),
        ("D39", lambda s: s["volumes"].append({"type": "tmpfs", "target": "/t"})),
        ("D40", lambda s: s.update(environment={"X": "unix:///var/run/docker.sock"})),
        ("D41", lambda s: s.update(user=0)),
        ("D59", lambda s: s.update(pid="${P:-host}")),
        ("D60", lambda s: s.update(network_mode="${NM:-host}")),
        ("D61", lambda s: s.update(ipc="$IPC")),
        ("D62", lambda s: s.update(user="1000")),
        (
            "D65",
            lambda s: s["volumes"].append(
                {
                    "type": "bind",
                    "source": "apps/../../../../../../../var/run",
                    "target": "/hostrun",
                }
            ),
        ),
        (
            "D66",
            lambda s: s["volumes"].append(
                {"type": "bind", "source": "var/run", "target": "/hostrun"}
            ),
        ),
        ("D67", lambda s: s.update(develop={"watch": []})),
        ("D68", lambda s: s.update(some_future_key=True)),
        ("D69", lambda s: s["volumes"].__setitem__(0, "../../apps/api:/app/apps/api")),
        ("D70", lambda s: s["volumes"].__setitem__(0, "../../apps:/app/apps:ro")),
        ("D71", lambda s: s["volumes"].append("scratch:/scratch")),
        ("D72", lambda s: s.update(build={"context": "../..", "dockerfile": "x"})),
        ("D73", lambda s: s.update(networks={"default": {"aliases": ["x"]}, "host": None})),
        (
            "D74",
            lambda s: s["volumes"].append(
                {
                    "type": "bind",
                    "source": "../../apps/api",
                    "target": "/app/apps/api",
                    "read_only": True,
                    "bind": {"propagation": "rshared"},
                }
            ),
        ),
    ]
    for tag, mutate in api_faults:
        api_red(tag, lambda c, m=mutate: m(c["services"]["api"]))
    long_form = copy.deepcopy(compose)
    long_form["services"]["api"]["volumes"] = [
        {"type": "bind", "source": "../../apps/api", "target": "/app/apps/api", "read_only": True}
    ]
    check(
        "D47",
        "the allowed mount in long syntax is the same allowed mount",
        compose_violations(long_form) == [],
    )

    for tag, mutate in (
        ("D16", lambda c: c["services"].__setitem__("web", {"image": "x", "user": "1000:1000"})),
        (
            "D25",
            lambda c: c["services"].__setitem__("factory-api", {"image": "x", "user": "1000:1000"}),
        ),
        ("D26", lambda c: c["services"].pop("s3")),
        ("D46", lambda c: c.update(include=["other.yml"])),
        ("D55", lambda c: c.update(name="other-project")),
        ("D75", lambda c: c["services"]["postgres"].update(privileged=True)),
        ("D76", lambda c: c["services"]["postgres"]["volumes"].append("/var/run/docker.sock:/s")),
        ("D77", lambda c: c["services"]["temporal"].update(network_mode="host")),
        ("D78", lambda c: c["services"]["s3"].update(pid="host")),
        ("D79", lambda c: c["services"]["temporal"].update(extends={"service": "api"})),
        ("D98", lambda c: c["services"]["postgres"].update(some_future_key=True)),
        ("D99", lambda c: c["services"]["postgres"].update(device_cgroup_rules=["b *:* rmw"])),
        ("D100", lambda c: c["services"]["temporal"].update(group_add=["docker"])),
        ("D101", lambda c: c["services"]["s3"].update(env_file=[".env"])),
        ("D102", lambda c: c["services"]["postgres"].update(develop={"watch": [{"path": "/etc"}]})),
        ("D103", lambda c: c["services"]["temporal"].update(build={"context": "/"})),
        ("D104", lambda c: c["services"]["postgres"]["environment"].update(X="${X:-/var/run}")),
        ("D105", lambda c: c["services"]["s3"].update(command=["$CMD"])),
        ("D106", lambda c: c["services"]["postgres"].update(networks={"host": None})),
        ("D107", lambda c: c["services"]["temporal"].update(sysctls={"net.x": 1})),
        ("D91", lambda c: c.update(networks={"default": {"name": "host", "external": True}})),
        ("D92", lambda c: c["services"]["postgres"]["volumes"].append("/var/run:/hostrun")),
        ("D93", lambda c: c["services"]["postgres"]["volumes"].append("/:/host")),
        (
            "D94",
            lambda c: c["volumes"].update(
                postgres_data={"driver_opts": {"type": "none", "o": "bind", "device": "/var/run"}}
            ),
        ),
        (
            "D95",
            lambda c: c["services"]["postgres"].update(
                volumes=["${PGD:-postgres_data}:/var/lib/postgresql/data"]
            ),
        ),
        (
            "D96",
            lambda c: c["services"]["s3"]["volumes"].__setitem__(
                1, "./seaweedfs-s3-identity.json:/etc/seaweedfs/s3-identity.json"
            ),
        ),
        ("D97", lambda c: c.update({"x-anything": {"a": 1}})),
    ):
        faulty = copy.deepcopy(compose)
        mutate(faulty)
        check(
            tag, "injected file-level fault turns the checker RED", compose_violations(faulty) != []
        )
    argilla_doc = yaml.safe_load((ROOT / ARGILLA_COMPOSE).read_text())
    check(
        "D108",
        "the Argilla stack's required-variable secrets pass the infra allow-list",
        compose_violations(argilla_doc, ARGILLA_COMPOSE) == [],
    )
    for tag, mutate in (
        (
            "D109",
            lambda c: c["services"]["argilla-server"].update(device_cgroup_rules=["b *:* rmw"]),
        ),
        ("D110", lambda c: c["services"]["redis"].update(sysctls={"x": 1})),
        ("D111", lambda c: c["services"]["argilla-postgres"]["environment"].update(P="${P:-x}")),
        ("D112", lambda c: c["services"]["argilla-worker"].update(command="${CMD:?x}")),
    ):
        faulty = copy.deepcopy(argilla_doc)
        mutate(faulty)
        check(
            tag,
            "injected Argilla fault turns the checker RED",
            compose_violations(faulty, ARGILLA_COMPOSE) != [],
        )
    # FTF-R008 internal compact placement (ruling 2026-12-02): the same default-deny rules,
    # extended for this file only by exact enumeration, each extension shown RED.
    internal_doc = yaml.safe_load((ROOT / INTERNAL_COMPOSE).read_text())
    check(
        "D115",
        f"the internal placement passes its own allow-list: {compose_violations(internal_doc, INTERNAL_COMPOSE)}",
        compose_violations(internal_doc, INTERNAL_COMPOSE) == [],
    )

    def _nets(service: str, nets: object) -> Callable[[dict[str, Any]], None]:
        return lambda c: c["services"][service].update(networks=nets)

    for tag, mutate in (
        (
            "D116",
            lambda c: c["services"].__setitem__("sidecar", {"image": "x", "networks": ["data"]}),
        ),
        ("D117", lambda c: c["services"]["redis"]["volumes"].append("./redis/extra.sh:/etc/x:ro")),
        (
            "D118",
            lambda c: c["services"]["postgres"]["volumes"].append(
                "/var/run/docker.sock:/var/run/docker.sock"
            ),
        ),
        ("D119", _nets("redis", ["review", "data"])),
        ("D120", lambda c: c["networks"].update(egress={"internal": True})),
        ("D121", lambda c: c["networks"].update(data={})),
        ("D122", lambda c: c["services"]["openbao"].pop("networks")),
        ("D123", lambda c: c["services"]["seaweedfs-tls"].update(network_mode="host")),
        ("D124", lambda c: c["services"]["temporal-tls"].update(network_mode="service:postgres")),
        (
            "D125",
            lambda c: c["services"]["opensearch-tls-volume"].update(network_mode="container:x"),
        ),
        ("D126", lambda c: c["services"]["redis"].update(network_mode="none")),
        ("D127", lambda c: c["services"]["seaweedfs-tls"].update(ports=["9333:9333"])),
        ("D128", _nets("mlflow", {"data": None, "control": {"aliases": ["x"]}})),
        ("D129", lambda c: c["networks"].update(data={"internal": True, "driver": "macvlan"})),
        ("D130", lambda c: c["services"]["temporal-tls"].update(networks=["data"])),
        (
            "D131",
            lambda c: c["services"]["mlflow-bucket"].update(command=["$$(cat /run/secrets/x)"]),
        ),
        ("D132", lambda c: c["services"]["postgres"].update(privileged=True)),
    ):
        faulty = copy.deepcopy(internal_doc)
        mutate(faulty)
        check(
            tag,
            "injected internal-placement fault turns the checker RED",
            compose_violations(faulty, INTERNAL_COMPOSE) != [],
        )
    saved_entry = ALLOWED_COMPOSE_FILES.pop(INTERNAL_COMPOSE)
    try:
        check(
            "D133",
            "the internal placement removed from the allow-list turns RED",
            any(
                v.startswith(INTERNAL_COMPOSE) and "not in the allow-list" in v
                for v in repository_violations(ROOT)
            ),
        )
    finally:
        ALLOWED_COMPOSE_FILES[INTERNAL_COMPOSE] = saved_entry
    check(
        "D113",
        "missing docker compose FAILS in CI",
        missing_compose_outcome({"CI": "true"}) == "fail",
    )
    check(
        "D114", "missing docker compose only warns locally", missing_compose_outcome({}) == "warn"
    )
    check(
        "D80",
        "an unlisted compose file is RED by itself",
        compose_violations(compose, "infra/x/compose.yml") != [],
    )

    check(
        "D48",
        f"the repository's compose files are exactly the allowed ones, all clean: {repository_violations(ROOT)}",
        repository_violations(ROOT) == [],
    )
    with tempfile.TemporaryDirectory() as raw:
        repo = Path(raw)
        shutil.copytree(ROOT / "infra", repo / "infra")
        check(
            "D57",
            f"an unmodified copy is clean: {repository_violations(repo)}",
            repository_violations(repo) == [],
        )
        for tag, rel, content in (
            (
                "D49",
                "infra/docker/docker-compose.override.yml",
                {"services": {"api": {"privileged": True}}},
            ),
            ("D51", "infra/docker/compose.override.yaml", {"include": ["../other.yml"]}),
            ("D52", "infra/extra/compose.yaml", {"services": {"web": {"image": "x"}}}),
            ("D58", "deploy/stack.yml", {"services": {"api": {"image": "x"}}}),
            ("D81", "apps/api/app/settings.yaml", {"include": ["x.yml"]}),
            ("D85", "docs/x/a.yaml", '"services":\n  api: {privileged: true}\n'),
            ("D86", ".github/b.yml", "{services: {api: {image: x, privileged: true}}}\n"),
            (
                "D87",
                "infra/docker/stack.json",
                '{"services": {"api": {"privileged": true, "user": "0:0"}}}',
            ),
            ("D88", "infra/docker/.env", "COMPOSE_FILE=stack.json\n"),
            ("D89", "deploy.env", "export COMPOSE_PROJECT_NAME=sovra-local-stack\n"),
            (
                "D90",
                ".github/workflows/x.yml",
                "jobs: {a: {steps: [{run: docker compose -f infra/docker/other.yml up}]}}\n",
            ),
        ):
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content if isinstance(content, str) else yaml.safe_dump(content))
            check(tag, f"{rel} turns RED", any(rel in v for v in repository_violations(repo)))
            target.unlink()
        main = repo / MAIN_COMPOSE
        before = main.read_text()
        main.write_text(before.replace('user: "65534:65534"', 'user: "0:0"'))
        check("D53a", "the D53 fault was really applied", main.read_text() != before)
        check(
            "D53",
            "the main file is read from disk and checked",
            any("user" in v for v in repository_violations(repo)),
        )
        main.write_text(before)
        argilla = repo / ARGILLA_COMPOSE
        doc = yaml.safe_load(argilla.read_text())
        doc["services"]["api"] = {"image": "x"}
        argilla.write_text(yaml.safe_dump(doc))
        check(
            "D56",
            "the Argilla file gaining a service turns RED",
            any(ARGILLA_COMPOSE in v for v in repository_violations(repo)),
        )
        argilla.unlink()
        check(
            "D54",
            "a missing allowed file turns RED",
            any("missing" in v for v in repository_violations(repo)),
        )

    if not docker_compose_available():
        message = "docker compose is not on PATH here: the resolved-config allow-list check (D82-D84) did NOT run"
        if missing_compose_outcome(os.environ) == "fail":
            check("D82", f"{message}, and CI must run it", False)
        else:
            print(f"::warning::FTF-0803 {message} on this machine (CI runs it)")
    else:
        got = resolved_violations(ROOT)
        check(
            "D82",
            f"docker compose config of every allowed file passes the same allow-list: {got}",
            got == [],
        )
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            shutil.copytree(ROOT / "infra", repo / "infra")
            main = repo / MAIN_COMPOSE
            doc = yaml.safe_load(main.read_text())
            doc["services"]["api"]["volumes"].append(
                {
                    "type": "bind",
                    "source": "apps/../../../../../../../var/run",
                    "target": "/hostrun",
                }
            )
            main.write_text(yaml.safe_dump(doc))
            check(
                "D83",
                "the resolved long-syntax relative escape turns RED",
                any(v.startswith("resolved") and "mount" in v for v in resolved_violations(repo)),
            )
            doc["services"]["api"]["volumes"].pop()
            doc["services"]["postgres"]["privileged"] = True
            main.write_text(yaml.safe_dump(doc))
            check(
                "D84",
                "a resolved privileged infra service turns RED",
                any("privileged" in v for v in resolved_violations(repo)),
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

    def __init__(self, log: list[str] | None = None) -> None:
        self.log = log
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
        if self.log is not None:
            self.log.append("get")
        return self._out(self.get_result)

    def release(self, lease_id: Any, *, holder_ref: Any, fencing_epoch: Any) -> Any:
        self.calls.append(("release", (lease_id, holder_ref, fencing_epoch)))
        if self.log is not None:
            self.log.append("release")
        return self._out(self.release_result)


OTHER_UUID = "GPU-6a2b3c4d-dddd-eeee-ffff-0123456789ab"
GPU_QUERY = ("nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader")
APPS_QUERY = ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader")


class TermHost:
    """A scripted HostAccess for a local terminate (CLAUDE.md "GPU evidence until release": the
    proof simulates nvidia-smi; production always reads the real one). The two termination
    queries answer from `gpus` / `apps`; anything else goes to `base` (FTF-0705's recorded host),
    or is "not found" without one."""

    def __init__(self, base: Any = None, log: list[str] | None = None) -> None:
        self.base = base
        self.log = log
        self.calls: list[tuple[str, ...]] = []
        self.gpus = nv.CommandResult(0, f"{REAL_UUID}\n{OTHER_UUID}\n", "")
        self.apps = nv.CommandResult(0, f"{OTHER_UUID}, 4242\n", "")

    def run(self, argv: Any, timeout: float) -> nv.CommandResult:
        argv = tuple(argv)
        if argv == GPU_QUERY:
            self.calls.append(argv)
            if self.log is not None:
                self.log.append("gpu_query")
            return self.gpus
        if argv == APPS_QUERY:
            self.calls.append(argv)
            if self.log is not None:
                self.log.append("apps_query")
            return self.apps
        if self.base is not None:
            return self.base.run(argv, timeout)
        self.calls.append(argv)
        return nv.CommandResult(None, "", "not found")

    def __getattr__(self, name: str) -> Any:
        if self.base is None:
            raise AttributeError(name)
        return getattr(self.base, name)


def identity(n: int) -> Any:
    from workers.training.process_identity import TrainerIdentity

    return TrainerIdentity("a" * 64, "boot-1", 1000 + n, 1000 + n, 5000 + n)


class FakeFacts:
    """The trainer store a local terminate reads (FTF-0802-F1): recorded trainers and reap-due."""

    def __init__(self, log: list[str] | None = None) -> None:
        self.log = log
        self.trainer_list: Any = [identity(1)]
        self.due: Any = False
        self.calls: list[tuple[str, Any]] = []

    def _note(self, what: str, lease_id: Any) -> None:
        self.calls.append((what, lease_id))
        if self.log is not None:
            self.log.append(what)

    def trainers(self, lease_id: Any) -> Any:
        self._note("trainers", lease_id)
        if isinstance(self.trainer_list, Exception):
            raise self.trainer_list
        return list(self.trainer_list)

    def reap_due(self, lease_id: Any) -> Any:
        self._note("reap_due", lease_id)
        if isinstance(self.due, Exception):
            raise self.due
        return self.due


class FakeKill:
    """`kill_and_verify`: records each identity; answers from `verdicts` (default "gone")."""

    def __init__(self, log: list[str] | None = None) -> None:
        self.log = log
        self.verdicts: dict[int, str] = {}
        self.killed: list[Any] = []

    def __call__(self, ident: Any) -> str:
        self.killed.append(ident)
        if self.log is not None:
            self.log.append(f"kill:{ident.pgid}")
        return self.verdicts.get(ident.pgid, "gone")


def expect_termination_blocked(tag: str, result: Any, code: str) -> None:
    check(
        tag,
        f"BLOCKED {code} (got {type(result).__name__} {getattr(result, 'code', '')})",
        isinstance(result, lp.TerminationBlocked),
    )
    if isinstance(result, lp.TerminationBlocked):
        check(tag, f"code {code}", result.code == code)
        check(tag, "a declared blocked code", result.code in lp.TERMINATION_BLOCKED_CODES)
        check(
            tag,
            "status/provider/operation",
            result.status == "BLOCKED"
            and result.provider == "local_nvidia"
            and result.operation == "terminate",
        )
        check(tag, "detail is non-empty", bool(result.detail))
        check(tag, "to_dict round-trips", json.loads(json.dumps(result.to_dict())) == result.to_dict())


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
        "F1",
        asyncio.run(bare.terminate(LEASE_A, holder_ref="job-1", fencing_epoch=7)),
        "terminate",
        "lease_store_not_configured",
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

    # F8 get_status: id validation, store only, no GPU probe even with a dead driver. terminate
    # validates its id, holder and epoch before the store; with no trainer store it is BLOCKED.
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
        expect_lease_refused(
            f"F8.t{i}",
            q.terminate_now(bad, holder_ref="job-1", fencing_epoch=7),
            "terminate",
            "invalid_request",
        )
    for i, (holder, epoch) in enumerate(
        [("", 7), (None, 7), (5, 7), ("job-1", 0), ("job-1", -1), ("job-1", True), ("job-1", "7"), ("job-1", 7.0), ("job-1", None)]
    ):
        expect_lease_refused(
            f"F8.a{i}",
            q.terminate_now(LEASE_A, holder_ref=holder, fencing_epoch=epoch),
            "terminate",
            "invalid_request",
        )
    check("F8", "no bad id, holder or epoch reached the store", store2.calls == [])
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
            and status.fencing_epoch == 7
            and status.holder_ref == "job-1",
        )
    check("F8", "no GPU or storage probe ran for status", dead.calls == [])
    # FTF-0802-F1: with no trainer store the device cannot be verified free -> BLOCKED, no release
    store2.calls.clear()
    unverifiable = asyncio.run(q.terminate(LEASE_A, holder_ref="job-1", fencing_epoch=7))
    expect_termination_blocked("F8.b", unverifiable, "trainer_store_not_configured")
    check(
        "F8.b",
        "no trainer store: the lease was read and never released",
        [c[0] for c in store2.calls] == ["get"],
    )

    # F16 kill and verify, then release (FTF-0802-F1), over a simulated nvidia-smi
    def term_world() -> tuple[lp.LocalNvidiaProvider, FakeLeaseStore, TermHost, FakeFacts, FakeKill, list[str]]:
        log: list[str] = []
        st = FakeLeaseStore(log)
        th = TermHost(log=log)
        facts = FakeFacts(log)
        kill = FakeKill(log)
        prov = provider(
            str(work),
            (str(root),),
            th,
            lease_store=st,
            termination_facts=facts,
            kill_and_verify=kill,
        )
        return prov, st, th, facts, kill, log

    def released_nothing(tag: str, st: FakeLeaseStore) -> None:
        check(tag, "the lease was never released", all(c[0] != "release" for c in st.calls))

    # the happy path: every step runs, in order, and the release is last and bound
    tp, tst, th, facts, kill, log = term_world()
    facts.trainer_list = [identity(1), identity(2)]
    ok_done = asyncio.run(tp.terminate(LEASE_A, holder_ref="job-1", fencing_epoch=7))
    check(
        "F16.ok",
        f"a verified-free device is TERMINATED (got {type(ok_done).__name__} {getattr(ok_done, 'code', '')})",
        isinstance(ok_done, lp.TerminationResult)
        and ok_done.status == "TERMINATED"
        and ok_done.state == "released"
        and ok_done.already_released is False,
    )
    check(
        "F16.ok",
        f"read, GPU listed, trainers killed and verified, device idle, THEN release ({log})",
        log == ["get", "gpu_query", "trainers", "kill:1001", "kill:1002", "apps_query", "release"],
    )
    check(
        "F16.ok",
        "the release is bound to the caller's holder and epoch",
        [c for c in tst.calls if c[0] == "release"]
        == [("release", (__import__("uuid").UUID(LEASE_A), "job-1", 7))],
    )
    check(
        "F16.ok",
        "each recorded trainer identity was killed and verified",
        kill.killed == [identity(1), identity(2)],
    )
    check("F16.ok", "a lease with trainers never asks reap_due", [c[0] for c in facts.calls] == ["trainers"])
    # a second terminate after the store replays: flagged as one
    tst.release_result = (
        lease_row(state="released", released_at="2026-12-01T11:00:00+00:00"),
        True,
    )
    again = tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7)
    check(
        "F16.ok",
        "a store replay is a flagged replay",
        isinstance(again, lp.TerminationResult) and again.already_released is True,
    )

    # no trainer recorded: only a lease past its expiry and grace is reaped
    tp, tst, th, facts, kill, log = term_world()
    facts.trainer_list = []
    facts.due = True
    th.apps = nv.CommandResult(0, "", "")
    no_trainer = tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7)
    check(
        "F16.reap",
        f"no trainer and reap due: TERMINATED after the device is verified idle ({log})",
        isinstance(no_trainer, lp.TerminationResult)
        and log == ["get", "gpu_query", "trainers", "reap_due", "apps_query", "release"]
        and kill.killed == [],
    )
    for label, due in (("False", False), ("None", None), ("1", 1), ("'yes'", "yes")):
        tp, tst, th, facts, kill, log = term_world()
        facts.trainer_list = []
        facts.due = due
        got = tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7)
        expect_termination_blocked(f"F16.due{label}", got, "lease_not_expired")
        released_nothing(f"F16.due{label}", tst)
        check(f"F16.due{label}", "the device was not even queried for apps", "apps_query" not in log)

    # holder / epoch mismatch: refused before the machine or the trainers are touched
    for tag, holder, epoch, code in (
        ("F16.holder", "job-2", 7, "lease_holder_mismatch"),
        ("F16.holdercase", "JOB-1", 7, "lease_holder_mismatch"),
        ("F16.stale", "job-1", 6, "stale_epoch"),
        ("F16.newer", "job-1", 8, "stale_epoch"),
        ("F16.both", "job-2", 8, "lease_holder_mismatch"),
    ):
        for state in ("active", "released"):
            tp, tst, th, facts, kill, log = term_world()
            if state == "released":
                tst.get_result = lease_row(state="released", released_at="2026-12-01T11:00:00+00:00")
            got = tp.terminate_now(LEASE_A, holder_ref=holder, fencing_epoch=epoch)
            expect_lease_refused(f"{tag}.{state}", got, "terminate", code)
            check(
                f"{tag}.{state}",
                f"nothing beyond the read ran ({log})",
                log == ["get"] and th.calls == [] and facts.calls == [] and kill.killed == [],
            )

    # a released lease (replay) at the right holder and epoch touches no machine and no trainer
    tp, tst, th, facts, kill, log = term_world()
    tst.get_result = lease_row(state="released", released_at="2026-12-01T11:00:00+00:00")
    tst.release_result = (
        lease_row(state="released", released_at="2026-12-01T11:00:00+00:00"),
        True,
    )
    replay = tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7)
    check(
        "F16.replay",
        f"a released lease is a replay with no probe or kill ({log})",
        isinstance(replay, lp.TerminationResult)
        and replay.already_released is True
        and log == ["get", "release"]
        and kill.killed == [],
    )

    # every unverifiable step is its own BLOCKED code and never releases
    def blocked_case(tag: str, code: str, arrange: Any, expect_log: list[str] | None = None) -> None:
        tp, tst, th, facts, kill, log = term_world()
        arrange(th, facts, kill)
        got = tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7)
        expect_termination_blocked(tag, got, code)
        released_nothing(tag, tst)
        if expect_log is not None:
            check(tag, f"stopped at the failing step ({log})", log == expect_log)

    def arr(**kw: Any) -> Any:
        def go(th: TermHost, facts: FakeFacts, kill: FakeKill) -> None:
            for k, v in kw.items():
                if k in ("gpus", "apps"):
                    setattr(th, k, v)
                elif k == "verdicts":
                    kill.verdicts = v
                else:
                    setattr(facts, k, v)

        return go

    blocked_case(
        "F16.gpu_exit", "gpu_probe_unreadable", arr(gpus=nv.CommandResult(9, "", "NVML error")), ["get", "gpu_query"]
    )
    blocked_case(
        "F16.gpu_missing", "gpu_probe_unreadable", arr(gpus=nv.CommandResult(None, "", "not found")), ["get", "gpu_query"]
    )
    blocked_case(
        "F16.gpu_timeout",
        "gpu_probe_unreadable",
        arr(gpus=nv.CommandResult(None, "", "", timed_out=True)),
        ["get", "gpu_query"],
    )
    blocked_case(
        "F16.elsewhere", "lease_on_another_host", arr(gpus=nv.CommandResult(0, f"{OTHER_UUID}\n", "")), ["get", "gpu_query"]
    )
    blocked_case(
        "F16.nogpu", "lease_on_another_host", arr(gpus=nv.CommandResult(0, "", "")), ["get", "gpu_query"]
    )
    blocked_case(
        "F16.prefix",
        "lease_on_another_host",
        arr(gpus=nv.CommandResult(0, REAL_UUID[:-1] + "\n", "")),
        ["get", "gpu_query"],
    )
    blocked_case(
        "F16.trainers_down",
        "trainer_store_unavailable",
        arr(trainer_list=RuntimeError("database down")),
        ["get", "gpu_query", "trainers"],
    )
    blocked_case(
        "F16.reap_down",
        "trainer_store_unavailable",
        arr(trainer_list=[], due=RuntimeError("database down")),
        ["get", "gpu_query", "trainers", "reap_due"],
    )
    blocked_case(
        "F16.another_host",
        "lease_on_another_host",
        arr(verdicts={1001: "another_host"}),
        ["get", "gpu_query", "trainers", "kill:1001"],
    )
    for verdict in ("alive", "unverified", "unknown", "GONE", "", "another-host"):
        blocked_case(
            f"F16.verdict{verdict!r}",
            "trainer_unverified",
            arr(verdicts={1001: verdict}),
            ["get", "gpu_query", "trainers", "kill:1001"],
        )
    blocked_case(
        "F16.second_trainer",
        "trainer_unverified",
        arr(trainer_list=[identity(1), identity(2)], verdicts={1002: "alive"}),
        ["get", "gpu_query", "trainers", "kill:1001", "kill:1002"],
    )
    full = ["get", "gpu_query", "trainers", "kill:1001", "apps_query"]
    blocked_case(
        "F16.in_use", "device_still_in_use", arr(apps=nv.CommandResult(0, f"{REAL_UUID}, 31337\n", "")), full
    )
    blocked_case(
        "F16.in_use_among",
        "device_still_in_use",
        arr(apps=nv.CommandResult(0, f"{OTHER_UUID}, 1\n  {REAL_UUID} , 2\n", "")),
        full,
    )
    blocked_case("F16.apps_exit", "gpu_probe_unreadable", arr(apps=nv.CommandResult(1, "", "err")), full)
    blocked_case(
        "F16.apps_missing", "gpu_probe_unreadable", arr(apps=nv.CommandResult(None, "", "not found")), full
    )
    for i, bad in enumerate(
        [f"{REAL_UUID}\n", f"{OTHER_UUID}, 1, extra\n", f"{OTHER_UUID}; 1\n", "[N/A]\n"]
    ):
        blocked_case(f"F16.apps_malformed{i}", "gpu_probe_unreadable", arr(apps=nv.CommandResult(0, bad, "")), full)
    check(
        "F16",
        "every TERMINATION_BLOCKED_CODES entry was produced above",
        set(lp.TERMINATION_BLOCKED_CODES)
        == {
            "trainer_store_not_configured",
            "trainer_store_unavailable",
            "gpu_probe_unreadable",
            "lease_on_another_host",
            "trainer_unverified",
            "lease_not_expired",
            "device_still_in_use",
        },
    )
    check(
        "F16",
        "the new lease refusal codes are declared",
        {"lease_holder_mismatch", "stale_epoch"} <= set(lp.LEASE_REFUSAL_CODES),
    )

    # F9 store refusals: from the read, and from a release lost to a newer holder or epoch
    tp, store2, th, facts, kill, log = term_world()
    for code in ("lease_not_found", "invalid_request"):
        store2.get_result = lp.LeaseStoreRefused(code)
        store2.release_result = lp.LeaseStoreRefused(code)
        expect_lease_refused(f"F9.s.{code}", tp.get_status_now(LEASE_B), "get_status", code)
        expect_lease_refused(
            f"F9.t.{code}",
            tp.terminate_now(LEASE_B, holder_ref="job-1", fencing_epoch=7),
            "terminate",
            code,
        )
    store2.get_result = lease_row()
    for code in ("lease_holder_mismatch", "stale_epoch", "lease_not_found"):
        store2.release_result = lp.LeaseStoreRefused(code)
        expect_lease_refused(
            f"F9.r.{code}",
            tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7),
            "terminate",
            code,
        )
    store2.release_result = (lease_row(state="active"), False)
    expect_lease_refused(
        "F9", tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7), "terminate", "lease_not_found"
    )
    store2.release_result = (lease_row(state="released", released_at=None), False)
    expect_lease_refused(
        "F9", tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7), "terminate", "lease_not_found"
    )
    store2.get_result = lease_row(state="released", released_at="2026-12-01T11:00:00+00:00")
    rel = tp.get_status_now(LEASE_A)
    check(
        "F8",
        "a released lease reads as released with its time",
        isinstance(rel, lp.ComputeStatus)
        and rel.state == "released"
        and rel.released_at == "2026-12-01T11:00:00+00:00",
    )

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
    status_active = tp.get_status_now(LEASE_A)
    terminated = tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7)
    store2.get_result = lease_row(state="released", released_at="2026-12-01T11:00:00+00:00")
    status_released = tp.get_status_now(LEASE_A)
    refused = tp.get_status_now("nope")
    for tag, obj, shape, union in (
        ("F11a", leased, "ComputeLease", "ProvisionResult"),
        ("F11b", blocked, "ProviderBlocked", "ProvisionResult"),
        ("F11c", refused, "LeaseRefused", "ProvisionResult"),
        ("F11d", status_active, "ComputeStatus", "StatusResult"),
        ("F11e", status_released, "ComputeStatus", "StatusResult"),
        ("F11f", refused, "LeaseRefused", "StatusResult"),
        ("F11g", terminated, "TerminationResult", "TerminateResult"),
        ("F11h", refused, "LeaseRefused", "TerminateResult"),
        ("F11i", unverifiable, "TerminationBlocked", "TerminateResult"),
    ):
        if shape not in defs:
            check(tag, f"08-domain declares {shape}, a result terminate really returns", False)
            continue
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
        ROOT / "apps" / "api" / "alembic" / "versions" / "0044_compute_device_leases.py"
    ).read_text()
    check(
        "F13",
        "the declared table is the one migration 0044 creates",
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
        tp5, st5, _h5, _f5, _k5, log5 = term_world()
        st5.release_result = (
            lease_row(state=bad_state, released_at="2026-12-01T11:00:00+00:00"),
            False,
        )
        expect_lease_refused(
            f"F15.t{bad_state!r}",
            tp5.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7),
            "terminate",
            "lease_not_found",
        )
        check(f"F15.t{bad_state!r}", "the release was reached only after verification", log5[-1] == "release" and "apps_query" in log5)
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
    term = ("device-lease", "terminate", "--organization-id", org, "--lease-id", LEASE_A)
    bound = ("--holder-ref", "job-1", "--fencing-epoch", "7")
    # no database: TRAINER_FACTS is None -> BLOCKED, exit 3, the lease is never released
    estore.calls.clear()
    code, out = run(*term, *bound, h=TermHost(base=host_for(real_work)), s=estore)
    check(
        "F14",
        f"terminate with no trainer store exits 3 BLOCKED trainer_store_not_configured (exit {code})",
        code == 3
        and json.loads(out)["status"] == "BLOCKED"
        and json.loads(out)["code"] == "trainer_store_not_configured",
    )
    check("F14", "and released nothing", all(c[0] != "release" for c in estore.calls))
    saved_facts = entry.TRAINER_FACTS
    cli_facts = FakeFacts()
    entry.TRAINER_FACTS = lambda _env, _org: cli_facts
    saved_kill = lp.LocalNvidiaProvider.__init__.__kwdefaults__["kill_and_verify"]
    cli_kill = FakeKill()
    lp.LocalNvidiaProvider.__init__.__kwdefaults__["kill_and_verify"] = cli_kill
    try:
        estore.calls.clear()
        cli_host = TermHost(base=host_for(real_work))
        code, out = run(*term, *bound, h=cli_host, s=estore)
        check(
            "F14",
            f"terminate with the device verified free exits 0 TERMINATED (exit {code})",
            code == 0 and json.loads(out)["status"] == "TERMINATED",
        )
        check(
            "F14",
            "the entry passed the holder and epoch through to the release",
            [c for c in estore.calls if c[0] == "release"]
            == [("release", (__import__("uuid").UUID(LEASE_A), "job-1", 7))],
        )
        check(
            "F14",
            "the entry's provider used the scripted host and the trainer facts",
            GPU_QUERY in cli_host.calls
            and APPS_QUERY in cli_host.calls
            and cli_kill.killed == [identity(1)],
        )
        cli_host = TermHost(base=host_for(real_work))
        cli_host.apps = nv.CommandResult(0, f"{REAL_UUID}, 99\n", "")
        estore.calls.clear()
        code, out = run(*term, *bound, h=cli_host, s=estore)
        check(
            "F14",
            "a device still in use exits 3 BLOCKED device_still_in_use, nothing released",
            code == 3
            and json.loads(out)["code"] == "device_still_in_use"
            and all(c[0] != "release" for c in estore.calls),
        )
        for label, extra, want in (
            ("another holder", ("--holder-ref", "job-2", "--fencing-epoch", "7"), "lease_holder_mismatch"),
            ("a stale epoch", ("--holder-ref", "job-1", "--fencing-epoch", "6"), "stale_epoch"),
        ):
            estore.calls.clear()
            code, out = run(*term, *extra, h=TermHost(base=host_for(real_work)), s=estore)
            check(
                "F14",
                f"terminate by {label} exits 3 {want}, nothing released (exit {code})",
                code == 3
                and json.loads(out)["code"] == want
                and all(c[0] != "release" for c in estore.calls),
            )
        for label, extra in (
            ("no --holder-ref", ("--fencing-epoch", "7")),
            ("no --fencing-epoch", ("--holder-ref", "job-1")),
            ("a zero epoch", ("--holder-ref", "job-1", "--fencing-epoch", "0")),
            ("a negative epoch", ("--holder-ref", "job-1", "--fencing-epoch", "-1")),
            ("a non-numeric epoch", ("--holder-ref", "job-1", "--fencing-epoch", "seven")),
        ):
            estore.calls.clear()
            code, _ = run(*term, *extra, h=TermHost(base=host_for(real_work)), s=estore)
            check(
                "F14",
                f"terminate with {label} is a usage error (2) and touches no store",
                code == 2 and estore.calls == [],
            )
    finally:
        entry.TRAINER_FACTS = saved_facts
        lp.LocalNvidiaProvider.__init__.__kwdefaults__["kill_and_verify"] = saved_kill
    code, out = run(
        "device-lease", "terminate", "--organization-id", org, "--lease-id", "nope", *bound, s=estore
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
