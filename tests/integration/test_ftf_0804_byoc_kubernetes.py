#!/usr/bin/env python3
"""FTF-0804-P1 -- the byoc_kubernetes provider on a REAL cluster.

Runs the training worker's real commands (`python -m workers.training byoc-kubernetes
submit|status|logs|cancel`, the wired callers of `BYOCKubernetesProvider`) as subprocesses with the
real `kubectl` against a disposable kind + Calico cluster built by FTF-0902's own bootstrap
(`create_cluster` in tests/integration/test_ftf_0902_network_policy_enforcement.py, imported), with
the namespace FTF-0805's integration test builds (`setup_namespace` in
tests/integration/test_ftf_0805_provisioning_security.py, imported): Pod Security `restricted`,
a ResourceQuota, a default-deny NetworkPolicy allowing one sink, a ServiceAccount with no token.
The namespace is then assigned to one organization and project by its `sovra.io/organization-id`
and `sovra.io/project-id` labels.

  submit-cpu        a CPU job is ADMITTED by FTF-0805's live admission and runs as a real Job:
                    its pod template is the hardened spec, the job's OWN egress to the allowed
                    sink connects and to the denied sink is blocked (from inside the job)
  status            pending/running -> succeeded, read from the real Job conditions
  logs              the job's real output, bounded
  replay/conflict   the same holder + request replays the same lease (no second Job); a changed
                    request for the same holder is holder_conflict
  cross-tenant      another organization's status / logs / cancel are job_not_found and the Job
                    is untouched; another organization's submit to this namespace is refused
  cross-project     another project of the same organization: status / logs / cancel are
                    job_not_found, its submit is refused; a namespace with no project label is
                    namespace_project_unbound
  cancel            a long job is deleted in the foreground; no Job and no pod remains
  gpu               a GPU request on a GPU-less cluster is BLOCKED_EXTERNAL, no Job
  psa-privileged    the namespace relabelled privileged -> admission_blocked, no Job
  no-cluster        an unknown kube context -> cluster_unreachable
  tenant-open       (round 2, B1) a NetworkPolicy selecting only the tenant label with open egress
                    -> admission_blocked naming it, no Job
  logs (round 2)    a secret the job prints is redacted in the provider's result
  validate (P2)     AVAILABLE with the real server version and kube-system UID; a GPU-less cluster
                    reports no GPU node and no device plugin (gpu_pool.ready false, both named)
  gpu-advertised    the node's status patched to advertise nvidia.com/gpu: the node is discovered
                    and eligible, but with no NVIDIA device plugin a GPU submit stays
                    gpu_capacity_unavailable and makes no Job (capacity alone is not a GPU)
  gpu-taint         a foreign NoSchedule taint on that node makes it ineligible; approving the
                    taint key with --gpu-toleration-key makes it eligible again; taint removed
  validate-controls (P3b) validate runs FTF-0805's read-only controls: AVAILABLE on the admitted
                    namespace, admission_blocked naming the open policy while tenant-open exists
  events (P3b)      every worker command writes one span and one log content-free event to stderr
  lease (P3c)       submit records a byoc_kubernetes lease in the real FTF-0803-P2 table (Postgres,
                    migrated here) and stamps its record and fencing epoch on the Job; cancel
                    releases it (read back from the database)
  identity (P3c)    the Job carries an FTF-R002 envelope signed with a key the worker resolves from
                    a secret REFERENCE through FTF-0202 on a real OpenBao dev server (TLS, its own
                    CA; the key is generated here); a Job whose envelope is replaced is
                    job_not_found to status, and reachable again once it is restored

Requires Docker, kind and kubectl on PATH (the CI job `byoc-kubernetes-integration` installs the
same pinned versions as `provisioning-security-integration`).

Run: `uv run python3 tests/integration/test_ftf_0804_byoc_kubernetes.py`
"""

from __future__ import annotations

import importlib.util
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


from workers.training import byoc_kubernetes_provider as bk  # noqa: E402

npt = _load("ftf0902_cluster", "tests/integration/test_ftf_0902_network_policy_enforcement.py")
psi = _load("ftf0805_integration", "tests/integration/test_ftf_0805_provisioning_security.py")

CLUSTER = "byoc-enforcing"
NS = psi.NS
SA = psi.SA
IMAGE = psi.IMAGE
ORG = "0b0c0d0e-1111-4111-8111-0804aaaaaaaa"
PROJ = "0b0c0d0e-2222-4222-8222-0804bbbbbbbb"
OTHER_ORG = "0b0c0d0e-3333-4333-8333-0804cccccccc"
OTHER_PROJ = "0b0c0d0e-4444-4444-8444-0804dddddddd"
PROJ_LABEL = "sovra.io/project-id"
ORG_LABEL = "sovra.io/organization-id"
LEASE_LABEL = "sovra.io/lease-id"
EVIDENCE_DIR = ROOT / "reports" / "ftf-0804"

_failures: list[str] = []


def check(case: str, description: str, ok: bool, detail: object = "") -> None:
    print(
        f"[{'PASS' if ok else 'FAIL'}] {case}: {description}" + (f" -- {detail}" if not ok else "")
    )
    if not ok:
        _failures.append(f"{case}: {description}")


def k(*args: str, check_rc: bool = True) -> subprocess.CompletedProcess[str]:
    return npt.kubectl(CLUSTER, *args, check=check_rc)


# P3c: the worker's database (sovra_app) and OpenBao settings; set by start_backends().
BACKEND_ENV: dict[str, str] = {}
BAO_ADDRESS = "https://127.0.0.1:8218"
# A fresh root token for the throwaway dev server, generated per run.
BAO_TOKEN = "sovra-ftf-0804-" + secrets.token_hex(16)


