#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0804-P3c real proof: byoc_kubernetes JOB leases in the FTF-0803-P2 lease table on a live
PostgreSQL 16 (migration 0051_byoc_job_leases).

- migrations: upgrade head, downgrade by name to 0049, upgrade head; exactly one head with the new
  revision on its chain; a downgrade while a BYOC row exists is refused (no lease silently dropped);
- catalog: row-level security still ENABLED + FORCED with the same single `tenant_isolation`
  policy, and sovra_app's grants exactly as FTF-0803-P2 left them (FTF-0803-P2's own catalog check,
  re-run here); the provider-shaped CHECK and the BYOC exclusivity index exist;
- store as sovra_app: a job lease is recorded with a sequence epoch; the holder replays it; a holder
  with an active lease on another Job (or a local device lease) is `holder_conflict`; another
  organization cannot read or release it (`lease_not_found`) and may lease the same resource id in
  its own scope; the local functions never see a BYOC row and the BYOC functions never see a local
  row; epochs strictly increase across both providers; release is one-way and replay-safe, and
  bound to the holder and epoch (FTF-0802-F1: `lease_holder_mismatch` / `stale_epoch`, active or
  released, the row and audit unchanged);
- tampering: rows of the wrong shape (a BYOC row with device columns, without a resource id, a
  local row with a resource id, an unknown provider) are refused by the database; the one-way
  trigger refuses rewriting a BYOC row's resource id or filling its NULL device columns, even as
  the owner; sovra_app cannot write another organization's row;
- real concurrency: one holder x 8 threads -> one lease row; 8 holders on one resource id -> one
  active lease;
- the REAL provider -> `SqlJobLeaseStore` -> database: provision records the lease and stamps its
  record and epoch on the Job, a replay returns the same record and epoch, a terminate at another
  fencing epoch is `stale_epoch` before any delete, terminate at its epoch releases it,
  another organization's provider sees none of it.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0804_p3c_job_leases.py`.
