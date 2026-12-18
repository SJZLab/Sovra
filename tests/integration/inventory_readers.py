"""FTF-R008-F6 (S25): every setting the dependency inventory can hold is read somewhere.

The schema (infra/internal/dependency-inventory.schema.json) names every key an inventory entry
may carry. Each leaf of it is mapped here, explicitly, to the proof that reads it: a test file and
a top-level function in it. S25 is RED when a schema leaf has no reader in this map, when a mapped
function no longer exists, when it no longer names the key as a string literal, or when the map
names a key the schema does not have. A key nothing reads is wired where the plan says it belongs
or removed from the schema and both inventories; none is kept as documentation only.

Leaf paths: `entries[].auth.method` (an array of objects is `[]`), and a map whose names are free
(an envelope's service, a database role, a listening service) is `*`, e.g.
`entries[].envelope.*.basis.cpu_percent`; a map whose values are plain (database roles, listens) is
itself the leaf.
"""

from __future__ import annotations

import ast
import functools
import json
from typing import Any
from urllib.parse import urlsplit

PLACEMENT = "tests/integration/test_internal_placement.py"
PRODUCTION = "tests/integration/test_internal_production.py"
SUPPORT = "tests/integration/inventory_support.py"
P2C_MA = "tests/tasks/test_ftf_r008_p2c_ma.py"
P3A = "tests/tasks/test_ftf_r008_p3a.py"
P3B = "tests/tasks/test_ftf_r008_p3b.py"
READERS_FILE = "tests/integration/inventory_readers.py"
SCHEMA_CONST = "schema:const"

# leaf path -> (file, top-level function) that reads it by name
READERS: dict[str, tuple[str, str]] = {
    # pinned by the schema's own `const` and read by S01's validation of every inventory
    "schema_version": (SCHEMA_CONST, "schema_version"),
    "placement_profile": (PLACEMENT, "check_static"),
    "host_count": (PLACEMENT, "check_static"),
    "entries[].id": (PLACEMENT, "check_static"),
    "entries[].kind": (PLACEMENT, "check_static"),
    "entries[].owner": (PLACEMENT, "check_static"),
    "entries[].provision": (PLACEMENT, "check_static"),
    "entries[].deferred_to": (SUPPORT, "_status_findings"),
    "entries[].declared_by": (PLACEMENT, "check_static"),
    "entries[].provided_by": (PRODUCTION, "check_inventory"),
    "entries[].serves": (SUPPORT, "support_findings"),
    "entries[].placement": (SUPPORT, "_status_findings"),
    "entries[].compose_services": (PLACEMENT, "check_static"),
    "entries[].image": (PLACEMENT, "check_static"),
    "entries[].auth.method": (PLACEMENT, "check_static"),
    "entries[].auth.tls": (PLACEMENT, "check_static"),
    "entries[].database.databases": (PLACEMENT, "check_static"),
    "entries[].database.roles": (PLACEMENT, "check_static"),
    "entries[].database.migration_roles": (PLACEMENT, "check_static"),
    "entries[].database.role_creator": (PLACEMENT, "check_static"),
    "entries[].front_door.port": (PLACEMENT, "check_static"),
    "entries[].front_door.bind_setting": (PLACEMENT, "check_static"),
    "entries[].front_door.bind_default": (PLACEMENT, "check_static"),
    "entries[].front_door.public_url_setting": (PLACEMENT, "check_static"),
    "entries[].front_door.allowed_origin_from": (PLACEMENT, "check_static"),
    "entries[].workloads": (PRODUCTION, "check_inventory"),
    "entries[].ha_owner": (PRODUCTION, "check_inventory"),
    "entries[].listens": (PLACEMENT, "check_static"),
    "entries[].availability.replicas": (PRODUCTION, "check_availability"),
    "entries[].availability.failure_effect": (P2C_MA, "ma1_inventory"),
    "entries[].availability.recovery": (P2C_MA, "ma1_inventory"),
    "entries[].availability.data": (P2C_MA, "ma1_inventory"),
    "entries[].availability.proven_by": (P2C_MA, "ma1_inventory"),
    "entries[].envelope.*.cpu_percent": (P3A, "p3a4_envelope"),
    "entries[].envelope.*.memory_mib": (P3A, "p3a4_envelope"),
    "entries[].envelope.*.connections": (P3A, "p3a4_envelope"),
    "entries[].envelope.*.basis.cpu_percent": (PLACEMENT, "envelope_ceilings"),
    "entries[].envelope.*.basis.memory_mib": (PLACEMENT, "envelope_ceilings"),
    "entries[].envelope.*.basis.connections": (PLACEMENT, "envelope_ceilings"),
    "entries[].factory_reachable": (PLACEMENT, "check_static"),
    "entries[].backup": (P3B, "p3b4_docs"),
    "entries[].license": (READERS_FILE, "license_findings"),
}