def start_backends(tmp: Path) -> tuple[Any, subprocess.Popen[str]]:
    """Postgres migrated to head with this test's organizations, and an OpenBao dev server with
    TLS holding a freshly generated job identity key. Returns (owner engine, OpenBao process)."""
    import shutil
    import ssl
    import urllib.request
    import uuid as uuidlib

    from packages.litellm_client import secret_manager_integration as smi
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.auth.organization_workspace_schema import Organization

    p2 = _load("ftf0803p2_real", "tests/integration/test_ftf_0803_p2_device_leases.py")
    migration_url = os.environ["SOVRA_DATABASE_URL"]
    done = p2._alembic(["upgrade", "head"], migration_url)
    check(
        "backends",
        "alembic upgrade head on the worker's database",
        done.returncode == 0,
        done.stderr[-2000:],
    )
    owner = create_engine(migration_url)
    with Session(owner) as session:
        for org_id, slug in ((ORG, "byoc-a"), (OTHER_ORG, "byoc-b")):
            session.add(Organization(id=uuidlib.UUID(org_id), name=slug, slug=slug))
        session.commit()
    BACKEND_ENV["SOVRA_DATABASE_URL"] = p2._app_role_url(
        migration_url, os.environ["SOVRA_APP_DB_PASSWORD"]
    )
    certs = tmp / "bao-tls"
    certs.mkdir(parents=True, exist_ok=True)
    binary = os.environ.get("SOVRA_BAO_BINARY") or shutil.which("bao") or "bao"
    process = subprocess.Popen(
        [
            binary,
            "server",
            "-dev",
            "-dev-tls",
            f"-dev-tls-cert-dir={certs}",
            f"-dev-listen-address={BAO_ADDRESS.removeprefix('https://')}",
            f"-dev-root-token-id={BAO_TOKEN}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    deadline, ca = time.monotonic() + 60, None
    while time.monotonic() < deadline:
        found = sorted(certs.glob("*-ca.pem"))
        if found:
            try:
                ctx = ssl.create_default_context(cafile=str(found[0]))
                with urllib.request.urlopen(f"{BAO_ADDRESS}/v1/sys/health", context=ctx, timeout=2):  # noqa: S310
                    ca = str(found[0])
                    break
            except OSError:
                pass
        time.sleep(0.5)
    check("backends", "the OpenBao dev server answers over TLS with its own CA", ca is not None)
    os.environ["SSL_CERT_FILE"] = str(ca)
    config = smi.OpenBaoConfig.from_env(
        {"SOVRA_OPENBAO_ADDR": BAO_ADDRESS, "SOVRA_OPENBAO_TOKEN": BAO_TOKEN}
    )
    ref = smi.store_secret_ref(
        config=config,
        mount="secret",
        path="sovra/job-identity",
        field="key",
        value=secrets.token_hex(32),
    )
    BACKEND_ENV.update(
        {
            "SOVRA_OPENBAO_ADDR": BAO_ADDRESS,
            "SOVRA_OPENBAO_TOKEN": BAO_TOKEN,
            "SOVRA_JOB_IDENTITY_KEY_REF": ref,
            "SSL_CERT_FILE": str(ca),
        }
    )
    return owner, process


def lease_state(owner: Any, record: str) -> str | None:
    from sqlalchemy import text

    with owner.connect() as conn:
        row = conn.execute(
            text("SELECT state, provider FROM compute_device_leases WHERE id = CAST(:i AS uuid)"),
            {"i": record},
        ).first()
    return None if row is None or row[1] != "byoc_kubernetes" else str(row[0])


# The admission policy flags `validate` and `submit` take (set once the endpoints are known).
POLICY: list[str] = []
ALLOWED_IP: list[str] = []
EVENTS: dict[str, list[dict]] = {}


def policy_flags(allowed: str, denied: str) -> list[str]:
    flags = ["--service-account", SA, "--probe-image", IMAGE]
    flags += ["--allowed-egress", allowed, "--denied-egress", denied]
    for key, value in psi.JOB_LABELS.items():
        flags += ["--job-label", f"{key}={value}"]
    return flags


def worker(
    case: str,
    op: str,
    *args: str,
    org: str = ORG,
    project: str = PROJ,
    context: str = "",
    namespace: str = NS,
) -> tuple[int, dict]:
    if op == "validate" and "--allowed-egress" not in args:
        # P4's validate calls bring their own policy flags (the store is the allowed egress).
        args = (*POLICY, *args)
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable,
        "-m",
        "workers.training",
        "byoc-kubernetes",
        op,
        "--context",
        context or f"kind-{CLUSTER}",
        "--namespace",
        namespace,
        "--organization-id",
        org,
        "--project-id",
        project,
        *args,
    ]
    print("+", " ".join(argv), flush=True)
    done = subprocess.run(
        argv,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=900,
        env={**os.environ, **BACKEND_ENV},
    )
    print(done.stdout[-3000:])
    if done.stderr.strip():
        print(done.stderr[-2000:], file=sys.stderr)
    try:
        result = json.loads(done.stdout)
    except ValueError:
        result = {}
    events = []
    for line in done.stderr.splitlines():
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and "event" in parsed:
            events.append(parsed)
    EVENTS[f"{case}-{op}"] = events
    (EVIDENCE_DIR / f"{case}-{op}.json").write_text(json.dumps(result, indent=2) + "\n")
    return done.returncode, result


def submit(
    case: str, allowed: str, denied: str, holder: str, command: list[str], **over: str
) -> tuple[int, dict]:
    flags = {
        "--holder-ref": holder,
        "--image": IMAGE,
        "--command-json": json.dumps(command),
        "--cpu-millicores": "100",
        "--memory-mib": "64",
        "--ephemeral-storage-mib": "32",
        "--gpu-count": "0",
        "--active-deadline-seconds": "900",
    }
    flags.update(over)
    org = flags.pop("--org", ORG)
    project = flags.pop("--project", PROJ)
    args = [a for key, value in flags.items() for a in (key, value)]
    args += policy_flags(allowed, denied)
    return worker(case, "submit", *args, org=org, project=project)


def wait_state(case: str, lease: str, wanted: set[str], timeout: float = 300) -> tuple[str, set]:
    seen: set[str] = set()
    deadline = time.monotonic() + timeout
    state = ""
    while time.monotonic() < deadline:
        rc, result = worker(case, "status", "--lease-id", lease)
        state = str(result.get("state"))
        seen.add(state)
        if rc != 0 or state in wanted:
            break
        time.sleep(3)
    else:  # never reached a wanted state: a timeout, never the last state passing as an end
        state = f"timed out at {state!r}, wanted one of {sorted(wanted)}"
    return state, seen


def jobs_for(lease: str) -> list[str]:
    out = k("-n", NS, "get", "jobs,pods", "-l", f"{LEASE_LABEL}={lease}", "-o", "name")
    return out.stdout.split()


def jobs_named(name: str) -> bool:
    out = k("-n", NS, "get", "job", name, "--ignore-not-found", "-o", "name")
    return bool(out.stdout.strip())


def run(owner: Any) -> None:
    npt.create_cluster(CLUSTER, node_image=npt.NODE_IMAGE_ENFORCING, install_calico=True)
    allowed_ip, denied_ip = psi.setup_namespace(CLUSTER)
    ALLOWED_IP[:] = [allowed_ip]
    allowed, denied = f"{allowed_ip}:8080", f"{denied_ip}:8080"
    POLICY[:] = policy_flags(allowed, denied)
    # The tenant labels first: validate refuses a namespace that is not this tenant's.
    k("label", "namespace", NS, f"{ORG_LABEL}={ORG}", f"{PROJ_LABEL}={PROJ}", "--overwrite")
    rc, held = worker("validate-controls", "validate")
    check(
        "validate-controls",
        "validate on the admitted namespace -> AVAILABLE, its read-only controls held",
        rc == 0
        and held.get("status") == "AVAILABLE"
        and held.get("admission_controls", {}).get("findings") == []
        and len(str(held.get("admission_controls", {}).get("evidence_sha256"))) == 64,
        held,
    )
    evs = EVENTS.get("validate-controls-validate") or []
    span, log = (evs + [{}, {}])[:2]
    check(
        "events",
        "the worker wrote one span and one log content-free event for validate",
        [e.get("event") for e in EVENTS.get("validate-controls-validate", [])] == ["span", "log"]
        and span.get("name") == "byoc_kubernetes_validate"
        and span.get("status") == "ok"
        and log.get("message_code") == "available"
        and NS not in json.dumps(EVENTS["validate-controls-validate"]),
        EVENTS.get("validate-controls-validate"),
    )

    # The job's own command proves its own egress: the allowed sink connects, the denied one not.
    probe = (
        "echo sovra-byoc-ok; "
        "echo password=hunter2-sovra-secret; "
        f"nc -z -w 3 {allowed_ip} 8080 </dev/null >/dev/null 2>&1; echo allowed-exit=$?; "
        f"nc -z -w 3 {denied_ip} 8080 </dev/null >/dev/null 2>&1; echo denied-exit=$?; "
        "touch /tmp/scratch-ok && echo scratch-writable; "
        "touch /root-write 2>/dev/null; echo root-write-exit=$?"
    )
    rc, lease = submit("submit-cpu", allowed, denied, "cpu-job-1", ["sh", "-c", probe])
    check("submit-cpu", "exit 0, SUBMITTED", rc == 0 and lease.get("status") == "SUBMITTED", lease)
    lease_id = str(lease.get("lease_id"))
    ev = lease.get("admission_evidence", {})
    probes = {p["probe"]: p["observed"] for p in ev.get("probes", [])}
    check(
        "submit-cpu",
        "FTF-0805's live admission ran first: every denial probe refused/blocked",
        probes.get("egress_denied") == "blocked"
        and probes.get("egress_allowed_control") == "connected"
        and all(probes.get(f"admission_{p}") == "refused" for p in psi_probes()),
        probes,
    )
    check(
        "submit-cpu",
        "the lease names the real Job (uid) and the admitted pod digest",
        bool(lease.get("job_uid"))
        and len(str(lease.get("server_defaulted_pod_spec_digest"))) == 64,
    )
    job = json.loads(k("-n", NS, "get", "job", str(lease.get("job_name")), "-o", "json").stdout)
    labels = job["metadata"]["labels"]
    tmpl = job["spec"]["template"]["spec"]
    c = tmpl["containers"][0]
    check(
        "submit-cpu",
        "the live Job carries the tenant labels and backoffLimit 0",
        labels.get(ORG_LABEL) == ORG
        and labels.get("sovra.io/project-id") == PROJ
        and labels.get(LEASE_LABEL) == lease_id
        and job["spec"]["backoffLimit"] == 0,
        labels,
    )
    annotations = job["metadata"].get("annotations", {})
    record = str(lease.get("lease_record_id"))
    check(
        "lease",
        "submit recorded an active lease in Postgres; the Job carries its record and epoch",
        lease_state(owner, record) == "active"
        and annotations.get("sovra.io/lease-record-id") == record
        and annotations.get("sovra.io/fencing-epoch") == str(lease.get("fencing_epoch"))
        and int(lease.get("fencing_epoch") or 0) > 0,
        {"lease": lease, "annotations": annotations},
    )
    check(
        "identity",
        "the Job carries a signed identity envelope (two base64url parts, no key material)",
        str(annotations.get("sovra.io/job-identity", "")).count(".") == 1
        and BACKEND_ENV["SOVRA_JOB_IDENTITY_KEY_REF"].startswith("openbao://"),
        annotations,
    )
    check(
        "submit-cpu",
        "the live pod template: job SA, no token, no host namespaces, no hostPath, pinned image",
        tmpl.get("serviceAccountName") == SA
        and tmpl.get("automountServiceAccountToken") is False
        and not any(tmpl.get(x) for x in ("hostNetwork", "hostPID", "hostIPC"))
        and not any("hostPath" in v for v in tmpl.get("volumes", []))
        and c["image"] == IMAGE,
        tmpl,
    )
    check(
        "submit-cpu",
        "the live container: non-root, no escalation, caps dropped, RO root, seccomp, quotas",
        c["securityContext"].get("allowPrivilegeEscalation") is False
        and c["securityContext"].get("readOnlyRootFilesystem") is True
        and c["securityContext"].get("capabilities", {}).get("drop") == ["ALL"]
        and c["securityContext"].get("seccompProfile", {}).get("type") == "RuntimeDefault"
        and c["resources"]["limits"]
        == {"cpu": "100m", "memory": "64Mi", "ephemeral-storage": "32Mi"}
        and c["resources"]["requests"] == c["resources"]["limits"],
        c,
    )
    state, seen = wait_state("submit-cpu", lease_id, {"succeeded", "failed"})
    check(
        "status", "the job reached succeeded (read from the real Job)", state == "succeeded", seen
    )
    rc, logs = worker("submit-cpu", "logs", "--lease-id", lease_id)
    text = str(logs.get("text", ""))
    check("logs", "exit 0, the job's real output", rc == 0 and "sovra-byoc-ok" in text, logs)
    check(
        "logs",
        "a secret the job printed is redacted before it leaves the provider",
        "hunter2-sovra-secret" not in text
        and "[REDACTED]" in text
        and logs.get("redacted") is True,
        text,
    )
    check("logs", "from inside the job: the allowed sink connects", "allowed-exit=0" in text, text)
    check(
        "logs",
        "from inside the job: the denied sink is blocked",
        "denied-exit=" in text and "denied-exit=0" not in text,
        text,
    )
    check(
        "logs",
        "scratch is writable, the root filesystem is not",
        "scratch-writable" in text and "root-write-exit=0" not in text,
        text,
    )
    rc, small = worker("submit-cpu", "logs", "--lease-id", lease_id, "--limit-bytes", "5")
    check("logs", "a 5-byte limit is truncated", rc == 0 and small.get("truncated") is True, small)

    rc, again = submit("replay", allowed, denied, "cpu-job-1", ["sh", "-c", probe])
    check(
        "replay",
        "same holder + request -> the same lease replayed, no second admission",
        rc == 0
        and again.get("replayed") is True
        and again.get("lease_id") == lease_id
        and again.get("admission_evidence") == {},
        again,
    )
    rc, conflict = submit("conflict", allowed, denied, "cpu-job-1", ["sh", "-c", "echo other"])
    check(
        "conflict",
        "a changed request -> holder_conflict",
        rc == 3 and conflict.get("code") == "holder_conflict",
        conflict,
    )
    check(
        "replay",
        "still exactly one Job for the lease",
        len([n for n in jobs_for(lease_id) if n.startswith("job")]) == 1,
        jobs_for(lease_id),
    )

    for op, extra in (("status", ()), ("logs", ()), ("cancel", ())):
        rc, other = worker("cross-tenant", op, "--lease-id", lease_id, *extra, org=OTHER_ORG)
        check(
            "cross-tenant",
            f"another organization's {op} -> job_not_found",
            rc == 3 and other.get("code") == "job_not_found",
            other,
        )
    check(
        "cross-tenant",
        "the Job is untouched by the foreign cancel",
        jobs_named(str(lease.get("job_name"))),
    )
    rc, foreign = submit(
        "cross-tenant",
        allowed,
        denied,
        "foreign-job",
        ["sh", "-c", "echo x"],
        **{"--org": OTHER_ORG},
    )
    check(
        "cross-tenant",
        "another organization's submit to this namespace is refused",
        rc == 3 and foreign.get("code") == "namespace_not_assigned_to_tenant",
        foreign,
    )

    # Cross-project (same organization, other project): every lookup and the submit are refused.
    for op in ("status", "logs", "cancel"):
        rc, other = worker("cross-project", op, "--lease-id", lease_id, project=OTHER_PROJ)
        check(
            "cross-project",
            f"another project's {op} -> job_not_found",
            rc == 3 and other.get("code") == "job_not_found",
            other,
        )
    check("cross-project", "the Job is untouched", jobs_named(str(lease.get("job_name"))))
    rc, foreign = submit(
        "cross-project",
        allowed,
        denied,
        "proj-job",
        ["sh", "-c", "echo x"],
        **{"--project": OTHER_PROJ},
    )
    check(
        "cross-project",
        "another project's submit to this namespace is refused",
        rc == 3 and foreign.get("code") == "namespace_not_assigned_to_tenant",
        foreign,
    )
    # A namespace with no project label is bound to no project: default deny.
    k("label", "namespace", NS, f"{PROJ_LABEL}-")
    rc, unbound = submit("unbound", allowed, denied, "unbound-job", ["sh", "-c", "echo x"])
    check(
        "unbound",
        "a namespace without the project label -> namespace_project_unbound, no Job",
        rc == 3 and unbound.get("code") == "namespace_project_unbound",
        unbound,
    )
    k("label", "namespace", NS, f"{PROJ_LABEL}={PROJ}", "--overwrite")

    rc, long_lease = submit(
        "cancel", allowed, denied, "long-job", ["sh", "-c", "echo started; sleep 600"]
    )
    check("cancel", "a long job is submitted", rc == 0, long_lease)
    long_id = str(long_lease.get("lease_id"))
    state, seen = wait_state("cancel", long_id, {"running", "failed", "succeeded"})
    check("cancel", "the long job is running", state == "running", seen)
    rc, cancelled = worker("cancel", "cancel", "--lease-id", long_id)
    check(
        "cancel",
        "exit 0, TERMINATED and verified",
        rc == 0 and cancelled.get("verified") is True,
        cancelled,
    )
    check(
        "lease",
        "cancel released the Job's lease in Postgres after the verified deletion",
        cancelled.get("lease_released") is True
        and lease_state(owner, str(long_lease.get("lease_record_id"))) == "released",
        cancelled,
    )
    check(
        "cancel",
        "no Job and no pod of the lease remains (read independently)",
        jobs_for(long_id) == [],
        jobs_for(long_id),
    )
    rc, after = worker("cancel", "status", "--lease-id", long_id)
    check(
        "cancel",
        "status after cancel -> job_not_found",
        rc == 3 and after.get("code") == "job_not_found",
        after,
    )
    check("cancel", "the other job was not touched", jobs_named(str(lease.get("job_name"))))

    # P3c identity: a Job whose envelope is replaced is not this tenant's job to the provider.
    job_name = str(lease.get("job_name"))
    original = str(annotations.get("sovra.io/job-identity"))
    k("-n", NS, "annotate", "job", job_name, "--overwrite", "sovra.io/job-identity=forged.value")
    rc, forged = worker("identity", "status", "--lease-id", lease_id)
    check(
        "identity",
        "a Job whose identity envelope was replaced -> status job_not_found (exit 3)",
        rc == 3 and forged.get("code") == "job_not_found",
        forged,
    )
    k("-n", NS, "annotate", "job", job_name, "--overwrite", f"sovra.io/job-identity={original}")
    rc, restored = worker("identity", "status", "--lease-id", lease_id)
    check(
        "identity",
        "with its signed envelope restored the Job is reachable again",
        rc == 0 and restored.get("status") == "STATUS",
        restored,
    )

    # Round 2 (B1): a NetworkPolicy selecting only a tenant label (never a job label FTF-0805 used
    # to look at) with open egress. Admission must refuse it and no Job may be created.
    npt.apply_manifest(
        CLUSTER,
        "apiVersion: networking.k8s.io/v1\nkind: NetworkPolicy\n"
        f"metadata: {{name: tenant-open, namespace: {NS}}}\n"
        f"spec:\n  podSelector: {{matchLabels: {{{ORG_LABEL}: {ORG}}}}}\n"
        "  policyTypes: [Egress]\n  egress:\n    - {}\n",
    )
    rc, opened = submit("tenant-open", allowed, denied, "tenant-open-job", ["sh", "-c", "echo x"])
    rc_v, refused = worker("validate-open", "validate")
    check(
        "validate-controls",
        "validate while the open policy exists -> admission_blocked naming it (never AVAILABLE)",
        rc_v == 3
        and refused.get("code") == "admission_blocked"
        and any(
            f.get("code") == "network_policy_egress_open" and f.get("detail") == "tenant-open"
            for f in refused.get("findings", [])
        ),
        refused,
    )
    check(
        "tenant-open",
        "an open-egress policy selecting only the tenant label -> admission_blocked, no Job",
        rc == 3
        and opened.get("code") == "admission_blocked"
        and any(
            f.get("code") == "network_policy_egress_open" and f.get("detail") == "tenant-open"
            for f in opened.get("findings", [])
        ),
        opened,
    )
    k("-n", NS, "delete", "networkpolicy", "tenant-open")

    rc, gpu = submit(
        "gpu", allowed, denied, "gpu-job", ["sh", "-c", "echo x"], **{"--gpu-count": "1"}
    )
    check(
        "gpu",
        "a GPU job on a GPU-less cluster -> BLOCKED_EXTERNAL gpu_capacity_unavailable, no Job",
        rc == 3
        and gpu.get("code") == "gpu_capacity_unavailable"
        and gpu.get("blocked_external") is True,
        gpu,
    )

    k("label", "namespace", NS, "pod-security.kubernetes.io/enforce=privileged", "--overwrite")
    rc, psa = submit("psa-privileged", allowed, denied, "psa-job", ["sh", "-c", "echo x"])
    codes = {f.get("code") for f in psa.get("findings", [])}
    check(
        "psa-privileged",
        "a privileged namespace -> admission_blocked naming psa_enforce_not_restricted, no Job",
        rc == 3
        and psa.get("code") == "admission_blocked"
        and "psa_enforce_not_restricted" in codes,
        psa,
    )
    k("label", "namespace", NS, "pod-security.kubernetes.io/enforce=restricted", "--overwrite")
    rc, none = worker("no-cluster", "status", "--lease-id", lease_id, context="kind-does-not-exist")
    check(
        "no-cluster",
        "an unknown context -> cluster_unreachable",
        rc == 3 and none.get("code") == "cluster_unreachable",
        none,
    )
    names = k("-n", NS, "get", "jobs", "-o", "name").stdout.split()
    check(
        "no-job",
        "no refused submission (gpu, psa, open policy, conflict, foreign, project) made a Job",
        names == [f"job.batch/{lease.get('job_name')}"],
        names,
    )

    run_gpu_pool(allowed, denied, str(lease.get("job_name")))

    rc, done = worker("cleanup", "cancel", "--lease-id", lease_id)
    check(
        "cleanup",
        "the finished job cancels and verifies",
        rc == 0 and done.get("verified") is True,
        done,
    )


def node_name() -> str:
    return k("get", "nodes", "-o", "jsonpath={.items[0].metadata.name}").stdout.strip()


def pool_of(case: str, *extra: str) -> tuple[int, dict]:
    rc, result = worker(case, "validate", *extra)
    return rc, result.get("gpu_pool", {})


def run_gpu_pool(allowed: str, denied: str, only_job: str) -> None:
    """FTF-0804-P2 on the real cluster: validate and GPU discovery from live objects."""
    rc, v = worker("validate", "validate")
    pool = v.get("gpu_pool", {})
    check(
        "validate",
        "exit 0, AVAILABLE, the real server version and kube-system UID",
        rc == 0
        and v.get("status") == "AVAILABLE"
        and str(v.get("server_version", "")).startswith("v1.31")
        and bool(v.get("kube_system_uid")),
        v,
    )
    check(
        "validate",
        "a GPU-less cluster: no GPU node, no device plugin, not ready, both named",
        pool.get("nodes") == []
        and pool.get("device_plugins") == []
        and pool.get("ready") is False
        and "no ready NVIDIA device plugin" in str(pool.get("blocker"))
        and "no eligible node" in str(pool.get("blocker")),
        pool,
    )
    rc, other = worker("validate", "validate", project=OTHER_PROJ)
    check(
        "validate",
        "another project's validate -> namespace_not_assigned_to_tenant",
        rc == 3 and other.get("code") == "namespace_not_assigned_to_tenant",
        other,
    )

    name = node_name()
    patch = json.dumps(
        [
            {"op": "add", "path": "/status/capacity/nvidia.com~1gpu", "value": "1"},
            {"op": "add", "path": "/status/allocatable/nvidia.com~1gpu", "value": "1"},
        ]
    )
    k("patch", "node", name, "--subresource=status", "--type=json", "-p", patch)
    deadline = time.monotonic() + 90
    pool = {}
    while time.monotonic() < deadline:
        rc, pool = pool_of("gpu-advertised")
        if pool.get("nodes"):
            break
        time.sleep(3)
    node = (pool.get("nodes") or [{}])[0]
    check(
        "gpu-advertised",
        "the patched node is discovered from its live object, eligible, with 1 GPU",
        node.get("name") == name and node.get("allocatable_gpus") == 1 and node.get("eligible"),
        pool,
    )
    check(
        "gpu-advertised",
        "no device plugin -> pool not ready, the blocker names only the plugin",
        pool.get("ready") is False
        and "no ready NVIDIA device plugin" in str(pool.get("blocker"))
        and "no eligible node" not in str(pool.get("blocker")),
        pool,
    )
    rc, gpu = submit(
        "gpu-advertised",
        allowed,
        denied,
        "gpu-adv-job",
        ["sh", "-c", "echo x"],
        **{"--gpu-count": "1"},
    )
    check(
        "gpu-advertised",
        "a GPU submit -> BLOCKED_EXTERNAL gpu_capacity_unavailable naming the plugin, no Job",
        rc == 3
        and gpu.get("code") == "gpu_capacity_unavailable"
        and gpu.get("blocked_external") is True
        and "device plugin" in str(gpu.get("detail"))
        and gpu.get("evidence", {}).get("gpu_pool", {}).get("nodes", [{}])[0].get("name") == name,
        gpu,
    )

    run_gpu_estimate(name)

    k("taint", "nodes", name, "dedicated=ml:NoSchedule")
    try:
        rc, pool = pool_of("gpu-taint")
        node = (pool.get("nodes") or [{}])[0]
        check(
            "gpu-taint",
            "a foreign NoSchedule taint makes the GPU node ineligible, named",
            node.get("eligible") is False
            and node.get("untolerated_taints") == ["dedicated"]
            and ["dedicated", "ml", "NoSchedule"] in node.get("blocking_taints", []),
            pool,
        )
        rc, pool = pool_of(
            "gpu-taint",
            "--gpu-toleration-key",
            "nvidia.com/gpu",
            "--gpu-toleration-key",
            "dedicated",
        )
        node = (pool.get("nodes") or [{}])[0]
        check(
            "gpu-taint",
            "approving the taint key makes the node eligible again",
            node.get("eligible") is True and node.get("untolerated_taints") == [],
            pool,
        )
    finally:
        k("taint", "nodes", name, "dedicated=ml:NoSchedule-")
    names = k("-n", NS, "get", "jobs", "-o", "name").stdout.split()
    check(
        "gpu-advertised",
        "no GPU Job was created (the only Job is the first CPU job)",
        names == [f"job.batch/{only_job}"],
        names,
    )


def run_gpu_estimate(name: str) -> None:
    """FTF-0804-P3a on the real cluster: `estimate` reads the GPU node's live GPU Feature Discovery
    labels through the real kubectl. The pool has no device plugin, so the estimate is BLOCKED
    external exactly as a submit is; it is never made on an assumed device. The inputs (config,
    dated rate) are FTF-0806's fixtures: this job has no database."""
    from workers.training.byoc_kubernetes_provider import BYOCKubernetesProvider
    from workers.training.provisioning_security_policies import SubprocessKubectl

    t6 = _load("ftf0806_task", "tests/tasks/test_ftf_0806.py")

    def estimate(gpus: int, project: str = PROJ) -> dict:
        provider = BYOCKubernetesProvider(
            kubectl=SubprocessKubectl(f"kind-{CLUSTER}"),
            organization_id=ORG,
            project_id=project,
            namespace=NS,
        )
        result = provider.estimate_now(gpus, t6.request(device_uuid="")).to_dict()
        print(json.dumps(result, sort_keys=True))
        return result

    labels = ("nvidia.com/gpu.product=NVIDIA-A100-SXM4-80GB", "nvidia.com/gpu.memory=81920")
    k("label", "node", name, "--overwrite", *labels)
    try:
        rc, pool = pool_of("gpu-estimate")
        node = (pool.get("nodes") or [{}])[0]
        check(
            "gpu-estimate",
            "validate reads the node's GPU Feature Discovery product and memory labels",
            node.get("product") == "NVIDIA-A100-SXM4-80GB" and node.get("memory_mib") == 81920,
            pool,
        )
        blocked = estimate(1)
        check(
            "gpu-estimate",
            "no device plugin -> BLOCKED_EXTERNAL gpu_capacity_unavailable, never an estimate",
            blocked.get("status") == "BLOCKED"
            and blocked.get("kind") == "estimate"
            and blocked.get("provider") == "byoc_kubernetes"
            and blocked.get("code") == "gpu_capacity_unavailable"
            and blocked.get("blocked_external") is True
            and "device plugin" in str(blocked.get("detail")),
            blocked,
        )
        cpu = estimate(0)
        check(
            "gpu-estimate",
            "a CPU-only job -> cpu_estimate_unsupported",
            cpu.get("code") == "cpu_estimate_unsupported",
            cpu,
        )
        other = estimate(1, project=OTHER_PROJ)
        check(
            "gpu-estimate",
            "another project's estimate -> namespace_not_assigned_to_tenant",
            other.get("code") == "namespace_not_assigned_to_tenant",
            other,
        )
    finally:
        k("label", "node", name, "nvidia.com/gpu.product-", "nvidia.com/gpu.memory-")


def psi_probes() -> tuple[str, ...]:
    from workers.training.provisioning_security_policies import ADMISSION_PROBES

    return ADMISSION_PROBES


# --- FTF-0804-P4: the job's private object storage on the real cluster -------------------------

STORAGE_NS = "sovra-storage"
SEAWEEDFS_IMAGE = (
    "chrislusf/seaweedfs@sha256:e09c776650619259a23627b5405644396e94ebac49c66d8b89024ebfd85581dc"
)
# The repo's pinned python:3.11-slim (infra/docker/docker-compose.yml): the job's S3 client is a
# stdlib-only SigV4 script, so no client package or unpinned image is pulled.
PYTHON_IMAGE = "python@sha256:d1053354624536b044162aaab1e418bd000ea35184fb1ae098ab3166b1072e72"
STORE_HOST = f"seaweedfs.{STORAGE_NS}.svc.cluster.local"
STORE_PORT = 8333
JOB_S3 = r"""
import datetime, hashlib, hmac, json, os, sys, urllib.error, urllib.request
host = os.environ["SOVRA_OBJECT_STORE_ENDPOINT"]
key, secret = os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"]
def call(method, bucket, name, body=b""):
    now = datetime.datetime.now(datetime.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    path, digest = "/" + bucket + "/" + name, hashlib.sha256(body).hexdigest()
    headers = {"host": host, "x-amz-content-sha256": digest, "x-amz-date": amz}
    signed = ";".join(sorted(headers))
    lines = [k + ":" + headers[k] for k in sorted(headers)]
    canon = "\n".join([method, path, "", *lines, "", signed, digest])
    scope = day + "/us-east-1/s3/aws4_request"
    hashed = hashlib.sha256(canon.encode()).hexdigest()
    text = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashed])
    k = ("AWS4" + secret).encode()
    for part in (day, "us-east-1", "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, text.encode(), hashlib.sha256).hexdigest()
    auth = "AWS4-HMAC-SHA256 Credential=" + key + "/" + scope
    auth += ", SignedHeaders=" + signed + ", Signature=" + sig
    data = body if method == "PUT" else None
    req = urllib.request.Request("http://" + host + path, data=data, method=method)
    for k2, v in headers.items():
        if k2 != "host":
            req.add_header(k2, v)
    req.add_header("Authorization", auth)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
own_bucket = os.environ["SOVRA_OBJECT_STORE_BUCKET"]
prefix = os.environ["SOVRA_OBJECT_STORE_PREFIX"]
payload = b"ftf-0804-p4 own object"
out = {}
out["own_put"] = call("PUT", own_bucket, prefix + "probe.txt", payload)[0]
code, body = call("GET", own_bucket, prefix + "probe.txt")
out["own_get"], out["own_body_ok"] = code, body == payload
for label, bucket, other_prefix in json.loads(sys.argv[-1]):
    out[label + "_put"] = call("PUT", bucket, other_prefix + "probe.txt", b"x")[0]
    out[label + "_get"] = call("GET", bucket, other_prefix + "seed.txt")[0]
print("SOVRA-P4-RESULT " + json.dumps(out, sort_keys=True))
"""


# The provider caps one command argument at MAX_ARG_CHARS (1024): the script travels as chunks
# below that cap, joined and executed by a one-line loader; the attack list is the last argument.
JOB_LOADER = "import sys; exec(''.join(sys.argv[1:-1]))"


def job_chunks(size: int = 900) -> list[str]:
    return [JOB_S3[i : i + size] for i in range(0, len(JOB_S3), size)]


def _identity(name: str, key: str, secret: str, bucket: str) -> dict[str, object]:
    return {
        "name": name,
        "credentials": [{"accessKey": key, "secretKey": secret}],
        "actions": [f"Read:{bucket}", f"Write:{bucket}", f"List:{bucket}"],
    }


def pull_into_node(image: str, attempts: int = 3) -> None:
    """Pull the image into the kind node before its pod exists, retrying a failed or stalled
    registry pull, so the readiness wait below times the server's start-up, not Docker Hub."""
    node = node_name()
    for attempt in range(1, attempts + 1):
        try:
            result = npt.run(
                "docker", "exec", node, "crictl", "pull", image, check=False, timeout=90
            )
        except subprocess.TimeoutExpired:
            print(f"pull of {image} attempt {attempt}: no answer in 90s", flush=True)
        else:
            if result.returncode == 0:
                return
            print(f"pull of {image} attempt {attempt}: {result.stdout}{result.stderr}", flush=True)
        if attempt < attempts:
            time.sleep(10 * attempt)
    raise npt.ScenarioFailure(f"{image} could not be pulled into {node} in {attempts} attempts")


def wait_ready_or_dump(namespace: str, pod: str, timeout: float) -> None:
    """The readiness wait, which on a timeout prints the pod's description, the namespace's
    events, its logs and the node's disk before failing, so the job log names the cause."""
    try:
        npt.wait_for_pod_ready(CLUSTER, namespace, pod, timeout=timeout)
    except npt.ScenarioFailure:
        for args in (
            ("-n", namespace, "describe", "pod", pod),
            ("-n", namespace, "get", "events", "--sort-by=.lastTimestamp"),
            ("-n", namespace, "logs", pod, "--all-containers", "--tail=200"),
            ("-n", namespace, "logs", pod, "--all-containers", "--previous", "--tail=200"),
        ):
            try:
                result = k(*args, check_rc=False)
                print(result.stdout, result.stderr, flush=True)
            except Exception as exc:  # the dump never replaces the readiness failure
                print(f"diagnostic {args[2:]} failed: {exc!r}", flush=True)
        try:
            disk = npt.run(
                "docker", "exec", node_name(), "df", "-h", "/var", check=False, timeout=30
            )
            print(disk.stdout, disk.stderr, flush=True)
        except Exception as exc:
            print(f"diagnostic df failed: {exc!r}", flush=True)
        raise


def start_store(tenant_key: str, tenant_secret: str) -> dict[str, tuple[str, str]]:
    """SeaweedFS in its own namespace behind a Service, with one identity per (organisation,
    project) bucket, the keys generated per run. Returns the buckets it serves."""
    buckets = {
        "own": bk.storage_location(ORG, PROJ),
        "other_tenant": bk.storage_location(OTHER_ORG, PROJ),
        "other_project": bk.storage_location(ORG, OTHER_PROJ),
    }
    identities = [_identity("tenant-own", tenant_key, tenant_secret, buckets["own"][0])]
    for label in ("other_tenant", "other_project"):
        identities.append(
            _identity(label, secrets.token_hex(10), secrets.token_hex(20), buckets[label][0])
        )
    config = json.dumps({"identities": identities})
    pull_into_node(SEAWEEDFS_IMAGE)
    k("create", "namespace", STORAGE_NS)
    k(
        "-n",
        STORAGE_NS,
        "create",
        "secret",
        "generic",
        "s3-config",
        f"--from-literal=s3.json={config}",
    )
    psi.apply(
        CLUSTER,
        f"""
apiVersion: v1
kind: Pod
metadata: {{name: seaweedfs, namespace: {STORAGE_NS}, labels: {{app: seaweedfs}}}}
spec:
  containers:
  - name: weed
    image: {SEAWEEDFS_IMAGE}
    args: ["server", "-dir=/data", "-s3", "-s3.port={STORE_PORT}", "-s3.config=/etc/s3/s3.json",
           "-master.volumeSizeLimitMB=64"]
    ports: [{{containerPort: {STORE_PORT}}}]
    readinessProbe: {{tcpSocket: {{port: {STORE_PORT}}}, periodSeconds: 2}}
    volumeMounts:
    - {{name: data, mountPath: /data}}
    - {{name: cfg, mountPath: /etc/s3, readOnly: true}}
  volumes:
  - {{name: data, emptyDir: {{}}}}
  - {{name: cfg, secret: {{secretName: s3-config}}}}
---
apiVersion: v1
kind: Service
metadata: {{name: seaweedfs, namespace: {STORAGE_NS}}}
spec:
  selector: {{app: seaweedfs}}
  ports: [{{port: {STORE_PORT}, targetPort: {STORE_PORT}}}]
""",
    )
    wait_ready_or_dump(STORAGE_NS, "seaweedfs", timeout=300)
    commands = "".join(f"s3.bucket.create -name {b}\n" for b, _ in buckets.values()) + "exit\n"
    shell = subprocess.run(
        [
            "kubectl",
            "--context",
            f"kind-{CLUSTER}",
            "-n",
            STORAGE_NS,
            "exec",
            "-i",
            "seaweedfs",
            "--",
            "weed",
            "shell",
        ],
        input=commands,
        capture_output=True,
        text=True,
        timeout=180,
    )
    check(
        "p4-store",
        "the three per-(organisation, project) buckets are created",
        shell.returncode == 0,
        shell.stderr[-500:],
    )
    return buckets


def store_policy(allowed_ip: str, store_ip: str) -> str:
    """The namespace's egress: the FTF-0805 sink and the store pod only (both private /32s)."""
    return psi.render_network_policy_yaml(
        psi.NetworkPolicyTemplate(
            schema_version=1,
            template_id="sovra-jobs-egress",
            organization_id="org-ftf-0805",
            project_id=None,
            namespace=NS,
            pod_selector=dict(psi.JOB_LABELS),
            cni_profile="calico",
            deny_by_default_egress=True,
            deny_by_default_ingress=True,
            block_metadata_endpoint=True,
            ipv6_policy="blocked",
            allowed_internal_endpoints=(
                psi.CidrEndpoint(
                    description="allowed-sink",
                    cidr=f"{allowed_ip}/32",
                    ports=(psi.PortRule("TCP", 8080),),
                ),
                psi.CidrEndpoint(
                    description="object-store",
                    cidr=f"{store_ip}/32",
                    ports=(psi.PortRule("TCP", STORE_PORT),),
                ),
            ),
            allow_dns=True,
        )
    )


def storage_flags(allowed: str, store: str, *extra: str) -> list[str]:
    flags = ["--service-account", SA, "--probe-image", IMAGE]
    denied = POLICY[POLICY.index("--denied-egress") + 1]
    flags += ["--allowed-egress", allowed, "--denied-egress", denied]
    for key, value in psi.JOB_LABELS.items():
        flags += ["--job-label", f"{key}={value}"]
    return [*flags, "--storage-endpoint", store, *extra]


def codes_of(result: dict) -> set[str]:
    return {str(f.get("code")) for f in result.get("findings") or [] if isinstance(f, dict)}


def run_p4(allowed_ip: str) -> None:
    """FTF-0804-P4: a job reads and writes only its own (organisation, project) bucket in the
    in-cluster private store; another tenant's and another project's are denied; a public or
    undeclared endpoint is refused before any Job exists; the Secret's value never appears;
    the workload identity binding is checked on the live ServiceAccount."""
    tenant_key, tenant_secret = secrets.token_hex(10), secrets.token_hex(20)
    pull_into_node(PYTHON_IMAGE)
    buckets = start_store(tenant_key, tenant_secret)
    store_ip = npt.get_pod_ip(CLUSTER, STORAGE_NS, "seaweedfs")
    psi.apply(CLUSTER, store_policy(allowed_ip, store_ip))
    k(
        "-n",
        NS,
        "create",
        "secret",
        "generic",
        "tenant-store",
        f"--from-literal=access_key_id={tenant_key}",
        f"--from-literal=secret_access_key={tenant_secret}",
    )
    endpoint = f"{STORE_HOST}:{STORE_PORT}"
    secret_flags = ("--storage-identity", "secret_reference", "--storage-secret", "tenant-store")

    rc, v = worker("p4-validate", "validate", *storage_flags(endpoint, endpoint, *secret_flags))
    check(
        "p4-validate",
        "validate with the declared private store: AVAILABLE",
        rc == 0 and v.get("status") == "AVAILABLE",
        v,
    )

    attacks = [
        ["other_tenant", buckets["other_tenant"][0], buckets["other_tenant"][1]],
        ["other_project", buckets["other_project"][0], buckets["other_project"][1]],
    ]

    def job_args(holder: str) -> list[str]:
        return [
            "--holder-ref",
            holder,
            "--image",
            PYTHON_IMAGE,
            "--command-json",
            json.dumps(["python", "-B", "-c", JOB_LOADER, *job_chunks(), json.dumps(attacks)]),
            "--cpu-millicores",
            "200",
            "--memory-mib",
            "128",
            "--ephemeral-storage-mib",
            "64",
            "--gpu-count",
            "0",
            "--active-deadline-seconds",
            "600",
        ]

    rc, sub = worker(
        "p4-submit",
        "submit",
        *job_args("holder-p4"),
        *storage_flags(endpoint, endpoint, *secret_flags),
    )
    lease = str(sub.get("lease_id"))
    check(
        "p4-submit",
        "a job with the declared store is ADMITTED and submitted",
        rc == 0 and sub.get("status") == "SUBMITTED",
        sub,
    )
    state, _ = wait_state("p4-submit", lease, {"succeeded", "failed"}, timeout=420)
    rc, logs = worker("p4-logs", "logs", "--lease-id", lease)
    lines = str(logs.get("text", "")).splitlines()
    line = next((x for x in lines if x.startswith("SOVRA-P4-RESULT ")), "")
    got = json.loads(line.split(" ", 1)[1]) if line else {}
    check(
        "p4-own",
        f"the job wrote and read back its own prefix ({state})",
        state == "succeeded"
        and got.get("own_put") == 200
        and got.get("own_get") == 200
        and got.get("own_body_ok") is True,
        {"state": state, **got},
    )
    for label in ("other_tenant", "other_project"):
        check(
            f"p4-{label}",
            f"the same job is denied on the {label.replace('_', ' ')} bucket (PUT and GET)",
            got.get(f"{label}_put") == 403 and got.get(f"{label}_get") == 403,
            got,
        )
    name = str(sub.get("job_name"))
    job_yaml = k("-n", NS, "get", "job", name, "-o", "yaml").stdout
    events = k("-n", NS, "get", "events", "-o", "yaml").stdout
    seen = json.dumps(sub) + json.dumps(logs) + json.dumps(EVENTS) + job_yaml + events
    check(
        "p4-secret",
        "the Secret's values never appear in the Job, its logs, the events or the worker output",
        tenant_secret not in seen and tenant_key not in seen and "secretKeyRef" in job_yaml,
    )
    worker("p4-cleanup", "cancel", "--lease-id", lease)

    sink = POLICY[POLICY.index("--allowed-egress") + 1]
    for case, allowed, store, code in (
        ("p4-public", "8.8.8.8:443", "8.8.8.8:443", "storage_endpoint_not_private"),
        ("p4-undeclared", sink, endpoint, "storage_endpoint_not_allowed_egress"),
    ):
        flags = storage_flags(allowed, store, *secret_flags)
        before = set(k("-n", NS, "get", "jobs", "-o", "name").stdout.split())
        rc, refused = worker(case, "submit", *job_args(f"holder-{case}"), *flags)
        after = set(k("-n", NS, "get", "jobs", "-o", "name").stdout.split())
        check(
            case,
            f"refused before any Job exists: admission_blocked naming {code}",
            rc == 3
            and refused.get("code") == "admission_blocked"
            and code in codes_of(refused)
            and after == before,
            refused,
        )
        rc, val = worker(case, "validate", *flags)
        check(case, f"validate refuses it too ({code})", rc == 3 and code in codes_of(val), val)

    arn = "arn:aws:iam::123456789012:role/sovra-ftf-0804-p4"
    k(
        "-n",
        NS,
        "annotate",
        "serviceaccount",
        SA,
        f"eks.amazonaws.com/role-arn={arn}",
        "--overwrite",
    )
    wi_flags = ("--storage-identity", "workload_identity", "--storage-cloud", "eks")
    rc, v = worker(
        "p4-wi", "validate", *storage_flags(endpoint, endpoint, *wi_flags, "--storage-binding", arn)
    )
    check(
        "p4-wi",
        "workload identity: the declared binding and the audience-bound token pass the dry run",
        rc == 0 and v.get("status") == "AVAILABLE",
        v,
    )
    rc, v = worker(
        "p4-wi",
        "validate",
        *storage_flags(endpoint, endpoint, *wi_flags, "--storage-binding", arn + "-other"),
    )
    check(
        "p4-wi",
        "a binding the ServiceAccount does not carry: storage_identity_binding_mismatch",
        rc == 3 and "storage_identity_binding_mismatch" in codes_of(v),
        v,
    )
    rc, v = worker("p4-wi", "validate", *storage_flags(endpoint, endpoint, *secret_flags))
    check(
        "p4-wi",
        "secret_reference while the ServiceAccount carries a binding: foreign (nothing implicit)",
        rc == 3 and "storage_identity_foreign_binding" in codes_of(v),
        v,
    )
    k("-n", NS, "annotate", "serviceaccount", SA, "eks.amazonaws.com/role-arn-")


def reconciliation_record(owner: Any, job_id: str) -> dict[str, Any] | None:
    """FTF-0808-P2: the stored reconciliation record of one job (owner view, read-only)."""
    from sqlalchemy import text

    with owner.connect() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT record_key, state, pending_charges_open, attempts, last_code, "
                    "provider, generation FROM compute_reconciliation_records WHERE job_id = :j"
                ),
                {"j": job_id},
            )
            .mappings()
            .first()
        )
    return None if row is None else dict(row)


