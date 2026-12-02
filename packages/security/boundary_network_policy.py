"""FTF-H027-P3a -- the declared private boundary rendered into the cluster's own enforcement.

FINE_TUNING_FACTORY_RELEASE_1.md §12: "Enforce egress with the actual network
implementation, not just YAML." The private boundary (FTF-H027-P1,
`packages/security/privacy_boundary.py`) already polices every routed call inside the
process. This module turns the same manifest into what the CNI enforces underneath, so
that a call that never reaches the boundary code (a library's own socket, a subprocess, a
DNS query to any resolver) is still confined to the declared endpoints:

  * one Kubernetes `NetworkPolicy` per surface workload, deny-by-default in both
    directions, built through FTF-0902's validated template renderer
    (`packages.security.network_policy_templates`) -- this module never writes a policy
    rule itself;
  * every declared endpoint of that surface (any scheme: http, https and tcp all travel
    over TCP) becomes one `ipBlock` rule for its declared network and port, nothing else;
  * DNS only to the cluster's own kube-dns pods (FTF-0902's carve-out) -- a query to any
    other resolver, in-cluster or not, is denied;
  * IPv6: Release 1 allows no IPv6 destination at all. An endpoint declared on an IPv6
    network is refused here, not rendered (FTF-0902 `IPv6EscapeError`), so on a
    dual-stack cluster the only IPv6 a workload pod can send is DNS to kube-dns;
  * cloud metadata networks and public networks are refused (FTF-0902), as are loopback
    networks, which name the pod itself inside a cluster (the repository's local-stack
    manifest is a docker-host boundary and is refused here on purpose);
  * one `ServiceAccount` per workload with `automountServiceAccountToken: false`, so the
    workload holds no Kubernetes API credential at all.

The mapping from surface to workload pods is explicit: a surface with no workload is not
rendered (nothing runs it), and a workload for an unknown surface is refused.
Content-free errors, `from None`: the boundary manifest is not echoed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from packages.security.network_policy_templates import (
    CidrEndpoint,
    NetworkPolicyTemplate,
    NetworkPolicyTemplateError,
    PortRule,
    manifest_digest,
    render_network_policy_manifest,
)
from packages.security.privacy_boundary import BOUNDARY_SURFACES, PrivateBoundary

__all__ = [
    "BoundaryPolicyError",
    "BOUNDARY_DIGEST_ANNOTATION",
    "render_boundary_policies",
    "boundary_policy_digest",
]

BOUNDARY_DIGEST_ANNOTATION = "sovra.io/private-boundary-digest"
_SURFACE_ANNOTATION = "sovra.io/private-boundary-surface"
_SCHEMA_VERSION = 1
# A Kubernetes object name (RFC 1123 label, as NetworkPolicy and ServiceAccount names are
# used as labels by tooling): lower-case alphanumerics and '-', at most 63 characters.
_NAME_RE = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")


class BoundaryPolicyError(Exception):
    """The boundary cannot be rendered into cluster enforcement. `code` is stable;
    messages never echo manifest content."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _name(boundary_id: str, surface: str) -> str:
    name = f"{boundary_id}-{surface}"
    if _NAME_RE.fullmatch(name) is None:
        raise BoundaryPolicyError(
            "boundary_name_invalid",
            "the boundary id and surface do not form a Kubernetes object name",
        )
    return name


def _endpoints(boundary: PrivateBoundary, surface: str) -> tuple[CidrEndpoint, ...]:
    rendered: list[CidrEndpoint] = []
    for endpoint in boundary.surfaces[surface]:
        if endpoint.network.is_loopback:
            raise BoundaryPolicyError(
                "boundary_loopback_in_cluster",
                f"surface {surface} declares a loopback network, which names the pod itself",
            )
        try:
            rendered.append(
                CidrEndpoint(
                    description=f"{surface}/{endpoint.name}",
                    cidr=str(endpoint.network),
                    ports=(PortRule("TCP", endpoint.port),),
                )
            )
        except NetworkPolicyTemplateError as exc:
            raise BoundaryPolicyError(
                f"boundary_endpoint_refused:{type(exc).__name__}",
                f"surface {surface} declares an endpoint the cluster policy refuses",
            ) from None
    return tuple(rendered)


def _disjoint(first: Mapping[str, str], second: Mapping[str, str]) -> bool:
    """True only when no pod can match both matchLabels selectors: they share a key with
    different values. Selectors with no such key can both match a pod carrying the union
    of their labels (identical, nested, or unrelated keys), so they are not disjoint."""
    return any(key in second and second[key] != value for key, value in first.items())


def _service_account(name: str, namespace: str, digest: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "annotations": {BOUNDARY_DIGEST_ANNOTATION: digest},
        },
        "automountServiceAccountToken": False,
    }


def render_boundary_policies(
    boundary: PrivateBoundary,
    *,
    organization_id: str,
    namespace: str,
    workloads: Mapping[str, Mapping[str, str]],
) -> list[dict[str, Any]]:
    """The NetworkPolicy and ServiceAccount objects that confine each surface workload
    to its declared endpoints. `workloads` maps a surface to the pod labels of the
    workload that serves it. Raises `BoundaryPolicyError`; never renders a partial set."""
    if not workloads:
        raise BoundaryPolicyError("boundary_no_workloads", "no surface workload is named")
    selectors = [dict(labels) for labels in workloads.values()]
    for i, first in enumerate(selectors):
        for second in selectors[i + 1 :]:
            if not _disjoint(first, second):
                # NetworkPolicies are additive: a pod both selectors match would get the
                # union of both surfaces' allowlists, so every pair must be provably
                # unable to select the same pod.
                raise BoundaryPolicyError(
                    "boundary_workload_shared",
                    "two surfaces' workload selectors can select the same pod",
                )
    objects: list[dict[str, Any]] = []
    for surface in sorted(workloads):
        if surface not in BOUNDARY_SURFACES:
            raise BoundaryPolicyError(
                "boundary_surface_unknown", "a workload names an unknown surface"
            )
        name = _name(boundary.boundary_id, surface)
        template = NetworkPolicyTemplate(
            schema_version=_SCHEMA_VERSION,
            template_id=name,
            organization_id=organization_id,
            project_id=None,
            namespace=namespace,
            pod_selector=dict(workloads[surface]),
            cni_profile="calico",
            deny_by_default_egress=True,
            deny_by_default_ingress=True,
            block_metadata_endpoint=True,
            ipv6_policy="blocked",
            allowed_internal_endpoints=_endpoints(boundary, surface),
        )
        try:
            policy = render_network_policy_manifest(template)
        except NetworkPolicyTemplateError as exc:
            raise BoundaryPolicyError(
                f"boundary_policy_refused:{type(exc).__name__}",
                f"surface {surface} cannot be rendered as a deny-by-default policy",
            ) from None
        policy["metadata"]["annotations"] = {
            BOUNDARY_DIGEST_ANNOTATION: boundary.digest,
            _SURFACE_ANNOTATION: surface,
        }
        objects.append(policy)
        objects.append(_service_account(name, namespace, boundary.digest))
    return objects


def boundary_policy_digest(objects: list[dict[str, Any]]) -> str:
    """One sha256 over the rendered objects, in order -- the policy identity an evidence
    record binds to (FTF-0902 `manifest_digest`)."""
    return manifest_digest({"items": objects})
