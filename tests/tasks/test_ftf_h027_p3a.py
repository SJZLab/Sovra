#!/usr/bin/env python3
"""FTF-H027-P3a -- the private boundary rendered into the cluster's own enforcement.

Unit suite for `packages/security/boundary_network_policy.py` (criterion ids
FTF-H027-P3A-R render, -E endpoints, -V IPv6, -S service account). The live proof on a
real dual-stack kind + Calico cluster is tests/integration/test_ftf_h027_p3a_cluster.py.
Every guarantee below is pinned by a self-injected fault that must turn this suite RED.

Run directly: uv run python3 tests/tasks/test_ftf_h027_p3a.py
"""

from __future__ import annotations

import copy
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.boundary_network_policy as bnp  # noqa: E402
from packages.security.network_policy_templates import (  # noqa: E402
    KUBE_DNS_POD_LABELS,
    manifest_digest,
)
from packages.security.privacy_boundary import (  # noqa: E402
    BOUNDARY_SURFACES,
    load_private_boundary,
    parse_private_boundary,
)

MODULE = ROOT / "packages" / "security" / "boundary_network_policy.py"
FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _doc(**surfaces: list[dict[str, Any]]) -> dict[str, Any]:
    all_surfaces: dict[str, list[dict[str, Any]]] = {name: [] for name in BOUNDARY_SURFACES}
    all_surfaces.update(surfaces)
    return {
        "schema_version": 1,
        "boundary_id": "kind-qual",
        "profile": "zero_egress",
        "deployment": {
            "account": "ci",
            "cluster": "kind-qual",
            "network": "pod-network",
            "storage": "in-cluster",
            "region": "local",
            "operator_identities": ["ci-operator"],
        },
        "threat_model_exclusions": [
            "authorized_operator_access",
            "model_memorization",
            "privileged_host_compromise",
            "ciphertext_only_capture",
        ],
        "surfaces": all_surfaces,
    }


STORE = {
    "name": "object-store",
    "scheme": "http",
    "host": "10.244.0.10",
    "port": 8333,
    "network": "10.244.0.10/32",
}
PG = {
    "name": "postgres",
    "scheme": "tcp",
    "host": "10.244.0.11",
    "port": 5432,
    "network": "10.244.0.11/32",
}
WORKLOADS = {"training": {"app": "sovra-training"}, "data": {"app": "sovra-data"}}


def _render(doc: dict[str, Any], workloads: Any = None) -> list[dict[str, Any]]:
    return bnp.render_boundary_policies(
        parse_private_boundary(doc),
        organization_id="org-ci",
        namespace="sovra-qual",
        workloads=WORKLOADS if workloads is None else workloads,
    )


def _code(fn: Any) -> str | None:
    try:
        fn()
    except bnp.BoundaryPolicyError as exc:
        return exc.code
    except Exception as exc:  # noqa: BLE001 - the type is the assertion
        return f"untyped:{type(exc).__name__}"
    return None


def _policies(objects: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        o["metadata"]["annotations"]["sovra.io/private-boundary-surface"]: o
        for o in objects
        if o["kind"] == "NetworkPolicy"
    }