def run_0808(owner: Any) -> None:
    """FTF-0808-P2 on the same real cluster: `byoc-kubernetes terminate-verified|reconcile` over the
    real provider and the durable reconciliation record. A running Job is deleted and verified
    gone (CLEARED); a Job held by a finalizer cannot be shown gone (RECONCILIATION_REQUIRED, the
    charge open, ONE content-free alert) and clears on `reconcile` once the finalizer is lifted."""
    import uuid as uuidlib

    allowed = POLICY[POLICY.index("--allowed-egress") + 1]
    denied = POLICY[POLICY.index("--denied-egress") + 1]
    sleeper = ["sh", "-c", "sleep 600"]

    rc, sub = submit("0808-clear", allowed, denied, "holder-0808-clear", sleeper)
    lease, record = str(sub.get("lease_id")), str(sub.get("lease_record_id"))
    # FTF-0802-F1: terminate-verified and reconcile name the fencing epoch the lease is at.
    epoch = str(sub.get("fencing_epoch"))
    check("0808-clear", "a long-running Job is submitted", rc == 0 and bool(jobs_for(lease)), sub)
    job_id = str(uuidlib.uuid4())
    rc, done = worker(
        "0808-clear",
        "terminate-verified",
        "--job-id",
        job_id,
        "--lease-id",
        lease,
        "--fencing-epoch",
        epoch,
    )
    stored = reconciliation_record(owner, job_id)
    check(
        "0808-clear",
        "terminate-verified: CLEARED, exit 0, nothing of the Job remains, its lease released",
        rc == 0
        and done.get("status") == "CLEARED"
        and not jobs_for(lease)
        and lease_state(owner, record) == "released",
        done,
    )
    check(
        "0808-clear",
        "the durable record went TERMINATING -> CLEARED with the charge closed",
        stored is not None
        and (
            stored["state"],
            stored["pending_charges_open"],
            stored["generation"],
            stored["provider"],
        )
        == ("CLEARED", False, 2, "byoc_kubernetes"),
        stored,
    )
    alerts = [
        e
        for e in EVENTS.get("0808-clear-terminate-verified", [])
        if e.get("event") == "reconciliation_alert"
    ]
    check("0808-clear", "a verified clearance raises no alert", alerts == [], alerts)
    key = str(stored["record_key"]) if stored else ""
    rc, again = worker("0808-clear", "reconcile", "--key", key, "--fencing-epoch", epoch)
    check(
        "0808-clear",
        "reconcile of the CLEARED key replays with exit 0 and leaves the record as it was",
        rc == 0
        and again.get("replayed") is True
        and reconciliation_record(owner, job_id) == stored,
        again,
    )
    # FTF-0808-P2-F1: the scope is the live kube-system UID, not the context name. A context
    # that reaches no cluster cannot prove its identity (typed refusal, nothing read or written);
    # another namespace of this cluster is another scope.
    rc, other = worker(
        "0808-clear",
        "reconcile",
        "--key",
        key,
        "--fencing-epoch",
        epoch,
        context="kind-does-not-exist",
    )
    check(
        "0808-clear",
        "the same key from a context that reaches no cluster: cluster_identity_unavailable",
        rc == 3 and other.get("code") == "cluster_identity_unavailable",
        other,
    )
    rc, other = worker(
        "0808-clear", "reconcile", "--key", key, "--fencing-epoch", epoch, namespace="default"
    )
    check(
        "0808-clear",
        "the same key from another namespace of this cluster is reconciliation_scope_mismatch",
        rc == 3 and other.get("code") == "reconciliation_scope_mismatch",
        other,
    )
    run_0808_scope(owner, allowed, denied, sleeper)

    rc, sub = submit("0808-stuck", allowed, denied, "holder-0808-stuck", sleeper)
    lease, name = str(sub.get("lease_id")), str(sub.get("job_name"))
    epoch = str(sub.get("fencing_epoch"))
    check("0808-stuck", "a second long-running Job is submitted", rc == 0 and jobs_named(name), sub)
    k(
        "-n",
        NS,
        "patch",
        "job",
        name,
        "--type",
        "merge",
        "-p",
        '{"metadata":{"finalizers":["sovra.io/ftf-0808-hold"]}}',
    )
    job_id = str(uuidlib.uuid4())
    rc, stuck = worker(
        "0808-stuck",
        "terminate-verified",
        "--job-id",
        job_id,
        "--lease-id",
        lease,
        "--fencing-epoch",
        epoch,
        "--max-attempts",
        "1",
    )
    stored = reconciliation_record(owner, job_id)
    alerts = [
        e
        for e in EVENTS.get("0808-stuck-terminate-verified", [])
        if e.get("event") == "reconciliation_alert"
    ]
    check(
        "0808-stuck",
        "a Job a finalizer keeps alive: RECONCILIATION_REQUIRED, exit 3, the charge open",
        rc == 3
        and stuck.get("status") == "RECONCILIATION_REQUIRED"
        and stuck.get("pending_charges_open") is True
        and jobs_named(name),
        stuck,
    )
    check(
        "0808-stuck",
        "the durable record keeps the pending charge open",
        stored is not None
        and (stored["state"], stored["pending_charges_open"]) == ("RECONCILIATION_REQUIRED", True),
        stored,
    )
    check(
        "0808-stuck",
        "exactly one content-free reconciliation_alert, without the namespace or the Job name",
        len(alerts) == 1
        and alerts[0].get("provider") == "byoc_kubernetes"
        and alerts[0].get("lease_id") == lease
        and alerts[0].get("code") == "attempts_exhausted"
        and NS not in json.dumps(alerts)
        and name not in json.dumps(alerts),
        alerts,
    )
    k(
        "-n",
        NS,
        "patch",
        "job",
        name,
        "--type",
        "json",
        "-p",
        '[{"op":"remove","path":"/metadata/finalizers"}]',
        check_rc=False,
    )
    deadline = time.monotonic() + 180
    while jobs_named(name) and time.monotonic() < deadline:
        time.sleep(3)
    key = str(stored["record_key"]) if stored else ""
    rc, cleared = worker("0808-stuck", "reconcile", "--key", key, "--fencing-epoch", epoch)
    after = reconciliation_record(owner, job_id)
    alerts = [
        e
        for e in EVENTS.get("0808-stuck-reconcile", [])
        if e.get("event") == "reconciliation_alert"
    ]
    check(
        "0808-stuck",
        "reconcile once the Job is gone: CLEARED, exit 0, the record closed, no alert",
        rc == 0
        and cleared.get("status") == "CLEARED"
        and after is not None
        and (after["state"], after["pending_charges_open"]) == ("CLEARED", False)
        and alerts == []
        and not jobs_named(name),
        cleared,
    )


