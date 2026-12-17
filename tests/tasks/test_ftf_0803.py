#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,method-assign,misc"
# ci-gate: every-change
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
# FTF-R008 (Control-plane rulings, 2026-12-02): the internal compact placement. The same default-deny
# rules, extended for THIS file only and by exact enumeration:
#   * networks: each service joins exactly its listed networks (no default network, so a service with
#     no `networks` key is RED); every top-level network is exactly `{internal: true, driver_opts:
#     {gateway_mode_ipv4: isolated}}` (P1-F1) except `edge`,
#     the one front-door network, whose members are exactly the two declared front doors;
#   * `network_mode`: only "none", only on the three certificate one-shots (then no networks, ports
#     or expose);
#   * product services (the API, the web UI, the two workers): their exact keys, which may add
#     `secrets` (each service's own credentials only) and `profiles` to PRODUCT_KEYS; interpolation
#     only as the exact enumerated (field, literal) set, in environment values, the web build arg and
#     the front doors' host address; exact builds and ports; no credential in an environment value;
#   * `profiles` only as listed; the NVIDIA reservation only on vllm (an infrastructure service), as
#     the exact value below. Training cannot run on a GPU inside this placement: training-worker
#     holds no device (dependency inventory; GPU worker placement is FTF-R008-P2).
INTERNAL_COMPOSE = "infra/internal/compose.yaml"
INTERNAL_SERVICES = frozenset(
    {
        "postgres",
        "seaweedfs-tls",
        "seaweedfs-mlflow",
        "seaweedfs-factory",
        # FTF-R008-P2c-U: the dataset upload store (the third front door) and its CORS one-shot.
        "seaweedfs-upload",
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
        # FTF-0801-P1: the namespace bootstrap one-shot and the workflow worker.
        "temporal-namespace",
        "workflow-worker",
        # FTF-0801-P1 (FTF-H027 C10, ruling b): the compact payload-codec keyring one-shot.
        "temporal-codec-key",
        "factory-migrate",
        "factory-buckets",
        "upload-bucket",
        "factory-api",
        "factory-web",
        "training-worker",
        "evaluation-worker",
        "orphan-sweeper",
        "vllm",
    }
)
INTERNAL_PRODUCTS = frozenset(
    {
        "evaluation-worker",
        "factory-api",
        "factory-web",
        "orphan-sweeper",
        "training-worker",
        "workflow-worker",
    }
)
# FTF-H027-P3b: the committed boundary manifest, read-only, in every Factory product service
# that makes outbound calls; an operator points SOVRA_BOUNDARY_MANIFEST at their own copy.
BOUNDARY_MOUNT_RAW: Mount = (
    "bind",
    "${SOVRA_BOUNDARY_MANIFEST:-./boundary.json}",
    "/etc/sovra/boundary.json",
    True,
)
BOUNDARY_MOUNT_RESOLVED: Mount = (
    "bind",
    "infra/internal/boundary.json",
    "/etc/sovra/boundary.json",
    True,
)
# FTF-R008-P2c-U: the upload store's CA certificate (never a key), for its clients.
UPLOAD_CA_MOUNT: Mount = ("volume", "seaweedfs_upload_ca", "/etc/sovra/upload-ca", True)
# FTF-0801-P1 (ruling, option A): the workflow worker's own Temporal client certificate and key.
WORKFLOW_TLS_MOUNT: Mount = (
    "volume",
    "temporal_tls_workflow",
    "/etc/sovra/temporal-client",
    True,
)
# FTF-0801-P1 (ruling b): the compact payload-codec keyring, read-only, Temporal callers only.
CODEC_KEY_MOUNT: Mount = ("volume", "temporal_codec_key", "/etc/sovra/temporal-codec", True)
INTERNAL_MOUNTS_RAW: dict[tuple[str, str], tuple[Mount, ...]] = {
    (INTERNAL_COMPOSE, "factory-api"): (BOUNDARY_MOUNT_RAW, UPLOAD_CA_MOUNT),
    (INTERNAL_COMPOSE, "upload-bucket"): (UPLOAD_CA_MOUNT,),
    (INTERNAL_COMPOSE, "training-worker"): (BOUNDARY_MOUNT_RAW,),
    (INTERNAL_COMPOSE, "orphan-sweeper"): (BOUNDARY_MOUNT_RAW,),
    (INTERNAL_COMPOSE, "evaluation-worker"): (BOUNDARY_MOUNT_RAW,),
    (INTERNAL_COMPOSE, "workflow-worker"): (
        BOUNDARY_MOUNT_RAW,
        WORKFLOW_TLS_MOUNT,
        CODEC_KEY_MOUNT,
    ),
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
        ("volume", "seaweedfs_tls_mlflow", "/tls/mlflow", False),
        ("volume", "seaweedfs_tls_factory", "/tls/factory", False),
        ("volume", "seaweedfs_tls_upload", "/tls/upload", False),
        ("volume", "seaweedfs_upload_ca", "/tls/upload-ca", False),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): (
        ("bind", "./seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "seaweedfs_mlflow_data", "/data", False),
        ("volume", "seaweedfs_tls_mlflow", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): (
        ("bind", "./seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "seaweedfs_factory_data", "/data", False),
        ("volume", "seaweedfs_tls_factory", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-upload"): (
        ("bind", "./seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("bind", "./seaweedfs/upload-s3-identity.json", "/etc/sovra/upload-s3-identity.json", True),
        ("volume", "seaweedfs_upload_data", "/data", False),
        ("volume", "seaweedfs_tls_upload", "/etc/sovra/seaweedfs-tls", True),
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
        ("volume", "temporal_tls_workflow", "/tls/workflow", False),
        ("volume", "temporal_tls_admin", "/tls/admin", False),
    ),
    (INTERNAL_COMPOSE, "temporal-schema"): (
        ("bind", "./temporal/schema.sh", "/etc/sovra/schema.sh", True),
    ),
    (INTERNAL_COMPOSE, "temporal"): (
        ("bind", "./temporal/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "temporal_tls_server", "/etc/sovra/temporal-tls", True),
    ),
    (INTERNAL_COMPOSE, "temporal-namespace"): (
        ("bind", "./temporal/namespace.sh", "/etc/sovra/namespace.sh", True),
        ("volume", "temporal_tls_admin", "/etc/sovra/temporal-admin", True),
    ),
    (INTERNAL_COMPOSE, "temporal-codec-key"): (
        ("bind", "./temporal/codec-key.sh", "/etc/sovra/codec-key.sh", True),
        ("volume", "temporal_codec_key", "/key", False),
    ),
    (INTERNAL_COMPOSE, "vllm"): (
        ("bind", "./vllm/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "vllm_models", "/models", True),
    ),
}
INTERNAL_MOUNTS_RESOLVED: dict[tuple[str, str], tuple[Mount, ...]] = {
    (INTERNAL_COMPOSE, "factory-api"): (BOUNDARY_MOUNT_RESOLVED, UPLOAD_CA_MOUNT),
    (INTERNAL_COMPOSE, "upload-bucket"): (UPLOAD_CA_MOUNT,),
    (INTERNAL_COMPOSE, "training-worker"): (BOUNDARY_MOUNT_RESOLVED,),
    (INTERNAL_COMPOSE, "orphan-sweeper"): (BOUNDARY_MOUNT_RESOLVED,),
    (INTERNAL_COMPOSE, "evaluation-worker"): (BOUNDARY_MOUNT_RESOLVED,),
    (INTERNAL_COMPOSE, "workflow-worker"): (
        BOUNDARY_MOUNT_RESOLVED,
        WORKFLOW_TLS_MOUNT,
        CODEC_KEY_MOUNT,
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
    (INTERNAL_COMPOSE, "seaweedfs-tls"): (
        ("bind", "infra/internal/seaweedfs/tls.sh", "/etc/sovra/tls.sh", True),
        ("volume", "seaweedfs_tls_mlflow", "/tls/mlflow", False),
        ("volume", "seaweedfs_tls_factory", "/tls/factory", False),
        ("volume", "seaweedfs_tls_upload", "/tls/upload", False),
        ("volume", "seaweedfs_upload_ca", "/tls/upload-ca", False),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): (
        ("bind", "infra/internal/seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "seaweedfs_mlflow_data", "/data", False),
        ("volume", "seaweedfs_tls_mlflow", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): (
        ("bind", "infra/internal/seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "seaweedfs_factory_data", "/data", False),
        ("volume", "seaweedfs_tls_factory", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "seaweedfs-upload"): (
        ("bind", "infra/internal/seaweedfs/start.sh", "/etc/sovra/start.sh", True),
        (
            "bind",
            "infra/internal/seaweedfs/upload-s3-identity.json",
            "/etc/sovra/upload-s3-identity.json",
            True,
        ),
        ("volume", "seaweedfs_upload_data", "/data", False),
        ("volume", "seaweedfs_tls_upload", "/etc/sovra/seaweedfs-tls", True),
    ),
    (INTERNAL_COMPOSE, "openbao"): (("volume", "openbao_data", "/openbao/data", False),),
    (INTERNAL_COMPOSE, "redis"): (
        ("bind", "infra/internal/redis/start.sh", "/etc/sovra/start.sh", True),
    ),
    (INTERNAL_COMPOSE, "opensearch-tls-volume"): (
        ("volume", "opensearch_tls", "/usr/share/opensearch/config/sovra-tls", False),
        ("volume", "opensearch_ca", "/usr/share/opensearch/config/sovra-ca", False),
    ),
    (INTERNAL_COMPOSE, "opensearch"): (
        ("bind", "infra/internal/opensearch/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_tls", "/usr/share/opensearch/config/sovra-tls", False),
        ("volume", "opensearch_ca", "/usr/share/opensearch/config/sovra-ca", False),
        ("volume", "opensearch_data", "/usr/share/opensearch/data", False),
    ),
    (INTERNAL_COMPOSE, "argilla-server"): (
        ("bind", "infra/internal/argilla/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_ca", "/etc/sovra/opensearch-ca", True),
    ),
    (INTERNAL_COMPOSE, "argilla-worker"): (
        ("bind", "infra/internal/argilla/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "opensearch_ca", "/etc/sovra/opensearch-ca", True),
    ),
    (INTERNAL_COMPOSE, "temporal-tls"): (
        ("bind", "infra/internal/temporal/tls.sh", "/etc/sovra/tls.sh", True),
        ("volume", "temporal_tls_server", "/tls/server", False),
        ("volume", "temporal_tls_factory", "/tls/factory", False),
        ("volume", "temporal_tls_workflow", "/tls/workflow", False),
        ("volume", "temporal_tls_admin", "/tls/admin", False),
    ),
    (INTERNAL_COMPOSE, "temporal-schema"): (
        ("bind", "infra/internal/temporal/schema.sh", "/etc/sovra/schema.sh", True),
    ),
    (INTERNAL_COMPOSE, "temporal"): (
        ("bind", "infra/internal/temporal/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "temporal_tls_server", "/etc/sovra/temporal-tls", True),
    ),
    (INTERNAL_COMPOSE, "temporal-namespace"): (
        ("bind", "infra/internal/temporal/namespace.sh", "/etc/sovra/namespace.sh", True),
        ("volume", "temporal_tls_admin", "/etc/sovra/temporal-admin", True),
    ),
    (INTERNAL_COMPOSE, "temporal-codec-key"): (
        ("bind", "infra/internal/temporal/codec-key.sh", "/etc/sovra/codec-key.sh", True),
        ("volume", "temporal_codec_key", "/key", False),
    ),
    (INTERNAL_COMPOSE, "vllm"): (
        ("bind", "infra/internal/vllm/start.sh", "/etc/sovra/start.sh", True),
        ("volume", "vllm_models", "/models", True),
    ),
}
# infrastructure services: their only keys
INTERNAL_KEYS: dict[tuple[str, str], frozenset[str]] = {
    (INTERNAL_COMPOSE, "postgres"): frozenset(
        {"command", "environment", "healthcheck", "image", "networks", "secrets", "volumes"}
    ),
    (INTERNAL_COMPOSE, "seaweedfs-tls"): frozenset(
        {"entrypoint", "image", "network_mode", "restart", "tmpfs", "user", "volumes"}
    ),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): frozenset(
        {
            "command",
            "depends_on",
            "entrypoint",
            "healthcheck",
            "image",
            "networks",
            "secrets",
            "volumes",
        }
    ),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): frozenset(
        {
            "command",
            "depends_on",
            "entrypoint",
            "healthcheck",
            "image",
            "networks",
            "secrets",
            "volumes",
        }
    ),
    # FTF-R008-P2c-U: the upload store publishes its one front-door port (INFRA_INTERPOLATIONS).
    (INTERNAL_COMPOSE, "seaweedfs-upload"): frozenset(
        {
            "command",
            "depends_on",
            "dns",
            "entrypoint",
            "healthcheck",
            "image",
            "networks",
            "ports",
            "secrets",
            "volumes",
        }
    ),
    (INTERNAL_COMPOSE, "openbao"): frozenset({"build", "healthcheck", "networks", "volumes"}),
    (INTERNAL_COMPOSE, "mlflow-bucket"): frozenset(
        {"build", "depends_on", "entrypoint", "networks", "restart", "secrets"}
    ),
    (INTERNAL_COMPOSE, "mlflow"): frozenset(
        {"build", "depends_on", "healthcheck", "networks", "secrets"}
    ),
    (INTERNAL_COMPOSE, "redis"): frozenset(
        {"entrypoint", "healthcheck", "image", "networks", "secrets", "volumes"}
    ),
    (INTERNAL_COMPOSE, "opensearch-tls-volume"): frozenset(
        {"entrypoint", "image", "network_mode", "restart", "user", "volumes"}
    ),
    (INTERNAL_COMPOSE, "opensearch"): frozenset(
        {
            "depends_on",
            "entrypoint",
            "environment",
            "healthcheck",
            "image",
            "networks",
            "secrets",
            "volumes",
        }
    ),
    (INTERNAL_COMPOSE, "argilla-server"): frozenset(
        {
            "command",
            "depends_on",
            "entrypoint",
            "healthcheck",
            "image",
            "networks",
            "secrets",
            "volumes",
        }
    ),
    (INTERNAL_COMPOSE, "argilla-worker"): frozenset(
        {"command", "depends_on", "entrypoint", "image", "networks", "secrets", "volumes"}
    ),
    (INTERNAL_COMPOSE, "temporal-tls"): frozenset(
        {"entrypoint", "image", "network_mode", "restart", "tmpfs", "user", "volumes"}
    ),
    (INTERNAL_COMPOSE, "temporal-schema"): frozenset(
        {"depends_on", "entrypoint", "image", "networks", "restart", "secrets", "volumes"}
    ),
    (INTERNAL_COMPOSE, "temporal"): frozenset(
        {"depends_on", "entrypoint", "healthcheck", "image", "networks", "secrets", "volumes"}
    ),
    (INTERNAL_COMPOSE, "temporal-namespace"): frozenset(
        {"depends_on", "entrypoint", "image", "networks", "restart", "user", "volumes"}
    ),
    (INTERNAL_COMPOSE, "temporal-codec-key"): frozenset(
        {"entrypoint", "image", "network_mode", "restart", "tmpfs", "user", "volumes"}
    ),
    (INTERNAL_COMPOSE, "factory-migrate"): frozenset(
        {"build", "depends_on", "dns", "environment", "networks", "restart", "secrets"}
    ),
    (INTERNAL_COMPOSE, "factory-buckets"): frozenset(
        {"build", "depends_on", "dns", "environment", "networks", "restart", "secrets"}
    ),
    (INTERNAL_COMPOSE, "upload-bucket"): frozenset(
        {"build", "depends_on", "dns", "environment", "networks", "restart", "secrets", "volumes"}
    ),
    (INTERNAL_COMPOSE, "vllm"): frozenset(
        {
            "deploy",
            "entrypoint",
            "environment",
            "healthcheck",
            "image",
            "networks",
            "profiles",
            "secrets",
            "volumes",
        }
    ),
}
# product services: their exact keys (a subset of PRODUCT_KEYS plus `secrets` and `profiles`)
INTERNAL_PRODUCT_KEYS: dict[tuple[str, str], frozenset[str]] = {
    (INTERNAL_COMPOSE, "factory-api"): frozenset(
        {
            "build",
            "depends_on",
            "dns",
            "environment",
            "healthcheck",
            "networks",
            "ports",
            "secrets",
            "user",
            "volumes",
        }
    ),
    (INTERNAL_COMPOSE, "factory-web"): frozenset(
        {"build", "dns", "healthcheck", "networks", "ports", "user"}
    ),
    (INTERNAL_COMPOSE, "training-worker"): frozenset(
        {
            "build",
            "dns",
            "environment",
            "networks",
            "profiles",
            "restart",
            "secrets",
            "user",
            "volumes",
        }
    ),
    (INTERNAL_COMPOSE, "evaluation-worker"): frozenset(
        {
            "build",
            "dns",
            "environment",
            "networks",
            "profiles",
            "restart",
            "secrets",
            "user",
            "volumes",
        }
    ),
    # FTF-0801-P1: no Docker secret -- its one credential is its own Temporal client certificate.
    (INTERNAL_COMPOSE, "workflow-worker"): frozenset(
        {"build", "dns", "environment", "networks", "profiles", "restart", "user", "volumes"}
    ),
    # FTF-0809-P3 (Control-plane ruling 2026-12-02): plain keys only -- no profile, no device, no
    # pid; `tmpfs` holds only the liveness file, at exactly ORPHAN_SWEEPER_TMPFS.
    (INTERNAL_COMPOSE, "orphan-sweeper"): frozenset(
        {
            "build",
            "depends_on",
            "dns",
            "environment",
            "healthcheck",
            "networks",
            "restart",
            "secrets",
            "tmpfs",
            "user",
            "volumes",
        }
    ),
}
# FTF-H027-P3c-3a (Control-plane ruling 2026-12-09): the services built from the Factory's own
# images, and the one reused engine on a network that is not internal (the upload store's front
# door), forward no name -- `dns` is exactly their own loopback; no other service sets it.
INTERNAL_DNS = ["127.0.0.1"]
INTERNAL_DNS_SERVICES = frozenset(
    {
        "factory-api",
        "factory-web",
        "factory-migrate",
        "factory-buckets",
        "training-worker",
        "evaluation-worker",
        "orphan-sweeper",
        "upload-bucket",
        "seaweedfs-upload",
        "workflow-worker",
    }
)
ORPHAN_SWEEPER_TMPFS = ["/run/sovra-sweeper:size=64k,mode=0700,uid=10001,gid=10001"]
INTERNAL_SERVICE_NETWORKS: dict[tuple[str, str], frozenset[str]] = {
    (INTERNAL_COMPOSE, "postgres"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "seaweedfs-upload"): frozenset({"upload", "upload-edge"}),
    (INTERNAL_COMPOSE, "openbao"): frozenset({"secrets"}),
    (INTERNAL_COMPOSE, "mlflow-bucket"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "mlflow"): frozenset({"control", "data"}),
    (INTERNAL_COMPOSE, "redis"): frozenset({"review"}),
    (INTERNAL_COMPOSE, "opensearch"): frozenset({"review"}),
    (INTERNAL_COMPOSE, "argilla-server"): frozenset({"control", "data", "review"}),
    (INTERNAL_COMPOSE, "argilla-worker"): frozenset({"data", "review"}),
    (INTERNAL_COMPOSE, "temporal-schema"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "temporal"): frozenset({"control", "data"}),
    (INTERNAL_COMPOSE, "temporal-namespace"): frozenset({"control"}),
    (INTERNAL_COMPOSE, "factory-migrate"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "factory-buckets"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "upload-bucket"): frozenset({"upload"}),
    (INTERNAL_COMPOSE, "factory-api"): frozenset({"control", "data", "edge", "upload"}),
    (INTERNAL_COMPOSE, "factory-web"): frozenset({"edge"}),
    (INTERNAL_COMPOSE, "training-worker"): frozenset({"control", "data"}),
    (INTERNAL_COMPOSE, "evaluation-worker"): frozenset({"control", "data"}),
    (INTERNAL_COMPOSE, "orphan-sweeper"): frozenset({"data"}),
    (INTERNAL_COMPOSE, "workflow-worker"): frozenset({"control"}),
    (INTERNAL_COMPOSE, "vllm"): frozenset({"control"}),
}
FRONT_DOOR_NETWORKS = {
    "edge": frozenset({"factory-api", "factory-web"}),
    # FTF-R008-P2c-U: the upload store's own publishing network (no masquerade: no egress).
    "upload-edge": frozenset({"seaweedfs-upload"}),
}
UPLOAD_EDGE = {"driver_opts": {"com.docker.network.bridge.enable_ip_masquerade": "false"}}
NETWORK_MODE_NONE = frozenset(
    {
        (INTERNAL_COMPOSE, "seaweedfs-tls"),
        (INTERNAL_COMPOSE, "opensearch-tls-volume"),
        (INTERNAL_COMPOSE, "temporal-tls"),
        (INTERNAL_COMPOSE, "temporal-codec-key"),
    }
)
# FTF-R008-P1-F1 (P1a-2): every infrastructure service of the internal placement -> its exact Docker
# secret set, raw (short syntax, the name only) and resolved (source and /run/secrets/<source>, no
# renamed target). A service not listed holds none. Postgres holds the role passwords its init
# script sets; each store and component only its own credentials.
INFRA_SECRETS: dict[tuple[str, str], frozenset[str]] = {
    (INTERNAL_COMPOSE, "postgres"): frozenset(
        {
            "sovra_db_superuser",
            "sovra_db_factory_migrate",
            "sovra_db_temporal",
            "sovra_db_mlflow",
            "sovra_db_argilla",
        }
    ),
    (INTERNAL_COMPOSE, "seaweedfs-mlflow"): frozenset(
        {"sovra_s3_mlflow_access_key", "sovra_s3_mlflow_secret_key"}
    ),
    (INTERNAL_COMPOSE, "seaweedfs-factory"): frozenset(
        {"sovra_s3_factory_access_key", "sovra_s3_factory_secret_key"}
    ),
    (INTERNAL_COMPOSE, "seaweedfs-upload"): frozenset(
        {
            "sovra_s3_upload_api_access_key",
            "sovra_s3_upload_api_secret_key",
            "sovra_s3_upload_reader_access_key",
            "sovra_s3_upload_reader_secret_key",
        }
    ),
    (INTERNAL_COMPOSE, "upload-bucket"): frozenset(
        {"sovra_s3_upload_api_access_key", "sovra_s3_upload_api_secret_key"}
    ),
    (INTERNAL_COMPOSE, "mlflow-bucket"): frozenset(
        {"sovra_s3_mlflow_access_key", "sovra_s3_mlflow_secret_key"}
    ),
    (INTERNAL_COMPOSE, "mlflow"): frozenset(
        {
            "sovra_db_mlflow",
            "sovra_s3_mlflow_access_key",
            "sovra_s3_mlflow_secret_key",
            "sovra_mlflow_admin_password",
            "sovra_mlflow_factory_password",
            "sovra_mlflow_flask_secret_key",
            "sovra_mlflow_kek_passphrase",
        }
    ),
    (INTERNAL_COMPOSE, "redis"): frozenset({"sovra_redis_argilla"}),
    (INTERNAL_COMPOSE, "opensearch"): frozenset(
        {"sovra_opensearch_admin", "sovra_opensearch_argilla"}
    ),
    (INTERNAL_COMPOSE, "argilla-server"): frozenset(
        {
            "sovra_argilla_auth_secret_key",
            "sovra_argilla_owner_api_key",
            "sovra_argilla_owner_password",
            "sovra_db_argilla",
            "sovra_opensearch_argilla",
            "sovra_redis_argilla",
        }
    ),
    (INTERNAL_COMPOSE, "argilla-worker"): frozenset(
        {
            "sovra_argilla_auth_secret_key",
            "sovra_argilla_owner_api_key",
            "sovra_argilla_owner_password",
            "sovra_db_argilla",
            "sovra_opensearch_argilla",
            "sovra_redis_argilla",
        }
    ),
    (INTERNAL_COMPOSE, "temporal-schema"): frozenset({"sovra_db_temporal"}),
    (INTERNAL_COMPOSE, "temporal"): frozenset({"sovra_db_temporal"}),
    (INTERNAL_COMPOSE, "factory-migrate"): frozenset(
        {"sovra_db_factory_migrate", "sovra_db_sovra_app"}
    ),
    (INTERNAL_COMPOSE, "factory-buckets"): frozenset(
        {"sovra_s3_factory_access_key", "sovra_s3_factory_secret_key"}
    ),
    (INTERNAL_COMPOSE, "vllm"): frozenset({"sovra_vllm_api_key"}),
}
# FTF-R008-P1-F1 (A3): every infrastructure `build:` of the internal placement, exactly. Raw as
# written; resolved with the context relative to the repository root (made absolute to compare).
INFRA_BUILDS_RAW: dict[str, object] = {
    "openbao": "./openbao",
    "mlflow": "./mlflow",
    "mlflow-bucket": "./mlflow",
    "factory-migrate": {"context": "../..", "dockerfile": "infra/internal/factory/Dockerfile"},
    "factory-buckets": {"context": "../..", "dockerfile": "infra/internal/factory/Dockerfile"},
    "upload-bucket": {"context": "../..", "dockerfile": "infra/internal/factory/Dockerfile"},
}
INFRA_BUILDS_RESOLVED: dict[str, dict[str, str]] = {
    "openbao": {"context": "infra/internal/openbao", "dockerfile": "Dockerfile"},
    "mlflow": {"context": "infra/internal/mlflow", "dockerfile": "Dockerfile"},
    "mlflow-bucket": {"context": "infra/internal/mlflow", "dockerfile": "Dockerfile"},
    "factory-migrate": {"context": "", "dockerfile": "infra/internal/factory/Dockerfile"},
    "factory-buckets": {"context": "", "dockerfile": "infra/internal/factory/Dockerfile"},
    "upload-bucket": {"context": "", "dockerfile": "infra/internal/factory/Dockerfile"},
}
# product service -> its only secrets (its own credentials, nothing else)
PRODUCT_SECRETS: dict[tuple[str, str], frozenset[str]] = {
    (INTERNAL_COMPOSE, "factory-api"): frozenset(
        {
            "sovra_db_sovra_app",
            "sovra_oidc_client_secret",
            "sovra_session_signing_key",
            # FTF-R008-P2c-U: the API's own identity on the upload store (upload-api)
            "sovra_s3_upload_api_access_key",
            "sovra_s3_upload_api_secret_key",
        }
    ),
    (INTERNAL_COMPOSE, "factory-web"): frozenset(),
    (INTERNAL_COMPOSE, "training-worker"): frozenset(
        {
            "sovra_db_sovra_app",
            "sovra_s3_factory_access_key",
            "sovra_s3_factory_secret_key",
            # FTF-0715-P3: the adapter package key, the training worker's own
            "sovra_adapter_package_sse_c_key",
        }
    ),
    (INTERNAL_COMPOSE, "evaluation-worker"): frozenset(
        {
            "sovra_db_sovra_app",
            "sovra_evaluation_sse_c_key",
            "sovra_s3_factory_access_key",
            "sovra_s3_factory_secret_key",
        }
    ),
    (INTERNAL_COMPOSE, "orphan-sweeper"): frozenset({"sovra_db_sovra_app"}),
    (INTERNAL_COMPOSE, "workflow-worker"): frozenset(),
}
# product service -> every interpolated value it may hold: field path -> exact literal
PRODUCT_INTERPOLATIONS: dict[tuple[str, str], dict[str, str]] = {
    (INTERNAL_COMPOSE, "factory-api"): {
        "volumes.0.source": "${SOVRA_BOUNDARY_MANIFEST:-./boundary.json}",
        "environment.SOVRA_ENVIRONMENT": "${SOVRA_ENVIRONMENT:?set the deployment environment}",
        "environment.SOVRA_DATABASE_PASSWORD_SECRET_REF": "${SOVRA_DATABASE_PASSWORD_SECRET_REF:?}",
        "environment.SOVRA_LITELLM_GATEWAY_URL": "${SOVRA_LITELLM_GATEWAY_URL:?}",
        "environment.SOVRA_LITELLM_API_KEY_SECRET_REF": "${SOVRA_LITELLM_API_KEY_SECRET_REF:?}",
        "environment.SOVRA_PRIVACY_POLICY": "${SOVRA_PRIVACY_POLICY:?}",
        "environment.SOVRA_TLS_VERIFY": "${SOVRA_TLS_VERIFY:?}",
        "environment.SOVRA_MAX_TRAINING_BUDGET_USD": "${SOVRA_MAX_TRAINING_BUDGET_USD:?}",
        "environment.SOVRA_OIDC_ISSUER": "${SOVRA_OIDC_ISSUER:?}",
        "environment.SOVRA_OIDC_CLIENT_ID": "${SOVRA_OIDC_CLIENT_ID:?}",
        "environment.SOVRA_OIDC_CLIENT_SECRET_REF": "${SOVRA_OIDC_CLIENT_SECRET_REF:?}",
        "environment.SOVRA_OIDC_REDIRECT_URI": "${SOVRA_OIDC_REDIRECT_URI:?}",
        "environment.SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "${SOVRA_OIDC_AUTHORIZATION_ENDPOINT:?}",
        "environment.SOVRA_OIDC_TOKEN_ENDPOINT": "${SOVRA_OIDC_TOKEN_ENDPOINT:?}",
        "environment.SOVRA_OIDC_JWKS_URI": "${SOVRA_OIDC_JWKS_URI:?}",
        "environment.SOVRA_OIDC_ALLOWED_ORIGIN": "${SOVRA_PUBLIC_WEB_ORIGIN:?set the web UI origin browsers use}",
        "environment.SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "${SOVRA_SESSION_SIGNING_KEY_SECRET_REF:?}",
        "ports.0": "${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:8080:8080",
    },
    (INTERNAL_COMPOSE, "factory-web"): {
        "build.args.NEXT_PUBLIC_API_BASE_URL": "${SOVRA_PUBLIC_API_URL:?set the API URL browsers use}",
        "ports.0": "${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:3000:3000",
    },
    (INTERNAL_COMPOSE, "training-worker"): {
        "volumes.0.source": "${SOVRA_BOUNDARY_MANIFEST:-./boundary.json}",
        "environment.SOVRA_TRAINING_WORKER_ID": "${SOVRA_TRAINING_WORKER_ID:-training-worker}",
    },
    (INTERNAL_COMPOSE, "evaluation-worker"): {
        "volumes.0.source": "${SOVRA_BOUNDARY_MANIFEST:-./boundary.json}",
        "environment.SOVRA_EVALUATION_WORKER_ID": "${SOVRA_EVALUATION_WORKER_ID:-evaluation-worker}",
    },
    (INTERNAL_COMPOSE, "orphan-sweeper"): {
        "volumes.0.source": "${SOVRA_BOUNDARY_MANIFEST:-./boundary.json}",
        "environment.SOVRA_SWEEP_ORGANIZATIONS": "${SOVRA_SWEEP_ORGANIZATIONS:-}",
        "environment.SOVRA_SWEEP_EVERY_SECONDS": "${SOVRA_SWEEP_EVERY_SECONDS:-60}",
    },
    (INTERNAL_COMPOSE, "workflow-worker"): {
        "volumes.0.source": "${SOVRA_BOUNDARY_MANIFEST:-./boundary.json}",
    },
}
FRONT_DOOR_PORTS_RAW: dict[tuple[str, str], list[object]] = {
    (INTERNAL_COMPOSE, "factory-api"): ["${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:8080:8080"],
    (INTERNAL_COMPOSE, "factory-web"): ["${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:3000:3000"],
    (INTERNAL_COMPOSE, "seaweedfs-upload"): ["${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:8333:8333"],
}
# FTF-R008-P2c-U: the one interpolation an infrastructure service may hold outside a required
# environment variable -- the upload store's front-door port, on the same operator-chosen host
# address as the API's and the web UI's -- by exact (field, literal).
INFRA_INTERPOLATIONS: dict[tuple[str, str], dict[str, str]] = {
    (INTERNAL_COMPOSE, "seaweedfs-upload"): {
        "ports.0": "${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:8333:8333"
    },
}
FRONT_DOOR_PORTS_RESOLVED: dict[tuple[str, str], list[object]] = {
    (INTERNAL_COMPOSE, "factory-api"): [
        {
            "mode": "ingress",
            "host_ip": "127.0.0.1",
            "target": 8080,
            "published": "8080",
            "protocol": "tcp",
        }
    ],
    (INTERNAL_COMPOSE, "factory-web"): [
        {
            "mode": "ingress",
            "host_ip": "127.0.0.1",
            "target": 3000,
            "published": "3000",
            "protocol": "tcp",
        }
    ],
    (INTERNAL_COMPOSE, "seaweedfs-upload"): [
        {
            "mode": "ingress",
            "host_ip": "127.0.0.1",
            "target": 8333,
            "published": "8333",
            "protocol": "tcp",
        }
    ],
}
SERVICE_PROFILES: dict[tuple[str, str], list[str]] = {
    (INTERNAL_COMPOSE, "training-worker"): ["jobs"],
    (INTERNAL_COMPOSE, "evaluation-worker"): ["jobs"],
    (INTERNAL_COMPOSE, "workflow-worker"): ["jobs"],
    (INTERNAL_COMPOSE, "vllm"): ["gpu"],
}
VLLM_DEPLOY_RAW = {
    "resources": {
        "reservations": {"devices": [{"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}]}
    }
}
VLLM_DEPLOY_RESOLVED = {
    "resources": {
        "reservations": {"devices": [{"capabilities": ["gpu"], "driver": "nvidia", "count": 1}]}
    },
    "placement": {},
}
INTERNAL_BUILDS_RAW: dict[str, object] = {
    "factory-api": {"context": "../..", "dockerfile": "infra/internal/factory/Dockerfile"},
    "factory-web": {
        "context": "../..",
        "dockerfile": "infra/internal/web/Dockerfile",
        "args": {
            "NEXT_PUBLIC_API_BASE_URL": "${SOVRA_PUBLIC_API_URL:?set the API URL browsers use}",
            # FTF-R008-P2c-U: the upload store's one origin, a literal (it is the API's
            # SOVRA_UPLOAD_S3_ENDPOINT; no operator variable can make them differ).
            "NEXT_PUBLIC_UPLOAD_ORIGIN": "https://seaweedfs-upload:8333",
        },
    },
    "training-worker": {"context": "../..", "dockerfile": "infra/internal/factory/Dockerfile"},
    "evaluation-worker": {"context": "../..", "dockerfile": "infra/internal/factory/Dockerfile"},
    "orphan-sweeper": {"context": "../..", "dockerfile": "infra/internal/factory/Dockerfile"},
    "workflow-worker": {"context": "../..", "dockerfile": "infra/internal/factory/Dockerfile"},
}
# resolved: the context is the repository root (made absolute before comparing)
INTERNAL_BUILDS_RESOLVED: dict[str, object] = {
    "factory-api": {"context": "", "dockerfile": "infra/internal/factory/Dockerfile"},
    "factory-web": {
        "context": "",
        "dockerfile": "infra/internal/web/Dockerfile",
        "args": {
            "NEXT_PUBLIC_API_BASE_URL": "resolved-config-check",
            "NEXT_PUBLIC_UPLOAD_ORIGIN": "https://seaweedfs-upload:8333",
        },
    },
    "training-worker": {"context": "", "dockerfile": "infra/internal/factory/Dockerfile"},
    "evaluation-worker": {"context": "", "dockerfile": "infra/internal/factory/Dockerfile"},
    "orphan-sweeper": {"context": "", "dockerfile": "infra/internal/factory/Dockerfile"},
    "workflow-worker": {"context": "", "dockerfile": "infra/internal/factory/Dockerfile"},
}
# FTF-R008-P1-F1 (P1a-1): an internal network of this file is exactly internal AND gateway-isolated,
# so the host has no address on the bridge and cannot reach a store directly; no IPv6 (enable_ipv6
# absent), so there is no IPv6 gateway. The other compose files keep `{internal: true}`.
INTERNAL_ISOLATED: dict[str, object] = {
    "internal": True,
    "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
}
# FTF-H027-P3b: each internal network has a fixed subnet, so the committed boundary manifest
# (infra/internal/boundary.json) declares every component on exactly the networks it is reached on.
INTERNAL_TOP_NETWORKS: dict[str, dict[str, Any]] = {
    "edge": {},
    "upload-edge": UPLOAD_EDGE,
    "data": {**INTERNAL_ISOLATED, "ipam": {"config": [{"subnet": "10.231.0.0/24"}]}},
    "control": {**INTERNAL_ISOLATED, "ipam": {"config": [{"subnet": "10.231.1.0/24"}]}},
    "review": {**INTERNAL_ISOLATED, "ipam": {"config": [{"subnet": "10.231.2.0/24"}]}},
    "secrets": {**INTERNAL_ISOLATED, "ipam": {"config": [{"subnet": "10.231.4.0/24"}]}},
    "upload": {**INTERNAL_ISOLATED, "ipam": {"config": [{"subnet": "10.231.5.0/24"}]}},
}
INTERNAL_TOP_VOLUMES = {
    "postgres_data": None,
    "seaweedfs_mlflow_data": None,
    "seaweedfs_factory_data": None,
    "seaweedfs_tls_mlflow": None,
    "seaweedfs_tls_factory": None,
    "seaweedfs_upload_data": None,
    "seaweedfs_tls_upload": None,
    "seaweedfs_upload_ca": None,
    "openbao_data": None,
    "opensearch_tls": None,
    "opensearch_ca": None,
    "opensearch_data": None,
    "temporal_tls_server": None,
    "temporal_tls_factory": None,
    "temporal_tls_workflow": None,
    "temporal_tls_admin": None,
    "temporal_codec_key": None,
    "vllm_models": None,
}
INTERNAL_TOP_SECRETS = {
    "sovra_db_superuser": {"environment": "SOVRA_DB_SUPERUSER_PASSWORD"},
    "sovra_db_factory_migrate": {"environment": "SOVRA_DB_FACTORY_MIGRATE_PASSWORD"},
    "sovra_db_sovra_app": {"environment": "SOVRA_DB_SOVRA_APP_PASSWORD"},
    "sovra_db_temporal": {"environment": "SOVRA_DB_TEMPORAL_PASSWORD"},
    "sovra_db_mlflow": {"environment": "SOVRA_DB_MLFLOW_PASSWORD"},
    "sovra_db_argilla": {"environment": "SOVRA_DB_ARGILLA_PASSWORD"},
    "sovra_s3_mlflow_access_key": {"environment": "SOVRA_S3_MLFLOW_ACCESS_KEY"},
    "sovra_s3_mlflow_secret_key": {"environment": "SOVRA_S3_MLFLOW_SECRET_KEY"},
    "sovra_s3_factory_access_key": {"environment": "SOVRA_S3_FACTORY_ACCESS_KEY"},
    "sovra_s3_factory_secret_key": {"environment": "SOVRA_S3_FACTORY_SECRET_KEY"},
    "sovra_s3_upload_api_access_key": {"environment": "SOVRA_S3_UPLOAD_API_ACCESS_KEY"},
    "sovra_s3_upload_api_secret_key": {"environment": "SOVRA_S3_UPLOAD_API_SECRET_KEY"},
    "sovra_s3_upload_reader_access_key": {"environment": "SOVRA_S3_UPLOAD_READER_ACCESS_KEY"},
    "sovra_s3_upload_reader_secret_key": {"environment": "SOVRA_S3_UPLOAD_READER_SECRET_KEY"},
    "sovra_mlflow_admin_password": {"environment": "SOVRA_MLFLOW_ADMIN_PASSWORD"},
    "sovra_mlflow_factory_password": {"environment": "SOVRA_MLFLOW_FACTORY_PASSWORD"},
    "sovra_mlflow_flask_secret_key": {"environment": "SOVRA_MLFLOW_FLASK_SECRET_KEY"},
    "sovra_mlflow_kek_passphrase": {"environment": "SOVRA_MLFLOW_KEK_PASSPHRASE"},
    "sovra_redis_argilla": {"environment": "SOVRA_REDIS_ARGILLA_PASSWORD"},
    "sovra_opensearch_admin": {"environment": "SOVRA_OPENSEARCH_ADMIN_PASSWORD"},
    "sovra_opensearch_argilla": {"environment": "SOVRA_OPENSEARCH_ARGILLA_PASSWORD"},
    "sovra_argilla_auth_secret_key": {"environment": "SOVRA_ARGILLA_AUTH_SECRET_KEY"},
    "sovra_argilla_owner_password": {"environment": "SOVRA_ARGILLA_OWNER_PASSWORD"},
    "sovra_argilla_owner_api_key": {"environment": "SOVRA_ARGILLA_OWNER_API_KEY"},
    "sovra_oidc_client_secret": {"environment": "SOVRA_OIDC_CLIENT_SECRET"},
    "sovra_session_signing_key": {"environment": "SOVRA_SESSION_SIGNING_KEY"},
    "sovra_evaluation_sse_c_key": {"environment": "SOVRA_EVALUATION_SSE_C_KEY"},
    "sovra_adapter_package_sse_c_key": {"environment": "SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"},
    "sovra_vllm_api_key": {"environment": "SOVRA_VLLM_API_KEY"},
}
INTERNAL_POSTGRES_IMAGE = (
    "postgres@sha256:075f7ba66bc9b3ce7d6b8b635208ff61cd7cf1a67d71ec530eec5d7ae0cbe571"
)
# the only variables `docker compose config` needs to render this file (placeholders, never used)
INTERNAL_RESOLVE_ENV = {
    k: "resolved-config-check"
    for k in [
        "SOVRA_DATABASE_PASSWORD_SECRET_REF",
        "SOVRA_ENVIRONMENT",
        "SOVRA_LITELLM_API_KEY_SECRET_REF",
        "SOVRA_LITELLM_GATEWAY_URL",
        "SOVRA_MAX_TRAINING_BUDGET_USD",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT",
        "SOVRA_OIDC_CLIENT_ID",
        "SOVRA_OIDC_CLIENT_SECRET_REF",
        "SOVRA_OIDC_ISSUER",
        "SOVRA_OIDC_JWKS_URI",
        "SOVRA_OIDC_REDIRECT_URI",
        "SOVRA_OIDC_TOKEN_ENDPOINT",
        "SOVRA_PRIVACY_POLICY",
        "SOVRA_PUBLIC_API_URL",
        "SOVRA_PUBLIC_WEB_ORIGIN",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF",
        "SOVRA_TLS_VERIFY",
    ]
}
INTERNAL_RESOLVE_PROFILES = ["gpu", "jobs"]

INTERNAL_TOP_RESOLVED_NETWORKS = {
    n: (
        {"name": f"sovra-internal_{n}", "ipam": {}, **v}
        if v
        else {"name": f"sovra-internal_{n}", "ipam": {}}
    )
    for n, v in INTERNAL_TOP_NETWORKS.items()
}
INTERNAL_TOP_RESOLVED_SECRETS = {
    k: {"name": f"sovra-internal_{k}", **v} for k, v in INTERNAL_TOP_SECRETS.items()
}
ALLOWED_COMPOSE_FILES[INTERNAL_COMPOSE] = ("sovra-internal", INTERNAL_SERVICES, INTERNAL_PRODUCTS)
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
PRODUCT_EXTRA_KEYS = frozenset({"secrets", "profiles", "tmpfs", "dns"})
VLLM = (INTERNAL_COMPOSE, "vllm")
# An environment key that names a credential; a *_SECRET_REF is a reference, never the value.
_CREDENTIAL_ENV = re.compile(r"PASS|SECRET|TOKEN|API_KEY|ACCESS_KEY|PRIVATE|CREDENTIAL", re.I)
# FTF-H027-P3b: SOVRA_PRIVATE_BOUNDARY names the mounted manifest's path, not a credential.
_NOT_A_CREDENTIAL = re.compile(r"_SECRET_REF$|^SOVRA_OIDC_TOKEN_ENDPOINT$|^SOVRA_PRIVATE_BOUNDARY$")


def _dollar_paths(node: object, path: str = "") -> list[tuple[str, str]]:
    """Every string holding a `$`, with its dotted field path."""
    if isinstance(node, dict):
        return [p for k, v in node.items() for p in _dollar_paths(v, f"{path}.{k}" if path else k)]
    if isinstance(node, list):
        return [p for i, v in enumerate(node) for p in _dollar_paths(v, f"{path}.{i}")]
    return [(path, node)] if isinstance(node, str) and "$" in node else []


def _network_names(networks: object) -> frozenset[str] | None:
    if isinstance(networks, list) and all(isinstance(n, str) for n in networks):
        return frozenset(networks)
    if isinstance(networks, dict) and all(v is None for v in networks.values()):
        return frozenset(networks)
    return None


def internal_network_violations(rel: str, name: str, keys: dict[str, Any]) -> list[str]:
    if (rel, name) in NETWORK_MODE_NONE:
        return []
    networks = keys.get("networks")
    names = _network_names(networks)
    expected = INTERNAL_SERVICE_NETWORKS.get((rel, name))
    found = []
    if names is None or expected is None or names != expected:
        found.append(f"{name}: networks {networks!r} are not exactly {expected!r}")
    for net, members in FRONT_DOOR_NETWORKS.items():
        if names is not None and (net in names) != (name in members):
            found.append(f"{name}: {net} membership differs from the front doors {sorted(members)}")
    dns = INTERNAL_DNS if rel == INTERNAL_COMPOSE and name in INTERNAL_DNS_SERVICES else None
    if keys.get("dns") != dns:
        found.append(f"{name}: dns {keys.get('dns')!r} is not {dns!r}")
    return found


def _secret_violations(
    name: str, held: object, expected: frozenset[str], *, resolved: bool
) -> list[str]:
    entries = held or []
    if not isinstance(entries, list):
        return [f"{name}: secrets {entries!r} are not a list"]
    found = []
    names = set()
    for x in entries:
        if resolved:
            ok = (
                isinstance(x, dict)
                and set(x) == {"source", "target"}
                and x["target"] == f"/run/secrets/{x['source']}"
            )
            names.add(x.get("source") if isinstance(x, dict) else x)
        else:
            ok = isinstance(x, str)
            names.add(x if isinstance(x, str) else (x or {}).get("source"))
        if not ok:
            found.append(f"{name}: secret entry {x!r} is not the plain short form")
    if names != expected or len(entries) != len(names):
        found.append(
            f"{name}: secrets {sorted(map(str, names))} are not exactly {sorted(expected)}"
        )
    return found


def internal_infra_violations(
    rel: str, name: str, keys: dict[str, Any], *, resolved: bool, repo: Path
) -> list[str]:
    """P1-F1: an infrastructure service's exact secret set and exact build (A3)."""
    if rel != INTERNAL_COMPOSE:
        return []
    found = _secret_violations(
        name, keys.get("secrets"), INFRA_SECRETS.get((rel, name), frozenset()), resolved=resolved
    )
    if resolved:
        want = INFRA_BUILDS_RESOLVED.get(name)
        expected: object = (
            None
            if want is None
            else {**want, "context": str(repo / want["context"]) if want["context"] else str(repo)}
        )
    else:
        expected = INFRA_BUILDS_RAW.get(name)
    if keys.get("build") != expected:
        found.append(f"{name}: build {keys.get('build')!r} is not {expected!r}")
    return found


def internal_product_violations(
    name: str, keys: dict[str, Any], *, resolved: bool, repo: Path, rel: str
) -> list[str]:
    pair = (rel, name)
    found: list[str] = []
    expected_keys = INTERNAL_PRODUCT_KEYS.get(pair)
    if expected_keys is None or not expected_keys <= PRODUCT_KEYS | PRODUCT_EXTRA_KEYS:
        found.append(f"{name}: no product key list for this file")
    elif set(keys) != expected_keys:
        found.append(f"{name}: keys {sorted(set(keys) ^ expected_keys)} differ from its list")
    if not resolved:
        got = dict(_dollar_paths(keys))
        if got != PRODUCT_INTERPOLATIONS.get(pair, {}):
            found.append(f"{name}: interpolation {got!r} is not its enumerated set")
    user = keys.get("user")
    if not isinstance(user, str) or _PRODUCT_USER.match(user) is None:
        found.append(f"{name}: user {user!r} is not a literal non-zero uid:gid")
    secrets_held = {
        x if isinstance(x, str) else (x or {}).get("source") for x in keys.get("secrets") or []
    }
    if secrets_held != PRODUCT_SECRETS.get(pair, frozenset()):
        found.append(f"{name}: secrets {sorted(map(str, secrets_held))} are not exactly its own")
    environment = keys.get("environment") or {}
    for key in environment if isinstance(environment, dict) else ["<list>"]:
        if _CREDENTIAL_ENV.search(str(key)) and not _NOT_A_CREDENTIAL.search(str(key)):
            found.append(f"{name}: credential {key} in an environment value")
    ports = (FRONT_DOOR_PORTS_RESOLVED if resolved else FRONT_DOOR_PORTS_RAW).get(pair, [])
    if (keys.get("ports") or []) != ports:
        found.append(f"{name}: ports {keys.get('ports')!r} are not {ports!r}")
    if keys.get("profiles") != SERVICE_PROFILES.get(pair):
        found.append(f"{name}: profiles {keys.get('profiles')!r} are not its profiles")
    tmpfs = ORPHAN_SWEEPER_TMPFS if pair == (INTERNAL_COMPOSE, "orphan-sweeper") else None
    if keys.get("tmpfs") != tmpfs:
        found.append(f"{name}: tmpfs {keys.get('tmpfs')!r} is not {tmpfs!r}")
    build = INTERNAL_BUILDS_RAW.get(name)
    if resolved and isinstance(INTERNAL_BUILDS_RESOLVED.get(name), dict):
        build = {**INTERNAL_BUILDS_RESOLVED[name], "context": str(repo)}  # type: ignore[dict-item]
    if keys.get("build") != build:
        found.append(f"{name}: build {keys.get('build')!r} is not an allowed build")
    found.extend(internal_network_violations(rel, name, keys))
    return found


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
            allowed_vars = INFRA_INTERPOLATIONS.get((rel, name), {})
            outside = [
                (path, value)
                for path, value in _dollar_paths(
                    {k: v for k, v in keys.items() if k != "environment"}
                )
                if allowed_vars.get(path) != value
            ]
            env_text = _REQUIRED_VAR.sub("", json.dumps(keys.get("environment")))
            if outside or "$" in env_text:
                found.append(f"{name}: variable interpolation other than a required env variable")
        if rel in ENUMERATED_NETWORK_FILES:
            # FTF-R008-P2c-U: an infrastructure service publishes only a declared front door's port.
            ports = (FRONT_DOOR_PORTS_RESOLVED if resolved else FRONT_DOOR_PORTS_RAW).get(
                (rel, name), []
            )
            if (keys.get("ports") or []) != ports:
                found.append(f"{name}: ports {keys.get('ports')!r} are not {ports!r}")
        networks = keys.get("networks")
        if rel in ENUMERATED_NETWORK_FILES:
            found.extend(internal_network_violations(rel, name, keys))
            found.extend(internal_infra_violations(rel, name, keys, resolved=resolved, repo=repo))
            if keys.get("profiles") != SERVICE_PROFILES.get((rel, name)):
                found.append(f"{name}: profiles {keys.get('profiles')!r} are not its profiles")
            if "deploy" in keys and (
                (rel, name) != VLLM
                or keys["deploy"] != (VLLM_DEPLOY_RESOLVED if resolved else VLLM_DEPLOY_RAW)
            ):
                found.append(f"{name}: deploy {keys['deploy']!r} is not the one NVIDIA reservation")
        elif networks is not None and networks not in ({"default": None}, ["default"]):
            found.append(f"{name}: networks {networks!r} is not the default network")
        return found
    if rel in ENUMERATED_NETWORK_FILES:
        return found + internal_product_violations(
            name, keys, resolved=resolved, repo=repo, rel=rel
        )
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


def resolved_internal_doc(repo: Path) -> dict[str, Any] | None:
    """The internal placement as `docker compose config` resolves it (both profiles)."""
    env = {**os.environ, **RESOLVE_ENV, **INTERNAL_RESOLVE_ENV}
    profiles = [arg for p in INTERNAL_RESOLVE_PROFILES for arg in ("--profile", p)]
    done = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(repo / INTERNAL_COMPOSE),
            *profiles,
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )
    return json.loads(done.stdout) if done.returncode == 0 else None


def resolved_violations(repo: Path) -> list[str]:
    """The same allow-list applied to what Compose itself resolves for each allowed file."""
    found: list[str] = []
    env = {**os.environ, **RESOLVE_ENV, **INTERNAL_RESOLVE_ENV}
    for rel in ALLOWED_COMPOSE_FILES:
        profiles = [
            arg
            for p in (INTERNAL_RESOLVE_PROFILES if rel == INTERNAL_COMPOSE else [])
            for arg in ("--profile", p)
        ]
        done = subprocess.run(
            ["docker", "compose", "-f", str(repo / rel), *profiles, "config", "--format", "json"],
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
        # P1-F1 (P1a-1): the gateway isolation removed, IPv6 turned on, or the mode changed
        ("D190", lambda c: c["networks"].update(data={"internal": True})),
        (
            "D191",
            lambda c: c["networks"]["control"].__setitem__("enable_ipv6", True),
        ),
        (
            "D192",
            lambda c: c["networks"].update(
                review={
                    "internal": True,
                    "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "nat"},
                }
            ),
        ),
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
    check(
        "D134",
        "every enumerated top-level network is internal except the front-door network",
        all(
            # FTF-H027-P3b: an internal network may add only its fixed subnet
            {k: x for k, x in v.items() if k != "ipam"} == INTERNAL_ISOLATED
            or (n == "edge" and v == {})
            or (n == "upload-edge" and v == UPLOAD_EDGE)
            for n, v in INTERNAL_TOP_NETWORKS.items()
        )
        and FRONT_DOOR_NETWORKS
        == {
            "edge": frozenset({"factory-api", "factory-web"}),
            "upload-edge": frozenset({"seaweedfs-upload"}),
        },
    )
    p1b_faults: list[tuple[str, Callable[[dict[str, Any]], None]]] = [
        # (A) secrets: own credentials only, never a credential in an environment value
        (
            "D135",
            lambda c: c["services"]["factory-api"]["secrets"].append("sovra_db_factory_migrate"),
        ),
        (
            "D136",
            lambda c: c["services"]["training-worker"]["secrets"].append("sovra_db_superuser"),
        ),
        ("D137", lambda c: c["services"]["factory-web"].update(secrets=["sovra_db_sovra_app"])),
        (
            "D138",
            lambda c: c["services"]["factory-api"]["environment"].update(SOVRA_DB_PASSWORD="x"),
        ),
        (
            "D139",
            lambda c: c["services"]["evaluation-worker"]["environment"].update(
                SOVRA_S3_SECRET_KEY="${SOVRA_S3_SECRET_KEY:?}"
            ),
        ),
        # (B) interpolation: only the enumerated (field, literal) set
        ("D140", lambda c: c["services"]["factory-api"].update(user="${SOVRA_API_UID:?}")),
        (
            "D141",
            lambda c: c["services"]["factory-web"].update(
                ports=["${SOVRA_FRONT_DOOR_ADDRESS:-0.0.0.0}:3000:3000"]
            ),
        ),
        (
            "D142",
            lambda c: c["services"]["training-worker"]["environment"].update(
                SOVRA_TRAINING_WORKER_ID="${SOVRA_TRAINING_WORKER_ID:-root}"
            ),
        ),
        ("D143", lambda c: c["services"]["training-worker"].update(volumes=["${SOVRA_DIR:?}:/x"])),
        (
            "D144",
            lambda c: c["services"]["factory-api"]["environment"].update(
                SOVRA_EXTRA="${SOVRA_EXTRA:?}"
            ),
        ),
        (
            "D145",
            lambda c: c["services"]["factory-web"]["build"].update(
                context="${SOVRA_BUILD_CONTEXT:-../..}"
            ),
        ),
        # (C) profiles
        ("D146", lambda c: c["services"]["training-worker"].update(profiles=["default"])),
        ("D147", lambda c: c["services"]["factory-api"].update(profiles=["jobs"])),
        ("D148", lambda c: c["services"]["factory-web"].update(profiles=["gpu"])),
        ("D149", lambda c: c["services"]["vllm"].update(profiles=["jobs"])),
        ("D150", lambda c: c["services"]["postgres"].update(profiles=["gpu"])),
        # (D) GPU: the one exact reservation, on vllm only
        (
            "D151",
            lambda c: c["services"]["vllm"]["deploy"]["resources"]["reservations"]["devices"][
                0
            ].update(count=2),
        ),
        ("D152", lambda c: c["services"]["vllm"].update(privileged=True)),
        ("D153", lambda c: c["services"]["vllm"].update(runtime="nvidia")),
        ("D154", lambda c: c["services"]["vllm"].update(cap_add=["SYS_ADMIN"])),
        (
            "D155",
            lambda c: c["services"]["training-worker"].update(
                deploy=copy.deepcopy(VLLM_DEPLOY_RAW)
            ),
        ),
        (
            "D156",
            lambda c: c["services"]["factory-migrate"].update(
                deploy=copy.deepcopy(VLLM_DEPLOY_RAW)
            ),
        ),
        # (E) networks: edge is exactly the two front doors
        ("D157", lambda c: c["services"]["training-worker"]["networks"].append("edge")),
        ("D158", lambda c: c["services"]["factory-web"].update(networks=["data"])),
        ("D159", lambda c: c["networks"].update(edge={"driver_opts": {"x": "y"}})),
        ("D160", lambda c: c["services"]["vllm"]["networks"].append("edge")),
        # products keep every older product rule
        ("D161", lambda c: c["services"]["factory-api"].update(user="0:0")),
        ("D162", lambda c: c["services"]["factory-web"].pop("user")),
        ("D163", lambda c: c["services"]["factory-api"].update(entrypoint=["/bin/sh"])),
        ("D164", lambda c: c["services"]["evaluation-worker"].update(network_mode="host")),
        (
            "D165",
            lambda c: c["services"]["factory-web"].update(volumes=["/var/run/docker.sock:/s"]),
        ),
        ("D166", lambda c: c["services"]["factory-api"].update(ports=["8080:8080", "5678:5678"])),
        ("D167", lambda c: c["services"]["training-worker"].update(ports=["9000:9000"])),
        # FTF-R008-P2c-U: the upload store (the third front door) and its CORS one-shot.
        ("D199", lambda c: c["services"]["seaweedfs-upload"].update(ports=["0.0.0.0:8333:8333"])),
        (
            "D200",
            lambda c: c["services"]["seaweedfs-factory"].update(
                ports=["${SOVRA_FRONT_DOOR_ADDRESS:-127.0.0.1}:8333:8333"]
            ),
        ),
        ("D201", lambda c: c["networks"].update({"upload-edge": {}})),
        (
            "D202",
            lambda c: c["services"]["seaweedfs-upload"]["secrets"].append(
                "sovra_s3_factory_access_key"
            ),
        ),
        ("D203", lambda c: c["services"]["factory-web"]["networks"].append("upload-edge")),
        (
            "D204",
            lambda c: c["services"]["factory-web"]["build"]["args"].update(
                NEXT_PUBLIC_UPLOAD_ORIGIN="${SOVRA_PUBLIC_UPLOAD_ORIGIN:-}"
            ),
        ),
        (
            "D205",
            lambda c: c["services"]["upload-bucket"]["secrets"].append(
                "sovra_s3_upload_reader_secret_key"
            ),
        ),
        ("D206", lambda c: c["services"]["training-worker"]["networks"].append("upload")),
        (
            "D207",
            lambda c: c["services"]["factory-api"]["secrets"].append(
                "sovra_s3_upload_reader_access_key"
            ),
        ),
    ]
    for svc_tag, svc in enumerate(sorted(INTERNAL_PRODUCTS)):
        for key_tag, (key, value) in enumerate(
            (
                ("devices", ["/dev/nvidia0:/dev/nvidia0"]),
                ("gpus", "all"),
                ("runtime", "nvidia"),
                ("privileged", True),
            )
        ):
            p1b_faults.append(
                (
                    f"D{168 + svc_tag * 4 + key_tag}",
                    lambda c, s_=svc, k_=key, v_=value: c["services"][s_].update({k_: v_}),
                )
            )
    # FTF-H027-P3b: the boundary manifest's mount and the internal networks' fixed subnets.
    p1b_faults += [
        (
            "D-P3b-1",
            lambda c: c["services"]["training-worker"]["volumes"][0].update(read_only=False),
        ),
        (
            "D-P3b-2",
            lambda c: c["services"]["factory-api"]["volumes"][0].update(source="/etc"),
        ),
        (
            "D-P3b-3",
            lambda c: c["services"]["evaluation-worker"].pop("volumes"),
        ),
        (
            "D-P3b-4",
            lambda c: c["networks"]["control"]["ipam"]["config"][0].update(subnet="0.0.0.0/0"),
        ),
        (
            "D-P3b-5",
            lambda c: c["services"]["factory-migrate"].update(
                volumes=[{"type": "bind", "source": "./boundary.json", "target": "/etc/x"}]
            ),
        ),
    ]
    # FTF-H027-P3c-3a: the Factory services' resolver option, by exact value.
    p1b_faults += [
        ("D-P3c3a-1", lambda c: c["services"]["factory-api"].pop("dns")),
        ("D-P3c3a-2", lambda c: c["services"]["factory-web"].update(dns=["1.1.1.1"])),
        (
            "D-P3c3a-3",
            lambda c: c["services"]["training-worker"].update(dns=["127.0.0.1", "10.0.0.2"]),
        ),
        ("D-P3c3a-4", lambda c: c["services"]["factory-migrate"].pop("dns")),
        ("D-P3c3a-5", lambda c: c["services"]["mlflow"].update(dns=["127.0.0.1"])),
        ("D-P3c3a-6", lambda c: c["services"]["orphan-sweeper"].update(dns="127.0.0.1")),
        ("D-P3c3a-7", lambda c: c["services"]["seaweedfs-upload"].pop("dns")),
        ("D-P3c3a-8", lambda c: c["services"]["upload-bucket"].update(dns=["8.8.8.8"])),
    ]
    for tag, mutate in p1b_faults:
        faulty = copy.deepcopy(internal_doc)
        mutate(faulty)
        check(
            tag,
            "injected P1b fault turns the checker RED",
            compose_violations(faulty, INTERNAL_COMPOSE) != [],
        )
    # P1-F1 (P1a-2, A3): one fault per infrastructure service -- a secret it does not own -- and
    # one per infrastructure build, each RED; the same on the resolved form below.
    infra_services = sorted(
        n for n in internal_doc["services"] if (INTERNAL_COMPOSE, n) not in PRODUCT_SECRETS
    )
    check(
        "D193",
        "every infrastructure service of the placement has an exact secret entry or holds none",
        set(n for _, n in INFRA_SECRETS) <= set(infra_services)
        and all(
            (INTERNAL_COMPOSE, n) in INFRA_SECRETS or not internal_doc["services"][n].get("secrets")
            for n in infra_services
        ),
    )
    for svc in infra_services:
        foreign = "sovra_vllm_api_key" if svc != "vllm" else "sovra_db_superuser"  # never its own
        faulty = copy.deepcopy(internal_doc)
        faulty["services"][svc].setdefault("secrets", []).append(foreign)
        check(
            "D193",
            f"{svc} given another service's secret turns RED",
            any(
                v.startswith(f"{INTERNAL_COMPOSE}: {svc}: secrets") or f"{svc}: secrets" in v
                for v in compose_violations(faulty, INTERNAL_COMPOSE)
            ),
        )
    for svc in sorted(INFRA_BUILDS_RAW):
        faulty = copy.deepcopy(internal_doc)
        faulty["services"][svc]["build"] = {"context": "../..", "dockerfile": "Dockerfile.evil"}
        check(
            "D194",
            f"{svc} built from another context or Dockerfile turns RED",
            any(f"{svc}: build" in v for v in compose_violations(faulty, INTERNAL_COMPOSE)),
        )
    faulty = copy.deepcopy(internal_doc)
    faulty["services"]["redis"]["build"] = "./redis"
    check(
        "D194",
        "an infrastructure service that pulls an image gaining a build turns RED",
        any("redis: build" in v for v in compose_violations(faulty, INTERNAL_COMPOSE)),
    )
    # (c) only OpenBao is on the `secrets` network, so before the init one-shot nothing else can
    # reach /v1/sys/init.
    check(
        "D198",
        "the secrets network has exactly one member, OpenBao",
        sorted(
            n
            for (r, n), nets in INTERNAL_SERVICE_NETWORKS.items()
            if r == INTERNAL_COMPOSE and "secrets" in nets
        )
        == ["openbao"]
        and sorted(
            n
            for n, svc in internal_doc["services"].items()
            if "secrets" in (_network_names(svc.get("networks")) or ())
        )
        == ["openbao"],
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
        resolved_internal = resolved_internal_doc(ROOT)
        check("D195", "the internal placement resolves", resolved_internal is not None)
        if resolved_internal is not None:
            for svc in sorted(resolved_internal["services"]):
                if (INTERNAL_COMPOSE, svc) in PRODUCT_SECRETS:
                    continue
                foreign = "sovra_vllm_api_key" if svc != "vllm" else "sovra_db_superuser"
                faulty = copy.deepcopy(resolved_internal)
                faulty["services"][svc].setdefault("secrets", []).append(
                    {"source": foreign, "target": f"/run/secrets/{foreign}"}
                )
                check(
                    "D195",
                    f"resolved: {svc} given another service's secret turns RED",
                    any(
                        f"{svc}: secrets" in v
                        for v in compose_violations(faulty, INTERNAL_COMPOSE, ROOT, resolved=True)
                    ),
                )
            for svc in sorted(INFRA_BUILDS_RESOLVED):
                faulty = copy.deepcopy(resolved_internal)
                faulty["services"][svc]["build"] = {
                    "context": str(ROOT),
                    "dockerfile": "x/Dockerfile",
                }
                check(
                    "D196",
                    f"resolved: {svc} built from another Dockerfile turns RED",
                    any(
                        f"{svc}: build" in v
                        for v in compose_violations(faulty, INTERNAL_COMPOSE, ROOT, resolved=True)
                    ),
                )
            faulty = copy.deepcopy(resolved_internal)
            faulty["services"]["mlflow"]["secrets"][0]["target"] = "/run/secrets/sovra_db_superuser"
            check(
                "D197",
                "resolved: a secret mounted under another secret's name turns RED",
                any(
                    "mlflow: secret entry" in v
                    for v in compose_violations(faulty, INTERNAL_COMPOSE, ROOT, resolved=True)
                ),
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
        check(
            tag, "to_dict round-trips", json.loads(json.dumps(result.to_dict())) == result.to_dict()
        )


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
        [
            ("", 7),
            (None, 7),
            (5, 7),
            ("job-1", 0),
            ("job-1", -1),
            ("job-1", True),
            ("job-1", "7"),
            ("job-1", 7.0),
            ("job-1", None),
        ]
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
    def term_world() -> (
        tuple[lp.LocalNvidiaProvider, FakeLeaseStore, TermHost, FakeFacts, FakeKill, list[str]]
    ):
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
    check(
        "F16.ok",
        "a lease with trainers never asks reap_due",
        [c[0] for c in facts.calls] == ["trainers"],
    )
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
        check(
            f"F16.due{label}", "the device was not even queried for apps", "apps_query" not in log
        )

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
                tst.get_result = lease_row(
                    state="released", released_at="2026-12-01T11:00:00+00:00"
                )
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
    def blocked_case(
        tag: str, code: str, arrange: Any, expect_log: list[str] | None = None
    ) -> None:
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
        "F16.gpu_exit",
        "gpu_probe_unreadable",
        arr(gpus=nv.CommandResult(9, "", "NVML error")),
        ["get", "gpu_query"],
    )
    blocked_case(
        "F16.gpu_missing",
        "gpu_probe_unreadable",
        arr(gpus=nv.CommandResult(None, "", "not found")),
        ["get", "gpu_query"],
    )
    blocked_case(
        "F16.gpu_timeout",
        "gpu_probe_unreadable",
        arr(gpus=nv.CommandResult(None, "", "", timed_out=True)),
        ["get", "gpu_query"],
    )
    blocked_case(
        "F16.elsewhere",
        "lease_on_another_host",
        arr(gpus=nv.CommandResult(0, f"{OTHER_UUID}\n", "")),
        ["get", "gpu_query"],
    )
    blocked_case(
        "F16.nogpu",
        "lease_on_another_host",
        arr(gpus=nv.CommandResult(0, "", "")),
        ["get", "gpu_query"],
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
        "F16.in_use",
        "device_still_in_use",
        arr(apps=nv.CommandResult(0, f"{REAL_UUID}, 31337\n", "")),
        full,
    )
    blocked_case(
        "F16.in_use_among",
        "device_still_in_use",
        arr(apps=nv.CommandResult(0, f"{OTHER_UUID}, 1\n  {REAL_UUID} , 2\n", "")),
        full,
    )
    blocked_case(
        "F16.apps_exit", "gpu_probe_unreadable", arr(apps=nv.CommandResult(1, "", "err")), full
    )
    blocked_case(
        "F16.apps_missing",
        "gpu_probe_unreadable",
        arr(apps=nv.CommandResult(None, "", "not found")),
        full,
    )
    for i, bad in enumerate(
        [f"{REAL_UUID}\n", f"{OTHER_UUID}, 1, extra\n", f"{OTHER_UUID}; 1\n", "[N/A]\n"]
    ):
        blocked_case(
            f"F16.apps_malformed{i}",
            "gpu_probe_unreadable",
            arr(apps=nv.CommandResult(0, bad, "")),
            full,
        )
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
        "F9",
        tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7),
        "terminate",
        "lease_not_found",
    )
    store2.release_result = (lease_row(state="released", released_at=None), False)
    expect_lease_refused(
        "F9",
        tp.terminate_now(LEASE_A, holder_ref="job-1", fencing_epoch=7),
        "terminate",
        "lease_not_found",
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
        check(
            f"F15.t{bad_state!r}",
            "the release was reached only after verification",
            log5[-1] == "release" and "apps_query" in log5,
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
            (
                "another holder",
                ("--holder-ref", "job-2", "--fencing-epoch", "7"),
                "lease_holder_mismatch",
            ),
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
        "device-lease",
        "terminate",
        "--organization-id",
        org,
        "--lease-id",
        "nope",
        *bound,
        s=estore,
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