def test_render() -> None:
    doc = _doc(training=[STORE], data=[STORE, PG])
    boundary = parse_private_boundary(doc)
    objects = _render(doc)
    check("FTF-H027-P3A-R", "two workloads -> policy + service account each", len(objects) == 4)
    check(
        "FTF-H027-P3A-R",
        "rendered in sorted surface order, policy before its service account",
        [(o["kind"], o["metadata"]["name"]) for o in objects]
        == [
            ("NetworkPolicy", "kind-qual-data"),
            ("ServiceAccount", "kind-qual-data"),
            ("NetworkPolicy", "kind-qual-training"),
            ("ServiceAccount", "kind-qual-training"),
        ],
    )
    policies = _policies(objects)
    training = policies["training"]
    check(
        "FTF-H027-P3A-R",
        "the policy selects exactly the surface workload's pods",
        training["spec"]["podSelector"] == {"matchLabels": {"app": "sovra-training"}},
    )
    check(
        "FTF-H027-P3A-R",
        "deny-by-default in both directions",
        training["spec"]["policyTypes"] == ["Ingress", "Egress"]
        and training["spec"]["ingress"] == [],
    )
    egress = training["spec"]["egress"]
    check(
        "FTF-H027-P3A-E",
        "egress is kube-dns plus exactly the declared endpoint, on its port, over TCP",
        len(egress) == 2
        and egress[0]["to"][0]["podSelector"]["matchLabels"] == dict(KUBE_DNS_POD_LABELS)
        and egress[1]
        == {
            "to": [{"ipBlock": {"cidr": "10.244.0.10/32"}}],
            "ports": [{"protocol": "TCP", "port": 8333}],
        },
    )
    data_egress = policies["data"]["spec"]["egress"]
    check(
        "FTF-H027-P3A-E",
        "a tcp-scheme endpoint is rendered like an http one, in declaration order",
        [r["to"][0].get("ipBlock", {}).get("cidr") for r in data_egress[1:]]
        == ["10.244.0.10/32", "10.244.0.11/32"]
        and data_egress[2]["ports"] == [{"protocol": "TCP", "port": 5432}],
    )
    check(
        "FTF-H027-P3A-R",
        "every object carries the boundary digest; the policy names its surface",
        all(
            o["metadata"]["annotations"][bnp.BOUNDARY_DIGEST_ANNOTATION] == boundary.digest
            for o in objects
        )
        and training["metadata"]["annotations"]["sovra.io/private-boundary-surface"] == "training",
    )
    check(
        "FTF-H027-P3A-R",
        "namespace and organization are the caller's",
        all(o["metadata"]["namespace"] == "sovra-qual" for o in objects)
        and training["metadata"]["labels"]["sovra.io/organization-id"] == "org-ci",
    )
    empty = _policies(_render(_doc(training=[STORE]), {"telemetry": {"app": "t"}}))["telemetry"]
    check(
        "FTF-H027-P3A-E",
        "a surface with no endpoint renders DNS only (nothing may leave)",
        len(empty["spec"]["egress"]) == 1 and "podSelector" in empty["spec"]["egress"][0]["to"][0],
    )
    check(
        "FTF-H027-P3A-R",
        "an unmapped surface is not rendered",
        set(_policies(objects)) == {"training", "data"},
    )
    first = bnp.boundary_policy_digest(objects)
    again = bnp.boundary_policy_digest(_render(doc))
    changed = bnp.boundary_policy_digest(_render(_doc(training=[STORE], data=[STORE])))
    check(
        "FTF-H027-P3A-R",
        "the policy digest is stable and changes with the content",
        first == again and first != changed and first == manifest_digest({"items": objects}),
    )


def test_service_account() -> None:
    sa = [o for o in _render(_doc(training=[STORE])) if o["kind"] == "ServiceAccount"]
    check(
        "FTF-H027-P3A-S",
        "each workload's service account mounts no API token",
        len(sa) == 2 and all(o["automountServiceAccountToken"] is False for o in sa),
    )
    check(
        "FTF-H027-P3A-S",
        "the service account is named like its policy, in the same namespace",
        {o["metadata"]["name"] for o in sa} == {"kind-qual-training", "kind-qual-data"}
        and all(o["apiVersion"] == "v1" and o["metadata"]["namespace"] == "sovra-qual" for o in sa),
    )


