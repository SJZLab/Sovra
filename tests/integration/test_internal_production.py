"""FTF-R008-P2a -- the INTERNAL_PRODUCTION placement: infra/internal/helm/.

Static part (needs the pinned `helm` binary; CI installs it by version and checksum). The chart is
rendered with `helm template` and the rendered manifests are checked, each check shown able to
fail by a fault applied to the rendered documents:
  R01 every third-party image by digest; the Factory's own images by repository:tag.
  R02 the API and the web: at least two replicas, a PodDisruptionBudget, spread over nodes.
  R03 FTF-0803's exact-value rules on every pod: no hostPath, hostNetwork, hostPID, hostIPC,
      privileged, added capability, Docker socket or device; non-root; no service account token;
      no privilege escalation.
  R04 TLS-only listeners: the API (uvicorn ssl), the web (the D1 https server), the PostgreSQL
      stand-in (ssl on, every TCP rule hostssl after a hostnossl reject), the object store (S3
      over TLS); clients verify-full and HTTPS only.
  R05 no key material in a ConfigMap or in NOTES; a private key only in a kubernetes.io/tls Secret.
  R06 every certificate names only its own in-cluster DNS names (the object store adds its
      loopback); all issued by the one CA in the CA Secret, which holds no key.
  R07 every TLS pod carries the checksum of its material; a second render regenerates the whole
      set (no lookup outside a cluster) and every checksum changes together.
  R08 NetworkPolicy: a default deny for every pod of the release (ingress and egress), DNS to the
      cluster resolver only, and exactly the enumerated links: the stores by pod label (stand-ins)
      and the API's links to the identity provider and gateway as an ipBlock of each one's network.
      Every rule names its ports, no peer reaches another namespace (DNS excepted), and every
      policy is named for its release.
  R09 the private boundary rendered for the API and workers loads through the product's loader,
      SOVRA_PRIVATE_BOUNDARY is set on every Factory process that reaches a store, and the API's
      OIDC token/JWKS URLs and LiteLLM URL are declared on `identity` / `gateway` (the API refuses
      to start otherwise).
  R10 the stand-in init script is the compact placement's, byte for byte.
  R11 the production inventory (infra/internal/helm/dependency-inventory.yaml): schema-valid,
      INTERNAL_PRODUCTION on at least two hosts, no plaintext link, its deployed workloads exactly
      the rendered ones, every stand-in standing in for a provided store whose HA owner is the
      organisation, every supporting kind listed (search, queue, stores, secrets, identity,
      gateway, CA, DNS, time, observability, mirrors) and every provided one declared by a value
      the chart has.
  R12 the production shape (internal_production_values_provided.yaml: no stand-ins) renders no
      stand-in, every link is an ipBlock of its declared network, and its boundary and inventory
      hold; the chart refuses to render with a store or identity network missing or 0.0.0.0/0, an
      identity or gateway URL off its declared endpoint (user info, case, no port), a plaintext
      gateway, the stand-ins in a production install, fewer than two API or web replicas, a
      third-party image by tag, a store network overlapping the cluster's Service or pod network,
      or no pod network declared.
  The FTF-1804 strict-privacy verdict is computed for the rendered boundary and printed for
  information: it is blocked, because docs/operations/data_flow_diagrams.md documents the local
  stack's manifest, not this one; no strict-privacy claim is made for the chart.

Live part (Docker, kind, Calico): a three-node cluster; the Factory images built from this tree
and loaded; the chart installed with the stand-ins (internal_production_values.yaml):
  L01 every workload ready; the API's and the web's replicas on different nodes.
  L02 plaintext refused on every link: PostgreSQL without TLS, the object store over HTTP, the API
      and the web over HTTP; TLS with the placement CA answered.
  L03 the PostgreSQL contract: sovra_app opens only its own database, has no privilege, owns no
      table, is FORCE-RLS bound and limited; the superuser cannot log in over TCP.
  L04 the object store contract: the factory identity reaches its buckets, a wrong secret and an
      unsigned request are refused.
  L05 the boundary: inside the API pod an undeclared endpoint is refused before any socket opens;
      the declared object store is admitted.
  L06 NetworkPolicy enforced: a pod outside the release cannot reach a store; the API can.
  L07 the training worker, under the boundary, reaches the object store over HTTPS and is BLOCKED
      without an NVIDIA GPU (exit 3).
  L08 the API with a certificate but no key, and the web with no certificate, refuse to start.
  L09 the API reaches the identity provider and the gateway (one stub outside the release, the
      chart installed with its /32), both declared on the boundary; another port of that address
      is dropped.
  L10 `helm upgrade` with every TLS Secret present keeps every certificate and checksum; with one
      deleted, the whole set is regenerated under a new CA and every TLS pod rolls.
  L18 (FTF-R008-P2c-QW) in the namespace labelled restricted: a Job from each worker template
      admitted, a privileged one refused (the server's message shown); past the training class
      quota a training pod refused while the serving class admits one; an unclassed pod refused;
      every Factory pod's imageID is the digest the chart was given; the sweeper on the GPU node,
      Ready, answering host_process_view_unavailable.
  L20 (FTF-R008-P2c-S) serving protection, with the TEST-ONLY stand-in engine of FTF-1003-P4 behind
      the real serving front, pod entry and controller, and a SIMULATED GPU (the test patches the
      kind GPU node's status; the chart advertises none): with the serving pod (the controller's,
      in the serving class from SOVRA_SERVING_BYOC_PRIORITY_CLASS) on the GPU node, a training pod
      from the chart's template takes all the node's free CPU; the serving pod is neither evicted
      nor preempted, its front answers the declared client before, during and after (no request
      failing), and a training pod beyond capacity stays Pending, never nominated (preemptionPolicy
      Never). Then serving started on a node full of training pods preempts one: it carries the
      DisruptionTarget condition (PreemptionByScheduler), its Job fails and never succeeds, and
      serving becomes ready. L20's own arithmetic and verdicts are self-tested statically, each
      shown able to fail. The typed product outcome of a preempted training run is FTF-0801's.
  L23 (FTF-R008-P2c-MA) availability, one bounded loop over the single-replica components the
      chart deploys (Temporal, MLflow, Argilla, OpenSearch, Redis, OpenBao): data written through
      its dependent path, its controller scaled to zero until no pod of it is left (a plain pod
      delete races the controller's replacement), the dependent call made while it is gone ends
      with its typed unavailable result, never success (Law 17), the controller scaled back to one,
      and the data read back. The calls: Temporal's own CLI with
      the API's client certificate and a write token (no Factory workflow runs on Temporal yet);
      the Factory's MLflow client (TrackingUnavailableError); its Argilla client and review-queue
      client (ArgillaUnavailableError: the workspace list; Argilla's record search and status for
      OpenSearch; Argilla's job lookup, which reads Redis only, for Redis, while the review queue's
      own read keeps answering); the product's secret resolution for OpenBao (secret_backend_error),
      which comes back sealed until the operator's unseal, its recovery path. L23's verdict is
      self-tested statically, each fault shown RED.
  L22 (FTF-R008-P2c-MA) a real browser under the shipped CSP: headless Chromium on the host
      (tests/integration/browser_upload.py; the port-forwarded web, API and upload store at their
      deployed origins by host-resolver rules) loads the real upload page (/dataset-upload) from
      the web origin with a session for a fresh tenant, uploads a file straight to the upload origin
      and finalizes it (201, verified sha256 and size the file's) with no CSP violation or CSP
      console message; a PUT from the page to an origin outside connect-src is blocked (a
      connect-src securitypolicyviolation, the console's refusal, no answer). Its verdict is pure
      and self-tested statically.
  L27 (FTF-H027-F7) cloud metadata under the chart's own NetworkPolicies: a host-network listener
      serves 169.254.169.254:80 on every node; a pod outside the release must reach it (an absent
      or unreachable listener FAILS, never BLOCKED_EXTERNAL); from factory-api it is denied.
Static R14 (FTF-R008-P2c-QW, P2c-S): the workload classes (training never preempting, serving
preempting lower classes), their quotas and the two refusing quotas, no Node or simulated GPU,
every pod in its class, the worker templates on sovra-worker passing FTF-0805's pod check with
only their own Secrets, training and the sweeper on the GPU nodes.
Static R16 (FTF-R008-P2c-MA): every component the chart runs as one replica has an availability
line in the inventory (failure effect, recovery path, where its data lives, proven by L23), its
replicas the rendered ones, and L23 takes down exactly those components' own workloads.
Static R17 (FTF-R008-P3a): Section 79.1 in the production inventory: the container image, Python
package, npm package and model mirrors, the cluster's DNS, time, the certificate authority and
observability each have an entry stating provided or deployed, shared or isolated, and the value
that names it (only time and observability may be the cluster's with no value; the model mirror may
be deferred only while every component that loads model weights is), and the container image mirror
names every image value of the chart (tests/integration/inventory_support.py). It runs before
the render too, with its faults.
Static R18 (FTF-R008-P3a): the chart's Argilla start script runs the migration, the server and the
worker under the log-redacting supervisor (tests/integration/argilla_log_redaction.py), whose
behaviour against a stand-in child keeps every form of the password out of stdout and stderr
(split, unterminated), forwards SIGTERM and SIGINT and keeps the exit status; it runs before the
render too, with its faults.
Static R19 (FTF-R008-P3b): the chart's files/openbao/snapshot.sh is the compact operator script
byte for byte and holds every rule of tests/integration/openbao_snapshot.py (restore never passes
-force; rebuild is the only -force path, refused for another cluster id and for a non-fresh target,
checked after; the stale and --restore-older checks; 0600 files, never printed; secrets on stdin
only); no ci.yml upload-artifact path can match a snapshot; no template mounts or names the script
or a snapshot directory. It runs before the render too, with its faults.
Static R20 (FTF-H027-F8): the chart ships one ValidatingAdmissionPolicy and its binding that admit no
pod (create or update, ephemeral containers included) in the release namespace unless the namespace
enforces the restricted Pod Security Standard at the latest version (Deny, fail closed, bound to the
release namespace by name, the expression pinned); every ServiceAccount a rendered pod runs as is
found from the render (an explicit serviceAccountName, else the namespace's `default`).
Live L28 (FTF-H027-F8): for every ServiceAccount the installed release's manifest names or runs a pod
as (not a fixed list), `kubectl auth can-i` answers no to creating pods or any pod-creating
workload, to ephemeral containers (the subresource), and to altering NetworkPolicies, the
pod-security policy, RBAC (roles, role and cluster role bindings) or the namespace, in the namespace
and cluster-wide; a RoleBinding to `edit` for one of them is seen (fault; the check itself is
self-tested statically). A privileged pod is refused
by Pod Security in the labelled namespace; with the label removed the chart's policy refuses it and a
restricted pod alike (its message), while the same privileged pod is admitted in an unbound
namespace (control); the label is restored. Admission checks use server-side dry run.
Live L29 (FTF-H027-F8-F1): the operator's Pod Security exemption probe
(infra/internal/psa_exemption_probe.py, the same judge, self-tested statically) dry-runs a privileged
pod in the release namespace as the installing user and as every ServiceAccount the release names,
and once per RuntimeClass present: all are refused (or may not create pods), except the one class
this proof's API server exempts in its admission configuration (the in-situ fault), which the probe
finds, and only that one. Known identities and present RuntimeClasses are not exempt; this is not
proof that no exemption exists.
Live L25 (FTF-R008-P3b): the snapshot script through `kubectl exec` into openbao-0: a kv secret A,
save, secret B; the PVC and its pod removed (StatefulSet scaled to zero, the claim deleted, scaled
back: a new, empty claim); rebuild onto the uninitialised node, unsealed with L12's key on stdin:
A reads back, B does not, the cluster id is the sidecar's. Restore rolls back, refuses a stale
snapshot (typed) and a wrong --restore-older index, takes the exact one (logged), refuses a
world-readable snapshot, and OpenBao's HTTP 400 for a snapshot from a throwaway OpenBao pod is the
typed OTHER_CLUSTER refusal; rebuild refuses another cluster's id and a non-fresh target before
-force. The script's faults (-force in restore, freshness, cluster-id, stale and --restore-older
checks removed, world-readable) are each RED against throwaway pods.
Live L24 (FTF-R008-P3a): the Argilla server rolled to a pod whose `redis` resolves to its own
loopback (hostAliases; the chart's Secret, start script, supervisor and URL otherwise), so Redis
refuses at once and Argilla's configure_redis raises its error with the whole URL; the server
stops, its log shows that error with the marker where the password was and no form of the Redis
password; the alias is removed and Argilla rolled back. (A Redis scaled to zero black-holes the
connect in kind: redis-py raises TimeoutError, which Argilla neither retries nor reports with the
URL, a different path that prints no password.)

Run: python3 tests/integration/test_internal_production.py [--static-only]
Without helm on PATH the static part cannot run: locally that is reported and the run fails
unless --allow-missing-helm is given (CI never gives it).
"""

# ruff: noqa: E501 -- the probe scripts and fault labels read best on one line each

from __future__ import annotations

import base64
import copy
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# The sibling module resolves from this file's own directory, whether this file runs as a
# script or is loaded by path from another proof (tests/tasks/test_ftf_r008_p2c_s.py).
sys.path.insert(0, str(Path(__file__).resolve().parent))
import boundary_evidence_probe  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "infra" / "internal"))
import psa_exemption_probe as psa  # noqa: E402
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps/api"))

CHART = ROOT / "infra/internal/helm"
INVENTORY = CHART / "dependency-inventory.yaml"
SCHEMA = ROOT / "infra/internal/dependency-inventory.schema.json"
# A stand-in workload and the provided entry it stands in for.
STAND_INS = {
    "postgres": "postgres",
    "seaweedfs-factory": "object-store-factory",
    "seaweedfs-mlflow": "object-store-mlflow",
}
VALUES = Path(__file__).with_name("internal_production_values.yaml")
# The production shape (no stand-ins), rendered by R12 only.
VALUES_PROVIDED = Path(__file__).with_name("internal_production_values_provided.yaml")
RELEASE = "sovra"
NAMESPACE = "sovra"
CLUSTER = "sovra-production-proof"
NODE_IMAGE = "kindest/node:v1.31.2"
CALICO_MANIFEST_URL = (
    "https://raw.githubusercontent.com/projectcalico/calico/v3.28.2/manifests/calico.yaml"
)
# The probe image: the pinned Python base the compact placement already uses.
PY = "python@sha256:d1053354624536b044162aaab1e418bd000ea35184fb1ae098ab3166b1072e72"
# FTF-R008-P2c-QW: the static render's Factory digest (a fixed value: only its form is judged).
STATIC_FACTORY_DIGEST = "sha256:" + "5" * 64
PSA_ENFORCE = "pod-security.kubernetes.io/enforce"
# The Factory image's digest as the kind nodes hold it (set by build_and_load, read with crictl
# from every node: one true digest, the one a pod's status reports as its imageID).
FACTORY_DIGEST = ""
# Every pod the proof itself starts in the release namespace: restricted, and in the control class
# (the class quotas refuse an unclassed pod).
PROBE_POD_SPEC = {
    "priorityClassName": f"{RELEASE}-control",
    "automountServiceAccountToken": False,
    "securityContext": {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    },
}
PROBE_CONTAINER_SECURITY = {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}
BUILT = {
    "factory": "sovra-internal-factory-api",
    "web": "sovra-internal-factory-web",
    "mlflow": "sovra-internal-mlflow",
    "openbao": "sovra-internal-openbao",
}
DIGEST = re.compile(r"^[a-z0-9./_-]+@sha256:[0-9a-f]{64}$")
TLS_PODS = {
    "factory-api",
    "factory-web",
    "postgres",
    "seaweedfs-factory",
    "seaweedfs-mlflow",
    "mlflow",
    "openbao",
    "argilla",
    "redis",
    "opensearch",
    "temporal",
}
# The links the chart allows, (from, to, port): nothing else.
LINKS = {
    ("factory-api", "postgres", 5432),
    ("factory-api", "seaweedfs-factory", 8333),
    ("factory-migrate", "postgres", 5432),
    ("factory-buckets", "seaweedfs-factory", 8333),
    ("training-worker", "postgres", 5432),
    ("training-worker", "seaweedfs-factory", 8333),
    ("evaluation-worker", "postgres", 5432),
    ("evaluation-worker", "seaweedfs-factory", 8333),
    ("orphan-sweeper", "postgres", 5432),
    ("mlflow", "postgres", 5432),
    ("mlflow", "seaweedfs-mlflow", 8333),
    ("mlflow-bucket", "seaweedfs-mlflow", 8333),
    # Component links: always by pod label, both ways (the component is this chart's own).
    ("factory-api", "mlflow", 5443),
    ("factory-api", "openbao", 8200),
    ("factory-api", "argilla", 6900),
    ("factory-api", "temporal", 7233),
    ("argilla", "postgres", 5432),
    ("argilla", "redis", 6379),
    ("argilla", "opensearch", 9200),
    ("argilla-worker", "postgres", 5432),
    ("argilla-worker", "redis", 6379),
    ("argilla-worker", "opensearch", 9200),
    ("temporal", "postgres", 5432),
    ("temporal-schema", "postgres", 5432),
    ("temporal", "openbao", 8200),
}
# The API's links to the organisation's identity provider and LiteLLM gateway: an ipBlock of each
# one's declared network, its port only. In CI both are one stub outside the release.
CI_PROVIDED_LINKS = {
    ("factory-api", "cidr:10.244.0.0/16", 9443),
    ("factory-api", "cidr:10.244.0.0/16", 4000),
    # FTF-R008-P2c-U: the upload store (the organisation's; in CI a stand-in pod outside the
    # release): the API and its CORS job, an ipBlock of the store's own network, its port only.
    ("factory-api", "cidr:10.244.0.0/16", 8333),
    ("upload-bucket", "cidr:10.244.0.0/16", 8333),
}
# The render refusal of a resolver that is not an IP address (FTF-H027-P3c-3a, -3c).
NOT_AN_IP = "clusterDns.nameservers must be IP addresses"
# R12: the production shape renders no stand-in, so every link is an ipBlock of a declared network.
# Derived from that values file (its store ports are deliberately not the defaults).
_P = yaml.safe_load(VALUES_PROVIDED.read_text(encoding="utf-8"))["provided"]
PROVIDED_PG_PORT = int(_P["postgres"]["port"])
PROVIDED_S3_PORT = int(_P["objectStore"]["factory"]["port"])
PROVIDED_ML_S3_PORT = int(_P["objectStore"]["mlflow"]["port"])
PROVIDED_LINKS = {
    *(
        (src, "cidr:" + _P["network"], PROVIDED_PG_PORT)
        for src in (
            "factory-api",
            "factory-migrate",
            "training-worker",
            "evaluation-worker",
            "orphan-sweeper",
            "mlflow",
            "argilla",
            "argilla-worker",
            "temporal",
            "temporal-schema",
        )
    ),
    *((src, "cidr:" + _P["network"], PROVIDED_ML_S3_PORT) for src in ("mlflow", "mlflow-bucket")),
    ("factory-api", "mlflow", 5443),
    ("factory-api", "openbao", 8200),
    ("factory-api", "argilla", 6900),
    ("factory-api", "temporal", 7233),
    ("temporal", "openbao", 8200),
    *(
        (src, "redis" if port == 6379 else "opensearch", port)
        for src in ("argilla", "argilla-worker")
        for port in (6379, 9200)
    ),
    *(
        (src, "cidr:" + _P["network"], PROVIDED_S3_PORT)
        for src in ("factory-api", "factory-buckets", "training-worker", "evaluation-worker")
    ),
    (
        "factory-api",
        "cidr:" + _P["identityProvider"]["network"],
        int(_P["identityProvider"]["port"]),
    ),
    ("factory-api", "cidr:" + _P["modelGateway"]["network"], int(_P["modelGateway"]["port"])),
    *(
        (
            src,
            "cidr:" + _P["objectStore"]["upload"]["network"],
            int(_P["objectStore"]["upload"]["port"]),
        )
        for src in ("factory-api", "upload-bucket")
    ),
}
# Section 79.1 / 79.2: every supporting kind the inventory must list (as provided, deployed or
# deferred): a seven-container inventory is incomplete.
REQUIRED_KINDS = {
    "relational_store",
    "object_store",
    "search_engine",
    "job_queue",
    "secret_store",
    "identity_provider",
    "model_gateway",
    "certificate_authority",
    "dns",
    "time",
    "observability",
    "mirror",
}
FRONT_DOORS = {"factory-api": 8443, "factory-web": 3443}
# FTF-H027-P3c-2: what the cluster's own resolver gives the API pod for an undeclared public name,
# as the collector observes it (`no_answer`: forwarding closed, the check passes; `answered`: open,
# the check fails and the zero-egress probe reads failed). Pinned as observed, never softened.
# Observed in CI on PR #1345: the cluster resolver forwarded it. Since FTF-H027-P3c-3a every pod
# of the release uses only the provided resolver (`clusterDns.nameservers`; in CI the
# non-forwarding stand-in), so the name gets no answer and the check passes.
EVIDENCE_DNS_FORWARDING = "no_answer"
# Declared destinations the collector does not reach from the API pod at L05, with the cause
# class it records, as observed in CI on this placement (PR #1345). Each fails its check and the
# probe reads failed. Pinned as observed, never softened; each is explained:
# - secrets `openbao` (timed_out): at L05 OpenBao is uninitialised and NotReady by design, and
#   its Service publishes no NotReady pod, so nothing answers behind the Service address (the
#   timeout is what CI observed; which component drops the dial was not established). L12
#   shows the same check reach it once unsealed.
# Since FTF-H027-P3c-3b no other destination is pinned: `preview` declares nothing (the API's own
# Service was a declaration with no caller), and the identity provider and gateway stand-ins are
# TLS peers that answer HTTP with a certificate the API trusts (STUB_MANIFEST), so both are
# reached. They were `unreachable:tls_other` against the plain TCP stub before.
EVIDENCE_UNREACHED = {
    "secrets_routed": {"openbao": "unreachable:timed_out"},
}
# The collector's own routed check for `secrets`, run inside the API pod.
SECRETS_ROUTED = """
import json
from app.services import private_boundary_evidence as pbe
from packages.security import privacy_boundary as pb
observed, detail = pbe._routed_check("secrets", pb.runtime_private_boundary())
print("SECRETS_ROUTED=" + json.dumps([observed, detail.get("results")]))
"""
BOUNDARY_PROCESSES = {"factory-api", "training-worker", "evaluation-worker", "orphan-sweeper"}
FORBIDDEN_POD_KEYS = ("hostNetwork", "hostPID", "hostIPC")
# FTF-H027-P3c-3a: the resolver the release's pods use (the values this proof installs with): a
# non-forwarding stand-in outside the release, at a fixed Service address.
# The stand-in's pods carry the chart's default resolver label in their OWN namespace (Helm merges
# a values map into the default, so another label would be added to the default, not replace it).
DNS_NAMESPACE = "sovra-dns"
DNS_LABELS = {"k8s-app": "kube-dns"}
DNS_SERVER = "10.96.0.53"
DNS_PUBLIC_NAME = "example.com"

Docs = list[dict[str, Any]]


def run(
    args: list[str],
    *,
    timeout: float = 600,
    check: bool = False,
    inp: str | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, check=check, input=inp, cwd=cwd
    )


# -- rendering ------------------------------------------------------------------------------------


def render_cmd(extra: list[str] | None, tag: str, values: Path) -> list[str]:
    return [
        "helm",
        "template",
        RELEASE,
        str(CHART),
        "--namespace",
        NAMESPACE,
        "-f",
        str(values),
        "--set",
        f"images.factory.tag={tag}",
        # FTF-R008-P2c-QW: the Factory image by digest, as CI installs it (the worker templates are
        # judged by FTF-0805's pod check, which requires a digest).
        "--set",
        f"images.factory.digest={STATIC_FACTORY_DIGEST}",
        "--set",
        f"images.web.tag={tag}",
        "--set",
        f"images.mlflow.tag={tag}",
        "--set",
        f"images.openbao.tag={tag}",
        *(extra or []),
    ]


def try_render(extra: list[str], values: Path = VALUES) -> tuple[int, str]:
    """(exit code, error text) of a render that is expected to be refused."""
    out = run(render_cmd(extra, "render-check", values))
    return out.returncode, out.stderr


def render(
    extra: list[str] | None = None, tag: str = "render-check", values: Path = VALUES
) -> Docs:
    out = run(render_cmd(extra, tag, values))
    if out.returncode != 0:
        raise SystemExit(f"helm template failed: {out.stderr.strip()[:2000]}")
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def by_kind(docs: Docs, kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d.get("kind") == kind]


def workloads(docs: Docs) -> list[tuple[str, dict[str, Any]]]:
    """(name label, pod template) for every Deployment, StatefulSet and Job, and every PodTemplate
    (FTF-R008-P2c-QW: the worker templates are judged by the same pod rules)."""
    found = []
    for d in docs:
        if d.get("kind") in ("Deployment", "StatefulSet", "Job"):
            tmpl = d["spec"]["template"]
            found.append((tmpl["metadata"]["labels"]["app.kubernetes.io/name"], tmpl))
        elif d.get("kind") == "PodTemplate":
            tmpl = d["template"]
            found.append((tmpl["metadata"]["labels"]["app.kubernetes.io/name"], tmpl))
    return found


def env_of(container: dict[str, Any]) -> dict[str, str]:
    return {e["name"]: str(e.get("value", "")) for e in container.get("env") or []}


# -- static checks --------------------------------------------------------------------------------


def check_rendered(docs: Docs) -> list[str]:
    errors: list[str] = []

    def check(tag: str, ok: object, detail: str) -> None:
        if not ok:
            errors.append(f"{tag}: {detail}")

    pods = workloads(docs)
    check("R00", bool(pods), "nothing rendered")

    # R01 images
    for name, tmpl in pods:
        for c in tmpl["spec"]["containers"] + tmpl["spec"].get("initContainers", []):
            image = c["image"]
            # The Factory's own images, by tag or (FTF-R008-P2c-QW) by the digest they were built as.
            built = any(image.startswith((repo + ":", repo + "@")) for repo in BUILT.values())
            check(
                "R01",
                built or DIGEST.match(image),
                f"{name}: image {image} is not by digest",
            )
            if built:
                check("R01", not image.endswith(":"), f"{name}: built image without a tag")
            else:
                # A digest never changes: pulled when absent, never `Never` (CI loads only the
                # images it builds).
                check(
                    "R01",
                    c.get("imagePullPolicy") == "IfNotPresent",
                    f"{name}/{c['name']}: third-party image pull policy is not IfNotPresent",
                )

    # R02 replicas, PDB, spread
    deployments = {d["metadata"]["name"]: d for d in by_kind(docs, "Deployment")}
    pdbs = {
        d["spec"]["selector"]["matchLabels"]["app.kubernetes.io/name"]
        for d in by_kind(docs, "PodDisruptionBudget")
    }
    for door in FRONT_DOORS:
        dep = deployments.get(door) or {}
        spec = dep.get("spec") or {}
        check("R02", int(spec.get("replicas", 0)) >= 2, f"{door}: fewer than two replicas")
        check("R02", door in pdbs, f"{door}: no PodDisruptionBudget")
        spread = (spec.get("template") or {}).get("spec", {}).get("topologySpreadConstraints") or []
        check(
            "R02",
            any(
                s.get("topologyKey") == "kubernetes.io/hostname"
                and s.get("whenUnsatisfiable") == "DoNotSchedule"
                and "pod-template-hash" in (s.get("matchLabelKeys") or [])
                and s.get("nodeTaintsPolicy") == "Honor"
                for s in spread
            ),
            f"{door}: replicas not spread over nodes per revision (a rollout would hang)",
        )

    # R03 exact-value pod rules
    for name, tmpl in pods:
        spec = tmpl["spec"]
        # R15 (FTF-H027-P3c-3a): the pod resolves through the provided resolver only.
        check(
            "R15",
            spec.get("dnsPolicy") == "None"
            and spec.get("dnsConfig")
            == {
                "nameservers": [DNS_SERVER],
                "searches": [
                    f"{NAMESPACE}.svc.cluster.local",
                    "svc.cluster.local",
                    "cluster.local",
                ],
                "options": [{"name": "ndots", "value": "5"}],
            },
            f"{name}: does not resolve through the provided resolver only "
            f"({spec.get('dnsPolicy')!r}, {spec.get('dnsConfig')!r})",
        )
        for key in FORBIDDEN_POD_KEYS:
            check("R03", not spec.get(key), f"{name}: {key}")
        check(
            "R03",
            spec.get("automountServiceAccountToken") is False,
            f"{name}: service account token mounted",
        )
        check(
            "R03",
            (spec.get("securityContext") or {}).get("runAsNonRoot") is True,
            f"{name}: may run as root",
        )
        for v in spec.get("volumes") or []:
            check("R03", "hostPath" not in v, f"{name}: hostPath volume {v.get('name')}")
        # Secret files are mode 0440 root:<fsGroup>: a pod that mounts one must set fsGroup to its
        # own group, or its non-root user cannot read its credentials and certificates.
        mounts_secret = any("secret" in v or "projected" in v for v in spec.get("volumes") or [])
        psc = spec.get("securityContext") or {}
        if mounts_secret:
            check(
                "R03",
                psc.get("fsGroup") is not None and psc.get("fsGroup") == psc.get("runAsGroup"),
                f"{name}: mounts secrets without fsGroup equal to its runAsGroup",
            )
        for c in spec["containers"] + spec.get("initContainers", []):
            sc = c.get("securityContext") or {}
            check(
                "R03",
                sc.get("allowPrivilegeEscalation") is False and not sc.get("privileged"),
                f"{name}/{c['name']}: privileged or may escalate",
            )
            check(
                "R03",
                not ((sc.get("capabilities") or {}).get("add")),
                f"{name}/{c['name']}: adds a capability",
            )
            check(
                "R03",
                (sc.get("capabilities") or {}).get("drop") == ["ALL"],
                f"{name}/{c['name']}: does not drop every capability",
            )
            resources = json.dumps(c.get("resources") or {})
            # FTF-R008-P2c-QW: only a training-class `training-worker` pod may hold a GPU, exactly
            # one, its request equal to its limit (R14 requires it on the training template).
            gpu = c.get("resources") or {}
            gpu_ok = "nvidia.com/gpu" not in resources or (
                name == "training-worker"
                and tmpl["spec"].get("priorityClassName") == f"{RELEASE}-training"
                and (gpu.get("requests") or {}).get("nvidia.com/gpu")
                == (gpu.get("limits") or {}).get("nvidia.com/gpu")
                == "1"
            )
            check("R03", gpu_ok, f"{name}: a GPU outside the training worker's one")
            text = json.dumps(c)
            check("R03", "docker.sock" not in text, f"{name}: names the Docker socket")

    # R04 TLS-only listeners and verifying clients
    containers = {name: tmpl["spec"]["containers"][0] for name, tmpl in pods}
    api = containers.get("factory-api") or {}
    api_env = env_of(api)
    check(
        "R04",
        api_env.get("SOVRA_API_TLS_CERT_FILE") and api_env.get("SOVRA_API_TLS_KEY_FILE"),
        "the API is not given its certificate and key",
    )
    check(
        "R04",
        (api.get("readinessProbe") or {}).get("httpGet", {}).get("scheme") == "HTTPS",
        "the API's probe is not HTTPS",
    )
    web = containers.get("factory-web") or {}
    check(
        "R04",
        web.get("command") == ["node", "/srv/sovra/apps/web/server/https.mjs"]
        and env_of(web).get("SOVRA_WEB_TLS_CERT_FILE")
        and env_of(web).get("SOVRA_WEB_TLS_KEY_FILE"),
        "the web does not run the https server with its certificate",
    )
    pg = containers.get("postgres") or {}
    args = " ".join(pg.get("args") or [])
    check(
        "R04",
        "ssl=on" in args and "ssl_cert_file=" in args and "ssl_key_file=" in args,
        "the PostgreSQL stand-in does not serve TLS",
    )
    hba = next(
        (
            d["data"].get("pg_hba.conf", "")
            for d in by_kind(docs, "ConfigMap")
            if d["metadata"]["name"].endswith("-postgres-config")
        ),
        "",
    )
    rules = [ln.split() for ln in hba.splitlines() if ln.strip() and not ln.startswith("#")]
    tcp = [r for r in rules if r[0] != "local"]
    check(
        "R04",
        bool(tcp)
        and tcp[0] == ["hostnossl", "all", "all", "all", "reject"]
        and all(r[0] == "hostssl" or r[-1] == "reject" for r in tcp),
        "pg_hba admits a TCP connection without TLS",
    )
    s3 = containers.get("seaweedfs-factory") or {}
    start = next(
        (
            d["data"].get("start.sh", "")
            for d in by_kind(docs, "ConfigMap")
            if d["metadata"]["name"].endswith("-seaweedfs-start")
        ),
        "",
    )
    check(
        "R04",
        '-s3.cert.file="$cert"' in start and '-s3.key.file="$pkey"' in start and s3,
        "the object store does not serve S3 over TLS",
    )
    # FTF-R008-P2a2a: MLflow serves TLS at the pod and reaches its own store over verified HTTPS;
    # OpenBao's only configuration is the chart's TLS listener (never the image's plaintext one).
    ml = containers.get("mlflow") or {}
    ml_env = env_of(ml)
    check(
        "R04",
        bool(ml_env.get("SOVRA_MLFLOW_TLS_CERT_FILE"))
        and bool(ml_env.get("SOVRA_MLFLOW_TLS_KEY_FILE"))
        and (ml.get("readinessProbe") or {}).get("httpGet", {}).get("scheme") == "HTTPS",
        "MLflow does not serve TLS with its certificate",
    )
    for name, c in containers.items():
        e = env_of(c)
        if "SOVRA_MLFLOW_S3_ENDPOINT" in e:
            check(
                "R04",
                e["SOVRA_MLFLOW_S3_ENDPOINT"].startswith("https://")
                and bool(e.get("AWS_CA_BUNDLE")),
                f"{name}: MLflow's object store not over verified HTTPS",
            )
    bao = containers.get("openbao") or {}
    bao_config = next(
        (
            d["data"].get("config.hcl", "")
            for d in by_kind(docs, "ConfigMap")
            if d["metadata"]["name"].endswith("-openbao-config")
        ),
        "",
    )
    bao_set = next(
        (d for d in by_kind(docs, "StatefulSet") if d["metadata"]["name"] == "openbao"), {}
    )
    bao_svc = next((d for d in by_kind(docs, "Service") if d["metadata"]["name"] == "openbao"), {})
    check(
        "R04",
        bool(bao_svc) and not (bao_svc.get("spec") or {}).get("publishNotReadyAddresses"),
        "OpenBao's Service publishes a pod that is not Ready (uninitialised or sealed)",
    )
    check(
        "R04",
        (bao_set.get("spec") or {}).get("updateStrategy", {}).get("type") == "OnDelete",
        "OpenBao can be restarted (and re-sealed) by a chart upgrade: its update strategy is not OnDelete",
    )
    check(
        "R04",
        bao.get("command")
        == ["/usr/local/bin/bao", "server", "-config=/etc/sovra/openbao/config.hcl"]
        and not bao.get("args")
        and 'tls_cert_file   = "/etc/sovra/tls/tls.crt"' in bao_config
        and "tls_disable" not in bao_config,
        "OpenBao does not serve only its chart's TLS listener",
    )

    # FTF-R008-P2a2b: Redis serves TLS only (its plaintext port 0, the default user off); OpenSearch
    # has its security plugin on, TLS on HTTP and transport, no anonymous access and no demo
    # configuration; Argilla serves HTTPS and reaches Redis and OpenSearch over verified TLS;
    # Temporal requires a client certificate on its frontend, reaches PostgreSQL over verified TLS,
    # is never the auto-setup image, and its schema is the explicit Job's (over verified TLS).
    def script(suffix: str, key: str = "start.sh") -> str:
        return next(
            (
                d["data"].get(key, "")
                for d in by_kind(docs, "ConfigMap")
                if d["metadata"]["name"].endswith(suffix)
            ),
            "",
        )

    redis_start = script("-redis-start")
    redis_conf = redis_start.split("cat > /tmp/redis.conf <<CONF", 1)[-1].split("CONF\n", 1)[0]
    check(
        "R04",
        all(
            ln in redis_conf.splitlines()
            for ln in ("port 0", "tls-port 6379", "tls-cert-file $T/tls.crt", "user default off")
        )
        and (containers.get("redis") or {}).get("command")
        == ["/bin/sh", "/etc/sovra/start/start.sh"],
        "Redis does not serve TLS only, with the default user off",
    )
    os_start = script("-opensearch-start")
    os_env = env_of(containers.get("opensearch") or {})
    check(
        "R04",
        "plugins.security.ssl.http.enabled: true" in os_start
        and "plugins.security.ssl.transport.pemcert_filepath: sovra-tls/tls.crt" in os_start
        and "anonymous_auth_enabled: false" in os_start
        and "plugins.security.disabled" not in os_start
        and os_env.get("DISABLE_INSTALL_DEMO_CONFIG") == "true",
        "OpenSearch without its security plugin's TLS and authentication, or with its demo configuration",
    )
    check(
        "R04",
        os_env.get("DISABLE_PERFORMANCE_ANALYZER_AGENT_CLI") == "true",
        "OpenSearch runs its Performance Analyzer agent (an unauthenticated plaintext listener)",
    )
    worker_spec: dict[str, Any] = next((t["spec"] for n, t in pods if n == "argilla-worker"), {})
    worker_files = {
        it["path"]
        for v in worker_spec.get("volumes") or []
        for src in (v.get("projected") or {}).get("sources") or []
        for it in (src.get("secret") or {}).get("items") or []
    }
    check(
        "R04",
        bool(worker_files)
        and not ({"sovra_argilla_owner_password", "sovra_argilla_owner_api_key"} & worker_files),
        "Argilla's worker mounts the owner user's password or API key",
    )
    ag_start = script("-argilla-start")
    argilla = containers.get("argilla") or {}
    check(
        "R04",
        "UVICORN_SSL_CERTFILE=/etc/sovra/tls/tls.crt" in ag_start
        and "UVICORN_SSL_KEYFILE=/etc/sovra/tls/tls.key" in ag_start
        and (argilla.get("readinessProbe") or {}).get("httpGet", {}).get("scheme") == "HTTPS",
        "Argilla does not serve HTTPS with its certificate",
    )
    check(
        "R04",
        'ARGILLA_REDIS_URL="rediss://' in ag_start
        and "ssl_cert_reqs=required&ssl_check_hostname=true" in ag_start
        and 'ARGILLA_ELASTICSEARCH="https://' in ag_start
        and "ARGILLA_ELASTICSEARCH_SSL_VERIFY=true" in ag_start,
        "Argilla does not reach Redis and OpenSearch over verified TLS",
    )
    for finding in argilla_redis_bounds(ag_start):
        check("R16", False, finding)
    t_start = script("-temporal-start")
    t_schema = script("-temporal-start", "schema.sh")
    t_env = env_of(containers.get("temporal") or {})
    check(
        "R04",
        "export TEMPORAL_TLS_REQUIRE_CLIENT_AUTH=true" in t_start
        and "TEMPORAL_TLS_FRONTEND_CERT=$T/tls.crt" in t_start
        and "export SQL_TLS_ENABLED=true SQL_CA=/etc/sovra/provided-ca/ca.crt SQL_HOST_VERIFICATION=true"
        in t_start,
        "Temporal does not require a client certificate, or reaches PostgreSQL without verified TLS",
    )
    check(
        "R04",
        "--tls --tls-ca-file /etc/sovra/provided-ca/ca.crt" in t_schema
        and "--tls-disable-host-verification" not in t_schema,
        "the Temporal schema Job reaches PostgreSQL without verified TLS",
    )
    images = [c["image"] for _, tmpl in pods for c in tmpl["spec"]["containers"]]
    check(
        "R04",
        not any("auto-setup" in i for i in images)
        and (containers.get("temporal-schema") or {}).get("command")
        == ["/bin/sh", "/etc/sovra/start/schema.sh"],
        "Temporal's schema is not the explicit Job's (or an auto-setup image is deployed)",
    )
    # FTF-R008-P2b: the server starts only after its schema-wait init container has seen both
    # schemas at the newest version the admin-tools image ships, over verified TLS, the password in
    # psql's environment; a bounded wait fails it visibly.
    t_tmpl: dict[str, Any] = next((t for n, t in pods if n == "temporal"), {"spec": {}})
    t_init = t_tmpl["spec"].get("initContainers") or []
    waiter = [c for c in t_init if c["name"] == "schema-wait"]
    check(
        "R04",
        bool(t_init)
        and t_init[0]["name"] == "schema-wait"
        and len(waiter) == 1
        and waiter[0].get("command") == ["/bin/sh", "/etc/sovra/start/schema.sh", "wait"]
        and waiter[0].get("image") == (containers.get("temporal-schema") or {}).get("image")
        and 'if [ "${1:-}" = wait ]; then' in t_schema
        and "SELECT curr_version FROM schema_version WHERE version_partition = 0" in t_schema
        and '[ "$have" = "$want" ]' in t_schema
        and "sslmode=verify-full sslrootcert=/etc/sovra/provided-ca/ca.crt" in t_schema
        and "limit=${SOVRA_SCHEMA_WAIT_SECONDS:-600}" in t_schema
        and "PGPASSWORD=$SQL_PASSWORD" in t_schema,
        "Temporal's server can start before its schema is at the version it needs",
    )
    check(
        "R04",
        t_env.get("NUM_HISTORY_SHARDS") == "512",
        "Temporal's history shard count is not the chart value (512)",
    )
    # FTF-R008-P2b (Control-plane ruling D2(a)): the frontend authorizes every call (built-in
    # authorizer and JWT claim mapper, keys from OpenBao's identity issuer over verified HTTPS); it
    # accepts only the client CA; Temporal's own services use the internal frontend.
    check(
        "R04",
        "export TEMPORAL_AUTH_AUTHORIZER=default TEMPORAL_AUTH_CLAIM_MAPPER=default" in t_start
        and 'export TEMPORAL_JWT_KEY_SOURCE1="$SOVRA_TEMPORAL_JWKS_URL" TEMPORAL_JWT_PERMISSIONS_CLAIM=permissions'
        in t_start
        and t_env.get("SOVRA_TEMPORAL_JWKS_URL")
        == "https://openbao:8200/v1/identity/oidc/.well-known/keys"
        and t_env.get("SSL_CERT_FILE") == "/etc/sovra/placement-ca/ca.crt",
        "Temporal's frontend does not authorize with tokens from OpenBao's issuer over verified HTTPS",
    )
    check(
        "R04",
        "export TEMPORAL_TLS_CLIENT1_CA_CERT=$T/client-ca.crt TEMPORAL_TLS_CLIENT2_CA_CERT=$T/client-ca.crt"
        in t_start
        and "export USE_INTERNAL_FRONTEND=true SERVICES=frontend:internal-frontend:history:matching:worker"
        in t_start,
        "Temporal's frontend accepts another CA than its client CA, or its own services use the frontend",
    )
    # FTF-R008-P2b: OpenSearch's users and roles come only from its security-admin container (the
    # admin certificate's DN is the only admin DN; the node never seeds them from files), and a
    # changed Secret rolls the OpenSearch and Argilla pods.
    os_set: dict[str, Any] = next(
        (t for n, t in pods if n == "opensearch"), {"spec": {"containers": []}}
    )
    admin_c = [c for c in os_set["spec"]["containers"] if c["name"] == "security-admin"]
    check(
        "R04",
        "allow_default_init_securityindex" not in os_start
        and 'plugins.security.authcz.admin_dn: ["CN=sovra-opensearch-admin"]' in os_start
        and len(admin_c) == 1
        and admin_c[0].get("command") == ["/bin/sh", "/etc/sovra/start/start.sh", "admin"]
        and {"ip": "127.0.0.1", "hostnames": ["opensearch"]}
        in (os_set["spec"].get("hostAliases") or []),
        "OpenSearch's users are not applied by its security-admin container alone (or another admin DN)",
    )
    # H2: the admin key and the security-admin container's memory volume are invisible to the
    # node: no shared process namespace, and neither volume among the node container's mounts.
    os_node = [c for c in os_set["spec"]["containers"] if c["name"] == "opensearch"]
    node_mounts = {m["name"] for c in os_node for m in c.get("volumeMounts") or []}
    check(
        "R04",
        os_set["spec"].get("shareProcessNamespace") is False
        and len(os_node) == 1
        and not node_mounts & {"opensearch-admin", "admin-tmp"},
        "OpenSearch's node can see the admin key (shared process namespace or a shared mount)",
    )
    # The pod is Ready only after this start's apply (marker cleared first, set after the apply),
    # and the unencrypted admin key copy is in memory on a read-only root (13:28Z (1), (4)).
    admin_tmp: dict[str, Any] = next(
        (v for v in os_set["spec"].get("volumes") or [] if v["name"] == "admin-tmp"), {}
    )
    sa = admin_c[0] if admin_c else {}
    probe = ((sa.get("readinessProbe") or {}).get("exec") or {}).get("command")
    apply_at = os_start.find("securityadmin.sh -cd")
    check(
        "R04",
        probe == ["test", "-f", "/tmp/sovra-applied"]
        and -1 < os_start.find("rm -f /tmp/sovra-applied") < apply_at
        and os_start.find("touch /tmp/sovra-applied") > apply_at > -1
        and "|| true" not in os_start[apply_at : os_start.find("touch /tmp/sovra-applied")]
        and """trap 'rm -rf "$S"' EXIT""" in os_start
        and '[ -n "$admin_hash" ] && [ -n "$argilla_hash" ]' in os_start,
        "OpenSearch's pod can be Ready before this start's security apply succeeded",
    )
    check(
        "R04",
        (admin_tmp.get("emptyDir") or {}).get("medium") == "Memory"
        and (sa.get("securityContext") or {}).get("readOnlyRootFilesystem") is True,
        "the admin key's rewrap is not on a memory volume under a read-only root",
    )
    check(
        "R04",
        "export TEMPORAL_JWT_KEY_REFRESH=1m" in t_start,
        "Temporal's signing-key refresh interval is not the stated 1m",
    )
    check(
        "R04",
        'plugins.security.nodes_dn: ["CN=opensearch"]' in os_start
        and "plugins.security.ssl.http.clientauth_mode: OPTIONAL" in os_start
        and "plugins.security.ssl.http.pemtrustedcas_filepath: sovra-ca/ca.crt" in os_start
        and "plugins.security.ssl.transport.pemtrustedcas_filepath: sovra-ca/ca.crt" in os_start,
        "OpenSearch's node DN, HTTP client-certificate mode or trusted CA is not pinned",
    )
    for name in ("opensearch", "argilla", "argilla-worker"):
        pod_tmpl: dict[str, Any] = next((t for n, t in pods if n == name), {"metadata": {}})
        check(
            "R04",
            re.fullmatch(
                r"[0-9a-f]{64}",
                str(
                    (pod_tmpl["metadata"].get("annotations") or {}).get(
                        "sovra.dev/opensearch-users-checksum"
                    )
                ),
            ),
            f"{name}: a rotated OpenSearch password would not roll it",
        )

    # Control-plane condition (2026-12-03): every PostgreSQL client is verify-full with a root
    # certificate, wherever an sslmode could be set (PGSSLMODE, or a URL / argument naming one),
    # and every S3 client uses HTTPS with a CA bundle. Anything weaker is RED.
    db_clients = {
        "factory-api",
        "factory-migrate",
        "training-worker",
        "evaluation-worker",
        "orphan-sweeper",
    }
    for name, c in containers.items():
        e = env_of(c)
        if name in db_clients or "PGSSLMODE" in e or "SOVRA_DATABASE_URL" in e:
            check(
                "R04",
                e.get("PGSSLMODE") == "verify-full" and e.get("PGSSLROOTCERT"),
                f"{name}: PostgreSQL not verify-full against a root certificate",
            )
        for text in [*e.values(), *(c.get("args") or []), *(c.get("command") or [])]:
            for mode in re.findall(r"sslmode=([a-z-]+)", str(text)):
                check("R04", mode == "verify-full", f"{name}: sslmode={mode} in a setting")
        if any(k.startswith("SOVRA_STORAGE_S3_") for k in e):
            check(
                "R04",
                e.get("SOVRA_STORAGE_S3_SCHEME") == "https" and e.get("AWS_CA_BUNDLE"),
                f"{name}: object store not over verified HTTPS",
            )
    for svc in by_kind(docs, "Service"):
        for port in svc["spec"]["ports"]:
            check(
                "R04",
                port.get("name") in ("https", "s3-https", "postgres", "redis-tls", "grpc-mtls"),
                f"service {svc['metadata']['name']}: port {port.get('name')} is not a TLS port",
            )

    # Temporal (FTF-R008-P2b): the chart creates no OpenBao OIDC key or role. Every role on the
    # signing key whose template emits `permissions` can mint a token Temporal accepts, so creating
    # them stays with the operator's OpenBao policy (README "Temporal").
    rendered = json.dumps(docs)
    check(
        "R04",
        "identity/oidc/role" not in rendered and "identity/oidc/key" not in rendered,
        "the chart creates an OpenBao OIDC key or role (a new way to mint Temporal tokens)",
    )

    # R05 no key material outside a TLS Secret
    for d in docs:
        if d.get("kind") == "Secret" and d.get("type") == "kubernetes.io/tls":
            continue
        text = json.dumps(d)
        decoded = ""
        if d.get("kind") == "Secret":
            decoded = " ".join(
                base64.b64decode(v).decode("utf-8", "replace")
                for v in (d.get("data") or {}).values()
            )
        # Key material is a PEM private-key block: its header followed by base64 (in the JSON
        # text a line break is the two characters \n). A script that only names the labels (the
        # OpenSearch admin key's PKCS#8 rewrap, FTF-R008-P2b) holds no key.
        pem = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:\s|\\n)*[A-Za-z0-9+/=]{20,}")
        check(
            "R05",
            not pem.search(text) and not pem.search(decoded),
            f"{d.get('kind')} {d.get('metadata', {}).get('name')}: holds a private key",
        )

    # R05 (P2a2a certification advisory A2): the chart never initialises or unseals OpenBao, so no
    # Job and no Secret names an operator init, an unseal, a root token or unseal keys.
    for d in docs:
        if d.get("kind") not in ("Job", "Secret"):
            continue
        text = json.dumps(d).lower()
        if d.get("kind") == "Secret":
            text += " ".join(
                base64.b64decode(v).decode("utf-8", "replace").lower()
                for v in (d.get("data") or {}).values()
            )
        for word in (
            "operator init",
            "operator unseal",
            "sys/init",
            "sys/unseal",
            "root_token",
            "unseal_keys",
        ):
            check(
                "R05",
                word not in text,
                f"{d.get('kind')} {d.get('metadata', {}).get('name')}: mentions {word} (the chart never initialises or unseals OpenBao)",
            )

    # R13 (FTF-R008-P2a2b-F1): no script the chart renders passes a secret on a command line
    # (tests/integration/script_argv.py); the chart's files are checked directly too (check_files).
    from script_argv import argv_secret_findings

    for d in by_kind(docs, "ConfigMap"):
        for key, text in (d.get("data") or {}).items():
            if key.endswith(".sh"):
                for finding in argv_secret_findings(f"{d['metadata']['name']}/{key}", text):
                    check("R13", False, finding)

    # R06 certificates: own in-cluster names only, one CA
    errors.extend(check_certificates(docs))

    # R07 checksum annotation on every TLS pod
    for name, tmpl in pods:
        if name in TLS_PODS:
            check(
                "R07",
                re.fullmatch(
                    r"[0-9a-f]{64}",
                    str((tmpl["metadata"].get("annotations") or {}).get("sovra.dev/tls-checksum")),
                ),
                f"{name}: no TLS checksum annotation (it would not roll on rotation)",
            )

    # R14 workload classes and the worker templates (FTF-R008-P2c-QW)
    errors.extend(check_classes(docs))

    # R20 the chart's own Pod Security enforcement (FTF-H027-F8)
    errors.extend(check_pod_security(docs))

    # R08 NetworkPolicy
    errors.extend(check_network_policies(docs))

    # R09 boundary
    errors.extend(check_boundary(docs))

    # R15 the upload store (FTF-R008-P2c-U)
    errors.extend(check_upload_store(docs, CI_VALUES))
    return errors


def certificates(docs: Docs) -> tuple[Any, dict[str, Any]]:
    from cryptography import x509

    ca = None
    certs = {}
    for d in by_kind(docs, "Secret"):
        data = d.get("data") or {}
        labels = d["metadata"].get("labels", {})
        if "sovra.dev/temporal-tls" in labels or "sovra.dev/opensearch-tls" in labels:
            continue  # Temporal's and OpenSearch's own CAs (their own checks)
        if d.get("type") == "kubernetes.io/tls":
            certs[d["metadata"]["labels"]["app.kubernetes.io/name"]] = (
                x509.load_pem_x509_certificate(base64.b64decode(data["tls.crt"]))
            )
        elif "ca.crt" in data:
            ca = x509.load_pem_x509_certificate(base64.b64decode(data["ca.crt"]))
    return ca, certs


def check_certificates(docs: Docs) -> list[str]:
    from cryptography import x509
    from cryptography.hazmat.primitives.asymmetric import padding

    errors = []
    ca, certs = certificates(docs)
    ca_secrets = [
        d
        for d in by_kind(docs, "Secret")
        if d.get("type") != "kubernetes.io/tls" and "ca.crt" in (d.get("data") or {})
    ]
    if ca is None or len(ca_secrets) != 1:
        return ["R06: not exactly one CA Secret"]
    if set(ca_secrets[0]["data"]) != {"ca.crt"}:
        errors.append("R06: the CA Secret holds more than its certificate")
    placement_pods = TLS_PODS - {"temporal", "opensearch"}
    if set(certs) != placement_pods:
        errors.append(f"R06: certificates for {sorted(certs)}, not {sorted(placement_pods)}")
    for svc, cert in certs.items():
        try:
            ca.public_key().verify(
                cert.signature,
                cert.tbs_certificate_bytes,
                padding.PKCS1v15(),
                cert.signature_hash_algorithm,
            )
        except Exception:  # noqa: BLE001 - any verification failure is the finding
            errors.append(f"R06: {svc} is not issued by the placement CA")
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = set(san.get_values_for_type(x509.DNSName))
        ips = {str(i) for i in san.get_values_for_type(x509.IPAddress)}
        own = {
            svc,
            f"{svc}.{NAMESPACE}",
            f"{svc}.{NAMESPACE}.svc",
            f"{svc}.{NAMESPACE}.svc.cluster.local",
        }
        loopback = svc.startswith("seaweedfs-")
        want_names = own | ({"localhost"} if loopback else set())
        want_ips = {"127.0.0.1"} if loopback else set()
        if names != want_names or ips != want_ips:
            errors.append(f"R06: {svc} names {sorted(names | ips)}, not its own in-cluster names")
    errors.extend(check_temporal_certificates(docs, ca))
    return errors


def _issued_by(cert: Any, ca: Any) -> bool:
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        ca.public_key().verify(
            cert.signature,
            cert.tbs_certificate_bytes,
            padding.PKCS1v15(),
            cert.signature_hash_algorithm,
        )
    except Exception:  # noqa: BLE001 - any verification failure means "not issued by"
        return False
    return True


def check_temporal_certificates(docs: Docs, placement_ca: Any) -> list[str]:
    """R06 (FTF-R008-P2a2b, P2b): Temporal's CA issued exactly Temporal's server certificate (its own
    in-cluster names); Temporal's client CA issued exactly the Factory API's client certificate,
    and is the only CA the frontend accepts (the server Secret's client-ca.crt); neither is the
    placement CA nor the other; each Secret is mounted by its one workload only."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    errors = []
    parts = {
        d["metadata"]["labels"]["sovra.dev/temporal-tls"]: d
        for d in by_kind(docs, "Secret")
        if "sovra.dev/temporal-tls" in d["metadata"].get("labels", {})
    }
    if set(parts) != {"server", "client"}:
        return [f"R06: Temporal's TLS Secrets are {sorted(parts)}, not server and client"]
    load = x509.load_pem_x509_certificate

    def der(cert: Any) -> bytes:
        return bytes(cert.public_bytes(serialization.Encoding.DER))

    cas = {base64.b64decode(d["data"]["ca.crt"]) for d in parts.values()}
    if len(cas) != 1:
        return ["R06: Temporal's server and client Secrets name different server CAs"]
    if "client-ca.crt" not in parts["server"]["data"]:
        return ["R06: Temporal's server Secret has no client CA (client-ca.crt)"]
    tca = load(next(iter(cas)))
    cca = load(base64.b64decode(parts["server"]["data"]["client-ca.crt"]))
    if der(tca) == der(placement_ca) or der(cca) == der(placement_ca):
        errors.append(
            "R06: a Temporal CA is the placement CA (any workload's certificate would be accepted)"
        )
    if der(tca) == der(cca):
        errors.append(
            "R06: Temporal's client CA is its server CA (its own certificate would pass the frontend's authorizer)"
        )
    server = load(base64.b64decode(parts["server"]["data"]["tls.crt"]))
    client = load(base64.b64decode(parts["client"]["data"]["tls.crt"]))
    if not _issued_by(server, tca):
        errors.append("R06: Temporal's server certificate is not issued by Temporal's CA")
    if not _issued_by(client, cca):
        errors.append(
            "R06: the API's Temporal client certificate is not issued by Temporal's client CA"
        )
    for what, cert in (("server", server), ("client", client)):
        if _issued_by(cert, placement_ca):
            errors.append(f"R06: Temporal's {what} certificate is issued by the placement CA")
    if _issued_by(server, cca):
        errors.append("R06: Temporal's server certificate is issued by the client CA")
    names = set(
        server.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.DNSName)
    )
    own = {
        "temporal",
        f"temporal.{NAMESPACE}",
        f"temporal.{NAMESPACE}.svc",
        f"temporal.{NAMESPACE}.svc.cluster.local",
    }
    if names != own:
        errors.append(
            f"R06: Temporal's certificate names {sorted(names)}, not its own in-cluster names"
        )
    cn = client.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
    if [a.value for a in cn] != ["factory-api"]:
        errors.append("R06: Temporal's client certificate is not the Factory API's")
    # Each Secret is mounted by its one workload only.
    mounted: dict[str, set[str]] = {"server": set(), "client": set()}
    names_of = {d["metadata"]["name"]: part for part, d in parts.items()}
    for name, tmpl in workloads(docs):
        for v in tmpl["spec"].get("volumes") or []:
            part = names_of.get((v.get("secret") or {}).get("secretName", ""))
            if part:
                mounted[part].add(name)
    if mounted != {"server": {"temporal"}, "client": {"factory-api"}}:
        errors.append(
            f"R06: Temporal's TLS Secrets are mounted by {mounted}, not temporal and factory-api only"
        )
    errors.extend(check_opensearch_certificates(docs, placement_ca, {der(tca), der(cca)}))
    return errors


def check_opensearch_certificates(
    docs: Docs, placement_ca: Any, other_cas: set[bytes]
) -> list[str]:
    """R06 (FTF-R008-P2b): OpenSearch's own CA issued exactly its node certificate (subject
    CN=opensearch, its own in-cluster names) and its admin certificate (subject
    CN=sovra-opensearch-admin, no name); that CA is neither the placement CA nor a Temporal CA, and
    neither certificate is issued by the placement CA. The node trusts that CA alone (its sovra-ca
    mount is the node Secret's ca.crt, as is Argilla's OpenSearch CA). The admin Secret is mounted
    only in the OpenSearch pod's security-admin container, the node Secret only in the OpenSearch
    pod and (its ca.crt alone) in Argilla."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    errors = []
    parts = {
        d["metadata"]["labels"]["sovra.dev/opensearch-tls"]: d
        for d in by_kind(docs, "Secret")
        if "sovra.dev/opensearch-tls" in d["metadata"].get("labels", {})
    }
    if set(parts) != {"node", "admin"}:
        return [f"R06: OpenSearch's TLS Secrets are {sorted(parts)}, not node and admin"]
    load = x509.load_pem_x509_certificate

    def der(cert: Any) -> bytes:
        return bytes(cert.public_bytes(serialization.Encoding.DER))

    cas = {base64.b64decode(d["data"]["ca.crt"]) for d in parts.values()}
    if len(cas) != 1:
        return ["R06: OpenSearch's node and admin Secrets name different CAs"]
    osca = load(next(iter(cas)))
    if der(osca) == der(placement_ca) or der(osca) in other_cas:
        errors.append("R06: OpenSearch's CA is the placement CA or a Temporal CA")
    node = load(base64.b64decode(parts["node"]["data"]["tls.crt"]))
    admin = load(base64.b64decode(parts["admin"]["data"]["tls.crt"]))
    for what, cert in (("node", node), ("admin", admin)):
        if not _issued_by(cert, osca):
            errors.append(f"R06: OpenSearch's {what} certificate is not issued by OpenSearch's CA")
        if _issued_by(cert, placement_ca):
            errors.append(f"R06: OpenSearch's {what} certificate is issued by the placement CA")
    if node.subject.rfc4514_string() != "CN=opensearch":
        errors.append(
            f"R06: OpenSearch's node certificate subject is {node.subject.rfc4514_string()}"
        )
    names = set(
        node.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.DNSName)
    )
    own = {
        "opensearch",
        f"opensearch.{NAMESPACE}",
        f"opensearch.{NAMESPACE}.svc",
        f"opensearch.{NAMESPACE}.svc.cluster.local",
    }
    if names != own:
        errors.append(
            f"R06: OpenSearch's certificate names {sorted(names)}, not its own in-cluster names"
        )
    if admin.subject.rfc4514_string() != "CN=sovra-opensearch-admin":
        errors.append(
            f"R06: the OpenSearch admin certificate's subject is {admin.subject.rfc4514_string()}"
        )
    try:
        san = admin.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if list(san):
            errors.append("R06: the OpenSearch admin certificate names a host")
    except x509.ExtensionNotFound:
        pass
    # Who mounts what: container -> (volume, mountPath, items) for each OpenSearch Secret.
    names_of = {d["metadata"]["name"]: part for part, d in parts.items()}
    users: dict[str, set[str]] = {"node": set(), "admin": set()}
    for name, tmpl in workloads(docs):
        vols = {}
        for v in tmpl["spec"].get("volumes") or []:
            sec = v.get("secret") or {}
            part = names_of.get(sec.get("secretName", ""))
            if part:
                keys = tuple(sorted(i["key"] for i in sec.get("items") or []))
                vols[v["name"]] = (part, keys)
        for c in tmpl["spec"]["containers"] + tmpl["spec"].get("initContainers", []):
            for m in c.get("volumeMounts") or []:
                if m["name"] in vols:
                    part, keys = vols[m["name"]]
                    users[part].add(f"{name}/{c['name']}:{m['mountPath']}:{','.join(keys)}")
    want = {
        "admin": {"opensearch/security-admin:/etc/sovra/opensearch-admin:tls.crt,tls.key"},
        "node": {
            "opensearch/opensearch:/usr/share/opensearch/config/sovra-tls:tls.crt,tls.key",
            "opensearch/opensearch:/usr/share/opensearch/config/sovra-ca:ca.crt",
            "opensearch/security-admin:/usr/share/opensearch/config/sovra-ca:ca.crt",
            "argilla/server:/etc/sovra/opensearch-ca:ca.crt",
            "argilla-worker/worker:/etc/sovra/opensearch-ca:ca.crt",
        },
    }
    if users != want:
        errors.append(f"R06: OpenSearch's TLS Secrets are mounted as {users}, not {want}")
    return errors


def check_network_policies(
    docs: Docs, expected: set[tuple[str, str, int]] | None = None
) -> list[str]:
    """R08: `expected` is every egress link (from, to, port); `to` is a pod name, or `cidr:<net>`
    for an ipBlock. Default: the stand-in render's store links plus the CI identity/gateway links."""
    expected = (LINKS | CI_PROVIDED_LINKS) if expected is None else expected
    errors = []
    policies = by_kind(docs, "NetworkPolicy")
    deny = [
        p
        for p in policies
        if p["spec"]["podSelector"].get("matchLabels") == {"app.kubernetes.io/instance": RELEASE}
        and sorted(p["spec"].get("policyTypes") or []) == ["Egress", "Ingress"]
        and not p["spec"].get("ingress")
        and not p["spec"].get("egress")
    ]
    if len(deny) != 1:
        errors.append("R08: no default deny (ingress and egress) for every pod of the release")
    links = set()
    doors = {}
    for p in policies:
        if p in deny:
            continue
        sel = p["spec"]["podSelector"].get("matchLabels") or {}
        name = sel.get("app.kubernetes.io/name")
        for rule in p["spec"].get("egress") or []:
            ports = {x["port"] for x in rule.get("ports") or []}
            peers = rule.get("to") or []
            if not peers:
                errors.append(f"R08: {p['metadata']['name']} allows egress to anywhere")
            for peer in peers:
                target = (
                    (peer.get("podSelector") or {})
                    .get("matchLabels", {})
                    .get("app.kubernetes.io/name")
                )
                if "ipBlock" in peer:
                    block = peer["ipBlock"]
                    cidr = str(block.get("cidr", ""))
                    if cidr.endswith("/0") or block.get("except") or set(peer) != {"ipBlock"}:
                        errors.append(
                            f"R08: {p['metadata']['name']} ipBlock {cidr} is not one network"
                        )
                    target = "cidr:" + cidr
                if (peer.get("podSelector") or {}).get("matchLabels") == DNS_LABELS:
                    ns = (peer.get("namespaceSelector") or {}).get("matchLabels") or {}
                    if ns != {"kubernetes.io/metadata.name": DNS_NAMESPACE}:
                        errors.append(
                            "R08: DNS rule reaches the resolver label outside its namespace"
                        )
                    if ports != {53} or name is not None:
                        errors.append("R08: DNS rule is wider than the cluster resolver")
                    continue
                for port in ports:
                    links.add((name, target, port))
        if not p["metadata"]["name"].startswith(f"{RELEASE}-"):
            errors.append(f"R08: {p['metadata']['name']} is not named for its release")
        for rule in (p["spec"].get("egress") or []) + (p["spec"].get("ingress") or []):
            if not rule.get("ports"):
                errors.append(f"R08: {p['metadata']['name']} has a rule open on every port")
            for peer in (rule.get("to") or []) + (rule.get("from") or []):
                selector = peer.get("podSelector") or {}
                is_dns = selector.get("matchLabels") == DNS_LABELS
                if "namespaceSelector" in peer and not is_dns:
                    errors.append(f"R08: {p['metadata']['name']} reaches pods in another namespace")
        for rule in p["spec"].get("ingress") or []:
            ports = {x["port"] for x in rule.get("ports") or []}
            if not rule.get("from"):
                doors[name] = ports
            else:
                for peer in rule["from"]:
                    src = (
                        (peer.get("podSelector") or {})
                        .get("matchLabels", {})
                        .get("app.kubernetes.io/name")
                    )
                    for port in ports:
                        if (src, name, port) not in LINKS:
                            errors.append(f"R08: ingress {src} -> {name}:{port} is not a link")
    if links != expected:
        errors.append(f"R08: egress links differ: {sorted(map(str, links ^ expected))[:4]}")
    if doors != {k: {v} for k, v in FRONT_DOORS.items()}:
        errors.append(f"R08: open ingress on {doors}, not exactly the two front doors")
    return errors


def boundary_text(docs: Docs) -> str:
    return next(
        (
            d["data"]["private_data_plane.yaml"]
            for d in by_kind(docs, "ConfigMap")
            if d["metadata"]["name"].endswith("-private-boundary")
        ),
        "",
    )


CI_VALUES = yaml.safe_load(VALUES.read_text(encoding="utf-8"))
UPLOAD_KEYRING = "sovra-object-store-upload"  # values.yaml secrets.objectStoreUpload
UPLOAD_KEYS = {(UPLOAD_KEYRING, "api_access_key"), (UPLOAD_KEYRING, "api_secret_key")}


def rendered_boundary(docs: Docs) -> Any:
    from packages.security import privacy_boundary as pb

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "b.yaml"
        path.write_text(boundary_text(docs), encoding="utf-8")
        try:
            return pb.load_private_boundary(path)
        except pb.PrivacyBoundaryError:
            return None


def check_upload_store(docs: Docs, values: dict[str, Any]) -> list[str]:
    """R15 (FTF-R008-P2c-U): the dataset upload store is `provided.objectStore.upload`, declared
    like the other provided stores and never deployed by the chart. The API's upload endpoint is
    exactly that declaration, on the boundary's `data` surface (the product's own start check
    passes it); only the API and its CORS job hold the upload identity's keys; the CORS job writes
    exactly settings.publicWebOrigin and verifies the store against its own CA, which the API's
    trust bundle carries too."""
    from app.datasets import direct_object_storage_upload as dos

    errors: list[str] = []
    up = values["provided"]["objectStore"]["upload"]
    endpoint = f"https://{up['host']}:{int(up['port'])}"
    ca_secret = up.get("caSecret") or values["provided"].get("caSecret")
    # The chart never deploys an object store of its own: SeaweedFS runs only as the labelled
    # stand-ins of the Factory's and MLflow's stores, and nothing named for the upload store.
    for name, tmpl in workloads(docs):
        images = [c["image"] for c in tmpl["spec"]["containers"]]
        labels = (tmpl.get("metadata") or {}).get("labels") or {}
        if any("seaweedfs" in i for i in images) and not (
            name in STAND_INS and labels.get("sovra.dev/provision") == "provided-stand-in"
        ):
            errors.append(f"R15: {name} is an object store the chart deploys")
    for d in docs:
        n = str((d.get("metadata") or {}).get("name", ""))
        if "upload" in n and d.get("kind") in ("StatefulSet", "Deployment", "Service", "Pod"):
            errors.append(
                f"R15: the chart renders {d.get('kind')} {n} (the upload store is provided)"
            )
    api = next((t for n, t in workloads(docs) if n == "factory-api"), None)
    job = next((t for n, t in workloads(docs) if n == "upload-bucket"), None)
    if api is None or job is None:
        return [*errors, "R15: the API or the upload-bucket Job is not rendered"]
    e = env_of(api["spec"]["containers"][0])
    if e.get("SOVRA_UPLOAD_S3_ENDPOINT") != endpoint or e.get("SOVRA_UPLOAD_S3_BUCKET") != (
        "sovra-uploads"
    ):
        errors.append(
            f"R15: the API's upload endpoint is not {endpoint} (provided.objectStore.upload)"
        )
    if any(k in e for k in ("SOVRA_UPLOAD_S3_ACCESS_KEY", "SOVRA_UPLOAD_S3_SECRET_KEY")):
        errors.append("R15: an upload key is set in the API's environment (it is a Secret file)")
    boundary = rendered_boundary(docs)
    if boundary is None:
        errors.append("R15: the rendered boundary does not load")
    else:
        try:
            dos.require_upload_endpoint_in_boundary(e.get("SOVRA_UPLOAD_S3_ENDPOINT"), boundary)
        except dos.UploadEndpointNotPermittedError:
            errors.append("R15: the API would refuse to start (its upload endpoint is undeclared)")
        where = sorted(
            surface
            for surface, entries in boundary.surfaces.items()
            for x in entries
            if x.host == up["host"] and x.port == int(up["port"])
        )
        if where != ["data"]:
            errors.append(f"R15: the upload store is declared on {where}, not on data alone")
    holders = {
        n: secret_refs(t["spec"])
        & {(UPLOAD_KEYRING, k) for k in ("*", "api_access_key", "api_secret_key")}
        for n, t in workloads(docs)
    }
    held = {n: h for n, h in holders.items() if h}
    if held != {"factory-api": UPLOAD_KEYS, "upload-bucket": UPLOAD_KEYS}:
        errors.append(
            f"R15: the upload identity's keys are held by {sorted(held)}, not the API and its CORS job"
        )
    j = env_of(job["spec"]["containers"][0])
    if (
        j.get("SOVRA_FACTORY_ROLE") != "upload-bucket"
        or j.get("SOVRA_UPLOAD_S3_ENDPOINT") != endpoint
        or j.get("SOVRA_UPLOAD_ALLOWED_ORIGIN") != values["settings"]["publicWebOrigin"]
        or j.get("AWS_CA_BUNDLE") != "/etc/sovra/upload-ca/ca.crt"
    ):
        errors.append("R15: the CORS job does not write exactly the web origin to the upload store")
    for n, t in (("factory-api", api), ("upload-bucket", job)):
        vols = {v["name"]: v for v in t["spec"].get("volumes") or []}
        mounted = ((vols.get("upload-ca") or {}).get("secret") or {}).get("secretName")
        if ca_secret and mounted != ca_secret:
            errors.append(f"R15: {n} verifies the upload store against {mounted}, not {ca_secret}")
    trust: dict[str, Any] = next(
        (c for c in api["spec"].get("initContainers") or [] if c["name"] == "trust-bundle"), {}
    )
    if "/etc/sovra/upload-ca/ca.crt" not in json.dumps(trust.get("command")):
        errors.append("R15: the API's trust bundle does not carry the upload store's CA")
    return errors


def check_boundary(docs: Docs) -> list[str]:
    from packages.security import privacy_boundary as pb

    errors = []
    text = boundary_text(docs)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "b.yaml"
        path.write_text(text, encoding="utf-8")
        try:
            boundary = pb.load_private_boundary(path)
        except pb.PrivacyBoundaryError as exc:
            errors.append(f"R09: the rendered boundary does not load ({type(exc).__name__})")
            boundary = None
    # The API refuses to start unless its identity provider's server-side endpoints are declared
    # on `identity` (FTF-H027-P4c); the model gateway it is given must be declared on `gateway`.
    api = next((t for n, t in workloads(docs) if n == "factory-api"), None)
    if boundary is not None and api is not None:
        e = env_of(api["spec"]["containers"][0])
        for surface, var in (
            ("identity", "SOVRA_OIDC_TOKEN_ENDPOINT"),
            ("identity", "SOVRA_OIDC_JWKS_URI"),
            ("gateway", "SOVRA_LITELLM_GATEWAY_URL"),
            ("secrets", "SOVRA_OPENBAO_ADDR"),
        ):
            url = e.get(var, "")
            if not url or pb.classify_destination(boundary, surface, url).endpoint is None:
                errors.append(f"R09: the API's {var} is not declared on the `{surface}` surface")
        # FTF-R008-P2a2b: Argilla on `review`, Temporal on `history` (the certified component-health
        # mapping's surfaces; no surface is added).
        for surface, url in (
            ("review", "https://argilla:6900/api/v1/version"),
            ("history", "tcp://temporal:7233"),
        ):
            if pb.classify_destination(boundary, surface, url).endpoint is None:
                errors.append(f"R09: {url} is not declared on the `{surface}` surface")
    for name, tmpl in workloads(docs):
        e = env_of(tmpl["spec"]["containers"][0])
        if name in BOUNDARY_PROCESSES:
            if e.get("SOVRA_PRIVATE_BOUNDARY") != "/etc/sovra/boundary/private_data_plane.yaml":
                errors.append(f"R09: {name} does not run under the private boundary")
    return errors


CLASSES = ("serving", "control", "evaluation", "training")
# The class each workload of the chart must run in; every other pod of the release is control.
WORKLOAD_CLASS = {"training-worker": "training", "evaluation-worker": "evaluation"}
# Each worker template's Secret files: its compact-placement service's own (FTF-R008-P2c-QW (4)).
WORKER_SECRETS = {
    "training-worker": {
        ("database", "sovra_app"),
        ("objectStoreFactory", "access_key"),
        ("objectStoreFactory", "secret_key"),
        # FTF-0715-P3: the adapter package key, the training worker's own (never evaluation's)
        ("adapterPackage", "sse_c_key"),
    },
    "evaluation-worker": {
        ("database", "sovra_app"),
        ("objectStoreFactory", "access_key"),
        ("objectStoreFactory", "secret_key"),
        ("evaluation", "sse_c_key"),
    },
    "orphan-sweeper": {("database", "sovra_app")},
}


def secret_refs(spec: dict[str, Any]) -> set[tuple[str, str]]:
    """Every (Secret, key) a pod spec can read: secret volumes and projected secret sources (their
    items, or "*" for the whole Secret when they list none), env secretKeyRef and envFrom secretRef
    ("*") of every container and init container."""
    refs: set[tuple[str, str]] = set()

    def add(name: object, items: object) -> None:
        keys = [
            i.get("key") for i in (items if isinstance(items, list) else []) if isinstance(i, dict)
        ]
        for key in keys or ["*"]:
            refs.add((str(name), str(key)))

    for v in spec.get("volumes") or []:
        if "secret" in v:
            add((v["secret"] or {}).get("secretName"), (v["secret"] or {}).get("items"))
        for src in (v.get("projected") or {}).get("sources") or []:
            if "secret" in src:
                add((src["secret"] or {}).get("name"), (src["secret"] or {}).get("items"))
    for c in [*(spec.get("containers") or []), *(spec.get("initContainers") or [])]:
        for e in c.get("env") or []:
            ref = (e.get("valueFrom") or {}).get("secretKeyRef")
            if ref:
                refs.add((str(ref.get("name")), str(ref.get("key"))))
        for e in c.get("envFrom") or []:
            if "secretRef" in e:
                refs.add((str((e["secretRef"] or {}).get("name")), "*"))
    return refs


def ftf0805_pod_findings(tmpl: dict[str, Any], gpu: int) -> list[str]:
    """FTF-0805's own pod-security check (`_check_pod_spec`, imported unchanged) on a worker
    template's pod. Its storage-shape part (`_check_storage_pod`, the BYOC job's I/O) is not
    applied: a Factory worker holds a database role, a BYOC job never does (Control-plane ruling,
    2026-12-08 19:33Z); those findings (control `object_storage`) are dropped, nothing else."""
    from datetime import UTC, datetime

    from workers.training import provisioning_security_policies as psp

    image = tmpl["spec"]["containers"][0]["image"]
    try:
        target = psp.ProvisioningTarget(
            namespace=NAMESPACE,
            service_account="sovra-worker",
            job_labels=dict(tmpl["metadata"]["labels"]),
            job_image=image,
            probe_image=image,
            allowed_egress=psp.Endpoint("postgres", 5432),
            denied_egress=psp.Endpoint("192.0.2.1", 443),
            gpu_count=gpu,
        )
    except ValueError as exc:
        return [f"target: {exc}"]
    run = psp._Run(lambda *a, **k: None, target, lambda: datetime.now(UTC))  # type: ignore[arg-type]
    psp._check_pod_spec(run, {"spec": tmpl["spec"]}, {"automountServiceAccountToken": False})
    return [f"{f.code}:{f.detail}" for f in run.findings if f.control != "object_storage"]


def check_classes(docs: Docs) -> list[str]:
    """R14 (FTF-R008-P2c-QW): one PriorityClass per workload class, ordered serving > control >
    evaluation > training, training never preempting and serving preempting lower classes
    (FTF-R008-P2c-S), no Node object or simulated-GPU mark in the chart; a ResourceQuota per class scoped by it, and
    two that admit nothing (no class, any other class); every pod of the chart in its class; the
    worker templates on the sovra-worker ServiceAccount (no token, no RBAC), passing FTF-0805's pod
    check, mounting only their own Secrets; training and the sweeper on the GPU nodes."""
    errors = []
    name = {c: f"{RELEASE}-{c}" for c in CLASSES}
    pcs = {d["metadata"]["name"]: d for d in by_kind(docs, "PriorityClass")}
    if set(pcs) != set(name.values()):
        return [f"R14: PriorityClasses {sorted(pcs)}, not {sorted(name.values())}"]
    value = {c: pcs[name[c]].get("value", 0) for c in CLASSES}
    if not value["serving"] > value["control"] > value["evaluation"] > value["training"]:
        errors.append(f"R14: class priorities out of order {value}")
    if pcs[name["training"]].get("preemptionPolicy") != "Never":
        errors.append("R14: training may preempt another pod")
    # FTF-R008-P2c-S: serving takes its place on a node full of training (L20 shows it live).
    if pcs[name["serving"]].get("preemptionPolicy") != "PreemptLowerPriority":
        errors.append(
            "R14: serving cannot preempt a lower class (a node full of training holds it out)"
        )
    # The simulated GPU is L20's own node patch: the chart never advertises or simulates one.
    if any(d.get("kind") == "Node" for d in docs) or SIM_GPU_LABEL in json.dumps(docs, default=str):
        errors.append("R14: the chart advertises or simulates a GPU")
    if any(d.get("globalDefault") for d in pcs.values()):
        errors.append("R14: a class is the cluster's global default")
    quotas = {}
    for q in by_kind(docs, "ResourceQuota"):
        exprs = ((q["spec"].get("scopeSelector") or {}).get("matchExpressions")) or []
        key = tuple((e["scopeName"], e["operator"], tuple(e.get("values") or ())) for e in exprs)
        quotas[key] = q["spec"].get("hard") or {}
    for c in CLASSES:
        hard = quotas.get((("PriorityClass", "In", (name[c],)),))
        if not hard or "pods" not in hard:
            errors.append(f"R14: no pod quota for class {c}")
    if quotas.get((("PriorityClass", "DoesNotExist", ()),)) != {"pods": "0"}:
        errors.append("R14: a pod with no PriorityClass is not refused (no pods: 0 quota)")
    other = (("PriorityClass", "NotIn", tuple(name[c] for c in CLASSES)),)
    if quotas.get(other) != {"pods": "0"}:
        errors.append("R14: a pod of another PriorityClass is not refused (no pods: 0 quota)")
    if len(quotas) != len(CLASSES) + 2:
        errors.append(f"R14: {len(quotas)} quotas, not one per class plus the two refusals")
    for wl, tmpl in workloads(docs):
        want = name[WORKLOAD_CLASS.get(wl, "control")]
        if tmpl["spec"].get("priorityClassName") != want:
            errors.append(
                f"R14: {wl} is not in its class ({tmpl['spec'].get('priorityClassName')})"
            )
    templates = {d["metadata"]["name"]: d["template"] for d in by_kind(docs, "PodTemplate")}
    if set(templates) != {"training-worker", "evaluation-worker"}:
        return errors + [f"R14: worker templates {sorted(templates)}"]
    accounts = {d["metadata"]["name"]: d for d in by_kind(docs, "ServiceAccount")}
    if (accounts.get("sovra-worker") or {}).get("automountServiceAccountToken") is not False:
        errors.append("R14: the sovra-worker ServiceAccount mounts a token")
    for d in docs:
        if d.get("kind") in ("Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding"):
            errors.append(f"R14: the chart grants RBAC ({d['kind']} {d['metadata']['name']})")
    sweeper = dict(workloads(docs)).get("orphan-sweeper")
    gpu_nodes = {"sovra.dev/gpu-node": "true"}
    for wl, tmpl in [*templates.items(), ("orphan-sweeper", sweeper or {"spec": {}})]:
        spec = tmpl["spec"]
        if spec.get("serviceAccountName") != "sovra-worker":
            errors.append(f"R14: {wl} does not run as sovra-worker")
        # Every Secret the pod can read, in any form; a CA certificate (ca.crt) is not a credential.
        mounted = {ref for ref in secret_refs(spec) if ref[1] != "ca.crt"}
        values = {
            **yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))["secrets"],
            **(yaml.safe_load(VALUES.read_text(encoding="utf-8")).get("secrets") or {}),
        }
        want_mounts = {(values[s], k) for s, k in WORKER_SECRETS[wl]}
        if mounted != want_mounts:
            errors.append(f"R14: {wl} mounts Secrets {sorted(mounted)}, not {sorted(want_mounts)}")
        if wl in ("training-worker", "orphan-sweeper") and spec.get("nodeSelector") != gpu_nodes:
            errors.append(f"R14: {wl} is not on the GPU nodes ({spec.get('nodeSelector')})")
    for wl, tmpl in templates.items():
        found = ftf0805_pod_findings(tmpl, 1 if wl == "training-worker" else 0)
        if found:
            errors.append(f"R14: FTF-0805's pod check refuses {wl}: {found}")
        if tmpl["spec"].get("restartPolicy") != "Never":
            errors.append(f"R14: {wl} restarts its pod (a job runs once)")
    return errors


# FTF-R008-P2c-MA (R16): Argilla's Redis client bounds, per role (files/argilla/start.sh).
SERVER_REDIS_BOUNDS = ("socket_connect_timeout=5", "socket_timeout=5", "health_check_interval=10")
WORKER_REDIS_BOUNDS = ("socket_connect_timeout=5", "health_check_interval=10")


def argilla_redis_bounds(start: str) -> list[str]:
    """R16: the server's Redis URL carries a connect and a command timeout and a health check
    (Argilla calls Redis synchronously in its single event loop: an unbounded call blocks every
    request); the worker's carries the connect bound and the health check but NO socket timeout
    (rq sets its own above its blocking dequeue; a short one stops the worker)."""

    def role(name: str) -> str:
        m = re.search(rf"^{name}\)\n(.*?)^\t;;", start, re.M | re.S)
        return m.group(1) if m else ""

    found = []
    server, worker = role("server"), role("worker")
    redis_lines = {
        r: [ln for ln in body.splitlines() if "ARGILLA_REDIS_URL=" in ln]
        for r, body in (("server", server), ("worker", worker))
    }
    for name, want in (("server", SERVER_REDIS_BOUNDS), ("worker", WORKER_REDIS_BOUNDS)):
        lines = redis_lines[name]
        if len(lines) != 1 or not all(b in lines[0] for b in want):
            found.append(f"R16: Argilla's {name} Redis URL is not bounded ({want})")
    if any("socket_timeout" in ln for ln in redis_lines["worker"]):
        found.append("R16: Argilla's worker Redis URL sets socket_timeout (rq's own must stand)")
    return found


# FTF-H027-F8 (R20): the chart's own Pod Security enforcement.
PSA_POLICY = f"{NAMESPACE}-{RELEASE}-pod-security"
PSA_EXPRESSION = (
    "has(namespaceObject.metadata.labels) && "
    "'pod-security.kubernetes.io/enforce' in namespaceObject.metadata.labels && "
    "namespaceObject.metadata.labels['pod-security.kubernetes.io/enforce'] == 'restricted' && "
    "(!('pod-security.kubernetes.io/enforce-version' in namespaceObject.metadata.labels) || "
    "namespaceObject.metadata.labels['pod-security.kubernetes.io/enforce-version'] == 'latest')"
)
PSA_RULES = [
    {
        "apiGroups": [""],
        "apiVersions": ["v1"],
        "operations": ["CREATE", "UPDATE"],
        "resources": ["pods", "pods/ephemeralcontainers"],
    }
]
PSA_POLICY_MESSAGE = "the namespace must enforce the restricted Pod Security Standard"
POD_KINDS = ("Pod", "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob")


def pod_specs(docs: Docs) -> list[tuple[str, dict[str, Any]]]:
    """(kind/name, pod spec) for every object the render can run a pod from."""
    found = []
    for d in docs:
        kind, name = d.get("kind"), (d.get("metadata") or {}).get("name", "")
        if kind == "Pod":
            found.append((f"{kind}/{name}", d.get("spec") or {}))
        elif kind == "PodTemplate":
            found.append((f"{kind}/{name}", (d.get("template") or {}).get("spec") or {}))
        elif kind == "CronJob":
            job = ((d.get("spec") or {}).get("jobTemplate") or {}).get("spec") or {}
            found.append((f"{kind}/{name}", (job.get("template") or {}).get("spec") or {}))
        elif kind in POD_KINDS:
            tmpl = (d.get("spec") or {}).get("template") or {}
            found.append((f"{kind}/{name}", tmpl.get("spec") or {}))
    return found


def render_service_accounts(docs: Docs) -> set[str]:
    """Every ServiceAccount the render creates or runs a pod as: an explicit serviceAccountName,
    else the namespace's `default` (a fixed list would miss a new one)."""
    accounts = {d["metadata"]["name"] for d in by_kind(docs, "ServiceAccount")}
    for _, spec in pod_specs(docs):
        accounts.add(spec.get("serviceAccountName") or spec.get("serviceAccount") or "default")
    return accounts


def check_pod_security(docs: Docs) -> list[str]:
    """R20 (FTF-H027-F8): the chart enforces the restricted Pod Security Standard on its namespace
    with its own admission policy, and its ServiceAccounts are found from the render."""
    errors = []
    policies = by_kind(docs, "ValidatingAdmissionPolicy")
    bindings = by_kind(docs, "ValidatingAdmissionPolicyBinding")
    if [p["metadata"]["name"] for p in policies] != [PSA_POLICY]:
        return [f"R20: admission policies {[p['metadata']['name'] for p in policies]}"]
    if [b["metadata"]["name"] for b in bindings] != [PSA_POLICY]:
        return [f"R20: admission policy bindings {[b['metadata']['name'] for b in bindings]}"]
    spec, bspec = policies[0].get("spec") or {}, bindings[0].get("spec") or {}
    if spec.get("failurePolicy") != "Fail":
        errors.append("R20: the pod-security policy does not fail closed")
    if spec.get("matchConstraints") != {"resourceRules": PSA_RULES}:
        errors.append(f"R20: the pod-security policy matches {spec.get('matchConstraints')}")
    if spec.get("matchConditions") or spec.get("paramKind") or spec.get("variables"):
        errors.append("R20: the pod-security policy has conditions, params or variables")
    validations = spec.get("validations") or []
    if [" ".join(str(v.get("expression", "")).split()) for v in validations] != [PSA_EXPRESSION]:
        errors.append(f"R20: the pod-security policy validates {validations}")
    if not str((validations or [{}])[0].get("message", "")).startswith(PSA_POLICY_MESSAGE):
        errors.append("R20: the pod-security policy's refusal does not say why")
    if bspec.get("policyName") != PSA_POLICY or bspec.get("paramRef"):
        errors.append(f"R20: the binding binds {bspec.get('policyName')}")
    if bspec.get("validationActions") != ["Deny"]:
        errors.append(f"R20: the binding's actions are {bspec.get('validationActions')}, not Deny")
    expected = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": NAMESPACE}}}
    if bspec.get("matchResources") != expected:
        errors.append(f"R20: the binding matches {bspec.get('matchResources')}")
    accounts = render_service_accounts(docs)
    if not {"default", "sovra-worker"} <= accounts:
        errors.append(f"R20: the render's ServiceAccounts are {sorted(accounts)}")
    return errors


def check_inventory(docs: Docs, inv: dict[str, Any]) -> list[str]:
    """R11: the production inventory against the schema and against what the chart renders."""
    import jsonschema

    errors = []
    try:
        jsonschema.validate(inv, json.loads(SCHEMA.read_text(encoding="utf-8")))
    except jsonschema.ValidationError as exc:
        return [f"R11: the inventory does not match its schema ({exc.message[:120]})"]
    if inv["placement_profile"] != "INTERNAL_PRODUCTION" or inv["host_count"] < 2:
        errors.append("R11: not an INTERNAL_PRODUCTION inventory on at least two hosts")
    entries = {e["id"]: e for e in inv["entries"]}
    for e in entries.values():
        if "tls" in e["auth"] and e["auth"]["tls"] is not True:
            errors.append(f"R11: {e['id']} is a plaintext link (S12 refuses it in production)")
        if "compose_services" in e:
            errors.append(f"R11: {e['id']} names compose services in the chart's inventory")
    rendered = {}
    for d in docs:
        if d.get("kind") in ("Deployment", "StatefulSet", "Job"):
            rendered[d["metadata"]["name"]] = d["metadata"]["labels"].get("sovra.dev/provision")
    stand_ins = {n for n, label in rendered.items() if label == "provided-stand-in"}
    deployed = {
        w for e in entries.values() if e["provision"] == "deployed" for w in e.get("workloads", [])
    }
    if set(rendered) - stand_ins != deployed:
        errors.append(
            f"R11: rendered {sorted(set(rendered) - stand_ins)}, inventory deploys {sorted(deployed)}"
        )
    for w in stand_ins:
        entry = entries.get(STAND_INS.get(w, ""), {})
        if entry.get("provision") != "provided" or entry.get("ha_owner") != "organisation":
            errors.append(
                f"R11: stand-in {w} does not stand in for a provided, organisation-owned store"
            )
    for e in entries.values():
        if e["kind"] in ("relational_store", "object_store") and e["provision"] == "provided":
            if e.get("ha_owner") != "organisation":
                errors.append(f"R11: {e['id']} is provided but claims another HA owner")
    kinds = {e["kind"] for e in entries.values()}
    if not REQUIRED_KINDS <= kinds:
        errors.append(f"R11: supporting kinds missing: {sorted(REQUIRED_KINDS - kinds)}")
    for eid in ("identity-provider", "litellm"):
        if entries.get(eid, {}).get("provision") != "provided":
            errors.append(f"R11: {eid} is not listed as a provided dependency")
    # A provided dependency is named by the chart's own values (a path that exists in values.yaml),
    # never a setting the chart does not set: otherwise it is a hidden external control plane.
    chart_values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    for e in entries.values():
        if e["provision"] != "provided":
            continue
        declared = e.get("declared_by") or []
        if e.get("provided_by") == "cluster":
            # The cluster supplies it to every pod with no setting: only the nodes' clock and the
            # collection of stdout may be that; anything else must be named by a value.
            if e["kind"] not in ("time", "observability") or declared:
                errors.append(f"R11: {e['id']} cannot be provided by the cluster without a value")
            continue
        if not declared:
            errors.append(f"R11: {e['id']} is provided but nothing in the chart declares it")
        for path in declared:
            node: Any = chart_values
            for key in path.split("."):
                node = node.get(key, KeyError) if isinstance(node, dict) else KeyError
            if node is KeyError:
                errors.append(f"R11: {e['id']}: {path} is not a value of the chart")
    return errors + support_inventory_findings(inv)


def support_inventory_findings(inv: dict[str, Any]) -> list[str]:
    """R17 (FTF-R008-P3a): Section 79.1's supporting dependencies, each with its status, and the
    container image mirror naming every image value of the chart."""
    from inventory_support import chart_image_values, support_findings

    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    return support_findings(inv, "R17", chart_image_values(values))


# FTF-R008-P2c-MA: the single-replica components the chart deploys, in L23's order (Temporal
# first: it needs OpenBao unsealed to mint its tokens; OpenBao last: it comes back sealed), each
# with the workload L23 takes down.
AVAILABILITY: dict[str, tuple[str, str]] = {
    "temporal": ("Deployment", "temporal"),
    "mlflow": ("Deployment", "mlflow"),
    "argilla": ("Deployment", "argilla"),
    "opensearch": ("StatefulSet", "opensearch"),
    "redis": ("Deployment", "redis"),
    "openbao": ("StatefulSet", "openbao"),
}


def check_availability(docs: Docs, inv: dict[str, Any]) -> list[str]:
    """R16 (FTF-R008-P2c-MA): every component the chart runs as one replica has an availability
    line (failure effect, recovery path, where its data lives, proven by L23), its `replicas` is
    the rendered one, and L23 takes down exactly those components' own workloads."""
    errors: list[str] = []
    entries = {e["id"]: e for e in inv["entries"]}
    running = {
        d["metadata"]["name"]: (d["kind"], int(d["spec"].get("replicas", 1)))
        for d in docs
        if d.get("kind") in ("Deployment", "StatefulSet")
    }
    declared = sorted(e["id"] for e in inv["entries"] if "availability" in e)
    if declared != sorted(AVAILABILITY):
        errors.append(f"R16: availability lines on {declared}, not {sorted(AVAILABILITY)}")
    for e in entries.values():
        if e["provision"] != "deployed" or e["kind"] == "factory_process":
            continue
        own = [w for w in e.get("workloads", []) if w in running]
        single = [w for w in own if running[w][1] < 2]
        line = e.get("availability")
        if single and not line:
            errors.append(f"R16: {e['id']} runs {single} as one replica with no availability line")
        if line and any(running[w][1] != line["replicas"] for w in own):
            errors.append(
                f"R16: {e['id']} declares {line['replicas']} replica(s), the chart renders {[running[w][1] for w in own]}"
            )
    for component, (kind, name) in AVAILABILITY.items():
        if name not in entries.get(component, {}).get("workloads", []):
            errors.append(f"R16: L23 takes down {name}, not a workload of {component}")
        if running.get(name) != (kind, 1):
            errors.append(f"R16: {name} is not one {kind} replica ({running.get(name)})")
    return errors


def availability_docs(inv: dict[str, Any]) -> Docs:
    """A render's long-running workloads as the inventory describes them (no helm): the Factory's
    API and web two replicas, every other deployed workload one, L23's StatefulSets as such. The
    self-test runs R16 on it; the static part runs R16 on the real render. One-shot jobs are Jobs."""
    docs: Docs = []
    kinds = {name: kind for kind, name in AVAILABILITY.values()}
    for e in inv["entries"]:
        if e["provision"] != "deployed":
            continue
        for w in e.get("workloads", []):
            replicas = 2 if w in ("factory-api", "factory-web") else 1
            job = e["kind"] == "one_shot_job" or w in ("mlflow-bucket", "temporal-schema")
            # As in a real render, a Service of the same name comes first: a fault or check that
            # picks a document by name alone would hit it, not the workload.
            docs.append({"kind": "Service", "metadata": {"name": w}, "spec": {}})
            docs.append(
                {
                    "kind": "Job" if job else kinds.get(w, "Deployment"),
                    "metadata": {"name": w},
                    "spec": {"replicas": replicas},
                }
            )
    return docs


def _workload_doc(docs: Docs, name: str) -> dict[str, Any]:
    # The workload itself: a real render also has a Service, ConfigMap, ... of the same name.
    return next(
        d
        for d in docs
        if d.get("kind") in ("Deployment", "StatefulSet") and d["metadata"]["name"] == name
    )


# R16 faults: (label, inventory mutation, render mutation).
AVAILABILITY_FAULTS: list[tuple[str, Callable[[dict[str, Any]], None], Callable[[Docs], None]]] = [
    (
        "Redis's availability line removed",
        lambda i: _entry(i, "redis").pop("availability"),
        lambda d: None,
    ),
    (
        "OpenSearch's line claims two replicas",
        lambda i: _entry(i, "opensearch")["availability"].update(replicas=2),
        lambda d: None,
    ),
    (
        "MLflow rendered with three replicas (its line says one)",
        lambda i: None,
        lambda d: _workload_doc(d, "mlflow")["spec"].update(replicas=3),
    ),
    (
        "an availability line on a component L23 does not take down",
        lambda i: _entry(i, "postgres").update(availability=_entry(i, "redis")["availability"]),
        lambda d: None,
    ),
    (
        "L23's OpenBao rendered as a Deployment (L23 restarts a StatefulSet pod)",
        lambda i: None,
        lambda d: _workload_doc(d, "openbao").update(kind="Deployment"),
    ),
    (
        "a new single-replica component with no availability line",
        lambda i: i["entries"].append(
            {
                "id": "redis-sentinel",
                "kind": "job_queue",
                "provision": "deployed",
                "workloads": ["redis-sentinel"],
            }
        ),
        lambda d: d.append(
            {"kind": "Deployment", "metadata": {"name": "redis-sentinel"}, "spec": {"replicas": 1}}
        ),
    ),
]


def availability_faults_missed(docs: Docs, inv: dict[str, Any]) -> int:
    """R16 holds on `docs` and each fault reddens it."""
    errors = check_availability(docs, inv)
    print(f"{'ok  ' if not errors else 'FAIL'} R16 every single-replica component: {errors[:3]}")
    missed = 1 if errors else 0
    for label, mutate_inv, mutate_docs in AVAILABILITY_FAULTS:
        faulty_inv, faulty_docs = copy.deepcopy(inv), copy.deepcopy(docs)
        mutate_inv(faulty_inv)
        mutate_docs(faulty_docs)
        hit = any(e.startswith("R16:") for e in check_availability(faulty_docs, faulty_inv))
        print(f"ok   fault '{label}' -> RED (R16)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    return missed


def check_production(docs: Docs, inv: dict[str, Any]) -> list[str]:
    """R12: the chart's production shape (stand-ins off) renders no stand-in; every store link is
    an ipBlock of the stores' declared network and the identity provider and gateway links are
    their own networks; its boundary and inventory hold."""
    errors = []
    for d in docs:
        labels = (d.get("metadata") or {}).get("labels") or {}
        if labels.get("sovra.dev/provision") == "provided-stand-in":
            errors.append(f"R12: {d['metadata']['name']} is a stand-in in the production render")
    inner = check_network_policies(docs, PROVIDED_LINKS) + check_boundary(docs)
    # Every Factory process that reaches the stores is given their configured ports.
    for name, tmpl in workloads(docs):
        e = env_of(tmpl["spec"]["containers"][0])
        if "SOVRA_DB_HOST" in e and e.get("SOVRA_DB_PORT") != str(PROVIDED_PG_PORT):
            errors.append(f"R12: {name} is not given the database port")
        if "SOVRA_STORAGE_S3_HOST" in e and e.get("SOVRA_STORAGE_S3_PORT") != str(PROVIDED_S3_PORT):
            errors.append(f"R12: {name} is not given the object store port")
        url = e.get("SOVRA_DATABASE_URL", "")
        if url and f":{PROVIDED_PG_PORT}/" not in url:
            errors.append(f"R12: {name}'s database URL is not on the database port")
    inner += check_inventory(docs, inv)
    inner += check_upload_store(docs, yaml.safe_load(VALUES_PROVIDED.read_text(encoding="utf-8")))
    errors.extend("R12: " + e for e in inner)
    return errors


# R12: values the chart must refuse to render (a substring of the refusal it must give).
RENDER_REFUSALS: list[tuple[str, list[str], str]] = [
    # FTF-H027-F7: no declared network may overlap link-local (cloud metadata 169.254.169.254) or
    # 100.100.100.200: every egress ipBlock is built from them, so default-deny keeps metadata
    # unreachable only while none of them contains it.
    (
        "the provided network 169.254.0.0/16 (link-local, cloud metadata)",
        ["--set", "provided.network=169.254.0.0/16"],
        "must not overlap 169.254.0.0/16 (link-local, cloud metadata): declare a narrower range that excludes 169.254.0.0/16",
    ),
    (
        "the upload store network 169.254.169.254/32 (the metadata address itself)",
        ["--set", "provided.objectStore.upload.network=169.254.169.254/32"],
        "must not overlap 169.254.0.0/16",
    ),
    (
        "the identity provider network 169.0.0.0/8 (it contains link-local)",
        ["--set", "provided.identityProvider.network=169.0.0.0/8"],
        "must not overlap 169.254.0.0/16",
    ),
    (
        "the cluster service network 100.100.100.200/32 (cloud metadata)",
        ["--set", "clusterServiceNetwork=100.100.100.200/32"],
        "must not overlap 100.100.100.200",
    ),
    (
        "the provided network 100.64.0.0/10 (it contains 100.100.100.200)",
        ["--set", "provided.network=100.64.0.0/10"],
        "must not overlap 100.100.100.200 (cloud metadata): declare a narrower range that excludes 100.100.100.200",
    ),
    # FTF-H027-F7-F1: link-local networks that do not contain 169.254.169.254 itself (ECS task
    # credentials 169.254.170.2, EKS Pod Identity 169.254.170.23), and Azure WireServer.
    (
        "the provided network 169.254.170.0/24 (ECS task credentials, EKS Pod Identity)",
        ["--set", "provided.network=169.254.170.0/24"],
        "must not overlap 169.254.0.0/16 (link-local, cloud metadata)",
    ),
    (
        "the identity provider network 169.254.170.23/32 (EKS Pod Identity)",
        ["--set", "provided.identityProvider.network=169.254.170.23/32"],
        "must not overlap 169.254.0.0/16 (link-local, cloud metadata)",
    ),
    (
        "the provided network 168.63.129.16/32 (Azure WireServer)",
        ["--set", "provided.network=168.63.129.16/32"],
        "must not overlap 168.63.129.16 (Azure WireServer): declare a narrower range that excludes 168.63.129.16",
    ),
    (
        "the upload store network 168.63.0.0/16 (it contains Azure WireServer)",
        ["--set", "provided.objectStore.upload.network=168.63.0.0/16"],
        "must not overlap 168.63.129.16 (Azure WireServer)",
    ),
    # FTF-H027-P3c-2 (E2): the declared browser origin is the public web origin, or no render.
    (
        "a browser origin on another port than the public web origin",
        ["--set", "provided.browserOrigin.port=8443"],
        "provided.browserOrigin must be settings.publicWebOrigin",
    ),
    (
        "a browser origin on another host than the public web origin",
        ["--set", "provided.browserOrigin.host=other.sovra.invalid"],
        "provided.browserOrigin must be settings.publicWebOrigin",
    ),
    (
        "a browser origin on another scheme than the public web origin",
        ["--set", "provided.browserOrigin.scheme=http"],
        "provided.browserOrigin must be settings.publicWebOrigin",
    ),
    (
        "a public web origin with its default port written out",
        ["--set", "settings.publicWebOrigin=https://factory.sovra.invalid:443"],
        "provided.browserOrigin must be settings.publicWebOrigin",
    ),
    # FTF-R008-P2c-U: the upload store must be declared (host, network) and inside the boundary.
    (
        "no upload store host",
        ["--set", "provided.objectStore.upload.host="],
        "provided.objectStore.upload.host is required",
    ),
    (
        "an upload store host in another case",
        ["--set", "provided.objectStore.upload.host=Uploads.sovra.invalid"],
        "provided.objectStore.upload.host must be a lower-case DNS name",
    ),
    (
        "no upload store network",
        ["--set", "provided.objectStore.upload.network="],
        "provided.objectStore.upload.network is required",
    ),
    (
        "the upload store network 0.0.0.0/0",
        ["--set", "provided.objectStore.upload.network=0.0.0.0/0"],
        "narrower than /0",
    ),
    (
        "the upload store network inside the cluster's pod network",
        ["--set", "provided.objectStore.upload.network=10.244.1.0/24"],
        "provided.objectStore.upload.network overlaps clusterPodNetwork",
    ),
    ("no store network", ["--set", "provided.network="], "provided.network is required"),
    ("the store network 0.0.0.0/0", ["--set", "provided.network=0.0.0.0/0"], "narrower than /0"),
    (
        "no identity-provider network",
        ["--set", "provided.identityProvider.network="],
        "provided.identityProvider.network is required",
    ),
    (
        "a token endpoint with user info",
        ["--set", "settings.oidc.tokenEndpoint=https://u@idp.sovra.invalid:443/token"],
        "settings.oidc.tokenEndpoint is not on provided.identityProvider",
    ),
    (
        "a JWKS URL in another case",
        ["--set", "settings.oidc.jwksUri=https://IDP.sovra.invalid:443/jwks"],
        "settings.oidc.jwksUri is not on provided.identityProvider",
    ),
    (
        "a gateway URL without its port",
        ["--set", "settings.litellm.gatewayUrl=https://litellm.sovra.invalid/"],
        "settings.litellm.gatewayUrl is not on provided.modelGateway",
    ),
    (
        "a plaintext gateway",
        ["--set", "provided.modelGateway.scheme=http"],
        "provided.modelGateway.scheme must be https",
    ),
    (
        "a store network that is not a CIDR",
        ["--set", "provided.network=999.1.1.1/99"],
        "a prefix of 8 to 32 bits",
    ),
    (
        "no resolver address for the release's pods",
        ["--set", "clusterDns.nameservers=null"],
        "clusterDns.nameservers is required",
    ),
    (
        "a resolver named by host name",
        ["--set", "clusterDns.nameservers={dns.corp.internal}"],
        "clusterDns.nameservers must be IP addresses",
    ),
    # FTF-H027-P3c-3c: near-misses of an address, each refused at render.
    *(
        (
            f"a resolver given as {value!r}",
            ["--set", f"clusterDns.nameservers={{{value}}}"],
            NOT_AN_IP,
        )
        for value in ("dns10.0.0.1", "10.0.0.1.attacker.example", "999.1.1.1", ":")
    ),
    # FTF-H027-J2: the unspecified address, in each spelling, as the resolver and as a network.
    *(
        (
            f"a resolver given as the unspecified address {value!r}",
            ["--set-json", f'clusterDns.nameservers=["{value}"]'],
            "clusterDns.nameservers must not be an unspecified address",
        )
        for value in ("0.0.0.0", "::", "::0", "0:0:0:0:0:0:0:0")
    ),
    # FTF-H027-J2-F1: an IPv4-mapped resolver, in each spelling (the dotted one fails the shape).
    *(
        (
            f"a resolver given as the IPv4-mapped address {value!r}",
            ["--set-json", f'clusterDns.nameservers=["{value}"]'],
            "clusterDns.nameservers must not be an IPv4-mapped address",
        )
        for value in ("::ffff:0:0", "::ffff:0000:0000", "::FFFF:7f00:1", "0:0:0:0:0:ffff:0:0")
    ),
    (
        "a resolver given as the dotted IPv4-mapped address '::ffff:0.0.0.0'",
        ["--set-json", 'clusterDns.nameservers=["::ffff:0.0.0.0"]'],
        NOT_AN_IP,
    ),
    (
        "the provided network 0.0.0.0/8 (this network)",
        ["--set", "provided.network=0.0.0.0/8"],
        "provided.network must not overlap 0.0.0.0/8",
    ),
    (
        "the cluster service network 0.0.0.0/32",
        ["--set", "clusterServiceNetwork=0.0.0.0/32"],
        "clusterServiceNetwork must not overlap 0.0.0.0/8",
    ),
    (
        "the provided network 0.1.2.3/32 (inside 0.0.0.0/8, not the unspecified address)",
        ["--set", "provided.network=0.1.2.3/32"],
        "provided.network must not overlap 0.0.0.0/8",
    ),
    (
        "no DNS pod selector",
        ["--set", "clusterDns.podLabels=null"],
        "clusterDns.podLabels must name the cluster resolver's pods",
    ),
    (
        "one API replica",
        ["--set", "replicas.api=1"],
        "replicas.api and replicas.web must each be at least 2",
    ),
    (
        "one web replica",
        ["--set", "replicas.web=1"],
        "replicas.api and replicas.web must each be at least 2",
    ),
    (
        "a third-party image by tag",
        ["--set", "images.postgres=postgres:16"],
        "images.postgres must be pinned by digest",
    ),
    (
        "the store network inside the Service network",
        ["--set", "provided.network=10.100.0.0/16"],
        "provided.network overlaps clusterServiceNetwork:",
    ),
    (
        "the store network covering the pod network",
        ["--set", "provided.network=10.240.0.0/12"],
        "provided.network overlaps clusterPodNetwork:",
    ),
    (
        "a seaweedfs image by tag",
        ["--set", "images.seaweedfs=chrislusf/seaweedfs:3.80"],
        "images.seaweedfs must be pinned by digest",
    ),
    (
        "the identity provider's network inside the pod network",
        ["--set", "provided.identityProvider.network=10.244.3.0/24"],
        "provided.identityProvider.network overlaps clusterPodNetwork:",
    ),
    (
        "the gateway's network covering the Service network",
        ["--set", "provided.modelGateway.network=10.64.0.0/10"],
        "provided.modelGateway.network overlaps clusterServiceNetwork:",
    ),
    (
        "no pod network declared",
        ["--set", "clusterPodNetwork="],
        "clusterPodNetwork is required",
    ),
    (
        "the stand-ins in a production install",
        ["--set", "providedStandIn.enabled=true"],
        "providedStandIn.enabled is refused",
    ),
    (
        "no Temporal history shards",
        ["--set", "temporal.numHistoryShards=0"],
        "temporal.numHistoryShards must be a whole number of at least 1",
    ),
    (
        "a fractional Temporal history shard count",
        ["--set", "temporal.numHistoryShards=2.5"],
        "temporal.numHistoryShards must be a whole number of at least 1",
    ),
    (
        "an Argilla image by tag",
        ["--set", "images.argilla=argilla/argilla-server:v2.8.0"],
        "images.argilla must be pinned by digest",
    ),
    (
        "a Temporal admin-tools image by tag",
        ["--set", "images.temporalAdminTools=temporalio/admin-tools:1.24.2"],
        "images.temporalAdminTools must be pinned by digest",
    ),
]


# FTF-H027-F7: the metadata rule refuses only what contains a metadata address. A CGNAT range beside
# 100.100.100.200 still renders, and its egress ipBlock is the declared range.
RENDER_ACCEPTS: list[tuple[str, list[str], str]] = [
    (
        "the provided network 100.64.0.0/11 (CGNAT, excludes 100.100.100.200)",
        ["--set", "provided.network=100.64.0.0/11"],
        "cidr: 100.64.0.0/11",
    ),
]


def check_files() -> list[str]:
    copy_ = CHART / "files/postgres/init-databases.sh"
    orig = ROOT / "infra/internal/postgres/init-databases.sh"
    if copy_.read_bytes() != orig.read_bytes():
        return ["R10: the stand-in init script differs from the compact placement's"]
    from script_argv import argv_secret_findings

    found = []
    for path in sorted((CHART / "files").rglob("*.sh")):
        found += argv_secret_findings(str(path.relative_to(ROOT)), path.read_text(encoding="utf-8"))
    from argilla_log_redaction import supervisor_findings

    return (
        ["R13: " + f for f in found]
        + supervisor_findings((CHART / "files/argilla/start.sh").read_text(encoding="utf-8"), "R18")
        + snapshot_script_findings()
    )


def strict_privacy(docs: Docs) -> list[str]:
    sys.path.insert(0, str(ROOT / "tests/documentation"))
    import test_ftf_1804 as dfd

    files = dfd.repository_files()
    derived = dfd.derive(files)
    doc = dfd.map_block(dfd.DOC.read_text(encoding="utf-8"))
    api = next(
        tmpl["spec"]["containers"][0] for name, tmpl in workloads(docs) if name == "factory-api"
    )
    return list(
        dfd.strict_privacy_blockers(
            doc, boundary_text(docs), dfd.Inventory(derived.call_sites), env_of(api)
        )
    )


# -- faults on the rendered documents --------------------------------------------------------------


def _first(docs: Docs, kind: str, name: str) -> dict[str, Any]:
    return next(d for d in docs if d.get("kind") == kind and d["metadata"]["name"] == name)


def _container(docs: Docs, kind: str, name: str) -> dict[str, Any]:
    return _first(docs, kind, name)["spec"]["template"]["spec"]["containers"][0]


def _drop_env(docs: Docs, kind: str, name: str, var: str) -> None:
    c = _container(docs, kind, name)
    c["env"] = [e for e in c["env"] if e["name"] != var]


def _set_env(docs: Docs, kind: str, name: str, var: str, value: str) -> None:
    for e in _container(docs, kind, name)["env"]:
        if e["name"] == var:
            e["value"] = value


def _hba(docs: Docs, old: str, new: str) -> None:
    cm = next(
        d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith("-postgres-config")
    )
    cm["data"]["pg_hba.conf"] = cm["data"]["pg_hba.conf"].replace(old, new)


def _cm_key(docs: Docs) -> None:
    cm = next(
        d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith("-private-boundary")
    )
    key = next(d for d in by_kind(docs, "Secret") if d.get("type") == "kubernetes.io/tls")
    cm["data"]["leaked"] = base64.b64decode(key["data"]["tls.key"]).decode()


def _foreign_cert(docs: Docs) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "factory-api")])
    import datetime

    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(k.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(n)
                    for n in (
                        "factory-api",
                        "factory-api.sovra",
                        "factory-api.sovra.svc",
                        "factory-api.sovra.svc.cluster.local",
                    )
                ]
            ),
            critical=False,
        )
        .sign(k, hashes.SHA256())
    )
    secret = next(
        d
        for d in by_kind(docs, "Secret")
        if d.get("type") == "kubernetes.io/tls"
        and d["metadata"]["labels"]["app.kubernetes.io/name"] == "factory-api"
    )
    secret["data"]["tls.crt"] = base64.b64encode(
        cert.public_bytes(serialization.Encoding.PEM)
    ).decode()


def _wild_san(docs: Docs) -> None:
    # A certificate for another service's name: swap two services' certificates.
    tls = [d for d in by_kind(docs, "Secret") if d.get("type") == "kubernetes.io/tls"]
    a, b = tls[0], tls[1]
    a["data"]["tls.crt"], b["data"]["tls.crt"] = b["data"]["tls.crt"], a["data"]["tls.crt"]


def _open_policy(docs: Docs) -> None:
    p = next(
        d
        for d in by_kind(docs, "NetworkPolicy")
        if d["metadata"]["name"] == f"{RELEASE}-factory-api-to-postgres"
    )
    p["spec"]["egress"][0]["to"] = []


def _extra_link(docs: Docs) -> None:
    p = copy.deepcopy(
        next(
            d
            for d in by_kind(docs, "NetworkPolicy")
            if d["metadata"]["name"] == f"{RELEASE}-factory-migrate-to-postgres"
        )
    )
    p["metadata"]["name"] = f"{RELEASE}-factory-buckets-to-postgres"
    p["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/name"] = "factory-buckets"
    docs.append(p)


def _ingress_all_ports(docs: Docs) -> None:
    p = _first(docs, "NetworkPolicy", f"{RELEASE}-postgres-from-factory-api")
    p["spec"]["ingress"][0].pop("ports")


def _cross_namespace(docs: Docs) -> None:
    p = _first(docs, "NetworkPolicy", f"{RELEASE}-factory-api-to-postgres")
    p["spec"]["egress"][0]["to"][0]["namespaceSelector"] = {}


def _unprefixed_policy(docs: Docs) -> None:
    p = _first(docs, "NetworkPolicy", f"{RELEASE}-factory-api-to-postgres")
    p["metadata"]["name"] = "factory-api-to-postgres"


def _dns_any_namespace(docs: Docs) -> None:
    p = _first(docs, "NetworkPolicy", f"{RELEASE}-dns")
    p["spec"]["egress"][0]["to"][0]["namespaceSelector"] = {}


def _bao_plaintext(docs: Docs) -> None:
    cm = next(
        d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith("-openbao-config")
    )
    cm["data"]["config.hcl"] = cm["data"]["config.hcl"].replace(
        "  tls_min_version", "  tls_disable     = true\n  tls_min_version", 1
    )


def _script(docs: Docs, suffix: str, old: str, new: str, key: str = "start.sh") -> None:
    cm = next(d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith(suffix))
    assert old in cm["data"][key], old
    cm["data"][key] = cm["data"][key].replace(old, new)


def _temporal_client_from_placement(docs: Docs) -> None:
    """The API's Temporal client certificate swapped for one the placement CA issued."""
    placement = next(
        d
        for d in by_kind(docs, "Secret")
        if d.get("type") == "kubernetes.io/tls"
        and d["metadata"]["labels"].get("app.kubernetes.io/name") == "mlflow"
        and "sovra.dev/temporal-tls" not in d["metadata"]["labels"]
    )
    client = next(
        d
        for d in by_kind(docs, "Secret")
        if d["metadata"].get("labels", {}).get("sovra.dev/temporal-tls") == "client"
    )
    client["data"]["tls.crt"] = placement["data"]["tls.crt"]


def _temporal_client_ca_is_server_ca(docs: Docs) -> None:
    server = next(
        d
        for d in by_kind(docs, "Secret")
        if d["metadata"].get("labels", {}).get("sovra.dev/temporal-tls") == "server"
    )
    server["data"]["client-ca.crt"] = server["data"]["ca.crt"]


def _template(docs: Docs, name: str) -> dict[str, Any]:
    return next(
        d["template"]["spec"] for d in by_kind(docs, "PodTemplate") if d["metadata"]["name"] == name
    )


def _quota(docs: Docs, suffix: str) -> dict[str, Any]:
    return next(d for d in by_kind(docs, "ResourceQuota") if d["metadata"]["name"].endswith(suffix))


def _os_secret(docs: Docs, part: str) -> dict[str, Any]:
    return next(
        d
        for d in by_kind(docs, "Secret")
        if d["metadata"].get("labels", {}).get("sovra.dev/opensearch-tls") == part
    )


def _placement_tls(docs: Docs, name: str) -> dict[str, Any]:
    return next(
        d
        for d in by_kind(docs, "Secret")
        if d.get("type") == "kubernetes.io/tls"
        and d["metadata"]["labels"].get("app.kubernetes.io/name") == name
        and "sovra.dev/temporal-tls" not in d["metadata"]["labels"]
        and "sovra.dev/opensearch-tls" not in d["metadata"]["labels"]
    )


def _os_ca_is_placement(docs: Docs) -> None:
    """OpenSearch's Secrets name the placement CA (the node would trust every workload)."""
    ca = _placement_tls(docs, "mlflow")["data"]["ca.crt"]
    for part in ("node", "admin"):
        _os_secret(docs, part)["data"]["ca.crt"] = ca


def _os_node_from_placement(docs: Docs) -> None:
    """OpenSearch's node certificate swapped for one the placement CA issued."""
    _os_secret(docs, "node")["data"]["tls.crt"] = _placement_tls(docs, "argilla")["data"]["tls.crt"]


def _os_admin_from_placement(docs: Docs) -> None:
    """OpenSearch's admin certificate swapped for one the placement CA issued."""
    _os_secret(docs, "admin")["data"]["tls.crt"] = _placement_tls(docs, "mlflow")["data"]["tls.crt"]


def _os_node_trusts_placement(docs: Docs) -> None:
    """The node's sovra-ca mount is the placement CA volume again."""
    spec = _first(docs, "StatefulSet", "opensearch")["spec"]["template"]["spec"]
    spec["volumes"].append(
        {"name": "placement-ca", "secret": {"secretName": "sovra-internal-tls-ca"}}
    )
    for m in spec["containers"][0]["volumeMounts"]:
        if m["name"] == "opensearch-ca":
            m["name"] = "placement-ca"


def _os_mount(docs: Docs, volume: str) -> None:
    """The OpenSearch node container mounts `volume` (the admin key or the admin's memory)."""
    spec = _first(docs, "StatefulSet", "opensearch")["spec"]["template"]["spec"]
    node = next(c for c in spec["containers"] if c["name"] == "opensearch")
    node["volumeMounts"].append({"name": volume, "mountPath": "/x", "readOnly": True})


def _admin_cert_in_argilla(docs: Docs) -> None:
    admin = _os_secret(docs, "admin")
    spec = _first(docs, "Deployment", "argilla")["spec"]["template"]["spec"]
    spec["volumes"].append(
        {"name": "opensearch-admin", "secret": {"secretName": admin["metadata"]["name"]}}
    )
    spec["containers"][0]["volumeMounts"].append(
        {"name": "opensearch-admin", "mountPath": "/x", "readOnly": True}
    )


def _temporal_ca_is_placement(docs: Docs) -> None:
    """Temporal's server and client Secrets name the placement CA."""
    placement_ca = next(
        d
        for d in by_kind(docs, "Secret")
        if d.get("type") != "kubernetes.io/tls" and "ca.crt" in (d.get("data") or {})
    )
    for d in by_kind(docs, "Secret"):
        if "sovra.dev/temporal-tls" in d["metadata"].get("labels", {}):
            d["data"]["ca.crt"] = placement_ca["data"]["ca.crt"]


def _temporal_client_elsewhere(docs: Docs) -> None:
    """MLflow also mounts the API's Temporal client certificate."""
    client = next(
        d
        for d in by_kind(docs, "Secret")
        if d["metadata"].get("labels", {}).get("sovra.dev/temporal-tls") == "client"
    )
    dep = _first(docs, "Deployment", "mlflow")
    dep["spec"]["template"]["spec"]["volumes"].append(
        {"name": "temporal-tls", "secret": {"secretName": client["metadata"]["name"]}}
    )


def _boundary_line(docs: Docs, old: str, new: str) -> None:
    cm = next(
        d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith("-private-boundary")
    )
    text = cm["data"]["private_data_plane.yaml"]
    assert old in text, old
    cm["data"]["private_data_plane.yaml"] = text.replace(old, new)


def _no_deny(docs: Docs) -> None:
    docs[:] = [
        d
        for d in docs
        if not (
            d.get("kind") == "NetworkPolicy" and d["metadata"]["name"].endswith("-default-deny")
        )
    ]


def _idp_undeclared(docs: Docs, host: str = "sovra-idp-stub") -> None:
    cm = next(
        d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith("-private-boundary")
    )
    text = cm["data"]["private_data_plane.yaml"]
    if f"host: {host}," not in text:
        raise ValueError(f"no boundary endpoint for {host}")
    cm["data"]["private_data_plane.yaml"] = text.replace(
        f"host: {host},", "host: idp-other.invalid,", 1
    )


def _boundary_public(docs: Docs) -> None:
    cm = next(
        d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith("-private-boundary")
    )
    cm["data"]["private_data_plane.yaml"] = cm["data"]["private_data_plane.yaml"].replace(
        "network: 10.96.0.0/12", "network: 0.0.0.0/0", 1
    )


def _upload_holder(docs: Docs) -> None:
    w = _first(docs, "Deployment", "factory-web")["spec"]["template"]["spec"]
    w.setdefault("volumes", []).append(
        {
            "name": "up",
            "secret": {
                "secretName": UPLOAD_KEYRING,
                "items": [{"key": "api_access_key", "path": "k"}],
            },
        }
    )


def _upload_store_deployed(docs: Docs) -> None:
    sts = copy.deepcopy(_first(docs, "StatefulSet", "seaweedfs-factory"))
    sts["metadata"]["name"] = "seaweedfs-upload"
    sts["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/name"] = "seaweedfs-upload"
    docs.append(sts)


def _f8_no_worker_account(docs: Docs) -> None:
    """R20 fault: every pod that ran as sovra-worker runs as `default`, and no ServiceAccount is
    rendered: the render's accounts no longer include sovra-worker."""
    for _, spec in pod_specs(docs):
        if spec.get("serviceAccountName") == "sovra-worker":
            spec["serviceAccountName"] = "default"
    for account in by_kind(docs, "ServiceAccount"):
        docs.remove(account)


FAULTS: list[tuple[str, str, Callable[[Docs], None]]] = [
    # FTF-H027-F8 (R20)
    (
        "R20",
        "the pod-security policy removed",
        lambda d: d.remove(by_kind(d, "ValidatingAdmissionPolicy")[0]),
    ),
    (
        "R20",
        "the pod-security binding only warns",
        lambda d: by_kind(d, "ValidatingAdmissionPolicyBinding")[0]["spec"].update(
            validationActions=["Warn"]
        ),
    ),
    (
        "R20",
        "the pod-security binding bound to another namespace",
        lambda d: by_kind(d, "ValidatingAdmissionPolicyBinding")[0]["spec"]["matchResources"][
            "namespaceSelector"
        ]["matchLabels"].update({"kubernetes.io/metadata.name": "elsewhere"}),
    ),
    (
        "R20",
        "the pod-security policy admits a baseline namespace",
        lambda d: by_kind(d, "ValidatingAdmissionPolicy")[0]["spec"]["validations"][0].update(
            expression=PSA_EXPRESSION.replace("== 'restricted'", "in ['restricted', 'baseline']")
        ),
    ),
    (
        "R20",
        "the pod-security policy skips ephemeral containers",
        lambda d: by_kind(d, "ValidatingAdmissionPolicy")[0]["spec"]["matchConstraints"][
            "resourceRules"
        ][0].update(resources=["pods"]),
    ),
    (
        "R20",
        "the pod-security policy fails open",
        lambda d: by_kind(d, "ValidatingAdmissionPolicy")[0]["spec"].update(failurePolicy="Ignore"),
    ),
    (
        "R20",
        "a pod-security matchCondition that exempts pods",
        lambda d: by_kind(d, "ValidatingAdmissionPolicy")[0]["spec"].update(
            matchConditions=[{"name": "none", "expression": "false"}]
        ),
    ),
    (
        "R20",
        "the worker templates run as default (sovra-worker no longer found)",
        _f8_no_worker_account,
    ),
    # FTF-R008-P2c-U (R15)
    (
        "R15",
        "the API's upload endpoint is another port",
        lambda d: _set_env(
            d,
            "Deployment",
            "factory-api",
            "SOVRA_UPLOAD_S3_ENDPOINT",
            "https://sovra-upload-store:9333",
        ),
    ),
    (
        "R15",
        "the boundary does not declare the upload store",
        lambda d: _boundary_line(
            d,
            "    - {name: upload-store, scheme: https, host: sovra-upload-store, port: 8333, network: 10.244.0.0/16}\n",
            "",
        ),
    ),
    (
        "R15",
        "the boundary declares the upload store on training too",
        lambda d: _boundary_line(
            d,
            "  training:\n",
            "  training:\n    - {name: upload-store, scheme: https, host: sovra-upload-store, port: 8333, network: 10.244.0.0/16}\n",
        ),
    ),
    ("R15", "the web UI mounts the upload identity's key", _upload_holder),
    ("R15", "the chart deploys an upload store of its own", _upload_store_deployed),
    (
        "R15",
        "the CORS job answers every origin",
        lambda d: _set_env(d, "Job", "upload-bucket", "SOVRA_UPLOAD_ALLOWED_ORIGIN", "*"),
    ),
    (
        "R15",
        "an upload key in the API's environment",
        lambda d: _container(d, "Deployment", "factory-api")["env"].append(
            {"name": "SOVRA_UPLOAD_S3_SECRET_KEY", "value": "x"}
        ),
    ),
    (
        "R01",
        "a third-party image by tag",
        lambda d: _container(d, "StatefulSet", "postgres").update(image="postgres:16"),
    ),
    (
        "R02",
        "the API with one replica",
        lambda d: _first(d, "Deployment", "factory-api")["spec"].update(replicas=1),
    ),
    (
        "R02",
        "the web without its PodDisruptionBudget",
        lambda d: d.remove(_first(d, "PodDisruptionBudget", "factory-web")),
    ),
    (
        "R15",
        "the API pod on the cluster's default resolver",
        lambda d: _first(d, "Deployment", "factory-api")["spec"]["template"]["spec"].update(
            dnsPolicy="ClusterFirst"
        ),
    ),
    (
        "R15",
        "a second resolver on the web pod",
        lambda d: _first(d, "Deployment", "factory-web")["spec"]["template"]["spec"]["dnsConfig"][
            "nameservers"
        ].append("10.96.0.10"),
    ),
    (
        "R15",
        "a worker template with no resolver configuration",
        lambda d: next(x for x in d if x.get("kind") == "PodTemplate")["template"]["spec"].pop(
            "dnsConfig"
        ),
    ),
    (
        "R15",
        "an engine pod left on the default resolver",
        lambda d: _first(d, "StatefulSet", "openbao")["spec"]["template"]["spec"].pop("dnsPolicy"),
    ),
    (
        "R02",
        "the API not spread over nodes",
        lambda d: _first(d, "Deployment", "factory-api")["spec"]["template"]["spec"].pop(
            "topologySpreadConstraints"
        ),
    ),
    (
        "R03",
        "a hostPath volume",
        lambda d: _first(d, "Deployment", "factory-api")["spec"]["template"]["spec"][
            "volumes"
        ].append({"name": "h", "hostPath": {"path": "/"}}),
    ),
    (
        "R03",
        "hostNetwork",
        lambda d: _first(d, "StatefulSet", "postgres")["spec"]["template"]["spec"].update(
            hostNetwork=True
        ),
    ),
    (
        "R03",
        "a privileged container",
        lambda d: _container(d, "Job", "factory-migrate")["securityContext"].update(
            privileged=True
        ),
    ),
    (
        "R03",
        "a service account token mounted",
        lambda d: _first(d, "Deployment", "factory-web")["spec"]["template"]["spec"].update(
            automountServiceAccountToken=True
        ),
    ),
    (
        "R03",
        "a capability added",
        lambda d: _container(d, "StatefulSet", "seaweedfs-factory")["securityContext"][
            "capabilities"
        ].update(add=["NET_ADMIN"]),
    ),
    (
        "R03",
        "a GPU request",
        lambda d: _container(d, "Deployment", "factory-api").update(
            resources={"limits": {"nvidia.com/gpu": 1}}
        ),
    ),
    (
        "R03",
        "a pod mounting secrets without fsGroup",
        lambda d: _first(d, "Deployment", "factory-web")["spec"]["template"]["spec"][
            "securityContext"
        ].pop("fsGroup"),
    ),
    (
        "R03",
        "root allowed",
        lambda d: _first(d, "Job", "factory-buckets")["spec"]["template"]["spec"][
            "securityContext"
        ].update(runAsNonRoot=False),
    ),
    (
        "R04",
        "the API without its key",
        lambda d: _drop_env(d, "Deployment", "factory-api", "SOVRA_API_TLS_KEY_FILE"),
    ),
    (
        "R04",
        "the web on next start",
        lambda d: _container(d, "Deployment", "factory-web").update(
            command=["node", "next", "start"]
        ),
    ),
    (
        "R04",
        "PostgreSQL without TLS",
        lambda d: _container(d, "StatefulSet", "postgres")["args"].remove("ssl=on"),
    ),
    (
        "R04",
        "a TCP rule without TLS",
        lambda d: _hba(
            d,
            "hostssl    factory              sovra_app",
            "host       factory              sovra_app",
        ),
    ),
    (
        "R04",
        "the hostnossl reject removed",
        lambda d: _hba(
            d, "hostnossl  all                  all               all       reject\n", ""
        ),
    ),
    (
        "R04",
        "a client not verify-full",
        lambda d: _set_env(d, "Job", "factory-migrate", "PGSSLMODE", "require"),
    ),
    (
        "R04",
        "verify-full without a root certificate",
        lambda d: _drop_env(d, "Deployment", "factory-api", "PGSSLROOTCERT"),
    ),
    (
        "R04",
        "a weaker sslmode in the database URL",
        lambda d: _set_env(
            d,
            "Deployment",
            "factory-api",
            "SOVRA_DATABASE_URL",
            "postgresql+psycopg://sovra_app@postgres:5432/factory?sslmode=prefer",
        ),
    ),
    (
        "R04",
        "the object store without a CA bundle",
        lambda d: _drop_env(d, "Job", "factory-buckets", "AWS_CA_BUNDLE"),
    ),
    (
        "R04",
        "the object store over HTTP",
        lambda d: _set_env(d, "Job", "factory-buckets", "SOVRA_STORAGE_S3_SCHEME", "http"),
    ),
    (
        "R04",
        "a plaintext service port",
        lambda d: _first(d, "Service", "factory-api")["spec"]["ports"][0].update(name="http"),
    ),
    (
        "R02",
        "the spread counting every revision (a rollout's surge pod never schedules)",
        lambda d: _first(d, "Deployment", "factory-web")["spec"]["template"]["spec"][
            "topologySpreadConstraints"
        ][0].pop("matchLabelKeys"),
    ),
    (
        "R04",
        "MLflow's object store over plain HTTP",
        lambda d: _set_env(
            d, "Job", "mlflow-bucket", "SOVRA_MLFLOW_S3_ENDPOINT", "http://seaweedfs-mlflow:8333"
        ),
    ),
    (
        "R04",
        "MLflow without its certificate",
        lambda d: _drop_env(d, "Deployment", "mlflow", "SOVRA_MLFLOW_TLS_CERT_FILE"),
    ),
    ("R04", "OpenBao with a plaintext listener", _bao_plaintext),
    (
        "R04",
        "Redis with its plaintext port open",
        lambda d: _script(d, "-redis-start", "\nport 0\n", "\nport 6380\n"),
    ),
    (
        "R04",
        "Redis with its default user on",
        lambda d: _script(d, "-redis-start", "user default off", "user default on nopass ~* +@all"),
    ),
    (
        "R04",
        "OpenSearch with its security plugin disabled",
        lambda d: _script(
            d,
            "-opensearch-start",
            "discovery.type: single-node",
            "discovery.type: single-node\nplugins.security.disabled: true",
        ),
    ),
    (
        "R04",
        "OpenSearch with anonymous access",
        lambda d: _script(
            d, "-opensearch-start", "anonymous_auth_enabled: false", "anonymous_auth_enabled: true"
        ),
    ),
    (
        "R04",
        "OpenSearch running its Performance Analyzer agent",
        lambda d: _set_env(
            d, "StatefulSet", "opensearch", "DISABLE_PERFORMANCE_ANALYZER_AGENT_CLI", "false"
        ),
    ),
    (
        "R04",
        "Argilla's worker mounting the owner's API key",
        lambda d: _first(d, "Deployment", "argilla-worker")["spec"]["template"]["spec"]["volumes"][
            -1
        ]["projected"]["sources"].append(
            {
                "secret": {
                    "name": "sovra-argilla",
                    "items": [{"key": "owner_api_key", "path": "sovra_argilla_owner_api_key"}],
                }
            }
        ),
    ),
    (
        "R04",
        "OpenSearch with its demo configuration",
        lambda d: _set_env(d, "StatefulSet", "opensearch", "DISABLE_INSTALL_DEMO_CONFIG", "false"),
    ),
    (
        "R04",
        "Argilla serving plain HTTP",
        lambda d: _script(
            d,
            "-argilla-start",
            "export UVICORN_PORT=6900 UVICORN_SSL_CERTFILE=/etc/sovra/tls/tls.crt UVICORN_SSL_KEYFILE=/etc/sovra/tls/tls.key",
            "export UVICORN_PORT=6900",
        ),
    ),
    (
        "R04",
        "Argilla reaching Redis without TLS",
        lambda d: _script(
            d, "-argilla-start", 'ARGILLA_REDIS_URL="rediss://', 'ARGILLA_REDIS_URL="redis://'
        ),
    ),
    (
        "R04",
        "Argilla not verifying OpenSearch",
        lambda d: _script(
            d,
            "-argilla-start",
            "ARGILLA_ELASTICSEARCH_SSL_VERIFY=true",
            "ARGILLA_ELASTICSEARCH_SSL_VERIFY=false",
        ),
    ),
    (
        "R04",
        "Argilla's database not verify-full",
        lambda d: _set_env(d, "Deployment", "argilla", "PGSSLMODE", "require"),
    ),
    (
        "R04",
        "Temporal not requiring a client certificate",
        lambda d: _script(
            d,
            "-temporal-start",
            "export TEMPORAL_TLS_REQUIRE_CLIENT_AUTH=true",
            "export TEMPORAL_TLS_REQUIRE_CLIENT_AUTH=false",
        ),
    ),
    (
        "R16",
        "Argilla's server reaching Redis with no command timeout",
        lambda d: _script(d, "-argilla-start", "&socket_timeout=5&health", "&health"),
    ),
    (
        "R16",
        "Argilla's server reaching Redis with no health check",
        lambda d: _script(
            d, "-argilla-start", "socket_timeout=5&health_check_interval=10", "socket_timeout=5"
        ),
    ),
    (
        "R16",
        "Argilla's worker given a 5 s socket timeout (it stops rq's blocking dequeue)",
        lambda d: _script(
            d,
            "-argilla-start",
            '\tARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}&socket_connect_timeout=5&health_check_interval=10"',
            '\tARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}&socket_connect_timeout=5&socket_timeout=5&health_check_interval=10"',
        ),
    ),
    (
        "R04",
        "Temporal reaching PostgreSQL without host verification",
        lambda d: _script(
            d, "-temporal-start", "SQL_HOST_VERIFICATION=true", "SQL_HOST_VERIFICATION=false"
        ),
    ),
    (
        "R04",
        "the Temporal schema Job without TLS",
        lambda d: _script(
            d,
            "-temporal-start",
            " --tls --tls-ca-file /etc/sovra/provided-ca/ca.crt",
            "",
            key="schema.sh",
        ),
    ),
    (
        "R04",
        "Temporal from the auto-setup image",
        lambda d: _container(d, "Deployment", "temporal").update(
            image="temporalio/auto-setup@sha256:" + "0" * 64
        ),
    ),
    (
        "R04",
        "Temporal's history shards not the chart value",
        lambda d: _set_env(d, "Deployment", "temporal", "NUM_HISTORY_SHARDS", "4"),
    ),
    (
        "R06",
        "the API's Temporal client certificate from the placement CA",
        _temporal_client_from_placement,
    ),
    ("R06", "Temporal's CA being the placement CA", _temporal_ca_is_placement),
    ("R06", "Temporal's client CA being its server CA", _temporal_client_ca_is_server_ca),
    ("R06", "Argilla mounting OpenSearch's admin certificate", _admin_cert_in_argilla),
    (
        "R04",
        "OpenSearch's security-admin without its applied-marker readiness probe",
        lambda d: next(
            c
            for c in _first(d, "StatefulSet", "opensearch")["spec"]["template"]["spec"][
                "containers"
            ]
            if c["name"] == "security-admin"
        ).pop("readinessProbe"),
    ),
    (
        "R04",
        "OpenSearch's security apply allowed to fail before the marker",
        lambda d: _script(
            d, "-opensearch-start", '-key "$S/admin.key"\n', '-key "$S/admin.key" || true\n'
        ),
    ),
    (
        "R04",
        "OpenSearch's applied marker kept from an earlier start",
        lambda d: _script(d, "-opensearch-start", "\trm -f /tmp/sovra-applied\n", ""),
    ),
    (
        "R04",
        "OpenSearch's admin key rewrap on a disk volume",
        lambda d: next(
            v
            for v in _first(d, "StatefulSet", "opensearch")["spec"]["template"]["spec"]["volumes"]
            if v["name"] == "admin-tmp"
        ).update(emptyDir={}),
    ),
    (
        "R04",
        "OpenSearch's security-admin with a writable root",
        lambda d: next(
            c
            for c in _first(d, "StatefulSet", "opensearch")["spec"]["template"]["spec"][
                "containers"
            ]
            if c["name"] == "security-admin"
        )["securityContext"].update(readOnlyRootFilesystem=False),
    ),
    (
        "R04",
        "Temporal's signing-key refresh not set",
        lambda d: _script(
            d,
            "-temporal-start",
            "export TEMPORAL_JWT_KEY_REFRESH=1m",
            "export TEMPORAL_JWT_KEY_X=1m",
        ),
    ),
    (
        "R13",
        "a secret read with head inside a command's arguments",
        lambda d: _script(
            d,
            "-opensearch-start",
            'argilla_hash=$(hash "$argilla_pw")',
            'argilla_hash=$(hash "$(head -n 1 /run/secrets/sovra_opensearch_argilla)")',
        ),
    ),
    (
        "R13",
        "a secret read with cat -- inside a command's arguments",
        lambda d: _script(
            d,
            "-opensearch-start",
            'argilla_hash=$(hash "$argilla_pw")',
            'argilla_hash=$(hash "$(cat -- /run/secrets/sovra_opensearch_argilla)")',
        ),
    ),
    (
        "R13",
        "a secret read by a quoted path inside a command's arguments",
        lambda d: _script(
            d,
            "-opensearch-start",
            'argilla_hash=$(hash "$argilla_pw")',
            'argilla_hash=$(hash "$(cat "/run/secrets/sovra_opensearch_argilla")")',
        ),
    ),
    (
        "R04",
        "OpenSearch's security admin without its key-removing trap (F1f)",
        lambda d: _script(d, "-opensearch-start", """\ttrap 'rm -rf "$S"' EXIT\n""", ""),
    ),
    (
        "R14",
        "a workload with no PriorityClass",
        lambda d: _first(d, "Deployment", "mlflow")["spec"]["template"]["spec"].pop(
            "priorityClassName"
        ),
    ),
    (
        "R14",
        "the training template in the control class",
        lambda d: _template(d, "training-worker").update(priorityClassName=f"{RELEASE}-control"),
    ),
    (
        "R14",
        "unclassed pods admitted (no pods: 0 quota)",
        lambda d: d.remove(_quota(d, "-class-none")),
    ),
    (
        "R14",
        "pods of another class admitted",
        lambda d: _quota(d, "-class-other")["spec"].update(hard={"pods": "5"}),
    ),
    (
        "R14",
        "training allowed to preempt",
        lambda d: next(
            x for x in by_kind(d, "PriorityClass") if x["metadata"]["name"].endswith("-training")
        ).update(preemptionPolicy="PreemptLowerPriority"),
    ),
    (
        "R14",
        "serving unable to preempt training (FTF-R008-P2c-S)",
        lambda d: next(
            x for x in by_kind(d, "PriorityClass") if x["metadata"]["name"].endswith("-serving")
        ).update(preemptionPolicy="Never"),
    ),
    (
        "R14",
        "the chart advertising a GPU on a Node (FTF-R008-P2c-S)",
        lambda d: d.append(
            {
                "apiVersion": "v1",
                "kind": "Node",
                "metadata": {"name": "gpu"},
                "status": {"capacity": {"nvidia.com/gpu": "1"}},
            }
        ),
    ),
    (
        "R14",
        "a chart pod marked with the simulated GPU (FTF-R008-P2c-S)",
        lambda d: _first(d, "Deployment", "mlflow")["spec"]["template"]["metadata"]
        .setdefault("annotations", {})
        .update({SIM_GPU_LABEL: "true"}),
    ),
    (
        "R14",
        "training above serving",
        lambda d: next(
            x for x in by_kind(d, "PriorityClass") if x["metadata"]["name"].endswith("-training")
        ).update(value=2000000),
    ),
    (
        "R14",
        "no quota for the training class",
        lambda d: d.remove(_quota(d, "-class-training")),
    ),
    (
        "R14",
        "a worker template on the default ServiceAccount",
        lambda d: _template(d, "evaluation-worker").pop("serviceAccountName"),
    ),
    (
        "R14",
        "a worker template mounting the API's Secret",
        lambda d: _template(d, "training-worker")["volumes"][-1]["projected"]["sources"].append(
            {"secret": {"name": "sovra-api", "items": [{"key": "oidc_client_secret", "path": "x"}]}}
        ),
    ),
    (
        "R14",
        "a worker template with a plain secret volume of the API's Secret",
        lambda d: _template(d, "training-worker")["volumes"].append(
            {"name": "api", "secret": {"secretName": "sovra-api"}}
        ),
    ),
    (
        "R14",
        "a worker template reading the API's Secret through secretKeyRef",
        lambda d: _template(d, "evaluation-worker")["containers"][0]["env"].append(
            {
                "name": "X",
                "valueFrom": {"secretKeyRef": {"name": "sovra-api", "key": "oidc_client_secret"}},
            }
        ),
    ),
    (
        "R14",
        "the sweeper with every database role through envFrom",
        lambda d: _first(d, "Deployment", "orphan-sweeper")["spec"]["template"]["spec"][
            "containers"
        ][0].update(envFrom=[{"secretRef": {"name": "sovra-database"}}]),
    ),
    (
        "R14",
        "a worker template projecting a whole Secret (no items)",
        lambda d: _template(d, "training-worker")["volumes"][-1]["projected"]["sources"].append(
            {"secret": {"name": "sovra-database"}}
        ),
    ),
    (
        "R14",
        "the sweeper with another component's database role",
        lambda d: _first(d, "Deployment", "orphan-sweeper")["spec"]["template"]["spec"]["volumes"][
            -1
        ]["projected"]["sources"][0]["secret"]["items"][0].update(key="temporal"),
    ),
    (
        "R14",
        "a privileged worker template (FTF-0805's pod check)",
        lambda d: _template(d, "training-worker")["containers"][0]["securityContext"].update(
            privileged=True
        ),
    ),
    (
        "R14",
        "a worker template image by tag (FTF-0805's pod check)",
        lambda d: _template(d, "evaluation-worker")["containers"][0].update(
            image=f"{BUILT['factory']}:render-check"
        ),
    ),
    (
        "R14",
        "the training template without its GPU limit (FTF-0805's pod check)",
        lambda d: _template(d, "training-worker")["containers"][0]["resources"]["limits"].pop(
            "nvidia.com/gpu"
        ),
    ),
    (
        "R14",
        "the sweeper off the GPU nodes",
        lambda d: _first(d, "Deployment", "orphan-sweeper")["spec"]["template"]["spec"].pop(
            "nodeSelector"
        ),
    ),
    (
        "R14",
        "the chart granting the worker account RBAC",
        lambda d: d.append(
            {
                "kind": "RoleBinding",
                "metadata": {"name": "sovra-worker-edit"},
                "subjects": [{"kind": "ServiceAccount", "name": "sovra-worker"}],
            }
        ),
    ),
    (
        "R04",
        "Temporal's server without its schema-wait init container",
        lambda d: _first(d, "Deployment", "temporal")["spec"]["template"]["spec"].update(
            initContainers=[
                c
                for c in _first(d, "Deployment", "temporal")["spec"]["template"]["spec"][
                    "initContainers"
                ]
                if c["name"] != "schema-wait"
            ]
        ),
    ),
    (
        "R04",
        "Temporal's schema wait accepting any recorded version",
        lambda d: _script(
            d, "-temporal-start", '[ "$have" = "$want" ]', '[ -n "$have" ]', key="schema.sh"
        ),
    ),
    (
        "R04",
        "Temporal's schema wait without a bound",
        lambda d: _script(
            d,
            "-temporal-start",
            "limit=${SOVRA_SCHEMA_WAIT_SECONDS:-600}",
            "limit=999999999",
            key="schema.sh",
        ),
    ),
    (
        "R04",
        "the chart creating an OpenBao OIDC role",
        lambda d: _script(
            d,
            "-temporal-start",
            "set -eu",
            "set -eu\n# bao write identity/oidc/role/extra key=temporal",
        ),
    ),
    ("R06", "OpenSearch's CA being the placement CA", _os_ca_is_placement),
    ("R06", "OpenSearch's node certificate issued by the placement CA", _os_node_from_placement),
    ("R06", "OpenSearch's admin certificate issued by the placement CA", _os_admin_from_placement),
    ("R06", "OpenSearch's node trusting the placement CA", _os_node_trusts_placement),
    (
        "R04",
        "OpenSearch's node mounting the admin certificate",
        lambda d: _os_mount(d, "opensearch-admin"),
    ),
    (
        "R04",
        "OpenSearch's node mounting the admin's memory volume",
        lambda d: _os_mount(d, "admin-tmp"),
    ),
    (
        "R04",
        "OpenSearch's pod sharing its process namespace",
        lambda d: _first(d, "StatefulSet", "opensearch")["spec"]["template"]["spec"].update(
            shareProcessNamespace=True
        ),
    ),
    (
        "R04",
        "OpenSearch requiring no HTTP client-certificate mode pin",
        lambda d: _script(
            d,
            "-opensearch-start",
            "plugins.security.ssl.http.clientauth_mode: OPTIONAL\n",
            "",
        ),
    ),
    (
        "R04",
        "OpenSearch accepting another node DN",
        lambda d: _script(
            d, "-opensearch-start", '["CN=opensearch"]', '["CN=opensearch", "CN=argilla"]'
        ),
    ),
    (
        "R04",
        "Temporal without its authorizer",
        lambda d: _script(
            d,
            "-temporal-start",
            "export TEMPORAL_AUTH_AUTHORIZER=default TEMPORAL_AUTH_CLAIM_MAPPER=default",
            "export TEMPORAL_AUTH_AUTHORIZER= TEMPORAL_AUTH_CLAIM_MAPPER=",
        ),
    ),
    (
        "R04",
        "Temporal fetching its signing keys over HTTP",
        lambda d: _set_env(
            d,
            "Deployment",
            "temporal",
            "SOVRA_TEMPORAL_JWKS_URL",
            "http://openbao:8200/v1/identity/oidc/.well-known/keys",
        ),
    ),
    (
        "R04",
        "Temporal's frontend accepting its server CA",
        lambda d: _script(
            d,
            "-temporal-start",
            "TEMPORAL_TLS_CLIENT2_CA_CERT=$T/client-ca.crt",
            "TEMPORAL_TLS_CLIENT2_CA_CERT=$T/ca.crt",
        ),
    ),
    (
        "R04",
        "Temporal's system worker through the authorized frontend",
        lambda d: _script(
            d,
            "-temporal-start",
            "export USE_INTERNAL_FRONTEND=true SERVICES=frontend:internal-frontend:history:matching:worker",
            "export SERVICES=frontend:history:matching:worker",
        ),
    ),
    (
        "R04",
        "OpenSearch seeding its users from files",
        lambda d: _script(
            d,
            "-opensearch-start",
            "discovery.type: single-node",
            "discovery.type: single-node\nplugins.security.allow_default_init_securityindex: true",
        ),
    ),
    (
        "R04",
        "OpenSearch accepting a second admin DN",
        lambda d: _script(
            d,
            "-opensearch-start",
            '["CN=sovra-opensearch-admin"]',
            '["CN=sovra-opensearch-admin", "CN=factory-api"]',
        ),
    ),
    (
        "R04",
        "Argilla not rolled by a rotated OpenSearch password",
        lambda d: _first(d, "Deployment", "argilla")["spec"]["template"]["metadata"][
            "annotations"
        ].pop("sovra.dev/opensearch-users-checksum"),
    ),
    (
        "R06",
        "another workload mounting the API's Temporal client certificate",
        _temporal_client_elsewhere,
    ),
    (
        "R04",
        "OpenBao's Service publishing a pod that is not Ready",
        lambda d: _first(d, "Service", "openbao")["spec"].update(publishNotReadyAddresses=True),
    ),
    (
        "R04",
        "OpenBao rolled by a chart upgrade",
        lambda d: _first(d, "StatefulSet", "openbao")["spec"].update(
            updateStrategy={"type": "RollingUpdate"}
        ),
    ),
    (
        "R04",
        "OpenBao also loading the image's own config",
        lambda d: _container(d, "StatefulSet", "openbao").update(
            command=None, args=["-config=/etc/sovra/openbao/config.hcl"]
        ),
    ),
    (
        "R01",
        "a third-party image that is never pulled",
        lambda d: _container(d, "Deployment", "redis").update(imagePullPolicy="Never"),
    ),
    ("R05", "a private key in a ConfigMap", _cm_key),
    (
        "R13",
        "securityadmin given a key password (-keypass)",
        lambda d: _script(
            d,
            "-opensearch-start",
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key"',
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key" -keypass x',
        ),
    ),
    (
        "R13",
        "securityadmin given a keystore password (-kspass)",
        lambda d: _script(
            d,
            "-opensearch-start",
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key"',
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key" -kspass x',
        ),
    ),
    (
        "R13",
        "securityadmin given a truststore password (-tspass)",
        lambda d: _script(
            d,
            "-opensearch-start",
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key"',
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key" -tspass x',
        ),
    ),
    (
        "R13",
        "a key rewrap given its password as pass:",
        lambda d: _script(
            d,
            "-opensearch-start",
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key"',
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key" -passin pass:x',
        ),
    ),
    (
        "R13",
        "a keystore password as a bare -storepass",
        lambda d: _script(
            d,
            "-opensearch-start",
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key"',
            '-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key" -storepass x',
        ),
    ),
    (
        "R13",
        "an inline program reading argv",
        lambda d: _script(
            d,
            "-opensearch-start",
            "import base64, os, sys",
            "import base64, os, sys\nfrom sys import argv",
        ),
    ),
    (
        "R13",
        "a secret read with a redirect inside a command's arguments",
        lambda d: _script(
            d,
            "-opensearch-start",
            'admin_hash=$(hash "$admin_pw")',
            'admin_hash=$(hash "$(< /run/secrets/sovra_opensearch_admin)")',
        ),
    ),
    (
        "R13",
        "a secret read in backticks inside a command's arguments",
        lambda d: _script(
            d,
            "-opensearch-start",
            'argilla_hash=$(hash "$argilla_pw")',
            "argilla_hash=$(hash `cat /run/secrets/sovra_opensearch_argilla`)",
        ),
    ),
    (
        "R13",
        "the Temporal schema Job's password on its command line",
        lambda d: _script(
            d,
            "-temporal-start",
            "-u temporal --db $db",
            "-u temporal --pw $SQL_PASSWORD --db $db",
            key="schema.sh",
        ),
    ),
    (
        "R13",
        "OpenSearch hashing a password given on hash.sh's command line",
        lambda d: _script(
            d, "-opensearch-start", "hash.sh -env SOVRA_HASH_INPUT", 'hash.sh -p "$1"'
        ),
    ),
    (
        "R13",
        "Argilla URL-encoding a secret read inside a command's arguments",
        lambda d: _script(
            d, "-argilla-start", '$(q "$db_pw")', '$(q "$(secret sovra_db_argilla)")'
        ),
    ),
    (
        "R13",
        "the stand-in PostgreSQL giving a role's password to psql as an argument",
        lambda d: _script(
            d,
            "-postgres-config",
            '-v role="$1" -v limit="$3"',
            '-v role="$1" -v pw="$SOVRA_ROLE_PASSWORD" -v limit="$3"',
            key="init-databases.sh",
        ),
    ),
    (
        "R05",
        "a Job that initialises OpenBao",
        lambda d: _container(d, "Job", "mlflow-bucket").update(
            args=["sh", "-c", "bao operator init -key-shares=1 -key-threshold=1"]
        ),
    ),
    (
        "R05",
        "a Secret holding OpenBao's root token",
        lambda d: next(x for x in by_kind(d, "Secret") if x.get("type") != "kubernetes.io/tls")[
            "data"
        ].update({"root_token": base64.b64encode(b"x").decode()}),
    ),
    ("R06", "a certificate from another CA", _foreign_cert),
    ("R06", "a certificate naming another service", _wild_san),
    (
        "R07",
        "a TLS pod without its checksum",
        lambda d: _first(d, "StatefulSet", "seaweedfs-factory")["spec"]["template"]["metadata"][
            "annotations"
        ].clear(),
    ),
    ("R08", "no default deny", _no_deny),
    ("R08", "a link open to anywhere", _open_policy),
    ("R08", "a link not enumerated", _extra_link),
    ("R08", "an ingress rule from a listed source on every port", _ingress_all_ports),
    ("R08", "a link peer widened to another namespace", _cross_namespace),
    ("R08", "a policy not named for its release", _unprefixed_policy),
    ("R08", "the DNS peer in every namespace", _dns_any_namespace),
    ("R09", "the boundary admitting every network", _boundary_public),
    ("R09", "the identity provider not declared on the boundary", _idp_undeclared),
    (
        "R09",
        "Argilla not declared on the review surface",
        lambda d: _boundary_line(
            d,
            "{name: argilla, scheme: https, host: argilla, port: 6900",
            "{name: argilla, scheme: https, host: argilla, port: 6901",
        ),
    ),
    (
        "R09",
        "Temporal not declared on the history surface",
        lambda d: _boundary_line(
            d,
            "{name: temporal, scheme: tcp, host: temporal, port: 7233",
            "{name: temporal, scheme: tcp, host: temporal, port: 7234",
        ),
    ),
    (
        "R09",
        "the model gateway not on its declared endpoint",
        lambda d: _set_env(
            d,
            "Deployment",
            "factory-api",
            "SOVRA_LITELLM_GATEWAY_URL",
            "https://sovra-litellm-stub:4443",
        ),
    ),
    (
        "R09",
        "the API outside the boundary",
        lambda d: _drop_env(d, "Deployment", "factory-api", "SOVRA_PRIVATE_BOUNDARY"),
    ),
]


def _widen_idp(docs: Docs) -> None:
    p = _first(docs, "NetworkPolicy", f"{RELEASE}-factory-api-to-identity-provider")
    p["spec"]["egress"][0]["to"][0]["ipBlock"]["cidr"] = "10.0.0.0/8"


def _store_by_label(docs: Docs) -> None:
    p = _first(docs, "NetworkPolicy", f"{RELEASE}-factory-api-to-postgres")
    p["spec"]["egress"][0]["to"] = [
        {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "postgres"}}}
    ]


def _store_port_default(docs: Docs) -> None:
    p = _first(docs, "NetworkPolicy", f"{RELEASE}-factory-buckets-to-seaweedfs-factory")
    p["spec"]["egress"][0]["ports"][0]["port"] = 8333


PRODUCTION_FAULTS: list[tuple[str, Callable[[Docs], None]]] = [
    ("a store link on the default port, not the configured one", _store_port_default),
    (
        "the migrate job not given the database port",
        lambda d: _set_env(d, "Job", "factory-migrate", "SOVRA_DB_PORT", "5432"),
    ),
    ("the identity-provider link widened to 10.0.0.0/8", _widen_idp),
    ("a store reached by pod label (a stand-in) in production", _store_by_label),
    (
        "the identity provider not declared on the boundary",
        lambda d: _idp_undeclared(d, "idp.sovra.invalid"),
    ),
]


def _entry(inv: dict[str, Any], eid: str) -> dict[str, Any]:
    return next(e for e in inv["entries"] if e["id"] == eid)


INVENTORY_FAULTS: list[tuple[str, Callable[[dict[str, Any]], None]]] = [
    ("a compact inventory", lambda i: i.update(placement_profile="INTERNAL_COMPACT")),
    ("one host", lambda i: i.update(host_count=1)),
    ("a plaintext link", lambda i: _entry(i, "factory-api")["auth"].update(tls=False)),
    (
        "a rendered workload not inventoried",
        lambda i: _entry(i, "factory-buckets").update(
            provision="deferred", deferred_to="FTF-R008-P2c"
        ),
    ),
    (
        "an inventoried workload not rendered",
        lambda i: _entry(i, "factory-web")["workloads"].append("factory-extra"),
    ),
    (
        "a provided store claiming placement HA",
        lambda i: _entry(i, "postgres").update(ha_owner="placement"),
    ),
    (
        "the identity provider left out",
        lambda i: i.update(entries=[e for e in i["entries"] if e["id"] != "identity-provider"]),
    ),
    (
        "the search engine left out (a seven-container inventory)",
        lambda i: i.update(entries=[e for e in i["entries"] if e["kind"] != "search_engine"]),
    ),
    (
        "a provided dependency named by a setting the chart does not have",
        lambda i: _entry(i, "litellm").update(declared_by=["settings.litellm.controlPlaneUrl"]),
    ),
    (
        "a provided dependency nothing declares",
        lambda i: _entry(i, "cluster-dns").update(declared_by=[]),
    ),
    (
        "a provided store passed off as supplied by the cluster",
        lambda i: _entry(i, "postgres").update(provided_by="cluster", declared_by=[]),
    ),
    (
        "the stand-in's store marked deployed",
        lambda i: _entry(i, "object-store-factory").update(
            provision="deployed", workloads=["seaweedfs-factory"], image="x@sha256:" + "0" * 64
        ),
    ),
]


def argilla_redis_bounds_selftest() -> int:
    """Static (no helm): R16's Argilla Redis bounds hold on the chart's start script, and each
    fault on its text reddens it."""
    text = (CHART / "files/argilla/start.sh").read_text(encoding="utf-8")
    missed = 0
    found = argilla_redis_bounds(text)
    print(
        f"{'ok  ' if not found else 'FAIL'} R16 Argilla's Redis client is bounded per role {found}"
    )
    missed += 1 if found else 0
    for label, old, new in (
        ("no command timeout on the server", "&socket_timeout=5&health", "&health"),
        (
            "no connect timeout on the server",
            'server)\n\tARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}&socket_connect_timeout=5&',
            'server)\n\tARGILLA_REDIS_URL="${ARGILLA_REDIS_URL}&',
        ),
        (
            "a socket timeout on the worker",
            '&socket_connect_timeout=5&health_check_interval=10"\n\tstop_if_asked\n\tSOVRA_ARGILLA_CHILD=worker exec',
            '&socket_connect_timeout=5&socket_timeout=5&health_check_interval=10"\n\tstop_if_asked\n\tSOVRA_ARGILLA_CHILD=worker exec',
        ),
    ):
        hit = old in text and bool(argilla_redis_bounds(text.replace(old, new)))
        print(f"ok   fault '{label}' -> RED (R16)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    return missed


def _without(i: dict[str, Any], eid: str) -> None:
    i["entries"] = [e for e in i["entries"] if e["id"] != eid]


def _ca_by_cluster(i: dict[str, Any]) -> None:
    ca = _entry(i, "organization-ca")
    ca.pop("declared_by")
    ca["provided_by"] = "cluster"


# R17 (FTF-R008-P3a): each fault on the production inventory turns Section 79.1's check RED.
SUPPORT_FAULTS: list[tuple[str, Callable[[dict[str, Any]], None]]] = [
    ("the model mirror left out", lambda i: _without(i, "model-mirror")),
    ("the cluster's DNS left out", lambda i: _without(i, "cluster-dns")),
    ("the CA left out", lambda i: _without(i, "organization-ca")),
    ("observability left out", lambda i: _without(i, "observability")),
    (
        "the package mirror no longer serves npm packages",
        lambda i: _entry(i, "package-mirror").update(serves=["python_packages", "go_modules"]),
    ),
    (
        "the package mirror no longer serves Go modules (the OpenBao build)",
        lambda i: _entry(i, "package-mirror").update(serves=["python_packages", "npm_packages"]),
    ),
    (
        "the container image mirror no longer names Argilla's image value",
        lambda i: _entry(i, "image-mirror")["declared_by"].remove("images.argilla"),
    ),
    (
        "time stated as neither shared nor isolated",
        lambda i: _entry(i, "time-source").update(placement="not_applicable"),
    ),
    (
        "the CA provided by the cluster with no value",
        lambda i: _ca_by_cluster(i),
    ),
    (
        "the model mirror still deferred once vLLM is deployed",
        lambda i: _entry(i, "vllm").update(provision="deployed", workloads=["vllm"]),
    ),
    (
        "a mirror that does not say what it serves",
        lambda i: _entry(i, "model-mirror").pop("serves"),
    ),
]


def support_inventory_selftest(inventory: dict[str, Any]) -> int:
    """Static (no helm): R17 holds on the production inventory and each fault reddens it."""
    found = support_inventory_findings(inventory)
    print(f"{'ok  ' if not found else 'FAIL'} R17 Section 79.1 supporting dependencies {found}")
    missed = 1 if found else 0
    for label, mutate in SUPPORT_FAULTS:
        faulty = copy.deepcopy(inventory)
        mutate(faulty)
        hit = any(f.startswith("R17:") for f in support_inventory_findings(faulty))
        print(f"ok   fault '{label}' -> RED (R17)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    return missed


def argilla_supervisor_selftest() -> int:
    """Static (no helm): R18 holds on the chart's Argilla start script, its supervisor's behaviour
    against a stand-in child holds, and each fault reddens one of them."""
    from argilla_log_redaction import (
        behaviour_findings,
        program_faults,
        supervisor_findings,
        supervisor_program,
        supervisor_removed,
        url_echoed,
    )

    text = (CHART / "files/argilla/start.sh").read_text(encoding="utf-8")
    found = supervisor_findings(text, "R18") + behaviour_findings(supervisor_program(text), "R18")
    print(f"{'ok  ' if not found else 'FAIL'} R18 Argilla's log-redacting supervisor {found}")
    missed = 1 if found else 0
    for label, faulty in (
        ("supervisor removed", supervisor_removed(text)),
        (
            "the worker started without the supervisor",
            text.replace(
                '\tSOVRA_ARGILLA_CHILD=worker exec python -c "$SOVRA_ARGILLA_SUPERVISOR"\n',
                "\texec python -m argilla_server worker --num-workers 1\n",
            ),
        ),
        ("the worker's Redis URL printed before the worker starts", url_echoed(text)),
    ):
        hit = faulty != text and bool(supervisor_findings(faulty, "R18"))
        print(f"ok   fault '{label}' -> RED (R18)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    for label, hit in program_faults(
        supervisor_program(text) or "",
        "R18",
        (
            "no signal forwarded",
            "SIGHUP not forwarded",
            "the hold-back one byte short (longest - 2)",
            "the PID-1 SIGKILL escalation after 600 s, not 10 s (P3a-A2)",
        ),
    ):
        print(f"ok   fault '{label}' -> RED (R18)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    return missed


def snapshot_script_findings(
    script: str | None = None, templates: dict[str, str] | None = None
) -> list[str]:
    """R19 (FTF-R008-P3b): the chart's copy of the operator's OpenBao snapshot script holds every
    rule of tests/integration/openbao_snapshot.py and is the compact script byte for byte; no
    ci.yml upload-artifact path can match a snapshot; no template mounts or names the script or a
    snapshot directory."""
    import openbao_snapshot as snap

    text = snap.CHART_SCRIPT.read_text(encoding="utf-8") if script is None else script
    if templates is None:
        templates = {
            str(path.relative_to(CHART)): path.read_text(encoding="utf-8")
            for path in sorted((CHART / "templates").glob("*"))
        }
    return (
        snap.script_findings(text, "R19")
        + snap.copies_findings("R19")
        + snap.ci_artifact_findings(
            (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), "R19"
        )
        + snap.placement_findings(templates, "R19")
    )


def snapshot_script_selftest() -> int:
    """Static (no helm): R19 holds, and each snapshot-script fault and a template that mounts a
    snapshot directory turn it RED."""
    import openbao_snapshot as snap

    found = snapshot_script_findings()
    print(f"{'ok  ' if not found else 'FAIL'} R19 the OpenBao snapshot script {found}")
    missed = 1 if found else 0
    text = snap.CHART_SCRIPT.read_text(encoding="utf-8")
    for label, old, new in snap.FAULTS:
        hit = any(
            f.startswith("R19:") for f in snapshot_script_findings(snap.mutate(text, old, new))
        )
        print(f"ok   fault '{label}' -> RED (R19)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    template = (CHART / "templates/openbao.yaml").read_text(encoding="utf-8")
    mounted = template.replace(
        "            - {name: data, mountPath: /openbao/data}\n",
        "            - {name: data, mountPath: /openbao/data}\n            - {name: data, mountPath: /openbao-snapshots, subPath: snapshots}\n",
    )
    hit = mounted != template and bool(
        snapshot_script_findings(templates={"templates/openbao.yaml": mounted})
    )
    print(
        "ok   fault 'the OpenBao pod mounts a snapshot directory' -> RED (R19)"
        if hit
        else "FAIL fault 'the OpenBao pod mounts a snapshot directory' not detected"
    )
    return missed + (0 if hit else 1)


def run_static() -> int:
    inventory_text = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    selftest_missed = (
        sampler_wait_selftest()
        + csp_selftest()
        + serving_protection_selftest()
        + availability_faults_missed(availability_docs(inventory_text), inventory_text)
        + availability_selftest()
        + bounded_poll_selftest()
        + rollout_settled_selftest()
        + argilla_redis_bounds_selftest()
        + support_inventory_selftest(inventory_text)
        + argilla_supervisor_selftest()
        + snapshot_script_selftest()
        + f8_selftest()
        + psa_probe_selftest()
    )
    if shutil.which("helm") is None:
        print("FAIL static: `helm` is not on PATH, so the chart was NOT rendered here")
        return 0 if "--allow-missing-helm" in sys.argv and not selftest_missed else 1
    print("+ helm version:", run(["helm", "version", "--short"]).stdout.strip())
    docs = render()
    inventory = yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))
    errors = check_rendered(docs) + check_files() + check_inventory(docs, inventory)
    if errors:
        print("FAIL rendered chart:")
        for e in errors:
            print(f"  {e}")
        return 1
    print(f"ok   static: {len(docs)} rendered documents pass R01-R10")
    missed = 0
    for tag, label, mutate in FAULTS:
        faulty = copy.deepcopy(docs)
        try:
            mutate(faulty)
            got = check_rendered(faulty)
        except Exception as exc:  # noqa: BLE001 - a fault that cannot apply is a finding
            print(f"FAIL fault '{label}' could not apply: {type(exc).__name__}: {exc}")
            missed += 1
            continue
        hit = any(g.startswith(f"{tag}:") for g in got)
        print(
            f"ok   fault '{label}' -> RED ({tag})" if hit else f"FAIL fault '{label}' not detected"
        )
        missed += 0 if hit else 1
    for label, mutate_inv in INVENTORY_FAULTS:
        faulty_inv = copy.deepcopy(inventory)
        mutate_inv(faulty_inv)
        hit = any(e.startswith("R11:") for e in check_inventory(docs, faulty_inv))
        print(f"ok   fault '{label}' -> RED (R11)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    # R16 (FTF-R008-P2c-MA) on the real render.
    missed += availability_faults_missed(docs, inventory)
    # R07: a second render regenerates every certificate under a new CA, and every checksum moves.
    again = render()
    first = {
        n: t["metadata"]["annotations"]["sovra.dev/tls-checksum"]
        for n, t in workloads(docs)
        if n in TLS_PODS
    }
    second = {
        n: t["metadata"]["annotations"]["sovra.dev/tls-checksum"]
        for n, t in workloads(again)
        if n in TLS_PODS
    }
    ca1, _ = certificates(docs)
    ca2, _ = certificates(again)
    rolled = bool(first) and all(first[n] != second.get(n) for n in first) and ca1 != ca2
    print(
        f"{'ok  ' if rolled else 'FAIL'} R07 a fresh render reissues the whole set and every TLS pod rolls"
    )
    missed += 0 if rolled else 1
    # R12 the production shape: renders, holds, and refuses what it must
    production = render(values=VALUES_PROVIDED)
    perrors = check_production(production, inventory)
    print(
        "ok   R12 the production shape (no stand-ins) renders and holds"
        if not perrors
        else f"FAIL R12 the production shape: {perrors[:6]}"
    )
    missed += 1 if perrors else 0
    for label, mutate in PRODUCTION_FAULTS:
        faulty = copy.deepcopy(production)
        mutate(faulty)
        hit = bool(check_production(faulty, inventory))
        print(f"ok   fault '{label}' -> RED (R12)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    # With the stand-ins (the CI values), a store port other than theirs is refused.
    for label, extra, refusal in (
        (
            "a database port other than the stand-in's",
            ["--set", "provided.postgres.port=6432"],
            "the store ports are the stand-ins' own",
        ),
        (
            "an object-store port other than the stand-in's",
            ["--set", "provided.objectStore.factory.port=443"],
            "the store ports are the stand-ins' own",
        ),
    ):
        rc, err = try_render(extra, VALUES)
        refused = rc != 0 and refusal in err
        print(
            f"ok   R12 render refused: {label}"
            if refused
            else f"FAIL R12 render not refused as expected: {label} (rc={rc}) {err.strip()[-300:]}"
        )
        missed += 0 if refused else 1
    missed += kube_version_missed()
    missed += metadata_faults_missed()
    for label, extra, refusal in RENDER_REFUSALS:
        rc, err = try_render(extra, VALUES_PROVIDED)
        refused = rc != 0 and refusal in err
        print(
            f"ok   R12 render refused: {label}"
            if refused
            else f"FAIL R12 render not refused as expected: {label} (rc={rc}) {err.strip()[-300:]}"
        )
        missed += 0 if refused else 1
    for label, extra, rendered in RENDER_ACCEPTS:
        out = run(render_cmd(extra, "render-check", VALUES_PROVIDED))
        accepted = out.returncode == 0 and rendered in out.stdout
        print(
            f"ok   R12 render accepted: {label}"
            if accepted
            else f"FAIL R12 render not accepted: {label} (rc={out.returncode}) {out.stderr.strip()[-300:]}"
        )
        missed += 0 if accepted else 1
    # R10
    blockers = strict_privacy(docs)
    print(
        f"info FTF-1804 strict-privacy verdict for the rendered boundary (no claim made): "
        f"{'holds' if not blockers else 'blocked'} {blockers}"
    )
    missed += selftest_missed
    if missed:
        print(f"FTF-R008-P2a static: {missed} fault(s) not detected")
        return 1
    total = (
        len(FAULTS)
        + len(INVENTORY_FAULTS)
        + len(AVAILABILITY_FAULTS)
        + len(PRODUCTION_FAULTS)
        + len(RENDER_REFUSALS)
        + 3
    )
    print(f"ok   static: {total} faults RED")
    return 0


# -- live -----------------------------------------------------------------------------------------

_failures: list[str] = []


def live_check(tag: str, label: str, ok: object, detail: object = "") -> None:
    print(
        f"[{'PASS' if ok else 'FAIL'}] {tag}: {label}" + ("" if ok else f" -- {str(detail)[:1500]}")
    )
    if not ok:
        _failures.append(f"{tag}: {label}")


def kube(
    *args: str, timeout: float = 300, inp: str | None = None
) -> subprocess.CompletedProcess[str]:
    return run(
        ["kubectl", "--context", f"kind-{CLUSTER}", "-n", NAMESPACE, *args],
        timeout=timeout,
        inp=inp,
    )


def exec_py(target: str, code: str, timeout: float = 120) -> str:
    """Run `code` in the workload's container. The program reaches Python on stdin (`python -`),
    never on a command line: several carry a credential (FTF-R008-P2b)."""
    out = kube("exec", "-i", f"deploy/{target}", "--", "python", "-", inp=code, timeout=timeout)
    return (out.stdout + out.stderr).strip()


def probe_overrides(name: str, run_args: list[str]) -> list[str]:
    """`run_args` with one strategic --overrides that adds PROBE_POD_SPEC and the restricted
    container settings to whatever override the caller gave (FTF-R008-P2c-QW)."""
    given: dict[str, Any] = {}
    rest = []
    for a in run_args:
        if a.startswith("--overrides="):
            given = json.loads(a.split("=", 1)[1])
        else:
            rest.append(a)
    spec = given.setdefault("spec", {})
    for key, value in PROBE_POD_SPEC.items():
        if isinstance(value, dict):
            spec[key] = {**value, **(spec.get(key) or {})}
        else:
            spec.setdefault(key, value)
    containers = spec.get("containers") or [{"name": name}]
    for c in containers:
        c["securityContext"] = {**PROBE_CONTAINER_SECURITY, **(c.get("securityContext") or {})}
    spec["containers"] = containers
    # The flags go before `--`: what follows it is the container's command.
    cut = rest.index("--") if "--" in rest else len(rest)
    return [
        *rest[:cut],
        f"--overrides={json.dumps(given)}",
        "--override-type=strategic",
        *rest[cut:],
    ]


def run_to_end(name: str, run_args: list[str]) -> tuple[str, str]:
    """`kubectl run <name> <run_args>` (no attach), wait until the pod has finished, and return
    (its phase, its logs). An attached `run -i` loses the output of a pod that exits before the
    attach (a fast refusal), so the logs are read once it has ended."""
    kube("delete", "pod", name, "--ignore-not-found", "--wait=true", timeout=120)
    kube("run", name, "--restart=Never", *probe_overrides(name, run_args), timeout=120)
    phase = ""
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        phase = kube(
            "get", "pod", name, "-o", "jsonpath={.status.phase}", timeout=60
        ).stdout.strip()
        if phase in ("Succeeded", "Failed"):
            break
        time.sleep(2)
    logs = kube("logs", name, timeout=60)
    kube("delete", "pod", name, "--ignore-not-found", "--wait=false", timeout=60)
    return phase, (logs.stdout + logs.stderr).strip()


def probe_pod(name: str, code: str) -> str:
    """Run `code` in a fresh pod outside the release (no release labels: no policy selects it, so
    it is an outside client: the front doors admit it, the stores do not)."""
    phase, logs = run_to_end(name, [f"--image={PY}", "--command", "--", "python3", "-c", code])
    return logs + ("" if phase == "Succeeded" else f"\nphase={phase}")


# FTF-H027-F8-F1 (L29): the proof's API server exempts exactly one RuntimeClass from Pod Security, a
# real API-server exemption the probe must find. No release pod uses that class; the defaults are
# Kubernetes' own (nothing enforced unless a namespace is labelled).
PSA_EXEMPT_CLASS = "sovra-f8-exempt"
PSA_PLAIN_CLASS = "sovra-f8-plain"
PSA_ADMISSION_DIR = "/etc/sovra-admission"
PSA_ADMISSION_CONFIG = f"""\
apiVersion: apiserver.config.k8s.io/v1
kind: AdmissionConfiguration
plugins:
  - name: PodSecurity
    configuration:
      apiVersion: pod-security.admission.config.k8s.io/v1
      kind: PodSecurityConfiguration
      defaults:
        enforce: privileged
        enforce-version: latest
        audit: privileged
        audit-version: latest
        warn: privileged
        warn-version: latest
      exemptions:
        usernames: []
        runtimeClasses: ["{PSA_EXEMPT_CLASS}"]
        namespaces: []
"""
# kind v0.23 (ci.yml) writes kubeadm v1beta3: extraArgs is a map.
PSA_KUBEADM_PATCH = f"""\
    extraMounts:
      - hostPath: {{host_dir}}
        containerPath: {PSA_ADMISSION_DIR}
        readOnly: true
    kubeadmConfigPatches:
      - |
        kind: ClusterConfiguration
        apiServer:
          extraArgs:
            admission-control-config-file: {PSA_ADMISSION_DIR}/admission.yaml
          extraVolumes:
            - name: sovra-admission
              hostPath: {PSA_ADMISSION_DIR}
              mountPath: {PSA_ADMISSION_DIR}
              readOnly: true
              pathType: Directory
"""


def create_cluster() -> None:
    admission = Path(tempfile.gettempdir()) / f"kind-{CLUSTER}-admission"
    admission.mkdir(exist_ok=True)
    (admission / "admission.yaml").write_text(PSA_ADMISSION_CONFIG, encoding="utf-8")
    config = (
        "kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\n"
        "networking:\n  disableDefaultCNI: true\nnodes:\n"
        f"  - role: control-plane\n    image: {NODE_IMAGE}\n"
        + PSA_KUBEADM_PATCH.replace("{host_dir}", str(admission))
        +
        # FTF-R008-P2c-QW: one worker carries the GPU nodes' label (gpuNode.nodeSelector).
        f'  - role: worker\n    image: {NODE_IMAGE}\n    labels:\n      sovra.dev/gpu-node: "true"\n'
        f"  - role: worker\n    image: {NODE_IMAGE}\n"
    )
    path = Path(tempfile.gettempdir()) / f"kind-{CLUSTER}.yaml"
    path.write_text(config, encoding="utf-8")
    out = run(["kind", "create", "cluster", "--name", CLUSTER, "--config", str(path)], timeout=600)
    if out.returncode != 0:
        raise SystemExit(out.stderr[-2000:])
    ctx = ["kubectl", "--context", f"kind-{CLUSTER}"]
    run([*ctx, "apply", "-f", CALICO_MANIFEST_URL], timeout=300, check=True)
    run(
        [*ctx, "-n", "kube-system", "rollout", "status", "daemonset/calico-node", "--timeout=600s"],
        timeout=700,
        check=True,
    )
    run(
        [*ctx, "wait", "--for=condition=Ready", "nodes", "--all", "--timeout=300s"],
        timeout=400,
        check=True,
    )


def _origin_of(url: str) -> str:
    """The origin a browser serialises for `url`: scheme, host, and the port unless default."""
    parts = urlsplit(url)
    default = {"https": 443, "http": 80}[parts.scheme]
    port = parts.port or default
    return f"{parts.scheme}://{parts.hostname}" + ("" if port == default else f":{port}")


def chart_upload_origin(values: dict[str, Any]) -> str:
    """FTF-R008-P2c-U: the upload store's origin, the one the API signs part URLs for."""
    up = values["provided"]["objectStore"]["upload"]
    return _origin_of(f"https://{up['host']}:{int(up['port'])}")


def web_build_args(values: dict[str, Any]) -> list[str]:
    """The web image's build arguments (both build-time, csp.mjs): the API base and the upload
    origin, so the deployed UI's connect-src admits the upload store (README: the web image is
    built with NEXT_PUBLIC_UPLOAD_ORIGIN=https://<host>:<port>)."""
    return [
        "--build-arg",
        f"NEXT_PUBLIC_API_BASE_URL={values['settings']['publicApiUrl']}",
        "--build-arg",
        f"NEXT_PUBLIC_UPLOAD_ORIGIN={chart_upload_origin(values)}",
    ]


def chart_connect_src(values: dict[str, Any]) -> str:
    """The web UI's expected connect-src: itself, the API origin and the upload origin, exactly."""
    api = _origin_of(values["settings"]["publicApiUrl"])
    return f"connect-src 'self' {api} {chart_upload_origin(values)}"


def connect_src_of(csp: str) -> str:
    return next((d for d in csp.split("; ") if d.startswith("connect-src ")), "")


def csp_selftest() -> int:
    """Static (FTF-R008-P2c-U, L19's CSP check): the web image is built with the upload origin
    (dropping that build argument is RED here, without a rebuild), and the live comparison is RED
    for the policy a web image built without it sends."""
    values = yaml.safe_load(VALUES.read_text(encoding="utf-8"))
    missed = 0
    origin = chart_upload_origin(values)
    built = f"NEXT_PUBLIC_UPLOAD_ORIGIN={origin}" in web_build_args(values)
    print(f"{'ok  ' if built else 'FAIL'} L19 CSP: the web image is built with the upload origin")
    missed += 0 if built else 1
    expected = chart_connect_src(values)
    without = expected.removesuffix(f" {origin}")
    red = without != expected and connect_src_of(f"default-src 'self'; {without}") != expected
    print(
        f"{'ok  ' if red else 'FAIL'} fault 'the web image built without its upload origin' -> RED (L19)"
    )
    missed += 0 if red else 1
    return missed


def build_and_load(tag: str) -> None:
    ca = os.environ.get("SOVRA_BUILD_CA")
    secret = ["--secret", f"id=build_ca,src={ca}"] if ca else []
    values = yaml.safe_load(VALUES.read_text(encoding="utf-8"))
    for key, dockerfile, extra in (
        (
            "factory",
            "infra/internal/factory/Dockerfile",
            # FTF-H027-P3c-2: the image records the commit it is built from.
            ["--build-arg", f"SOVRA_BUILD_COMMIT={boundary_evidence_probe.head_commit(ROOT)}"],
        ),
        ("web", "infra/internal/web/Dockerfile", web_build_args(values)),
        ("mlflow", "infra/internal/mlflow/Dockerfile", []),
        ("openbao", "infra/internal/openbao/Dockerfile", []),
    ):
        image = f"{BUILT[key]}:{tag}"
        print(f"+ docker build {image}", flush=True)
        out = run(
            [
                "docker",
                "build",
                "-q",
                *secret,
                *extra,
                "-f",
                str(ROOT / dockerfile),
                "-t",
                image,
                # The components' Dockerfiles copy from their own directory (as compose builds them).
                str(ROOT / dockerfile).rsplit("/", 1)[0]
                if key in ("mlflow", "openbao")
                else str(ROOT),
            ],
            timeout=3600,
        )
        if out.returncode != 0:
            raise SystemExit(out.stderr[-3000:])
        run(["kind", "load", "docker-image", image, "--name", CLUSTER], timeout=900, check=True)
        if key == "factory":
            global FACTORY_DIGEST
            FACTORY_DIGEST = node_digest(image)


def node_digest(image: str) -> str:
    """The digest every kind node holds `image` under (crictl's repoDigests): one value on all
    nodes, or the run stops (never a string that only matches the pattern)."""
    nodes = run(["kind", "get", "nodes", "--name", CLUSTER], timeout=60).stdout.split()
    found = set()
    for node in nodes:
        out = run(["docker", "exec", node, "crictl", "inspecti", "-o", "json", image], timeout=60)
        try:
            digests = json.loads(out.stdout)["status"]["repoDigests"]
        except (ValueError, KeyError, TypeError):
            digests = []
        found |= {d.split("@", 1)[1] for d in digests if "@sha256:" in d}
    if len(found) != 1 or not nodes:
        raise SystemExit(f"no single node digest for {image}: {sorted(found)} on {nodes}")
    digest = found.pop()
    # A loaded image is named by its tag only: give it its digest reference too (the same content,
    # the manifest the node runs), so a pod naming repo@digest finds it, and check each node does.
    repo = image.rsplit(":", 1)[0]
    for node in nodes:
        run(
            [
                "docker",
                "exec",
                node,
                "ctr",
                "-n",
                "k8s.io",
                "images",
                "tag",
                "--force",
                f"docker.io/library/{image}",
                f"docker.io/library/{repo}@{digest}",
            ],
            timeout=60,
        )
        seen = run(
            ["docker", "exec", node, "crictl", "inspecti", "-o", "json", f"{repo}@{digest}"],
            timeout=60,
        )
        if seen.returncode != 0:
            raise SystemExit(f"{node} does not resolve {repo}@{digest}: {seen.stderr[-300:]}")
    return digest


def create_secrets() -> dict[str, dict[str, str]]:
    pw = lambda: "Aa1-" + secrets.token_hex(16)  # noqa: E731
    values = {
        "sovra-database": {
            k: pw()
            for k in ("superuser", "factory_migrate", "sovra_app", "temporal", "mlflow", "argilla")
        },
        "sovra-object-store-factory": {
            "access_key": "AK" + secrets.token_hex(8),
            "secret_key": pw(),
        },
        "sovra-object-store-mlflow": {
            "access_key": "AK" + secrets.token_hex(8),
            "secret_key": pw(),
        },
        "sovra-mlflow": {
            "admin_password": pw(),
            "factory_password": pw(),
            "flask_secret_key": secrets.token_hex(32),
            "kek_passphrase": secrets.token_hex(32),
        },
        "sovra-argilla": {
            "auth_secret_key": secrets.token_hex(32),
            "owner_password": pw(),
            "owner_api_key": "argilla." + secrets.token_hex(24),
        },
        "sovra-redis": {"argilla_password": pw()},
        "sovra-opensearch": {"admin_password": pw(), "argilla_password": pw()},
        "sovra-api": {"oidc_client_secret": pw(), "session_signing_key": secrets.token_hex(32)},
        "sovra-evaluation": {"sse_c_key": base64.b64encode(secrets.token_bytes(32)).decode()},
        "sovra-adapter-package": {"sse_c_key": base64.b64encode(secrets.token_bytes(32)).decode()},
        # FTF-R008-P2c-U: the upload store's two identities (the chart reads the API's only; the
        # stand-in store holds both).
        UPLOAD_KEYRING: {
            "api_access_key": "AK" + secrets.token_hex(8),
            "api_secret_key": pw(),
            "reader_access_key": "AK" + secrets.token_hex(8),
            "reader_secret_key": pw(),
        },
    }
    run(["kubectl", "--context", f"kind-{CLUSTER}", "create", "namespace", NAMESPACE], check=True)
    # FTF-R008-P2c-QW: the release namespace enforces the restricted Pod Security Standard before
    # anything is installed: every pod of the chart (third-party ones included) must meet it.
    run(
        [
            "kubectl",
            "--context",
            f"kind-{CLUSTER}",
            "label",
            "namespace",
            NAMESPACE,
            f"{PSA_ENFORCE}=restricted",
            f"{PSA_ENFORCE}-version=latest",
        ],
        check=True,
    )
    for name, data in values.items():
        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name},
            "type": "Opaque",
            "stringData": data,
        }
        out = kube("apply", "-f", "-", inp=json.dumps(manifest))
        if out.returncode != 0:
            raise SystemExit(out.stderr)
    return values


STUB = "sovra-provided-stub"
STUB_CERT_NAME = "sovra-provided-stub-tls"
# One pod outside the release standing in for the organisation's identity provider (9443) and
# LiteLLM gateway (4000); 9444 is a port the API's egress must NOT reach. Headless Services, so the
# names resolve to the pod's own address (the network the chart is installed with).
# FTF-H027-P3c-3b: 9443 and 4000 are real TLS peers that answer HTTP (404 to every request), with a
# certificate for both names from the proof's own CA (proof_ca: the one CA standing in for the
# organisation's PKI, which also signs the upload store). The API pod trusts that CA through its
# trust bundle (the upload store's CA mount), so the per-deployment evidence's identity and gateway
# routed checks reach a peer that completes the handshake and answers. 9444 stays a plain listener.
STUB_MANIFEST = f"""
apiVersion: v1
kind: Pod
metadata:
  name: {STUB}
  labels: {{app: {STUB}}}
spec:
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    seccompProfile: {{type: RuntimeDefault}}
  containers:
    - name: listen
      image: {PY}
      securityContext:
        allowPrivilegeEscalation: false
        capabilities: {{drop: [ALL]}}
      volumeMounts:
        - {{name: tls, mountPath: /etc/stub-tls, readOnly: true}}
      command:
        - python3
        - -c
        - |
          import http.server, socket, ssl, threading
          class Answer(http.server.BaseHTTPRequestHandler):
              def _answer(self):
                  self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers()
              do_GET = do_POST = do_HEAD = _answer
              def log_message(self, *args):
                  pass
          def tls(port):
              server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Answer)
              ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
              ctx.load_cert_chain("/etc/stub-tls/tls.crt", "/etc/stub-tls/tls.key")
              server.socket = ctx.wrap_socket(server.socket, server_side=True)
              server.serve_forever()
          def plain(port):
              s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
              s.bind(("0.0.0.0", port)); s.listen(16)
              while True:
                  c, _ = s.accept(); c.close()
          threading.Thread(target=tls, args=(4000,), daemon=True).start()
          threading.Thread(target=plain, args=(9444,), daemon=True).start()
          tls(9443)
  volumes:
    - {{name: tls, secret: {{secretName: {STUB_CERT_NAME}}}}}
---
apiVersion: v1
kind: Service
metadata: {{name: sovra-idp-stub}}
spec:
  clusterIP: None
  selector: {{app: {STUB}}}
  ports: [{{name: idp, port: 9443}}, {{name: other, port: 9444}}]
---
apiVersion: v1
kind: Service
metadata: {{name: sovra-litellm-stub}}
spec:
  clusterIP: None
  selector: {{app: {STUB}}}
  ports: [{{name: gateway, port: 4000}}]
"""


# FTF-H027-P3c-3a: the stand-in for the resolver the organisation provides. It is the cluster's
# own CoreDNS image and pod settings (copied from kube-system at run time, so no new image), with
# a configuration that answers the cluster's names and has no `forward`: a public name gets no
# answer. It runs outside the release, in its own namespace, at the fixed Service address the
# chart is installed with.
DNS_COREFILE = """.:53 {
    errors
    health
    ready
    kubernetes cluster.local in-addr.arpa ip6.arpa {
        pods insecure
        fallthrough in-addr.arpa ip6.arpa
    }
    cache 30
}
"""


def start_dns_stand_in() -> None:
    ctx = ["kubectl", "--context", f"kind-{CLUSTER}"]
    got = run([*ctx, "-n", "kube-system", "get", "deployment", "coredns", "-o", "json"])
    if got.returncode != 0:
        raise SystemExit(f"cannot read the cluster's CoreDNS deployment: {got.stderr[-600:]}")
    source = json.loads(got.stdout)
    template = source["spec"]["template"]
    template["metadata"] = {"labels": dict(DNS_LABELS)}
    template["spec"]["serviceAccountName"] = "sovra-dns"
    template["spec"].pop("serviceAccount", None)
    # The cluster-critical class belongs to kube-system's own pods.
    template["spec"].pop("priorityClassName", None)
    template["spec"].pop("priority", None)
    objects: list[dict[str, Any]] = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": DNS_NAMESPACE}},
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": "sovra-dns", "namespace": DNS_NAMESPACE},
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": "sovra-dns"},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": "system:coredns",
            },
            "subjects": [
                {"kind": "ServiceAccount", "name": "sovra-dns", "namespace": DNS_NAMESPACE}
            ],
        },
        {
            # The copied pod mounts the ConfigMap named `coredns` (key Corefile).
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "coredns", "namespace": DNS_NAMESPACE},
            "data": {"Corefile": DNS_COREFILE},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "sovra-dns", "namespace": DNS_NAMESPACE},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": dict(DNS_LABELS)},
                "template": template,
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "sovra-dns", "namespace": DNS_NAMESPACE},
            "spec": {
                "clusterIP": DNS_SERVER,
                "selector": dict(DNS_LABELS),
                "ports": [
                    {"name": "dns", "port": 53, "protocol": "UDP"},
                    {"name": "dns-tcp", "port": 53, "protocol": "TCP"},
                ],
            },
        },
    ]
    out = run(
        [*ctx, "apply", "-f", "-"],
        inp=json.dumps({"kind": "List", "apiVersion": "v1", "items": objects}),
        timeout=120,
    )
    if out.returncode != 0:
        raise SystemExit(f"resolver stand-in apply failed: {out.stderr[-1000:]}")
    ready = run(
        [*ctx, "-n", DNS_NAMESPACE, "rollout", "status", "deployment/sovra-dns", "--timeout=300s"],
        timeout=330,
    )
    if ready.returncode != 0:
        raise SystemExit(
            f"resolver stand-in not ready: {ready.stdout[-600:]} {ready.stderr[-600:]}"
        )


_DNS_PROBE = """
import socket
for name in NAMES:
    try:
        socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
        print(name + "=answered")
    except socket.gaierror:
        print(name + "=no_answer")
"""


def dns_live() -> None:
    """L21 (FTF-H027-P3c-3a): a pod of the release resolves the cluster's own names and gets no
    answer for a public name; a pod outside the release, on the cluster's default resolver, is
    answered (the fault: the same probe can fail)."""
    own = ["postgres", "mlflow", "openbao", f"temporal.{NAMESPACE}.svc.cluster.local"]
    names = [*own, DNS_PUBLIC_NAME]
    code = f"NAMES = {names!r}\n" + _DNS_PROBE
    out = exec_py("factory-api", code)
    got = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L21",
        f"factory-api: the cluster's own names resolve and {DNS_PUBLIC_NAME} gets no answer",
        got == {**dict.fromkeys(own, "answered"), DNS_PUBLIC_NAME: "no_answer"},
        out[-600:],
    )
    resolv = kube("exec", "deploy/factory-web", "--", "cat", "/etc/resolv.conf").stdout
    servers = [ln.split()[1] for ln in resolv.splitlines() if ln.startswith("nameserver ")]
    live_check(
        "L21",
        "factory-web: the pod's resolver configuration names the provided resolver only",
        servers == [DNS_SERVER],
        resolv[-400:],
    )
    outside = probe_pod("dns-outside-probe", f"NAMES = {[DNS_PUBLIC_NAME]!r}\n" + _DNS_PROBE)
    live_check(
        "L21",
        "a pod outside the release, on the cluster's default resolver, is answered (fault)",
        f"{DNS_PUBLIC_NAME}=answered" in outside,
        outside[-400:],
    )


def start_stub(ca: Path) -> str:
    """Start the identity-provider / gateway stub, its certificate from the proof CA in `ca`;
    return the /32 the chart is installed with."""
    proof_cert(ca, "stub", "sovra-provided-stub", ["DNS:sovra-idp-stub", "DNS:sovra-litellm-stub"])
    out = kube(
        "create",
        "secret",
        "tls",
        STUB_CERT_NAME,
        f"--cert={ca / 'stub.pem'}",
        f"--key={ca / 'stub.key'}",
    )
    if out.returncode != 0:
        raise SystemExit(f"stub secret: {out.stderr[-500:]}")
    out = kube("apply", "-f", "-", inp=STUB_MANIFEST, timeout=120)
    if out.returncode != 0:
        raise SystemExit(f"stub apply failed: {out.stderr[-1000:]}")
    kube("wait", "--for=condition=Ready", f"pod/{STUB}", "--timeout=300s", timeout=330)
    ip = kube("get", "pod", STUB, "-o", "jsonpath={.status.podIP}", timeout=60).stdout.strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip):
        raise SystemExit(f"stub has no IPv4 address: {ip!r}")
    return f"{ip}/32"


UPLOAD_STORE = "sovra-upload-store"
UPLOAD_CA_SECRET = "sovra-upload-ca"
UPLOAD_TLS_SECRET = "sovra-upload-store-tls"
SEAWEEDFS = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))["images"][
    "seaweedfs"
]
# FTF-R008-P2c-U: the organisation's upload store, stood in by ONE SeaweedFS pod outside the
# release, created here and labelled provided-stand-in (the chart never deploys an object store of
# its own). It runs the compact placement's own start script and identity declaration, so it holds
# only sovra-uploads and the two upload identities; its certificate is from a CA made here, given
# to the chart as provided.objectStore.upload.caSecret. A headless Service, so the name resolves to
# the pod's own address (the network the chart is installed with).
UPLOAD_MANIFEST = f"""
apiVersion: v1
kind: Pod
metadata:
  name: {UPLOAD_STORE}
  labels: {{app: {UPLOAD_STORE}, sovra.dev/provision: provided-stand-in}}
spec:
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    seccompProfile: {{type: RuntimeDefault}}
  containers:
    - name: seaweedfs
      image: {SEAWEEDFS}
      imagePullPolicy: IfNotPresent
      command: [/bin/sh, /etc/sovra/start.sh, upload]
      securityContext:
        allowPrivilegeEscalation: false
        capabilities: {{drop: [ALL]}}
      ports: [{{containerPort: 8333}}]
      readinessProbe:
        exec: {{command: [wget, -q, -O, /dev/null, "http://127.0.0.1:8888/buckets/sovra-uploads/"]}}
        periodSeconds: 5
      volumeMounts:
        - {{name: data, mountPath: /data}}
        - {{name: tmp, mountPath: /tmp}}
        - {{name: start, mountPath: /etc/sovra/start.sh, subPath: start.sh, readOnly: true}}
        - {{name: start, mountPath: /etc/sovra/upload-s3-identity.json, subPath: upload-s3-identity.json, readOnly: true}}
        - {{name: tls, mountPath: /etc/sovra/seaweedfs-tls, readOnly: true}}
        - {{name: run-secrets, mountPath: /run/secrets, readOnly: true}}
  volumes:
    - {{name: data, emptyDir: {{}}}}
    - {{name: tmp, emptyDir: {{}}}}
    - {{name: start, configMap: {{name: {UPLOAD_STORE}-start}}}}
    - {{name: tls, secret: {{secretName: {UPLOAD_TLS_SECRET}, defaultMode: 0440}}}}
    - name: run-secrets
      projected:
        defaultMode: 0440
        sources:
          - secret:
              name: {UPLOAD_KEYRING}
              items:
                - {{key: api_access_key, path: sovra_s3_upload_api_access_key}}
                - {{key: api_secret_key, path: sovra_s3_upload_api_secret_key}}
                - {{key: reader_access_key, path: sovra_s3_upload_reader_access_key}}
                - {{key: reader_secret_key, path: sovra_s3_upload_reader_secret_key}}
---
apiVersion: v1
kind: Service
metadata: {{name: {UPLOAD_STORE}, labels: {{sovra.dev/provision: provided-stand-in}}}}
spec:
  clusterIP: None
  selector: {{app: {UPLOAD_STORE}}}
  ports: [{{name: s3-https, port: 8333}}]
"""


def proof_ca(ca: Path) -> None:
    """The proof's own CA in `ca` (ca.pem, ca.key), standing in for the organisation's PKI: it
    signs the upload store's certificate and (FTF-H027-P3c-3b) the identity-provider / gateway
    stand-in's. Its key never leaves the runner's temporary directory."""
    run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:3072",
            "-nodes",
            "-keyout",
            "ca.key",
            "-out",
            "ca.pem",
            "-days",
            "2",
            "-subj",
            "/CN=sovra-upload-proof-ca",
            "-addext",
            "basicConstraints=critical,CA:true",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        ],
        check=True,
        timeout=120,
        cwd=str(ca),
    )


def proof_cert(ca: Path, stem: str, cn: str, sans: list[str]) -> None:
    """A server certificate `<stem>.pem` / `<stem>.key` from the proof CA, for exactly `sans`."""
    (ca / f"{stem}.ext").write_text(
        "basicConstraints=critical,CA:false\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth,clientAuth\n"
        f"subjectAltName={','.join(sans)}\n",
        encoding="utf-8",
    )
    for args in (
        ["req", "-newkey", "rsa:3072", "-nodes", "-keyout", f"{stem}.key"]
        + ["-out", f"{stem}.csr", "-subj", f"/CN={cn}"],
        ["x509", "-req", "-in", f"{stem}.csr", "-CA", "ca.pem", "-CAkey", "ca.key"]
        + ["-CAcreateserial", "-days", "2", "-extfile", f"{stem}.ext", "-out", f"{stem}.pem"],
    ):
        run(["openssl", *args], check=True, timeout=120, cwd=str(ca))


def start_upload_store(ca: Path) -> str:
    """Start the upload store's stand-in, its certificate from the proof CA in `ca`; return the
    /32 the chart is installed with."""
    proof_cert(
        ca,
        "node",
        "sovra-seaweedfs-upload",
        [f"DNS:{UPLOAD_STORE}", "DNS:localhost", "IP:127.0.0.1"],
    )
    for name, files in (
        (UPLOAD_CA_SECRET, [f"ca.crt={ca / 'ca.pem'}"]),
        (
            UPLOAD_TLS_SECRET,
            [
                f"node.pem={ca / 'node.pem'}",
                f"node.key={ca / 'node.key'}",
                f"ca.pem={ca / 'ca.pem'}",
            ],
        ),
    ):
        out = kube("create", "secret", "generic", name, *(f"--from-file={f}" for f in files))
        if out.returncode != 0:
            raise SystemExit(f"upload store secret {name}: {out.stderr[-500:]}")
    out = kube(
        "create",
        "configmap",
        f"{UPLOAD_STORE}-start",
        f"--from-file=start.sh={ROOT / 'infra/internal/seaweedfs/start.sh'}",
        f"--from-file=upload-s3-identity.json={ROOT / 'infra/internal/seaweedfs/upload-s3-identity.json'}",
    )
    if out.returncode != 0:
        raise SystemExit(f"upload store config: {out.stderr[-500:]}")
    out = kube("apply", "-f", "-", inp=UPLOAD_MANIFEST, timeout=120)
    if out.returncode != 0:
        raise SystemExit(f"upload store apply failed: {out.stderr[-1000:]}")
    kube("wait", "--for=condition=Ready", f"pod/{UPLOAD_STORE}", "--timeout=300s", timeout=330)
    ip = kube(
        "get", "pod", UPLOAD_STORE, "-o", "jsonpath={.status.podIP}", timeout=60
    ).stdout.strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip):
        raise SystemExit(f"upload store has no IPv4 address: {ip!r}")
    return f"{ip}/32"


def upload_live(creds: dict[str, dict[str, str]], tag: str) -> None:
    """L19 (FTF-R008-P2c-U): the dataset upload journey (tests/integration/upload_journey.py) in a
    probe pod outside the release -- the browser -- through the API front door and the upload
    store (the stand-in, reached by the API under the boundary's `data` declaration): a real
    resumable upload from the web origin ends as a stored object whose verified sha256 is the
    bytes' own; another origin gets no CORS grant; unsigned verbs, the API identity outside its
    bucket, a write by the reader identity and the Factory's own identity are refused."""
    import uuid

    import upload_journey

    ids = {k: str(uuid.uuid4()) for k in ("org", "workspace", "project", "connection")}
    subject = "upload-journey-" + ids["org"][:8]
    # U-F2 (FTF-R008-P2c-MA): a second organization, its own member and session.
    other = {k: str(uuid.uuid4()) for k in ("org", "workspace", "project", "connection")}
    other_subject = "upload-journey-" + other["org"][:8]
    issuer = CI_VALUES["settings"]["oidc"]["issuer"]
    seeded = kube(
        "exec",
        "-i",
        "statefulset/postgres",
        "--",
        "psql",
        "-U",
        "postgres",
        "-d",
        "factory",
        "-v",
        "ON_ERROR_STOP=1",
        "-At",
        inp=" ".join(
            upload_journey.seed_sql(
                org=tenant["org"],
                workspace=tenant["workspace"],
                project=tenant["project"],
                connection=tenant["connection"],
                issuer=issuer,
                subject=who,
            )
            for tenant, who in ((ids, subject), (other, other_subject))
        ),
        timeout=120,
    )
    live_check(
        "L19",
        "the upload tenant and a second organization are seeded",
        seeded.returncode == 0,
        seeded.stderr[-600:],
    )
    # The API's own trust bundle (public CA certificates only) verifies its front door.
    bundle = kube(
        "exec", "deploy/factory-api", "--", "cat", "/etc/sovra/trust/ca-bundle.crt"
    ).stdout
    up = kube("get", "secret", UPLOAD_CA_SECRET, "-o", "jsonpath={.data.ca\\.crt}").stdout
    upload_ca = base64.b64decode(up).decode() if up else ""
    params = {
        "repo": "/srv/sovra",
        "api": {
            "scheme": "https",
            "host": f"factory-api.{NAMESPACE}.svc.cluster.local",
            "port": 8443,
            "cafile": "/tmp/api-ca.pem",
        },
        "store": {"name": UPLOAD_STORE, "port": 8333, "cafile": "/tmp/upload-ca.pem"},
        "origin": CI_VALUES["settings"]["publicWebOrigin"],
        "other_origin": "https://elsewhere.sovra.invalid",
        "cookie": upload_journey.session_cookie(
            str(ROOT),
            creds["sovra-api"]["session_signing_key"].encode("utf-8"),
            issuer=issuer,
            subject=subject,
        ),
        "org": ids["org"],
        "project": ids["project"],
        "connection": ids["connection"],
        "bucket": "sovra-uploads",
        "api_keys": [
            creds[UPLOAD_KEYRING]["api_access_key"],
            creds[UPLOAD_KEYRING]["api_secret_key"],
        ],
        "reader_keys": [
            creds[UPLOAD_KEYRING]["reader_access_key"],
            creds[UPLOAD_KEYRING]["reader_secret_key"],
        ],
        "factory_keys": [
            creds["sovra-object-store-factory"]["access_key"],
            creds["sovra-object-store-factory"]["secret_key"],
        ],
        "foreign": {
            "org": other["org"],
            "project": other["project"],
            "connection": other["connection"],
            "cookie": upload_journey.session_cookie(
                str(ROOT),
                creds["sovra-api"]["session_signing_key"].encode("utf-8"),
                issuer=issuer,
                subject=other_subject,
            ),
        },
    }
    prelude = (
        f"open('/tmp/api-ca.pem', 'w').write({bundle!r})\n"
        f"open('/tmp/upload-ca.pem', 'w').write({upload_ca!r})\n"
    )
    # The program carries a session cookie and keys: a Secret mounted into the probe, never a
    # command line.
    journey = "journey-program"
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": journey},
        "type": "Opaque",
        "stringData": {"journey.py": upload_journey.program(params, prelude)},
    }
    kube("apply", "-f", "-", inp=json.dumps(secret))
    overrides = {
        "spec": {
            "containers": [
                {
                    "name": "upload-journey",
                    "image": f"{BUILT['factory']}:{tag}",
                    "imagePullPolicy": "Never",
                    "command": ["python3", "/etc/journey/journey.py"],
                    "volumeMounts": [
                        {"name": "journey", "mountPath": "/etc/journey", "readOnly": True},
                        {"name": "tmp", "mountPath": "/tmp"},
                    ],
                }
            ],
            "volumes": [
                {"name": "journey", "secret": {"secretName": journey, "defaultMode": 0o440}},
                {"name": "tmp", "emptyDir": {}},
            ],
            "securityContext": {"fsGroup": 10001},
        }
    }
    try:
        phase, logs = run_to_end(
            "upload-journey",
            [f"--image={BUILT['factory']}:{tag}", f"--overrides={json.dumps(overrides)}"],
        )
    finally:
        kube("delete", "secret", journey, "--ignore-not-found")
    steps = upload_journey.verdict(logs) or {}
    live_check("L19", "the upload journey ran every step", len(steps) >= 30, (phase, logs[-1500:]))
    for name, (ok, detail) in steps.items():
        live_check("L19", name, ok, detail)
    store = kube("get", "pod", UPLOAD_STORE, "-o", "jsonpath={.metadata.labels}").stdout
    live_check(
        "L19",
        "the stand-in upload store is outside the release and labelled provided-stand-in",
        "provided-stand-in" in store and "app.kubernetes.io/instance" not in store,
        store,
    )


# -- L22 (FTF-R008-P2c-MA): a real browser's upload under the shipped CSP ---------------------------

L22_OUTSIDE = "https://sovra-outside.invalid:8333"


def _port_forward(target: str, port: int) -> subprocess.Popen[bytes]:
    """`kubectl port-forward` of `target`'s `port` to the same port on the host's loopback, so the
    browser's origin for it is exactly the deployed one."""
    proc = subprocess.Popen(
        [
            "kubectl",
            "--context",
            f"kind-{CLUSTER}",
            "-n",
            NAMESPACE,
            "port-forward",
            "--address",
            "127.0.0.1",
            target,
            f"{port}:{port}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    import socket

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
            break
        except OSError:
            time.sleep(1)
    return proc


def browser_params(
    web: str, api: str, upload: str, cookie: str, tenant: dict[str, str], body: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The driver's parameters and the verdict's expectations for the placement's three origins:
    every name the page meets (and the outside origin) resolves to the host's loopback."""
    hosts = [urlsplit(u).hostname for u in (web, api, upload, L22_OUTSIDE)]
    name, _, value = cookie.partition("=")
    params = {
        "page_url": f"{web}/dataset-upload?organizationId={tenant['org']}&projectId={tenant['project']}"
        f"&datasetSourceConnectionId={tenant['connection']}",
        "resolver": ", ".join(f"MAP {h} 127.0.0.1" for h in hosts),
        "cookie": {
            "name": name,
            "value": value,
            "domain": urlsplit(api).hostname,
            "secure": urlsplit(api).scheme == "https",
        },
        "body": body,
        "dataset_name": "browser-upload",
        "outside_url": L22_OUTSIDE + "/outside",
    }
    raw = body.encode("utf-8")
    expect = {
        "web_origin": _origin_of(web),
        "api_origin": _origin_of(api),
        "upload_origin": upload,
        "outside_origin": L22_OUTSIDE,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
    }
    return params, expect


def browser_upload_live(creds: dict[str, dict[str, str]]) -> None:
    """L22 (FTF-R008-P2c-MA): headless Chromium on the host loads the real upload page from the web
    front door's own origin (the shipped CSP applies), uploads a file straight to the upload store
    through the API's presigned URLs and finalizes it (verified); no CSP violation on the way. A PUT
    from the same page to an origin outside connect-src is blocked by the CSP. tests/integration/
    browser_upload.py drives the browser; its verdict is pure and self-tested statically."""
    import uuid

    import browser_upload
    import upload_journey

    tenant = {k: str(uuid.uuid4()) for k in ("org", "workspace", "project", "connection")}
    subject = "browser-upload-" + tenant["org"][:8]
    issuer = CI_VALUES["settings"]["oidc"]["issuer"]
    seeded = kube(
        "exec",
        "-i",
        "statefulset/postgres",
        "--",
        "psql",
        "-U",
        "postgres",
        "-d",
        "factory",
        "-v",
        "ON_ERROR_STOP=1",
        "-At",
        inp=upload_journey.seed_sql(
            issuer=issuer, subject=subject, **{k: tenant[k] for k in tenant}
        ),
        timeout=120,
    )
    live_check(
        "L22", "the browser's tenant is seeded", seeded.returncode == 0, seeded.stderr[-600:]
    )
    web = CI_VALUES["settings"]["publicWebOrigin"]
    api = CI_VALUES["settings"]["publicApiUrl"]
    upload = chart_upload_origin(CI_VALUES)
    cookie = upload_journey.session_cookie(
        str(ROOT),
        creds["sovra-api"]["session_signing_key"].encode("utf-8"),
        issuer=issuer,
        subject=subject,
    )
    params, expect = browser_params(
        web, api, upload, cookie, tenant, '{"text": "from the browser", "n": 1}\n'
    )
    forwards = []
    try:
        for target, url in (
            ("svc/factory-web", web),
            ("svc/factory-api", api),
            (f"pod/{UPLOAD_STORE}", upload),
        ):
            forwards.append(_port_forward(target, int(urlsplit(url).port or 443)))
        observed = browser_upload.run_driver(params)
    finally:
        for proc in forwards:
            stop_proc(proc)
    steps = browser_upload.browser_verdict(observed, expect)
    print(f"info L22 the browser's observations: {json.dumps(observed, default=str)[:3000]}")
    live_check("L22", "the browser check ran every step", len(steps) >= 7, sorted(steps))
    for name, (ok, detail) in steps.items():
        live_check("L22", name, ok, detail)


def helm(action: str, tag: str, extra: list[str]) -> None:
    out = run(
        [
            "helm",
            "--kube-context",
            f"kind-{CLUSTER}",
            action,
            RELEASE,
            str(CHART),
            "--namespace",
            NAMESPACE,
            "-f",
            str(VALUES),
            "--set",
            f"images.factory.tag={tag}",
            *(["--set", f"images.factory.digest={FACTORY_DIGEST}"] if FACTORY_DIGEST else []),
            "--set",
            f"images.web.tag={tag}",
            "--set",
            f"images.mlflow.tag={tag}",
            "--set",
            f"images.openbao.tag={tag}",
            *extra,
        ],
        timeout=1200,
    )
    # No `--wait`: OpenBao is NotReady by design until the operator unseals it (README), so the
    # release is waited for workload by workload, everything but OpenBao.
    if out.returncode == 0:
        out = wait_release()
    if out.returncode != 0:
        print(out.stdout[-3000:], out.stderr[-3000:])
        print(kube("get", "pods", "-o", "wide").stdout)
        for pod in kube("get", "pods", "-o", "name").stdout.split():
            logs = kube("logs", pod, "--all-containers", "--tail", "60").stdout
            print(f"--- {pod}\n{logs[-3000:]}")
        raise SystemExit(f"helm {action} failed")


def wait_release() -> subprocess.CompletedProcess[str]:
    """Every Deployment available, every StatefulSet but OpenBao rolled out, every Job complete."""
    steps = [
        ["wait", "--for=condition=Available", "deployment", "--all", "--timeout=900s"],
        *(
            ["rollout", "status", f"statefulset/{name}", "--timeout=900s"]
            for name in ("postgres", "seaweedfs-factory", "seaweedfs-mlflow", "opensearch")
        ),
        [
            "wait",
            "--for=condition=complete",
            "job/factory-migrate",
            "job/factory-buckets",
            "job/upload-bucket",
            "job/mlflow-bucket",
            "job/temporal-schema",
            "--timeout=900s",
        ],
    ]
    out = kube("get", "ns", NAMESPACE)
    for step in steps:
        out = kube(*step, timeout=960)
        if out.returncode != 0:
            break
    return out


def stub_values(net: str, upload_net: str) -> list[str]:
    return [
        "--set",
        f"provided.identityProvider.network={net}",
        "--set",
        f"provided.modelGateway.network={net}",
        # FTF-R008-P2c-U: the API's egress to the upload store is exactly the stand-in's /32.
        "--set",
        f"provided.objectStore.upload.network={upload_net}",
    ]


def install(tag: str, extra: list[str]) -> None:
    helm("install", tag, extra)


def tls_state() -> tuple[dict[str, str], dict[str, str]]:
    """(TLS Secret name -> digest of its data, TLS workload -> its checksum annotation)."""
    secrets = json.loads(kube("get", "secrets", "-o", "json").stdout or "{}").get("items", [])
    digests = {
        x["metadata"]["name"]: hashlib.sha256(
            json.dumps(x.get("data") or {}, sort_keys=True).encode()
        ).hexdigest()
        for x in secrets
        if x["metadata"]["name"].startswith(
            (f"{RELEASE}-tls-", f"{RELEASE}-temporal-tls-", f"{RELEASE}-opensearch-tls-")
        )
    }
    kinds = json.loads(kube("get", "deployments,statefulsets", "-o", "json").stdout or "{}")
    sums = {}
    for w in kinds.get("items", []):
        name = w["metadata"]["labels"].get("app.kubernetes.io/name", "")
        ann = (w["spec"]["template"]["metadata"].get("annotations") or {}).get(
            "sovra.dev/tls-checksum"
        )
        if name in TLS_PODS and ann:
            sums[name] = ann
    return digests, sums


def live(creds: dict[str, dict[str, str]]) -> None:
    # L01
    pods = json.loads(kube("get", "pods", "-o", "json").stdout or "{}").get("items", [])
    nodes: dict[str, set[str]] = {}
    for p in pods:
        name = p["metadata"]["labels"].get("app.kubernetes.io/name", "")
        nodes.setdefault(name, set()).add(p["spec"].get("nodeName", ""))
    live_check(
        "L01",
        "the API's and the web's two replicas run on two different nodes",
        len(nodes.get("factory-api", set())) == 2 and len(nodes.get("factory-web", set())) == 2,
        nodes,
    )
    ca = "/etc/sovra/provided-ca/ca.crt"
    # L02 plaintext refused on every store link (from the API pod, which the policies let through)
    out = exec_py(
        "factory-api",
        f"""
import socket, ssl, urllib.request, urllib.error, os
import psycopg
def plain_pg():
    try:
        psycopg.connect(host='postgres', dbname='factory', user='sovra_app', password=open('/run/secrets/sovra_db_sovra_app').read(), sslmode='disable', connect_timeout=5).close()
        return 'answered'
    except Exception as e:
        return 'refused' if 'no encryption' in str(e) or 'reject' in str(e) else 'error:' + type(e).__name__
def tls_pg():
    try:
        psycopg.connect(host='postgres', dbname='factory', user='sovra_app', password=open('/run/secrets/sovra_db_sovra_app').read(), sslmode='verify-full', sslrootcert='{ca}', connect_timeout=5).close()
        return 'answered'
    except Exception as e:
        return 'error:' + type(e).__name__
def http(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return 'answered:' + str(r.status)
    except urllib.error.HTTPError as e:
        body = e.read()
        return 'refused-400' if e.code == 400 and b'HTTPS' in body else 'http:' + str(e.code)
    except Exception as e:
        return 'refused:' + type(e).__name__
def https(url):
    ctx = ssl.create_default_context(cafile='{ca}')
    try:
        with urllib.request.urlopen(url, timeout=5, context=ctx) as r:
            return 'answered:' + str(r.status)
    except urllib.error.HTTPError as e:
        return 'answered:' + str(e.code)
    except Exception as e:
        return 'error:' + type(e).__name__
print('pg_plain=' + plain_pg()); print('pg_tls=' + tls_pg())
print('s3_plain=' + http('http://seaweedfs-factory:8333/'))
print('s3_tls=' + https('https://seaweedfs-factory:8333/'))
""",
    )
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L02",
        "PostgreSQL without TLS is refused; verify-full is answered",
        lines.get("pg_plain") == "refused" and lines.get("pg_tls") == "answered",
        out,
    )
    live_check(
        "L02",
        "the object store over HTTP is refused; HTTPS is answered",
        lines.get("s3_plain") == "refused-400" and lines.get("s3_tls", "").startswith("answered:"),
        out,
    )
    # The API is a front door: checked from a pod outside the release, as the organisation's
    # ingress reaches it (the API pod's own egress admits only its store links, not itself).
    ca_pem = exec_py("factory-api", f"print(open('{ca}').read())").strip()
    api = probe_pod(
        "api-door-probe",
        f"""
import ssl, urllib.request, urllib.error
open('/tmp/ca.crt', 'w').write({ca_pem!r} + '\\n')
def http(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return 'answered:' + str(r.status)
    except urllib.error.HTTPError as e:
        return 'http:' + str(e.code)
    except Exception as e:
        return 'refused:' + type(e).__name__ + ':' + str(getattr(e, 'reason', e))[:120]
def https(url):
    ctx = ssl.create_default_context(cafile='/tmp/ca.crt')
    try:
        with urllib.request.urlopen(url, timeout=5, context=ctx) as r:
            return 'answered:' + str(r.status)
    except urllib.error.HTTPError as e:
        return 'answered:' + str(e.code)
    except Exception as e:
        return 'error:' + type(e).__name__ + ':' + str(getattr(e, 'reason', e))[:120]
print('api_plain=' + http('http://factory-api:8443/openapi.json'))
print('api_tls=' + https('https://factory-api:8443/openapi.json'))
""",
    )
    api_lines = dict(ln.split("=", 1) for ln in api.splitlines() if "=" in ln)
    live_check(
        "L02",
        "the API over HTTP is refused; HTTPS is answered",
        api_lines.get("api_plain", "").startswith("refused")
        and api_lines.get("api_tls") == "answered:200",
        api,
    )
    web = probe_pod(
        "web-plain-probe",
        f"""
import ssl, urllib.request, urllib.error
open('/tmp/ca.crt', 'w').write({ca_pem!r} + '\\n')
def get(url, ctx=None):
    try:
        with urllib.request.urlopen(url, timeout=5, context=ctx) as r:
            return 'answered:' + str(r.status)
    except urllib.error.HTTPError as e:
        return 'answered:' + str(e.code)
    except Exception as e:
        return 'refused:' + type(e).__name__ + ':' + str(getattr(e, 'reason', e))[:120]
print('web_plain=' + get('http://factory-web:3443/'))
print('web_tls=' + get('https://factory-web:3443/', ssl.create_default_context(cafile='/tmp/ca.crt')))
try:
    with urllib.request.urlopen('https://factory-web:3443/', timeout=5, context=ssl.create_default_context(cafile='/tmp/ca.crt')) as r:
        print('web_csp=' + (r.headers.get('Content-Security-Policy') or ''))
except Exception as e:
    print('web_csp=error ' + type(e).__name__)
""",
    )
    web_lines = dict(ln.split("=", 1) for ln in web.splitlines() if "=" in ln)
    live_check(
        "L02",
        "the web over HTTP is refused; HTTPS with the placement CA is answered",
        web_lines.get("web_plain", "").startswith("refused")
        and web_lines.get("web_tls", "").startswith("answered:"),
        web,
    )
    # L19 (FTF-R008-P2c-U): the deployed web UI lets the browser connect to exactly itself, the API
    # and the upload store's origin, the one the API signs part URLs for (the chart's P15).
    chart_values = yaml.safe_load(VALUES.read_text(encoding="utf-8"))
    live_check(
        "L19",
        "the web UI's connect-src is exactly itself, the API and the upload store's origin",
        connect_src_of(web_lines.get("web_csp", "")) == chart_connect_src(chart_values),
        web_lines.get("web_csp", ""),
    )

    # L03 PostgreSQL contract
    out = exec_py(
        "factory-api",
        f"""
import psycopg
pw = open('/run/secrets/sovra_db_sovra_app').read()
def q(db, sql, user='sovra_app', p=pw):
    try:
        with psycopg.connect(host='postgres', dbname=db, user=user, password=p, sslmode='verify-full', sslrootcert='{ca}', connect_timeout=5) as c:
            return str(c.execute(sql).fetchone()[0])
    except Exception as e:
        return 'refused'
print('own=' + q('factory', 'select current_user'))
print('other=' + q('mlflow', 'select 1'))
print('super=' + q('factory', "select rolsuper::text from pg_roles where rolname = current_user"))
print('bypass=' + q('factory', "select rolbypassrls::text from pg_roles where rolname = current_user"))
print('owns=' + q('factory', "select count(*) from pg_tables where tableowner = current_user"))
print('limit=' + q('factory', "select rolconnlimit from pg_roles where rolname = current_user"))
print('superuser_tcp=' + q('postgres', 'select 1', user='postgres', p='x'))
""",
    )
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L03",
        "sovra_app: its own database only, no superuser or BYPASSRLS, owns no table, limit 40; no superuser over TCP",
        (
            lines.get("own"),
            lines.get("other"),
            lines.get("super"),
            lines.get("bypass"),
            lines.get("owns"),
            lines.get("limit"),
            lines.get("superuser_tcp"),
        )
        == ("sovra_app", "refused", "false", "false", "0", "40", "refused"),
        out,
    )

    # L04 object store contract (factory identity, over HTTPS, from the API pod's network position)
    ak = creds["sovra-object-store-factory"]["access_key"]
    sk = creds["sovra-object-store-factory"]["secret_key"]
    proc = kube(
        "exec",
        "deploy/factory-api",
        "--",
        "env",
        f"AK={ak}",
        f"SK={sk}",
        "python",
        "-c",
        f"""
import os, boto3
from botocore.config import Config
def c(k, s): return boto3.client('s3', endpoint_url='https://seaweedfs-factory:8333', region_name='us-east-1', aws_access_key_id=k, aws_secret_access_key=s, verify='{ca}', config=Config(retries={{'max_attempts': 1}}))
def t(f):
    try:
        f(); return 'ok'
    except Exception as e:
        return getattr(e, 'response', {{}}).get('Error', {{}}).get('Code', type(e).__name__)
print('own=' + t(lambda: c(os.environ['AK'], os.environ['SK']).head_bucket(Bucket='sovra-training')))
print('wrong=' + t(lambda: c(os.environ['AK'], 'wrong-secret').head_bucket(Bucket='sovra-training')))
""",
        timeout=120,
    )
    text = proc.stdout + proc.stderr
    lines = dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln)
    live_check(
        "L04",
        "the factory identity reaches its bucket over HTTPS; a wrong secret is refused",
        lines.get("own") == "ok" and lines.get("wrong") not in ("ok", None),
        text,
    )

    # L05 boundary
    out = exec_py(
        "factory-api",
        """
from packages.security import privacy_boundary as pb
from packages.security.security_profile_enforcement import SecurityProfileEnforcementError
b = pb.runtime_private_boundary()
def kind(surface, url):
    return pb.classify_destination(b, surface, url).destination.kind
print('declared=' + kind('data', 'https://seaweedfs-factory:8333/'))
print('undeclared=' + kind('data', 'https://example.invalid/'))
try:
    pb.boundary_fetch(b, 'data', 'https://example.invalid/', organization_profile='zero_egress', project_profile='zero_egress')
    print('fetch=answered')
except (pb.PrivacyBoundaryError, SecurityProfileEnforcementError) as e:
    # zero_egress: the profile refuses the external route first, the boundary otherwise; both
    # before any socket opens.
    print('fetch=refused:' + e.code)
""",
    )
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L05",
        "under the boundary the object store is internal; an undeclared endpoint is external and refused before any socket",
        lines.get("declared") == "internal"
        and lines.get("undeclared") == "external"
        and lines.get("fetch", "").startswith("refused:"),
        out,
    )

    # L05b (FTF-H027-P3c-2) per-deployment evidence: the collector inside the API pod, with the
    # chart's rendered manifest and the cluster's own resolver. Every surface refuses an
    # undeclared destination with no connection, every declared destination is reached, and
    # the resolver's answer for an undeclared public name is pinned as observed.
    out = exec_py("factory-api", boundary_evidence_probe.EVIDENCE_SCRIPT, timeout=600)
    evidence = boundary_evidence_probe.parse(out)
    print(boundary_evidence_probe.why(out), flush=True)
    head = boundary_evidence_probe.head_commit(ROOT)
    found = boundary_evidence_probe.problems(
        evidence, EVIDENCE_DNS_FORWARDING, head, EVIDENCE_UNREACHED
    )
    live_check(
        "L05",
        "inside the API pod the collected private-boundary evidence is as pinned "
        f"(dns_forwarding_closed observed {EVIDENCE_DNS_FORWARDING!r})",
        not found,
        (found, out[-1500:]),
    )
    # The same judge is RED for an image built with another commit (a cached rebuild of the
    # last layers under its own tag, never loaded into the cluster; removed afterwards).
    fault_tag = f"{BUILT['factory']}:commit-fault"
    built = run(
        [
            "docker",
            "build",
            "-q",
            "--build-arg",
            f"SOVRA_BUILD_COMMIT={boundary_evidence_probe.OTHER_COMMIT}",
            "-f",
            "infra/internal/factory/Dockerfile",
            "-t",
            fault_tag,
            str(ROOT),
        ],
        timeout=2400,
    )
    record = run(
        ["docker", "run", "--rm", "--entrypoint", "cat", fault_tag, "/srv/sovra/BUILD_COMMIT"]
    )
    run(["docker", "rmi", "-f", fault_tag])
    live_check(
        "L05",
        "an image built with another commit is caught: its record is not the checkout's (fault)",
        built.returncode == 0
        and record.stdout == boundary_evidence_probe.OTHER_COMMIT
        and bool(
            boundary_evidence_probe.problems(
                {**evidence, "record": record.stdout},
                EVIDENCE_DNS_FORWARDING,
                head,
                EVIDENCE_UNREACHED,
            )
        )
        and not found,
        (built.returncode, built.stderr[-400:], record.stdout[:80], found),
    )

    # L06 NetworkPolicy enforced: an outside pod cannot reach a store; the API can (L02)
    out = probe_pod(
        "outside-probe",
        "import socket\nfor host, port in (('seaweedfs-factory', 8333), ('postgres', 5432)):\n    try:\n        socket.create_connection((host, port), timeout=5).close()\n        print(host + '=reached')\n    except OSError as e:\n        print(host + '=blocked:' + type(e).__name__)",
    )
    live_check(
        "L06",
        "a pod outside the release reaches neither store (the API does, L02)",
        # a policy drop is a timeout: a DNS failure or a refusal would not show the policy
        "seaweedfs-factory=blocked:TimeoutError" in out and "postgres=blocked:TimeoutError" in out,
        out,
    )

    # L07 the training worker probe job, applied now that the buckets exist
    job = run(
        [
            "helm",
            "template",
            RELEASE,
            str(CHART),
            "--namespace",
            NAMESPACE,
            "-f",
            str(VALUES),
            "--set",
            f"images.factory.tag={os.environ['SOVRA_TAG']}",
            "--set",
            f"images.web.tag={os.environ['SOVRA_TAG']}",
            "--set",
            f"images.mlflow.tag={os.environ['SOVRA_TAG']}",
            "--set",
            f"images.openbao.tag={os.environ['SOVRA_TAG']}",
            "--set",
            "probes.trainingWorker=true",
            "--show-only",
            "templates/worker-probe.yaml",
        ]
    ).stdout
    kube("apply", "-f", "-", inp=job)
    status: dict[str, Any] = {}
    for _ in range(120):
        status = json.loads(
            kube("get", "job/training-worker-probe", "-o", "json").stdout or "{}"
        ).get("status", {})
        if status.get("failed") or status.get("succeeded"):
            break
        time.sleep(5)
    logs = kube("logs", "job/training-worker-probe", timeout=120).stdout
    try:
        report = json.loads(logs.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report = {}
    probes = {p.get("probe"): p.get("status") for p in report.get("probes", [])}
    live_check(
        "L07",
        "training worker: BLOCKED without a GPU, its object store reached over HTTPS under the boundary",
        report.get("status") == "BLOCKED"
        and report.get("code") == "nvidia_smi_not_found"
        and probes.get("object_store") == "passed"
        and status.get("failed"),
        (status, logs[-800:]),
    )

    # L08 refusals at start
    phase, out = run_to_end(
        "api-half-tls",
        [
            f"--image={BUILT['factory']}:{os.environ['SOVRA_TAG']}",
            "--image-pull-policy=Never",
            "--env=SOVRA_FACTORY_ROLE=api",
            "--env=SOVRA_API_TLS_CERT_FILE=/etc/hostname",
        ],
    )
    live_check(
        "L08",
        "the API with a certificate but no key refuses to start",
        phase == "Failed" and "must both name non-empty files" in out,
        f"phase={phase} {out[-800:]}",
    )
    phase, out = run_to_end(
        "api-unreadable-tls",
        [
            f"--image={BUILT['factory']}:{os.environ['SOVRA_TAG']}",
            "--image-pull-policy=Never",
            "--env=SOVRA_FACTORY_ROLE=api",
            "--env=SOVRA_API_TLS_CERT_FILE=/etc/hostname",
            "--env=SOVRA_API_TLS_KEY_FILE=/etc/shadow",
        ],
    )
    live_check(
        "L08",
        "the API with a key file it cannot read refuses to start",
        phase == "Failed" and "must both name non-empty files" in out,
        f"phase={phase} {out[-800:]}",
    )
    phase, out = run_to_end(
        "web-no-tls",
        [
            f"--image={BUILT['web']}:{os.environ['SOVRA_TAG']}",
            "--image-pull-policy=Never",
            "--command",
            "--",
            "node",
            "/srv/sovra/apps/web/server/https.mjs",
        ],
    )
    live_check(
        "L08",
        "the web without its certificate refuses to start",
        phase == "Failed" and "SOVRA_WEB_TLS_CERT_FILE" in out,
        f"phase={phase} {out[-800:]}",
    )


def provided_links() -> None:
    """L09: the API reaches the identity provider and the gateway on their declared ports only."""
    out = exec_py(
        "factory-api",
        """
import socket
from packages.security import privacy_boundary as pb
def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=5).close()
        return 'reached'
    except OSError as e:
        return 'blocked:' + type(e).__name__
b = pb.runtime_private_boundary()
print('idp=' + tcp('sovra-idp-stub', 9443))
print('gateway=' + tcp('sovra-litellm-stub', 4000))
print('idp_other_port=' + tcp('sovra-idp-stub', 9444))
print('idp_declared=' + str(pb.classify_destination(b, 'identity', 'https://sovra-idp-stub:9443/token').endpoint is not None))
print('gateway_declared=' + str(pb.classify_destination(b, 'gateway', 'https://sovra-litellm-stub:4000/v1').endpoint is not None))
""",
    )
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L09",
        "the API reaches the identity provider and the gateway, both declared on the boundary",
        lines.get("idp") == "reached"
        and lines.get("gateway") == "reached"
        and lines.get("idp_declared") == "True"
        and lines.get("gateway_declared") == "True",
        out,
    )
    live_check(
        "L09",
        "the API's egress to that network is its declared port only (another port is dropped)",
        lines.get("idp_other_port") == "blocked:TimeoutError",
        out,
    )


def mlflow_live(creds: dict[str, dict[str, str]]) -> None:
    """L11: the Factory API reaches MLflow over TLS (its trust bundle) through the product's own
    MLflow client as sovra-factory, behind the deployment's gate; the gate refuses an anonymous
    call, an operator route to the Factory and the AI Gateway to the admin."""
    ml = creds["sovra-mlflow"]
    tag = secrets.token_hex(4)
    out = exec_py(
        "factory-api",
        f"""
import base64, ipaddress, json, urllib.error, urllib.request
from packages.integrations.mlflow.client import MlflowClient
from packages.security.url_policy import ConnectionPolicy
policy = ConnectionPolicy(name="mlflow-binding", allowed_schemes=frozenset({{"https"}}), allowed_ports=frozenset({{5443}}), explicit_private_allowlist=(ipaddress.ip_network("10.96.0.0/12"),))
c = MlflowClient("https://mlflow:5443", policy, basic=("sovra-factory", {ml["factory_password"]!r}))
try:
    eid = c.get_or_create_experiment("chart-proof-{tag}")
    rid = c.create_run(eid, run_name="chart-proof", tags={{"proof": "{tag}"}})
    c.ensure_registered_model("chart-proof-{tag}", tags={{}})
    c.create_model_version("chart-proof-{tag}", source="s3://sovra-training/models/{tag}", run_id=rid, tags={{}}, approved_source_prefixes=("s3://sovra-training/models/",))
    print("client=ok")
except Exception as e:
    print("client=error:" + type(e).__name__ + ":" + str(e)[:200])
def call(method, path, user=None, password=None, body=None):
    req = urllib.request.Request("https://mlflow:5443" + path, method=method, data=None if body is None else json.dumps(body).encode(), headers={{"Content-Type": "application/json"}})
    if user:
        req.add_header("Authorization", "Basic " + base64.b64encode((user + ":" + password).encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return str(r.status) + ":" + r.headers.get("x-sovra-gate", "")
    except urllib.error.HTTPError as e:
        return str(e.code) + ":" + e.headers.get("x-sovra-gate", "")
    except Exception as e:
        return "error:" + type(e).__name__
print("anonymous=" + call("GET", "/api/2.0/mlflow/experiments/search?max_results=1"))
print("factory_admin_route=" + call("GET", "/api/2.0/mlflow/experiments/search?max_results=1", "sovra-factory", {ml["factory_password"]!r}))
print("admin_gateway=" + call("POST", "/api/3.0/mlflow/gateway/secrets/create", "sovra-admin", {ml["admin_password"]!r}, {{"secret_name": "x", "secret_value": "y", "provider": "openai"}}))
""",
    )
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L11",
        "the Factory API's MLflow client reaches MLflow over verified TLS as sovra-factory (experiment, run, model, version)",
        lines.get("client") == "ok",
        out,
    )
    live_check(
        "L11",
        "MLflow's gate: anonymous 401, an operator route 403 to the Factory, the AI Gateway 403 to the admin",
        lines.get("anonymous") == "401:unauthenticated"
        and lines.get("factory_admin_route") == "403:denied"
        and lines.get("admin_gateway") == "403:denied",
        out,
    )
    outside = probe_pod(
        "mlflow-outside-probe",
        "import socket\ntry:\n    socket.create_connection(('mlflow', 5443), timeout=5).close()\n    print('mlflow=reached')\nexcept OSError as e:\n    print('mlflow=blocked:' + type(e).__name__)",
    )
    live_check(
        "L11",
        "a pod outside the release cannot reach MLflow (policy timeout)",
        "mlflow=blocked:TimeoutError" in outside,
        outside,
    )


BAO_ENV = [
    "env",
    "BAO_ADDR=https://127.0.0.1:8200",
    "BAO_CACERT=/etc/sovra/placement-ca/ca.crt",
    "BAO_TLS_SERVER_NAME=openbao",
]
OPENBAO_HEALTH = """
import ssl, sys, urllib.error, urllib.request
ctx = ssl.create_default_context(cafile="/etc/sovra/placement-ca/ca.crt")
ctx.check_hostname = False
try:
    urllib.request.urlopen("https://127.0.0.1:8200/v1/sys/health", timeout=3, context=ctx)
    print("health=200")
except urllib.error.HTTPError as e:
    print("health=%d" % e.code)
"""


def bao(
    *args: str, token: str | None = None, inp: str | None = None
) -> subprocess.CompletedProcess[str]:
    """The operator's path: the bao CLI inside the OpenBao pod, against its own loopback. A token
    reaches it on stdin (its first line, read by the shell into BAO_TOKEN), never on a command
    line; the rest of stdin is bao's own (for a `key=-` value)."""
    script = (
        'if [ "$1" = token ]; then IFS= read -r BAO_TOKEN; export BAO_TOKEN; fi; shift; exec "$@"'
    )
    stdin = (token + "\n" if token else "") + (inp or "")
    return kube(
        "exec",
        "-i",
        "openbao-0",
        "--",
        "sh",
        "-c",
        script,
        "sh",
        "token" if token else "none",
        *BAO_ENV,
        "bao",
        *args,
        inp=stdin,
        timeout=180,
    )


UNSEAL = """
import json, os, ssl, urllib.request
ctx = ssl.create_default_context(cafile=os.environ["BAO_CACERT"])
ctx.check_hostname = False
req = urllib.request.Request("https://127.0.0.1:8200/v1/sys/unseal", data=json.dumps({"key": os.environ["SOVRA_UNSEAL_KEY"]}).encode(), method="PUT")
print("sealed=" + str(json.load(urllib.request.urlopen(req, context=ctx, timeout=10))["sealed"]).lower())
"""


def unseal(key: str) -> str:
    """The operator's unseal, inside the OpenBao pod through its HTTP API: the key reaches it on
    stdin (read by the shell into the environment), never on a command line (`bao operator
    unseal` takes it only as an argument or from a terminal)."""
    out = kube(
        "exec",
        "-i",
        "openbao-0",
        "--",
        "sh",
        "-c",
        'IFS= read -r SOVRA_UNSEAL_KEY; export SOVRA_UNSEAL_KEY; exec "$@"',
        "sh",
        "env",
        "BAO_CACERT=/etc/sovra/placement-ca/ca.crt",
        "python3",
        "-c",
        UNSEAL,
        inp=key + "\n",
    )
    return out.stdout + out.stderr


def openbao_ready() -> str:
    return kube(
        "get", "pod", "openbao-0", "-o", "jsonpath={.status.conditions[?(@.type=='Ready')].status}"
    ).stdout.strip()


def resolve_in_api(ref: str, expect: str = "", token: str = "") -> str:
    """The product's own resolution, inside the API pod: the function the LiteLLM connection
    routes call (_resolve_inference_key), with the routes' own configuration from the pod's
    environment (_default_secret_manager_config). Prints the typed state and whether the value
    is `expect`, and the resolver's fixed, content-free detail; never the value. With `token`,
    the routes' configuration is read with that token in place of the pod's (none is mounted
    before the operator creates the token Secret)."""
    override = f"os.environ['SOVRA_OPENBAO_TOKEN'] = {token!r}\n" if token else ""
    return exec_py(
        "factory-api",
        f"import os\nos.environ['PROBE_EXPECT'] = {expect!r}\n"
        + override
        + _RESOLVE_CODE.format(ref=ref),
    )


def openbao_live() -> tuple[str | None, str | None]:
    """L12: OpenBao starts uninitialised and stays NotReady; secret-needing calls are refused with
    their typed state; the operator's init and unseal (inside the pod) and a scoped policy token
    make them work; a restart reseals it and they are refused again until it is unsealed. The
    API's token reads only its own paths and no sys endpoint; nothing outside the release reaches
    8200; the Factory code never calls sys/init."""
    ref = "openbao://secret/sovra/chart-proof/value"
    health = kube("exec", "openbao-0", "--", "python3", "-c", OPENBAO_HEALTH).stdout
    first = resolve_in_api(ref)
    # Before the operator's token Secret exists the call is refused as not configured; with a
    # token configured, the uninitialised OpenBao itself refuses it (the request fails).
    tokened = resolve_in_api(ref, token="uninitialised-probe")
    live_check(
        "L12",
        "uninitialised: OpenBao NotReady (sys/health 501), a secret-needing call refused with its typed state (no token yet: not configured; a token: the request fails)",
        "health=501" in health
        and openbao_ready() == "False"
        and "state=secret_backend_error" in first
        and "detail=secret backend is not configured in this environment" in first
        and "state=secret_backend_error" in tokened
        and "detail=secret backend request failed" in tokened,
        health + first + tokened,
    )
    init = bao("operator", "init", "-key-shares=1", "-key-threshold=1", "-format=json")
    try:
        material = json.loads(init.stdout)
        unseal_key, root = material["unseal_keys_b64"][0], material["root_token"]
    except (ValueError, KeyError, IndexError):
        live_check(
            "L12", "the operator initialises OpenBao from inside its pod", False, init.stderr[-500:]
        )
        return None, None
    unseal(unseal_key)
    kube("wait", "--for=condition=Ready", "pod/openbao-0", "--timeout=180s", timeout=200)
    secret_value = secrets.token_hex(16)
    bao("secrets", "enable", "-path=secret", "kv-v2", token=root)
    bao("kv", "put", "secret/sovra/chart-proof", "value=-", token=root, inp=secret_value)
    bao("kv", "put", "secret/other/chart-proof", "value=not-for-the-api", token=root)
    policy = (
        'path "secret/data/sovra/*" { capabilities = ["read"] }\n'
        'path "secret/metadata/sovra/*" { capabilities = ["read"] }\n'
    )
    bao("policy", "write", "sovra-api", "-", token=root, inp=policy)
    created = bao(
        "token", "create", "-policy=sovra-api", "-no-default-policy", "-format=json", token=root
    )
    api_token = json.loads(created.stdout or "{}").get("auth", {}).get("client_token", "")
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "sovra-openbao-api-token"},
        "type": "Opaque",
        "stringData": {"token": api_token},
    }
    kube("apply", "-f", "-", inp=json.dumps(manifest))
    kube("rollout", "restart", "deploy/factory-api", timeout=60)
    kube("rollout", "status", "deploy/factory-api", "--timeout=300s", timeout=330)
    ok = resolve_in_api(ref, secret_value)
    other = resolve_in_api("openbao://secret/other/chart-proof/value")
    sys_call = exec_py(
        "factory-api",
        """
import os, urllib.error, urllib.request
req = urllib.request.Request("https://openbao:8200/v1/sys/policies/acl", headers={"X-Vault-Token": os.environ["SOVRA_OPENBAO_TOKEN"]})
try:
    urllib.request.urlopen(req, timeout=5)
    print("sys=200")
except urllib.error.HTTPError as e:
    print("sys=%d" % e.code)
""",
    )
    live_check(
        "L12",
        "after the operator's init, unseal and a scoped token: the call resolves the secret",
        "state=ok" in ok and "match=True" in ok,
        ok,
    )
    live_check(
        "L12",
        "the API's token is scoped: another path is denied, a sys endpoint is 403",
        "state=secret_access_denied" in other and "sys=403" in sys_call,
        other + sys_call,
    )
    kube("delete", "pod", "openbao-0", "--wait=true", timeout=180)
    for _ in range(60):
        if (
            kube("get", "pod", "openbao-0", "-o", "jsonpath={.status.phase}").stdout.strip()
            == "Running"
        ):
            break
        time.sleep(2)
    time.sleep(10)
    health = kube("exec", "openbao-0", "--", "python3", "-c", OPENBAO_HEALTH).stdout
    sealed = resolve_in_api(ref)
    live_check(
        "L12",
        "after an OpenBao restart: sealed (sys/health 503), NotReady, the call refused with its typed state",
        "health=503" in health
        and openbao_ready() == "False"
        and "state=secret_backend_error" in sealed
        and "detail=secret backend request failed" in sealed,
        health + sealed,
    )
    unseal(unseal_key)
    kube("wait", "--for=condition=Ready", "pod/openbao-0", "--timeout=180s", timeout=200)
    again = resolve_in_api(ref, secret_value)
    live_check(
        "L12",
        "unsealed again: the call resolves the secret",
        "state=ok" in again and "match=True" in again,
        again,
    )
    # FTF-H027-P3c-2: with OpenBao serving, the collector's `secrets` check reaches it (at L05 it
    # is pinned unreached: uninitialised, no endpoint behind the Service).
    routed = exec_py("factory-api", SECRETS_ROUTED)
    live_check(
        "L12",
        "unsealed: the evidence collector's secrets_routed check reaches OpenBao from the API pod",
        'SECRETS_ROUTED=["1/1", {"openbao": "reached"}]' in routed,
        routed[-600:],
    )
    outside = probe_pod(
        "openbao-outside-probe",
        "import socket\ntry:\n    socket.create_connection(('openbao', 8200), timeout=5).close()\n    print('openbao=reached')\nexcept OSError as e:\n    print('openbao=blocked:' + type(e).__name__)",
    )
    live_check(
        "L12",
        "a pod outside the release cannot reach OpenBao's port (policy timeout)",
        "openbao=blocked:TimeoutError" in outside,
        outside,
    )
    return root, unseal_key


# Temporal roles for L15: (role, permissions claim, token ttl).
TEMPORAL_ROLES = (
    ("sovra-write", "sovra:write", "10m"),
    ("sovra-read", "sovra:read", "10m"),
    ("other-write", "other:write", "10m"),
    ("system-admin", "temporal-system:admin", "10m"),
    ("expired", "sovra:write", "5s"),
    ("no-perms", "", "10m"),
)


def forged_token() -> str:
    """A JWT in OpenBao's shape (RS256, a `permissions` claim for sovra:write, unexpired) signed by
    a key OpenBao never issued: Temporal must refuse it."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    head = b64(json.dumps({"alg": "RS256", "kid": secrets.token_hex(8)}).encode())
    body = b64(
        json.dumps(
            {
                "iss": "https://openbao:8200/v1/identity/oidc",
                "sub": "forged",
                "aud": "forged",
                "iat": now,
                "exp": now + 600,
                "permissions": ["sovra:write"],
            }
        ).encode()
    )
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{b64(sig)}"


def sealed_refused(out: str) -> bool:
    """L15's sealed probe: no answer (sealed=0) AND the CLI's last line is Temporal's refusal."""
    last = next(
        (ln.split("=", 1)[1] for ln in out.splitlines() if ln.startswith("sealed_last=")), ""
    )
    return "sealed=0" in out.splitlines() and "unauthorized" in last.lower()


def minted_token(result: subprocess.CompletedProcess[str]) -> str | None:
    """FTF-R008-P2a-F1-A4: the token an OpenBao `read -field=token` minted, or None when the read
    failed (non-zero exit) or printed no JWT -- never an error text or an empty token passed on."""
    token = result.stdout.strip()
    return token if result.returncode == 0 and token.count(".") == 2 else None


def bounded_poll(
    probe: Callable[[], str],
    done: Callable[[str], bool],
    first_wait: float = 60,
    tries: int = 3,
    gap: float = 20,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """L15's wait past a key refresh: `first_wait` seconds, then at most `tries` probes `gap`
    seconds apart, stopping at the first whose output is `done`; the last output either way."""
    sleep(first_wait)
    out = ""
    for attempt in range(tries):
        if attempt:
            sleep(gap)
        out = probe()
        if done(out):
            break
    return out


def _scripted_probe(answers: Any, seen: list[str]) -> str:
    seen.append(next(answers))
    return seen[-1]


def bounded_poll_selftest() -> int:
    """Static: the poll stops at the first expected answer, gives up after its tries, and never
    waits past first_wait + (tries - 1) * gap."""
    missed = 0
    for label, answers, want_calls, want_wait, want_out in (
        ("the first probe answers", ["ok"], 1, 60, "ok"),
        ("the second probe answers", ["no", "ok", "ok"], 2, 80, "ok"),
        (
            "no probe answers: three tries, then the last output",
            ["no", "no", "no", "ok"],
            3,
            100,
            "no",
        ),
    ):
        waited: list[float] = []
        seen: list[str] = []
        probe = functools.partial(_scripted_probe, iter(answers), seen)
        out = bounded_poll(probe, lambda o: o == "ok", sleep=waited.append)
        ok = len(seen) == want_calls and sum(waited) == want_wait and out == want_out
        print(f"{'ok  ' if ok else 'FAIL'} L15 bounded poll: {label}")
        missed += 0 if ok else 1
    for label, out, want in (
        (
            "sealed: no answer and Temporal's refusal",
            "sealed=0\nsealed_last=Error: Request unauthorized.",
            True,
        ),
        (
            "fault 'sealed=0 from a failed connection, not a refusal' -> RED",
            "sealed=0\nsealed_last=Error: failed reaching server",
            False,
        ),
        ("fault 'the token still answered' -> RED", "sealed=1\nsealed_last=unauthorized", False),
    ):
        ok = sealed_refused(out) is want
        print(f"{'ok  ' if ok else 'FAIL'} L15 sealed predicate: {label}")
        missed += 0 if ok else 1
    jwt = "aaa.bbb.ccc"
    for label, rc, stdout, expected in (
        ("a minted token is used", 0, jwt + "\n", jwt),
        (
            "fault 'the read failed (exit 2) but printed a token-shaped line' -> refused",
            2,
            jwt,
            None,
        ),
        ("fault 'the read exited 0 with nothing' -> refused", 0, "", None),
        ("fault 'the read exited 0 with an error text' -> refused", 0, "permission denied", None),
        ("fault 'a token with one dot' -> refused", 0, "aaa.bbb", None),
        ("fault 'a token with three dots' -> refused", 0, "aaa.bbb.ccc.ddd", None),
    ):
        got = minted_token(subprocess.CompletedProcess([], rc, stdout, ""))
        ok = got == expected
        print(f"{'ok  ' if ok else 'FAIL'} L15 seal token (P2a-F1-A4): {label}")
        missed += 0 if ok else 1
    return missed


def temporal_auth_live(root: str | None, unseal_key: str | None) -> None:
    """L15 (FTF-R008-P2b, Control-plane ruling D2(a)): the operator's README steps in OpenBao (an
    OIDC key, one role per caller and role, an entity that reads tokens), then Temporal's frontend,
    reached with the API's client certificate, refuses a call with no token, an expired token, a
    token for another namespace and a read token starting a workflow, and accepts a write token."""
    if not root:
        live_check("L15", "OpenBao was initialised (L12) to issue Temporal tokens", False)
        return
    steps = [
        bao(
            "write",
            "identity/oidc/key/temporal",
            "allowed_client_ids=*",
            "rotation_period=24h",
            "verification_ttl=24h",
            token=root,
        ),
        *(
            bao(
                "write",
                f"identity/oidc/role/temporal-{name}",
                "key=temporal",
                f"ttl={ttl}",
                "template="
                + json.dumps({"permissions": [perm]} if perm else {"group": "no-permissions"}),
                token=root,
            )
            for name, perm, ttl in TEMPORAL_ROLES
        ),
        # A second key and a role on it (README "Temporal": OpenBao's key set covers every key a
        # role uses, so a role on ANY key whose template emits `permissions` is accepted).
        bao(
            "write",
            "identity/oidc/key/other-app",
            "allowed_client_ids=*",
            "rotation_period=24h",
            "verification_ttl=24h",
            token=root,
        ),
        bao(
            "write",
            "identity/oidc/role/temporal-otherkey",
            "key=other-app",
            "ttl=10m",
            "template=" + json.dumps({"permissions": ["sovra:read"]}),
            token=root,
        ),
        bao("auth", "enable", "userpass", token=root),
        bao(
            "policy",
            "write",
            "temporal-mint",
            "-",
            token=root,
            inp='path "identity/oidc/token/temporal-*" { capabilities = ["read"] }',
        ),
    ]
    # F1g: the `temporal` key is dedicated to Temporal's roles: its allowed client IDs are exactly
    # theirs (README step 2), so a role on that key that is not one of them mints nothing.
    client_ids = []
    for name, _, _ in TEMPORAL_ROLES:
        cid = bao("read", "-field=client_id", f"identity/oidc/role/temporal-{name}", token=root)
        steps.append(cid)
        client_ids.append(cid.stdout.strip())
    steps.append(
        bao(
            "write",
            "identity/oidc/key/temporal",
            "allowed_client_ids=" + ",".join(client_ids),
            "rotation_period=24h",
            "verification_ttl=24h",
            token=root,
        )
    )
    steps.append(
        bao(
            "write",
            "identity/oidc/role/temporal-intruder",
            "key=temporal",
            "ttl=10m",
            "template=" + json.dumps({"permissions": ["sovra:admin"]}),
            token=root,
        )
    )
    minter_pw = "Aa1-" + secrets.token_hex(12)
    steps.append(
        # Every password reaches bao on stdin (`password=-`), never on its command line.
        bao(
            "write",
            "auth/userpass/users/minter",
            "password=-",
            "policies=temporal-mint",
            token=root,
            inp=minter_pw,
        )
    )
    login = bao("write", "-field=token", "auth/userpass/login/minter", "password=-", inp=minter_pw)
    tokens = {}
    for name in [n for n, _, _ in TEMPORAL_ROLES] + ["otherkey"]:
        minted = bao(
            "read",
            "-field=token",
            f"identity/oidc/token/temporal-{name}",
            token=login.stdout.strip(),
        )
        tokens[name] = minted_token(minted) or ""  # a failed read is no token (P2a-F1-A4)
    intruder = bao(
        "read", "-field=token", "identity/oidc/token/temporal-intruder", token=login.stdout.strip()
    )
    failed = [x.stderr[-300:] for x in [*steps, login] if x.returncode != 0]
    print(
        f"info L15 OpenBao on a role outside the key's client IDs: {intruder.stderr.strip()[-300:]}"
    )
    live_check(
        "L15",
        "the `temporal` key is dedicated: a role on it outside its allowed client IDs mints no token",
        intruder.returncode != 0 and intruder.stdout.count(".") != 2 and all(c for c in client_ids),
        {"intruder": (intruder.stdout + intruder.stderr)[-300:], "client_ids": len(client_ids)},
    )
    live_check(
        "L15",
        "the operator's steps in OpenBao: an OIDC key, a role per caller and role, an entity that reads Temporal tokens",
        not failed and all(t.count(".") == 2 for t in tokens.values()),
        failed,
    )
    tokens["forged"] = forged_token()
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "temporal-proof-tokens"},
        "type": "Opaque",
        "stringData": tokens,
    }
    kube("apply", "-f", "-", inp=json.dumps(manifest))
    # Temporal refreshes the issuer's keys every minute: wait past one refresh (and the 5s token).
    time.sleep(75)
    script = (
        'C="--address temporal:7233 --tls-server-name temporal --tls-ca-path /f/ca.crt'
        ' --tls-cert-path /f/tls.crt --tls-key-path /f/tls.key"; '
        # Each token reaches the CLI in an environment file (written by the shell builtin printf,
        # read with --env-file), never on its command line.
        't() { tok=$1; shift; printf "env:\\n  default:\\n    api-key: %s\\n" "$(cat /t/$tok)" > /tmp/e;'
        ' temporal "$@" $C --env-file /tmp/e 2>&1; rm -f /tmp/e; }; '
        'echo "create=$(t system-admin operator namespace create sovra | tail -n 1)"; sleep 15; '
        'echo "notoken=$(temporal operator namespace describe sovra $C 2>&1 | tail -n 1)"; '
        'echo "expired=$(t expired operator namespace describe sovra | tail -n 1)"; '
        'echo "other=$(t other-write operator namespace describe sovra | tail -n 1)"; '
        'echo "read_describe=$(t sovra-read operator namespace describe sovra | grep -c NamespaceInfo.Name)"; '
        'echo "read_start=$(t sovra-read workflow start --namespace sovra --type proof --task-queue proof --workflow-id proof-read | tail -n 1)"; '
        'echo "write_start=$(t sovra-write workflow start --namespace sovra --type proof --task-queue proof --workflow-id proof-write | grep -c "Running execution")"; '
        'echo "forged=$(t forged operator namespace describe sovra | tail -n 1)"; '
        'echo "noperms=$(t no-perms operator namespace describe sovra | tail -n 1)"; '
        'echo "otherkey=$(t otherkey operator namespace describe sovra | grep -c NamespaceInfo.Name)"; '
        # A valid write token with no client certificate, and with Temporal's own (server-CA)
        # certificate as the client's: both refused at the TLS layer.
        'N="--address temporal:7233 --tls-server-name temporal --tls-ca-path /f/ca.crt"; '
        'u() { printf "env:\\n  default:\\n    api-key: %s\\n" "$(cat /t/sovra-write)" > /tmp/e;'
        ' temporal operator namespace describe sovra $N "$@" --env-file /tmp/e 2>&1 | tail -n 1; rm -f /tmp/e; }; '
        'echo "nocert=$(u)"; '
        'echo "servercert=$(u --tls-cert-path /s/tls.crt --tls-key-path /s/tls.key)"'
    )
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    out = secret_probe_as_api(
        "temporal-auth-probe",
        values["images"]["temporalAdminTools"],
        ["sh", "-c", script],
        {
            f"{RELEASE}-temporal-tls-factory-api": "/f",
            f"{RELEASE}-temporal-tls-server": "/s",
            "temporal-proof-tokens": "/t",
        },
    )
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L15",
        "an admin token registers the namespace `sovra`",
        "successfully registered" in lines.get("create", ""),
        out,
    )
    live_check(
        "L15",
        "Temporal refuses a call with no token, an expired token and a token for another namespace",
        all("unauthorized" in lines.get(k, "").lower() for k in ("notoken", "expired", "other")),
        out,
    )
    live_check(
        "L15",
        "a read token describes the namespace but cannot start a workflow; a write token starts one",
        lines.get("read_describe") == "1"
        and "unauthorized" in lines.get("read_start", "").lower()
        and lines.get("write_start") == "1",
        out,
    )
    live_check(
        "L15",
        "Temporal refuses a token signed by a key OpenBao did not issue, and OpenBao's token with no `permissions` claim",
        all("unauthorized" in lines.get(k, "").lower() for k in ("forged", "noperms")),
        out,
    )
    live_check(
        "L15",
        "documented limit: a token from a role on ANOTHER OpenBao key with a `permissions` claim is accepted (OpenBao publishes every role's key), so role and key creation must stay with the operator",
        lines.get("otherkey") == "1",
        out,
    )
    live_check(
        "L15",
        "mutual TLS stays required: a valid write token without the API's client certificate, or with Temporal's own server-CA certificate, is refused",
        all("failed reaching server" in lines.get(k, "") for k in ("nocert", "servercert")),
        out,
    )
    # The internal frontend (7236) is for Temporal's own services: no other pod reaches it.
    inner = exec_py(
        "factory-api",
        "import socket\ntry:\n    socket.create_connection(('temporal', 7236), timeout=5).close()\n    print('internal=reached')\nexcept OSError as e:\n    print('internal=blocked:' + type(e).__name__)",
    )
    live_check(
        "L15",
        "Temporal's internal frontend is not reachable from another pod (policy timeout from the API)",
        "internal=blocked:TimeoutError" in inner,
        inner,
    )
    pods = json.loads(
        kube(
            "get",
            "pods",
            "-l",
            f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name=temporal",
            "-o",
            "json",
        ).stdout
        or "{}"
    ).get("items", [])
    status = (pods[0]["status"].get("containerStatuses") or [{}])[0] if pods else {}
    restarts = int(status.get("restartCount", -1))
    ended = (status.get("lastState") or {}).get("terminated") or {}
    schema = json.loads(kube("get", "job", "temporal-schema", "-o", "json").stdout or "{}")
    schema_done = (schema.get("status") or {}).get("completionTime", "")
    previous = ""
    if restarts > 0:
        name = pods[0]["metadata"]["name"]
        previous = kube("logs", name, "--previous", "--tail=15", timeout=120).stdout
    log = kube("logs", "deploy/temporal", "--tail=-1", timeout=120).stdout
    worker_errors = [
        ln for ln in log.splitlines() if '"service":"worker"' in ln and '"level":"error"' in ln
    ]
    # The server waits for its schema (its schema-wait init container), so it never restarts;
    # a restart's reason, the earlier container's last log lines and the schema Job's completion
    # are shown for a failing run.
    if restarts:
        print(f"info L15 Temporal restarted {restarts}x: {ended} schema done {schema_done}")
        print("info L15 earlier container's last log lines:", previous.splitlines()[-5:])
    live_check(
        "L15",
        "with the authorizer on, Temporal's system worker runs with no restart and no error in its log",
        restarts == 0 and not worker_errors,
        {
            "restarts": restarts,
            "last_exit": {k: ended.get(k) for k in ("exitCode", "reason", "finishedAt")},
            "schema_completed": schema_done,
            "previous_log": previous.splitlines()[-5:],
            "worker_errors": worker_errors[:3],
        },
    )
    # A seal and Temporal's keys (README, "Limits"). Temporal refetches the issuer's keys every
    # minute (start.sh) and, as pinned (1.24.2, common/authorization/default_token_key_provider.go),
    # does not check the HTTP status: a sealed OpenBao's 503 error body decodes as an empty key
    # set and replaces the keys it held. So once one refresh has run against the seal, every
    # token is refused, one issued before the seal included (fail closed, Law 17); after the
    # unseal and one refresh the same token is accepted again. The proof waits past a refresh on
    # each side, so it does not depend on where the seal falls in Temporal's refresh cycle, and
    # it uses a token minted just before, so the token's own 10m lifetime never decides it.
    fresh = bao(
        "read",
        "-field=token",
        "identity/oidc/token/temporal-sovra-write",
        token=login.stdout.strip(),
    )
    seal_token = minted_token(fresh)
    live_check(
        "L15",
        "a write token was minted just before the seal (the read exited 0 and printed a JWT)",
        seal_token is not None,
        {"exit": fresh.returncode, "stderr": fresh.stderr.strip()[-300:]},
    )
    if seal_token is None:  # the seal proof needs a real token; with none it would prove nothing
        kube("delete", "secret", "temporal-proof-tokens", "--ignore-not-found")
        return
    kube(
        "apply",
        "-f",
        "-",
        inp=json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "temporal-seal-token"},
                "type": "Opaque",
                "stringData": {"sovra-write": seal_token},
            }
        ),
    )

    def describe(tag: str) -> str:
        # The token reaches the CLI in an environment file, never on its command line; the
        # count of answers and the CLI's last line (its refusal, when refused) are printed.
        return secret_probe_as_api(
            f"temporal-seal-{tag}",
            values["images"]["temporalAdminTools"],
            [
                "sh",
                "-c",
                'printf "env:\\n  default:\\n    api-key: %s\\n" "$(cat /t/sovra-write)" > /tmp/e; '
                "temporal operator namespace describe sovra --address temporal:7233"
                " --tls-server-name temporal --tls-ca-path /f/ca.crt --tls-cert-path /f/tls.crt"
                " --tls-key-path /f/tls.key --env-file /tmp/e > /tmp/o 2>&1; rm -f /tmp/e; "
                f'echo "{tag}=$(grep -c NamespaceInfo.Name /tmp/o)"; '
                f'echo "{tag}_last=$(tail -n 1 /tmp/o)"',
            ],
            {f"{RELEASE}-temporal-tls-factory-api": "/f", "temporal-seal-token": "/t"},
        )

    # Precondition: the fresh token is accepted while OpenBao is unsealed (Temporal holds the key).
    before = describe("before")
    bao("operator", "seal", token=root)
    # Past one refresh (1m) against the seal: probed until refused (bounded).
    sealed = bounded_poll(lambda: describe("sealed"), sealed_refused)
    health = kube("exec", "openbao-0", "--", "python3", "-c", OPENBAO_HEALTH).stdout
    unsealed = unseal(unseal_key) if unseal_key else "no unseal key"
    # Past one refresh after the unseal: probed until accepted (bounded).
    after = bounded_poll(lambda: describe("after"), lambda out: "after=1" in out)
    kube("delete", "secret", "temporal-proof-tokens", "temporal-seal-token", "--ignore-not-found")
    live_check(
        "L15",
        "precondition: a write token minted just before the seal is accepted while OpenBao is unsealed",
        "before=1" in before,
        before,
    )
    live_check(
        "L15",
        "OpenBao sealed (sys/health 503) past one key refresh: Temporal refuses that token, issued before the seal (fail closed: the sealed issuer's error body empties its keys)",
        "health=503" in health and sealed_refused(sealed),
        health + sealed,
    )
    live_check(
        "L15",
        "unsealed again, past one key refresh: the same token is accepted",
        bool(unseal_key) and "after=1" in after,
        {"unseal": unsealed[-300:], "probe": after},
    )


def opensearch_fail_closed() -> None:
    """L16 (FTF-R008-P2b): until the security-admin container has applied the configuration, the
    node refuses every request, the admin's included. A copy of the OpenSearch pod without that
    container (never Ready, its volume an empty directory) answers 503 to both users."""
    obj = json.loads(kube("get", "statefulset", "opensearch", "-o", "json").stdout or "{}")
    tmpl = obj["spec"]["template"]
    spec = tmpl["spec"]
    node = next(c for c in spec["containers"] if c["name"] == "opensearch")
    node["readinessProbe"] = {"exec": {"command": ["false"]}, "periodSeconds": 60}
    # Its security admin is kept, but given the node's certificate (not an admin DN), so every
    # apply fails: the node must stay closed and the container never Ready (13:28Z (4)).
    for v in spec["volumes"]:
        if v["name"] == "opensearch-admin":
            v["secret"]["secretName"] = f"{RELEASE}-opensearch-tls-node"
    spec["volumes"].append({"name": "data", "emptyDir": {}})
    node = node_of(tmpl["metadata"]["labels"])
    if node:
        spec["nodeName"] = node
    pod = "opensearch-unapplied"
    labels = {**tmpl["metadata"]["labels"], "sovra.dev/probe": "unapplied"}
    manifest = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod, "labels": labels},
        "spec": spec,
    }
    kube("delete", "pod", pod, "--ignore-not-found", "--wait=true", timeout=120)
    kube("apply", "-f", "-", inp=json.dumps(manifest))
    probe = (
        "for u in argilla admin; do f=/run/secrets/sovra_opensearch_$u; "
        'c=$(printf \'user = "%s:%s"\\n\' "$u" "$(cat $f)" | curl -s -o /dev/null -w "%{http_code}" -K - '
        "--cacert /usr/share/opensearch/config/sovra-ca/ca.crt https://opensearch:9200/_cluster/health); "
        'echo "$u=$c"; done'
    )
    out = ""
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        res = kube("exec", pod, "-c", "opensearch", "--", "sh", "-c", probe)
        out = res.stdout + res.stderr
        if "argilla=503" in out or "argilla=200" in out or "argilla=401" in out:
            break
        time.sleep(5)
    # The failing apply: wait until the security admin has run and failed at least once.
    admin_state = ""
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        admin_state = kube(
            "get",
            "pod",
            pod,
            "-o",
            'jsonpath={range .status.containerStatuses[?(@.name=="security-admin")]}'
            "{.ready}:{.restartCount}{end}",
        ).stdout.strip()
        if admin_state and admin_state.split(":")[-1] not in ("", "0"):
            break
        time.sleep(5)
    admin_log = kube("logs", pod, "-c", "security-admin", "--previous", "--tail=5").stdout
    again = kube("exec", pod, "-c", "opensearch", "--", "sh", "-c", probe)
    after = again.stdout + again.stderr
    kube("delete", "pod", pod, "--ignore-not-found", "--wait=false")
    live_check(
        "L16",
        "before the security-admin container has applied the configuration the node refuses every request (503), the admin's included",
        "argilla=503" in out and "admin=503" in out,
        out[-400:],
    )
    live_check(
        "L16",
        "a failing apply (a non-admin certificate) is visible: the security admin restarts, is never Ready, and the node still refuses every request (503)",
        admin_state.startswith("false:")
        and admin_state.split(":")[-1] not in ("", "0")
        and "security configuration applied" not in admin_log
        and "argilla=503" in after
        and "admin=503" in after,
        {"security_admin": admin_state, "log": admin_log[-300:], "probe": after[-200:]},
    )


def _argilla_status_code(key: str) -> str:
    """Python for the API pod: the Factory's Argilla client's status call, printing
    `search=<the search engine's distribution>` (or `search=error:<type>`)."""
    return f"""
import ipaddress
from packages.integrations.argilla.client import ArgillaClient
from packages.security.url_policy import ConnectionPolicy
policy = ConnectionPolicy(name="argilla-binding", allowed_schemes=frozenset({{"https"}}), allowed_ports=frozenset({{6900}}), explicit_private_allowlist=(ipaddress.ip_network("10.96.0.0/12"),))
try:
    s = ArgillaClient("https://argilla:6900", policy, api_key={key!r}).get_status()
    print("search=" + str((s.get("search_engine") or {{}}).get("version", {{}}).get("distribution", "")))
except Exception as e:
    print("search=error:" + type(e).__name__ + ":" + str(e)[:200])
"""


def rollout_settled(
    deployment: dict[str, Any], replica_sets: list[dict[str, Any]], pods: list[dict[str, Any]]
) -> tuple[bool, list[str]]:
    """Whether a Deployment's pods are exactly its current revision's: as many as it asks for, each
    of the current ReplicaSet's pod-template-hash, Ready and not terminating. Returns the verdict
    and a listing (name, hash, ready, terminating, restarts) for the record."""
    revision = (deployment.get("metadata", {}).get("annotations") or {}).get(
        "deployment.kubernetes.io/revision"
    )
    current = next(
        (
            (rs["metadata"].get("labels") or {}).get("pod-template-hash")
            for rs in replica_sets
            if (rs["metadata"].get("annotations") or {}).get("deployment.kubernetes.io/revision")
            == revision
        ),
        None,
    )
    listing, good = [], 0
    for pod in pods:
        statuses = pod.get("status", {}).get("containerStatuses") or []
        ready = bool(statuses) and all(s.get("ready") for s in statuses)
        hash_ = (pod["metadata"].get("labels") or {}).get("pod-template-hash")
        terminating = bool(pod["metadata"].get("deletionTimestamp"))
        restarts = sum(int(s.get("restartCount", 0)) for s in statuses)
        listing.append(
            f"{pod['metadata']['name']} hash={hash_} ready={ready} terminating={terminating} restarts={restarts}"
        )
        good += int(hash_ == current and current is not None and ready and not terminating)
    want = int(deployment.get("spec", {}).get("replicas", 1))
    return good == want == len(pods), listing


def wait_settled(name: str, seconds: int) -> tuple[bool, list[str]]:
    """Poll (bounded) until the release's Deployment `name` is rollout_settled."""
    selector = f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name={name}"
    deadline = time.monotonic() + seconds
    settled = False
    listing: list[str] = []
    while True:
        deployment = json.loads(kube("get", "deployment", name, "-o", "json").stdout or "{}")
        sets = json.loads(kube("get", "rs", "-l", selector, "-o", "json").stdout or "{}")
        pods = json.loads(kube("get", "pods", "-l", selector, "-o", "json").stdout or "{}")
        settled, listing = rollout_settled(
            deployment, sets.get("items") or [], pods.get("items") or []
        )
        if settled or time.monotonic() > deadline:
            return settled, listing
        time.sleep(5)


def rollout_settled_selftest() -> int:
    """Static: one Ready pod of the current revision is settled; an old-revision pod still
    serving, a terminating pod, a pod not Ready and no pod at all are not."""

    def pod(name: str, hash_: str, ready: bool = True, terminating: bool = False) -> dict[str, Any]:
        meta: dict[str, Any] = {"name": name, "labels": {"pod-template-hash": hash_}}
        if terminating:
            meta["deletionTimestamp"] = "2026-12-09T21:00:00Z"
        return {
            "metadata": meta,
            "status": {"containerStatuses": [{"ready": ready, "restartCount": 0}]},
        }

    deployment = {
        "metadata": {"annotations": {"deployment.kubernetes.io/revision": "3"}},
        "spec": {"replicas": 1},
    }
    sets = [
        {
            "metadata": {
                "labels": {"pod-template-hash": "old"},
                "annotations": {"deployment.kubernetes.io/revision": "2"},
            }
        },
        {
            "metadata": {
                "labels": {"pod-template-hash": "new"},
                "annotations": {"deployment.kubernetes.io/revision": "3"},
            }
        },
    ]
    missed = 0
    for label, pods, want in (
        ("one Ready pod of the current revision: settled", [pod("a", "new")], True),
        (
            "fault 'an old-revision pod still serving beside it' -> RED",
            [pod("a", "new"), pod("b", "old")],
            False,
        ),
        (
            "fault 'an old pod terminating' -> RED",
            [pod("a", "new"), pod("b", "old", terminating=True)],
            False,
        ),
        ("fault 'the current pod not Ready' -> RED", [pod("a", "new", ready=False)], False),
        ("fault 'only the old revision' -> RED", [pod("b", "old")], False),
        ("fault 'no pod' -> RED", [], False),
    ):
        ok = rollout_settled(deployment, sets, pods)[0] is want
        print(f"{'ok  ' if ok else 'FAIL'} L16 rollout settled: {label}")
        missed += 0 if ok else 1
    return missed


def opensearch_rotation(tag: str, extra: list[str], creds: dict[str, dict[str, str]]) -> None:
    """L16 (FTF-R008-P2b): rotating the argilla OpenSearch password (the Secret, then `helm
    upgrade`) rolls OpenSearch and Argilla; the security admin applies the new password, so the old
    one is refused and the new one answered, and the Factory's Argilla client still reaches an
    Argilla that reaches its search engine."""
    old = creds["sovra-opensearch"]["argilla_password"]
    new = "Aa1-" + secrets.token_hex(16)
    creds["sovra-opensearch"]["argilla_password"] = new
    old_admin = creds["sovra-opensearch"]["admin_password"]
    new_admin = "Aa1-" + secrets.token_hex(16)
    creds["sovra-opensearch"]["admin_password"] = new_admin
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "sovra-opensearch"},
        "type": "Opaque",
        "stringData": creds["sovra-opensearch"],
    }
    kube("apply", "-f", "-", inp=json.dumps(manifest))
    helm("upgrade", tag, extra)
    kube("rollout", "status", "statefulset/opensearch", "--timeout=600s", timeout=660)
    kube("rollout", "status", "deployment/argilla", "--timeout=600s", timeout=660)
    # FTF-R008-P2c-MA: the precondition the status call relies on, asserted: every Argilla server
    # pod is of the Deployment's current ReplicaSet (started with the new password), Ready and not
    # terminating, so the Service can send the call to no pod still holding the old password.
    ready, pods = wait_settled("argilla", 600)
    print(f"info L16 Argilla's pods after the rotation: {pods}", flush=True)
    live_check(
        "L16",
        "precondition: Argilla's rollout is complete (only current-revision pods, Ready, none terminating)",
        ready,
        pods,
    )
    out = exec_py(
        "argilla",
        f"""
import base64, ssl, urllib.error, urllib.request
ca = ssl.create_default_context(cafile="/etc/sovra/opensearch-ca/ca.crt")
for label, user, pw in (("old", "argilla", {old!r}), ("new", "argilla", {new!r}), ("old_admin", "admin", {old_admin!r}), ("new_admin", "admin", {new_admin!r})):
    req = urllib.request.Request("https://opensearch:9200/_cluster/health", headers={{"Authorization": "Basic " + base64.b64encode((user + ":" + pw).encode()).decode()}})
    try:
        urllib.request.urlopen(req, timeout=10, context=ca); print(label + "=200")
    except urllib.error.HTTPError as e:
        print(label + "=" + str(e.code))
""",
    )
    status = exec_py("factory-api", _argilla_status_code(creds["sovra-argilla"]["owner_api_key"]))
    lines = dict(ln.split("=", 1) for ln in (out + "\n" + status).splitlines() if "=" in ln)
    live_check(
        "L16",
        "after rotating the argilla and admin OpenSearch passwords: each old one is refused (401), each new one answered",
        lines.get("old") == "401"
        and lines.get("new") == "200"
        and lines.get("old_admin") == "401"
        and lines.get("new_admin") == "200",
        out,
    )
    live_check(
        "L16",
        "the Factory's Argilla client reaches Argilla, which reaches OpenSearch with the new password",
        lines.get("search") == "opensearch",
        status,
    )


# A sampler in the same container as a start step (FTF-R008-P2a2b-F1): every process's command line,
# read over and over until the step ends, is compared with every mounted secret's value (fixed
# strings from a file, never from a command line). It prints counts only, never a value.
ARGV_SAMPLER = r"""
for f in /run/secrets/*; do cat "$f"; echo; done | grep -v '^$' > /tmp/.sovra-sv
rm -f /tmp/.sovra-done
(
  n=0
  while [ ! -e /tmp/.sovra-done ]; do
    for p in /proc/[0-9]*; do { tr '\000' '\n' < "$p/cmdline"; } 2>/dev/null; echo; done
    n=$((n + 1)); echo "$n" > /tmp/.sovra-n
  done | grep -cFf /tmp/.sovra-sv > /tmp/.sovra-hits
) &
sampler=$!
sleep 1
STEP || true
touch /tmp/.sovra-done; wait $sampler
# The step's last log lines, every mounted secret's value removed, for a failing run.
tail -n 6 /tmp/.sovra-step 2>/dev/null | grep -vFf /tmp/.sovra-sv | cut -c1-160 | sed 's/^/step_log: /'
echo "argv_samples=$(cat /tmp/.sovra-n) argv_hits=$(cat /tmp/.sovra-hits)"
rm -f /tmp/.sovra-step /tmp/.sovra-sv /tmp/.sovra-hits /tmp/.sovra-n /tmp/.sovra-done
"""


# (kind, workload, container, start step): each workload's own pod template, image, Secrets and
# mounts, the step run under the sampler; a long-running process stops after its start-up steps.
def _still_running(cmd: str, seconds: int) -> str:
    """A long-running start step (A3): `cmd` runs in the background for `seconds` and passes
    (step_ok=1) only if it is still running then, its secret-using start-up done and not failed;
    it is then stopped. Its exit status is not used: images differ in what `timeout` returns."""
    return (
        f"{cmd} > /tmp/.sovra-step 2>&1 & p=$!; sleep {seconds}; "
        "if kill -0 $p 2>/dev/null; then echo step_ok=1; kill $p; fi; wait $p; echo step_rc=$?"
    )


ARGV_STEPS = (
    (
        "job",
        "temporal-schema",
        "schema",
        "sh /etc/sovra/start/schema.sh > /tmp/.sovra-step 2>&1 && echo step_ok=1",
    ),
    (
        "statefulset",
        "opensearch",
        # FTF-R008-P2b: the passwords are hashed by the security-admin container, which then waits
        # for a node that the copy does not run (so it is still waiting when stopped).
        "security-admin",
        _still_running("sh /etc/sovra/start/start.sh admin", 60),
    ),
    (
        "deployment",
        "argilla",
        "server",
        _still_running("bash /etc/sovra/start/start.sh server", 90),
    ),
    ("deployment", "mlflow", "mlflow", _still_running("sh /opt/mlflow/entrypoint.sh", 60)),
    (
        "statefulset",
        "postgres",
        "postgres",
        _still_running(
            "docker-entrypoint.sh postgres -c hba_file=/etc/sovra/postgres/pg_hba.conf"
            " -c ssl=on -c ssl_cert_file=/etc/sovra/tls/tls.crt -c ssl_key_file=/etc/sovra/tls/tls.key",
            60,
        ),
    ),
)
# A sampler pod's whole budget: image start on its node, the slowest start step (Argilla's 90s,
# MLflow's database migration inside its 60s) and the sampler's own teardown, with margin.
SAMPLER_BUDGET = 900


def wait_for_end(
    read_phase: Callable[[], str],
    budget: float,
    clock: Callable[[], float] = time.monotonic,
    pause: Callable[[float], None] = time.sleep,
) -> tuple[str, float, bool]:
    """Poll a pod's phase until it is Succeeded or Failed, for at most `budget` seconds:
    (last phase, seconds waited, whether the budget ran out). A pod still running at the end is
    reported as such (timed out), never read as a finished step."""
    start = clock()
    phase = ""
    while True:
        phase = read_phase()
        if phase in ("Succeeded", "Failed"):
            return phase, clock() - start, False
        if clock() - start >= budget:
            return phase, clock() - start, True
        pause(3)


def sampler_verdict(name: str, out: str) -> tuple[bool, str]:
    """L17's verdict on one sampler copy: (passed, detail). A copy that did not finish within its
    budget is its own failure, naming the step and the time waited, never "a leak"."""
    timed_out = re.search(r"sampler_timeout elapsed=(\d+)s phase=(\w*)", out)
    if timed_out:
        return False, (
            f"{name}: the sampler pod did not finish within {SAMPLER_BUDGET}s"
            f" (waited {timed_out.group(1)}s, phase {timed_out.group(2) or 'unknown'}): not judged"
        )
    if re.search(r"argv_hits=[1-9]", out):
        return False, f"{name}: a mounted secret's value was on a command line -- {out}"
    ok = "step_ok=1" in out and re.search(r"argv_samples=[1-9]\d* argv_hits=0 phase=Succeeded", out)
    return bool(ok), out


def sampler_wait_selftest() -> int:
    """Static: the wait over a deliberately slow step (Running for 600s, then Succeeded) ends
    Succeeded under the L17 budget, where the earlier fixed 400s read reported it still Running
    (the #1306 flake); a step that never ends is a typed timeout naming the step, not a leak."""
    missed = 0

    def fake(
        seq_seconds: float, end: str
    ) -> tuple[Callable[[], str], Callable[[], float], Callable[[float], None]]:
        now = [0.0]
        return (
            lambda: end if now[0] >= seq_seconds else "Running",
            lambda: now[0],
            lambda d: now.__setitem__(0, now[0] + d),
        )

    read, clock, pause = fake(600, "Succeeded")
    phase, _, out_of_time = wait_for_end(read, SAMPLER_BUDGET, clock, pause)
    ok = phase == "Succeeded" and not out_of_time
    print(f"{'ok  ' if ok else 'FAIL'} L17 wait: a 600s step is waited for to its end")
    missed += 0 if ok else 1
    read, clock, pause = fake(600, "Succeeded")
    old_phase, _, _ = wait_for_end(read, 400, clock, pause)  # the earlier fixed budget
    old_red = old_phase == "Running"
    print(
        f"{'ok  ' if old_red else 'FAIL'} fault 'the earlier 400s wait' -> RED"
        " (it read the slow step as still Running)"
    )
    missed += 0 if old_red else 1
    read, clock, pause = fake(10**9, "Succeeded")
    phase, waited, out_of_time = wait_for_end(read, SAMPLER_BUDGET, clock, pause)
    passed, detail = sampler_verdict(
        "mlflow", f"argv_samples=5 argv_hits=0 sampler_timeout elapsed={int(waited)}s phase={phase}"
    )
    typed = out_of_time and not passed and "did not finish" in detail and "mlflow" in detail
    print(f"{'ok  ' if typed else 'FAIL'} L17 wait: a step that never ends is a typed timeout")
    missed += 0 if typed else 1
    passed, _ = sampler_verdict("mlflow", "argv_samples=9 argv_hits=0 phase=Succeeded")
    no_marker = not passed
    print(f"{'ok  ' if no_marker else 'FAIL'} fault 'a step without its marker' -> RED (A3)")
    missed += 0 if no_marker else 1
    return missed


def node_of(labels: dict[str, str]) -> str:
    """The node a running pod with these labels is on ("" if none)."""
    selector = ",".join(
        f"{k}={labels[k]}"
        for k in ("app.kubernetes.io/instance", "app.kubernetes.io/name")
        if k in labels
    )
    out = kube(
        "get",
        "pods",
        "-l",
        selector,
        "--field-selector=status.phase=Running",
        "-o",
        "jsonpath={.items[0].spec.nodeName}",
    )
    return out.stdout.strip() if out.returncode == 0 else ""


# Byte for byte test_internal_placement.py's argv_control (its S24 compares the two copies).
def argv_control(argument: str, passes: int = 2) -> str:
    """The sampler's control step (FTF-R008-P2a2b-F3): a process whose command line carries
    `argument` stays alive until the sampler has finished two full passes after its command line
    is in place -- so one whole pass runs while it is there -- or 5 s, whichever comes first (a
    sampler that never advances then shows no hit and the control fails loudly). A fixed 30 ms life
    could fall between two passes: 189 samples, 0 hits, on #1467's run."""
    return (
        f'python3 -c "import time; time.sleep(30)" {argument} & c=$!; i=0; '
        # The fork shows the shell's own command line until it has exec'd python3: wait for the
        # first argument to be python3 itself, not for text the shell's script also contains.
        'until tr "\\000" "\\n" < /proc/$c/cmdline 2>/dev/null | head -n 1 | grep -qx python3 '
        "|| [ $i -ge 200 ]; do sleep 0.005; i=$((i + 1)); done; "
        # The sampler rewrites its pass counter each pass (the file is empty for an instant), so a
        # read that is not a number is read again: never taken as 0, which would end the wait.
        "passes() { v=; j=0; while :; do v=$(cat /tmp/.sovra-n 2>/dev/null); "
        "case $v in ''|*[!0-9]*) [ $j -ge 100 ] && v=0 && break; j=$((j + 1)); sleep 0.001;; "
        "*) break;; esac; done; echo $v; }; "
        "n0=$(passes); i=0; "
        f'while [ "$(passes)" -lt $((n0 + {passes})) ] '
        "&& [ $i -lt 500 ]; do sleep 0.01; i=$((i + 1)); done; "
        "kill $c 2>/dev/null; wait $c 2>/dev/null"
    )


ARGV_CONTROL_SECRET = '"$(cat /run/secrets/sovra_db_temporal)"'
ARGV_CONTROL_PLAIN = '"not-a-mounted-secret"'


def argv_copy(kind: str, name: str, container: str, step: str) -> str:
    """Run `step` under the sampler in a copy of the workload's pod template: one container, its
    labels (so the NetworkPolicies treat it as the workload), never Ready (so no Service sends it
    traffic), its claim volumes as empty directories; returns the sampler's counts."""
    obj = json.loads(kube("get", kind, name, "-o", "json").stdout or "{}")
    tmpl = obj["spec"]["template"]
    spec = tmpl["spec"]
    c = next(x for x in spec["containers"] if x["name"] == container)
    c["command"] = ["sh", "-c", ARGV_SAMPLER.replace("STEP", step)]
    c.pop("args", None)
    c.pop("livenessProbe", None)
    c["readinessProbe"] = {"exec": {"command": ["false"]}, "periodSeconds": 60}
    c.pop("ports", None)
    spec["containers"] = [c]
    spec["restartPolicy"] = "Never"
    names = {v["name"] for v in spec.get("volumes") or []}
    for claim in obj["spec"].get("volumeClaimTemplates") or []:
        if claim["metadata"]["name"] not in names:
            spec.setdefault("volumes", []).append(
                {"name": claim["metadata"]["name"], "emptyDir": {}}
            )
    pod = f"argv-{name}"
    # The workload's own labels (the NetworkPolicies select on them), never a controller's: a Job's
    # controller-uid and job-name labels are dropped so no controller adopts the copy.
    controller = {
        "controller-uid",
        "batch.kubernetes.io/controller-uid",
        "job-name",
        "batch.kubernetes.io/job-name",
    }
    labels = {
        **{k: v for k, v in tmpl["metadata"]["labels"].items() if k not in controller},
        "sovra.dev/probe": "argv",
    }
    # On the node of a running pod of the workload: its images are already there.
    node = node_of(tmpl["metadata"]["labels"])
    if node:
        spec["nodeName"] = node
    manifest = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod, "labels": labels},
        "spec": spec,
    }
    kube("delete", "pod", pod, "--ignore-not-found", "--wait=true", timeout=120)
    kube("apply", "-f", "-", inp=json.dumps(manifest))
    phase, waited, out_of_time = wait_for_end(
        lambda: kube("get", "pod", pod, "-o", "jsonpath={.status.phase}").stdout.strip(),
        SAMPLER_BUDGET,
    )
    logs = kube("logs", pod, "-c", container)
    detail = ""
    if out_of_time:
        detail = f" sampler_timeout elapsed={int(waited)}s phase={phase}"
    if out_of_time or phase != "Succeeded" or "step_ok=1" not in logs.stdout:
        # Why: every container's state (reason, exit code), its node and the pod's last events.
        st = kube(
            "get",
            "pod",
            pod,
            "-o",
            "jsonpath={range .status.initContainerStatuses[*]}init {.name}: {.state}; {end}"
            "{range .status.containerStatuses[*]}{.name}: {.state}; {end}node={.spec.nodeName}",
        )
        ev = kube(
            "get",
            "events",
            "--field-selector",
            f"involvedObject.name={pod}",
            "-o",
            "jsonpath={range .items[*]}{.reason}: {.message} | {end}",
        )
        detail += f" state=[{st.stdout.strip()[-500:]}] events=[{ev.stdout.strip()[-500:]}]"
    kube("delete", "pod", pod, "--ignore-not-found", "--wait=false")
    return (logs.stdout + logs.stderr).strip()[-800:] + f" phase={phase}" + detail


def argv_live() -> None:
    """L17 (FTF-R008-P2a2b-F1): during each changed start step (the stand-in PostgreSQL's role init,
    the Temporal schema tool, OpenSearch's password hashing, Argilla's owner creation, MLflow's
    URL encoding) no process's command line holds a mounted secret's value; a step that does put
    one there is caught."""
    control = argv_copy("job", "temporal-schema", "schema", argv_control(ARGV_CONTROL_SECRET))
    live_check(
        "L17",
        "the command-line sampler catches a secret placed on a command line (control)",
        re.search(r"argv_samples=[1-9]\d* argv_hits=[1-9]", control),
        control,
    )
    # The same control without the secret is not counted: the check above cannot pass vacuously.
    plain = argv_copy("job", "temporal-schema", "schema", argv_control(ARGV_CONTROL_PLAIN))
    live_check(
        "L17",
        "the same control without a secret on its command line counts no hit",
        re.search(r"argv_samples=[1-9]\d* argv_hits=0\b", plain),
        plain,
    )
    for kind, name, container, step in ARGV_STEPS:
        passed, detail = sampler_verdict(name, argv_copy(kind, name, container, step))
        live_check(
            "L17",
            f"{name}: no command line during its start holds a mounted secret's value",
            passed,
            detail,
        )


def secret_probe_as_api(name: str, image: str, command: list[str], mounts: dict[str, str]) -> str:
    """Run `command` in a fresh pod carrying the Factory API's pod labels (so the release's
    NetworkPolicies treat it as the API: default deny, DNS, and the API's links only) with each
    Secret in `mounts` (Secret name -> path) mounted read-only, and return its logs. It has no
    port and ends within seconds; it is deleted when it ends."""
    spec = {
        "metadata": {
            "labels": {
                "app.kubernetes.io/instance": RELEASE,
                "app.kubernetes.io/name": "factory-api",
                "sovra.dev/probe": "temporal",
            }
        },
        "spec": {
            # FTF-H027-P3c-3a: like every pod of the release, it resolves through the provided
            # resolver only (the release's DNS egress reaches nothing else).
            "dnsPolicy": "None",
            "dnsConfig": {
                "nameservers": [DNS_SERVER],
                "searches": [
                    f"{NAMESPACE}.svc.cluster.local",
                    "svc.cluster.local",
                    "cluster.local",
                ],
                "options": [{"name": "ndots", "value": "5"}],
            },
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 1000,
                "runAsGroup": 1000,
                "fsGroup": 1000,
            },
            "containers": [
                {
                    "name": name,
                    "image": image,
                    "command": command,
                    # Never Ready: the pod carries the API's labels, so it must not join the
                    # API's Service endpoints.
                    "readinessProbe": {"exec": {"command": ["false"]}, "periodSeconds": 60},
                    "volumeMounts": [
                        {"name": f"s{i}", "mountPath": path, "readOnly": True}
                        for i, path in enumerate(mounts.values())
                    ],
                }
            ],
            "volumes": [
                {"name": f"s{i}", "secret": {"secretName": secret}}
                for i, secret in enumerate(mounts)
            ],
        },
    }
    phase, logs = run_to_end(name, [f"--image={image}", f"--overrides={json.dumps(spec)}"])
    return logs + ("" if phase == "Succeeded" else f"\nphase={phase}")


def argilla_live(creds: dict[str, dict[str, str]]) -> None:
    """L13: the Factory API reaches Argilla over verified TLS through the product's own Argilla
    client (packages/integrations/argilla) with the owner key; Argilla refuses a call without a
    key; Redis refuses plaintext and an unauthenticated client; OpenSearch refuses plaintext and
    anonymous access; Argilla's server and worker are up on their TLS links; nothing outside the
    release, and not the API, reaches Redis or OpenSearch."""
    key = creds["sovra-argilla"]["owner_api_key"]
    tag = secrets.token_hex(4)
    out = exec_py(
        "factory-api",
        f"""
import ipaddress, ssl, urllib.error, urllib.request
from packages.integrations.argilla.client import ArgillaClient
from packages.security.url_policy import ConnectionPolicy
policy = ConnectionPolicy(name="argilla-binding", allowed_schemes=frozenset({{"https"}}), allowed_ports=frozenset({{6900}}), explicit_private_allowlist=(ipaddress.ip_network("10.96.0.0/12"),))
c = ArgillaClient("https://argilla:6900", policy, api_key={key!r})
try:
    version = c.get_version().get("version", "")
    ws = c.ensure_workspace("chart-proof-{tag}")
    names = [w.name for w in c.list_workspaces_me()]
    print("client=ok:" + version + ":" + str("chart-proof-{tag}" in names))
except Exception as e:
    print("client=error:" + type(e).__name__ + ":" + str(e)[:200])
try:
    urllib.request.urlopen("https://argilla:6900/api/v1/me", timeout=10)
    print("anonymous=200")
except urllib.error.HTTPError as e:
    print("anonymous=" + str(e.code))
except Exception as e:
    print("anonymous=error:" + type(e).__name__)
""",
    )
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L13",
        "the Factory API's Argilla client reaches Argilla over verified TLS with the owner key (version, workspace created and listed)",
        lines.get("client", "").startswith("ok:2.8.0:True"),
        out,
    )
    live_check(
        "L13", "Argilla refuses a call without a key (401)", lines.get("anonymous") == "401", out
    )
    rp = creds["sovra-redis"]["argilla_password"]
    stores = exec_py(
        "argilla",
        f"""
import base64, socket, ssl, urllib.error, urllib.request
ca = ssl.create_default_context(cafile="/etc/sovra/placement-ca/ca.crt")
def plain(host, port, data):
    try:
        s = socket.create_connection((host, port), timeout=5); s.sendall(data); r = s.recv(64); s.close()
        return "read:" + r[:16].decode("latin-1")
    except Exception as e:
        return "error:" + type(e).__name__
def tls_redis(cmds):
    s = ca.wrap_socket(socket.create_connection(("redis", 6379), timeout=5), server_hostname="redis")
    s.sendall(cmds); r = s.recv(256).decode("latin-1"); s.close(); return r.replace("\\r\\n", "|")
print("redis_plain=" + plain("redis", 6379, b"PING\\r\\n"))
print("redis_noauth=" + tls_redis(b"PING\\r\\n"))
print("redis_auth=" + tls_redis(("AUTH argilla " + {rp!r} + "\\r\\nPING\\r\\n").encode()).replace({rp!r}, "x"))
print("os_plain=" + plain("opensearch", 9200, b"GET / HTTP/1.0\\r\\n\\r\\n"))
osca = ssl.create_default_context(cafile="/etc/sovra/opensearch-ca/ca.crt")
try:
    urllib.request.urlopen("https://opensearch:9200/", timeout=10, context=osca); print("os_anonymous=200")
except urllib.error.HTTPError as e:
    print("os_anonymous=" + str(e.code))
# The node's certificate is OpenSearch's own CA's: the placement CA does not verify it.
try:
    urllib.request.urlopen("https://opensearch:9200/", timeout=10, context=ca); print("os_placement_ca=accepted")
except urllib.error.HTTPError:
    print("os_placement_ca=accepted")
except Exception as e:
    print("os_placement_ca=refused:" + type(e).__name__)
""",
    )
    sl = dict(ln.split("=", 1) for ln in stores.splitlines() if "=" in ln)
    live_check(
        "L13",
        "Redis: plaintext is not answered, an unauthenticated TLS client is refused (NOAUTH), the argilla user is (PONG)",
        "+PONG" not in sl.get("redis_plain", "")
        and sl.get("redis_noauth", "").startswith("-NOAUTH")
        and "+PONG" in sl.get("redis_auth", ""),
        stores,
    )
    live_check(
        "L13",
        "OpenSearch: plaintext is not answered as HTTP, anonymous HTTPS is refused (401)",
        not sl.get("os_plain", "").startswith("read:HTTP/1.") and sl.get("os_anonymous") == "401",
        stores,
    )
    live_check(
        "L13",
        "OpenSearch's certificate verifies only with OpenSearch's own CA, not the placement CA",
        sl.get("os_placement_ca", "").startswith("refused:"),
        stores,
    )
    # The worker has no listener to probe: it is up when it has run a while without a restart
    # (a failed link to PostgreSQL, Redis or OpenSearch stops it).
    time.sleep(30)
    worker = kube(
        "get",
        "pods",
        "-l",
        f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name=argilla-worker",
        "-o",
        "jsonpath={range .items[*]}{.status.phase}:{.status.containerStatuses[0].restartCount}{end}",
    )
    live_check(
        "L13",
        "Argilla's worker runs on its TLS links (PostgreSQL, Redis, OpenSearch) with no restart",
        worker.stdout.strip() == "Running:0",
        worker.stdout + worker.stderr,
    )
    probe = "import socket\nfor h, p in (('argilla', 6900), ('redis', 6379), ('opensearch', 9200)):\n    try:\n        socket.create_connection((h, p), timeout=5).close()\n        print(h + '=reached')\n    except OSError as e:\n        print(h + '=blocked:' + type(e).__name__)"
    outside = probe_pod("argilla-outside-probe", probe)
    live_check(
        "L13",
        "a pod outside the release reaches none of Argilla, Redis or OpenSearch (policy timeout)",
        all(f"{h}=blocked:TimeoutError" in outside for h in ("argilla", "redis", "opensearch")),
        outside,
    )
    api = exec_py(
        "factory-api",
        "import socket\nfor h, p in (('redis', 6379), ('opensearch', 9200)):\n    try:\n        socket.create_connection((h, p), timeout=5).close()\n        print(h + '=reached')\n    except OSError as e:\n        print(h + '=blocked:' + type(e).__name__)",
    )
    live_check(
        "L13",
        "the API reaches neither Redis nor OpenSearch (they serve Argilla only)",
        all(f"{h}=blocked:TimeoutError" in api for h in ("redis", "opensearch")),
        api,
    )


TEMPORAL_HANDSHAKE = """
import socket, ssl
def hello(cert):
    ctx = ssl.create_default_context(cafile="/etc/sovra/temporal-client/ca.crt")
    ctx.set_alpn_protocols(["h2"])
    if cert:
        ctx.load_cert_chain("/etc/sovra/temporal-client/tls.crt", "/etc/sovra/temporal-client/tls.key")
    try:
        s = ctx.wrap_socket(socket.create_connection(("temporal", 7233), timeout=5), server_hostname="temporal")
        s.sendall(b"PRI * HTTP/2.0\\r\\n\\r\\nSM\\r\\n\\r\\n\\x00\\x00\\x00\\x04\\x00\\x00\\x00\\x00\\x00")
        r = s.recv(64)
        s.close()
        return "read:%d:%s" % (len(r), r[3:4].hex())
    except Exception as e:
        return "error:" + type(e).__name__
print("with_cert=" + hello(True))
print("without_cert=" + hello(False))
"""


METADATA_V4 = "169.254.169.254"
METADATA_NAMESPACE = "sovra-f7-metadata"
# FTF-H027-F7: the cloud metadata service served for real on every node (host network, the
# address on the node's own interface), in a namespace of its own: the release namespace refuses
# host-network pods (Pod Security restricted).
METADATA_LISTENER = f"""apiVersion: v1
kind: Namespace
metadata: {{name: {METADATA_NAMESPACE}}}
---
apiVersion: apps/v1
kind: DaemonSet
metadata: {{name: fake-metadata, namespace: {METADATA_NAMESPACE}}}
spec:
  selector: {{matchLabels: {{app: fake-metadata}}}}
  template:
    metadata: {{labels: {{app: fake-metadata}}}}
    spec:
      hostNetwork: true
      tolerations: [{{operator: Exists}}]
      containers:
        - name: fake-metadata
          image: busybox:1.36
          securityContext: {{capabilities: {{add: [NET_ADMIN, NET_RAW]}}}}
          command:
            - sh
            - -c
            - >-
              ip addr add {METADATA_V4}/32 dev eth0 2>/dev/null;
              mkdir -p /www && echo ok > /www/index.html &&
              exec httpd -f -p {METADATA_V4}:80 -h /www
"""
METADATA_PROBE = f"""
import socket
try:
    socket.create_connection(("{METADATA_V4}", 80), timeout=4).close()
    print("metadata=reached")
except OSError as error:
    print(f"metadata=none ({{type(error).__name__}})")
"""


def metadata_live() -> None:
    """L27 (FTF-H027-F7): the cloud metadata address is denied by the CHART's own NetworkPolicies.
    A listener serves 169.254.169.254:80 on every node. A pod outside the release (no policy selects
    it) must reach it -- if it cannot, the probe could not see an open path, and the check FAILS
    (never BLOCKED_EXTERNAL). Then the same address from a release pod is denied."""
    ctx = ["kubectl", "--context", f"kind-{CLUSTER}"]
    applied = run([*ctx, "apply", "-f", "-"], inp=METADATA_LISTENER, timeout=120)
    ready = run(
        [
            *ctx,
            "-n",
            METADATA_NAMESPACE,
            "rollout",
            "status",
            "daemonset/fake-metadata",
            "--timeout=180s",
        ],
        timeout=240,
    )
    try:
        live_check(
            "L27",
            "the metadata listener runs on every node (it must: an absent listener fails, never skips)",
            applied.returncode == 0 and ready.returncode == 0,
            (applied.stderr + ready.stderr)[-400:],
        )
        outside = probe_pod("metadata-outside-probe", METADATA_PROBE)
        live_check(
            "L27",
            "baseline: a pod outside the release reaches 169.254.169.254:80 (the path is open, so a denial is the policy's)",
            "metadata=reached" in outside,
            outside[-400:],
        )
        inside = exec_py("factory-api", METADATA_PROBE)
        live_check(
            "L27",
            "the chart's own NetworkPolicies deny 169.254.169.254:80 from a release pod (factory-api)",
            "metadata=none" in inside and "metadata=reached" not in inside,
            inside[-400:],
        )
    finally:
        run([*ctx, "delete", "namespace", METADATA_NAMESPACE, "--wait=false"], timeout=120)


def temporal_live() -> None:
    """L14: Temporal's frontend answers the Factory API's client certificate (from inside the API
    pod, the certificate mounted there) and the cluster is SERVING to it; no certificate,
    plaintext and a certificate from the placement CA are refused; nothing outside the release
    reaches the frontend. No Factory workflow runs on Temporal yet (temporal_history_policy.py:
    no product service builds Temporal requests), so no product client is exercised here."""
    api = exec_py("factory-api", TEMPORAL_HANDSHAKE)
    al = dict(ln.split("=", 1) for ln in api.splitlines() if "=" in ln)
    live_check(
        "L14",
        "from the API pod: mTLS with its own client certificate is answered (an HTTP/2 SETTINGS frame); without it the handshake fails",
        al.get("with_cert", "").startswith("read:")
        and al["with_cert"].endswith(":04")
        and not al.get("without_cert", "").endswith(":04"),
        api,
    )
    client = f"{RELEASE}-temporal-tls-factory-api"
    other = f"{RELEASE}-tls-mlflow"
    health = (
        'H="temporal operator cluster health --address temporal:7233 --tls-server-name temporal'
        ' --tls-ca-path /f/ca.crt"; '
        'echo "cert=$($H --tls-cert-path /f/tls.crt --tls-key-path /f/tls.key 2>&1 | tail -n 1)"; '
        'echo "nocert=$($H 2>&1 | tail -n 1)"; '
        'echo "placement=$($H --tls-cert-path /o/tls.crt --tls-key-path /o/tls.key 2>&1 | tail -n 1)"; '
        'echo "plain=$(temporal operator cluster health --address temporal:7233 2>&1 | tail -n 1)"'
    )
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    # Temporal admits only the API's pods, so the CLI probe runs with the API's labels and only the
    # Secrets it names: the API's client certificate (/f) and MLflow's placement-CA one (/o).
    out = secret_probe_as_api(
        "temporal-mtls-probe",
        values["images"]["temporalAdminTools"],
        ["sh", "-c", health],
        {client: "/f", other: "/o"},
    )
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    live_check(
        "L14",
        "with the API's client certificate the cluster is SERVING; no certificate, a placement-CA certificate and plaintext are refused",
        lines.get("cert", "").strip() == "SERVING"
        and "failed reaching server" in lines.get("nocert", "")
        and "failed reaching server" in lines.get("placement", "")
        and "failed reaching server" in lines.get("plain", ""),
        out,
    )
    outside = probe_pod(
        "temporal-outside-probe",
        "import socket\ntry:\n    socket.create_connection(('temporal', 7233), timeout=5).close()\n    print('temporal=reached')\nexcept OSError as e:\n    print('temporal=blocked:' + type(e).__name__)",
    )
    live_check(
        "L14",
        "a pod outside the release cannot reach Temporal's frontend (policy timeout)",
        "temporal=blocked:TimeoutError" in outside,
        outside,
    )


_RESOLVE_CODE = """
from datetime import datetime, timezone
from app.litellm.connection_routes import _default_secret_manager_config
from packages.litellm_client.connection_validation import _resolve_inference_key
value, state, detail = _resolve_inference_key({ref!r}, secret_config=_default_secret_manager_config(), now=datetime.now(timezone.utc))
print("state=" + ("ok" if state is None else state.value))
print("match=" + str(value == os.environ.get("PROBE_EXPECT", "")))
print("detail=" + detail)
"""


def tls_upgrade(tag: str, extra: list[str], creds: dict[str, dict[str, str]]) -> None:
    """L10: an upgrade with every TLS Secret present keeps the set; with one deleted, the whole
    set is regenerated under a new CA and every TLS template's checksum changes: each Deployment rolls, and OpenBao (OnDelete) waits for the operator (templates/_tls.tpl)."""
    before = tls_state()
    helm("upgrade", tag, extra)
    kept = tls_state()
    live_check(
        "L10",
        "an upgrade with every TLS Secret present keeps every certificate and checksum",
        bool(before[0]) and bool(before[1]) and kept == before,
        {"before": before, "after": kept},
    )
    kube("delete", "secret", f"{RELEASE}-tls-factory-web", timeout=60)
    helm("upgrade", tag, extra)
    after = tls_state()
    live_check(
        "L10",
        "with one TLS Secret deleted, the upgrade regenerates every Secret (new CA) and every TLS template's checksum changes (each Deployment rolls; OpenBao's change waits, OnDelete)",
        set(after[0]) == set(kept[0])
        and all(after[0][n] != kept[0][n] for n in kept[0])
        and set(after[1]) == set(kept[1])
        and all(after[1][n] != kept[1][n] for n in kept[1]),
        {"kept": kept, "after": after},
    )
    # OpenSearch's set (its CA, node and admin certificates) is regenerated with the rest: the
    # node rolls onto the new CA and its security-admin container applies the configuration
    # again with the new admin certificate, so no node trusts a CA its configuration was not
    # applied under; Argilla rolls onto the new CA and reaches it again, with no operator step.
    kube("rollout", "status", "statefulset/opensearch", "--timeout=600s", timeout=660)
    kube("rollout", "status", "deployment/argilla", "--timeout=600s", timeout=660)
    kube("rollout", "status", "deployment/factory-api", "--timeout=600s", timeout=660)
    applied = kube(
        "logs", "statefulset/opensearch", "-c", "security-admin", "--tail=20", timeout=120
    ).stdout
    status = exec_py("factory-api", _argilla_status_code(creds["sovra-argilla"]["owner_api_key"]))
    live_check(
        "L10",
        "after the regenerate, the OpenSearch node runs on the new CA with its configuration applied again, and Argilla reaches it",
        "security configuration applied" in applied and "search=opensearch" in status,
        {"security_admin": applied.splitlines()[-3:], "status": status},
    )


def job_from_template(
    template: str,
    job: str,
    args: list[str],
    mutate: Any = None,
    pod_labels: dict[str, str] | None = None,
) -> None:
    """A Job whose pod is the chart's PodTemplate `template` as it is in the cluster (FTF-0801's
    supervisor will do the same), with the worker command as its args (and, for L20, labels that
    mark the pod as the proof's)."""
    obj = json.loads(kube("get", "podtemplate", template, "-o", "json").stdout or "{}")
    pod = obj["template"]
    pod["spec"]["containers"][0]["args"] = args
    if pod_labels:
        pod.setdefault("metadata", {}).setdefault("labels", {}).update(pod_labels)
    if mutate:
        mutate(pod["spec"])
    manifest = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": job, "labels": {"sovra.dev/probe": "classes"}},
        "spec": {"backoffLimit": 0, "template": pod},
    }
    kube("delete", "job", job, "--ignore-not-found", "--wait=true", timeout=120)
    kube("apply", "-f", "-", inp=json.dumps(manifest))


def job_outcome(job: str, seconds: int = 120) -> tuple[str, str]:
    """('created', pod name) once the Job's pod exists, or ('refused', the API server's message
    from the Job's FailedCreate event); ('none', '') if neither happened in time."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        pods = kube(
            "get", "pods", "-l", f"job-name={job}", "-o", "jsonpath={.items[*].metadata.name}"
        )
        if pods.stdout.strip():
            return "created", pods.stdout.split()[0]
        ev = kube(
            "get",
            "events",
            "--field-selector",
            f"involvedObject.name={job},reason=FailedCreate",
            "-o",
            'jsonpath={range .items[*]}{.message}{"\\n"}{end}',
        )
        if ev.stdout.strip():
            return "refused", ev.stdout.strip().splitlines()[-1]
        time.sleep(3)
    return "none", ""


def classes_live() -> None:
    """L18 (FTF-R008-P2c-QW): in the namespace labelled restricted, the API server admits a Job
    from each worker template and refuses one with a restricted rule broken (its message shown);
    a second training Job past the training class quota is refused while the serving class still
    admits a pod, and an unclassed pod is refused; the Factory image is the digest the chart was
    given (each pod's imageID); the sweeper runs on the GPU node and says why its GPU-process
    check cannot run (no host process view)."""
    ns = json.loads(
        run(
            ["kubectl", "--context", f"kind-{CLUSTER}", "get", "namespace", NAMESPACE, "-o", "json"]
        ).stdout
        or "{}"
    )
    live_check(
        "L18",
        "the release namespace enforces the restricted Pod Security Standard",
        (ns.get("metadata", {}).get("labels") or {}).get(PSA_ENFORCE) == "restricted",
        ns.get("metadata", {}).get("labels"),
    )
    job_from_template("evaluation-worker", "classes-evaluation", ["--help"])
    job_from_template("training-worker", "classes-training-1", ["--help"])
    ev_state, ev_pod = job_outcome("classes-evaluation")
    tr_state, tr_pod = job_outcome("classes-training-1")
    live_check(
        "L18",
        "the API server admits a Job from each worker template (restricted namespace, its class)",
        ev_state == "created" and tr_state == "created",
        {"evaluation": [ev_state, ev_pod], "training": [tr_state, tr_pod]},
    )

    def privileged(spec: dict[str, Any]) -> None:
        spec["containers"][0]["securityContext"]["privileged"] = True
        spec["containers"][0]["securityContext"].pop("allowPrivilegeEscalation", None)

    job_from_template("evaluation-worker", "classes-privileged", ["--help"], privileged)
    state, message = job_outcome("classes-privileged")
    print(f"info L18 the API server on a privileged worker pod: {message}")
    live_check(
        "L18",
        "a worker Job with a restricted rule broken (privileged) is refused by the API server",
        state == "refused" and "violates PodSecurity" in message and "privileged" in message,
        [state, message],
    )
    # The training class holds one pod in CI (classes.quotas.training.pods: 1); the first training
    # Job's pod waits for a GPU and keeps its place.
    job_from_template("training-worker", "classes-training-2", ["--help"])
    state, message = job_outcome("classes-training-2")
    print(f"info L18 the API server on a training pod past its class quota: {message}")
    serving = kube(
        "run",
        "classes-serving",
        f"--image={PY}",
        "--restart=Never",
        *probe_overrides(
            "classes-serving",
            [
                "--overrides=" + json.dumps({"spec": {"priorityClassName": f"{RELEASE}-serving"}}),
                "--command",
                "--",
                "sleep",
                "30",
            ],
        ),
    )
    unclassed_spec = {k: v for k, v in PROBE_POD_SPEC.items() if k != "priorityClassName"}
    unclassed = kube(
        "apply",
        "-f",
        "-",
        inp=json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "classes-unclassed"},
                "spec": {
                    **unclassed_spec,
                    "containers": [
                        {
                            "name": "c",
                            "image": PY,
                            "command": ["sleep", "30"],
                            "securityContext": PROBE_CONTAINER_SECURITY,
                        }
                    ],
                },
            }
        ),
    )
    live_check(
        "L18",
        "past the training class quota a training pod is refused, while the serving class still admits one",
        state == "refused"
        and "exceeded quota" in message
        and f"{RELEASE}-class-training" in message
        and serving.returncode == 0,
        {"training": [state, message], "serving": serving.stdout + serving.stderr},
    )
    print(f"info L18 the API server on a pod with no class: {unclassed.stderr.strip()}")
    live_check(
        "L18",
        "a pod with no PriorityClass is refused (default deny)",
        unclassed.returncode != 0
        and "exceeded quota" in unclassed.stderr
        # Both refusing quotas (no class: DoesNotExist; NotIn the four classes, which also matches
        # a pod with no class) admit nothing; the server names whichever it checked first.
        and any(f"{RELEASE}-class-{q}" in unclassed.stderr for q in ("none", "other")),
        unclassed.stdout + unclassed.stderr,
    )
    # The digest the chart was given is the image the pods run.
    ids = {}
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        for label, sel in (
            (
                "factory-api",
                f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name=factory-api",
            ),
            (
                "orphan-sweeper",
                f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name=orphan-sweeper",
            ),
            ("evaluation-job", "job-name=classes-evaluation"),
        ):
            out = kube(
                "get",
                "pods",
                "-l",
                sel,
                "-o",
                "jsonpath={.items[0].status.containerStatuses[0].imageID}",
            )
            ids[label] = out.stdout.strip()
        if all(ids.values()):
            break
        time.sleep(5)
    live_check(
        "L18",
        "every Factory pod runs the image by the digest the chart was given (pod status imageID)",
        bool(FACTORY_DIGEST) and all(i.endswith("@" + FACTORY_DIGEST) for i in ids.values()),
        {"given": FACTORY_DIGEST, "imageID": ids},
    )
    sweeper_pod = json.loads(
        kube(
            "get",
            "pods",
            "-l",
            f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name=orphan-sweeper",
            "-o",
            "json",
        ).stdout
        or "{}"
    ).get("items", [{}])[0]
    node = (sweeper_pod.get("spec") or {}).get("nodeName", "")
    node_labels = (
        json.loads(
            run(
                [
                    "kubectl",
                    "--context",
                    f"kind-{CLUSTER}",
                    "get",
                    "node",
                    node or "none",
                    "-o",
                    "json",
                ]
            ).stdout
            or "{}"
        )
        .get("metadata", {})
        .get("labels", {})
    )
    logs = kube("logs", "deploy/orphan-sweeper", "--tail=40").stdout
    live_check(
        "L18",
        "the sweeper runs on the GPU node, is Ready, and says its GPU-process check has no host process view (not 'no GPU')",
        node_labels.get("sovra.dev/gpu-node") == "true"
        and all(
            c.get("ready")
            for c in (sweeper_pod.get("status") or {}).get("containerStatuses") or [{}]
        )
        and "host_process_view_unavailable" in logs
        and "BLOCKED_EXTERNAL" not in logs,
        {"node": node, "labels": node_labels, "logs": logs[-600:]},
    )
    for job in (
        "classes-evaluation",
        "classes-training-1",
        "classes-training-2",
        "classes-privileged",
    ):
        kube("delete", "job", job, "--ignore-not-found", "--wait=false")
    kube(
        "delete",
        "pod",
        "classes-serving",
        "classes-unclassed",
        "--ignore-not-found",
        "--wait=false",
    )


# -- L28 (FTF-H027-F8): no ServiceAccount creates pods; the chart enforces Pod Security -------------
# (verb, resource) pairs no release ServiceAccount may hold: creating a pod directly or through any
# workload, attaching an ephemeral container, and altering the policies that confine pods.
# (verb, resource, subresource): `kubectl auth can-i` reads RESOURCE[/NAME], so a subresource is
# asked with --subresource (pods/ephemeralcontainers would be "the pod named ephemeralcontainers").
F8_DENIED = [
    ("create", "pods", ""),
    ("create", "deployments.apps", ""),
    ("create", "statefulsets.apps", ""),
    ("create", "daemonsets.apps", ""),
    ("create", "replicasets.apps", ""),
    ("create", "jobs.batch", ""),
    ("create", "cronjobs.batch", ""),
    ("create", "replicationcontrollers", ""),
    ("patch", "podtemplates", ""),
    ("update", "pods", "ephemeralcontainers"),
    ("patch", "networkpolicies.networking.k8s.io", ""),
    ("delete", "networkpolicies.networking.k8s.io", ""),
    ("create", "roles.rbac.authorization.k8s.io", ""),
    ("create", "rolebindings.rbac.authorization.k8s.io", ""),
    ("create", "clusterrolebindings.rbac.authorization.k8s.io", ""),
    ("escalate", "roles.rbac.authorization.k8s.io", ""),
    ("bind", "clusterroles.rbac.authorization.k8s.io", ""),
    ("impersonate", "serviceaccounts", ""),
    ("create", "validatingadmissionpolicybindings.admissionregistration.k8s.io", ""),
    ("patch", "validatingadmissionpolicybindings.admissionregistration.k8s.io", ""),
    ("delete", "validatingadmissionpolicybindings.admissionregistration.k8s.io", ""),
    ("create", "validatingadmissionpolicies.admissionregistration.k8s.io", ""),
    ("patch", "validatingadmissionpolicies.admissionregistration.k8s.io", ""),
    ("delete", "validatingadmissionpolicies.admissionregistration.k8s.io", ""),
    ("patch", "namespaces", ""),
]
F8_UNBOUND = "sovra-f8-unbound"


def f8_granted(
    accounts: list[str],
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] = lambda a: run(a, timeout=60),
) -> list[str]:
    """`account: verb resource[/subresource] namespace|cluster -> answer` for every F8_DENIED entry
    `kubectl auth can-i` does not answer "no" (fails closed), in the release namespace and
    cluster-wide."""
    granted = []
    for account in accounts:
        who = f"system:serviceaccount:{NAMESPACE}:{account}"
        for verb, resource, sub in F8_DENIED:
            for where, scope in (
                ("namespace", ["-n", NAMESPACE]),
                ("cluster", ["--all-namespaces"]),
            ):
                out = runner(
                    ["kubectl", "--context", f"kind-{CLUSTER}", "auth", "can-i", verb, resource]
                    + ([f"--subresource={sub}"] if sub else [])
                    + scope
                    + ["--as", who]
                )
                answer = out.stdout.strip()
                if answer != "no":
                    what = f"{resource}/{sub}" if sub else resource
                    granted.append(f"{account}: {verb} {what} {where} -> {answer!r}")
    return granted


def f8_fault_seen(granted: list[str], account: str) -> bool:
    """The L28 fault (account bound to edit in the namespace) is seen: its pod create is granted."""
    return any(g.startswith(f"{account}: create pods namespace ->") for g in granted)


def f8_selftest() -> int:
    """Static: f8_granted asks every entry in both scopes (the subresource by flag), reports any
    non-"no" answer, and f8_fault_seen sees a namespaced pod create (FTF-H027-F8 pre-review)."""

    def answering(
        grant: Callable[[list[str]], bool], answer: str = "yes\n"
    ) -> Callable[[list[str]], Any]:
        def runner(args: list[str]) -> subprocess.CompletedProcess[str]:
            asked.append(args)
            return subprocess.CompletedProcess(args, 0, answer if grant(args) else "no\n", "")

        return runner

    missed = 0
    asked: list[list[str]] = []
    cases = [
        ("nothing granted", lambda a: False, lambda g: g == []),
        (
            "a namespaced pod create (edit) is the fault seen",
            lambda a: a[5:7] == ["create", "pods"] and "-n" in a,
            lambda g: f8_fault_seen(g, "sovra-worker") and len(g) == 1,
        ),
        (
            "a cluster-wide pod create alone is reported, not as the namespaced fault",
            lambda a: a[5:7] == ["create", "pods"] and "--all-namespaces" in a,
            lambda g: len(g) == 1 and not f8_fault_seen(g, "sovra-worker"),
        ),
        (
            "ephemeral containers are asked as a subresource",
            lambda a: "--subresource=ephemeralcontainers" in a,
            lambda g: len(g) == 2 and all("pods/ephemeralcontainers" in x for x in g),
        ),
    ]
    for label, grant, judge in cases:
        asked.clear()
        got = f8_granted(["sovra-worker"], answering(grant))
        ok = judge(got) and len(asked) == 2 * len(F8_DENIED)
        print(f"{'ok  ' if ok else 'FAIL'} L28 self-test: {label} {got if not ok else ''}")
        missed += 0 if ok else 1
    # An error or empty answer is not "no": it counts as granted (fails closed).
    for answer in ("", "error: the server doesn't have a resource type\n"):
        asked.clear()
        got = f8_granted(
            ["sovra-worker"], answering(lambda a: a[5:7] == ["patch", "namespaces"], answer)
        )
        ok = len(got) == 2 and len(asked) == 2 * len(F8_DENIED)
        print(
            f"{'ok  ' if ok else 'FAIL'} L28 self-test: answer {answer.strip()!r} counts as granted"
        )
        missed += 0 if ok else 1
    # Every account is asked: the second one's grant is reported.
    asked.clear()
    who = "system:serviceaccount:" + NAMESPACE + ":default"
    got = f8_granted(["sovra-worker", "default"], answering(lambda a: a[-1] == who))
    ok = len(got) == 2 * len(F8_DENIED) and all(g.startswith("default: ") for g in got)
    ok = ok and len(asked) == 4 * len(F8_DENIED)
    print(
        f"{'ok  ' if ok else 'FAIL'} L28 self-test: every account is asked {got if not ok else ''}"
    )
    missed += 0 if ok else 1
    return missed


KUBE_VERSION_REQUIRED = ">=1.30.0-0"


def kube_version_findings(chart: Path) -> list[str]:
    """R20 (FTF-H027-F8): the chart's kubeVersion covers the admission policy API it ships (GA from
    1.30): Chart.yaml says so, a render for 1.29.0 is refused on kubeVersion and 1.30.0 renders."""
    found = []
    declared = (yaml.safe_load((chart / "Chart.yaml").read_text(encoding="utf-8")) or {}).get(
        "kubeVersion"
    )
    if declared != KUBE_VERSION_REQUIRED:
        found.append(f"R20: Chart.yaml kubeVersion is {declared!r}, not {KUBE_VERSION_REQUIRED!r}")
    for version, refused in (("1.29.0", True), ("1.30.0", False)):
        cmd = render_cmd(["--kube-version", version], "render-check", VALUES)
        cmd[cmd.index(str(CHART))] = str(chart)
        out = run(cmd)
        if refused and (out.returncode == 0 or "kubeVersion" not in out.stderr):
            found.append(f"R20: a render for Kubernetes {version} is not refused on kubeVersion")
        if not refused and out.returncode != 0:
            found.append(
                f"R20: a render for Kubernetes {version} fails: {out.stderr.strip()[-200:]}"
            )
    return found


# FTF-H027-F7-F1: the refusals each chart fault must lose (labels of RENDER_REFUSALS rows).
METADATA_ROW_FAULTS: list[tuple[str, str, str, str]] = [
    (
        "the link-local entry narrowed from 169.254.0.0/16 to 169.254.169.254/32",
        '(list 2851995648 16 "169.254.0.0/16',
        '(list 2852039166 32 "169.254.0.0/16',
        "the provided network 169.254.170.0/24 (ECS task credentials, EKS Pod Identity)",
    ),
    (
        "the Azure WireServer entry removed",
        ' (list 2822734096 32 "168.63.129.16 (Azure WireServer)" "168.63.129.16")',
        "",
        "the provided network 168.63.129.16/32 (Azure WireServer)",
    ),
]


def chart_render(chart: Path, label: str) -> tuple[bool, bool]:
    """(refused with the row's refusal, rendered) for the RENDER_REFUSALS row `label` on `chart`."""
    extra, refusal = next((e, r) for lbl, e, r in RENDER_REFUSALS if lbl == label)
    cmd = render_cmd(extra, "render-check", VALUES_PROVIDED)
    cmd[cmd.index(str(CHART))] = str(chart)
    out = run(cmd)
    return out.returncode != 0 and refusal in out.stderr, out.returncode == 0


def metadata_faults_missed() -> int:
    """FTF-H027-F7-F1: each chart fault (a copy of the chart with its metadata entry narrowed or
    removed) renders a network the shipped chart refuses."""
    missed = 0
    for description, old, new, label in METADATA_ROW_FAULTS:
        with tempfile.TemporaryDirectory() as tmp:
            copy_ = Path(tmp) / "chart"
            shutil.copytree(CHART, copy_)
            helpers = copy_ / "templates" / "_helpers.tpl"
            text = helpers.read_text(encoding="utf-8")
            applies = text.count(old) == 1
            helpers.write_text(text.replace(old, new), encoding="utf-8")
            # RED: the shipped chart refuses the row, and the faulty copy renders it.
            red = applies and chart_render(CHART, label)[0] and chart_render(copy_, label)[1]
        print(
            f"ok   fault '{description}' -> RED (R12: {label})"
            if red
            else f"FAIL fault '{description}' not detected (applies={applies})"
        )
        missed += 0 if red else 1
    return missed


def kube_version_missed() -> int:
    """R20 on the chart, and its fault: a copy of the chart with kubeVersion lowered to 1.27."""
    found = kube_version_findings(CHART)
    print(
        f"{'ok  ' if not found else 'FAIL'} R20 the chart requires Kubernetes 1.30 (1.29 refused, 1.30 renders) {found}"
    )
    with tempfile.TemporaryDirectory() as tmp:
        copy_ = Path(tmp) / "chart"
        shutil.copytree(CHART, copy_)
        meta = copy_ / "Chart.yaml"
        meta.write_text(
            meta.read_text(encoding="utf-8").replace(KUBE_VERSION_REQUIRED, ">=1.27.0-0"),
            encoding="utf-8",
        )
        fault = kube_version_findings(copy_)
    print(
        "ok   fault 'kubeVersion lowered to 1.27' -> RED (R20)"
        if fault
        else "FAIL fault 'kubeVersion lowered to 1.27' not detected"
    )
    return (1 if found else 0) + (0 if fault else 1)


def f8_pod(name: str, namespace: str, privileged: bool) -> str:
    """A pod manifest: restricted, or the same pod privileged (its escalation guard removed)."""
    security = dict(PROBE_CONTAINER_SECURITY)
    if privileged:
        security = {"privileged": True}
    pod: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            **json.loads(json.dumps(PROBE_POD_SPEC)),
            "restartPolicy": "Never",
            "containers": [
                {"name": "c", "image": PY, "command": ["true"], "securityContext": security}
            ],
        },
    }
    if namespace != NAMESPACE:
        pod["spec"].pop("priorityClassName")
    return json.dumps(pod)


def f8_admit(name: str, namespace: str, privileged: bool) -> tuple[bool, str]:
    """(admitted, message) of a server-side dry-run create: every admission check runs, nothing is
    stored."""
    out = run(
        ["kubectl", "--context", f"kind-{CLUSTER}", "create", "--dry-run=server", "-f", "-"],
        inp=f8_pod(name, namespace, privileged),
        timeout=60,
    )
    return out.returncode == 0, (out.stdout + out.stderr).strip()


F8_TARGET = "f8-target"
F8_DEBUG = "f8-debug"


def f8_target(namespace: str) -> bool:
    """A running pod in `namespace` (restricted, sleeping); True once it is Ready (bounded)."""
    pod = json.loads(f8_pod(F8_TARGET, namespace, privileged=False))
    pod["spec"]["containers"][0]["command"] = ["sleep", "600"]
    ctx = ["kubectl", "--context", f"kind-{CLUSTER}", "-n", namespace]
    run([*ctx, "create", "-f", "-"], inp=json.dumps(pod), timeout=60)
    ready = run(
        [*ctx, "wait", "--for=condition=Ready", f"pod/{F8_TARGET}", "--timeout=180s"], timeout=200
    )
    return ready.returncode == 0


def f8_debug(namespace: str) -> tuple[bool, str]:
    """(attached, output) of `kubectl debug`: an ephemeral container (the restricted profile, so
    only the chart's policy can refuse it) on the running target pod."""
    out = run(
        [
            "kubectl",
            "--context",
            f"kind-{CLUSTER}",
            "-n",
            namespace,
            "debug",
            f"pod/{F8_TARGET}",
            f"--image={PY}",
            f"--container={F8_DEBUG}",
            "--profile=restricted",
            "--",
            "true",
        ],
        timeout=120,
    )
    return out.returncode == 0, (out.stdout + out.stderr).strip()


def f8_ephemeral(namespace: str) -> list[str]:
    """The names of the target pod's ephemeral containers."""
    out = run(
        ["kubectl", "--context", f"kind-{CLUSTER}", "-n", namespace]
        + ["get", "pod", F8_TARGET, "-o", "json"],
        timeout=60,
    )
    spec = (json.loads(out.stdout or "{}").get("spec") or {}) if out.returncode == 0 else {}
    return [str(c.get("name")) for c in spec.get("ephemeralContainers") or []]


def pod_security_live() -> None:
    """L28 (FTF-H027-F8)."""
    manifest = run(
        [
            "helm",
            "--kube-context",
            f"kind-{CLUSTER}",
            "get",
            "manifest",
            RELEASE,
            "--namespace",
            NAMESPACE,
        ],
        timeout=120,
    )
    docs = [d for d in yaml.safe_load_all(manifest.stdout) if d] if manifest.returncode == 0 else []
    accounts = sorted(render_service_accounts(docs))
    print(f"info L28 the installed release's ServiceAccounts: {accounts}")
    granted = f8_granted(accounts)
    live_check(
        "L28",
        "no ServiceAccount of the installed release (found from its manifest, `default` included) may create pods, pod-creating workloads or ephemeral containers, or alter the policies that confine them",
        len(docs) > 0 and {"default", "sovra-worker"} <= set(accounts) and not granted,
        {"accounts": accounts, "granted": granted, "helm": manifest.stderr[-300:]},
    )
    # Fault: one of them bound to `edit` in the namespace; the check sees its pod create.
    fault = accounts[-1] if accounts else "default"
    binding = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "f8-fault", "namespace": NAMESPACE},
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "edit"},
        "subjects": [{"kind": "ServiceAccount", "name": fault, "namespace": NAMESPACE}],
    }
    try:
        kube("apply", "-f", "-", inp=json.dumps(binding))
        seen = f8_granted([fault])
    finally:
        kube("delete", "rolebinding", "f8-fault", "--ignore-not-found")
    live_check(
        "L28",
        f"fault: {fault} bound to edit -> its pod create is seen",
        f8_fault_seen(seen, fault),
        seen,
    )
    live_check("L28", "the fault removed: nothing granted again", not f8_granted([fault]))
    # The chart's admission policy is installed and bound.
    present = [
        run(
            ["kubectl", "--context", f"kind-{CLUSTER}", "get", kind, PSA_POLICY, "-o", "name"],
            timeout=60,
        ).returncode
        == 0
        for kind in ("validatingadmissionpolicy", "validatingadmissionpolicybinding")
    ]
    live_check("L28", "the chart's pod-security policy and binding are installed", all(present))
    ok, message = f8_admit("f8-privileged", NAMESPACE, privileged=True)
    live_check(
        "L28",
        "a privileged pod is refused in the labelled namespace (Pod Security)",
        not ok and "violates PodSecurity" in message,
        message,
    )
    # FTF-H027-F7-F1 (F8-A1): a running pod to attach an ephemeral container to, started while
    # the namespace is labelled (restricted, its class).
    target_ready = f8_target(NAMESPACE)
    unlabel = ["kubectl", "--context", f"kind-{CLUSTER}", "label", "namespace", NAMESPACE]
    try:
        removed = run([*unlabel, f"{PSA_ENFORCE}-", f"{PSA_ENFORCE}-version-"], timeout=60)
        priv_ok, priv_message = f8_admit("f8-privileged", NAMESPACE, privileged=True)
        rest_ok, rest_message = f8_admit("f8-restricted", NAMESPACE, privileged=False)
        debug_ok, debug_message = f8_debug(NAMESPACE)
    finally:
        restored = run(
            [*unlabel, "--overwrite", f"{PSA_ENFORCE}=restricted", f"{PSA_ENFORCE}-version=latest"],
            timeout=60,
        )
    live_check(
        "L28",
        "label removed: the chart's policy refuses a privileged pod and a restricted pod alike",
        removed.returncode == 0
        and not priv_ok
        and PSA_POLICY_MESSAGE in priv_message
        and "PodSecurity" not in priv_message
        and not rest_ok
        and PSA_POLICY_MESSAGE in rest_message,
        {"unlabel": removed.stderr, "privileged": priv_message, "restricted": rest_message},
    )
    attached = f8_ephemeral(NAMESPACE)
    live_check(
        "L28",
        "label removed: the chart's policy refuses an ephemeral container on a running pod "
        "(kubectl debug), and none is attached",
        target_ready and not debug_ok and PSA_POLICY_MESSAGE in debug_message and attached == [],
        {"target_ready": target_ready, "debug": debug_message, "attached": attached},
    )
    kube("delete", "pod", F8_TARGET, "--ignore-not-found", "--wait=false")
    ns = json.loads(
        run(
            ["kubectl", "--context", f"kind-{CLUSTER}", "get", "namespace", NAMESPACE, "-o", "json"]
        ).stdout
        or "{}"
    )
    live_check(
        "L28",
        "the release namespace's restricted label is restored",
        restored.returncode == 0
        and (ns.get("metadata", {}).get("labels") or {}).get(PSA_ENFORCE) == "restricted",
        restored.stderr,
    )
    # Control: the same privileged pod in a namespace the policy does not bind is admitted, so the
    # refusal above is the chart's policy.
    try:
        run(
            ["kubectl", "--context", f"kind-{CLUSTER}", "create", "namespace", F8_UNBOUND],
            timeout=60,
        )
        ctl_ok, ctl_message = f8_admit("f8-privileged", F8_UNBOUND, privileged=True)
        ctl_target = f8_target(F8_UNBOUND)
        ctl_debug_ok, ctl_debug = f8_debug(F8_UNBOUND)
        ctl_attached = f8_ephemeral(F8_UNBOUND)
    finally:
        run(
            [
                "kubectl",
                "--context",
                f"kind-{CLUSTER}",
                "delete",
                "namespace",
                F8_UNBOUND,
                "--ignore-not-found",
                "--wait=false",
            ],
            timeout=60,
        )
    live_check(
        "L28",
        "control: the same privileged pod is admitted in a namespace the policy does not bind",
        ctl_ok,
        ctl_message,
    )
    live_check(
        "L28",
        "control: the same kubectl debug attaches an ephemeral container in that namespace",
        ctl_target
        and ctl_debug_ok
        and ctl_attached == [F8_DEBUG]
        and PSA_POLICY_MESSAGE not in ctl_debug,
        {"target_ready": ctl_target, "debug": ctl_debug, "attached": ctl_attached},
    )


# -- L29 (FTF-H027-F8-F1): Pod Security exemptions, observed by dry run -----------------------------


def psa_probe_selftest() -> int:
    """Static: the probe's judge and its walk over identities and RuntimeClasses, with a stand-in
    API server (infra/internal/psa_exemption_probe.py, the operator's script)."""
    missed = 0
    cases: list[tuple[str, dict[str, tuple[str, str]], list[str]]] = [
        (
            "everything refused by Pod Security or RBAC",
            {
                "identity:caller": (psa.POD_SECURITY, ""),
                "identity:serviceaccount/a": (psa.NO_POD_CREATE, ""),
            },
            [],
        ),
        (
            "an exempt RuntimeClass",
            {"identity:caller": (psa.POD_SECURITY, ""), "runtimeclass:x": (psa.ADMITTED, "")},
            ["runtimeclass:x: exempt (a privileged pod was admitted)"],
        ),
        (
            "an exempt identity",
            {"identity:caller": (psa.ADMITTED, "")},
            ["identity:caller: exempt (a privileged pod was admitted)"],
        ),
        (
            "a refusal for another reason is not judged",
            {"identity:caller": (psa.OTHER, "exceeded quota")},
            ["identity:caller: not judged (exceeded quota)"],
        ),
        (
            "the caller may not create pods: not judged",
            {"identity:caller": (psa.NO_POD_CREATE, "")},
            ["identity:caller: not judged (the caller may not create pods here)"],
        ),
        (
            "a RuntimeClass the caller could not create a pod for: not judged",
            {"identity:caller": (psa.POD_SECURITY, ""), "runtimeclass:x": (psa.NO_POD_CREATE, "")},
            ["runtimeclass:x: not judged (the caller may not create pods here)"],
        ),
        (
            "the RuntimeClasses could not be listed: not judged",
            {"identity:caller": (psa.POD_SECURITY, ""), "runtimeclasses": (psa.OTHER, "denied")},
            ["runtimeclasses: not judged (denied)"],
        ),
        (
            "no identity probed",
            {"runtimeclass:x": (psa.POD_SECURITY, "")},
            ["no identity was probed"],
        ),
    ]
    for label, results, want in cases:
        got = psa.findings(results)
        print(
            f"{'ok  ' if got == want else 'FAIL'} L29 self-test: {label} {got if got != want else ''}"
        )
        missed += 0 if got == want else 1
    classify = [
        ((0, "pod/x created (server dry run)"), psa.ADMITTED),
        (
            (
                1,
                'Error from server (Forbidden): pods "x" is forbidden: violates PodSecurity "restricted:latest": privileged',
            ),
            psa.POD_SECURITY,
        ),
        (
            (
                1,
                'Error from server (Forbidden): pods is forbidden: User "system:serviceaccount:s:a" cannot create resource "pods"',
            ),
            psa.NO_POD_CREATE,
        ),
        ((1, "Error from server (Forbidden): exceeded quota"), psa.OTHER),
    ]
    for (code, output), want_outcome in classify:
        got_outcome = psa.classify(code, output)
        ok = got_outcome == want_outcome
        print(f"{'ok  ' if ok else 'FAIL'} L29 self-test: classify {want_outcome} ({got_outcome})")
        missed += 0 if ok else 1
    asked: list[tuple[list[str], dict[str, Any] | None]] = []

    def server(args: Sequence[str], stdin: str | None) -> tuple[int, str]:
        asked.append((list(args), json.loads(stdin) if stdin else None))
        if "runtimeclasses" in args:
            return 0, json.dumps(
                {"items": [{"metadata": {"name": "a"}}, {"metadata": {"name": "b"}}]}
            )
        pod = json.loads(stdin or "{}")
        if pod.get("spec", {}).get("runtimeClassName") == "b":
            return 0, "pod/psa-exemption-probe created (server dry run)"
        if "--as" in args:
            return 1, 'pods is forbidden: User "x" cannot create resource "pods"'
        return (
            1,
            'pods "psa-exemption-probe" is forbidden: violates PodSecurity "restricted:latest"',
        )

    results = psa.probe(
        ["kubectl", "-n", "s"], "s", ["sa1", "sa2"], "img", "s-control", server, ["u1"]
    )
    want_results = {
        "identity:caller": psa.POD_SECURITY,
        "identity:serviceaccount/sa1": psa.NO_POD_CREATE,
        "identity:serviceaccount/sa2": psa.NO_POD_CREATE,
        "identity:user/u1": psa.NO_POD_CREATE,
        "runtimeclass:a": psa.POD_SECURITY,
        "runtimeclass:b": psa.ADMITTED,
    }
    creates = [a for a, pod in asked if pod is not None]
    ok = (
        {k: v[0] for k, v in results.items()} == want_results
        and psa.findings(results) == ["runtimeclass:b: exempt (a privileged pod was admitted)"]
        and all("--dry-run=server" in a for a in creates)
        and [a[a.index("--as") + 1] for a in creates if "--as" in a]
        == ["system:serviceaccount:s:sa1", "system:serviceaccount:s:sa2", "u1"]
        and all(
            pod["spec"]["containers"][0]["securityContext"] == {"privileged": True}
            and pod["spec"]["priorityClassName"] == "s-control"
            for _, pod in asked
            if pod is not None
        )
    )
    print(
        f"{'ok  ' if ok else 'FAIL'} L29 self-test: the walk (identities, every RuntimeClass, dry run only) {results if not ok else ''}"
    )
    missed += 0 if ok else 1
    return missed


def psa_exemption_live() -> None:
    """L29 (FTF-H027-F8-F1): with the operator's probe, every identity that could create pods in
    the release namespace (the installing user, every ServiceAccount the release names) and every
    RuntimeClass present is refused by Pod Security, except the one class the proof's API server
    exempts (the in-situ fault), which is found."""
    ctx = ["kubectl", "--context", f"kind-{CLUSTER}"]
    classes: list[dict[str, Any]] = [
        {
            "apiVersion": "node.k8s.io/v1",
            "kind": "RuntimeClass",
            "metadata": {"name": name},
            "handler": "runc",
        }
        for name in (PSA_EXEMPT_CLASS, PSA_PLAIN_CLASS)
    ]
    for rc in classes:
        run([*ctx, "apply", "-f", "-"], inp=json.dumps(rc), timeout=60)
    manifest = run(
        [
            "helm",
            "--kube-context",
            f"kind-{CLUSTER}",
            "get",
            "manifest",
            RELEASE,
            "--namespace",
            NAMESPACE,
        ],
        timeout=120,
    )
    docs = [d for d in yaml.safe_load_all(manifest.stdout) if d] if manifest.returncode == 0 else []
    accounts = sorted(render_service_accounts(docs))
    try:
        results = psa.probe(
            [*ctx, "-n", NAMESPACE],
            NAMESPACE,
            accounts,
            PY,
            f"{RELEASE}-control",
            users=psa.CONTROLLERS,
        )
    finally:
        for rc in classes:
            run(
                [*ctx, "delete", "runtimeclass", rc["metadata"]["name"], "--ignore-not-found"],
                timeout=60,
            )
    outcomes = {k: v[0] for k, v in results.items()}
    print(f"info L29 probe outcomes: {outcomes}")
    live_check(
        "L29",
        "the installing user and every release ServiceAccount (from its manifest) are refused by Pod Security or may not create pods",
        outcomes.get("identity:caller") == psa.POD_SECURITY
        and {"default", "sovra-worker"} <= set(accounts)
        and all(
            outcomes.get(f"identity:serviceaccount/{a}") in (psa.POD_SECURITY, psa.NO_POD_CREATE)
            for a in accounts
        ),
        {k: v for k, v in results.items() if k.startswith("identity:")},
    )
    live_check(
        "L29",
        "the controllers that create workload pods reach admission and are refused by Pod Security",
        all(outcomes.get(f"identity:user/{u}") == psa.POD_SECURITY for u in psa.CONTROLLERS),
        {k: v for k, v in results.items() if k.startswith("identity:user/")},
    )
    live_check(
        "L29",
        f"a RuntimeClass the API server does not exempt ({PSA_PLAIN_CLASS}) is refused by Pod Security",
        outcomes.get(f"runtimeclass:{PSA_PLAIN_CLASS}") == psa.POD_SECURITY,
        results.get(f"runtimeclass:{PSA_PLAIN_CLASS}"),
    )
    found = psa.findings(results)
    live_check(
        "L29",
        f"fault (the API server exempts {PSA_EXEMPT_CLASS}): the probe finds exactly that class",
        found == [f"runtimeclass:{PSA_EXEMPT_CLASS}: exempt (a privileged pod was admitted)"],
        {"findings": found, "outcomes": outcomes},
    )


# -- L20 (FTF-R008-P2c-S): live serving protection ------------------------------------------------
#
# The serving workload is the FTF-1003 BYOC serving front, the real serving pod entry and the real
# controller (ServingKubernetesProvider: FTF-0805 admission, the durable lease, the signed Job),
# with the TEST-ONLY stand-in engine of the FTF-1003-P4 proof injected as its pod entry
# (tests/tasks/ftf_1003_pod_stand_in.py): the chart has no serving workload, and no CPU engine is
# built here. The GPU node's `nvidia.com/gpu` is SIMULATED by this test alone (a node status patch
# on the kind cluster, the node labelled SIM_GPU_LABEL); the chart never advertises a GPU (R14).

SIM_GPU_LABEL = "sovra.dev/simulated-gpu"
GPU_RESOURCE = "nvidia.com/gpu"
# The GPUs the test advertises on the GPU node: one per training pod of each phase (the training
# class quota admits two GPUs).
L20_GPUS = 2
# The serving pod's CPU request (the FTF-1003-P4 proof's own size).
L20_SERVING_CPU_M = 500
# The serving pod's weights claim (a local volume: it binds to the node its writer ran on).
L20_CLAIM = "sovra-weights"
L20_CLIENT = "l20-client"
L20_POSTGRES = "sovra-l20-postgres"
L20_STOP = "/tmp/l20-stop"
# A training pod's stand-in command: holds its place on the node (the worker's own command needs a
# real GPU, and no product code instantiates the template yet: FTF-0801), with `argv[1]` processes
# busy (phase A's pod keeps one core busy: the 4-CPU runner hosts the whole cluster). It ends on
# SIGTERM (as PID 1 it would ignore SIGTERM without a handler), as a preempted trainer is ended.
TRAINING_HOLD = """\
import os, signal, sys, time
kids = []
def end(*_):
    for pid in kids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    os._exit(143)
signal.signal(signal.SIGTERM, end)
print("SIMULATED GPU: training placement stand-in holding its place", flush=True)
busy = int(sys.argv[1])
for _ in range(max(busy - 1, 0)):
    pid = os.fork()
    if pid == 0:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        while True:
            pass
    kids.append(pid)
while busy:
    pass
time.sleep(3600)
"""
# The declared client's request loop: the authenticated front (`/v1/models` with the key), twice a
# second, each request bounded at 5 s, until the stop file appears (or 900 s). One JSON line per
# request; the program (it carries the key) reaches Python on stdin, never on a command line.
LOAD_LOOP = """\
import json, os, time, urllib.error, urllib.request
URL, KEY, STOP = {url!r}, {key!r}, {stop!r}
try:
    os.remove(STOP)
except FileNotFoundError:
    pass
end = time.time() + 900
while time.time() < end and not os.path.exists(STOP):
    request = urllib.request.Request(URL, headers={{"Authorization": "Bearer " + KEY}})
    began = time.time()
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            code, error = answer.status, ""
    except urllib.error.HTTPError as exc:
        code, error = exc.code, ""
    except Exception as exc:
        code, error = 0, type(exc).__name__
    print(json.dumps({{"t": began, "code": code, "error": error, "s": round(time.time() - began, 3)}}), flush=True)
    time.sleep(0.5)
print(json.dumps({{"end": time.time()}}), flush=True)
"""


def cpu_millis(quantity: object) -> int:
    """A Kubernetes CPU quantity in millicores, rounded up as the scheduler counts it ("250m",
    "2", "0.5", "1500000n", "100u"); absent is 0. Anything else stops the run (never guessed)."""
    if quantity is None or quantity == "":
        return 0
    text = str(quantity)
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([num]?)", text)
    if not match:
        raise ValueError(f"not a CPU quantity: {text!r}")
    from decimal import ROUND_CEILING, Decimal

    scale = {"": Decimal(1000), "m": Decimal(1), "u": Decimal("0.001"), "n": Decimal("0.000001")}
    value = Decimal(match.group(1)) * scale[match.group(2)]
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def pod_cpu_request(spec: dict[str, Any]) -> int:
    """A pod's effective CPU request as the scheduler counts it: its containers (plus sidecar
    init containers) or its largest init container, whichever is more, plus its overhead."""

    def req(container: dict[str, Any]) -> int:
        return cpu_millis(((container.get("resources") or {}).get("requests") or {}).get("cpu"))

    sidecars = 0
    init_peak = 0
    for init in spec.get("initContainers") or []:
        if init.get("restartPolicy") == "Always":
            sidecars += req(init)
        else:
            init_peak = max(init_peak, sidecars + req(init))
    running = sidecars + sum(req(c) for c in spec.get("containers") or [])
    return max(running, init_peak) + cpu_millis((spec.get("overhead") or {}).get("cpu"))


def on_node(pods: list[dict[str, Any]], node: str) -> list[dict[str, Any]]:
    """The pods the scheduler counts on `node`: bound to it and not finished (a terminating pod
    still holds its place until it is gone)."""
    return [
        p
        for p in pods
        if (p.get("spec") or {}).get("nodeName") == node
        and (p.get("status") or {}).get("phase") not in ("Succeeded", "Failed")
    ]


def free_cpu(node: dict[str, Any], pods: list[dict[str, Any]]) -> int:
    """The node's allocatable CPU less every counted pod's request (millicores)."""
    name = node["metadata"]["name"]
    allocatable = cpu_millis(node["status"]["allocatable"].get("cpu"))
    return allocatable - sum(pod_cpu_request(p["spec"]) for p in on_node(pods, name))


def below_priority(pods: list[dict[str, Any]], node: str, priority: int) -> int:
    """The CPU held on `node` by pods of a lower priority than `priority`: the scheduler takes
    those before any pod of that priority when it preempts."""
    return sum(
        pod_cpu_request(p["spec"])
        for p in on_node(pods, node)
        if int((p.get("spec") or {}).get("priority") or 0) < priority
    )


def watched(text: str) -> list[dict[str, Any]]:
    """The objects a `kubectl get -w -o json` printed (concatenated JSON documents)."""
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    i = 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return found
        try:
            obj, i = decoder.raw_decode(text, i)
        except ValueError:
            return found  # a document cut off when the watch was stopped
        if isinstance(obj, dict):
            found.append(obj)


def disruptions(objects: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Pod name -> its DisruptionTarget condition (status True), as any watched version had it."""
    found: dict[str, dict[str, Any]] = {}
    for obj in objects:
        for cond in (obj.get("status") or {}).get("conditions") or []:
            if cond.get("type") == "DisruptionTarget" and cond.get("status") == "True":
                found.setdefault(obj.get("metadata", {}).get("name", ""), cond)
    return found


def undisturbed(objects: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
    """The serving pod over the saturation, from every version the watch saw: one pod (one uid),
    never marked for disruption, never deleted, no container restarted, and Ready never lost
    once it was Ready."""
    uids = {o.get("metadata", {}).get("uid") for o in objects}
    ready_seen, lost = False, False
    restarts = 0
    deleted = False
    for o in objects:
        status = o.get("status") or {}
        ready = any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in status.get("conditions") or []
        )
        lost = lost or (ready_seen and not ready)
        ready_seen = ready_seen or ready
        restarts = max(
            [restarts, *(c.get("restartCount", 0) for c in status.get("containerStatuses") or [])]
        )
        deleted = deleted or bool(o.get("metadata", {}).get("deletionTimestamp"))
    detail = {
        "versions": len(objects),
        "uids": sorted(str(u) for u in uids),
        "disrupted": disruptions(objects),
        "deleted": deleted,
        "restarts": restarts,
        "ready_lost": lost,
    }
    ok = (
        len(uids) == 1
        and bool(objects)
        and ready_seen
        and not lost
        and not detail["disrupted"]
        and not deleted
        and restarts == 0
    )
    return ok, detail


def load_verdict(
    lines: list[str], saturated: float, relieved: float
) -> tuple[bool, dict[str, Any]]:
    """The client loop's requests: every one answered 200, with answers before the saturation,
    during it (at least ten) and after it, and the loop ended by the stop file."""
    records = [json.loads(line) for line in lines if line.startswith("{")]
    requests = [r for r in records if "code" in r]
    failed = [r for r in requests if r["code"] != 200]
    before = sum(1 for r in requests if r["t"] < saturated)
    during = sum(1 for r in requests if saturated <= r["t"] < relieved)
    after = sum(1 for r in requests if r["t"] >= relieved)
    ended = any("end" in r for r in records)
    detail = {
        "requests": len(requests),
        "before": before,
        "during": during,
        "after": after,
        "failed": failed[:5],
        "slowest_s": max((r["s"] for r in requests), default=None),
        "ended": ended,
    }
    return (not failed and before >= 1 and during >= 10 and after >= 1 and ended), detail


def job_failed_not_succeeded(job: dict[str, Any]) -> bool:
    """The Job reports failure (condition Failed) and never success (no Complete condition, no
    succeeded pod)."""
    status = job.get("status") or {}
    conditions = {
        c.get("type"): c.get("status") for c in status.get("conditions") or [] if c.get("type")
    }
    return (
        conditions.get("Failed") == "True"
        and conditions.get("Complete") != "True"
        and not status.get("succeeded")
    )


def serving_protection_selftest() -> int:
    """Static (FTF-R008-P2c-S): L20's own arithmetic and verdicts, each shown able to fail."""
    missed = 0

    def report(ok: bool, label: str) -> None:
        nonlocal missed
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
        missed += 0 if ok else 1

    report(
        [cpu_millis(q) for q in ("250m", "2", "0.5", "1500000n", "100u", None, "1.0001")]
        == [250, 2000, 500, 2, 1, 0, 1001],
        "L20 CPU quantities in millicores, rounded up as the scheduler counts them",
    )
    try:
        cpu_millis("2Gi")
        report(False, "fault 'a memory quantity read as CPU' -> RED (L20)")
    except ValueError:
        report(True, "fault 'a memory quantity read as CPU' -> RED (L20)")
    spec: dict[str, Any] = {
        "initContainers": [
            {"resources": {"requests": {"cpu": "1"}}},
            {"restartPolicy": "Always", "resources": {"requests": {"cpu": "100m"}}},
        ],
        "containers": [{"resources": {"requests": {"cpu": "300m"}}}, {}],
        "overhead": {"cpu": "10m"},
    }
    report(pod_cpu_request(spec) == 1010, "L20 a pod's effective request (init peak + overhead)")
    spec["initContainers"][0]["resources"]["requests"]["cpu"] = "100m"
    report(pod_cpu_request(spec) == 410, "L20 a pod's effective request (containers + sidecar)")
    node = {"metadata": {"name": "gpu"}, "status": {"allocatable": {"cpu": "4"}}}

    def pod(node_name: str, cpu: str, phase: str = "Running", priority: int = 0) -> dict:
        return {
            "spec": {
                "nodeName": node_name,
                "priority": priority,
                "containers": [{"resources": {"requests": {"cpu": cpu}}}],
            },
            "status": {"phase": phase},
        }

    pods = [
        pod("gpu", "1"),
        pod("gpu", "500m", priority=10000),
        pod("other", "2"),
        pod("gpu", "1", "Succeeded"),
        pod("gpu", "250m", "Pending", 900000),
    ]
    report(free_cpu(node, pods) == 2250, "L20 the node's free CPU counts only its live pods")
    report(
        free_cpu(node, [*pods[:3], pod("gpu", "1", "Running")]) != 2250,
        "fault 'a finished pod still counted' -> RED (L20)",
    )
    report(below_priority(pods, "gpu", 10000) == 1000, "L20 the CPU held below training's priority")
    stream = json.dumps({"metadata": {"name": "a"}}, indent=2) + "\n" + json.dumps({"x": 1})
    report(len(watched(stream + '\n{"cut')) == 2, "L20 a watch stream's objects (one cut off)")

    def version(uid: str, ready: bool, extra: dict | None = None) -> dict:
        status: dict[str, Any] = {
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [{"restartCount": 0}],
        }
        meta: dict[str, Any] = {"name": "serve", "uid": uid}
        obj = {"metadata": meta, "status": status}
        for key, value in (extra or {}).items():
            (meta if key == "deletionTimestamp" else status)[key] = value
        return obj

    calm = [version("u1", False), version("u1", True), version("u1", True)]
    report(undisturbed(calm)[0], "L20 a serving pod that stayed in place reads undisturbed")
    marked = version("u1", True)
    marked["status"]["conditions"].append(
        {"type": "DisruptionTarget", "status": "True", "reason": "PreemptionByScheduler"}
    )
    for label, history in (
        ("a serving pod marked for disruption", [*calm, marked]),
        ("a serving pod replaced (another uid)", [*calm, version("u2", True)]),
        ("a serving pod that lost Ready", [*calm, version("u1", False)]),
        (
            "a serving pod being deleted",
            [*calm, version("u1", True, {"deletionTimestamp": "2026-12-09T00:00:00Z"})],
        ),
        (
            "a serving container restarted",
            [*calm, version("u1", True, {"containerStatuses": [{"restartCount": 1}]})],
        ),
        ("no version of the serving pod seen", []),
    ):
        report(not undisturbed(history)[0], f"fault '{label}' -> RED (L20)")
    report(
        disruptions([marked]) == {"serve": marked["status"]["conditions"][-1]},
        "L20 a pod's disruption condition is read with its reason",
    )

    def line(t: float, code: int = 200) -> str:
        return json.dumps({"t": t, "code": code, "error": "", "s": 0.01})

    good = [line(1), *(line(10 + i) for i in range(12)), line(30), '{"end": 31}']
    report(load_verdict(good, 5, 25)[0], "L20 the client loop answered before, during and after")
    for label, lines in (
        ("one request failing during the saturation", [*good[:5], line(16, 503), *good[5:]]),
        ("a request that never connected", [*good[:5], line(16, 0), *good[5:]]),
        ("no request after the saturation", [*good[:-2], '{"end": 31}']),
        ("no request before the saturation", good[1:]),
        ("too few requests during the saturation", [good[0], *good[1:4], *good[-2:]]),
        ("a loop that never reached its stop", good[:-1]),
    ):
        report(not load_verdict(lines, 5, 25)[0], f"fault '{label}' -> RED (L20)")
    failed = {"status": {"conditions": [{"type": "Failed", "status": "True"}], "failed": 1}}
    report(job_failed_not_succeeded(failed), "L20 a preempted training Job reads failed")
    for label, job in (
        (
            "a preempted Job read as complete",
            {"status": {"conditions": [{"type": "Complete", "status": "True"}], "succeeded": 1}},
        ),
        ("a Job still running read as failed", {"status": {"active": 1}}),
        ("a failed Job that also succeeded", {"status": {**failed["status"], "succeeded": 1}}),
    ):
        report(not job_failed_not_succeeded(job), f"fault '{label}' -> RED (L20)")
    return missed


def _proof_module(name: str, rel: str) -> Any:
    """Another task's proof module, loaded by path (its helpers are reused, not copied)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def kctl(
    *args: str, timeout: float = 300, inp: str | None = None
) -> subprocess.CompletedProcess[str]:
    """kubectl on the proof cluster, no default namespace."""
    return run(["kubectl", "--context", f"kind-{CLUSTER}", *args], timeout=timeout, inp=inp)


def gpu_node() -> str:
    out = kctl("get", "nodes", "-l", "sovra.dev/gpu-node=true", "-o", "name").stdout.split()
    if len(out) != 1:
        raise SystemExit(f"L20: not exactly one GPU node: {out}")
    return out[0].split("/", 1)[1]


def simulate_gpu(node: str, count: int) -> dict[str, Any]:
    """SIMULATED GPU (test only, Law 11): advertise `count` nvidia.com/gpu on the kind GPU node by
    a node status patch and label it SIM_GPU_LABEL. Refused anywhere but this proof's own kind
    cluster; count 0 removes it."""
    if not node.startswith(f"{CLUSTER}-"):
        raise SystemExit(f"L20: the simulated GPU is refused outside kind-{CLUSTER} ({node})")
    path = "/status/{}/nvidia.com~1gpu"
    if count:
        ops = [
            {"op": "add", "path": path.format(f), "value": str(count)}
            for f in ("capacity", "allocatable")
        ]
        kctl("label", "node", node, f"{SIM_GPU_LABEL}=true", "--overwrite")
    else:
        # One patch per field: a field the kubelet already dropped must not keep the other.
        ops = [{"op": "remove", "path": path.format(f)} for f in ("capacity", "allocatable")]
        kctl("label", "node", node, f"{SIM_GPU_LABEL}-")
    for patch in [ops] if count else [[op] for op in ops]:
        kctl("patch", "node", node, "--subresource=status", "--type=json", "-p", json.dumps(patch))
    deadline = time.monotonic() + 90
    obj: dict[str, Any] = {}
    while time.monotonic() < deadline:
        obj = json.loads(kctl("get", "node", node, "-o", "json").stdout or "{}")
        have = (obj.get("status") or {}).get("allocatable", {}).get(GPU_RESOURCE)
        if (have == str(count)) if count else have is None:
            break
        time.sleep(3)
    return obj


def node_and_pods(node: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    obj = json.loads(kctl("get", "node", node, "-o", "json").stdout or "{}")
    pods = json.loads(
        kctl("get", "pods", "-A", "--field-selector", f"spec.nodeName={node}", "-o", "json").stdout
        or "{}"
    ).get("items", [])
    return obj, pods


def steady_free(node: str) -> tuple[int, list[dict[str, Any]]]:
    """The node's free CPU once two reads 5 s apart agree (pods still starting or ending settle
    first); at most 120 s."""
    last = None
    deadline = time.monotonic() + 120
    while True:
        obj, pods = node_and_pods(node)
        free = free_cpu(obj, pods)
        if free == last or time.monotonic() > deadline:
            return free, pods
        last = free
        time.sleep(5)


def training_job(job: str, cpu_m: int, burn: int) -> None:
    """A Job from the chart's training PodTemplate as it is in the cluster (its class, account,
    mounts, node selector and one GPU), sized to `cpu_m` and holding its place with TRAINING_HOLD
    (marked simulated: the GPU it is given is the test's)."""

    def place(spec: dict[str, Any]) -> None:
        c = spec["containers"][0]
        c["command"] = ["python", "-c", TRAINING_HOLD, str(burn)]
        c["args"] = []
        amounts = {"cpu": f"{cpu_m}m", "memory": "192Mi", GPU_RESOURCE: "1"}
        c["resources"] = {"requests": dict(amounts), "limits": dict(amounts)}
        c.setdefault("env", []).append({"name": "SOVRA_SIMULATED_GPU", "value": "true"})

    job_from_template(
        "training-worker", job, [], place, {SIM_GPU_LABEL: "true", "sovra.dev/l20": job}
    )


def pod_of_job(job: str) -> dict[str, Any]:
    items = json.loads(
        kube("get", "pods", "-l", f"job-name={job}", "-o", "json").stdout or "{}"
    ).get("items", [])
    return items[0] if items else {}


def wait_running(job: str, seconds: int = 240) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    pod: dict[str, Any] = {}
    while time.monotonic() < deadline:
        pod = pod_of_job(job)
        if (pod.get("status") or {}).get("phase") == "Running":
            return pod
        time.sleep(3)
    return pod


def watch(namespace: str, selector: str, out: Path) -> subprocess.Popen[bytes]:
    """`kubectl get pods -w -o json` into a file (a pipe would fill and stall the watch)."""
    handle = out.open("wb")
    return subprocess.Popen(
        [
            "kubectl",
            "--context",
            f"kind-{CLUSTER}",
            "-n",
            namespace,
            "get",
            "pods",
            "-l",
            selector,
            "-w",
            "-o",
            "json",
        ],
        stdout=handle,
        stderr=subprocess.DEVNULL,
    )


def stop_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()


def serving_image(p4: Any, fx: Any, tag: str) -> str:
    """The FTF-1003-P4 test image (this tree's worker code, the stand-in entry, the fixture
    weights; the one third-party package installed offline from locked wheels), built as that
    proof builds it but loaded into kind (no registry) and named by the digest the nodes hold."""
    context = Path(tempfile.mkdtemp(prefix="l20-image-"))
    skip = shutil.ignore_patterns(".venv", "__pycache__", "*.pyc", "vllm_engine")
    shutil.copytree(ROOT / "workers", context / "workers", ignore=skip)
    shutil.copytree(ROOT / "packages", context / "packages", ignore=skip)
    shutil.copytree(ROOT / "apps/api/app", context / "apps/api/app", ignore=skip)
    (context / "tests/tasks").mkdir(parents=True)
    for name in ("ftf_1003_stand_in_engine.py", "ftf_1003_pod_stand_in.py"):
        shutil.copy(ROOT / "tests/tasks" / name, context / "tests/tasks" / name)
    shutil.copytree(fx.root, context / "fixture")
    wheels = run(
        [
            "uvx",
            "pip",
            "download",
            "--quiet",
            "--only-binary=:all:",
            "--python-version",
            "3.13",
            "--platform",
            "manylinux_2_28_x86_64",
            "--platform",
            "manylinux_2_17_x86_64",
            "--implementation",
            "cp",
            "-d",
            str(context / "wheels"),
            *p4.SQLALCHEMY,
        ],
        timeout=600,
    )
    if wheels.returncode != 0:
        raise SystemExit(f"L20: wheel download failed: {wheels.stderr[-1500:]}")
    (context / "Dockerfile").write_text(
        f"FROM {p4.BASE_IMAGE}\n"
        "COPY wheels /wheels\n"
        f"RUN pip install --no-cache-dir --no-index --find-links /wheels {' '.join(p4.SQLALCHEMY)} && rm -rf /wheels\n"
        "WORKDIR /app\n"
        "COPY workers /app/workers\nCOPY packages /app/packages\nCOPY apps /app/apps\nCOPY tests /app/tests\n"
        "COPY fixture /fixture\n"
        "ENV PYTHONPATH=/app:/app/apps/api PYTHONDONTWRITEBYTECODE=1\n"
        "USER 65534\n",
        encoding="utf-8",
    )
    image = f"sovra-l20-serving:{tag}"
    built = run(["docker", "build", "-q", "-t", image, str(context)], timeout=900)
    if built.returncode != 0:
        raise SystemExit(f"L20: serving image build failed: {built.stderr[-2000:]}")
    run(["kind", "load", "docker-image", image, "--name", CLUSTER], timeout=900, check=True)
    return f"sovra-l20-serving@{node_digest(image)}"


def start_postgres(tmp: Path) -> None:
    """A Postgres for the serving record and the job lease (the FTF-1003-P4 job's pinned image),
    started by this test with `docker run`; its passwords are generated here and reach Docker in an
    env file, never on a command line."""
    migrate_pw, app_pw = secrets.token_hex(16), secrets.token_hex(16)
    env_file = tmp / "postgres.env"
    env_file.touch(mode=0o600)
    env_file.write_text(
        f"POSTGRES_USER=sovra_migrate\nPOSTGRES_PASSWORD={migrate_pw}\nPOSTGRES_DB=sovra_l20\n",
        encoding="utf-8",
    )
    run(["docker", "rm", "-f", L20_POSTGRES], timeout=60)
    started = run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            L20_POSTGRES,
            "--env-file",
            str(env_file),
            "-p",
            "127.0.0.1:55432:5432",
            "postgres@sha256:075f7ba66bc9b3ce7d6b8b635208ff61cd7cf1a67d71ec530eec5d7ae0cbe571",
        ],
        timeout=300,
    )
    env_file.unlink()
    if started.returncode != 0:
        raise SystemExit(f"L20: Postgres did not start: {started.stderr[-1000:]}")
    url = f"postgresql+psycopg://sovra_migrate:{migrate_pw}@127.0.0.1:55432/sovra_l20"
    from sqlalchemy import create_engine, text

    engine = create_engine(url)
    deadline = time.monotonic() + 120
    while True:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            break
        except Exception as exc:  # noqa: BLE001 - not up yet (the image restarts once after init)
            if time.monotonic() > deadline:
                raise SystemExit(f"L20: Postgres not reachable: {type(exc).__name__}") from exc
            time.sleep(2)
    engine.dispose()
    os.environ["SOVRA_DATABASE_URL"] = url
    os.environ["SOVRA_APP_DB_PASSWORD"] = app_pw


def bao_binary(tag: str, tmp: Path) -> str:
    """The OpenBao binary of the image this run built (the same pinned source build), copied out
    for the throwaway dev server that holds the job identity key (as the FTF-0804 / FTF-1003-P4
    proofs run it)."""
    name = "sovra-l20-bao"
    run(["docker", "rm", "-f", name], timeout=60)
    run(["docker", "create", "--name", name, f"{BUILT['openbao']}:{tag}"], timeout=120, check=True)
    target = tmp / "bao"
    run(["docker", "cp", f"{name}:/usr/local/bin/bao", str(target)], timeout=120, check=True)
    run(["docker", "rm", "-f", name], timeout=60)
    target.chmod(0o755)
    version = run([str(target), "version"], timeout=60)
    if version.returncode != 0:
        raise SystemExit(f"L20: the OpenBao binary does not run here: {version.stderr[-500:]}")
    return str(target)


def prepare_serving_namespace(p4: Any, image: str, node: str) -> tuple[str, str]:
    """FTF-0805's admitted namespace (the proof's own setup), the endpoint key Secret, the weights
    claim written by a pod on the GPU node (a local volume: every serving pod of this claim lands
    there), and the declared client on another node."""
    psi = p4.psi
    allowed_ip, denied_ip = psi.setup_namespace(CLUSTER)
    ns = psi.NS
    kctl(
        "label",
        "namespace",
        ns,
        f"sovra.io/organization-id={p4.ORG}",
        f"sovra.io/project-id={p4.PROJECT}",
        "--overwrite",
    )
    kctl(
        "apply",
        "-f",
        "-",
        inp=json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "serving-key", "namespace": ns},
                "stringData": {"api-key": p4.KEY},
            }
        ),
    )
    claim, writer = p4.weights_manifests(image, L20_CLAIM, p4.COPY)
    writer["spec"]["nodeSelector"] = {"kubernetes.io/hostname": node}
    client = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": L20_CLIENT,
            "namespace": p4.CLIENT_NS,
            "labels": {"app": "support-agent"},
        },
        "spec": {
            # Off the GPU node: the saturation there is training's alone.
            "affinity": {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {
                                "matchExpressions": [
                                    {"key": "sovra.dev/gpu-node", "operator": "DoesNotExist"}
                                ]
                            }
                        ]
                    }
                }
            },
            "containers": [
                {
                    "name": "c",
                    "image": image,
                    "command": ["python", "-c", "import time; time.sleep(100000)"],
                    "resources": p4.SMALL,
                }
            ],
        },
    }
    for manifest in (
        claim,
        writer,
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": p4.CLIENT_NS}},
        client,
    ):
        kctl("apply", "-f", "-", inp=json.dumps(manifest))
    kctl(
        "-n",
        ns,
        "wait",
        "--for=jsonpath={.status.phase}=Succeeded",
        f"pod/{L20_CLAIM}-writer",
        "--timeout=300s",
        timeout=330,
    )
    kctl("-n", ns, "delete", "pod", f"{L20_CLAIM}-writer", "--wait=true")
    kctl(
        "-n",
        p4.CLIENT_NS,
        "wait",
        "--for=condition=Ready",
        f"pod/{L20_CLIENT}",
        "--timeout=300s",
        timeout=330,
    )
    return f"{allowed_ip}:8080", f"{denied_ip}:8080"


def serving_settings(image: str, ns: str, allowed: str, denied: str, p4: Any) -> Any:
    """The serving declaration as an operator gives it (SOVRA_SERVING_BYOC_*), its class included:
    the PriorityClass reaches the pod from configuration only."""
    from workers.deploy.byoc_serving import ByocServingSettings

    return ByocServingSettings.from_environment(
        {
            "SOVRA_SERVING_BYOC_IMAGE": image,
            "SOVRA_SERVING_ENGINE_PORT": "8000",
            "SOVRA_SERVING_PORT": "8100",
            "SOVRA_SERVING_BYOC_WEIGHTS_CLAIM": L20_CLAIM,
            "SOVRA_SERVING_BYOC_KEY_SECRET": "serving-key",
            "SOVRA_SERVING_BYOC_KEY_SECRET_KEY": "api-key",
            "SOVRA_SERVING_BYOC_CLIENT_NAMESPACE_LABELS": f"kubernetes.io/metadata.name={p4.CLIENT_NS}",
            "SOVRA_SERVING_BYOC_CLIENT_POD_LABELS": "app=support-agent",
            "SOVRA_SERVING_BYOC_MAX_SERVING_SECONDS": "3600",
            "SOVRA_SERVING_BYOC_CPU_MILLICORES": str(L20_SERVING_CPU_M),
            "SOVRA_SERVING_BYOC_MEMORY_MIB": "256",
            "SOVRA_SERVING_BYOC_EPHEMERAL_MIB": "256",
            "SOVRA_SERVING_BYOC_GPU_COUNT": "0",
            "SOVRA_SERVING_STARTUP_TIMEOUT_S": "300",
            "SOVRA_SERVING_PROBE_INTERVAL_S": "3",
            "SOVRA_SERVING_BYOC_PRIORITY_CLASS": f"{RELEASE}-serving",
        }
    )


def serving_pod(ns: str, lease: str) -> dict[str, Any]:
    items = json.loads(
        kctl("-n", ns, "get", "pods", "-l", f"sovra.io/lease-id={lease}", "-o", "json").stdout
        or "{}"
    ).get("items", [])
    return items[0] if items else {}


def class_value(name: str) -> int:
    out = kctl("get", "priorityclass", f"{RELEASE}-{name}", "-o", "jsonpath={.value}").stdout
    return int(out or -1)


def serving_protection_live(tag: str, extra: list[str]) -> None:
    """L20 (FTF-R008-P2c-S). Training-class pods from the chart's own template saturate the GPU
    node while the serving pod (the real controller's, serving class) answers its declared client:
    (1) the serving pod is neither evicted nor preempted, (2) the front answers every request
    before, during and after, (3) a training pod beyond capacity stays Pending and never displaces
    serving; then (4) serving started on a node already full of training pods preempts one: that
    pod carries the cluster's DisruptionTarget condition, its Job fails (never succeeds) and serving
    becomes ready. Stand-in engine and simulated GPU, both labelled (see the section comment)."""
    print(
        "info L20 serving workload: the FTF-1003 serving front, serving pod entry and controller "
        "with the TEST-ONLY STAND-IN ENGINE (tests/tasks/ftf_1003_pod_stand_in.py); the GPU node's "
        f"{GPU_RESOURCE} is SIMULATED by this test (node status patch, label {SIM_GPU_LABEL})",
        flush=True,
    )
    p4 = _proof_module("ftf1003p4_for_l20", "tests/integration/test_ftf_1003_p4_byoc_serving.py")
    p4.CLUSTER, p4.CONTEXT = CLUSTER, f"kind-{CLUSTER}"
    b804, p2i, p1 = p4.b804, p4.p2i, p4.p1
    ns = p4.NS
    node = gpu_node()
    tmp = Path(tempfile.mkdtemp(prefix="l20-"))
    procs: list[subprocess.Popen[bytes] | None] = []
    bao: subprocess.Popen[str] | None = None
    fx = None
    cert_file = os.environ.get("SSL_CERT_FILE")
    try:
        kube("delete", "job", "-l", "sovra.dev/probe=classes", "--wait=true", timeout=180)
        sim = simulate_gpu(node, L20_GPUS)
        live_check(
            "L20",
            f"[simulated GPU] the GPU node advertises {L20_GPUS} {GPU_RESOURCE}, labelled {SIM_GPU_LABEL} (a test patch; the chart advertises none)",
            sim.get("status", {}).get("allocatable", {}).get(GPU_RESOURCE) == str(L20_GPUS)
            and sim.get("metadata", {}).get("labels", {}).get(SIM_GPU_LABEL) == "true",
            sim.get("status", {}).get("allocatable"),
        )
        # The training class admits one pod in CI (L18); L20 needs two at a time.
        helm("upgrade", tag, [*extra, "--set-string", "classes.quotas.training.pods=2"])
        quota = kube(
            "get", "resourcequota", f"{RELEASE}-class-training", "-o", "jsonpath={.spec.hard.pods}"
        ).stdout
        live_check(
            "L20", "the training class quota admits two pods (helm upgrade)", quota == "2", quota
        )
        fx = p1.Fixture()
        image = serving_image(p4, fx, tag)
        start_postgres(tmp)
        os.environ["SOVRA_BAO_BINARY"] = bao_binary(tag, tmp)
        owner, bao = b804.start_backends(tmp / "bao-data")
        for failure in b804._failures:
            live_check("L20", f"the controller's backends: {failure}", False)
        env = {**os.environ, **b804.BACKEND_ENV}
        from app.artifacts.local_artifact_resolver import resolve_local_artifact

        digest = "sha256:" + resolve_local_artifact(fx.root, fx.model_uri).manifest_sha256
        fixture = type(
            "F",
            (),
            {
                "root": fx.root,
                "model_uri": fx.model_uri,
                "base": fx.base,
                "artifact": type("A", (), {"registry_weights_digest": digest})(),
            },
        )()
        ids = p2i.seed(owner, fixture)
        p4.ORG, p4.PROJECT, p4.VERSION = str(ids["org1"]), str(ids["p1"]), str(ids["approved"])
        allowed, denied = prepare_serving_namespace(p4, image, node)
        pvc = json.loads(kctl("-n", ns, "get", "pvc", L20_CLAIM, "-o", "json").stdout or "{}")
        pv = json.loads(
            kctl("get", "pv", pvc.get("spec", {}).get("volumeName", "none"), "-o", "json").stdout
            or "{}"
        )
        affinity = (pv.get("spec") or {}).get("nodeAffinity") or {}
        pinned = [
            value
            for term in (affinity.get("required") or {}).get("nodeSelectorTerms") or []
            for expr in term.get("matchExpressions") or []
            for value in expr.get("values") or []
        ]
        live_check(
            "L20",
            "the weights claim is a local volume on the GPU node (every serving pod of it lands there)",
            pinned == [node],
            affinity,
        )
        cfg = serving_settings(image, ns, allowed, denied, p4)
        controller = p4.controller(env, cfg, allowed, denied)
        values = {c: class_value(c) for c in ("serving", "training")}
        _phase_a(p4, controller, ns, node, tmp, values, owner, procs)
        _phase_b(p4, controller, ns, node, tmp, values, owner, procs)
    except SystemExit as exc:
        # A setup step that could not complete fails L20 by name; the other checks still report.
        live_check("L20", "the serving-protection proof ran to its end", False, exc)
    finally:
        for proc in procs:
            stop_proc(proc)
        for job in ("l20-fill", "l20-beyond", "l20-held-1", "l20-held-2"):
            kube("delete", "job", job, "--ignore-not-found", "--wait=false", timeout=120)
        if bao is not None:
            bao.terminate()
            bao.wait(timeout=30)
        run(["docker", "rm", "-f", L20_POSTGRES], timeout=120)
        if fx is not None:
            fx.close()
        simulate_gpu(node, 0)
        if cert_file is None:
            os.environ.pop("SSL_CERT_FILE", None)
        else:
            os.environ["SSL_CERT_FILE"] = cert_file
    left = run(["docker", "ps", "-a", "--filter", f"name={L20_POSTGRES}", "-q"], timeout=60)
    live_check(
        "L20",
        "nothing the test started is left after teardown (its Postgres)",
        not left.stdout.strip(),
        left.stdout,
    )


def _start(p4: Any, controller: Any, key: str) -> Any:
    import uuid

    return controller.start(
        project_id=uuid.UUID(p4.PROJECT),
        model_version_id=uuid.UUID(p4.VERSION),
        deployment_key=key,
        serving=dict(p4.p2i.SERVING),
    )


def _stop(p4: Any, controller: Any, result: Any, owner: Any, phase: str) -> None:
    import uuid

    row = result.deployment
    stopped = controller.stop(uuid.UUID(p4.PROJECT), uuid.UUID(row.id))
    live_check(
        "L20",
        f"{phase}: serving stopped (TERMINATED), its objects gone and the lease released",
        stopped.status == "TERMINATED"
        and p4.objects_for(row.provider_ref) == []
        and p4.lease_released(owner, row.provider_ref),
        stopped.to_dict(),
    )


def _serving_started(phase: str, result: Any, ns: str, node: str, values: dict[str, int]) -> str:
    """The controller's answer and the live serving pod: on the GPU node, in the serving class
    from configuration. Returns its lease ("" if it did not start)."""
    live_check(
        "L20",
        f"{phase}: the controller starts serving [stand-in engine] (STARTED, ready through the pod's own /health/ready)",
        result.status == "STARTED",
        result.to_dict(),
    )
    if result.status != "STARTED":
        print(kctl("-n", ns, "get", "jobs,pods", "-o", "wide").stdout)
        return ""
    lease = result.deployment.provider_ref
    pod = serving_pod(ns, lease)
    spec = pod.get("spec") or {}
    live_check(
        "L20",
        f"{phase}: the serving pod runs on the GPU node in the serving class (SOVRA_SERVING_BYOC_PRIORITY_CLASS), priority {values['serving']}, PreemptLowerPriority",
        spec.get("nodeName") == node
        and spec.get("priorityClassName") == f"{RELEASE}-serving"
        and spec.get("priority") == values["serving"]
        and spec.get("preemptionPolicy") == "PreemptLowerPriority",
        {k: spec.get(k) for k in ("nodeName", "priorityClassName", "priority", "preemptionPolicy")},
    )
    return str(lease)


def _phase_a(
    p4: Any,
    controller: Any,
    ns: str,
    node: str,
    tmp: Path,
    values: dict[str, int],
    owner: Any,
    procs: list[subprocess.Popen[bytes] | None],
) -> None:
    result = _start(p4, controller, "l20-protected")
    lease = _serving_started("protection", result, ns, node, values)
    if not lease:
        return
    first = serving_pod(ns, lease)
    serving_watch = watch(ns, f"sovra.io/lease-id={lease}", tmp / "serving-a.json")
    procs.append(serving_watch)
    url = f"http://{result.deployment.endpoint.split('.')[0]}.{ns}.svc:8100/v1/models"
    load_out = (tmp / "load.jsonl").open("wb")
    load = subprocess.Popen(
        [
            "kubectl",
            "--context",
            f"kind-{CLUSTER}",
            "-n",
            p4.CLIENT_NS,
            "exec",
            "-i",
            L20_CLIENT,
            "--",
            "python",
            "-",
        ],
        stdin=subprocess.PIPE,
        stdout=load_out,
        stderr=subprocess.DEVNULL,
    )
    procs.append(load)
    assert load.stdin is not None
    load.stdin.write(LOAD_LOOP.format(url=url, key=p4.KEY, stop=L20_STOP).encode())
    load.stdin.close()
    time.sleep(15)  # answers before the saturation
    free, _ = steady_free(node)
    print(f"info L20 the GPU node's free CPU with serving running: {free}m", flush=True)
    training_job("l20-fill", max(free, 1), burn=1)
    fill = wait_running("l20-fill")
    saturated = time.time()
    after_fill, _ = steady_free(node)
    live_check(
        "L20",
        f"[simulated GPU] a training-class pod from the chart's template takes all the GPU node's free CPU ({free}m) and keeps a core busy",
        (fill.get("status") or {}).get("phase") == "Running"
        and (fill.get("spec") or {}).get("nodeName") == node
        and after_fill < L20_SERVING_CPU_M,
        {"phase": (fill.get("status") or {}).get("phase"), "free_after": after_fill},
    )
    training_job("l20-beyond", L20_SERVING_CPU_M, burn=0)
    beyond: dict[str, Any] = {}
    unschedulable = ""
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and not unschedulable:
        beyond = pod_of_job("l20-beyond")
        for cond in (beyond.get("status") or {}).get("conditions") or []:
            if cond.get("type") == "PodScheduled" and cond.get("reason") == "Unschedulable":
                unschedulable = str(cond.get("message"))
        time.sleep(3)
    print(
        f"info L20 the scheduler on the training pod beyond capacity: {unschedulable}", flush=True
    )
    stayed = bool(unschedulable)
    window_end = time.monotonic() + 45  # the pod beyond capacity is watched this long
    while time.monotonic() < window_end:
        beyond = pod_of_job("l20-beyond")
        status, spec = beyond.get("status") or {}, beyond.get("spec") or {}
        stayed = stayed and (
            status.get("phase") == "Pending"
            and not spec.get("nodeName")
            and not status.get("nominatedNodeName")
        )
        time.sleep(3)
    bspec = beyond.get("spec") or {}
    live_check(
        "L20",
        "a training pod beyond capacity stays Pending (Insufficient cpu), never nominated and never preempting: its class is preemptionPolicy Never",
        stayed
        and "Insufficient cpu" in unschedulable
        and bspec.get("preemptionPolicy") == "Never"
        and bspec.get("priority") == values["training"],
        {
            "message": unschedulable,
            "preemptionPolicy": bspec.get("preemptionPolicy"),
            "priority": bspec.get("priority"),
            "status": beyond.get("status"),
        },
    )
    for job in ("l20-beyond", "l20-fill"):
        kube("delete", "job", job, "--cascade=foreground", "--wait=true", timeout=300)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline and (pod_of_job("l20-fill") or pod_of_job("l20-beyond")):
        time.sleep(3)
    relieved = time.time()
    time.sleep(15)  # answers after the saturation
    kctl("-n", p4.CLIENT_NS, "exec", L20_CLIENT, "--", "python", "-c", f"open({L20_STOP!r}, 'w')")
    try:
        load.wait(timeout=60)
    except subprocess.TimeoutExpired:
        load.kill()
    load_out.close()
    stop_proc(serving_watch)
    last = serving_pod(ns, lease)
    ok, detail = undisturbed(watched((tmp / "serving-a.json").read_text(encoding="utf-8")))
    live_check(
        "L20",
        "the serving pod is neither evicted nor preempted while training saturates the node (one pod, never marked for disruption, never deleted, no restart, Ready throughout)",
        ok
        and last.get("metadata", {}).get("uid") == first.get("metadata", {}).get("uid")
        and (last.get("spec") or {}).get("nodeName") == node,
        detail,
    )
    verdict, summary = load_verdict(
        (tmp / "load.jsonl").read_text(encoding="utf-8").splitlines(), saturated, relieved
    )
    print(f"info L20 the declared client's requests [stand-in engine]: {summary}", flush=True)
    live_check(
        "L20",
        "the serving front answers every request before, during and after the saturation (no request failing)",
        verdict,
        summary,
    )
    _stop(p4, controller, result, owner, "protection")


def _phase_b(
    p4: Any,
    controller: Any,
    ns: str,
    node: str,
    tmp: Path,
    values: dict[str, int],
    owner: Any,
    procs: list[subprocess.Popen[bytes] | None],
) -> None:
    free, pods = steady_free(node)
    lower = below_priority(pods, node, values["training"])
    print(
        f"info L20 the GPU node's free CPU before filling it: {free}m; held below training's priority: {lower}m",
        flush=True,
    )
    live_check(
        "L20",
        "preemption precondition: serving needs more CPU than pods below training's priority hold on the node, and the node has room for two training pods",
        L20_SERVING_CPU_M > lower and free >= L20_SERVING_CPU_M + 50,
        {"free": free, "below_training": lower},
    )
    held_watch = watch(NAMESPACE, "job-name in (l20-held-1,l20-held-2)", tmp / "held.json")
    procs.append(held_watch)
    training_job("l20-held-1", free - L20_SERVING_CPU_M, burn=0)
    one = wait_running("l20-held-1")
    training_job("l20-held-2", L20_SERVING_CPU_M, burn=0)
    two = wait_running("l20-held-2")
    full, _ = steady_free(node)
    live_check(
        "L20",
        "[simulated GPU] the GPU node is full of training-class pods before serving starts",
        all((p.get("status") or {}).get("phase") == "Running" for p in (one, two))
        and full < L20_SERVING_CPU_M,
        {"free": full, "phases": [(p.get("status") or {}).get("phase") for p in (one, two)]},
    )
    result = _start(p4, controller, "l20-preempting")
    lease = _serving_started("preemption", result, ns, node, values)
    deadline = time.monotonic() + 180
    jobs: dict[str, dict[str, Any]] = {}
    victims: dict[str, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        victims = disruptions(watched((tmp / "held.json").read_text(encoding="utf-8")))
        jobs = {
            j: json.loads(kube("get", "job", j, "-o", "json").stdout or "{}")
            for j in ("l20-held-1", "l20-held-2")
        }
        if victims and all(
            job_failed_not_succeeded(jobs[n.rsplit("-", 1)[0]])
            for n in victims
            if n.rsplit("-", 1)[0] in jobs
        ):
            break
        time.sleep(3)
    stop_proc(held_watch)
    victims = disruptions(watched((tmp / "held.json").read_text(encoding="utf-8")))
    victim_jobs = {n: n.rsplit("-", 1)[0] for n in victims}
    events = kube(
        "get",
        "events",
        "--field-selector",
        "reason=Preempted",
        "-o",
        'jsonpath={range .items[*]}{.involvedObject.name}: {.message}{"\\n"}{end}',
    ).stdout.strip()
    print(f"info L20 the victims' disruption conditions: {victims}", flush=True)
    print(f"info L20 the scheduler's Preempted events: {events}", flush=True)
    live_check(
        "L20",
        "serving started on the full node preempts a training pod: it carries the cluster's DisruptionTarget condition (PreemptionByScheduler)",
        bool(lease)
        and bool(victims)
        and all(job in ("l20-held-1", "l20-held-2") for job in victim_jobs.values())
        and all("Preemption" in str(c.get("reason")) for c in victims.values()),
        {"victims": victims},
    )
    live_check(
        "L20",
        "the preempted training pod's Job reports failure, never success (backoffLimit 0: no retry)",
        bool(victim_jobs)
        and all(job_failed_not_succeeded(jobs.get(job, {})) for job in victim_jobs.values()),
        {job: (jobs.get(job) or {}).get("status") for job in victim_jobs.values()},
    )
    if lease:
        _stop(p4, controller, result, owner, "preemption")


# -- L23 (FTF-R008-P2c-MA): each single-replica component lost and recovered ----------------------

# The typed result each component's dependent call must end with while its pod is gone: a typed
# unavailable or blocked answer, never success and never a raw error (Law 17).
L23_TYPED_DOWN = {
    "temporal": "failed reaching server",
    "mlflow": "TrackingUnavailableError",
    "argilla": "ArgillaUnavailableError",
    "opensearch": "ArgillaUnavailableError",
    "redis": "ArgillaUnavailableError",
    "openbao": "secret_backend_error",
}
# The whole loop's bound (six components, OpenSearch's restart the longest).
L23_BOUND_S = 1800
# The dependent call after the recovery answers within this (the client's own deadline is 10 s;
# the probe's exec and imports add the rest).
L23_AFTER_BOUND_S = 60
L23_TOKEN_SECRET = "l23-temporal-token"

# Run in the API pod (its image, network, boundary and trust bundle) on stdin, after a line that
# sets P (the component, the phase, the state the write left, and the keys): the Factory's own
# MLflow client, and its own Argilla client and review-queue client (packages/integrations/argilla:
# review_mapping.ArgillaReviewApi is what the review routes call). Prints one line, L23=<json>:
# `write` and `read` are "ok" or the exception's type name, never a value.
L23_API = r"""
import hashlib, ipaddress, json
from packages.security.url_policy import ConnectionPolicy
C, PHASE, TAG, S = P["component"], P["phase"], P["tag"], P["state"]
out = {}
def policy(name, port):
    return ConnectionPolicy(name=name, allowed_schemes=frozenset({"https"}), allowed_ports=frozenset({port}), explicit_private_allowlist=(ipaddress.ip_network("10.96.0.0/12"),))
def attempt(key, call):
    try:
        out[key] = call() or "ok"
    except Exception as e:
        out[key] = type(e).__name__
        # The cause, for a failing run: an Argilla client's message is already scrubbed of the
        # key; the verdict compares the class name only.
        if type(e).__module__.startswith("packages.integrations"):
            out[key + "_detail"] = str(e)[:200]
if C == "mlflow":
    from packages.integrations.mlflow.client import MlflowClient
    c = MlflowClient("https://mlflow:5443", policy("mlflow-binding", 5443), basic=("sovra-factory", P["mlflow_password"]))
    def write():
        eid = c.get_or_create_experiment("l23-" + TAG)
        S.update(experiment=eid, run=c.create_run(eid, run_name="l23", tags={"proof": TAG}))
    def read():
        info = c.get_run(S["run"]).get("info") or {}
        return "ok" if info.get("experiment_id") == S["experiment"] else "mismatch"
    extra = {}
else:
    from packages.integrations.argilla.client import ArgillaClient, ArgillaNotFoundError
    JOB = str(__import__("uuid").uuid5(__import__("uuid").NAMESPACE_URL, "sovra-l23-no-such-job-" + TAG))
    from packages.integrations.argilla.review_mapping import ArgillaReviewApi, review_record_payload
    a = ArgillaClient("https://argilla:6900", policy("argilla-binding", 6900), api_key=P["argilla_key"])
    review = ArgillaReviewApi(a.transport)
    def sha(text):
        return hashlib.sha256(text.encode()).hexdigest()
    def dataset(suffix, n):
        ws = a.ensure_workspace(f"l23{suffix}-{TAG}")
        ds = review.ensure_dataset(ws.id, "sovra-rq-" + sha(suffix + TAG)[:24])
        payloads = [review_record_payload(record_id=f"l23-{TAG}-{i}", group_id=sha(f"g{TAG}{i}"), record_sha256=sha(f"r{TAG}{i}"), messages=[{"role": "user", "content": f"l23 record {i}"}]) for i in range(n)]
        review.create_records(ds.id, payloads)
        S.update(workspace=ws.name, dataset=ds.id)
    extra = {}
    if C == "argilla":
        def write():
            S.update(workspace=a.ensure_workspace("l23-" + TAG).name)
        def read():
            return "ok" if S["workspace"] in [w.name for w in a.list_workspaces_me()] else "missing"
    elif C == "opensearch":
        def write():
            dataset("os", 2)
        def read():
            # Argilla's record search reads its OpenSearch index (the review UI's own search).
            found = a.transport.call("POST", f"/datasets/{S['dataset']}/records/search", body={})
            ids = sorted(str((i.get("record") or {}).get("external_id")) for i in found.get("items") or [])
            return "ok" if found.get("total") == 2 and ids == [f"l23-{TAG}-0", f"l23-{TAG}-1"] else "mismatch:" + str(found.get("total"))
        def status():
            return "search=" + str(((a.get_status().get("search_engine") or {}).get("version") or {}).get("distribution"))
        extra = {"status": status}
    else:
        def write():
            dataset("rd", 1)
        def read():
            # Argilla's job lookup (GET /jobs/{id}) reads Redis only: for an id no job ever had,
            # Redis answers "no such job" (404 "Job with id ... not found"); with Redis gone it is
            # 5xx (ArgillaUnavailableError). Not a dataset update: PATCH is refused by the
            # private boundary's review surface (GET/HEAD/POST/PUT/DELETE only), up or down.
            try:
                a.transport.call("GET", "/jobs/" + JOB)
            except ArgillaNotFoundError as e:
                if "Job with id" in str(e):
                    return "ok"
                raise
            return "found:" + JOB
        def review_read():
            # The review queue's own read (Argilla's PostgreSQL only): it needs no Redis.
            return "records=" + str(len(review.list_records(S["dataset"])))
        extra = {"review_read": review_read}
if PHASE == "write":
    attempt("write", write)
attempt("read", read)
for key, call in extra.items():
    attempt(key, call)
out["state"] = S
print("L23=" + json.dumps(out))
"""


def l23_api(
    component: str, phase: str, tag: str, state: dict[str, Any], creds: dict[str, dict[str, str]]
) -> dict[str, Any]:
    params = {
        "component": component,
        "phase": phase,
        "tag": tag,
        "state": state,
        "mlflow_password": creds["sovra-mlflow"]["factory_password"],
        "argilla_key": creds["sovra-argilla"]["owner_api_key"],
    }
    prelude = f"import json\nP = json.loads({json.dumps(json.dumps(params))})\n"
    out = exec_py("factory-api", prelude + L23_API, timeout=240)
    for line in out.splitlines():
        if line.startswith("L23="):
            try:
                got = dict(json.loads(line[4:]))
            except ValueError:
                break
            state.update(got.get("state") or {})
            return got
    return {"read": "no-answer", "raw": out[-400:]}


def l23_temporal(phase: str, tag: str) -> dict[str, Any]:
    """Temporal's own CLI (admin-tools, the client L14 and L15 use) with the API's client
    certificate and a write token from OpenBao, in a pod carrying the API's labels: no Factory
    workflow runs on Temporal in this release, so there is no product caller to use."""
    wid = f"l23-{tag}"
    script = (
        'C="--address temporal:7233 --tls-server-name temporal --tls-ca-path /f/ca.crt'
        ' --tls-cert-path /f/tls.crt --tls-key-path /f/tls.key"; '
        # The token reaches the CLI in an environment file, never on its command line.
        'printf "env:\\n  default:\\n    api-key: %s\\n" "$(cat /t/token)" > /tmp/e; '
        + (
            f'echo "write=$(temporal workflow start --namespace sovra --type l23 --task-queue l23 --workflow-id {wid} $C --env-file /tmp/e 2>&1 | grep -c "Running execution")"; '
            if phase == "write"
            else ""
        )
        + f"out=$(temporal workflow describe -o json --namespace sovra --workflow-id {wid} $C --env-file /tmp/e 2>&1); "
        # Raw counts only; temporal_read classifies them.
        'echo "unreachable=$(echo "$out" | grep -c "failed reaching server")"; '
        f'echo "found=$(echo "$out" | grep -c \'"workflowId": "{wid}"\')"; '
        # Running: the JSON form names its status (the text form prints none for a running one).
        'echo "running=$(echo "$out" | grep -c WORKFLOW_EXECUTION_STATUS_RUNNING)"; '
        'echo "last=$(echo "$out" | tail -n 1 | cut -c1-160)"; rm -f /tmp/e'
    )
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    out = secret_probe_as_api(
        f"l23-temporal-{phase}",
        values["images"]["temporalAdminTools"],
        ["sh", "-c", script],
        {f"{RELEASE}-temporal-tls-factory-api": "/f", L23_TOKEN_SECRET: "/t"},
    )
    lines: dict[str, Any] = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    lines["read"] = temporal_read(lines)
    if phase == "write":
        lines["write"] = "ok" if lines.get("write") == "1" else f"not started: {out[-300:]}"
    return lines


def temporal_read(lines: dict[str, str]) -> str:
    """The describe's answer: "failed reaching server" only when the CLI said so and named no
    workflow; "ok" only for the workflow found RUNNING; anything else is "other:<last line>"."""
    count = {k: lines.get(k, "") for k in ("unreachable", "found", "running")}
    if count["unreachable"].isdigit() and int(count["unreachable"]) > 0 and count["found"] == "0":
        return "failed reaching server"
    if (
        count["unreachable"] == "0"
        and count["found"] not in ("", "0")
        and count["running"] not in ("", "0")
    ):
        return "ok"
    return "other:" + lines.get("last", "")[:160]


def l23_openbao(ref: str, value: str) -> dict[str, Any]:
    """The product's secret resolution in the API pod (L12's): "ok" only for the written value;
    its typed refusal as `secret_backend_error` only with the resolver's own detail."""
    return {"read": openbao_read(resolve_in_api(ref, value))}


def openbao_read(out: str) -> str:
    """ "ok" only for state=ok AND the written value (match=True); "secret_backend_error" only with
    the resolver's own detail; anything else is "other"."""
    lines = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    if lines.get("state") == "ok" and lines.get("match") == "True":
        return "ok"
    if (
        lines.get("state") == "secret_backend_error"
        and lines.get("detail") == "secret backend request failed"
    ):
        return "secret_backend_error"
    return "other:" + out[-200:]


def l23_pods(name: str) -> list[str]:
    return kube(
        "get",
        "pods",
        "-l",
        f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name={name}",
        "-o",
        "name",
        timeout=60,
    ).stdout.split()


def l23_pod_uids(name: str) -> list[str]:
    """The uids of the component's pods now (a recovered component is served by a NEW pod)."""
    return kube(
        "get",
        "pods",
        "-l",
        f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name={name}",
        "-o",
        "jsonpath={.items[*].metadata.uid}",
        timeout=60,
    ).stdout.split()


def l23_down(kind: str, name: str) -> bool:
    """The pod is deleted by scaling its controller to zero, so it stays gone for the call (a plain
    pod delete races the controller's replacement); True once no pod of it is left."""
    kube("scale", f"{kind.lower()}/{name}", "--replicas=0", timeout=60)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if not l23_pods(name):
            return True
        time.sleep(2)
    return False


def l23_up(kind: str, name: str, ready: bool = True) -> bool:
    """The controller back at one replica: rolled out and Ready (OpenBao: Running, it is sealed)."""
    kube("scale", f"{kind.lower()}/{name}", "--replicas=1", timeout=60)
    if ready:
        rolled = kube("rollout", "status", f"{kind.lower()}/{name}", "--timeout=600s", timeout=660)
        return rolled.returncode == 0
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        phase = kube(
            "get", "pod", f"{name}-0", "-o", "jsonpath={.status.phase}", timeout=60
        ).stdout.strip()
        if phase == "Running":
            return True
        time.sleep(3)
    return False


def l23_past_bound(spent: float) -> bool:
    return spent > L23_BOUND_S


def availability_verdict(component: str, phases: dict[str, Any]) -> list[str]:
    """L23's verdict on one component: what fails, empty when it holds. The write and the
    dependent call before the kill succeed; the pod is gone; the call while it is gone ends with
    the component's typed unavailable result (never success, never a raw error); the pod comes
    back; the data written before the kill is read back."""
    typed = L23_TYPED_DOWN[component]
    write, down, after = (phases.get(k) or {} for k in ("write", "down", "after"))
    pod = phases.get("pod") or {}
    problems = []
    if write.get("write") != "ok":
        problems.append(f"the write failed ({write.get('write')})")
    if write.get("read") != "ok":
        problems.append(f"the dependent call failed before the kill ({write.get('read')})")
    if pod.get("down") is not True:
        problems.append("the pod did not go away")
    if down.get("read") != typed:
        problems.append(f"while down: {down.get('read')!r}, not the typed {typed!r} (Law 17)")
    if component == "openbao" and (phases.get("sealed") or {}).get("health") != "health=503":
        problems.append(
            f"back but not shown sealed (sys/health {(phases.get('sealed') or {}).get('health')!r})"
        )
    if component == "openbao" and (phases.get("sealed") or {}).get("read") != typed:
        problems.append(
            f"back but sealed: {(phases.get('sealed') or {}).get('read')!r}, not {typed!r}"
        )
    if pod.get("up") is not True:
        problems.append("the pod did not come back")
    uid_before, uid_after = pod.get("uid_before") or [], pod.get("uid_after") or []
    if not uid_before or len(uid_after) != 1 or set(uid_after) & set(uid_before):
        problems.append(f"recovered by the same pod, or by none ({uid_before} -> {uid_after})")
    if (
        not isinstance(phases.get("after_seconds"), int | float)
        or phases["after_seconds"] > L23_AFTER_BOUND_S
    ):
        problems.append(
            f"after: the dependent call did not answer within {L23_AFTER_BOUND_S}s ({phases.get('after_seconds')})"
        )
    if after.get("read") != "ok":
        problems.append(
            f"after: the data written before the kill was not read back ({after.get('read')})"
        )
    if component == "opensearch" and after.get("status") != "search=opensearch":
        problems.append(f"after: Argilla does not reach its search engine ({after.get('status')})")
    if component == "redis":
        if down.get("review_read") != "records=1":
            problems.append(
                f"while Redis is down the review queue's read failed ({down.get('review_read')})"
            )
        if after.get("review_read") != "records=1":
            problems.append(
                f"after Redis returned the review records are not there ({after.get('review_read')})"
            )
        if phases.get("worker") != "Running":
            problems.append(f"Argilla's worker did not run again ({phases.get('worker')})")
    return problems


def _l21_good(component: str) -> dict[str, Any]:
    typed = L23_TYPED_DOWN[component]
    phases: dict[str, Any] = {
        "write": {"write": "ok", "read": "ok"},
        "pod": {"down": True, "up": True, "uid_before": ["uid-old"], "uid_after": ["uid-new"]},
        "after_seconds": 4.2,
        "down": {"read": typed},
        "after": {"read": "ok"},
    }
    if component == "openbao":
        phases["sealed"] = {"read": typed, "health": "health=503"}
    if component == "opensearch":
        phases["after"]["status"] = "search=opensearch"
    if component == "redis":
        phases["down"]["review_read"] = "records=1"
        phases["after"]["review_read"] = "records=1"
        phases["worker"] = "Running"
    return phases


# L23's own faults: (component, label, mutation of a good result).
L23_FAULTS: list[tuple[str, str, Callable[[dict[str, Any]], None]]] = [
    (
        "redis",
        "the job lookup answering only past the bound after Redis returned",
        lambda p: p.update(after_seconds=L23_AFTER_BOUND_S + 1),
    ),
    (
        "openbao",
        "back but not shown sealed (a pod not listening yet refuses the same way)",
        lambda p: p["sealed"].update(health="error:ConnectionRefusedError"),
    ),
    (
        "redis",
        "the review records gone after Redis returned",
        lambda p: p["after"].update(review_read="records=0"),
    ),
    ("mlflow", "no pod uid recorded before the kill", lambda p: p["pod"].update(uid_before=[])),
    (
        "opensearch",
        "two pods serving after the recovery",
        lambda p: p["pod"].update(uid_after=["uid-new", "uid-other"]),
    ),
    (
        "mlflow",
        "MLflow's call succeeds while its pod is gone",
        lambda p: p["down"].update(read="ok"),
    ),
    (
        "argilla",
        "Argilla answers a raw HTTP error while down",
        lambda p: p["down"].update(read="HTTPError"),
    ),
    (
        "opensearch",
        "a search engine outage read as a refusal (rejected, not unavailable)",
        lambda p: p["down"].update(read="ArgillaRejectedError"),
    ),
    (
        "temporal",
        "the workflow describe answers while Temporal is down",
        lambda p: p["down"].update(read="ok"),
    ),
    ("openbao", "a secret resolved while OpenBao is down", lambda p: p["down"].update(read="ok")),
    (
        "openbao",
        "a secret resolved while OpenBao is back but sealed",
        lambda p: p["sealed"].update(read="ok"),
    ),
    (
        "mlflow",
        "the run written before the kill is gone after it",
        lambda p: p["after"].update(read="mismatch"),
    ),
    (
        "opensearch",
        "the indexed records are gone after the restart",
        lambda p: p["after"].update(read="mismatch:0"),
    ),
    (
        "temporal",
        "the workflow written before the kill is gone after it",
        lambda p: p["after"].update(read="other:not found"),
    ),
    ("argilla", "the pod never went away", lambda p: p["pod"].update(down=False)),
    ("redis", "the pod never came back", lambda p: p["pod"].update(up=False)),
    (
        "openbao",
        "the same pod uid accepted as recovered",
        lambda p: p["pod"].update(uid_after=["uid-old"]),
    ),
    (
        "temporal",
        "no pod serving after the recovery",
        lambda p: p["pod"].update(uid_after=[]),
    ),
    (
        "argilla",
        "the dependent call failing again after the recovery",
        lambda p: p["after"].update(read="ArgillaUnavailableError"),
    ),
    (
        "redis",
        "the review queue's read fails while Redis is down",
        lambda p: p["down"].update(review_read="ArgillaUnavailableError"),
    ),
    ("redis", "Argilla's worker never runs again", lambda p: p.update(worker="CrashLoopBackOff")),
    (
        "mlflow",
        "the dependent call already failing before the kill",
        lambda p: p["write"].update(read="TrackingUnavailableError"),
    ),
    (
        "argilla",
        "nothing written before the kill",
        lambda p: p["write"].update(write="ArgillaUnavailableError"),
    ),
    (
        "opensearch",
        "Argilla not on its search engine after the restart",
        lambda p: p["after"].update(status="search=error"),
    ),
]


def availability_selftest() -> int:
    """Static (FTF-R008-P2c-MA, L23): a good result holds for every component, and each fault
    reddens the verdict."""
    missed = 0
    for component in AVAILABILITY:
        problems = availability_verdict(component, _l21_good(component))
        print(
            f"{'ok  ' if not problems else 'FAIL'} L23 verdict: a recovered {component} holds {problems}"
        )
        missed += 1 if problems else 0
    for component, label, mutate in L23_FAULTS:
        phases = _l21_good(component)
        mutate(phases)
        hit = bool(availability_verdict(component, phases))
        print(f"ok   fault '{label}' -> RED (L23)" if hit else f"FAIL fault '{label}' not detected")
        missed += 0 if hit else 1
    for label, ok in (
        (
            "OpenBao: the written value resolves",
            openbao_read("state=ok\nmatch=True\ndetail=") == "ok",
        ),
        (
            "fault 'OpenBao resolves another value (match=False)' -> RED (L23)",
            openbao_read("state=ok\nmatch=False\ndetail=") != "ok",
        ),
        (
            "OpenBao: the resolver's typed refusal",
            openbao_read(
                "state=secret_backend_error\nmatch=False\ndetail=secret backend request failed"
            )
            == "secret_backend_error",
        ),
        (
            "fault 'OpenBao: the typed state with another detail' -> RED (L23)",
            openbao_read(
                "state=secret_backend_error\nmatch=False\ndetail=secret backend is not configured in this environment"
            )
            != "secret_backend_error",
        ),
        (
            "Temporal: down is the CLI's failed reaching server, no workflow",
            temporal_read({"unreachable": "1", "found": "0", "running": "0"})
            == "failed reaching server",
        ),
        (
            "fault 'Temporal: an error that is not failed reaching server' -> RED (L23)",
            temporal_read(
                {
                    "unreachable": "0",
                    "found": "0",
                    "running": "0",
                    "last": "context deadline exceeded",
                }
            )
            != "failed reaching server",
        ),
        (
            "Temporal: after is the workflow found RUNNING",
            temporal_read({"unreachable": "0", "found": "2", "running": "1"}) == "ok",
        ),
        (
            "fault 'Temporal: the workflow found but not RUNNING' -> RED (L23)",
            temporal_read({"unreachable": "0", "found": "2", "running": "0"}) != "ok",
        ),
        (
            "fault 'Temporal: no output at all' -> RED (L23)",
            temporal_read({}) not in ("ok", "failed reaching server"),
        ),
    ):
        print(f"{'ok  ' if ok else 'FAIL'} L23 {label}")
        missed += 0 if ok else 1
    bound = not l23_past_bound(L23_BOUND_S) and l23_past_bound(L23_BOUND_S + 1)
    print(
        f"{'ok  ' if bound else 'FAIL'} L23 the bound: at it the next component runs, past it none"
    )
    missed += 0 if bound else 1
    covered = {c for c, _, _ in L23_FAULTS}
    if covered != set(AVAILABILITY):
        print(f"FAIL L23 faults cover {sorted(covered)}, not every component")
        missed += 1
    return missed


def _l21_cycle(
    component: str,
    write: Callable[[], dict[str, Any]],
    read: Callable[[str], dict[str, Any]],
    recover: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Write, take the pod down, call, bring it back (and `recover`: the operator's step), read."""
    kind, name = AVAILABILITY[component]
    phases: dict[str, Any] = {"write": write()}
    before = l23_pod_uids(name)
    gone = l23_down(kind, name)
    back = False
    try:
        phases["down"] = read("down")
    finally:
        # Never leave the component at zero replicas, whatever the call did.
        back = l23_up(kind, name, ready=recover is None)
    if recover is not None:
        # Back but sealed: confirmed sealed (sys/health 503, read as L12/L15 do) before its
        # refusal is accepted; a pod not listening yet would refuse the same way.
        health = kube("exec", "openbao-0", "--", "python3", "-c", OPENBAO_HEALTH).stdout
        phases["sealed"] = {**read("sealed"), "health": health.strip()}
        recover()
    phases["pod"] = {
        "down": gone,
        "up": back,
        "uid_before": before,
        "uid_after": l23_pod_uids(name),
    }
    started = time.monotonic()
    phases["after"] = read("after")
    phases["after_seconds"] = round(time.monotonic() - started, 1)
    return phases


def _l21_secret_write(root: str, tag: str, ref: str, value: str) -> dict[str, Any]:
    """The operator writes the secret (the product only reads secrets); the product resolves it."""
    put = bao("kv", "put", f"secret/sovra/l23-{tag}", "value=-", token=root, inp=value)
    return {"write": "ok" if put.returncode == 0 else put.stderr[-200:], **l23_openbao(ref, value)}


def _l21_secret_read(ref: str, value: str, _phase: str) -> dict[str, Any]:
    return l23_openbao(ref, value)


def _l21_unseal(key: str) -> None:
    """OpenBao's recovery path: the operator's unseal inside its pod, then Ready."""
    unseal(key)
    kube("wait", "--for=condition=Ready", "pod/openbao-0", "--timeout=180s", timeout=200)


def _l21_api_read(
    component: str, tag: str, state: dict[str, Any], creds: dict[str, dict[str, str]], phase: str
) -> dict[str, Any]:
    return l23_api(component, phase, tag, state, creds)


# L24: the name `redis` resolves to the pod's own loopback, where nothing listens, so Redis
# refuses at once. (A Service with no endpoints, Redis scaled to zero, black-holes the connect in
# kind; with the URL's socket_connect_timeout redis-py then raises TimeoutError, which is not a
# ConnectionError: Argilla's configure_redis neither retries it nor writes the URL into its error.
# That path prints no password, but it is not the path under test.)
L24_REDIS_ALIAS = [{"ip": "127.0.0.1", "hostnames": ["redis"]}]


def argilla_redaction_live(creds: dict[str, dict[str, str]]) -> None:
    """L24 (FTF-R008-P3a): the Argilla server Deployment rolled to a pod whose /etc/hosts sends
    `redis` to its own loopback (a hostAliases entry in the pod spec; the Secret, the start
    script, the supervisor and the URL's password, port and options are the chart's own, nothing
    is on a command line). Redis refuses at once, Argilla's configure_redis retries and then
    raises its error with the whole URL, and the server stops: its log shows that error with the
    supervisor's marker where the URL's password was, and no form of the Redis password. The
    running pod keeps serving meanwhile (a rolling update never takes it down); the alias is
    removed and the Deployment rolled back afterwards."""
    from argilla_log_redaction import redaction_verdict

    password = creds["sovra-redis"]["argilla_password"]
    selector = f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name=argilla"
    old = set(l23_pod_uids("argilla"))
    patched = kube(
        "patch",
        "deployment/argilla",
        "--type=json",
        "-p",
        json.dumps(
            [{"op": "add", "path": "/spec/template/spec/hostAliases", "value": L24_REDIS_ALIAS}]
        ),
        timeout=60,
    )
    went = patched.returncode == 0
    code: int | None = None
    log = ""
    deadline = time.monotonic() + 480
    while went and time.monotonic() < deadline:
        listed = kube("get", "pods", "-l", selector, "-o", "json", timeout=60)
        try:
            items = json.loads(listed.stdout or "{}").get("items") or []
        except json.JSONDecodeError:
            items = []
        fresh = [p for p in items if p["metadata"]["uid"] not in old]
        status = (
            ((fresh[0].get("status") or {}).get("containerStatuses") or [{}])[0] if fresh else {}
        )
        previous = (status.get("lastState") or {}).get("terminated")
        ended = previous or (status.get("state") or {}).get("terminated")
        if ended:
            code = ended.get("exitCode")
            got = kube(
                "logs",
                fresh[0]["metadata"]["name"],
                *(["--previous"] if previous else []),
                timeout=60,
            )
            log = got.stdout + got.stderr
            break
        time.sleep(5)
    found = (
        redaction_verdict(code, log, password)
        if went
        else [f"the alias could not be set: {patched.stderr[-300:]}"]
    )
    live_check(
        "L24",
        "Argilla's server started with Redis refusing: stopped, Argilla's Redis error (the whole "
        "URL) shown with the marker where the password was, no form of the Redis password in its log",
        not found,
        (found, code, log[-1500:].replace(password, "<PASSWORD>")),
    )
    reverted = kube(
        "patch",
        "deployment/argilla",
        "--type=json",
        "-p",
        json.dumps([{"op": "remove", "path": "/spec/template/spec/hostAliases"}]),
        timeout=60,
    )
    rolled = kube("rollout", "status", "deployment/argilla", "--timeout=600s", timeout=660)
    live_check(
        "L24",
        "the alias removed and Argilla rolled back and Ready after the check",
        (reverted.returncode == 0 or not went) and rolled.returncode == 0,
        reverted.stderr[-300:] + rolled.stdout[-400:] + rolled.stderr[-400:],
    )


def availability_live(
    root: str | None, unseal_key: str | None, creds: dict[str, dict[str, str]]
) -> None:
    """L23 (FTF-R008-P2c-MA): for each single-replica component the chart deploys, in one bounded
    loop: data written through its dependent path, its controller scaled to zero (no pod left), the
    dependent call made while it is gone ends with its typed unavailable result (never success,
    Law 17), the controller scaled back to one, and the data read back. OpenBao comes back sealed: the
    operator's unseal is its recovery path."""
    began = time.monotonic()
    tag = secrets.token_hex(4)
    results: dict[str, dict[str, Any]] = {}
    token = ""
    if root:
        # A write token for Temporal from OpenBao (L15's operator setup), minted for this loop.
        minter_pw = "Aa1-" + secrets.token_hex(12)
        bao(
            "write",
            "auth/userpass/users/l23-minter",
            "password=-",
            "policies=temporal-mint",
            token=root,
            inp=minter_pw,
        )
        login = bao(
            "write", "-field=token", "auth/userpass/login/l23-minter", "password=-", inp=minter_pw
        )
        token = bao(
            "read",
            "-field=token",
            "identity/oidc/token/temporal-sovra-write",
            token=login.stdout.strip(),
        ).stdout.strip()
        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": L23_TOKEN_SECRET},
            "type": "Opaque",
            "stringData": {"token": token},
        }
        kube("apply", "-f", "-", inp=json.dumps(manifest))
    for component in AVAILABILITY:
        # The bound is enforced before each component: past it, nothing more is taken down and
        # every component not yet run fails.
        if l23_past_bound(time.monotonic() - began):
            live_check(
                "L23",
                f"{component}: not run, the loop passed its bound ({L23_BOUND_S}s)",
                False,
                f"{time.monotonic() - began:.0f}s",
            )
            continue
        try:
            if component == "temporal":
                if token.count(".") != 2:
                    results[component] = {"write": {"write": "no Temporal token (L12/L15)"}}
                    continue
                results[component] = _l21_cycle(
                    component,
                    lambda: l23_temporal("write", tag),
                    lambda phase: l23_temporal(phase, tag),
                )
            elif component == "openbao":
                if not root or not unseal_key:
                    results[component] = {"write": {"write": "OpenBao was not initialised (L12)"}}
                    continue
                value = secrets.token_hex(16)
                ref = f"openbao://secret/sovra/l23-{tag}/value"
                results[component] = _l21_cycle(
                    component,
                    functools.partial(_l21_secret_write, root, tag, ref, value),
                    functools.partial(_l21_secret_read, ref, value),
                    functools.partial(_l21_unseal, unseal_key),
                )
            else:
                state: dict[str, Any] = {}
                results[component] = _l21_cycle(
                    component,
                    functools.partial(l23_api, component, "write", tag, state, creds),
                    functools.partial(_l21_api_read, component, tag, state, creds),
                )
            if component == "redis":
                deadline = time.monotonic() + 300
                worker = ""
                while time.monotonic() < deadline:
                    worker = kube(
                        "get",
                        "pods",
                        "-l",
                        f"app.kubernetes.io/instance={RELEASE},app.kubernetes.io/name=argilla-worker",
                        "-o",
                        "jsonpath={range .items[*]}{.status.phase}:{.status.containerStatuses[0].ready}:{.status.containerStatuses[0].restartCount} {end}",
                        timeout=60,
                    ).stdout.strip()
                    if worker.startswith("Running:true"):
                        break
                    time.sleep(5)
                print(f"info L23 Argilla's worker after Redis returned: {worker}", flush=True)
                results[component]["worker"] = (
                    worker.split(":")[0] if worker.startswith("Running:true") else worker
                )
        except Exception as exc:  # noqa: BLE001 -- a step that cannot run is a finding, not a crash
            results.setdefault(component, {})["error"] = f"{type(exc).__name__}: {exc}"[:300]
        problems = availability_verdict(component, results[component])
        kind, name = AVAILABILITY[component]
        print(
            f"info L23 {component}: {json.dumps(results[component], default=str)[:1500]}",
            flush=True,
        )
        live_check(
            "L23",
            f"{component} ({kind} {name}, one replica): data written, scaled to zero (no pod left), the dependent call while it was gone ended {L23_TYPED_DOWN[component]!r} (never success), scaled back to one"
            + (" (sealed until the operator's unseal)" if component == "openbao" else "")
            + ", a NEW pod (another uid) serving and the dependent call succeeding again, the data read back",
            not problems,
            problems,
        )
    kube("delete", "secret", L23_TOKEN_SECRET, "--ignore-not-found", timeout=60)
    spent = time.monotonic() - began
    print(f"info L23 the loop over {len(AVAILABILITY)} components took {spent:.0f}s", flush=True)
    live_check(
        "L23",
        f"the kill-and-recover loop over the six components ended within its bound ({L23_BOUND_S}s)",
        spent <= L23_BOUND_S,
        f"{spent:.0f}s",
    )


# L25 (FTF-R008-P3b): the throwaway "other cluster" OpenBao pods run the pinned image's own
# server-mode config as its user.
L25_POD_SPEC = {"securityContext": {"runAsUser": 65534, "runAsGroup": 65534, "fsGroup": 65534}}


def openbao_snapshot_live(root: str | None, unseal_key: str | None, tag: str) -> None:
    """L25 (FTF-R008-P3b): the operator's snapshot script (the chart's files/openbao copy) through
    `kubectl exec` into openbao-0: save; the PVC and its pod removed (the StatefulSet scaled to
    zero, the claim deleted, scaled back: a new, empty volume); rebuild onto the uninitialised
    node with L12's unseal key on stdin; then restore's rollback and its refusals, rebuild's
    refusals, and the script's faults against throwaway OpenBao pods
    (tests/integration/openbao_snapshot.py)."""
    import openbao_snapshot as snap

    if not root or not unseal_key:
        live_check("L25", "L12 left the operator's root token and unseal key", False)
        return
    kubectl = ["kubectl", "--context", f"kind-{CLUSTER}", "-n", NAMESPACE]
    claims: list[tuple[str, str]] = []

    def claim_uid() -> str:
        return kube("get", "pvc", "data-openbao-0", "-o", "jsonpath={.metadata.uid}").stdout.strip()

    def lose() -> None:
        old = claim_uid()
        kube("scale", "statefulset/openbao", "--replicas=0", timeout=60)
        kube("wait", "--for=delete", "pod/openbao-0", "--timeout=180s", timeout=200)
        kube("delete", "pvc", "data-openbao-0", "--wait=true", timeout=180)
        kube("scale", "statefulset/openbao", "--replicas=1", timeout=60)
        for _ in range(90):
            if (
                kube("get", "pod", "openbao-0", "-o", "jsonpath={.status.phase}").stdout.strip()
                == "Running"
            ):
                break
            time.sleep(2)
        claims.append((old, claim_uid()))

    main = snap.Cluster(
        name="openbao-0",
        prefix=[*kubectl, "exec", "-i", "openbao-0", "--"],
        addr="https://127.0.0.1:8200",
        cacert="/etc/sovra/placement-ca/ca.crt",
        tls_name="openbao",
        lose=lose,
        token=root,
        key=unseal_key,
    )

    def make_other(suffix: str) -> snap.Cluster:
        name = f"openbao-p3b-{suffix}"
        kube("delete", "pod", name, "--ignore-not-found", "--wait=true", timeout=120)
        kube(
            "run",
            name,
            "--restart=Never",
            *probe_overrides(
                name,
                [
                    f"--image={BUILT['openbao']}:{tag}",
                    "--image-pull-policy=Never",
                    f"--overrides={json.dumps({'spec': L25_POD_SPEC})}",
                ],
            ),
            timeout=120,
        )
        kube(
            "wait",
            "--for=jsonpath={.status.phase}=Running",
            f"pod/{name}",
            "--timeout=180s",
            timeout=200,
        )

        def destroy() -> None:
            kube("delete", "pod", name, "--ignore-not-found", "--wait=false", timeout=60)

        other = snap.Cluster(
            name=name, prefix=[*kubectl, "exec", "-i", name, "--"], destroy=destroy
        )
        other.status()
        return other

    for label, ok, detail in snap.scenario(snap.CHART_SCRIPT, main, make_other):
        live_check("L25", label, ok, detail)
    live_check(
        "L25",
        "the data was lost with its PVC: the claim after the rebuild is a new one",
        len(claims) == 1 and all(claims[0]) and claims[0][0] != claims[0][1],
        claims,
    )
    kube("wait", "--for=condition=Ready", "pod/openbao-0", "--timeout=180s", timeout=200)
    live_check(
        "L25",
        "OpenBao is Ready again with L12's keys (unsealed by the rebuild)",
        openbao_ready() == "True",
    )


def run_live() -> int:
    tag = os.environ.setdefault(
        "SOVRA_TAG", "proof-" + hashlib.sha256(str(time.time()).encode()).hexdigest()[:12]
    )
    try:
        create_cluster()
        build_and_load(tag)
        creds = create_secrets()
        start_dns_stand_in()
        with tempfile.TemporaryDirectory() as ca_dir:
            ca = Path(ca_dir)
            proof_ca(ca)
            extra = stub_values(start_stub(ca), start_upload_store(ca))
        install(tag, extra)
        live(creds)
        upload_live(creds, tag)
        browser_upload_live(creds)
        provided_links()
        dns_live()
        mlflow_live(creds)
        classes_live()
        pod_security_live()
        psa_exemption_live()
        argilla_live(creds)
        temporal_live()
        metadata_live()
        argv_live()
        root, unseal_key = openbao_live()
        temporal_auth_live(root, unseal_key)
        opensearch_fail_closed()
        opensearch_rotation(tag, extra, creds)
        # FTF-R008-P2c-MA: before L10's regenerate (OpenBao, OnDelete, keeps its old certificate
        # until the operator restarts it).
        availability_live(root, unseal_key, creds)
        # FTF-R008-P3a: after L23 (it takes Redis down again), before L10's regenerate.
        argilla_redaction_live(creds)
        # FTF-R008-P3b: before L10's regenerate; OpenBao ends unsealed with L12's root and key.
        openbao_snapshot_live(root, unseal_key, tag)
        tls_upgrade(tag, extra, creds)
        # Last: it advertises a simulated GPU and saturates the GPU node.
        serving_protection_live(tag, extra)
    finally:
        if "--keep" not in sys.argv:
            run(["kind", "delete", "cluster", "--name", CLUSTER], timeout=300)
    if _failures:
        print(f"\nFTF-R008-P2a production live: {len(_failures)} FAILED")
        for f in _failures:
            print("  -", f)
        return 1
    print("\nFTF-R008-P2a production live: all checks passed")
    return 0


def main() -> int:
    rc = run_static()
    if rc or "--static-only" in sys.argv:
        return rc
    return run_live()


if __name__ == "__main__":
    sys.exit(main())
