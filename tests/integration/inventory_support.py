"""FTF-R008-P3a -- Section 79.1: the supporting dependencies a placement's inventory must state.

FINE_TUNING_FACTORY_RELEASE_1.md Section 79.1 says the deployment inventory includes internal DNS,
time, the certificate authority, observability and the container, package and model mirrors, and
records for each whether it is already provided, newly deployed, shared or isolated. A placement
proof (test_internal_placement.py S21, compact; test_internal_production.py R17, the chart) calls
`support_findings` on its own inventory; each finding is one need with no entry, or an entry that
does not state its status.

A need is met by an entry of its kind (a mirror by what it `serves`) whose status is complete:
  * `provision` is `provided` or `deployed`; `deferred` is accepted only for the model mirror, and
    only while every component that loads model weights (vLLM, Axolotl, Inspect AI) is deferred in
    the same placement: a mirror with no consumer yet. Once one of them is deployed, a deferred
    model mirror is RED;
  * `placement` is `shared` or `isolated` (the Section 79.1 "shared or isolated");
  * a provided entry names the settings or values that declare it, or, in INTERNAL_PRODUCTION
    only, is provided by the cluster with no value, and only for time and observability (R11's
    rule);
  * a deployed entry names what runs it (compose services or chart workloads).
With `image_values` (the chart's image values), the container mirror must also name every one of
them: each image a placement installs comes from the registry its value names.
"""

from __future__ import annotations

from typing import Any

# (need, kind, what a mirror serves)
NEEDS: tuple[tuple[str, str, str | None], ...] = (
    ("container image mirror", "mirror", "container_images"),
    ("Python package mirror", "mirror", "python_packages"),
    ("npm package mirror", "mirror", "npm_packages"),
    # The OpenBao image is built from source in both placements: its Go modules come from a mirror.
    ("Go module mirror", "mirror", "go_modules"),
    ("model mirror", "mirror", "model_weights"),
    ("internal DNS", "dns", None),
    ("time", "time", None),
    ("certificate authority", "certificate_authority", None),
    ("observability", "observability", None),
)
MODEL_LOADERS = ("vllm", "axolotl", "inspect_ai")
CLUSTER_PROVIDED = ("time", "observability")


def _status_findings(entry: dict[str, Any], need: str, inv: dict[str, Any]) -> list[str]:
    eid = entry.get("id", "?")
    found = []
    provision = entry.get("provision")
    if provision == "deferred":
        loaders = [
            e
            for e in inv.get("entries", [])
            if e.get("owner") in MODEL_LOADERS
            and e.get("kind") in ("component_service", "component_package")
        ]
        consumers_deferred = bool(loaders) and all(
            e.get("provision") == "deferred" for e in loaders
        )
        if need != "model mirror" or not consumers_deferred or not entry.get("deferred_to"):
            found.append(f"{need}: {eid} is deferred, not provided or deployed")
    elif provision not in ("provided", "deployed"):
        found.append(f"{need}: {eid} states no provision (provided or deployed)")
    if entry.get("placement") not in ("shared", "isolated"):
        found.append(f"{need}: {eid} does not state shared or isolated")
    if provision == "provided":
        declared = entry.get("declared_by") or []
        by_cluster = entry.get("provided_by") == "cluster"
        if by_cluster and (
            declared
            or entry.get("kind") not in CLUSTER_PROVIDED
            or inv.get("placement_profile") != "INTERNAL_PRODUCTION"
        ):
            found.append(f"{need}: {eid} cannot be provided by the cluster without a value")
        elif not by_cluster and not declared:
            found.append(f"{need}: {eid} is provided but no setting or value names it")
    if provision == "deployed" and not (entry.get("compose_services") or entry.get("workloads")):
        found.append(f"{need}: {eid} is deployed but names nothing that runs it")
    return found


def support_findings(
    inv: dict[str, Any], tag: str, image_values: list[str] | None = None
) -> list[str]:
    """Each Section 79.1 supporting need with no entry, or with no entry whose status is complete,
    as `<tag>: ...`; and, with `image_values`, each image value the container mirror does not
    name."""
    entries = [e for e in inv.get("entries") or [] if isinstance(e, dict)]
    found: list[str] = []
    for need, kind, serves in NEEDS:
        candidates = [
            e
            for e in entries
            if e.get("kind") == kind and (serves is None or serves in (e.get("serves") or []))
        ]
        if not candidates:
            found.append(f"{tag}: Section 79.1 {need} has no entry")
            continue
        per_entry = [_status_findings(e, need, inv) for e in candidates]
        if all(per_entry):
            found += [f"{tag}: {f}" for f in per_entry[0]]
    for e in entries:
        if e.get("kind") == "mirror" and not e.get("serves"):
            found.append(f"{tag}: mirror {e.get('id')} does not say what it serves")
    if image_values is not None:
        mirrors = [
            e
            for e in entries
            if e.get("kind") == "mirror" and "container_images" in (e.get("serves") or [])
        ]
        named = {v for e in mirrors for v in e.get("declared_by") or []}
        missing = [v for v in image_values if v not in named]
        if not image_values or missing:
            found.append(f"{tag}: the container image mirror does not name image values {missing}")
    return found


def chart_image_values(values: dict[str, Any]) -> list[str]:
    """The chart's image values, as paths: `images.<name>` for a third-party image by digest, and
    `images.<name>.repository` for an image built from this repository (pullPolicy is no image)."""
    out = []
    for name, value in (values.get("images") or {}).items():
        if name == "pullPolicy":
            continue
        out.append(f"images.{name}.repository" if isinstance(value, dict) else f"images.{name}")
    return out