def run_f1() -> None:
    """FTF-0804-F1 on the real cluster (Control-plane ruling 2026-12-02): the GKE metadata server's
    exact egress rule is admitted only in GKE workload identity mode (GREEN), the same policy is
    open in EKS mode (RED), and an AKS workload identity is refused at validate, naming
    secret_reference. kind has no GKE metadata server, so no token is fetched: the real GKE run is
    owed row C2."""
    endpoint = f"{STORE_HOST}:{STORE_PORT}"
    gsa = "sovra-tenant@sovra-project.iam.gserviceaccount.com"
    arn = "arn:aws:iam::123456789012:role/sovra-ftf-0804-f1"
    client = "0b0c0d0e-1111-4111-8111-0804aaaaaaaa"
    labels = "\n".join(f"      {key}: {value}" for key, value in psi.JOB_LABELS.items())
    psi.apply(
        CLUSTER,
        f"""apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: gke-metadata-egress
  namespace: {NS}
spec:
  podSelector:
    matchLabels:
{labels}
  policyTypes: [Egress]
  egress:
    - to:
        - ipBlock:
            cidr: 169.254.169.252/32
      ports:
        - protocol: TCP
          port: 988
""",
    )
    try:
        cases = (
            ("gke", "iam.gke.io/gcp-service-account", gsa, 0, None),
            ("eks", "eks.amazonaws.com/role-arn", arn, 3, "network_policy_egress_open"),
            (
                "aks",
                "azure.workload.identity/client-id",
                client,
                3,
                "workload_identity_unavailable_private_egress",
            ),
        )
        for cloud, annotation, binding, want_rc, want_code in cases:
            k("-n", NS, "annotate", "serviceaccount", SA, f"{annotation}={binding}", "--overwrite")
            flags = (
                "--storage-identity",
                "workload_identity",
                "--storage-cloud",
                cloud,
                "--storage-binding",
                binding,
            )
            rc, v = worker(f"f1-{cloud}", "validate", *storage_flags(endpoint, endpoint, *flags))
            k("-n", NS, "annotate", "serviceaccount", SA, f"{annotation}-")
            if want_code is None:
                check(
                    "f1-gke",
                    "gke workload identity with the exact metadata-server rule: AVAILABLE, the "
                    "allowance and the requirement shown as not verified on a real GKE cluster",
                    rc == 0
                    and v.get("status") == "AVAILABLE"
                    and (v.get("admission_controls") or {})
                    .get("cloud_metadata_egress", {})
                    .get("verified_on_real_cluster")
                    is False
                    and (v.get("admission_controls") or {})
                    .get("workload_identity_network", {})
                    .get("owed")
                    == "C2",
                    v,
                )
            else:
                check(
                    f"f1-{cloud}",
                    f"{cloud} workload identity beside the same policy: {want_code}",
                    rc == want_rc and want_code in codes_of(v),
                    v,
                )
    finally:
        k("-n", NS, "delete", "networkpolicy", "gke-metadata-egress", check_rc=False)


