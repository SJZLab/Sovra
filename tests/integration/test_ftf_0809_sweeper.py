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

The sweep is cluster-level (Control-plane ruling, option C): `--context` and its `--bind` (the
organizations the deployment lets that context serve) are given; the scopes are the cluster's
namespaces bound by the organization and project labels whose organization is bound to it.

  in-use       a running Job whose lease is active: the sweep leaves it, exit 0
  foreign      a namespace labelled with ANOTHER organization holding a copy of this
               organization's signed Job (relabelled, Factory `sovra-job-` prefix): that
               organization's pass reports it unowned; never touched
  lookalike    a Job with THIS tenant's labels, a lease label and the Factory prefix but no
               signed identity: reported `unowned`, never touched
  orphan       the Job's lease released in the database (a cancel that never deleted the Job):
               deleted in the foreground, verified gone, record CLEARED in this scope; exit 0
  forbidden    a ServiceAccount credential without RBAC: the cluster BLOCKED, one
               credentials_lost `sweeper_alert` on stderr, exit 3, nothing deleted
  unauthorized a credential the API server rejects (401): the same BLOCKED + alert
  no-database  no SOVRA_DATABASE_URL: each scope BLOCKED lease_store_unavailable + alert, exit 3
  cadence      `--passes 2 --every 10`: two pass lines, the second finds nothing to clean
  other-scope  a signed Job whose released lease names another cluster's scope: untouched
  held/finish  a deleted Job a finalizer holds ends RECONCILIATION_REQUIRED (one attempt); once
               the finalizer is lifted the next pass works the record to CLEARED
  stale        an hour-old active lease with no Job: reported, then released on the second pass
  provision-race  a seconds-old lease with no Job yet survives both passes
  hostile      a second context (same kube-system UID, ORG's labelled namespace, no Job) bound
               only to OTHER_ORG: ORG's hour-old lease survives two passes, no record, alerted
               scope_org_not_bound; bound to ORG too (the check removed) the lease is released
  rls          the two new read-only listings as `sovra_app`: another organization sees nothing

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
import time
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
FOREIGN_NS = "sovra-foreign"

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
    case: str,
    *extra: str,
    context: str = "",
    env: dict[str, str] | None = None,
    binds: dict[str, str] | None = None,
) -> tuple[int, list[dict], list[dict]]:
    """One `byoc-kubernetes sweep` run: (exit code, stdout JSON lines, stderr JSON events).
    `binds` (context -> organization ids) replaces the default: the one context bound to both
    test organizations."""
    if binds is None:
        binds = {context or f"kind-{CLUSTER}": f"{ORG},{OTHER_ORG}"}
    flags = [a for c, orgs in binds.items() for a in ("--context", c, "--bind", f"{c}={orgs}")]
    argv = [
        sys.executable,
        "-m",
        "workers.training",
        "byoc-kubernetes",
        "sweep",
        *flags,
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


def scope(lines: list[dict], index: int = 0, org: str = ORG) -> dict:
    """This organization's scope (namespace NS) in pass `index` of a cluster-level sweep."""
    if len(lines) <= index:
        return {}
    found = [x for x in lines[index].get("scopes") or [] if x.get("organization_id") == org]
    return found[0] if len(found) == 1 else {}


def counts(lines: list[dict], index: int = 0, org: str = ORG) -> dict:
    return dict(scope(lines, index, org).get("counts") or {})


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


def unsigned_job(
    name: str,
    labels: dict[str, str],
    namespace: str = NS,
    annotations: dict[str, str] | None = None,
) -> None:
    """A suspended Job (no pod) carrying the given labels and, unless copied in, NO signed
    identity."""
    manifest = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": labels,
            "annotations": annotations or {},
        },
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


