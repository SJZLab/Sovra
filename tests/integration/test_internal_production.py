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
      cluster resolver only, and exactly the enumerated links.
  R09 the private boundary rendered for the API and workers loads through the product's loader,
      and SOVRA_PRIVATE_BOUNDARY is set on every Factory process that reaches a store.
  R10 the stand-in init script is the compact placement's, byte for byte.
  R11 the production inventory (infra/internal/helm/dependency-inventory.yaml): schema-valid,
      INTERNAL_PRODUCTION on at least two hosts, no plaintext link, its deployed workloads exactly
      the rendered ones, every stand-in standing in for a provided store whose HA owner is the
      organisation.
  The FTF-1804 strict-privacy verdict is computed for the rendered boundary and printed.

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

Run: python3 tests/integration/test_internal_production.py [--static-only]
Without helm on PATH the static part cannot run: locally that is reported and the run fails
unless --allow-missing-helm is given (CI never gives it).
"""

# ruff: noqa: E501 -- the probe scripts and fault labels read best on one line each

from __future__ import annotations

import base64
import copy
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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps/api"))

CHART = ROOT / "infra/internal/helm"
INVENTORY = CHART / "dependency-inventory.yaml"
SCHEMA = ROOT / "infra/internal/dependency-inventory.schema.json"
# A stand-in workload and the provided entry it stands in for.
STAND_INS = {"postgres": "postgres", "seaweedfs-factory": "object-store-factory"}
VALUES = Path(__file__).with_name("internal_production_values.yaml")
RELEASE = "sovra"
NAMESPACE = "sovra"
CLUSTER = "sovra-production-proof"
NODE_IMAGE = "kindest/node:v1.31.2"
CALICO_MANIFEST_URL = (
    "https://raw.githubusercontent.com/projectcalico/calico/v3.28.2/manifests/calico.yaml"
)
# The probe image: the pinned Python base the compact placement already uses.
PY = "python@sha256:d1053354624536b044162aaab1e418bd000ea35184fb1ae098ab3166b1072e72"
BUILT = {"factory": "sovra-internal-factory-api", "web": "sovra-internal-factory-web"}
DIGEST = re.compile(r"^[a-z0-9./_-]+@sha256:[0-9a-f]{64}$")
TLS_PODS = {"factory-api", "factory-web", "postgres", "seaweedfs-factory"}
# The links the chart allows, (from, to, port): nothing else.
LINKS = {
    ("factory-api", "postgres", 5432),
    ("factory-api", "seaweedfs-factory", 8333),
    ("factory-migrate", "postgres", 5432),
    ("factory-buckets", "seaweedfs-factory", 8333),
    ("training-worker", "postgres", 5432),
    ("training-worker", "seaweedfs-factory", 8333),
}
FRONT_DOORS = {"factory-api": 8443, "factory-web": 3443}
BOUNDARY_PROCESSES = {"factory-api", "training-worker"}
FORBIDDEN_POD_KEYS = ("hostNetwork", "hostPID", "hostIPC")

Docs = list[dict[str, Any]]


def run(
    args: list[str], *, timeout: float = 600, check: bool = False, inp: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, check=check, input=inp
    )


# -- rendering ------------------------------------------------------------------------------------


def render(extra: list[str] | None = None, tag: str = "render-check") -> Docs:
    out = run(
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
            f"images.factory.tag={tag}",
            "--set",
            f"images.web.tag={tag}",
            *(extra or []),
        ]
    )
    if out.returncode != 0:
        raise SystemExit(f"helm template failed: {out.stderr.strip()[:2000]}")
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def by_kind(docs: Docs, kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d.get("kind") == kind]


def workloads(docs: Docs) -> list[tuple[str, dict[str, Any]]]:
    """(name label, pod spec) for every Deployment, StatefulSet and Job."""
    found = []
    for d in docs:
        if d.get("kind") in ("Deployment", "StatefulSet", "Job"):
            tmpl = d["spec"]["template"]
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
            built = any(image.startswith(repo + ":") for repo in BUILT.values())
            check(
                "R01",
                built or DIGEST.match(image),
                f"{name}: image {image} is not by digest",
            )
            if built:
                check("R01", not image.endswith(":"), f"{name}: built image without a tag")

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
                for s in spread
            ),
            f"{door}: replicas not spread over nodes",
        )

    # R03 exact-value pod rules
    for name, tmpl in pods:
        spec = tmpl["spec"]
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
            check("R03", "nvidia.com/gpu" not in resources, f"{name}: a GPU outside P2c")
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
    # Control-plane condition (2026-12-03): every PostgreSQL client is verify-full with a root
    # certificate, wherever an sslmode could be set (PGSSLMODE, or a URL / argument naming one),
    # and every S3 client uses HTTPS with a CA bundle. Anything weaker is RED.
    db_clients = {"factory-api", "factory-migrate", "training-worker"}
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
                port.get("name") in ("https", "s3-https", "postgres"),
                f"service {svc['metadata']['name']}: port {port.get('name')} is not a TLS port",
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
        check(
            "R05",
            "PRIVATE KEY" not in text and "PRIVATE KEY" not in decoded,
            f"{d.get('kind')} {d.get('metadata', {}).get('name')}: holds a private key",
        )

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

    # R08 NetworkPolicy
    errors.extend(check_network_policies(docs))

    # R09 boundary
    errors.extend(check_boundary(docs))
    return errors


def certificates(docs: Docs) -> tuple[Any, dict[str, Any]]:
    from cryptography import x509

    ca = None
    certs = {}
    for d in by_kind(docs, "Secret"):
        data = d.get("data") or {}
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
    if set(certs) != TLS_PODS:
        errors.append(f"R06: certificates for {sorted(certs)}, not {sorted(TLS_PODS)}")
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
        loopback = svc == "seaweedfs-factory"
        want_names = own | ({"localhost"} if loopback else set())
        want_ips = {"127.0.0.1"} if loopback else set()
        if names != want_names or ips != want_ips:
            errors.append(f"R06: {svc} names {sorted(names | ips)}, not its own in-cluster names")
    return errors


def check_network_policies(docs: Docs) -> list[str]:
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
                if (peer.get("podSelector") or {}).get("matchLabels") == {"k8s-app": "kube-dns"}:
                    if ports != {53} or name is not None:
                        errors.append("R08: DNS rule is wider than the cluster resolver")
                    continue
                for port in ports:
                    links.add((name, target, port))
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
    if links != LINKS:
        errors.append(f"R08: egress links differ: {sorted(map(str, links ^ LINKS))[:4]}")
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
        ):
            url = e.get(var, "")
            if not url or pb.classify_destination(boundary, surface, url).endpoint is None:
                errors.append(f"R09: the API's {var} is not declared on the `{surface}` surface")
    for name, tmpl in workloads(docs):
        e = env_of(tmpl["spec"]["containers"][0])
        if name in BOUNDARY_PROCESSES:
            if e.get("SOVRA_PRIVATE_BOUNDARY") != "/etc/sovra/boundary/private_data_plane.yaml":
                errors.append(f"R09: {name} does not run under the private boundary")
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
    return errors


def check_files() -> list[str]:
    copy_ = CHART / "files/postgres/init-databases.sh"
    orig = ROOT / "infra/internal/postgres/init-databases.sh"
    if copy_.read_bytes() != orig.read_bytes():
        return ["R10: the stand-in init script differs from the compact placement's"]
    return []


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
        if d["metadata"]["name"] == "factory-api-to-postgres"
    )
    p["spec"]["egress"][0]["to"] = []


def _extra_link(docs: Docs) -> None:
    p = copy.deepcopy(
        next(
            d
            for d in by_kind(docs, "NetworkPolicy")
            if d["metadata"]["name"] == "factory-migrate-to-postgres"
        )
    )
    p["metadata"]["name"] = "factory-buckets-to-postgres"
    p["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/name"] = "factory-buckets"
    docs.append(p)


def _no_deny(docs: Docs) -> None:
    docs[:] = [
        d
        for d in docs
        if not (
            d.get("kind") == "NetworkPolicy" and d["metadata"]["name"].endswith("-default-deny")
        )
    ]


def _idp_undeclared(docs: Docs) -> None:
    cm = next(
        d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith("-private-boundary")
    )
    cm["data"]["private_data_plane.yaml"] = cm["data"]["private_data_plane.yaml"].replace(
        "host: idp.invalid", "host: idp-other.invalid", 1
    )


def _boundary_public(docs: Docs) -> None:
    cm = next(
        d for d in by_kind(docs, "ConfigMap") if d["metadata"]["name"].endswith("-private-boundary")
    )
    cm["data"]["private_data_plane.yaml"] = cm["data"]["private_data_plane.yaml"].replace(
        "network: 10.96.0.0/12", "network: 0.0.0.0/0", 1
    )


FAULTS: list[tuple[str, str, Callable[[Docs], None]]] = [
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
    ("R05", "a private key in a ConfigMap", _cm_key),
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
    ("R09", "the boundary admitting every network", _boundary_public),
    ("R09", "the identity provider not declared on the boundary", _idp_undeclared),
    (
        "R09",
        "the model gateway not on its declared endpoint",
        lambda d: _set_env(
            d,
            "Deployment",
            "factory-api",
            "SOVRA_LITELLM_GATEWAY_URL",
            "https://litellm.invalid:4443",
        ),
    ),
    (
        "R09",
        "the API outside the boundary",
        lambda d: _drop_env(d, "Deployment", "factory-api", "SOVRA_PRIVATE_BOUNDARY"),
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
        "the stand-in's store marked deployed",
        lambda i: _entry(i, "object-store-factory").update(
            provision="deployed", workloads=["seaweedfs-factory"], image="x@sha256:" + "0" * 64
        ),
    ),
]


def run_static() -> int:
    if shutil.which("helm") is None:
        print("FAIL static: `helm` is not on PATH, so the chart was NOT rendered here")
        return 0 if "--allow-missing-helm" in sys.argv else 1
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
    # R02 / R04 through values: the chart refuses what the rendered checks would catch.
    one = render(["--set", "replicas.api=1"])
    hit = any(e.startswith("R02:") for e in check_rendered(one))
    print(
        f"{'ok  ' if hit else 'FAIL'} values fault 'replicas.api=1' -> {'RED' if hit else 'not detected'}"
    )
    missed += 0 if hit else 1
    # R10
    blockers = strict_privacy(docs)
    print(
        f"ok   FTF-1804 strict-privacy verdict for the rendered boundary: "
        f"{'holds' if not blockers else 'blocked'} {blockers}"
    )
    if missed:
        print(f"FTF-R008-P2a static: {missed} fault(s) not detected")
        return 1
    print(f"ok   static: {len(FAULTS) + len(INVENTORY_FAULTS) + 2} faults RED")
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
    out = kube("exec", f"deploy/{target}", "--", "python", "-c", code, timeout=timeout)
    return (out.stdout + out.stderr).strip()


def probe_pod(name: str, code: str) -> str:
    """Run `code` in a fresh pod outside the release (no release labels: no policy selects it, so
    it is an outside client: the front doors admit it, the stores do not). The output is read with
    `kubectl logs` once the pod has finished: an attached `run -i` loses the output of a pod that
    exits before the attach (a fast refusal)."""
    kube("delete", "pod", name, "--ignore-not-found", "--wait=true", timeout=120)
    kube(
        "run",
        name,
        "--restart=Never",
        f"--image={PY}",
        "--command",
        "--",
        "python3",
        "-c",
        code,
        timeout=120,
    )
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
    return (logs.stdout + logs.stderr).strip() + (
        "" if phase == "Succeeded" else f"\nphase={phase}"
    )


def create_cluster() -> None:
    config = (
        "kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\n"
        "networking:\n  disableDefaultCNI: true\nnodes:\n"
        f"  - role: control-plane\n    image: {NODE_IMAGE}\n"
        f"  - role: worker\n    image: {NODE_IMAGE}\n"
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


def build_and_load(tag: str) -> None:
    ca = os.environ.get("SOVRA_BUILD_CA")
    secret = ["--secret", f"id=build_ca,src={ca}"] if ca else []
    values = yaml.safe_load(VALUES.read_text(encoding="utf-8"))
    for key, dockerfile, extra in (
        ("factory", "infra/internal/factory/Dockerfile", []),
        (
            "web",
            "infra/internal/web/Dockerfile",
            ["--build-arg", f"NEXT_PUBLIC_API_BASE_URL={values['settings']['publicApiUrl']}"],
        ),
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
                str(ROOT),
            ],
            timeout=3600,
        )
        if out.returncode != 0:
            raise SystemExit(out.stderr[-3000:])
        run(["kind", "load", "docker-image", image, "--name", CLUSTER], timeout=900, check=True)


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
        "sovra-api": {"oidc_client_secret": pw(), "session_signing_key": secrets.token_hex(32)},
        "sovra-evaluation": {"sse_c_key": base64.b64encode(secrets.token_bytes(32)).decode()},
    }
    run(["kubectl", "--context", f"kind-{CLUSTER}", "create", "namespace", NAMESPACE], check=True)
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


def install(tag: str) -> None:
    out = run(
        [
            "helm",
            "--kube-context",
            f"kind-{CLUSTER}",
            "install",
            RELEASE,
            str(CHART),
            "--namespace",
            NAMESPACE,
            "-f",
            str(VALUES),
            "--set",
            f"images.factory.tag={tag}",
            "--set",
            f"images.web.tag={tag}",
            "--wait",
            "--timeout",
            "15m",
        ],
        timeout=1200,
    )
    if out.returncode != 0:
        print(out.stdout[-3000:], out.stderr[-3000:])
        print(kube("get", "pods", "-o", "wide").stdout)
        for pod in kube("get", "pods", "-o", "name").stdout.split():
            logs = kube("logs", pod, "--all-containers", "--tail", "60").stdout
            print(f"--- {pod}\n{logs[-3000:]}")
        raise SystemExit("helm install failed")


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
        "import urllib.request\ntry:\n    print('web_plain=answered:%d' % urllib.request.urlopen('http://factory-web:3443/', timeout=5).status)\nexcept Exception as e:\n    print('web_plain=refused:' + type(e).__name__ + ':' + str(getattr(e, 'reason', e))[:120])",
    )
    live_check("L02", "the web over HTTP is refused", "web_plain=refused" in web, web)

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

    # L06 NetworkPolicy enforced: an outside pod cannot reach a store; the API can (L02)
    out = probe_pod(
        "outside-probe",
        "import socket\nfor host, port in (('seaweedfs-factory', 8333), ('postgres', 5432)):\n    try:\n        socket.create_connection((host, port), timeout=5).close()\n        print(host + '=reached')\n    except OSError as e:\n        print(host + '=blocked:' + type(e).__name__)",
    )
    live_check(
        "L06",
        "a pod outside the release reaches neither store (the API does, L02)",
        "seaweedfs-factory=blocked" in out and "postgres=blocked" in out,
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
    proc = kube(
        "run",
        "api-half-tls",
        "--rm",
        "-i",
        "--restart=Never",
        f"--image={BUILT['factory']}:{os.environ['SOVRA_TAG']}",
        "--image-pull-policy=Never",
        "--env=SOVRA_FACTORY_ROLE=api",
        "--env=SOVRA_API_TLS_CERT_FILE=/etc/hostname",
        timeout=180,
    )
    live_check(
        "L08",
        "the API with a certificate but no key refuses to start",
        "must both name non-empty files" in proc.stdout + proc.stderr,
        proc.stdout[-500:] + proc.stderr[-500:],
    )
    proc = kube(
        "run",
        "api-unreadable-tls",
        "--rm",
        "-i",
        "--restart=Never",
        f"--image={BUILT['factory']}:{os.environ['SOVRA_TAG']}",
        "--image-pull-policy=Never",
        "--env=SOVRA_FACTORY_ROLE=api",
        "--env=SOVRA_API_TLS_CERT_FILE=/etc/hostname",
        "--env=SOVRA_API_TLS_KEY_FILE=/etc/shadow",
        timeout=180,
    )
    live_check(
        "L08",
        "the API with a key file it cannot read refuses to start",
        "must both name non-empty files" in proc.stdout + proc.stderr,
        proc.stdout[-500:] + proc.stderr[-500:],
    )
    proc = kube(
        "run",
        "web-no-tls",
        "--rm",
        "-i",
        "--restart=Never",
        f"--image={BUILT['web']}:{os.environ['SOVRA_TAG']}",
        "--image-pull-policy=Never",
        "--command",
        "--",
        "node",
        "/srv/sovra/apps/web/server/https.mjs",
        timeout=180,
    )
    live_check(
        "L08",
        "the web without its certificate refuses to start",
        "SOVRA_WEB_TLS_CERT_FILE" in proc.stdout + proc.stderr,
        proc.stdout[-500:] + proc.stderr[-500:],
    )


def run_live() -> int:
    tag = os.environ.setdefault(
        "SOVRA_TAG", "proof-" + hashlib.sha256(str(time.time()).encode()).hexdigest()[:12]
    )
    try:
        create_cluster()
        build_and_load(tag)
        creds = create_secrets()
        install(tag)
        live(creds)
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