FILES = sorted({path for path, _ in READERS.values() if path != SCHEMA_CONST})


def schema_leaves(schema: dict[str, Any]) -> list[str]:
    """Every leaf path of the inventory schema (see the module docstring for the notation)."""
    defs = schema.get("$defs", {})

    def resolve(node: dict[str, Any]) -> dict[str, Any]:
        while "$ref" in node:
            node = defs[node["$ref"].rsplit("/", 1)[1]]
        return node

    out: list[str] = []

    def walk(node: dict[str, Any], path: str) -> None:
        node = resolve(node)
        if node.get("type") == "array" and isinstance(node.get("items"), dict):
            items = resolve(node["items"])
            if items.get("type") == "object":
                walk(items, path + "[]")
                return
            out.append(path)
            return
        if node.get("type") == "object":
            props = node.get("properties") or {}
            extra = node.get("additionalProperties")
            if isinstance(extra, dict) and resolve(extra).get("type") == "object":
                walk(extra, f"{path}.*")
            if props:
                for name, child in props.items():
                    walk(child, f"{path}.{name}" if path else name)
            if props or (isinstance(extra, dict) and resolve(extra).get("type") == "object"):
                return
        out.append(path)

    walk(schema, "")
    return sorted(out)


@functools.lru_cache(maxsize=32)
def _functions(source: str) -> dict[str, frozenset[str]]:
    """Each top-level function's keys READ by name: `x["k"]`, `x.get("k")` / `.pop` /
    `.setdefault`, or a literal tuple or list of names a `for` or comprehension iterates (then read
    as `x[name]`). A name only in a message, a dict being built or a comparison is not a read."""
    tree = ast.parse(source)
    out: dict[str, frozenset[str]] = {}
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        keys: set[str] = set()
        for n in ast.walk(fn):
            if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant):
                keys.add(str(n.slice.value))
            elif (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in ("get", "pop", "setdefault")
                and n.args
                and isinstance(n.args[0], ast.Constant)
            ):
                keys.add(str(n.args[0].value))
            elif isinstance(n, ast.For | ast.comprehension) and isinstance(
                n.iter, ast.Tuple | ast.List
            ):
                keys.update(str(e.value) for e in n.iter.elts if isinstance(e, ast.Constant))
        out[fn.name] = frozenset(keys)
    return out


def reader_findings(
    schema_text: str,
    sources: dict[str, str],
    tag: str,
    readers: dict[str, tuple[str, str]] | None = None,
) -> list[str]:
    """S25's findings: every schema leaf is mapped to a function that still reads it by name."""
    readers = READERS if readers is None else readers
    leaves = schema_leaves(json.loads(schema_text))
    found: list[str] = []
    for leaf in leaves:
        if leaf not in readers:
            found.append(f"{tag}: the inventory key {leaf} has no reader")
    for leaf, (path, func) in sorted(readers.items()):
        if leaf not in leaves:
            found.append(f"{tag}: the reader map names {leaf}, which the schema does not have")
            continue
        if path == SCHEMA_CONST:
            node = json.loads(schema_text).get("properties", {}).get(func, {})
            if "const" not in node:
                found.append(
                    f"{tag}: {leaf} is mapped to the schema's const, which it no longer has"
                )
            continue
        reads = _functions(sources.get(path, "")).get(func)
        key = leaf.rsplit(".", 1)[-1].removesuffix("[]")
        if reads is None:
            found.append(f"{tag}: {leaf}'s reader {path}:{func} does not exist")
        elif key not in reads:
            found.append(f"{tag}: {leaf}'s reader {path}:{func} no longer reads {key!r}")
    return found