def lease_scope(owner: Any, record: str) -> str | None:
    from sqlalchemy import text

    with owner.connect() as conn:
        row = conn.execute(
            text("SELECT scope_digest FROM compute_device_leases WHERE id = CAST(:i AS uuid)"),
            {"i": record},
        ).first()
    return None if row is None else row[0]


def run_0808_scope(owner: Any, allowed: str, denied: str, sleeper: list[str]) -> None:
    """FTF-0808-P2-F1 (certifier return B1), on the real cluster: the lease records the live
    cluster scope; a terminate-verified in the WRONG scope first changes nothing; a Job removed
    out of band in the RIGHT scope is verified absent and its lease released by the provider."""
    import hashlib
    import uuid as uuidlib

    uid = k("get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}").stdout.strip()
    right = hashlib.sha256(f"byoc_kubernetes\n{uid}\n{NS}".encode()).hexdigest()
    rc, sub = submit("0808-scope", allowed, denied, "holder-0808-scope", sleeper)
    lease, record = str(sub.get("lease_id")), str(sub.get("lease_record_id"))
    epoch = str(sub.get("fencing_epoch"))  # FTF-0802-F1: the epoch the lease is at
    check(
        "0808-scope",
        "the lease row carries sha256(byoc_kubernetes, kube-system UID, namespace)",
        rc == 0 and lease_scope(owner, record) == right,
        sub,
    )
    job_id = str(uuidlib.uuid4())
    rc, wrong = worker(
        "0808-scope-wrong",
        "terminate-verified",
        "--job-id",
        job_id,
        "--lease-id",
        lease,
        "--fencing-epoch",
        epoch,
        namespace="default",
    )
    check(
        "0808-scope",
        "terminate-verified in another namespace FIRST: REFUSED reconciliation_scope_mismatch, "
        "no record, the charge open, the Job untouched",
        (rc, wrong.get("code")) == (3, "reconciliation_scope_mismatch")
        and reconciliation_record(owner, job_id) is None
        and lease_state(owner, record) == "active"
        and bool(jobs_for(lease)),
        wrong,
    )
    rc, done = worker(
        "0808-scope",
        "terminate-verified",
        "--job-id",
        job_id,
        "--lease-id",
        lease,
        "--fencing-epoch",
        epoch,
    )
    check(
        "0808-scope",
        "...then the right scope: CLEARED, the lease released, nothing of the Job remains",
        rc == 0
        and done.get("status") == "CLEARED"
        and lease_state(owner, record) == "released"
        and not jobs_for(lease),
        done,
    )

    rc, sub = submit("0808-oob", allowed, denied, "holder-0808-oob", sleeper)
    lease, record = str(sub.get("lease_id")), str(sub.get("lease_record_id"))
    epoch = str(sub.get("fencing_epoch"))
    k("-n", NS, "delete", "job", str(sub.get("job_name")), "--cascade=foreground", "--wait=true")
    deadline = time.monotonic() + 180
    while jobs_for(lease) and time.monotonic() < deadline:
        time.sleep(3)
    job_id = str(uuidlib.uuid4())
    rc, done = worker(
        "0808-oob",
        "terminate-verified",
        "--job-id",
        job_id,
        "--lease-id",
        lease,
        "--fencing-epoch",
        epoch,
    )
    stored = reconciliation_record(owner, job_id)
    check(
        "0808-oob",
        "a Job deleted out of band in the right cluster: verified absent, the lease released by "
        "the provider, CLEARED",
        rc == 0
        and done.get("status") == "CLEARED"
        and lease_state(owner, record) == "released"
        and stored is not None
        and stored["state"] == "CLEARED",
        done,
    )


