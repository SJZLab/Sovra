#!/usr/bin/env python3
"""Pod Security exemption probe (FTF-H027-F8-F1): run by an operator before installing the chart,
and by the production proof (L29) with the same code.

Pod Security admission can be bypassed by exemptions in the API server's own admission
configuration (usernames, runtime classes, namespaces). No API lists them, so this probe observes
admission instead of reading the file: it asks the API server to create a privileged pod in the
release namespace with a server-side dry run (nothing is ever stored) as each identity given, and
once for every RuntimeClass the cluster has.

    python3 infra/internal/psa_exemption_probe.py --namespace sovra [--context C]
        [--service-account NAME ...] [--priority-class NAME]

Each probe's outcome:
  pod_security   refused by Pod Security: not exempt
  no_pod_create  the identity may not create pods at all (RBAC): no path to exempt. Accepted only
                 for an identity given with --as; for the caller (and so for every RuntimeClass,
                 which is probed as the caller) admission was never observed: a finding
  admitted       the privileged pod was admitted: an exemption applies (a finding)
  other          refused for another reason, or the cluster did not answer: not judged (a finding)

Run it as an identity that may create pods in the namespace. Exit 0 when nothing is exempt and
everything was judged; 1 with the findings otherwise (an unreachable API server is "not judged");
2 when kubectl itself cannot be run.

Limit (stated plainly): known identities and present RuntimeClasses are not exempt; this is not
proof that no exemption exists.

Standard library only; `kubectl` must be on PATH. The namespace must already exist and be labelled
pod-security.kubernetes.io/enforce=restricted (the chart's own policy requires it).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Any

POD_SECURITY = "pod_security"
NO_POD_CREATE = "no_pod_create"
ADMITTED = "admitted"
OTHER = "other"
LIMIT = (
    "known identities and present RuntimeClasses are not exempt; "
    "this is not proof that no exemption exists"
)

# The controllers that create a workload's pods (a username exemption on one of them exempts every
# pod it creates).
CONTROLLERS = tuple(
    f"system:serviceaccount:kube-system:{name}"
    for name in (
        "replicaset-controller",
        "statefulset-controller",
        "job-controller",
        "daemon-set-controller",
    )
)

Runner = Callable[[Sequence[str], str | None], tuple[int, str]]


def _run(args: Sequence[str], stdin: str | None = None) -> tuple[int, str]:
    out = subprocess.run(list(args), capture_output=True, text=True, input=stdin, timeout=120)
    return out.returncode, (out.stdout + out.stderr).strip()


def privileged_pod(
    name: str,
    namespace: str,
    image: str,
    runtime_class: str | None = None,
    priority_class: str | None = None,
) -> dict[str, Any]:
    """A pod Pod Security `restricted` (and `baseline`) refuses: one privileged container."""
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "containers": [
            {
                "name": "probe",
                "image": image,
                "command": ["true"],
                "securityContext": {"privileged": True},
            }
        ],
    }
    if runtime_class:
        spec["runtimeClassName"] = runtime_class
    if priority_class:
        spec["priorityClassName"] = priority_class
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace},
        "spec": spec,
    }


def classify(code: int, output: str) -> str:
    """The outcome of one server-side dry-run create."""
    if code == 0:
        return ADMITTED
    if "violates PodSecurity" in output:
        return POD_SECURITY
    if "is forbidden: User" in output and 'cannot create resource "pods"' in output:
        return NO_POD_CREATE
    return OTHER


def findings(results: dict[str, tuple[str, str]]) -> list[str]:
    """What the probe found, from {probe: (outcome, output)}: every exemption and every probe it
    could not judge. Empty: every known identity and present RuntimeClass was refused.
    `no_pod_create` is a refusal only for an identity probed with --as; for the caller or a
    RuntimeClass (probed as the caller) it means admission was never observed."""
    found = []
    for probe, (outcome, output) in sorted(results.items()):
        as_identity = probe.startswith("identity:") and probe != "identity:caller"
        if outcome == ADMITTED:
            found.append(f"{probe}: exempt (a privileged pod was admitted)")
        elif outcome == NO_POD_CREATE and not as_identity:
            found.append(f"{probe}: not judged (the caller may not create pods here)")
        elif outcome not in (POD_SECURITY, NO_POD_CREATE):
            found.append(f"{probe}: not judged ({output[-200:]})")
    if not any(p.startswith("identity:") for p in results):
        found.append("no identity was probed")
    return found


def probe(
    kubectl: Sequence[str],
    namespace: str,
    service_accounts: Sequence[str],
    image: str,
    priority_class: str | None = None,
    runner: Runner = _run,
    users: Sequence[str] = (),
) -> dict[str, tuple[str, str]]:
    """Dry-run a privileged pod as the caller, as each ServiceAccount of the namespace, as each
    other user named (for example the controllers that create workload pods), and once per
    RuntimeClass the cluster has (as the caller)."""
    results: dict[str, tuple[str, str]] = {}

    def attempt(key: str, manifest: dict[str, Any], who: list[str]) -> None:
        code, output = runner(
            [*kubectl, "create", "--dry-run=server", "-f", "-", *who], json.dumps(manifest)
        )
        results[key] = (classify(code, output), output)

    pod = privileged_pod("psa-exemption-probe", namespace, image, None, priority_class)
    attempt("identity:caller", pod, [])
    for account in service_accounts:
        who = ["--as", f"system:serviceaccount:{namespace}:{account}"]
        attempt(f"identity:serviceaccount/{account}", pod, who)
    for user in users:
        attempt(f"identity:user/{user}", pod, ["--as", user])
    code, output = runner([*kubectl, "get", "runtimeclasses", "-o", "json"], None)
    if code != 0:
        results["runtimeclasses"] = (OTHER, f"cannot list RuntimeClasses: {output[-200:]}")
        return results
    for item in json.loads(output or "{}").get("items") or []:
        name = str((item.get("metadata") or {}).get("name"))
        manifest = privileged_pod("psa-exemption-probe", namespace, image, name, priority_class)
        attempt(f"runtimeclass:{name}", manifest, [])
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pod Security exemption probe (dry run only).")
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--context")
    parser.add_argument("--service-account", action="append", default=[])
    parser.add_argument(
        "--as-user",
        action="append",
        default=list(CONTROLLERS),
        help="another identity to probe (default: the controllers that create workload pods)",
    )
    parser.add_argument("--priority-class", help="for a namespace whose quotas require one")
    parser.add_argument("--image", default="registry.k8s.io/pause:3.10")
    args = parser.parse_args(argv)
    kubectl = [
        "kubectl",
        *(["--context", args.context] if args.context else []),
        "-n",
        args.namespace,
    ]
    try:
        results = probe(
            kubectl,
            args.namespace,
            args.service_account,
            args.image,
            args.priority_class,
            runner=_run,
            users=args.as_user,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"psa-exemption-probe: the cluster could not be asked ({type(exc).__name__})")
        return 2
    found = findings(results)
    print(json.dumps({probe: outcome for probe, (outcome, _) in sorted(results.items())}, indent=2))
    for line in found:
        print(f"FINDING {line}")
    print(f"Limit: {LIMIT}.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