COMPONENT_KINDS = ("component_service", "component_package", "model_gateway")


def expected_license(
    entry: dict[str, Any], components: dict[str, str], registry: dict[str, Any]
) -> str | None:
    """FTF-R008-F6 (S26): the licence an inventory entry must state. An image or build is looked
    up in spec/third-party-licenses.yaml (a reused component's in spec/component-maintenance.yaml);
    with no image, a reused component's from spec/component-maintenance.yaml, the Factory's own is
    its build's, and anything else (provided or deferred to the organization) is `organization`.
    None: nothing records it (RED)."""
    owner = entry.get("owner", "")
    image = entry.get("image")
    if image:
        node = (
            registry.get("builds", {}).get(image.removeprefix("build:"))
            if image.startswith("build:")
            else registry.get("images", {}).get(image.split("@", 1)[0])
        )
        if node is None:
            return None
        return node.get("spdx")
    if owner in components and entry.get("kind") in COMPONENT_KINDS:
        return components[owner]
    if owner == "factory" and entry.get("provision") != "provided":
        return (registry.get("builds", {}).get("infra/internal/factory") or {}).get("spdx")
    return "organization"


def license_findings(
    inventories: dict[str, dict[str, Any]],
    components_doc: dict[str, Any],
    registry: dict[str, Any],
    tag: str,
    pin_texts: dict[str, str] | None = None,
) -> list[str]:
    """S26: every entry of every inventory states the licence its registry records. Every
    registered licence other than the repository's own names its upstream licence file at the
    pinned version (an https URL naming `version`), and its `pin` is still what `pinned_in` pins
    (on the image's own line); a reused component's also equals spec/component-maintenance.yaml."""
    pin_texts = pin_texts or {}
    components = {
        c["component_key"]: c["spdx_license_id"]
        for c in components_doc.get("component_maintenance_records", [])
    }
    found: list[str] = []
    for group in ("images", "builds"):
        for name, node in (registry.get(group) or {}).items():
            spdx, version, source = node.get("spdx"), node.get("version"), node.get("source", "")
            if "component" in node and components.get(node["component"]) != spdx:
                found.append(
                    f"{tag}: {name} states {spdx!r}, the component record "
                    f"{components.get(node['component'])!r}"
                )
            if spdx == "proprietary":
                continue
            segments = urlsplit(source).path.split("/")
            if not (
                spdx
                and version
                and source.startswith("https://")
                and any(version in g for g in segments)
            ):
                found.append(f"{tag}: {name} has no licence file at its pinned version {version!r}")
                continue
            pin, where = node.get("pin", ""), node.get("pinned_in", "")
            lines = pin_texts.get(where, "").splitlines()
            if group == "images":
                lines = [ln for ln in lines if f"{name}@sha256:" in ln]
            # an image: every line that pins it carries the pin; a build file: some line does
            held = all if group == "images" else any
            if not pin or version not in pin or not lines or not held(pin in ln for ln in lines):
                found.append(f"{tag}: {name}: {where} no longer pins {pin!r}")
    for label, inv in sorted(inventories.items()):
        for entry in inv.get("entries", []):
            want = expected_license(entry, components, registry)
            got = entry.get("license")
            name = f"{label} {entry.get('id')}"
            if want is None:
                found.append(f"{tag}: {name}: no licence recorded for {entry.get('image')}")
            elif got != want:
                found.append(
                    f"{tag}: {label} {entry.get('id')} states {got!r}, the registry {want!r}"
                )
    return found