def job_exists(name: str, namespace: str = NS) -> bool:
    out = k("-n", namespace, "get", "job", name, "--ignore-not-found", "-o", "name")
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

    # Ruling 3: a namespace labelled with a FOREIGN organization, holding a copy of this
    # organization's signed Job (its real identity annotations) relabelled to that organization.
    k("create", "namespace", FOREIGN_NS)
    k("label", "namespace", FOREIGN_NS, f"{b4.ORG_LABEL}={OTHER_ORG}", f"{b4.PROJ_LABEL}={PROJ}")
    signed = json.loads(k("-n", NS, "get", "job", str(name), "-o", "json").stdout)
    foreign = "sovra-job-" + "f" * 20
    unsigned_job(
        foreign,
        {b4.ORG_LABEL: OTHER_ORG, b4.PROJ_LABEL: PROJ, b4.LEASE_LABEL: lease},
        namespace=FOREIGN_NS,
        annotations={
            key: value
            for key, value in signed["metadata"]["annotations"].items()
            if key.startswith("sovra.io/")
        },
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
        and job_exists(foreign, FOREIGN_NS)
        and counts(lines, org=OTHER_ORG).get("unowned") == 1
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
        job_exists(foreign, FOREIGN_NS),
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
        and lines[0].get("blocked_clusters") == 1
        and alerts(events) == ["credentials_lost"]
        and job_exists(lookalike)
        and job_exists(foreign, FOREIGN_NS),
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
        and lines[0].get("blocked_clusters") == 1
        and alerts(events) == ["credentials_lost"],
        lines,
    )
    env = {**os.environ, **b4.BACKEND_ENV}
    env.pop("SOVRA_DATABASE_URL", None)
    rc, lines, events = sweep("no-database", env=env)
    check(
        "no-database",
        "no database: every scope BLOCKED lease_store_unavailable with its alert, exit 3",
        rc == 3
        and bool(lines)
        and scope(lines).get("code") == "lease_store_unavailable"
        and bool(alerts(events))
        and set(alerts(events)) == {"lease_store_unavailable"},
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
    run_rulings(owner, allowed, denied, live)


def class_of(lines: list[dict], lease: str, index: int = 0) -> list[str]:
    """The classes this organization's scope gave one lease (by id, so other scenarios' Jobs
    do not matter)."""
    found = scope(lines, index).get("findings") or []
    return [str(f.get("classification")) for f in found if f.get("lease_id") == lease]


def owner_rewrite(owner: Any, record: str, assignments: str) -> None:
    """A row rewrite only the migration owner can make, past the one-way trigger: it stands in for
    a lease written in ANOTHER cluster (another kube-system UID) or acquired an hour ago."""
    from sqlalchemy import text

    with owner.begin() as conn:
        conn.execute(text("SET LOCAL session_replication_role = replica"))
        conn.execute(
            text(f"UPDATE compute_device_leases SET {assignments} WHERE id = CAST(:i AS uuid)"),
            {"i": record},
        )


def lease_state(owner: Any, record: str) -> str | None:
    return b4.lease_state(owner, record)


def run_rulings(owner: Any, allowed: str, denied: str, live: str) -> None:
    """Control-plane rulings 4 and 9 on the real cluster and database."""
    sleeper = ["sh", "-c", "sleep 600"]

    # A signed Job whose lease says it lives in ANOTHER cluster (same org, same namespace name,
    # another kube-system UID): never touched here, even released.
    rc, sub = b4.submit("0809-other-scope", allowed, denied, "holder-0809-other", sleeper)
    lease, record, name = (
        str(sub.get("lease_id")),
        str(sub.get("lease_record_id")),
        str(sub.get("job_name")),
    )
    other = (
        __import__("hashlib")
        .sha256(f"byoc_kubernetes\nanother-cluster-uid\n{NS}".encode())
        .hexdigest()
    )
    owner_rewrite(
        owner, record, f"scope_digest = '{other}', state = 'released', released_at = now()"
    )
    rc, lines, events = sweep("other-scope")
    check(
        "other-scope",
        "a signed Job whose released lease names another cluster's scope: scope_mismatch, "
        "untouched",
        rc == 0 and class_of(lines, lease) == ["scope_mismatch"] and job_exists(name),
        lines,
    )

    # A pass that dies between delete and verify: a finalizer holds the deleted Job, so the run
    # ends RECONCILIATION_REQUIRED with a durable record; once the finalizer is lifted the next
    # pass finishes that record although the Job is no longer listed.
    rc, sub = b4.submit("0809-finalizer", allowed, denied, "holder-0809-final", sleeper)
    lease, record, name = (
        str(sub.get("lease_id")),
        str(sub.get("lease_record_id")),
        str(sub.get("job_name")),
    )
    k(
        "-n",
        NS,
        "patch",
        "job",
        name,
        "--type",
        "merge",
        "-p",
        '{"metadata":{"finalizers":["sovra.io/test-hold"]}}',
    )
    release_lease(owner, record)
    rc, lines, events = sweep("held", "--max-attempts", "1")
    stored = record_for(owner, lease)
    check(
        "held",
        "a deleted Job a finalizer holds: orphan_unresolved, record RECONCILIATION_REQUIRED "
        "with the charge open, FTF-0808's reconciliation_alert, exit 3",
        rc == 3
        and class_of(lines, lease) == ["orphan_unresolved"]
        and stored is not None
        and stored["state"] == "RECONCILIATION_REQUIRED"
        and stored["pending_charges_open"] is True
        and any(e.get("event") == "reconciliation_alert" for e in events),
        {"lines": lines, "record": stored},
    )
    k("-n", NS, "patch", "job", name, "--type", "merge", "-p", '{"metadata":{"finalizers":null}}')
    deadline = time.monotonic() + 180
    while b4.jobs_for(lease) and time.monotonic() < deadline:
        time.sleep(3)
    rc, lines, events = sweep("finish")
    stored = record_for(owner, lease)
    check(
        "finish",
        "the next pass works the unfinished record to CLEARED although its Job is no longer listed",
        rc == 0
        and class_of(lines, lease) == ["orphan_cleared"]
        and stored is not None
        and stored["state"] == "CLEARED",
        {"lines": lines, "record": stored},
    )

    # An active lease whose Job was removed out of band, acquired an hour ago: reported on the
    # first pass, released through FTF-0808 on the second (two consecutive passes, past grace).
    rc, sub = b4.submit("0809-stale", allowed, denied, "holder-0809-stale", sleeper)
    stale, stale_record = str(sub.get("lease_id")), str(sub.get("lease_record_id"))
    rc, young_sub = b4.submit("0809-young", allowed, denied, "holder-0809-young", sleeper)
    young, young_record = str(young_sub.get("lease_id")), str(young_sub.get("lease_record_id"))
    for job_name in (str(sub.get("job_name")), str(young_sub.get("job_name"))):
        k("-n", NS, "delete", "job", job_name, "--cascade=foreground", "--wait=true")
    deadline = time.monotonic() + 180
    while (b4.jobs_for(stale) or b4.jobs_for(young)) and time.monotonic() < deadline:
        time.sleep(3)
    owner_rewrite(owner, stale_record, "acquired_at = now() - interval '1 hour'")
    rc, lines, events = sweep("stale", "--passes", "2", "--every", "10")
    check(
        "stale",
        "an hour-old active lease with no Job: lease_without_resource on pass 1, "
        "stale_lease_cleared on pass 2, the lease released in Postgres, record CLEARED",
        rc == 0
        and class_of(lines, stale, 0) == ["lease_without_resource"]
        and class_of(lines, stale, 1) == ["stale_lease_cleared"]
        and lease_state(owner, stale_record) == "released"
        and (record_for(owner, stale) or {}).get("state") == "CLEARED",
        lines,
    )
    check(
        "provision-race",
        "a lease seconds old with no Job yet survives both passes (reported, still active)",
        class_of(lines, young, 0) == ["lease_without_resource"]
        and class_of(lines, young, 1) == ["lease_without_resource"]
        and lease_state(owner, young_record) == "active",
        lines,
    )
    hostile_context(owner, allowed, denied)
    store_rls(live)


def hostile_context(owner: Any, allowed: str, denied: str) -> None:
    """The certifier's attack (Control-plane ruling on P2a): a second kube context that reports
    the SAME kube-system UID and a namespace labelled with ORG -- here literally the same cluster
    under another context name, the strongest form of "claims the first one's UID" -- bound by
    the deployment only to OTHER_ORG. ORG's hour-old lease has no Job in that view. The pass
    through the hostile context must not release it or write any record; bound to ORG as well
    (the check removed), the same pass releases it."""
    sleeper = ["sh", "-c", "sleep 600"]
    rc, sub = b4.submit("0809-hostile", allowed, denied, "holder-0809-hostile", sleeper)
    lease, record = str(sub.get("lease_id")), str(sub.get("lease_record_id"))
    k("-n", NS, "delete", "job", str(sub.get("job_name")), "--cascade=foreground", "--wait=true")
    deadline = time.monotonic() + 180
    while b4.jobs_for(lease) and time.monotonic() < deadline:
        time.sleep(3)
    owner_rewrite(owner, record, "acquired_at = now() - interval '1 hour'")
    hostile = "sovra-hostile"
    subprocess.run(
        [
            "kubectl",
            "config",
            "set-context",
            hostile,
            f"--cluster=kind-{CLUSTER}",
            f"--user=kind-{CLUSTER}",
        ],
        check=True,
        capture_output=True,
    )
    rc, lines, events = sweep(
        "hostile", "--passes", "2", "--every", "10", binds={hostile: OTHER_ORG}
    )
    check(
        "hostile",
        "a context bound only to another organization, reporting this cluster's UID and ORG's "
        "namespace: ORG's lease stays active over two passes, no record is written, every pass "
        "counts and alerts scope_org_not_bound, exit 3",
        rc == 3
        and lease_state(owner, record) == "active"
        and record_for(owner, lease) is None
        and [line.get("unbound_org_scopes") for line in lines[:2]] == [1, 1]
        and alerts(events).count("scope_org_not_bound") == 2
        # OTHER_ORG's own namespace (sovra-foreign) is legitimately visited; none of ORG's is.
        and not [
            s
            for line in lines[:2]
            for s in line.get("scopes", [])
            if s.get("organization_id") == ORG
        ],
        {"lines": lines, "events": events},
    )
    rc, lines, events = sweep(
        "hostile-unchecked",
        "--passes",
        "2",
        "--every",
        "10",
        binds={hostile: f"{OTHER_ORG},{ORG}"},
    )
    check(
        "hostile-unchecked",
        "positive control: the same context bound to ORG releases the lease (the attack is "
        "real; the binding is what stops it)",
        class_of(lines, lease, 1) == ["stale_lease_cleared"]
        and lease_state(owner, record) == "released",
        lines,
    )
    rc, lines, events = sweep("unbound-context", binds={hostile: ""})
    check(
        "unbound-context",
        "a context with an empty binding is a usage error (exit 2), nothing swept",
        rc == 2 and not lines,
    )


def store_rls(live: str) -> None:
    """The two read-only listings as the restricted `sovra_app` role under FORCE row-level
    security: another organization sees none of this organization's leases or records."""
    import uuid as uuidlib

    from workers.training.device_lease_binding import SqlJobLeaseStore
    from workers.training.reconciliation_binding import SqlReconciliationStore

    env = b4.BACKEND_ENV
    mine = SqlJobLeaseStore.from_environment(env, uuidlib.UUID(ORG), request_id="rls-a")
    theirs = SqlJobLeaseStore.from_environment(env, uuidlib.UUID(OTHER_ORG), request_id="rls-b")
    check(
        "rls",
        "list_active as sovra_app: this organization's active leases visible, none to another",
        bool(mine.list_active()) and theirs.list_active() == [],
    )
    import asyncio

    open_mine = SqlReconciliationStore.from_environment(
        env, uuidlib.UUID(ORG), scope=live, request_id="rls-c"
    )
    open_theirs = SqlReconciliationStore.from_environment(
        env, uuidlib.UUID(OTHER_ORG), scope=live, request_id="rls-d"
    )
    check(
        "rls",
        "list_open as sovra_app: another organization lists none of this organization's records",
        asyncio.run(open_theirs.list_open("byoc_kubernetes")) == []
        and isinstance(asyncio.run(open_mine.list_open("byoc_kubernetes")), list),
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
