#!/usr/bin/env python3
"""FTF-0809 -- the orphan-resource sweeper on a REAL cluster and a REAL database.

Runs the training worker's real command (`python -m workers.training byoc-kubernetes sweep`, the
live caller of `orphan_resource_sweeper.sweep_once`) as a subprocess with the real `kubectl`
against a disposable kind + Calico cluster, with Jobs submitted through the real provider
(FTF-0805 admission, FTF-0804 signed identity, the FTF-0803 lease in Postgres with its 0054
scope digest) and the FTF-0808 reconciliation record in the same Postgres. The cluster, the
admitted namespace, Postgres (migrated to head as the owner, used by the worker as `sovra_app`)
and the OpenBao dev server holding the job identity key are FTF-0804's integration helpers
(tests/integration/test_ftf_0804_byoc_kubernetes.py, imported).

  in-use       a running Job whose lease is active: the sweep leaves it, exit 0
  orphan       the same Job's lease released in the database (a cancel that never deleted the
               Job): the sweep deletes it in the foreground, verifies no Job and no pod remains,
               the reconciliation record is CLEARED in this cluster's scope; exit 0
  foreign      a Job of ANOTHER organization in the same namespace, named with the Factory's own
               `sovra-job-` prefix: never touched
  lookalike    a Job with THIS tenant's labels, a lease label and the Factory prefix but no
               signed identity: reported `unowned`, never touched
  forbidden    a ServiceAccount credential without RBAC to read the cluster: BLOCKED
               credentials_lost, one `sweeper_alert` on stderr, exit 3, nothing deleted
  unauthorized a credential the API server rejects (401): the same BLOCKED + alert
  no-database  no SOVRA_DATABASE_URL: BLOCKED lease_store_unavailable + alert, exit 3
  cadence      `--passes 2 --every 10`: two pass lines, the second finds nothing to clean

Requires Docker, kind, kubectl and an OpenBao binary on PATH (CI job byoc-kubernetes-integration).

Run: `uv run python3 tests/integration/test_ftf_0809_sweeper.py`
"""

from __future__ import annotations

import importlib.util
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


b4 = _load("ftf0804_integration_for_0809", "tests/integration/test_ftf_0804_byoc_kubernetes.py")
npt, psi = b4.npt, b4.psi
CLUSTER, NS, ORG, PROJ, OTHER_ORG = b4.CLUSTER, b4.NS, b4.ORG, b4.PROJ, b4.OTHER_ORG
EVIDENCE_DIR = ROOT / "reports" / "ftf-0809"

_failures: list[str] = []


def check(case: str, description: str, ok: bool, detail: object = "") -> None:
    print(
        f"[{'PASS' if ok else 'FAIL'}] FTF-0809 {case}: {description}"
        + (f" -- {detail}" if not ok else "")
    )
    if not ok:
        _failures.append(f"{case}: {description}")


def k(*args: str, check_rc: bool = True) -> subprocess.CompletedProcess[str]:
    return npt.kubectl(CLUSTER, *args, check=check_rc)


def sweep(
    case: str, *extra: str, context: str = "", env: dict[str, str] | None = None
) -> tuple[int, list[dict], list[dict]]:
    """One `byoc-kubernetes sweep` run: (exit code, stdout JSON lines, stderr JSON events)."""
    argv = [
        sys.executable,
        "-m",
        "workers.training",
        "byoc-kubernetes",
        "sweep",
        "--context",
        context or f"kind-{CLUSTER}",
        "--namespace",
        NS,
        "--organization-id",
        ORG,
        "--project-id",
        PROJ,
        *extra,
    ]
    print("+", " ".join(argv), flush=True)
    done = subprocess.run(
        argv,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=900,
        env=env if env is not None else {**os.environ, **b4.BACKEND_ENV},
    )
    print(done.stdout[-4000:])
    if done.stderr.strip():
        print(done.stderr[-3000:], file=sys.stderr)
    lines = [json.loads(x) for x in done.stdout.splitlines() if x.startswith("{")]
    events = [json.loads(x) for x in done.stderr.splitlines() if x.startswith("{")]
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / f"{case}.json").write_text(
        json.dumps({"rc": done.returncode, "passes": lines, "events": events}, indent=2) + "\n"
    )
    return done.returncode, lines, events


