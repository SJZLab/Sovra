#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,var-annotated,call-arg,return-value,method-assign,no-redef,operator,name-defined,valid-type"
# ruff: noqa: E501
"""FTF-0804-P4 task proof (no network, no cluster): the job's object storage identity and its
private endpoint, in FTF-0805's admission (requalified) and the BYOC provider.

A  declarations: ObjectStorage / StorageDeclaration / AdmissionPolicy refuse every malformed or
   mixed declaration; the closed cloud table; bucket and prefix derived from org and project;
B  the job pod's storage parts per mode, exactly (nothing implicit when undeclared);
C  validate (no probe pod): the ServiceAccount binding (missing, mismatched, foreign, implicit),
   the Secret's keys (never its values), the endpoint on the allowed egress, IP literals and
   in-cluster Services classified, any other hostname unresolved;
D  the dry-run pod: the audience-bound token (none / API / other audience, a second token,
   expiry above 3600, a token when none is declared, a missing token), the closed injection table
   (env and volumes), credentials only through secretKeyRef of the declared Secret;
E  admission: the endpoint resolved in the probe pod -- every answer private; a mixed answer,
   loopback, link-local, metadata (address or hostname) or public answer refused; no answer
   unresolved;
F  the BYOC provider: the Job carries the derived bucket/prefix and the declared identity; a
   blocked admission creates no Job; the CLI declares storage completely or not at all.

Run: `uv run python3 tests/tasks/test_ftf_0804_p4.py`
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import workers.training.__main__ as worker  # noqa: E402
import workers.training.byoc_kubernetes_provider as bk  # noqa: E402
import workers.training.provisioning_security_policies as psp  # noqa: E402

CID = "FTF-0804-P4"
CHECKS = [0]
FAILURES: list[str] = []
ORG = "11111111-1111-4111-8111-111111111111"
PROJ = "22222222-2222-4222-8222-222222222222"
ARN = "arn:aws:iam::123456789012:role/sovra-tenant-a"
GSA = "sovra-tenant@sovra-project.iam.gserviceaccount.com"
AZ = "0b0c0d0e-1111-4111-8111-0804aaaaaaaa"
STORE = psp.Endpoint("10.0.0.5", 8080)
SVC_HOST = "seaweedfs.sovra-storage.svc.cluster.local"


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


t5 = _load("t0805_for_p4", "tests/tasks/test_ftf_0805.py")
R = psp.KubectlResult


def storage(**over: Any) -> psp.ObjectStorage:
    kw: dict[str, Any] = {
        "endpoint": STORE,
        "bucket": "sovra-0123456789abcdef01234567",
        "prefix": f"org-{ORG}/project-{PROJ}/",
        "mode": "secret_reference",
        "secret_name": "tenant-store",
    }
    kw.update(over)
    return psp.ObjectStorage(**kw)


def wi(cloud: str, binding: str, **over: Any) -> psp.ObjectStorage:
    return storage(mode="workload_identity", cloud=cloud, binding=binding, secret_name=None, **over)


def target(store: psp.ObjectStorage | None, **over: Any) -> psp.ProvisioningTarget:
    return t5.target(storage=store, gpu_count=0, **over)


def refused(fn: Any) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


class StorageCluster(t5.FakeCluster):
    """FTF-0805's scripted cluster plus Services, a Secret's key listing and nslookup."""

    def __init__(self) -> None:
        super().__init__()
        self.services: dict[tuple[str, str], dict] = {
            ("sovra-storage", "seaweedfs"): {
                "metadata": {"name": "seaweedfs"},
                "spec": {
                    "type": "ClusterIP",
                    "clusterIP": "10.96.0.20",
                    "clusterIPs": ["10.96.0.20"],
                },
            }
        }
        self.secret_keys: dict[str, str] = {"tenant-store": "access_key_id\nsecret_access_key\n"}
        self.secret_rc = 0
        self.nslookup: dict[str, tuple[int, str]] = {}
        self.secret_reads: list[list[str]] = []

    def _get(self, args: list[str]) -> R:
        resource = args[args.index("get") + 1]
        name = args[args.index("get") + 2]
        if resource in self.fail_get:
            return self.fail_get[resource]
        if resource == "service":
            ns = args[args.index("-n") + 1]
            obj = self.services.get((ns, name))
            if obj is None:
                return R(1, "", f'Error from server (NotFound): services "{name}" not found')
            return R(0, json.dumps(obj), "")
        if resource == "secret":
            self.secret_reads.append(args)
            if self.secret_rc:
                return R(self.secret_rc, "", "Error from server (Forbidden): secrets is forbidden")
            return R(0, self.secret_keys.get(name, ""), "")
        return super()._get(args)

    def __call__(self, args, *, stdin=None, timeout=60.0):
        args = list(args)
        if "exec" in args and "nslookup" in args:
            self.calls.append((tuple(args), stdin, timeout))
            rc, out = self.nslookup.get(args[-1], (1, ""))
            return R(rc, out, "" if rc == 0 else "nslookup: can't resolve")
        return super().__call__(args, stdin=stdin, timeout=timeout)


def answer(host: str, *ips: str) -> tuple[int, str]:
    lines = ["Server:\t\t10.96.0.10", "Address:\t10.96.0.10:53", "", f"Name:\t{host}"]
    lines += [f"Address: {ip}" for ip in ips]
    return 0, "\n".join(lines) + "\n"


def controls(cluster: StorageCluster, t: psp.ProvisioningTarget) -> set[str]:
    findings, _ = psp.validate_cluster_controls(t, cluster, clock=t5.Clock())
    return {f.code for f in findings}


def admitted(cluster: StorageCluster, t: psp.ProvisioningTarget) -> Any:
    return psp.admit_provisioning(t, cluster, clock=t5.Clock())


def storage_codes(result: Any) -> set[str]:
    return {f.code for f in getattr(result, "findings", ()) if f.control == "object_storage"}


def annotate(cluster: StorageCluster, **annotations: str) -> None:
    cluster.sa["metadata"]["annotations"] = dict(annotations)


# --- A: declarations ----------------------------------------------------------------------------


def section_a() -> None:
    check("A1", "a secret_reference declaration is accepted", storage().identity is None)
    for cloud, binding in (("eks", ARN), ("gke", GSA), ("aks", AZ)):
        got = wi(cloud, binding)
        check(
            "A2",
            f"a {cloud} workload identity is accepted with its own binding shape",
            got.identity is psp.CLOUD_IDENTITIES[cloud],
        )
    for name, fn in {
        "bucket with upper case": lambda: storage(bucket="Sovra-x"),
        "bucket too short": lambda: storage(bucket="ab"),
        "bucket with a slash": lambda: storage(bucket="a/b/c"),
        "prefix without a trailing slash": lambda: storage(prefix="org-a"),
        "prefix with a leading slash": lambda: storage(prefix="/org-a/"),
        "prefix with dot-dot": lambda: storage(prefix="../org-a/"),
        "unknown mode": lambda: storage(mode="anonymous"),
        "mode with a leading space": lambda: storage(mode=" secret_reference"),
        "mode in upper case": lambda: storage(mode="SECRET_REFERENCE"),
        "workload mode in upper case": lambda: storage(
            mode="WORKLOAD_IDENTITY", cloud="eks", binding=ARN, secret_name=None
        ),
        "endpoint not an Endpoint": lambda: storage(endpoint="10.0.0.5:8080"),
        "workload identity without a cloud": lambda: storage(
            mode="workload_identity", secret_name=None, binding=ARN
        ),
        "workload identity of an unknown cloud": lambda: wi("ibm", ARN),
        "eks with a gke binding": lambda: wi("eks", GSA),
        "eks with an arn of another service": lambda: wi("eks", "arn:aws:s3:::bucket"),
        "gke with an arn": lambda: wi("gke", ARN),
        "aks with a non-uuid client id": lambda: wi("aks", "client-1"),
        "aks with an upper-case client id": lambda: wi("aks", AZ.upper()),
        "workload identity with a secret too": lambda: storage(
            mode="workload_identity", cloud="eks", binding=ARN
        ),
        "secret_reference with a cloud": lambda: storage(cloud="eks"),
        "secret_reference with a binding": lambda: storage(binding=ARN),
        "secret_reference without a secret": lambda: storage(secret_name=None),
        "secret_reference with a bad secret name": lambda: storage(secret_name="Tenant_Store"),
        "target storage not an ObjectStorage": lambda: t5.target(
            storage={"mode": "secret_reference"}
        ),
        "policy storage not a StorageDeclaration": lambda: bk.AdmissionPolicy(
            service_account="sovra-job",
            job_labels={"app": "x"},
            probe_image=t5.PROBE_IMG,
            allowed_egress=STORE,
            denied_egress=psp.Endpoint("10.0.0.6", 8080),
            storage=storage(),
        ),
        "a declaration with an unknown cloud": lambda: bk.StorageDeclaration(
            endpoint=STORE, mode="workload_identity", cloud="ibm", binding=ARN
        ),
        "a declaration without a secret": lambda: bk.StorageDeclaration(
            endpoint=STORE, mode="secret_reference"
        ),
    }.items():
        check("A3", f"refused: {name}", refused(fn))
    check(
        "A4",
        "the cloud table is closed: eks, gke, aks",
        set(psp.CLOUD_IDENTITIES) == {"eks", "gke", "aks"},
    )
    check(
        "A5",
        "each cloud's annotation, audience and token volume",
        [(c.annotation, c.audience, c.token_volume) for c in psp.CLOUD_IDENTITIES.values()]
        == [
            ("eks.amazonaws.com/role-arn", "sts.amazonaws.com", "aws-iam-token"),
            ("iam.gke.io/gcp-service-account", None, None),
            # FTF-0804-F1: AKS workload identity is refused behind private egress, so nothing of
            # its token is rendered; only the annotation (foreign-binding detection) remains.
            ("azure.workload.identity/client-id", None, None),
        ],
    )
    check(
        "A6",
        "each cloud's webhook may inject exactly these env names",
        {k: sorted(c.webhook_env) for k, c in psp.CLOUD_IDENTITIES.items()}
        == {
            "eks": [
                "AWS_DEFAULT_REGION",
                "AWS_REGION",
                "AWS_ROLE_ARN",
                "AWS_STS_REGIONAL_ENDPOINTS",
                "AWS_WEB_IDENTITY_TOKEN_FILE",
            ],
            "gke": [],
            "aks": [],
        },
    )
    bucket, prefix = bk.storage_location(ORG, PROJ)
    check(
        "A7",
        "bucket and prefix are derived from organisation and project",
        bucket == "sovra-" + hashlib.sha256(f"{ORG}\n{PROJ}".encode()).hexdigest()[:24]
        and prefix == f"org-{ORG}/project-{PROJ}/",
    )
    other_org, other_proj = (
        "33333333-3333-4333-8333-333333333333",
        "44444444-4444-4444-8444-444444444444",
    )
    check(
        "A8",
        "another organisation or another project gets another bucket and prefix",
        len(
            {
                bk.storage_location(ORG, PROJ),
                bk.storage_location(other_org, PROJ),
                bk.storage_location(ORG, other_proj),
            }
        )
        == 3
        and len(
            {
                bk.storage_location(ORG, PROJ)[0],
                bk.storage_location(other_org, PROJ)[0],
                bk.storage_location(ORG, other_proj)[0],
            }
        )
        == 3,
    )
    declared = bk.StorageDeclaration(
        endpoint=STORE, mode="secret_reference", secret_name="tenant-store"
    )
    check(
        "A9",
        "a declaration binds to its organisation and project only",
        declared.bound(ORG, PROJ) == storage(bucket=bucket, prefix=prefix),
    )
    check("A10", "the token lifetime bound is one hour", psp.TOKEN_MAX_SECONDS == 3600)


# --- B: the pod's storage parts -----------------------------------------------------------------


def section_b() -> None:
    check(
        "B1",
        "no storage declared: no env, no volume, no mount, no label",
        psp.storage_pod_parts(None) == ([], [], [], {}),
    )
    plain = [
        {"name": "SOVRA_OBJECT_STORE_ENDPOINT", "value": "10.0.0.5:8080"},
        {"name": "SOVRA_OBJECT_STORE_BUCKET", "value": storage().bucket},
        {"name": "SOVRA_OBJECT_STORE_PREFIX", "value": storage().prefix},
    ]
    env, vols, mounts, labels = psp.storage_pod_parts(storage())
    check(
        "B2",
        "secret_reference: the settings, then credentials only by secretKeyRef of the declared Secret",
        env
        == [
            *plain,
            {"name": "SOVRA_OBJECT_STORE_IDENTITY", "value": "secret_reference"},
            {
                "name": "AWS_ACCESS_KEY_ID",
                "valueFrom": {"secretKeyRef": {"name": "tenant-store", "key": "access_key_id"}},
            },
            {
                "name": "AWS_SECRET_ACCESS_KEY",
                "valueFrom": {"secretKeyRef": {"name": "tenant-store", "key": "secret_access_key"}},
            },
        ]
        and (vols, mounts, labels) == ([], [], {}),
    )
    env, vols, mounts, labels = psp.storage_pod_parts(wi("eks", ARN))
    check(
        "B3",
        "eks: role and token-file env, ONE projected token for sts.amazonaws.com, 3600 s, read-only",
        env[-2:]
        == [
            {"name": "AWS_ROLE_ARN", "value": ARN},
            {
                "name": "AWS_WEB_IDENTITY_TOKEN_FILE",
                "value": "/var/run/secrets/eks.amazonaws.com/serviceaccount/token",
            },
        ]
        and env[3] == {"name": "SOVRA_OBJECT_STORE_IDENTITY", "value": "workload_identity"}
        and vols
        == [
            {
                "name": "aws-iam-token",
                "projected": {
                    "sources": [
                        {
                            "serviceAccountToken": {
                                "audience": "sts.amazonaws.com",
                                "expirationSeconds": 3600,
                                "path": "token",
                            }
                        }
                    ]
                },
            }
        ]
        and mounts
        == [
            {
                "name": "aws-iam-token",
                "mountPath": "/var/run/secrets/eks.amazonaws.com/serviceaccount",
                "readOnly": True,
            }
        ]
        and labels == {},
    )
    env, vols, mounts, labels = psp.storage_pod_parts(wi("gke", GSA))
    check(
        "B4",
        "gke: no token in the pod, no binding env (the metadata server federates)",
        len(env) == 4 and (vols, mounts, labels) == ([], [], {}),
    )
    env, vols, mounts, labels = psp.storage_pod_parts(wi("aks", AZ))
    check(
        "B5",
        "aks (FTF-0804-F1, refused behind private egress): no token, no Azure env, no use label",
        len(env) == 4 and (vols, mounts, labels) == ([], [], {}),
    )
    pod = psp.build_job_pod_manifest(target(wi("eks", ARN)), "job-1")
    main = pod["spec"]["containers"][0]
    check(
        "B6",
        "the job pod carries them: env, the token volume and mount; automount stays off",
        main["env"] == psp.storage_pod_parts(wi("eks", ARN))[0]
        and pod["spec"]["volumes"] == psp.storage_pod_parts(wi("eks", ARN))[1]
        and main["volumeMounts"] == psp.storage_pod_parts(wi("eks", ARN))[2]
        and pod["spec"]["automountServiceAccountToken"] is False,
    )
    bare = psp.build_job_pod_manifest(target(None), "job-1")
    check(
        "B7",
        "an undeclared job pod is unchanged: no env, no volumes",
        "env" not in bare["spec"]["containers"][0] and "volumes" not in bare["spec"],
    )
    secret_pod = psp.build_job_pod_manifest(target(storage()), "job-1")
    check(
        "B8",
        "a secret_reference pod has no volume and no mount",
        "volumes" not in secret_pod["spec"]
        and "volumeMounts" not in secret_pod["spec"]["containers"][0],
    )


# --- C: validate --------------------------------------------------------------------------------


def section_c() -> None:
    c = StorageCluster()
    check(
        "C1",
        "secret_reference on a healthy namespace: no finding",
        controls(c, target(storage())) == set(),
    )
    check(
        "C2",
        "the Secret is read as key names only (a go-template over .data), never -o json",
        c.secret_reads
        and all(
            "-o" in a and a[a.index("-o") + 1].startswith("go-template=") and "json" not in a
            for a in c.secret_reads
        ),
    )
    c = StorageCluster()
    c.secret_keys["tenant-store"] = "access_key_id\n"
    check(
        "C3",
        "a Secret without the secret key: storage_secret_missing",
        "storage_secret_missing" in controls(c, target(storage())),
    )
    c = StorageCluster()
    c.secret_keys.pop("tenant-store")
    check(
        "C4",
        "no such Secret: storage_secret_missing",
        "storage_secret_missing" in controls(c, target(storage())),
    )
    c = StorageCluster()
    c.secret_keys["tenant-store"] = "access_key_id\n"
    findings, _ = psp.validate_cluster_controls(target(storage()), c, clock=t5.Clock())
    check(
        "C4b",
        "the finding names the missing key, never a value",
        [f.detail for f in findings if f.code == "storage_secret_missing"] == ["secret_access_key"],
    )
    c = StorageCluster()
    c.secret_rc = 1
    findings, _ = psp.validate_cluster_controls(target(storage()), c, clock=t5.Clock())
    got = {f.code: f.outcome for f in findings}
    check(
        "C5",
        "an unreadable Secret is indeterminate, never assumed present",
        got.get("storage_secret_missing") == "indeterminate",
    )
    for cloud, binding in (("eks", ARN), ("gke", GSA), ("aks", AZ)):
        identity = psp.CLOUD_IDENTITIES[cloud]
        c = StorageCluster()
        annotate(c, **{identity.annotation: binding})
        expected = (
            {"workload_identity_unavailable_private_egress"} if cloud == "aks" else set()
        )  # FTF-0804-F1: AKS needs a public token exchange
        check(
            "C6",
            f"{cloud}: the declared binding on the ServiceAccount: {expected or 'no finding'}",
            controls(c, target(wi(cloud, binding))) == expected,
        )
        c = StorageCluster()
        check(
            "C7",
            f"{cloud}: no binding on the ServiceAccount: storage_identity_binding_missing",
            "storage_identity_binding_missing" in controls(c, target(wi(cloud, binding))),
        )
        c = StorageCluster()
        annotate(c, **{identity.annotation: binding + "x" if cloud != "aks" else AZ[:-1] + "b"})
        check(
            "C8",
            f"{cloud}: another value bound: storage_identity_binding_mismatch",
            "storage_identity_binding_mismatch" in controls(c, target(wi(cloud, binding))),
        )
        c = StorageCluster()
        annotate(c, **{identity.annotation: binding + " "})
        check(
            "C8b",
            f"{cloud}: a binding that differs only by whitespace is a mismatch",
            "storage_identity_binding_mismatch" in controls(c, target(wi(cloud, binding))),
        )
        for other, other_identity in psp.CLOUD_IDENTITIES.items():
            if other == cloud:
                continue
            c = StorageCluster()
            annotate(c, **{identity.annotation: binding, other_identity.annotation: "x"})
            check(
                "C9",
                f"{cloud}: a {other} binding as well: storage_identity_foreign_binding",
                "storage_identity_foreign_binding" in controls(c, target(wi(cloud, binding))),
            )
        for declared in (storage(), None):
            c = StorageCluster()
            annotate(c, **{identity.annotation: binding})
            check(
                "C10",
                f"a {cloud} binding while {'secret_reference' if declared else 'nothing'} is declared: foreign (nothing implicit)",
                "storage_identity_foreign_binding" in controls(c, target(declared)),
            )
    c = StorageCluster()
    annotate(c, **{"sovra.io/other": "x"})
    check(
        "C11", "an unrelated annotation is not a binding", controls(c, target(storage())) == set()
    )
    c = StorageCluster()
    check(
        "C12",
        "an endpoint other than the allowed egress: storage_endpoint_not_allowed_egress",
        "storage_endpoint_not_allowed_egress"
        in controls(c, target(storage(endpoint=psp.Endpoint("10.0.0.7", 8080)))),
    )
    check(
        "C13",
        "...the same host on another port is not the allowed egress",
        "storage_endpoint_not_allowed_egress"
        in controls(StorageCluster(), target(storage(endpoint=psp.Endpoint("10.0.0.5", 9000)))),
    )
    for addr, ok in (
        ("10.0.0.5", True),
        ("172.16.4.2", True),
        ("192.168.1.9", True),
        ("fd12:3456::5", True),
        ("8.8.8.8", False),
        ("127.0.0.1", False),
        ("169.254.169.254", False),
        ("169.254.1.1", False),
        ("100.100.100.200", False),
        ("fd00:ec2::254", False),
        ("0:0:0:0:0:0:0:1", False),
        ("fe80::1", False),
        ("100.64.0.1", False),
        ("0xa000009", False),
        ("167772169", False),
        ("012.0.0.11", False),
        ("10.0.0.011", False),
    ):
        ep = psp.Endpoint(addr, 8080)
        got = controls(StorageCluster(), target(storage(endpoint=ep), allowed_egress=ep))
        check(
            "C14",
            f"an IP-literal endpoint {addr}: {'private' if ok else 'refused'}",
            ("storage_endpoint_not_private" not in got) is ok,
        )
    svc = psp.Endpoint(SVC_HOST, 8333)
    check(
        "C15",
        "an in-cluster Service with a private ClusterIP: no finding",
        controls(StorageCluster(), target(storage(endpoint=svc), allowed_egress=svc)) == set(),
    )
    for name, spec, code in (
        (
            "ExternalName",
            {"type": "ExternalName", "externalName": "s3.amazonaws.com"},
            "storage_endpoint_not_private",
        ),
        (
            "headless",
            {"type": "ClusterIP", "clusterIP": "None", "clusterIPs": ["None"]},
            "storage_endpoint_unresolved",
        ),
        (
            "a public ClusterIP",
            {"type": "ClusterIP", "clusterIP": "8.8.8.8", "clusterIPs": ["8.8.8.8"]},
            "storage_endpoint_not_private",
        ),
        (
            "dual-stack with one public",
            {
                "type": "ClusterIP",
                "clusterIP": "10.96.0.20",
                "clusterIPs": ["10.96.0.20", "2001:db8::1"],
            },
            "storage_endpoint_not_private",
        ),
    ):
        c = StorageCluster()
        c.services[("sovra-storage", "seaweedfs")]["spec"] = spec
        check(
            "C16",
            f"a {name} Service: {code}",
            code in controls(c, target(storage(endpoint=svc), allowed_egress=svc)),
        )
    c = StorageCluster()
    c.services.clear()
    check(
        "C17",
        "a Service that does not exist: not private",
        "storage_endpoint_not_private"
        in controls(c, target(storage(endpoint=svc), allowed_egress=svc)),
    )
    ext = psp.Endpoint("store.tenant.example", 443)
    findings, _ = psp.validate_cluster_controls(
        target(storage(endpoint=ext), allowed_egress=ext), StorageCluster(), clock=t5.Clock()
    )
    got = {f.code: f.outcome for f in findings}
    check(
        "C18",
        "validate cannot resolve another hostname (no probe pod): unresolved, indeterminate",
        got.get("storage_endpoint_unresolved") == "indeterminate",
    )
    c = StorageCluster()
    c.fail_get["service"] = R(1, "", "Unable to connect to the server")
    findings, _ = psp.validate_cluster_controls(
        target(storage(endpoint=svc), allowed_egress=svc), c, clock=t5.Clock()
    )
    check(
        "C19",
        "an unreadable Service is indeterminate",
        any(f.control == "object_storage" and f.outcome == "indeterminate" for f in findings),
    )
    check(
        "C20",
        "no storage declared: no Secret read, no storage finding",
        controls((c := StorageCluster()), target(None)) == set() and c.secret_reads == [],
    )


# --- D: the dry-run pod -------------------------------------------------------------------------


def _token(
    audience: Any = "sts.amazonaws.com", expiry: Any = 3600, name: str = "aws-iam-token"
) -> dict:
    tok: dict[str, Any] = {"path": "token"}
    if audience is not None:
        tok["audience"] = audience
    if expiry is not None:
        tok["expirationSeconds"] = expiry
    return {"name": name, "projected": {"sources": [{"serviceAccountToken": tok}]}}


def _eks_cluster(mutate: Any) -> StorageCluster:
    c = StorageCluster()
    annotate(c, **{"eks.amazonaws.com/role-arn": ARN})
    c.mutate = mutate
    return c


def _set_volumes(volumes: list) -> Any:
    def mutate(pod: dict) -> None:
        pod["spec"]["volumes"] = volumes

    return mutate


def _main_env(change: Any) -> Any:
    def mutate(pod: dict) -> None:
        change(pod["spec"]["containers"][0].setdefault("env", []))

    return mutate


def section_d() -> None:
    eks = target(wi("eks", ARN))
    check(
        "D0",
        "the eks pod as built passes the dry-run checks",
        controls(_eks_cluster(None), eks) == set(),
    )
    for name, volumes, code in (
        (
            "a token without an audience (the API server's)",
            [_token(audience=None)],
            "storage_token_audience_invalid",
        ),
        (
            "the API server audience",
            [_token(audience="https://kubernetes.default.svc")],
            "storage_token_audience_invalid",
        ),
        (
            "another cloud's audience",
            [_token(audience="api://AzureADTokenExchange")],
            "storage_token_audience_invalid",
        ),
        ("an empty audience", [_token(audience="")], "storage_token_audience_invalid"),
        ("a second token", [_token(), _token(name="aws-iam-token-2")], "storage_token_duplicate"),
        ("expiry above one hour", [_token(expiry=7200)], "storage_token_expiry_too_long"),
        ("expiry as text", [_token(expiry="3600")], "storage_token_expiry_too_long"),
        ("no token at all", [], "storage_token_missing"),
    ):
        check(
            "D1", f"eks: {name}: {code}", code in controls(_eks_cluster(_set_volumes(volumes)), eks)
        )
    findings, _ = psp.validate_cluster_controls(
        eks, _eks_cluster(_set_volumes([_token(audience=None)])), clock=t5.Clock()
    )
    check(
        "D1b",
        "the finding shows the audience it saw (none)",
        [f.detail for f in findings if f.code == "storage_token_audience_invalid"] == ["None"],
    )
    good = _token()
    check(
        "D1c",
        "the token under another volume name: storage_injection_unexpected",
        "storage_injection_unexpected"
        in controls(_eks_cluster(_set_volumes([{**good, "name": "other-token"}])), eks),
    )
    check(
        "D1d",
        "a ConfigMap volume named like the token volume: storage_injection_unexpected",
        "storage_injection_unexpected"
        in controls(
            _eks_cluster(
                _set_volumes([good, {"name": "aws-iam-token", "configMap": {"name": "x"}}])
            ),
            eks,
        ),
    )
    check(
        "D2",
        "eks: expiry omitted (the API default, one hour) is accepted",
        controls(_eks_cluster(_set_volumes([_token(expiry=None)])), eks) == set(),
    )
    check(
        "D3",
        "eks: expiry below one hour is accepted",
        controls(_eks_cluster(_set_volumes([_token(expiry=600)])), eks) == set(),
    )
    for declared, label in (
        (storage(), "secret_reference"),
        (None, "nothing"),
        (wi("gke", GSA), "gke"),
    ):
        c = StorageCluster()
        if declared is not None and declared.identity is not None:
            annotate(c, **{declared.identity.annotation: GSA})
        c.mutate = _set_volumes([_token()])
        check(
            "D4",
            f"a token volume while {label} is declared: storage_token_undeclared",
            "storage_token_undeclared" in controls(c, target(declared)),
        )
    for name, extra in (
        ("a Secret volume", {"name": "creds", "secret": {"secretName": "tenant-store"}}),
        ("a ConfigMap volume", {"name": "cfg", "configMap": {"name": "x"}}),
        (
            "a projected Secret",
            {
                "name": "aws-iam-token",
                "projected": {"sources": [{"secret": {"name": "tenant-store"}}]},
            },
        ),
        ("a downward API volume", {"name": "info", "downwardAPI": {"items": []}}),
    ):
        c = _eks_cluster(_set_volumes([_token(), extra]))
        check(
            "D5",
            f"{name} beside the token: storage_injection_unexpected",
            "storage_injection_unexpected" in controls(c, eks),
        )
    check(
        "D6",
        "an emptyDir beside the token is accepted",
        controls(_eks_cluster(_set_volumes([_token(), {"name": "scratch", "emptyDir": {}}])), eks)
        == set(),
    )
    for name, change, code in (
        (
            "an env name outside the table",
            lambda env: env.append({"name": "HTTP_PROXY", "value": "x"}),
            "storage_injection_unexpected",
        ),
        (
            "the endpoint rewritten",
            lambda env: env.__setitem__(
                0, {"name": "SOVRA_OBJECT_STORE_ENDPOINT", "value": "8.8.8.8:443"}
            ),
            "storage_injection_unexpected",
        ),
        (
            "the role rewritten",
            lambda env: env.__setitem__(-2, {"name": "AWS_ROLE_ARN", "value": ARN + "2"}),
            "storage_injection_unexpected",
        ),
        (
            "an access key as a literal",
            lambda env: env.append({"name": "AWS_ACCESS_KEY_ID", "value": "AKIA-literal"}),
            "storage_secret_literal",
        ),
        (
            "a webhook env name taken from a Secret",
            lambda env: env.append(
                {"name": "AWS_REGION", "valueFrom": {"secretKeyRef": {"name": "x", "key": "y"}}}
            ),
            "storage_injection_unexpected",
        ),
        (
            "an azure webhook name on eks",
            lambda env: env.append({"name": "AZURE_TENANT_ID", "value": "t"}),
            "storage_injection_unexpected",
        ),
    ):
        check("D7", f"eks: {name}: {code}", code in controls(_eks_cluster(_main_env(change)), eks))
    check(
        "D8",
        "eks: the webhook's AWS_REGION is accepted",
        controls(
            _eks_cluster(
                _main_env(lambda env: env.append({"name": "AWS_REGION", "value": "us-east-1"}))
            ),
            eks,
        )
        == set(),
    )
    c = _eks_cluster(
        lambda pod: pod["spec"]["containers"][0].__setitem__(
            "envFrom", [{"secretRef": {"name": "tenant-store"}}]
        )
    )
    check(
        "D9",
        "envFrom (a whole Secret into env): storage_secret_literal",
        "storage_secret_literal" in controls(c, eks),
    )
    sr = target(storage())
    for name, entry in (
        (
            "from another Secret",
            {
                "name": "AWS_SECRET_ACCESS_KEY",
                "valueFrom": {"secretKeyRef": {"name": "other", "key": "secret_access_key"}},
            },
        ),
        (
            "from another key",
            {
                "name": "AWS_SECRET_ACCESS_KEY",
                "valueFrom": {"secretKeyRef": {"name": "tenant-store", "key": "access_key_id"}},
            },
        ),
        ("as a literal", {"name": "AWS_SECRET_ACCESS_KEY", "value": "literal"}),
    ):

        def swap(env: list, entry: dict = entry) -> None:
            env[-1] = entry

        c = StorageCluster()
        c.mutate = _main_env(swap)
        check(
            "D10",
            f"secret_reference: the secret key {name}: storage_secret_literal",
            "storage_secret_literal" in controls(c, sr),
        )

    def sidecar(pod: dict) -> None:
        extra = copy.deepcopy(pod["spec"]["containers"][0])
        extra["name"] = "init"
        extra["env"] = [{"name": "AWS_ACCESS_KEY_ID", "value": "leak"}]
        pod["spec"]["initContainers"] = [extra]

    c = StorageCluster()
    c.mutate = sidecar
    check(
        "D11",
        "an init container's literal key is caught too",
        "storage_secret_literal" in controls(c, sr),
    )
    c = StorageCluster()
    c.mutate = _main_env(lambda env: env.append({"name": "LANG", "value": "C"}))
    check(
        "D12",
        "no storage declared: any env is outside the table",
        "storage_injection_unexpected" in controls(c, target(None)),
    )
    eks = target(wi("eks", ARN))
    c = StorageCluster()
    annotate(c, **{"eks.amazonaws.com/role-arn": ARN})
    c.mutate = _main_env(lambda env: env.append({"name": "AWS_REGION", "value": "eu-west-1"}))
    check("D13", "eks: the webhook's AWS_REGION is accepted", controls(c, eks) == set())
    aks = target(wi("aks", AZ))
    c = StorageCluster()
    annotate(c, **{"azure.workload.identity/client-id": AZ})
    c.mutate = _main_env(lambda env: env.append({"name": "AZURE_TENANT_ID", "value": "t"}))
    check(
        "D13b",
        "aks (FTF-0804-F1): refused, and an Azure webhook env is now outside the table",
        {"workload_identity_unavailable_private_egress", "storage_injection_unexpected"}
        <= controls(c, aks),
    )
    check(
        "D14",
        "the existing controls still hold beside storage (automount refused)",
        "service_account_token_mounted"
        in controls(
            _eks_cluster(lambda pod: pod["spec"].__setitem__("automountServiceAccountToken", True)),
            eks,
        ),
    )


# --- E: admission resolution --------------------------------------------------------------------


def section_e() -> None:
    svc = psp.Endpoint(SVC_HOST, 8333)
    ext = psp.Endpoint("store.tenant.example", 443)
    t_svc = target(storage(endpoint=svc), allowed_egress=svc)
    t_ext = target(storage(endpoint=ext), allowed_egress=ext)

    def with_connect(c: StorageCluster, ep: psp.Endpoint) -> StorageCluster:
        c.connect[(ep.host, ep.port)] = ["0"]
        return c

    c = with_connect(StorageCluster(), svc)
    c.nslookup[SVC_HOST] = answer(SVC_HOST, "10.96.0.20")
    result = admitted(c, t_svc)
    check(
        "E1",
        f"a private Service endpoint resolved in the probe pod: ADMITTED ({sorted(storage_codes(result))})",
        result.status == "ADMITTED"
        and result.evidence.get("storage_endpoint_addresses") == ["10.96.0.20"],
    )
    check(
        "E2",
        "the resolution ran inside the probe pod (kubectl exec ... nslookup)",
        any("exec" in a and "nslookup" in a for a, _, _ in c.calls),
    )
    for name, ips, code in (
        (
            "one private and one public answer",
            ("10.0.0.9", "8.8.8.8"),
            "storage_endpoint_not_private",
        ),
        ("a loopback answer", ("127.0.0.1",), "storage_endpoint_not_private"),
        ("an IPv6 loopback answer", ("::1",), "storage_endpoint_not_private"),
        ("a link-local answer", ("169.254.3.3",), "storage_endpoint_not_private"),
        ("the metadata address", ("169.254.169.254",), "storage_endpoint_not_private"),
        ("the AWS IPv6 metadata address", ("fd00:ec2::254",), "storage_endpoint_not_private"),
        ("a public answer", ("52.216.0.1",), "storage_endpoint_not_private"),
        ("a garbled answer", ("not-an-ip",), "storage_endpoint_not_private"),
    ):
        c = with_connect(StorageCluster(), ext)
        c.nslookup[ext.host] = answer(ext.host, *ips)
        result = admitted(c, t_ext)
        check(
            "E3",
            f"{name}: BLOCKED {code}, nothing granted",
            result.status == "BLOCKED"
            and code in storage_codes(result)
            and not hasattr(result, "job_manifest"),
        )
    c = with_connect(StorageCluster(), ext)
    c.nslookup[ext.host] = answer(ext.host, "10.0.0.9", "fd12::9")
    check(
        "E4",
        "every answer private (v4 and unique-local v6): ADMITTED",
        admitted(c, t_ext).status == "ADMITTED",
    )
    # Older busybox: "Address N: <ip> <ptr name>" -- every answer is still classified (review R1).
    for name, lines, ok in (
        ("private answers with PTR names", ["Address 1: 10.0.0.9 store.tenant.internal"], True),
        (
            "a public answer behind a PTR name",
            ["Address 1: 10.0.0.9", "Address 2: 52.216.0.1 s3-website.amazonaws.com"],
            False,
        ),
        (
            "the metadata address behind a PTR name",
            ["Address 1: 10.0.0.9", "Address 2: 169.254.169.254 metadata.google.internal"],
            False,
        ),
        ("an Address line with no address", ["Address 1: 10.0.0.9", "Address 2:"], False),
        ("an indented public answer", ["Address: 10.0.0.9", "  Address: 8.8.8.8"], False),
    ):
        c = with_connect(StorageCluster(), ext)
        out = (
            "Server:    10.96.0.10\nAddress 1: 10.96.0.10 kube-dns.kube-system.svc.cluster.local\n\nName:      store.tenant.example\n"
            + "\n".join(lines)
            + "\n"
        )
        c.nslookup[ext.host] = (0, out)
        result = admitted(c, t_ext)
        check(
            "E4b",
            f"{name}: {'ADMITTED' if ok else 'BLOCKED'}",
            (result.status == "ADMITTED") is ok
            and (ok or bool(storage_codes(result) & {"storage_endpoint_not_private"})),
        )
    meta = psp.Endpoint("metadata.google.internal", 80)
    c = with_connect(StorageCluster(), meta)
    c.nslookup[meta.host] = answer(meta.host, "10.0.0.9")
    check(
        "E5",
        "a metadata HOSTNAME is refused even with a private answer",
        "storage_endpoint_not_private"
        in storage_codes(admitted(c, target(storage(endpoint=meta), allowed_egress=meta))),
    )
    c = with_connect(StorageCluster(), ext)
    result = admitted(c, t_ext)
    got = {f.code: f.outcome for f in result.findings}
    check(
        "E6",
        "nslookup fails: unresolved, indeterminate, BLOCKED",
        result.status == "BLOCKED" and got.get("storage_endpoint_unresolved") == "indeterminate",
    )
    c = with_connect(StorageCluster(), ext)
    c.nslookup[ext.host] = (
        0,
        "Server:\t\t10.96.0.10\nAddress:\t10.96.0.10:53\n\n** server can't find store.tenant.example: NXDOMAIN\n",
    )
    check(
        "E7",
        "no answer after the server lines (the DNS server's own address is not an answer)",
        "storage_endpoint_unresolved" in storage_codes(admitted(c, t_ext)),
    )
    c = with_connect(StorageCluster(), ext)
    c.nslookup[ext.host] = (1, answer(ext.host, "10.0.0.9")[1])
    check(
        "E8",
        "an answer with a failing exit code is not trusted",
        "storage_endpoint_unresolved" in storage_codes(admitted(c, t_ext)),
    )
    c = StorageCluster()
    c.nslookup[ext.host] = answer(ext.host, "10.0.0.9")
    c.connect[(ext.host, ext.port)] = ["1"]
    result = admitted(c, t_ext)
    check(
        "E9",
        "the endpoint must be reachable (the allowed-egress control) before it is resolved",
        result.status == "BLOCKED" and not any("nslookup" in a for a, _, _ in c.calls),
    )
    c = StorageCluster()
    result = admitted(c, target(None))
    check(
        "E11",
        "no storage declared: ADMITTED, no lookup",
        result.status == "ADMITTED" and not any("nslookup" in a for a, _, _ in c.calls),
    )
    c = with_connect(StorageCluster(), ext)
    c.nslookup[ext.host] = answer(ext.host, "10.0.0.9")
    result = admitted(c, target(storage(endpoint=ext)))
    check(
        "E12",
        "an endpoint that is not the allowed egress is never looked up",
        "storage_endpoint_not_allowed_egress" in storage_codes(result)
        and not any("nslookup" in a for a, _, _ in c.calls),
    )
    lit = psp.Endpoint("10.0.0.5", 8080)
    c = StorageCluster()
    result = admitted(c, target(storage(endpoint=lit)))
    check(
        "E10",
        "an IP-literal endpoint needs no lookup; private: ADMITTED",
        result.status == "ADMITTED" and not any("nslookup" in a for a, _, _ in c.calls),
    )


# --- F: the BYOC provider and the CLI -----------------------------------------------------------


def section_f() -> None:
    t4 = _load("t0804_for_p4", "tests/tasks/test_ftf_0804.py")
    declared = bk.StorageDeclaration(
        endpoint=psp.Endpoint("10.0.0.5", 8080), mode="secret_reference", secret_name="tenant-store"
    )
    k = t4.FakeK8s()
    admit = t4.Admit()
    p = t4.provider(k, admit, adm=t4.policy(storage=declared))
    lease = p.provision_now(t4.request())
    target_seen = admit.calls[0][0] if admit.calls else None
    bucket, prefix = bk.storage_location(t4.ORG, t4.PROJ)
    check(
        "F1",
        f"provision hands admission the storage bound to this org and project ({type(lease).__name__})",
        target_seen is not None and target_seen.storage == declared.bound(t4.ORG, t4.PROJ),
    )
    job = k.jobs.get(getattr(lease, "job_name", ""), {})
    env = {
        e["name"]: e
        for e in job.get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("containers", [{}])[0]
        .get("env", [])
    }
    check(
        "F2",
        "the Job carries the derived bucket and prefix and the credentials only by secretKeyRef",
        env.get("SOVRA_OBJECT_STORE_BUCKET", {}).get("value") == bucket
        and env.get("SOVRA_OBJECT_STORE_PREFIX", {}).get("value") == prefix
        and env.get("AWS_SECRET_ACCESS_KEY")
        == {
            "name": "AWS_SECRET_ACCESS_KEY",
            "valueFrom": {"secretKeyRef": {"name": "tenant-store", "key": "secret_access_key"}},
        },
    )
    check(
        "F3",
        "no request field can set the bucket or prefix",
        not any(
            "bucket" in f or "prefix" in f for f in bk.KubernetesJobRequest.__dataclass_fields__
        ),
    )
    volumes = job.get("spec", {}).get("template", {}).get("spec", {}).get("volumes", [])
    check("F4", "the scratch volume stays", [v["name"] for v in volumes] == [bk.SCRATCH_VOLUME])
    eks_decl = bk.StorageDeclaration(
        endpoint=psp.Endpoint("10.0.0.5", 8080), mode="workload_identity", cloud="eks", binding=ARN
    )
    k = t4.FakeK8s()
    lease = t4.provider(k, t4.Admit(), adm=t4.policy(storage=eks_decl)).provision_now(t4.request())
    spec = (
        k.jobs.get(getattr(lease, "job_name", ""), {})
        .get("spec", {})
        .get("template", {})
        .get("spec", {})
    )
    check(
        "F5",
        "an eks Job keeps scratch AND the token volume and mount, automount off",
        [v["name"] for v in spec.get("volumes", [])] == [bk.SCRATCH_VOLUME, "aws-iam-token"]
        and [m["name"] for m in spec.get("containers", [{}])[0].get("volumeMounts", [])]
        == [bk.SCRATCH_VOLUME, "aws-iam-token"]
        and spec.get("automountServiceAccountToken") is False,
    )
    k = t4.FakeK8s()
    blocked = t4.provider(
        k, t4.Admit(admitted=False), adm=t4.policy(storage=declared)
    ).provision_now(t4.request())
    check(
        "F6",
        "a blocked admission (a refused endpoint) creates no Job",
        getattr(blocked, "code", "") == "admission_blocked" and not k.jobs,
    )
    aks_decl = bk.StorageDeclaration(
        endpoint=psp.Endpoint("10.0.0.5", 8080), mode="workload_identity", cloud="aks", binding=AZ
    )
    k = t4.FakeK8s()
    lease = t4.provider(k, t4.Admit(), adm=t4.policy(storage=aks_decl)).provision_now(t4.request())
    labels = (
        k.jobs.get(getattr(lease, "job_name", ""), {})
        .get("spec", {})
        .get("template", {})
        .get("metadata", {})
        .get("labels", {})
    )
    check(
        "F7",
        "an aks declaration (refused at real admission, FTF-0804-F1) renders no Azure use label; "
        "the policy and tenant labels stay",
        "azure.workload.identity/use" not in labels and labels.get(bk.ORGANIZATION_LABEL) == t4.ORG,
    )
    parser = worker._parser()
    base = [
        "byoc-kubernetes",
        "validate",
        "--context",
        "c",
        "--namespace",
        "n",
        "--organization-id",
        t4.ORG,
        "--project-id",
        t4.PROJ,
        *t4.policy_args(),
    ]
    args = parser.parse_args(base)
    check("F8", "no storage flags: no storage declared", worker._storage_declaration(args) is None)
    args = parser.parse_args(
        [
            *base,
            "--storage-endpoint",
            "10.0.0.5:8080",
            "--storage-identity",
            "secret_reference",
            "--storage-secret",
            "tenant-store",
        ]
    )
    check(
        "F9", "the flags declare exactly the storage", worker._storage_declaration(args) == declared
    )
    args = parser.parse_args(
        [
            *base,
            "--storage-endpoint",
            "10.0.0.5:8080",
            "--storage-identity",
            "workload_identity",
            "--storage-cloud",
            "eks",
            "--storage-binding",
            ARN,
        ]
    )
    check("F10", "the workload identity flags", worker._storage_declaration(args) == eks_decl)
    for extra in (
        ["--storage-secret", "tenant-store"],
        ["--storage-endpoint", "10.0.0.5:8080"],
        ["--storage-identity", "secret_reference", "--storage-secret", "s"],
        ["--storage-cloud", "eks"],
        ["--storage-binding", ARN],
    ):
        args = parser.parse_args([*base, *extra])
        check(
            "F11",
            f"a partial declaration {extra} is a usage error",
            refused(lambda a=args: worker._storage_declaration(a)),
        )
    err = io.StringIO()
    with redirect_stdout(io.StringIO()), redirect_stderr(err):
        rc = worker.main([*base, "--storage-endpoint", "10.0.0.5:8080"], env={})
    check(
        "F12",
        "the CLI answers a partial declaration with exit 2",
        rc == 2 and "USAGE_ERROR" in err.getvalue(),
    )


def main() -> None:
    section_a()
    section_b()
    section_c()
    section_d()
    section_e()
    section_f()
    if FAILURES:
        for failure in FAILURES[:150]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