"""

from __future__ import annotations

import importlib.util
import io
import sys
import threading
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_real", "tests/integration/test_ftf_0803_p2_device_leases.py")
t804 = _load("ftf0804_task", "tests/tasks/test_ftf_0804.py")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import byoc_kubernetes_provider as bk  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training.device_lease_binding import SqlJobLeaseStore  # noqa: E402

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.compute import device_lease_store as store  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402

CID = "FTF-0804-P3c"
REVISION = "0051_byoc_job_leases"
TABLE = "compute_device_leases"
ACTOR = store.DeviceLeaseActor("worker", "training-worker", "req-p3c")
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    # FTF-0803-P2's catalog check records into its own module's list.
    FAILURES.extend(p2.FAILURES)
    CHECKS[0] += p2.CHECKS[0]
    if FAILURES:
        print(f"{CID} job lease real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} job lease real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def refused(fn: Any, code: str) -> bool:
    try:
        fn()
    except store.DeviceLeaseError as exc:
        return exc.code == code
    return False


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    for args in (
        ["upgrade", "head"],
        ["downgrade", "0050_dataset_source_ingestions"],
        ["upgrade", "head"],
    ):
        done = p2._alembic(args, migration_url)
        check(f"alembic {' '.join(args)}\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    heads = p2._alembic(["heads"], migration_url).stdout.split()
    check(f"exactly one head ({heads})", len(heads) == 2 and heads[1] == "(head)")
    chain = p2._alembic(
        ["history", "-r", f"{REVISION}:{heads[0] if heads else 'heads'}"], migration_url
    )
    check(
        f"{REVISION} is on the head's chain\n{chain.stdout}",
        chain.returncode == 0
        and (f"-> {REVISION}," in chain.stdout or f"-> {REVISION} (head)," in chain.stdout),
    )
    if FAILURES:
        _finish()

    owner = create_engine(migration_url)
    app_engine = create_engine(
        p2._app_role_url(migration_url, app_password), pool_size=16, max_overflow=16
    )
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    env = p2.Env(owner, factory)
    p2.check_catalog(env)  # RLS, the one policy and sovra_app's grants: unchanged by the widening
    checks = {
        r["conname"]: r["def"]
        for r in env.rows(
            "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
            "WHERE conrelid = CAST(:t AS regclass) AND contype = 'c'",
            t=TABLE,
        )
    }
    check(
        f"the provider CHECK admits exactly local_nvidia and byoc_kubernetes ({checks.get('ck_compute_device_leases_provider')})",
        "local_nvidia" in checks.get("ck_compute_device_leases_provider", "")
        and "byoc_kubernetes" in checks.get("ck_compute_device_leases_provider", ""),
    )
    check("the provider-shaped CHECK exists", "ck_compute_device_leases_shape" in checks)
    index = env.rows(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_compute_device_leases_active_resource'"
    )
    check(
        f"BYOC exclusivity: a partial unique index on (organization, provider, resource) among active ({index})",
        len(index) == 1
        and "UNIQUE" in index[0]["indexdef"]
        and "(organization_id, provider, resource_id)" in index[0]["indexdef"]
        and "'active'" in index[0]["indexdef"],
    )
    for name in (
        "uq_compute_device_leases_active_device",
        "uq_compute_device_leases_active_holder",
    ):
        check(
            f"the FTF-0803-P2 index {name} is unchanged",
            len(env.rows("SELECT 1 FROM pg_indexes WHERE indexname = :n", n=name)) == 1,
        )

    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme P3c {suffix}", slug=f"acme-p3c-{suffix}"),
            Organization(name=f"Globex P3c {suffix}", slug=f"globex-p3c-{suffix}"),
        ]
        session.add_all(orgs)
        session.commit()
        org_a, org_b = orgs[0].id, orgs[1].id

    def in_org(org: uuid.UUID, fn: Any) -> Any:
        ctx = TenantContext(organization_id=org)
        with tenant_scoped_session_for(factory, ctx) as session:
            return fn(session, ctx)

    res1 = str(uuid.uuid4())
    first = in_org(
        org_a,
        lambda s, c: store.acquire_job_lease(s, c, ACTOR, holder_ref="job-1", resource_id=res1),
    )
    lease = first.lease
    check(
        "a job lease is recorded: byoc_kubernetes, resource id, active, sequence epoch, no device columns",
        first.replayed is False
        and (lease.provider, lease.resource_id, lease.state) == ("byoc_kubernetes", res1, "active")
        and lease.fencing_epoch > 0
        and lease.device_uuid is None
        and lease.min_vram_bytes is None,
    )
    again = in_org(
        org_a,
        lambda s, c: store.acquire_job_lease(s, c, ACTOR, holder_ref="job-1", resource_id=res1),
    )
    check(
        "the holder replays the same lease and epoch",
        again.replayed
        and (again.lease.id, again.lease.fencing_epoch) == (lease.id, lease.fencing_epoch),
    )
    check(
        "the holder with an active lease on another Job -> holder_conflict",
        refused(
            lambda: in_org(
                org_a,
                lambda s, c: store.acquire_job_lease(
                    s, c, ACTOR, holder_ref="job-1", resource_id=str(uuid.uuid4())
                ),
            ),
            "holder_conflict",
        ),
    )
    check(
        "another holder on the same Job in the same organization -> holder_conflict (one active lease per Job)",
        refused(
            lambda: in_org(
                org_a,
                lambda s, c: store.acquire_job_lease(
                    s, c, ACTOR, holder_ref="job-2", resource_id=res1
                ),
            ),
            "holder_conflict",
        ),
    )
    check(
        "another organization cannot read the lease (lease_not_found)",
        refused(
            lambda: in_org(org_b, lambda s, c: store.get_job_lease(s, c, lease.id)),
            "lease_not_found",
        ),
    )
    check(
        "another organization cannot release it (lease_not_found)",
        refused(
            lambda: in_org(
                org_b,
                lambda s, c: store.release_job_lease(
                    s, c, ACTOR, lease.id, holder_ref="job-1", fencing_epoch=lease.fencing_epoch
                ),
            ),
            "lease_not_found",
        ),
    )
    b_lease = in_org(
        org_b,
        lambda s, c: store.acquire_job_lease(s, c, ACTOR, holder_ref="job-1", resource_id=res1),
    ).lease
    check(
        "another organization leases the same resource id in its own scope",
        b_lease.organization_id == org_b and b_lease.fencing_epoch > lease.fencing_epoch,
    )
    check(
        "the local functions never see a BYOC row (lease_not_found)",
        refused(
            lambda: in_org(org_a, lambda s, c: store.get_device_lease(s, c, lease.id)),
            "lease_not_found",
        )
        and refused(
            lambda: in_org(
                org_a,
                lambda s, c: store.release_device_lease(
                    s, c, ACTOR, lease.id, holder_ref="job-1", fencing_epoch=lease.fencing_epoch
                ),
            ),
            "lease_not_found",
        ),
    )
    local = in_org(
        org_a,
        lambda s, c: store.acquire_device_lease(
            s,
            c,
            ACTOR,
            holder_ref="local-1",
            min_vram_bytes=1,
            candidates=(store.DeviceCandidate(0, "GPU", f"GPU-{suffix}", 10, 10),),
        ),
    ).lease
    check(
        "a local device lease in the same table keeps its full device shape",
        (local.provider, local.device_uuid, local.resource_id)
        == ("local_nvidia", f"GPU-{suffix}", None),
    )
    check(
        "the BYOC functions never see a local row (lease_not_found)",
        refused(
            lambda: in_org(org_a, lambda s, c: store.get_job_lease(s, c, local.id)),
            "lease_not_found",
        )
        and refused(
            lambda: in_org(
                org_a,
                lambda s, c: store.release_job_lease(
                    s, c, ACTOR, local.id, holder_ref="local-1", fencing_epoch=local.fencing_epoch
                ),
            ),
            "lease_not_found",
        ),
    )
    check(
        "a holder with a local device lease cannot also take a job lease -> holder_conflict",
        refused(
            lambda: in_org(
                org_a,
                lambda s, c: store.acquire_job_lease(
                    s, c, ACTOR, holder_ref="local-1", resource_id=str(uuid.uuid4())
                ),
            ),
            "holder_conflict",
        ),
    )
    check(
        "epochs strictly increase across both providers",
        local.fencing_epoch > b_lease.fencing_epoch > lease.fencing_epoch,
    )

    def release_job(holder: Any, epoch: Any) -> Any:
        return in_org(
            org_a,
            lambda s, c: store.release_job_lease(
                s, c, ACTOR, lease.id, holder_ref=holder, fencing_epoch=epoch
            ),
        )

    def job_row() -> Any:
        return env.rows(
            f"SELECT state, released_at, holder_ref, fencing_epoch FROM {TABLE} WHERE id = :i",
            i=str(lease.id),
        )[0]

    def job_release_audits() -> int:
        return int(
            env.rows(
                "SELECT count(*) AS n FROM audit_events WHERE action = 'compute_job_lease.release' AND resource_id = :r",
                r=str(lease.id),
            )[0]["n"]
        )

    def bound_refusals(label: str) -> None:
        # FTF-0802-F1: a job lease release is bound to its holder AND fencing epoch
        before_row, before_audits = job_row(), job_release_audits()
        for what, holder, epoch, code in (
            ("another holder", "job-2", lease.fencing_epoch, "lease_holder_mismatch"),
            ("an older epoch", "job-1", lease.fencing_epoch - 1, "stale_epoch")
            if lease.fencing_epoch > 1
            else ("a far newer epoch", "job-1", lease.fencing_epoch + 2, "stale_epoch"),
            ("a newer epoch", "job-1", lease.fencing_epoch + 1, "stale_epoch"),
            ("a zero epoch", "job-1", 0, "invalid_request"),
            ("an empty holder", "", lease.fencing_epoch, "invalid_request"),
        ):
            check(
                f"{label}: job lease release by {what} is {code}",
                refused(lambda holder=holder, epoch=epoch: release_job(holder, epoch), code),
            )
        check(
            f"{label}: no refused job lease release changed the row or wrote an audit row",
            job_row() == before_row and job_release_audits() == before_audits,
        )

    bound_refusals("active job lease")
    check("the job lease is still active", job_row()["state"] == "active")
    rel = release_job("job-1", lease.fencing_epoch)
    rel2 = release_job("job-1", lease.fencing_epoch)
    bound_refusals("released job lease")
    check(
        "release is one-way and replay-safe",
        rel.already_released is False
        and rel2.already_released is True
        and rel2.lease.state == "released",
    )
    check(
        "a malformed resource id is invalid_request",
        refused(
            lambda: in_org(
                org_a,
                lambda s, c: store.acquire_job_lease(
                    s, c, ACTOR, holder_ref="x", resource_id="bad id"
                ),
            ),
            "invalid_request",
        ),
    )

    # Tampering: the database refuses wrong shapes and rewrites.
    org = str(org_a)
    for desc, values in (
        (
            "a BYOC row with device columns",
            "'byoc_kubernetes', 'GPU-x', 0, 'n', 10, 'h-t1', 'r-t1', 1",
        ),
        (
            "a BYOC row without a resource id",
            "'byoc_kubernetes', NULL, NULL, NULL, NULL, 'h-t2', NULL, NULL",
        ),
        (
            "a BYOC row with an empty resource id",
            "'byoc_kubernetes', NULL, NULL, NULL, NULL, 'h-t3', '', NULL",
        ),
        (
            "a local row with a resource id",
            "'local_nvidia', 'GPU-y', 0, 'n', 10, 'h-t4', 'r-t4', 1",
        ),
        (
            "a local row without a device",
            "'local_nvidia', NULL, NULL, NULL, NULL, 'h-t5', NULL, NULL",
        ),
        ("an unknown provider", "'aws_batch', NULL, NULL, NULL, NULL, 'h-t6', 'r-t6', NULL"),
    ):
        err = env.owner_fails(
            f"INSERT INTO {TABLE} (organization_id, provider, device_uuid, device_index, device_name, "
            "device_memory_total_bytes, holder_ref, resource_id, min_vram_bytes, state, created_by) "
            f"VALUES ('{org}', {values}, 'active', 'owner')"
        )
        check(
            f"the database refuses {desc} even from the owner",
            err is not None and ("check" in err.lower() or "violates" in err.lower()),
        )
    live = in_org(
        org_a,
        lambda s, c: store.acquire_job_lease(
            s, c, ACTOR, holder_ref="job-t", resource_id=str(uuid.uuid4())
        ),
    ).lease
    for desc, assignment in (
        ("rewriting a BYOC lease's resource id", "resource_id = 'other'"),
        ("filling a BYOC lease's NULL device column", "device_uuid = 'GPU-z'"),
        ("rewriting its epoch", "fencing_epoch = fencing_epoch + 1000"),
    ):
        err = env.owner_fails(
            f"UPDATE {TABLE} SET state = 'released', released_at = now(), {assignment} WHERE id = :i",
            i=live.id,
        )
        check(
            f"the one-way trigger refuses {desc}, even as the owner",
            err is not None and "compute_device_lease_immutable" in err,
        )
    err = env.app_fails(
        org_b,
        f"UPDATE {TABLE} SET state = 'released', released_at = now() WHERE id = :i",
        i=live.id,
    )
    rows = env.rows(f"SELECT state FROM {TABLE} WHERE id = :i", i=live.id)
    check(
        "sovra_app under another organization cannot release the row", rows[0]["state"] == "active"
    )
    err = env.app_fails(
        org_a,
        f"INSERT INTO {TABLE} (organization_id, provider, holder_ref, resource_id, state, created_by) "
        "VALUES (:o, 'byoc_kubernetes', 'h-x', 'r-x', 'active', 'app')",
        o=str(org_b),
    )
    check("sovra_app cannot insert a row for another organization", err is not None)

    # Real concurrency.
    resource = str(uuid.uuid4())
    results: list[Any] = []

    def one(holder: str, res: str) -> None:
        try:
            results.append(
                in_org(
                    org_a,
                    lambda s, c: store.acquire_job_lease(
                        s, c, ACTOR, holder_ref=holder, resource_id=res
                    ),
                ).lease.id
            )
        except store.DeviceLeaseError as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=one, args=("job-conc", resource)) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    count = env.rows(f"SELECT count(*) AS n FROM {TABLE} WHERE holder_ref = 'job-conc'")[0]["n"]
    check(
        f"one holder x 8 threads -> one lease row ({results})",
        count == 1 and len({r for r in results if not isinstance(r, str)}) == 1,
    )
    results.clear()
    shared = str(uuid.uuid4())
    threads = [threading.Thread(target=one, args=(f"job-many-{i}", shared)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    active = env.rows(
        f"SELECT count(*) AS n FROM {TABLE} WHERE resource_id = :r AND state = 'active'", r=shared
    )[0]["n"]
    check(
        f"8 holders on one Job -> exactly one active lease ({results})",
        active == 1 and results.count("holder_conflict") == 7,
    )

    # The real provider through SqlJobLeaseStore.
    k = t804.FakeK8s()
    p = t804.provider(k, leases=SqlJobLeaseStore(factory, org_a, request_id="req-provider"))
    leased = p.provision_now(t804.request(holder_ref="provider-holder"))
    db = (
        env.rows(
            f"SELECT provider, resource_id, state, fencing_epoch FROM {TABLE} WHERE id = :i",
            i=leased.lease_record_id,
        )
        if isinstance(leased, bk.KubernetesJobLease)
        else []
    )
    check(
        f"the real provider records its Job's lease in the database ({leased})",
        isinstance(leased, bk.KubernetesJobLease)
        and db
        == [
            {
                "provider": "byoc_kubernetes",
                "resource_id": leased.lease_id,
                "state": "active",
                "fencing_epoch": leased.fencing_epoch,
            }
        ]
        and k.jobs[leased.job_name]["metadata"]["annotations"][bk.EPOCH_ANNOTATION]
        == str(leased.fencing_epoch),
    )
    replay = t804.provider(
        k, leases=SqlJobLeaseStore(factory, org_a, request_id="req-provider-2")
    ).provision_now(t804.request(holder_ref="provider-holder"))
    check(
        "a replay returns the same database lease and epoch",
        replay.replayed
        and (replay.lease_record_id, replay.fencing_epoch)
        == (leased.lease_record_id, leased.fencing_epoch),
    )
    other = SqlJobLeaseStore(factory, org_b, request_id="req-other")
    try:
        other.get(uuid.UUID(leased.lease_record_id))
        hidden = False
    except lp.LeaseStoreRefused as exc:
        hidden = exc.code == "lease_not_found"
    check("another organization's store cannot see the provider's lease", hidden)
    # FTF-0802-F1: a terminate naming another fencing epoch is refused before any delete
    stale = t804.provider(
        k, leases=SqlJobLeaseStore(factory, org_a, request_id="req-provider-stale")
    ).terminate_now(leased.lease_id, fencing_epoch=leased.fencing_epoch + 1)
    state = env.rows(f"SELECT state FROM {TABLE} WHERE id = :i", i=leased.lease_record_id)[0][
        "state"
    ]
    check(
        f"a terminate at a stale epoch is REFUSED stale_epoch, the Job and lease untouched ({stale})",
        getattr(stale, "status", None) == "REFUSED"
        and getattr(stale, "code", None) == "stale_epoch"
        and state == "active"
        and leased.job_name in k.jobs,
    )
    done = t804.provider(
        k, leases=SqlJobLeaseStore(factory, org_a, request_id="req-provider-3")
    ).terminate_now(leased.lease_id, fencing_epoch=leased.fencing_epoch)
    state = env.rows(f"SELECT state FROM {TABLE} WHERE id = :i", i=leased.lease_record_id)[0][
        "state"
    ]
    check(
        "terminate releases the lease in the database",
        isinstance(done, bk.KubernetesJobCancelled) and done.lease_released and state == "released",
    )

    # A downgrade with a BYOC row present is refused; the table keeps the lease.
    down = p2._alembic(["downgrade", "0050_dataset_source_ingestions"], migration_url)
    still = env.rows(f"SELECT count(*) AS n FROM {TABLE} WHERE provider = 'byoc_kubernetes'")[0][
        "n"
    ]
    check(
        "a downgrade while BYOC leases exist fails and drops nothing",
        down.returncode != 0 and still > 0,
    )
    up = p2._alembic(["upgrade", "head"], migration_url)
    check("upgrade head is clean afterwards", up.returncode == 0)
    _finish()


if __name__ == "__main__":
    main()