def counts(lines: list[dict], index: int = 0) -> dict:
    return dict(lines[index].get("counts") or {}) if len(lines) > index else {}


def alerts(events: list[dict]) -> list[str]:
    return [str(e.get("code")) for e in events if e.get("event") == "sweeper_alert"]


def release_lease(owner: Any, record: str) -> None:
    """The lease of a Job released WITHOUT its Job being deleted: what a crashed or lost cancel
    leaves behind (the one-way trigger allows exactly active -> released)."""
    from sqlalchemy import text

    with owner.begin() as conn:
        conn.execute(
            text(
                "UPDATE compute_device_leases SET state = 'released', released_at = now() "
                "WHERE id = CAST(:i AS uuid) AND state = 'active'"
            ),
            {"i": record},
        )


def record_for(owner: Any, lease: str) -> dict | None:
    from sqlalchemy import text

    with owner.connect() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT state, scope_digest, pending_charges_open FROM "
                    "compute_reconciliation_records WHERE lease_id = :l"
                ),
                {"l": lease},
            )
            .mappings()
            .first()
        )
    return None if row is None else dict(row)


def unsigned_job(name: str, labels: dict[str, str]) -> None:
    """A suspended Job (no pod) carrying the given labels and NO signed identity."""
    manifest = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": NS, "labels": labels},
        "spec": {
            "suspend": True,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "restartPolicy": "Never",
                    "containers": [{"name": "main", "image": b4.IMAGE, "command": ["true"]}],
                },
            },
        },
    }
    done = subprocess.run(
        ["kubectl", "--context", f"kind-{CLUSTER}", "apply", "-f", "-"],
        input=json.dumps(manifest),
        capture_output=True,
        text=True,
        timeout=60,
    )
    check("setup", f"created the unsigned Job {name}", done.returncode == 0, done.stderr[-500:])


def job_exists(name: str) -> bool:
    out = k("-n", NS, "get", "job", name, "--ignore-not-found", "-o", "name")
    return bool(out.stdout.strip())