def test_refusals() -> None:
    v6 = {**STORE, "host": "fd00:10:244::10", "network": "fd00:10:244::10/128"}
    check(
        "FTF-H027-P3A-V",
        "an endpoint on an IPv6 network is refused, never rendered",
        _code(lambda: _render(_doc(training=[v6]))) == "boundary_endpoint_refused:IPv6EscapeError",
    )
    loop = {**STORE, "host": "127.0.0.1", "network": "127.0.0.1/32"}
    loop6 = {**STORE, "host": "::1", "network": "::1/128"}
    check(
        "FTF-H027-P3A-E",
        "a loopback network (the local-stack boundary) is refused in a cluster",
        _code(lambda: _render(_doc(training=[loop]))) == "boundary_loopback_in_cluster"
        and _code(lambda: _render(_doc(training=[loop6]))) == "boundary_loopback_in_cluster",
    )
    committed = load_private_boundary(ROOT / "infra" / "policies" / "private_data_plane.yaml")
    check(
        "FTF-H027-P3A-E",
        "the committed docker-host boundary is not renderable as cluster policy",
        _code(
            lambda: bnp.render_boundary_policies(
                committed, organization_id="o", namespace="n", workloads={"data": {"a": "b"}}
            )
        )
        == "boundary_loopback_in_cluster",
    )
    check(
        "FTF-H027-P3A-R",
        "a workload for an unknown surface is refused",
        _code(lambda: _render(_doc(), {"exfil": {"app": "x"}})) == "boundary_surface_unknown",
    )
    check(
        "FTF-H027-P3A-R",
        "one workload selector named for two surfaces is refused (allowlists would add up)",
        _code(lambda: _render(_doc(), {"training": {"app": "w"}, "data": {"app": "w"}}))
        == "boundary_workload_shared",
    )
    # FTF-H027-P3a round 2 (certifier finding SELECTOR-OVERLAP-UNION): NetworkPolicies are
    # additive, so any pair a single pod can match is refused, not only identical ones.
    for label, workloads in (
        ("nested selectors", {"data": {"app": "x"}, "telemetry": {"app": "x", "tier": "t"}}),
        ("unrelated keys", {"data": {"app": "x"}, "telemetry": {"tier": "t"}}),
        ("nested, either order", {"data": {"app": "x", "tier": "t"}, "telemetry": {"app": "x"}}),
        (
            "only the first and last of three overlap (not neighbours)",
            {"data": {"k": "1"}, "telemetry": {"k": "2"}, "training": {"k": "1", "x": "1"}},
        ),
    ):
        check(
            "FTF-H027-P3A-R",
            f"overlapping workload selectors are refused: {label}",
            _code(lambda w=workloads: _render(_doc(), w)) == "boundary_workload_shared",
        )
    check(
        "FTF-H027-P3A-R",
        "label keys are case-sensitive: App and app are different keys, so the pair overlaps",
        _code(lambda: _render(_doc(), {"data": {"App": "x"}, "telemetry": {"app": "y"}}))
        == "boundary_workload_shared",
    )
    check(
        "FTF-H027-P3A-R",
        "label values are case-sensitive: app=X and app=x are disjoint and render",
        _code(lambda: _render(_doc(), {"data": {"app": "X"}, "telemetry": {"app": "x"}}))
        is None,
    )
    check(
        "FTF-H027-P3A-R",
        "selectors that share a key with different values are disjoint and render",
        _code(
            lambda: _render(
                _doc(),
                {
                    "data": {"app": "a", "tier": "t"},
                    "telemetry": {"app": "b", "tier": "t"},
                    "training": {"app": "c"},
                },
            )
        )
        is None,
    )
    import dataclasses
    import ipaddress

    loaded = parse_private_boundary(_doc(training=[STORE]))
    for label, network, expected in (
        ("cloud-metadata", "169.254.169.254/32", "MetadataEndpointExposedError"),
        ("public", "100.64.0.10/32", "PublicCidrEndpointError"),
    ):
        endpoint = dataclasses.replace(
            loaded.surfaces["training"][0], network=ipaddress.ip_network(network)
        )
        forged = dataclasses.replace(loaded, surfaces={**loaded.surfaces, "training": (endpoint,)})
        check(
            "FTF-H027-P3A-E",
            f"a {label} endpoint that got past the loader is still refused by the renderer",
            _code(
                lambda forged=forged: bnp.render_boundary_policies(
                    forged, organization_id="o", namespace="n", workloads={"training": {"a": "b"}}
                )
            )
            == f"boundary_endpoint_refused:{expected}",
        )
    check(
        "FTF-H027-P3A-R",
        "no workload at all is refused",
        _code(lambda: _render(_doc(), {})) == "boundary_no_workloads",
    )
    check(
        "FTF-H027-P3A-R",
        "an empty pod selector (every pod) is refused",
        _code(lambda: _render(_doc(), {"training": {}}))
        == "boundary_policy_refused:MissingExplicitScopingError",
    )
    long_id = copy.deepcopy(_doc())
    long_id["boundary_id"] = "k" * 60
    check(
        "FTF-H027-P3A-R",
        "a boundary id and surface longer than a Kubernetes name is refused",
        _code(lambda: _render(long_id, {"training": {"a": "b"}})) == "boundary_name_invalid",
    )
    ok_id = copy.deepcopy(_doc())
    ok_id["boundary_id"] = "k" * (63 - len("-training"))
    check(
        "FTF-H027-P3A-R",
        "a name of exactly 63 characters is accepted",
        _code(lambda: _render(ok_id, {"training": {"a": "b"}})) is None,
    )
    try:
        _render(_doc(training=[v6]))
    except bnp.BoundaryPolicyError as exc:
        check(
            "FTF-H027-P3A-R",
            "refusals do not echo the manifest",
            "fd00" not in str(exc) and exc.__cause__ is None and exc.__suppress_context__,
        )