def run_0808_f1(owner: Any) -> None:
    """FTF-0808-F1 on the real cluster and the real lease table: a real `terminate-verified`
    (its own worker process) runs in the window between provision's lease acquire and its Job
    create. The window is forced from the test side, with no production seam: provision runs
    in-process with the real Postgres job-lease store wrapped so that its `acquire` runs the
    termination first. The termination sees no Job, releases the lease and records CLEARED;
    provision must then refuse `lease_not_active` and create nothing."""
    import contextlib
    import io
    import uuid as uuidlib

    import workers.training.__main__ as entry

    allowed = POLICY[POLICY.index("--allowed-egress") + 1]
    denied = POLICY[POLICY.index("--denied-egress") + 1]
    real_factory = entry.BYOC_JOB_LEASES
    ran: dict[str, Any] = {}

    class Hooked:
        def __init__(self, store: Any) -> None:
            self._store = store

        def __getattr__(self, name: str) -> Any:
            return getattr(self._store, name)

        def acquire(self, holder_ref: str, resource_id: str, scope_digest: str) -> Any:
            row = self._store.acquire(holder_ref, resource_id, scope_digest)
            ran["lease"], ran["record"] = resource_id, row[0].lease_record_id
            ran["job"] = str(uuidlib.uuid4())
            # The helper echoes its command line; keep it out of provision's captured stdout,
            # which must hold only provision's own JSON result.
            with contextlib.redirect_stdout(sys.__stdout__):
                ran["rc"], ran["out"] = worker(
                    "0808-f1-window",
                    "terminate-verified",
                    "--job-id",
                    ran["job"],
                    "--lease-id",
                    resource_id,
                    # FTF-0802-F1: the epoch of the lease just acquired
                    "--fencing-epoch",
                    str(row[0].fencing_epoch),
                )
            return row

    entry.BYOC_JOB_LEASES = lambda environ, org: Hooked(real_factory(environ, org))
    argv = [
        "byoc-kubernetes",
        "submit",
        "--context",
        f"kind-{CLUSTER}",
        "--namespace",
        NS,
        "--organization-id",
        ORG,
        "--project-id",
        PROJ,
        "--holder-ref",
        "holder-0808-f1",
        "--image",
        IMAGE,
        "--command-json",
        json.dumps(["sh", "-c", "sleep 600"]),
        "--cpu-millicores",
        "100",
        "--memory-mib",
        "64",
        "--ephemeral-storage-mib",
        "32",
        "--gpu-count",
        "0",
        "--active-deadline-seconds",
        "900",
        *policy_flags(allowed, denied),
    ]
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = entry.main(argv, env={**os.environ, **BACKEND_ENV})
    finally:
        entry.BYOC_JOB_LEASES = real_factory
    try:
        result = json.loads(out.getvalue())
    except ValueError:
        result = {"unparsed_stdout": out.getvalue()[-400:]}
    check(
        "0808-f1",
        "the real terminate-verified in the acquire-to-create window: CLEARED, exit 0",
        ran.get("rc") == 0 and (ran.get("out") or {}).get("status") == "CLEARED",
        ran.get("out"),
    )
    stored = reconciliation_record(owner, str(ran.get("job")))
    check(
        "0808-f1",
        "provision then refuses lease_not_active (exit 3); no Job or pod of the lease exists; the "
        "lease is released and the durable record CLEARED",
        rc == 3
        and result.get("code") == "lease_not_active"
        and not jobs_for(str(ran.get("lease")))
        and lease_state(owner, str(ran.get("record"))) == "released"
        and stored is not None
        and stored["state"] == "CLEARED",
        result,
    )