def add_context(name: str, token: str) -> None:
    """A kubeconfig context on the same cluster with another credential."""
    cluster = f"kind-{CLUSTER}"
    subprocess.run(
        ["kubectl", "config", "set-credentials", name, f"--token={token}"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["kubectl", "config", "set-context", name, f"--cluster={cluster}", f"--user={name}"],
        check=True,
        capture_output=True,
    )


def run(owner: Any) -> None:
    import hashlib

    npt.create_cluster(CLUSTER, node_image=npt.NODE_IMAGE_ENFORCING, install_calico=True)
    allowed_ip, denied_ip = psi.setup_namespace(CLUSTER)
    allowed, denied = f"{allowed_ip}:8080", f"{denied_ip}:8080"
    b4.POLICY[:] = b4.policy_flags(allowed, denied)
    k("label", "namespace", NS, f"{b4.ORG_LABEL}={ORG}", f"{b4.PROJ_LABEL}={PROJ}", "--overwrite")
    uid = k("get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}").stdout.strip()
    live = hashlib.sha256(f"byoc_kubernetes\n{uid}\n{NS}".encode()).hexdigest()

    sleeper = ["sh", "-c", "sleep 600"]
    rc, sub = b4.submit("0809-orphan", allowed, denied, "holder-0809-orphan", sleeper)
    lease, record, name = (
        str(sub.get("lease_id")),
        str(sub.get("lease_record_id")),
        sub.get("job_name"),
    )
    check("setup", "a real Job submitted through admission (signed, leased)", rc == 0, sub)

    foreign = "sovra-job-" + "f" * 20
    unsigned_job(
        foreign,
        {b4.ORG_LABEL: OTHER_ORG, b4.PROJ_LABEL: PROJ, b4.LEASE_LABEL: lease},
    )
    lookalike = "sovra-job-" + "a" * 20
    unsigned_job(
        lookalike,
        {
            b4.ORG_LABEL: ORG,
            b4.PROJ_LABEL: PROJ,
            b4.LEASE_LABEL: "0b0c0d0e-9999-4999-8999-080900000001",
        },
    )

    rc, lines, events = sweep("in-use")
    c = counts(lines)
    check(
        "in-use",
        "an active lease's Job: in_use, the lookalike unowned, nothing deleted, exit 0",
        rc == 0
        and c.get("in_use") == 1
        and c.get("unowned") == 1
        and job_exists(str(name))
        and job_exists(lookalike)
        and job_exists(foreign)
        and not alerts(events),
        lines,
    )

    release_lease(owner, record)
    rc, lines, events = sweep("orphan")
    c = counts(lines)
    stored = record_for(owner, lease)
    check(
        "orphan",
        "its lease released, the Job left: deleted and verified gone, record CLEARED in this "
        "cluster's scope, exit 0",
        rc == 0
        and c.get("orphan_cleared") == 1
        and not b4.jobs_for(lease)
        and stored is not None
        and stored["state"] == "CLEARED"
        and stored["scope_digest"] == live
        and stored["pending_charges_open"] is False,
        {"lines": lines, "record": stored},
    )
    check(
        "foreign",
        "another organization's Factory-prefixed Job carrying the SAME lease label is untouched",
        job_exists(foreign),
    )
    check("lookalike", "the unsigned lookalike is untouched", job_exists(lookalike))
    check(
        "orphan",
        "the sweep's events and alerts carry no cluster names",
        all(x not in json.dumps(events) for x in (NS, foreign, lookalike, str(name))),
    )

    # Credentials without the RBAC verbs: Forbidden on the first read.
    k("-n", "default", "create", "serviceaccount", "sovra-sweeper-norbac")
    token = k("-n", "default", "create", "token", "sovra-sweeper-norbac").stdout.strip()
    add_context("sovra-norbac", token)
    rc, lines, events = sweep("forbidden", context="sovra-norbac")
    check(
        "forbidden",
        "a credential without RBAC: BLOCKED credentials_lost, one sweeper_alert, exit 3, nothing "
        "deleted",
        rc == 3
        and bool(lines)
        and lines[0].get("status") == "BLOCKED"
        and lines[0].get("code") == "credentials_lost"
        and alerts(events) == ["credentials_lost"]
        and job_exists(lookalike)
        and job_exists(foreign),
        lines,
    )
    # A token the API server rejects (generated here; never a real credential).
    add_context("sovra-badtoken", secrets.token_hex(24))
    rc, lines, events = sweep("unauthorized", context="sovra-badtoken")
    check(
        "unauthorized",
        "a rejected credential (401): BLOCKED credentials_lost, one sweeper_alert, exit 3",
        rc == 3
        and bool(lines)
        and lines[0].get("code") == "credentials_lost"
        and alerts(events) == ["credentials_lost"],
        lines,
    )
    env = {**os.environ, **b4.BACKEND_ENV}
    env.pop("SOVRA_DATABASE_URL", None)
    rc, lines, events = sweep("no-database", env=env)
    check(
        "no-database",
        "no database: BLOCKED lease_store_unavailable, one sweeper_alert, exit 3",
        rc == 3
        and bool(lines)
        and lines[0].get("code") == "lease_store_unavailable"
        and alerts(events) == ["lease_store_unavailable"],
        lines,
    )
    rc, lines, events = sweep("cadence", "--passes", "2", "--every", "10")
    check(
        "cadence",
        "two passes: two pass lines and the summary, nothing left to clean, exit 0",
        rc == 0
        and len(lines) == 3
        and lines[2].get("passes") == 2
        and all(counts(lines, i).get("orphan_cleared") == 0 for i in (0, 1))
        and all(counts(lines, i).get("unowned") == 1 for i in (0, 1)),
        lines,
    )


def main() -> int:
    owner, bao = b4.start_backends(Path(tempfile.mkdtemp(prefix="ftf0809-")))
    try:
        run(owner)
    finally:
        npt.delete_cluster(CLUSTER)
        bao.terminate()
        bao.wait(timeout=30)
    failed = _failures + [f"(FTF-0804 helper) {f}" for f in b4._failures]
    if failed:
        print(f"\nFTF-0809 integration: {len(failed)} FAILED")
        for f in failed:
            print("  -", f)
        return 1
    print("\nFTF-0809 integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