FAULTS: list[tuple[str, str, str]] = [
    (
        "loopback is rendered",
        r"        if endpoint\.network\.is_loopback:\n",
        "        if False:\n",
    ),
    ("the declared port is replaced", r'PortRule\("TCP", endpoint\.port\)', 'PortRule("TCP", 1)'),
    ("UDP instead of TCP", r'PortRule\("TCP", endpoint\.port\)', 'PortRule("UDP", endpoint.port)'),
    ("ingress opened", r"deny_by_default_ingress=True", "deny_by_default_ingress=False"),
    (
        "API token mounted",
        r'"automountServiceAccountToken": False',
        '"automountServiceAccountToken": True',
    ),
    (
        "unknown surface accepted",
        r"        if surface not in BOUNDARY_SURFACES:\n",
        "        if False:\n",
    ),
    (
        "digest annotation dropped",
        r"            BOUNDARY_DIGEST_ANNOTATION: boundary\.digest,\n",
        "",
    ),
    (
        "service account not rendered",
        r"        objects\.append\(_service_account\(name, namespace, boundary\.digest\)\)\n",
        "",
    ),
    ("name not validated", r"    if _NAME_RE\.fullmatch\(name\) is None:\n", "    if False:\n"),
    ("empty workloads accepted", r"    if not workloads:\n", "    if False:\n"),
    (
        "overlapping workload selectors accepted",
        r"            if not _disjoint\(first, second\):\n",
        "            if False:\n",
    ),
    (
        "only identical selectors refused",
        r"            if not _disjoint\(first, second\):\n",
        "            if first == second:\n",
    ),
    (
        "a shared key with equal values counted as disjoint",
        r"second\[key\] != value",
        "second[key] == value",
    ),
    (
        "only neighbouring pairs compared",
        r"        for second in selectors\[i \+ 1 :\]:\n",
        "        for second in selectors[i + 1 : i + 2]:\n",
    ),
]


def run_faults() -> None:
    original = MODULE.read_text(encoding="utf-8")
    try:
        for description, pattern, replacement in FAULTS:
            mutated, count = re.subn(pattern, replacement.replace("\\", "\\\\"), original, count=1)
            check("FTF-H027-P3A-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            MODULE.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P3A_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
            finally:
                MODULE.write_text(original, encoding="utf-8")
            check(
                "FTF-H027-P3A-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        MODULE.write_text(original, encoding="utf-8")
    check(
        "FTF-H027-P3A-FAULT",
        "module restored byte-identical",
        MODULE.read_text(encoding="utf-8") == original,
    )


def main() -> int:
    test_render()
    test_service_account()
    test_refusals()
    if os.environ.get("FTFH027P3A_SUITE_FAULT") != "1" and not FAILURES:
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3a: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P3a: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