def run_0808_f2(owner: Any) -> None:
    """FTF-0808-F2 on the real cluster and the real record table: provision's own cleanup cannot
    be verified (a finalizer holds the Job it created and must remove) and leaves the lease's
    durable record RECONCILIATION_REQUIRED with the charge open and one alert; once the finalizer
    is lifted, the real `reconcile` clears it. Forced from the test side, with no production seam:
    provision runs in-process with the real Postgres job-lease store wrapped so that the
    post-create fence's read (`get`) first holds the new Job with a finalizer and releases the
    lease (FTF-0808-F1's "released during the create")."""
    import contextlib
    import io
    import uuid as uuidlib

    import workers.training.__main__ as entry

    allowed = POLICY[POLICY.index("--allowed-egress") + 1]
    denied = POLICY[POLICY.index("--denied-egress") + 1]
    real_factory = entry.BYOC_JOB_LEASES
    ran: dict[str, Any] = {}

    class Hooked:
        def __init__(self, store: Any) -> None:
            self._store = store

        def __getattr__(self, name: str) -> Any:
            return getattr(self._store, name)

        def acquire(self, holder_ref: str, resource_id: str, scope_digest: str) -> Any:
            row = self._store.acquire(holder_ref, resource_id, scope_digest)
            ran["lease"], ran["record"] = resource_id, row[0].lease_record_id
            return row

        def get(self, record_id: Any) -> Any:
            lease = ran.get("lease")
            if not lease or ran.get("held"):
                return self._store.get(record_id)
            # The kubectl helper echoes its command line; keep it out of provision's captured
            # stdout, which must hold only provision's own JSON result (as in run_0808_f1).
            with contextlib.redirect_stdout(sys.__stdout__):
                listed = jobs_for(str(lease))
                if listed:
                    ran["held"] = True
                    name = next(n for n in listed if n.startswith("job"))
                    ran["job"] = name.split("/", 1)[1]
                    k(
                        "-n",
                        NS,
                        "patch",
                        "job",
                        ran["job"],
                        "--type",
                        "merge",
                        "-p",
                        '{"metadata":{"finalizers":["sovra.io/ftf-0808-f2-hold"]}}',
                    )
            if ran.get("held"):
                self._store.release(uuidlib.UUID(str(record_id)))
            return self._store.get(record_id)

    entry.BYOC_JOB_LEASES = lambda environ, org: Hooked(real_factory(environ, org))
    argv = [
        "byoc-kubernetes",
        "submit",
        "--context",
        f"kind-{CLUSTER}",
        "--namespace",
        NS,
        "--organization-id",
        ORG,
        "--project-id",
        PROJ,
        "--holder-ref",
        "holder-0808-f2",
        "--image",
        IMAGE,
        "--command-json",
        json.dumps(["sh", "-c", "sleep 600"]),
        "--cpu-millicores",
        "100",
        "--memory-mib",
        "64",
        "--ephemeral-storage-mib",
        "32",
        "--gpu-count",
        "0",
        "--active-deadline-seconds",
        "900",
        *policy_flags(allowed, denied),
    ]
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = entry.main(argv, env={**os.environ, **BACKEND_ENV})
    finally:
        entry.BYOC_JOB_LEASES = real_factory
    try:
        result = json.loads(out.getvalue())
    except ValueError:
        result = {"unparsed_stdout": out.getvalue()[-400:]}
    alerts = []
    for line in err.getvalue().splitlines():
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("event") == "reconciliation_alert":
            alerts.append(parsed)
    lease = str(ran.get("lease"))
    key = f"{ORG}/{lease}/{lease}"
    stored = reconciliation_record(owner, lease)
    check(
        "0808-f2",
        "provision's cleanup held by a finalizer: BLOCKED termination_unverified (exit 3), the "
        "Job still there, the record named in the evidence",
        rc == 3
        and result.get("code") == "termination_unverified"
        and (result.get("evidence") or {}).get("reconciliation_record")
        == {"key": key, "state": "RECONCILIATION_REQUIRED", "path": "lease_fence"}
        and jobs_named(str(ran.get("job"))),
        result,
    )
    check(
        "0808-f2",
        "the durable record RECONCILIATION_REQUIRED with the charge open, and one "
        "reconciliation_alert termination_blocked for the lease",
        stored is not None
        and (stored["record_key"], stored["state"], stored["pending_charges_open"])
        == (key, "RECONCILIATION_REQUIRED", True)
        and [(a.get("code"), a.get("lease_id")) for a in alerts]
        == [("termination_blocked", lease)],
        {"stored": stored, "alerts": alerts},
    )
    k(
        "-n",
        NS,
        "patch",
        "job",
        str(ran.get("job")),
        "--type",
        "json",
        "-p",
        '[{"op":"remove","path":"/metadata/finalizers"}]',
        check_rc=False,
    )
    deadline = time.monotonic() + 180
    while jobs_named(str(ran.get("job"))) and time.monotonic() < deadline:
        time.sleep(3)
    from sqlalchemy import text

    with owner.connect() as conn:  # FTF-0802-F1: the reconcile names the lease's fencing epoch
        f2_epoch = str(
            conn.execute(
                text("SELECT fencing_epoch FROM compute_device_leases WHERE id = CAST(:l AS uuid)"),
                {"l": str(ran.get("record"))},  # the lease row's id (`lease` is the Job's)
            ).scalar_one()
        )
    rc, cleared = worker("0808-f2", "reconcile", "--key", key, "--fencing-epoch", f2_epoch)
    after = reconciliation_record(owner, lease)
    check(
        "0808-f2",
        "once the finalizer is lifted, the real reconcile clears the record (exit 0, closed)",
        rc == 0
        and cleared.get("status") == "CLEARED"
        and after is not None
        and (after["state"], after["pending_charges_open"]) == ("CLEARED", False),
        cleared,
    )


def main() -> int:
    import tempfile

    owner, bao = start_backends(Path(tempfile.mkdtemp(prefix="ftf0804-")))
    try:
        run(owner)
        run_0808(owner)
        run_p4(ALLOWED_IP[0])
        # FTF-0802 on the same cluster (heartbeat after a verified read-back; reap-expired).
        _load("ftf0802_byoc", "tests/integration/test_ftf_0802_byoc_heartbeat.py").run_0802(
            sys.modules[__name__], owner
        )
        run_f1()
        run_0808_f1(owner)
        run_0808_f2(owner)
    finally:
        npt.delete_cluster(CLUSTER)
        bao.terminate()
        bao.wait(timeout=30)
    if _failures:
        print(f"\nFTF-0804 integration: {len(_failures)} FAILED")
        for f in _failures:
            print("  -", f)
        return 1
    print("\nFTF-0804 integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
