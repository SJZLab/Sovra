# ruff: noqa: E501
"""FTF-0802 on the real kind cluster: `byoc-kubernetes heartbeat|reap-expired` over the real
BYOC provider, the real job leases (Postgres) and the real OpenBao-held job identity key.

Called from `tests/integration/test_ftf_0804_byoc_kubernetes.py` (`run_0802`) on the same cluster,
the same way FTF-0808-P2's `run_0808` is, with that module passed in as `t`.

What the beat proves for BYOC, and what it does not:
- the beat is sent by the SUBMITTING worker after a verified read-back of its own Job (the Job's
  signed identity must be this tenant's, project's and lease's). It proves that worker is alive and
  can still see its Job. The pod itself cannot beat (its egress is denied by FTF-0805 admission).
- a Job that is gone, foreign or finished is not beaten (`job_not_found` / `job_finished`);
- a HEALTHY Job whose submitting worker stopped beating is, by design, reaped through FTF-0808's
  verified termination as orphaned: the Job is deleted and verified gone, the reconciliation
  record is CLEARED, the job lease released;
- a reaper bound to another project leaves the lease alone; another organization's beat is refused.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any

INTERVAL, EXPIRY = "5", "10"


def heartbeat_row(owner: Any, record: str) -> dict[str, Any] | None:
    from sqlalchemy import text

    with owner.connect() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT provider, seq, last_state, worker_id, expiry_seconds, interval_seconds, reaped_at, expires_at FROM compute_lease_heartbeats WHERE lease_id = CAST(:i AS uuid)"
                ),
                {"i": record},
            )
            .mappings()
            .first()
        )
    return dict(row) if row else None


def db_now(owner: Any) -> Any:
    from sqlalchemy import text

    with owner.connect() as conn:
        return conn.execute(text("SELECT now()")).scalar_one()


def wait_expired(owner: Any, record: str) -> None:
    """Until the lease is reapable: past its expiry plus the reap grace of one interval (FTF-0802-F1,
    0058: the reaper claims only then)."""
    row = heartbeat_row(owner, record)
    if row is not None:
        due = (row["expires_at"] - db_now(owner)).total_seconds() + row["interval_seconds"]
        time.sleep(max(0.0, due) + 1.5)


def run_0802(t: Any, owner: Any) -> None:
    os.environ["SOVRA_HEARTBEAT_INTERVAL_SECONDS"] = INTERVAL
    os.environ["SOVRA_HEARTBEAT_EXPIRY_SECONDS"] = EXPIRY
    allowed = t.POLICY[t.POLICY.index("--allowed-egress") + 1]
    denied = t.POLICY[t.POLICY.index("--denied-egress") + 1]
    sleeper = ["sh", "-c", "sleep 600"]

    def beat(
        case: str, lease: str, record: str, job: str, worker_id: str = "worker-0802", **kw: Any
    ) -> tuple[int, dict]:
        return t.worker(
            case,
            "heartbeat",
            "--job-id",
            job,
            "--lease-id",
            lease,
            "--worker-id",
            worker_id,
            "--lease-record-id",
            record,
            **kw,
        )

    # --- a live Job, beaten by its submitting worker after a verified read-back ---
    rc, sub = t.submit("0802-beat", allowed, denied, "holder-0802-beat", sleeper)
    lease, record, job = (
        str(sub.get("lease_id")),
        str(sub.get("lease_record_id")),
        str(uuid.uuid4()),
    )
    t.check(
        "0802-beat",
        "a long-running Job is submitted with a job lease",
        rc == 0 and bool(t.jobs_for(lease)) and t.lease_state(owner, record) == "active",
        sub,
    )
    rc, first = beat("0802-beat", lease, record, job)
    row = heartbeat_row(owner, record)
    t.check(
        "0802-beat",
        "heartbeat after the verified read-back: exit 0, ACCEPTED, stored for the BYOC lease with the server expiry",
        rc == 0
        and first.get("status") == "ACCEPTED"
        and row is not None
        and row["provider"] == "byoc_kubernetes"
        and row["worker_id"] == "worker-0802"
        and row["expiry_seconds"] == int(EXPIRY)
        and row["last_state"] in ("starting", "running"),
        {"result": first, "row": row},
    )
    rc, foreign = beat("0802-foreign", lease, record, job, org=t.OTHER_ORG)
    t.check(
        "0802-foreign",
        "another organization cannot beat this Job's lease (exit 3, no beat)",
        rc == 3
        and foreign.get("code") in ("job_not_found", "lease_not_found")
        and (heartbeat_row(owner, record) or {}).get("seq") == (row or {}).get("seq"),
        foreign,
    )
    rc, other_record = beat("0802-mismatch", lease, str(uuid.uuid4()), job)
    t.check(
        "0802-mismatch",
        "a lease record that is not this Job's is lease_not_found",
        rc == 3 and other_record.get("code") == "lease_not_found",
        other_record,
    )

    # --- the Job deleted out of band: no beat; the lease expires and the reap clears it ---
    t.k(
        "-n", t.NS, "delete", "job", str(sub.get("job_name")), "--wait=true", "--cascade=foreground"
    )
    rc, gone = beat("0802-gone", lease, record, job)
    t.check(
        "0802-gone",
        "a Job deleted out of band is not beaten (exit 3, job_not_found)",
        rc == 3 and gone.get("code") == "job_not_found",
        gone,
    )
    wait_expired(owner, record)
    rc, elsewhere = t.worker("0802-reap-other", "reap-expired", project=str(uuid.uuid4()))
    t.check(
        "0802-reap-other",
        "a reaper bound to another project leaves the lease alone",
        rc == 0 and elsewhere.get("entries") == [] and t.lease_state(owner, record) == "active",
        elsewhere,
    )
    rc, reaped = t.worker("0802-reap", "reap-expired")
    entry: dict[str, Any] = next(
        (e for e in reaped.get("entries", []) if e.get("lease_id") == record), {}
    )
    t.check(
        "0802-reap",
        "reap-expired: the stopped lease is terminated through FTF-0808 (CLEARED) and released",
        rc == 0
        and entry.get("status") == "CLEARED"
        and t.lease_state(owner, record) == "released"
        and (heartbeat_row(owner, record) or {}).get("reaped_at") is not None,
        reaped,
    )

    # --- a HEALTHY Job whose submitting worker died is reaped as orphaned, by design ---
    rc, sub2 = t.submit("0802-orphan", allowed, denied, "holder-0802-orphan", sleeper)
    lease2, record2 = str(sub2.get("lease_id")), str(sub2.get("lease_record_id"))
    rc_b, _ = beat("0802-orphan", lease2, record2, str(uuid.uuid4()))
    t.check(
        "0802-orphan",
        "a second Job is submitted and beaten once",
        rc == 0 and rc_b == 0 and bool(t.jobs_for(lease2)),
        sub2,
    )
    wait_expired(owner, record2)
    t.check(
        "0802-orphan",
        "...its worker stopped beating: the Job itself is still there (healthy)",
        bool(t.jobs_for(lease2)),
    )
    rc, reaped2 = t.worker("0802-orphan-reap", "reap-expired")
    entry2: dict[str, Any] = next(
        (e for e in reaped2.get("entries", []) if e.get("lease_id") == record2), {}
    )
    t.check(
        "0802-orphan-reap",
        "the orphaned healthy Job is deleted and verified gone (CLEARED), its lease released",
        rc == 0
        and entry2.get("status") == "CLEARED"
        and not t.jobs_for(lease2)
        and t.lease_state(owner, record2) == "released",
        reaped2,
    )
    rc, late = beat("0802-late", lease2, record2, str(uuid.uuid4()))
    t.check(
        "0802-late",
        "the dead worker's late beat cannot revive it (exit 3)",
        rc == 3 and late.get("status") in ("REFUSED", "LEASE_LOST"),
        late,
    )
